#!/usr/bin/env python3
"""Generate and Ed25519-sign `freefall-update.json` + `.sig` for Cosmic releases.

Usage:
  python sign-update-manifest.py --installer out-setup/Cosmic-Setup-0.4.0.exe --version 0.4.0 --notes-url https://github.com/<owner>/<repo>/releases/tag/v0.4.0 --publisher "CN=Cosmic"
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import os
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def default_private_key() -> Path:
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(local) / "Freefall" / "keys" / "cosmic_update_ed25519.pem"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--installer", required=True, help="Path to Cosmic-Setup-<ver>.exe")
    ap.add_argument("--version", required=True, help="Semver version, e.g. 0.4.0")
    ap.add_argument("--notes-url", required=True, help="HTTPS GitHub release URL")
    ap.add_argument("--publisher", default="CN=Cosmic", help="Exact Authenticode signer CN (required non-empty)")
    ap.add_argument("--key", default=str(default_private_key()), help="Ed25519 private key PEM path")
    ap.add_argument("--out-dir", default="", help="Output directory (defaults to installer folder)")
    args = ap.parse_args()

    inst = Path(args.installer).resolve()
    if not inst.is_file():
        raise SystemExit(f"Installer not found: {inst}")
    key_path = Path(args.key).resolve()
    if not key_path.is_file():
        raise SystemExit(f"Private key not found: {key_path}")

    priv = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    if not isinstance(priv, Ed25519PrivateKey):
        raise SystemExit("Key must be an Ed25519 private key.")

    data = inst.read_bytes()
    sha256_hex = hashlib.sha256(data).hexdigest().lower()
    size_bytes = len(data)
    manifest = {
        "schema": 1,
        "version": args.version,
        "tag": f"v{args.version}",
        "published": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "notes_url": args.notes_url,
        "assets": {
            "windows-x64": {
                "name": inst.name,
                "sha256": sha256_hex,
                "size": size_bytes,
                "publisher": args.publisher,
            }
        },
    }
    raw = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")
    sig_b64 = base64.b64encode(priv.sign(raw)).decode("ascii") + "\n"

    out_dir = Path(args.out_dir).resolve() if args.out_dir else inst.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    mf_path = out_dir / "freefall-update.json"
    sig_path = out_dir / "freefall-update.json.sig"
    mf_path.write_bytes(raw)
    sig_path.write_text(sig_b64, encoding="ascii")

    print(f"SIGNED_MANIFEST={mf_path}")
    print(f"SIGNED_SIG={sig_path}")
    print(f"SHA256={sha256_hex}")
    print(f"SIZE={size_bytes}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
