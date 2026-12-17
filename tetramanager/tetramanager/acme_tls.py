"""Generic Custom Domain HTTPS, RFC 8555 ACME v2 (Let's Encrypt DNS-01), & SNI Hot-Reload Router.

Features:
- Pure-Python Let's Encrypt ACME v2 client using `cryptography` + `httpx` (zero external binaries).
- Supports ANY custom domain (e.g. `lights.example.com` or `*.example.com`) with ZERO open ports!
- Multi-provider DNS-01 automation:
  * Cloudflare API Token (`Zone:DNS:Edit`) — also supports 1-click A record → Pi LAN IP
  * Porkbun API Key + Secret — also supports 1-click A record → Pi LAN IP
  * Namecheap XML API (`api_user` + `api_key` + auto client IP)
  * DuckDNS Token (free subdomain + A record + TXT automation)
  * DigitalOcean API Token
  * Generic HTTPS Webhook (`POST {"action": "present"|"cleanup", "domain": ..., "fqdn": ..., "value": ...}`)
  * Guided Manual DNS-01 (works with ANY DNS host / Namecheap BasicDNS with zero API keys!)
  * Custom PEM Upload (`fullchain.pem` + `privkey.pem`)
- Live DNS-over-HTTPS (Cloudflare + Google DoH) & local OS DNS check that detects router
  DNS Rebinding Protection automatically.
- `TlsCertificateRouter` attaches an OpenSSL SNI callback to Uvicorn so custom-domain visits
  receive the trusted Let's Encrypt certificate while LAN IP / localhost visits keep receiving
  the local CA certificate — with zero-downtime hot reload on issue or background auto-renewal!
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
import xml.etree.ElementTree as ET
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils as asym_utils
from cryptography.x509.oid import NameOID

logger = logging.getLogger(__name__)

LETSENCRYPT_PROD_DIR = "https://acme-v02.api.letsencrypt.org/directory"
LETSENCRYPT_STAGING_DIR = "https://acme-staging-v02.api.letsencrypt.org/directory"

VALID_DNS_PROVIDERS = (
    "manual",
    "cloudflare",
    "porkbun",
    "namecheap",
    "duckdns",
    "digitalocean",
    "webhook",
    "upload",
)

_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def normalize_domain(raw: str) -> str:
    """Clean and validate a user-entered domain (strips scheme, port, path, trailing dots)."""
    s = (raw or "").strip().lower()
    if "://" in s:
        s = s.split("://", 1)[1]
    s = s.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if ":" in s and not s.startswith("["):
        s = s.split(":", 1)[0]
    s = s.strip().rstrip(".")
    if s.startswith("*."):
        s = s[2:]
    if not s or "." not in s or len(s) > 253:
        return ""
    labels = s.split(".")
    if any(not _HOST_LABEL_RE.match(lbl) for lbl in labels):
        return ""
    # Reject raw IP addresses (Let's Encrypt DNS-01 requires a public DNS domain)
    try:
        ipaddress.ip_address(s)
        return ""
    except ValueError:
        pass
    return s


def split_domain_host_and_apex(domain: str) -> Tuple[str, str]:
    """Split a DNS name like `lights.example.house` or `_acme-challenge.lights.example.house`
    into (`lights`, `example.house`) or (`_acme-challenge.lights`, `example.house`).

    For 2-label domains like `example.house`, returns (`@`, `example.house`).
    """
    clean = (domain or "").strip().lower().rstrip(".")
    if "://" in clean:
        clean = clean.split("://", 1)[1].split("/", 1)[0]
    parts = [p for p in clean.split(".") if p]
    if len(parts) <= 2:
        return "@", ".".join(parts)
    return ".".join(parts[:-2]), ".".join(parts[-2:])


def detect_lan_ip() -> str:
    """Best-effort detection of the host's primary LAN IPv4 address."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return ""


def _write_atomic(path: str, content: bytes, mode: int = 0o600) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, mode)
    except OSError:
        pass


# ----------------------------------------------------------------------
# Certificate Inspection & Key-Match Validation
# ----------------------------------------------------------------------
def inspect_pem_certificate(cert_path: str) -> Optional[Dict[str, Any]]:
    """Inspect a PEM certificate file (leaf + chain) and return structured metadata."""
    if not cert_path or not os.path.isfile(cert_path):
        return None
    try:
        with open(cert_path, "rb") as f:
            raw = f.read()
        return inspect_pem_bytes(raw)
    except Exception as exc:
        logger.warning("Failed inspecting PEM cert %s: %s", cert_path, exc)
        return None


def inspect_pem_bytes(cert_pem: bytes) -> Dict[str, Any]:
    """Parse the leaf certificate from PEM bytes and return SANs, issuer, and expiry details."""
    certs = x509.load_pem_x509_certificates(cert_pem)
    if not certs:
        raise ValueError("No X.509 certificate found in PEM data")
    leaf = certs[0]
    now = datetime.datetime.now(datetime.timezone.utc)
    nb = getattr(leaf, "not_valid_before_utc", None) or leaf.not_valid_before.replace(tzinfo=datetime.timezone.utc)
    na = getattr(leaf, "not_valid_after_utc", None) or leaf.not_valid_after.replace(tzinfo=datetime.timezone.utc)
    days_left = (na - now).total_seconds() / 86400.0

    sans: List[str] = []
    try:
        san_ext = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        for name in san_ext.get_values_for_type(x509.DNSName):
            sans.append(str(name).lower())
        for ip in san_ext.get_values_for_type(x509.IPAddress):
            sans.append(str(ip))
    except x509.ExtensionNotFound:
        pass

    subject_cn = ""
    try:
        cns = leaf.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        if cns:
            subject_cn = str(cns[0].value)
    except Exception:
        pass

    issuer_cn = ""
    issuer_org = ""
    try:
        icns = leaf.issuer.get_attributes_for_oid(NameOID.COMMON_NAME)
        if icns:
            issuer_cn = str(icns[0].value)
        iorgs = leaf.issuer.get_attributes_for_oid(NameOID.ORGANIZATION_NAME)
        if iorgs:
            issuer_org = str(iorgs[0].value)
    except Exception:
        pass

    issuer_full = f"{issuer_org} ({issuer_cn})".strip(" ()") if issuer_org and issuer_cn else (issuer_cn or issuer_org)
    is_staging = "staging" in issuer_full.lower() or "pretend pear" in issuer_full.lower() or "fake le" in issuer_full.lower()

    return {
        "subject_cn": subject_cn,
        "issuer": issuer_full,
        "sans": sans,
        "chain_length": len(certs),
        "not_before": nb.isoformat(),
        "not_after": na.isoformat(),
        "days_remaining": round(days_left, 1),
        "is_expired": days_left <= 0.0,
        "is_staging": is_staging,
        "sha256": leaf.fingerprint(hashes.SHA256()).hex(),
    }


