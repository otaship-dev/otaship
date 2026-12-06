from __future__ import annotations

import json

import httpx
import pytest

from conftest import admin, upload_and_register
from expo_ota_server.webhooks import WebhookDispatcher, sign, verify

SECRET = "webhook-secret"


def test_sign_and_verify():
    body = b'{"a":1}'
    sig = sign(SECRET, 1000, body)
    assert verify(SECRET, "1000", body, sig, now=1100)
    assert not verify(SECRET, "1000", body + b" ", sig, now=1100)
    assert not verify("other", "1000", body, sig, now=1100)
    assert not verify(SECRET, "1000", body, sig, now=5000)  # replay window
    assert not verify(SECRET, "abc", body, sig)


def test_requires_secret():
    with pytest.raises(ValueError):
        WebhookDispatcher(["https://hooks.test/x"], "")
    assert not WebhookDispatcher([], "").enabled


def test_events_are_delivered_signed(make_client, dist, dist2):
    received = []

    def handler(request: httpx.Request) -> httpx.Response:
        received.append(request)
        return httpx.Response(500 if len(received) == 1 else 200)  # first attempt fails -> retried

    client = make_client(webhook_urls=("https://hooks.test/ota",), webhook_secret=SECRET)
    hooks = client.app.state.ctx.webhooks
    hooks._client = httpx.Client(transport=httpx.MockTransport(handler))
    hooks.backoff = 0

    a = upload_and_register(client, dist)
    admin(client, "activate", {"group": a["group"]})
    b = upload_and_register(client, dist2)
    admin(client, "stage", {"group": b["group"], "percent": 10})
    admin(client, "abort", {"group": b["group"]})
    admin(client, "rollback", {"to": "embedded"})
    hooks.flush()

    events = []
    for req in received[1:]:
        assert verify(SECRET, req.headers["x-expo-ota-timestamp"], req.content, req.headers["x-expo-ota-signature"])
        payload = json.loads(req.content)
        assert payload["event"] == req.headers["x-expo-ota-event"]
        events.append(payload["event"])
    assert events == ["publish", "activate", "publish", "stage", "abort", "rollback_embedded"]
    assert json.loads(received[-1].content)["data"]["channel"] == "production"


def test_delivery_errors_are_swallowed():
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    transport = httpx.MockTransport(boom)
    hooks = WebhookDispatcher(["https://hooks.test/x"], SECRET, client=httpx.Client(transport=transport),
                              attempts=2, backoff=0)
    hooks("publish", {"x": 1})
    hooks.flush()
