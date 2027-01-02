"""FastAPI 请求边界，业务函数在工作线程中执行。"""
import json
import os
import time
from contextvars import ContextVar
from functools import wraps
from urllib.parse import quote

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import APIKeyHeader
from fastapi.routing import APIRoute
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.encoders import jsonable_encoder
from werkzeug.datastructures import FileStorage, MultiDict
from werkzeug.local import LocalProxy


_context = ContextVar("http_context")
request = LocalProxy(_context)
current_user = LocalProxy(lambda: request.user)
session = LocalProxy(lambda: request.session)
LIFETIME = 30 * 86400
AUTHORIZATION = APIKeyHeader(name="Authorization", auto_error=False)


class Anonymous:
    is_authenticated = False
    username = ""

    def get_id(self):
        return None


def has_request_context():
    return _context.get(None) is not None


def login_user(user, remember=False):
    session.clear()
    session.update(uid=user.get_id(), remember=remember, exp=int(time.time()) + LIFETIME)
    request.user = user


def logout_user():
    session.clear()
    request.user = Anonymous()


def login_required(func):
    func.requires_session = True
    return func


class RequestData:
    def __init__(self, req):
        self.method = req.method
        self.path = req.url.path
        self.host = req.headers.get("host", "")
        self.host_url = str(req.base_url)
        self.scheme = req.url.scheme
        self.headers = req.headers
        self.remote_addr = req.client.host if req.client else None
        self.args = MultiDict(req.query_params.multi_items())
        self.content_length = int(req.headers.get("content-length", 0))
        self.form = MultiDict()
        self.files = MultiDict()
        self.data = b""
        self.session = {}
        self.user = Anonymous()
        cookie = req.cookies.get("session")
        if cookie:
            try:
                self.session = jwt.decode(cookie, req.app.state.secret_key, algorithms=["HS256"],
                                          options={"require": ["exp", "uid"]})
            except jwt.InvalidTokenError:
                pass

    def get_json(self, silent=False):
        try:
            return json.loads(self.data)
        except (ValueError, UnicodeError):
            if not silent:
                raise HTTPException(400, "无效的 JSON 请求")

    async def read(self, req):
        kind = self.headers.get("content-type", "").split(";")[0].lower()
        if kind in ("application/x-www-form-urlencoded", "multipart/form-data"):
            fields = await req.form(max_part_size=16 * 1024**2)
            for name, value in fields.multi_items():
                if isinstance(value, UploadFile):
                    self.files.add(name, FileStorage(value.file, value.filename, name, value.content_type))
                else:
                    self.form.add(name, value)
        else:
            self.data = await req.body()


class RequestRoute(APIRoute):
    def get_route_handler(self):
        dispatch = super().get_route_handler()

        async def handle(req: Request):
            data = RequestData(req)
            original = data.session.copy()
            authorize = getattr(self.endpoint, "authorize", None)
            if authorize:
                denied = await run_in_threadpool(authorize, data.headers.get("authorization", ""))
                if denied:
                    return JSONResponse(denied)
            elif "uid" in original:
                from web.backend.user import User
                data.user = await run_in_threadpool(lambda: User().get(original["uid"])) or Anonymous()
                if not data.user.is_authenticated:
                    data.session.clear()
            if getattr(self.endpoint, "requires_session", False) and not data.user.is_authenticated:
                return JSONResponse({"message": "请先登录"}, 401)
            token = _context.set(data)
            try:
                preflight = getattr(self.endpoint, "preflight", None)
                if preflight:
                    denied = preflight()
                    if denied:
                        return to_response(denied)
                await data.read(req)
                try:
                    response = await dispatch(req)
                except HTTPException:
                    raise
                except Exception as error:
                    from app.alerts import internal
                    internal(self.endpoint.__module__, self.endpoint.__name__, error)
                    raise
                if response.status_code >= 500:
                    from app.alerts import internal
                    internal(self.endpoint.__module__, self.endpoint.__name__)
                if data.session != original:
                    if data.session:
                        age = max(0, data.session["exp"] - int(time.time())) if data.session["remember"] else None
                        response.set_cookie("session", jwt.encode(data.session, req.app.state.secret_key),
                                            max_age=age, httponly=True, samesite="lax",
                                            secure=data.headers.get("x-forwarded-proto", data.scheme) == "https")
                    else:
                        response.delete_cookie("session")
                return response
            finally:
                _context.reset(token)
                await req.close()
        return handle


def to_response(result):
    if isinstance(result, Response):
        return result
    status, headers = 200, None
    if isinstance(result, tuple):
        result, status, *extra = result
        headers = extra[0] if extra else None
    if isinstance(result, (str, bytes)):
        return PlainTextResponse(result, status, headers)
    return JSONResponse(jsonable_encoder(result), status, headers)


class Router(APIRouter):
    def __init__(self, max_body_size=128 * 1024):
        super().__init__(route_class=RequestRoute, max_body_size=max_body_size)
        self.errors = {}
        self.finalize = None

    def add_api_route(self, path, endpoint, **options):
        if getattr(endpoint, "authorize", None):
            options["dependencies"] = [*(options.get("dependencies") or ()), Depends(AUTHORIZATION)]
        super().add_api_route(path, endpoint, **options)

    def errorhandler(self, cls):
        def register(func):
            self.errors[cls] = func
            return func
        return register

    def after_request(self, func):
        self.finalize = func
        return func

    def bind(self, path, methods=("GET",), *, max_body_size=None, preflight=None):
        def register(func):
            @wraps(func)
            def endpoint(**kwargs):
                try:
                    result = func(**kwargs)
                except Exception as exc:
                    handler = next((fn for cls, fn in self.errors.items() if isinstance(exc, cls)), None)
                    if handler is None:
                        raise
                    result = handler(exc)
                response = to_response(result)
                return self.finalize(response) if self.finalize else response

            endpoint.preflight = preflight
            for method in methods:
                self.add_api_route(path, endpoint, methods=[method], response_model=None,
                                   max_body_size=max_body_size,
                                   name=f"{func.__name__}_{method.lower()}")
            return func
        return register


def attachment(source, *, download_name, mimetype):
    if isinstance(source, (str, os.PathLike)):
        return FileResponse(source, filename=download_name, media_type=mimetype)

    def chunks():
        with source:
            while chunk := source.read(128 * 1024):
                yield chunk

    return StreamingResponse(chunks(), media_type=mimetype, headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(download_name, safe="")
    })
