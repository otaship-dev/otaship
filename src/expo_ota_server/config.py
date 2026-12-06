"""Server configuration, read from environment variables (12-factor style)."""

from __future__ import annotations

import os
import pathlib
from dataclasses import dataclass, field


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc


def _env_list(name: str) -> tuple[str, ...]:
    raw = os.environ.get(name, "")
    return tuple(part.strip() for part in raw.split(",") if part.strip())


@dataclass(frozen=True)
class AutoRollbackSettings:
    """Thresholds for the auto-rollback guard (see README, "Auto-rollback")."""

    enabled: bool = False
    # Minimum number of matured devices before a decision is taken.
    min_devices: int = 50
    # Abort when confirmed / matured falls below this ratio.
    min_ratio: float = 0.5
    # A device "matures" this many seconds after it was served the update.
    grace_seconds: int = 6 * 3600
    # An implicit confirmation (a later update check that reports the new update as
    # running) only counts if it arrives at least this long after the serve.
    min_gap_seconds: int = 60


@dataclass(frozen=True)
class Settings:
    data_dir: pathlib.Path
    admin_token: str = ""
    public_url: str = ""
    asset_base_url: str = ""
    signing_key_path: str = ""
    signing_keyid: str = "main"
    default_channel: str = "production"
    max_blob_bytes: int = 100 * 1024 * 1024
    max_update_doc_bytes: int = 2 * 1024 * 1024
    history_max: int = 100
    secure_cookies: bool = True
    webhook_urls: tuple[str, ...] = ()
    webhook_secret: str = ""
    auto_rollback: AutoRollbackSettings = field(default_factory=AutoRollbackSettings)

    @classmethod
    def from_env(cls) -> Settings:
        data_dir = pathlib.Path(os.environ.get("EXPO_OTA_DATA_DIR", "./data")).resolve()
        return cls(
            data_dir=data_dir,
            admin_token=os.environ.get("EXPO_OTA_ADMIN_TOKEN", ""),
            public_url=os.environ.get("EXPO_OTA_PUBLIC_URL", "").rstrip("/"),
            asset_base_url=os.environ.get("EXPO_OTA_ASSET_BASE_URL", "").rstrip("/"),
            signing_key_path=os.environ.get("EXPO_OTA_SIGNING_KEY", ""),
            signing_keyid=os.environ.get("EXPO_OTA_SIGNING_KEYID", "main"),
            default_channel=os.environ.get("EXPO_OTA_DEFAULT_CHANNEL", "production"),
            max_blob_bytes=_env_int("EXPO_OTA_MAX_BLOB_MB", 100) * 1024 * 1024,
            history_max=_env_int("EXPO_OTA_HISTORY_MAX", 100),
            secure_cookies=_env_bool("EXPO_OTA_SECURE_COOKIES", True),
            webhook_urls=_env_list("EXPO_OTA_WEBHOOK_URLS"),
            webhook_secret=os.environ.get("EXPO_OTA_WEBHOOK_SECRET", ""),
            auto_rollback=AutoRollbackSettings(
                enabled=_env_bool("EXPO_OTA_AUTO_ROLLBACK", False),
                min_devices=_env_int("EXPO_OTA_AUTO_ROLLBACK_MIN_DEVICES", 50),
                min_ratio=_env_float("EXPO_OTA_AUTO_ROLLBACK_MIN_RATIO", 0.5),
                grace_seconds=_env_int("EXPO_OTA_AUTO_ROLLBACK_GRACE_SECONDS", 6 * 3600),
                min_gap_seconds=_env_int("EXPO_OTA_AUTO_ROLLBACK_MIN_GAP_SECONDS", 60),
            ),
        )
