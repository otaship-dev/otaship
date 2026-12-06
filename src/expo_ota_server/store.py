"""Update store: registration, activation, rollback and staged rollouts.

On-disk layout (inside the storage root)::

    blobs/<md5><ext>                                  content-addressed assets
    updates/<runtime>/<channel>/index.json            active / previous / candidate / history
    updates/<runtime>/<channel>/<group>/update.json   one registered update group

Two facts about expo-updates drive most of the logic here:

1. A client never launches an update whose `createdAt` (commit time) is older than the
   one it is running. "Rolling back" to an older group therefore *re-publishes* it: same
   assets, fresh update ids and a `createdAt` strictly newer than anything on the channel.
2. An update id is an identity on the device. Re-using an id for different content would
   give some devices "no update" and others new content, so it is rejected.
"""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import hmac
import json
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any

from .storage import Storage
from .validation import (
    PLATFORMS,
    blob_name,
    iso,
    iso_now,
    parse_iso,
    valid_channel,
    valid_runtime,
    valid_uuid,
    validate_update_doc,
)

log = logging.getLogger("expo_ota_server")

EventHook = Callable[[str, dict[str, Any]], None]


class StoreError(ValueError):
    """A request that cannot be applied (maps to HTTP 400/404/409)."""

    status = 400
    code = "invalid"

    def __init__(self, message: str, *, index: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.index = index


class NotFound(StoreError):
    status = 404
    code = "not_found"


class Conflict(StoreError):
    """State changed under the caller (expected active/candidate no longer matches)."""

    status = 409
    code = "conflict"


class RolloutInProgress(Conflict):
    code = "rollout_in_progress"


def sha256_b64url(data: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")


def new_id() -> str:
    return str(uuid.uuid4())


def rollout_bucket(client_id: str, group: str) -> int:
    """Stable 0..99 bucket per (device, update group): a device never flips mid-rollout."""
    digest = hashlib.sha256(f"{group}:{client_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") % 100


def empty_index() -> dict[str, Any]:
    return {"active": None, "previous": None, "directive": None, "candidate": None, "history": []}


def _key(runtime: str, channel: str, *rest: str) -> str:
    return "/".join(("updates", runtime, channel, *rest))


class UpdateStore:
    def __init__(self, storage: Storage, *, history_max: int = 100, on_event: EventHook | None = None) -> None:
        self.storage = storage
        self.history_max = history_max
        self.on_event = on_event

    # ---- reads ---------------------------------------------------------------
    def read_index(self, runtime: str, channel: str) -> dict[str, Any] | None:
        if not (valid_runtime(runtime) and valid_channel(channel)):
            return None
        return self.storage.read_json(_key(runtime, channel, "index.json"))

    def read_update(self, runtime: str, channel: str, group: str) -> dict[str, Any] | None:
        if not (valid_runtime(runtime) and valid_channel(channel) and valid_uuid(group)):
            return None
        return self.storage.read_json(_key(runtime, channel, group, "update.json"))

    def _groups(self, runtime: str, channel: str) -> list[dict[str, Any]]:
        out = []
        for name in self.storage.list_children(_key(runtime, channel)):
            if valid_uuid(name):
                doc = self.read_update(runtime, channel, name)
                if doc:
                    out.append(doc)
        return out

    def _newest_created_at(self, runtime: str, channel: str, exclude: str = "") -> dt.datetime | None:
        stamps = [parse_iso(d.get("createdAt")) for d in self._groups(runtime, channel) if d["group"] != exclude]
        stamps = [s for s in stamps if s is not None]
        return max(stamps) if stamps else None

    def _is_newest(self, runtime: str, channel: str, doc: dict[str, Any]) -> bool:
        mine = parse_iso(doc.get("createdAt"))
        newest = self._newest_created_at(runtime, channel, exclude=doc["group"])
        return mine is not None and (newest is None or mine > newest)

    # ---- verification --------------------------------------------------------
    def verify_blobs(self, doc: dict[str, Any]) -> list[str]:
        """Every referenced blob must exist and match both its md5 key and sha256 hash."""
        problems: list[str] = []
        digests: dict[str, tuple[str, str] | None] = {}
        for platform, pdata in (doc.get("platforms") or {}).items():
            entries = [(pdata["launchAsset"], True)] + [(a, False) for a in pdata.get("assets", [])]
            for asset, is_launch in entries:
                name = blob_name(asset, is_launch)
                if name not in digests:
                    data = self.storage.read_blob(name)
                    digests[name] = None if data is None else (sha256_b64url(data), hashlib.md5(data).hexdigest())  # noqa: S324
                found = digests[name]
                if found is None:
                    problems.append(f"{platform}: blob {name} has not been uploaded")
                elif not hmac.compare_digest(found[0], asset["hash"]) or found[1] != asset["key"]:
                    problems.append(f"{platform}: blob {name} does not match its key/hash")
        return problems

    def _check_doc(self, doc: dict[str, Any]) -> None:
        problems = validate_update_doc(doc)
        if not problems:
            problems = self.verify_blobs(doc)
        if problems:
            raise StoreError("update rejected: " + "; ".join(problems[:8]))

    # ---- history / events ----------------------------------------------------
    def _history(self, idx: dict[str, Any], action: str, group: str | None, actor: str, reason: str,
                 **extra: Any) -> list[dict[str, Any]]:
        entry = {"at": int(time.time()), "action": action, "group": group,
                 "actor": str(actor)[:60], "reason": str(reason)[:300]}
        entry.update({k: v for k, v in extra.items() if v is not None})
        return ([entry] + list(idx.get("history") or []))[: self.history_max]

    def _emit(self, event: str, payload: dict[str, Any]) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(event, payload)
        except Exception:  # never let a notification break a state change
            log.exception("event hook failed for %s", event)

    # ---- register ------------------------------------------------------------
    def register(self, doc: dict[str, Any], actor: str = "admin") -> dict[str, Any]:
        """Store an update group (assets must already be uploaded). Does not activate it.

        Idempotent: registering an identical document again returns the stored one.
        """
        doc = copy.deepcopy(doc)
        doc.setdefault("platforms", {})
        doc.setdefault("message", "")
        self._check_doc(doc)
        runtime, channel, group = doc["runtimeVersion"], doc["channel"], doc["group"]
        key = _key(runtime, channel, group, "update.json")
        with self.storage.lock(_key(runtime, channel)):
            existing = self.storage.read_json(key)
            if existing is not None:
                if _canonical(existing) != _canonical(doc):
                    raise Conflict(f"group {group} is already registered with different content")
                return existing
            clash = self._platform_id_clash(runtime, channel, doc)
            if clash:
                raise Conflict(clash)
            # createdAt is the commit time on the device; clients only move forward, so the
            # server guarantees a strictly increasing order on the channel from its own clock.
            now = _now_ms()
            newest = self._newest_created_at(runtime, channel, exclude=group)
            if newest is not None and now <= newest:
                now = newest + dt.timedelta(milliseconds=1)
            doc["createdAt"] = iso(now)
            self.storage.write_json(key, doc)
        self._emit("publish", {"runtime": runtime, "channel": channel, "group": group,
                               "message": doc.get("message", ""), "actor": actor})
        return doc

    def _platform_id_clash(self, runtime: str, channel: str, doc: dict[str, Any]) -> str | None:
        def content(p: dict[str, Any]) -> tuple[Any, ...]:
            return (p["launchAsset"]["hash"], tuple(sorted((a["key"], a["hash"]) for a in p.get("assets", []))))

        mine = {plat: (p["id"], content(p)) for plat, p in doc["platforms"].items()}
        for other in self._groups(runtime, channel):
            for plat, op in (other.get("platforms") or {}).items():
                for my_plat, (pid, my_content) in mine.items():
                    if op.get("id") == pid and (plat != my_plat or content(op) != my_content):
                        return f"update id {pid} is already used by group {other['group']}; generate a new id"
        return None

    def _republish(self, src: dict[str, Any], channel: str, reason: str,
                   floor: dt.datetime | None = None) -> dict[str, Any]:
        doc = copy.deepcopy(src)
        doc["group"] = new_id()
        newest = max((t for t in (self._newest_created_at(src["runtimeVersion"], channel), floor) if t),
                     default=None)
        now = _now_ms()
        if newest is not None and now <= newest:
            now = newest + dt.timedelta(milliseconds=1)
        doc["createdAt"] = iso(now)
        doc["republishOf"] = src["group"]
        doc["message"] = f"{reason}: {src.get('message') or src['group'][:8]}"[:300]
        for pdata in doc["platforms"].values():
            pdata["id"] = new_id()
        return doc

    # ---- activation ----------------------------------------------------------
    def activate(self, runtime: str, channel: str, group: str, *, actor: str = "admin", reason: str = "",
                 expected_active: str | None = None, expected_candidate: str | None = None,
                 force_republish: bool = False, action: str = "activate",
                 require_auto_rollback: bool = False) -> dict[str, Any]:
        """Make `group` the active update. Activating an older group re-publishes it."""
        if not (valid_runtime(runtime) and valid_channel(channel) and valid_uuid(group)):
            raise StoreError("invalid runtime, channel or group")
        doc = self.read_update(runtime, channel, group)
        if doc is None:
            raise NotFound(f"group {group} is not registered on {runtime}/{channel}")
        self._check_doc(doc)
        with self.storage.lock(_key(runtime, channel)):
            idx = self.read_index(runtime, channel) or empty_index()
            _expect(idx, expected_active, expected_candidate)
            if require_auto_rollback and not (idx.get("candidate") or {}).get("auto_rollback"):
                raise Conflict("auto-rollback was disabled for this rollout", index=idx)
            candidate = (idx.get("candidate") or {}).get("group")
            if candidate and candidate != group:
                # Activating anything other than the candidate cancels the rollout: devices
                # that already took the candidate must be moved off it, which needs a newer stamp.
                force_republish = True
            previous_active = idx.get("active")
            republish_of = None
            # After rollBackToEmbedded, expo-updates stamps the embedded update with the
            # directive's commitTime, so the next update must be newer than that too.
            directive_time = parse_iso((idx.get("directive") or {}).get("commitTime"))
            stale = directive_time is not None and (parse_iso(doc.get("createdAt")) or directive_time) <= directive_time
            if ((previous_active != group or force_republish) and not self._is_newest(runtime, channel, doc)) or stale:
                doc = self._republish(doc, channel, "republish" if action == "activate" else action,
                                      floor=directive_time)
                self.storage.write_json(_key(runtime, channel, doc["group"], "update.json"), doc)
                republish_of, group = group, doc["group"]
            new_idx = {
                "active": group,
                "previous": previous_active if previous_active != group else idx.get("previous"),
                "directive": None,
                "candidate": None,
                "updated_at": int(time.time()),
                "history": self._history(idx, action, group, actor, reason, republish_of=republish_of),
            }
            self.storage.write_json(_key(runtime, channel, "index.json"), new_idx)
        log.info("%s %s/%s -> %s by %s", action, runtime, channel, group, actor)
        self._emit(action, {"runtime": runtime, "channel": channel, "group": group,
                            "previous": previous_active, "republish_of": republish_of,
                            "actor": actor, "reason": reason})
        return new_idx

    def rollback(self, runtime: str, channel: str, *, actor: str = "admin", reason: str = "",
                 expected_active: str | None = None) -> dict[str, Any]:
        """Roll back to the previously active group (re-published with fresh ids)."""
        idx = self.read_index(runtime, channel)
        if not idx or not idx.get("previous"):
            raise StoreError("nothing to roll back to (no previous update on this channel)")
        return self.activate(runtime, channel, idx["previous"], actor=actor, reason=reason,
                             expected_active=expected_active if expected_active is not None else idx.get("active"),
                             force_republish=True, action="rollback")

    def rollback_to_embedded(self, runtime: str, channel: str, *, actor: str = "admin", reason: str = "",
                             expected_active: str | None = None) -> dict[str, Any]:
        """Tell every device on the channel to return to the update embedded in its build."""
        if not (valid_runtime(runtime) and valid_channel(channel)):
            raise StoreError("invalid runtime or channel")
        with self.storage.lock(_key(runtime, channel)):
            idx = self.read_index(runtime, channel) or empty_index()
            _expect(idx, expected_active, None)
            new_idx = {
                "active": None,
                "previous": idx.get("active") or idx.get("previous"),
                "directive": {"type": "rollBackToEmbedded", "commitTime": iso_now()},
                "candidate": None,
                "updated_at": int(time.time()),
                "history": self._history(idx, "rollback_embedded", None, actor, reason),
            }
            self.storage.write_json(_key(runtime, channel, "index.json"), new_idx)
        log.warning("rollBackToEmbedded %s/%s by %s", runtime, channel, actor)
        self._emit("rollback_embedded", {"runtime": runtime, "channel": channel, "actor": actor, "reason": reason})
        return new_idx

    # ---- staged rollouts -----------------------------------------------------
    def stage(self, runtime: str, channel: str, group: str, percent: int, *, actor: str = "admin",
              reason: str = "", expected_active: str | None = None,
              auto_rollback: bool | None = None) -> dict[str, Any]:
        """Serve `group` to `percent`% of devices (by eas-client-id); the rest keep the active update."""
        if not (valid_runtime(runtime) and valid_channel(channel) and valid_uuid(group)):
            raise StoreError("invalid runtime, channel or group")
        if isinstance(percent, bool) or not isinstance(percent, int) or not 1 <= percent <= 99:
            raise StoreError("percent must be an integer between 1 and 99 (use promote for 100%)")
        doc = self.read_update(runtime, channel, group)
        if doc is None:
            raise NotFound(f"group {group} is not registered on {runtime}/{channel}")
        self._check_doc(doc)
        with self.storage.lock(_key(runtime, channel)):
            if not self._is_newest(runtime, channel, doc):
                raise StoreError("a staged update must be the newest group on the channel")
            idx = self.read_index(runtime, channel) or empty_index()
            _expect(idx, expected_active, None)
            if idx.get("directive"):
                raise StoreError("a rollBackToEmbedded directive is active; activate an update first")
            active = idx.get("active")
            if not active:
                # No fleet on an active update yet: there is nothing to protect, so a staged
                # first publish simply becomes active.
                new_idx = dict(idx, active=group, candidate=None, updated_at=int(time.time()),
                               history=self._history(idx, "activate", group, actor,
                                                     reason or "first update on channel; activated fully"))
                self.storage.write_json(_key(runtime, channel, "index.json"), new_idx)
                event, payload = "activate", {"group": group}
            else:
                if active == group:
                    raise StoreError("this group is already active")
                cur = idx.get("candidate") or {}
                if cur.get("group") and cur["group"] != group:
                    raise RolloutInProgress(f"a rollout of {cur['group']} is in progress; promote or abort it first",
                                            index=idx)
                if cur.get("group") == group and int(cur.get("percent") or 0) > percent:
                    raise StoreError("lowering the rollout percentage is not allowed; abort instead")
                now = int(time.time())
                same = cur.get("group") == group
                new_idx = dict(idx)
                new_idx["candidate"] = {
                    "group": group, "percent": percent, "base_active": active,
                    "started_at": cur.get("started_at") if same else now, "updated_at": now,
                    "auto_rollback": bool(cur.get("auto_rollback")) if auto_rollback is None and same
                    else bool(auto_rollback),
                }
                new_idx["updated_at"] = now
                new_idx["history"] = self._history(idx, "stage", group, actor, reason, percent=percent)
                self.storage.write_json(_key(runtime, channel, "index.json"), new_idx)
                event, payload = "stage", {"group": group, "percent": percent, "base_active": active}
        self._emit(event, dict(payload, runtime=runtime, channel=channel, actor=actor, reason=reason))
        return new_idx

    def promote(self, runtime: str, channel: str, group: str, *, actor: str = "admin",
                reason: str = "") -> dict[str, Any]:
        idx = self.read_index(runtime, channel) or {}
        cand = idx.get("candidate") or {}
        if cand.get("group") != group:
            raise Conflict(f"{group} is not the current rollout candidate", index=idx)
        return self.activate(runtime, channel, group, actor=actor, reason=reason or "promote to 100%",
                             expected_active=cand.get("base_active"), expected_candidate=group, action="promote")

    def abort(self, runtime: str, channel: str, group: str, *, actor: str = "admin", reason: str = "",
              action: str = "abort", require_auto_rollback: bool = False) -> dict[str, Any]:
        """Cancel a rollout: re-publish the active group with a newer stamp so devices on the candidate return."""
        idx = self.read_index(runtime, channel) or {}
        cand = idx.get("candidate") or {}
        if cand.get("group") != group:
            raise Conflict(f"{group} is not the current rollout candidate", index=idx)
        active = idx.get("active")
        if not active:
            raise StoreError("there is no active update to return to")
        return self.activate(runtime, channel, active, actor=actor, reason=reason or f"abort rollout of {group}",
                             expected_active=active, expected_candidate=group, force_republish=True,
                             action=action, require_auto_rollback=require_auto_rollback)

    # ---- serving -------------------------------------------------------------
    @staticmethod
    def pick_group(idx: dict[str, Any], client_id: str) -> str | None:
        """Group to serve to this device: the candidate for its bucket, otherwise the active group.

        Devices without an eas-client-id always get the active group (fail closed).
        """
        cand = idx.get("candidate") or {}
        group = cand.get("group")
        try:
            percent = int(cand.get("percent") or 0)
        except (TypeError, ValueError):
            percent = 0
        cid = (client_id or "").strip()[:128]
        if (group and valid_uuid(group) and cid and 0 < percent < 100
                and cand.get("base_active") == idx.get("active")
                and rollout_bucket(cid, group) < percent):
            return group
        return idx.get("active")

    # ---- listing -------------------------------------------------------------
    def channels(self) -> list[tuple[str, str]]:
        out = []
        for runtime in self.storage.list_children("updates"):
            if not valid_runtime(runtime):
                continue
            for channel in self.storage.list_children(f"updates/{runtime}"):
                if valid_channel(channel):
                    out.append((runtime, channel))
        return out

    def channel_view(self, runtime: str, channel: str, *, history: int = 20) -> dict[str, Any]:
        idx = self.read_index(runtime, channel) or empty_index()
        groups = sorted(self._groups(runtime, channel), key=lambda d: d.get("createdAt") or "", reverse=True)
        return {
            "runtime": runtime, "channel": channel,
            "active": idx.get("active"), "previous": idx.get("previous"),
            "candidate": idx.get("candidate"), "directive": idx.get("directive"),
            "updated_at": idx.get("updated_at"),
            "history": (idx.get("history") or [])[:history],
            "updates": [{
                "group": d["group"], "createdAt": d.get("createdAt"), "message": d.get("message") or "",
                "platforms": {p: v["id"] for p, v in sorted(d["platforms"].items())},
                "republishOf": d.get("republishOf"), "git": d.get("git"),
            } for d in groups],
        }


def _now_ms() -> dt.datetime:
    """Current time truncated to the millisecond precision of createdAt (so comparisons match the wire)."""
    now = dt.datetime.now(dt.timezone.utc)
    return now.replace(microsecond=now.microsecond // 1000 * 1000)


def _expect(idx: dict[str, Any], expected_active: str | None, expected_candidate: str | None) -> None:
    if expected_active is not None and (idx.get("active") or "") != expected_active:
        raise Conflict("the active update changed; refresh and retry", index=idx)
    if expected_candidate is not None and (idx.get("candidate") or {}).get("group") != expected_candidate:
        raise Conflict("the rollout candidate changed; refresh and retry", index=idx)


def _canonical(doc: dict[str, Any]) -> str:
    return json.dumps({k: v for k, v in doc.items() if k != "createdAt"}, sort_keys=True)


__all__ = ["PLATFORMS", "Conflict", "NotFound", "RolloutInProgress", "StoreError", "UpdateStore",
           "empty_index", "new_id", "rollout_bucket", "sha256_b64url"]
