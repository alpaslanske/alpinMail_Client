import logging
import os
import sqlite3
import stat
import tempfile
import unittest
from email.message import EmailMessage

from core.contacts_motoru import _safe_xml_fromstring, validate_carddav_url
from core.db_manager import DatabaseManager
from core.html_sanitizer import sanitize_html_for_browser, sanitize_html_for_qt
from core.logging_utils import _RedactingFilter
from core.mail_motoru import MailEngine
from core.oauth_motoru import validate_tenant_id
from core.pgp_motoru import PGPEngine
from core.security import CredentialCipher


class TestSecurityAndSanitizer(unittest.TestCase):
    def test_html_sanitizer_strips_scripts_and_breakout(self):
        malicious = (
            "<script>alert(1)</script>"
            "<b onclick='alert(2)' style='background-image:url(https://evil/t.png)'>Bold</b>"
            "<a href='https://example.com\" onmouseover=\"alert(3)'>Link</a>"
            "<a href='javascript:alert(4)'>BadLink</a>"
            "<img src='https://tracker.example/pixel.gif'>"
            "<img src='cid:img_123'>"
        )
        safe, blocked = sanitize_html_for_qt(malicious, allow_remote_images=False)
        self.assertTrue(blocked)
        self.assertNotIn("<script", safe.lower())
        self.assertNotIn("alert(1)", safe)
        self.assertNotIn("onclick", safe.lower())
        self.assertNotIn("javascript:", safe.lower())
        self.assertNotIn("tracker.example", safe)
        self.assertNotIn("background-image", safe.lower())
        self.assertIn('src="cid:img_123"', safe)
        self.assertIn("&quot;", safe)

        safe_allow, blocked_allow = sanitize_html_for_qt(malicious, allow_remote_images=True)
        self.assertFalse(blocked_allow)
        self.assertIn('src="https://tracker.example/pixel.gif"', safe_allow)

    def test_browser_preview_csp(self):
        doc = sanitize_html_for_browser("<script>evil()</script><p>Hello</p>")
        self.assertIn("script-src 'none'", doc)
        self.assertNotIn("evil()", doc)
        self.assertIn("<p>Hello</p>", doc)

    def test_master_password_vault_lifecycle(self):
        with tempfile.TemporaryDirectory() as td:
            key_file = os.path.join(td, "secret.key")
            c1 = CredentialCipher(key_path=key_file)
            self.assertFalse(c1.is_locked())
            mode = stat.S_IMODE(os.stat(key_file).st_mode)
            self.assertEqual(mode, 0o600)

            tok = c1.encrypt("my-imap-app-pass")
            c1.set_master_password("StrongMaster#2026")
            self.assertTrue(c1.is_master_password_enabled())

            c2 = CredentialCipher(key_path=key_file)
            self.assertTrue(c2.is_locked())
            self.assertFalse(c2.unlock("wrong-pass"))
            self.assertTrue(c2.unlock("StrongMaster#2026"))
            self.assertEqual(c2.decrypt(tok), "my-imap-app-pass")

            # Disable master password and confirm seamless decryption
            c2.set_master_password("")
            c3 = CredentialCipher(key_path=key_file)
            self.assertFalse(c3.is_locked())
            self.assertEqual(c3.decrypt(tok), "my-imap-app-pass")

    def test_oauth_and_carddav_validators(self):
        self.assertEqual(validate_tenant_id("common"), "common")
        self.assertEqual(validate_tenant_id("contoso.onmicrosoft.com"), "contoso.onmicrosoft.com")
        with self.assertRaises(ValueError):
            validate_tenant_id("../evil")
        with self.assertRaises(ValueError):
            validate_tenant_id("tenant@attacker.com")

        self.assertEqual(validate_carddav_url("https://carddav.example.com/dav"), "https://carddav.example.com/dav")
        self.assertEqual(validate_carddav_url("http://127.0.0.1:5232/dav"), "http://127.0.0.1:5232/dav")
        with self.assertRaises(ValueError):
            validate_carddav_url("http://insecure.example.com/dav")

    def test_xml_xxe_rejected(self):
        xxe = '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><r>&xxe;</r>'
        root = _safe_xml_fromstring(xxe)
        self.assertNotIn("root:", root.text or "")

    def test_log_redaction_filter(self):
        flt = _RedactingFilter()
        rec = logging.LogRecord("test", logging.INFO, "", 0, "Header Bearer secretToken123 password=myPass!", (), None)
        flt.filter(rec)
        self.assertNotIn("secretToken123", rec.msg)
        self.assertNotIn("myPass!", rec.msg)
        self.assertIn("[REDACTED]", rec.msg)