def validate_cert_key_pair(cert_pem: bytes, key_pem: bytes) -> Dict[str, Any]:
    """Validate PEM certificate chain + private key match cryptographically."""
    certs = x509.load_pem_x509_certificates(cert_pem)
    if not certs:
        raise ValueError("Certificate PEM contains no certificates")
    leaf = certs[0]
    priv = serialization.load_pem_private_key(key_pem, password=None)

    pub_cert = leaf.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    pub_key = priv.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    if pub_cert != pub_key:
        raise ValueError("Private key does not match the leaf certificate's public key")
    return inspect_pem_bytes(cert_pem)


def hostname_matches_sans(hostname: str, sans: List[str]) -> bool:
    """RFC 6125 DNS hostname matching (exact and single-label wildcard `*.example.com`)."""
    h = (hostname or "").strip().lower().rstrip(".")
    if not h:
        return False
    for pat in sans:
        p = pat.strip().lower().rstrip(".")
        if p == h:
            return True
        if p.startswith("*.") and h.count(".") >= 2:
            suffix = p[2:]
            # Single-label wildcard match: `lights.example.house` matches `*.example.house`
            if h.endswith("." + suffix) and "." not in h[: -(len(suffix) + 1)]:
                return True
    return False


# ----------------------------------------------------------------------
# Live DNS-over-HTTPS & Local Rebinding Diagnostic
# ----------------------------------------------------------------------
def _doh_query(name: str, qtype: str) -> List[str]:
    """Query Cloudflare + Google DoH for A or TXT records cleanly."""
    endpoints = (
        ("https://cloudflare-dns.com/dns-query", {"accept": "application/dns-json"}),
        ("https://dns.google/resolve", {"accept": "application/json"}),
    )
    for url, headers in endpoints:
        try:
            with httpx.Client(timeout=5.0) as client:
                r = client.get(url, params={"name": name, "type": qtype}, headers=headers)
                if r.status_code != 200:
                    continue
                data = r.json()
                ans = data.get("Answer") or []
                vals: List[str] = []
                for item in ans:
                    v = str(item.get("data") or "").strip()
                    if qtype.upper() == "TXT":
                        # Strip surrounding quotes and concatenate multi-part quoted TXT chunks
                        v = re.sub(r'"\s*"', "", v).strip('"')
                    if v:
                        vals.append(v)
                return vals
        except Exception:
            continue
    return []


def check_domain_dns(
    domain: str,
    expected_lan_ip: str = "",
    expected_txt: str = "",
    txt_fqdn: str = "",
) -> Dict[str, Any]:
    """Check public A record, local OS DNS resolution (rebinding check), and optional ACME TXT."""
    clean = normalize_domain(domain)
    if not clean:
        return {"ok": False, "error": "Invalid domain name"}

    lan_ip = expected_lan_ip or detect_lan_ip()
    public_a = _doh_query(clean, "A")
    local_a: List[str] = []
    local_err = ""
    try:
        infos = socket.getaddrinfo(clean, None, socket.AF_INET)
        local_a = sorted({i[4][0] for i in infos})
    except Exception as exc:
        local_err = str(exc)

    a_matches_lan = bool(lan_ip and (lan_ip in public_a or lan_ip in local_a))
    # Detect router DNS Rebinding Protection: public DNS returns private LAN IP, local resolver fails!
    rebinding_suspected = bool(
        public_a
        and any(ipaddress.ip_address(ip).is_private for ip in public_a if _is_ipv4(ip))
        and not local_a
    )

    out: Dict[str, Any] = {
        "ok": True,
        "domain": clean,
        "lan_ip": lan_ip,
        "public_a": public_a,
        "local_a": local_a,
        "local_error": local_err,
        "a_matches_lan": a_matches_lan,
        "rebinding_suspected": rebinding_suspected,
    }

    if txt_fqdn or expected_txt:
        q_fqdn = txt_fqdn or f"_acme-challenge.{clean}"
        txt_vals = _doh_query(q_fqdn, "TXT")
        out["txt_fqdn"] = q_fqdn
        out["txt_records"] = txt_vals
        out["txt_matched"] = bool(expected_txt and expected_txt in txt_vals)

    return out


def _is_ipv4(s: str) -> bool:
    try:
        return isinstance(ipaddress.ip_address(s), ipaddress.IPv4Address)
    except ValueError:
        return False


# ----------------------------------------------------------------------
# Pluggable DNS-01 Providers (Cloudflare, Porkbun, Namecheap, DuckDNS, DO, Webhook)
# ----------------------------------------------------------------------
class BaseDnsProvider:
    name: str = "base"

    def present_txt(self, fqdn: str, value: str) -> Any:
        raise NotImplementedError

    def cleanup_txt(self, fqdn: str, value: str, handle: Any) -> None:
        raise NotImplementedError

    def set_a_record(self, domain: str, ip: str) -> Dict[str, Any]:
        raise NotImplementedError(f"Auto A-record creation is not supported for provider '{self.name}'")


