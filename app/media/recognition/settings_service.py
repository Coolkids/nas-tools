"""通过跨进程配置文件锁更新带版本的设置。"""

from contextlib import contextmanager
from copy import deepcopy
import os

from ruamel.yaml import YAML

from config import Config, CONFIG_LOCK
from app.media.recognition.configuration import (
    migrate_recognition_v3, prepare_recognition_settings_update,
    recognition_settings_version, recognition_cache_capabilities,
    recognition_v3_defaults,
)
from app.utils.cache_backend import STORE


@contextmanager
def _configuration_lock(config):
    try:
        import fcntl
    except ImportError:  # Windows 使用单字节排他文件锁。
        fcntl = None
        import msvcrt
    with CONFIG_LOCK:
        descriptor = os.open(config._config_path + ".recognition.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
            else:
                if os.fstat(descriptor).st_size == 0:
                    os.write(descriptor, b"0")
                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            else:
                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            os.close(descriptor)


def _read(config):
    with open(config._config_path, encoding="utf-8") as stream:
        value = YAML(typ="safe").load(stream)
    value = migrate_recognition_v3(value)
    from app.media.recognition.secrets import SecretManager
    value["recognition"]["providers"]["openai"].update(SecretManager().metadata())
    return value


def _public(value):
    from app.media.recognition.trace import redact
    from app.media.recognition.refresh_worker import RefreshWorker
    recognition = redact(deepcopy(value["recognition"]))
    for provider, options in recognition.get("providers", {}).items():
        if isinstance(options, dict):
            raw = value["recognition"]["providers"][provider]
            options["api_key_set"] = bool(raw.get("api_key_set"))
            for field in ("api_key", "password", "authorization", "token", "secret"):
                options.pop(field, None)
    # 不返回凭据明文、连接信息或迁移设置。
    return {"recognition": recognition, "cache": {"ttl_seconds": deepcopy(value["cache"]["ttl_seconds"])},
            "defaults": recognition_v3_defaults(),
            "version": recognition_settings_version(value),
            "capabilities": RefreshWorker(value, store=STORE).capabilities()}


def get_settings():
    config = Config()
    with _configuration_lock(config):
        return _public(_read(config))


_CREDENTIAL_FIELDS = {"secret_revision", "api_key_set", "clear_api_key", "credential_status", "credential_message"}


def save_settings(patch, expected_version, *, openai_key=None):
    config = Config()
    if not isinstance(patch, dict):
        raise ValueError("settings patch must be an object")
    patch = deepcopy(patch)
    recognition_patch = patch.get("recognition", {})
    if not isinstance(recognition_patch, dict) or not isinstance(recognition_patch.get("providers", {}), dict):
        raise ValueError("invalid recognition provider settings")
    for options in recognition_patch.get("providers", {}).values():
        if isinstance(options, dict) and set(options) & _CREDENTIAL_FIELDS:
            raise ValueError("credential control fields require credential endpoint")
        if isinstance(options, dict) and options.get("api_key") in ("", None):
            options.pop("api_key", None)
    with _configuration_lock(config):
        value = prepare_recognition_settings_update(_read(config), patch, expected_version)
        # 凭据状态只从业务数据库读取，避免把过期状态写入配置文件。
        provider = value["recognition"]["providers"]["openai"]
        for field in _CREDENTIAL_FIELDS:
            provider.pop(field, None)
        config.save_config(value)
        from app.media.recognition.refresh_worker import cancel_refreshes
        cancel_refreshes()
        if "cleanup" in (recognition_patch.get("records") or {}) or "cache_v3" in recognition_patch:
            from app.scheduler import Scheduler, restart_scheduler
            scheduler = Scheduler().SCHEDULER
            if scheduler is not None and scheduler.running:
                restart_scheduler()
        if openai_key is not None:
            _store_openai_key(openai_key, settings_saved=True)
        return _public(_read(config))


class CredentialInputError(ValueError):
    """保留接口错误码，只向用户展示中文校验提示。"""

    def __init__(self, code):
        super().__init__(code)
        self.message = {
            "invalid_credential_update": "API 密钥必须是文本，清除标记必须为布尔值。",
            "conflicting_credential_update": "清除 API 密钥时不能同时提交新密钥或修改其他设置。",
            "invalid_api_key": "API 密钥不能为空，不能包含换行符，长度不能超过 8192 个字符。",
            "invalid_probe_credential": "测试用 API 密钥必须为单行文本，长度不能超过 8192 个字符。",
            "invalid_openai_probe_options": "连接测试参数必须是对象，且只能包含支持的模型和接口设置。",
        }[code]


class CredentialWriteError(RuntimeError):
    def __init__(self, message, settings_saved=False):
        prefix = "普通设置已保存。" if settings_saved else ""
        super().__init__(prefix + message)


def _store_openai_key(value, settings_saved=False):
    from app.media.recognition.secrets import SecretManager, SecretUnavailable
    from sqlalchemy.exc import SQLAlchemyError
    manager = SecretManager()
    # 只返回预定义提示，数据库异常可能包含绑定参数。
    try:
        manager.set(value)
        if manager.get() == value.strip():
            return
    except SecretUnavailable as error:
        message = error.message
    except SQLAlchemyError:
        message = "数据库写入或回读失败，请检查数据库写权限、只读状态和剩余空间。使用 SQLite 时还需检查数据库目录的写权限。"
    except RuntimeError:
        message = "凭据存储暂不可用，请检查数据库维护状态后重试。"
    else:
        message = "数据库回读的密钥与提交值不一致，请重新读取设置后再保存。"
    raise CredentialWriteError(message, settings_saved)


def save_openai_secret(value, clear, expected_version, patch=None):
    from sqlalchemy.exc import SQLAlchemyError
    # 获取配置锁、检查版本和最终回读也可能在密钥写入流程之外失败。
    try:
        return _save_openai_secret(value, clear, expected_version, patch)
    except SQLAlchemyError as error:
        raise CredentialWriteError("无法访问凭据数据库，请检查连接和数据库读写权限。") from error
    except OSError as error:
        from app.media.recognition.secrets import file_error
        raise CredentialWriteError(file_error("读写配置文件或配置锁", error)) from error


def _save_openai_secret(value, clear, expected_version, patch):
    from app.media.recognition.secrets import SecretManager
    from app.media.recognition.configuration import recognition_settings_version, RecognitionConfigurationConflict
    if type(clear) is not bool or value is not None and not isinstance(value, str):
        raise CredentialInputError("invalid_credential_update")
    if clear and (patch is not None or value and value.strip()):
        raise CredentialInputError("conflicting_credential_update")
    if not clear:
        try:
            SecretManager.validate_value(value)
        except ValueError:
            raise CredentialInputError("invalid_api_key") from None
    if patch is not None:
        return save_settings(patch, expected_version, openai_key=value)
    config = Config()
    with _configuration_lock(config):
        current = _read(config)
        if expected_version != recognition_settings_version(current):
            raise RecognitionConfigurationConflict("识别配置已变化，请重新读取后保存")
        if clear:
            SecretManager().clear()
        else:
            _store_openai_key(value)
        return _public(_read(config))


def test_openai_connection(options=None, api_key=None, expected_version=None):
    import time
    from app.media.recognition.runtime import WorkItem, get_runtime
    from app.media.recognition.secrets import SecretManager, SecretUnavailable
    from app.media.recognition.configuration import RecognitionConfigurationError
    with _configuration_lock(Config()):
        settings = _read(Config())
        version = recognition_settings_version(settings)
        allowed = {"service_type", "extraction_mode", "base_url", "model", "temperature", "max_output_tokens", "response_format_mode", "token_parameter"}
        if options is not None and (not isinstance(options, dict) or set(options)-allowed):
            raise CredentialInputError("invalid_openai_probe_options")
        if api_key is not None and (not isinstance(api_key, str) or len(api_key) > 8192 or any(c in api_key for c in ("\r", "\n"))):
            raise CredentialInputError("invalid_probe_credential")
        tested = prepare_recognition_settings_update(settings, {"recognition": {"providers": {
            "openai": {**(options or {}), "enabled": True}}}}, expected_version if expected_version is not None else version)
        configured = tested["recognition"]["providers"]["openai"]
        provider_options = {key: configured[key] for key in allowed}
        try:
            provider_options.update(timeout=15, api_key=(api_key.strip() if api_key and api_key.strip() else SecretManager().get()))
        except SecretUnavailable as error:
            raise CredentialWriteError(error.message) from None
    # 不会暴露解析缓存、轨迹、历史记录或已保存凭据；工作边界
    # 可在识别没有时限时终止无响应的探测。
    work = get_runtime().submit("parser", WorkItem("parse", {"provider_id": "openai", "title": "Example (2020).mkv",
        "options": provider_options, "context": {"remaining_timeout_seconds": 15}}), deadline=time.monotonic()+15).result()
    parsed = work.value if work.status == "success" else None
    raw = parsed.raw_result if parsed is not None and isinstance(parsed.raw_result, dict) else {}
    from app.media.recognition.llm_usage import record_usage
    record_usage(raw.get("usage"), attempts=raw.get("attempts", []),
                 prices=settings["recognition"]["pricing"], source="probe")
    return {"status": parsed.status if parsed is not None else work.status,
            "error": parsed.error if parsed is not None else work.reason,
            "duration_ms": parsed.elapsed_ms if parsed is not None else None,
            "capabilities": {key: raw[key] for key in ("service_type", "extraction_mode", "prompt_version", "format", "token_parameter", "downgrades") if key in raw},
            "usage": raw.get("usage"), "attempts": raw.get("attempts", [])}
