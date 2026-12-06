"""expo-updates protocol encoding: manifests, directives, multipart bodies and code signing.

Spec: https://docs.expo.dev/technical-specs/expo-updates-1/
"""

from __future__ import annotations

import base64
import json
import logging
import os
import secrets
import threading
from typing import Any

from .validation import blob_name

log = logging.getLogger("expo_ota_server")

SIGNATURE_ALG = "rsa-v1_5-sha256"


def dumps(obj: Any) -> bytes:
    """The single serialization used for both signing and sending (they must be byte-identical)."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _manifest_asset(asset: dict[str, Any], is_launch: bool, asset_base: str) -> dict[str, Any]:
    out = {
        "hash": asset["hash"],
        "key": asset["key"],
        "contentType": asset["contentType"],
        "url": f"{asset_base}/{blob_name(asset, is_launch)}",
    }
    if not is_launch and asset.get("fileExtension"):
        out["fileExtension"] = asset["fileExtension"]
    return out


def build_manifest(doc: dict[str, Any], platform: str, channel: str, asset_base: str,
                   extra: dict[str, Any] | None = None) -> dict[str, Any]:
    pdata = doc["platforms"][platform]
    manifest_extra: dict[str, Any] = {"expoClient": doc.get("expoConfig") or {}}
    if extra:
        manifest_extra.update(extra)
    return {
        "id": pdata["id"],
        "createdAt": doc["createdAt"],
        "runtimeVersion": doc["runtimeVersion"],
        "launchAsset": _manifest_asset(pdata["launchAsset"], True, asset_base),
        "assets": [_manifest_asset(a, False, asset_base) for a in pdata.get("assets", [])],
        "metadata": {"updateGroup": doc["group"], "branchName": channel},
        "extra": manifest_extra,
    }


def multipart(parts: list[tuple[str, bytes, dict[str, str]]]) -> tuple[bytes, str]:
    """Encode `[(part name, JSON bytes, extra headers)]` as multipart/mixed. Returns (body, boundary)."""
    boundary = "expo-ota-" + secrets.token_hex(16)
    chunks: list[bytes] = []
    for name, body, headers in parts:
        lines = [f'Content-Disposition: form-data; name="{name}"', "Content-Type: application/json; charset=utf-8"]
        lines += [f"{k}: {v}" for k, v in headers.items()]
        chunks.append(f"--{boundary}\r\n".encode() + "\r\n".join(lines).encode() + b"\r\n\r\n" + body + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), boundary


class Signer:
    """Signs manifest/directive bodies with an RSA private key (PKCS#1 v1.5 + SHA-256).

    The key is reloaded when the file changes (mtime/size/inode), so it can be rotated
    without a restart. If a rotated file is unreadable the last good key keeps working.
    """

    def __init__(self, key_path: str, keyid: str = "main") -> None:
        self.key_path = key_path
        self.keyid = keyid
        self._lock = threading.Lock()
        self._cached: tuple[tuple[int, int, int], Any] | None = None
        if key_path:
            self._key()  # fail fast at startup on a bad key

    @property
    def enabled(self) -> bool:
        return bool(self.key_path)

    def _key(self) -> Any:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        try:
            st = os.stat(self.key_path)
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
            with self._lock:
                if self._cached and self._cached[0] == stamp:
                    return self._cached[1]
                with open(self.key_path, "rb") as fh:
                    key = serialization.load_pem_private_key(fh.read(), password=None)
                if not isinstance(key, rsa.RSAPrivateKey):
                    raise ValueError("code signing key must be an RSA private key")
                self._cached = (stamp, key)
                return key
        except (OSError, ValueError, TypeError):
            if self._cached is None:
                raise
            log.error("signing key %s unreadable; using the last loaded key", self.key_path, exc_info=True)
            return self._cached[1]

    def signature_header(self, body: bytes) -> str:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        sig = self._key().sign(body, padding.PKCS1v15(), hashes.SHA256())
        return f'sig="{base64.b64encode(sig).decode()}", keyid="{self.keyid}", alg="{SIGNATURE_ALG}"'

    def headers_for(self, body: bytes) -> dict[str, str]:
        return {"expo-signature": self.signature_header(body)} if self.enabled else {}


def generate_signing_material(common_name: str = "expo-ota-server", days: int = 3650) -> tuple[bytes, bytes, bytes]:
    """Return (private key PEM, public key PEM, self-signed code-signing certificate PEM).

    The certificate matches what expo-updates expects in `codeSigningCertificate`
    (digitalSignature key usage + codeSigning extended key usage, not a CA).
    """
    import datetime as dt

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=days))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False,
                                     data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                     crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CODE_SIGNING]), critical=True)
        .sign(key, hashes.SHA256())
    )
    private_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
    public_pem = key.public_key().public_bytes(serialization.Encoding.PEM,
                                               serialization.PublicFormat.SubjectPublicKeyInfo)
    return private_pem, public_pem, cert.public_bytes(serialization.Encoding.PEM)
