"""FastAPI application: public update endpoints (manifest, assets, health).

The admin API and dashboard live in admin.py and dashboard.py.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import secrets
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from . import __version__
from .bodies import BodyTooLarge, read_limited
from .config import Settings
from .guard import RolloutGuard
from .protocol import Signer, build_manifest, dumps, multipart
from .storage import LocalStorage, Storage, StorageError
from .store import UpdateStore
from .telemetry import Telemetry
from .validation import PLATFORMS, UUID_RE, valid_blob_name, valid_channel, valid_runtime
from .webhooks import WebhookDispatcher

log = logging.getLogger("expo_ota_server")

NO_STORE = "private, no-store, max-age=0"
IMMUTABLE = "public, max-age=31536000, immutable"
# Assets share the origin with /admin: never let an uploaded HTML/SVG file run script there.
ASSET_HEADERS = {"cache-control": IMMUTABLE, "content-security-policy": "sandbox; default-src 'none'",
                 "x-content-type-options": "nosniff"}
_TOKEN_CHARS = frozenset("0123456789abcdef")


@dataclass
class Context:
    settings: Settings
    storage: Storage
    store: UpdateStore
    telemetry: Telemetry
    guard: RolloutGuard
    signer: Signer
    webhooks: WebhookDispatcher


def _load_secret(path: os.PathLike[str]) -> bytes:
    """Per-installation secret used to pseudonymize device ids (created on first start)."""
    try:
        with open(path, "rb") as fh:
            data = fh.read().strip()
            if len(data) >= 32:
                return data
    except FileNotFoundError:
        pass
    data = secrets.token_hex(32).encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    return data


def build_context(settings: Settings) -> Context:
    storage = LocalStorage(settings.data_dir)
    webhooks = WebhookDispatcher(settings.webhook_urls, settings.webhook_secret)
    store = UpdateStore(storage, history_max=settings.history_max, on_event=webhooks)
    telemetry = Telemetry(settings.data_dir / "telemetry.sqlite3", _load_secret(settings.data_dir / "telemetry.secret"))
    guard = RolloutGuard(store, telemetry, settings.auto_rollback)
    signer = Signer(settings.signing_key_path, settings.signing_keyid)
    return Context(settings, storage, store, telemetry, guard, signer, webhooks)


def _proto(request: Request) -> int:
    try:
        return 1 if int(request.headers.get("expo-protocol-version", "0")) >= 1 else 0
    except ValueError:
        return 0


def _error(status: int, message: str, proto: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status,
                        headers={"expo-protocol-version": str(proto), "cache-control": NO_STORE})


def _multipart_response(name: str, obj: dict[str, Any], ctx: Context, extra_headers: dict[str, str]) -> Response:
    body = dumps(obj)
    part_headers = ctx.signer.headers_for(body)
    payload, boundary = multipart([(name, body, part_headers)])
    headers = {"expo-protocol-version": "1", "expo-sfv-version": "0", "cache-control": NO_STORE, **extra_headers}
    return Response(payload, media_type=f"multipart/mixed; boundary={boundary}", headers=headers)


def _json_response(obj: dict[str, Any], proto: int, ctx: Context, media: str,
                   extra_headers: dict[str, str]) -> Response:
    body = dumps(obj)
    headers = {"expo-protocol-version": str(proto), "expo-sfv-version": "0", "cache-control": NO_STORE,
               **ctx.signer.headers_for(body), **extra_headers}
    return Response(body, media_type=media, headers=headers)


_MULTIPART = "multipart/mixed"
_JSON_TYPES = ("application/expo+json", "application/json")


def accept_weights(accept: str) -> dict[str, float]:
    """q-value of each media type we can produce, using the most specific matching Accept range."""
    if not accept.strip():
        return {_MULTIPART: 1.0, _JSON_TYPES[0]: 0.5, _JSON_TYPES[1]: 0.5}
    ranges: list[tuple[str, float]] = []
    for item in accept.split(","):
        media, *params = (p.strip() for p in item.split(";"))
        q = 1.0
        for param in params:
            if param.lower().startswith("q="):
                try:
                    q = float(param[2:])
                except ValueError:
                    q = 0.0
                if not 0.0 <= q <= 1.0:  # also rejects NaN
                    q = 0.0
        if media:
            ranges.append((media.lower(), q))
    weights = {}
    for concrete in (_MULTIPART, *_JSON_TYPES):
        kind = concrete.split("/")[0] + "/*"
        best = None
        for rank, pattern in enumerate((concrete, kind, "*/*")):
            matches = [q for media, q in ranges if media == pattern]
            if matches:
                best = (rank, max(matches))
                break
        weights[concrete] = best[1] if best else 0.0
    return weights


def negotiate(accept: str) -> str | None:
    """Pick the response media type: multipart/mixed, a JSON type, or None (406). Ties prefer multipart."""
    weights = accept_weights(accept)
    best = max(weights, key=lambda m: (weights[m], m == _MULTIPART, m == _JSON_TYPES[0]))
    return best if weights[best] > 0 else None


def _no_update(proto: int, expect_signature: bool, ctx: Context, multipart_ok: bool = True) -> Response:
    # 204 is the cheapest "no update". A client that expects a signature rejects an empty
    # body, so protocol 1 clients with code signing get a signed noUpdateAvailable directive.
    if proto >= 1 and expect_signature and ctx.signer.enabled and multipart_ok:
        return _multipart_response("directive", {"type": "noUpdateAvailable"}, ctx, {})
    return Response(status_code=204, headers={"expo-protocol-version": str(proto), "expo-sfv-version": "0",
                                              "cache-control": NO_STORE})


def _asset_base(ctx: Context, request: Request) -> str:
    s = ctx.settings
    if s.asset_base_url:
        return s.asset_base_url
    if s.public_url:
        return f"{s.public_url}/assets"
    return str(request.base_url).rstrip("/") + "/assets"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    ctx = build_context(settings)
    app = FastAPI(title="expo-ota-server", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.ctx = ctx

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"ok": True, "version": __version__, "signing": ctx.signer.enabled}

    @app.get("/manifest")
    def manifest(request: Request) -> Response:
        h, q = request.headers, request.query_params
        proto = _proto(request)
        platform = (h.get("expo-platform") or q.get("platform") or "").lower()
        runtime = h.get("expo-runtime-version") or q.get("runtime-version") or ""
        channel = (h.get("expo-channel-name") or q.get("channel") or settings.default_channel).lower()
        current = (h.get("expo-current-update-id") or "").lower()
        embedded = (h.get("expo-embedded-update-id") or "").lower()
        expect_signature = bool(h.get("expo-expect-signature"))
        accept = ",".join(h.getlist("accept"))
        fmt = negotiate(accept) if proto >= 1 else "application/json"
        multipart_ok = proto >= 1 and accept_weights(accept)[_MULTIPART] > 0
        if fmt is None:
            return _error(406, "Accept must allow multipart/mixed or application/expo+json", proto)

        if platform not in PLATFORMS:
            return _error(400, "expo-platform must be 'android' or 'ios'", proto)
        if not valid_runtime(runtime):
            return _error(400, "expo-runtime-version is missing or invalid", proto)
        if not valid_channel(channel):
            return _error(400, "expo-channel-name is invalid", proto)

        client = ctx.telemetry.client_marker(h.get("eas-client-id") or "")
        if client and current:
            ctx.telemetry.record_check(client=client, runtime=runtime, channel=channel, platform=platform,
                                       current=current)
        try:
            idx = ctx.store.read_index(runtime, channel)
            if idx is not None and (idx.get("candidate") or {}).get("auto_rollback"):
                ctx.guard.maybe_evaluate(runtime, channel)
                idx = ctx.store.read_index(runtime, channel) or idx
            group = ctx.store.pick_group(idx, h.get("eas-client-id") or "") if idx else None
            doc = ctx.store.read_update(runtime, channel, group) if group else None
        except StorageError:
            return _error(503, "update metadata is temporarily unreadable", proto)
        if idx is None:
            return _no_update(proto, expect_signature, ctx, multipart_ok)

        directive = idx.get("directive") or {}
        if directive.get("type") == "rollBackToEmbedded":
            # Protocol 0 has no directives. A device already running its embedded update
            # has nothing to roll back.
            if proto < 1 or (current and embedded and current == embedded):
                return _no_update(proto, expect_signature, ctx, multipart_ok)
            if not multipart_ok:
                return _error(406, "directives require Accept: multipart/mixed", proto)
            return _multipart_response("directive", {
                "type": "rollBackToEmbedded",
                "parameters": {"commitTime": directive.get("commitTime")},
            }, ctx, {})

        pdata = ((doc or {}).get("platforms") or {}).get(platform)
        if not doc or not pdata or (current and current == pdata["id"]):
            return _no_update(proto, expect_signature, ctx, multipart_ok)

        extra = {"expoOtaServer": {"healthToken": client}} if client else None
        body = build_manifest(doc, platform, channel, _asset_base(ctx, request), extra)
        if client:
            ctx.telemetry.record_served(client=client, update_id=pdata["id"], group=doc["group"])
        headers = {"expo-manifest-filters": f'branchname="{channel}"'}
        if fmt == _MULTIPART:
            return _multipart_response("manifest", body, ctx, headers)
        return _json_response(body, proto, ctx, fmt, headers)

    @app.get("/assets/{name}")
    def asset(name: str) -> Response:
        if not valid_blob_name(name):
            return JSONResponse({"error": "not found"}, status_code=404)
        path = ctx.storage.blob_path(name)
        if path is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        media = "application/javascript" if name.endswith(".js") else (
            mimetypes.guess_type(name)[0] or "application/octet-stream")
        return FileResponse(path, media_type=media, headers=ASSET_HEADERS)

    @app.post("/health", status_code=204)
    async def launch_health(request: Request) -> Response:
        """Explicit launch confirmation sent by the app (see README, "Auto-rollback")."""
        try:
            raw = await read_limited(request, 4096)
        except BodyTooLarge:
            return Response(status_code=413)
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            return Response(status_code=400)
        update_id = str(data.get("updateId") or "").lower() if isinstance(data, dict) else ""
        token = str(data.get("token") or "") if isinstance(data, dict) else ""
        if UUID_RE.match(update_id) and len(token) == 32 and set(token) <= _TOKEN_CHARS:
            ctx.telemetry.record_confirmation(client=token, update_id=update_id)
        return Response(status_code=204)

    from .admin import register_admin

    register_admin(app, ctx)
    return app
