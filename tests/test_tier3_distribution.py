"""End-to-end tests for Tier 3 Distribution & Auto-Updater Daemon:
- Ed25519 signed update manifest verification over loopback HTTP feed
- 6-hour caching throttle & `force=True` bypass
- UTF-8 (no BOM) `update_state.json` persistence
- SHA-256 verification and Authenticode publisher mismatch refusal
- CLI `python -m freefall.updater_daemon status|check --json`
"""

from __future__ import annotations

import base64
import functools
import hashlib
import http.server
import json
import subprocess
import sys
import threading
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from freefall import updater_daemon
from freefall.update import Feed, MANIFEST_NAME, SIGNATURE_NAME


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return


def _make_signed_feed(tmp_path: Path, *, version: str = "0.5.0", asset_bytes: bytes = b"MZfake-installer", tamper_sha: bool = False, publisher: str | None = None):
    priv = Ed25519PrivateKey.generate()
    pub_raw = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    keys_file = tmp_path / "keys.json"
    keys_file.write_text(
        json.dumps({"schema": 1, "keys": [{"id": "test-1", "ed25519": base64.b64encode(pub_raw).decode()}]}),
        encoding="utf-8",
    )

    repo = "demo/freefall"
    tag = f"v{version}"
    asset_name = f"FreefallDesktop-Setup-{version}.exe"
    www = tmp_path / "www"
    dl_dir = www / repo / "releases" / "download" / tag
    dl_dir.mkdir(parents=True, exist_ok=True)
    (dl_dir / asset_name).write_bytes(asset_bytes)

    digest = hashlib.sha256(asset_bytes).hexdigest()
    if tamper_sha:
        digest = "0" * 64
    manifest_obj = {
        "schema": 1,
        "version": version,
        "tag": tag,
        "published": "2026-12-27T00:00:00Z",
        "notes_url": f"https://github.com/{repo}/releases/tag/{tag}",
        "assets": {
            "windows-x64": {
                "name": asset_name,
                "sha256": digest,
                "size": len(asset_bytes),
                "publisher": publisher,
            }
        },
    }
    manifest_raw = json.dumps(manifest_obj, sort_keys=True).encode("utf-8")
    sig_b64 = base64.b64encode(priv.sign(manifest_raw))
    (dl_dir / MANIFEST_NAME).write_bytes(manifest_raw)
    (dl_dir / SIGNATURE_NAME).write_bytes(sig_b64)

    api_file = www / "api" / "repos" / repo / "releases"
    api_file.parent.mkdir(parents=True, exist_ok=True)
    releases_payload = [
        {
            "tag_name": tag,
            "draft": False,
            "prerelease": False,
            "assets": [{"name": MANIFEST_NAME}, {"name": SIGNATURE_NAME}, {"name": asset_name}],
        }
    ]
    api_file.write_text(json.dumps(releases_payload), encoding="utf-8")

    handler = functools.partial(_QuietHandler, directory=str(www))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, Feed.loopback(f"http://127.0.0.1:{port}", keys_file=keys_file, repo=repo), asset_name


def test_updater_check_cache_and_force(tmp_path: Path) -> None:
    server, feed, _ = _make_signed_feed(tmp_path, version="0.5.0")
    try:
        st_path = tmp_path / "update_state.json"
        first = updater_daemon.check_for_update(current_version="0.4.0", state_path=st_path, feed=feed)
        assert first["status"] == "available"
        assert first["latest_version"] == "0.5.0"
        assert first["cached"] is False

        raw = st_path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), "must write UTF-8 without BOM"

        second = updater_daemon.check_for_update(
            current_version="0.4.0", state_path=st_path, feed=feed, min_interval_s=3600.0
        )
        assert second["cached"] is True and second["status"] == "available"

        forced = updater_daemon.check_for_update(
            current_version="0.4.0", state_path=st_path, feed=feed, force=True, min_interval_s=3600.0
        )
        assert forced["cached"] is False and forced["latest_version"] == "0.5.0"
    finally:
        server.shutdown()
        server.server_close()


def test_updater_download_verifies_sha_and_refuses_bad_publisher(tmp_path: Path) -> None:
    payload = b"MZ-verified-binary-payload-12345"
    server, feed, asset_name = _make_signed_feed(tmp_path, version="0.6.0", asset_bytes=payload, publisher=None)
    try:
        st_path = tmp_path / "update_state.json"
        dl_dir = tmp_path / "updates"
        res = updater_daemon.download_and_stage_update(
            current_version="0.4.0", state_path=st_path, to_dir=dl_dir, feed=feed
        )
        assert res["status"] == "ready"
        staged = dl_dir / asset_name
        assert staged.is_file() and staged.read_bytes() == payload
    finally:
        server.shutdown()
        server.server_close()

    # Tampered SHA-256 must be refused and leave no file
    bad_dir = tmp_path / "bad_sha"
    bad_dir.mkdir()
    server2, feed2, bad_name = _make_signed_feed(bad_dir, version="0.7.0", asset_bytes=payload, tamper_sha=True)
    try:
        dl2 = bad_dir / "updates"
        res2 = updater_daemon.download_and_stage_update(
            current_version="0.4.0", state_path=bad_dir / "st.json", to_dir=dl2, feed=feed2
        )
        assert res2["status"] == "error"
        assert not (dl2 / bad_name).exists()
    finally:
        server2.shutdown()
        server2.server_close()

    # Required Authenticode publisher mismatch on unsigned dummy exe must be refused & deleted
    pub_dir = tmp_path / "bad_pub"
    pub_dir.mkdir()
    server3, feed3, pub_name = _make_signed_feed(
        pub_dir, version="0.8.0", asset_bytes=payload, publisher="CN=Trusted Freefall Publisher"
    )
    try:
        dl3 = pub_dir / "updates"
        res3 = updater_daemon.download_and_stage_update(
            current_version="0.4.0", state_path=pub_dir / "st.json", to_dir=dl3, feed=feed3
        )
        assert res3["status"] == "error"
        assert "publisher" in res3["message"].lower()
        assert not (dl3 / pub_name).exists()
    finally:
        server3.shutdown()
        server3.server_close()


def test_updater_cli_status_json(tmp_path: Path, monkeypatch) -> None:
    st_path = tmp_path / "state.json"
    env_override = dict(**{"FREEFALL_UPDATE_STATE_PATH": str(st_path)})
    import os

    env = {**os.environ, **env_override}
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-m", "freefall.updater_daemon", "status", "--json", "--current", "0.4.0"],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )
    assert proc.returncode == 0
    obj = json.loads(proc.stdout.strip())
    assert obj["current_version"] == "0.4.0"
    assert obj["status"] == "idle"
