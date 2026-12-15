# alpinMail - Unified Email, OpenPGP & Cloud Client
# Copyright (C) 2026 alpaslanske
# SPDX-License-Identifier: GPL-3.0-or-later
import os
import sys
from PySide6.QtWidgets import QApplication, QInputDialog, QLineEdit, QMessageBox
from PySide6.QtGui import QIcon
from config import ensure_dirs, load_settings, get_app_logo_path
from core.logging_utils import configure_logging
from core.i18n import I18nManager
from core.db_manager import DatabaseManager
from core.security import CredentialCipher
from core.oauth_motoru import OAuthEngine
from core.mail_motoru import MailEngine
from core.contacts_motoru import ContactsEngine
from core.rclone_motoru import RcloneEngine
from core.pgp_motoru import PGPEngine
from ui.main_window import MainWindow
from ui.theme import get_theme_qss

if sys.platform.startswith("linux") and os.environ.get("XDG_SESSION_TYPE") == "wayland":
    os.environ.setdefault("QT_QPA_PLATFORM", "xcb")


def _prompt_unlock_vault(cipher: CredentialCipher, i18n: I18nManager) -> bool:
    while cipher.is_locked():
        pw, ok = QInputDialog.getText(
            None,
            i18n.t("dlg_unlock_title"),
            i18n.t("dlg_unlock_prompt"),
            QLineEdit.Password,
        )
        if not ok:
            return False
        if cipher.unlock(pw):
            return True
        QMessageBox.warning(None, i18n.t("err_title"), i18n.t("dlg_unlock_wrong"))
    return True


def main():
    ensure_dirs()
    configure_logging()
    settings = load_settings()

    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(get_theme_qss(settings.get("theme", "dark")))

    logo_path = get_app_logo_path()
    if logo_path and os.path.exists(logo_path):
        app.setWindowIcon(QIcon(logo_path))

    i18n = I18nManager(lang=settings.get("language", "tr"))
    cipher = CredentialCipher()
    if cipher.is_locked():
        if not _prompt_unlock_vault(cipher, i18n):
            sys.exit(0)

    db = DatabaseManager()
    oauth_engine = OAuthEngine(db, cipher)
    pgp_engine = PGPEngine()
    mail_engine = MailEngine(db, cipher, oauth_engine=oauth_engine, pgp_engine=pgp_engine)
    contacts_engine = ContactsEngine(db, cipher, oauth_engine=oauth_engine)
    rclone_engine = RcloneEngine()

    window = MainWindow(i18n, db, cipher, oauth_engine, mail_engine, contacts_engine, rclone_engine, pgp_engine=pgp_engine)
    window.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
