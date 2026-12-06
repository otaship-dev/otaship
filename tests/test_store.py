from __future__ import annotations

import json
import os
import threading
import uuid
from collections import Counter

import pytest

from conftest import RUNTIME, admin, check, upload_and_register
from expo_ota_server.storage import LocalStorage, StorageError
from expo_ota_server.store import UpdateStore, rollout_bucket
from expo_ota_server.validation import parse_iso, validate_update_doc


def test_bucket_is_deterministic_and_uniform():
    g = str(uuid.uuid4())
    assert rollout_bucket("device", g) == rollout_bucket("device", g)
    counts = Counter(rollout_bucket(f"device-{i}", g) < 10 for i in range(20000))
    assert 0.08 < counts[True] / 20000 < 0.12
    # buckets are re-drawn per group, so the same devices are not always first
    other = str(uuid.uuid4())
    first = {i for i in range(2000) if rollout_bucket(f"d{i}", g) < 10}
    second = {i for i in range(2000) if rollout_bucket(f"d{i}", other) < 10}
    assert first != second


def test_register_is_idempotent_and_rejects_changed_content(client, dist):
    upd = upload_and_register(client, dist)
    doc = {k: upd[k] for k in ("group", "runtimeVersion", "channel", "message", "expoConfig", "platforms")}
    from conftest import AUTH

    assert client.post("/admin/api/updates", json=doc, headers=AUTH).status_code == 200
    doc["message"] = "changed"
    r = client.post("/admin/api/updates", json=doc, headers=AUTH)
    assert r.status_code == 409


def test_register_rejects_missing_blob_and_reused_update_id(client, dist, dist2):
    from conftest import AUTH
    from expo_ota_server.cli import describe_export

    upd = upload_and_register(client, dist)
    platforms, _ = describe_export(dist2, ["android", "ios"])
    doc = {"group": str(uuid.uuid4()), "runtimeVersion": RUNTIME, "channel": "production", "platforms": platforms}
    r = client.post("/admin/api/updates", json=doc, headers=AUTH)
    assert r.status_code == 400 and "has not been uploaded" in r.json()["error"]

    platforms, _ = describe_export(dist, ["android", "ios"])
    platforms["android"]["id"] = upd["platforms"]["ios"]["id"]
    doc["platforms"] = platforms
    r = client.post("/admin/api/updates", json=doc, headers=AUTH)
    assert r.status_code == 409 and "already used" in r.json()["error"]


def test_created_at_strictly_increases(client, dist, dist2):
    a = upload_and_register(client, dist)
    b = upload_and_register(client, dist2)
    assert parse_iso(b["createdAt"]) > parse_iso(a["createdAt"])


def test_rollback_republishes_with_newer_stamp(client, dist, dist2):
    a = upload_and_register(client, dist)
    admin(client, "activate", {"group": a["group"]})
    b = upload_and_register(client, dist2)
    admin(client, "activate", {"group": b["group"]})
    idx = admin(client, "rollback", {"to": "previous"})["index"]
    new_group = idx["active"]
    assert new_group not in (a["group"], b["group"])
    assert idx["history"][0]["action"] == "rollback"
    assert idx["history"][0]["republish_of"] == a["group"]
    view = client.get(f"/admin/api/channels/{RUNTIME}/production", headers={"authorization": "Bearer " +
                                                                            __import__("conftest").TOKEN}).json()
    newest = view["updates"][0]
    assert newest["group"] == new_group and newest["republishOf"] == a["group"]
    # devices on b get the re-published a (new ids, same assets)
    r = check(client, expo_current_update_id=b["platforms"]["android"]["id"])
    assert r.status_code == 200
    assert b"android bundle v1" not in r.content  # manifest, not bundle
    assert newest["platforms"]["android"] != a["platforms"]["android"]["id"]


def test_rollback_without_previous_fails(client, dist):
    a = upload_and_register(client, dist)
    admin(client, "activate", {"group": a["group"]})
    assert "nothing to roll back" in admin(client, "rollback", {}, status=400)["error"]


def test_expected_active_conflict(client, dist):
    a = upload_and_register(client, dist)
    admin(client, "activate", {"group": a["group"]})
    body = admin(client, "rollback", {"to": "embedded", "expected_active": str(uuid.uuid4())}, status=409)
    assert body["code"] == "conflict" and body["state"]["active"] == a["group"]


