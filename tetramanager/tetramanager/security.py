"""TetraLED Security Manager, Hardware-Matched Crypto, Web UI Auth & USB Provisioning.

Implements byte-for-byte compatible cryptography with ESP32 TetraNode v1.5.0
(tetranode/esp32/security.h):
  - PBKDF2-HMAC-SHA256 (20,000 iterations) Fleet Password -> 256-bit Fleet Key
  - Per-node HKDF-style key isolation: node_key = HMAC-SHA256(fleet_key, "TetraNode-v1|" + mac)
  - Domain-separated subkeys for HTTP, HTTP AES-GCM, OTA AES-CTR, DDP, Clock Sync, Discovery
  - TetraSecure DDP (TSDP) framing: HMAC-SHA256-128 or AES-256-GCM + 64-pkt replay protection
  - Clock Sync v2 HMAC-SHA256 packet authentication
  - Per-node signed Discovery beacons (node_hello / unicast pi_hello)
  - Challenge-Response HMAC-SHA256 + AES-256-GCM HTTP control plane & AES-256-CTR encrypted OTA
  - Optional TetraManager Web UI password auth (HttpOnly signed cookies + Bearer API token)
  - Server-side Raspberry Pi USB serial provisioning for ESP32 TetraNodes
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import socket
import struct
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

logger = logging.getLogger(__name__)

TETRA_PBKDF2_ITERS = 20000
TETRA_FLEET_SALT = b"TetraLED-Fleet-v1"

# TetraSecure DDP (TSDP) wire format constants (matches tetranode/esp32/security.h)
TSDP_MAGIC = b"\xD4\x53"
TSDP_VER_AUTH = 0x10
TSDP_VER_ENCRYPTED = 0x11
TSDP_HDR_STRUCT = struct.Struct("!2sBBIQ")  # 16 bytes
TSDP_TAG_LEN = 16

VALID_SEC_MODES = ("open", "auth", "encrypted")


def normalize_mac(mac_hex: str) -> str:
    return (mac_hex or "").strip().lower().replace(":", "").replace("-", "")


def derive_fleet_key(password: str) -> bytes:
    if not password:
        raise ValueError("Fleet password cannot be empty")
    return hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        TETRA_FLEET_SALT,
        TETRA_PBKDF2_ITERS,
        dklen=32,
    )


def derive_node_key(fleet_key: bytes, mac_hex: str) -> bytes:
    mac = normalize_mac(mac_hex)
    if not mac:
        raise ValueError("Node MAC/ID is required")
    return hmac.new(
        fleet_key,
        f"TetraNode-v1|{mac}".encode("ascii"),
        hashlib.sha256,
    ).digest()


def _subkey(node_key: bytes, label: bytes) -> bytes:
    return hmac.new(node_key, label, hashlib.sha256).digest()


@dataclass(frozen=True)
class NodeKeyBundle:
    mac: str
    node_key: bytes
    k_http: bytes
    k_http_enc: bytes
    k_ota_enc: bytes
    k_ddp: bytes
    k_sync: bytes
    k_disc: bytes
    key_fp: str
    ddp_aesgcm: AESGCM

    @classmethod
    def from_node_key(cls, mac_hex: str, node_key: bytes) -> "NodeKeyBundle":
        mac = normalize_mac(mac_hex)
        if len(node_key) != 32:
            raise ValueError("node_key must be 32 bytes")
        k_http = _subkey(node_key, b"tetra-http-v1")
        k_http_enc = _subkey(node_key, b"tetra-http-enc-v1")
        k_ota_enc = _subkey(node_key, b"tetra-ota-enc-v1")
        k_ddp = _subkey(node_key, b"tetra-ddp-v1")
        k_sync = _subkey(node_key, b"tetra-sync-v1")
        k_disc = _subkey(node_key, b"tetra-disc-v1")
        key_fp = hashlib.sha256(node_key + b"tetra-fp-v1").digest()[:4].hex()
        return cls(
            mac=mac,
            node_key=node_key,
            k_http=k_http,
            k_http_enc=k_http_enc,
            k_ota_enc=k_ota_enc,
            k_ddp=k_ddp,
            k_sync=k_sync,
            k_disc=k_disc,
            key_fp=key_fp,
            ddp_aesgcm=AESGCM(k_ddp),
        )


# ----------------------------------------------------------------------
# Wire Protocol Helpers (Exact Parity with ESP32 security.h / web_api.h)
# ----------------------------------------------------------------------
def wrap_secure_ddp(
    bundle: NodeKeyBundle,
    ddp_payload: bytes,
    epoch_id: int,
    counter: int,
    encrypted: bool = True,
) -> bytes:
    ver_flags = TSDP_VER_ENCRYPTED if encrypted else TSDP_VER_AUTH
    hdr = TSDP_HDR_STRUCT.pack(
        TSDP_MAGIC, ver_flags, 0, epoch_id & 0xFFFFFFFF, counter & 0xFFFFFFFFFFFFFFFF
    )
    if encrypted:
        # 12-byte IV = epoch_lo(4) || counter(8) == hdr[4:16]; AAD = hdr(16)
        ct_and_tag = bundle.ddp_aesgcm.encrypt(hdr[4:16], ddp_payload, hdr)
        return hdr + ct_and_tag
    tag = hmac.new(bundle.k_ddp, hdr + ddp_payload, hashlib.sha256).digest()[:TSDP_TAG_LEN]
    return hdr + ddp_payload + tag


def unwrap_secure_ddp(
    bundle: NodeKeyBundle, packet: bytes
) -> Tuple[bytes, int, int, bool]:
    """Verify & unwrap a TSDP packet (primarily for unit tests & verification)."""
    if len(packet) < TSDP_HDR_STRUCT.size + TSDP_TAG_LEN + 10:
        raise ValueError("TSDP packet too short")
    magic, ver_flags, _rsv, epoch_lo, counter = TSDP_HDR_STRUCT.unpack_from(packet, 0)
    if magic != TSDP_MAGIC:
        raise ValueError("Invalid TSDP magic")
    hdr = packet[: TSDP_HDR_STRUCT.size]
    if ver_flags == TSDP_VER_ENCRYPTED:
        inner = bundle.ddp_aesgcm.decrypt(hdr[4:16], packet[TSDP_HDR_STRUCT.size :], hdr)
        return inner, epoch_lo, counter, True
    if ver_flags == TSDP_VER_AUTH:
        body = packet[TSDP_HDR_STRUCT.size : -TSDP_TAG_LEN]
        tag = packet[-TSDP_TAG_LEN:]
        expected = hmac.new(bundle.k_ddp, hdr + body, hashlib.sha256).digest()[:TSDP_TAG_LEN]
        if not hmac.compare_digest(expected, tag):
            raise ValueError("TSDP HMAC verification failed")
        return body, epoch_lo, counter, False
    raise ValueError(f"Unsupported TSDP version/flags: 0x{ver_flags:02x}")


def compute_sync_tag(bundle: NodeKeyBundle, base_packet: bytes) -> bytes:
    return hmac.new(bundle.k_sync, base_packet, hashlib.sha256).digest()[:16]


def verify_sync_tag(bundle: NodeKeyBundle, base_packet: bytes, tag: bytes) -> bool:
    if len(tag) != 16:
        return False
    expected = compute_sync_tag(bundle, base_packet)
    return hmac.compare_digest(expected, tag)


def sign_pi_hello(
    bundle: NodeKeyBundle,
    mac_hex: str,
    sync_port: int,
    epoch_id_str: str,
    ts: int,
) -> str:
    msg = f"pi_hello|{normalize_mac(mac_hex)}|{sync_port}|{epoch_id_str}|{ts}".encode("ascii")
    return hmac.new(bundle.k_disc, msg, hashlib.sha256).digest()[:16].hex()


def verify_node_hello(
    bundle: NodeKeyBundle,
    mac_hex: str,
    ip_str: str,
    uptime_ms: int,
    sec_mode: str,
    key_fp: str,
    auth_hex: str,
) -> bool:
    if not auth_hex or len(auth_hex) != 32:
        return False
    msg = (
        f"node_hello|{normalize_mac(mac_hex)}|{ip_str}|{uptime_ms}|{sec_mode}|{key_fp}"
    ).encode("ascii")
    expected = hmac.new(bundle.k_disc, msg, hashlib.sha256).digest()[:16].hex()
    return hmac.compare_digest(expected, auth_hex.lower())


def encrypt_http_json_envelope(
    bundle: NodeKeyBundle,
    method: str,
    path: str,
    nonce_hex: str,
    plain_json_str: str,
) -> str:
    iv = secrets.token_bytes(12)
    aad = f"{method}\n{path}\n{nonce_hex}".encode("ascii")
    ct_and_tag = AESGCM(bundle.k_http_enc).encrypt(iv, plain_json_str.encode("utf-8"), aad)
    ct, tag = ct_and_tag[:-16], ct_and_tag[-16:]
    return json.dumps(
        {
            "enc": 1,
            "iv": iv.hex(),
            "ct": base64.b64encode(ct).decode("ascii"),
            "tag": tag.hex(),
        },
        separators=(",", ":"),
    )


def decrypt_http_json_envelope(
    bundle: NodeKeyBundle,
    method: str,
    path: str,
    nonce_hex: str,
    envelope_json: str,
) -> str:
    obj = json.loads(envelope_json)
    if obj.get("enc") != 1:
        raise ValueError("Not an encrypted envelope")
    iv = bytes.fromhex(str(obj["iv"]))
    ct = base64.b64decode(str(obj["ct"]))
    tag = bytes.fromhex(str(obj["tag"]))
    aad = f"{method}\n{path}\n{nonce_hex}".encode("ascii")
    pt = AESGCM(bundle.k_http_enc).decrypt(iv, ct + tag, aad)
    return pt.decode("utf-8")


def decrypt_http_response_envelope(
    bundle: NodeKeyBundle,
    method: str,
    path: str,
    nonce_hex: str,
    obj: Dict[str, Any],
) -> Dict[str, Any]:
    if obj.get("enc") != 1:
        return obj
    iv = bytes.fromhex(str(obj["iv"]))
    ct = base64.b64decode(str(obj["ct"]))
    tag = bytes.fromhex(str(obj["tag"]))
    aad = f"RESP\n{method}\n{path}\n{nonce_hex}".encode("ascii")
    pt = AESGCM(bundle.k_http_enc).decrypt(iv, ct + tag, aad)
    return json.loads(pt.decode("utf-8"))


def encrypt_discovery_envelope(
    bundle: NodeKeyBundle,
    kind: str,
    mac_hex: str,
    plain_obj: Dict[str, Any],
) -> Dict[str, Any]:
    mac = normalize_mac(mac_hex)
    iv = secrets.token_bytes(12)
    aad = f"{kind}|{mac}".encode("ascii")
    pt = json.dumps(plain_obj, separators=(",", ":")).encode("utf-8")
    ct_tag = AESGCM(bundle.k_disc).encrypt(iv, pt, aad)
    ct, tag = ct_tag[:-16], ct_tag[-16:]
    env_type = "enc_pi_hello" if kind == "pi_hello" else "enc_hello"
    out: Dict[str, Any] = {
        "type": env_type,
        "iv": iv.hex(),
        "ct": base64.b64encode(ct).decode("ascii"),
        "tag": tag.hex(),
    }
    if kind == "pi_hello":
        out["target_id"] = mac
    else:
        out["id"] = mac
        out["key_fp"] = bundle.key_fp
    return out


def decrypt_discovery_envelope(
    bundle: NodeKeyBundle,
    kind: str,
    mac_hex: str,
    envelope: Dict[str, Any],
) -> Dict[str, Any]:
    mac = normalize_mac(mac_hex)
    iv = bytes.fromhex(str(envelope["iv"]))
    ct = base64.b64decode(str(envelope["ct"]))
    tag = bytes.fromhex(str(envelope["tag"]))
    aad = f"{kind}|{mac}".encode("ascii")
    pt = AESGCM(bundle.k_disc).decrypt(iv, ct + tag, aad)
    return json.loads(pt.decode("utf-8"))


# ----------------------------------------------------------------------
# Local ECDSA P-256 Root CA & TLS/SSL Certificate Auto-Provisioner
# ----------------------------------------------------------------------
def _collect_local_sans() -> Tuple[List[str], List[ipaddress.IPv4Address | ipaddress.IPv6Address]]:
    hostnames = {"localhost", "homepi.local", "tetramanager.local"}
    ips: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = {
        ipaddress.ip_address("127.0.0.1"),
        ipaddress.ip_address("::1"),
    }
    try:
        hn = socket.gethostname().strip()
        if hn:
            hostnames.add(hn)
            hostnames.add(f"{hn}.local")
    except OSError:
        pass

    # Primary outbound LAN IPv4 address (no packets actually sent)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 80))
            ip = s.getsockname()[0]
            if ip:
                ips.add(ipaddress.ip_address(ip))
    except OSError:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            addr = info[4][0].split("%")[0]
            try:
                ips.add(ipaddress.ip_address(addr))
            except ValueError:
                pass
    except OSError:
        pass

    return sorted(hostnames), sorted(ips, key=str)


def ensure_tls_certificates(base_dir: str) -> Dict[str, str]:
    """Ensure a local TetraLED ECDSA P-256 Root CA and TLS server certificate exist.

    Automatically regenerates the leaf server certificate if the Pi's LAN IP changes,
    while keeping the Root CA stable so trusted clients never need to re-import it.
    """
    cfg_dir = os.path.join(base_dir, "config")
    os.makedirs(cfg_dir, exist_ok=True)
    ca_cert_path = os.path.join(cfg_dir, "tetraled_ca.crt")
    ca_key_path = os.path.join(cfg_dir, "tetraled_ca.key")
    cert_path = os.path.join(cfg_dir, "tls_cert.pem")
    key_path = os.path.join(cfg_dir, "tls_key.pem")

    now = datetime.datetime.now(datetime.timezone.utc)

    # 1. Load or generate local Root CA (strictly locked with RFC 5280 NameConstraints
    # so it can ONLY ever validate local/LAN hosts and NEVER any public internet domain!)
    need_ca = True
    ca_cert = None
    ca_key = None
    if os.path.isfile(ca_cert_path) and os.path.isfile(ca_key_path):
        try:
            with open(ca_cert_path, "rb") as f:
                ca_cert = x509.load_pem_x509_certificate(f.read())
            with open(ca_key_path, "rb") as f:
                ca_key = serialization.load_pem_private_key(f.read(), password=None)
            # Upgrade legacy unconstrained CA automatically so NameConstraints is always enforced
            ca_cert.extensions.get_extension_for_class(x509.NameConstraints)
            need_ca = False
        except Exception:
            need_ca = True

    dns_names, ip_addrs = _collect_local_sans()

    if need_ca:
        ca_key = ec.generate_private_key(ec.SECP256R1())
        ca_subject = x509.Name(
            [
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "TetraLED"),
                x509.NameAttribute(NameOID.COMMON_NAME, "TetraLED Local Root CA"),
            ]
        )
        # RFC 5280 NameConstraints: DNS names have no leading dot ("local" matches *.local);
        # IP constraints cover private LAN & loopback subnets only.
        permitted_subtrees: List[x509.GeneralName] = [
            x509.DNSName("local"),
            x509.DNSName("localhost"),
            x509.IPAddress(ipaddress.ip_network("192.168.0.0/16")),
            x509.IPAddress(ipaddress.ip_network("10.0.0.0/8")),
            x509.IPAddress(ipaddress.ip_network("172.16.0.0/12")),
            x509.IPAddress(ipaddress.ip_network("127.0.0.0/8")),
            x509.IPAddress(ipaddress.ip_network("::1/128")),
        ]
        # Also allow bare local hostname (e.g. "homepi") if present
        for dn in dns_names:
            if "." not in dn and dn != "localhost":
                permitted_subtrees.append(x509.DNSName(dn))

        ca_cert = (
            x509.CertificateBuilder()
            .subject_name(ca_subject)
            .issuer_name(ca_subject)
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.NameConstraints(permitted_subtrees=permitted_subtrees, excluded_subtrees=None),
                critical=True,
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    key_encipherment=False,
                    content_commitment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256())
        )
        with open(ca_key_path, "wb") as f:
            f.write(
                ca_key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
        try:
            os.chmod(ca_key_path, 0o600)
        except OSError:
            pass
        with open(ca_cert_path, "wb") as f:
            f.write(ca_cert.public_bytes(serialization.Encoding.PEM))
        logger.info("Generated Name-Constrained TetraLED ECDSA P-256 Local Root CA at %s", ca_cert_path)

    assert ca_cert is not None and ca_key is not None

    # 2. Check whether existing leaf cert is issued by current CA, covers all SANs, and is not near expiry
    need_leaf = need_ca
    leaf_cert = None
    if not need_leaf and os.path.isfile(cert_path) and os.path.isfile(key_path):
        try:
            with open(cert_path, "rb") as f:
                leaf_cert = x509.load_pem_x509_certificate(f.read())
            san_ext = leaf_cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            cur_dns = set(san_ext.get_values_for_type(x509.DNSName))
            cur_ips = set(san_ext.get_values_for_type(x509.IPAddress))
            expires = leaf_cert.not_valid_after_utc
            lifetime_days = (expires - leaf_cert.not_valid_before_utc).days
            ku = leaf_cert.extensions.get_extension_for_class(x509.KeyUsage).value
            if not (
                set(dns_names).issubset(cur_dns)
                and set(ip_addrs).issubset(cur_ips)
                and expires > now + datetime.timedelta(days=30)
                and lifetime_days <= 820
                and not ku.key_encipherment
            ):
                need_leaf = True
        except Exception:
            need_leaf = True
    else:
        need_leaf = True

    if need_leaf:
        srv_key = ec.generate_private_key(ec.SECP256R1())
        srv_subject = x509.Name(
            [
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "TetraLED"),
                x509.NameAttribute(NameOID.COMMON_NAME, "TetraManager"),
            ]
        )
        san_entries: List[x509.GeneralName] = [x509.DNSName(d) for d in dns_names] + [
            x509.IPAddress(ip) for ip in ip_addrs
        ]
        leaf_cert = (
            x509.CertificateBuilder()
            .subject_name(srv_subject)
            .issuer_name(ca_cert.subject)
            .public_key(srv_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=395))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    key_encipherment=False,
                    content_commitment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
                critical=False,
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                critical=False,
            )
            .sign(ca_key, hashes.SHA256())
        )
        with open(key_path, "wb") as f:
            f.write(
                srv_key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
        try:
            os.chmod(key_path, 0o600)
        except OSError:
            pass
        # Write fullchain (server cert + Root CA cert) so clients can validate cleanly
        with open(cert_path, "wb") as f:
            f.write(leaf_cert.public_bytes(serialization.Encoding.PEM))
            f.write(ca_cert.public_bytes(serialization.Encoding.PEM))
        logger.info(
            "Generated TetraManager TLS certificate for SANs: %s, %s",
            dns_names,
            [str(i) for i in ip_addrs],
        )

    assert leaf_cert is not None
    fp = leaf_cert.fingerprint(hashes.SHA256()).hex()
    ca_fp = ca_cert.fingerprint(hashes.SHA256()).hex()
    return {
        "cert_path": cert_path,
        "key_path": key_path,
        "ca_cert_path": ca_cert_path,
        "cert_sha256": fp,
        "ca_sha256": ca_fp,
        "sans": dns_names + [str(i) for i in ip_addrs],
    }


def build_http_auth_headers(
    bundle: NodeKeyBundle,
    method: str,
    path: str,
    nonce_hex: str,
    raw_body: bytes,
) -> Dict[str, str]:
    body_sha = hashlib.sha256(raw_body).hexdigest()
    canonical = f"{method}\n{path}\n{nonce_hex}\n{body_sha}".encode("ascii")
    auth_hex = hmac.new(bundle.k_http, canonical, hashlib.sha256).hexdigest()
    return {
        "X-Tetra-Nonce": nonce_hex,
        "X-Tetra-Body-SHA256": body_sha,
        "X-Tetra-Auth": auth_hex,
    }


def build_ota_upload(
    bundle: NodeKeyBundle,
    nonce_hex: str,
    fw_bytes: bytes,
    encrypt: bool = True,
) -> Tuple[Dict[str, str], bytes]:
    pt_sha = hashlib.sha256(fw_bytes).hexdigest()
    if encrypt:
        iv = secrets.token_bytes(16)
        encryptor = Cipher(algorithms.AES(bundle.k_ota_enc), modes.CTR(iv)).encryptor()
        upload_bytes = encryptor.update(fw_bytes) + encryptor.finalize()
        ct_sha = hashlib.sha256(upload_bytes).hexdigest()
        iv_hex = iv.hex()
    else:
        upload_bytes = fw_bytes
        ct_sha = ""
        iv_hex = ""

    canonical = f"POST\n/api/ota\n{nonce_hex}\n{pt_sha}\n{ct_sha}\n{iv_hex}".encode("ascii")
    auth_hex = hmac.new(bundle.k_http, canonical, hashlib.sha256).hexdigest()
    headers = {
        "X-Tetra-Nonce": nonce_hex,
        "X-Tetra-OTA-SHA256": pt_sha,
        "X-Tetra-Auth": auth_hex,
    }
    if encrypt:
        headers["X-Tetra-OTA-Enc"] = "aes256-ctr"
        headers["X-Tetra-OTA-IV"] = iv_hex
        headers["X-Tetra-OTA-CT-SHA256"] = ct_sha
    return headers, upload_bytes


# ----------------------------------------------------------------------
# Web UI Password Hashing & Signed Session Cookies
# ----------------------------------------------------------------------
UI_PBKDF2_ITERS = 100000
SESSION_COOKIE_NAME = "tetraled_session"
SESSION_TTL_SEC = 30 * 24 * 3600


def hash_ui_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, UI_PBKDF2_ITERS, dklen=32)
    return f"pbkdf2_sha256${UI_PBKDF2_ITERS}${salt.hex()}${dk.hex()}"


def verify_ui_password(password: str, stored_hash: str) -> bool:
    try:
        parts = stored_hash.split("$")
        if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
            return False
        iters = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected = bytes.fromhex(parts[3])
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters, dklen=len(expected))
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


# ----------------------------------------------------------------------
# Persistent Security Manager (Stored in 0600 config/security_secrets.json)
# ----------------------------------------------------------------------
class SecurityManager:
    """Manages fleet/node keys, per-node cached key bundles, and Web UI auth."""

    def __init__(self, base_dir: str) -> None:
        self.secrets_path = os.path.join(base_dir, "config", "security_secrets.json")
        os.makedirs(os.path.dirname(self.secrets_path), exist_ok=True)
        self._lock = threading.RLock()

        self._fleet_key: Optional[bytes] = None
        self._prev_fleet_key: Optional[bytes] = None
        self._fleet_default_mode: str = "encrypted"
        self._strict_discovery: bool = False
        self._ddp_bridge_enabled: bool = True
        self._ddp_bridge_allowed_ips: List[str] = []
        self._ui_auth_enabled: bool = False
        self._guest_mode_enabled: bool = True
        self._ui_password_hash: str = ""
        self._session_secret: bytes = secrets.token_bytes(32)
        self._api_token: str = secrets.token_urlsafe(32)
        self._ssl_info: Dict[str, Any] = {}
        # AI Shader LLM provider settings (API keys & relay secret stored ONLY here with 0600 permissions)
        self._ai_provider: str = "builtin"  # "builtin" | "gemini" | "openai_compat" | "ollama_local" | "antigravity_chat" | "antigravity_relay"
        self._ai_model: str = "gemini-2.5-flash"
        self._ai_base_url: str = ""
        self._ai_api_key: str = ""
        self._ai_ollama_url: str = "http://127.0.0.1:11434"
        self._ai_ollama_model: str = "qwen2.5-coder:1.5b"
        self._ai_relay_url: str = ""
        self._ai_relay_secret: str = ""
        self._ai_antigravity_tier: str = "flash"  # "flash_lite" | "flash" | "pro"
        # Sandboxed Guest Mode AI settings (STRICTLY local Ollama / Gemini Flash-Lite / built-in — NEVER Antigravity!)
        self._guest_ai_enabled: bool = True
        self._guest_ai_provider: str = "ollama_local"  # "ollama_local" | "gemini_flash_lite" | "builtin"
        self._guest_ai_per_min: int = 3
        self._guest_ai_per_hour: int = 15
        # Generic per-plugin secrets vault (0600 only, never exposed to UI/guests)
        self._plugin_secrets: Dict[str, Dict[str, str]] = {}
        # Custom Domain & Let's Encrypt DNS-01 config (API tokens stored 0600 ONLY here)
        self._domain_cfg: Dict[str, Any] = {
            "enabled": False,
            "domain": "",
            "wildcard": False,
            "email": "",
            "provider": "manual",
            "staging": False,
            "auto_renew": True,
            "redirect_http_to_domain": False,
            "api_token": "",
            "api_key": "",
            "api_secret": "",
            "api_user": "",
            "webhook_url": "",
        }

        # Cached per-node derived bundles for zero-allocation 256 FPS DDP/Sync
        self._bundle_cache: Dict[str, NodeKeyBundle] = {}
        self._prev_bundle_cache: Dict[str, NodeKeyBundle] = {}

        # Per-IP login rate limiter: ip -> list of failure monotonic timestamps
        self._login_failures: Dict[str, List[float]] = {}
        self._secrets_corrupt: bool = False
        self._secrets_load_error: str = ""

        self._load()

    def _parse_secrets_file(self, path: str) -> Dict[str, Any]:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError("security_secrets.json root must be a JSON object")
        fk = str(raw.get("fleet_key_hex", "")).strip()
        if fk and len(fk) != 64:
            raise ValueError("fleet_key_hex must be 64 hex characters")
        fleet_key = bytes.fromhex(fk) if len(fk) == 64 else None
        pfk = str(raw.get("prev_fleet_key_hex", "")).strip()
        if pfk and len(pfk) != 64:
            raise ValueError("prev_fleet_key_hex must be 64 hex characters")
        prev_fleet_key = bytes.fromhex(pfk) if len(pfk) == 64 else None
        mode = str(raw.get("fleet_default_mode", "encrypted")).lower()
        fleet_default_mode = mode if mode in VALID_SEC_MODES else "encrypted"
        raw_ips = raw.get("ddp_bridge_allowed_ips")
        bridge_ips = [str(x).strip() for x in raw_ips if str(x).strip()] if isinstance(raw_ips, list) else []
        ss = str(raw.get("session_secret_hex", "")).strip()
        if ss and len(ss) != 64:
            raise ValueError("session_secret_hex must be 64 hex characters")
        session_secret = bytes.fromhex(ss) if len(ss) == 64 else self._session_secret
        tok = str(raw.get("api_token", "")).strip() or self._api_token
        tier = str(raw.get("ai_antigravity_tier", "flash")).strip().lower()
        gp = str(raw.get("guest_ai_provider", "ollama_local")).strip().lower()
        per_min = max(1, min(30, int(raw.get("guest_ai_per_min", 3) or 3)))
        per_hr = max(per_min, min(200, int(raw.get("guest_ai_per_hour", 15) or 15)))
        raw_psec = raw.get("plugin_secrets")
        plugin_secrets: Dict[str, Dict[str, str]] = {}
        if isinstance(raw_psec, dict):
            plugin_secrets = {
                str(pid): {str(k): str(v) for k, v in vals.items() if v is not None}
                for pid, vals in raw_psec.items()
                if isinstance(vals, dict)
            }
        leg_ku = str(raw.get("kasa_username", "")).strip()
        leg_kp = str(raw.get("kasa_password", ""))
        if (leg_ku or leg_kp) and "kasa" not in plugin_secrets:
            plugin_secrets["kasa"] = {"username": leg_ku, "password": leg_kp}
        domain_cfg = dict(self._domain_cfg)
        raw_dom = raw.get("custom_domain")
        if isinstance(raw_dom, dict):
            for k in list(domain_cfg.keys()):
                if k in raw_dom:
                    domain_cfg[k] = raw_dom[k]
        ui_auth = bool(raw.get("ui_auth_enabled", False))
        ui_hash = str(raw.get("ui_password_hash", ""))
        if ui_auth and not ui_hash:
            raise ValueError("ui_auth_enabled is true but ui_password_hash is missing")
        return {
            "fleet_key": fleet_key,
            "prev_fleet_key": prev_fleet_key,
            "fleet_default_mode": fleet_default_mode,
            "strict_discovery": bool(raw.get("strict_discovery", False)),
            "ddp_bridge_enabled": bool(raw.get("ddp_bridge_enabled", not ui_auth)),
            "ddp_bridge_allowed_ips": bridge_ips,
            "ui_auth_enabled": ui_auth,
            "guest_mode_enabled": bool(raw.get("guest_mode_enabled", True)),
            "ui_password_hash": ui_hash,
            "session_secret": session_secret,
            "api_token": tok,
            "ai_provider": str(raw.get("ai_provider", "builtin")).strip().lower() or "builtin",
            "ai_model": str(raw.get("ai_model", "gemini-2.5-flash")).strip() or "gemini-2.5-flash",
            "ai_base_url": str(raw.get("ai_base_url", "")).strip(),
            "ai_api_key": str(raw.get("ai_api_key", "")).strip(),
            "ai_ollama_url": str(raw.get("ai_ollama_url", "http://127.0.0.1:11434")).strip() or "http://127.0.0.1:11434",
            "ai_ollama_model": str(raw.get("ai_ollama_model", "qwen2.5-coder:1.5b")).strip() or "qwen2.5-coder:1.5b",
            "ai_relay_url": str(raw.get("ai_relay_url", "")).strip(),
            "ai_relay_secret": str(raw.get("ai_relay_secret", "")).strip(),
            "ai_antigravity_tier": tier if tier in ("flash_lite", "flash", "pro") else "flash",
            "guest_ai_enabled": bool(raw.get("guest_ai_enabled", True)),
            "guest_ai_provider": gp if gp in ("ollama_local", "gemini_flash_lite", "builtin") else "ollama_local",
            "guest_ai_per_min": per_min,
            "guest_ai_per_hour": per_hr,
            "plugin_secrets": plugin_secrets,
            "domain_cfg": domain_cfg,
        }

    def _apply_secrets_candidate(self, cand: Dict[str, Any]) -> None:
        self._fleet_key = cand["fleet_key"]
        self._prev_fleet_key = cand["prev_fleet_key"]
        self._fleet_default_mode = cand["fleet_default_mode"]
        self._strict_discovery = cand["strict_discovery"]
        self._ddp_bridge_enabled = cand["ddp_bridge_enabled"]
        self._ddp_bridge_allowed_ips = cand["ddp_bridge_allowed_ips"]
        self._ui_auth_enabled = cand["ui_auth_enabled"]
        self._guest_mode_enabled = cand["guest_mode_enabled"]
        self._ui_password_hash = cand["ui_password_hash"]
        self._session_secret = cand["session_secret"]
        self._api_token = cand["api_token"]
        self._ai_provider = cand["ai_provider"]
        self._ai_model = cand["ai_model"]
        self._ai_base_url = cand["ai_base_url"]
        self._ai_api_key = cand["ai_api_key"]
        self._ai_ollama_url = cand["ai_ollama_url"]
        self._ai_ollama_model = cand["ai_ollama_model"]
        self._ai_relay_url = cand["ai_relay_url"]
        self._ai_relay_secret = cand["ai_relay_secret"]
        self._ai_antigravity_tier = cand["ai_antigravity_tier"]
        self._guest_ai_enabled = cand["guest_ai_enabled"]
        self._guest_ai_provider = cand["guest_ai_provider"]
        self._guest_ai_per_min = cand["guest_ai_per_min"]
        self._guest_ai_per_hour = cand["guest_ai_per_hour"]
        self._plugin_secrets = cand["plugin_secrets"]
        self._domain_cfg = cand["domain_cfg"]

    def _load(self) -> None:
        bak_path = self.secrets_path + ".bak"
        primary_exists = os.path.exists(self.secrets_path)
        bak_exists = os.path.isfile(bak_path)
        if not primary_exists and not bak_exists:
            self._save()
            return
        primary_err: Optional[Exception] = None
        if primary_exists:
            try:
                cand = self._parse_secrets_file(self.secrets_path)
                self._apply_secrets_candidate(cand)
                self._secrets_corrupt = False
                self._secrets_load_error = ""
                return
            except Exception as exc:
                primary_err = exc
                logger.error(
                    "Failed loading security_secrets.json (%s); preserving damaged file in place",
                    exc,
                )
        if bak_exists:
            try:
                cand = self._parse_secrets_file(bak_path)
                self._apply_secrets_candidate(cand)
                self._secrets_corrupt = False
                self._secrets_load_error = (
                    f"Recovered from security_secrets.json.bak after primary error: {primary_err}"
                    if primary_err is not None
                    else "Recovered from security_secrets.json.bak"
                )
                logger.warning("%s", self._secrets_load_error)
                if not primary_exists:
                    self._save()
                return
            except Exception as bak_exc:
                logger.error("Failed loading security_secrets.json.bak (%s)", bak_exc)
        # Never overwrite an existing damaged secrets file with open-admin defaults: fail closed.
        self._secrets_corrupt = True
        self._secrets_load_error = str(primary_err or "security_secrets.json unreadable")
        self._ui_auth_enabled = True
        self._guest_mode_enabled = False
        self._ddp_bridge_enabled = False
        self._strict_discovery = True
        self._ui_password_hash = "LOCKED_CORRUPT_SECRETS"
        logger.critical(
            "Entering fail-closed lock mode because security_secrets.json could not be loaded; "
            "original file preserved unchanged at %s",
            self.secrets_path,
        )

    def _save(self, *, force: bool = False) -> None:
        if self._secrets_corrupt and not force:
            logger.error("Refusing to overwrite damaged security_secrets.json; repair or restore backup first")
            return
        data = {
            "fleet_key_hex": self._fleet_key.hex() if self._fleet_key else "",
            "prev_fleet_key_hex": self._prev_fleet_key.hex() if self._prev_fleet_key else "",
            "fleet_default_mode": self._fleet_default_mode,
            "strict_discovery": self._strict_discovery,
            "ddp_bridge_enabled": self._ddp_bridge_enabled,
            "ddp_bridge_allowed_ips": self._ddp_bridge_allowed_ips,
            "ui_auth_enabled": self._ui_auth_enabled,
            "guest_mode_enabled": self._guest_mode_enabled,
            "ui_password_hash": self._ui_password_hash,
            "session_secret_hex": self._session_secret.hex(),
            "api_token": self._api_token,
            "ai_provider": self._ai_provider,
            "ai_model": self._ai_model,
            "ai_base_url": self._ai_base_url,
            "ai_api_key": self._ai_api_key,
            "ai_ollama_url": self._ai_ollama_url,
            "ai_ollama_model": self._ai_ollama_model,
            "ai_relay_url": self._ai_relay_url,
            "ai_relay_secret": self._ai_relay_secret,
            "ai_antigravity_tier": self._ai_antigravity_tier,
            "guest_ai_enabled": self._guest_ai_enabled,
            "guest_ai_provider": self._guest_ai_provider,
            "guest_ai_per_min": self._guest_ai_per_min,
            "guest_ai_per_hour": self._guest_ai_per_hour,
            "plugin_secrets": {pid: dict(vals) for pid, vals in self._plugin_secrets.items()},
            "custom_domain": dict(self._domain_cfg),
        }
        payload = json.dumps(data, indent=2)
        tmp = self.secrets_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        if os.path.isfile(self.secrets_path) and not self._secrets_corrupt:
            try:
                bak_tmp = self.secrets_path + ".bak.tmp"
                with open(self.secrets_path, "rb") as src, open(bak_tmp, "wb") as dst:
                    dst.write(src.read())
                    dst.flush()
                    os.fsync(dst.fileno())
                try:
                    os.chmod(bak_tmp, 0o600)
                except OSError:
                    pass
                os.replace(bak_tmp, self.secrets_path + ".bak")
            except OSError as exc:
                logger.warning("Could not refresh security_secrets.json.bak: %s", exc)
        os.replace(tmp, self.secrets_path)
        try:
            os.chmod(self.secrets_path, 0o600)
        except OSError:
            pass
        if force:
            self._secrets_corrupt = False

    # ------------------------------------------------------------------
    # Fleet & Per-Node Key Management
    # ------------------------------------------------------------------
    def has_fleet_key(self) -> bool:
        with self._lock:
            return self._fleet_key is not None

    def fleet_default_mode(self) -> str:
        with self._lock:
            return self._fleet_default_mode

    def strict_discovery(self) -> bool:
        with self._lock:
            return self._strict_discovery

    def fleet_key_fingerprint(self) -> str:
        with self._lock:
            if not self._fleet_key:
                return ""
            return hashlib.sha256(self._fleet_key + b"tetra-fleet-fp-v1").digest()[:4].hex()

    def get_node_bundle(self, mac_hex: str) -> Optional[NodeKeyBundle]:
        mac = normalize_mac(mac_hex)
        if not mac:
            return None
        with self._lock:
            if self._fleet_key is None:
                return None
            cached = self._bundle_cache.get(mac)
            if cached is not None:
                return cached
            nk = derive_node_key(self._fleet_key, mac)
            bundle = NodeKeyBundle.from_node_key(mac, nk)
            self._bundle_cache[mac] = bundle
            return bundle

    def get_prev_node_bundle(self, mac_hex: str) -> Optional[NodeKeyBundle]:
        mac = normalize_mac(mac_hex)
        if not mac:
            return None
        with self._lock:
            if self._prev_fleet_key is None:
                return None
            cached = self._prev_bundle_cache.get(mac)
            if cached is not None:
                return cached
            nk = derive_node_key(self._prev_fleet_key, mac)
            bundle = NodeKeyBundle.from_node_key(mac, nk)
            self._prev_bundle_cache[mac] = bundle
            return bundle

    def get_bundle_for_fingerprint(self, mac_hex: str, key_fp: str) -> Optional[NodeKeyBundle]:
        """Return whichever key bundle (current or previous) matches a node's reported key_fp."""
        fp = (key_fp or "").strip().lower()
        cur = self.get_node_bundle(mac_hex)
        if cur and (not fp or cur.key_fp == fp):
            return cur
        prev = self.get_prev_node_bundle(mac_hex)
        if prev and fp and prev.key_fp == fp:
            return prev
        return cur

    def set_fleet_password(
        self,
        password: str,
        default_mode: Optional[str] = None,
        keep_prev: bool = True,
    ) -> str:
        new_fk = derive_fleet_key(password)
        with self._lock:
            if keep_prev and self._fleet_key is not None and self._fleet_key != new_fk:
                self._prev_fleet_key = self._fleet_key
                self._prev_bundle_cache.clear()
            self._fleet_key = new_fk
            self._bundle_cache.clear()
            if default_mode and default_mode in VALID_SEC_MODES:
                self._fleet_default_mode = default_mode
            self._save()
            return self.fleet_key_fingerprint()

    def update_fleet_options(
        self,
        default_mode: Optional[str] = None,
        strict_discovery: Optional[bool] = None,
        ddp_bridge_enabled: Optional[bool] = None,
        ddp_bridge_allowed_ips: Optional[List[str]] = None,
        clear_prev_key: bool = False,
    ) -> None:
        with self._lock:
            if default_mode and default_mode in VALID_SEC_MODES:
                self._fleet_default_mode = default_mode
            if strict_discovery is not None:
                self._strict_discovery = bool(strict_discovery)
            if ddp_bridge_enabled is not None:
                self._ddp_bridge_enabled = bool(ddp_bridge_enabled)
            if ddp_bridge_allowed_ips is not None:
                self._ddp_bridge_allowed_ips = [str(x).strip() for x in ddp_bridge_allowed_ips if str(x).strip()]
            if clear_prev_key:
                self._prev_fleet_key = None
                self._prev_bundle_cache.clear()
            self._save()

    def is_ddp_bridge_enabled(self) -> bool:
        with self._lock:
            return bool(self._ddp_bridge_enabled)

    def ddp_bridge_block_reason(self, src_ip: str) -> str:
        with self._lock:
            if not self._ddp_bridge_enabled:
                return "disabled"
            if self._ddp_bridge_allowed_ips and src_ip not in self._ddp_bridge_allowed_ips:
                return "ip_not_allowed"
            return ""

    def is_ddp_bridge_ip_allowed(self, src_ip: str) -> bool:
        return self.ddp_bridge_block_reason(src_ip) == ""

    def set_ssl_info(self, info: Dict[str, Any]) -> None:
        with self._lock:
            self._ssl_info = dict(info)

    def get_ssl_info(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._ssl_info)

    # ------------------------------------------------------------------
    # AI Shader LLM Provider Config (API keys & relay secret stored 0600)
    # ------------------------------------------------------------------
    def get_ai_config(self, include_secret: bool = False) -> Dict[str, Any]:
        with self._lock:
            env_gemini = os.environ.get("GEMINI_API_KEY", "").strip()
            env_openai = os.environ.get("OPENAI_API_KEY", "").strip()
            key = self._ai_api_key
            if not key:
                if self._ai_provider == "gemini" and env_gemini:
                    key = env_gemini
                elif self._ai_provider == "openai_compat" and env_openai:
                    key = env_openai
            gemini_key = self._ai_api_key if self._ai_provider == "gemini" else ""
            if not gemini_key and env_gemini:
                gemini_key = env_gemini
            if not gemini_key and self._ai_api_key and self._ai_api_key.startswith("AIza"):
                gemini_key = self._ai_api_key
            out: Dict[str, Any] = {
                "provider": self._ai_provider,
                "model": self._ai_model,
                "base_url": self._ai_base_url,
                "has_api_key": bool(key),
                "using_env_key": bool((not self._ai_api_key) and key),
                "ollama_url": self._ai_ollama_url,
                "ollama_model": self._ai_ollama_model,
                "antigravity_relay_url": self._ai_relay_url,
                "has_relay_secret": bool(self._ai_relay_secret),
                "antigravity_model_tier": self._ai_antigravity_tier,
                "guest_ai_enabled": self._guest_ai_enabled,
                "guest_ai_provider": self._guest_ai_provider,
                "guest_ai_per_min": self._guest_ai_per_min,
                "guest_ai_per_hour": self._guest_ai_per_hour,
            }
            if include_secret:
                out["api_key"] = key
                out["gemini_api_key"] = gemini_key
                out["antigravity_relay_secret"] = self._ai_relay_secret
            return out

    def get_guest_ai_public_config(self) -> Dict[str, Any]:
        """Minimal safe Guest Mode AI metadata (NEVER leaks Antigravity, Relay, or API secrets)."""
        with self._lock:
            return {
                "enabled": bool(self._guest_ai_enabled),
                "provider": self._guest_ai_provider,
                "per_min": self._guest_ai_per_min,
                "per_hour": self._guest_ai_per_hour,
            }

    def set_ai_config(
        self,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        clear_api_key: bool = False,
        ollama_url: Optional[str] = None,
        ollama_model: Optional[str] = None,
        antigravity_relay_url: Optional[str] = None,
        antigravity_relay_secret: Optional[str] = None,
        clear_relay_secret: bool = False,
        antigravity_model_tier: Optional[str] = None,
        guest_ai_enabled: Optional[bool] = None,
        guest_ai_provider: Optional[str] = None,
        guest_ai_per_min: Optional[int] = None,
        guest_ai_per_hour: Optional[int] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            if provider is not None:
                p = str(provider).strip().lower()
                if p in ("builtin", "gemini", "openai_compat", "ollama_local", "antigravity_chat", "antigravity_relay"):
                    self._ai_provider = p
            if model is not None:
                self._ai_model = str(model).strip() or "gemini-2.5-flash"
            if base_url is not None:
                self._ai_base_url = str(base_url).strip()
            if clear_api_key:
                self._ai_api_key = ""
            elif api_key is not None and str(api_key).strip():
                self._ai_api_key = str(api_key).strip()
            if ollama_url is not None:
                self._ai_ollama_url = str(ollama_url).strip() or "http://127.0.0.1:11434"
            if ollama_model is not None:
                self._ai_ollama_model = str(ollama_model).strip() or "qwen2.5-coder:1.5b"
            if antigravity_relay_url is not None:
                self._ai_relay_url = str(antigravity_relay_url).strip()
            if clear_relay_secret:
                self._ai_relay_secret = ""
            elif antigravity_relay_secret is not None and str(antigravity_relay_secret).strip():
                self._ai_relay_secret = str(antigravity_relay_secret).strip()
            if antigravity_model_tier is not None:
                t = str(antigravity_model_tier).strip().lower()
                if t in ("flash_lite", "flash", "pro"):
                    self._ai_antigravity_tier = t
            if guest_ai_enabled is not None:
                self._guest_ai_enabled = bool(guest_ai_enabled)
            if guest_ai_provider is not None:
                gp = str(guest_ai_provider).strip().lower()
                if gp in ("ollama_local", "gemini_flash_lite", "builtin"):
                    self._guest_ai_provider = gp
            if guest_ai_per_min is not None:
                self._guest_ai_per_min = max(1, min(30, int(guest_ai_per_min)))
            if guest_ai_per_hour is not None:
                self._guest_ai_per_hour = max(self._guest_ai_per_min, min(200, int(guest_ai_per_hour)))
            self._save()
        return self.get_ai_config(include_secret=False)

    # ------------------------------------------------------------------
    # Generic Per-Plugin Secrets Vault (0600 only, never exposed to UI)
    # ------------------------------------------------------------------
    def get_plugin_secrets(self, plugin_id: str) -> Dict[str, str]:
        with self._lock:
            return dict(self._plugin_secrets.get(str(plugin_id), {}))

    def set_plugin_secrets(
        self,
        plugin_id: str,
        updates: Optional[Dict[str, Optional[str]]] = None,
        clear: bool = False,
    ) -> Dict[str, str]:
        pid = str(plugin_id).strip()
        with self._lock:
            if clear:
                self._plugin_secrets.pop(pid, None)
            elif updates:
                bucket = dict(self._plugin_secrets.get(pid, {}))
                for k, v in updates.items():
                    if v is None:
                        continue
                    bucket[str(k)] = str(v)
                self._plugin_secrets[pid] = bucket
            self._save()
            return dict(self._plugin_secrets.get(pid, {}))

    def clear_plugin_secrets(self, plugin_id: str) -> None:
        self.set_plugin_secrets(plugin_id, clear=True)

    # Backward-compatible Kasa credential shims backed by plugin_secrets["kasa"]
    def get_kasa_credentials(self) -> Tuple[str, str]:
        sec = self.get_plugin_secrets("kasa")
        return sec.get("username", "").strip(), sec.get("password", "")

    def get_kasa_public_status(self) -> Dict[str, Any]:
        u, p = self.get_kasa_credentials()
        return {
            "username": u,
            "has_password": bool(p),
            "has_credentials": bool(u and p),
        }

    # ------------------------------------------------------------------
    # Custom Domain & Let's Encrypt DNS-01 Config (0600 secrets only)
    # ------------------------------------------------------------------
    def get_domain_config(self, include_secrets: bool = False) -> Dict[str, Any]:
        with self._lock:
            d = dict(self._domain_cfg)
        out: Dict[str, Any] = {
            "enabled": bool(d.get("enabled", False)),
            "domain": str(d.get("domain") or ""),
            "wildcard": bool(d.get("wildcard", False)),
            "email": str(d.get("email") or ""),
            "provider": str(d.get("provider") or "manual"),
            "staging": bool(d.get("staging", False)),
            "auto_renew": bool(d.get("auto_renew", True)),
            "redirect_http_to_domain": bool(d.get("redirect_http_to_domain", False)),
            "api_user": str(d.get("api_user") or ""),
            "webhook_url": str(d.get("webhook_url") or ""),
            "has_api_token": bool(d.get("api_token")),
            "has_api_key": bool(d.get("api_key")),
            "has_api_secret": bool(d.get("api_secret")),
        }
        if include_secrets:
            out["api_token"] = str(d.get("api_token") or "")
            out["api_key"] = str(d.get("api_key") or "")
            out["api_secret"] = str(d.get("api_secret") or "")
        return out

    def set_domain_config(self, updates: Dict[str, Any], clear_secrets: bool = False) -> Dict[str, Any]:
        with self._lock:
            if clear_secrets:
                self._domain_cfg["api_token"] = ""
                self._domain_cfg["api_key"] = ""
                self._domain_cfg["api_secret"] = ""
            for bool_k in ("enabled", "wildcard", "staging", "auto_renew", "redirect_http_to_domain"):
                if bool_k in updates and updates[bool_k] is not None:
                    self._domain_cfg[bool_k] = bool(updates[bool_k])
            for str_k in ("domain", "email", "provider", "api_user", "webhook_url"):
                if str_k in updates and updates[str_k] is not None:
                    self._domain_cfg[str_k] = str(updates[str_k]).strip()
            for sec_k in ("api_token", "api_key", "api_secret"):
                if sec_k in updates and updates[sec_k] is not None and str(updates[sec_k]).strip():
                    self._domain_cfg[sec_k] = str(updates[sec_k]).strip()
            self._save()
        return self.get_domain_config(include_secrets=False)

    # ------------------------------------------------------------------
    # Web UI Authentication & Session Cookies
    # ------------------------------------------------------------------
    def is_ui_auth_enabled(self) -> bool:
        with self._lock:
            return self._ui_auth_enabled and bool(self._ui_password_hash)

    def set_ui_password(self, password: str, enable: bool = True) -> None:
        if len(password) < 4:
            raise ValueError("Web UI password must be at least 4 characters")
        pw_hash = hash_ui_password(password)
        with self._lock:
            self._ui_password_hash = pw_hash
            self._ui_auth_enabled = bool(enable)
            # Rotate session secret on password change to invalidate old sessions
            self._session_secret = secrets.token_bytes(32)
            self._save()

    def is_guest_mode_enabled(self) -> bool:
        with self._lock:
            return self._guest_mode_enabled

    def set_guest_mode_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._guest_mode_enabled = bool(enabled)
            self._save()

    def set_ui_auth_enabled(self, enabled: bool) -> None:
        with self._lock:
            if enabled and not self._ui_password_hash:
                raise ValueError("Set a Web UI password before enabling Web UI lock")
            self._ui_auth_enabled = bool(enabled)
            self._save()

    def get_api_token(self) -> str:
        with self._lock:
            return self._api_token

    def rotate_api_token(self) -> str:
        with self._lock:
            self._api_token = secrets.token_urlsafe(32)
            self._save()
            return self._api_token

    def verify_bearer_token(self, token: str) -> bool:
        if not token:
            return False
        with self._lock:
            return hmac.compare_digest(self._api_token, token.strip())

    def check_login_rate_limit(self, client_ip: str) -> bool:
        """Returns True if allowed, False if rate-limited (>5 failures in 60s)."""
        now = time.monotonic()
        with self._lock:
            hist = [t for t in self._login_failures.get(client_ip, []) if now - t < 60.0]
            self._login_failures[client_ip] = hist
            return len(hist) < 5

    def verify_ui_login(self, password: str, client_ip: str) -> Tuple[bool, bool]:
        """Returns (ok, rate_limited)."""
        if not self.check_login_rate_limit(client_ip):
            return False, True
        with self._lock:
            stored = self._ui_password_hash
        ok = bool(stored) and verify_ui_password(password, stored)
        now = time.monotonic()
        with self._lock:
            if ok:
                self._login_failures.pop(client_ip, None)
            else:
                self._login_failures.setdefault(client_ip, []).append(now)
        return ok, False

    def create_session_cookie(self, ttl_sec: int = SESSION_TTL_SEC, role: str = "admin") -> str:
        r = "guest" if role == "guest" else "admin"
        exp = int(time.time()) + max(300, int(ttl_sec))
        nonce = secrets.token_hex(12)
        payload = f"{r}.{exp}.{nonce}"
        with self._lock:
            sig = hmac.new(self._session_secret, payload.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{payload}.{sig}"

    def verify_session_role(self, cookie_val: str) -> Optional[str]:
        """Verify signed session cookie and return 'admin', 'guest', or None."""
        if not cookie_val:
            return None
        parts = cookie_val.split(".")
        if len(parts) == 4:
            role, exp_str, nonce, sig = parts
            if role not in ("admin", "guest"):
                return None
            payload = f"{role}.{exp_str}.{nonce}"
        elif len(parts) == 3:
            # Backwards-compatible legacy admin session cookie
            role = "admin"
            exp_str, nonce, sig = parts
            payload = f"{exp_str}.{nonce}"
        else:
            return None
        try:
            exp = int(exp_str)
        except ValueError:
            return None
        if exp < int(time.time()):
            return None
        with self._lock:
            if role == "guest" and not self._guest_mode_enabled:
                return None
            expected = hmac.new(self._session_secret, payload.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            return None
        return role

    def get_public_status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "fleet_configured": self._fleet_key is not None,
                "fleet_key_fp": self.fleet_key_fingerprint(),
                "has_prev_fleet_key": self._prev_fleet_key is not None,
                "fleet_default_mode": self._fleet_default_mode,
                "strict_discovery": self._strict_discovery,
                "ddp_bridge_enabled": self._ddp_bridge_enabled,
                "ddp_bridge_allowed_ips": list(self._ddp_bridge_allowed_ips),
                "ui_auth_enabled": self._ui_auth_enabled and bool(self._ui_password_hash),
                "guest_mode_enabled": self._guest_mode_enabled,
                "ui_password_set": bool(self._ui_password_hash),
                "ssl_enabled": bool(self._ssl_info.get("enabled", False)),
                "ssl_https_port": int(self._ssl_info.get("https_port", 8443)),
                "ssl_ca_sha256": str(self._ssl_info.get("ca_sha256", "")),
                "ssl_sans": list(self._ssl_info.get("sans", [])),
            }


# ----------------------------------------------------------------------
# Raspberry Pi Server-Side USB Serial Provisioning (pyserial)
# ----------------------------------------------------------------------
def list_usb_serial_ports() -> List[Dict[str, str]]:
    try:
        from serial.tools import list_ports  # type: ignore
    except ImportError:
        return []
    out: List[Dict[str, str]] = []
    for p in list_ports.comports():
        dev = str(p.device or "")
        desc = str(p.description or "")
        # On Linux/Pi skip internal board UARTs (/dev/ttyS*, /dev/ttyAMA*) so only USB bridges appear
        if dev.startswith("/dev/ttyS") or dev.startswith("/dev/ttyAMA"):
            continue
        out.append(
            {
                "port": dev,
                "description": desc,
                "hwid": str(p.hwid or ""),
                "manufacturer": str(getattr(p, "manufacturer", "") or ""),
            }
        )
    return out


def _open_esp32_serial(port: str, baud: int = 115200):
    import serial  # type: ignore

    sp = serial.Serial()
    sp.port = port
    sp.baudrate = baud
    sp.timeout = 0.25
    sp.write_timeout = 2.0
    # Prevent auto-resetting ESP32 when opening USB serial
    sp.dtr = False
    sp.rts = False
    sp.open()
    return sp


def _read_serial_until(sp, duration_sec: float, stop_marker: Optional[str] = None) -> str:
    deadline = time.monotonic() + duration_sec
    chunks: List[str] = []
    while time.monotonic() < deadline:
        waiting = sp.in_waiting
        data = sp.read(waiting or 1)
        if data:
            txt = data.decode("utf-8", errors="ignore")
            chunks.append(txt)
            if stop_marker and stop_marker in "".join(chunks):
                break
    return "".join(chunks)


def _extract_tetra_info(raw_text: str) -> Optional[Dict[str, Any]]:
    for line in reversed(raw_text.splitlines()):
        s = line.strip()
        if "TETRA_INFO " in s:
            idx = s.index("TETRA_INFO ") + len("TETRA_INFO ")
            try:
                return json.loads(s[idx:])
            except json.JSONDecodeError:
                continue
    return None


def probe_usb_node(port: str, baud: int = 115200) -> Dict[str, Any]:
    """Query a USB-attached TetraNode over serial using `infojson`."""
    sp = _open_esp32_serial(port, baud=baud)
    try:
        time.sleep(0.25)
        sp.reset_input_buffer()
        sp.write(b"\ninfojson\n")
        sp.flush()
        raw = _read_serial_until(sp, 1.5, stop_marker="TETRA_INFO ")
        info = _extract_tetra_info(raw)
        if info is None:
            # Older v1.4.1 node fallback: query `status`
            sp.write(b"\nstatus\n")
            sp.flush()
            raw += _read_serial_until(sp, 1.2)
            return {"ok": True, "legacy": True, "info": None, "log": raw.strip()}
        return {"ok": True, "legacy": False, "info": info, "log": raw.strip()}
    finally:
        sp.close()


def _cli_quote(s: str) -> str:
    cleaned = (s or "").replace('"', "").replace("\r", "").replace("\n", "")
    return f'"{cleaned}"'


def provision_usb_node(
    port: str,
    security_mgr: SecurityManager,
    node_name: str = "",
    wifi_ssid: str = "",
    wifi_pass: str = "",
    pi_host: str = "",
    apply_fleet_security: bool = True,
    sec_mode: str = "encrypted",
    reset_security: bool = False,
    identify: bool = False,
    baud: int = 115200,
) -> Dict[str, Any]:
    """Provision a USB-connected TetraNode directly from the Raspberry Pi's USB port."""
    sp = _open_esp32_serial(port, baud=baud)
    logs: List[str] = []
    try:
        time.sleep(0.25)
        sp.reset_input_buffer()

        # 1. Probe MAC/info first so we can derive the exact per-node 256-bit key!
        sp.write(b"\ninfojson\n")
        sp.flush()
        raw_probe = _read_serial_until(sp, 1.5, stop_marker="TETRA_INFO ")
        info = _extract_tetra_info(raw_probe)

        if node_name.strip():
            sp.write(f"name {_cli_quote(node_name.strip())}\n".encode("utf-8"))
            sp.flush()
            logs.append(_read_serial_until(sp, 0.35).strip())

        if pi_host.strip():
            sp.write(f"pi {_cli_quote(pi_host.strip())}\n".encode("utf-8"))
            sp.flush()
            logs.append(_read_serial_until(sp, 0.35).strip())

        if reset_security:
            sp.write(b"security reset\n")
            sp.flush()
            logs.append(_read_serial_until(sp, 0.5).strip())
        elif apply_fleet_security and security_mgr.has_fleet_key():
            if info and info.get("id"):
                bundle = security_mgr.get_node_bundle(str(info["id"]))
                if bundle is not None:
                    mode = sec_mode if sec_mode in VALID_SEC_MODES else security_mgr.fleet_default_mode()
                    # Send derived 256-bit per-node key silently (never append key to logs!)
                    sp.write(f"key {bundle.node_key.hex()} {mode}\n".encode("ascii"))
                    sp.flush()
                    logs.append(_read_serial_until(sp, 0.6).strip())
            else:
                logs.append("[WARN] Could not read node MAC via infojson (is it running v1.5.0+?)")

        if wifi_ssid.strip():
            sp.write(f"wifi {_cli_quote(wifi_ssid.strip())} {_cli_quote(wifi_pass)}\n".encode("utf-8"))
            sp.flush()
            logs.append(_read_serial_until(sp, 7.0, stop_marker="[WIFI] Connected!").strip())

        if identify:
            sp.write(b"identify\n")
            sp.flush()
            logs.append(_read_serial_until(sp, 0.3).strip())

        # Re-query final state
        sp.reset_input_buffer()
        sp.write(b"\ninfojson\n")
        sp.flush()
        final_raw = _read_serial_until(sp, 1.5, stop_marker="TETRA_INFO ")
        final_info = _extract_tetra_info(final_raw)

        return {
            "ok": True,
            "info": final_info or info,
            "log": "\n".join(line for line in logs if line),
        }
    finally:
        sp.close()
