from __future__ import annotations

import base64
import json
import re

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.x509 import load_pem_x509_certificate
from cryptography.x509.oid import ExtendedKeyUsageOID

from conftest import AUTH, admin, check, parse_multipart, upload_and_register


def _verify(public_pem: bytes, header: str, body: bytes) -> None:
    sig = re.search(r'sig="([^"]+)"', header).group(1)
    assert 'keyid="main"' in header and 'alg="rsa-v1_5-sha256"' in header
    key = serialization.load_pem_public_key(public_pem)
    key.verify(base64.b64decode(sig), body, padding.PKCS1v15(), hashes.SHA256())  # raises if invalid


def test_unknown_channel_is_no_update(client):
    r = check(client)
    assert r.status_code == 204
    assert r.headers["cache-control"].startswith("private, no-store")
    assert r.headers["expo-protocol-version"] == "1"


def test_validation_errors_are_json(client):
    assert check(client, platform="web").json()["error"].startswith("expo-platform")
    assert check(client, runtime="../etc").status_code == 400
    assert check(client, channel="Bad Channel!").status_code == 400


def test_v1_manifest_multipart(client, dist):
    upd = upload_and_register(client, dist, message="hello")
    admin(client, "activate", {"group": upd["group"]})
    r = check(client, eas_client_id="device-1")
    assert r.status_code == 200
    assert r.headers["expo-protocol-version"] == "1"
    assert r.headers["expo-sfv-version"] == "0"
    assert r.headers["cache-control"] == "private, no-store, max-age=0"
    assert r.headers["expo-manifest-filters"] == 'branchname="production"'
    parts = parse_multipart(r)
    headers, body = parts["manifest"]
    assert "expo-signature" not in {k.lower() for k in headers}
    manifest = json.loads(body)
    android = upd["platforms"]["android"]
    assert manifest["id"] == android["id"]
    assert manifest["runtimeVersion"] == "1.0.0"
    assert manifest["createdAt"] == upd["createdAt"]
    assert manifest["metadata"] == {"updateGroup": upd["group"], "branchName": "production"}
    assert manifest["extra"]["expoClient"]["slug"] == "demo"
    assert len(manifest["extra"]["expoOtaServer"]["healthToken"]) == 32
    launch = manifest["launchAsset"]
    assert "fileExtension" not in launch
    assert launch["url"] == f"https://ota.test/assets/{android['launchAsset']['key']}.js"
    assert {a["fileExtension"] for a in manifest["assets"]} == {".png", ".ttf"}
    # every asset URL is fetchable and matches its hash
    for asset in [launch, *manifest["assets"]]:
        got = client.get(asset["url"].replace("https://ota.test", ""))
        assert got.status_code == 200
        assert got.headers["cache-control"] == "public, max-age=31536000, immutable"
        digest = base64.urlsafe_b64encode(__import__("hashlib").sha256(got.content).digest()).decode().rstrip("=")
        assert digest == asset["hash"]


def test_v0_manifest_is_plain_json(client, dist):
    upd = upload_and_register(client, dist)
    admin(client, "activate", {"group": upd["group"]})
    r = check(client, platform="ios", proto=0)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    assert r.headers["expo-protocol-version"] == "0"
    assert r.json()["id"] == upd["platforms"]["ios"]["id"]


def test_query_param_fallbacks(client, dist):
    upd = upload_and_register(client, dist, channel="staging")
    admin(client, "activate", {"group": upd["group"]}, channel="staging")
    r = client.get("/manifest", params={"platform": "ios", "runtime-version": "1.0.0", "channel": "staging"},
                   headers={"expo-protocol-version": "1"})
    assert json.loads(parse_multipart(r)["manifest"][1])["id"] == upd["platforms"]["ios"]["id"]


def test_default_channel_when_header_missing(client, dist):
    upd = upload_and_register(client, dist)
    admin(client, "activate", {"group": upd["group"]})
    r = check(client, channel=None)
    assert r.status_code == 200


def test_current_update_gets_204(client, dist):
    upd = upload_and_register(client, dist)
    admin(client, "activate", {"group": upd["group"]})
    r = check(client, expo_current_update_id=upd["platforms"]["android"]["id"])
    assert r.status_code == 204


def test_signed_manifest_and_no_update(make_client, signing, dist):
    client = make_client(signing_key_path=signing["key_path"])
    upd = upload_and_register(client, dist)
    admin(client, "activate", {"group": upd["group"]})
    r = check(client, expo_expect_signature='sig, keyid="main", alg="rsa-v1_5-sha256"')
    headers, body = parse_multipart(r)["manifest"]
    _verify(signing["public"], headers["expo-signature"], body)

    r = check(client, expo_current_update_id=upd["platforms"]["android"]["id"], expo_expect_signature="sig")
    assert r.status_code == 200
    headers, body = parse_multipart(r)["directive"]
    assert json.loads(body) == {"type": "noUpdateAvailable"}
    _verify(signing["public"], headers["expo-signature"], body)

    # without expo-expect-signature the cheap 204 is still used
    assert check(client, expo_current_update_id=upd["platforms"]["android"]["id"]).status_code == 204
    assert client.get("/healthz").json()["signing"] is True


