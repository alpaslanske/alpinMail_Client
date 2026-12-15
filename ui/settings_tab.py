import os
from typing import Optional
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QGroupBox,
    QComboBox, QLineEdit, QSpinBox, QPushButton, QLabel, QListWidget,
    QListWidgetItem, QMessageBox, QScrollArea, QCheckBox, QFileDialog,
    QTextEdit, QDialog, QInputDialog
)
from PySide6.QtCore import Qt, Signal
from core.i18n import I18nManager
from core.db_manager import DatabaseManager
from core.security import CredentialCipher
from core.oauth_motoru import OAuthEngine, validate_tenant_id
from core.mail_motoru import MailEngine
from core.pgp_motoru import PGPEngine
from core.contacts_motoru import validate_carddav_url
from core.logging_utils import LOG_PATH
from workers.contacts_worker import OAuthLoginWorker
from workers.mail_worker import AccountTestWorker, PGPKeyGenWorker
from config import load_settings, save_settings


class SettingsTab(QWidget):
    language_changed = Signal(str)
    theme_changed = Signal(str)
    accounts_updated = Signal()
    sync_interval_changed = Signal(int)

    def __init__(self, i18n: I18nManager, db: DatabaseManager, cipher: CredentialCipher,
                 oauth_engine: OAuthEngine, mail_engine: Optional[MailEngine] = None,
                 pgp_engine: PGPEngine = None, parent=None):
        super().__init__(parent)
        self.i18n = i18n
        self.db = db
        self.cipher = cipher
        self.oauth_engine = oauth_engine
        self.mail_engine = mail_engine
        self.pgp_engine = pgp_engine
        self.editing_account_id: Optional[int] = None
        self._oauth_worker: Optional[OAuthLoginWorker] = None
        self._test_worker: Optional[AccountTestWorker] = None
        self._pgp_worker: Optional[PGPKeyGenWorker] = None

        self._setup_ui()
        self.retranslate_ui()
        self._load_accounts_list()

    def _setup_ui(self):
        outer = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        container = QWidget()
        layout = QVBoxLayout(container)

        cfg = load_settings()

        lang_bar = QHBoxLayout()
        self.lbl_lang = QLabel()
        self.combo_lang = QComboBox()
        self.combo_lang.addItem("Türkçe", "tr")
        self.combo_lang.addItem("English", "en")
        self.combo_lang.setCurrentIndex(0 if self.i18n.lang == "tr" else 1)
        self.combo_lang.currentIndexChanged.connect(self._on_lang_selected)

        self.lbl_theme = QLabel()
        self.combo_theme = QComboBox()
        self.combo_theme.addItem("", "dark")
        self.combo_theme.addItem("", "gray")
        self.combo_theme.addItem("", "light")
        idx_theme = self.combo_theme.findData(cfg.get("theme", "dark"))
        self.combo_theme.setCurrentIndex(idx_theme if idx_theme >= 0 else 0)
        self.combo_theme.currentIndexChanged.connect(self._on_theme_selected)

        self.lbl_sync_interval = QLabel()
        self.combo_sync_interval = QComboBox()
        for mins in (0, 1, 3, 5, 10, 15, 30):
            self.combo_sync_interval.addItem("", mins)
        saved_mins = cfg.get("sync_interval_min", 5)
        idx_sync = self.combo_sync_interval.findData(saved_mins)
        self.combo_sync_interval.setCurrentIndex(idx_sync if idx_sync >= 0 else 3)
        self.combo_sync_interval.currentIndexChanged.connect(self._on_sync_interval_selected)

        self.chk_imap_harvest = QCheckBox()
        self.chk_imap_harvest.setChecked(cfg.get("imap_harvest_contacts", False))
        self.chk_imap_harvest.toggled.connect(self._on_imap_harvest_toggled)

        lang_bar.addWidget(self.lbl_lang)
        lang_bar.addWidget(self.combo_lang)
        lang_bar.addSpacing(16)
        lang_bar.addWidget(self.lbl_theme)
        lang_bar.addWidget(self.combo_theme)
        lang_bar.addSpacing(16)
        lang_bar.addWidget(self.lbl_sync_interval)
        lang_bar.addWidget(self.combo_sync_interval)
        lang_bar.addSpacing(16)
        lang_bar.addWidget(self.chk_imap_harvest)
        lang_bar.addStretch()
        layout.addLayout(lang_bar)

        # Vault Security & Diagnostics
        self.grp_security = QGroupBox()
        sec_lay = QHBoxLayout(self.grp_security)
        self.lbl_master_status = QLabel()
        self.btn_master_pass = QPushButton()
        self.btn_master_pass.clicked.connect(self._configure_master_password)
        self.btn_view_logs = QPushButton()
        self.btn_view_logs.clicked.connect(self._open_logs_dialog)
        sec_lay.addWidget(self.lbl_master_status, 1)
        sec_lay.addWidget(self.btn_master_pass)
        sec_lay.addWidget(self.btn_view_logs)
        layout.addWidget(self.grp_security)

        # OAuth 2.0 Client Config + One-Click Browser Sign-In
        self.grp_oauth = QGroupBox()
        oauth_form = QFormLayout(self.grp_oauth)
        self.edit_google_cid = QLineEdit(cfg.get("google_client_id", ""))
        self.edit_google_secret = QLineEdit(self.oauth_engine.get_google_client_secret(cfg))
        self.edit_google_secret.setEchoMode(QLineEdit.Password)
        self.edit_ms_cid = QLineEdit(cfg.get("microsoft_client_id", ""))
        self.edit_ms_tenant = QLineEdit(cfg.get("microsoft_tenant_id", "common"))

        self.lbl_google_cid = QLabel()
        self.lbl_google_secret = QLabel()
        self.lbl_ms_cid = QLabel()
        self.lbl_ms_tenant = QLabel()

        oauth_form.addRow(self.lbl_google_cid, self.edit_google_cid)
        oauth_form.addRow(self.lbl_google_secret, self.edit_google_secret)
        oauth_form.addRow(self.lbl_ms_cid, self.edit_ms_cid)
        oauth_form.addRow(self.lbl_ms_tenant, self.edit_ms_tenant)

        oauth_btns = QHBoxLayout()
        self.btn_save_oauth = QPushButton()
        self.btn_save_oauth.clicked.connect(self._save_oauth_config)

        self.btn_oauth_google = QPushButton()
        self.btn_oauth_google.setStyleSheet("background-color: #dc2626; color: white; font-weight: bold; padding: 6px 12px;")
        self.btn_oauth_google.clicked.connect(lambda: self._start_oauth("google"))

        self.btn_oauth_ms = QPushButton()
        self.btn_oauth_ms.setStyleSheet("background-color: #0284c7; color: white; font-weight: bold; padding: 6px 12px;")
        self.btn_oauth_ms.clicked.connect(lambda: self._start_oauth("microsoft"))

        self.lbl_oauth_status = QLabel()
        oauth_btns.addWidget(self.btn_save_oauth)
        oauth_btns.addWidget(self.btn_oauth_google)
        oauth_btns.addWidget(self.btn_oauth_ms)
        oauth_btns.addWidget(self.lbl_oauth_status, 1)
        oauth_form.addRow("", oauth_btns)
        layout.addWidget(self.grp_oauth)

        # OpenPGP End-to-End Encryption Key Management
        self.grp_pgp = QGroupBox()
        pgp_layout = QVBoxLayout(self.grp_pgp)
        pgp_top = QHBoxLayout()
        self.lbl_pgp_acc = QLabel()
        self.combo_pgp_acc = QComboBox()
        self.combo_pgp_acc.currentIndexChanged.connect(self._refresh_pgp_status)
        self.lbl_pgp_key_info = QLabel()
        pgp_top.addWidget(self.lbl_pgp_acc)
        pgp_top.addWidget(self.combo_pgp_acc, 1)
        pgp_top.addWidget(self.lbl_pgp_key_info)
        pgp_layout.addLayout(pgp_top)

        pgp_btns = QHBoxLayout()
        self.btn_pgp_gen = QPushButton()
        self.btn_pgp_gen.setStyleSheet("background-color: #059669; color: white; font-weight: bold; padding: 6px 12px;")
        self.btn_pgp_gen.clicked.connect(self._generate_pgp_key)

        self.btn_pgp_export = QPushButton()
        self.btn_pgp_export.clicked.connect(self._export_pgp_public)

        self.btn_pgp_import = QPushButton()
        self.btn_pgp_import.clicked.connect(self._import_pgp_key)

        pgp_btns.addWidget(self.btn_pgp_gen)
        pgp_btns.addWidget(self.btn_pgp_export)
        pgp_btns.addWidget(self.btn_pgp_import)
        pgp_btns.addStretch()
        pgp_layout.addLayout(pgp_btns)
        layout.addWidget(self.grp_pgp)

        # Standard IMAP / SMTP / CardDAV Account Form
        self.grp_add = QGroupBox()
        form = QFormLayout(self.grp_add)

        self.edit_label = QLineEdit()
        self.edit_full_name = QLineEdit()
        self.edit_email = QLineEdit()
        self.edit_email.textChanged.connect(self._autofill_servers)
        self.edit_pass = QLineEdit()
        self.edit_pass.setEchoMode(QLineEdit.Password)

        self.edit_imap_host = QLineEdit()
        self.spin_imap_port = QSpinBox()
        self.spin_imap_port.setRange(1, 65535)
        self.spin_imap_port.setValue(993)

        self.edit_smtp_host = QLineEdit()
        self.spin_smtp_port = QSpinBox()
        self.spin_smtp_port.setRange(1, 65535)
        self.spin_smtp_port.setValue(465)

        self.edit_carddav_url = QLineEdit()
        self.edit_carddav_pass = QLineEdit()
        self.edit_carddav_pass.setEchoMode(QLineEdit.Password)

        self.edit_signature = QTextEdit()
        self.edit_signature.setAcceptRichText(True)
        self.edit_signature.setMinimumHeight(90)
        self.edit_signature.setMaximumHeight(180)

        self.combo_color = QComboBox()
        for name, hex_code in [("Blue", "#3B82F6"), ("Emerald", "#10B981"), ("Amber", "#F59E0B"), ("Rose", "#F43F5E"), ("Purple", "#8B5CF6")]:
            self.combo_color.addItem(f"{name} ({hex_code})", hex_code)

        self.lbl_acc_name = QLabel()
        self.lbl_full_name = QLabel()
        self.lbl_email = QLabel()
        self.lbl_pass = QLabel()
        self.lbl_imap_host = QLabel()
        self.lbl_imap_port = QLabel()
        self.lbl_smtp_host = QLabel()
        self.lbl_smtp_port = QLabel()
        self.lbl_carddav_url = QLabel()
        self.lbl_carddav_pass = QLabel()
        self.lbl_signature = QLabel()
        self.lbl_color = QLabel()

        form.addRow(self.lbl_acc_name, self.edit_label)
        form.addRow(self.lbl_full_name, self.edit_full_name)
        form.addRow(self.lbl_email, self.edit_email)
        form.addRow(self.lbl_pass, self.edit_pass)
        form.addRow(self.lbl_imap_host, self.edit_imap_host)
        form.addRow(self.lbl_imap_port, self.spin_imap_port)
        form.addRow(self.lbl_smtp_host, self.edit_smtp_host)
        form.addRow(self.lbl_smtp_port, self.spin_smtp_port)
        form.addRow(self.lbl_carddav_url, self.edit_carddav_url)
        form.addRow(self.lbl_carddav_pass, self.edit_carddav_pass)
        form.addRow(self.lbl_signature, self.edit_signature)
        form.addRow(self.lbl_color, self.combo_color)

        form_btns = QHBoxLayout()
        self.btn_add = QPushButton()
        self.btn_add.setStyleSheet("background-color: #2563eb; color: white; font-weight: bold; padding: 6px 14px;")
        self.btn_add.clicked.connect(self._save_or_update_account)

        self.btn_test_conn = QPushButton()
        self.btn_test_conn.clicked.connect(self._test_connection)

        self.btn_clear_form = QPushButton()
        self.btn_clear_form.clicked.connect(self._reset_form_to_new)

        self.lbl_test_status = QLabel()
        form_btns.addWidget(self.btn_add)
        form_btns.addWidget(self.btn_test_conn)
        form_btns.addWidget(self.btn_clear_form)
        form_btns.addWidget(self.lbl_test_status, 1)
        form.addRow("", form_btns)

        layout.addWidget(self.grp_add)

        self.list_accounts = QListWidget()
        self.list_accounts.setMinimumHeight(110)
        self.list_accounts.itemClicked.connect(self._on_account_clicked)
        layout.addWidget(self.list_accounts, 1)

        self.btn_remove = QPushButton()
        self.btn_remove.clicked.connect(self._remove_account)
        layout.addWidget(self.btn_remove)

        scroll.setWidget(container)
        outer.addWidget(scroll)

    def _refresh_master_status_label(self):
        key = "master_pass_enabled" if self.cipher.is_master_password_enabled() else "master_pass_disabled"
        self.lbl_master_status.setText(self.i18n.t(key))

    def retranslate_ui(self):
        self.lbl_lang.setText(self.i18n.t("lbl_language"))
        self.lbl_theme.setText(self.i18n.t("lbl_theme"))
        self.combo_theme.setItemText(0, self.i18n.t("theme_dark"))
        self.combo_theme.setItemText(1, self.i18n.t("theme_gray"))
        self.combo_theme.setItemText(2, self.i18n.t("theme_light"))
        self.lbl_sync_interval.setText(self.i18n.t("lbl_sync_interval"))
        self.chk_imap_harvest.setText(self.i18n.t("chk_imap_harvest"))
        for i in range(self.combo_sync_interval.count()):
            mins = self.combo_sync_interval.itemData(i)
            label = self.i18n.t("sync_off") if mins == 0 else self.i18n.t("sync_every_n").format(n=mins)
            self.combo_sync_interval.setItemText(i, label)

        self.grp_security.setTitle(self.i18n.t("grp_security"))
        self.btn_master_pass.setText(self.i18n.t("btn_set_master_pass"))
        self.btn_view_logs.setText(self.i18n.t("btn_view_logs"))
        self._refresh_master_status_label()

        self.grp_oauth.setTitle(self.i18n.t("grp_oauth_clients"))
        self.lbl_google_cid.setText(self.i18n.t("lbl_google_client_id"))
        self.lbl_google_secret.setText(self.i18n.t("lbl_google_client_secret"))
        self.lbl_ms_cid.setText(self.i18n.t("lbl_ms_client_id"))
        self.lbl_ms_tenant.setText(self.i18n.t("lbl_ms_tenant_id"))
        self.btn_save_oauth.setText(self.i18n.t("btn_save_oauth_cfg"))
        self.btn_oauth_google.setText(self.i18n.t("btn_oauth_google"))
        self.btn_oauth_ms.setText(self.i18n.t("btn_oauth_microsoft"))

        self.grp_pgp.setTitle(self.i18n.t("grp_pgp"))
        self.lbl_pgp_acc.setText(self.i18n.t("lbl_pgp_account"))
        self.btn_pgp_gen.setText(self.i18n.t("btn_pgp_generate"))
        self.btn_pgp_export.setText(self.i18n.t("btn_pgp_export_pub"))
        self.btn_pgp_import.setText(self.i18n.t("btn_pgp_import_key"))
        self._refresh_pgp_status()

        self.grp_add.setTitle(self.i18n.t("grp_add_account"))
        self.lbl_acc_name.setText(self.i18n.t("lbl_acc_name"))
        self.lbl_full_name.setText(self.i18n.t("lbl_full_name"))
        self.lbl_email.setText(self.i18n.t("lbl_email"))
        if self.editing_account_id is not None:
            self.lbl_pass.setText(self.i18n.t("lbl_app_pass_edit_hint"))
            self.btn_add.setText(self.i18n.t("btn_update_account"))
        else:
            self.lbl_pass.setText(self.i18n.t("lbl_app_pass"))
            self.btn_add.setText(self.i18n.t("btn_add_account"))
        self.btn_test_conn.setText(self.i18n.t("btn_test_connection"))
        self.btn_clear_form.setText(self.i18n.t("btn_new_account_mode"))
        self.lbl_imap_host.setText(self.i18n.t("lbl_imap_host"))
        self.lbl_imap_port.setText(self.i18n.t("lbl_imap_port"))
        self.lbl_smtp_host.setText(self.i18n.t("lbl_smtp_host"))
        self.lbl_smtp_port.setText(self.i18n.t("lbl_smtp_port"))
        self.lbl_carddav_url.setText(self.i18n.t("lbl_carddav_url"))
        self.lbl_carddav_pass.setText(self.i18n.t("lbl_carddav_pass_hint" if self.editing_account_id is not None else "lbl_carddav_pass"))
        self.lbl_signature.setText(self.i18n.t("lbl_signature"))
        self.lbl_color.setText(self.i18n.t("lbl_color"))
        self.btn_remove.setText(self.i18n.t("btn_remove_account"))

    def _configure_master_password(self):
        new_pw, ok = QInputDialog.getText(
            self,
            self.i18n.t("btn_set_master_pass"),
            "New Master Password (leave blank to disable):",
            QLineEdit.Password,
        )
        if not ok:
            return
        if new_pw:
            confirm, ok2 = QInputDialog.getText(
                self,
                self.i18n.t("btn_set_master_pass"),
                "Confirm Master Password:",
                QLineEdit.Password,
            )
            if not ok2 or confirm != new_pw:
                QMessageBox.warning(self, self.i18n.t("err_title"), "Passwords do not match.")
                return
        try:
            self.cipher.set_master_password(new_pw)
            self._refresh_master_status_label()
            QMessageBox.information(self, self.i18n.t("info_title"), self.lbl_master_status.text())
        except Exception as exc:
            QMessageBox.critical(self, self.i18n.t("err_title"), str(exc))

    def _open_logs_dialog(self):
        dlg = QDialog(self)
        dlg.setWindowTitle(self.i18n.t("btn_view_logs"))
        dlg.resize(740, 460)
        lay = QVBoxLayout(dlg)
        txt = QTextEdit()
        txt.setReadOnly(True)
        txt.setStyleSheet("font-family: monospace; font-size: 12px;")
        if os.path.exists(LOG_PATH):
            try:
                with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
                    lines = f.readlines()[-400:]
                txt.setPlainText("".join(lines))
            except OSError as exc:
                txt.setPlainText(str(exc))
        else:
            txt.setPlainText("(No log entries yet.)")
        lay.addWidget(txt, 1)
        btn_ok = QPushButton("OK")
        btn_ok.clicked.connect(dlg.accept)
        lay.addWidget(btn_ok)
        dlg.exec()

    def _save_oauth_config(self):
        try:
            tenant = validate_tenant_id(self.edit_ms_tenant.text())
        except ValueError as exc:
            QMessageBox.warning(self, self.i18n.t("err_title"), str(exc))
            return
        cfg = load_settings()
        cfg["google_client_id"] = self.edit_google_cid.text().strip()
        raw_secret = self.edit_google_secret.text().strip()
        cfg["google_client_secret"] = ""
        cfg["google_client_secret_enc"] = self.cipher.encrypt_str(raw_secret) if raw_secret else ""
        cfg["microsoft_client_id"] = self.edit_ms_cid.text().strip()
        cfg["microsoft_tenant_id"] = tenant
        save_settings(cfg)
        self.lbl_oauth_status.setText("✓")

    def _start_oauth(self, provider: str):
        self._save_oauth_config()
        cfg = load_settings()
        if provider == "google" and not cfg.get("google_client_id"):
            QMessageBox.warning(self, self.i18n.t("info_title"), self.i18n.t("oauth_missing_client_id"))
            return
        if provider == "microsoft" and not cfg.get("microsoft_client_id"):
            QMessageBox.warning(self, self.i18n.t("info_title"), self.i18n.t("oauth_missing_client_id"))
            return

        if self._is_oauth_running():
            return
        self.btn_oauth_google.setEnabled(False)
        self.btn_oauth_ms.setEnabled(False)
        self.lbl_oauth_status.setText(self.i18n.t("oauth_browser_opened"))

        worker = OAuthLoginWorker(self.oauth_engine, provider)
        self._oauth_worker = worker
        worker.login_success.connect(self._on_oauth_success, Qt.QueuedConnection)
        worker.login_error.connect(self._on_oauth_error, Qt.QueuedConnection)
        worker.finished.connect(lambda w=worker: self._on_oauth_worker_finished(w), Qt.QueuedConnection)
        worker.start()

    def _is_oauth_running(self) -> bool:
        if self._oauth_worker is None:
            return False
        try:
            return self._oauth_worker.isRunning()
        except RuntimeError:
            self._oauth_worker = None
            return False

    def _on_oauth_worker_finished(self, worker: OAuthLoginWorker):
        if self._oauth_worker is worker:
            self._oauth_worker = None
        try:
            worker.deleteLater()
        except RuntimeError:
            pass

    def _on_oauth_success(self, _acc: dict):
        self.btn_oauth_google.setEnabled(True)
        self.btn_oauth_ms.setEnabled(True)
        self.lbl_oauth_status.setText(self.i18n.t("oauth_success"))
        self._load_accounts_list()
        self.accounts_updated.emit()

    def _on_oauth_error(self, err: str):
        self.btn_oauth_google.setEnabled(True)
        self.btn_oauth_ms.setEnabled(True)
        self.lbl_oauth_status.setText("")
        QMessageBox.critical(self, self.i18n.t("err_title"), err)

    def _autofill_servers(self, email_text: str):
        if self.editing_account_id is not None:
            return
        lower = email_text.strip().lower()
        if lower.endswith("@gmail.com"):
            self.edit_imap_host.setText("imap.gmail.com")
            self.spin_imap_port.setValue(993)
            self.edit_smtp_host.setText("smtp.gmail.com")
            self.spin_smtp_port.setValue(465)
        elif lower.endswith(("@outlook.com", "@hotmail.com")):
            self.edit_imap_host.setText("outlook.office365.com")
            self.spin_imap_port.setValue(993)
            self.edit_smtp_host.setText("smtp.office365.com")
            self.spin_smtp_port.setValue(587)
        elif lower.endswith("@yandex.com") or lower.endswith("@yandex.com.tr"):
            self.edit_imap_host.setText("imap.yandex.com")
            self.spin_imap_port.setValue(993)
            self.edit_smtp_host.setText("smtp.yandex.com")
            self.spin_smtp_port.setValue(465)
            if not self.edit_carddav_url.text().strip():
                self.edit_carddav_url.setText("https://carddav.yandex.com")

    def _on_imap_harvest_toggled(self, checked: bool):
        cfg = load_settings()
        cfg["imap_harvest_contacts"] = bool(checked)
        save_settings(cfg)

    def _on_sync_interval_selected(self):
        mins = self.combo_sync_interval.currentData()
        cfg = load_settings()
        cfg["sync_interval_min"] = mins
        save_settings(cfg)
        self.sync_interval_changed.emit(mins)

    def _on_lang_selected(self):
        lang_code = self.combo_lang.currentData()
        self.i18n.set_language(lang_code)
        cfg = load_settings()
        cfg["language"] = lang_code
        save_settings(cfg)
        self.language_changed.emit(lang_code)

    def set_theme_value(self, theme_code: str):
        idx = self.combo_theme.findData(theme_code)
        if idx >= 0:
            self.combo_theme.blockSignals(True)
            self.combo_theme.setCurrentIndex(idx)
            self.combo_theme.blockSignals(False)

    def _on_theme_selected(self):
        theme_code = self.combo_theme.currentData()
        cfg = load_settings()
        cfg["theme"] = theme_code
        save_settings(cfg)
        self.theme_changed.emit(theme_code)

    def _on_account_clicked(self, item: QListWidgetItem):
        acc_id = item.data(Qt.UserRole)
        acc = self.db.get_account_by_id(acc_id)
        if not acc:
            return
        self.editing_account_id = acc_id
        self.edit_label.setText(acc["display_name"])
        self.edit_full_name.setText(acc.get("sender_full_name", ""))
        self.edit_email.setText(acc["email_address"])
        self.edit_pass.clear()
        self.edit_imap_host.setText(acc["imap_host"])
        self.spin_imap_port.setValue(acc["imap_port"])
        self.edit_smtp_host.setText(acc["smtp_host"])
        self.spin_smtp_port.setValue(acc["smtp_port"])
        self.edit_carddav_url.setText(acc.get("carddav_url", ""))
        self.edit_carddav_pass.clear()
        sig_val = acc.get("signature_html", "") or ""
        sig_low = sig_val.lower()
        if any(tag in sig_low for tag in ("<html", "<body", "<p", "<div", "<span", "<br", "<table", "<b", "<i", "<u", "<font", "<img")):
            self.edit_signature.setHtml(sig_val)
        else:
            self.edit_signature.setPlainText(sig_val)
        idx = self.combo_color.findData(acc["badge_color"])
        if idx >= 0:
            self.combo_color.setCurrentIndex(idx)
        self.retranslate_ui()

    def _reset_form_to_new(self):
        self.editing_account_id = None
        self.list_accounts.clearSelection()
        self.edit_label.clear()
        self.edit_full_name.clear()
        self.edit_email.clear()
        self.edit_pass.clear()
        self.edit_imap_host.clear()
        self.spin_imap_port.setValue(993)
        self.edit_smtp_host.clear()
        self.spin_smtp_port.setValue(465)
        self.edit_carddav_url.clear()
        self.edit_carddav_pass.clear()
        self.edit_signature.clear()
        self.lbl_test_status.setText("")
        self.retranslate_ui()

    def _test_connection(self):
        if not self.mail_engine:
            return
        email = self.edit_email.text().strip()
        raw_pass = self.edit_pass.text().strip()
        imap_h = self.edit_imap_host.text().strip()
        smtp_h = self.edit_smtp_host.text().strip()
        if not raw_pass and self.editing_account_id is not None:
            acc = self.db.get_account_by_id(self.editing_account_id)
            if acc and acc.get("encrypted_pass"):
                raw_pass = self.cipher.decrypt(acc["encrypted_pass"])
        if not (email and raw_pass and imap_h and smtp_h):
            QMessageBox.warning(self, self.i18n.t("err_title"), "Fill in Email, Password, IMAP, and SMTP fields first.")
            return
        try:
            if self._test_worker is not None and self._test_worker.isRunning():
                return
        except RuntimeError:
            self._test_worker = None
        self.btn_test_conn.setEnabled(False)
        self.lbl_test_status.setText("Testing...")
        w = AccountTestWorker(
            self.mail_engine, email, raw_pass,
            imap_h, self.spin_imap_port.value(),
            smtp_h, self.spin_smtp_port.value(),
        )
        self._test_worker = w
        w.test_success.connect(self._on_test_ok)
        w.test_error.connect(self._on_test_err)
        w.finished.connect(lambda worker=w: self._clear_worker_attr("_test_worker", worker))
        w.start()

    def _on_test_ok(self, msg: str):
        self._test_worker = None
        self.btn_test_conn.setEnabled(True)
        self.lbl_test_status.setText(f"✔ {msg}")

    def _on_test_err(self, err: str):
        self._test_worker = None
        self.btn_test_conn.setEnabled(True)
        self.lbl_test_status.setText("")
        QMessageBox.critical(self, self.i18n.t("err_title"), err)

    def _save_or_update_account(self):
        label = self.edit_label.text().strip()
        full_name = self.edit_full_name.text().strip()
        email = self.edit_email.text().strip()
        raw_pass = self.edit_pass.text().strip()
        imap_h = self.edit_imap_host.text().strip()
        smtp_h = self.edit_smtp_host.text().strip()
        carddav_u = self.edit_carddav_url.text().strip()
        raw_carddav_pass = self.edit_carddav_pass.text().strip()
        raw_sig_html = self.edit_signature.toHtml()
        has_sig_content = bool(self.edit_signature.toPlainText().strip()) or ("<img" in raw_sig_html.lower())
        signature_html = raw_sig_html if has_sig_content else ""

        if not (label and email and imap_h and smtp_h):
            return

        if carddav_u:
            try:
                carddav_u = validate_carddav_url(carddav_u)
            except ValueError as exc:
                QMessageBox.warning(self, self.i18n.t("err_title"), str(exc))
                return

        try:
            enc_carddav = self.cipher.encrypt(raw_carddav_pass) if raw_carddav_pass else None
            if self.editing_account_id is not None:
                enc = self.cipher.encrypt(raw_pass) if raw_pass else None
                self.db.update_account(
                    self.editing_account_id, label, full_name, email, imap_h, self.spin_imap_port.value(),
                    smtp_h, self.spin_smtp_port.value(), self.combo_color.currentData(),
                    encrypted_pass=enc, carddav_url=carddav_u, carddav_encrypted_pass=enc_carddav,
                    signature_html=signature_html,
                )
            else:
                if not raw_pass:
                    return
                enc = self.cipher.encrypt(raw_pass)
                self.db.add_account(
                    label, full_name, email, imap_h, self.spin_imap_port.value(),
                    smtp_h, self.spin_smtp_port.value(), enc, self.combo_color.currentData(),
                    carddav_url=carddav_u, carddav_encrypted_pass=enc_carddav,
                    signature_html=signature_html,
                )
            self._reset_form_to_new()
            self._load_accounts_list()
            self.accounts_updated.emit()
        except Exception as exc:
            QMessageBox.critical(self, self.i18n.t("err_title"), str(exc))

    def _load_accounts_list(self):
        self.list_accounts.clear()
        self.combo_pgp_acc.blockSignals(True)
        self.combo_pgp_acc.clear()
        for acc in self.db.get_accounts():
            fn_part = f" [{acc['sender_full_name']}]" if acc.get("sender_full_name") else ""
            auth_tag = f" ({acc.get('auth_type', 'password')})"
            item = QListWidgetItem(f"{acc['display_name']}{fn_part} — {acc['email_address']}{auth_tag}")
            item.setData(Qt.UserRole, acc["id"])
            self.list_accounts.addItem(item)
            self.combo_pgp_acc.addItem(f"{acc['display_name']} <{acc['email_address']}>", acc["id"])
        self.combo_pgp_acc.blockSignals(False)
        self._refresh_pgp_status()

    def _refresh_pgp_status(self):
        if not hasattr(self, "lbl_pgp_key_info"):
            return
        if not self.pgp_engine or not self.pgp_engine.is_available():
            self.lbl_pgp_key_info.setText(self.i18n.t("pgp_not_installed"))
            return
        acc_id = self.combo_pgp_acc.currentData()
        acc = self.db.get_account_by_id(acc_id) if acc_id else None
        if not acc:
            self.lbl_pgp_key_info.setText("")
            return
        fp = self.pgp_engine.find_key_for_email(acc["email_address"], secret=True) or acc.get("pgp_fingerprint", "")
        if fp:
            self.lbl_pgp_key_info.setText(self.i18n.t("pgp_key_ready").format(fp=fp[-16:]))
        else:
            self.lbl_pgp_key_info.setText(self.i18n.t("pgp_no_key"))

    def _generate_pgp_key(self):
        if not self.pgp_engine or not self.pgp_engine.is_available():
            QMessageBox.warning(self, self.i18n.t("err_title"), self.i18n.t("pgp_not_installed"))
            return
        try:
            if self._pgp_worker is not None and self._pgp_worker.isRunning():
                return
        except RuntimeError:
            self._pgp_worker = None
        acc_id = self.combo_pgp_acc.currentData()
        acc = self.db.get_account_by_id(acc_id) if acc_id else None
        if not acc:
            return
        self.btn_pgp_gen.setEnabled(False)
        self.lbl_pgp_key_info.setText(self.i18n.t("pgp_generating"))
        worker = PGPKeyGenWorker(
            self.pgp_engine,
            acc["id"],
            acc.get("sender_full_name") or acc["display_name"],
            acc["email_address"],
        )
        self._pgp_worker = worker
        worker.key_generated.connect(self._on_pgp_key_generated)
        worker.key_error.connect(self._on_pgp_key_error)
        worker.finished.connect(lambda w=worker: self._clear_worker_attr("_pgp_worker", w))
        worker.start()

    def _clear_worker_attr(self, attr_name: str, worker):
        if getattr(self, attr_name, None) is worker:
            setattr(self, attr_name, None)
        try:
            worker.deleteLater()
        except RuntimeError:
            pass

    def _on_pgp_key_generated(self, acc_id: int, email_addr: str, fp: str):
        self._pgp_worker = None
        self.btn_pgp_gen.setEnabled(True)
        self.db.set_account_pgp_fingerprint(acc_id, fp)
        self.db.set_contact_pgp_fingerprint(email_addr, fp)
        self._refresh_pgp_status()
        QMessageBox.information(self, self.i18n.t("info_title"), self.i18n.t("pgp_generated").format(fp=fp))

    def _on_pgp_key_error(self, err: str):
        self._pgp_worker = None
        self.btn_pgp_gen.setEnabled(True)
        self._refresh_pgp_status()
        QMessageBox.critical(self, self.i18n.t("err_title"), err)

    def _export_pgp_public(self):
        if not self.pgp_engine or not self.pgp_engine.is_available():
            QMessageBox.warning(self, self.i18n.t("err_title"), self.i18n.t("pgp_not_installed"))
            return
        acc_id = self.combo_pgp_acc.currentData()
        acc = self.db.get_account_by_id(acc_id) if acc_id else None
        if not acc:
            return
        try:
            armored = self.pgp_engine.export_public_key(acc["email_address"])
            default_fn = f"{acc['email_address']}_public.asc"
            save_path, _ = QFileDialog.getSaveFileName(self, self.i18n.t("btn_pgp_export_pub"), default_fn, "OpenPGP Key (*.asc)")
            if save_path:
                with open(save_path, "w", encoding="utf-8") as f:
                    f.write(armored)
        except Exception as exc:
            QMessageBox.critical(self, self.i18n.t("err_title"), str(exc))

    def _import_pgp_key(self):
        if not self.pgp_engine or not self.pgp_engine.is_available():
            QMessageBox.warning(self, self.i18n.t("err_title"), self.i18n.t("pgp_not_installed"))
            return
        path, _ = QFileDialog.getOpenFileName(self, self.i18n.t("btn_pgp_import_key"), "", "OpenPGP Key (*.asc *.gpg *.pgp);;All Files (*)")
        if not path:
            return
        try:
            with open(path, "rb") as f:
                imported = self.pgp_engine.import_key_data(f.read())
            for k in imported:
                for em in k.get("emails", []):
                    self.db.set_contact_pgp_fingerprint(em, str(k["fingerprint"]))
            self._refresh_pgp_status()
            QMessageBox.information(self, self.i18n.t("info_title"), self.i18n.t("pgp_imported").format(n=len(imported)))
        except Exception as exc:
            QMessageBox.critical(self, self.i18n.t("err_title"), str(exc))

    def _remove_account(self):
        item = self.list_accounts.currentItem()
        if not item:
            return
        if QMessageBox.question(self, self.i18n.t("info_title"), self.i18n.t("confirm_delete")) != QMessageBox.Yes:
            return
        acc_id = item.data(Qt.UserRole)
        self.db.delete_account(acc_id)
        if self.editing_account_id == acc_id:
            self._reset_form_to_new()
        self._load_accounts_list()
        self.accounts_updated.emit()

    def shutdown_workers(self):
        for attr in ("_oauth_worker", "_test_worker", "_pgp_worker"):
            worker = getattr(self, attr, None)
            setattr(self, attr, None)
            if worker is None:
                continue
            try:
                if worker.isRunning():
                    worker.requestInterruption()
                    worker.quit()
                    worker.wait(1500)
                worker.deleteLater()
            except RuntimeError:
                pass
