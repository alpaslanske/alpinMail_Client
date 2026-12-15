import re
import urllib.parse
import xml.etree.ElementTree as ET
from typing import List, Dict, Any

import requests

from core.db_manager import DatabaseManager
from core.security import CredentialCipher
from core.oauth_motoru import OAuthEngine

try:
    from lxml import etree as _lxml_etree

    def _safe_xml_fromstring(xml_text: str):
        parser = _lxml_etree.XMLParser(
            resolve_entities=False,
            no_network=True,
            dtd_validation=False,
            load_dtd=False,
            huge_tree=False,
        )
        return _lxml_etree.fromstring(xml_text.encode("utf-8"), parser=parser)
except ImportError:
    try:
        from defusedxml.ElementTree import fromstring as _safe_xml_fromstring
    except ImportError:
        def _safe_xml_fromstring(xml_text: str) -> ET.Element:
            upper = xml_text.upper()
            if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
                raise ValueError("Unsafe XML DOCTYPE/ENTITY declaration rejected.")
            return ET.fromstring(xml_text)


def validate_carddav_url(carddav_url: str) -> str:
    clean = (carddav_url or "").strip()
    parsed = urllib.parse.urlparse(clean)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme == "https":
        if not host:
            raise ValueError("CardDAV URL must include a valid hostname.")
        return clean
    if scheme == "http" and host in ("localhost", "127.0.0.1", "::1"):
        return clean
    raise ValueError("CardDAV URL must use https:// to protect credentials in transit.")


def parse_vcards(vcf_text: str) -> List[Dict[str, str]]:
    """Parses one or more BEGIN:VCARD blocks into normalized contact dicts."""
    contacts: List[Dict[str, str]] = []
    blocks = re.split(r"BEGIN:VCARD", vcf_text, flags=re.IGNORECASE)
    for blk in blocks:
        if "END:VCARD" not in blk.upper():
            continue
        # Unfold RFC 6350 folded lines
        unfolded = re.sub(r"\r?\n[ \t]", "", blk)
        full_name = ""
        company = ""
        emails: List[str] = []
        phones: List[str] = []
        uid = ""
        notes = ""

        for raw_line in unfolded.splitlines():
            line = raw_line.strip()
            if not line or ":" not in line:
                continue
            prop, val = line.split(":", 1)
            prop_upper = prop.split(";")[0].upper()
            val_clean = val.strip()

            if prop_upper == "FN" and val_clean:
                full_name = val_clean
            elif prop_upper == "N" and not full_name and val_clean:
                parts = [p.strip() for p in val_clean.split(";") if p.strip()]
                if len(parts) >= 2:
                    full_name = f"{parts[1]} {parts[0]}"
                elif parts:
                    full_name = parts[0]
            elif prop_upper == "ORG" and val_clean:
                company = val_clean.split(";")[0].strip()
            elif prop_upper == "EMAIL" and "@" in val_clean:
                emails.append(val_clean.lower())
            elif prop_upper == "TEL" and val_clean:
                phones.append(val_clean)
            elif prop_upper == "UID" and val_clean:
                uid = val_clean
            elif prop_upper == "NOTE" and val_clean:
                notes = val_clean

        if emails:
            for em in emails:
                contacts.append({
                    "remote_id": uid,
                    "full_name": full_name or company or em.split("@")[0],
                    "company": company,
                    "email": em,
                    "phone": phones[0] if phones else "",
                    "notes": notes
                })
        elif full_name or company or phones:
            contacts.append({
                "remote_id": uid,
                "full_name": full_name or company or phones[0],
                "company": company,
                "email": "",
                "phone": phones[0] if phones else "",
                "notes": notes
            })
    return contacts


def export_vcards(contacts_list: List[Dict[str, Any]]) -> str:
    lines: List[str] = []
    for c in contacts_list:
        lines.append("BEGIN:VCARD")
        lines.append("VERSION:3.0")
        lines.append(f"FN:{c.get('full_name', '')}")
        if c.get("company"):
            lines.append(f"ORG:{c['company']}")
        if c.get("email"):
            lines.append(f"EMAIL;TYPE=INTERNET:{c['email']}")
        if c.get("phone"):
            lines.append(f"TEL;TYPE=CELL:{c['phone']}")
        if c.get("notes"):
            lines.append(f"NOTE:{c['notes']}")
        lines.append("END:VCARD")
    return "\r\n".join(lines) + "\r\n"


