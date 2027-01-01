"""在业务数据库中使用 AES-GCM 凭据；主密钥独立保存且可恢复。"""

import base64
import errno
import hashlib
import os
import stat
import tempfile
from pathlib import Path
from Crypto.Cipher import AES
from app.storage.recognition import SecretRow


OPENAI_SECRET = "recognition.openai.api_key"


class SecretUnavailable(ValueError):
    def __init__(self, code, message=None):
        super().__init__(code)
        self.message = message or {
            "recognition_master_key_missing": "缺少 .recognition-master.key，请从备份恢复原主密钥。",
            "invalid_recognition_master_key": "主密钥文件 .recognition-master.key 必须为 32 字节，请恢复原文件。",
            "recognition_secret_decryption_failed": "主密钥不匹配或已保存的凭据损坏，请恢复原主密钥或重新保存 API 密钥。",
        }.get(code, "识别主密钥不可用，请检查配置。")


def file_error(action, error):
    reasons = {
        errno.EACCES: "访问被拒绝，请检查运行用户的文件权限和目录访问权限",
        errno.EPERM: "系统禁止此操作，请检查文件属主和挂载限制",
        errno.EROFS: "挂载目录为只读，请检查 Docker 卷的读写设置",
        errno.ENOSPC: "磁盘空间或可用文件节点已耗尽",
        errno.EDQUOT: "磁盘配额已用尽",
        errno.EOPNOTSUPP: "文件系统不支持此操作，请检查挂载类型",
        errno.EXDEV: "无法跨文件系统创建硬链接",
        errno.ENOTDIR: "路径中的目录名指向了普通文件",
        errno.EIO: "存储设备读写错误",
        errno.ELOOP: "路径中存在不允许的符号链接",
        errno.ENOENT: "文件或目录不存在",
    }
    reason = reasons.get(error.errno, f"系统错误码 {error.errno}")
    return f"{action}失败：{reason}（运行用户 UID {os.geteuid()}）。"


def check_permissions(fd, repair, temporary=False):
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise SecretUnavailable("unsafe_recognition_master_key_permissions", ".recognition-master.key 必须是普通文件。")
    if info.st_size != 32:
        raise SecretUnavailable("invalid_recognition_master_key")
    if not info.st_mode & 0o077 and (not temporary or info.st_mode & stat.S_IRUSR):
        return
    label = "新建的临时主密钥文件" if temporary else ".recognition-master.key"
    detail = (f"{label}权限为 {stat.S_IMODE(info.st_mode):04o}，"
              f"文件属主 UID {info.st_uid}，运行用户 UID {os.geteuid()}。")
    advice = "请在宿主机检查挂载目录的用户映射，将文件属主设为运行用户，并设置权限为 0600。"
    if temporary:
        advice = "请检查宿主机挂载参数，确保配置目录允许创建权限为 0600 的文件。"
    if not repair:
        reason = "组用户或其他用户具有访问权限，已拒绝读取。"
    elif info.st_uid != os.geteuid():
        reason = "运行用户不是文件属主，具有写入权限也不代表可以修改权限。"
    elif info.st_nlink != 1:
        reason = "文件存在多个硬链接，无法安全地自动修改权限。"
    else:
        try:
            os.fchmod(fd, 0o600)
        except OSError as error:
            reason = file_error("将主密钥权限修改为 0600", error)
        else:
            mode = stat.S_IMODE(os.fstat(fd).st_mode)
            if mode == 0o600:
                return
            reason = f"修改权限后仍为 {mode:04o}，请检查挂载是否强制指定权限。"
    raise SecretUnavailable("unsafe_recognition_master_key_permissions", detail + reason + advice)


