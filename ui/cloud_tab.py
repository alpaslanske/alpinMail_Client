import os
import tempfile
from typing import List, Optional

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFileDialog, QHBoxLayout, QHeaderView, QInputDialog,
    QLabel, QMessageBox, QPushButton, QSizePolicy, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget
)

from config import load_settings
from core.i18n import I18nManager
from core.rclone_motoru import RcloneEngine
from workers.rclone_worker import (
    RcloneListWorker, RcloneOpWorker, RcloneRemotesWorker, RcloneTransferWorker
)


class CloudTab(QWidget):
    file_picked_for_email = Signal(str)

    def __init__(self, i18n: I18nManager, rclone_engine: RcloneEngine, picker_mode: bool = False, parent=None):
        super().__init__(parent)
        self.i18n = i18n
        self.engine = rclone_engine
        self.picker_mode = picker_mode
        self.current_subpath = ""
        self._workers: List[QThread] = []
        self._active_transfers: List[RcloneTransferWorker] = []

        self._setup_ui()
        self.retranslate_ui()
        self.refresh_remotes()

    def _setup_ui(self):
        layout = QVBoxLayout(self)

        top_bar = QHBoxLayout()
        self.lbl_remote = QLabel()
        self.combo_remotes = QComboBox()
        self.combo_remotes.setMinimumWidth(180)
        self.combo_remotes.currentTextChanged.connect(self._on_remote_changed)

        self.btn_refresh = QPushButton()
        self.btn_refresh.clicked.connect(self.refresh_remotes)

        self.btn_up = QPushButton()
        self.btn_up.clicked.connect(self._go_up)

        self.btn_mkdir = QPushButton()
        self.btn_mkdir.clicked.connect(self._create_folder)

        self.btn_rename = QPushButton()
        self.btn_rename.clicked.connect(self._rename_selected)

        self.btn_share_link = QPushButton()
        self.btn_share_link.clicked.connect(self._copy_share_link)

        self.lbl_path = QLabel("/")
        self.lbl_path.setStyleSheet("font-weight: bold; padding: 0 8px;")
        self.lbl_path.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lbl_path.setMinimumWidth(50)

        self.lbl_quota = QLabel("")
        self.lbl_quota.setStyleSheet("color: #94a3b8; font-size: 12px;")

        top_bar.addWidget(self.lbl_remote)
        top_bar.addWidget(self.combo_remotes)
        top_bar.addWidget(self.btn_refresh)
        top_bar.addWidget(self.btn_up)
        top_bar.addWidget(self.btn_mkdir)
        top_bar.addWidget(self.btn_rename)
        top_bar.addWidget(self.btn_share_link)
        top_bar.addWidget(self.lbl_path, 1)
        top_bar.addWidget(self.lbl_quota)
        layout.addLayout(top_bar)

        self.table = QTableWidget(0, 4)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.doubleClicked.connect(self._on_double_click)
        cfg = load_settings()
        col_widths = cfg.get("cloud_col_widths", [360, 80, 100, 150])
        for idx, w in enumerate(col_widths[:4]):
            self.table.setColumnWidth(idx, w)
        layout.addWidget(self.table)

        bottom_bar = QHBoxLayout()
        self.btn_upload = QPushButton()
        self.btn_upload.clicked.connect(self._upload_file)

        self.btn_download = QPushButton()
        self.btn_download.clicked.connect(self._download_selected)

        self.btn_delete = QPushButton()
        self.btn_delete.clicked.connect(self._delete_selected)

        self.btn_cancel_transfer = QPushButton()
        self.btn_cancel_transfer.setVisible(False)
        self.btn_cancel_transfer.clicked.connect(self._cancel_transfers)

        self.btn_pick_mail = QPushButton()
        self.btn_pick_mail.setStyleSheet("background-color: #2563eb; color: white; font-weight: bold;")
        self.btn_pick_mail.clicked.connect(self._pick_for_email)
        self.btn_pick_mail.setVisible(self.picker_mode)

        self.lbl_status = QLabel()
        self.lbl_status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lbl_status.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.lbl_status.setMinimumWidth(50)

        bottom_bar.addWidget(self.btn_upload)
        bottom_bar.addWidget(self.btn_download)
        bottom_bar.addWidget(self.btn_delete)
        bottom_bar.addWidget(self.btn_cancel_transfer)
        bottom_bar.addWidget(self.btn_pick_mail)
        bottom_bar.addWidget(self.lbl_status, 1)
        layout.addLayout(bottom_bar)

    def _track_worker(self, worker: QThread):
        self._workers.append(worker)
        if isinstance(worker, RcloneTransferWorker):
            self._active_transfers.append(worker)
            self.btn_cancel_transfer.setVisible(True)

        def _cleanup(w=worker):
            if w in self._workers:
                self._workers.remove(w)
            if w in self._active_transfers:
                self._active_transfers.remove(w)
            self.btn_cancel_transfer.setVisible(bool(self._active_transfers))
            w.deleteLater()

        worker.finished.connect(_cleanup)

    def retranslate_ui(self):
        self.lbl_remote.setText(self.i18n.t("cloud_remote_label"))
        self.btn_refresh.setText(self.i18n.t("btn_refresh_remotes"))
        self.btn_up.setText(self.i18n.t("btn_up_folder"))
        self.btn_mkdir.setText(self.i18n.t("btn_new_folder"))
        self.btn_rename.setText(self.i18n.t("btn_rename_remote"))
        self.btn_share_link.setText(self.i18n.t("btn_share_link"))
        self.btn_upload.setText(self.i18n.t("btn_upload_file"))
        self.btn_download.setText(self.i18n.t("btn_download_file"))
        self.btn_delete.setText(self.i18n.t("btn_delete_remote"))
        self.btn_cancel_transfer.setText(self.i18n.t("btn_cancel_transfer"))
        self.btn_pick_mail.setText(self.i18n.t("btn_select_for_mail"))
        self.table.setHorizontalHeaderLabels([
            self.i18n.t("col_name"),
            self.i18n.t("col_type"),
            self.i18n.t("col_size"),
            self.i18n.t("col_modified")
        ])

    def refresh_remotes(self):
        """Loads rclone availability and remotes asynchronously so app startup never blocks."""
        self.lbl_status.setText("...")
        worker = RcloneRemotesWorker(self.engine)
        worker.remotes_ready.connect(self._on_remotes_ready)
        self._track_worker(worker)
        worker.start()

    def _on_remotes_ready(self, is_available: bool, remotes: list):
        self.combo_remotes.blockSignals(True)
        self.combo_remotes.clear()
        if not is_available:
            self.combo_remotes.blockSignals(False)
            self.lbl_status.setText(self.i18n.t("cloud_not_installed"))
            return
        self.combo_remotes.addItems(remotes)
        self.combo_remotes.blockSignals(False)
        if remotes:
            self._on_remote_changed(remotes[0])
        else:
            self.lbl_status.setText(self.i18n.t("status_ready"))

    def _on_remote_changed(self, remote: str):
        self.current_subpath = ""
        self.lbl_quota.setText("")
        self._load_directory()
        if remote:
            w = RcloneOpWorker(self.engine, "about", remote)
            w.op_done.connect(self._on_quota_ready)
            self._track_worker(w)
            w.start()

    def _on_quota_ready(self, _op: str, info: object):
        if not isinstance(info, dict) or not info:
            return
        used = info.get("used")
        total = info.get("total")
        if isinstance(used, (int, float)) and isinstance(total, (int, float)) and total > 0:
            gb = 1024 ** 3
            self.lbl_quota.setText(f"{used / gb:.1f} / {total / gb:.1f} GB")

    def _load_directory(self):
        remote = self.combo_remotes.currentText()
        if not remote:
            return
        self.lbl_path.setText(f"{remote}{self.current_subpath}")
        self.lbl_status.setText("...")
        worker = RcloneListWorker(self.engine, remote, self.current_subpath)
        worker.list_ready.connect(self._populate_table)
        worker.worker_error.connect(lambda err: self.lbl_status.setText(err))
        self._track_worker(worker)
        worker.start()

    def _populate_table(self, items: list):
        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(len(items))
            for row, item in enumerate(items):
                is_dir = item.get("IsDir", False)
                name_item = QTableWidgetItem(item.get("Name", ""))
                name_item.setData(Qt.UserRole, item)
                type_item = QTableWidgetItem("DIR" if is_dir else "FILE")
                size_bytes = item.get("Size", 0) or 0
                if is_dir:
                    size_val = ""
                elif size_bytes >= 1024 * 1024:
                    size_val = f"{size_bytes / (1024 * 1024):.1f} MB"
                else:
                    size_val = f"{size_bytes / 1024:.1f} KB"
                size_item = QTableWidgetItem(size_val)
                raw_mod = item.get("ModTime", "")[:16].replace("T", " ")
                if len(raw_mod) >= 10 and "-" in raw_mod[:10]:
                    y, m, d = raw_mod[:10].split("-")
                    raw_mod = f"{d}/{m}/{y}{raw_mod[10:]}"
                mod_item = QTableWidgetItem(raw_mod)
                self.table.setItem(row, 0, name_item)
                self.table.setItem(row, 1, type_item)
                self.table.setItem(row, 2, size_item)
                self.table.setItem(row, 3, mod_item)
        finally:
            self.table.setUpdatesEnabled(True)
        self.lbl_status.setText(self.i18n.t("status_ready"))

    def _on_double_click(self):
        row = self.table.currentRow()
        if row < 0:
            return
        meta = self.table.item(row, 0).data(Qt.UserRole)
        if meta and meta.get("IsDir"):
            name = os.path.basename(str(meta["Name"]).replace("\\", "/"))
            self.current_subpath = f"{self.current_subpath}/{name}".lstrip("/")
            self._load_directory()

    def _go_up(self):
        if not self.current_subpath:
            return
        parts = self.current_subpath.split("/")
        self.current_subpath = "/".join(parts[:-1])
        self._load_directory()

    def _selected_remote_item(self) -> Optional[dict]:
        row = self.table.currentRow()
        if row < 0:
            return None
        return self.table.item(row, 0).data(Qt.UserRole)

    def _selected_remote_file(self) -> Optional[dict]:
        meta = self._selected_remote_item()
        if not meta or meta.get("IsDir"):
            return None
        return meta

    def _create_folder(self):
        remote = self.combo_remotes.currentText()
        if not remote:
            return
        name, ok = QInputDialog.getText(self, self.i18n.t("btn_new_folder"), self.i18n.t("col_name") + ":")
        clean = os.path.basename(name.strip().replace("\\", "/")) if ok else ""
        if not clean:
            return
        rel = f"{self.current_subpath}/{clean}".lstrip("/")
        w = RcloneOpWorker(self.engine, "mkdir", f"{remote}{rel}")
        w.op_done.connect(lambda _op, _res: self._load_directory())
        w.worker_error.connect(lambda e: QMessageBox.critical(self, self.i18n.t("err_title"), e))
        self._track_worker(w)
        w.start()

    def _rename_selected(self):
        remote = self.combo_remotes.currentText()
        meta = self._selected_remote_item()
        if not remote or not meta:
            return
        old_name = str(meta.get("Name", ""))
        new_name, ok = QInputDialog.getText(self, self.i18n.t("btn_rename_remote"), self.i18n.t("col_name") + ":", text=old_name)
        clean = os.path.basename(new_name.strip().replace("\\", "/")) if ok else ""
        if not clean or clean == old_name:
            return
        src_rel = f"{self.current_subpath}/{old_name}".lstrip("/")
        dst_rel = f"{self.current_subpath}/{clean}".lstrip("/")
        w = RcloneOpWorker(self.engine, "moveto", f"{remote}{src_rel}", f"{remote}{dst_rel}")
        w.op_done.connect(lambda _op, _res: self._load_directory())
        w.worker_error.connect(lambda e: QMessageBox.critical(self, self.i18n.t("err_title"), e))
        self._track_worker(w)
        w.start()

    def _copy_share_link(self):
        remote = self.combo_remotes.currentText()
        meta = self._selected_remote_file()
        if not remote or not meta:
            return
        rel = f"{self.current_subpath}/{meta['Name']}".lstrip("/")
        w = RcloneOpWorker(self.engine, "link", f"{remote}{rel}")

        def _on_link(_op: str, url: object):
            QApplication.clipboard().setText(str(url or ""))
            self.lbl_status.setText(self.i18n.t("cloud_link_copied"))

        w.op_done.connect(_on_link)
        w.worker_error.connect(lambda e: QMessageBox.critical(self, self.i18n.t("err_title"), e))
        self._track_worker(w)
        w.start()

    def _upload_file(self):
        remote = self.combo_remotes.currentText()
        if not remote:
            return
        local_path, _ = QFileDialog.getOpenFileName(self, self.i18n.t("btn_upload_file"))
        if not local_path:
            return
        dst = f"{remote}{self.current_subpath}"
        worker = RcloneTransferWorker(self.engine, local_path, dst)
        worker.progress_line.connect(self.lbl_status.setText)
        worker.transfer_done.connect(lambda _: self._load_directory())
        worker.worker_error.connect(lambda e: self.lbl_status.setText(e))
        self._track_worker(worker)
        worker.start()

    def _download_selected(self):
        remote = self.combo_remotes.currentText()
        meta = self._selected_remote_file()
        if not remote or not meta:
            return
        save_dir = QFileDialog.getExistingDirectory(self, self.i18n.t("btn_download_file"))
        if not save_dir:
            return
        rel = f"{self.current_subpath}/{meta['Name']}".lstrip("/")
        src = f"{remote}{rel}"
        worker = RcloneTransferWorker(self.engine, src, save_dir)
        worker.progress_line.connect(self.lbl_status.setText)
        worker.transfer_done.connect(lambda _: self.lbl_status.setText(self.i18n.t("status_ready")))
        worker.worker_error.connect(lambda e: self.lbl_status.setText(e))
        self._track_worker(worker)
        worker.start()

    def _delete_selected(self):
        remote = self.combo_remotes.currentText()
        meta = self._selected_remote_file()
        if not remote or not meta:
            return
        if QMessageBox.question(self, self.i18n.t("info_title"), self.i18n.t("confirm_delete")) != QMessageBox.Yes:
            return
        rel = f"{self.current_subpath}/{meta['Name']}".lstrip("/")
        self.lbl_status.setText("...")
        worker = RcloneOpWorker(self.engine, "delete", f"{remote}{rel}")
        worker.op_done.connect(lambda _op, _res: self._load_directory())
        worker.worker_error.connect(lambda e: QMessageBox.critical(self, self.i18n.t("err_title"), e))
        self._track_worker(worker)
        worker.start()

    def _pick_for_email(self):
        remote = self.combo_remotes.currentText()
        meta = self._selected_remote_file()
        if not remote or not meta:
            return
        temp_dir = tempfile.mkdtemp(prefix="cloud_mail_att_")
        safe_name = os.path.basename(str(meta["Name"]).replace("\\", "/")) or "cloud_file"
        rel = f"{self.current_subpath}/{meta['Name']}".lstrip("/")
        src = f"{remote}{rel}"
        expected_local = os.path.join(temp_dir, safe_name)
        self.lbl_status.setText(self.i18n.t("status_downloading_cloud"))

        worker = RcloneTransferWorker(self.engine, src, temp_dir, downloaded_file_path=expected_local)
        worker.progress_line.connect(self.lbl_status.setText)
        worker.transfer_done.connect(self.file_picked_for_email.emit)
        worker.worker_error.connect(lambda e: QMessageBox.critical(self, self.i18n.t("err_title"), e))
        self._track_worker(worker)
        worker.start()

    def _cancel_transfers(self):
        for w in list(self._active_transfers):
            w.cancel()

    def save_ui_state(self, cfg: dict):
        cfg["cloud_col_widths"] = [self.table.columnWidth(i) for i in range(self.table.columnCount())]

    def shutdown_workers(self):
        self._cancel_transfers()
        for worker in list(self._workers):
            if worker.isRunning():
                worker.requestInterruption()
                worker.quit()
                worker.wait(2000)
        self._workers.clear()
        self._active_transfers.clear()
