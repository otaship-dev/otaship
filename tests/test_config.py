from __future__ import annotations

import pathlib

import pytest

from expo_ota_server.config import Settings
from expo_ota_server.protocol import Signer


def test_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("EXPO_OTA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("EXPO_OTA_PUBLIC_URL", "https://ota.example.com/")
    monkeypatch.setenv("EXPO_OTA_MAX_BLOB_MB", "5")
    monkeypatch.setenv("EXPO_OTA_SECURE_COOKIES", "no")
    monkeypatch.setenv("EXPO_OTA_WEBHOOK_URLS", "https://a.test/x, https://b.test/y,")
    monkeypatch.setenv("EXPO_OTA_AUTO_ROLLBACK", "true")
    monkeypatch.setenv("EXPO_OTA_AUTO_ROLLBACK_MIN_RATIO", "0.8")
    s = Settings.from_env()
    assert s.data_dir == tmp_path.resolve()
    assert s.public_url == "https://ota.example.com"
    assert s.max_blob_bytes == 5 * 1024 * 1024
    assert s.secure_cookies is False
    assert s.webhook_urls == ("https://a.test/x", "https://b.test/y")
    assert s.auto_rollback.enabled and s.auto_rollback.min_ratio == 0.8 and s.auto_rollback.min_devices == 50


@pytest.mark.parametrize("name", ["EXPO_OTA_MAX_BLOB_MB", "EXPO_OTA_AUTO_ROLLBACK_MIN_RATIO"])
def test_from_env_rejects_garbage(monkeypatch, name):
    monkeypatch.setenv(name, "lots")
    with pytest.raises(ValueError, match=name):
        Settings.from_env()


def test_signer_rotation_and_fallback(tmp_path, signing):
    key = tmp_path / "k.pem"
    key.write_bytes(pathlib.Path(signing["key_path"]).read_bytes())
    signer = Signer(str(key))
    first = signer.signature_header(b"x")
    key.write_bytes(b"not a key")  # broken rotation keeps the last good key
    assert signer.signature_header(b"x") == first
    with pytest.raises(ValueError):
        Signer(str(key))
    assert Signer("").headers_for(b"x") == {}
