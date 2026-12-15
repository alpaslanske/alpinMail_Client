import datetime
import html
import os
import re
import tempfile
import time
import webbrowser
from typing import Any, Dict, List, Optional, Tuple

import requests
from PySide6.QtCore import Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QColor, QFont, QImage, QKeySequence, QShortcut, QTextDocument
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QFileDialog,
    QFormLayout, QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMenu, QMessageBox,
    QPushButton, QSplitter, QTableWidget, QTableWidgetItem, QTextBrowser, QTextEdit,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget
)

from config import load_settings, save_settings
from core.contacts_motoru import ContactsEngine
from core.db_manager import DatabaseManager
from core.html_sanitizer import sanitize_html_for_browser
from core.i18n import I18nManager
from core.mail_motoru import MailEngine
from core.pgp_motoru import PGPEngine
from core.rclone_motoru import RcloneEngine
from ui.compose_dialog import ComposeDialog
from ui.theme import is_light_surface
from workers.mail_worker import MailActionWorker, MailIdleWorker, MailReadWorker, MailSyncWorker


SORT_ROLE = Qt.UserRole + 1


class _SortableTableItem(QTableWidgetItem):
    """QTableWidgetItem supporting custom sort keys (timestamps, booleans, case-insensitive text)."""
    def __lt__(self, other: QTableWidgetItem) -> bool:
        v1 = self.data(SORT_ROLE)
        v2 = other.data(SORT_ROLE)
        if v1 is not None and v2 is not None:
            try:
                return v1 < v2
            except TypeError:
                return str(v1) < str(v2)
        return super().__lt__(other)


class SafeTextBrowser(QTextBrowser):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._remote_image_cache: Dict[str, QImage] = {}

    def set_remote_images(self, images: Dict[str, QImage]):
        self._remote_image_cache = dict(images)

    def clear_remote_images(self):
        self._remote_image_cache.clear()

    def loadResource(self, res_type: int, url: QUrl):
        if not url.isValid():
            img = QImage(1, 1, QImage.Format_ARGB32)
            img.fill(Qt.transparent)
            return img
        scheme = url.scheme().lower()
        if scheme == "cid":
            return super().loadResource(res_type, url)
        if scheme in ("http", "https") and url.toString() in self._remote_image_cache:
            return self._remote_image_cache[url.toString()]
        img = QImage(1, 1, QImage.Format_ARGB32)
        img.fill(Qt.transparent)
        return img


class _RemoteImageFetchWorker(QThread):
    images_ready = Signal(int, dict)  # (request_seq, {url: bytes})

    def __init__(self, request_seq: int, urls: List[str]):
        super().__init__()
        self.request_seq = request_seq
        self.urls = urls[:30]

    def run(self):
        fetched: Dict[str, bytes] = {}
        with requests.Session() as sess:
            for url in self.urls:
                if self.isInterruptionRequested():
                    break
                try:
                    resp = sess.get(url, timeout=8, stream=True)
                    if not resp.ok:
                        continue
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if not ctype.startswith("image/"):
                        continue
                    chunks = []
                    total = 0
                    for chunk in resp.iter_content(chunk_size=16384):
                        total += len(chunk)
                        if total > 5 * 1024 * 1024:
                            chunks = []
                            break
                        chunks.append(chunk)
                    if chunks:
                        fetched[url] = b"".join(chunks)
                except Exception:
                    continue
        if not self.isInterruptionRequested():
            self.images_ready.emit(self.request_seq, fetched)


