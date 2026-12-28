"""Tier 3 — Background Auto-Updater Daemon & Authenticode Verifier for Freefall Desktop.

Wraps the existing Ed25519 + SHA-256 verified update engine in `freefall.update`
without modifying it, adding:
- Cached state persistence (`%LOCALAPPDATA%\\Freefall\\update_state.json`, UTF-8 no BOM)
- Polite 6-hour throttling for automatic background checks
- Windows Authenticode signature verification via PowerShell `Get-AuthenticodeSignature`
- Headless CLI (`python -m freefall.updater_daemon check|download|status --json`)
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import update as _update
from .redact import redact

__all__ = [
    "DEFAULT_DESKTOP_VERSION",
    "DEFAULT_CHECK_INTERVAL_S",
    "default_update_state_path",
    "default_updates_dir",
    "resolve_installed_version",
    "load_update_state",
    "save_update_state",
    "verify_authenticode_signature",
    "check_for_update",
    "download_and_stage_update",
]

DEFAULT_DESKTOP_VERSION = "0.4.0"
DEFAULT_CHECK_INTERVAL_S = 21_600.0  # 6 hours


def default_update_state_path() -> Path:
    env_p = os.environ.get("FREEFALL_UPDATE_STATE_PATH", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        return Path(local_app) / "Freefall" / "update_state.json"
    return Path.home() / ".freefall" / "update_state.json"


def default_updates_dir() -> Path:
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        return Path(local_app) / "Freefall" / "updates"
    return Path.home() / ".freefall" / "updates"


def resolve_installed_version(explicit: str | None = None) -> str:
    for candidate in (explicit, os.environ.get("FREEFALL_APP_VERSION")):
        text = str(candidate or "").strip()
        if text:
            try:
                _update.parse_version(text)
                return text
            except _update.UpdateError:
                pass
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        ver_file = Path(local_app) / "Programs" / "Freefall Desktop" / "version.txt"
        if ver_file.is_file():
            try:
                raw = ver_file.read_text(encoding="utf-8-sig").strip()
                _update.parse_version(raw)
                return raw
            except Exception:
                pass
    return DEFAULT_DESKTOP_VERSION


def _base_state(current_version: str) -> dict[str, Any]:
    return {
        "current_version": current_version,
        "status": "idle",
        "latest_version": "",
        "message": "Up to date",
        "notes_url": "",
        "releases_url": _update.Feed().releases_page,
        "downloaded_path": "",
        "downloaded_sha256": "",
        "signature_status": "",
        "last_checked_at": 0.0,
    }


def load_update_state(path: Path | None = None, *, current_version: str | None = None) -> dict[str, Any]:
    ver = resolve_installed_version(current_version)
    st_path = path or default_update_state_path()
    base = _base_state(ver)
    if not st_path.is_file():
        return base
    try:
        raw = json.loads(st_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return base
    if not isinstance(raw, dict):
        return base
    merged = {**base, **raw}
    merged["current_version"] = ver
    return merged


def save_update_state(state: dict[str, Any], path: Path | None = None) -> None:
    st_path = path or default_update_state_path()
    st_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = st_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    tmp.replace(st_path)


def verify_authenticode_signature(exe_path: Path, expected_publisher: str | None = None) -> dict[str, Any]:
    """Inspect Windows Authenticode signature on `exe_path` via PowerShell."""
    if sys.platform != "win32" or not exe_path.is_file():
        return {
            "status": "NotChecked",
            "subject": "",
            "thumbprint": "",
            "trusted": False,
            "publisher_match": not bool(expected_publisher),
        }
    escaped = str(exe_path).replace("'", "''")
    ps = (
        f"$s = Get-AuthenticodeSignature -LiteralPath '{escaped}'; "
        "$subj = if ($s.SignerCertificate) { $s.SignerCertificate.Subject } else { '' }; "
        "$tp = if ($s.SignerCertificate) { $s.SignerCertificate.Thumbprint } else { '' }; "
        "@{ status = [string]$s.Status; subject = $subj; thumbprint = $tp } | ConvertTo-Json -Compress"
    )
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=creation_flags,
        )
        data = json.loads((proc.stdout or "").strip() or "{}")
    except Exception as exc:
        return {
            "status": f"CheckError: {type(exc).__name__}",
            "subject": "",
            "thumbprint": "",
            "trusted": False,
            "publisher_match": False,
        }
    status = str(data.get("status") or "Unknown")
    subject = str(data.get("subject") or "")
    thumbprint = str(data.get("thumbprint") or "")
    trusted = status == "Valid"
    if expected_publisher and expected_publisher.strip():
        pub_match = trusted and expected_publisher.strip().lower() in subject.lower()
    else:
        pub_match = True
    return {
        "status": status,
        "subject": subject,
        "thumbprint": thumbprint,
        "trusted": trusted,
        "publisher_match": pub_match,
    }


def check_for_update(
    *,
    current_version: str | None = None,
    state_path: Path | None = None,
    feed: _update.Feed | None = None,
    force: bool = False,
    min_interval_s: float = DEFAULT_CHECK_INTERVAL_S,
) -> dict[str, Any]:
    ver = resolve_installed_version(current_version)
    st_path = state_path or default_update_state_path()
    prev = load_update_state(st_path, current_version=ver)
    now = time.time()
    last_ts = float(prev.get("last_checked_at") or 0.0)
    if (
        not force
        and prev.get("status") not in {"error", "idle"}
        and last_ts > 0.0
        and (now - last_ts) < max(0.0, float(min_interval_s))
    ):
        return {**prev, "cached": True}

    next_state = _base_state(ver)
    next_state["last_checked_at"] = now
    try:
        res = _update.check(ver, platform="windows-x64", feed=feed)
        status = str(res.get("status") or "up_to_date")
        next_state["status"] = status
        next_state["latest_version"] = str(res.get("version") or "")
        next_state["notes_url"] = str(res.get("notes_url") or "")
        next_state["releases_url"] = str(res.get("releases_url") or next_state["releases_url"])
        if status == "available":
            next_state["message"] = f"Freefall {next_state['latest_version']} is available (verified signature)."
            if prev.get("status") == "ready" and prev.get("latest_version") == next_state["latest_version"]:
                dl = str(prev.get("downloaded_path") or "")
                if dl and Path(dl).is_file():
                    next_state["status"] = "ready"
                    next_state["downloaded_path"] = dl
                    next_state["downloaded_sha256"] = str(prev.get("downloaded_sha256") or "")
                    next_state["signature_status"] = str(prev.get("signature_status") or "")
                    next_state["message"] = f"Freefall {next_state['latest_version']} is downloaded and ready to install."
        else:
            next_state["message"] = redact(str(res.get("message") or "Freefall is up to date."))[:240]
    except _update.UpdateError as exc:
        next_state["status"] = "error"
        next_state["message"] = redact(str(exc))[:240]
    except Exception as exc:
        next_state["status"] = "error"
        next_state["message"] = redact(f"{type(exc).__name__}: {exc}")[:240]

    save_update_state(next_state, st_path)
    return {**next_state, "cached": False}


def download_and_stage_update(
    *,
    current_version: str | None = None,
    state_path: Path | None = None,
    to_dir: Path | None = None,
    feed: _update.Feed | None = None,
) -> dict[str, Any]:
    ver = resolve_installed_version(current_version)
    st_path = state_path or default_update_state_path()
    out_dir = to_dir or default_updates_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    next_state = _base_state(ver)
    next_state["last_checked_at"] = time.time()
    try:
        res = _update.download(ver, out_dir, platform="windows-x64", feed=feed)
        staged_path = Path(str(res["path"]))
        asset = res.get("asset") or {}
        expected_pub = asset.get("publisher")
        sig = verify_authenticode_signature(staged_path, expected_publisher=expected_pub)
        if expected_pub and not sig["publisher_match"]:
            try:
                staged_path.unlink(missing_ok=True)
            except OSError:
                pass
            next_state["status"] = "error"
            next_state["message"] = (
                f"Installer Authenticode publisher check failed ({sig['status']}); file deleted."
            )
        else:
            next_state["status"] = "ready"
            next_state["latest_version"] = str(res.get("version") or "")
            next_state["notes_url"] = str(res.get("notes_url") or "")
            next_state["releases_url"] = str(res.get("releases_url") or next_state["releases_url"])
            next_state["downloaded_path"] = str(staged_path)
            next_state["downloaded_sha256"] = str(asset.get("sha256") or "")
            next_state["signature_status"] = str(sig.get("status") or "")
            next_state["message"] = f"Freefall {next_state['latest_version']} downloaded, verified, and ready to install."
    except _update.UpdateError as exc:
        next_state["status"] = "error"
        next_state["message"] = redact(str(exc))[:240]
    except Exception as exc:
        next_state["status"] = "error"
        next_state["message"] = redact(f"{type(exc).__name__}: {exc}")[:240]

    save_update_state(next_state, st_path)
    return next_state


def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Freefall Desktop background auto-updater daemon")
    parser.add_argument("action", choices=("status", "check", "download"))
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--current", default="")
    parser.add_argument("--to", default="")
    ns = parser.parse_args(argv)

    cur = ns.current.strip() or None
    if ns.action == "status":
        out = load_update_state(current_version=cur)
    elif ns.action == "check":
        out = check_for_update(current_version=cur, force=ns.force)
    else:
        to_dir = Path(ns.to).expanduser() if ns.to.strip() else None
        out = download_and_stage_update(current_version=cur, to_dir=to_dir)

    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 1 if out.get("status") == "error" else 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())
