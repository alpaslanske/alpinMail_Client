import contextlib
import json
import os
import re
import shutil
import sqlite3
import threading
import time
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple
from config import DB_PATH, EML_CACHE_DIR, ensure_dirs

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS accounts (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    display_name            TEXT NOT NULL,
    sender_full_name        TEXT NOT NULL DEFAULT '',
    email_address           TEXT NOT NULL UNIQUE,
    imap_host               TEXT NOT NULL,
    imap_port               INTEGER NOT NULL DEFAULT 993,
    smtp_host               TEXT NOT NULL,
    smtp_port               INTEGER NOT NULL DEFAULT 465,
    encrypted_pass          BLOB NOT NULL,
    auth_type               TEXT NOT NULL DEFAULT 'password',
    oauth_access_token      BLOB,
    oauth_refresh_token     BLOB,
    oauth_expires_at        INTEGER NOT NULL DEFAULT 0,
    carddav_url             TEXT NOT NULL DEFAULT '',
    carddav_encrypted_pass  BLOB,
    pgp_fingerprint         TEXT NOT NULL DEFAULT '',
    signature_html          TEXT NOT NULL DEFAULT '',
    badge_color             TEXT NOT NULL DEFAULT '#3B82F6',
    is_active               INTEGER NOT NULL DEFAULT 1,
    created_at              INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS folders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id      INTEGER NOT NULL,
    imap_path       TEXT NOT NULL,
    display_name    TEXT NOT NULL,
    canonical_role  TEXT NOT NULL DEFAULT 'CUSTOM',
    uid_validity    INTEGER,
    last_synced_uid INTEGER NOT NULL DEFAULT 0,
    unread_count    INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE,
    UNIQUE(account_id, imap_path)
);

CREATE TABLE IF NOT EXISTS messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id      INTEGER NOT NULL,
    folder_id       INTEGER NOT NULL,
    uid             INTEGER NOT NULL,
    message_id      TEXT,
    in_reply_to     TEXT,
    sender_name     TEXT,
    sender_email    TEXT NOT NULL,
    recipients_json TEXT NOT NULL,
    subject         TEXT,
    snippet         TEXT,
    timestamp       INTEGER NOT NULL,
    is_read         INTEGER NOT NULL DEFAULT 0,
    is_starred      INTEGER NOT NULL DEFAULT 0,
    has_attachments INTEGER NOT NULL DEFAULT 0,
    eml_rel_path    TEXT,
    FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE,
    FOREIGN KEY (folder_id) REFERENCES folders(id) ON DELETE CASCADE,
    UNIQUE(folder_id, uid)
);

