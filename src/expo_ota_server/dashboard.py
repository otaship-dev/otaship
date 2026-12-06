"""Server-rendered admin dashboard: plain HTML + inline CSS, no JavaScript, no CDN."""

from __future__ import annotations

import datetime as dt
from html import escape
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .app import Context

_CSS = """
body{font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:0;background:#f6f7f9;color:#1d2330}
header{display:flex;justify-content:space-between;align-items:center;padding:12px 24px;background:#1d2330;color:#fff}
header h1{font-size:16px;margin:0}main{padding:16px 24px;max-width:1200px}
section{background:#fff;border:1px solid #dde1e7;border-radius:8px;margin:0 0 18px;padding:14px 18px}
h2{font-size:15px;margin:0 0 8px}table{border-collapse:collapse;width:100%;margin:8px 0}
th,td{text-align:left;padding:5px 8px;border-bottom:1px solid #eef0f3;vertical-align:top}
th{font-weight:600;color:#5a6270;font-size:12px;text-transform:uppercase}
code{font:12px ui-monospace,Menlo,monospace}.pill{display:inline-block;padding:1px 8px;border-radius:9px;font-size:12px}
.ok{background:#e3f6e8;color:#1c6b33}.warn{background:#fff3d6;color:#7a5200}.bad{background:#fde2e1;color:#9a1c16}
.muted{color:#7a8290}form.inline{display:inline;margin:0 4px 0 0}
button{font:inherit;padding:3px 10px;border-radius:5px;border:1px solid #b9c0cb;background:#fff;cursor:pointer}
button.danger{border-color:#d9534f;color:#b52b27}input[type=number]{width:56px}
.notice{padding:8px 12px;background:#eef4ff;border:1px solid #c9d8f5;border-radius:6px;margin-bottom:14px}
.login{max-width:360px;margin:80px auto}.login input{width:100%;padding:6px;margin:8px 0;box-sizing:border-box}
"""


def _page(title: str, body: str) -> str:
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{escape(title)}</title>'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<meta name="robots" content="noindex"><style>{_CSS}</style></head><body>{body}</body></html>')


def render_login(*, enabled: bool, error: bool) -> str:
    if not enabled:
        inner = "<p>The dashboard is disabled. Set <code>EXPO_OTA_ADMIN_TOKEN</code> (16+ characters).</p>"
    else:
        err = '<p class="pill bad">Invalid token</p>' if error else ""
        inner = (f'{err}<form method="post" action="/admin/login"><label>Admin token'
                 f'<input type="password" name="token" autocomplete="current-password" required></label>'
                 f"<button>Sign in</button></form>")
    return _page("expo-ota-server", f'<section class="login"><h2>expo-ota-server</h2>{inner}</section>')


def _short(group: str | None) -> str:
    return f"<code>{escape(group[:8])}</code>" if group else '<span class="muted">-</span>'


