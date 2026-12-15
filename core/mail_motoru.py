import os
import re
import ssl
import html
import base64
import imaplib
import socket
import smtplib
import mimetypes
import datetime
import threading
from collections import OrderedDict
from email import policy
from email.parser import BytesParser
from email.message import EmailMessage
from email.utils import make_msgid, formataddr, format_datetime, getaddresses
from typing import List, Dict, Tuple, Optional, Any

from imap_tools import MailBox, AND
import docx

from config import EML_CACHE_DIR, load_settings
from core.db_manager import DatabaseManager
from core.security import CredentialCipher
from core.oauth_motoru import OAuthEngine
from core.pgp_motoru import PGPEngine
from core.html_sanitizer import sanitize_html_for_qt as _sanitize_html_strict, strip_html_to_text
from core.logging_utils import get_logger

logger = get_logger(__name__)

SPECIAL_USE_MAP = {
    "\\Sent": "SENT",
    "\\Trash": "TRASH",
    "\\Junk": "JUNK",
    "\\Drafts": "DRAFTS",
    "\\Archive": "ARCHIVE",
}

FALLBACK_FOLDER_NAMES = {
    "inbox": "INBOX",
    "sent": "SENT",
    "sent items": "SENT",
    "sent mail": "SENT",
    "gönderilmiş": "SENT",
    "gönderilmiş öğeler": "SENT",
    "gönderilmiş postalar": "SENT",
    "gönderilenler": "SENT",
    "trash": "TRASH",
    "deleted": "TRASH",
    "deleted items": "TRASH",
    "deleted messages": "TRASH",
    "bin": "TRASH",
    "çöp kutusu": "TRASH",
    "çöp": "TRASH",
    "silinenler": "TRASH",
    "silinmiş öğeler": "TRASH",
    "spam": "JUNK",
    "junk": "JUNK",
    "junk e-mail": "JUNK",
    "gereksiz": "JUNK",
    "drafts": "DRAFTS",
    "taslaklar": "DRAFTS",
    "archive": "ARCHIVE",
    "archives": "ARCHIVE",
    "arşiv": "ARCHIVE",
}


def sanitize_html_for_qt(raw_html: str, allow_remote_images: bool = False) -> str:
    """Backward-compatible wrapper returning sanitized HTML string."""
    safe_html, _ = _sanitize_html_strict(raw_html, allow_remote_images=allow_remote_images)
    return safe_html


def _resolve_ipv4(host: str, port: int) -> Optional[str]:
    try:
        infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
        if infos:
            return infos[0][4][0]
    except OSError:
        pass
    return None


class _IPv4SMTP_SSL(smtplib.SMTP_SSL):
    """Connects over IPv4 while preserving original DNS hostname for TLS SNI and cert verification."""
    def __init__(self, host: str, ipv4_ip: str, port: int, local_hostname: str, timeout: int, context: ssl.SSLContext):
        self._dial_ip = ipv4_ip
        super().__init__(host=host, port=port, local_hostname=local_hostname, timeout=timeout, context=context)

    def _get_socket(self, host, port, timeout):
        new_socket = socket.create_connection((self._dial_ip, port), timeout, self.source_address)
        return self.context.wrap_socket(new_socket, server_hostname=self._host)


class _IPv4SMTP(smtplib.SMTP):
    """Connects over IPv4 while preserving original DNS hostname for STARTTLS verification."""
    def __init__(self, host: str, ipv4_ip: str, port: int, local_hostname: str, timeout: int):
        self._dial_ip = ipv4_ip
        super().__init__(host=host, port=port, local_hostname=local_hostname, timeout=timeout)

    def _get_socket(self, host, port, timeout):
        return socket.create_connection((self._dial_ip, port), timeout, self.source_address)


class _IPv4IMAP4_SSL(imaplib.IMAP4_SSL):
    """IMAP4_SSL subclass connecting to IPv4 while keeping DNS hostname for SNI and certificate checks."""
    def __init__(self, host: str, ipv4_ip: str, port: int, ssl_context: ssl.SSLContext, timeout: int):
        self._dial_ip = ipv4_ip
        super().__init__(host=host, port=port, ssl_context=ssl_context, timeout=timeout)

    def _create_socket(self, timeout):
        sock = socket.create_connection((self._dial_ip, self.port), timeout)
        return self.ssl_context.wrap_socket(sock, server_hostname=self.host)


class _IPv4MailBox(MailBox):
    def __init__(self, host: str, ipv4_ip: str, port: int = 993, timeout: int = 15, ssl_context: Optional[ssl.SSLContext] = None):
        self._dial_ip = ipv4_ip
        super().__init__(host=host, port=port, timeout=timeout, ssl_context=ssl_context)

    def _get_mailbox_client(self) -> imaplib.IMAP4:
        ctx = self._ssl_context or ssl.create_default_context()
        return _IPv4IMAP4_SSL(self._host, self._dial_ip, self._port, ssl_context=ctx, timeout=self._timeout)


