from __future__ import annotations

import email
import email.policy
import json
import pathlib
import re
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from expo_ota_server.app import create_app
from expo_ota_server.cli import _sha256_b64url, describe_export
from expo_ota_server.config import AutoRollbackSettings, Settings
from expo_ota_server.protocol import generate_signing_material

TOKEN = "test-admin-token-0123456789abcdef"
AUTH = {"authorization": f"Bearer {TOKEN}"}
RUNTIME = "1.0.0"


def make_dist(path: pathlib.Path, seed: str) -> pathlib.Path:
    """A minimal `npx expo export` output directory."""
    (path / "_expo/static/js/android").mkdir(parents=True, exist_ok=True)
    (path / "_expo/static/js/ios").mkdir(parents=True, exist_ok=True)
    (path / "assets").mkdir(parents=True, exist_ok=True)
    (path / "_expo/static/js/android/index-a.hbc").write_bytes(f"android bundle {seed}".encode())
    (path / "_expo/static/js/ios/index-i.hbc").write_bytes(f"ios bundle {seed}".encode())
    (path / "assets/aaa").write_bytes(b"\x89PNG shared image")
    (path / "assets/bbb").write_bytes(f"font {seed}".encode())
    meta = {"version": 0, "bundler": "metro", "fileMetadata": {
        "android": {"bundle": "_expo/static/js/android/index-a.hbc",
                    "assets": [{"path": "assets/aaa", "ext": "png"}, {"path": "assets/bbb", "ext": "ttf"}]},
        "ios": {"bundle": "_expo/static/js/ios/index-i.hbc", "assets": [{"path": "assets/aaa", "ext": "png"}]},
    }}
    (path / "metadata.json").write_text(json.dumps(meta))
    return path


def upload_and_register(client: TestClient, dist: pathlib.Path, *, runtime: str = RUNTIME,
                        channel: str = "production", message: str = "") -> dict[str, Any]:
    platforms, blobs = describe_export(dist, ["android", "ios"])
    for name, path in blobs.items():
        data = path.read_bytes()
        r = client.put(f"/admin/api/blobs/{name}", params={"sha256": _sha256_b64url(data)}, content=data, headers=AUTH)
        assert r.status_code == 200, r.text
    doc = {"group": str(uuid.uuid4()), "runtimeVersion": runtime, "channel": channel, "message": message,
           "expoConfig": {"name": "demo", "slug": "demo"}, "platforms": platforms}
    r = client.post("/admin/api/updates", json=doc, headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()["update"]


def admin(client: TestClient, action: str, body: dict[str, Any], *, runtime: str = RUNTIME,
          channel: str = "production", status: int = 200) -> dict[str, Any]:
    r = client.post(f"/admin/api/channels/{runtime}/{channel}/{action}", json=body, headers=AUTH)
    assert r.status_code == status, r.text
    return r.json()


def check(client: TestClient, *, platform: str = "android", runtime: str = RUNTIME, channel: str | None = "production",
          proto: int = 1, **headers: str) -> Any:
    h = {"expo-platform": platform, "expo-runtime-version": runtime, "expo-protocol-version": str(proto)}
    if channel is not None:
        h["expo-channel-name"] = channel
    h.update({k.replace("_", "-"): v for k, v in headers.items()})
    return client.get("/manifest", headers=h)


def parse_multipart(resp: Any) -> dict[str, tuple[dict[str, str], bytes]]:
    ctype = resp.headers["content-type"]
    assert ctype.startswith("multipart/mixed; boundary=")
    msg = email.message_from_bytes(b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + resp.content,
                                   policy=email.policy.HTTP)
    parts = {}
    for part in msg.iter_parts():
        name = re.search(r'name="([^"]+)"', part["Content-Disposition"]).group(1)
        parts[name] = (dict(part.items()), part.get_payload(decode=True))
    return parts


@pytest.fixture(scope="session")
def signing(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    private, public, cert = generate_signing_material()
    d = tmp_path_factory.mktemp("keys")
    (d / "private.pem").write_bytes(private)
    return {"key_path": str(d / "private.pem"), "public": public, "cert": cert}


@pytest.fixture
def make_client(tmp_path: pathlib.Path):
    def _make(**overrides: Any) -> TestClient:
        kwargs = {"admin_token": TOKEN, "public_url": "https://ota.test", "secure_cookies": False, **overrides}
        settings = Settings(data_dir=tmp_path / "data", **kwargs)
        return TestClient(create_app(settings))
    return _make


@pytest.fixture
def client(make_client) -> TestClient:
    return make_client()


@pytest.fixture
def guarded_client(make_client) -> TestClient:
    return make_client(auto_rollback=AutoRollbackSettings(enabled=True, min_devices=5, min_ratio=0.5,
                                                          grace_seconds=0, min_gap_seconds=0))


@pytest.fixture
def dist(tmp_path: pathlib.Path) -> pathlib.Path:
    return make_dist(tmp_path / "dist1", "v1")


@pytest.fixture
def dist2(tmp_path: pathlib.Path) -> pathlib.Path:
    return make_dist(tmp_path / "dist2", "v2")
