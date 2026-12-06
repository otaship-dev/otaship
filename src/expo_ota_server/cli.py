"""`expo-ota` command line: init, publish, rollback, rollout, status, serve."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import mimetypes
import os
import pathlib
import subprocess
import sys
import uuid
from typing import Any

import httpx

from . import __version__

CONFIG_FILE = ".expo-ota.json"
LAUNCH_CONTENT_TYPE = "application/javascript"
_EXTRA_TYPES = {".ttf": "font/ttf", ".otf": "font/otf", ".woff": "font/woff", ".woff2": "font/woff2",
                ".hbc": "application/javascript", ".json": "application/json", ".mp3": "audio/mpeg",
                ".webp": "image/webp", ".svg": "image/svg+xml"}


class CliError(Exception):
    pass


# ---- helpers -------------------------------------------------------------------------
def _sha256_b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")


def _content_type(ext: str) -> str:
    return _EXTRA_TYPES.get(ext) or mimetypes.guess_type("x" + ext)[0] or "application/octet-stream"


def _load_config(project: pathlib.Path) -> dict[str, Any]:
    path = project / CONFIG_FILE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise CliError(f"{path} is not valid JSON") from exc
    return data if isinstance(data, dict) else {}


def make_client(server: str, token: str) -> httpx.Client:
    """Factory for the admin HTTP client (tests replace it with a TestClient)."""
    return httpx.Client(base_url=server.rstrip("/"), headers={"authorization": f"Bearer {token}"}, timeout=120)


def _call(client: httpx.Client, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
    try:
        resp = client.request(method, url, **kwargs)
    except httpx.HTTPError as exc:
        raise CliError(f"{method} {url} failed: {exc}") from exc
    try:
        data = resp.json()
    except ValueError:
        data = {"error": resp.text[:300]}
    if resp.status_code >= 400:
        raise CliError(f"{method} {url} -> HTTP {resp.status_code}: {data.get('error', data)}")
    return data


def _client(args: argparse.Namespace) -> httpx.Client:
    cfg = _load_config(pathlib.Path(args.project_dir))
    server = args.server or os.environ.get("EXPO_OTA_SERVER") or cfg.get("server")
    token = os.environ.get("EXPO_OTA_ADMIN_TOKEN", "")
    if not server:
        raise CliError("no server URL: pass --server, set EXPO_OTA_SERVER or run `expo-ota init`")
    if not token:
        raise CliError("set EXPO_OTA_ADMIN_TOKEN (the server's admin token)")
    return make_client(server, token)


def _channel(args: argparse.Namespace) -> str:
    cfg = _load_config(pathlib.Path(args.project_dir))
    return (args.channel or cfg.get("channel") or "production").lower()


# ---- build an update document from an `expo export` directory --------------------------------
def describe_export(dist: pathlib.Path, platforms: list[str]) -> tuple[dict[str, Any], dict[str, pathlib.Path]]:
    """Return ({platform: {id, launchAsset, assets}}, {blob name: file}) for an exported dist/."""
    meta_path = dist / "metadata.json"
    if not meta_path.is_file():
        raise CliError(f"{meta_path} not found; run `npx expo export` or pass --dist")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    file_meta = meta.get("fileMetadata") or {}
    out: dict[str, Any] = {}
    blobs: dict[str, pathlib.Path] = {}
    root = dist.resolve()

    def entry(rel: str, ext: str | None) -> dict[str, Any]:
        path = (dist / rel).resolve()
        if root not in path.parents or not path.is_file():
            raise CliError(f"asset {rel!r} is missing or outside {dist}")
        data = path.read_bytes()
        key = hashlib.md5(data).hexdigest()  # noqa: S324 - md5 is the expo asset key
        desc: dict[str, Any] = {"key": key, "hash": _sha256_b64url(data)}
        if ext is None:
            desc["contentType"] = LAUNCH_CONTENT_TYPE
            blobs[f"{key}.js"] = path
        else:
            ext = "." + ext.lower().lstrip(".")
            desc.update(contentType=_content_type(ext), fileExtension=ext)
            blobs[f"{key}{ext}"] = path
        return desc

    for platform in platforms:
        fm = file_meta.get(platform)
        if not fm or not fm.get("bundle"):
            raise CliError(f"{meta_path} has no bundle for {platform}; export with --platform {platform}")
        out[platform] = {
            "id": str(uuid.uuid4()),
            "launchAsset": entry(fm["bundle"], None),
            "assets": [entry(a["path"], a.get("ext") or pathlib.Path(a["path"]).suffix or "bin")
                       for a in fm.get("assets", [])],
        }
    return out, blobs


def _expo_config(args: argparse.Namespace) -> dict[str, Any]:
    if args.expo_config:
        return json.loads(pathlib.Path(args.expo_config).read_text(encoding="utf-8"))
    proc = subprocess.run(["npx", "expo", "config", "--type", "public", "--json"], cwd=args.project_dir,
                          capture_output=True, text=True, timeout=300, check=False)
    if proc.returncode != 0:
        raise CliError(f"`npx expo config` failed:\n{proc.stderr[-800:]}")
    for line in reversed(proc.stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise CliError("could not parse `npx expo config` output") from exc


def _runtime_version(args: argparse.Namespace, config: dict[str, Any], platforms: list[str]) -> str:
    if args.runtime_version:
        return args.runtime_version
    values = {(config.get(p) or {}).get("runtimeVersion", config.get("runtimeVersion")) for p in platforms}
    if len(values) == 1:
        value = values.pop()
        if isinstance(value, str) and value:
            return value
    raise CliError("could not determine a single string runtimeVersion from the expo config; "
                   "pass --runtime-version (runtime policies such as fingerprint are resolved at build time)")


# ---- commands ------------------------------------------------------------------------------
def cmd_init(args: argparse.Namespace) -> int:
    project = pathlib.Path(args.project_dir)
    cfg_path = project / CONFIG_FILE
    cfg = {"server": args.server or "https://updates.example.com", "channel": args.channel or "production"}
    if not cfg_path.exists():
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {cfg_path}")
    snippet: dict[str, Any] = {"updates": {"url": f"{cfg['server'].rstrip('/')}/manifest",
                                           "requestHeaders": {"expo-channel-name": cfg["channel"]}},
                               "runtimeVersion": {"policy": "appVersion"}}
    if args.signing:
        from .protocol import generate_signing_material

        keys = project / "keys"
        keys.mkdir(exist_ok=True)
        private, public, cert = generate_signing_material()
        for name, data, mode in (("private-key.pem", private, 0o600), ("public-key.pem", public, 0o644)):
            path = keys / name
            if path.exists():
                raise CliError(f"{path} already exists; refusing to overwrite a key")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
        (keys / "certificate.pem").write_bytes(cert)
        snippet["updates"]["codeSigningCertificate"] = "./keys/certificate.pem"
        snippet["updates"]["codeSigningMetadata"] = {"keyid": "main", "alg": "rsa-v1_5-sha256"}
        print(f"wrote {keys}/certificate.pem (commit it) and private-key.pem (copy it to the server and set "
              "EXPO_OTA_SIGNING_KEY; never commit it)")
    print("Add to the `expo` section of app.json:\n" + json.dumps(snippet, indent=2))
    return 0


def cmd_publish(args: argparse.Namespace) -> int:
    platforms = ["android", "ios"] if args.platform == "all" else [args.platform]
    project = pathlib.Path(args.project_dir)
    dist = pathlib.Path(args.dist) if args.dist else project / "dist"
    if not args.dist:
        cmd = ["npx", "expo", "export", "--output-dir", str(dist)]
        for p in platforms:
            cmd += ["--platform", p]
        print("$ " + " ".join(cmd))
        if subprocess.run(cmd, cwd=project, check=False).returncode != 0:
            raise CliError("`npx expo export` failed")
    config = _expo_config(args)
    runtime = _runtime_version(args, config, platforms)
    channel = _channel(args)
    described, blobs = describe_export(dist, platforms)

    with _client(args) as client:
        missing = _call(client, "POST", "/admin/api/blobs/missing", json={"names": sorted(blobs)})["missing"]
        for i, name in enumerate(missing, 1):
            data = blobs[name].read_bytes()
            _call(client, "PUT", f"/admin/api/blobs/{name}", params={"sha256": _sha256_b64url(data)}, content=data)
            print(f"  uploaded {i}/{len(missing)} {name} ({len(data)} bytes)")
        print(f"assets: {len(blobs)} total, {len(missing)} uploaded, {len(blobs) - len(missing)} already on server")
        doc = {"group": str(uuid.uuid4()), "runtimeVersion": runtime, "channel": channel,
               "message": args.message or "", "expoConfig": config, "platforms": described,
               "actor": os.environ.get("USER", "cli")[:40]}
        if args.git:
            doc["git"] = args.git
        update = _call(client, "POST", "/admin/api/updates", json=doc)["update"]
        group = update["group"]
        print(f"registered group {group} for runtime {runtime} on channel {channel}")
        base = f"/admin/api/channels/{runtime}/{channel}"
        if args.no_activate:
            print("not activated (--no-activate)")
        elif args.rollout:
            body = {"group": group, "percent": args.rollout, "reason": args.message or ""}
            if args.auto_rollback is not None:
                body["auto_rollback"] = args.auto_rollback
            idx = _call(client, "POST", f"{base}/stage", json=body)["index"]
            cand = idx.get("candidate") or {}
            if cand.get("group") == group:
                print(f"rollout started at {args.rollout}%; promote with `expo-ota rollout promote`")
            else:
                print("first update on this channel: activated for everyone")
        else:
            _call(client, "POST", f"{base}/activate", json={"group": group, "reason": args.message or ""})
            print("activated for 100% of devices")
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    with _client(args) as client:
        idx = _call(client, "POST", f"/admin/api/channels/{args.runtime_version}/{_channel(args)}/rollback",
                    json={"to": args.to, "reason": args.reason or ""})["index"]
    print("rolled back to the embedded update" if args.to == "embedded"
          else f"rolled back; active group is now {idx['active']}")
    return 0


def cmd_rollout(args: argparse.Namespace) -> int:
    base = f"/admin/api/channels/{args.runtime_version}/{_channel(args)}"
    with _client(args) as client:
        group = args.group
        if not group:
            cand = _call(client, "GET", base).get("candidate") or {}
            group = cand.get("group")
            if not group and args.action != "stage":
                raise CliError("no rollout in progress")
            if not group:
                raise CliError("pass --group for the update to stage")
        body: dict[str, Any] = {"group": group, "reason": args.reason or ""}
        if args.action == "stage":
            if args.percent is None:
                raise CliError("rollout stage needs --percent")
            body["percent"] = args.percent
        _call(client, "POST", f"{base}/{args.action}", json=body)
    print(f"{args.action}: {group}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    with _client(args) as client:
        channels = _call(client, "GET", "/admin/api/channels")["channels"]
    if args.json:
        print(json.dumps(channels, indent=2))
        return 0
    if not channels:
        print("no updates published yet")
    for ch in channels:
        cand = ch.get("candidate") or {}
        line = f"{ch['runtime']}/{ch['channel']}: active={ch['active'] or '-'}"
        if cand:
            line += f" rollout={cand['group']}@{cand['percent']}%"
        if ch.get("directive"):
            line += " (rollBackToEmbedded)"
        print(line)
        for u in ch["updates"][:5]:
            print(f"    {u['group']}  {u['createdAt']}  {u['message'][:60]}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    if args.data_dir:
        os.environ["EXPO_OTA_DATA_DIR"] = args.data_dir
    uvicorn.run("expo_ota_server.app:create_app", factory=True, host=args.host, port=args.port,
                proxy_headers=True, forwarded_allow_ips=args.forwarded_allow_ips)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="expo-ota", description="Self-hosted Expo updates.")
    parser.add_argument("--version", action="version", version=f"expo-ota {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser, runtime: bool = False) -> None:
        p.add_argument("--server", help="server URL (or EXPO_OTA_SERVER / .expo-ota.json)")
        p.add_argument("--channel", help="channel name (default: production)")
        p.add_argument("--project-dir", default=".", help="Expo project directory")
        if runtime:
            p.add_argument("--runtime-version", required=True)

    p = sub.add_parser("init", help="write .expo-ota.json and print app.json settings")
    common(p)
    p.add_argument("--signing", action="store_true", help="also generate a code signing key + certificate")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("publish", help="export, upload and register an update")
    common(p)
    p.add_argument("--runtime-version", help="defaults to the expo config runtimeVersion (string only)")
    p.add_argument("--platform", choices=["all", "android", "ios"], default="all")
    p.add_argument("--message", "-m", default="")
    p.add_argument("--dist", help="use an existing `expo export` output directory instead of exporting")
    p.add_argument("--expo-config", help="JSON file with the public expo config (skips `npx expo config`)")
    p.add_argument("--git", help="commit sha to record with the update")
    p.add_argument("--rollout", type=int, metavar="PERCENT", help="start a staged rollout (1-99)")
    p.add_argument("--auto-rollback", dest="auto_rollback", action="store_true", default=None)
    p.add_argument("--no-auto-rollback", dest="auto_rollback", action="store_false")
    p.add_argument("--no-activate", action="store_true", help="register only")
    p.set_defaults(func=cmd_publish)

    p = sub.add_parser("rollback", help="roll back to the previous or the embedded update")
    common(p, runtime=True)
    p.add_argument("--to", choices=["previous", "embedded"], default="previous")
    p.add_argument("--reason", default="")
    p.set_defaults(func=cmd_rollback)

    p = sub.add_parser("rollout", help="manage a staged rollout")
    p.add_argument("action", choices=["stage", "promote", "abort"])
    common(p, runtime=True)
    p.add_argument("--group", help="update group (default: the current rollout candidate)")
    p.add_argument("--percent", type=int)
    p.add_argument("--reason", default="")
    p.set_defaults(func=cmd_rollout)

    p = sub.add_parser("status", help="show channels, active updates and rollouts")
    common(p)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("serve", help="run the update server")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--data-dir", help="storage directory (or EXPO_OTA_DATA_DIR)")
    p.add_argument("--forwarded-allow-ips", default="127.0.0.1", help="trusted reverse proxy IPs")
    p.set_defaults(func=cmd_serve)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except CliError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
