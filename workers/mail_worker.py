import time
import socket
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Dict, Tuple, Optional, Any
from PySide6.QtCore import Qt, QThread, Signal
from core.mail_motoru import MailEngine
from core.db_manager import DatabaseManager
from core.pgp_motoru import PGPEngine
from core.logging_utils import get_logger

logger = get_logger(__name__)


class MailSyncWorker(QThread):
    sync_finished = Signal(list)
    sync_error = Signal(str)

    def __init__(self, db: DatabaseManager, engine: MailEngine,
                 quick_idle: bool = False, target_account_ids: Optional[List[int]] = None):
        super().__init__()
        self.db = db
        self.engine = engine
        self.quick_idle = quick_idle
        self.target_account_ids = set(target_account_ids) if target_account_ids else None

    def _sync_account_with_retry(self, account: Dict) -> List[Dict[str, str]]:
        try:
            return self.engine.sync_account(account, quick_idle=self.quick_idle)
        except Exception as first_exc:
            err_lower = str(first_exc).lower()
            transient_markers = ("capability", "connection", "eof", "reset", "timed out", "101", "unreachable", "abort")
            if not self.isInterruptionRequested() and any(m in err_lower for m in transient_markers):
                time.sleep(1.2)
                return self.engine.sync_account(account, quick_idle=self.quick_idle)
            raise

    def run(self):
        try:
            accounts = self.db.get_accounts()
            if self.target_account_ids is not None:
                accounts = [a for a in accounts if a["id"] in self.target_account_ids]
            if not accounts:
                self.sync_finished.emit([])
                return

            new_items: List[Dict[str, str]] = []
            errors: List[str] = []
            workers = min(3, len(accounts))

            with ThreadPoolExecutor(max_workers=workers) as pool:
                future_map = {
                    pool.submit(self._sync_account_with_retry, acc): acc
                    for acc in accounts
                    if not self.isInterruptionRequested()
                }
                for fut in as_completed(future_map):
                    if self.isInterruptionRequested():
                        break
                    acc = future_map[fut]
                    try:
                        items = fut.result()
                        if items:
                            new_items.extend(items)
                    except Exception as acc_exc:
                        logger.warning("Sync error on %s: %s", acc.get("email_address"), acc_exc)
                        errors.append(f"{acc.get('display_name', acc.get('email_address', 'Account'))}: {acc_exc}")

            if errors and not new_items:
                self.sync_error.emit(" | ".join(errors))
            else:
                self.sync_finished.emit(new_items)
        except Exception as exc:
            self.sync_error.emit(str(exc))


class MailSendWorker(QThread):
    send_finished = Signal()
    send_error = Signal(str)

    def __init__(self, engine: MailEngine, account_id: int, to_addrs: List[str], cc_addrs: List[str],
                 subject: str, html_content: str, inline_images: Dict[str, str], attachments: List[str],
                 pgp_sign: bool = False, pgp_encrypt: bool = False,
                 bcc_addrs: Optional[List[str]] = None, in_reply_to: str = "",
                 references: str = "", attach_public_key: bool = False):
        super().__init__()
        self.engine = engine
        self.account_id = account_id
        self.to_addrs = to_addrs
        self.cc_addrs = cc_addrs
        self.bcc_addrs = bcc_addrs or []
        self.subject = subject
        self.html_content = html_content
        self.inline_images = inline_images
        self.attachments = attachments
        self.pgp_sign = pgp_sign
        self.pgp_encrypt = pgp_encrypt
        self.in_reply_to = in_reply_to
        self.references = references
        self.attach_public_key = attach_public_key

    def run(self):
        try:
            self.engine.send_email(
                self.account_id, self.to_addrs, self.cc_addrs,
                self.subject, self.html_content, self.inline_images, self.attachments,
                pgp_sign=self.pgp_sign, pgp_encrypt=self.pgp_encrypt,
                bcc_addrs=self.bcc_addrs, in_reply_to=self.in_reply_to,
                references=self.references, attach_public_key=self.attach_public_key,
            )
            self.send_finished.emit()
        except Exception as exc:
            self.send_error.emit(str(exc))