class CloudflareDnsProvider(BaseDnsProvider):
    name = "cloudflare"
    API = "https://api.cloudflare.com/client/v4"

    def __init__(self, api_token: str) -> None:
        if not api_token:
            raise ValueError("Cloudflare API Token (Zone:DNS:Edit) is required")
        self._headers = {
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
        }

    def _find_zone(self, client: httpx.Client, fqdn: str) -> Tuple[str, str]:
        parts = fqdn.strip(".").lower().split(".")
        for i in range(len(parts) - 1):
            cand = ".".join(parts[i:])
            r = client.get(f"{self.API}/zones", headers=self._headers, params={"name": cand, "status": "active"})
            r.raise_for_status()
            res = r.json().get("result") or []
            if res:
                return str(res[0]["id"]), cand
        raise RuntimeError(f"Could not find an active Cloudflare DNS zone matching '{fqdn}'")

    def present_txt(self, fqdn: str, value: str) -> Any:
        with httpx.Client(timeout=15.0) as client:
            zone_id, _ = self._find_zone(client, fqdn)
            r = client.post(
                f"{self.API}/zones/{zone_id}/dns_records",
                headers=self._headers,
                json={"type": "TXT", "name": fqdn, "content": f'"{value}"', "ttl": 60},
            )
            r.raise_for_status()
            data = r.json()
            if not data.get("success"):
                raise RuntimeError(f"Cloudflare TXT create failed: {data.get('errors')}")
            return (zone_id, str(data["result"]["id"]))

    def cleanup_txt(self, fqdn: str, value: str, handle: Any) -> None:
        if not handle:
            return
        zone_id, rec_id = handle
        with httpx.Client(timeout=15.0) as client:
            client.delete(f"{self.API}/zones/{zone_id}/dns_records/{rec_id}", headers=self._headers)

    def set_a_record(self, domain: str, ip: str) -> Dict[str, Any]:
        with httpx.Client(timeout=15.0) as client:
            zone_id, zone_name = self._find_zone(client, domain)
            r_list = client.get(
                f"{self.API}/zones/{zone_id}/dns_records",
                headers=self._headers,
                params={"type": "A", "name": domain},
            )
            r_list.raise_for_status()
            existing = r_list.json().get("result") or []
            body = {"type": "A", "name": domain, "content": ip, "ttl": 120, "proxied": False}
            if existing:
                rec_id = existing[0]["id"]
                r = client.put(f"{self.API}/zones/{zone_id}/dns_records/{rec_id}", headers=self._headers, json=body)
            else:
                r = client.post(f"{self.API}/zones/{zone_id}/dns_records", headers=self._headers, json=body)
            r.raise_for_status()
            data = r.json()
            if not data.get("success"):
                raise RuntimeError(f"Cloudflare A record update failed: {data.get('errors')}")
            return {"ok": True, "zone": zone_name, "domain": domain, "ip": ip}


class PorkbunDnsProvider(BaseDnsProvider):
    name = "porkbun"
    API = "https://api.porkbun.com/api/json/v3"

    def __init__(self, api_key: str, secret_api_key: str) -> None:
        if not api_key or not secret_api_key:
            raise ValueError("Porkbun API Key and Secret API Key are required")
        self._auth = {"apikey": api_key, "secretapikey": secret_api_key}

    def _split(self, fqdn: str) -> Tuple[str, str]:
        parts = fqdn.strip(".").lower().split(".")
        if len(parts) < 2:
            raise ValueError(f"Invalid FQDN: {fqdn}")
        apex = ".".join(parts[-2:])
        sub = ".".join(parts[:-2])
        return apex, sub

    def present_txt(self, fqdn: str, value: str) -> Any:
        apex, sub = self._split(fqdn)
        with httpx.Client(timeout=15.0) as client:
            r = client.post(
                f"{self.API}/dns/create/{apex}",
                json={**self._auth, "name": sub, "type": "TXT", "content": value, "ttl": "600"},
            )
            r.raise_for_status()
            data = r.json()
            if data.get("status") != "SUCCESS":
                raise RuntimeError(f"Porkbun TXT create failed: {data.get('message')}")
            return (apex, str(data.get("id", "")))

    def cleanup_txt(self, fqdn: str, value: str, handle: Any) -> None:
        if not handle or not handle[1]:
            return
        apex, rec_id = handle
        with httpx.Client(timeout=15.0) as client:
            client.post(f"{self.API}/dns/delete/{apex}/{rec_id}", json=self._auth)

    def set_a_record(self, domain: str, ip: str) -> Dict[str, Any]:
        apex, sub = self._split(domain)
        with httpx.Client(timeout=15.0) as client:
            # Remove any existing A record for sub, then create fresh
            if sub:
                client.post(f"{self.API}/dns/deleteByNameType/{apex}/A/{sub}", json=self._auth)
            r = client.post(
                f"{self.API}/dns/create/{apex}",
                json={**self._auth, "name": sub, "type": "A", "content": ip, "ttl": "600"},
            )
            r.raise_for_status()
            data = r.json()
            if data.get("status") != "SUCCESS":
                raise RuntimeError(f"Porkbun A record failed: {data.get('message')}")
            return {"ok": True, "zone": apex, "domain": domain, "ip": ip}


class DuckDnsProvider(BaseDnsProvider):
    name = "duckdns"

    def __init__(self, api_token: str) -> None:
        if not api_token:
            raise ValueError("DuckDNS token is required")
        self._token = api_token

    @staticmethod
    def _sub(fqdn: str) -> str:
        clean = fqdn.strip(".").lower()
        if clean.startswith("_acme-challenge."):
            clean = clean[len("_acme-challenge."):]
        if not clean.endswith(".duckdns.org"):
            raise ValueError("DuckDNS domains must end with .duckdns.org")
        return clean[: -len(".duckdns.org")].split(".")[-1]

    def present_txt(self, fqdn: str, value: str) -> Any:
        sub = self._sub(fqdn)
        with httpx.Client(timeout=15.0) as client:
            r = client.get(
                "https://www.duckdns.org/update",
                params={"domains": sub, "token": self._token, "txt": value},
            )
            r.raise_for_status()
            if r.text.strip().upper() != "OK":
                raise RuntimeError(f"DuckDNS TXT update failed: {r.text.strip()}")
            return sub

    def cleanup_txt(self, fqdn: str, value: str, handle: Any) -> None:
        if not handle:
            return
        with httpx.Client(timeout=15.0) as client:
            client.get(
                "https://www.duckdns.org/update",
                params={"domains": str(handle), "token": self._token, "txt": "", "clear": "true"},
            )

    def set_a_record(self, domain: str, ip: str) -> Dict[str, Any]:
        sub = self._sub(domain)
        with httpx.Client(timeout=15.0) as client:
            r = client.get(
                "https://www.duckdns.org/update",
                params={"domains": sub, "token": self._token, "ip": ip},
            )
            r.raise_for_status()
            if r.text.strip().upper() != "OK":
                raise RuntimeError(f"DuckDNS IP update failed: {r.text.strip()}")
            return {"ok": True, "zone": "duckdns.org", "domain": domain, "ip": ip}


