"""Auto-rollback guard: aborts a staged rollout whose launch-confirmation ratio is too low.

How a launch is confirmed (see telemetry.py):

* implicitly, when a device that was served the candidate later checks for updates and
  reports the candidate as its running update (works with no app code), or
* explicitly, when the app calls ``POST /health`` after it started successfully.

If expo-updates fails to launch a downloaded update it falls back to the previous one,
and the device's next check reports the old id: the device is "observed" but not
"confirmed". When enough devices have been observed (``min_devices``) and the confirmed
share drops below ``min_ratio``, the rollout is aborted exactly like a manual abort
(the base update is re-published so devices that took the candidate move back).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from .config import AutoRollbackSettings
from .store import Conflict, StoreError, UpdateStore
from .telemetry import HealthStats, Telemetry

log = logging.getLogger("expo_ota_server")


class RolloutGuard:
    def __init__(self, store: UpdateStore, telemetry: Telemetry, settings: AutoRollbackSettings,
                 *, interval_seconds: float = 30.0) -> None:
        self.store = store
        self.telemetry = telemetry
        self.settings = settings
        self.interval_seconds = interval_seconds
        self._last: dict[tuple[str, str], float] = {}
        self._lock = threading.Lock()

    def candidate_health(self, runtime: str, channel: str, idx: dict[str, Any] | None = None) -> HealthStats | None:
        idx = idx if idx is not None else self.store.read_index(runtime, channel)
        cand = (idx or {}).get("candidate") or {}
        if not cand.get("group"):
            return None
        return self.group_health(runtime, channel, cand["group"])

    def group_health(self, runtime: str, channel: str, group: str) -> HealthStats:
        doc = self.store.read_update(runtime, channel, group) or {}
        ids = [p.get("id", "") for p in (doc.get("platforms") or {}).values()]
        return self.telemetry.health(ids, grace_seconds=self.settings.grace_seconds,
                                     min_gap_seconds=self.settings.min_gap_seconds)

    def maybe_evaluate(self, runtime: str, channel: str) -> None:
        """Throttled evaluation, cheap enough to call from the request path."""
        key = (runtime, channel)
        now = time.monotonic()
        with self._lock:
            if now - self._last.get(key, -1e18) < self.interval_seconds:
                return
            self._last[key] = now
        try:
            self.evaluate(runtime, channel)
        except Exception:  # the guard must never break update checks
            log.exception("auto-rollback evaluation failed for %s/%s", runtime, channel)

    def evaluate(self, runtime: str, channel: str) -> dict[str, Any] | None:
        """Abort the candidate if it is unhealthy. Returns the new index when it aborted."""
        idx = self.store.read_index(runtime, channel)
        cand = (idx or {}).get("candidate") or {}
        if not cand.get("group") or not cand.get("auto_rollback"):
            return None
        stats = self.group_health(runtime, channel, cand["group"])
        ratio = stats.ratio
        if stats.matured < self.settings.min_devices or ratio is None or ratio >= self.settings.min_ratio:
            return None
        reason = (f"auto-rollback: {stats.confirmed}/{stats.matured} observed devices confirmed a launch "
                  f"({ratio:.0%} < {self.settings.min_ratio:.0%})")
        log.warning("%s/%s %s", runtime, channel, reason)
        try:
            return self.store.abort(runtime, channel, cand["group"], actor="auto-rollback", reason=reason,
                                    action="auto_rollback", require_auto_rollback=True)
        except Conflict:
            return None  # promoted/aborted concurrently: nothing to do
        except StoreError:
            log.exception("auto-rollback could not abort %s on %s/%s", cand["group"], runtime, channel)
            return None
