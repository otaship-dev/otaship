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
from .config import Settings
from .guard import RolloutGuard
from .protocol import Signer, build_manifest, dumps, multipart
from .storage import LocalStorage, Storage
from .store import UpdateStore
from .telemetry import Telemetry
from .validation import PLATFORMS, UUID_RE, valid_blob_name, valid_channel, valid_runtime
from .webhooks import WebhookDispatcher

log = logging.getLogger("expo_ota_server")

NO_STORE = "private, no-store, max-age=0"
IMMUTABLE = "public, max-age=31536000, immutable"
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


def _no_update(proto: int, expect_signature: bool, ctx: Context) -> Response:
    # 204 is the cheapest "no update". A client that expects a signature rejects an empty
    # body, so protocol 1 clients with code signing get a signed noUpdateAvailable directive.
    if proto >= 1 and expect_signature and ctx.signer.enabled:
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
        idx = ctx.store.read_index(runtime, channel)
        if idx is None:
            return _no_update(proto, expect_signature, ctx)
        if (idx.get("candidate") or {}).get("auto_rollback"):
            ctx.guard.maybe_evaluate(runtime, channel)
            idx = ctx.store.read_index(runtime, channel) or idx

        directive = idx.get("directive") or {}
        if directive.get("type") == "rollBackToEmbedded":
            # Protocol 0 has no directives. A device already running its embedded update
            # has nothing to roll back.
            if proto < 1 or (current and embedded and current == embedded):
                return _no_update(proto, expect_signature, ctx)
            return _multipart_response("directive", {
                "type": "rollBackToEmbedded",
                "parameters": {"commitTime": directive.get("commitTime")},
            }, ctx, {})

        group = ctx.store.pick_group(idx, h.get("eas-client-id") or "")
        doc = ctx.store.read_update(runtime, channel, group) if group else None
        pdata = ((doc or {}).get("platforms") or {}).get(platform)
        if not doc or not pdata or (current and current == pdata["id"]):
            return _no_update(proto, expect_signature, ctx)

        extra = {"expoOtaServer": {"healthToken": client}} if client else None
        body = build_manifest(doc, platform, channel, _asset_base(ctx, request), extra)
        if client:
            ctx.telemetry.record_served(client=client, update_id=pdata["id"], group=doc["group"])
        headers = {"expo-manifest-filters": f'branchname="{channel}"'}
        if proto >= 1:
            return _multipart_response("manifest", body, ctx, headers)
        return Response(dumps(body), media_type="application/json", headers={
            "expo-protocol-version": "0", "expo-sfv-version": "0", "cache-control": NO_STORE, **headers})

    @app.get("/assets/{name}")
    def asset(name: str) -> Response:
        if not valid_blob_name(name):
            return JSONResponse({"error": "not found"}, status_code=404)
        path = ctx.storage.blob_path(name)
        if path is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        media = "application/javascript" if name.endswith(".js") else (
            mimetypes.guess_type(name)[0] or "application/octet-stream")
        return FileResponse(path, media_type=media, headers={"cache-control": IMMUTABLE})

    @app.post("/health", status_code=204)
    async def launch_health(request: Request) -> Response:
        """Explicit launch confirmation sent by the app (see README, "Auto-rollback")."""
        raw = await request.body()
        if len(raw) > 4096:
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