class TestDatabaseAndPerformance(unittest.TestCase):
    def test_db_fts5_chunked_in_batch_contacts_and_drafts(self):
        with tempfile.TemporaryDirectory() as td:
            db_file = os.path.join(td, "test.db")
            db = DatabaseManager(db_path=db_file)
            try:
                acc_id = db.add_account(
                    "Work", "Alice", "alice@example.com",
                    "imap.example.com", 993, "smtp.example.com", 465, b"enc",
                    signature_html="<b>Best, Alice</b>"
                )
                fid = db.upsert_folder(acc_id, "INBOX", "INBOX", "INBOX")

                # Insert 1200 messages in a batch to test chunked IN (...) > 999
                batch = []
                for uid in range(1, 1201):
                    batch.append((
                        {
                            "account_id": acc_id,
                            "folder_id": fid,
                            "uid": uid,
                            "sender_name": "Bob" if uid == 42 else "User",
                            "sender_email": f"u{uid}@example.com",
                            "recipients": ["alice@example.com"],
                            "subject": "Quarterly Report Alpha" if uid == 42 else f"Msg {uid}",
                            "snippet": "Important financial metrics" if uid == 42 else "Body text",
                            "timestamp": 1700000000 + uid,
                            "is_read": False,
                            "is_starred": uid == 42,
                        },
                        [{"filename": "report.pdf", "content_type": "application/pdf", "size_bytes": 1234}] if uid == 42 else []
                    ))
                inserted = db.insert_messages_batch(batch, folder_id=fid, max_uid_seen=1200)
                self.assertEqual(len(inserted), 1200)

                # FTS5 search + filters
                hits = db.query_messages(role_filter="INBOX", search_text="Quarterly", only_starred=True, only_with_attachments=True)
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0]["uid"], 42)

                # Chunked sync_folder_read_states across > 999 rows
                changed = db.sync_folder_read_states(fid, seen_uids=set(range(1, 1101)), min_uid_scope=1)
                self.assertEqual(changed, 1100)

                # Chunked prune_missing_folder_uids across > 999 rows
                pruned = db.prune_missing_folder_uids(fid, server_uids={42}, min_uid_scope=1)
                self.assertEqual(pruned, 1199)

                # Batch contacts upsert
                c_added = db.upsert_contacts_batch([
                    {"email": f"c{i}@example.com", "full_name": f"Contact {i}", "source": "test"}
                    for i in range(250)
                ])
                self.assertEqual(c_added, 250)
                deleted = db.delete_contacts_bulk([c["id"] for c in db.query_contacts()])
                self.assertEqual(deleted, 250)

                # Drafts CRUD
                did = db.save_draft(acc_id, "bob@example.com", "", "secret@example.com", "Draft Subj", "<p>Hi</p>")
                self.assertEqual(len(db.list_drafts()), 1)
                db.delete_draft(did)
                self.assertEqual(len(db.list_drafts()), 0)

                # Verify indexes exist
                with db._connect() as conn:
                    idx_names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
                self.assertIn("idx_attachments_message", idx_names)
                self.assertIn("idx_messages_folder_read", idx_names)
                self.assertIn("idx_messages_starred", idx_names)

                # Test empty_trash_folders (single account trash vs unified all-accounts trash)
                acc2_id = db.add_account("Personal", "Bob", "bob@example.com", "imap2.test", 993, "smtp2.test", 465, b"enc")
                trash1 = db.upsert_folder(acc_id, "[Gmail]/Trash", "Trash", "TRASH")
                trash2 = db.upsert_folder(acc2_id, "Trash", "Trash", "TRASH")
                db.insert_messages_batch([
                    ({"account_id": acc_id, "folder_id": trash1, "uid": 10, "sender_email": "x@y.com", "subject": "T1", "timestamp": 1700001000}, []),
                    ({"account_id": acc2_id, "folder_id": trash2, "uid": 20, "sender_email": "x@y.com", "subject": "T2", "timestamp": 1700002000}, []),
                    ({"account_id": acc2_id, "folder_id": trash2, "uid": 21, "sender_email": "x@y.com", "subject": "T3", "timestamp": 1700002001}, []),
                ])
                # Empty only account 1's trash
                t_single = db.empty_trash_folders(folder_ids=[trash1])
                self.assertEqual(t_single, [(acc_id, "[Gmail]/Trash")])
                self.assertEqual(len(db.query_messages(folder_id=trash1)), 0)
                self.assertEqual(len(db.query_messages(folder_id=trash2)), 2)

                # Re-insert into trash1 and empty ALL trash bins (Unified Trash)
                db.insert_messages_batch([
                    ({"account_id": acc_id, "folder_id": trash1, "uid": 11, "sender_email": "x@y.com", "subject": "T1b", "timestamp": 1700003000}, []),
                ])
                t_all = db.empty_trash_folders(folder_ids=None)
                self.assertEqual(set(t_all), {(acc_id, "[Gmail]/Trash"), (acc2_id, "Trash")})
                self.assertEqual(len(db.query_messages(role_filter="TRASH")), 0)
                # INBOX message (uid=42) must remain untouched
                self.assertEqual(len(db.query_messages(folder_id=fid)), 1)
            finally:
                db.close_all()