def _ts(value: Any) -> str:
    if isinstance(value, int):
        return dt.datetime.fromtimestamp(value, dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return escape(str(value or ""))[:19].replace("T", " ")


def _form(csrf: str, runtime: str, channel: str, action: str, label: str, *, danger: bool = False,
          confirm: bool = False, **fields: str) -> str:
    hidden = "".join(f'<input type="hidden" name="{escape(k)}" value="{escape(v)}">' for k, v in fields.items())
    cls = ' class="danger"' if danger else ""
    # No JavaScript: destructive actions use a required checkbox as the confirmation step.
    check = '<label class="muted"><input type="checkbox" required> sure</label> ' if confirm else ""
    return (f'<form class="inline" method="post" action="/admin/action">'
            f'<input type="hidden" name="csrf" value="{escape(csrf)}">'
            f'<input type="hidden" name="runtime" value="{escape(runtime)}">'
            f'<input type="hidden" name="channel" value="{escape(channel)}">'
            f'<input type="hidden" name="action" value="{escape(action)}">{hidden}{check}'
            f"<button{cls}>{escape(label)}</button></form>")


def _health_pill(ctx: Context, stats: Any) -> str:
    if stats is None:
        return ""
    if stats.ratio is None:
        return f'<span class="pill warn">served {stats.served}, not enough data yet</span>'
    floor = ctx.settings.auto_rollback.min_ratio
    cls = "ok" if stats.ratio >= floor else "bad"
    return (f'<span class="pill {cls}">{stats.ratio:.0%} healthy</span> '
            f'<span class="muted">{stats.confirmed}/{stats.matured} observed devices confirmed, '
            f"{stats.served} served</span>")


def _channel_section(ctx: Context, runtime: str, channel: str, csrf: str) -> str:
    view = ctx.store.channel_view(runtime, channel, history=15)
    cand = view.get("candidate") or {}
    newest = view["updates"][0]["group"] if view["updates"] else None
    parts = [f"<section><h2>{escape(channel)} <span class='muted'>runtime {escape(runtime)}</span></h2>"]

    status = [f"Active: {_short(view['active'])}", f"Previous: {_short(view['previous'])}"]
    if view.get("directive"):
        status.append('<span class="pill bad">rollBackToEmbedded in effect</span>')
    parts.append("<p>" + " &middot; ".join(status) + "</p>")

    if cand.get("group"):
        auto = '<span class="pill ok">auto-rollback on</span>' if cand.get("auto_rollback") else ""
        health = _health_pill(ctx, ctx.guard.group_health(runtime, channel, cand["group"]))
        parts.append(f"<p>Rollout: {_short(cand['group'])} at <b>{int(cand.get('percent') or 0)}%</b> {auto} "
                     f"{health}</p><p>")
        next_pct = {1: 5, 5: 25, 10: 25, 25: 50, 50: 75}.get(int(cand.get("percent") or 0))
        if next_pct:
            parts.append(_form(csrf, runtime, channel, "stage", f"Raise to {next_pct}%", group=cand["group"],
                               percent=str(next_pct)))
        parts.append(_form(csrf, runtime, channel, "promote", "Promote to 100%", group=cand["group"]))
        parts.append(_form(csrf, runtime, channel, "abort", "Abort rollout", danger=True, confirm=True,
                           group=cand["group"]))
        parts.append("</p>")

    parts.append("<table><tr><th>Group</th><th>Created</th><th>Message</th><th>Devices</th><th></th></tr>")
    for upd in view["updates"][:20]:
        group = upd["group"]
        adoption = ctx.telemetry.adoption(upd["platforms"].values())
        tags = []
        if group == view["active"]:
            tags.append('<span class="pill ok">active</span>')
        if group == cand.get("group"):
            tags.append('<span class="pill warn">rollout</span>')
        if upd.get("republishOf"):
            tags.append(f'<span class="muted">re-publish of {_short(upd["republishOf"])}</span>')
        actions = ""
        if group != view["active"] and group != cand.get("group"):
            if group == newest and view["active"] and not cand.get("group") and not view.get("directive"):
                actions += ('<form class="inline" method="post" action="/admin/action">'
                            f'<input type="hidden" name="csrf" value="{escape(csrf)}">'
                            f'<input type="hidden" name="runtime" value="{escape(runtime)}">'
                            f'<input type="hidden" name="channel" value="{escape(channel)}">'
                            '<input type="hidden" name="action" value="stage">'
                            f'<input type="hidden" name="group" value="{escape(group)}">'
                            '<input type="number" name="percent" min="1" max="99" value="10">% '
                            '<label class="muted"><input type="checkbox" name="auto_rollback" checked> '
                            "auto-rollback</label> <button>Start rollout</button></form>")
            actions += _form(csrf, runtime, channel, "activate", "Make active", confirm=True, group=group)
        parts.append(f"<tr><td>{_short(group)} {' '.join(tags)}</td><td>{_ts(upd.get('createdAt'))}</td>"
                     f"<td>{escape(upd.get('message') or '')[:120]}</td><td>{adoption}</td><td>{actions}</td></tr>")
    parts.append("</table><p>")
    if view["previous"] and not cand.get("group"):
        parts.append(_form(csrf, runtime, channel, "rollback", "Roll back to previous", danger=True, confirm=True,
                           to="previous"))
    if not view.get("directive"):
        parts.append(_form(csrf, runtime, channel, "rollback", "Roll back to embedded", danger=True, confirm=True,
                           to="embedded"))
    parts.append("</p><details><summary>History</summary><table>"
                 "<tr><th>When</th><th>Action</th><th>Group</th><th>By</th><th>Reason</th></tr>")
    for h in view["history"]:
        pct = f" {h['percent']}%" if h.get("percent") else ""
        parts.append(f"<tr><td>{_ts(h.get('at'))}</td><td>{escape(str(h.get('action')))}{pct}</td>"
                     f"<td>{_short(h.get('group'))}</td><td>{escape(str(h.get('actor') or ''))}</td>"
                     f"<td>{escape(str(h.get('reason') or ''))}</td></tr>")
    parts.append("</table></details></section>")
    return "".join(parts)


def render_dashboard(ctx: Context, csrf: str, notice: str = "") -> str:
    channels = ctx.store.channels()
    body = [f'<header><h1>expo-ota-server</h1><form method="post" action="/admin/logout">'
            f'<input type="hidden" name="csrf" value="{escape(csrf)}"><button>Sign out</button></form></header><main>']
    if notice:
        body.append(f'<div class="notice">{escape(notice)}</div>')
    if not channels:
        body.append("<section><p>No updates published yet. Run <code>expo-ota publish</code>.</p></section>")
    for runtime, channel in channels:
        body.append(_channel_section(ctx, runtime, channel, csrf))
    body.append("</main>")
    return _page("expo-ota-server dashboard", "".join(body))