def _connect_smtp_socket(host: str, port: int, use_ssl: bool, timeout: int = 30):
    """Connects to SMTP with strict TLS verification, localhost EHLO, and SNI-safe IPv4 fallback."""
    ssl_ctx = ssl.create_default_context()

    def _dial(ipv4_ip: Optional[str] = None):
        if use_ssl:
            if ipv4_ip:
                srv = _IPv4SMTP_SSL(host, ipv4_ip, port, local_hostname="localhost", timeout=timeout, context=ssl_ctx)
            else:
                srv = smtplib.SMTP_SSL(host, port, local_hostname="localhost", timeout=timeout, context=ssl_ctx)
            srv.ehlo("localhost")
            return srv

        if ipv4_ip:
            srv = _IPv4SMTP(host, ipv4_ip, port, local_hostname="localhost", timeout=timeout)
        else:
            srv = smtplib.SMTP(host, port, local_hostname="localhost", timeout=timeout)
        srv.ehlo("localhost")
        srv.starttls(context=ssl_ctx)
        srv.ehlo("localhost")
        return srv

    try:
        return _dial()
    except OSError as exc:
        if getattr(exc, "errno", None) in (101, 113):
            ipv4_ip = _resolve_ipv4(host, port)
            if ipv4_ip and ipv4_ip != host:
                return _dial(ipv4_ip=ipv4_ip)
        raise


def classify_folder(imap_path: str, flags: Tuple[str, ...]) -> str:
    for flag in flags:
        if flag in SPECIAL_USE_MAP:
            return SPECIAL_USE_MAP[flag]
    leaf = imap_path.split("/")[-1].split(".")[-1].strip().lower()
    return FALLBACK_FOLDER_NAMES.get(leaf, "CUSTOM")


def _extract_raw_signed_part(raw_eml_bytes: bytes, boundary: str) -> Optional[bytes]:
    """Extracts the exact wire bytes of the first MIME part of a multipart/signed message (RFC 3156)."""
    if not boundary:
        return None
    delim = b"--" + boundary.encode("ascii", errors="ignore")
    idx1 = raw_eml_bytes.find(delim)
    if idx1 < 0:
        return None
    start = idx1 + len(delim)
    if raw_eml_bytes[start:start + 2] == b"\r\n":
        start += 2
    elif raw_eml_bytes[start:start + 1] == b"\n":
        start += 1
    else:
        return None

    idx2 = raw_eml_bytes.find(b"\r\n" + delim, start)
    if idx2 >= 0:
        return raw_eml_bytes[start:idx2]
    idx2 = raw_eml_bytes.find(b"\n" + delim, start)
    if idx2 >= 0:
        # Normalize LF to CRLF per RFC 3156 canonicalization
        return raw_eml_bytes[start:idx2].replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    return None


def docx_to_html_fragment(docx_path: str) -> str:
    """Converts a .docx file's paragraphs and tables into clean inline HTML."""
    doc = docx.Document(docx_path)
    parts = ['<div style="border-left: 3px solid #cbd5e1; padding-left: 12px; margin: 10px 0;">']
    for para in doc.paragraphs:
        text = html.escape(para.text.strip())
        if not text:
            continue
        style_name = (para.style.name or "").lower()
        if "heading 1" in style_name:
            parts.append(f"<h2>{text}</h2>")
        elif "heading 2" in style_name:
            parts.append(f"<h3>{text}</h3>")
        else:
            parts.append(f"<p>{text}</p>")

    for table in doc.tables:
        parts.append('<table border="1" cellpadding="5" cellspacing="0" style="border-collapse: collapse; margin: 8px 0;">')
        for row in table.rows:
            parts.append("<tr>")
            for cell in row.cells:
                parts.append(f"<td>{html.escape(cell.text.strip())}</td>")
            parts.append("</tr>")
        parts.append("</table>")

    parts.append("</div>")
    return "\n".join(parts)