CREATE TABLE IF NOT EXISTS attachments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id      INTEGER NOT NULL,
    filename        TEXT NOT NULL,
    content_type    TEXT,
    size_bytes      INTEGER NOT NULL DEFAULT 0,
    is_inline       INTEGER NOT NULL DEFAULT 0,
    content_id      TEXT,
    FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS contacts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id      INTEGER,
    remote_id       TEXT NOT NULL DEFAULT '',
    full_name       TEXT NOT NULL DEFAULT '',
    company         TEXT NOT NULL DEFAULT '',
    email           TEXT NOT NULL DEFAULT '',
    phone           TEXT NOT NULL DEFAULT '',
    notes           TEXT NOT NULL DEFAULT '',
    source          TEXT NOT NULL DEFAULT 'manual',
    pgp_fingerprint TEXT NOT NULL DEFAULT '',
    updated_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS drafts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id      INTEGER NOT NULL,
    to_addrs        TEXT NOT NULL DEFAULT '',
    cc_addrs        TEXT NOT NULL DEFAULT '',
    bcc_addrs       TEXT NOT NULL DEFAULT '',
    subject         TEXT NOT NULL DEFAULT '',
    body_html       TEXT NOT NULL DEFAULT '',
    in_reply_to     TEXT NOT NULL DEFAULT '',
    references_hdr  TEXT NOT NULL DEFAULT '',
    updated_at      INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_unified_time ON messages(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_messages_folder_time  ON messages(folder_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_messages_folder_read  ON messages(folder_id, is_read);
CREATE INDEX IF NOT EXISTS idx_messages_starred      ON messages(is_starred, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_messages_message_id   ON messages(message_id);
CREATE INDEX IF NOT EXISTS idx_attachments_message   ON attachments(message_id);
CREATE INDEX IF NOT EXISTS idx_folders_role          ON folders(canonical_role);
CREATE UNIQUE INDEX IF NOT EXISTS idx_contacts_email_unique ON contacts(email) WHERE email != '';
CREATE INDEX IF NOT EXISTS idx_contacts_name         ON contacts(full_name ASC);
"""

FTS5_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    subject,
    sender_name,
    sender_email,
    snippet,
    content='messages',
    content_rowid='id',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS messages_fts_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, subject, sender_name, sender_email, snippet)
    VALUES (new.id, COALESCE(new.subject, ''), COALESCE(new.sender_name, ''), COALESCE(new.sender_email, ''), COALESCE(new.snippet, ''));
END;

CREATE TRIGGER IF NOT EXISTS messages_fts_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, subject, sender_name, sender_email, snippet)
    VALUES ('delete', old.id, COALESCE(old.subject, ''), COALESCE(old.sender_name, ''), COALESCE(old.sender_email, ''), COALESCE(old.snippet, ''));
END;

CREATE TRIGGER IF NOT EXISTS messages_fts_au AFTER UPDATE OF subject, sender_name, sender_email, snippet ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, subject, sender_name, sender_email, snippet)
    VALUES ('delete', old.id, COALESCE(old.subject, ''), COALESCE(old.sender_name, ''), COALESCE(old.sender_email, ''), COALESCE(old.snippet, ''));
    INSERT INTO messages_fts(rowid, subject, sender_name, sender_email, snippet)
    VALUES (new.id, COALESCE(new.subject, ''), COALESCE(new.sender_name, ''), COALESCE(new.sender_email, ''), COALESCE(new.snippet, ''));
END;
"""


def _chunked(items: List[Any], size: int = 450) -> Iterator[List[Any]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _build_fts_query(raw_text: str) -> str:
    tokens = re.findall(r"[^\s\"'()*^:]+", raw_text.strip())
    if not tokens:
        return ""
    return " AND ".join(f'"{t}"*' for t in tokens[:10])


class DatabaseManager:
    def __init__(self, db_path: str = DB_PATH):
        ensure_dirs()
        self.db_path = db_path
        self._local = threading.local()
        self._conns_lock = threading.Lock()
        self._all_conns: List[sqlite3.Connection] = []
        self._fts_enabled = False
        self._init_schema()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def _get_conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 30000;")
        conn.execute("PRAGMA cache_size = -16000;")
        self._local.conn = conn
        with self._conns_lock:
            self._all_conns.append(conn)
        return conn

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = self._get_conn()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def close_all(self):
        with self._conns_lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass
        if hasattr(self._local, "conn"):
            self._local.conn = None

    def _init_schema(self):
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.executescript(SCHEMA_SQL)
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(accounts)").fetchall()]
            migrations = [
                ("sender_full_name", "ALTER TABLE accounts ADD COLUMN sender_full_name TEXT NOT NULL DEFAULT ''"),
                ("auth_type", "ALTER TABLE accounts ADD COLUMN auth_type TEXT NOT NULL DEFAULT 'password'"),
                ("oauth_access_token", "ALTER TABLE accounts ADD COLUMN oauth_access_token BLOB"),
                ("oauth_refresh_token", "ALTER TABLE accounts ADD COLUMN oauth_refresh_token BLOB"),
                ("oauth_expires_at", "ALTER TABLE accounts ADD COLUMN oauth_expires_at INTEGER NOT NULL DEFAULT 0"),
                ("carddav_url", "ALTER TABLE accounts ADD COLUMN carddav_url TEXT NOT NULL DEFAULT ''"),
                ("carddav_encrypted_pass", "ALTER TABLE accounts ADD COLUMN carddav_encrypted_pass BLOB"),
                ("pgp_fingerprint", "ALTER TABLE accounts ADD COLUMN pgp_fingerprint TEXT NOT NULL DEFAULT ''"),
                ("signature_html", "ALTER TABLE accounts ADD COLUMN signature_html TEXT NOT NULL DEFAULT ''"),
            ]
            for col_name, ddl in migrations:
                if col_name not in cols:
                    conn.execute(ddl)

            c_cols = [r["name"] for r in conn.execute("PRAGMA table_info(contacts)").fetchall()]
            if "company" not in c_cols:
                conn.execute("ALTER TABLE contacts ADD COLUMN company TEXT NOT NULL DEFAULT ''")
            if "pgp_fingerprint" not in c_cols:
                conn.execute("ALTER TABLE contacts ADD COLUMN pgp_fingerprint TEXT NOT NULL DEFAULT ''")

            idx_list = conn.execute("PRAGMA index_list(contacts)").fetchall()
            has_auto_unique = any(r["unique"] and "autoindex" in r["name"] for r in idx_list)
            if has_auto_unique:
                conn.executescript("""
                    ALTER TABLE contacts RENAME TO contacts_old;
                    CREATE TABLE contacts (
                        id              INTEGER PRIMARY KEY AUTOINCREMENT,
                        account_id      INTEGER,
                        remote_id       TEXT NOT NULL DEFAULT '',
                        full_name       TEXT NOT NULL DEFAULT '',
                        company         TEXT NOT NULL DEFAULT '',
                        email           TEXT NOT NULL DEFAULT '',
                        phone           TEXT NOT NULL DEFAULT '',
                        notes           TEXT NOT NULL DEFAULT '',
                        source          TEXT NOT NULL DEFAULT 'manual',
                        pgp_fingerprint TEXT NOT NULL DEFAULT '',
                        updated_at      INTEGER NOT NULL
                    );
                    INSERT INTO contacts (id, account_id, remote_id, full_name, company, email, phone, notes, source, pgp_fingerprint, updated_at)
                    SELECT id, account_id, remote_id, full_name, company, email, phone, notes, source, pgp_fingerprint, updated_at FROM contacts_old;
                    DROP TABLE contacts_old;
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_contacts_email_unique ON contacts(email) WHERE email != '';
                    CREATE INDEX IF NOT EXISTS idx_contacts_name ON contacts(full_name ASC);
                """)

            try:
                had_fts = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages_fts'"
                ).fetchone() is not None
                conn.executescript(FTS5_SQL)
                if not had_fts:
                    conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
                self._fts_enabled = True
            except sqlite3.OperationalError:
                self._fts_enabled = False

    # --- Accounts ---
    def add_account(self, display_name: str, sender_full_name: str, email_address: str, imap_host: str, imap_port: int,
                    smtp_host: str, smtp_port: int, encrypted_pass: bytes, badge_color: str = "#3B82F6",
                    auth_type: str = "password", oauth_access_token: Optional[bytes] = None,
                    oauth_refresh_token: Optional[bytes] = None, oauth_expires_at: int = 0,
                    carddav_url: str = "", carddav_encrypted_pass: Optional[bytes] = None,
                    signature_html: str = "") -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO accounts (display_name, sender_full_name, email_address, imap_host, imap_port, smtp_host, smtp_port, "
                "encrypted_pass, auth_type, oauth_access_token, oauth_refresh_token, oauth_expires_at, carddav_url, "
                "carddav_encrypted_pass, signature_html, badge_color, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    display_name, sender_full_name, email_address, imap_host, imap_port, smtp_host, smtp_port,
                    encrypted_pass, auth_type, oauth_access_token, oauth_refresh_token, oauth_expires_at,
                    carddav_url, carddav_encrypted_pass, signature_html, badge_color, int(time.time())
                )
            )
            return cur.lastrowid

    def upsert_oauth_account(self, display_name: str, sender_full_name: str, email_address: str,
                             imap_host: str, imap_port: int, smtp_host: str, smtp_port: int,
                             auth_type: str, oauth_access_token: bytes, oauth_refresh_token: Optional[bytes],
                             oauth_expires_at: int, badge_color: str = "#3B82F6") -> int:
        with self._connect() as conn:
            existing = conn.execute("SELECT id, oauth_refresh_token FROM accounts WHERE email_address = ?", (email_address,)).fetchone()
            if existing:
                refresh_blob = oauth_refresh_token if oauth_refresh_token else existing["oauth_refresh_token"]
                conn.execute(
                    "UPDATE accounts SET display_name = ?, sender_full_name = CASE WHEN sender_full_name = '' THEN ? ELSE sender_full_name END, "
                    "imap_host = ?, imap_port = ?, smtp_host = ?, smtp_port = ?, auth_type = ?, "
                    "oauth_access_token = ?, oauth_refresh_token = ?, oauth_expires_at = ?, is_active = 1 WHERE id = ?",
                    (display_name, sender_full_name, imap_host, imap_port, smtp_host, smtp_port, auth_type,
                     oauth_access_token, refresh_blob, oauth_expires_at, existing["id"])
                )
                return existing["id"]
            cur = conn.execute(
                "INSERT INTO accounts (display_name, sender_full_name, email_address, imap_host, imap_port, smtp_host, smtp_port, "
                "encrypted_pass, auth_type, oauth_access_token, oauth_refresh_token, oauth_expires_at, badge_color, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    display_name, sender_full_name, email_address, imap_host, imap_port, smtp_host, smtp_port,
                    b"", auth_type, oauth_access_token, oauth_refresh_token, oauth_expires_at, badge_color, int(time.time())
                )
            )
            return cur.lastrowid

    def update_oauth_tokens(self, account_id: int, access_token: bytes, expires_at: int, refresh_token: Optional[bytes] = None):
        with self._connect() as conn:
            if refresh_token is not None:
                conn.execute(
                    "UPDATE accounts SET oauth_access_token = ?, oauth_refresh_token = ?, oauth_expires_at = ? WHERE id = ?",
                    (access_token, refresh_token, expires_at, account_id)
                )
            else:
                conn.execute(
                    "UPDATE accounts SET oauth_access_token = ?, oauth_expires_at = ? WHERE id = ?",
                    (access_token, expires_at, account_id)
                )

    def get_accounts(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM accounts WHERE is_active = 1 ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def get_account_by_id(self, account_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
            return dict(row) if row else None

    def update_account(self, account_id: int, display_name: str, sender_full_name: str, email_address: str, imap_host: str,
                       imap_port: int, smtp_host: str, smtp_port: int, badge_color: str,
                       encrypted_pass: Optional[bytes] = None, carddav_url: str = "",
                       carddav_encrypted_pass: Optional[bytes] = None,
                       signature_html: Optional[str] = None):
        with self._connect() as conn:
            sets = [
                "display_name = ?", "sender_full_name = ?", "email_address = ?",
                "imap_host = ?", "imap_port = ?", "smtp_host = ?", "smtp_port = ?",
                "badge_color = ?", "carddav_url = ?"
            ]
            params: List[Any] = [
                display_name, sender_full_name, email_address,
                imap_host, imap_port, smtp_host, smtp_port,
                badge_color, carddav_url
            ]
            if encrypted_pass is not None:
                sets.append("encrypted_pass = ?")
                params.append(encrypted_pass)
            if carddav_encrypted_pass is not None:
                sets.append("carddav_encrypted_pass = ?")
                params.append(carddav_encrypted_pass)
            if signature_html is not None:
                sets.append("signature_html = ?")
                params.append(signature_html)
            params.append(account_id)
            conn.execute(f"UPDATE accounts SET {', '.join(sets)} WHERE id = ?", params)

    def delete_account(self, account_id: int):
        with self._connect() as conn:
            conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
        acc_cache_dir = os.path.join(EML_CACHE_DIR, str(account_id))
        if os.path.isdir(acc_cache_dir):
            shutil.rmtree(acc_cache_dir, ignore_errors=True)

    # --- Folders ---
    def upsert_folder(self, account_id: int, imap_path: str, display_name: str, canonical_role: str) -> int:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO folders (account_id, imap_path, display_name, canonical_role) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(account_id, imap_path) DO UPDATE SET "
                "display_name = excluded.display_name, "
                "canonical_role = CASE WHEN folders.canonical_role = 'CUSTOM' THEN excluded.canonical_role ELSE folders.canonical_role END",
                (account_id, imap_path, display_name, canonical_role)
            )
            row = conn.execute("SELECT id FROM folders WHERE account_id = ? AND imap_path = ?", (account_id, imap_path)).fetchone()
            return row["id"]

    def get_folders_for_account(self, account_id: int) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM folders WHERE account_id = ? ORDER BY canonical_role, display_name", (account_id,)).fetchall()
            return [dict(r) for r in rows]

    def get_all_folders_grouped(self) -> Dict[int, List[Dict[str, Any]]]:
        """Single query returning all folders grouped by account_id (eliminates N+1 queries)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT f.* FROM folders f JOIN accounts a ON a.id = f.account_id AND a.is_active = 1 "
                "ORDER BY f.account_id, f.canonical_role, f.display_name"
            ).fetchall()
            grouped: Dict[int, List[Dict[str, Any]]] = {}
            for r in rows:
                d = dict(r)
                grouped.setdefault(int(d["account_id"]), []).append(d)
            return grouped

    def get_folder_by_id(self, folder_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM folders WHERE id = ?", (folder_id,)).fetchone()
            return dict(row) if row else None

    def get_unread_counts_summary(self) -> Dict[str, Any]:
        """Returns unread & total message counts per folder_id and per canonical_role (for Unified folders)."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT f.id AS folder_id, f.canonical_role,
                       COALESCE(SUM(CASE WHEN m.is_read = 0 THEN 1 ELSE 0 END), 0) AS unread_count,
                       COUNT(m.id) AS total_count
                FROM folders f
                JOIN accounts a ON a.id = f.account_id AND a.is_active = 1
                LEFT JOIN messages m ON m.folder_id = f.id
                GROUP BY f.id
                """
            ).fetchall()
            by_folder: Dict[int, Dict[str, int]] = {}
            by_role: Dict[str, Dict[str, int]] = {}
            for r in rows:
                fid = int(r["folder_id"])
                role = r["canonical_role"]
                u = int(r["unread_count"])
                t = int(r["total_count"])
                by_folder[fid] = {"unread": u, "total": t}
                if role not in by_role:
                    by_role[role] = {"unread": 0, "total": 0}
                by_role[role]["unread"] += u
                by_role[role]["total"] += t
            starred_row = conn.execute(
                "SELECT COUNT(m.id) AS cnt FROM messages m JOIN accounts a ON a.id = m.account_id AND a.is_active = 1 WHERE m.is_starred = 1"
            ).fetchone()
            return {
                "by_folder": by_folder,
                "by_role": by_role,
                "starred_count": int(starred_row["cnt"]) if starred_row else 0,
            }

    def get_folder_by_role(self, account_id: int, role: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM folders WHERE account_id = ? AND canonical_role = ? LIMIT 1", (account_id, role)).fetchone()
            return dict(row) if row else None

    def check_and_update_uidvalidity(self, folder_id: int, uid_validity: int) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT uid_validity, last_synced_uid FROM folders WHERE id = ?", (folder_id,)).fetchone()
            if not row:
                return 0
            if row["uid_validity"] is not None and row["uid_validity"] != uid_validity:
                conn.execute("DELETE FROM messages WHERE folder_id = ?", (folder_id,))
                conn.execute("UPDATE folders SET uid_validity = ?, last_synced_uid = 0 WHERE id = ?", (uid_validity, folder_id))
                return 0
            if row["uid_validity"] is None:
                conn.execute("UPDATE folders SET uid_validity = ? WHERE id = ?", (uid_validity, folder_id))
            return row["last_synced_uid"]

    def get_min_folder_uid(self, folder_id: int) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT MIN(uid) AS min_uid FROM messages WHERE folder_id = ? AND uid > 0", (folder_id,)).fetchone()
            if row and row["min_uid"] is not None:
                return int(row["min_uid"])
            return 0

    def update_last_synced_uid(self, folder_id: int, max_uid: int):
        with self._connect() as conn:
            conn.execute("UPDATE folders SET last_synced_uid = MAX(last_synced_uid, ?) WHERE id = ?", (max_uid, folder_id))

    def prune_missing_folder_uids(self, folder_id: int, server_uids: Set[int], min_uid_scope: int = 1) -> int:
        """Removes locally cached messages (with uid >= min_uid_scope) whose UID no longer exists on the server."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, uid, eml_rel_path FROM messages WHERE folder_id = ? AND uid >= ?",
                (folder_id, min_uid_scope)
            ).fetchall()
            to_delete = [r for r in rows if int(r["uid"]) not in server_uids]
            if not to_delete:
                return 0

            del_ids = [r["id"] for r in to_delete]
            for chunk in _chunked(del_ids):
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(f"DELETE FROM messages WHERE id IN ({placeholders})", chunk)

        for r in to_delete:
            rel_path = r["eml_rel_path"]
            if rel_path:
                abs_path = os.path.join(EML_CACHE_DIR, rel_path)
                try:
                    if os.path.exists(abs_path):
                        os.remove(abs_path)
                except OSError:
                    pass
        return len(to_delete)

    def sync_folder_read_states(self, folder_id: int, seen_uids: Set[int], min_uid_scope: int = 1,
                                flagged_uids: Optional[Set[int]] = None) -> int:
        r"""Synchronizes local is_read (and optionally is_starred) flags with server UID sets."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, uid, is_read, is_starred FROM messages WHERE folder_id = ? AND uid >= ?",
                (folder_id, min_uid_scope)
            ).fetchall()
            to_mark_read: List[int] = []
            to_mark_unread: List[int] = []
            to_star: List[int] = []
            to_unstar: List[int] = []

            for r in rows:
                uid_int = int(r["uid"])
                server_is_read = uid_int in seen_uids
                local_is_read = bool(r["is_read"])
                if server_is_read and not local_is_read:
                    to_mark_read.append(r["id"])
                elif not server_is_read and local_is_read:
                    to_mark_unread.append(r["id"])

                if flagged_uids is not None:
                    server_starred = uid_int in flagged_uids
                    local_starred = bool(r["is_starred"])
                    if server_starred and not local_starred:
                        to_star.append(r["id"])
                    elif not server_starred and local_starred:
                        to_unstar.append(r["id"])

            for chunk in _chunked(to_mark_read):
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(f"UPDATE messages SET is_read = 1 WHERE id IN ({placeholders})", chunk)
            for chunk in _chunked(to_mark_unread):
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(f"UPDATE messages SET is_read = 0 WHERE id IN ({placeholders})", chunk)
            for chunk in _chunked(to_star):
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(f"UPDATE messages SET is_starred = 1 WHERE id IN ({placeholders})", chunk)
            for chunk in _chunked(to_unstar):
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(f"UPDATE messages SET is_starred = 0 WHERE id IN ({placeholders})", chunk)

            return len(to_mark_read) + len(to_mark_unread) + len(to_star) + len(to_unstar)

    # --- Messages ---
    def insert_message(self, msg_data: Dict[str, Any], attachments_list: List[Dict[str, Any]]) -> Optional[int]:
        inserted = self.insert_messages_batch([(msg_data, attachments_list)])
        return inserted[0] if inserted else None

    def insert_messages_batch(
        self,
        items: List[Tuple[Dict[str, Any], List[Dict[str, Any]]]],
        folder_id: Optional[int] = None,
        max_uid_seen: int = 0
    ) -> List[int]:
        if not items and (not folder_id or max_uid_seen <= 0):
            return []
        inserted_ids: List[int] = []
        with self._connect() as conn:
            for msg_data, attachments_list in items:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO messages ("
                    "account_id, folder_id, uid, message_id, in_reply_to, "
                    "sender_name, sender_email, recipients_json, subject, "
                    "snippet, timestamp, is_read, is_starred, has_attachments, eml_rel_path"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        msg_data["account_id"], msg_data["folder_id"], msg_data["uid"],
                        msg_data.get("message_id"), msg_data.get("in_reply_to"),
                        msg_data.get("sender_name"), msg_data["sender_email"],
                        json.dumps(msg_data.get("recipients", [])), msg_data.get("subject", "(No Subject)"),
                        msg_data.get("snippet", ""), msg_data["timestamp"],
                        1 if msg_data.get("is_read") else 0,
                        1 if msg_data.get("is_starred") else 0,
                        1 if attachments_list else 0,
                        msg_data.get("eml_rel_path")
                    )
                )
                if cur.rowcount == 0:
                    continue
                msg_db_id = cur.lastrowid
                inserted_ids.append(msg_db_id)
                if attachments_list:
                    conn.executemany(
                        "INSERT INTO attachments (message_id, filename, content_type, size_bytes, is_inline, content_id) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        [
                            (
                                msg_db_id, att["filename"], att.get("content_type"),
                                att.get("size_bytes", 0), 1 if att.get("is_inline") else 0, att.get("content_id")
                            )
                            for att in attachments_list
                        ]
                    )
            if folder_id is not None and max_uid_seen > 0:
                conn.execute("UPDATE folders SET last_synced_uid = MAX(last_synced_uid, ?) WHERE id = ?", (max_uid_seen, folder_id))
        return inserted_ids

    def query_messages(self, role_filter: Optional[str] = None, folder_id: Optional[int] = None,
                       search_text: str = "", min_timestamp: int = 0, limit: int = 500,
                       only_unread: bool = False, only_starred: bool = False,
                       only_with_attachments: bool = False) -> List[Dict[str, Any]]:
        select_cols = (
            "SELECT m.*, a.display_name AS account_label, a.email_address AS account_email, "
            "a.badge_color, f.imap_path, f.canonical_role "
            "FROM messages m "
            "JOIN accounts a ON m.account_id = a.id "
            "JOIN folders f ON m.folder_id = f.id "
        )
        where_clauses = ["a.is_active = 1"]
        params: List[Any] = []

        if folder_id is not None:
            where_clauses.append("m.folder_id = ?")
            params.append(folder_id)
        elif role_filter == "STARRED":
            where_clauses.append("m.is_starred = 1")
        elif role_filter is not None:
            where_clauses.append("f.canonical_role = ?")
            params.append(role_filter)

        if only_unread:
            where_clauses.append("m.is_read = 0")
        if only_starred:
            where_clauses.append("m.is_starred = 1")
        if only_with_attachments:
            where_clauses.append("m.has_attachments = 1")

        if min_timestamp > 0:
            where_clauses.append("m.timestamp >= ?")
            params.append(min_timestamp)

        clean_search = search_text.strip()
        use_fts = False
        fts_query = ""
        if clean_search and self._fts_enabled:
            fts_query = _build_fts_query(clean_search)
            if fts_query:
                use_fts = True

        with self._connect() as conn:
            if use_fts:
                try:
                    fts_sql = (
                        select_cols
                        + "JOIN messages_fts ON messages_fts.rowid = m.id "
                        + "WHERE " + " AND ".join(where_clauses + ["messages_fts MATCH ?"])
                        + " ORDER BY m.timestamp DESC LIMIT ?"
                    )
                    rows = conn.execute(fts_sql, params + [fts_query, limit]).fetchall()
                    return [dict(r) for r in rows]
                except sqlite3.OperationalError:
                    pass

            if clean_search:
                like_q = f"%{clean_search}%"
                where_clauses.append("(m.subject LIKE ? OR m.sender_name LIKE ? OR m.sender_email LIKE ? OR m.snippet LIKE ?)")
                params.extend([like_q, like_q, like_q, like_q])

            sql = select_cols + "WHERE " + " AND ".join(where_clauses) + " ORDER BY m.timestamp DESC LIMIT ?"
            rows = conn.execute(sql, params + [limit]).fetchall()
            return [dict(r) for r in rows]

    def get_message_detail(self, msg_db_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT m.*, a.display_name AS account_label, a.email_address AS account_email, f.imap_path, f.canonical_role "
                "FROM messages m "
                "JOIN accounts a ON m.account_id = a.id "
                "JOIN folders f ON m.folder_id = f.id "
                "WHERE m.id = ?",
                (msg_db_id,)
            ).fetchone()
            if not row:
                return None
            data = dict(row)
            atts = conn.execute("SELECT * FROM attachments WHERE message_id = ? AND is_inline = 0", (msg_db_id,)).fetchall()
            data["attachments"] = [dict(a) for a in atts]
            return data

    def set_message_read_state(self, msg_db_id: int, is_read: bool):
        with self._connect() as conn:
            conn.execute("UPDATE messages SET is_read = ? WHERE id = ?", (1 if is_read else 0, msg_db_id))

    def set_messages_read_state_bulk(self, msg_db_ids: List[int], is_read: bool):
        if not msg_db_ids:
            return
        val = 1 if is_read else 0
        with self._connect() as conn:
            for chunk in _chunked(msg_db_ids):
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(f"UPDATE messages SET is_read = ? WHERE id IN ({placeholders})", [val] + chunk)

    def set_messages_starred_bulk(self, msg_db_ids: List[int], is_starred: bool):
        if not msg_db_ids:
            return
        val = 1 if is_starred else 0
        with self._connect() as conn:
            for chunk in _chunked(msg_db_ids):
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(f"UPDATE messages SET is_starred = ? WHERE id IN ({placeholders})", [val] + chunk)

    def move_message_to_local_folder(self, msg_db_id: int, target_folder_id: int) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT folder_id FROM messages WHERE id = ?", (msg_db_id,)).fetchone()
            if not row or int(row["folder_id"]) == int(target_folder_id):
                return False
            conn.execute("UPDATE messages SET folder_id = ?, uid = -id WHERE id = ?", (target_folder_id, msg_db_id))
            return True

    def move_message_to_local_trash(self, msg_db_id: int) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT m.account_id, m.folder_id, f.canonical_role "
                "FROM messages m JOIN folders f ON m.folder_id = f.id WHERE m.id = ?",
                (msg_db_id,)
            ).fetchone()
            if not row or row["canonical_role"] == "TRASH":
                return False
            trash_row = conn.execute(
                "SELECT id FROM folders WHERE account_id = ? AND canonical_role = 'TRASH' LIMIT 1",
                (row["account_id"],)
            ).fetchone()
            if not trash_row:
                return False
            conn.execute("UPDATE messages SET folder_id = ?, uid = -id WHERE id = ?", (trash_row["id"], msg_db_id))
            return True

    def update_moved_message_uid(self, account_id: int, target_folder_id: int, new_uid: int,
                                 msg_db_id: Optional[int] = None):
        with self._connect() as conn:
            if msg_db_id is not None:
                conn.execute(
                    "UPDATE OR IGNORE messages SET uid = ? WHERE id = ? AND folder_id = ?",
                    (int(new_uid), int(msg_db_id), int(target_folder_id))
                )
                return
            row = conn.execute(
                "SELECT id FROM messages WHERE account_id = ? AND folder_id = ? AND uid < 0 ORDER BY id DESC LIMIT 1",
                (account_id, target_folder_id)
            ).fetchone()
            if row:
                conn.execute("UPDATE OR IGNORE messages SET uid = ? WHERE id = ?", (int(new_uid), row["id"]))

    def delete_message_record(self, msg_db_id: int):
        with self._connect() as conn:
            row = conn.execute("SELECT eml_rel_path FROM messages WHERE id = ?", (msg_db_id,)).fetchone()
            conn.execute("DELETE FROM messages WHERE id = ?", (msg_db_id,))
        if row and row["eml_rel_path"]:
            abs_path = os.path.join(EML_CACHE_DIR, row["eml_rel_path"])
            try:
                if os.path.exists(abs_path):
                    os.remove(abs_path)
            except OSError:
                pass

    def empty_trash_folders(self, folder_ids: Optional[List[int]] = None) -> List[Tuple[int, str]]:
        """
        Deletes all local messages and cached .eml files in the specified TRASH folders
        (or all active accounts' TRASH folders when folder_ids is None).
        Returns list of (account_id, imap_path) pairs to expunge on IMAP servers.
        """
        eml_paths: List[str] = []
        folder_targets: List[Tuple[int, str]] = []
        with self._connect() as conn:
            if folder_ids:
                target_rows = []
                for chunk in _chunked(folder_ids):
                    ph = ",".join("?" for _ in chunk)
                    target_rows.extend(
                        conn.execute(
                            f"SELECT id, account_id, imap_path FROM folders WHERE id IN ({ph})",
                            chunk,
                        ).fetchall()
                    )
            else:
                target_rows = conn.execute(
                    "SELECT f.id, f.account_id, f.imap_path "
                    "FROM folders f JOIN accounts a ON a.id = f.account_id AND a.is_active = 1 "
                    "WHERE f.canonical_role = 'TRASH'"
                ).fetchall()

            target_fids = [int(r["id"]) for r in target_rows]
            folder_targets = [(int(r["account_id"]), r["imap_path"]) for r in target_rows]

            if target_fids:
                for chunk in _chunked(target_fids):
                    ph = ",".join("?" for _ in chunk)
                    msg_rows = conn.execute(
                        f"SELECT eml_rel_path FROM messages WHERE folder_id IN ({ph}) AND eml_rel_path IS NOT NULL",
                        chunk,
                    ).fetchall()
                    eml_paths.extend([mr["eml_rel_path"] for mr in msg_rows if mr["eml_rel_path"]])
                    conn.execute(f"DELETE FROM messages WHERE folder_id IN ({ph})", chunk)

        for rel_p in eml_paths:
            abs_path = os.path.join(EML_CACHE_DIR, rel_p)
            try:
                if os.path.exists(abs_path):
                    os.remove(abs_path)
            except OSError:
                pass

        return folder_targets

    def prune_eml_cache(self, max_mb: int = 500) -> int:
        """Evicts oldest cached .eml files if total disk usage exceeds max_mb."""
        if max_mb <= 0 or not os.path.isdir(EML_CACHE_DIR):
            return 0
        limit_bytes = max_mb * 1024 * 1024
        files: List[Tuple[float, int, str, str]] = []
        total_bytes = 0
        for root, _dirs, fnames in os.walk(EML_CACHE_DIR):
            for fn in fnames:
                if not fn.endswith(".eml"):
                    continue
                abs_p = os.path.join(root, fn)
                try:
                    st = os.stat(abs_p)
                    rel_p = os.path.relpath(abs_p, EML_CACHE_DIR)
                    files.append((st.st_mtime, st.st_size, abs_p, rel_p))
                    total_bytes += st.st_size
                except OSError:
                    continue
        if total_bytes <= limit_bytes:
            return 0
        files.sort(key=lambda x: x[0])
        removed_rels: List[str] = []
        for _mtime, sz, abs_p, rel_p in files:
            if total_bytes <= limit_bytes:
                break
            try:
                os.remove(abs_p)
                total_bytes -= sz
                removed_rels.append(rel_p)
            except OSError:
                pass
        if removed_rels:
            with self._connect() as conn:
                for chunk in _chunked(removed_rels):
                    placeholders = ",".join("?" for _ in chunk)
                    conn.execute(f"UPDATE messages SET eml_rel_path = NULL WHERE eml_rel_path IN ({placeholders})", chunk)
        return len(removed_rels)

    # --- Drafts ---
    def save_draft(self, account_id: int, to_addrs: str, cc_addrs: str, bcc_addrs: str,
                   subject: str, body_html: str, in_reply_to: str = "", references_hdr: str = "",
                   draft_id: Optional[int] = None) -> int:
        now = int(time.time())
        with self._connect() as conn:
            if draft_id is not None:
                cur = conn.execute(
                    "UPDATE drafts SET account_id = ?, to_addrs = ?, cc_addrs = ?, bcc_addrs = ?, "
                    "subject = ?, body_html = ?, in_reply_to = ?, references_hdr = ?, updated_at = ? WHERE id = ?",
                    (account_id, to_addrs, cc_addrs, bcc_addrs, subject, body_html, in_reply_to, references_hdr, now, draft_id)
                )
                if cur.rowcount > 0:
                    return draft_id
            cur = conn.execute(
                "INSERT INTO drafts (account_id, to_addrs, cc_addrs, bcc_addrs, subject, body_html, in_reply_to, references_hdr, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (account_id, to_addrs, cc_addrs, bcc_addrs, subject, body_html, in_reply_to, references_hdr, now)
            )
            return cur.lastrowid

    def list_drafts(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM drafts ORDER BY updated_at DESC").fetchall()
            return [dict(r) for r in rows]

    def get_draft(self, draft_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
            return dict(row) if row else None

    def delete_draft(self, draft_id: int):
        with self._connect() as conn:
            conn.execute("DELETE FROM drafts WHERE id = ?", (draft_id,))

    # --- Contacts ---
    def _upsert_contact_in_conn(self, conn: sqlite3.Connection, email: str = "", full_name: str = "",
                                company: str = "", phone: str = "", notes: str = "",
                                source: str = "manual", account_id: Optional[int] = None,
                                remote_id: str = "", overwrite_existing: bool = True,
                                now: Optional[int] = None) -> bool:
        clean_email = email.strip().lower() if "@" in (email or "") else ""
        clean_name = (full_name or "").strip()
        clean_company = (company or "").strip()
        clean_phone = (phone or "").strip()
        clean_notes = (notes or "").strip()
        if not clean_email and not clean_phone and not clean_name and not clean_company:
            return False
        ts = now if now is not None else int(time.time())

        existing = None
        if clean_email:
            existing = conn.execute("SELECT * FROM contacts WHERE email = ?", (clean_email,)).fetchone()
        elif remote_id:
            existing = conn.execute(
                "SELECT * FROM contacts WHERE remote_id = ? AND COALESCE(account_id, 0) = ?",
                (remote_id, account_id or 0)
            ).fetchone()

        if not existing:
            fallback_name = clean_name or clean_company or (clean_email.split("@")[0] if clean_email else clean_phone)
            conn.execute(
                "INSERT INTO contacts (account_id, remote_id, full_name, company, email, phone, notes, source, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (account_id, remote_id, fallback_name, clean_company, clean_email, clean_phone, clean_notes, source, ts)
            )
            return True
        if overwrite_existing:
            new_name = clean_name if clean_name else existing["full_name"]
            new_company = clean_company if clean_company else existing["company"]
            new_phone = clean_phone if clean_phone else existing["phone"]
            new_notes = clean_notes if clean_notes else existing["notes"]
            new_source = source if source != "imap_harvest" else existing["source"]
            conn.execute(
                "UPDATE contacts SET full_name = ?, company = ?, phone = ?, notes = ?, source = ?, "
                "account_id = COALESCE(?, account_id), remote_id = CASE WHEN ? != '' THEN ? ELSE remote_id END, "
                "updated_at = ? WHERE id = ?",
                (new_name, new_company, new_phone, new_notes, new_source, account_id, remote_id, remote_id, ts, existing["id"])
            )
        elif clean_name and (not existing["full_name"] or (existing["email"] and existing["full_name"] == existing["email"].split("@")[0])):
            conn.execute("UPDATE contacts SET full_name = ?, updated_at = ? WHERE id = ?", (clean_name, ts, existing["id"]))
        return False

    def upsert_contact(self, email: str = "", full_name: str = "", company: str = "", phone: str = "", notes: str = "",
                       source: str = "manual", account_id: Optional[int] = None, remote_id: str = "",
                       overwrite_existing: bool = True) -> bool:
        with self._connect() as conn:
            return self._upsert_contact_in_conn(
                conn, email=email, full_name=full_name, company=company, phone=phone, notes=notes,
                source=source, account_id=account_id, remote_id=remote_id, overwrite_existing=overwrite_existing
            )

    def upsert_contacts_batch(self, items: Iterable[Dict[str, Any]], overwrite_existing: bool = True) -> int:
        """Upserts many contacts in a single SQLite transaction. Returns number of newly inserted rows."""
        now = int(time.time())
        added = 0
        with self._connect() as conn:
            for c in items:
                if self._upsert_contact_in_conn(
                    conn,
                    email=c.get("email", ""),
                    full_name=c.get("full_name", ""),
                    company=c.get("company", ""),
                    phone=c.get("phone", ""),
                    notes=c.get("notes", ""),
                    source=c.get("source", "manual"),
                    account_id=c.get("account_id"),
                    remote_id=c.get("remote_id", ""),
                    overwrite_existing=c.get("overwrite_existing", overwrite_existing),
                    now=now,
                ):
                    added += 1
        return added

    def query_contacts(self, search_text: str = "") -> List[Dict[str, Any]]:
        sql = "SELECT * FROM contacts"
        params: List[Any] = []
        if search_text.strip():
            q = f"%{search_text.strip()}%"
            sql += " WHERE full_name LIKE ? OR company LIKE ? OR email LIKE ? OR phone LIKE ? OR notes LIKE ?"
            params.extend([q, q, q, q, q])
        sql += " ORDER BY full_name COLLATE NOCASE ASC, email ASC"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def get_contact_pgp_fingerprints(self, emails: List[str]) -> Dict[str, str]:
        clean = sorted({e.strip().lower() for e in emails if e and "@" in e})
        if not clean:
            return {}
        result: Dict[str, str] = {}
        with self._connect() as conn:
            for chunk in _chunked(clean):
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT email, pgp_fingerprint FROM contacts WHERE email IN ({placeholders}) AND pgp_fingerprint != ''",
                    chunk
                ).fetchall()
                for r in rows:
                    result[r["email"].lower()] = r["pgp_fingerprint"].strip().upper()
        return result

    def update_contact_by_id(self, contact_id: int, full_name: str, company: str, email: str, phone: str, notes: str):
        with self._connect() as conn:
            conn.execute(
                "UPDATE contacts SET full_name = ?, company = ?, email = ?, phone = ?, notes = ?, updated_at = ? WHERE id = ?",
                (full_name.strip(), company.strip(), email.strip().lower(), phone.strip(), notes.strip(), int(time.time()), contact_id)
            )

    def delete_contact(self, contact_id: int):
        with self._connect() as conn:
            conn.execute("DELETE FROM contacts WHERE id = ?", (contact_id,))

    def delete_contacts_bulk(self, contact_ids: List[int]) -> int:
        if not contact_ids:
            return 0
        total = 0
        with self._connect() as conn:
            for chunk in _chunked(contact_ids):
                placeholders = ",".join("?" for _ in chunk)
                cur = conn.execute(f"DELETE FROM contacts WHERE id IN ({placeholders})", chunk)
                total += cur.rowcount
        return total

    def set_account_pgp_fingerprint(self, account_id: int, fingerprint: str):
        with self._connect() as conn:
            conn.execute("UPDATE accounts SET pgp_fingerprint = ? WHERE id = ?", (fingerprint.strip().upper(), account_id))

    def set_contact_pgp_fingerprint(self, email: str, fingerprint: str):
        clean_em = email.strip().lower()
        if not clean_em or "@" not in clean_em:
            return
        with self._connect() as conn:
            existing = conn.execute("SELECT id FROM contacts WHERE email = ?", (clean_em,)).fetchone()
            if existing:
                conn.execute(
                    "UPDATE contacts SET pgp_fingerprint = ?, updated_at = ? WHERE id = ?",
                    (fingerprint.strip().upper(), int(time.time()), existing["id"])
                )
            else:
                conn.execute(
                    "INSERT INTO contacts (full_name, email, source, pgp_fingerprint, updated_at) VALUES (?, ?, 'pgp_key', ?, ?)",
                    (clean_em.split("@")[0], clean_em, fingerprint.strip().upper(), int(time.time()))
                )

    def delete_contacts_by_source(self, source: str) -> int:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM contacts WHERE source = ?", (source,))
            return cur.rowcount
