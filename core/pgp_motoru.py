import os
import re
import shutil
import subprocess
import tempfile
import threading
from typing import Dict, List, Optional, Tuple
from config import GNUPG_HOME_DIR, get_gpg_executable, ensure_dirs

_FPR_RE = re.compile(r"^[0-9A-Fa-f]{40}$")
_SAFE_ID_RE = re.compile(r"^[^-\s\r\n\x00][^\r\n\x00]{0,254}$")


def _sanitize_batch_field(val: str) -> str:
    return re.sub(r"[\r\n\x00]+", " ", (val or "")).strip()


def _validate_identifier(identifier: str) -> str:
    clean = (identifier or "").strip()
    if not clean or not _SAFE_ID_RE.match(clean):
        raise ValueError("Invalid OpenPGP key identifier.")
    return clean


class PGPEngine:
    def __init__(self, homedir: str = GNUPG_HOME_DIR):
        ensure_dirs()
        self.homedir = homedir
        os.makedirs(self.homedir, exist_ok=True)
        try:
            os.chmod(self.homedir, 0o700)
        except OSError:
            pass
        self._lock = threading.RLock()
        self._avail_cache: Optional[bool] = None
        self._pub_cache: Optional[Tuple[float, List[Dict[str, object]]]] = None
        self._sec_cache: Optional[Tuple[float, List[Dict[str, object]]]] = None

    def is_available(self) -> bool:
        if self._avail_cache is not None:
            return self._avail_cache
        gpg_bin = get_gpg_executable()
        if os.path.isabs(gpg_bin) and os.path.exists(gpg_bin):
            self._avail_cache = True
            return True
        self._avail_cache = shutil.which(gpg_bin) is not None
        return self._avail_cache

    def _keyring_mtime(self, secret: bool) -> float:
        paths = [os.path.join(self.homedir, "pubring.kbx"), os.path.join(self.homedir, "pubring.gpg")]
        if secret:
            paths.append(os.path.join(self.homedir, "private-keys-v1.d"))
        latest = 0.0
        for p in paths:
            try:
                if os.path.exists(p):
                    latest = max(latest, os.path.getmtime(p))
            except OSError:
                pass
        return latest

    def invalidate_cache(self):
        with self._lock:
            self._pub_cache = None
            self._sec_cache = None

    def _base_cmd(self, trust_always: bool = False) -> List[str]:
        ensure_dirs()
        cmd = [
            get_gpg_executable(),
            "--homedir", self.homedir,
            "--batch",
            "--yes",
            "--no-tty",
        ]
        if trust_always:
            cmd.extend(["--trust-model", "always"])
        return cmd

    def _run(self, args: List[str], input_bytes: Optional[bytes] = None,
             timeout: int = 45, trust_always: bool = False) -> subprocess.CompletedProcess:
        if not self.is_available():
            raise RuntimeError("GnuPG (gpg) binary not found in bin/ or system PATH.")
        cmd = self._base_cmd(trust_always=trust_always) + args
        return subprocess.run(
            cmd,
            input=input_bytes,
            capture_output=True,
            timeout=timeout,
            check=False,
        )

    @staticmethod
    def _parse_colon_keys(stdout_text: str) -> List[Dict[str, object]]:
        results: List[Dict[str, object]] = []
        current_fp = ""
        current_uids: List[str] = []
        current_emails: List[str] = []
        current_created = ""
        current_expires = ""
        current_algo_bits = ""
        current_validity = ""

        def _flush():
            if current_fp:
                results.append({
                    "fingerprint": current_fp,
                    "uid": current_uids[0] if current_uids else "",
                    "uids": list(current_uids),
                    "emails": list(current_emails),
                    "created": current_created,
                    "expires": current_expires,
                    "algo_bits": current_algo_bits,
                    "validity": current_validity,
                })

        for line in stdout_text.splitlines():
            parts = line.split(":")
            rec_type = parts[0]
            if rec_type in ("pub", "sec"):
                _flush()
                current_fp = ""
                current_uids = []
                current_emails = []
                current_validity = parts[1].strip() if len(parts) > 1 else ""
                bits = parts[2].strip() if len(parts) > 2 else ""
                algo = parts[3].strip() if len(parts) > 3 else ""
                current_created = parts[5].strip() if len(parts) > 5 else ""
                current_expires = parts[6].strip() if len(parts) > 6 else ""
                current_algo_bits = f"Algo {algo} ({bits}-bit)" if bits else f"Algo {algo}"
            elif rec_type == "fpr" and not current_fp and len(parts) > 9:
                current_fp = parts[9].strip().upper()
            elif rec_type == "uid" and len(parts) > 9:
                uid_validity = parts[1].strip() if len(parts) > 1 else ""
                if uid_validity in ("r", "e"):
                    continue
                uid_str = parts[9].strip()
                current_uids.append(uid_str)
                m = re.search(r"<([^>]+@[^>]+)>", uid_str)
                if m:
                    em = m.group(1).strip().lower()
                    if em not in current_emails:
                        current_emails.append(em)

        _flush()
        return results

    def list_keys(self, secret: bool = False, force_refresh: bool = False) -> List[Dict[str, object]]:
        """Returns cached list of key metadata dicts."""
        if not self.is_available():
            return []
        with self._lock:
            mtime = self._keyring_mtime(secret)
            cache = self._sec_cache if secret else self._pub_cache
            if not force_refresh and cache is not None and cache[0] == mtime:
                return [dict(k) for k in cache[1]]

            flag = "--list-secret-keys" if secret else "--list-keys"
            proc = self._run([flag, "--with-colons"])
            if proc.returncode != 0:
                return []
            parsed = self._parse_colon_keys(proc.stdout.decode("utf-8", errors="replace"))
            if secret:
                self._sec_cache = (mtime, parsed)
            else:
                self._pub_cache = (mtime, parsed)
            return [dict(k) for k in parsed]

    def find_key_for_email(self, email_addr: str, secret: bool = False) -> Optional[str]:
        target = (email_addr or "").strip().lower()
        if not target:
            return None
        for k in self.list_keys(secret=secret):
            if target in k.get("emails", []):
                return str(k["fingerprint"])
        return None

    def get_emails_for_fingerprint(self, fingerprint: str) -> List[str]:
        target = (fingerprint or "").strip().upper()
        if not target:
            return []
        for k in self.list_keys(secret=False):
            if str(k["fingerprint"]).upper() == target:
                return list(k.get("emails", []))
        return []

    def inspect_key_data(self, key_bytes: bytes) -> List[Dict[str, object]]:
        """Inspects an armored/binary OpenPGP key block WITHOUT importing it into the keyring."""
        if not self.is_available() or not key_bytes:
            return []
        proc = self._run(["--show-keys", "--with-colons"], input_bytes=key_bytes)
        if proc.returncode != 0:
            return []
        return self._parse_colon_keys(proc.stdout.decode("utf-8", errors="replace"))

    def generate_keypair(self, full_name: str, email_addr: str,
                         passphrase: str = "", expire_date: str = "2y") -> str:
        """Generates an Ed25519/Cv25519 keypair in data/gnupg/ and returns its fingerprint."""
        clean_name = _sanitize_batch_field(full_name or email_addr.split("@")[0])
        clean_email = _sanitize_batch_field(email_addr).lower()
        if not clean_email or "@" not in clean_email:
            raise ValueError("Valid email address is required for OpenPGP key generation.")
        clean_exp = _sanitize_batch_field(expire_date) or "0"
        if not re.match(r"^(0|\d+[dwmy]?)$", clean_exp):
            clean_exp = "2y"

        lines = [
            "Key-Type: eddsa",
            "Key-Curve: ed25519",
            "Key-Usage: sign",
            "Subkey-Type: ecdh",
            "Subkey-Curve: cv25519",
            "Subkey-Usage: encrypt",
            f"Name-Real: {clean_name}",
            f"Name-Email: {clean_email}",
            f"Expire-Date: {clean_exp}",
        ]
        if passphrase:
            lines.append(f"Passphrase: {_sanitize_batch_field(passphrase)}")
        else:
            lines.append("%no-protection")
        lines.append("%commit")
        batch_spec = "\n".join(lines) + "\n"

        proc = self._run(["--gen-key"], input_bytes=batch_spec.encode("utf-8"), timeout=60)
        self.invalidate_cache()
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"OpenPGP key generation failed: {err}")
        fp = self.find_key_for_email(clean_email, secret=True)
        if not fp:
            raise RuntimeError("Keypair generated but fingerprint could not be read.")
        return fp

    def get_key_details(self, identifier: str) -> Optional[Dict[str, str]]:
        """Returns detailed metadata + ASCII-armored public key block for an email or fingerprint."""
        if not self.is_available() or not (identifier or "").strip():
            return None
        try:
            clean_id = _validate_identifier(identifier)
        except ValueError:
            return None

        # Prefer fast cached lookup when querying by email or fingerprint
        low_id = clean_id.lower()
        up_id = clean_id.upper()
        matched = None
        for k in self.list_keys(secret=False):
            if str(k["fingerprint"]).upper() == up_id or low_id in k.get("emails", []):
                matched = k
                break

        if not matched:
            proc = self._run(["--list-keys", "--with-colons", "--", clean_id])
            if proc.returncode != 0:
                return None
            parsed = self._parse_colon_keys(proc.stdout.decode("utf-8", errors="replace"))
            if not parsed:
                return None
            matched = parsed[0]

        fpr = str(matched["fingerprint"])
        try:
            armored = self.export_public_key(fpr)
        except Exception:
            armored = ""
        return {
            "fingerprint": fpr,
            "uid": str(matched.get("uid", "")),
            "algo_bits": str(matched.get("algo_bits", "")),
            "created": str(matched.get("created", "")),
            "expires": str(matched.get("expires", "")),
            "armored": armored,
        }

    def export_public_key(self, identifier: str) -> str:
        clean_id = _validate_identifier(identifier)
        proc = self._run(["--armor", "--export", "--", clean_id])
        if proc.returncode != 0 or not proc.stdout:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"Failed to export public key: {err}")
        return proc.stdout.decode("utf-8", errors="replace")

    def import_key_data(self, key_bytes: bytes) -> List[Dict[str, object]]:
        """Imports armored/binary PGP key block into data/gnupg/ and returns imported public key entries."""
        before_fps = {str(k["fingerprint"]) for k in self.list_keys(secret=False, force_refresh=True)}
        proc = self._run(["--import"], input_bytes=key_bytes)
        self.invalidate_cache()
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"OpenPGP key import failed: {err}")
        after_keys = self.list_keys(secret=False, force_refresh=True)
        newly_imported = [k for k in after_keys if str(k["fingerprint"]) not in before_fps]
        return newly_imported if newly_imported else self.inspect_key_data(key_bytes)

    def sign_detached(self, payload_bytes: bytes, signer_email_or_fpr: str) -> str:
        """Creates an ASCII-armored detached signature (RFC 3156 PGP/MIME)."""
        clean_signer = _validate_identifier(signer_email_or_fpr)
        fpr = clean_signer if _FPR_RE.match(clean_signer) else self.find_key_for_email(clean_signer, secret=True)
        if not fpr:
            raise RuntimeError(f"No OpenPGP private key found for {clean_signer}.")
        proc = self._run(
            ["--armor", "--detach-sign", "--digest-algo", "SHA256", "--local-user", fpr],
            input_bytes=payload_bytes,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"PGP signing failed: {err}")
        return proc.stdout.decode("utf-8", errors="replace")

    def encrypt_bytes(self, payload_bytes: bytes, recipient_emails: List[str],
                      signer_email: Optional[str] = None,
                      pinned_fingerprints: Optional[Dict[str, str]] = None) -> str:
        """
        Encrypts (and optionally signs) payload_bytes to exact validated fingerprints.
        Uses --trust-model always ONLY after resolving recipients to pinned 40-char fingerprints.
        """
        pinned = pinned_fingerprints or {}
        recipient_fprs: List[str] = []
        missing: List[str] = []

        for raw_rcpt in sorted({r.strip().lower() for r in recipient_emails if r.strip()}):
            if _FPR_RE.match(raw_rcpt):
                recipient_fprs.append(raw_rcpt.upper())
                continue
            fpr = (pinned.get(raw_rcpt) or "").strip().upper()
            if not _FPR_RE.match(fpr):
                fpr = (self.find_key_for_email(raw_rcpt, secret=False) or "").upper()
            if not _FPR_RE.match(fpr):
                missing.append(raw_rcpt)
            else:
                recipient_fprs.append(fpr)

        if missing:
            raise ValueError(f"Missing OpenPGP public key for: {', '.join(missing)}")

        args = ["--armor", "--encrypt"]
        if signer_email:
            signer_fpr = (
                signer_email.strip().upper()
                if _FPR_RE.match(signer_email.strip())
                else self.find_key_for_email(signer_email, secret=True)
            )
            if not signer_fpr:
                raise ValueError(f"No OpenPGP private key found for {signer_email}.")
            args.extend(["--sign", "--digest-algo", "SHA256", "--local-user", signer_fpr])

        for fpr in sorted(set(recipient_fprs)):
            args.extend(["--recipient", fpr])

        proc = self._run(args, input_bytes=payload_bytes, trust_always=True)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"PGP encryption failed: {err}")
        return proc.stdout.decode("utf-8", errors="replace")

    def decrypt_bytes(self, ciphertext_bytes: bytes, expected_sender: str = "") -> Tuple[bytes, Dict[str, str]]:
        """Decrypts an OpenPGP message and extracts any embedded signature status."""
        proc = self._run(["--status-fd", "2", "--decrypt"], input_bytes=ciphertext_bytes)
        status_text = proc.stderr.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            raise RuntimeError(f"PGP decryption failed: {status_text.strip()}")
        sig_info = self._parse_gpg_status(status_text, expected_sender=expected_sender)
        return proc.stdout, sig_info

    def verify_detached(self, signed_data_bytes: bytes, sig_bytes: bytes, expected_sender: str = "") -> Dict[str, str]:
        """Verifies a detached signature against signed_data_bytes using 0600 temporary descriptor files."""
        with tempfile.NamedTemporaryFile(delete=False) as f_sig, tempfile.NamedTemporaryFile(delete=False) as f_data:
            f_sig.write(sig_bytes)
            f_data.write(signed_data_bytes)
            sig_path = f_sig.name
            data_path = f_data.name
        try:
            proc = self._run(["--status-fd", "2", "--verify", "--", sig_path, data_path])
            status_text = proc.stderr.decode("utf-8", errors="replace")
            return self._parse_gpg_status(status_text, expected_sender=expected_sender)
        finally:
            for p in (sig_path, data_path):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def _parse_gpg_status(self, status_stderr: str, expected_sender: str = "") -> Dict[str, str]:
        info = {
            "signed": "no",
            "valid": "no",
            "signer": "",
            "signer_fpr": "",
            "sender_mismatch": "no",
        }
        invalid_key = False
        for line in status_stderr.splitlines():
            if "[GNUPG:] EXPKEYSIG " in line or "[GNUPG:] REVKEYSIG " in line or "[GNUPG:] EXPSIG " in line:
                invalid_key = True
                info["signed"] = "yes"
                info["valid"] = "no"
            elif "[GNUPG:] GOODSIG " in line:
                info["signed"] = "yes"
                if not invalid_key:
                    info["valid"] = "yes"
                parts = line.split(" ", 3)
                info["signer"] = parts[3].strip() if len(parts) > 3 else ""
            elif "[GNUPG:] VALIDSIG " in line:
                info["signed"] = "yes"
                if not invalid_key:
                    info["valid"] = "yes"
                parts = line.split()
                # [GNUPG:] VALIDSIG <fpr> ... <primary_fpr>
                if len(parts) >= 3:
                    info["signer_fpr"] = parts[11].upper() if len(parts) > 11 and _FPR_RE.match(parts[11]) else parts[2].upper()
            elif "[GNUPG:] BADSIG " in line or "[GNUPG:] ERRSIG " in line:
                info["signed"] = "yes"
                info["valid"] = "no"
                parts = line.split(" ", 3)
                info["signer"] = parts[3].strip() if len(parts) > 3 else ""
        if invalid_key:
            info["valid"] = "no"

        # Verify cryptographic signer UID matches From: email header
        exp = (expected_sender or "").strip().lower()
        if info["signed"] == "yes" and info["valid"] == "yes" and exp:
            signer_emails = set()
            if info["signer_fpr"]:
                signer_emails.update(self.get_emails_for_fingerprint(info["signer_fpr"]))
            m = re.search(r"<([^>]+@[^>]+)>", info["signer"])
            if m:
                signer_emails.add(m.group(1).strip().lower())
            if signer_emails and exp not in signer_emails:
                info["sender_mismatch"] = "yes"
        return info
