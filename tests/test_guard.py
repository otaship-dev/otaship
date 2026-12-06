from __future__ import annotations

import time

from conftest import AUTH, RUNTIME, admin, check, upload_and_register
from expo_ota_server.telemetry import Telemetry


def _staged(client, dist, dist2, **extra):
    a = upload_and_register(client, dist)
    admin(client, "activate", {"group": a["group"]})
    b = upload_and_register(client, dist2)
    admin(client, "stage", {"group": b["group"], "percent": 50, **extra})
    return a, b


def _devices_on_candidate(client, b, n):
    """Device ids whose bucket puts them on the candidate; each is served the manifest once."""
    out = []
    i = 0
    while len(out) < n:
        cid = f"dev-{i}"
        i += 1
        r = check(client, eas_client_id=cid)
        if r.status_code == 200 and b["platforms"]["android"]["id"].encode() in r.content:
            out.append(cid)
    return out


def test_healthy_rollout_is_not_aborted(guarded_client, dist, dist2):
    client = guarded_client
    a, b = _staged(client, dist, dist2)
    for cid in _devices_on_candidate(client, b, 6):
        check(client, eas_client_id=cid, expo_current_update_id=b["platforms"]["android"]["id"])
    ctx = client.app.state.ctx
    assert ctx.guard.evaluate(RUNTIME, "production") is None
    view = client.get(f"/admin/api/channels/{RUNTIME}/production", headers=AUTH).json()
    assert view["candidate"]["group"] == b["group"]
    assert view["candidate_health"] == {"served": 6, "observed": 6, "confirmed": 6, "ratio": 1.0}


def test_crashing_rollout_is_auto_aborted(guarded_client, dist, dist2):
    client = guarded_client
    a, b = _staged(client, dist, dist2)
    devices = _devices_on_candidate(client, b, 6)
    # expo-updates fell back to the previous update after a failed launch
    for cid in devices:
        check(client, eas_client_id=cid, expo_current_update_id=a["platforms"]["android"]["id"])
    ctx = client.app.state.ctx
    ctx.guard._last.clear()
    check(client, eas_client_id="trigger")  # evaluation runs from the request path
    view = client.get(f"/admin/api/channels/{RUNTIME}/production", headers=AUTH).json()
    assert view["candidate"] is None
    entry = view["history"][0]
    assert entry["action"] == "auto_rollback" and entry["actor"] == "auto-rollback"
    assert "0/6" in entry["reason"]
    assert view["active"] != a["group"] and entry["republish_of"] == a["group"]


def test_guard_ignores_rollouts_without_opt_in(guarded_client, dist, dist2):
    client = guarded_client
    a, b = _staged(client, dist, dist2, auto_rollback=False)
    for cid in _devices_on_candidate(client, b, 6):
        check(client, eas_client_id=cid, expo_current_update_id=a["platforms"]["android"]["id"])
    assert client.app.state.ctx.guard.evaluate(RUNTIME, "production") is None


def test_not_enough_devices_means_no_decision(guarded_client, dist, dist2):
    client = guarded_client
    a, b = _staged(client, dist, dist2)
    for cid in _devices_on_candidate(client, b, 3):
        check(client, eas_client_id=cid, expo_current_update_id=a["platforms"]["android"]["id"])
    assert client.app.state.ctx.guard.evaluate(RUNTIME, "production") is None


def test_explicit_health_confirmation(guarded_client, dist, dist2):
    client = guarded_client
    a, b = _staged(client, dist, dist2)
    ctx = client.app.state.ctx
    devices = _devices_on_candidate(client, b, 5)
    uid = b["platforms"]["android"]["id"]
    for cid in devices:
        token = ctx.telemetry.client_marker(cid)
        assert client.post("/health", json={"updateId": uid, "token": token}).status_code == 204
    stats = ctx.guard.candidate_health(RUNTIME, "production")
    assert (stats.matured, stats.confirmed) == (5, 5)
    # garbage and unknown devices are ignored, never an error
    for body in (b"{", b"[]", b'{"updateId": "x", "token": "y"}'):
        assert client.post("/health", content=body).status_code in (204, 400)
    assert client.post("/health", json={"updateId": uid, "token": "f" * 32}).status_code == 204
    assert client.post("/health", content=b"x" * 5000).status_code == 413
    assert ctx.guard.candidate_health(RUNTIME, "production").confirmed == 5


def test_telemetry_grace_and_gap(tmp_path):
    t = Telemetry(tmp_path / "t.db", b"s" * 32)
    now = int(time.time())
    t.record_served(client="c1", update_id="u", group="g", now=now - 100)
    t.record_check(client="c1", runtime="1", channel="p", platform="android", current="u", now=now - 90)
    stats = t.health(["u"], grace_seconds=0, min_gap_seconds=30, now=now)
    assert (stats.served, stats.matured, stats.confirmed) == (1, 0, 0)  # check came too soon to count
    t.record_check(client="c1", runtime="1", channel="p", platform="android", current="u", now=now - 10)
    assert t.health(["u"], grace_seconds=0, min_gap_seconds=30, now=now).confirmed == 1
    assert t.health(["u"], grace_seconds=3600, min_gap_seconds=30, now=now).matured == 0  # not matured yet
    assert t.adoption(["u"], now=now) == 1
    assert t.health([], grace_seconds=0, min_gap_seconds=0).ratio is None
    assert t.client_marker("") == "" and t.client_marker("abc") == t.client_marker("abc")
    assert not t.record_confirmation(client="nobody", update_id="u")