class MailActionWorker(QThread):
    action_done = Signal()
    action_error = Signal(str)

    def __init__(self, engine: MailEngine, action_type: str, targets: List[Tuple[int, str, int]],
                 seen: bool = True, flagged: bool = True, target_role: str = ""):
        super().__init__()
        self.engine = engine
        self.action_type = action_type
        self.targets = targets
        self.seen = seen
        self.flagged = flagged
        self.target_role = target_role

    def run(self):
        try:
            if not self.targets or self.isInterruptionRequested():
                self.action_done.emit()
                return
            if self.action_type == "mark_seen":
                self.engine.mark_seen_batch(self.targets, self.seen)
            elif self.action_type == "mark_flagged":
                self.engine.mark_flagged_batch(self.targets, self.flagged)
            elif self.action_type == "delete":
                self.engine.delete_batch(self.targets)
            elif self.action_type == "move_role" and self.target_role:
                self.engine.move_to_role_batch(self.targets, self.target_role)
            elif self.action_type == "empty_trash":
                folder_targets = [(acc_id, imap_path) for acc_id, imap_path, _uid in self.targets]
                self.engine.empty_trash_folders_batch(folder_targets)
            self.action_done.emit()
        except Exception as exc:
            logger.warning("IMAP action '%s' failed: %s", self.action_type, exc)
            self.action_error.emit(str(exc))


class MailReadWorker(QThread):
    """Reads, decrypts, verifies, and sanitizes a cached .eml file off the UI thread."""
    read_ready = Signal(int, dict, bool)  # (request_seq, parsed_eml, has_sender_key)
    read_error = Signal(int, str)

    def __init__(self, engine: MailEngine, pgp_engine: Optional[PGPEngine], request_seq: int,
                 eml_rel_path: str, sender_email: str, allow_remote_images: bool = False):
        super().__init__()
        self.engine = engine
        self.pgp_engine = pgp_engine
        self.request_seq = request_seq
        self.eml_rel_path = eml_rel_path
        self.sender_email = sender_email
        self.allow_remote_images = allow_remote_images

    def run(self):
        try:
            if self.eml_rel_path:
                parsed = self.engine.read_cached_eml(
                    self.eml_rel_path,
                    expected_sender=self.sender_email,
                    allow_remote_images=self.allow_remote_images,
                )
            else:
                parsed = {
                    "html": "",
                    "text": "",
                    "inline_cids": {},
                    "attachments": {},
                    "raw_html": "",
                    "pgp_status": {},
                    "attached_pgp_keys": [],
                    "has_blocked_remote_images": False,
                    "headers": {},
                }
            has_sender_key = bool(
                self.pgp_engine
                and self.pgp_engine.is_available()
                and self.pgp_engine.find_key_for_email(self.sender_email, secret=False)
            )
            if not self.isInterruptionRequested():
                self.read_ready.emit(self.request_seq, parsed, has_sender_key)
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.read_error.emit(self.request_seq, str(exc))


class AccountTestWorker(QThread):
    test_success = Signal(str)
    test_error = Signal(str)

    def __init__(self, engine: MailEngine, email_addr: str, password: str,
                 imap_host: str, imap_port: int, smtp_host: str, smtp_port: int):
        super().__init__()
        self.engine = engine
        self.email_addr = email_addr
        self.password = password
        self.imap_host = imap_host
        self.imap_port = imap_port
        self.smtp_host = smtp_host
        self.smtp_port = smtp_port

    def run(self):
        try:
            msg = self.engine.test_account_connection(
                self.email_addr, self.password,
                self.imap_host, self.imap_port,
                self.smtp_host, self.smtp_port,
            )
            self.test_success.emit(msg)
        except Exception as exc:
            self.test_error.emit(str(exc))


class PGPKeyGenWorker(QThread):
    key_generated = Signal(int, str, str)  # (account_id, email, fingerprint)
    key_error = Signal(str)

    def __init__(self, pgp_engine: PGPEngine, account_id: int, full_name: str,
                 email_addr: str, passphrase: str = "", expire_date: str = "2y"):
        super().__init__()
        self.pgp_engine = pgp_engine
        self.account_id = account_id
        self.full_name = full_name
        self.email_addr = email_addr
        self.passphrase = passphrase
        self.expire_date = expire_date

    def run(self):
        try:
            fp = self.pgp_engine.generate_keypair(
                self.full_name, self.email_addr,
                passphrase=self.passphrase, expire_date=self.expire_date,
            )
            self.key_generated.emit(self.account_id, self.email_addr, fp)
        except Exception as exc:
            self.key_error.emit(str(exc))


