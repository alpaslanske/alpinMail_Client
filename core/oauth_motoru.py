import base64
import hashlib
import hmac
import http.server
import json
import os
import re
import secrets
import socketserver
import threading
import time
import urllib.parse
import webbrowser
from typing import Dict, Optional, Tuple, Any

import requests

from config import KEY_PATH, load_settings, save_settings
from core.db_manager import DatabaseManager
from core.security import CredentialCipher
from core.logging_utils import get_logger

logger = get_logger(__name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"
GOOGLE_SCOPES = [
    "openid",
    "email",
    "profile",
    "https://mail.google.com/",
    "https://www.googleapis.com/auth/contacts.readonly",
    "https://www.googleapis.com/auth/contacts.other.readonly",
]

MS_SCOPES = [
    "openid",
    "email",
    "profile",
    "offline_access",
    "https://outlook.office.com/IMAP.AccessAsUser.All",
    "https://outlook.office.com/SMTP.Send",

]
    # "https://graph.microsoft.com/Contacts.Read",
    # "https://graph.microsoft.com/User.Read",
_TENANT_RE = re.compile(r"^[a-zA-Z0-9._-]{1,128}$")


def validate_tenant_id(tenant: str) -> str:
    clean = (tenant or "common").strip() or "common"
    if not _TENANT_RE.match(clean) or ".." in clean:
        raise ValueError("Invalid Microsoft Tenant ID format.")
    return clean


def generate_pkce_pair() -> Tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


class _OAuthCallbackHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)

        # Ignore spurious browser probes like /favicon.ico that carry neither code nor error
        if parsed.path != "/" and "code" not in params and "error" not in params:
            self.send_response(404)
            self.end_headers()
            return
        if "code" not in params and "error" not in params:
            self.send_response(400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Waiting for OAuth callback...")
            return

        self.server.auth_code = params.get("code", [None])[0]
        self.server.auth_error = params.get("error_description", params.get("error", [None]))[0]
        self.server.returned_state = params.get("state", [None])[0]

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        html_msg = (
            "<html><body style='font-family:sans-serif;text-align:center;padding:40px;'>"
            "<h2>Authentication Complete</h2>"
            "<p>You may close this browser tab and return to alpinMail.</p>"
            "</body></html>"
        )
        self.wfile.write(html_msg.encode("utf-8"))
        threading.Thread(target=self.server.shutdown, daemon=True).start()

    def log_message(self, format, *args):
        return


class OAuthEngine:
    _refresh_lock = threading.RLock()

    def __init__(self, db: DatabaseManager, cipher: CredentialCipher):
        self.db = db
        self.cipher = cipher

    def get_google_client_secret(self, cfg: Optional[Dict[str, Any]] = None) -> str:
        """Reads encrypted google_client_secret, seamlessly migrating legacy plaintext config if present."""
        cfg = cfg if cfg is not None else load_settings()
        enc_val = (cfg.get("google_client_secret_enc") or "").strip()
        if enc_val:
            try:
                return self.cipher.decrypt_str(enc_val).strip()
            except Exception:
                logger.warning("Failed to decrypt stored Google client secret.")
                return ""
        plain_val = (cfg.get("google_client_secret") or "").strip()
        if plain_val and not self.cipher.is_locked() and os.path.abspath(self.cipher.key_path) == os.path.abspath(KEY_PATH):
            try:
                cfg["google_client_secret_enc"] = self.cipher.encrypt_str(plain_val)
                cfg["google_client_secret"] = ""
                save_settings(cfg)
            except Exception:
                pass
        return plain_val

    def run_interactive_login(self, provider: str, timeout_sec: int = 180) -> Dict[str, Any]:
        """
        provider: 'google' or 'microsoft'
        Opens system browser with PKCE loopback redirect and returns the created/updated account dict.
        """
        cfg = load_settings()
        verifier, challenge = generate_pkce_pair()
        state = secrets.token_urlsafe(24)

        httpd = socketserver.TCPServer(("127.0.0.1", 0), _OAuthCallbackHandler)
        httpd.auth_code = None
        httpd.auth_error = None
        httpd.returned_state = None
        port = httpd.server_address[1]
        redirect_uri = f"http://127.0.0.1:{port}"

        if provider == "google":
            client_id = cfg.get("google_client_id", "").strip()
            client_secret = self.get_google_client_secret(cfg)
            if not client_id:
                httpd.server_close()
                raise ValueError("Google Client ID is not configured.")
            query = urllib.parse.urlencode({
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": " ".join(GOOGLE_SCOPES),
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "access_type": "offline",
                "prompt": "consent",
                "state": state,
            })
            auth_url = f"{GOOGLE_AUTH_URL}?{query}"
        elif provider == "microsoft":
            client_id = cfg.get("microsoft_client_id", "").strip()
            tenant = validate_tenant_id(cfg.get("microsoft_tenant_id", "common"))
            if not client_id:
                httpd.server_close()
                raise ValueError("Microsoft Client ID is not configured.")
            query = urllib.parse.urlencode({
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": " ".join(MS_SCOPES),
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "response_mode": "query",
                "state": state,
            })
            auth_url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize?{query}"
        else:
            httpd.server_close()
            raise ValueError(f"Unsupported OAuth provider: {provider}")

        server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        server_thread.start()
        webbrowser.open(auth_url)

        server_thread.join(timeout=timeout_sec)
        if server_thread.is_alive():
            httpd.shutdown()
        httpd.server_close()

        if httpd.auth_error:
            raise RuntimeError(f"OAuth authorization failed: {httpd.auth_error}")
        if not httpd.auth_code or not httpd.returned_state or not hmac.compare_digest(httpd.returned_state, state):
            raise RuntimeError("OAuth sign-in timed out or state mismatch.")

        with requests.Session() as session:
            if provider == "google":
                token_payload = {
                    "client_id": client_id,
                    "code": httpd.auth_code,
                    "code_verifier": verifier,
                    "grant_type": "authorization_code",
                    "redirect_uri": redirect_uri,
                }
                if client_secret:
                    token_payload["client_secret"] = client_secret
                resp = session.post(GOOGLE_TOKEN_URL, data=token_payload, timeout=30)
                if not resp.ok:
                    raise RuntimeError(f"Google token exchange failed ({resp.status_code}).")
                tok = resp.json()
                access_token = tok["access_token"]
                refresh_token = tok.get("refresh_token", "")
                expires_at = int(time.time()) + int(tok.get("expires_in", 3600))

                u_resp = session.get(
                    GOOGLE_USERINFO_URL,
                    headers={"Authorization": f"Bearer {access_token}"},
                    timeout=20
                )
                u_resp.raise_for_status()
                profile = u_resp.json()
                email = profile["email"]
                full_name = profile.get("name", email.split("@")[0])

                with self._refresh_lock:
                    acc_id = self.db.upsert_oauth_account(
                        display_name="Gmail (OAuth)",
                        sender_full_name=full_name,
                        email_address=email,
                        imap_host="imap.gmail.com",
                        imap_port=993,
                        smtp_host="smtp.gmail.com",
                        smtp_port=465,
                        auth_type="oauth_google",
                        oauth_access_token=self.cipher.encrypt(access_token),
                        oauth_refresh_token=self.cipher.encrypt(refresh_token) if refresh_token else None,
                        oauth_expires_at=expires_at,
                        badge_color="#F43F5E"
                    )
                    return self.db.get_account_by_id(acc_id)

            else:
                tenant = validate_tenant_id(cfg.get("microsoft_tenant_id", "common"))
                token_url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
                token_payload = {
                    "client_id": client_id,
                    "code": httpd.auth_code,
                    "code_verifier": verifier,
                    "grant_type": "authorization_code",
                    "redirect_uri": redirect_uri,
                    "scope": " ".join(MS_SCOPES),
                }
                resp = session.post(token_url, data=token_payload, timeout=30)
                if not resp.ok:
                    raise RuntimeError(f"Microsoft token exchange failed ({resp.status_code}).")
                tok = resp.json()
                access_token = tok["access_token"]
                refresh_token = tok.get("refresh_token", "")
                expires_at = int(time.time()) + int(tok.get("expires_in", 3600))

                email = ""
                full_name = ""
                # Prefer authenticated Microsoft Graph /me profile over unverified JWT claims
                try:
                    me_resp = session.get(
                        "https://graph.microsoft.com/v1.0/me?$select=displayName,mail,userPrincipalName",
                        headers={"Authorization": f"Bearer {access_token}"},
                        timeout=15
                    )
                    if me_resp.ok:
                        me = me_resp.json()
                        email = (me.get("mail") or me.get("userPrincipalName") or "").strip()
                        full_name = (me.get("displayName") or "").strip()
                except Exception:
                    pass

                if not email:
                    id_token = tok.get("id_token", "")
                    claims = self._decode_jwt_payload(id_token)
                    if claims.get("aud") and claims.get("aud") != client_id:
                        raise RuntimeError("Microsoft ID token audience mismatch.")
                    email = (claims.get("preferred_username") or claims.get("email") or "").strip()
                    full_name = full_name or (claims.get("name") or "").strip()

                if not email:
                    raise RuntimeError("Unable to determine Microsoft account email address.")
                full_name = full_name or email.split("@")[0]

                with self._refresh_lock:
                    acc_id = self.db.upsert_oauth_account(
                        display_name="Outlook (OAuth)",
                        sender_full_name=full_name,
                        email_address=email,
                        imap_host="outlook.office365.com",
                        imap_port=993,
                        smtp_host="smtp.office365.com",
                        smtp_port=587,
                        auth_type="oauth_microsoft",
                        oauth_access_token=self.cipher.encrypt(access_token),
                        oauth_refresh_token=self.cipher.encrypt(refresh_token) if refresh_token else None,
                        oauth_expires_at=expires_at,
                        badge_color="#3B82F6"
                    )
                    return self.db.get_account_by_id(acc_id)

    @staticmethod
    def _decode_jwt_payload(jwt_token: str) -> Dict[str, Any]:
        parts = jwt_token.split(".")
        if len(parts) < 2:
            return {}
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        try:
            raw = base64.urlsafe_b64decode(padded.encode("ascii"))
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def get_valid_access_token(self, account: Dict[str, Any]) -> str:
        with self._refresh_lock:
            acc_id = account.get("id")
            fresh_acc = self.db.get_account_by_id(acc_id) if acc_id else account
            if not fresh_acc:
                raise RuntimeError("Account no longer exists.")

            now = int(time.time())
            enc_access = fresh_acc.get("oauth_access_token")
            if enc_access and now < int(fresh_acc.get("oauth_expires_at", 0)) - 60:
                return self.cipher.decrypt(enc_access)

            enc_refresh = fresh_acc.get("oauth_refresh_token")
            if not enc_refresh:
                raise RuntimeError(f"No refresh token stored for {fresh_acc['email_address']}. Re-authenticate in Settings.")
            refresh_token = self.cipher.decrypt(enc_refresh)
            cfg = load_settings()
            auth_type = fresh_acc.get("auth_type", "")

            if auth_type == "oauth_google":
                client_id = cfg.get("google_client_id", "").strip()
                client_secret = self.get_google_client_secret(cfg)
                payload = {
                    "client_id": client_id,
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                }
                if client_secret:
                    payload["client_secret"] = client_secret
                resp = requests.post(GOOGLE_TOKEN_URL, data=payload, timeout=30)
                if not resp.ok:
                    raise RuntimeError(
                        f"Google OAuth refresh failed ({resp.status_code}) for {fresh_acc['email_address']}. "
                        f"Please sign in again in Settings."
                    )
                tok = resp.json()
                new_access = tok["access_token"]
                new_expires = now + int(tok.get("expires_in", 3600))
                new_refresh = tok.get("refresh_token")
                self.db.update_oauth_tokens(
                    fresh_acc["id"],
                    self.cipher.encrypt(new_access),
                    new_expires,
                    refresh_token=self.cipher.encrypt(new_refresh) if new_refresh else None
                )
                return new_access

            if auth_type == "oauth_microsoft":
                client_id = cfg.get("microsoft_client_id", "").strip()
                tenant = validate_tenant_id(cfg.get("microsoft_tenant_id", "common"))
                token_url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
                payload = {
                    "client_id": client_id,
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                    "scope": " ".join(MS_SCOPES),
                }
                resp = requests.post(token_url, data=payload, timeout=30)
                if not resp.ok:
                    raise RuntimeError(
                        f"Microsoft OAuth refresh failed ({resp.status_code}) for {fresh_acc['email_address']}. "
                        f"Please sign in again in Settings."
                    )
                tok = resp.json()
                new_access = tok["access_token"]
                new_refresh = tok.get("refresh_token")
                new_expires = now + int(tok.get("expires_in", 3600))
                self.db.update_oauth_tokens(
                    fresh_acc["id"],
                    self.cipher.encrypt(new_access),
                    new_expires,
                    refresh_token=self.cipher.encrypt(new_refresh) if new_refresh else None
                )
                return new_access

            raise ValueError(f"Account {fresh_acc['email_address']} is not an OAuth account.")

    def get_microsoft_graph_token(self, account: Dict[str, Any]) -> str:
        """Mevcut refresh_token ile sadece Microsoft Graph (Contacts) için token üretir."""
        with self._refresh_lock:
            acc_id = account.get("id")
            fresh_acc = self.db.get_account_by_id(acc_id) if acc_id else account
            enc_refresh = fresh_acc.get("oauth_refresh_token") if fresh_acc else None
            if not enc_refresh:
                raise RuntimeError("No Microsoft refresh token found.")

            refresh_token = self.cipher.decrypt(enc_refresh)
            cfg = load_settings()
            client_id = cfg.get("microsoft_client_id", "").strip()
            tenant = validate_tenant_id(cfg.get("microsoft_tenant_id", "common"))
            host = "https://microsoftonline.com"
            token_url = f"https://{host}/{tenant}/oauth2/v2.0/token"

            graph_scope = "https://microsoft.com"
            payload = {
                "client_id": client_id,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
                "scope": f"{graph_scope} offline_access",
            }


            resp = requests.post(token_url, data=payload, timeout=30)
            if not resp.ok:
                raise RuntimeError(f"Microsoft Graph token failed ({resp.status_code}): {resp.text}")

            tok = resp.json()
            new_refresh = tok.get("refresh_token")
            if new_refresh:
                # Microsoft yeni refresh_token döndürdüyse veritabanında güncel tut
                self.db.update_oauth_tokens(
                    fresh_acc["id"],
                    fresh_acc["oauth_access_token"],
                    fresh_acc["oauth_expires_at"],
                    refresh_token=self.cipher.encrypt(new_refresh),
                )
            return tok["access_token"]
