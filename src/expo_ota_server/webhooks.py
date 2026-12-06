"""Outgoing webhooks, signed with HMAC-SHA256.

Every request is a JSON POST::

    {"event": "promote", "timestamp": 1700000000, "data": {...}}

with headers

    X-Expo-OTA-Event: promote
    X-Expo-OTA-Timestamp: 1700000000
    X-Expo-OTA-Signature: sha256=<hex hmac of "<timestamp>.<raw body>">

Verify by recomputing the HMAC with the shared secret over ``f"{timestamp}.{body}"``,
comparing in constant time and rejecting old timestamps (replay protection).
Delivery is asynchronous and best-effort (3 attempts with backoff); it never blocks or
fails the admin action that triggered it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import queue
import threading
import time
from collections.abc import Sequence
from typing import Any

import httpx

log = logging.getLogger("expo_ota_server")

EVENTS = ("publish", "activate", "stage", "promote", "abort", "rollback", "rollback_embedded", "auto_rollback")


def sign(secret: str, timestamp: int, body: bytes) -> str:
    mac = hmac.new(secret.encode(), str(timestamp).encode() + b"." + body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


def verify(secret: str, timestamp: str, body: bytes, signature: str, *, tolerance: int = 300,
           now: float | None = None) -> bool:
    """Reference verifier (also handy for receivers written in Python)."""
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs((now if now is not None else time.time()) - ts) > tolerance:
        return False
    return hmac.compare_digest(sign(secret, ts, body), signature)


class WebhookDispatcher:
    def __init__(self, urls: Sequence[str], secret: str, *, timeout: float = 5.0, attempts: int = 3,
                 backoff: float = 1.0, client: httpx.Client | None = None) -> None:
        self.urls = tuple(urls)
        self.secret = secret
        self.timeout = timeout
        self.attempts = attempts
        self.backoff = backoff
        self._client = client
        self._queue: queue.Queue[tuple[str, bytes, int] | None] = queue.Queue(maxsize=1000)
        self._thread: threading.Thread | None = None
        if self.urls and not self.secret:
            raise ValueError("EXPO_OTA_WEBHOOK_SECRET is required when webhook URLs are configured")

    @property
    def enabled(self) -> bool:
        return bool(self.urls)

    def __call__(self, event: str, data: dict[str, Any]) -> None:
        if not self.enabled:
            return
        ts = int(time.time())
        body = json.dumps({"event": event, "timestamp": ts, "data": data}, sort_keys=True).encode()
        self._ensure_thread()
        try:
            self._queue.put_nowait((event, body, ts))
        except queue.Full:
            log.error("webhook queue full; dropping %s event", event)

    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="expo-ota-webhooks", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        client = self._client or httpx.Client(timeout=self.timeout)
        while True:
            item = self._queue.get()
            if item is None:
                self._queue.task_done()
                return
            try:
                self.deliver(client, *item)
            finally:
                self._queue.task_done()

    def deliver(self, client: httpx.Client, event: str, body: bytes, ts: int) -> None:
        headers = {"content-type": "application/json", "user-agent": "expo-ota-server-webhooks",
                   "x-expo-ota-event": event, "x-expo-ota-timestamp": str(ts),
                   "x-expo-ota-signature": sign(self.secret, ts, body)}
        for url in self.urls:
            for attempt in range(1, self.attempts + 1):
                try:
                    resp = client.post(url, content=body, headers=headers)
                    if resp.status_code < 300:
                        break
                    log.warning("webhook %s -> %s: HTTP %s", event, url, resp.status_code)
                except httpx.HTTPError as exc:
                    log.warning("webhook %s -> %s failed: %s", event, url, exc)
                if attempt < self.attempts:
                    time.sleep(self.backoff * attempt)

    def flush(self, timeout: float = 10.0) -> None:
        """Wait until queued deliveries are done (used by tests and on shutdown)."""
        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.01)