class TestOpenPGPSecurity(unittest.TestCase):
    def test_pgp_inspect_no_autoimport_and_mismatch(self):
        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2:
            gpg_sender = PGPEngine(homedir=td1)
            if not gpg_sender.is_available():
                self.skipTest("gpg binary not available")

            fpr = gpg_sender.generate_keypair("Alice\nName-Comment: Injected", "alice@example.com", expire_date="1y")
            self.assertEqual(len(fpr), 40)

            # Reject CLI argument injection
            with self.assertRaises(ValueError):
                gpg_sender.export_public_key("--list-keys")

            pub_armored = gpg_sender.export_public_key(fpr)

            # Second keyring inspects without importing
            gpg_receiver = PGPEngine(homedir=td2)
            inspected = gpg_receiver.inspect_key_data(pub_armored.encode("utf-8"))
            self.assertEqual(len(inspected), 1)
            self.assertEqual(inspected[0]["fingerprint"], fpr)
            self.assertEqual(gpg_receiver.list_keys(secret=False), [])

            # Encrypt + sign, then verify sender mismatch detection
            cipher_txt = gpg_sender.encrypt_bytes(b"Secret Payload", [fpr], signer_email=fpr)
            plain_ok, sig_ok = gpg_sender.decrypt_bytes(cipher_txt.encode("utf-8"), expected_sender="alice@example.com")
            self.assertEqual(plain_ok, b"Secret Payload")
            self.assertEqual(sig_ok["valid"], "yes")
            self.assertEqual(sig_ok["sender_mismatch"], "no")

            _, sig_mismatch = gpg_sender.decrypt_bytes(cipher_txt.encode("utf-8"), expected_sender="spoofed@evil.com")
            self.assertEqual(sig_mismatch["valid"], "yes")
            self.assertEqual(sig_mismatch["sender_mismatch"], "yes")

            # Verify read_cached_eml does NOT auto-import attached .asc key
            db_file = os.path.join(td2, "cache.db")
            db = DatabaseManager(db_path=db_file)
            cipher = CredentialCipher(key_path=os.path.join(td2, "secret.key"))
            engine = MailEngine(db, cipher, pgp_engine=gpg_receiver)
            try:
                msg = EmailMessage()
                msg["From"] = "alice@example.com"
                msg["To"] = "bob@example.com"
                msg["Subject"] = "My Key"
                msg.set_content("Here is my public key.")
                msg.add_attachment(pub_armored.encode("utf-8"), maintype="application", subtype="pgp-keys", filename="alice.asc")

                from config import EML_CACHE_DIR
                os.makedirs(os.path.join(EML_CACHE_DIR, "_test_tmp"), exist_ok=True)
                rel = os.path.join("_test_tmp", "test_key.eml")
                abs_p = os.path.join(EML_CACHE_DIR, rel)
                with open(abs_p, "wb") as f:
                    f.write(msg.as_bytes())
                try:
                    res = engine.read_cached_eml(rel, expected_sender="alice@example.com")
                    self.assertEqual(len(res["attached_pgp_keys"]), 1)
                    self.assertEqual(res["attached_pgp_keys"][0]["fingerprint"], fpr)
                    # Keyring must STILL be empty (no silent auto-import!)
                    self.assertEqual(gpg_receiver.list_keys(secret=False), [])
                finally:
                    if os.path.exists(abs_p):
                        os.remove(abs_p)
                    try:
                        os.rmdir(os.path.join(EML_CACHE_DIR, "_test_tmp"))
                    except OSError:
                        pass
            finally:
                db.close_all()