class DigitalOceanDnsProvider(BaseDnsProvider):
    name = "digitalocean"
    API = "https://api.digitalocean.com/v2"

    def __init__(self, api_token: str) -> None:
        if not api_token:
            raise ValueError("DigitalOcean API Token is required")
        self._headers = {"Authorization": f"Bearer {api_token}", "Content-Type": "application/json"}

    def present_txt(self, fqdn: str, value: str) -> Any:
        host, apex = split_domain_host_and_apex(fqdn)
        with httpx.Client(timeout=15.0) as client:
            r = client.post(
                f"{self.API}/domains/{apex}/records",
                headers=self._headers,
                json={"type": "TXT", "name": host, "data": value, "ttl": 60},
            )
            r.raise_for_status()
            rec_id = (r.json().get("domain_record") or {}).get("id")
            return (apex, rec_id)

    def cleanup_txt(self, fqdn: str, value: str, handle: Any) -> None:
        if not handle or not handle[1]:
            return
        apex, rec_id = handle
        with httpx.Client(timeout=15.0) as client:
            client.delete(f"{self.API}/domains/{apex}/records/{rec_id}", headers=self._headers)


class NamecheapDnsProvider(BaseDnsProvider):
    name = "namecheap"
    API = "https://api.namecheap.com/xml.response"

    def __init__(self, api_user: str, api_key: str) -> None:
        if not api_user or not api_key:
            raise ValueError("Namecheap API Username and API Key are required")
        self._user = api_user
        self._key = api_key

    @staticmethod
    def _public_ip(client: httpx.Client) -> str:
        for url in ("https://api.ipify.org", "https://icanhazip.com"):
            try:
                r = client.get(url, timeout=5.0)
                if r.status_code == 200 and _is_ipv4(r.text.strip()):
                    return r.text.strip()
            except Exception:
                continue
        raise RuntimeError("Could not detect public IPv4 for Namecheap API ClientIp")

    def _get_hosts(self, client: httpx.Client, sld: str, tld: str, cip: str) -> List[Dict[str, str]]:
        r = client.get(
            self.API,
            params={
                "ApiUser": self._user,
                "ApiKey": self._key,
                "UserName": self._user,
                "ClientIp": cip,
                "Command": "namecheap.domains.dns.getHosts",
                "SLD": sld,
                "TLD": tld,
            },
        )
        r.raise_for_status()
        root = ET.fromstring(r.text)
        if root.attrib.get("Status") != "OK":
            errs = [e.text for e in root.iter() if e.tag.endswith("Error") and e.text]
            raise RuntimeError(f"Namecheap API error: {'; '.join(errs) or r.text[:200]}")
        hosts: List[Dict[str, str]] = []
        for elem in root.iter():
            if elem.tag.endswith("host"):
                hosts.append(
                    {
                        "HostName": elem.attrib.get("Name", "@"),
                        "RecordType": elem.attrib.get("Type", "A"),
                        "Address": elem.attrib.get("Address", ""),
                        "TTL": elem.attrib.get("TTL", "1800"),
                        "MXPref": elem.attrib.get("MXPref", "10"),
                    }
                )
        return hosts

    def _set_hosts(self, client: httpx.Client, sld: str, tld: str, cip: str, hosts: List[Dict[str, str]]) -> None:
        params: Dict[str, str] = {
            "ApiUser": self._user,
            "ApiKey": self._key,
            "UserName": self._user,
            "ClientIp": cip,
            "Command": "namecheap.domains.dns.setHosts",
            "SLD": sld,
            "TLD": tld,
        }
        for idx, h in enumerate(hosts, start=1):
            params[f"HostName{idx}"] = h["HostName"]
            params[f"RecordType{idx}"] = h["RecordType"]
            params[f"Address{idx}"] = h["Address"]
            params[f"TTL{idx}"] = h.get("TTL", "60")
            if h["RecordType"] == "MX":
                params[f"MXPref{idx}"] = h.get("MXPref", "10")
        r = client.post(self.API, data=params)
        r.raise_for_status()
        root = ET.fromstring(r.text)
        if root.attrib.get("Status") != "OK":
            errs = [e.text for e in root.iter() if e.tag.endswith("Error") and e.text]
            raise RuntimeError(f"Namecheap setHosts error: {'; '.join(errs) or r.text[:200]}")

    def present_txt(self, fqdn: str, value: str) -> Any:
        host, apex = split_domain_host_and_apex(fqdn)
        sld, tld = apex.split(".", 1)
        with httpx.Client(timeout=20.0) as client:
            cip = self._public_ip(client)
            hosts = self._get_hosts(client, sld, tld, cip)
            hosts.append({"HostName": host, "RecordType": "TXT", "Address": value, "TTL": "60"})
            self._set_hosts(client, sld, tld, cip, hosts)
            return (sld, tld, host, value)

    def cleanup_txt(self, fqdn: str, value: str, handle: Any) -> None:
        if not handle:
            return
        sld, tld, host, val = handle
        with httpx.Client(timeout=20.0) as client:
            cip = self._public_ip(client)
            hosts = self._get_hosts(client, sld, tld, cip)
            filtered = [
                h for h in hosts
                if not (h["HostName"].lower() == host.lower() and h["RecordType"] == "TXT" and h["Address"] == val)
            ]
            self._set_hosts(client, sld, tld, cip, filtered)