def test_staged_rollout_flow(client, dist, dist2):
    a = upload_and_register(client, dist)
    # first publish on a channel cannot be staged against nothing: it activates
    idx = admin(client, "stage", {"group": a["group"], "percent": 10})["index"]
    assert idx["active"] == a["group"] and not idx.get("candidate")

    b = upload_and_register(client, dist2)
    idx = admin(client, "stage", {"group": b["group"], "percent": 30})["index"]
    assert idx["candidate"]["group"] == b["group"] and idx["active"] == a["group"]

    got = Counter()
    for i in range(400):
        r = check(client, eas_client_id=f"device-{i}")
        got["b" if r.content and b["platforms"]["android"]["id"].encode() in r.content else "a"] += 1
    assert 80 < got["b"] < 160
    # no eas-client-id -> always the active update
    assert a["platforms"]["android"]["id"].encode() in check(client).content

    admin(client, "stage", {"group": b["group"], "percent": 20}, status=400)  # lowering is refused
    c = upload_and_register(client, dist)  # same assets, new group
    body = admin(client, "stage", {"group": c["group"], "percent": 5}, status=409)
    assert body["code"] == "rollout_in_progress"

    admin(client, "promote", {"group": str(uuid.uuid4())}, status=409)
    idx = admin(client, "promote", {"group": b["group"]})["index"]
    # c was registered after b, so b is re-published with a newer stamp when promoted
    assert idx["candidate"] is None and idx["history"][0]["republish_of"] == b["group"]


def test_promote_keeps_identity_when_newest(client, dist, dist2):
    a = upload_and_register(client, dist)
    admin(client, "activate", {"group": a["group"]})
    b = upload_and_register(client, dist2)
    admin(client, "stage", {"group": b["group"], "percent": 10})
    idx = admin(client, "promote", {"group": b["group"]})["index"]
    assert idx["active"] == b["group"] and idx["previous"] == a["group"] and idx["candidate"] is None


def test_abort_moves_candidate_devices_back(client, dist, dist2):
    a = upload_and_register(client, dist)
    admin(client, "activate", {"group": a["group"]})
    b = upload_and_register(client, dist2)
    admin(client, "stage", {"group": b["group"], "percent": 50})
    idx = admin(client, "abort", {"group": b["group"]})["index"]
    assert idx["candidate"] is None
    assert idx["active"] != a["group"]  # re-published so it is newer than b
    assert idx["history"][0]["republish_of"] == a["group"]
    r = check(client, eas_client_id="x", expo_current_update_id=b["platforms"]["android"]["id"])
    assert r.status_code == 200


def test_stage_validation(client, dist, dist2):
    a = upload_and_register(client, dist)
    admin(client, "activate", {"group": a["group"]})
    b = upload_and_register(client, dist2)
    for pct in (0, 100, "50", True):
        admin(client, "stage", {"group": b["group"], "percent": pct}, status=400)
    admin(client, "stage", {"group": a["group"], "percent": 10}, status=400)  # not newest
    admin(client, "stage", {"group": str(uuid.uuid4()), "percent": 10}, status=404)
    admin(client, "rollback", {"to": "embedded"})
    admin(client, "stage", {"group": b["group"], "percent": 10}, status=400)  # directive active
    admin(client, "bogus", {}, status=404)


def test_storage_rejects_unsafe_keys(tmp_path):
    s = LocalStorage(tmp_path)
    for key in ("../x", "updates/../../etc", "a//b", "a/./b", "a/b c", ""):
        with pytest.raises(ValueError):
            s.read_json(key)
    for name in ("../x", "x" * 32, "0" * 32 + "/a"):
        with pytest.raises(ValueError):
            s.has_blob(name)
    store = UpdateStore(s)
    assert store.read_index("../x", "production") is None
    assert store.read_update(RUNTIME, "production", "../../index") is None


def test_atomic_write_leaves_no_temp_and_survives_concurrency(tmp_path):
    s = LocalStorage(tmp_path)
    errors = []

    def writer(n: int) -> None:
        try:
            for i in range(50):
                s.write_json("updates/r/c/index.json", {"writer": n, "i": i, "pad": "x" * 2000})
                data = s.read_json("updates/r/c/index.json")
                assert data is not None and set(data) == {"writer", "i", "pad"}
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    leftovers = [p for p in os.listdir(tmp_path / "updates/r/c") if p.endswith(".tmp")]
    assert leftovers == []
    json.loads((tmp_path / "updates/r/c/index.json").read_text())


def test_read_json_returns_copies(tmp_path):
    s = LocalStorage(tmp_path)
    s.write_json("updates/a.json", {"x": [1]})
    s.read_json("updates/a.json")["x"].append(2)
    assert s.read_json("updates/a.json") == {"x": [1]}


