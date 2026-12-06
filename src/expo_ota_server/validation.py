"""Input validation. Every identifier that becomes part of a filesystem path is checked
against a strict allow-list regex here, so path traversal is impossible by construction."""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

PLATFORMS = ("android", "ios")

RUNTIME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MD5_RE = re.compile(r"^[0-9a-f]{32}$")
SHA256_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
EXT_RE = re.compile(r"^\.[a-z0-9]{1,10}$")
BLOB_NAME_RE = re.compile(r"^[0-9a-f]{32}(\.[a-z0-9]{1,10})?$")
CONTENT_TYPE_RE = re.compile(r"^[A-Za-z0-9!#$&^_.+-]{1,40}/[A-Za-z0-9!#$&^_.+-]{1,60}$")

# The launch asset (JS / Hermes bundle) has no fileExtension in the manifest; it is
# stored and served as <md5>.js so CDNs cache it with their default rules.
LAUNCH_ASSET_EXT = ".js"

MAX_ASSETS_PER_PLATFORM = 5000
MAX_MESSAGE_LEN = 500


def valid_runtime(value: object) -> bool:
    return isinstance(value, str) and RUNTIME_RE.match(value) is not None


def valid_channel(value: object) -> bool:
    return isinstance(value, str) and CHANNEL_RE.match(value) is not None


def valid_uuid(value: object) -> bool:
    return isinstance(value, str) and UUID_RE.match(value) is not None


def valid_blob_name(value: object) -> bool:
    return isinstance(value, str) and BLOB_NAME_RE.match(value) is not None


def blob_name(asset: dict[str, Any], is_launch: bool) -> str:
    """File name of an asset inside the blob store (and the last segment of its URL)."""
    ext = LAUNCH_ASSET_EXT if is_launch else (asset.get("fileExtension") or "")
    return f"{asset['key']}{ext}"


def parse_iso(value: object) -> dt.datetime | None:
    """Parse the strict `YYYY-MM-DDTHH:MM:SS.mmmZ` form used for createdAt."""
    try:
        return dt.datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def iso(moment: dt.datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def iso_now() -> str:
    return iso(dt.datetime.now(dt.timezone.utc))


def _asset_problem(asset: object, is_launch: bool) -> str | None:
    if not isinstance(asset, dict):
        return "is not an object"
    if not MD5_RE.match(str(asset.get("key", ""))):
        return "key must be the lowercase hex md5 of the content"
    if not SHA256_B64URL_RE.match(str(asset.get("hash", ""))):
        return "hash must be the base64url sha256 of the content (no padding)"
    if not CONTENT_TYPE_RE.match(str(asset.get("contentType", ""))):
        return "contentType is missing or invalid"
    ext = asset.get("fileExtension")
    if is_launch:
        if ext is not None:
            return "launchAsset must not have a fileExtension"
    elif not isinstance(ext, str) or not EXT_RE.match(ext):
        return "fileExtension is missing or invalid"
    return None


def validate_update_doc(doc: object) -> list[str]:
    """Return a list of problems with an update document (empty list = valid)."""
    if not isinstance(doc, dict):
        return ["update must be a JSON object"]
    problems: list[str] = []
    if not valid_uuid(doc.get("group")):
        problems.append("group must be a lowercase UUID")
    if not valid_runtime(doc.get("runtimeVersion")):
        problems.append("runtimeVersion is invalid")
    if not valid_channel(doc.get("channel")):
        problems.append("channel is invalid")
    message = doc.get("message")
    if message is not None and (not isinstance(message, str) or len(message) > MAX_MESSAGE_LEN):
        problems.append(f"message must be a string of at most {MAX_MESSAGE_LEN} characters")
    if not isinstance(doc.get("expoConfig", {}), dict):
        problems.append("expoConfig must be an object")
    if doc.get("createdAt") is not None and parse_iso(doc.get("createdAt")) is None:
        problems.append("createdAt must look like 2024-01-31T12:00:00.000Z")
    platforms = doc.get("platforms")
    if not isinstance(platforms, dict) or not platforms:
        problems.append("platforms must be a non-empty object")
        return problems
    for platform, pdata in platforms.items():
        if platform not in PLATFORMS:
            problems.append(f"unknown platform {platform!r}")
            continue
        if not isinstance(pdata, dict):
            problems.append(f"{platform}: must be an object")
            continue
        if not valid_uuid(pdata.get("id")):
            problems.append(f"{platform}: id must be a lowercase UUID")
        err = _asset_problem(pdata.get("launchAsset"), is_launch=True)
        if err:
            problems.append(f"{platform}: launchAsset {err}")
        assets = pdata.get("assets", [])
        if not isinstance(assets, list) or len(assets) > MAX_ASSETS_PER_PLATFORM:
            problems.append(f"{platform}: assets must be a list of at most {MAX_ASSETS_PER_PLATFORM}")
            continue
        for i, asset in enumerate(assets):
            err = _asset_problem(asset, is_launch=False)
            if err:
                problems.append(f"{platform}: assets[{i}] {err}")
                break
    return problems
