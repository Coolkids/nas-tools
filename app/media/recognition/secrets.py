"""在业务数据库中使用 AES-GCM 凭据；主密钥独立保存且可恢复。"""

import base64
import hashlib
import os
import tempfile
from pathlib import Path
from Crypto.Cipher import AES
from sqlalchemy import delete, select
from app.db.models import RECOGNITIONSECRET as SecretRow
from app.media.recognition.repository import RecognitionRepository


OPENAI_SECRET = "recognition.openai.api_key"


class SecretUnavailable(ValueError):
    pass


class SecretManager:
    def __init__(self, repository=None, root=None):
        self.repository = repository or RecognitionRepository()
        if root is None:
            from config import Config
            root = Path(Config().get_config_path())
        self.root = Path(root)

    def _key(self, create=False):
        external = os.environ.get("NASTOOL_RECOGNITION_MASTER_KEY")
        if external:
            try:
                key = base64.b64decode(external, validate=True)
            except Exception:
                raise SecretUnavailable("invalid_recognition_master_key") from None
        else:
            path = self.root / ".recognition-master.key"
            if create:
                self.root.mkdir(parents=True, exist_ok=True)
                fd, temporary = tempfile.mkstemp(prefix=".recognition-key-", dir=self.root)
                try:
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(os.urandom(32))
                        stream.flush()
                        os.fsync(stream.fileno())
                    try:
                        os.link(temporary, path)
                    except FileExistsError:
                        pass
                finally:
                    os.unlink(temporary)
            try:
                if path.is_symlink() or path.stat().st_mode & 0o077:
                    raise SecretUnavailable("unsafe_recognition_master_key_permissions")
                key = path.read_bytes()
            except FileNotFoundError:
                raise SecretUnavailable("recognition_master_key_missing") from None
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
        except (SecretUnavailable, OSError) as error:
            status = str(error) if isinstance(error, SecretUnavailable) else "recognition_master_key_unreadable"
            message = "无法读取已保存的密钥。请恢复原识别主密钥，或直接输入新 API 密钥并保存。"
            if status in {"invalid_recognition_master_key", "unsafe_recognition_master_key_permissions",
                          "recognition_master_key_unreadable"}:
                message = "识别主密钥无效或无法安全读取，请检查主密钥配置和文件权限后重新保存。"
            result.update(credential_status=status, credential_message=message)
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
                key = self._key()
            except SecretUnavailable as error:
                if str(error) != "recognition_master_key_missing":
                    raise
                if session.execute(select(SecretRow.NAME).where(SecretRow.NAME != name).limit(1)).first():
                    raise
                key = self._key(create=True)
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

    def clear(self, name=OPENAI_SECRET):
        with self.repository.transaction() as (session, _state):
            session.execute(delete(SecretRow).where(SecretRow.NAME == name))
        return self.metadata(name)
