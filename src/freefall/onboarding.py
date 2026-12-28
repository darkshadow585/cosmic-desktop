"""Phase 6 — Secure First-Run API Key Onboarding Helper for Freefall Desktop.

Allows any Windows user who installs Freefall Desktop via the `.msi` installer
to configure their own Gemini / OpenRouter / OpenAI API key cleanly inside
`%LOCALAPPDATA%\\Freefall\\.env` (UTF-8 without BOM), without editing files
manually or leaking keys into command lines, logs, or `ui_prefs.json`.

CLI usage (used by Freefall Desktop Studio):
  python -m freefall.onboarding status
  echo "AIza..." | python -m freefall.onboarding set gemini
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

__all__ = [
    "VENDOR_ENV_VARS",
    "default_user_env_path",
    "onboarding_status",
    "save_user_api_key",
    "main",
]

VENDOR_ENV_VARS: dict[str, str] = {
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
}
_KEY_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Z0-9_]+)\s*=\s*(.*)\s*$")


def default_user_env_path() -> Path:
    env_p = os.environ.get("FREEFALL_USER_ENV_PATH", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        return Path(local_app) / "Freefall" / ".env"
    return Path.home() / ".freefall" / ".env"


def _parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    try:
        for raw in path.read_text(encoding="utf-8-sig").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            m = _KEY_LINE_RE.match(line)
            if not m:
                continue
            k, v = m.group(1), m.group(2).strip().strip('"').strip("'")
            if k and v:
                out[k] = v
    except OSError:
        pass
    return out


def onboarding_status(
    *,
    env_path: Path | None = None,
    repo_env_path: Path | None = None,
) -> dict[str, Any]:
    """Return boolean key presence flags ONLY (never exposes raw API keys)."""
    user_env = env_path or default_user_env_path()
    file_vals = _parse_env_file(user_env)
    if repo_env_path is not None:
        repo_vals = _parse_env_file(repo_env_path)
    else:
        repo_vals = _parse_env_file(Path.cwd() / ".env")

    def _has(var: str) -> bool:
        return bool(os.environ.get(var, "").strip() or file_vals.get(var) or repo_vals.get(var))

    providers = {vendor: _has(var) for vendor, var in VENDOR_ENV_VARS.items()}
    any_cloud = any(providers.values())
    return {
        "ok": True,
        "env_path": str(user_env),
        "providers": providers,
        "needs_setup": not any_cloud,
    }


def save_user_api_key(
    vendor: str,
    api_key: str,
    *,
    env_path: Path | None = None,
) -> dict[str, Any]:
    """Safely save/update one vendor API key in `%LOCALAPPDATA%\\Freefall\\.env` (UTF-8 no BOM)."""
    v = (vendor or "").strip().lower()
    var = VENDOR_ENV_VARS.get(v)
    if var is None:
        raise ValueError(f"unsupported vendor {vendor!r}; expected one of {', '.join(sorted(VENDOR_ENV_VARS))}")
    clean_key = (api_key or "").strip()
    if len(clean_key) < 8 or any(ch in clean_key for ch in ("\n", "\r", "\x00")):
        raise ValueError("API key must be at least 8 single-line characters")

    target = env_path or default_user_env_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    replaced = False
    if target.is_file():
        for raw in target.read_text(encoding="utf-8-sig").splitlines():
            m = _KEY_LINE_RE.match(raw)
            if m and m.group(1) == var:
                lines.append(f"{var}={clean_key}")
                replaced = True
            else:
                lines.append(raw)
    if not replaced:
        lines.append(f"{var}={clean_key}")

    tmp = target.with_suffix(".env.tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    tmp.replace(target)
    os.environ[var] = clean_key
    return {
        "ok": True,
        "vendor": v,
        "var": var,
        "saved": True,
        "env_path": str(target),
    }


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] == "status":
        print(json.dumps(onboarding_status(), ensure_ascii=False))
        return 0
    if args[0] == "set" and len(args) >= 2:
        vendor = args[1]
        key = sys.stdin.read().strip()
        try:
            res = save_user_api_key(vendor, key)
            print(json.dumps(res, ensure_ascii=False))
            return 0
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 1
    print(json.dumps({"ok": False, "error": "usage: python -m freefall.onboarding <status | set VENDOR>"}))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