class WebhookDnsProvider(BaseDnsProvider):
    name = "webhook"

    def __init__(self, webhook_url: str, api_token: str = "") -> None:
        if not webhook_url or not webhook_url.startswith(("http://", "https://")):
            raise ValueError("A valid http(s):// DNS Webhook URL is required")
        self._url = webhook_url
        self._headers = {"Content-Type": "application/json"}
        if api_token:
            self._headers["Authorization"] = f"Bearer {api_token}"

    def present_txt(self, fqdn: str, value: str) -> Any:
        with httpx.Client(timeout=20.0) as client:
            r = client.post(
                self._url,
                headers=self._headers,
                json={"action": "present", "fqdn": fqdn, "value": value},
            )
            r.raise_for_status()
            return True

    def cleanup_txt(self, fqdn: str, value: str, handle: Any) -> None:
        with httpx.Client(timeout=20.0) as client:
            client.post(
                self._url,
                headers=self._headers,
                json={"action": "cleanup", "fqdn": fqdn, "value": value},
            )


def build_dns_provider(domain_cfg: Dict[str, Any]) -> BaseDnsProvider:
    prov = str(domain_cfg.get("provider") or "manual").lower()
    if prov == "cloudflare":
        return CloudflareDnsProvider(str(domain_cfg.get("api_token") or ""))
    if prov == "porkbun":
        return PorkbunDnsProvider(str(domain_cfg.get("api_key") or ""), str(domain_cfg.get("api_secret") or ""))
    if prov == "namecheap":
        return NamecheapDnsProvider(str(domain_cfg.get("api_user") or ""), str(domain_cfg.get("api_key") or ""))
    if prov == "duckdns":
        return DuckDnsProvider(str(domain_cfg.get("api_token") or ""))
    if prov == "digitalocean":
        return DigitalOceanDnsProvider(str(domain_cfg.get("api_token") or ""))
    if prov == "webhook":
        return WebhookDnsProvider(str(domain_cfg.get("webhook_url") or ""), str(domain_cfg.get("api_token") or ""))
    raise ValueError(f"Provider '{prov}' does not support automated DNS-01 updates")


