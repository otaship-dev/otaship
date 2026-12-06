"""Device telemetry for adoption numbers and the auto-rollback guard (SQLite, stdlib only).

Privacy: raw `eas-client-id` values are never stored. Each device is identified by
`client_marker(cid)`, an HMAC with a per-server secret.

What is recorded:

* ``served``     - device D was sent the manifest for update id U (first time only).
* ``confirmed``  - device D is known to have launched U, either because a later update
  check reported U as its running update (implicit; needs no app code) or because the
  app called ``POST /health`` (explicit).
* ``seen``       - the update each device last reported running (adoption).

Telemetry is best-effort: errors are logged and never fail an update check.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import pathlib
import sqlite3
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass

log = logging.getLogger("expo_ota_server")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS served (
    update_id TEXT NOT NULL, grp TEXT NOT NULL, client TEXT NOT NULL, ts INTEGER NOT NULL,
    PRIMARY KEY (update_id, client)
);
CREATE TABLE IF NOT EXISTS confirmed (
    update_id TEXT NOT NULL, client TEXT NOT NULL, ts INTEGER NOT NULL, source TEXT NOT NULL,
    PRIMARY KEY (update_id, client, source)
);
CREATE TABLE IF NOT EXISTS seen (
    client TEXT NOT NULL, runtime TEXT NOT NULL, channel TEXT NOT NULL, platform TEXT NOT NULL,
    update_id TEXT NOT NULL, ts INTEGER NOT NULL,
    PRIMARY KEY (client, runtime, channel, platform)
);
CREATE INDEX IF NOT EXISTS seen_update ON seen (update_id);
"""

_Q_SERVED = "SELECT COUNT(*) FROM served WHERE update_id = ?"
_Q_HEALTH = (
    "SELECT COUNT(*), COALESCE(SUM(ok), 0) FROM ("
    " SELECT EXISTS (SELECT 1 FROM confirmed c WHERE c.update_id = s.update_id AND c.client = s.client"
    "   AND (c.source = 'app' OR c.ts >= s.ts + ?)) AS ok,"
    " EXISTS (SELECT 1 FROM seen v WHERE v.client = s.client AND v.ts >= s.ts + ?) AS obs"
    " FROM served s WHERE s.update_id = ? AND s.ts <= ?"
    ") WHERE ok OR obs"
)
_Q_ADOPTION = "SELECT client FROM seen WHERE update_id = ? AND ts >= ?"


@dataclass(frozen=True)
class HealthStats:
    served: int
    matured: int
    confirmed: int

    @property
    def ratio(self) -> float | None:
        return None if self.matured == 0 else self.confirmed / self.matured


class Telemetry:
    def __init__(self, db_path: pathlib.Path, secret: bytes) -> None:
        self.db_path = db_path
        self._secret = secret
        self._local = threading.local()
        self._conn().executescript(_SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=5, isolation_level=None)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = conn
        return conn

    def client_marker(self, client_id: str) -> str:
        cid = (client_id or "").strip()[:128]
        if not cid:
            return ""
        return hmac.new(self._secret, cid.encode(), hashlib.sha256).hexdigest()[:32]

    # ---- writes (request path; never raise) ---------------------------------
    def record_check(self, *, client: str, runtime: str, channel: str, platform: str, current: str,
                     now: int | None = None) -> None:
        if not client or not current:
            return
        now = int(now if now is not None else time.time())
        try:
            conn = self._conn()
            conn.execute(
                "INSERT INTO seen VALUES (?,?,?,?,?,?) ON CONFLICT (client, runtime, channel, platform) "
                "DO UPDATE SET update_id = excluded.update_id, ts = excluded.ts",
                (client, runtime, channel, platform, current[:64], now))
            conn.execute(
                "INSERT INTO confirmed VALUES (?,?,?,'check') ON CONFLICT (update_id, client, source) "
                "DO UPDATE SET ts = excluded.ts", (current[:64], client, now))
        except sqlite3.Error:
            log.warning("telemetry: record_check failed", exc_info=True)

    def record_served(self, *, client: str, update_id: str, group: str, now: int | None = None) -> None:
        if not client:
            return
        now = int(now if now is not None else time.time())
        try:
            self._conn().execute("INSERT OR IGNORE INTO served VALUES (?,?,?,?)", (update_id, group, client, now))
        except sqlite3.Error:
            log.warning("telemetry: record_served failed", exc_info=True)

    def record_confirmation(self, *, client: str, update_id: str, now: int | None = None) -> bool:
        """Explicit launch confirmation from the app. Only counts for devices we served."""
        now = int(now if now is not None else time.time())
        try:
            conn = self._conn()
            row = conn.execute("SELECT 1 FROM served WHERE update_id = ? AND client = ?",
                               (update_id, client)).fetchone()
            if row is None:
                return False
            conn.execute("INSERT OR IGNORE INTO confirmed VALUES (?,?,?,'app')", (update_id, client, now))
            return True
        except sqlite3.Error:
            log.warning("telemetry: record_confirmation failed", exc_info=True)
            return False

    # ---- reads ---------------------------------------------------------------
    def health(self, update_ids: Iterable[str], *, grace_seconds: int, min_gap_seconds: int,
               now: int | None = None) -> HealthStats:
        """Served / matured / confirmed device counts summed over the update ids of one group.

        A served device "matures" `grace_seconds` after the serve. It counts as confirmed if
        the app called POST /health, or if a later check (at least `min_gap_seconds` after the
        serve) reported the update as running.
        """
        now = int(now if now is not None else time.time())
        served = matured = confirmed = 0
        conn = self._conn()
        for uid in {u for u in update_ids if u}:
            served += int(conn.execute(_Q_SERVED, (uid,)).fetchone()[0])
            m, c = conn.execute(_Q_HEALTH, (min_gap_seconds, min_gap_seconds, uid, now - grace_seconds)).fetchone()
            matured += int(m)
            confirmed += int(c)
        return HealthStats(served, matured, confirmed)

    def adoption(self, update_ids: Iterable[str], *, since_seconds: int = 30 * 86400,
                 now: int | None = None) -> int:
        """Unique devices whose most recent check reported one of these update ids as running."""
        now = int(now if now is not None else time.time())
        conn = self._conn()
        clients: set[str] = set()
        for uid in {u for u in update_ids if u}:
            clients.update(r[0] for r in conn.execute(_Q_ADOPTION, (uid, now - since_seconds)))
        return len(clients)
