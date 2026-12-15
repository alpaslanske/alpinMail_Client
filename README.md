# alpinMail

Portable desktop email, OpenPGP, and `rclone`-backed cloud storage client built with PySide6.

## Features
- **Bilingual UI (Turkish / English):** Live switching via Settings (`data/settings.json`).
- **Unified Mailbox & Push Sync:** Aggregates `INBOX`, `SENT`, and `TRASH` across multiple IMAP/SMTP accounts (including Google & Microsoft OAuth 2.0 PKCE) using RFC 6154 `SPECIAL-USE` folder mapping, background `IMAP IDLE` push listeners, and local SQLite caching.
- **OpenPGP End-to-End Encryption:** Generate Ed25519/Cv25519 keypairs, import/export public keys, and send/verify RFC 3156 PGP/MIME signed or encrypted emails using portable GnuPG (`data/gnupg/`).
- **Embedded Content:** Inline CID image embedding and `.docx` content-to-HTML insertion directly in the message body.
- **Cloud Drive Integration:** Browse `rclone` remotes, upload/download files, and attach files directly from cloud drives when composing an email (`Attach from Cloud`).
- **True Portable Storage:** Stores encrypted credentials (`secret.key`), SQLite cache (`cache.db`), `.eml` cache, GnuPG keyring (`gnupg/`), and `rclone.conf` inside a `data/` directory created right beside the executable or AppImage.

---

## Portable Usage

Both the Linux AppImage and Windows `.exe` are self-contained and require no system-wide installation. On first launch, `alpinMail` automatically creates a `data/` folder in the **same directory** where the binary is located:

```text
<portable-folder>/
├── alpinMail-x86_64.AppImage   # (or alpinMail.exe on Windows)
├── data/                       # Created automatically beside the binary
│   ├── cache.db                # Local SQLite message & contact index
│   ├── eml_cache/              # Cached RFC 5322 .eml files
│   ├── gnupg/                  # Portable OpenPGP keyring
│   ├── secret.key              # Fernet encryption key for saved credentials
│   ├── settings.json           # UI, sync interval & OAuth configuration
│   └── rclone.conf             # Optional portable rclone remotes config
└── bin/                        # Optional external overrides for rclone / gpg
```

### Linux Portable (`alpinMail-x86_64.AppImage`)
1. Place `alpinMail-x86_64.AppImage` in any dedicated folder (avoid running it directly from `/tmp` if you want your `data/` folder preserved across reboots).
2. Make it executable and launch it:
   ```bash
   chmod +x alpinMail-x86_64.AppImage
   ./alpinMail-x86_64.AppImage
   ```
   *(If FUSE is unavailable in your environment, run with `APPIMAGE_EXTRACT_AND_RUN=1 ./alpinMail-x86_64.AppImage`.)*
3. **System Tray Behavior:** Clicking the window close button (`X`) minimizes `alpinMail` to the system tray so background `IMAP IDLE` notifications remain active. Right-click the tray icon and choose **Quit / Çıkış** to exit completely.
4. **Backup & Migration:** Copy the entire folder (or copy the `data/` directory alongside the AppImage) to move all accounts, cached messages, and PGP keys to another Linux machine.

### Windows Portable (`alpinMail.exe`)
1. Extract `alpinMail-windows-x86_64.zip` (or place `alpinMail.exe` into a dedicated folder such as `D:\PortableApps\alpinMail\`).
2. Double-click `alpinMail.exe` to start (no installer or registry entries are created).
3. If Windows SmartScreen prompts on an unsigned portable binary, click **More info → Run anyway**.
4. **Optional External Tools:** `rclone.exe` and `gpg.exe` are bundled inside the build when present in `bin/` at compile time; you can also drop newer `rclone.exe` or `gpg.exe` binaries into a `bin/` folder next to `alpinMail.exe` to override them without rebuilding.
5. **Backup & Migration:** Copy the `alpinMail.exe` + `data\` folder together to a USB drive or another PC.

---

## Building from Source

### 1. Run from Source (Development)
1. Create an isolated virtual environment and install dependencies:
   ```bash
   python3 -m venv .venv
   .venv/bin/python -m pip install -r requirements.txt
   ```
2. Place `rclone` / `gpg` (or `.exe` on Windows) inside `bin/` or ensure they are available in `PATH`.
3. Launch the application:
   ```bash
   .venv/bin/python main.py
   ```

### 2. Build Linux AppImage
Ensure `pyinstaller` is installed in `.venv` and `appimagetool` is available in `PATH` (or as `./appimagetool-x86_64.AppImage`), then run:
```bash
chmod +x build_appimage.sh
./build_appimage.sh
```
This outputs `./alpinMail-x86_64.AppImage` while excluding local `data/`, `.venv/`, and development scripts.

### 3. Build Windows Portable EXE
On Windows (or via GitHub Actions `.github/workflows/build-windows.yml`), run:
```bat
build_windows.bat
```
or directly via PyInstaller:
```bat
python -m PyInstaller --noconfirm --clean alpinMail.spec
```
Output is written to `dist\alpinMail.exe`.

---

## Custom Logo
- Default logo files live in `assets/` (`logo.png`, `logo.ico`, `alp-alpinmail-logo.svg`).
- To swap your own logo at runtime without rebuilding, drop `logo.png`, `logo.svg`, or `logo.ico` into `data/`.

## License
Copyright (C) 2026 alpaslanske

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version. See the [LICENSE](LICENSE) file for details.