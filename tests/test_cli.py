from __future__ import annotations

import json

import pytest

from conftest import AUTH, TOKEN, check, make_dist, parse_multipart
from expo_ota_server import cli


@pytest.fixture
def wired(client, monkeypatch, tmp_path):
    """Point the CLI's HTTP client at the in-process test server."""

    class _Ctx:
        def __enter__(self):
            return client

        def __exit__(self, *exc):
            return False

    client.headers["authorization"] = f"Bearer {TOKEN}"
    monkeypatch.setattr(cli, "make_client", lambda server, token: _Ctx())
    monkeypatch.setenv("EXPO_OTA_ADMIN_TOKEN", TOKEN)
    cfg = tmp_path / "expo.json"
    cfg.write_text(json.dumps({"name": "demo", "slug": "demo", "runtimeVersion": "2.0.0"}))
    return client, cfg


def _publish(tmp_path, cfg, *extra):
    dist = make_dist(tmp_path / f"dist{len(extra)}{len(list(tmp_path.iterdir()))}", str(len(list(tmp_path.iterdir()))))
    return cli.main(["publish", "--server", "http://x", "--dist", str(dist), "--expo-config", str(cfg),
                     "--project-dir", str(tmp_path), "-m", "msg", *extra])


def test_publish_end_to_end(wired, tmp_path, capsys):
    client, cfg = wired
    assert _publish(tmp_path, cfg) == 0
    out = capsys.readouterr().out
    assert "4 uploaded" in out or "uploaded" in out
    assert "activated for 100%" in out
    r = check(client, runtime="2.0.0", platform="ios")
    manifest = json.loads(parse_multipart(r)["manifest"][1])
    assert manifest["extra"]["expoClient"]["slug"] == "demo"
    assert manifest["launchAsset"]["contentType"] == "application/javascript"
    assert [a["contentType"] for a in manifest["assets"]] == ["image/png"]

    # second publish: shared asset is not uploaded again; staged rollout
    assert _publish(tmp_path, cfg, "--rollout", "10", "--auto-rollback") == 0
    out = capsys.readouterr().out
    assert "1 already on server" in out and "rollout started at 10%" in out
    view = client.get("/admin/api/channels/2.0.0/production", headers=AUTH).json()
    assert view["candidate"]["percent"] == 10 and view["candidate"]["auto_rollback"] is True

    assert cli.main(["rollout", "stage", "--runtime-version", "2.0.0", "--percent", "50",
                     "--project-dir", str(tmp_path), "--server", "http://x"]) == 0
    assert cli.main(["rollout", "promote", "--runtime-version", "2.0.0", "--project-dir", str(tmp_path),
                     "--server", "http://x"]) == 0
    assert cli.main(["rollout", "abort", "--runtime-version", "2.0.0", "--project-dir", str(tmp_path),
                     "--server", "http://x"]) == 1
    assert "no rollout in progress" in capsys.readouterr().err

    assert cli.main(["rollback", "--runtime-version", "2.0.0", "--server", "http://x",
                     "--project-dir", str(tmp_path)]) == 0
    assert cli.main(["status", "--server", "http://x", "--project-dir", str(tmp_path)]) == 0
    assert "2.0.0/production: active=" in capsys.readouterr().out
    assert cli.main(["rollback", "--to", "embedded", "--runtime-version", "2.0.0", "--server", "http://x",
                     "--project-dir", str(tmp_path)]) == 0
    assert cli.main(["status", "--json", "--server", "http://x", "--project-dir", str(tmp_path)]) == 0
    assert "rollBackToEmbedded" in capsys.readouterr().out


def test_publish_errors(wired, tmp_path, capsys, monkeypatch):
    _, cfg = wired
    empty = tmp_path / "empty"
    empty.mkdir()
    assert cli.main(["publish", "--server", "x", "--dist", str(empty), "--expo-config", str(cfg),
                     "--project-dir", str(tmp_path)]) == 1
    assert "metadata.json" in capsys.readouterr().err

    cfg.write_text(json.dumps({"runtimeVersion": {"policy": "fingerprint"}}))
    assert _publish(tmp_path, cfg) == 1
    assert "--runtime-version" in capsys.readouterr().err

    monkeypatch.delenv("EXPO_OTA_ADMIN_TOKEN")
    assert cli.main(["status", "--server", "x", "--project-dir", str(tmp_path)]) == 1
    monkeypatch.setenv("EXPO_OTA_ADMIN_TOKEN", "t")
    monkeypatch.delenv("EXPO_OTA_SERVER", raising=False)
    assert cli.main(["status", "--project-dir", str(tmp_path)]) == 1
    assert "no server URL" in capsys.readouterr().err


def test_describe_export_rejects_escaping_paths(tmp_path):
    dist = make_dist(tmp_path / "d", "x")
    meta = json.loads((dist / "metadata.json").read_text())
    meta["fileMetadata"]["android"]["assets"].append({"path": "../../etc/passwd", "ext": "txt"})
    (dist / "metadata.json").write_text(json.dumps(meta))
    with pytest.raises(cli.CliError):
        cli.describe_export(dist, ["android"])
    with pytest.raises(cli.CliError):
        cli.describe_export(dist, ["web"])


def test_init_with_signing(tmp_path, capsys):
    assert cli.main(["init", "--server", "https://ota.example.com", "--project-dir", str(tmp_path), "--signing"]) == 0
    out = capsys.readouterr().out
    assert '"url": "https://ota.example.com/manifest"' in out
    assert '"expo-channel-name": "production"' in out and "codeSigningMetadata" in out
    assert (tmp_path / "keys/private-key.pem").stat().st_mode & 0o777 == 0o600
    assert json.loads((tmp_path / ".expo-ota.json").read_text())["server"] == "https://ota.example.com"
    assert cli.main(["init", "--project-dir", str(tmp_path), "--signing"]) == 1  # never overwrite keys


def test_version_flag(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--version"])
    assert "expo-ota" in capsys.readouterr().out