# ----------------------------------------------------------------------
# Pure-Python RFC 8555 ACME v2 Client (DNS-01, ECDSA P-256)
# ----------------------------------------------------------------------
class AcmeDns01Client:
    """Minimal, self-contained RFC 8555 ACME v2 client for Let's Encrypt DNS-01."""

    def __init__(self, config_dir: str, staging: bool = False) -> None:
        self.config_dir = config_dir
        self.staging = bool(staging)
        self.directory_url = LETSENCRYPT_STAGING_DIR if self.staging else LETSENCRYPT_PROD_DIR
        self._acct_key_path = os.path.join(
            config_dir, "acme_account_staging.key" if self.staging else "acme_account.key"
        )
        self._acct_key = self._load_or_create_account_key()
        self._jwk = self._build_jwk(self._acct_key)
        self._thumbprint = b64u(
            hashlib.sha256(json.dumps(self._jwk, separators=(",", ":"), sort_keys=True).encode("ascii")).digest()
        )
        self._directory: Dict[str, Any] = {}
        self._nonce: str = ""
        self._account_url: str = ""
        self._http = httpx.Client(timeout=20.0, headers={"User-Agent": "TetraManager-ACME/1.0"})

    def close(self) -> None:
        try:
            self._http.close()
        except Exception:
            pass

    def _load_or_create_account_key(self) -> ec.EllipticCurvePrivateKey:
        if os.path.isfile(self._acct_key_path):
            with open(self._acct_key_path, "rb") as f:
                key = serialization.load_pem_private_key(f.read(), password=None)
            if isinstance(key, ec.EllipticCurvePrivateKey):
                return key
        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        _write_atomic(self._acct_key_path, pem, mode=0o600)
        return key

    @staticmethod
    def _build_jwk(key: ec.EllipticCurvePrivateKey) -> Dict[str, str]:
        nums = key.public_key().public_numbers()
        return {
            "crv": "P-256",
            "kty": "EC",
            "x": b64u(nums.x.to_bytes(32, "big")),
            "y": b64u(nums.y.to_bytes(32, "big")),
        }

    def _ensure_directory(self) -> Dict[str, Any]:
        if not self._directory:
            r = self._http.get(self.directory_url)
            r.raise_for_status()
            self._directory = r.json()
        return self._directory

    def _get_nonce(self) -> str:
        if self._nonce:
            n = self._nonce
            self._nonce = ""
            return n
        d = self._ensure_directory()
        r = self._http.head(d["newNonce"])
        r.raise_for_status()
        n = r.headers.get("Replay-Nonce", "")
        if not n:
            raise RuntimeError("ACME server did not return Replay-Nonce")
        return n

    def _signed_post(self, url: str, payload: Optional[Dict[str, Any]], use_jwk: bool = False) -> httpx.Response:
        for attempt in range(2):
            nonce = self._get_nonce()
            protected: Dict[str, Any] = {"alg": "ES256", "nonce": nonce, "url": url}
            if use_jwk:
                protected["jwk"] = self._jwk
            else:
                protected["kid"] = self._account_url
            prot_b64 = b64u(json.dumps(protected, separators=(",", ":")).encode("utf-8"))
            pay_b64 = "" if payload is None else b64u(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
            signing_input = f"{prot_b64}.{pay_b64}".encode("ascii")
            der_sig = self._acct_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
            r_int, s_int = asym_utils.decode_dss_signature(der_sig)
            raw_sig = r_int.to_bytes(32, "big") + s_int.to_bytes(32, "big")
            body = {"protected": prot_b64, "payload": pay_b64, "signature": b64u(raw_sig)}

            resp = self._http.post(
                url,
                headers={"Content-Type": "application/jose+json"},
                content=json.dumps(body),
            )
            if "Replay-Nonce" in resp.headers:
                self._nonce = resp.headers["Replay-Nonce"]
            if resp.status_code == 400 and attempt == 0 and "badNonce" in resp.text:
                continue
            return resp
        raise RuntimeError("ACME signed POST exhausted retries")

    def register_account(self, email: str = "") -> str:
        d = self._ensure_directory()
        payload: Dict[str, Any] = {"termsOfServiceAgreed": True}
        if email and "@" in email:
            payload["contact"] = [f"mailto:{email.strip()}"]
        resp = self._signed_post(d["newAccount"], payload, use_jwk=True)
        if resp.status_code not in (200, 201):
            raise RuntimeError(f"ACME account registration failed ({resp.status_code}): {resp.text[:250]}")
        self._account_url = resp.headers.get("Location", "")
        if not self._account_url:
            raise RuntimeError("ACME server did not return account Location header")
        return self._account_url

    def dns01_txt_value(self, token: str) -> str:
        key_auth = f"{token}.{self._thumbprint}"
        return b64u(hashlib.sha256(key_auth.encode("ascii")).digest())

    def create_order(self, domains: List[str], email: str = "") -> Dict[str, Any]:
        self.register_account(email=email)
        d = self._ensure_directory()
        identifiers = [{"type": "dns", "value": dom} for dom in domains]
        resp = self._signed_post(d["newOrder"], {"identifiers": identifiers})
        if resp.status_code not in (200, 201):
            raise RuntimeError(f"ACME newOrder failed ({resp.status_code}): {resp.text[:300]}")
        order_url = resp.headers.get("Location", "")
        order = resp.json()
        challenges: List[Dict[str, Any]] = []

        for authz_url in order.get("authorizations") or []:
            ar = self._signed_post(authz_url, None)
            if ar.status_code != 200:
                raise RuntimeError(f"ACME authz fetch failed ({ar.status_code}): {ar.text[:200]}")
            az = ar.json()
            ident = (az.get("identifier") or {}).get("value", "")
            status = az.get("status", "")
            dns_ch = next((c for c in (az.get("challenges") or []) if c.get("type") == "dns-01"), None)
            if dns_ch is None:
                raise RuntimeError(f"No dns-01 challenge offered for {ident}")
            token = str(dns_ch.get("token") or "")
            txt_val = self.dns01_txt_value(token)
            clean_ident = ident.lstrip("*.")
            fqdn = f"_acme-challenge.{clean_ident}"
            rel_host, apex = split_domain_host_and_apex(fqdn)
            challenges.append(
                {
                    "domain": ident,
                    "authz_url": authz_url,
                    "challenge_url": dns_ch.get("url", ""),
                    "token": token,
                    "fqdn": fqdn,
                    "relative_host": rel_host,
                    "apex": apex,
                    "txt_value": txt_val,
                    "already_valid": status == "valid" or dns_ch.get("status") == "valid",
                }
            )

        return {
            "order_url": order_url,
            "finalize_url": order.get("finalize", ""),
            "domains": domains,
            "staging": self.staging,
            "email": email,
            "created_at": time.time(),
            "challenges": challenges,
        }

    def finalize_order(self, order_state: Dict[str, Any], timeout_sec: float = 120.0) -> Tuple[bytes, bytes]:
        """Trigger challenge validation, poll until valid, generate CSR, and download fullchain PEM."""
        self.register_account(email=str(order_state.get("email") or ""))

        for ch in order_state.get("challenges") or []:
            if ch.get("already_valid"):
                continue
            r = self._signed_post(ch["challenge_url"], {})
            if r.status_code not in (200, 201, 202):
                raise RuntimeError(f"ACME challenge trigger failed ({r.status_code}): {r.text[:250]}")

        # Poll authorizations until all valid
        deadline = time.monotonic() + timeout_sec
        for ch in order_state.get("challenges") or []:
            while time.monotonic() < deadline:
                ar = self._signed_post(ch["authz_url"], None)
                az = ar.json()
                st = az.get("status")
                if st == "valid":
                    break
                if st == "invalid":
                    errs = [
                        c.get("error", {}).get("detail")
                        for c in (az.get("challenges") or [])
                        if c.get("type") == "dns-01" and c.get("error")
                    ]
                    raise RuntimeError(
                        f"Let's Encrypt DNS-01 validation failed for {ch['domain']}: "
                        f"{'; '.join(filter(None, errs)) or 'TXT record not found or mismatch'}"
                    )
                time.sleep(2.5)
            else:
                raise RuntimeError(f"Timed out waiting for DNS-01 validation on {ch['domain']}")

        # Generate fresh ECDSA P-256 leaf key & CSR
        domains = list(order_state["domains"])
        leaf_key = ec.generate_private_key(ec.SECP256R1())
        csr = (
            x509.CertificateSigningRequestBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, domains[0])]))
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName(d) for d in domains]),
                critical=False,
            )
            .sign(leaf_key, hashes.SHA256())
        )
        csr_der = csr.public_bytes(serialization.Encoding.DER)

        fin_resp = self._signed_post(order_state["finalize_url"], {"csr": b64u(csr_der)})
        if fin_resp.status_code not in (200, 201):
            raise RuntimeError(f"ACME finalize failed ({fin_resp.status_code}): {fin_resp.text[:300]}")

        cert_url = fin_resp.json().get("certificate", "")
        order_url = order_state["order_url"]
        while not cert_url and time.monotonic() < deadline:
            time.sleep(2.0)
            or_resp = self._signed_post(order_url, None)
            oj = or_resp.json()
            if oj.get("status") == "invalid":
                raise RuntimeError(f"ACME order failed during finalization: {oj}")
            cert_url = oj.get("certificate", "")

        if not cert_url:
            raise RuntimeError("Timed out waiting for certificate URL from Let's Encrypt")

        cert_resp = self._signed_post(cert_url, None)
        if cert_resp.status_code != 200:
            raise RuntimeError(f"Failed downloading issued certificate ({cert_resp.status_code})")

        cert_pem = cert_resp.content
        key_pem = leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        validate_cert_key_pair(cert_pem, key_pem)
        return cert_pem, key_pem