def test_certificate_is_code_signing_leaf(signing):
    cert = load_pem_x509_certificate(signing["cert"])
    eku = cert.extensions.get_extension_for_class(__import__("cryptography").x509.ExtendedKeyUsage).value
    assert ExtendedKeyUsageOID.CODE_SIGNING in eku
    assert cert.public_key().public_bytes(serialization.Encoding.PEM,
                                          serialization.PublicFormat.SubjectPublicKeyInfo) == signing["public"]


def test_rollback_to_embedded_directive(make_client, signing, dist):
    client = make_client(signing_key_path=signing["key_path"])
    upd = upload_and_register(client, dist)
    admin(client, "activate", {"group": upd["group"]})
    admin(client, "rollback", {"to": "embedded"})

    r = check(client, expo_current_update_id=upd["platforms"]["android"]["id"], expo_embedded_update_id="e" * 8)
    headers, body = parse_multipart(r)["directive"]
    directive = json.loads(body)
    assert directive["type"] == "rollBackToEmbedded"
    assert directive["parameters"]["commitTime"].endswith("Z")
    _verify(signing["public"], headers["expo-signature"], body)

    # protocol 0 has no directives
    assert check(client, proto=0).status_code == 204
    # already running the embedded update
    emb = "11111111-1111-4111-8111-111111111111"
    assert check(client, expo_current_update_id=emb, expo_embedded_update_id=emb).status_code == 204


def test_asset_route_rejects_traversal(client):
    for name in ("..%2F..%2Fetc%2Fpasswd", "../index.json", "abc", "0" * 32 + ".JS", "0" * 32 + "/x"):
        assert client.get(f"/assets/{name}").status_code == 404
    assert client.get("/assets/" + "0" * 32 + ".png").status_code == 404


def test_admin_requires_auth_for_manifest_unrelated(client):
    assert client.get("/admin/api/channels").status_code == 401
    assert client.get("/admin/api/channels", headers=AUTH).status_code == 200


def test_assets_are_sandboxed(client):
    import hashlib

    data = b"<svg onload=alert(1)>"
    name = hashlib.md5(data).hexdigest() + ".svg"
    assert client.put(f"/admin/api/blobs/{name}", content=data, headers=AUTH).status_code == 200
    r = client.get(f"/assets/{name}")
    assert r.headers["content-security-policy"].startswith("sandbox")
    assert r.headers["x-content-type-options"] == "nosniff"


def test_v0_manifest_is_signed(make_client, signing, dist):
    client = make_client(signing_key_path=signing["key_path"])
    upd = upload_and_register(client, dist)
    admin(client, "activate", {"group": upd["group"]})
    r = check(client, proto=0, expo_expect_signature="sig")
    _verify(signing["public"], r.headers["expo-signature"], r.content)


def test_accept_negotiation(make_client, signing, dist):
    from expo_ota_server.app import negotiate

    assert negotiate("") == "multipart/mixed"
    assert negotiate("multipart/mixed,application/expo+json,application/json") == "multipart/mixed"
    assert negotiate("application/expo+json") == "application/expo+json"
    assert negotiate("multipart/mixed;q=0.5, application/json") == "application/json"
    assert negotiate("text/html") is None
    assert negotiate("multipart/mixed;q=0, application/json;q=bad") is None
    # the most specific range wins: an explicit q=0 is not overridden by */*
    assert negotiate("multipart/mixed;q=0, */*;q=0.5") == "application/expo+json"
    assert negotiate("application/json, application/expo+json;q=0") == "application/json"
    assert negotiate("multipart/mixed;q=NaN, application/json") == "application/json"
    assert negotiate("multipart/mixed;q=7") is None

    client = make_client(signing_key_path=signing["key_path"])
    upd = upload_and_register(client, dist)
    admin(client, "activate", {"group": upd["group"]})
    r = check(client, accept="application/expo+json")
    assert r.headers["content-type"].startswith("application/expo+json")
    assert r.json()["id"] == upd["platforms"]["android"]["id"]
    _verify(signing["public"], r.headers["expo-signature"], r.content)
    assert check(client, accept="text/html").status_code == 406
    admin(client, "rollback", {"to": "embedded"})
    assert check(client, accept="application/json").status_code == 406
    # multipart is acceptable (just less preferred): the directive is still delivered
    r = check(client, accept="application/json, multipart/mixed;q=0.5")
    assert json.loads(parse_multipart(r)["directive"][1])["type"] == "rollBackToEmbedded"


def test_multiple_accept_headers_are_combined(client, dist):
    upd = upload_and_register(client, dist)
    admin(client, "activate", {"group": upd["group"]})
    r = client.get("/manifest", headers=[("expo-platform", "android"), ("expo-runtime-version", "1.0.0"),
                                         ("expo-protocol-version", "1"), ("accept", "text/html"),
                                         ("accept", "application/json")])
    assert r.status_code == 200 and r.json()["id"] == upd["platforms"]["android"]["id"]
