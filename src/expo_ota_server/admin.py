"""Admin API (bearer token) and dashboard routes (session cookie + CSRF token)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .bodies import BodyTooLarge, read_form, read_limited
from .storage import StorageError
from .store import StoreError
from .validation import valid_blob_name, valid_channel, valid_runtime

if TYPE_CHECKING:
    from .app import Context

MIN_TOKEN_LEN = 16
SESSION_COOKIE = "expo_ota_session"
SESSION_TTL = 12 * 3600


class AdminError(Exception):
    def __init__(self, status: int, message: str, code: str = "error", extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.status, self.message, self.code, self.extra = status, message, code, extra or {}


def _token_ok(ctx: Context, presented: str) -> bool:
    expected = ctx.settings.admin_token
    if len(expected) < MIN_TOKEN_LEN or not presented:
        return False
    return hmac.compare_digest(expected.encode(), presented.encode())


def _require_bearer(ctx: Context, request: Request) -> None:
    if len(ctx.settings.admin_token) < MIN_TOKEN_LEN:
        raise AdminError(503, f"admin API disabled: set EXPO_OTA_ADMIN_TOKEN (>= {MIN_TOKEN_LEN} chars)")
    auth = request.headers.get("authorization", "")
    scheme, _, presented = auth.partition(" ")
    if scheme.lower() != "bearer" or not _token_ok(ctx, presented.strip()):
        raise AdminError(401, "invalid or missing admin token", "unauthorized")


async def _json_body(request: Request, limit: int) -> dict[str, Any]:
    try:
        raw = await read_limited(request, limit)
    except BodyTooLarge as exc:
        raise AdminError(413, str(exc)) from exc
    try:
        data = json.loads(raw or b"{}")
    except ValueError as exc:
        raise AdminError(400, "body must be JSON") from exc
    if not isinstance(data, dict):
        raise AdminError(400, "body must be a JSON object")
    return data


def _channel_args(runtime: str, channel: str) -> None:
    if not (valid_runtime(runtime) and valid_channel(channel)):
        raise AdminError(400, "invalid runtime or channel")


def _opt_str(data: dict[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is not None and not isinstance(value, str):
        raise AdminError(400, f"{key} must be a string")
    return value


# ---- session (dashboard) ---------------------------------------------------------
def _session_key(ctx: Context) -> bytes:
    return hashlib.sha256(b"expo-ota-session|" + ctx.settings.admin_token.encode()).digest()


def make_session(ctx: Context, now: float | None = None) -> str:
    exp = str(int((now if now is not None else time.time()) + SESSION_TTL))
    nonce = os.urandom(12).hex()
    sig = hmac.new(_session_key(ctx), f"{exp}.{nonce}".encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{nonce}.{sig}"


def session_ok(ctx: Context, cookie: str | None, now: float | None = None) -> bool:
    if not cookie or len(ctx.settings.admin_token) < MIN_TOKEN_LEN:
        return False
    parts = cookie.split(".")
    if len(parts) != 3 or not parts[0].isdigit():
        return False
    exp, nonce, sig = parts
    good = hmac.new(_session_key(ctx), f"{exp}.{nonce}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(good, sig) and int(exp) > (now if now is not None else time.time())


def csrf_token(ctx: Context, cookie: str) -> str:
    return hmac.new(_session_key(ctx), b"csrf|" + cookie.encode(), hashlib.sha256).hexdigest()


async def _form_or_empty(request: Request) -> dict[str, str]:
    try:
        return await read_form(request)
    except BodyTooLarge:
        return {}


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin") or request.headers.get("referer")
    if not origin:
        return True  # non-browser client; the CSRF token still has to match
    host = request.headers.get("host", "")
    return urlsplit(origin).netloc == host


# ---- routes -------------------------------------------------------------------------
def register_admin(app: FastAPI, ctx: Context) -> None:  # noqa: C901 - route table
    store, s = ctx.store, ctx.settings

    @app.exception_handler(AdminError)
    async def _admin_error(_request: Request, exc: AdminError) -> JSONResponse:
        return JSONResponse({"error": exc.message, "code": exc.code, **exc.extra}, status_code=exc.status,
                            headers={"cache-control": "no-store"})

    @app.exception_handler(StoreError)
    async def _store_error(_request: Request, exc: StoreError) -> JSONResponse:
        body: dict[str, Any] = {"error": str(exc), "code": exc.code}
        if exc.index is not None:
            body["state"] = {k: exc.index.get(k) for k in ("active", "previous", "candidate", "directive")}
        return JSONResponse(body, status_code=exc.status, headers={"cache-control": "no-store"})

    @app.exception_handler(StorageError)
    async def _storage_error(_request: Request, exc: StorageError) -> JSONResponse:
        # Unreadable metadata: refuse to act rather than rebuild state from scratch.
        return JSONResponse({"error": "storage read failed; nothing was changed", "code": "storage_error"},
                            status_code=500, headers={"cache-control": "no-store"})

    @app.exception_handler(BodyTooLarge)
    async def _too_large(_request: Request, exc: BodyTooLarge) -> JSONResponse:
        return JSONResponse({"error": str(exc), "code": "too_large"}, status_code=413)

    # -- blobs --
    @app.post("/admin/api/blobs/missing")
    async def blobs_missing(request: Request) -> dict[str, Any]:
        _require_bearer(ctx, request)
        data = await _json_body(request, 1024 * 1024)
        names = data.get("names")
        if not isinstance(names, list) or len(names) > 20000 or not all(valid_blob_name(n) for n in names):
            raise AdminError(400, "names must be a list of valid blob names")
        return {"missing": sorted({n for n in names if not ctx.storage.has_blob(n)})}

    @app.put("/admin/api/blobs/{name}")
    async def blob_upload(name: str, request: Request) -> dict[str, Any]:
        _require_bearer(ctx, request)
        if not valid_blob_name(name):
            raise AdminError(400, "invalid blob name (expected <md5><.ext>)")
        expected_sha = request.query_params.get("sha256", "")
        if ctx.storage.has_blob(name):
            return {"name": name, "status": "exists"}
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > s.max_blob_bytes:
            raise AdminError(413, f"blob larger than {s.max_blob_bytes} bytes")
        md5, sha, size = hashlib.md5(), hashlib.sha256(), 0  # noqa: S324 - md5 is the expo asset key
        tmp_path, fh = ctx.storage.new_upload_file()
        try:
            async for chunk in request.stream():
                size += len(chunk)
                if size > s.max_blob_bytes:
                    raise AdminError(413, f"blob larger than {s.max_blob_bytes} bytes")
                md5.update(chunk)
                sha.update(chunk)
                fh.write(chunk)
            if md5.hexdigest() != name[:32]:
                raise AdminError(400, "content md5 does not match the blob name")
            import base64

            sha_b64 = base64.urlsafe_b64encode(sha.digest()).decode().rstrip("=")
            if expected_sha and not hmac.compare_digest(expected_sha, sha_b64):
                raise AdminError(400, "content sha256 does not match ?sha256=")
            ctx.storage.put_blob(name, fh)
        finally:
            if not fh.closed:
                fh.close()
            if tmp_path.exists():
                tmp_path.unlink()
        return {"name": name, "status": "stored", "size": size, "hash": sha_b64}

    # -- updates --
    @app.post("/admin/api/updates")
    async def register_update(request: Request) -> dict[str, Any]:
        _require_bearer(ctx, request)
        doc = await _json_body(request, s.max_update_doc_bytes)
        actor = _opt_str(doc, "actor") or "api"
        doc.pop("actor", None)
        return {"update": store.register(doc, actor=actor)}

    @app.get("/admin/api/channels")
    def list_channels(request: Request) -> dict[str, Any]:
        _require_bearer(ctx, request)
        return {"channels": [store.channel_view(rt, ch, history=10) for rt, ch in store.channels()]}

    @app.get("/admin/api/channels/{runtime}/{channel}")
    def get_channel(runtime: str, channel: str, request: Request) -> dict[str, Any]:
        _require_bearer(ctx, request)
        _channel_args(runtime, channel)
        view = store.channel_view(runtime, channel, history=int(request.query_params.get("history", "50") or 50))
        health = ctx.guard.candidate_health(runtime, channel)
        if health is not None:
            view["candidate_health"] = {"served": health.served, "observed": health.matured,
                                        "confirmed": health.confirmed, "ratio": health.ratio}
        return view

    @app.post("/admin/api/channels/{runtime}/{channel}/{action}")
    async def channel_action(runtime: str, channel: str, action: str, request: Request) -> dict[str, Any]:
        _require_bearer(ctx, request)
        _channel_args(runtime, channel)
        data = await _json_body(request, 64 * 1024)
        actor = _opt_str(data, "actor") or "api"
        reason = _opt_str(data, "reason") or ""
        return {"index": _dispatch(ctx, runtime, channel, action, data, actor, reason)}

    # -- dashboard --
    from .dashboard import render_dashboard, render_login

    def _session(request: Request) -> str | None:
        cookie = request.cookies.get(SESSION_COOKIE)
        return cookie if session_ok(ctx, cookie) else None

    page_headers = {"cache-control": "no-store", "x-frame-options": "DENY",
                    "content-security-policy": "default-src 'none'; style-src 'unsafe-inline'; "
                                               "form-action 'self'; frame-ancestors 'none'",
                    "referrer-policy": "same-origin", "x-content-type-options": "nosniff"}

    @app.get("/admin", response_class=HTMLResponse)
    def dashboard(request: Request) -> Response:
        cookie = _session(request)
        if cookie is None:
            enabled = len(s.admin_token) >= MIN_TOKEN_LEN
            return HTMLResponse(render_login(enabled=enabled, error=request.query_params.get("e") == "1"),
                                headers=page_headers)
        return HTMLResponse(render_dashboard(ctx, csrf_token(ctx, cookie),
                                             notice=request.query_params.get("msg", "")[:200]),
                            headers=page_headers)

    @app.post("/admin/login")
    async def login(request: Request) -> Response:
        form = await _form_or_empty(request)
        if not _same_origin(request) or not _token_ok(ctx, str(form.get("token") or "")):
            return RedirectResponse("/admin?e=1", status_code=303)
        resp = RedirectResponse("/admin", status_code=303)
        resp.set_cookie(SESSION_COOKIE, make_session(ctx), max_age=SESSION_TTL, httponly=True,
                        secure=s.secure_cookies, samesite="strict", path="/admin")
        return resp

    @app.post("/admin/logout")
    async def logout(request: Request) -> Response:
        resp = RedirectResponse("/admin", status_code=303)
        resp.delete_cookie(SESSION_COOKIE, path="/admin")
        return resp

    @app.post("/admin/action")
    async def dashboard_action(request: Request) -> Response:
        cookie = _session(request)
        form = await _form_or_empty(request)
        if cookie is None or not _same_origin(request) or not hmac.compare_digest(
                csrf_token(ctx, cookie), str(form.get("csrf") or "")):
            return Response("forbidden", status_code=403, headers=page_headers)
        runtime, channel = str(form.get("runtime") or ""), str(form.get("channel") or "")
        data: dict[str, Any] = {k: str(v) for k, v in form.items() if k in ("group", "to", "expected_active")}
        if form.get("percent"):
            try:
                data["percent"] = int(str(form.get("percent")))
            except ValueError:
                data["percent"] = -1
        data["auto_rollback"] = form.get("auto_rollback") == "on"
        try:
            _channel_args(runtime, channel)
            _dispatch(ctx, runtime, channel, str(form.get("action") or ""), data, "dashboard", "")
            msg = "done"
        except (AdminError, StoreError) as exc:
            msg = f"error: {exc}"
        from urllib.parse import quote

        return RedirectResponse(f"/admin?msg={quote(msg[:200])}", status_code=303)


def _dispatch(ctx: Context, runtime: str, channel: str, action: str, data: dict[str, Any],
              actor: str, reason: str) -> dict[str, Any]:
    store = ctx.store
    group = _opt_str(data, "group") or ""
    expected = _opt_str(data, "expected_active")
    if action == "activate":
        return store.activate(runtime, channel, group, actor=actor, reason=reason, expected_active=expected)
    if action == "rollback":
        to = data.get("to", "previous")
        if to == "embedded":
            return store.rollback_to_embedded(runtime, channel, actor=actor, reason=reason, expected_active=expected)
        if to != "previous":
            raise AdminError(400, "to must be 'previous' or 'embedded'")
        return store.rollback(runtime, channel, actor=actor, reason=reason, expected_active=expected)
    if action == "stage":
        percent = data.get("percent")
        auto = data.get("auto_rollback")
        if auto is None:
            auto = ctx.settings.auto_rollback.enabled
        if not isinstance(percent, int) or not isinstance(auto, bool):
            raise AdminError(400, "percent must be an integer and auto_rollback a boolean")
        return store.stage(runtime, channel, group, percent, actor=actor, reason=reason,
                           expected_active=expected, auto_rollback=auto)
    if action == "promote":
        return store.promote(runtime, channel, group, actor=actor, reason=reason)
    if action == "abort":
        return store.abort(runtime, channel, group, actor=actor, reason=reason)
    raise AdminError(404, f"unknown action {action!r}")


