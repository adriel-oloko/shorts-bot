#!/usr/bin/env python3
"""Write a Desktop-app client_secret JSON from the values shown in Google Auth Platform.

Google's personal-mode Clients page no longer offers a JSON download; it only
shows Client ID and Client secret as copyable text. auth.py reads the standard
Google JSON shape, so build that file here without pasting secrets into history
or chat.

  python3 make_client_secret.py                      # prompts for both values
  python3 make_client_secret.py --name personal     # -> client_secret_personal.json

Output file is chmod 600 and matches .gitignore's client_secret*.json.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def ask(label: str) -> str:
    if sys.stdin.isatty():
        value = getpass.getpass(f"{label}: ")
    else:
        value = sys.stdin.readline()
    value = value.strip()
    if not value:
        raise SystemExit(f"{label} is empty")
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--name", default="personal", help="suffix for client_secret_<name>.json")
    parser.add_argument("--out", default="", help="explicit output path")
    args = parser.parse_args()

    client_id = ask("Client ID")
    client_secret = ask("Client secret")
    if not client_id.endswith(".apps.googleusercontent.com"):
        print(f"warning: client id does not end in .apps.googleusercontent.com: {client_id}", file=sys.stderr)

    out = Path(args.out) if args.out else ROOT / f"client_secret_{args.name}.json"
    out = out.expanduser().resolve()
    payload = {
        "installed": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
            "redirect_uris": ["http://localhost"],
        }
    }
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(out)
    os.chmod(out, 0o600)
    print(f"wrote {out} (mode 600)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
