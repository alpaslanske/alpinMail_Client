import logging
import os
import re
from logging.handlers import RotatingFileHandler
from config import DATA_DIR, ensure_dirs

LOG_PATH = os.path.join(DATA_DIR, "app.log")

_REDACT_PATTERNS = [
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"(XOAUTH2\s+)[A-Za-z0-9+/=]+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"((?:password|passwd|secret|token|refresh_token|access_token|client_secret)\s*[:=]\s*['\"]?)([^'\"\s,&}]+)", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"(auth=Bearer\s+)[^\x01\s]+", re.IGNORECASE), r"\1[REDACTED]"),
]


class _RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            for pattern, repl in _REDACT_PATTERNS:
                msg = pattern.sub(repl, msg)
            record.msg = msg
            record.args = ()
        except Exception:
            pass
        return True


_CONFIGURED = False


def configure_logging(level: int = logging.INFO) -> logging.Logger:
    global _CONFIGURED
    root = logging.getLogger("alpinmail")
    if _CONFIGURED:
        return root

    ensure_dirs()
    root.setLevel(level)
    root.propagate = False

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    redactor = _RedactingFilter()

    try:
        if not os.path.exists(LOG_PATH):
            fd = os.open(LOG_PATH, os.O_WRONLY | os.O_CREAT, 0o600)
            os.close(fd)
        else:
            os.chmod(LOG_PATH, 0o600)
        fh = RotatingFileHandler(LOG_PATH, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        fh.addFilter(redactor)
        root.addHandler(fh)
    except OSError:
        pass

    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    sh.addFilter(redactor)
    root.addHandler(sh)

    _CONFIGURED = True
    return root


def get_logger(name: str) -> logging.Logger:
    configure_logging()
    if name.startswith("alpinmail"):
        return logging.getLogger(name)
    return logging.getLogger(f"alpinmail.{name}")
