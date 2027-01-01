"""读取存储配置，凭据仅在建立客户端时解析。"""

import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from ruamel.yaml import YAML


class Connection(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, frozen=True)
    mode: Literal["internal", "external"] = "internal"
    username: str | None = None
    password: SecretStr | None = None
    password_file: Path | None = None
    tls_ca_file: Path | None = None
    connect_timeout_seconds: int = Field(5, ge=1, le=120)

    @model_validator(mode="after")
    def validate_credentials(self):
        if self.password is not None and self.password_file is not None:
            raise ValueError("口令和口令文件不能同时指定")
        if self.mode == "internal" and any(
                v is not None for v in (self.username, self.password, self.password_file, self.tls_ca_file)):
            raise ValueError("内置服务由容器管理凭据")
        if self.username and not (self.password or self.password_file):
            raise ValueError("指定用户名时需要口令")
        return self

    def credentials(self):
        if self.password_file:
            password = self.password_file.read_text().rstrip("\r\n")
            if not password:
                raise ValueError("口令文件为空")
        else:
            password = self.password.get_secret_value() if self.password else None
        return {"username": self.username, "password": password} if password else {}


class MongoSettings(Connection):
    database: str = Field("nastools", pattern=r"^[a-zA-Z0-9_-]{1,63}$")
    uri: str | None = Field(None, repr=False)

    @model_validator(mode="after")
    def validate_uri(self):
        if self.database.lower() in {"local", "admin", "config"}:
            raise ValueError("禁止使用 MongoDB 系统库")
        if self.mode == "internal":
            if self.uri is not None:
                raise ValueError("内置 MongoDB 不能配置外部 URI")
            return self
        parsed = urlsplit(self.uri or "")
        if (parsed.scheme not in {"mongodb", "mongodb+srv"} or not parsed.netloc or "@" in parsed.netloc
                or parsed.path not in {"", "/"} or parsed.fragment):
            raise ValueError("请提供不含账号密码和业务库名的 MongoDB URI")
        allowed = {"replicaset", "authsource", "tls", "authmechanism", "readpreference", "retrywrites"}
        options = {}
        for key, value in parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True):
            key = key.lower()
            if key not in allowed or key in options or not value or ";" in value:
                raise ValueError("MongoDB 连接选项无效或重复")
            options[key] = value
        if self.tls_ca_file and options.get("tls", "true" if parsed.scheme == "mongodb+srv" else "false").lower() != "true":
            raise ValueError("指定 CA 时必须启用 MongoDB TLS")
        if (self.password or self.password_file) and not self.username:
            raise ValueError("MongoDB 认证缺少用户名")
        return self

    def client_options(self, directory: Path):
        timeout = self.connect_timeout_seconds * 1000
        options = dict(connectTimeoutMS=timeout, serverSelectionTimeoutMS=timeout, appname="nas-tools")
        if self.mode == "internal":
            password = (directory / ".mongodb-password").read_text().strip()
            if not password:
                raise ValueError("内置 MongoDB 凭据为空")
            options.update(host="mongodb://127.0.0.1:27017/?replicaSet=rs0", username="nastools",
                           password=password, authSource="admin")
        else:
            options.update(host=self.uri, **self.credentials())
            if self.tls_ca_file:
                options["tlsCAFile"] = str(self.tls_ca_file)
        return options


class ValkeySettings(Connection):
    host: str | None = None
    port: int = Field(6379, ge=1, le=65535)
    db: int = Field(0, ge=0)
    prefix: str = Field("nastool:cache:v2:", pattern=r"^[a-zA-Z0-9:_-]+:$")
    tls: bool = False

    @model_validator(mode="after")
    def validate_endpoint(self):
        if self.mode == "internal":
            if self.host is not None or self.port != 6379 or self.tls:
                raise ValueError("内置 Valkey 不接受外部连接参数")
        elif not self.host or re.search(r"[\s/@?#]", self.host):
            raise ValueError("外部 Valkey 必须指定有效主机名或 IP")
        if self.tls_ca_file and not self.tls:
            raise ValueError("指定 CA 时必须启用 Valkey TLS")
        return self

    def client_options(self):
        options = dict(host=self.host or "127.0.0.1", port=self.port, db=self.db,
                       socket_connect_timeout=self.connect_timeout_seconds,
                       socket_timeout=self.connect_timeout_seconds)
        if self.mode == "internal":
            options["password"] = os.environ.get("VALKEY_PASSWORD") or None
        else:
            options.update(self.credentials())
            if self.tls:
                options.update(ssl=True, ssl_cert_reqs="required", ssl_check_hostname=True)
                if self.tls_ca_file:
                    options["ssl_ca_certs"] = str(self.tls_ca_file)
        return options


class StorageSettings(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True, frozen=True)
    mongodb: MongoSettings = Field(default_factory=MongoSettings)
    valkey: ValkeySettings = Field(default_factory=ValkeySettings)

    @classmethod
    def read(cls, path: Path):
        if not path.exists():
            return cls()
        with path.open() as stream:
            config = YAML(typ="safe").load(stream)
        if not isinstance(config, dict):
            raise ValueError("存储配置文件为空或无效")
        return cls.model_validate(config)
