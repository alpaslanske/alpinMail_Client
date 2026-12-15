import html
import os
import re
import shutil
import uuid
from typing import Dict, List, Optional

from PySide6.QtCore import Qt, QStringListModel, QTimer, QUrl
from PySide6.QtGui import QColor, QFont, QTextCursor, QTextDocument, QTextListFormat
from PySide6.QtWidgets import (
    QCheckBox, QColorDialog, QComboBox, QCompleter, QDialog, QFileDialog, QFormLayout,
    QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMessageBox, QPushButton, QTextEdit, QVBoxLayout, QWidget
)

from core.contacts_motoru import ContactsEngine
from core.db_manager import DatabaseManager
from core.i18n import I18nManager
from core.mail_motoru import MailEngine, docx_to_html_fragment
from core.pgp_motoru import PGPEngine
from core.rclone_motoru import RcloneEngine
from ui.cloud_tab import CloudTab
from ui.contacts_tab import ContactsTab
from workers.mail_worker import MailSendWorker
from workers.rclone_worker import RcloneOpWorker, RcloneTransferWorker


class _MultiEmailLineEdit(QLineEdit):
    """QLineEdit supporting comma-separated email autocomplete via QCompleter."""
    def __init__(self, emails: List[str], parent=None):
        super().__init__(parent)
        self._completer = QCompleter(self)
        self._completer.setCaseSensitivity(Qt.CaseInsensitive)
        self._completer.setFilterMode(Qt.MatchContains)
        self._completer.setModel(QStringListModel(emails, self._completer))
        self._completer.setWidget(self)
        self._completer.activated.connect(self._insert_completion)
        self.textEdited.connect(self._on_text_edited)

    def _on_text_edited(self, text: str):
        prefix = text.rsplit(",", 1)[-1].strip()
        if len(prefix) < 1:
            self._completer.popup().hide()
            return
        self._completer.setCompletionPrefix(prefix)
        if self._completer.completionCount() > 0:
            self._completer.complete()
        else:
            self._completer.popup().hide()

    def _insert_completion(self, completion: str):
        text = self.text()
        if "," in text:
            head = text.rsplit(",", 1)[0].strip()
            new_text = f"{head}, {completion}, " if head else f"{completion}, "
        else:
            new_text = f"{completion}, "
        self.setText(new_text)


def _extract_signature_fragment(raw_sig: str) -> str:
    """Preserves full rich-text HTML formatting from QTextEdit/Writer without nesting <html>/<body> tags."""
    sig = (raw_sig or "").strip()
    if not sig:
        return ""
    body_match = re.search(r"<body\b([^>]*)>(.*)</body>", sig, flags=re.IGNORECASE | re.DOTALL)
    if body_match:
        body_attrs = body_match.group(1) or ""
        inner = body_match.group(2).strip()
        style_m = re.search(r'style\s*=\s*"([^"]*)"', body_attrs, flags=re.IGNORECASE)
        if style_m and style_m.group(1).strip():
            return f'<div style="{style_m.group(1)}">{inner}</div>'
        return f"<div>{inner}</div>"
    if any(tag in sig.lower() for tag in ("<p", "<div", "<span", "<br", "<table", "<b", "<i", "<u", "<font", "<img")):
        return sig
    return html.escape(sig).replace("\n", "<br>")