# ----------------------------------------------------------------------
# SNI Hot-Reload TLS Router + Background Auto-Renewal Manager
# ----------------------------------------------------------------------
class TlsCertificateRouter:
    """Manages local CA + custom/Let's Encrypt certificates with zero-downtime SNI switching."""

    def __init__(
        self,
        base_dir: str,
        get_domain_config: Callable[[bool], Dict[str, Any]],
        local_cert_path: str = "",
        local_key_path: str = "",
    ) -> None:
        self.base_dir = base_dir
        self.config_dir = os.path.join(base_dir, "config")
        os.makedirs(self.config_dir, exist_ok=True)
        self._get_domain_config = get_domain_config

        self.custom_cert_path = os.path.join(self.config_dir, "custom_tls.crt")
        self.custom_key_path = os.path.join(self.config_dir, "custom_tls.key")
        self.pending_order_path = os.path.join(self.config_dir, "acme_pending.json")

        self._lock = threading.RLock()
        self._local_cert_path = local_cert_path or os.path.join(self.config_dir, "tetraled_server.crt")
        self._local_key_path = local_key_path or os.path.join(self.config_dir, "tetraled_server.key")

        self._local_ctx: Optional[ssl.SSLContext] = None
        self._custom_ctx: Optional[ssl.SSLContext] = None
        self._custom_meta: Optional[Dict[str, Any]] = None
        self._last_acme_error: str = ""
        self._last_renew_at: float = 0.0
        self._issuing: bool = False

        self._stop = threading.Event()
        self._renew_thread: Optional[threading.Thread] = None

        self.reload_contexts()

    def reload_contexts(self) -> Optional[Dict[str, Any]]:
        """Reload both local CA and custom/Let's Encrypt SSLContexts atomically."""
        with self._lock:
            if os.path.isfile(self._local_cert_path) and os.path.isfile(self._local_key_path):
                try:
                    lctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                    lctx.load_cert_chain(self._local_cert_path, self._local_key_path)
                    self._local_ctx = lctx
                except Exception as exc:
                    logger.warning("Could not load local TLS context: %s", exc)

            self._custom_ctx = None
            self._custom_meta = None
            if os.path.isfile(self.custom_cert_path) and os.path.isfile(self.custom_key_path):
                try:
                    meta = inspect_pem_certificate(self.custom_cert_path)
                    if meta is not None and not meta.get("is_expired"):
                        cctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                        cctx.load_cert_chain(self.custom_cert_path, self.custom_key_path)
                        self._custom_ctx = cctx
                        self._custom_meta = meta
                        logger.info(
                            "Loaded custom/Let's Encrypt TLS cert for %s (expires in %.1f days, issuer=%s)",
                            meta.get("sans"),
                            meta.get("days_remaining", 0.0),
                            meta.get("issuer"),
                        )
                    elif meta is not None:
                        self._custom_meta = meta
                        logger.warning("Custom TLS cert is expired; serving local CA fallback until renewed")
                except Exception as exc:
                    logger.warning("Could not load custom TLS cert: %s", exc)
            return dict(self._custom_meta) if self._custom_meta else None

    def attach_sni_callback(self, base_ssl_ctx: ssl.SSLContext) -> None:
        """Attach hot-swappable SNI routing callback onto Uvicorn's server SSLContext."""

        def _sni_cb(ssl_sock: ssl.SSLSocket, server_name: Optional[str], _initial_ctx: ssl.SSLContext) -> None:
            with self._lock:
                cctx = self._custom_ctx
                cmeta = self._custom_meta
                lctx = self._local_ctx
            dcfg = self._get_domain_config(False)
            enabled = bool(dcfg.get("enabled", False))
            if enabled and cctx is not None and cmeta is not None:
                sans = cmeta.get("sans") or []
                if server_name and hostname_matches_sans(server_name, sans):
                    ssl_sock.context = cctx
                    return
                # Also serve custom cert if configured domain matches SNI
                cfg_dom = normalize_domain(str(dcfg.get("domain") or ""))
                if server_name and cfg_dom and server_name.lower().rstrip(".") == cfg_dom:
                    ssl_sock.context = cctx
                    return
            if lctx is not None:
                ssl_sock.context = lctx

        base_ssl_ctx.sni_callback = _sni_cb

    def install_custom_certificate(self, cert_pem: bytes, key_pem: bytes) -> Dict[str, Any]:
        """Validate, atomically save (0600), and hot-reload a custom / Let's Encrypt certificate."""
        meta = validate_cert_key_pair(cert_pem, key_pem)
        _write_atomic(self.custom_key_path, key_pem, mode=0o600)
        _write_atomic(self.custom_cert_path, cert_pem, mode=0o644)
        self._clear_pending_order()
        self._last_acme_error = ""
        self._last_renew_at = time.time()
        self.reload_contexts()
        return meta

    def remove_custom_certificate(self) -> None:
        for p in (self.custom_cert_path, self.custom_key_path, self.pending_order_path):
            try:
                if os.path.isfile(p):
                    os.remove(p)
            except OSError:
                pass
        self._last_acme_error = ""
        self.reload_contexts()

    def _save_pending_order(self, order: Dict[str, Any]) -> None:
        _write_atomic(self.pending_order_path, json.dumps(order, indent=2).encode("utf-8"), mode=0o600)

    def get_pending_order(self) -> Optional[Dict[str, Any]]:
        if not os.path.isfile(self.pending_order_path):
            return None
        try:
            with open(self.pending_order_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            # Expire stale pending manual orders after 2 hours
            if time.time() - float(data.get("created_at", 0.0)) > 7200:
                self._clear_pending_order()
                return None
            return data
        except Exception:
            return None

    def _clear_pending_order(self) -> None:
        try:
            if os.path.isfile(self.pending_order_path):
                os.remove(self.pending_order_path)
        except OSError:
            pass

    def _desired_domains(self, dcfg: Dict[str, Any]) -> List[str]:
        dom = normalize_domain(str(dcfg.get("domain") or ""))
        if not dom:
            raise ValueError("Please enter a valid domain name (e.g. lights.example.com)")
        if dcfg.get("wildcard"):
            return [dom, f"*.{dom}"]
        return [dom]

    def start_manual_issue(self) -> Dict[str, Any]:
        """Step 1 of Guided Manual DNS-01: create Let's Encrypt order and return TXT records to add."""
        dcfg = self._get_domain_config(True)
        domains = self._desired_domains(dcfg)
        client = AcmeDns01Client(self.config_dir, staging=bool(dcfg.get("staging", False)))
        try:
            order = client.create_order(domains, email=str(dcfg.get("email") or ""))
            self._save_pending_order(order)
            self._last_acme_error = ""
            return order
        except Exception as exc:
            self._last_acme_error = str(exc)
            raise
        finally:
            client.close()

    def complete_manual_issue(self) -> Dict[str, Any]:
        """Step 2 of Guided Manual DNS-01: validate TXT records, download cert, and hot-reload TLS."""
        order = self.get_pending_order()
        if not order:
            raise RuntimeError("No pending manual certificate request found — start Step 1 first")
        with self._lock:
            if self._issuing:
                raise RuntimeError("A certificate request is already in progress")
            self._issuing = True
        client: Optional[AcmeDns01Client] = None
        try:
            client = AcmeDns01Client(self.config_dir, staging=bool(order.get("staging", False)))
            cert_pem, key_pem = client.finalize_order(order)
            return self.install_custom_certificate(cert_pem, key_pem)
        except Exception as exc:
            self._last_acme_error = str(exc)
            raise
        finally:
            try:
                if client is not None:
                    client.close()
            finally:
                with self._lock:
                    self._issuing = False

    def issue_automated(self) -> Dict[str, Any]:
        """End-to-end automated DNS-01 issuance using the configured DNS provider API."""
        dcfg = self._get_domain_config(True)
        domains = self._desired_domains(dcfg)
        provider = build_dns_provider(dcfg)

        with self._lock:
            if self._issuing:
                raise RuntimeError("A certificate request is already in progress")
            self._issuing = True

        client: Optional[AcmeDns01Client] = None
        created_handles: List[Tuple[str, str, Any]] = []
        try:
            client = AcmeDns01Client(self.config_dir, staging=bool(dcfg.get("staging", False)))
            order = client.create_order(domains, email=str(dcfg.get("email") or ""))
            for ch in order.get("challenges") or []:
                if ch.get("already_valid"):
                    continue
                h = provider.present_txt(ch["fqdn"], ch["txt_value"])
                created_handles.append((ch["fqdn"], ch["txt_value"], h))

            # Wait up to 90s for TXT records to appear on public DoH resolvers
            if created_handles:
                deadline = time.monotonic() + 90.0
                while time.monotonic() < deadline:
                    all_visible = True
                    for fqdn, val, _ in created_handles:
                        if val not in _doh_query(fqdn, "TXT"):
                            all_visible = False
                            break
                    if all_visible:
                        time.sleep(3.0)
                        break
                    time.sleep(4.0)

            cert_pem, key_pem = client.finalize_order(order)
            return self.install_custom_certificate(cert_pem, key_pem)
        except Exception as exc:
            self._last_acme_error = str(exc)
            raise
        finally:
            try:
                for fqdn, val, h in created_handles:
                    try:
                        provider.cleanup_txt(fqdn, val, h)
                    except Exception as clean_exc:
                        logger.warning("DNS-01 TXT cleanup warning for %s: %s", fqdn, clean_exc)
                if client is not None:
                    client.close()
            finally:
                with self._lock:
                    self._issuing = False

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            meta = dict(self._custom_meta) if self._custom_meta else None
            active_sni = bool(self._custom_ctx is not None)
            err = self._last_acme_error
            issuing = self._issuing
        pending = self.get_pending_order()
        return {
            "has_custom_cert": meta is not None,
            "active_sni": active_sni,
            "cert": meta,
            "pending_manual": pending,
            "issuing": issuing,
            "last_error": err,
            "lan_ip": detect_lan_ip(),
        }

    # ------------------------------------------------------------------
    # Background Auto-Renewal Daemon (checks every 6h; renews < 30 days)
    # ------------------------------------------------------------------
    def start_auto_renew(self) -> None:
        if self._renew_thread and self._renew_thread.is_alive():
            return
        self._stop.clear()
        self._renew_thread = threading.Thread(target=self._renew_loop, name="AcmeAutoRenew", daemon=True)
        self._renew_thread.start()

    def stop_auto_renew(self) -> None:
        self._stop.set()
        if self._renew_thread:
            self._renew_thread.join(timeout=2.0)
            self._renew_thread = None

    def _renew_loop(self) -> None:
        # Initial brief delay after boot so network is settled
        if self._stop.wait(timeout=45.0):
            return
        while not self._stop.is_set():
            try:
                dcfg = self._get_domain_config(False)
                prov = str(dcfg.get("provider") or "manual").lower()
                if (
                    dcfg.get("enabled")
                    and dcfg.get("auto_renew", True)
                    and dcfg.get("domain")
                    and prov not in ("manual", "upload")
                ):
                    meta = inspect_pem_certificate(self.custom_cert_path)
                    needs_renew = meta is None or float(meta.get("days_remaining", 0.0)) < 30.0
                    if needs_renew:
                        logger.info(
                            "Auto-renewing Let's Encrypt certificate for %s via %s DNS-01...",
                            dcfg.get("domain"),
                            prov,
                        )
                        self.issue_automated()
                        logger.info("Auto-renewed TLS certificate for %s successfully!", dcfg.get("domain"))
            except Exception as exc:
                logger.warning("ACME auto-renewal check failed: %s", exc)
            # Re-check every 6 hours
            self._stop.wait(timeout=6 * 3600)
