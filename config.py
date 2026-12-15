import os
import sys
import json
import threading
import tempfile


def get_base_dir() -> str:
    """
    Returns the portable writable root directory:
    - Linux AppImage: directory containing the .AppImage file (via $APPIMAGE)
    - PyInstaller --onefile: directory containing the .exe / binary (via sys.executable)
    - Source / dev mode: directory containing config.py
    """
    appimage_path = os.environ.get("APPIMAGE")
    if appimage_path:
        return os.path.dirname(os.path.abspath(appimage_path))
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def get_bundle_dir() -> str:
    """Returns the read-only internal bundle directory (PyInstaller _MEIPASS, AppImage $APPDIR, or BASE_DIR)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return sys._MEIPASS
    appdir = os.environ.get("APPDIR")
    if appdir:
        return os.path.join(appdir, "usr", "share", "alpinmail")
    return get_base_dir()


BASE_DIR = get_base_dir()
BUNDLE_DIR = get_bundle_dir()
DATA_DIR = os.path.join(BASE_DIR, "data")
EML_CACHE_DIR = os.path.join(DATA_DIR, "eml_cache")
BIN_DIR = os.path.join(BASE_DIR, "bin")

DB_PATH = os.path.join(DATA_DIR, "cache.db")
KEY_PATH = os.path.join(DATA_DIR, "secret.key")
SETTINGS_PATH = os.path.join(DATA_DIR, "settings.json")
RCLONE_CONF_PATH = os.path.join(DATA_DIR, "rclone.conf")
GNUPG_HOME_DIR = os.path.join(DATA_DIR, "gnupg")

_SETTINGS_LOCK = threading.RLock()
_SETTINGS_CACHE = None
_SETTINGS_MTIME = 0.0

DEFAULT_SETTINGS = {
    "language": "tr",
    "theme": "dark",
    "window_width": 1240,
    "window_height": 760,
    "window_x": None,
    "window_y": None,
    "window_maximized": False,
    "active_tab": 0,
    "mail_splitter_sizes": [200, 420, 480],
    "mail_col_widths": [110, 180, 260, 130, 45],
    "cloud_col_widths": [360, 80, 100, 150],
    "sync_interval_min": 5,
    "mail_time_filter": "30d",
    "eml_cache_max_mb": 500,
    "google_client_id": "",
    "google_client_secret": "",
    "google_client_secret_enc": "",
    "microsoft_client_id": "",
    "microsoft_tenant_id": "common",
    "imap_harvest_contacts": False,
    "allow_remote_images_senders": [],
    "master_password_enabled": False,
    "master_password_salt": "",
    "master_password_check": "",
}


def _chmod_safe(path: str, mode: int):
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def ensure_dirs():
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(EML_CACHE_DIR, exist_ok=True)
    os.makedirs(GNUPG_HOME_DIR, exist_ok=True)
    _chmod_safe(DATA_DIR, 0o700)
    _chmod_safe(EML_CACHE_DIR, 0o700)
    _chmod_safe(GNUPG_HOME_DIR, 0o700)


def _find_portable_bin(exe_name: str) -> str:
    # 1. External portable bin/ beside the .exe or .AppImage
    ext_bin = os.path.join(BIN_DIR, exe_name)
    if os.path.exists(ext_bin):
        return ext_bin
    # 2. Internal bundled bin/ inside PyInstaller _MEIPASS or AppImage
    int_bin = os.path.join(BUNDLE_DIR, "bin", exe_name)
    if os.path.exists(int_bin):
        return int_bin
    # 3. Fallback to system PATH
    return exe_name


def get_rclone_executable() -> str:
    exe_name = "rclone.exe" if os.name == "nt" else "rclone"
    return _find_portable_bin(exe_name)


def get_gpg_executable() -> str:
    exe_name = "gpg.exe" if os.name == "nt" else "gpg"
    return _find_portable_bin(exe_name)


def load_settings(force_reload: bool = False) -> dict:
    global _SETTINGS_CACHE, _SETTINGS_MTIME
    ensure_dirs()
    with _SETTINGS_LOCK:
        exists = os.path.exists(SETTINGS_PATH)
        cur_mtime = os.path.getmtime(SETTINGS_PATH) if exists else 0.0
        if not force_reload and _SETTINGS_CACHE is not None and cur_mtime == _SETTINGS_MTIME:
            return dict(_SETTINGS_CACHE)

        merged = dict(DEFAULT_SETTINGS)
        if exists:
            _chmod_safe(SETTINGS_PATH, 0o600)
            try:
                with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        merged.update(data)
            except Exception:
                pass
        _SETTINGS_CACHE = merged
        _SETTINGS_MTIME = cur_mtime
        return dict(merged)


def save_settings(settings: dict):
    global _SETTINGS_CACHE, _SETTINGS_MTIME
    ensure_dirs()
    with _SETTINGS_LOCK:
        target_dir = os.path.dirname(SETTINGS_PATH) or DATA_DIR
        os.makedirs(target_dir, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".settings_", suffix=".tmp", dir=target_dir)
        try:
            _chmod_safe(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(settings, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, SETTINGS_PATH)
            _chmod_safe(SETTINGS_PATH, 0o600)
            merged = dict(DEFAULT_SETTINGS)
            merged.update(settings)
            _SETTINGS_CACHE = merged
            _SETTINGS_MTIME = os.path.getmtime(SETTINGS_PATH)
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            raise


def get_resource_path(rel_path: str) -> str:
    """Resolves bundled read-only assets in dev mode, AppImage, and PyInstaller --onefile."""
    return os.path.join(BUNDLE_DIR, rel_path)


def get_app_logo_path() -> str:
    """Allows dropping a custom logo (data/logo.png or data/logo.svg) without rebuilding, falling back to assets/logo.png."""
    for ext in ("png", "svg", "ico"):
        user_override = os.path.join(DATA_DIR, f"logo.{ext}")
        if os.path.exists(user_override):
            return user_override
    for ext in ("png", "svg", "ico"):
        bundled = get_resource_path(os.path.join("assets", f"logo.{ext}"))
        if os.path.exists(bundled):
            return bundled
    return ""
