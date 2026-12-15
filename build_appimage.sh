#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR"

APP_NAME="alpinMail"
BUILD_ROOT="$PROJECT_DIR/build_linux"
DIST_DIR="$BUILD_ROOT/dist"
WORK_DIR="$BUILD_ROOT/work"
APPDIR="$BUILD_ROOT/${APP_NAME}.AppDir"
OUT_APPIMAGE="$PROJECT_DIR/${APP_NAME}-x86_64.AppImage"

echo "=== [1/5] Checking build tools ==="
PYTHON_BIN="${PYTHON_BIN:-python3}"
if [ -x "$PROJECT_DIR/.venv/bin/python" ]; then
    PYTHON_BIN="$PROJECT_DIR/.venv/bin/python"
fi

if ! "$PYTHON_BIN" -m PyInstaller --version >/dev/null 2>&1; then
    echo "ERROR: PyInstaller is not installed in $PYTHON_BIN."
    echo "Install it inside an isolated venv: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pyinstaller"
    exit 1
fi

APPIMAGETOOL_BIN="$(command -v appimagetool || true)"
if [ -z "$APPIMAGETOOL_BIN" ] && [ -x "$PROJECT_DIR/appimagetool-x86_64.AppImage" ]; then
    APPIMAGETOOL_BIN="$PROJECT_DIR/appimagetool-x86_64.AppImage"
fi
if [ -z "$APPIMAGETOOL_BIN" ]; then
    echo "ERROR: appimagetool not found in PATH or $PROJECT_DIR/appimagetool-x86_64.AppImage"
    exit 1
fi

echo "=== [2/5] Preparing clean build workspace ==="
rm -rf "$BUILD_ROOT"
mkdir -p "$DIST_DIR" "$WORK_DIR" "$APPDIR/usr/bin" "$APPDIR/usr/share/alpinmail" "$APPDIR/usr/share/icons/hicolor/256x256/apps" "$APPDIR/usr/share/icons/hicolor/scalable/apps" "$APPDIR/usr/share/applications"

# Use absolute paths so --specpath "$BUILD_ROOT" resolves every asset and binary cleanly
ADD_DATA_ARGS=(
    --add-data "$PROJECT_DIR/assets/logo.png:assets"
    --add-data "$PROJECT_DIR/assets/logo.ico:assets"
    --add-data "$PROJECT_DIR/assets/alp-alpinmail-logo.svg:assets"
)

if [ -f "$PROJECT_DIR/bin/rclone" ]; then
    ADD_DATA_ARGS+=(--add-binary "$PROJECT_DIR/bin/rclone:bin")
fi
if [ -f "$PROJECT_DIR/bin/gpg" ]; then
    ADD_DATA_ARGS+=(--add-binary "$PROJECT_DIR/bin/gpg:bin")
fi

echo "=== [3/5] Freezing Python + PySide6 bundle with PyInstaller ==="
"$PYTHON_BIN" -m PyInstaller     --noconfirm     --clean     --onedir     --windowed     --name "$APP_NAME"     --paths "$PROJECT_DIR"     --distpath "$DIST_DIR"     --workpath "$WORK_DIR"     --specpath "$BUILD_ROOT"     --hidden-import "imap_tools"     --hidden-import "cryptography"     --hidden-import "docx"     --hidden-import "requests"     --exclude-module "tkinter"     --exclude-module "unittest"     --exclude-module "test"     --exclude-module "tests"     --exclude-module "backup_project"     "${ADD_DATA_ARGS[@]}"     "$PROJECT_DIR/main.py"

echo "=== [4/5] Assembling AppDir & AppRun ==="
cp -a "$DIST_DIR/$APP_NAME/"* "$APPDIR/usr/bin/"
cp -f "$PROJECT_DIR/assets/logo.png" "$APPDIR/alpinmail.png"
cp -f "$PROJECT_DIR/assets/logo.png" "$APPDIR/usr/share/icons/hicolor/256x256/apps/alpinmail.png"
cp -f "$PROJECT_DIR/assets/alp-alpinmail-logo.svg" "$APPDIR/usr/share/icons/hicolor/scalable/apps/alpinmail.svg" 2>/dev/null || true

cat > "$APPDIR/alpinmail.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=alpinMail
GenericName=Email & Cloud Client
Comment=Multi-account IMAP/SMTP email, OpenPGP, and Cloud Drive client
Exec=alpinMail
Icon=alpinmail
Categories=Network;Email;
Terminal=false
StartupWMClass=alpinMail
EOF
cp -f "$APPDIR/alpinmail.desktop" "$APPDIR/usr/share/applications/alpinmail.desktop"

cat > "$APPDIR/AppRun" <<'EOF'
#!/usr/bin/env bash
SELF="$(readlink -f "$0")"
HERE="${SELF%/*}"
export APPDIR="$HERE"
export PATH="${HERE}/usr/bin:${PATH}"
export QT_PLUGIN_PATH="${HERE}/usr/bin/_internal/PySide6/Qt/plugins"
export QML2_IMPORT_PATH="${HERE}/usr/bin/_internal/PySide6/Qt/qml"
if [ "${XDG_SESSION_TYPE:-}" = "wayland" ]; then
    export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-xcb}"
fi
exec "${HERE}/usr/bin/alpinMail" "$@"
EOF
chmod +x "$APPDIR/AppRun"

echo "=== [5/5] Building AppImage with appimagetool ==="
rm -f "$OUT_APPIMAGE"
ARCH=x86_64 "$APPIMAGETOOL_BIN" "$APPDIR" "$OUT_APPIMAGE"
chmod +x "$OUT_APPIMAGE"

echo "Done! Portable AppImage created at: $OUT_APPIMAGE"
echo "Note: User data (data/cache.db, secret.key, settings.json, gnupg/) is created automatically beside the .AppImage file."
