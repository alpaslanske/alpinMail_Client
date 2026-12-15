import base64
import hashlib
import os
import secrets
import tempfile
import threading
from typing import Optional
from cryptography.fernet import Fernet, InvalidToken
from config import DATA_DIR, KEY_PATH, ensure_dirs

_WRAPPED_PREFIX = b"ENC1:"


def _derive_kek(master_password: str, salt: bytes) -> bytes:
    raw = hashlib.scrypt(
        master_password.encode("utf-8"),
        salt=salt,
        n=2**15,
        r=8,
        p=1,
        maxmem=64 * 1024 * 1024,
        dklen=32,
    )
    return base64.urlsafe_b64encode(raw)


class CredentialCipher:
    def __init__(self, key_path: str = KEY_PATH):
        ensure_dirs()
        self.key_path = key_path
        self._lock = threading.RLock()
        self.key: Optional[bytes] = None
        self.fernet: Optional[Fernet] = None
        self._is_locked = False
        self._init_key_state()

    def _restrict_key_permissions(self, path: Optional[str] = None):
        try:
            os.chmod(path or self.key_path, 0o600)
        except OSError:
            pass

    def _atomic_write_key(self, raw_bytes: bytes):
        parent = os.path.dirname(self.key_path) or DATA_DIR
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".secret_", suffix=".tmp", dir=parent)
        try:
            self._restrict_key_permissions(tmp_path)
            with os.fdopen(fd, "wb") as f:
                f.write(raw_bytes)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.key_path)
            self._restrict_key_permissions(self.key_path)
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            raise

    def _init_key_state(self):
        if os.path.exists(self.key_path):
            self._restrict_key_permissions()
            with open(self.key_path, "rb") as f:
                raw = f.read().strip()
            if raw.startswith(_WRAPPED_PREFIX):
                self._is_locked = True
                self.key = None
                self.fernet = None
                return
            self.key = raw
            self.fernet = Fernet(self.key)
            self._is_locked = False
            return

        key = Fernet.generate_key()
        self._atomic_write_key(key)
        self.key = key
        self.fernet = Fernet(self.key)
        self._is_locked = False

    def is_master_password_enabled(self) -> bool:
        if not os.path.exists(self.key_path):
            return False
        with open(self.key_path, "rb") as f:
            return f.read(len(_WRAPPED_PREFIX)) == _WRAPPED_PREFIX

    def is_locked(self) -> bool:
        with self._lock:
            return self._is_locked or self.fernet is None

    def unlock(self, master_password: str) -> bool:
        with self._lock:
            if not os.path.exists(self.key_path):
                return False
            with open(self.key_path, "rb") as f:
                raw = f.read().strip()
            if not raw.startswith(_WRAPPED_PREFIX):
                self.key = raw
                self.fernet = Fernet(self.key)
                self._is_locked = False
                return True
            try:
                rest = raw[len(_WRAPPED_PREFIX):]
                salt_b64, wrapped_tok = rest.split(b":", 1)
                salt = base64.urlsafe_b64decode(salt_b64)
                kek = _derive_kek(master_password, salt)
                unwrapped_key = Fernet(kek).decrypt(wrapped_tok)
                self.key = unwrapped_key
                self.fernet = Fernet(self.key)
                self._is_locked = False
                return True
            except (InvalidToken, ValueError):
                return False

    def set_master_password(self, new_password: str):
        """Wraps the underlying Fernet data key with a scrypt-derived KEK, or unwraps if new_password is empty."""
        with self._lock:
            if self.key is None:
                raise RuntimeError("Vault is locked. Unlock before changing master password.")
            if not new_password:
                self._atomic_write_key(self.key)
                return
            salt = secrets.token_bytes(16)
            kek = _derive_kek(new_password, salt)
            wrapped = Fernet(kek).encrypt(self.key)
            payload = _WRAPPED_PREFIX + base64.urlsafe_b64encode(salt) + b":" + wrapped
            self._atomic_write_key(payload)

    def _require_unlocked(self) -> Fernet:
        if self.fernet is None:
            raise RuntimeError("Credential vault is locked.")
        return self.fernet

    def encrypt(self, plaintext: str) -> bytes:
        with self._lock:
            return self._require_unlocked().encrypt(plaintext.encode("utf-8"))

    def decrypt(self, token: bytes) -> str:
        if isinstance(token, str):
            token = token.encode("utf-8")
        with self._lock:
            return self._require_unlocked().decrypt(token).decode("utf-8")

    def encrypt_str(self, plaintext: str) -> str:
        if not plaintext:
            return ""
        return self.encrypt(plaintext).decode("ascii")

    def decrypt_str(self, token_str: str) -> str:
        if not token_str:
            return ""
        return self.decrypt(token_str.encode("ascii"))