class ComposeDialog(QDialog):
    def __init__(self, i18n: I18nManager, db: DatabaseManager, mail_engine: MailEngine,
                 rclone_engine: RcloneEngine, contacts_engine: ContactsEngine = None,
                 pgp_engine: PGPEngine = None, default_account_id: int = 0,
                 reply_to: str = "", reply_cc: str = "", reply_subject: str = "",
                 initial_body_html: str = "", in_reply_to: str = "", references: str = "",
                 parent=None):
        super().__init__(parent)
        self.i18n = i18n
        self.db = db
        self.mail_engine = mail_engine
        self.rclone_engine = rclone_engine
        self.contacts_engine = contacts_engine
        self.pgp_engine = pgp_engine
        self.inline_images: Dict[str, str] = {}
        self.attachments: List[str] = []
        self._temp_cloud_dirs: List[str] = []
        self._in_reply_to = in_reply_to
        self._references = references
        self._draft_id: Optional[int] = None
        self._send_worker: Optional[MailSendWorker] = None
        self._detached_workers: List[MailSendWorker] = []
        self._aux_workers: List = []
        self._accounts_map: Dict[int, dict] = {}
        self._initial_body_html = initial_body_html

        self.setAcceptDrops(True)
        self.resize(840, 680)
        self._setup_ui(default_account_id, reply_to, reply_cc, reply_subject, initial_body_html)
        self.retranslate_ui()

        self._draft_timer = QTimer(self)
        self._draft_timer.setInterval(20000)
        self._draft_timer.timeout.connect(self._autosave_draft)
        self._draft_timer.start()

    def _get_contact_emails(self) -> List[str]:
        seen = set()
        out = []
        for c in self.db.query_contacts():
            em = (c.get("email") or "").strip()
            if em and em.lower() not in seen:
                seen.add(em.lower())
                out.append(em)
        return out

    def _setup_ui(self, default_account_id: int, reply_to: str, reply_cc: str,
                  reply_subject: str, initial_body_html: str):
        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.combo_from = QComboBox()
        accounts = self.db.get_accounts()
        selected_idx = 0
        for idx, acc in enumerate(accounts):
            self._accounts_map[acc["id"]] = acc
            disp_sender = (acc.get("sender_full_name") or "").strip() or acc["display_name"]
            self.combo_from.addItem(f"{disp_sender} <{acc['email_address']}> ({acc['display_name']})", acc["id"])
            if acc["id"] == default_account_id:
                selected_idx = idx
        self.combo_from.setCurrentIndex(selected_idx)

        contact_emails = self._get_contact_emails()
        self.edit_to = _MultiEmailLineEdit(contact_emails)
        self.edit_to.setText(reply_to)
        self.edit_cc = _MultiEmailLineEdit(contact_emails)
        self.edit_cc.setText(reply_cc)
        self.edit_bcc = _MultiEmailLineEdit(contact_emails)
        self.edit_subject = QLineEdit(reply_subject)

        self.lbl_from = QLabel()
        self.lbl_to = QLabel()
        self.lbl_cc = QLabel()
        self.lbl_bcc = QLabel()
        self.lbl_subject = QLabel()

        to_row = QHBoxLayout()
        to_row.addWidget(self.edit_to, 1)
        self.btn_pick_contacts = QPushButton()
        self.btn_pick_contacts.clicked.connect(self._open_contacts_picker)
        to_row.addWidget(self.btn_pick_contacts)

        form.addRow(self.lbl_from, self.combo_from)
        form.addRow(self.lbl_to, to_row)
        form.addRow(self.lbl_cc, self.edit_cc)
        form.addRow(self.lbl_bcc, self.edit_bcc)
        form.addRow(self.lbl_subject, self.edit_subject)
        layout.addLayout(form)

        # Rich-text formatting + insert toolbar
        fmt_bar = QHBoxLayout()
        self.btn_bold = QPushButton("B")
        self.btn_bold.setFixedWidth(30)
        self.btn_bold.setStyleSheet("font-weight: bold;")
        self.btn_bold.clicked.connect(self._toggle_bold)

        self.btn_italic = QPushButton("I")
        self.btn_italic.setFixedWidth(30)
        self.btn_italic.setStyleSheet("font-style: italic;")
        self.btn_italic.clicked.connect(self._toggle_italic)

        self.btn_underline = QPushButton("U")
        self.btn_underline.setFixedWidth(30)
        self.btn_underline.setStyleSheet("text-decoration: underline;")
        self.btn_underline.clicked.connect(self._toggle_underline)

        self._current_text_color = QColor("#ef4444")
        self.btn_text_color = QPushButton("A")
        self.btn_text_color.setFixedWidth(34)
        self._update_text_color_btn_style()
        self.btn_text_color.clicked.connect(self._pick_text_color)

        self.btn_bullet = QPushButton("• List")
        self.btn_bullet.clicked.connect(self._insert_bullet_list)

        self.btn_link = QPushButton("🔗 Link")
        self.btn_link.clicked.connect(self._insert_link)

        self.btn_embed_img = QPushButton()
        self.btn_embed_img.clicked.connect(self._embed_image)

        self.btn_embed_docx = QPushButton()
        self.btn_embed_docx.clicked.connect(self._embed_docx)

        self.btn_attach_local = QPushButton()
        self.btn_attach_local.clicked.connect(self._attach_local_file)

        self.btn_attach_cloud = QPushButton()
        self.btn_attach_cloud.clicked.connect(self._attach_cloud_file)

        self.btn_cloud_link = QPushButton()
        self.btn_cloud_link.clicked.connect(self._upload_and_insert_cloud_link)

        for b in (
            self.btn_bold, self.btn_italic, self.btn_underline, self.btn_text_color, self.btn_bullet, self.btn_link,
            self.btn_embed_img, self.btn_embed_docx, self.btn_attach_local,
            self.btn_attach_cloud, self.btn_cloud_link
        ):
            fmt_bar.addWidget(b)
        fmt_bar.addStretch()
        layout.addLayout(fmt_bar)

        # PGP & Draft toolbar
        pgp_bar = QHBoxLayout()
        self.chk_pgp_sign = QCheckBox()
        self.chk_pgp_encrypt = QCheckBox()
        self.chk_attach_pubkey = QCheckBox()
        self.btn_save_draft = QPushButton()
        self.btn_save_draft.clicked.connect(self._manual_save_draft)
        self.btn_load_draft = QPushButton()
        self.btn_load_draft.clicked.connect(self._open_drafts_picker)

        pgp_bar.addWidget(self.chk_pgp_sign)
        pgp_bar.addWidget(self.chk_pgp_encrypt)
        pgp_bar.addWidget(self.chk_attach_pubkey)
        pgp_bar.addStretch()
        pgp_bar.addWidget(self.btn_save_draft)
        pgp_bar.addWidget(self.btn_load_draft)
        layout.addLayout(pgp_bar)

        self.editor = QTextEdit()
        sig_html = ""
        cur_acc_id = self.combo_from.currentData()
        if cur_acc_id in self._accounts_map:
            sig_frag = _extract_signature_fragment(self._accounts_map[cur_acc_id].get("signature_html") or "")
            if sig_frag:
                sig_html = f"<br><br>{sig_frag}"
        if initial_body_html or sig_html:
            self.editor.setHtml(f"<p></p>{sig_html}{initial_body_html}")
            cursor = self.editor.textCursor()
            cursor.movePosition(QTextCursor.Start)
            self.editor.setTextCursor(cursor)
        layout.addWidget(self.editor, 1)

        # Removable attachments strip
        self.att_container = QWidget()
        self.att_layout = QHBoxLayout(self.att_container)
        self.att_layout.setContentsMargins(0, 2, 0, 2)
        self.lbl_attachments_title = QLabel("")
        self.att_layout.addWidget(self.lbl_attachments_title)
        self.att_layout.addStretch()
        self.att_container.setVisible(False)
        layout.addWidget(self.att_container)

        actions = QHBoxLayout()
        self.lbl_status = QLabel()
        self.btn_send = QPushButton()
        self.btn_send.setStyleSheet("background-color: #16a34a; color: white; font-weight: bold; padding: 6px 16px;")
        self.btn_send.clicked.connect(self._send_clicked)

        self.btn_cancel = QPushButton()
        self.btn_cancel.clicked.connect(self.reject)

        actions.addWidget(self.lbl_status, 1)
        actions.addWidget(self.btn_cancel)
        actions.addWidget(self.btn_send)
        layout.addLayout(actions)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        added = False
        for url in event.mimeData().urls():
            local_p = url.toLocalFile()
            if local_p and os.path.isfile(local_p):
                self.attachments.append(local_p)
                added = True
        if added:
            self._refresh_attachment_chips()

    def retranslate_ui(self):
        self.setWindowTitle(self.i18n.t("compose_title"))
        self.lbl_from.setText(self.i18n.t("lbl_from_account"))
        self.lbl_to.setText(self.i18n.t("lbl_to"))
        self.btn_pick_contacts.setText(self.i18n.t("btn_pick_contacts"))
        self.lbl_cc.setText(self.i18n.t("lbl_cc"))
        self.lbl_bcc.setText(self.i18n.t("lbl_bcc"))
        self.lbl_subject.setText(self.i18n.t("lbl_subject"))
        self.btn_embed_img.setText(self.i18n.t("btn_insert_image"))
        self.btn_text_color.setToolTip(self.i18n.t("btn_text_color"))
        self.btn_embed_docx.setText(self.i18n.t("btn_insert_docx"))
        self.btn_attach_local.setText(self.i18n.t("btn_attach_local"))
        self.btn_attach_cloud.setText(self.i18n.t("btn_attach_cloud"))
        self.btn_cloud_link.setText(self.i18n.t("btn_cloud_link"))
        self.chk_pgp_sign.setText(self.i18n.t("chk_pgp_sign"))
        self.chk_pgp_encrypt.setText(self.i18n.t("chk_pgp_encrypt"))
        self.chk_attach_pubkey.setText(self.i18n.t("chk_attach_pubkey"))
        self.btn_save_draft.setText(self.i18n.t("btn_save_draft"))
        self.btn_load_draft.setText(self.i18n.t("btn_load_draft"))
        self.lbl_attachments_title.setText(self.i18n.t("attachments_label"))
        self.btn_send.setText(self.i18n.t("btn_send"))
        self.btn_cancel.setText(self.i18n.t("btn_cancel"))

    # --- Rich text formatting ---
    def _toggle_bold(self):
        fmt = self.editor.currentCharFormat()
        fmt.setFontWeight(QFont.Normal if fmt.fontWeight() == QFont.Bold else QFont.Bold)
        self.editor.mergeCurrentCharFormat(fmt)

    def _toggle_italic(self):
        fmt = self.editor.currentCharFormat()
        fmt.setFontItalic(not fmt.fontItalic())
        self.editor.mergeCurrentCharFormat(fmt)

    def _toggle_underline(self):
        fmt = self.editor.currentCharFormat()
        fmt.setFontUnderline(not fmt.fontUnderline())
        self.editor.mergeCurrentCharFormat(fmt)

    def _update_text_color_btn_style(self):
        hex_c = self._current_text_color.name()
        self.btn_text_color.setStyleSheet(
            f"font-weight: bold; border-bottom: 3px solid {hex_c}; padding-bottom: 2px;"
        )

    def _pick_text_color(self):
        initial = self.editor.textColor()
        if not initial.isValid():
            initial = self._current_text_color
        color = QColorDialog.getColor(initial, self, self.i18n.t("btn_text_color"))
        if not color.isValid():
            return
        self._current_text_color = color
        self._update_text_color_btn_style()
        fmt = self.editor.currentCharFormat()
        fmt.setForeground(color)
        self.editor.mergeCurrentCharFormat(fmt)
        self.editor.setFocus()

    def _insert_bullet_list(self):
        cursor = self.editor.textCursor()
        cursor.createList(QTextListFormat.ListDisc)

    def _insert_link(self):
        url, ok = QInputDialog.getText(self, "Insert Link", "URL (https://...):")
        if not ok or not url.strip():
            return
        clean = url.strip()
        if not clean.lower().startswith(("http://", "https://", "mailto:")):
            clean = "https://" + clean
        cursor = self.editor.textCursor()
        label = cursor.selectedText() or clean
        cursor.insertHtml(f'<a href="{html.escape(clean, quote=True)}">{html.escape(label)}</a>')

    # --- Drafts ---
    def _autosave_draft(self):
        to_t = self.edit_to.text().strip()
        subj_t = self.edit_subject.text().strip()
        plain = self.editor.toPlainText().strip()
        if not (to_t or subj_t or plain):
            return
        acc_id = self.combo_from.currentData() or 0
        self._draft_id = self.db.save_draft(
            acc_id, to_t, self.edit_cc.text().strip(), self.edit_bcc.text().strip(),
            subj_t, self.editor.toHtml(), self._in_reply_to, self._references,
            draft_id=self._draft_id,
        )

    def _manual_save_draft(self):
        acc_id = self.combo_from.currentData() or 0
        self._draft_id = self.db.save_draft(
            acc_id, self.edit_to.text().strip(), self.edit_cc.text().strip(), self.edit_bcc.text().strip(),
            self.edit_subject.text().strip(), self.editor.toHtml(), self._in_reply_to, self._references,
            draft_id=self._draft_id,
        )
        self.lbl_status.setText(self.i18n.t("draft_saved"))

    def _open_drafts_picker(self):
        drafts = self.db.list_drafts()
        dlg = QDialog(self)
        dlg.setWindowTitle(self.i18n.t("btn_load_draft"))
        dlg.resize(520, 340)
        lay = QVBoxLayout(dlg)
        lw = QListWidget()
        for d in drafts:
            title = f"{d.get('subject') or '(No Subject)'}  →  {d.get('to_addrs') or '(No recipient)'}"
            item = QListWidgetItem(title)
            item.setData(Qt.UserRole, d)
            lw.addItem(item)
        lay.addWidget(lw, 1)
        row = QHBoxLayout()
        btn_load = QPushButton("Open")
        btn_del = QPushButton(self.i18n.t("btn_delete"))
        btn_close = QPushButton(self.i18n.t("btn_cancel"))
        row.addWidget(btn_load)
        row.addWidget(btn_del)
        row.addStretch()
        row.addWidget(btn_close)
        lay.addLayout(row)

        def _load():
            it = lw.currentItem()
            if not it:
                return
            d = it.data(Qt.UserRole)
            self._draft_id = d["id"]
            self.edit_to.setText(d.get("to_addrs", ""))
            self.edit_cc.setText(d.get("cc_addrs", ""))
            self.edit_bcc.setText(d.get("bcc_addrs", ""))
            self.edit_subject.setText(d.get("subject", ""))
            self.editor.setHtml(d.get("body_html", ""))
            self._in_reply_to = d.get("in_reply_to", "")
            self._references = d.get("references_hdr", "")
            idx = self.combo_from.findData(d.get("account_id"))
            if idx >= 0:
                self.combo_from.setCurrentIndex(idx)
            dlg.accept()

        def _delete():
            it = lw.currentItem()
            if not it:
                return
            d = it.data(Qt.UserRole)
            self.db.delete_draft(d["id"])
            lw.takeItem(lw.row(it))

        btn_load.clicked.connect(_load)
        lw.itemDoubleClicked.connect(lambda _it: _load())
        btn_del.clicked.connect(_delete)
        btn_close.clicked.connect(dlg.reject)
        dlg.exec()

    # --- Contacts / Attachments / Cloud Link ---
    def _open_contacts_picker(self):
        dlg = QDialog(self)
        dlg.setWindowTitle(self.i18n.t("nav_contacts"))
        dlg.resize(640, 440)
        v_lay = QVBoxLayout(dlg)
        picker = ContactsTab(self.i18n, self.db, self.contacts_engine, picker_mode=True, parent=dlg)
        v_lay.addWidget(picker)

        def on_picked(emails: list, target: str):
            box = self.edit_to if target == "to" else self.edit_cc
            existing = [x.strip() for x in box.text().split(",") if x.strip()]
            for em in emails:
                if em and em not in existing:
                    existing.append(em)
            box.setText(", ".join(existing))
            dlg.accept()

        picker.contacts_picked.connect(on_picked)
        dlg.exec()

    def _embed_image(self):
        path, _ = QFileDialog.getOpenFileName(
            self, self.i18n.t("btn_insert_image"), "", "Images (*.png *.jpg *.jpeg *.gif *.bmp)"
        )
        if not path:
            return
        cid_token = f"img_{uuid.uuid4().hex[:10]}"
        self.inline_images[cid_token] = path
        doc = self.editor.document()
        doc.addResource(QTextDocument.ImageResource, QUrl(f"cid:{cid_token}"), path)
        cursor = self.editor.textCursor()
        cursor.insertHtml(f'<br><img src="cid:{cid_token}" style="max-width: 600px;"><br>')

    def _embed_docx(self):
        path, _ = QFileDialog.getOpenFileName(
            self, self.i18n.t("btn_insert_docx"), "", "Word Documents (*.docx)"
        )
        if not path:
            return
        try:
            fragment = docx_to_html_fragment(path)
            cursor = self.editor.textCursor()
            cursor.insertHtml(fragment)
        except Exception as exc:
            QMessageBox.critical(self, self.i18n.t("err_title"), str(exc))

    def _attach_local_file(self):
        paths, _ = QFileDialog.getOpenFileNames(self, self.i18n.t("btn_attach_local"))
        if paths:
            self.attachments.extend(paths)
            self._refresh_attachment_chips()

    def _attach_cloud_file(self):
        picker_dialog = QDialog(self)
        picker_dialog.setWindowTitle(self.i18n.t("btn_attach_cloud"))
        picker_dialog.resize(680, 440)
        v_lay = QVBoxLayout(picker_dialog)
        cloud_picker = CloudTab(self.i18n, self.rclone_engine, picker_mode=True, parent=picker_dialog)
        v_lay.addWidget(cloud_picker)

        def on_picked(local_temp_path: str):
            self.attachments.append(local_temp_path)
            parent_dir = os.path.dirname(local_temp_path)
            if os.path.basename(parent_dir).startswith("cloud_mail_att_"):
                self._temp_cloud_dirs.append(parent_dir)
            self._refresh_attachment_chips()
            picker_dialog.accept()

        cloud_picker.file_picked_for_email.connect(on_picked)
        picker_dialog.exec()
        cloud_picker.shutdown_workers()

    def _upload_and_insert_cloud_link(self):
        if not self.rclone_engine.is_available():
            QMessageBox.warning(self, self.i18n.t("err_title"), self.i18n.t("cloud_not_installed"))
            return
        remotes = self.rclone_engine.list_remotes()
        if not remotes:
            QMessageBox.warning(self, self.i18n.t("err_title"), "No rclone remotes configured.")
            return
        remote, ok = QInputDialog.getItem(self, self.i18n.t("btn_cloud_link"), self.i18n.t("cloud_remote_label"), remotes, 0, False)
        if not ok or not remote:
            return
        local_path, _ = QFileDialog.getOpenFileName(self, self.i18n.t("btn_cloud_link"))
        if not local_path:
            return
        fname = os.path.basename(local_path)
        remote_dir = f"{remote}alpinMail_Shared"
        remote_file = f"{remote_dir}/{fname}"
        self.lbl_status.setText(f"Uploading {fname} to {remote_dir}...")

        up_worker = RcloneTransferWorker(self.rclone_engine, local_path, remote_dir)
        self._aux_workers.append(up_worker)

        def _after_upload(_path: str):
            self.lbl_status.setText("Creating shareable link...")
            link_worker = RcloneOpWorker(self.rclone_engine, "link", remote_file)
            self._aux_workers.append(link_worker)

            def _on_link(_op: str, url: object):
                url_str = str(url or "")
                cursor = self.editor.textCursor()
                cursor.insertHtml(
                    f'<p>📎 <b>{html.escape(fname)}</b>: '
                    f'<a href="{html.escape(url_str, quote=True)}">{html.escape(url_str)}</a></p>'
                )
                self.lbl_status.setText(self.i18n.t("cloud_link_copied"))

            link_worker.op_done.connect(_on_link)
            link_worker.worker_error.connect(lambda e: QMessageBox.critical(self, self.i18n.t("err_title"), e))
            link_worker.finished.connect(lambda w=link_worker: self._cleanup_aux(w))
            link_worker.start()

        up_worker.progress_line.connect(self.lbl_status.setText)
        up_worker.transfer_done.connect(_after_upload)
        up_worker.worker_error.connect(lambda e: QMessageBox.critical(self, self.i18n.t("err_title"), e))
        up_worker.finished.connect(lambda w=up_worker: self._cleanup_aux(w))
        up_worker.start()

    def _cleanup_aux(self, worker):
        if worker in self._aux_workers:
            self._aux_workers.remove(worker)
        worker.deleteLater()

    def _remove_attachment(self, path: str):
        if path in self.attachments:
            self.attachments.remove(path)
        self._refresh_attachment_chips()

    def _refresh_attachment_chips(self):
        while self.att_layout.count() > 2:
            item = self.att_layout.takeAt(1)
            if item.widget():
                item.widget().deleteLater()

        total_bytes = 0
        for p in self.attachments:
            try:
                sz = os.path.getsize(p)
            except OSError:
                sz = 0
            total_bytes += sz
            size_label = f"{sz / (1024 * 1024):.1f} MB" if sz >= 1024 * 1024 else f"{sz / 1024:.0f} KB"
            chip = QPushButton(f"📎 {os.path.basename(p)} ({size_label})  ✕")
            chip.clicked.connect(lambda _c=False, path=p: self._remove_attachment(path))
            self.att_layout.insertWidget(self.att_layout.count() - 1, chip)

        self.att_container.setVisible(bool(self.attachments))
        total_mb = total_bytes / (1024.0 * 1024.0)
        if total_mb > 20.0:
            self.lbl_status.setText(self.i18n.t("large_attach_warn").format(mb=total_mb))

    def _send_clicked(self):
        account_id = self.combo_from.currentData()
        to_list = [x.strip() for x in self.edit_to.text().split(",") if x.strip()]
        cc_list = [x.strip() for x in self.edit_cc.text().split(",") if x.strip()]
        bcc_list = [x.strip() for x in self.edit_bcc.text().split(",") if x.strip()]
        subject = self.edit_subject.text().strip()
        html_body = self.editor.toHtml()

        if not account_id or not (to_list or cc_list or bcc_list):
            return

        use_sign = self.chk_pgp_sign.isChecked()
        use_encrypt = self.chk_pgp_encrypt.isChecked()
        attach_pub = self.chk_attach_pubkey.isChecked()
        if (use_sign or use_encrypt or attach_pub) and self.pgp_engine:
            if not self.pgp_engine.is_available():
                QMessageBox.warning(self, self.i18n.t("err_title"), self.i18n.t("pgp_not_installed"))
                return
            if use_encrypt:
                all_r = to_list + cc_list + bcc_list
                missing = [r for r in all_r if not self.pgp_engine.find_key_for_email(r, secret=False)]
                if missing:
                    QMessageBox.warning(
                        self,
                        self.i18n.t("err_title"),
                        self.i18n.t("pgp_missing_recip_key").format(emails=", ".join(missing)),
                    )
                    return

        self.btn_send.setEnabled(False)
        self.lbl_status.setText(self.i18n.t("status_sending"))

        worker = MailSendWorker(
            self.mail_engine, account_id, to_list, cc_list,
            subject, html_body, dict(self.inline_images), list(self.attachments),
            pgp_sign=use_sign, pgp_encrypt=use_encrypt,
            bcc_addrs=bcc_list, in_reply_to=self._in_reply_to,
            references=self._references, attach_public_key=attach_pub,
        )
        self._send_worker = worker
        worker.send_finished.connect(self._on_send_finished)
        worker.send_error.connect(self._on_send_error)
        worker.finished.connect(lambda w=worker: self._on_send_worker_finished(w))
        worker.start()

    def _on_send_worker_finished(self, worker: MailSendWorker):
        if self._send_worker is worker:
            self._send_worker = None
        try:
            worker.deleteLater()
        except RuntimeError:
            pass

    def _cleanup_cloud_temps(self):
        for d in list(self._temp_cloud_dirs):
            shutil.rmtree(d, ignore_errors=True)
        self._temp_cloud_dirs.clear()

    def _on_send_finished(self):
        self._send_worker = None
        self._draft_timer.stop()
        if self._draft_id is not None:
            self.db.delete_draft(self._draft_id)
            self._draft_id = None
        self._cleanup_cloud_temps()
        self.accept()

    def _on_send_error(self, err: str):
        self._send_worker = None
        if self.isVisible():
            self.btn_send.setEnabled(True)
            self.lbl_status.setText("")
            QMessageBox.critical(self, self.i18n.t("err_title"), err)

    def _detach_active_worker(self):
        self._draft_timer.stop()
        worker = self._send_worker
        self._send_worker = None
        running = False
        if worker is not None:
            try:
                running = worker.isRunning()
            except RuntimeError:
                running = False
        if worker is not None and running:
            try:
                worker.send_finished.disconnect(self._on_send_finished)
            except (RuntimeError, TypeError):
                pass
            try:
                worker.send_error.disconnect(self._on_send_error)
            except (RuntimeError, TypeError):
                pass
            worker.setParent(None)
            self._detached_workers.append(worker)
            worker.finished.connect(
                lambda w=worker: (
                    self._detached_workers.remove(w) if w in self._detached_workers else None,
                    self._cleanup_cloud_temps(),
                )
            )
        else:
            self._cleanup_cloud_temps()

    def reject(self):
        self._detach_active_worker()
        super().reject()

    def closeEvent(self, event):
        self._detach_active_worker()
        super().closeEvent(event)