class _SingleAccountIdleThread(QThread):
    activity_detected = Signal(int)

    def __init__(self, db: DatabaseManager, engine: MailEngine, account: Dict, parent=None):
        super().__init__(parent)
        self.db = db
        self.engine = engine
        self.account = dict(account)
        self._stop_event = threading.Event()
        self._sock_lock = threading.Lock()
        self._active_sock: Optional[socket.socket] = None

    def stop_gracefully(self):
        self.requestInterruption()
        self._stop_event.set()
        with self._sock_lock:
            sock = self._active_sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass

    def run(self):
        acc_id = self.account["id"]
        email_addr = self.account.get("email_address", f"id={acc_id}")
        backoff = 3

        while not self._stop_event.is_set() and not self.isInterruptionRequested():
            try:
                inbox_folder = self.db.get_folder_by_role(acc_id, "INBOX")
                imap_path = inbox_folder["imap_path"] if inbox_folder else "INBOX"
                with self.engine._open_imap(self.account, initial_folder=imap_path, socket_timeout=75) as mailbox:
                    raw_sock = getattr(getattr(mailbox, "client", None), "sock", None)
                    with self._sock_lock:
                        self._active_sock = raw_sock
                    try:
                        if self._stop_event.is_set() or self.isInterruptionRequested():
                            break
                        logger.info("[IMAP IDLE] Listening on %s (%s)", email_addr, imap_path)
                        backoff = 3
                        while not self._stop_event.is_set() and not self.isInterruptionRequested():
                            responses = mailbox.idle.wait(timeout=25)
                            if self._stop_event.is_set() or self.isInterruptionRequested():
                                break
                            if responses:
                                logger.info("[IMAP IDLE] Push event on %s", email_addr)
                                self.activity_detected.emit(acc_id)
                                self._stop_event.wait(0.8)
                    finally:
                        with self._sock_lock:
                            self._active_sock = None
            except Exception as exc:
                if self._stop_event.is_set() or self.isInterruptionRequested():
                    break
                err_msg = str(exc)
                low_err = err_msg.lower()
                if "* bye" in low_err or "eof occurred" in low_err:
                    self._stop_event.wait(2.0)
                    continue
                logger.warning("[IMAP IDLE] Error on %s: %s", email_addr, err_msg)
                if any(k in low_err for k in ("re-authenticate", "no refresh token", "oauth refresh failed")):
                    self._stop_event.wait(60)
                else:
                    self._stop_event.wait(backoff)
                    backoff = min(backoff * 2, 60)


class MailIdleWorker(QThread):
    activity_detected = Signal(int)

    def __init__(self, db: DatabaseManager, engine: MailEngine, parent=None):
        super().__init__(parent)
        self.db = db
        self.engine = engine
        self._stop_event = threading.Event()
        self._sub_workers: List[_SingleAccountIdleThread] = []

    def requestInterruption(self):
        super().requestInterruption()
        self._stop_event.set()
        for w in list(self._sub_workers):
            w.stop_gracefully()

    def run(self):
        accounts = self.db.get_accounts()
        if not accounts or self.isInterruptionRequested():
            return

        for acc in accounts:
            if self.isInterruptionRequested():
                break
            sub = _SingleAccountIdleThread(self.db, self.engine, acc)
            sub.activity_detected.connect(self.activity_detected, Qt.QueuedConnection)
            self._sub_workers.append(sub)
            sub.start()

        while not self.isInterruptionRequested() and not self._stop_event.is_set():
            self._stop_event.wait(0.5)

        for sub in list(self._sub_workers):
            sub.stop_gracefully()
        for sub in list(self._sub_workers):
            sub.wait(2500)
            sub.deleteLater()
        self._sub_workers.clear()