class MailTab(QWidget):
    new_messages_arrived = Signal(list)

    def __init__(self, i18n: I18nManager, db: DatabaseManager, mail_engine: MailEngine,
                 rclone_engine: RcloneEngine, contacts_engine: ContactsEngine = None,
                 pgp_engine: PGPEngine = None, parent=None):
        super().__init__(parent)
        self.i18n = i18n
        self.db = db
        self.mail_engine = mail_engine
        self.rclone_engine = rclone_engine
        self.contacts_engine = contacts_engine
        self.pgp_engine = pgp_engine

        self.current_role_filter: Optional[str] = "INBOX"
        self.current_folder_id: Optional[int] = None
        self.selected_message_detail: Optional[Dict[str, Any]] = None
        self.selected_parsed_eml: Dict[str, Any] = {}
        self.selected_eml_attachments: Dict[str, bytes] = {}
        self.selected_raw_html: str = ""
        self._pending_pgp_keys: List[Dict[str, Any]] = []
        self._remote_images_loaded = False
        self._temp_preview_files: List[str] = []

        self._sync_worker: Optional[MailSyncWorker] = None
        self._idle_worker: Optional[MailIdleWorker] = None
        self._read_worker: Optional[MailReadWorker] = None
        self._img_worker: Optional[_RemoteImageFetchWorker] = None
        self._read_seq = 0
        self._pending_resync = False
        self._pending_idle_accounts: set = set()
        self._triggered_by_idle = False
        self._action_workers: List[QThread] = []
        self._orphaned_workers: List[QThread] = []
        self._sort_col: int = 4  # Default: Date column
        self._sort_order: Qt.SortOrder = Qt.DescendingOrder

        self.sync_timer = QTimer(self)
        self.sync_timer.timeout.connect(lambda: self.start_sync(quick_idle=False))

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self.reload_message_list)

        self._setup_ui()
        self._setup_shortcuts()
        self.retranslate_ui()
        self.reload_message_list()

        cfg = load_settings()
        self.set_sync_interval(cfg.get("sync_interval_min", 5))
        if self.db.get_accounts():
            QTimer.singleShot(400, self.restart_idle_listener)
            if cfg.get("sync_interval_min", 5) > 0:
                QTimer.singleShot(1500, lambda: self.start_sync(quick_idle=False))

    def _setup_ui(self):
        layout = QVBoxLayout(self)

        top_bar = QHBoxLayout()
        self.btn_compose = QPushButton()
        self.btn_compose.setStyleSheet("background-color: #2563eb; color: white; font-weight: bold; padding: 6px 14px;")
        self.btn_compose.clicked.connect(lambda _checked=False: self._open_compose())

        self.btn_sync = QPushButton()
        self.btn_sync.clicked.connect(lambda _checked=False: self.start_sync(quick_idle=False))

        self.combo_time_filter = QComboBox()
        for code in ("today", "7d", "30d", "90d", "all"):
            self.combo_time_filter.addItem("", code)
        saved_filter = load_settings().get("mail_time_filter", "30d")
        idx_f = self.combo_time_filter.findData(saved_filter)
        self.combo_time_filter.setCurrentIndex(idx_f if idx_f >= 0 else 2)
        self.combo_time_filter.currentIndexChanged.connect(self._on_time_filter_changed)

        self.chk_only_unread = QCheckBox()
        self.chk_only_unread.toggled.connect(self.reload_message_list)
        self.chk_only_starred = QCheckBox()
        self.chk_only_starred.toggled.connect(self.reload_message_list)
        self.chk_only_attach = QCheckBox()
        self.chk_only_attach.toggled.connect(self.reload_message_list)

        self.edit_search = QLineEdit()
        self.edit_search.textChanged.connect(self._on_search_changed)

        self.lbl_sync_status = QLabel()

        top_bar.addWidget(self.btn_compose)
        top_bar.addWidget(self.btn_sync)
        top_bar.addWidget(self.combo_time_filter)
        top_bar.addWidget(self.chk_only_unread)
        top_bar.addWidget(self.chk_only_starred)
        top_bar.addWidget(self.chk_only_attach)
        top_bar.addWidget(self.edit_search, 1)
        top_bar.addWidget(self.lbl_sync_status)
        layout.addLayout(top_bar)

        self.splitter = QSplitter(Qt.Horizontal)

        left_panel = QWidget()
        left_panel.setMaximumWidth(270)
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(4)

        self.lbl_section_unified = QLabel()
        self.lbl_section_unified.setObjectName("folderSectionHeader")
        left_layout.addWidget(self.lbl_section_unified)

        self.unified_tree = QTreeWidget()
        self.unified_tree.setHeaderHidden(True)
        self.unified_tree.setRootIsDecorated(False)
        self.unified_tree.setIndentation(8)
        self.unified_tree.setFixedHeight(190)
        self.unified_tree.itemClicked.connect(self._on_folder_clicked)
        self.unified_tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.unified_tree.customContextMenuRequested.connect(
            lambda pos: self._show_folder_context_menu(self.unified_tree, pos)
        )
        left_layout.addWidget(self.unified_tree)

        divider = QFrame()
        divider.setObjectName("folderSectionDivider")
        divider.setFrameShape(QFrame.HLine)
        left_layout.addWidget(divider)

        self.lbl_section_accounts = QLabel()
        self.lbl_section_accounts.setObjectName("folderSectionHeader")
        left_layout.addWidget(self.lbl_section_accounts)

        self.accounts_tree = QTreeWidget()
        self.accounts_tree.setHeaderHidden(True)
        self.accounts_tree.itemClicked.connect(self._on_folder_clicked)
        self.accounts_tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.accounts_tree.customContextMenuRequested.connect(
            lambda pos: self._show_folder_context_menu(self.accounts_tree, pos)
        )
        left_layout.addWidget(self.accounts_tree, 1)

        # Keep alias for backwards compatibility
        self.folder_tree = self.accounts_tree
        self.splitter.addWidget(left_panel)

        # Columns: 0 Account, 1 Star, 2 From, 3 Subject, 4 Date, 5 Att.
        self.msg_table = QTableWidget(0, 6)
        self.msg_table.setAlternatingRowColors(True)
        self.msg_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.msg_table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.msg_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.msg_table.verticalHeader().setVisible(False)
        hdr = self.msg_table.horizontalHeader()
        hdr.setSectionsClickable(True)
        hdr.setSortIndicatorShown(True)
        hdr.setSortIndicator(self._sort_col, self._sort_order)
        hdr.sortIndicatorChanged.connect(self._on_sort_indicator_changed)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.Stretch)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeToContents)
        self.msg_table.setSortingEnabled(True)
        self.msg_table.itemSelectionChanged.connect(self._on_message_selected)
        self.msg_table.cellClicked.connect(self._on_cell_clicked)
        self.msg_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.msg_table.customContextMenuRequested.connect(self._show_table_context_menu)

        center_panel = QWidget()
        center_layout = QVBoxLayout(center_panel)
        center_layout.setContentsMargins(0, 0, 0, 0)
        center_layout.setSpacing(4)

        self.lbl_active_folder = QLabel()
        self.lbl_active_folder.setObjectName("activeFolderBanner")
        center_layout.addWidget(self.lbl_active_folder)
        center_layout.addWidget(self.msg_table, 1)
        self.splitter.addWidget(center_panel)

        right_panel = QWidget()
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(4, 0, 0, 0)

        msg_actions = QHBoxLayout()
        self.btn_reply = QPushButton()
        self.btn_reply.clicked.connect(self._reply_selected)

        self.btn_reply_all = QPushButton()
        self.btn_reply_all.clicked.connect(self._reply_all_selected)

        self.btn_forward = QPushButton()
        self.btn_forward.clicked.connect(self._forward_selected)

        self.btn_star = QPushButton()
        self.btn_star.clicked.connect(self._toggle_star_selected)

        self.btn_mark_unread = QPushButton()
        self.btn_mark_unread.clicked.connect(lambda: self._bulk_set_read_state(False))

        self.btn_archive = QPushButton()
        self.btn_archive.clicked.connect(lambda: self._bulk_move_role("ARCHIVE"))

        self.btn_spam = QPushButton()
        self.btn_spam.clicked.connect(lambda: self._bulk_move_role("JUNK"))

        self.btn_delete = QPushButton()
        self.btn_delete.clicked.connect(self._bulk_delete_selected)

        self.btn_open_browser = QPushButton()
        self.btn_open_browser.clicked.connect(self._open_in_browser)

        self.btn_sender_pgp = QPushButton()
        self.btn_sender_pgp.setVisible(False)
        self.btn_sender_pgp.clicked.connect(self._inspect_sender_pgp_key)

        for b in (
            self.btn_reply, self.btn_reply_all, self.btn_forward, self.btn_star,
            self.btn_mark_unread, self.btn_archive, self.btn_spam, self.btn_delete,
            self.btn_open_browser, self.btn_sender_pgp
        ):
            msg_actions.addWidget(b)
        msg_actions.addStretch()
        right_layout.addLayout(msg_actions)

        self.header_box_frame = QWidget()
        self.header_box_frame.setObjectName("mailHeaderBox")
        header_box_layout = QHBoxLayout(self.header_box_frame)
        header_box_layout.setContentsMargins(12, 10, 14, 10)
        header_box_layout.setSpacing(12)

        self.lbl_header_box = QLabel()
        self.lbl_header_box.setWordWrap(True)
        self.lbl_header_box.setTextFormat(Qt.RichText)
        self.lbl_header_box.setStyleSheet("background: transparent; border: none; font-size: 13px;")

        self.lbl_header_pgp = QLabel()
        self.lbl_header_pgp.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.lbl_header_pgp.setStyleSheet("background: transparent; border: none;")
        self.lbl_header_pgp.setVisible(False)

        header_box_layout.addWidget(self.lbl_header_box, 1)
        header_box_layout.addWidget(self.lbl_header_pgp, 0, Qt.AlignRight | Qt.AlignVCenter)
        right_layout.addWidget(self.header_box_frame)

        # Privacy banner for blocked remote images
        self.remote_img_banner = QWidget()
        self.remote_img_banner.setObjectName("remoteImgBanner")
        self.remote_img_banner.setVisible(False)
        rem_lay = QHBoxLayout(self.remote_img_banner)
        rem_lay.setContentsMargins(8, 4, 8, 4)
        self.lbl_remote_img = QLabel()
        self.lbl_remote_img.setObjectName("remoteImgLabel")
        self.btn_load_remote = QPushButton()
        self.btn_load_remote.clicked.connect(self._load_remote_images_for_current)
        rem_lay.addWidget(self.lbl_remote_img, 1)
        rem_lay.addWidget(self.btn_load_remote)
        right_layout.addWidget(self.remote_img_banner)

        # Explicit confirmation banner for attached PGP public keys (prevents silent key poisoning)
        self.pgp_import_banner = QWidget()
        self.pgp_import_banner.setObjectName("pgpImportBanner")
        self.pgp_import_banner.setVisible(False)
        pgp_b_lay = QHBoxLayout(self.pgp_import_banner)
        pgp_b_lay.setContentsMargins(8, 4, 8, 4)
        self.lbl_attached_pgp = QLabel()
        self.lbl_attached_pgp.setObjectName("attachedPgpLabel")
        self.btn_import_attached_pgp = QPushButton()
        self.btn_import_attached_pgp.clicked.connect(self._confirm_import_attached_pgp)
        pgp_b_lay.addWidget(self.lbl_attached_pgp, 1)
        pgp_b_lay.addWidget(self.btn_import_attached_pgp)
        right_layout.addWidget(self.pgp_import_banner)

        self.viewer = SafeTextBrowser()
        self.viewer.setOpenExternalLinks(True)
        right_layout.addWidget(self.viewer, 1)

        self.att_bar = QHBoxLayout()
        self.lbl_att_title = QLabel()
        self.att_bar.addWidget(self.lbl_att_title)
        self.att_bar.addStretch()
        right_layout.addLayout(self.att_bar)

        self.splitter.addWidget(right_panel)
        cfg = load_settings()
        self.splitter.setSizes(cfg.get("mail_splitter_sizes", [200, 420, 480]))
        col_widths = cfg.get("mail_col_widths", [110, 28, 175, 250, 125, 45])
        if len(col_widths) == 5:
            col_widths = [col_widths[0], 28, col_widths[1], col_widths[2], col_widths[3], col_widths[4]]
        for idx, w in enumerate(col_widths[:6]):
            self.msg_table.setColumnWidth(idx, w)
        layout.addWidget(self.splitter, 1)

    def _setup_shortcuts(self):
        QShortcut(QKeySequence("Ctrl+N"), self).activated.connect(lambda: self._open_compose())
        QShortcut(QKeySequence("Ctrl+F"), self).activated.connect(self.edit_search.setFocus)
        QShortcut(QKeySequence("F5"), self).activated.connect(lambda: self.start_sync(quick_idle=False))
        QShortcut(QKeySequence(Qt.Key_Delete), self.msg_table).activated.connect(self._bulk_delete_selected)
        QShortcut(QKeySequence("R"), self.msg_table).activated.connect(self._reply_selected)

    def _on_search_changed(self):
        self._search_timer.start()

    def retranslate_ui(self):
        self.btn_compose.setText(self.i18n.t("btn_compose"))
        self.btn_sync.setText(self.i18n.t("btn_sync"))
        self.edit_search.setPlaceholderText(self.i18n.t("search_placeholder"))
        self.chk_only_unread.setText(self.i18n.t("chk_only_unread"))
        self.chk_only_starred.setText(self.i18n.t("chk_only_starred"))
        self.chk_only_attach.setText(self.i18n.t("chk_only_attach"))
        self.btn_reply.setText(self.i18n.t("btn_reply"))
        self.btn_reply_all.setText(self.i18n.t("btn_reply_all"))
        self.btn_forward.setText(self.i18n.t("btn_forward"))
        self.btn_star.setText(f"★ {self.i18n.t('btn_star')}")
        self.btn_mark_unread.setText(self.i18n.t("btn_mark_unread"))
        self.btn_archive.setText(self.i18n.t("btn_archive"))
        self.btn_spam.setText(self.i18n.t("btn_spam"))
        self.btn_delete.setText(self.i18n.t("btn_delete"))
        self.btn_open_browser.setText(self.i18n.t("btn_open_browser"))
        self.btn_sender_pgp.setText(f"🔑 {self.i18n.t('btn_inspect_sender_pgp')}")
        self.lbl_att_title.setText(self.i18n.t("attachments_label"))
        self.lbl_section_unified.setText(self.i18n.t("section_unified"))
        self.lbl_section_accounts.setText(self.i18n.t("section_accounts"))
        self.lbl_remote_img.setText(self.i18n.t("banner_remote_images_blocked"))
        self.btn_load_remote.setText(self.i18n.t("btn_load_remote_images"))
        self.btn_import_attached_pgp.setText(self.i18n.t("btn_import_attached_pgp"))

        filter_labels = {
            "today": self.i18n.t("filter_today"),
            "7d": self.i18n.t("filter_7d"),
            "30d": self.i18n.t("filter_30d"),
            "90d": self.i18n.t("filter_90d"),
            "all": self.i18n.t("filter_all"),
        }
        for i in range(self.combo_time_filter.count()):
            code = self.combo_time_filter.itemData(i)
            self.combo_time_filter.setItemText(i, filter_labels.get(code, code))

        self.msg_table.setHorizontalHeaderLabels([
            self.i18n.t("col_account"),
            self.i18n.t("col_star"),
            self.i18n.t("col_sender"),
            self.i18n.t("col_subject"),
            self.i18n.t("col_date"),
            self.i18n.t("col_attach"),
        ])
        self.reload_folder_tree()

    def set_sync_interval(self, minutes: int):
        self.sync_timer.stop()
        if minutes and minutes > 0:
            self.sync_timer.start(minutes * 60 * 1000)

    def _compute_min_timestamp(self) -> int:
        code = self.combo_time_filter.currentData()
        now = int(time.time())
        if code == "today":
            dt_now = datetime.datetime.now()
            start_of_day = dt_now.replace(hour=0, minute=0, second=0, microsecond=0)
            return int(start_of_day.timestamp())
        if code == "7d":
            return now - 7 * 86400
        if code == "30d":
            return now - 30 * 86400
        if code == "90d":
            return now - 90 * 86400
        return 0

    def _on_time_filter_changed(self):
        cfg = load_settings()
        cfg["mail_time_filter"] = self.combo_time_filter.currentData()
        save_settings(cfg)
        self.reload_message_list()

    def _format_folder_badge(self, label: str, count: int) -> str:
        return f"{label} ({count})" if count > 0 else label

    def reload_folder_tree(self):
        expanded_accounts = set()
        for i in range(self.accounts_tree.topLevelItemCount()):
            top_item = self.accounts_tree.topLevelItem(i)
            meta = top_item.data(0, Qt.UserRole)
            if meta and meta.get("type") == "account" and top_item.isExpanded():
                expanded_accounts.add(meta["account_id"])

        counts_summary = self.db.get_unread_counts_summary()
        by_folder = counts_summary.get("by_folder", {})
        by_role = counts_summary.get("by_role", {})
        starred_cnt = counts_summary.get("starred_count", 0)
        grouped_folders = self.db.get_all_folders_grouped()

        self.unified_tree.setUpdatesEnabled(False)
        self.accounts_tree.setUpdatesEnabled(False)
        try:
            self.unified_tree.clear()
            self.accounts_tree.clear()
            unified_to_select = None
            account_to_select = None

            unified_roles = [
                ("INBOX", self.i18n.t("unified_inbox")),
                ("STARRED", f"★ {self.i18n.t('unified_starred')}"),
                ("SENT", self.i18n.t("unified_sent")),
                ("ARCHIVE", self.i18n.t("unified_archive")),
                ("JUNK", self.i18n.t("unified_junk")),
                ("TRASH", self.i18n.t("unified_trash")),
            ]
            for role_code, label in unified_roles:
                if role_code == "INBOX":
                    badge_cnt = by_role.get("INBOX", {}).get("unread", 0)
                elif role_code == "STARRED":
                    badge_cnt = starred_cnt
                else:
                    badge_cnt = 0
                disp_label = self._format_folder_badge(label, badge_cnt)
                item = QTreeWidgetItem([disp_label])
                font = item.font(0)
                font.setBold(True)
                item.setFont(0, font)
                item.setData(0, Qt.UserRole, {"type": "unified", "role": role_code, "title": label})
                self.unified_tree.addTopLevelItem(item)
                if self.current_folder_id is None and self.current_role_filter == role_code:
                    unified_to_select = item

            for acc in self.db.get_accounts():
                acc_title = f"{acc['display_name']} ({acc['email_address']})"
                acc_item = QTreeWidgetItem([acc_title])
                acc_item.setForeground(0, QColor(acc["badge_color"]))
                acc_item.setData(0, Qt.UserRole, {"type": "account", "account_id": acc["id"]})
                for folder in grouped_folders.get(acc["id"], []):
                    fid = folder["id"]
                    f_unread = by_folder.get(fid, {}).get("unread", 0)
                    f_disp = self._format_folder_badge(folder["display_name"], f_unread)
                    f_item = QTreeWidgetItem([f_disp])
                    if f_unread > 0:
                        f_font = f_item.font(0)
                        f_font.setBold(True)
                        f_item.setFont(0, f_font)
                    full_title = f"{acc['display_name']}  /  {folder['display_name']}"
                    f_item.setData(0, Qt.UserRole, {
                        "type": "folder",
                        "folder_id": fid,
                        "account_id": acc["id"],
                        "imap_path": folder["imap_path"],
                        "canonical_role": folder.get("canonical_role", "CUSTOM"),
                        "title": full_title,
                    })
                    acc_item.addChild(f_item)
                    if self.current_folder_id == fid:
                        account_to_select = f_item
                        expanded_accounts.add(acc["id"])
                self.accounts_tree.addTopLevelItem(acc_item)
                acc_item.setExpanded(acc["id"] in expanded_accounts)

            if unified_to_select is not None:
                self.accounts_tree.clearSelection()
                self.unified_tree.setCurrentItem(unified_to_select)
                meta = unified_to_select.data(0, Qt.UserRole) or {}
                self._update_active_folder_banner(meta.get("title", ""))
            elif account_to_select is not None:
                self.unified_tree.clearSelection()
                self.accounts_tree.setCurrentItem(account_to_select)
                meta = account_to_select.data(0, Qt.UserRole) or {}
                self._update_active_folder_banner(meta.get("title", ""))
        finally:
            self.unified_tree.setUpdatesEnabled(True)
            self.accounts_tree.setUpdatesEnabled(True)

    def _update_active_folder_banner(self, title: str):
        if hasattr(self, "lbl_active_folder"):
            self.lbl_active_folder.setText(f"📂  {title}")

    def _show_folder_context_menu(self, tree: QTreeWidget, pos):
        item = tree.itemAt(pos)
        if item is None:
            return
        meta = item.data(0, Qt.UserRole)
        if not isinstance(meta, dict):
            return

        is_unified_trash = meta.get("type") == "unified" and meta.get("role") == "TRASH"
        is_account_trash = meta.get("type") == "folder" and meta.get("canonical_role") == "TRASH"
        if not (is_unified_trash or is_account_trash):
            return

        menu = QMenu(self)
        act_empty = QAction(f"🗑  {self.i18n.t('ctx_empty_trash')}", self)
        if is_unified_trash:
            act_empty.triggered.connect(lambda: self._empty_trash(folder_id=None, title=meta.get("title", "")))
        else:
            act_empty.triggered.connect(lambda: self._empty_trash(folder_id=meta["folder_id"], title=meta.get("title", "")))
        menu.addAction(act_empty)
        menu.exec(tree.viewport().mapToGlobal(pos))

    def _empty_trash(self, folder_id: Optional[int], title: str = "", skip_confirm: bool = False):
        if not skip_confirm:
            if folder_id is None:
                msg = self.i18n.t("confirm_empty_all_trash")
            else:
                msg = self.i18n.t("confirm_empty_account_trash").format(title=title)
            if QMessageBox.question(self, self.i18n.t("ctx_empty_trash"), msg) != QMessageBox.Yes:
                return

        folder_targets = self.db.empty_trash_folders(
            folder_ids=[folder_id] if folder_id is not None else None
        )
        # When emptying Unified Trash, include any active account whose TRASH folder wasn't cached yet
        if folder_id is None:
            known_acc_ids = {acc_id for acc_id, _p in folder_targets}
            for acc in self.db.get_accounts():
                if acc["id"] not in known_acc_ids:
                    folder_targets.append((int(acc["id"]), ""))

        if self.current_role_filter == "TRASH" or (folder_id is not None and self.current_folder_id == folder_id):
            self._clear_reader_pane()
        self.reload_message_list()
        self.reload_folder_tree()
        self.lbl_sync_status.setText(self.i18n.t("status_trash_emptied"))

        if folder_targets:
            action_targets = [(acc_id, imap_path, 0) for acc_id, imap_path in folder_targets]
            self._run_server_action("empty_trash", action_targets)

    def _on_folder_clicked(self, item: QTreeWidgetItem):
        meta = item.data(0, Qt.UserRole)
        if not meta:
            return
        if meta["type"] == "account":
            item.setExpanded(not item.isExpanded())
            return
        if meta["type"] == "unified":
            self.accounts_tree.clearSelection()
            self.current_role_filter = meta["role"]
            self.current_folder_id = None
        else:
            self.unified_tree.clearSelection()
            self.current_role_filter = None
            self.current_folder_id = meta["folder_id"]
        self._update_active_folder_banner(meta.get("title", item.text(0)))
        self.reload_message_list()

    def _on_sort_indicator_changed(self, logical_index: int, order: Qt.SortOrder):
        self._sort_col = logical_index
        self._sort_order = order

    def reload_message_list(self):
        prev_selected_id = self.selected_message_detail["id"] if self.selected_message_detail else None
        prev_scroll = self.msg_table.verticalScrollBar().value()

        rows = self.db.query_messages(
            role_filter=self.current_role_filter,
            folder_id=self.current_folder_id,
            search_text=self.edit_search.text(),
            min_timestamp=self._compute_min_timestamp(),
            only_unread=self.chk_only_unread.isChecked(),
            only_starred=self.chk_only_starred.isChecked(),
            only_with_attachments=self.chk_only_attach.isChecked(),
        )

        self.msg_table.blockSignals(True)
        self.msg_table.setUpdatesEnabled(False)
        self.msg_table.setSortingEnabled(False)
        try:
            self.msg_table.setRowCount(len(rows))
            bold_font = QFont()
            bold_font.setBold(True)
            star_color = QColor("#facc15")

            for r, msg in enumerate(rows):
                ts_val = int(msg["timestamp"] or 0)
                acc_label = msg["account_label"] or ""
                acc_item = _SortableTableItem(acc_label)
                acc_item.setForeground(QColor(msg["badge_color"]))
                acc_item.setData(Qt.UserRole, {
                    "id": msg["id"],
                    "account_id": msg["account_id"],
                    "imap_path": msg["imap_path"],
                    "uid": msg["uid"],
                    "is_starred": bool(msg["is_starred"]),
                    "timestamp": ts_val,
                })
                acc_item.setData(SORT_ROLE, (acc_label.lower(), ts_val))

                is_st = bool(msg["is_starred"])
                star_item = _SortableTableItem("★" if is_st else "☆")
                star_item.setTextAlignment(Qt.AlignCenter)
                star_item.setData(SORT_ROLE, (1 if is_st else 0, ts_val))
                if is_st:
                    star_item.setForeground(star_color)

                sender_display = msg["sender_name"] or msg["sender_email"] or ""
                sender_item = _SortableTableItem(sender_display)
                sender_item.setData(SORT_ROLE, (sender_display.lower(), ts_val))

                subj_text = msg["subject"] or ""
                subj_item = _SortableTableItem(subj_text)
                subj_item.setData(SORT_ROLE, (subj_text.lower(), ts_val))

                dt_str = datetime.datetime.fromtimestamp(ts_val).strftime("%d/%m/%Y %H:%M") if ts_val else ""
                date_item = _SortableTableItem(dt_str)
                date_item.setData(SORT_ROLE, ts_val)

                has_att = bool(msg["has_attachments"])
                att_item = _SortableTableItem("📎" if has_att else "")
                att_item.setData(SORT_ROLE, (1 if has_att else 0, ts_val))

                if not msg["is_read"]:
                    for cell in (acc_item, sender_item, subj_item, date_item):
                        cell.setFont(bold_font)

                self.msg_table.setItem(r, 0, acc_item)
                self.msg_table.setItem(r, 1, star_item)
                self.msg_table.setItem(r, 2, sender_item)
                self.msg_table.setItem(r, 3, subj_item)
                self.msg_table.setItem(r, 4, date_item)
                self.msg_table.setItem(r, 5, att_item)

            self.msg_table.setSortingEnabled(True)
            self.msg_table.sortItems(self._sort_col, self._sort_order)

            if prev_selected_id is not None:
                for r in range(self.msg_table.rowCount()):
                    it0 = self.msg_table.item(r, 0)
                    m0 = it0.data(Qt.UserRole) if it0 else None
                    if isinstance(m0, dict) and m0.get("id") == prev_selected_id:
                        self.msg_table.selectRow(r)
                        break
            self.msg_table.verticalScrollBar().setValue(prev_scroll)
        finally:
            self.msg_table.setUpdatesEnabled(True)
            self.msg_table.blockSignals(False)

    def _on_cell_clicked(self, row: int, col: int):
        if col != 1:
            return
        item = self.msg_table.item(row, 0)
        if not item:
            return
        meta = item.data(Qt.UserRole)
        if not isinstance(meta, dict):
            return
        new_star = not bool(meta.get("is_starred"))
        meta["is_starred"] = new_star
        item.setData(Qt.UserRole, meta)
        star_cell = self.msg_table.item(row, 1)
        if star_cell:
            self.msg_table.setSortingEnabled(False)
            star_cell.setText("★" if new_star else "☆")
            star_cell.setForeground(QColor("#facc15") if new_star else QColor("#94a3b8"))
            star_cell.setData(SORT_ROLE, (1 if new_star else 0, int(meta.get("timestamp", 0))))
            self.msg_table.setSortingEnabled(True)
        self.db.set_messages_starred_bulk([meta["id"]], new_star)
        self._run_server_action("mark_flagged", [(meta["account_id"], meta["imap_path"], meta["uid"])], flagged=new_star)
        self.reload_folder_tree()

    def _get_selected_rows_meta(self) -> List[Dict[str, Any]]:
        selected_rows = sorted({idx.row() for idx in self.msg_table.selectionModel().selectedRows()})
        metas = []
        for r in selected_rows:
            item = self.msg_table.item(r, 0)
            if item:
                meta = item.data(Qt.UserRole)
                if isinstance(meta, dict):
                    copy_m = dict(meta)
                    copy_m["row"] = r
                    metas.append(copy_m)
        return metas

    def _run_server_action(self, action_type: str, targets: List[Tuple[int, str, int]],
                           seen: bool = True, flagged: bool = True, target_role: str = ""):
        if not targets:
            return
        self._last_local_action_ts = time.time()
        worker = MailActionWorker(
            self.mail_engine, action_type, targets,
            seen=seen, flagged=flagged, target_role=target_role
        )
        worker.action_error.connect(lambda err: self.lbl_sync_status.setText(err))
        worker.finished.connect(lambda w=worker: self._cleanup_action_worker(w))
        self._action_workers.append(worker)
        worker.start()

    def _cleanup_action_worker(self, worker: QThread):
        if worker in self._action_workers:
            self._action_workers.remove(worker)
        worker.deleteLater()

    def _show_table_context_menu(self, pos):
        metas = self._get_selected_rows_meta()
        if not metas:
            return
        count = len(metas)
        menu = QMenu(self)

        act_read = QAction(self.i18n.t("ctx_mark_read").format(n=count), self)
        act_read.triggered.connect(lambda: self._bulk_set_read_state(True))
        act_unread = QAction(self.i18n.t("ctx_mark_unread").format(n=count), self)
        act_unread.triggered.connect(lambda: self._bulk_set_read_state(False))

        act_star = QAction(self.i18n.t("ctx_star").format(n=count), self)
        act_star.triggered.connect(lambda: self._bulk_set_starred(True))
        act_unstar = QAction(self.i18n.t("ctx_unstar").format(n=count), self)
        act_unstar.triggered.connect(lambda: self._bulk_set_starred(False))

        act_archive = QAction(self.i18n.t("ctx_archive").format(n=count), self)
        act_archive.triggered.connect(lambda: self._bulk_move_role("ARCHIVE"))
        act_spam = QAction(self.i18n.t("ctx_spam").format(n=count), self)
        act_spam.triggered.connect(lambda: self._bulk_move_role("JUNK"))

        act_delete = QAction(self.i18n.t("ctx_delete").format(n=count), self)
        act_delete.triggered.connect(self._bulk_delete_selected)

        menu.addAction(act_read)
        menu.addAction(act_unread)
        menu.addSeparator()
        menu.addAction(act_star)
        menu.addAction(act_unstar)
        menu.addSeparator()
        menu.addAction(act_archive)
        menu.addAction(act_spam)
        menu.addSeparator()
        menu.addAction(act_delete)
        menu.exec(self.msg_table.viewport().mapToGlobal(pos))

    def _bulk_set_read_state(self, is_read: bool):
        metas = self._get_selected_rows_meta()
        if not metas:
            return
        ids = [m["id"] for m in metas]
        self.db.set_messages_read_state_bulk(ids, is_read)
        targets: List[Tuple[int, str, int]] = []
        for m in metas:
            targets.append((m["account_id"], m["imap_path"], m["uid"]))
            r = m["row"]
            for col in (0, 2, 3, 4):
                cell = self.msg_table.item(r, col)
                if cell:
                    f = cell.font()
                    f.setBold(not is_read)
                    cell.setFont(f)
        self._run_server_action("mark_seen", targets, seen=is_read)
        self.reload_folder_tree()

    def _toggle_star_selected(self):
        metas = self._get_selected_rows_meta()
        if not metas:
            return
        any_unstarred = any(not m.get("is_starred") for m in metas)
        self._bulk_set_starred(any_unstarred)

    def _bulk_set_starred(self, is_starred: bool):
        metas = self._get_selected_rows_meta()
        if not metas:
            return
        ids = [m["id"] for m in metas]
        self.db.set_messages_starred_bulk(ids, is_starred)
        targets: List[Tuple[int, str, int]] = []
        self.msg_table.setSortingEnabled(False)
        for m in metas:
            targets.append((m["account_id"], m["imap_path"], m["uid"]))
            r = m["row"]
            item0 = self.msg_table.item(r, 0)
            if item0:
                d = item0.data(Qt.UserRole)
                if isinstance(d, dict):
                    d["is_starred"] = is_starred
                    item0.setData(Qt.UserRole, d)
            star_cell = self.msg_table.item(r, 1)
            if star_cell:
                star_cell.setText("★" if is_starred else "☆")
                star_cell.setForeground(QColor("#facc15") if is_starred else QColor("#94a3b8"))
                star_cell.setData(SORT_ROLE, (1 if is_starred else 0, int(m.get("timestamp", 0))))
        self.msg_table.setSortingEnabled(True)
        self._run_server_action("mark_flagged", targets, flagged=is_starred)
        self.reload_folder_tree()

    def _bulk_move_role(self, target_role: str):
        metas = self._get_selected_rows_meta()
        if not metas:
            return
        targets: List[Tuple[int, str, int]] = []
        for m in metas:
            dest = self.db.get_folder_by_role(m["account_id"], target_role)
            if dest:
                self.db.move_message_to_local_folder(m["id"], dest["id"])
            if int(m["uid"]) > 0:
                targets.append((m["account_id"], m["imap_path"], int(m["uid"])))
        self._clear_reader_pane()
        self.reload_message_list()
        self.reload_folder_tree()
        self._run_server_action("move_role", targets, target_role=target_role)

    def _bulk_delete_selected(self):
        metas = self._get_selected_rows_meta()
        if not metas:
            return
        targets: List[Tuple[int, str, int]] = []
        for m in metas:
            detail = self.db.get_message_detail(m["id"])
            cur_imap = detail["imap_path"] if detail else m["imap_path"]
            cur_uid = int(detail["uid"]) if detail else int(m["uid"])

            moved = self.db.move_message_to_local_trash(m["id"])
            if not moved:
                self.db.delete_message_record(m["id"])
            if cur_uid > 0:
                targets.append((m["account_id"], cur_imap, cur_uid))

        self._clear_reader_pane()
        self.reload_message_list()
        self.reload_folder_tree()
        self._run_server_action("delete", targets)

    def _clear_reader_pane(self):
        self.selected_message_detail = None
        self.selected_parsed_eml = {}
        self.selected_eml_attachments = {}
        self.selected_raw_html = ""
        self._pending_pgp_keys = []
        self._remote_images_loaded = False
        self.viewer.clear_remote_images()
        self.viewer.clear()
        self.lbl_header_box.clear()
        self.lbl_header_pgp.clear()
        self.lbl_header_pgp.setVisible(False)
        self.btn_sender_pgp.setVisible(False)
        self.remote_img_banner.setVisible(False)
        self.pgp_import_banner.setVisible(False)
        self._render_attachment_buttons()

    def _on_message_selected(self):
        metas = self._get_selected_rows_meta()
        if len(metas) != 1:
            return
        msg_id = metas[0]["id"]
        row = metas[0]["row"]
        detail = self.db.get_message_detail(msg_id)
        if not detail:
            return
        self.selected_message_detail = detail
        self._remote_images_loaded = False
        self.viewer.clear_remote_images()
        self.remote_img_banner.setVisible(False)
        self.pgp_import_banner.setVisible(False)

        # Render escaped header immediately so switching messages feels instantaneous
        self._render_header_box(detail, {})

        # Mark as read immediately
        if not detail["is_read"]:
            self.db.set_message_read_state(msg_id, True)
            for col in (0, 2, 3, 4):
                cell = self.msg_table.item(row, col)
                if cell:
                    f = cell.font()
                    f.setBold(False)
                    cell.setFont(f)
            self._run_server_action("mark_seen", [(detail["account_id"], detail["imap_path"], detail["uid"])], seen=True)
            self.reload_folder_tree()

        # Fast path: if already parsed in memory LRU cache, render immediately with zero thread overhead
        self._read_seq += 1
        seq = self._read_seq
        old_read = self._read_worker
        self._read_worker = None
        if old_read is not None:
            self._detach_and_stop_thread(old_read)

        eml_rel = detail.get("eml_rel_path") or ""
        sender_em = detail.get("sender_email") or ""
        cached_eml = self.mail_engine.get_cached_eml_if_ready(eml_rel, expected_sender=sender_em, allow_remote_images=False)
        if cached_eml is not None:
            has_sender_key = bool(
                self.pgp_engine
                and self.pgp_engine.is_available()
                and self.pgp_engine.find_key_for_email(sender_em, secret=False)
            )
            self._on_eml_read_ready(seq, cached_eml, has_sender_key)
            return

        # Cache miss: load + decrypt/verify .eml asynchronously off the UI thread
        worker = MailReadWorker(
            self.mail_engine,
            self.pgp_engine,
            request_seq=seq,
            eml_rel_path=eml_rel,
            sender_email=sender_em,
            allow_remote_images=False,
        )
        self._read_worker = worker
        worker.read_ready.connect(self._on_eml_read_ready, Qt.QueuedConnection)
        worker.read_error.connect(self._on_eml_read_error, Qt.QueuedConnection)
        worker.finished.connect(lambda w=worker: self._on_read_worker_finished(w), Qt.QueuedConnection)
        worker.start()

    def _on_read_worker_finished(self, worker: QThread):
        if self._read_worker is worker:
            self._read_worker = None
        try:
            worker.deleteLater()
        except RuntimeError:
            pass

    def _render_header_box(self, detail: Dict[str, Any], pgp_st: Dict[str, str]):
        is_enc = pgp_st.get("encrypted") == "yes"
        is_signed = pgp_st.get("signed") == "yes"
        is_sig_valid = pgp_st.get("valid") == "yes"
        is_mismatch = pgp_st.get("sender_mismatch") == "yes"

        pgp_text_badges = []
        pgp_icon_cells = []

        if is_enc:
            pgp_text_badges.append(
                f"<span style='background:#065f46;color:#a7f3d0;padding:2px 7px;border-radius:4px;font-size:11px;font-weight:bold;'>"
                f"{html.escape(self.i18n.t('pgp_badge_encrypted'))}</span>"
            )
            pgp_icon_cells.append(
                "<td align='center' valign='middle' style='padding: 0 4px; font-size: 28pt; line-height: 1.0; color: #34d399;'>🔒</td>"
            )

        if is_signed:
            if is_sig_valid and is_mismatch:
                signer_safe = html.escape(pgp_st.get("signer") or "")
                pgp_text_badges.append(
                    f"<span style='background:#9a3412;color:#fed7aa;padding:2px 7px;border-radius:4px;font-size:11px;font-weight:bold;'>"
                    f"{html.escape(self.i18n.t('pgp_badge_sender_mismatch')).format(signer=signer_safe)}</span>"
                )
                pgp_icon_cells.append(
                    "<td align='center' valign='middle' style='padding: 0 4px; font-size: 28pt; line-height: 1.0; color: #fb923c;'>⚠</td>"
                )
            elif is_sig_valid:
                signer_safe = html.escape(pgp_st.get("signer") or detail.get("sender_email", ""))
                pgp_text_badges.append(
                    f"<span style='background:#1e3a8a;color:#bfdbfe;padding:2px 7px;border-radius:4px;font-size:11px;font-weight:bold;'>"
                    f"{html.escape(self.i18n.t('pgp_badge_signed_ok')).format(signer=signer_safe)}</span>"
                )
                pgp_icon_cells.append(
                    "<td align='center' valign='middle' style='padding: 0 4px; font-size: 28pt; line-height: 1.0; color: #60a5fa;'>✔</td>"
                )
            else:
                pgp_text_badges.append(
                    f"<span style='background:#7f1d1d;color:#fecaca;padding:2px 7px;border-radius:4px;font-size:11px;font-weight:bold;'>"
                    f"{html.escape(self.i18n.t('pgp_badge_signed_warn'))}</span>"
                )
                pgp_icon_cells.append(
                    "<td align='center' valign='middle' style='padding: 0 4px; font-size: 28pt; line-height: 1.0; color: #f87171;'>⚠</td>"
                )

        pgp_text_row = ("<div style='margin-top: 5px;'>" + " &nbsp; ".join(pgp_text_badges) + "</div>") if pgp_text_badges else ""

        subj_safe = html.escape(detail.get("subject") or "(No Subject)")
        sname_safe = html.escape(detail.get("sender_name") or "")
        semail_safe = html.escape(detail.get("sender_email") or "")
        alabel_safe = html.escape(detail.get("account_label") or "")
        aemail_safe = html.escape(detail.get("account_email") or "")

        is_light = is_light_surface(load_settings().get("theme", "dark"))
        c_title = "#0f172a" if is_light else "#f8fafc"
        c_sender = "#334155" if is_light else "#cbd5e1"
        c_acc = "#64748b" if is_light else "#94a3b8"

        self.lbl_header_box.setText(
            f"<div style='color: {c_title};'>"
            f"<span style='font-size: 14px; font-weight: bold;'>{subj_safe}</span><br>"
            f"<span style='color: {c_sender};'>{html.escape(self.i18n.t('col_sender'))}: {sname_safe} &lt;{semail_safe}&gt;</span><br>"
            f"<span style='color: {c_acc};'>{html.escape(self.i18n.t('col_account'))}: {alabel_safe} ({aemail_safe})</span>"
            f"{pgp_text_row}"
            f"</div>"
        )

        if pgp_icon_cells:
            self.lbl_header_pgp.setText(f"<table cellspacing='0' cellpadding='0'><tr>{''.join(pgp_icon_cells)}</tr></table>")
            self.lbl_header_pgp.setVisible(True)
        else:
            self.lbl_header_pgp.clear()
            self.lbl_header_pgp.setVisible(False)

    def _on_eml_read_ready(self, seq: int, parsed_eml: Dict[str, Any], has_sender_key: bool):
        if seq != self._read_seq or not self.selected_message_detail:
            return
        self.selected_parsed_eml = parsed_eml
        pgp_st = parsed_eml.get("pgp_status", {})
        self._render_header_box(self.selected_message_detail, pgp_st)
        self.btn_sender_pgp.setVisible(has_sender_key or pgp_st.get("signed") == "yes")

        self.selected_eml_attachments = parsed_eml.get("attachments", {})
        self.selected_raw_html = parsed_eml.get("raw_html", "")

        doc = self.viewer.document()
        for cid, (_, raw_bytes) in parsed_eml.get("inline_cids", {}).items():
            img = QImage.fromData(raw_bytes)
            if not img.isNull():
                doc.addResource(QTextDocument.ImageResource, QUrl(f"cid:{cid}"), img)

        self.viewer.setHtml(parsed_eml.get("html", ""))
        self.remote_img_banner.setVisible(bool(parsed_eml.get("has_blocked_remote_images")))

        self._pending_pgp_keys = parsed_eml.get("attached_pgp_keys", [])
        if self._pending_pgp_keys:
            first_k = self._pending_pgp_keys[0]
            fpr_short = str(first_k.get("fingerprint", ""))[-16:]
            self.lbl_attached_pgp.setText(
                self.i18n.t("banner_attached_pgp").format(uid=first_k.get("uid", ""), fpr=fpr_short)
            )
            self.pgp_import_banner.setVisible(True)
        else:
            self.pgp_import_banner.setVisible(False)

        self._render_attachment_buttons()

    def _on_eml_read_error(self, seq: int, err: str):
        if seq != self._read_seq:
            return
        self.viewer.setHtml(f"<p style='color:#f87171;'>{html.escape(err)}</p>")

    def _load_remote_images_for_current(self):
        if not self.selected_raw_html:
            return
        from core.html_sanitizer import sanitize_html_for_qt as _san
        safe_html, _ = _san(self.selected_raw_html, allow_remote_images=True)
        img_urls = sorted(set(re.findall(r'<img\b[^>]*\bsrc="(https?://[^"]+)"', safe_html, flags=re.IGNORECASE)))
        self._remote_images_loaded = True
        self.remote_img_banner.setVisible(False)
        if not img_urls:
            self.viewer.setHtml(safe_html)
            return
        self._pending_remote_html = safe_html
        old_img = self._img_worker
        self._img_worker = None
        if old_img is not None:
            self._detach_and_stop_thread(old_img)
        worker = _RemoteImageFetchWorker(self._read_seq, img_urls)
        self._img_worker = worker
        worker.images_ready.connect(self._on_remote_images_fetched, Qt.QueuedConnection)
        worker.finished.connect(lambda w=worker: self._on_img_worker_finished(w), Qt.QueuedConnection)
        worker.start()

    def _on_img_worker_finished(self, worker: QThread):
        if self._img_worker is worker:
            self._img_worker = None
        try:
            worker.deleteLater()
        except RuntimeError:
            pass

    def _on_remote_images_fetched(self, seq: int, url_bytes: Dict[str, bytes]):
        if seq != self._read_seq:
            return
        qimages: Dict[str, QImage] = {}
        doc = self.viewer.document()
        for url, raw in url_bytes.items():
            img = QImage.fromData(raw)
            if not img.isNull():
                qimages[url] = img
                doc.addResource(QTextDocument.ImageResource, QUrl(url), img)
        self.viewer.set_remote_images(qimages)
        self.viewer.setHtml(getattr(self, "_pending_remote_html", ""))

    def _confirm_import_attached_pgp(self):
        if not self._pending_pgp_keys or not self.pgp_engine:
            return
        lines = []
        for k in self._pending_pgp_keys:
            fpr = str(k.get("fingerprint", ""))
            grouped = " ".join(fpr[i:i + 4] for i in range(0, len(fpr), 4))
            lines.append(f"{k.get('uid', '')}\nFingerprint: {grouped}")
        prompt = "\n\n".join(lines)
        if QMessageBox.question(
            self,
            self.i18n.t("btn_import_attached_pgp"),
            f"{prompt}\n\nImport this OpenPGP key into your keyring?"
        ) != QMessageBox.Yes:
            return
        try:
            count = 0
            for k in self._pending_pgp_keys:
                imported = self.pgp_engine.import_key_data(k["key_bytes"])
                for imp in imported:
                    count += 1
                    for em in imp.get("emails", []):
                        self.db.set_contact_pgp_fingerprint(em, str(imp["fingerprint"]))
            self.pgp_import_banner.setVisible(False)
            self.lbl_sync_status.setText(self.i18n.t("pgp_imported").format(n=count))
        except Exception as exc:
            QMessageBox.critical(self, self.i18n.t("err_title"), str(exc))

    def _render_attachment_buttons(self):
        while self.att_bar.count() > 2:
            item = self.att_bar.takeAt(1)
            if item.widget():
                item.widget().deleteLater()

        for filename, payload in self.selected_eml_attachments.items():
            size_kb = len(payload) / 1024.0
            btn = QPushButton(f"💾 {filename} ({size_kb:.1f} KB)")
            btn.clicked.connect(lambda checked=False, fn=filename, data=payload: self._save_attachment(fn, data))
            self.att_bar.insertWidget(1, btn)

    def _save_attachment(self, filename: str, data: bytes):
        safe_fn = os.path.basename(filename.replace("\\", "/")) or "attachment.bin"
        save_path, _ = QFileDialog.getSaveFileName(self, self.i18n.t("btn_save_attachment"), safe_fn)
        if save_path:
            with open(save_path, "wb") as f:
                f.write(data)

    def restart_idle_listener(self):
        self._idle_generation = getattr(self, "_idle_generation", 0) + 1
        gen = self._idle_generation
        if self._idle_worker is not None:
            old_worker = self._idle_worker
            self._idle_worker = None
            try:
                old_worker.activity_detected.disconnect()
            except (RuntimeError, TypeError):
                pass
            self._detach_and_stop_thread(old_worker)
        if not self.db.get_accounts():
            return
        worker = MailIdleWorker(self.db, self.mail_engine)
        self._idle_worker = worker
        worker.activity_detected.connect(
            lambda acc_id, g=gen: self._on_idle_activity(acc_id, g),
            Qt.QueuedConnection
        )
        worker.start()

    @staticmethod
    def _is_worker_running(worker: Optional[QThread]) -> bool:
        if worker is None:
            return False
        try:
            return worker.isRunning()
        except RuntimeError:
            return False

    def _on_idle_activity(self, account_id: int, gen: int = 0):
        if gen and gen != getattr(self, "_idle_generation", 0):
            return
        if time.time() - getattr(self, "_last_local_action_ts", 0.0) < 2.5:
            return
        self._triggered_by_idle = True
        if self._is_worker_running(self._sync_worker):
            self._pending_resync = True
            self._pending_idle_accounts.add(account_id)
            return
        self.start_sync(quick_idle=True, target_account_ids=[account_id])

    def start_sync(self, quick_idle: bool = False, target_account_ids: Optional[List[int]] = None):
        if self._is_worker_running(self._sync_worker):
            return
        if not self.db.get_accounts():
            return
        self.btn_sync.setEnabled(False)
        self.lbl_sync_status.setText(self.i18n.t("status_syncing"))
        worker = MailSyncWorker(
            self.db,
            self.mail_engine,
            quick_idle=bool(quick_idle),
            target_account_ids=target_account_ids,
        )
        self._sync_worker = worker
        worker.sync_finished.connect(self._on_sync_done, Qt.QueuedConnection)
        worker.sync_error.connect(self._on_sync_error, Qt.QueuedConnection)
        worker.finished.connect(lambda w=worker: self._on_sync_worker_finished(w), Qt.QueuedConnection)
        worker.start()

    def _on_sync_worker_finished(self, worker: QThread):
        if self._sync_worker is worker:
            self._sync_worker = None
        try:
            worker.deleteLater()
        except RuntimeError:
            pass

    def _on_sync_done(self, new_items: list):
        self.btn_sync.setEnabled(True)
        count = len(new_items) if isinstance(new_items, list) else 0
        now_str = datetime.datetime.now().strftime("%H:%M")
        self.lbl_sync_status.setText(f"{self.i18n.t('status_sync_done')} (+{count}) [{now_str}]")
        self.reload_folder_tree()
        self.reload_message_list()
        was_idle = self._triggered_by_idle
        self._triggered_by_idle = False
        if count > 0 and (was_idle or not self.isActiveWindow()):
            self.new_messages_arrived.emit(new_items)
        if self._pending_resync:
            self._pending_resync = False
            pending_ids = list(self._pending_idle_accounts) or None
            self._pending_idle_accounts.clear()
            self._triggered_by_idle = was_idle
            QTimer.singleShot(300, lambda: self.start_sync(quick_idle=bool(pending_ids), target_account_ids=pending_ids))

    def _on_sync_error(self, err: str):
        self.btn_sync.setEnabled(True)
        self.lbl_sync_status.setText(err)

    def _open_compose(self, to_addr: str = "", cc_addr: str = "", subject: str = "",
                      body_html: str = "", default_account_id: int = 0,
                      in_reply_to: str = "", references: str = ""):
        safe_to = to_addr if isinstance(to_addr, str) else ""
        dlg = ComposeDialog(
            self.i18n, self.db, self.mail_engine, self.rclone_engine,
            contacts_engine=self.contacts_engine, pgp_engine=self.pgp_engine,
            default_account_id=default_account_id, reply_to=safe_to,
            reply_cc=cc_addr, reply_subject=subject,
            initial_body_html=body_html, in_reply_to=in_reply_to,
            references=references, parent=self
        )
        dlg.setAttribute(Qt.WA_DeleteOnClose, True)
        dlg.accepted.connect(lambda: self.start_sync(quick_idle=False))
        self._compose_dlg = dlg
        dlg.show()

    def apply_theme(self, _theme_name: str):
        if self.selected_message_detail:
            self._render_header_box(
                self.selected_message_detail,
                self.selected_parsed_eml.get("pgp_status", {}),
            )

    def _build_quoted_body(self, detail: Dict[str, Any], header_label: str) -> str:
        orig_text = self.selected_parsed_eml.get("text") or detail.get("snippet") or ""
        dt_str = datetime.datetime.fromtimestamp(detail["timestamp"]).strftime("%d/%m/%Y %H:%M") if detail.get("timestamp") else ""
        sender = html.escape(f"{detail.get('sender_name') or ''} <{detail.get('sender_email') or ''}>".strip())
        escaped_orig = html.escape(orig_text).replace("\n", "<br>")
        return (
            f"<br><br><div style='color:#64748b;font-size:12px;'>--- {html.escape(header_label)} ({dt_str}, {sender}) ---</div>"
            f"<blockquote style='border-left:3px solid #64748b;margin:6px 0;padding-left:10px;color:#475569;'>{escaped_orig}</blockquote>"
        )

    def _reply_selected(self):
        if not self.selected_message_detail:
            return
        d = self.selected_message_detail
        subj = d["subject"] if d["subject"].lower().startswith("re:") else f"Re: {d['subject']}"
        hdrs = self.selected_parsed_eml.get("headers", {})
        msg_id = hdrs.get("message_id") or d.get("message_id") or ""
        refs = hdrs.get("references") or ""
        new_refs = f"{refs} {msg_id}".strip() if msg_id else refs
        quoted = self._build_quoted_body(d, "Original Message")
        self._open_compose(
            to_addr=d["sender_email"],
            subject=subj,
            body_html=quoted,
            default_account_id=d["account_id"],
            in_reply_to=msg_id,
            references=new_refs,
        )

    def _reply_all_selected(self):
        if not self.selected_message_detail:
            return
        d = self.selected_message_detail
        subj = d["subject"] if d["subject"].lower().startswith("re:") else f"Re: {d['subject']}"
        hdrs = self.selected_parsed_eml.get("headers", {})
        my_email = (d.get("account_email") or "").strip().lower()
        sender_email = (d.get("sender_email") or "").strip()

        cc_candidates = []
        for addr in list(hdrs.get("to", [])) + list(hdrs.get("cc", [])):
            low = addr.strip().lower()
            if low and low != my_email and low != sender_email.lower() and low not in [c.lower() for c in cc_candidates]:
                cc_candidates.append(addr.strip())

        msg_id = hdrs.get("message_id") or d.get("message_id") or ""
        refs = hdrs.get("references") or ""
        new_refs = f"{refs} {msg_id}".strip() if msg_id else refs
        quoted = self._build_quoted_body(d, "Original Message")
        self._open_compose(
            to_addr=sender_email,
            cc_addr=", ".join(cc_candidates),
            subject=subj,
            body_html=quoted,
            default_account_id=d["account_id"],
            in_reply_to=msg_id,
            references=new_refs,
        )

    def _forward_selected(self):
        if not self.selected_message_detail:
            return
        d = self.selected_message_detail
        subj = d["subject"] if d["subject"].lower().startswith("fwd:") else f"Fwd: {d['subject']}"
        quoted = self._build_quoted_body(d, "Forwarded Message")
        self._open_compose(
            to_addr="",
            subject=subj,
            body_html=quoted,
            default_account_id=d["account_id"],
        )

    def _inspect_sender_pgp_key(self):
        if not self.selected_message_detail or not self.pgp_engine or not self.pgp_engine.is_available():
            return
        sender_email = self.selected_message_detail["sender_email"].strip().lower()
        key_info = self.pgp_engine.get_key_details(sender_email)
        if not key_info:
            QMessageBox.information(
                self,
                self.i18n.t("dlg_sender_pgp_title"),
                self.i18n.t("pgp_sender_key_missing").format(email=sender_email),
            )
            return

        dlg = QDialog(self)
        dlg.setWindowTitle(self.i18n.t("dlg_sender_pgp_title"))
        dlg.resize(620, 440)
        lay = QVBoxLayout(dlg)

        form = QFormLayout()
        fpr = key_info["fingerprint"]
        grouped_fpr = " ".join(fpr[i:i + 4] for i in range(0, len(fpr), 4))
        lbl_uid_val = QLabel(key_info.get("uid") or sender_email)
        lbl_uid_val.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lbl_fpr_val = QLabel(grouped_fpr)
        lbl_fpr_val.setStyleSheet("font-family: monospace; font-weight: bold; color: #38bdf8;")
        lbl_fpr_val.setTextInteractionFlags(Qt.TextSelectableByMouse)

        form.addRow(self.i18n.t("lbl_pgp_uid"), lbl_uid_val)
        form.addRow(self.i18n.t("lbl_pgp_fpr"), lbl_fpr_val)
        lay.addLayout(form)

        txt_key = QTextEdit()
        txt_key.setReadOnly(True)
        txt_key.setStyleSheet("font-family: monospace; font-size: 12px;")
        txt_key.setPlainText(key_info.get("armored", ""))
        lay.addWidget(txt_key, 1)

        btn_row = QHBoxLayout()
        btn_copy = QPushButton(self.i18n.t("btn_copy_pgp_key"))
        btn_copy.clicked.connect(lambda: QApplication.clipboard().setText(key_info.get("armored", "")))

        btn_export = QPushButton(self.i18n.t("btn_pgp_export_pub"))
        def _export_key():
            default_fn = f"{os.path.basename(sender_email)}_public.asc"
            save_path, _ = QFileDialog.getSaveFileName(dlg, self.i18n.t("btn_pgp_export_pub"), default_fn, "OpenPGP Key (*.asc)")
            if save_path:
                with open(save_path, "w", encoding="utf-8") as f:
                    f.write(key_info.get("armored", ""))
        btn_export.clicked.connect(_export_key)

        btn_close = QPushButton("OK")
        btn_close.clicked.connect(dlg.accept)

        btn_row.addWidget(btn_copy)
        btn_row.addWidget(btn_export)
        btn_row.addStretch()
        btn_row.addWidget(btn_close)
        lay.addLayout(btn_row)
        dlg.exec()

    def _open_in_browser(self):
        if not self.selected_raw_html:
            return
        safe_doc = sanitize_html_for_browser(
            self.selected_raw_html,
            allow_remote_images=self._remote_images_loaded,
        )
        fd, tmp_path = tempfile.mkstemp(prefix="alpinmail_preview_", suffix=".html")
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(safe_doc)
        self._temp_preview_files.append(tmp_path)
        webbrowser.open(f"file://{tmp_path}")

    def _detach_and_stop_thread(self, worker: Optional[QThread]):
        if worker is None:
            return
        try:
            worker.requestInterruption()
            if worker.isRunning():
                worker.setParent(None)
                self._orphaned_workers.append(worker)
                worker.finished.connect(
                    lambda w=worker: self._cleanup_orphaned_worker(w),
                    Qt.QueuedConnection,
                )
            else:
                worker.deleteLater()
        except RuntimeError:
            pass

    def _cleanup_orphaned_worker(self, worker: QThread):
        if worker in self._orphaned_workers:
            self._orphaned_workers.remove(worker)
        try:
            worker.deleteLater()
        except RuntimeError:
            pass

    def _stop_and_wait_thread(self, worker: Optional[QThread], timeout_ms: int = 2000):
        if worker is None:
            return
        try:
            worker.requestInterruption()
            if worker.isRunning():
                worker.quit()
                if not worker.wait(timeout_ms):
                    worker.finished.connect(worker.deleteLater)
                    return
            worker.deleteLater()
        except RuntimeError:
            pass

    def shutdown_workers(self):
        self.sync_timer.stop()
        self._search_timer.stop()
        self._stop_and_wait_thread(self._idle_worker, timeout_ms=2000)
        self._idle_worker = None
        self._stop_and_wait_thread(self._sync_worker, timeout_ms=2500)
        self._sync_worker = None
        self._stop_and_wait_thread(self._read_worker, timeout_ms=1000)
        self._read_worker = None
        self._stop_and_wait_thread(self._img_worker, timeout_ms=1000)
        self._img_worker = None
        for worker in list(self._action_workers):
            self._stop_and_wait_thread(worker, timeout_ms=1500)
        self._action_workers.clear()
        for tmp_p in list(self._temp_preview_files):
            try:
                if os.path.exists(tmp_p):
                    os.remove(tmp_p)
            except OSError:
                pass
        self._temp_preview_files.clear()

    def save_ui_state(self, cfg: dict):
        cfg["mail_splitter_sizes"] = self.splitter.sizes()
        cfg["mail_col_widths"] = [self.msg_table.columnWidth(i) for i in range(self.msg_table.columnCount())]