class SecretManager:
    def __init__(self, repository=None, root=None):
        self._repository = repository
        if root is None:
            from config import Config
            root = Path(Config().get_config_path())
        self.root = Path(root)

    @property
    def repository(self):
        if self._repository is None:
            from app.media.recognition.repository import RecognitionRepository
            self._repository = RecognitionRepository()
        return self._repository

    def _key(self, create=False, repair=False):
        external = os.environ.get("NASTOOL_RECOGNITION_MASTER_KEY")
        if external:
            try:
                key = base64.b64decode(external, validate=True)
            except ValueError:
                key = b""
            if len(key) != 32:
                raise SecretUnavailable("invalid_recognition_master_key",
                                        "环境变量 NASTOOL_RECOGNITION_MASTER_KEY 必须是 32 字节主密钥的 Base64 编码。")
            return key

        path = self.root / ".recognition-master.key"
        action = "创建主密钥配置目录"
        try:
            if create:
                self.root.mkdir(parents=True, exist_ok=True)
                action = "在配置目录创建临时主密钥文件"
                fd, temporary = tempfile.mkstemp(prefix=".recognition-key-", dir=self.root)
                try:
                    action = "写入临时主密钥文件"
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(os.urandom(32))
                        stream.flush()
                        os.fsync(stream.fileno())
                        # 临时文件通常已是 0600，避免要求容器额外具备修改权限的能力。
                        check_permissions(fd, repair=True, temporary=True)
                    action = "为 .recognition-master.key 创建硬链接"
                    try:
                        os.link(temporary, path)
                    except FileExistsError:
                        pass
                finally:
                    try:
                        os.unlink(temporary)
                    except OSError as error:
                        raise SecretUnavailable("recognition_master_key_unreadable",
                                                file_error("清理临时主密钥文件", error)) from None
            action = "检查 .recognition-master.key 文件属性"
            try:
                attributes = path.lstat()
                mode = attributes.st_mode
            except FileNotFoundError:
                raise SecretUnavailable("recognition_master_key_missing") from None
            if not stat.S_ISREG(mode):
                reason = "符号链接" if stat.S_ISLNK(mode) else "非普通文件"
                raise SecretUnavailable("unsafe_recognition_master_key_permissions",
                                        f".recognition-master.key 是{reason}，请使用原始主密钥普通文件。")
            # 检查和读取同一个文件描述符，防止路径在读取时被替换。
            action = (f"读取 .recognition-master.key（权限 {stat.S_IMODE(mode):04o}，"
                      f"文件属主 UID {attributes.st_uid}）")
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                check_permissions(fd, repair)
                key = stream.read(33)
        except OSError as error:
            raise SecretUnavailable("recognition_master_key_unreadable", file_error(action, error)) from None
        if len(key) != 32:
            raise SecretUnavailable("invalid_recognition_master_key")
        return key

    def metadata(self, name=OPENAI_SECRET):
        with self.repository.transaction(lock=False) as (session, _state):
            row = session.get(SecretRow, name)
            if row is None:
                return {"api_key_set": False, "secret_revision": "unset",
                        "credential_status": "unset", "credential_message": None}
            wire, key_id = row.CIPHERTEXT, row.KEY_ID
        # SQLite 中损坏的旧记录可能是文本，仍需允许进入设置页覆盖。
        revision = hashlib.sha256(wire).hexdigest() if isinstance(wire, bytes) else "invalid"
        result = {"api_key_set": True, "secret_revision": revision,
                  "credential_status": "ready", "credential_message": None}
        try:
            self._decrypt(name, wire, key_id)
        except SecretUnavailable as error:
            result.update(credential_status=str(error), credential_message=error.message)
        return result

    @staticmethod
    def validate_value(value):
        if not isinstance(value, str) or not value.strip() or len(value) > 8192 or any(x in value for x in ("\r", "\n")):
            raise ValueError("invalid_api_key")

    def set(self, value, name=OPENAI_SECRET):
        self.validate_value(value)
        with self.repository.transaction() as (session, _state):
            # 仅在明确写入新凭据且没有其他凭据依赖旧主密钥时，才允许补建缺失的文件。
            try:
                key = self._key(repair=True)
            except SecretUnavailable as error:
                if str(error) != "recognition_master_key_missing":
                    raise
                if session.count(SecretRow, {"name": {"$ne": name}}):
                    raise SecretUnavailable(str(error), "其他凭据仍依赖缺失的主密钥，请恢复原 .recognition-master.key。") from None
                key = self._key(create=True, repair=True)
            cipher = AES.new(key, AES.MODE_GCM, nonce=os.urandom(12))
            cipher.update(name.encode())
            encrypted, tag = cipher.encrypt_and_digest(value.strip().encode())
            row = session.get(SecretRow, name)
            if row is None:
                row = SecretRow(NAME=name)
                session.add(row)
            row.KEY_ID = hashlib.sha256(key).hexdigest()
            row.CIPHERTEXT = b"v1" + cipher.nonce + tag + encrypted
        return self.metadata(name)

    def get(self, name=OPENAI_SECRET):
        with self.repository.transaction(lock=False) as (session, _state):
            row = session.get(SecretRow, name)
            if row is None:
                return None
            wire, key_id = row.CIPHERTEXT, row.KEY_ID
        return self._decrypt(name, wire, key_id)

    def _decrypt(self, name, wire, key_id):
        key = self._key()
        try:
            if key_id != hashlib.sha256(key).hexdigest() or wire[:2] != b"v1":
                raise ValueError
            cipher = AES.new(key, AES.MODE_GCM, nonce=wire[2:14])
            cipher.update(name.encode())
            value = cipher.decrypt_and_verify(wire[30:], wire[14:30]).decode()
            self.validate_value(value)
            return value
        except Exception:
            raise SecretUnavailable("recognition_secret_decryption_failed") from None

    def verify_ciphertext(self, document):
        """离线验收只校验凭据，禁止写回明文或生成新主密钥。"""
        self._decrypt(document["name"], document["ciphertext"], document["key_id"])

    def clear(self, name=OPENAI_SECRET):
        with self.repository.transaction() as (session, _state):
            session.remove(SecretRow, {"name": name})
        return self.metadata(name)
