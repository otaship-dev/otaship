from __future__ import annotations

import hashlib
import re

from conftest import AUTH, RUNTIME, TOKEN, admin, upload_and_register
from expo_ota_server.cli import _sha256_b64url

BLOB = b"some asset bytes"
NAME = hashlib.md5(BLOB).hexdigest() + ".png"


def test_admin_auth(client, make_client):
    for headers in ({}, {"authorization": "Bearer wrong"}, {"authorization": f"Basic {TOKEN}"},
                    {"authorization": f"Bearer {TOKEN}x"}):
        assert client.get("/admin/api/channels", headers=headers).status_code == 401
        assert client.put(f"/admin/api/blobs/{NAME}", content=BLOB, headers=headers).status_code == 401
    weak = make_client(admin_token="short")
    r = weak.get("/admin/api/channels", headers={"authorization": "Bearer short"})
    assert r.status_code == 503


def test_blob_upload_verifies_content(client):
    r = client.put(f"/admin/api/blobs/{NAME}", content=b"other bytes", headers=AUTH)
    assert r.status_code == 400 and "md5" in r.json()["error"]
    r = client.put(f"/admin/api/blobs/{NAME}", params={"sha256": "A" * 43}, content=BLOB, headers=AUTH)
    assert r.status_code == 400 and "sha256" in r.json()["error"]
    r = client.put(f"/admin/api/blobs/{NAME}", params={"sha256": _sha256_b64url(BLOB)}, content=BLOB, headers=AUTH)
    assert r.json()["status"] == "stored"
    assert client.put(f"/admin/api/blobs/{NAME}", content=BLOB, headers=AUTH).json()["status"] == "exists"
    assert client.get(f"/assets/{NAME}").content == BLOB
    r = client.post("/admin/api/blobs/missing", json={"names": [NAME, "0" * 32 + ".js"]}, headers=AUTH)
    assert r.json()["missing"] == ["0" * 32 + ".js"]
    r = client.post("/admin/api/blobs/missing", json={"names": ["../etc/passwd"]}, headers=AUTH)
    assert r.status_code == 400
    assert client.put("/admin/api/blobs/..%2Fx", content=BLOB, headers=AUTH).status_code in (400, 404)
    # no temp files left behind
    tmp = client.app.state.ctx.settings.data_dir / "tmp"
    assert list(tmp.iterdir()) == []


def test_blob_size_limit(make_client):
    client = make_client(max_blob_bytes=8)
    r = client.put(f"/admin/api/blobs/{NAME}", content=BLOB, headers=AUTH)
    assert r.status_code == 413


def test_bad_json_bodies(client):
    r = client.post("/admin/api/updates", content=b"{nope", headers=AUTH)
    assert r.status_code == 400
    r = client.post("/admin/api/updates", json=[1], headers=AUTH)
    assert r.status_code == 400
    r = client.post(f"/admin/api/channels/{RUNTIME}/production/activate", json={"group": 5}, headers=AUTH)
    assert r.status_code == 400
    r = client.post(f"/admin/api/channels/{RUNTIME}/BAD!/activate", json={}, headers=AUTH)
    assert r.status_code == 400


def test_channel_listing(client, dist):
    upd = upload_and_register(client, dist, message="first")
    admin(client, "activate", {"group": upd["group"]})
    channels = client.get("/admin/api/channels", headers=AUTH).json()["channels"]
    assert channels[0]["active"] == upd["group"]
    assert channels[0]["updates"][0]["message"] == "first"


# ---- dashboard -------------------------------------------------------------------------
def _login(client) -> str:
    r = client.post("/admin/login", data={"token": TOKEN}, follow_redirects=False)
    assert r.status_code == 303 and "expo_ota_session" in r.headers["set-cookie"]
    assert "HttpOnly" in r.headers["set-cookie"] and "SameSite=strict" in r.headers["set-cookie"]
    page = client.get("/admin").text
    return re.search(r'name="csrf" value="([0-9a-f]+)"', page).group(1)


