"""CLI and helper functions for hot-switching models on a running Freefall Colab GPU gateway.

Reads endpoint URL and optional Bearer token from environment variables
(`FREEFALL_OPENAI_COMPATIBLE_BASE_URL`, `OPENAI_COMPATIBLE_API_KEY`) so tokens
never appear in process command lines or logs.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

import httpx

from .config import check_base_url
from .redact import redact

__all__ = ["switch_model", "switch_status", "main"]


def _headers(token: str | None) -> dict[str, str]:
    h = {"content-type": "application/json"}
    if token and token.strip():
        h["authorization"] = f"Bearer {token.strip()}"
    return h


def _safe_resp(resp: httpx.Response) -> dict[str, Any]:
    if resp.status_code >= 400:
        detail = ""
        try:
            data = resp.json()
            detail = str(data.get("detail") or data.get("error") or data)
        except Exception:
            detail = resp.text
        return {
            "ok": False,
            "status": resp.status_code,
            "error": redact(detail)[:240],
        }
    try:
        body = resp.json()
        if isinstance(body, dict):
            body.setdefault("ok", True)
            return body
        return {"ok": True, "data": body}
    except Exception:
        return {"ok": False, "status": resp.status_code, "error": "non-JSON response from Colab gateway"}


def switch_model(
    base_url: str,
    token: str | None,
    model_or_preset: str,
    *,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Request the Colab gateway to hot-swap its active GPU model without restarting the tunnel."""
    clean_url = base_url.strip().rstrip("/")
    check_base_url("openai-compatible", clean_url)
    target = model_or_preset.strip()
    if not target:
        raise ValueError("model_or_preset must not be empty")
    with httpx.Client(timeout=timeout_s) as client:
        resp = client.post(
            f"{clean_url}/switch-model",
            headers=_headers(token),
            json={"model": target, "preset": target},
        )
    return _safe_resp(resp)


def switch_status(
    base_url: str,
    token: str | None,
    *,
    timeout_s: float = 8.0,
) -> dict[str, Any]:
    """Fetch active model and background hot-switch status from the Colab gateway."""
    clean_url = base_url.strip().rstrip("/")
    check_base_url("openai-compatible", clean_url)
    with httpx.Client(timeout=timeout_s) as client:
        resp = client.get(
            f"{clean_url}/switch-status",
            headers=_headers(token),
        )
    return _safe_resp(resp)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] not in ("switch", "status"):
        print(json.dumps({"ok": False, "error": "usage: python -m freefall.colab_ctl <switch MODEL | status>"}))
        return 2
    base_url = os.environ.get("FREEFALL_OPENAI_COMPATIBLE_BASE_URL", "").strip()
    token = os.environ.get("OPENAI_COMPATIBLE_API_KEY")
    if not base_url:
        print(json.dumps({"ok": False, "error": "FREEFALL_OPENAI_COMPATIBLE_BASE_URL is not set"}))
        return 2
    try:
        if args[0] == "switch":
            if len(args) < 2 or not args[1].strip():
                print(json.dumps({"ok": False, "error": "missing model or preset name"}))
                return 2
            res = switch_model(base_url, token, args[1])
        else:
            res = switch_status(base_url, token)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": redact(f"{type(exc).__name__}: {exc}")[:240]}))
        return 1
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
