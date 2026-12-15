from typing import Optional, List
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QGroupBox,
    QTableWidget, QTableWidgetItem, QHeaderView, QPushButton,
    QLineEdit, QLabel, QFileDialog, QMessageBox, QAbstractItemView, QMenu
)
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtCore import Qt, Signal, QTimer
from core.i18n import I18nManager
from core.db_manager import DatabaseManager
from core.contacts_motoru import ContactsEngine, parse_vcards, export_vcards
from core.pgp_motoru import PGPEngine
from workers.contacts_worker import ContactsSyncWorker


class ContactsTab(QWidget):
    compose_to_requested = Signal(str)
    contacts_picked = Signal(list, str)  # (list_of_formatted_emails, target_field: 'to' or 'cc')

    def __init__(self, i18n: I18nManager, db: DatabaseManager, contacts_engine: ContactsEngine,
                 pgp_engine: PGPEngine = None, picker_mode: bool = False, parent=None):
        super().__init__(parent)
        self.i18n = i18n
        self.db = db
        self.contacts_engine = contacts_engine
        self.pgp_engine = pgp_engine
        self.picker_mode = picker_mode
        self.editing_contact_id: Optional[int] = None
        self._sync_worker: Optional[ContactsSyncWorker] = None

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self.reload_contacts)

        self._setup_ui()
        self.retranslate_ui()
        self.reload_contacts()

    def _setup_ui(self):
        layout = QVBoxLayout(self)

        top_bar = QHBoxLayout()
        self.btn_sync = QPushButton()
        self.btn_sync.setStyleSheet("background-color: #2563eb; color: white; font-weight: bold; padding: 6px 14px;")
        self.btn_sync.clicked.connect(self.start_sync)

        self.btn_import = QPushButton()
        self.btn_import.clicked.connect(self._import_vcf)

        self.btn_export = QPushButton()
        self.btn_export.clicked.connect(self._export_vcf)

        self.btn_import_pgp = QPushButton()
        self.btn_import_pgp.clicked.connect(self._import_pgp_key)

        self.edit_search = QLineEdit()
        self.edit_search.textChanged.connect(self._search_timer.start)

        self.lbl_status = QLabel()

        top_bar.addWidget(self.btn_sync)
        top_bar.addWidget(self.btn_import)
        top_bar.addWidget(self.btn_export)
        top_bar.addWidget(self.btn_import_pgp)
        top_bar.addWidget(self.edit_search, 1)
        top_bar.addWidget(self.lbl_status)
        layout.addLayout(top_bar)

        self.table = QTableWidget(0, 5)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Interactive)
        self.table.setColumnWidth(1, 170)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeToContents)
        self.table.itemClicked.connect(self._on_row_clicked)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu)
        if not self.picker_mode:
            del_shortcut = QShortcut(QKeySequence(Qt.Key_Delete), self.table)
            del_shortcut.activated.connect(self._delete_selected)
        layout.addWidget(self.table, 1)

        if self.picker_mode:
            pick_bar = QHBoxLayout()
            self.btn_pick_to = QPushButton()
            self.btn_pick_to.setStyleSheet("background-color: #16a34a; color: white; font-weight: bold; padding: 6px 14px;")
            self.btn_pick_to.clicked.connect(lambda: self._emit_picked("to"))

            self.btn_pick_cc = QPushButton()
            self.btn_pick_cc.clicked.connect(lambda: self._emit_picked("cc"))

            pick_bar.addStretch()
            pick_bar.addWidget(self.btn_pick_to)
            pick_bar.addWidget(self.btn_pick_cc)
            layout.addLayout(pick_bar)
        else:
            self.grp_edit = QGroupBox()
            form = QFormLayout(self.grp_edit)
            self.edit_name = QLineEdit()
            self.edit_company = QLineEdit()
            self.edit_email = QLineEdit()
            self.edit_phone = QLineEdit()
            self.edit_notes = QLineEdit()

            self.lbl_name = QLabel()
            self.lbl_company = QLabel()
            self.lbl_email = QLabel()
            self.lbl_phone = QLabel()
            self.lbl_notes = QLabel()

            form.addRow(self.lbl_name, self.edit_name)
            form.addRow(self.lbl_company, self.edit_company)
            form.addRow(self.lbl_email, self.edit_email)
            form.addRow(self.lbl_phone, self.edit_phone)
            form.addRow(self.lbl_notes, self.edit_notes)

            btn_row = QHBoxLayout()
            self.btn_save = QPushButton()
            self.btn_save.setStyleSheet("background-color: #2563eb; color: white; font-weight: bold; padding: 5px 12px;")
            self.btn_save.clicked.connect(self._save_contact)

            self.btn_compose = QPushButton()
            self.btn_compose.clicked.connect(self._compose_selected)

            self.btn_delete = QPushButton()
            self.btn_delete.clicked.connect(self._delete_selected)

            btn_row.addWidget(self.btn_save)
            btn_row.addWidget(self.btn_compose)
            btn_row.addWidget(self.btn_delete)
            btn_row.addStretch()
            form.addRow("", btn_row)
            layout.addWidget(self.grp_edit)

    def retranslate_ui(self):
        self.btn_sync.setText(self.i18n.t("btn_sync_contacts"))
        self.btn_import.setText(self.i18n.t("btn_import_vcf"))
        self.btn_export.setText(self.i18n.t("btn_export_vcf"))
        self.btn_import_pgp.setText(self.i18n.t("btn_pgp_import_key"))
        self.edit_search.setPlaceholderText(self.i18n.t("contacts_search_placeholder"))
        self.table.setHorizontalHeaderLabels([
            self.i18n.t("lbl_contact_name").rstrip(":"),
            self.i18n.t("col_company"),
            self.i18n.t("lbl_contact_email").rstrip(":"),
            self.i18n.t("col_phone"),
            self.i18n.t("col_source"),
        ])
        if self.picker_mode:
            self.btn_pick_to.setText(self.i18n.t("btn_insert_to"))
            self.btn_pick_cc.setText(self.i18n.t("btn_insert_cc"))
        else:
            self.lbl_name.setText(self.i18n.t("lbl_contact_name"))
            self.lbl_company.setText(self.i18n.t("lbl_contact_company"))
            self.lbl_email.setText(self.i18n.t("lbl_contact_email"))
            self.lbl_phone.setText(self.i18n.t("lbl_contact_phone"))
            self.lbl_notes.setText(self.i18n.t("lbl_contact_notes"))
            self.btn_save.setText(self.i18n.t("btn_add_contact"))
            self.btn_compose.setText(self.i18n.t("btn_compose_to_contact"))
            self.btn_delete.setText(self.i18n.t("btn_delete_contact"))

    def reload_contacts(self):
        rows = self.db.query_contacts(self.edit_search.text())
        if self.picker_mode:
            rows = [c for c in rows if c.get("email")]

        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(len(rows))
            for r, c in enumerate(rows):
                name_item = QTableWidgetItem(c["full_name"])
                name_item.setData(Qt.UserRole, c)
                comp_item = QTableWidgetItem(c.get("company", ""))
                email_item = QTableWidgetItem(c["email"])
                phone_item = QTableWidgetItem(c["phone"])
                pgp_tag = " 🔑" if c.get("pgp_fingerprint") else ""
                src_item = QTableWidgetItem(f"{c['source']}{pgp_tag}")
                self.table.setItem(r, 0, name_item)
                self.table.setItem(r, 1, comp_item)
                self.table.setItem(r, 2, email_item)
                self.table.setItem(r, 3, phone_item)
                self.table.setItem(r, 4, src_item)
        finally:
            self.table.setUpdatesEnabled(True)

    def _on_row_clicked(self):
        if self.picker_mode:
            return
        row = self.table.currentRow()
        if row < 0:
            return
        c = self.table.item(row, 0).data(Qt.UserRole)
        if not c:
            return
        self.editing_contact_id = c["id"]
        self.edit_name.setText(c["full_name"])
        self.edit_company.setText(c.get("company", ""))
        self.edit_email.setText(c["email"])
        self.edit_phone.setText(c["phone"])
        self.edit_notes.setText(c["notes"])

    def _save_contact(self):
        name = self.edit_name.text().strip()
        company = self.edit_company.text().strip()
        email = self.edit_email.text().strip()
        phone = self.edit_phone.text().strip()
        notes = self.edit_notes.text().strip()
        if not (name or company or email or phone):
            return
        clean_em = email.lower() if "@" in email else ""
        fallback_name = name or company or (clean_em.split("@")[0] if clean_em else phone)
        if self.editing_contact_id is not None:
            self.db.update_contact_by_id(self.editing_contact_id, fallback_name, company, clean_em, phone, notes)
        else:
            self.db.upsert_contact(clean_em, full_name=fallback_name, company=company, phone=phone, notes=notes, source="manual", overwrite_existing=True)
        self.editing_contact_id = None
        self.edit_name.clear()
        self.edit_company.clear()
        self.edit_email.clear()
        self.edit_phone.clear()
        self.edit_notes.clear()
        self.reload_contacts()

    def _get_selected_contacts(self) -> list:
        selected_rows = sorted({idx.row() for idx in self.table.selectionModel().selectedRows()})
        contacts = []
        for r in selected_rows:
            item = self.table.item(r, 0)
            if item:
                c = item.data(Qt.UserRole)
                if c:
                    contacts.append(c)
        return contacts

    def _show_context_menu(self, pos):
        selected = self._get_selected_contacts()
        if not selected:
            return
        count = len(selected)
        menu = QMenu(self)

        if self.picker_mode:
            act_to = QAction(self.i18n.t("btn_insert_to"), self)
            act_to.triggered.connect(lambda: self._emit_picked("to"))
            act_cc = QAction(self.i18n.t("btn_insert_cc"), self)
            act_cc.triggered.connect(lambda: self._emit_picked("cc"))
            menu.addAction(act_to)
            menu.addAction(act_cc)
        else:
            act_compose = QAction(self.i18n.t("ctx_compose_contacts").format(n=count), self)
            act_compose.triggered.connect(self._compose_selected)

            act_delete = QAction(self.i18n.t("ctx_delete_contacts").format(n=count), self)
            act_delete.triggered.connect(self._delete_selected)

            menu.addAction(act_compose)
            menu.addSeparator()
            menu.addAction(act_delete)

        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _delete_selected(self):
        selected = self._get_selected_contacts()
        if not selected:
            return
        if QMessageBox.question(self, self.i18n.t("info_title"), self.i18n.t("confirm_delete")) != QMessageBox.Yes:
            return
        ids = [c["id"] for c in selected]
        self.db.delete_contacts_bulk(ids)
        if self.editing_contact_id in ids:
            self.editing_contact_id = None
            self.edit_name.clear()
            self.edit_company.clear()
            self.edit_email.clear()
            self.edit_phone.clear()
            self.edit_notes.clear()
        self.reload_contacts()

    def _compose_selected(self):
        emails: List[str] = []
        for c in self._get_selected_contacts():
            em = (c.get("email") or "").strip()
            if em and em not in emails:
                emails.append(em)
        if emails:
            self.compose_to_requested.emit(", ".join(emails))

    def _emit_picked(self, target_field: str):
        picked: List[str] = []
        for c in self._get_selected_contacts():
            em = (c.get("email") or "").strip()
            if em and em not in picked:
                picked.append(em)
        if picked:
            self.contacts_picked.emit(picked, target_field)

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
            self.lbl_status.setText(self.i18n.t("pgp_imported").format(n=len(imported)))
            self.reload_contacts()
        except Exception as exc:
            QMessageBox.critical(self, self.i18n.t("err_title"), str(exc))

    def _import_vcf(self):
        path, _ = QFileDialog.getOpenFileName(self, self.i18n.t("btn_import_vcf"), "", "vCard Files (*.vcf);;All Files (*)")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                parsed = parse_vcards(f.read())
            batch = [
                {
                    "email": c["email"],
                    "full_name": c["full_name"],
                    "company": c.get("company", ""),
                    "phone": c["phone"],
                    "notes": c["notes"],
                    "source": "vcf_import",
                }
                for c in parsed
            ]
            added = self.db.upsert_contacts_batch(batch, overwrite_existing=True)
            self.lbl_status.setText(self.i18n.t("status_contacts_synced").format(n=added))
            self.reload_contacts()
        except Exception as exc:
            QMessageBox.critical(self, self.i18n.t("err_title"), str(exc))

    def _export_vcf(self):
        path, _ = QFileDialog.getSaveFileName(self, self.i18n.t("btn_export_vcf"), "contacts.vcf", "vCard Files (*.vcf)")
        if not path:
            return
        try:
            all_contacts = self.db.query_contacts()
            with open(path, "w", encoding="utf-8") as f:
                f.write(export_vcards(all_contacts))
        except Exception as exc:
            QMessageBox.critical(self, self.i18n.t("err_title"), str(exc))

    def _is_sync_running(self) -> bool:
        if self._sync_worker is None:
            return False
        try:
            return self._sync_worker.isRunning()
        except RuntimeError:
            self._sync_worker = None
            return False

    def start_sync(self):
        if self._is_sync_running():
            return
        self.btn_sync.setEnabled(False)
        self.lbl_status.setText(self.i18n.t("status_syncing_contacts"))
        worker = ContactsSyncWorker(self.contacts_engine)
        self._sync_worker = worker
        worker.sync_finished.connect(self._on_sync_done)
        worker.sync_error.connect(self._on_sync_err)
        worker.finished.connect(lambda w=worker: self._on_sync_worker_finished(w))
        worker.start()

    def _on_sync_worker_finished(self, worker: ContactsSyncWorker):
        if self._sync_worker is worker:
            self._sync_worker = None
        try:
            worker.deleteLater()
        except RuntimeError:
            pass

    def _on_sync_done(self, count: int):
        self.btn_sync.setEnabled(True)
        self.lbl_status.setText(self.i18n.t("status_contacts_synced").format(n=count))
        self.reload_contacts()

    def _on_sync_err(self, err: str):
        self.btn_sync.setEnabled(True)
        self.lbl_status.setText(err)

    def shutdown_workers(self):
        self._search_timer.stop()
        worker = self._sync_worker
        self._sync_worker = None
        if worker is not None:
            try:
                if worker.isRunning():
                    worker.requestInterruption()
                    worker.quit()
                    worker.wait(2000)
            except RuntimeError:
                pass