def test_dashboard_requires_login(client):
    page = client.get("/admin")
    assert "Admin token" in page.text and "Sign out" not in page.text
    assert page.headers["x-frame-options"] == "DENY"
    assert "default-src 'none'" in page.headers["content-security-policy"]
    r = client.post("/admin/login", data={"token": "wrong"}, follow_redirects=False)
    assert r.headers["location"] == "/admin?e=1" and "set-cookie" not in r.headers
    assert client.post("/admin/action", data={"action": "promote"}).status_code == 403
    client.cookies.set("expo_ota_session", "9999999999.aa.bb", path="/admin")
    assert "Admin token" in client.get("/admin").text


def test_dashboard_disabled_without_token(make_client):
    assert "dashboard is disabled" in make_client(admin_token="").get("/admin").text


def test_dashboard_actions_need_csrf_and_same_origin(client, dist, dist2):
    a = upload_and_register(client, dist, message="<script>alert(1)</script>")
    admin(client, "activate", {"group": a["group"]})
    b = upload_and_register(client, dist2)
    csrf = _login(client)
    page = client.get("/admin").text
    assert "<script>alert(1)" not in page and "&lt;script&gt;" in page
    assert "Start rollout" in page

    form = {"action": "stage", "runtime": RUNTIME, "channel": "production", "group": b["group"],
            "percent": "10", "auto_rollback": "on"}
    assert client.post("/admin/action", data={**form, "csrf": "0" * 64}).status_code == 403
    r = client.post("/admin/action", data={**form, "csrf": csrf}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/admin/action", data={**form, "csrf": csrf}, follow_redirects=False)
    assert r.status_code == 303 and "msg=done" in r.headers["location"]
    view = client.get(f"/admin/api/channels/{RUNTIME}/production", headers=AUTH).json()
    assert view["candidate"]["group"] == b["group"] and view["candidate"]["auto_rollback"] is True
    assert view["candidate_health"]["served"] == 0

    page = client.get("/admin").text
    assert "Promote to 100%" in page and "Abort rollout" in page and "Raise to 25%" in page
    r = client.post("/admin/action", data={"action": "promote", "runtime": RUNTIME, "channel": "production",
                                           "group": b["group"], "csrf": csrf}, follow_redirects=False)
    assert "msg=done" in r.headers["location"]
    r = client.post("/admin/action", data={"action": "promote", "runtime": RUNTIME, "channel": "production",
                                           "group": b["group"], "csrf": csrf}, follow_redirects=False)
    assert "msg=error" in r.headers["location"]
    assert "History" in client.get("/admin").text

    r = client.post("/admin/logout", follow_redirects=False)
    assert r.status_code == 303
    client.cookies.clear()
    assert "Admin token" in client.get("/admin").text


def test_dashboard_empty_state(client):
    _login(client)
    assert "No updates published yet" in client.get("/admin").text


def test_unauthenticated_bodies_are_bounded(client):
    def chunks():
        for _ in range(100):
            yield b"x" * 1024

    assert client.post("/health", content=chunks()).status_code == 413  # no Content-Length
    r = client.post("/admin/login", content=b"token=" + b"a" * 100_000,
                    headers={"content-type": "application/x-www-form-urlencoded"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin?e=1"
    r = client.post("/admin/login", content=b"token=" + TOKEN.encode(), headers={"content-type": "text/plain"},
                    follow_redirects=False)
    assert r.headers["location"] == "/admin?e=1"
    r = client.post("/admin/api/updates", content=chunks(), headers={**AUTH})
    assert r.status_code == 400  # streamed fine, then rejected as invalid JSON


def test_too_many_form_fields_is_not_a_server_error(client):
    body = "&".join(f"f{i}=x" for i in range(60)) + f"&token={TOKEN}"
    r = client.post("/admin/login", content=body.encode(),
                    headers={"content-type": "application/x-www-form-urlencoded"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin?e=1"