class MailEngine:
    def __init__(self, db: DatabaseManager, cipher: CredentialCipher,
                 oauth_engine: Optional[OAuthEngine] = None, pgp_engine: Optional[PGPEngine] = None):
        self.db = db
        self.cipher = cipher
        self.oauth_engine = oauth_engine
        self.pgp_engine = pgp_engine
        self._eml_cache_lock = threading.RLock()
        self._eml_cache: "OrderedDict[Tuple[str, str, bool, float], Dict[str, Any]]" = OrderedDict()
        self._eml_cache_max = 64

    def get_cached_eml_if_ready(self, eml_rel_path: str, expected_sender: str = "",
                                allow_remote_images: bool = False) -> Optional[Dict[str, Any]]:
        """Non-blocking LRU memory cache lookup for instant email switching."""
        if not eml_rel_path:
            return None
        abs_path = os.path.join(EML_CACHE_DIR, eml_rel_path)
        try:
            mtime = os.path.getmtime(abs_path)
        except OSError:
            return None
        key = (eml_rel_path, (expected_sender or "").strip().lower(), bool(allow_remote_images), mtime)
        with self._eml_cache_lock:
            cached = self._eml_cache.get(key)
            if cached is not None:
                self._eml_cache.move_to_end(key)
                return cached
        return None

    def _open_imap(self, account: Dict[str, Any], initial_folder: Optional[str] = None, socket_timeout: int = 15) -> MailBox:
        imap_host = account["imap_host"].strip()
        if imap_host.startswith("http://") or imap_host.startswith("https://"):
            imap_host = "imap.gmail.com" if "gmail" in imap_host else imap_host.split("://", 1)[-1].rstrip("/")
        imap_port = int(account["imap_port"])
        ssl_ctx = ssl.create_default_context()

        def _connect_and_auth(ipv4_ip: Optional[str] = None) -> MailBox:
            if ipv4_ip:
                mb: MailBox = _IPv4MailBox(imap_host, ipv4_ip, port=imap_port, timeout=socket_timeout, ssl_context=ssl_ctx)
            else:
                mb = MailBox(imap_host, port=imap_port, timeout=socket_timeout, ssl_context=ssl_ctx)
            auth_type = account.get("auth_type", "password")
            if auth_type in ("oauth_google", "oauth_microsoft") and self.oauth_engine:
                token = self.oauth_engine.get_valid_access_token(account)
                return mb.xoauth2(account["email_address"], token, initial_folder=initial_folder)
            password = self.cipher.decrypt(account["encrypted_pass"])
            return mb.login(account["email_address"], password, initial_folder=initial_folder)

        try:
            return _connect_and_auth()
        except OSError as exc:
            if getattr(exc, "errno", None) in (101, 113):
                ipv4_ip = _resolve_ipv4(imap_host, imap_port)
                if ipv4_ip and ipv4_ip != imap_host:
                    return _connect_and_auth(ipv4_ip=ipv4_ip)
            raise

    def test_account_connection(self, email_address: str, password: str,
                                imap_host: str, imap_port: int,
                                smtp_host: str, smtp_port: int) -> str:
        """Verifies IMAP and SMTP connectivity, TLS certificates, and credentials."""
        ssl_ctx = ssl.create_default_context()
        imap_h = imap_host.strip()
        smtp_h = smtp_host.strip()

        with MailBox(imap_h, port=int(imap_port), timeout=15, ssl_context=ssl_ctx).login(email_address, password) as mb:
            folder_count = len(list(mb.folder.list()))

        use_ssl = int(smtp_port) == 465
        with _connect_smtp_socket(smtp_h, int(smtp_port), use_ssl=use_ssl, timeout=15) as srv:
            srv.login(email_address, password)

        return f"IMAP OK ({folder_count} folders) & SMTP OK"

    def wait_for_inbox_activity(self, account: Dict[str, Any], timeout_sec: int = 50) -> bool:
        inbox_folder = self.db.get_folder_by_role(account["id"], "INBOX")
        imap_path = inbox_folder["imap_path"] if inbox_folder else "INBOX"
        with self._open_imap(account, initial_folder=imap_path, socket_timeout=timeout_sec + 25) as mailbox:
            responses = mailbox.idle.wait(timeout=timeout_sec)
            return bool(responses)

    def sync_account(self, account: Dict[str, Any], initial_fetch_limit: int = 50,
                     include_junk: bool = True, quick_idle: bool = False) -> List[Dict[str, str]]:
        acc_id = account["id"]
        new_inbox_items: List[Dict[str, str]] = []
        cfg = load_settings()
        harvest_contacts = bool(cfg.get("imap_harvest_contacts", False))
        sync_roles = ("INBOX",) if quick_idle else (
            ("INBOX", "SENT", "TRASH", "ARCHIVE", "JUNK") if include_junk else ("INBOX", "SENT", "TRASH", "ARCHIVE")
        )

        with self._open_imap(account) as mailbox:
            target_folders = []
            if quick_idle:
                cached_folders = self.db.get_folders_for_account(acc_id)
                for cf in cached_folders:
                    if cf.get("canonical_role") == "INBOX":
                        target_folders.append((cf["id"], cf["imap_path"], "INBOX"))

            if not target_folders:
                folder_infos = mailbox.folder.list()
                for f in folder_infos:
                    if "\\Noselect" in f.flags:
                        continue
                    role = classify_folder(f.name, f.flags)
                    leaf_name = f.name.split("/")[-1].split(".")[-1]
                    folder_id = self.db.upsert_folder(acc_id, f.name, leaf_name, role)
                    if role in sync_roles:
                        target_folders.append((folder_id, f.name, role))

            for folder_id, imap_path, role in target_folders:
                status = mailbox.folder.set(imap_path)
                uid_validity = int(status.get("UIDVALIDITY", 0)) if isinstance(status, dict) else 0
                last_uid = self.db.check_and_update_uidvalidity(folder_id, uid_validity)
                min_cached_uid = self.db.get_min_folder_uid(folder_id)

                if min_cached_uid > 0:
                    scoped_uids_raw = mailbox.uids(AND(uid=f"{min_cached_uid}:*"))
                    server_uid_set = {int(u) for u in scoped_uids_raw if u}
                    self.db.prune_missing_folder_uids(folder_id, server_uid_set, min_uid_scope=min_cached_uid)

                    seen_uids_raw = mailbox.uids(AND(uid=f"{min_cached_uid}:*", seen=True))
                    seen_uid_set = {int(u) for u in seen_uids_raw if u}
                    flagged_uids_raw = mailbox.uids(AND(uid=f"{min_cached_uid}:*", flagged=True))
                    flagged_uid_set = {int(u) for u in flagged_uids_raw if u}
                    self.db.sync_folder_read_states(
                        folder_id, seen_uid_set, min_uid_scope=min_cached_uid, flagged_uids=flagged_uid_set
                    )

                    new_uids = [u for u in server_uid_set if u > last_uid]
                    if not new_uids:
                        continue
                    uid_range = f"{min(new_uids)}:{max(new_uids)}"
                    fetch_iter = mailbox.fetch(AND(uid=uid_range), mark_seen=False)
                else:
                    all_uids = mailbox.uids()
                    if not all_uids:
                        continue
                    recent_uids = all_uids[-initial_fetch_limit:]
                    uid_range = f"{min(recent_uids)}:{max(recent_uids)}"
                    seen_uids_raw = mailbox.uids(AND(uid=uid_range, seen=True))
                    seen_uid_set = {int(u) for u in seen_uids_raw if u}
                    fetch_iter = mailbox.fetch(AND(uid=uid_range), mark_seen=False)

                max_uid_seen = last_uid
                safe_folder_dir = re.sub(r"[^a-zA-Z0-9_-]", "_", role)
                target_dir = os.path.join(EML_CACHE_DIR, str(acc_id), safe_folder_dir)
                os.makedirs(target_dir, exist_ok=True)
                try:
                    os.chmod(target_dir, 0o700)
                except OSError:
                    pass

                batch_items: List[Tuple[Dict[str, Any], List[Dict[str, Any]]]] = []
                harvested_contacts: Dict[str, Dict[str, Any]] = {}

                # Stream messages one-by-one from generator instead of buffering entire folder in RAM
                for msg in fetch_iter:
                    if not msg.uid:
                        continue
                    uid_int = int(msg.uid)
                    if uid_int <= last_uid:
                        continue
                    max_uid_seen = max(max_uid_seen, uid_int)

                    rel_path = os.path.join(str(acc_id), safe_folder_dir, f"{uid_int}.eml")
                    abs_path = os.path.join(EML_CACHE_DIR, rel_path)
                    fd = os.open(abs_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "wb") as f_eml:
                        f_eml.write(msg.obj.as_bytes())

                    plain_text = msg.text or strip_html_to_text(msg.html or "")
                    snippet = " ".join(plain_text.split())[:200]
                    ts = int(msg.date.timestamp()) if msg.date else 0
                    is_read = ("\\Seen" in msg.flags) or (uid_int in seen_uid_set)
                    is_starred = "\\Flagged" in msg.flags

                    att_records = []
                    for att in msg.attachments:
                        att_records.append({
                            "filename": os.path.basename(att.filename or "unnamed.bin") or "unnamed.bin",
                            "content_type": att.content_type,
                            "size_bytes": len(att.payload or b""),
                            "is_inline": att.content_disposition == "inline" and bool(att.content_id),
                            "content_id": (att.content_id or "").strip("<>")
                        })

                    msg_record = {
                        "account_id": acc_id,
                        "folder_id": folder_id,
                        "uid": uid_int,
                        "message_id": msg.headers.get("message-id", [""])[0] if msg.headers else "",
                        "in_reply_to": msg.headers.get("in-reply-to", [""])[0] if msg.headers else "",
                        "sender_name": msg.from_values.name if msg.from_values else "",
                        "sender_email": msg.from_values.email if msg.from_values else msg.from_,
                        "recipients": list(msg.to or []),
                        "subject": msg.subject or "(No Subject)",
                        "snippet": snippet,
                        "timestamp": ts,
                        "is_read": is_read,
                        "is_starred": is_starred,
                        "eml_rel_path": rel_path
                    }
                    batch_items.append((msg_record, att_records))

                    if harvest_contacts:
                        s_email = (msg.from_values.email if msg.from_values else msg.from_) or ""
                        s_name = (msg.from_values.name if msg.from_values else "") or ""
                        if s_email and s_email.lower() != account["email_address"].lower():
                            harvested_contacts.setdefault(s_email.lower(), {
                                "email": s_email,
                                "full_name": s_name,
                                "source": "imap_harvest",
                                "account_id": acc_id,
                                "overwrite_existing": False,
                            })
                        for r_val in (msg.to_values or []):
                            if r_val.email and r_val.email.lower() != account["email_address"].lower():
                                harvested_contacts.setdefault(r_val.email.lower(), {
                                    "email": r_val.email,
                                    "full_name": r_val.name or "",
                                    "source": "imap_harvest",
                                    "account_id": acc_id,
                                    "overwrite_existing": False,
                                })

                inserted_ids = self.db.insert_messages_batch(
                    batch_items,
                    folder_id=folder_id,
                    max_uid_seen=max_uid_seen if max_uid_seen > last_uid else 0
                )
                if role == "INBOX" and inserted_ids:
                    for msg_rec, _ in batch_items:
                        sender_disp = (msg_rec.get("sender_name") or "").strip() or msg_rec.get("sender_email", "")
                        new_inbox_items.append({
                            "account": account.get("display_name", account.get("email_address", "")),
                            "sender": sender_disp,
                            "subject": msg_rec.get("subject") or "(No Subject)"
                        })

                if inserted_ids and harvested_contacts:
                    self.db.upsert_contacts_batch(harvested_contacts.values(), overwrite_existing=False)

        if not quick_idle:
            try:
                max_mb = int(cfg.get("eml_cache_max_mb", 500))
                if max_mb > 0:
                    self.db.prune_eml_cache(max_mb=max_mb)
            except Exception as exc:
                logger.warning("Cache pruning failed: %s", exc)

        return new_inbox_items

    def read_cached_eml(self, eml_rel_path: str, expected_sender: str = "",
                        allow_remote_images: bool = False) -> Dict[str, Any]:
        abs_path = os.path.join(EML_CACHE_DIR, eml_rel_path)
        if not os.path.exists(abs_path):
            return {
                "html": "<p><i>Cached .eml file missing on disk.</i></p>",
                "text": "",
                "inline_cids": {},
                "attachments": {},
                "raw_html": "",
                "pgp_status": {},
                "attached_pgp_keys": [],
                "has_blocked_remote_images": False,
                "headers": {},
            }

        mtime = os.path.getmtime(abs_path)
        cache_key = (eml_rel_path, (expected_sender or "").strip().lower(), bool(allow_remote_images), mtime)
        with self._eml_cache_lock:
            cached = self._eml_cache.get(cache_key)
            if cached is not None:
                self._eml_cache.move_to_end(cache_key)
                return cached

        with open(abs_path, "rb") as f:
            raw_bytes = f.read()
        parsed = BytesParser(policy=policy.default).parsebytes(raw_bytes)
        pgp_status: Dict[str, str] = {
            "encrypted": "no",
            "signed": "no",
            "valid": "no",
            "signer": "",
            "signer_fpr": "",
            "sender_mismatch": "no",
        }

        outer_headers = {
            "to": [addr for _n, addr in getaddresses(parsed.get_all("to", [])) if addr],
            "cc": [addr for _n, addr in getaddresses(parsed.get_all("cc", [])) if addr],
            "message_id": str(parsed.get("Message-ID", "")).strip(),
            "references": str(parsed.get("References", "")).strip(),
            "date": str(parsed.get("Date", "")).strip(),
        }

        effective_raw_for_sig = raw_bytes

        # 1. Handle PGP/MIME Encrypted (multipart/encrypted; protocol="application/pgp-encrypted")
        if parsed.get_content_type() == "multipart/encrypted" and self.pgp_engine and self.pgp_engine.is_available():
            subparts = list(parsed.iter_parts())
            for sp in subparts:
                if sp.get_content_type() == "application/octet-stream":
                    enc_payload = sp.get_payload(decode=True) or sp.get_content().encode("utf-8", errors="replace")
                    try:
                        decrypted_bytes, sig_info = self.pgp_engine.decrypt_bytes(
                            enc_payload, expected_sender=expected_sender
                        )
                        pgp_status["encrypted"] = "yes"
                        if sig_info.get("signed") == "yes":
                            pgp_status.update(sig_info)
                        effective_raw_for_sig = decrypted_bytes
                        parsed = BytesParser(policy=policy.default).parsebytes(decrypted_bytes)
                    except Exception as exc:
                        err_html = f"<p style='color:#f87171;'><b>PGP Decryption Error:</b> {html.escape(str(exc))}</p>"
                        return {
                            "html": err_html,
                            "text": str(exc),
                            "inline_cids": {},
                            "attachments": {},
                            "raw_html": err_html,
                            "pgp_status": pgp_status,
                            "attached_pgp_keys": [],
                            "has_blocked_remote_images": False,
                            "headers": outer_headers,
                        }
                    break

        # 2. Handle PGP/MIME Signed (multipart/signed; protocol="application/pgp-signature")
        if parsed.get_content_type() == "multipart/signed" and self.pgp_engine and self.pgp_engine.is_available():
            subparts = list(parsed.iter_parts())
            if len(subparts) >= 2 and subparts[1].get_content_type() == "application/pgp-signature":
                boundary = parsed.get_boundary() or ""
                raw_signed = _extract_raw_signed_part(effective_raw_for_sig, boundary)
                signed_part_bytes = raw_signed if raw_signed is not None else subparts[0].as_bytes(policy=policy.SMTP)
                sig_bytes = subparts[1].get_payload(decode=True) or subparts[1].get_content().encode("utf-8", errors="replace")
                try:
                    sig_info = self.pgp_engine.verify_detached(
                        signed_part_bytes, sig_bytes, expected_sender=expected_sender
                    )
                    if sig_info.get("valid") != "yes" and raw_signed is not None:
                        # Fallback attempt if wire bytes had non-standard normalization
                        fallback_info = self.pgp_engine.verify_detached(
                            subparts[0].as_bytes(policy=policy.SMTP), sig_bytes, expected_sender=expected_sender
                        )
                        if fallback_info.get("valid") == "yes":
                            sig_info = fallback_info
                    pgp_status.update(sig_info)
                except Exception:
                    pgp_status["signed"] = "yes"
                    pgp_status["valid"] = "no"
                parsed = subparts[0]

        html_body = ""
        text_body = ""
        inline_cids: Dict[str, Tuple[str, bytes]] = {}
        downloadable_files: Dict[str, bytes] = {}
        attached_pgp_keys: List[Dict[str, Any]] = []

        if parsed.is_multipart():
            for part in parsed.walk():
                ctype = part.get_content_type()
                disp = str(part.get("Content-Disposition", ""))
                cid = str(part.get("Content-ID", "")).strip("<>")
                raw_fname = part.get_filename()
                fname = os.path.basename(raw_fname.replace("\\", "/")) if raw_fname else None

                if ctype == "text/html" and "attachment" not in disp:
                    try:
                        html_body += part.get_content()
                    except Exception:
                        payload = part.get_payload(decode=True) or b""
                        html_body += payload.decode("utf-8", errors="replace")
                elif ctype == "text/plain" and "attachment" not in disp:
                    try:
                        text_body += part.get_content()
                    except Exception:
                        payload = part.get_payload(decode=True) or b""
                        text_body += payload.decode("utf-8", errors="replace")
                elif cid and ctype.startswith("image/"):
                    inline_cids[cid] = (ctype, part.get_payload(decode=True) or b"")
                elif fname:
                    payload_bytes = part.get_payload(decode=True) or b""
                    safe_name = fname or "unnamed.bin"
                    # Deduplicate attachment filenames cleanly
                    if safe_name in downloadable_files:
                        base, ext = os.path.splitext(safe_name)
                        idx = 2
                        while f"{base}_{idx}{ext}" in downloadable_files:
                            idx += 1
                        safe_name = f"{base}_{idx}{ext}"
                    downloadable_files[safe_name] = payload_bytes

                    # Inspect attached public OpenPGP keys WITHOUT auto-importing (prevents key poisoning!)
                    if (ctype == "application/pgp-keys" or safe_name.lower().endswith(".asc")) and self.pgp_engine and self.pgp_engine.is_available():
                        if b"BEGIN PGP PUBLIC KEY BLOCK" in payload_bytes:
                            inspected = self.pgp_engine.inspect_key_data(payload_bytes)
                            for k in inspected:
                                attached_pgp_keys.append({
                                    "filename": safe_name,
                                    "fingerprint": k["fingerprint"],
                                    "uid": k.get("uid", ""),
                                    "emails": k.get("emails", []),
                                    "key_bytes": payload_bytes,
                                })
        else:
            ctype = parsed.get_content_type()
            try:
                content = parsed.get_content()
            except Exception:
                content = (parsed.get_payload(decode=True) or b"").decode("utf-8", errors="replace")
            if ctype == "text/html":
                html_body = content
            else:
                text_body = content

        # Handle inline ASCII-armored PGP blocks in plain text bodies
        if "-----BEGIN PGP MESSAGE-----" in text_body and self.pgp_engine and self.pgp_engine.is_available():
            try:
                decrypted_bytes, sig_info = self.pgp_engine.decrypt_bytes(
                    text_body.encode("utf-8"), expected_sender=expected_sender
                )
                pgp_status["encrypted"] = "yes"
                if sig_info.get("signed") == "yes":
                    pgp_status.update(sig_info)
                text_body = decrypted_bytes.decode("utf-8", errors="replace")
                html_body = ""
            except Exception as exc:
                html_body = f"<p style='color:#f87171;'><b>PGP Decryption Error:</b> {html.escape(str(exc))}</p>"

        if not html_body:
            html_body = f"<pre style='white-space: pre-wrap; font-family: sans-serif;'>{html.escape(text_body)}</pre>"

        safe_html, has_blocked_remote = _sanitize_html_strict(html_body, allow_remote_images=allow_remote_images)
        result = {
            "html": safe_html,
            "text": text_body or strip_html_to_text(html_body),
            "inline_cids": inline_cids,
            "attachments": downloadable_files,
            "raw_html": html_body,
            "pgp_status": pgp_status,
            "attached_pgp_keys": attached_pgp_keys,
            "has_blocked_remote_images": has_blocked_remote,
            "headers": outer_headers,
        }
        with self._eml_cache_lock:
            self._eml_cache[cache_key] = result
            self._eml_cache.move_to_end(cache_key)
            while len(self._eml_cache) > self._eml_cache_max:
                self._eml_cache.popitem(last=False)
        return result

    # --- Batched IMAP Operations (1 connection per (account_id, imap_path)) ---
    @staticmethod
    def _group_targets(targets: List[Tuple[int, str, int]]) -> Dict[Tuple[int, str], List[int]]:
        grouped: Dict[Tuple[int, str], List[int]] = {}
        for account_id, imap_path, uid in targets:
            if uid and int(uid) > 0:
                grouped.setdefault((int(account_id), imap_path), []).append(int(uid))
        return grouped

    def mark_seen_batch(self, targets: List[Tuple[int, str, int]], seen: bool):
        for (account_id, imap_path), uids in self._group_targets(targets).items():
            account = self.db.get_account_by_id(account_id)
            if not account:
                continue
            with self._open_imap(account, initial_folder=imap_path) as mailbox:
                mailbox.flag([str(u) for u in uids], ["\\Seen"], seen, chunks=200)

    def mark_flagged_batch(self, targets: List[Tuple[int, str, int]], flagged: bool):
        for (account_id, imap_path), uids in self._group_targets(targets).items():
            account = self.db.get_account_by_id(account_id)
            if not account:
                continue
            with self._open_imap(account, initial_folder=imap_path) as mailbox:
                mailbox.flag([str(u) for u in uids], ["\\Flagged"], flagged, chunks=200)

    def delete_batch(self, targets: List[Tuple[int, str, int]]):
        """Moves messages to account's TRASH in a single IMAP session per folder, or expunges if already in TRASH."""
        for (account_id, imap_path), uids in self._group_targets(targets).items():
            account = self.db.get_account_by_id(account_id)
            if not account:
                continue
            trash_folder = self.db.get_folder_by_role(account_id, "TRASH")
            trash_path = trash_folder["imap_path"] if trash_folder else None

            with self._open_imap(account, initial_folder=imap_path) as mailbox:
                if not trash_path:
                    for f in mailbox.folder.list():
                        if "\\Noselect" in f.flags:
                            continue
                        role = classify_folder(f.name, f.flags)
                        leaf_name = f.name.split("/")[-1].split(".")[-1]
                        self.db.upsert_folder(account_id, f.name, leaf_name, role)
                        if role == "TRASH" and not trash_path:
                            trash_path = f.name
                    trash_folder = self.db.get_folder_by_role(account_id, "TRASH")

                uid_strs = [str(u) for u in uids]
                if trash_path and trash_path != imap_path:
                    mailbox.move(uid_strs, trash_path, chunks=200)
                else:
                    mailbox.delete(uid_strs, chunks=200)
                    mailbox.expunge()

    def move_to_role_batch(self, targets: List[Tuple[int, str, int]], target_role: str):
        """Moves messages to the account's folder matching target_role (e.g. ARCHIVE, JUNK, INBOX)."""
        for (account_id, imap_path), uids in self._group_targets(targets).items():
            account = self.db.get_account_by_id(account_id)
            if not account:
                continue
            dest_folder = self.db.get_folder_by_role(account_id, target_role)
            dest_path = dest_folder["imap_path"] if dest_folder else None
            with self._open_imap(account, initial_folder=imap_path) as mailbox:
                if not dest_path:
                    for f in mailbox.folder.list():
                        if "\\Noselect" in f.flags:
                            continue
                        role = classify_folder(f.name, f.flags)
                        leaf_name = f.name.split("/")[-1].split(".")[-1]
                        self.db.upsert_folder(account_id, f.name, leaf_name, role)
                        if role == target_role and not dest_path:
                            dest_path = f.name
                if dest_path and dest_path != imap_path:
                    mailbox.move([str(u) for u in uids], dest_path, chunks=200)

    def empty_trash_folders_batch(self, folder_targets: List[Tuple[int, str]]):
        """Permanently deletes and expunges all messages in each (account_id, trash_imap_path) on IMAP."""
        seen_keys = set()
        for account_id, imap_path in folder_targets:
            key = (int(account_id), imap_path or "")
            if key in seen_keys:
                continue
            seen_keys.add(key)

            account = self.db.get_account_by_id(int(account_id))
            if not account:
                continue

            trash_path = imap_path
            with self._open_imap(account, initial_folder=trash_path or None) as mailbox:
                if not trash_path:
                    for f in mailbox.folder.list():
                        if "\\Noselect" in f.flags:
                            continue
                        role = classify_folder(f.name, f.flags)
                        leaf_name = f.name.split("/")[-1].split(".")[-1]
                        self.db.upsert_folder(int(account_id), f.name, leaf_name, role)
                        if role == "TRASH" and not trash_path:
                            trash_path = f.name
                    if not trash_path:
                        continue
                    mailbox.folder.set(trash_path)

                all_uids = [str(u) for u in mailbox.uids() if u]
                if all_uids:
                    mailbox.delete(all_uids, chunks=200)
                    mailbox.expunge()

    def mark_seen_on_server(self, account_id: int, imap_path: str, uid: int, seen: bool):
        self.mark_seen_batch([(account_id, imap_path, uid)], seen)

    def delete_on_server(self, account_id: int, imap_path: str, uid: int):
        self.delete_batch([(account_id, imap_path, uid)])

    def _build_content_part(self, html_content: str, inline_images: Dict[str, str],
                            attachment_paths: List[str],
                            extra_attachments: Optional[List[Tuple[str, str, bytes]]] = None) -> EmailMessage:
        """Builds the MIME body + inline CID images + attachments once (reused for both plain and PGP/MIME)."""
        part = EmailMessage()
        plain_fallback = strip_html_to_text(html_content)
        part.set_content(plain_fallback or " ")
        part.add_alternative(html_content, subtype="html")

        html_part = part.get_payload()[1]
        for cid_token, img_path in inline_images.items():
            if not os.path.exists(img_path):
                continue
            ctype, _ = mimetypes.guess_type(img_path)
            maintype, subtype = (ctype or "image/png").split("/", 1)
            with open(img_path, "rb") as img_f:
                html_part.add_related(
                    img_f.read(),
                    maintype=maintype,
                    subtype=subtype,
                    cid=f"<{cid_token}>",
                    filename=os.path.basename(img_path)
                )

        for file_path in attachment_paths:
            if not os.path.exists(file_path):
                continue
            ctype, _ = mimetypes.guess_type(file_path)
            maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
            with open(file_path, "rb") as af:
                part.add_attachment(
                    af.read(),
                    maintype=maintype,
                    subtype=subtype,
                    filename=os.path.basename(file_path)
                )

        for fname, mime_str, raw_bytes in (extra_attachments or []):
            maintype, subtype = mime_str.split("/", 1)
            part.add_attachment(raw_bytes, maintype=maintype, subtype=subtype, filename=fname)

        return part

    def send_email(self, account_id: int, to_addrs: List[str], cc_addrs: List[str], subject: str,
                   html_content: str, inline_images: Dict[str, str], attachment_paths: List[str],
                   pgp_sign: bool = False, pgp_encrypt: bool = False,
                   bcc_addrs: Optional[List[str]] = None,
                   in_reply_to: str = "", references: str = "",
                   attach_public_key: bool = False):
        account = self.db.get_account_by_id(account_id)
        if not account:
            raise ValueError("Account not found")

        bcc_list = [x.strip() for x in (bcc_addrs or []) if x.strip()]
        auth_type = account.get("auth_type", "password")
        if auth_type in ("oauth_google", "oauth_microsoft") and self.oauth_engine:
            oauth_tok = self.oauth_engine.get_valid_access_token(account)
            password = ""
        else:
            oauth_tok = ""
            password = self.cipher.decrypt(account["encrypted_pass"])

        extra_atts: List[Tuple[str, str, bytes]] = []
        sender_email = account["email_address"].strip().lower()
        if attach_public_key and self.pgp_engine and self.pgp_engine.is_available():
            armored_pub = self.pgp_engine.export_public_key(sender_email)
            extra_atts.append((f"{sender_email}_public.asc", "application/pgp-keys", armored_pub.encode("utf-8")))

        sender_disp = (account.get("sender_full_name") or "").strip() or account["display_name"]
        date_hdr = format_datetime(datetime.datetime.now(datetime.timezone.utc))
        msgid_hdr = make_msgid()

        def _apply_headers(target_msg: EmailMessage):
            target_msg["Subject"] = subject
            target_msg["From"] = formataddr((sender_disp, account["email_address"]))
            target_msg["To"] = ", ".join(to_addrs)
            if cc_addrs:
                target_msg["Cc"] = ", ".join(cc_addrs)
            target_msg["Date"] = date_hdr
            target_msg["Message-ID"] = msgid_hdr
            if in_reply_to.strip():
                target_msg["In-Reply-To"] = in_reply_to.strip()
            if references.strip():
                target_msg["References"] = references.strip()

        # Build MIME payload ONCE (avoids double disk reads when PGP is enabled)
        body_msg = self._build_content_part(html_content, inline_images, attachment_paths, extra_attachments=extra_atts)

        if (pgp_sign or pgp_encrypt) and self.pgp_engine:
            if not self.pgp_engine.is_available():
                raise RuntimeError("GnuPG (gpg) binary not found in bin/ or system PATH.")
            inner_bytes = body_msg.as_bytes(policy=policy.SMTP)

            outer_msg = EmailMessage()
            _apply_headers(outer_msg)

            if pgp_encrypt:
                all_rcpts = list(to_addrs) + list(cc_addrs) + list(bcc_list) + [sender_email]
                pinned_fprs = self.db.get_contact_pgp_fingerprints(all_rcpts)
                if account.get("pgp_fingerprint"):
                    pinned_fprs[sender_email] = account["pgp_fingerprint"].strip().upper()
                if pgp_sign and not self.pgp_engine.find_key_for_email(sender_email, secret=True):
                    raise ValueError(f"No OpenPGP private key found for {sender_email}. Generate one in Settings first.")
                armored_cipher = self.pgp_engine.encrypt_bytes(
                    inner_bytes,
                    all_rcpts,
                    signer_email=sender_email if pgp_sign else None,
                    pinned_fingerprints=pinned_fprs,
                )
                outer_msg.make_mixed()
                outer_msg.replace_header("Content-Type", 'multipart/encrypted; protocol="application/pgp-encrypted"')
                part_ver = EmailMessage()
                part_ver.set_content("Version: 1\n")
                part_ver.replace_header("Content-Type", "application/pgp-encrypted")
                part_enc = EmailMessage()
                part_enc.set_content(armored_cipher)
                part_enc.replace_header("Content-Type", 'application/octet-stream; name="encrypted.asc"')
                part_enc["Content-Disposition"] = 'inline; filename="encrypted.asc"'
                outer_msg.attach(part_ver)
                outer_msg.attach(part_enc)
            elif pgp_sign:
                if not self.pgp_engine.find_key_for_email(sender_email, secret=True):
                    raise ValueError(f"No OpenPGP private key found for {sender_email}. Generate one in Settings first.")
                armored_sig = self.pgp_engine.sign_detached(inner_bytes, sender_email)
                outer_msg.make_mixed()
                outer_msg.replace_header("Content-Type", 'multipart/signed; micalg=pgp-sha256; protocol="application/pgp-signature"')
                part_sig = EmailMessage()
                part_sig.set_content(armored_sig)
                part_sig.replace_header("Content-Type", 'application/pgp-signature; name="signature.asc"')
                part_sig["Content-Disposition"] = 'attachment; filename="signature.asc"'
                outer_msg.attach(body_msg)
                outer_msg.attach(part_sig)

            msg = outer_msg
        else:
            _apply_headers(body_msg)
            msg = body_msg

        def _auth_smtp(server):
            if oauth_tok:
                auth_str = f"user={account['email_address']}\x01auth=Bearer {oauth_tok}\x01\x01"
                b64_auth = base64.b64encode(auth_str.encode("utf-8")).decode("ascii")
                code, resp = server.docmd("AUTH", f"XOAUTH2 {b64_auth}")
                if code != 235:
                    raise RuntimeError(f"SMTP XOAUTH2 failed ({code}): {resp}")
            else:
                server.login(account["email_address"], password)

        smtp_host = account["smtp_host"].strip()
        if smtp_host.startswith("http://") or smtp_host.startswith("https://"):
            smtp_host = "smtp.gmail.com" if "gmail" in smtp_host else smtp_host.split("://", 1)[-1].rstrip("/")
        smtp_port = int(account["smtp_port"])
        use_ssl = smtp_port == 465

        envelope_rcpts = list(dict.fromkeys(to_addrs + cc_addrs + bcc_list))
        with _connect_smtp_socket(smtp_host, smtp_port, use_ssl=use_ssl, timeout=30) as server:
            _auth_smtp(server)
            server.send_message(msg, from_addr=account["email_address"], to_addrs=envelope_rcpts)

        # Append a copy to IMAP SENT folder (best-effort; never fail an already-sent email)
        try:
            self._append_to_sent_folder(account, msg.as_bytes(policy=policy.SMTP))
        except Exception as append_exc:
            logger.warning("[IMAP APPEND Sent] %s: %s", account.get("email_address"), append_exc)

    def _append_to_sent_folder(self, account: Dict[str, Any], raw_msg_bytes: bytes):
        imap_host = (account.get("imap_host") or "").lower()
        if account.get("auth_type") == "oauth_google" or "gmail.com" in imap_host or "googlemail.com" in imap_host:
            return

        sent_folder = self.db.get_folder_by_role(account["id"], "SENT")
        sent_path = sent_folder["imap_path"] if sent_folder else None

        with self._open_imap(account) as mailbox:
            if not sent_path:
                for f in mailbox.folder.list():
                    if "\\Noselect" in f.flags:
                        continue
                    role = classify_folder(f.name, f.flags)
                    leaf_name = f.name.split("/")[-1].split(".")[-1]
                    self.db.upsert_folder(account["id"], f.name, leaf_name, role)
                    if role == "SENT" and not sent_path:
                        sent_path = f.name
            if not sent_path:
                sent_path = "Sent"

            dt_now = datetime.datetime.now(datetime.timezone.utc)
            mailbox.append(raw_msg_bytes, folder=sent_path, dt=dt_now, flag_set=["\\Seen"])