class TestOffscreenUISmoke(unittest.TestCase):
    def test_mainwindow_and_header_escaping(self):
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from unittest.mock import patch
        import config as app_config
        from PySide6.QtWidgets import QApplication
        from core.i18n import I18nManager
        from core.oauth_motoru import OAuthEngine
        from core.contacts_motoru import ContactsEngine
        from core.rclone_motoru import RcloneEngine
        from ui.main_window import MainWindow
        from ui.compose_dialog import ComposeDialog

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            tmp_settings = os.path.join(td, "settings.json")
            with patch.object(app_config, "SETTINGS_PATH", tmp_settings), \
                 patch.object(app_config, "_SETTINGS_CACHE", None), \
                 patch.object(app_config, "_SETTINGS_MTIME", 0.0):
                db = DatabaseManager(db_path=os.path.join(td, "ui.db"))
                cipher = CredentialCipher(key_path=os.path.join(td, "ui.key"))
                i18n = I18nManager("en")
                oauth = OAuthEngine(db, cipher)
                pgp = PGPEngine(homedir=os.path.join(td, "gnupg"))
                mail = MailEngine(db, cipher, oauth_engine=oauth, pgp_engine=pgp)
                contacts = ContactsEngine(db, cipher, oauth_engine=oauth)
                rclone = RcloneEngine()

                win = MainWindow(i18n, db, cipher, oauth, mail, contacts, rclone, pgp_engine=pgp)
                try:
                    # Verify XSS payloads in header are properly escaped
                    win.mail_tab._render_header_box(
                        {
                            "subject": "<img src=x onerror=alert(1)>",
                            "sender_name": "<b>Evil</b>",
                            "sender_email": "evil@example.com",
                            "account_label": "Main",
                            "account_email": "me@example.com",
                        },
                        {"signed": "yes", "valid": "yes", "signer": "<script>x</script>", "sender_mismatch": "no"},
                    )
                    rendered = win.mail_tab.lbl_header_box.text()
                    self.assertNotIn("<img src=x", rendered)
                    self.assertNotIn("<script>x</script>", rendered)
                    self.assertIn("&lt;img src=x", rendered)

                    # Switch theme via quick toggle (dark -> gray -> light -> dark) & Settings sync
                    win._toggle_theme_quick()
                    self.assertEqual(win.settings_tab.combo_theme.currentData(), "gray")
                    win._toggle_theme_quick()
                    self.assertEqual(win.settings_tab.combo_theme.currentData(), "light")
                    win._toggle_theme_quick()
                    self.assertEqual(win.settings_tab.combo_theme.currentData(), "dark")
                    i18n.set_language("tr")
                    win._on_language_changed("tr")

                    # Smoke test ComposeDialog creation & text color button placement
                    dlg = ComposeDialog(i18n, db, mail, rclone, contacts_engine=contacts, pgp_engine=pgp, parent=win)
                    self.assertEqual(dlg.btn_text_color.text(), "A")
                    dlg.close()

                    # Regression test: selecting multiple emails sequentially after MailReadWorker deleteLater()
                    import time as _time
                    import core.mail_motoru as mail_mod
                    acc_id = db.add_account("Test", "Me", "me@example.com", "imap.test", 993, "smtp.test", 465, cipher.encrypt("pw"))
                    fid = db.upsert_folder(acc_id, "INBOX", "INBOX", "INBOX")
                    eml_root = os.path.join(td, "eml_cache")
                    os.makedirs(os.path.join(eml_root, str(acc_id), "INBOX"), exist_ok=True)
                    with patch.object(mail_mod, "EML_CACHE_DIR", eml_root):
                        items = []
                        for idx, body_txt in enumerate(("First email body", "Second email body", "Third email body"), start=1):
                            rel = os.path.join(str(acc_id), "INBOX", f"{idx}.eml")
                            em = EmailMessage()
                            em["From"] = f"s{idx}@example.com"
                            em["To"] = "me@example.com"
                            em["Subject"] = f"Subject {idx}"
                            em.set_content(body_txt)
                            with open(os.path.join(eml_root, rel), "wb") as f:
                                f.write(em.as_bytes())
                            items.append((
                                {
                                    "account_id": acc_id,
                                    "folder_id": fid,
                                    "uid": idx,
                                    "sender_name": f"Sender {idx}",
                                    "sender_email": f"s{idx}@example.com",
                                    "recipients": ["me@example.com"],
                                    "subject": f"Subject {idx}",
                                    "snippet": body_txt,
                                    "timestamp": int(_time.time()) - (10 - idx),
                                    "is_read": True,
                                    "eml_rel_path": rel,
                                },
                                [],
                            ))
                        db.insert_messages_batch(items, folder_id=fid, max_uid_seen=3)
                        win.mail_tab.reload_message_list()
                        self.assertEqual(win.mail_tab.msg_table.rowCount(), 3)

                        expected_bodies = ["Third email body", "Second email body", "First email body"]
                        for row_idx, exp_body in enumerate(expected_bodies):
                            win.mail_tab.msg_table.selectRow(row_idx)
                            deadline = _time.time() + 3.0
                            while _time.time() < deadline:
                                app.processEvents()
                                if exp_body in win.mail_tab.viewer.toPlainText() and win.mail_tab._read_worker is None:
                                    break
                                _time.sleep(0.02)
                            self.assertIn(exp_body, win.mail_tab.viewer.toPlainText())

                        # Test column header sorting: Account (col 0) & chronological Date (col 4)
                        from PySide6.QtCore import Qt as _Qt
                        acc_b = db.add_account("AlphaAcc", "B", "b@example.com", "imap.test", 993, "smtp.test", 465, cipher.encrypt("pw"))
                        fid_b = db.upsert_folder(acc_b, "INBOX", "INBOX", "INBOX")
                        # Timestamp spanning month boundary so DD/MM/YYYY alphabetical order != chronological order
                        db.insert_messages_batch([(
                            {
                                "account_id": acc_b,
                                "folder_id": fid_b,
                                "uid": 99,
                                "sender_name": "Zed",
                                "sender_email": "zed@example.com",
                                "recipients": ["b@example.com"],
                                "subject": "AAA First Subject",
                                "snippet": "hi",
                                "timestamp": int(_time.time()) - 25 * 86400,
                                "is_read": True,
                                "eml_rel_path": "",
                            },
                            [],
                        )], folder_id=fid_b, max_uid_seen=99)
                        win.mail_tab.combo_time_filter.setCurrentIndex(win.mail_tab.combo_time_filter.findData("all"))
                        win.mail_tab.reload_message_list()
                        self.assertEqual(win.mail_tab.msg_table.rowCount(), 4)

                        win.mail_tab.reload_folder_tree()
                        self.assertEqual(win.mail_tab.unified_tree.topLevelItemCount(), 6)
                        self.assertEqual(win.mail_tab.accounts_tree.topLevelItemCount(), 2)
                        # Clicking an account folder clears unified_tree selection, and clicking back restores Unified Inbox
                        acc_node = win.mail_tab.accounts_tree.topLevelItem(0)
                        win.mail_tab._on_folder_clicked(acc_node.child(0))
                        self.assertEqual(len(win.mail_tab.unified_tree.selectedItems()), 0)
                        win.mail_tab._on_folder_clicked(win.mail_tab.unified_tree.topLevelItem(0))
                        self.assertEqual(len(win.mail_tab.accounts_tree.selectedItems()), 0)

                        # Sort by Account ascending -> AlphaAcc first
                        win.mail_tab.msg_table.sortItems(0, _Qt.AscendingOrder)
                        self.assertEqual(win.mail_tab.msg_table.item(0, 0).text(), "AlphaAcc")

                        # Sort by Account descending -> Test first
                        win.mail_tab.msg_table.sortItems(0, _Qt.DescendingOrder)
                        self.assertEqual(win.mail_tab.msg_table.item(0, 0).text(), "Test")

                        # Sort by Subject ascending -> AAA First Subject first
                        win.mail_tab.msg_table.sortItems(3, _Qt.AscendingOrder)
                        self.assertEqual(win.mail_tab.msg_table.item(0, 3).text(), "AAA First Subject")

                        # Sort by Date ascending -> oldest message (25 days ago) first
                        win.mail_tab.msg_table.sortItems(4, _Qt.AscendingOrder)
                        self.assertEqual(win.mail_tab.msg_table.item(0, 3).text(), "AAA First Subject")

                        # Test rich-text Writer signature preservation through Settings -> DB -> Settings & Compose
                        writer_html = (
                            '<p><span style="font-weight:700; color:#1d4ed8; font-size:14pt;">Dr. Alpaslan</span><br>'
                            '<i>Senior Engineer</i></p>'
                        )
                        win.settings_tab._load_accounts_list()
                        win.settings_tab._on_account_clicked(win.settings_tab.list_accounts.item(0))
                        win.settings_tab.edit_signature.setHtml(writer_html)
                        win.settings_tab._save_or_update_account()
                        # Reload account into Settings and verify rich formatting survived
                        win.settings_tab._on_account_clicked(win.settings_tab.list_accounts.item(0))
                        reloaded_sig = win.settings_tab.edit_signature.toHtml()
                        self.assertIn("Dr. Alpaslan", reloaded_sig)
                        self.assertIn("#1d4ed8", reloaded_sig.lower())
                        self.assertIn("font-style:italic", reloaded_sig.replace(" ", "").lower())
                        # Verify ComposeDialog inserts formatted signature cleanly
                        dlg2 = ComposeDialog(
                            i18n, db, mail, rclone, contacts_engine=contacts, pgp_engine=pgp,
                            default_account_id=acc_id, parent=win
                        )
                        comp_html = dlg2.editor.toHtml()
                        self.assertIn("Dr. Alpaslan", comp_html)
                        self.assertIn("#1d4ed8", comp_html.lower())
                        dlg2.close()
                finally:
                    win._force_quit = True
                    try:
                        win.settings_tab.accounts_updated.disconnect()
                    except (RuntimeError, TypeError):
                        pass
                    app.processEvents()
                    win.mail_tab.shutdown_workers()
                    win.contacts_tab.shutdown_workers()
                    win.cloud_tab.shutdown_workers()
                    win.settings_tab.shutdown_workers()
                    db.close_all()
                    win.deleteLater()
                    app.processEvents()


if __name__ == "__main__":
    unittest.main()