def test_corrupt_json_is_an_error_not_missing(tmp_path):
    s = LocalStorage(tmp_path)
    (tmp_path / "updates" / "bad.json").write_text("{not json")
    with pytest.raises(StorageError):
        s.read_json("updates/bad.json")
    (tmp_path / "updates" / "list.json").write_text("[]")
    with pytest.raises(StorageError):
        s.read_json("updates/list.json")
    assert s.read_json("updates/missing.json") is None


def test_unreadable_index_is_never_overwritten(client, dist):
    from conftest import AUTH

    a = upload_and_register(client, dist)
    admin(client, "activate", {"group": a["group"]})
    path = client.app.state.ctx.settings.data_dir / "updates" / RUNTIME / "production" / "index.json"
    path.write_text('{"active": "trunc')
    r = client.post(f"/admin/api/channels/{RUNTIME}/production/activate", json={"group": a["group"]}, headers=AUTH)
    assert r.status_code == 500 and r.json()["code"] == "storage_error"
    r = client.post(f"/admin/api/channels/{RUNTIME}/production/rollback", json={"to": "embedded"}, headers=AUTH)
    assert r.status_code == 500
    assert path.read_text() == '{"active": "trunc'  # untouched
    assert check(client).status_code == 503


def test_reactivating_after_embedded_rollback_is_newer_than_directive(client, dist):
    a = upload_and_register(client, dist)
    admin(client, "activate", {"group": a["group"]})
    idx = admin(client, "rollback", {"to": "embedded"})["index"]
    commit_time = parse_iso(idx["directive"]["commitTime"])
    idx = admin(client, "activate", {"group": a["group"]})["index"]
    assert idx["active"] != a["group"] and idx["history"][0]["republish_of"] == a["group"]
    assert idx["directive"] is None
    r = check(client)
    from conftest import parse_multipart

    manifest = json.loads(parse_multipart(r)["manifest"][1])
    assert parse_iso(manifest["createdAt"]) > commit_time


def test_guard_abort_respects_disabled_auto_rollback(client, dist, dist2):
    a = upload_and_register(client, dist)
    admin(client, "activate", {"group": a["group"]})
    b = upload_and_register(client, dist2)
    admin(client, "stage", {"group": b["group"], "percent": 10, "auto_rollback": False})
    store = client.app.state.ctx.store
    from expo_ota_server.store import Conflict

    with pytest.raises(Conflict):
        store.abort(RUNTIME, "production", b["group"], action="auto_rollback", require_auto_rollback=True)
    assert store.read_index(RUNTIME, "production")["candidate"]["group"] == b["group"]


def test_validate_update_doc_problems():
    assert validate_update_doc([]) == ["update must be a JSON object"]
    problems = validate_update_doc({"group": "x", "runtimeVersion": "", "channel": "UP", "message": 5,
                                    "expoConfig": [], "createdAt": "yesterday", "platforms": {}})
    assert len(problems) == 7
    bad_asset = {"key": "0" * 32, "hash": "a" * 43, "contentType": "image/png", "fileExtension": "png"}
    doc = {"group": str(uuid.uuid4()), "runtimeVersion": "1", "channel": "c", "platforms": {
        "web": {}, "ios": "x",
        "android": {"id": "nope", "launchAsset": {"key": "z"}, "assets": [bad_asset]}}}
    text = " ".join(validate_update_doc(doc))
    for needle in ("unknown platform", "ios: must be an object", "id must be", "launchAsset key", "fileExtension"):
        assert needle in text


def test_created_at_is_strictly_newer_at_millisecond_precision(client, dist, monkeypatch):
    import datetime as dt

    from expo_ota_server import store as store_mod

    a = upload_and_register(client, dist)
    admin(client, "activate", {"group": a["group"]})
    idx = admin(client, "rollback", {"to": "embedded"})["index"]
    t = parse_iso(idx["directive"]["commitTime"])
    # the clock is a few microseconds past the directive, within the same millisecond
    frozen = t + dt.timedelta(microseconds=400)

    class _Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen

    monkeypatch.setattr(store_mod.dt, "datetime", _Clock)
    idx = admin(client, "activate", {"group": a["group"]})["index"]
    doc = client.app.state.ctx.store.read_update(RUNTIME, "production", idx["active"])
    assert parse_iso(doc["createdAt"]) > t


def test_permission_error_is_storage_error(tmp_path, monkeypatch):
    import pathlib as pl

    s = LocalStorage(tmp_path)

    def denied(self, *a, **k):
        raise PermissionError("denied")

    monkeypatch.setattr(pl.Path, "stat", denied)
    with pytest.raises(StorageError):
        s.read_json("updates/x.json")
