import os
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QListWidget, QListWidgetItem,
    QStackedWidget, QLabel, QPushButton, QSystemTrayIcon, QMenu, QStyle
)
from PySide6.QtGui import QPixmap, QIcon, QAction
from PySide6.QtCore import Qt
from core.i18n import I18nManager
from core.db_manager import DatabaseManager
from core.security import CredentialCipher
from core.oauth_motoru import OAuthEngine
from core.mail_motoru import MailEngine
from core.contacts_motoru import ContactsEngine
from core.rclone_motoru import RcloneEngine
from core.pgp_motoru import PGPEngine
from ui.mail_tab import MailTab
from ui.contacts_tab import ContactsTab
from ui.cloud_tab import CloudTab
from ui.settings_tab import SettingsTab
from ui.theme import get_theme_qss
from config import load_settings, save_settings, get_app_logo_path


class MainWindow(QMainWindow):
    def __init__(self, i18n: I18nManager, db: DatabaseManager, cipher: CredentialCipher,
                 oauth_engine: OAuthEngine, mail_engine: MailEngine,
                 contacts_engine: ContactsEngine, rclone_engine: RcloneEngine, pgp_engine: PGPEngine = None):
        super().__init__()
        self.i18n = i18n
        self.db = db
        self.cipher = cipher
        self.oauth_engine = oauth_engine
        self.mail_engine = mail_engine
        self.contacts_engine = contacts_engine
        self.rclone_engine = rclone_engine
        self.pgp_engine = pgp_engine
        self.tray_icon: QSystemTrayIcon = None
        self._force_quit: bool = False

        self._setup_ui()
        self._setup_tray()
        self.retranslate_ui()
        self._restore_window_state()

    def _setup_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QHBoxLayout(central)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        sidebar_container = QWidget()
        sidebar_container.setObjectName("sidebarContainer")
        sidebar_container.setFixedWidth(165)
        sidebar_layout = QVBoxLayout(sidebar_container)
        sidebar_layout.setContentsMargins(0, 14, 0, 0)
        sidebar_layout.setSpacing(8)

        self.lbl_logo = QLabel()
        self.lbl_logo.setAlignment(Qt.AlignCenter)
        self.lbl_logo.setStyleSheet("padding: 6px; background: transparent;")
        logo_path = get_app_logo_path()
        if logo_path and os.path.exists(logo_path):
            self.setWindowIcon(QIcon(logo_path))
            pix = QPixmap(logo_path).scaled(56, 56, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self.lbl_logo.setPixmap(pix)

        self.lbl_brand = QLabel("alpinMail")
        self.lbl_brand.setObjectName("brandLabel")
        self.lbl_brand.setAlignment(Qt.AlignCenter)

        sidebar_layout.addWidget(self.lbl_logo)
        sidebar_layout.addWidget(self.lbl_brand)

        self.nav_rail = QListWidget()
        self.nav_rail.setObjectName("navRail")
        self.nav_rail.currentRowChanged.connect(self._switch_page)

        self.item_mail = QListWidgetItem()
        self.item_contacts = QListWidgetItem()
        self.item_cloud = QListWidgetItem()
        self.item_settings = QListWidgetItem()
        self.nav_rail.addItem(self.item_mail)
        self.nav_rail.addItem(self.item_contacts)
        self.nav_rail.addItem(self.item_cloud)
        self.nav_rail.addItem(self.item_settings)

        self.stack = QStackedWidget()
        self.mail_tab = MailTab(self.i18n, self.db, self.mail_engine, self.rclone_engine, contacts_engine=self.contacts_engine, pgp_engine=self.pgp_engine)
        self.contacts_tab = ContactsTab(self.i18n, self.db, self.contacts_engine, pgp_engine=self.pgp_engine, picker_mode=False)
        self.cloud_tab = CloudTab(self.i18n, self.rclone_engine, picker_mode=False)
        self.settings_tab = SettingsTab(self.i18n, self.db, self.cipher, self.oauth_engine, mail_engine=self.mail_engine, pgp_engine=self.pgp_engine)

        self.settings_tab.language_changed.connect(self._on_language_changed)
        self.settings_tab.theme_changed.connect(self._on_theme_changed)
        self.settings_tab.accounts_updated.connect(self._on_accounts_updated, Qt.QueuedConnection)
        self.settings_tab.sync_interval_changed.connect(self.mail_tab.set_sync_interval)
        self.contacts_tab.compose_to_requested.connect(self._on_compose_to_contact)
        self.mail_tab.new_messages_arrived.connect(self._notify_new_messages, Qt.QueuedConnection)

        self.stack.addWidget(self.mail_tab)
        self.stack.addWidget(self.contacts_tab)
        self.stack.addWidget(self.cloud_tab)
        self.stack.addWidget(self.settings_tab)

        self.btn_theme_toggle = QPushButton()
        self.btn_theme_toggle.setObjectName("themeToggleBtn")
        self.btn_theme_toggle.clicked.connect(self._toggle_theme_quick)

        sidebar_layout.addWidget(self.nav_rail, 1)
        sidebar_layout.addWidget(self.btn_theme_toggle)
        main_layout.addWidget(sidebar_container)
        main_layout.addWidget(self.stack, 1)

    def _setup_tray(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        logo_path = get_app_logo_path()
        if logo_path and os.path.exists(logo_path):
            icon = QIcon(logo_path)
        else:
            icon = self.style().standardIcon(QStyle.SP_MessageBoxInformation)

        self.tray_icon = QSystemTrayIcon(icon, self)
        self.tray_icon.setToolTip(self.i18n.t("app_title"))

        tray_menu = QMenu(self)
        self.act_tray_open = QAction(self.i18n.t("tray_open_app"), self)
        self.act_tray_open.triggered.connect(self._bring_to_front_mail)

        self.act_tray_exit = QAction(self.i18n.t("tray_exit_app"), self)
        self.act_tray_exit.triggered.connect(self._quit_application)

        tray_menu.addAction(self.act_tray_open)
        tray_menu.addSeparator()
        tray_menu.addAction(self.act_tray_exit)
        self.tray_icon.setContextMenu(tray_menu)

        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.messageClicked.connect(self._bring_to_front_mail)
        self.tray_icon.show()

    def _quit_application(self):
        self._force_quit = True
        self.close()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self._bring_to_front_mail()

    def _bring_to_front_mail(self):
        self.nav_rail.setCurrentRow(0)
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()

    def _notify_new_messages(self, items: list):
        if not items or not self.tray_icon or not QSystemTrayIcon.supportsMessages():
            return
        if len(items) == 1:
            item = items[0]
            title = self.i18n.t("tray_new_mail_single").format(account=item.get("account", "alpinMail"))
            sender = item.get("sender", "")
            subject = item.get("subject", "(No Subject)")
            body = f"{sender}\n{subject}" if sender else subject
        else:
            title = self.i18n.t("tray_new_mail_title").format(n=len(items))
            lines = []
            for item in items[:3]:
                sender = item.get("sender", "")
                subject = item.get("subject", "(No Subject)")
                lines.append(f"• {sender}: {subject}" if sender else f"• {subject}")
            if len(items) > 3:
                lines.append(f"+{len(items) - 3} ...")
            body = "\n".join(lines)
        self.tray_icon.showMessage(title, body, QSystemTrayIcon.Information, 6000)

    def _restore_window_state(self):
        cfg = load_settings()
        w = cfg.get("window_width", 1240)
        h = cfg.get("window_height", 760)
        self.resize(w, h)
        x = cfg.get("window_x")
        y = cfg.get("window_y")
        if x is not None and y is not None:
            self.move(x, y)
        if cfg.get("window_maximized", False):
            self.showMaximized()
        active_tab = cfg.get("active_tab", 0)
        if 0 <= active_tab < self.stack.count():
            self.nav_rail.setCurrentRow(active_tab)
        else:
            self.nav_rail.setCurrentRow(0)

    def _switch_page(self, index: int):
        if index >= 0:
            self.stack.setCurrentIndex(index)
            if index == 1:
                self.contacts_tab.reload_contacts()

    def _on_compose_to_contact(self, to_emails: str):
        self.nav_rail.setCurrentRow(0)
        self.mail_tab._open_compose(to_addr=to_emails)

    def _on_language_changed(self, _lang: str):
        self.retranslate_ui()
        self.mail_tab.retranslate_ui()
        self.contacts_tab.retranslate_ui()
        self.cloud_tab.retranslate_ui()
        self.settings_tab.retranslate_ui()

    def _toggle_theme_quick(self):
        cfg = load_settings()
        order = ("dark", "gray", "light")
        cur = cfg.get("theme", "dark")
        next_idx = (order.index(cur) + 1) % len(order) if cur in order else 0
        new_theme = order[next_idx]
        cfg["theme"] = new_theme
        save_settings(cfg)
        self.settings_tab.set_theme_value(new_theme)
        self._on_theme_changed(new_theme)

    def _on_theme_changed(self, theme_name: str):
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(get_theme_qss(theme_name))
        self.mail_tab.apply_theme(theme_name)
        self._update_theme_toggle_label(theme_name)

    def _update_theme_toggle_label(self, theme_name: str = None):
        cur = theme_name or load_settings().get("theme", "dark")
        next_key_map = {
            "dark": "btn_switch_gray",
            "gray": "btn_switch_light",
            "light": "btn_switch_dark",
        }
        self.btn_theme_toggle.setText(self.i18n.t(next_key_map.get(cur, "btn_switch_gray")))

    def _on_accounts_updated(self):
        self.mail_tab.reload_folder_tree()
        self.mail_tab.reload_message_list()
        self.mail_tab.restart_idle_listener()

    def retranslate_ui(self):
        self.setWindowTitle(self.i18n.t("app_title"))
        self.item_mail.setText(f"✉  {self.i18n.t('nav_mail')}")
        self.item_contacts.setText(f"👤  {self.i18n.t('nav_contacts')}")
        self.item_cloud.setText(f"☁  {self.i18n.t('nav_cloud')}")
        self.item_settings.setText(f"⚙  {self.i18n.t('nav_settings')}")
        self._update_theme_toggle_label()
        if self.tray_icon is not None:
            self.tray_icon.setToolTip(self.i18n.t("app_title"))
            self.act_tray_open.setText(self.i18n.t("tray_open_app"))
            self.act_tray_exit.setText(self.i18n.t("tray_exit_app"))

    def _persist_ui_state(self):
        cfg = load_settings()
        cfg["window_maximized"] = self.isMaximized()
        if not self.isMaximized():
            cfg["window_width"] = self.width()
            cfg["window_height"] = self.height()
            cfg["window_x"] = self.x()
            cfg["window_y"] = self.y()
        cfg["active_tab"] = self.nav_rail.currentRow()
        self.mail_tab.save_ui_state(cfg)
        self.cloud_tab.save_ui_state(cfg)
        save_settings(cfg)

    def closeEvent(self, event):
        self._persist_ui_state()
        if not self._force_quit and self.tray_icon is not None and self.tray_icon.isVisible():
            event.ignore()
            self.hide()
            return

        if self.tray_icon is not None:
            self.tray_icon.hide()
        self.mail_tab.shutdown_workers()
        self.contacts_tab.shutdown_workers()
        self.cloud_tab.shutdown_workers()
        self.settings_tab.shutdown_workers()
        self.db.close_all()
        super().closeEvent(event)
        app = QApplication.instance()
        if app is not None:
            app.quit()