class ContactsEngine:
    def __init__(self, db: DatabaseManager, cipher: CredentialCipher, oauth_engine: OAuthEngine):
        self.db = db
        self.cipher = cipher
        self.oauth_engine = oauth_engine

    def sync_all_accounts(self) -> int:
        added_count = 0
        for acc in self.db.get_accounts():
            auth_type = acc.get("auth_type", "password")
            if auth_type == "oauth_google":
                added_count += self.sync_google_contacts(acc)
            # elif auth_type == "oauth_microsoft":
            #     added_count += self.sync_microsoft_contacts(acc)

            carddav_url = (acc.get("carddav_url") or "").strip()
            if carddav_url and (acc.get("carddav_encrypted_pass") or acc.get("encrypted_pass")):
                added_count += self.sync_carddav_contacts(acc, carddav_url)
        return added_count

    def sync_google_contacts(self, account: Dict[str, Any]) -> int:
        token = self.oauth_engine.get_valid_access_token(account)
        headers = {"Authorization": f"Bearer {token}"}
        batch: List[Dict[str, Any]] = []

        def _collect_person(person: Dict[str, Any], src_label: str):
            names = person.get("names", [])
            full_name = names[0].get("displayName", "") if names else ""
            orgs = person.get("organizations", [])
            company = orgs[0].get("name", "") if orgs else ""
            phones = person.get("phoneNumbers", [])
            phone = phones[0].get("value", "") if phones else ""
            bios = person.get("biographies", [])
            note = bios[0].get("value", "") if bios else ""
            res_name = person.get("resourceName", "")
            emails = [e.get("value", "").strip() for e in person.get("emailAddresses", []) if e.get("value", "").strip()]

            if emails:
                for em in emails:
                    batch.append({
                        "email": em,
                        "full_name": full_name,
                        "company": company,
                        "phone": phone,
                        "notes": note,
                        "source": src_label,
                        "account_id": account["id"],
                        "remote_id": res_name,
                    })
            elif full_name or company or phone:
                batch.append({
                    "email": "",
                    "full_name": full_name,
                    "company": company,
                    "phone": phone,
                    "notes": note,
                    "source": src_label,
                    "account_id": account["id"],
                    "remote_id": res_name,
                })

        with requests.Session() as session:
            session.headers.update(headers)

            # 1. Saved Google Contacts
            url = "https://people.googleapis.com/v1/people/me/connections"
            params: Dict[str, Any] = {
                "personFields": "names,organizations,emailAddresses,phoneNumbers,biographies",
                "pageSize": 500,
            }
            while url:
                resp = session.get(url, params=params, timeout=30)
                resp.raise_for_status()
                data = resp.json()
                for person in data.get("connections", []):
                    _collect_person(person, "google_people")
                next_token = data.get("nextPageToken")
                if next_token:
                    params["pageToken"] = next_token
                else:
                    url = ""

            # 2. Google "Other Contacts" (if scope granted)
            other_url = "https://people.googleapis.com/v1/otherContacts"
            other_params: Dict[str, Any] = {
                "readMask": "names,emailAddresses,phoneNumbers",
                "pageSize": 100,
            }
            while other_url:
                resp = session.get(other_url, params=other_params, timeout=30)
                if resp.status_code in (403, 404):
                    break
                resp.raise_for_status()
                data = resp.json()
                for person in data.get("otherContacts", []):
                    _collect_person(person, "google_other")
                next_token = data.get("nextPageToken")
                if next_token:
                    other_params["pageToken"] = next_token
                else:
                    other_url = ""

        return self.db.upsert_contacts_batch(batch, overwrite_existing=True)

    def sync_microsoft_contacts(self, account: Dict[str, Any]) -> int:
        token = self.oauth_engine.get_microsoft_graph_token(account)

        url = (
            "https://graph.microsoft.com/v1.0/me/contacts?"
            "$select=id,displayName,companyName,emailAddresses,mobilePhone,businessPhones,personalNotes&$top=250"
        )
        batch: List[Dict[str, Any]] = []

        with requests.Session() as session:
            session.headers.update({"Authorization": f"Bearer {token}"})
            while url:
                resp = session.get(url, timeout=30)
                resp.raise_for_status()
                data = resp.json()
                for item in data.get("value", []):
                    full_name = item.get("displayName", "")
                    company = item.get("companyName") or ""
                    phone = item.get("mobilePhone") or (item.get("businessPhones") or [""])[0]
                    note = item.get("personalNotes") or ""
                    rid = item.get("id", "")
                    emails = [
                        (em_obj.get("address") or "").strip()
                        for em_obj in item.get("emailAddresses", [])
                        if (em_obj.get("address") or "").strip()
                    ]
                    if emails:
                        for em in emails:
                            batch.append({
                                "email": em,
                                "full_name": full_name,
                                "company": company,
                                "phone": phone,
                                "notes": note,
                                "source": "ms_graph",
                                "account_id": account["id"],
                                "remote_id": rid,
                            })
                    elif full_name or company or phone:
                        batch.append({
                            "email": "",
                            "full_name": full_name,
                            "company": company,
                            "phone": phone,
                            "notes": note,
                            "source": "ms_graph",
                            "account_id": account["id"],
                            "remote_id": rid,
                        })
                url = data.get("@odata.nextLink", "")

        return self.db.upsert_contacts_batch(batch, overwrite_existing=True)

    def sync_carddav_contacts(self, account: Dict[str, Any], carddav_url: str) -> int:
        safe_url = validate_carddav_url(carddav_url)
        enc_secret = account.get("carddav_encrypted_pass") or account.get("encrypted_pass")
        if not enc_secret:
            raise ValueError(f"No password configured for CardDAV on {account['email_address']}.")
        password = self.cipher.decrypt(enc_secret)
        auth = (account["email_address"], password)

        report_xml = (
            '<?xml version="1.0" encoding="utf-8" ?>'
            '<C:addressbook-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:carddav">'
            '  <D:prop>'
            '    <D:getetag />'
            '    <C:address-data />'
            '  </D:prop>'
            '</C:addressbook-query>'
        )
        headers = {"Depth": "1", "Content-Type": "application/xml; charset=utf-8"}
        resp = requests.request("REPORT", safe_url, data=report_xml.encode("utf-8"), headers=headers, auth=auth, timeout=30)
        resp.raise_for_status()

        root = _safe_xml_fromstring(resp.text)
        batch: List[Dict[str, Any]] = []
        for elem in root.iter():
            tag = elem.tag if isinstance(elem.tag, str) else ""
            if tag.endswith("address-data") and elem.text:
                for c in parse_vcards(elem.text):
                    batch.append({
                        "email": c["email"],
                        "full_name": c["full_name"],
                        "company": c.get("company", ""),
                        "phone": c["phone"],
                        "notes": c["notes"],
                        "source": "carddav",
                        "account_id": account["id"],
                        "remote_id": c["remote_id"],
                    })
        return self.db.upsert_contacts_batch(batch, overwrite_existing=True)
