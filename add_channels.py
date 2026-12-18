#!/usr/bin/env python3
"""Authorise several YouTube channels in one run, one browser consent each.

  python3 add_channels.py chan1 chan2 chan3 chan4 chan5 chan6 \
      --project shorts-bot --client-secrets client_secret_shortsbot.json

Round per label: prints the consent URL, opens the browser, waits for the
redirect on 127.0.0.1:PORT. If the redirect cannot reach WSL (Windows browser
shows "site can't be reached" or nothing happens), copy the URL from the
address bar into --paste-file (default /tmp/oauth_redirect.txt); the script
polls that file and consumes it. Either path captures the code.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import requests

import auth

ROOT = Path(__file__).resolve().parent


def open_browser(url: str) -> None:
    if "microsoft" in Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower() and Path("/mnt/c/Windows/explorer.exe").exists():
        try:
            subprocess.Popen(["/mnt/c/Windows/explorer.exe", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except OSError:
            pass
    auth.webbrowser.open(url)


def parse_pasted(text: str) -> dict[str, str]:
    text = text.strip()
    if not text:
        return {}
    if "?" in text:
        query = urllib.parse.urlparse(text).query
    elif text.startswith("code=") or text.startswith("error=") or "code=" in text:
        query = text
    else:
        return {}
    return {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}


def consent(client_id: str, client_secret: str, port: int, timeout: int, paste_file: Path) -> dict:
    redirect_uri = f"http://127.0.0.1:{port}/"
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(auth.SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    url = f"{auth.AUTH_URL}?{urllib.parse.urlencode(params)}"

    captured: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "code" in query or "error" in query:
                captured.update({k: v[0] for k, v in query.items()})
                body = b"<h2>Done. You can close this tab.</h2>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                print(f"[listener] redirect received from {self.client_address[0]}", flush=True)
                return
            self.send_response(404)
            self.end_headers()
            print(f"[listener] probe/hit from {self.client_address[0]}: {self.path}", flush=True)

        def log_message(self, *args):
            pass

    # Bind on all interfaces: the Windows browser's 127.0.0.1 reaches WSL2 only
    # through the localhost relay, which needs the listener reachable on the
    # WSL side's non-loopback address in several WSL builds.
    server = http.server.HTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print("\nOpen this URL in the browser and pick the channel's Google account:\n", flush=True)
    print(url, flush=True)
    print(f"\n(redirect should return to 127.0.0.1:{port} automatically; if it does not, "
          f"paste the URL from the address bar into {paste_file})\n", flush=True)
    open_browser(url)

    deadline = time.time() + timeout
    next_nag = time.time() + 60
    try:
        while not captured and time.time() < deadline:
            if paste_file.exists():
                got = parse_pasted(paste_file.read_text(encoding="utf-8", errors="ignore"))
                try:
                    paste_file.unlink()
                except OSError:
                    pass
                if got:
                    captured.update(got)
                    print("[listener] code read from paste file", flush=True)
                    break
            if time.time() >= next_nag:
                left = int(deadline - time.time())
                print(f"[waiting] still waiting for the consent redirect ({left}s left)", flush=True)
                next_nag += 60
            time.sleep(0.4)
    finally:
        server.shutdown()
        server.server_close()

    if not captured:
        raise SystemExit(f"timed out after {timeout}s waiting for the OAuth redirect")
    if captured.get("error"):
        raise SystemExit(f"consent failed: {captured['error']}")
    if captured.get("state") != state:
        raise SystemExit("state mismatch on redirect, aborting")
    resp = requests.post(
        auth.TOKEN_URL,
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "code": captured["code"],
            "code_verifier": verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        },
        timeout=60,
    )
    if resp.status_code != 200:
        raise SystemExit(f"token exchange failed ({resp.status_code}): {resp.text[:300]}")
    return resp.json()


def main() -> int:
    parser = argparse.ArgumentParser(description="add several channels to accounts.json")
    parser.add_argument("labels", nargs="+")
    parser.add_argument("--project", default="shorts-bot")
    parser.add_argument("--client-secrets", default=str(ROOT / "client_secret_shortsbot.json"))
    parser.add_argument("--google-account", default="galahadbachenko@gmail.com")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--paste-file", default="/tmp/oauth_redirect.txt")
    parser.add_argument("--accounts", default=str(auth.ACCOUNTS))
    args = parser.parse_args()

    client_id, client_secret = auth.read_client_secrets(Path(args.client_secrets))
    accounts_path = Path(args.accounts)
    paste_file = Path(args.paste_file)

    for i, label in enumerate(args.labels, 1):
        print(f"\n=== [{i}/{len(args.labels)}] {label}: pick this channel's account in the browser ===", flush=True)
        try:
            tokens = consent(client_id, client_secret, args.port, args.timeout, paste_file)
        except SystemExit as exc:
            print(f"stopped at {label}: {exc}", file=sys.stderr)
            print("remaining labels not attempted: " + " ".join(args.labels[i - 1:]), file=sys.stderr)
            return 1
        if "refresh_token" not in tokens:
            print(f"warning: no refresh_token for {label}", file=sys.stderr)
        title, channel_id, handle = auth.channel_identity(tokens["access_token"])
        accounts = auth.load_file(accounts_path)
        entry = {
            "label": label,
            "project": args.project,
            "google_account": args.google_account,
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": tokens.get("refresh_token", ""),
            "channel_title": title or "",
            "channel_id": channel_id or "",
            "channel_handle": handle or "",
        }
        for j, a in enumerate(accounts):
            if a.get("label") == label:
                accounts[j] = {**a, **entry}
                break
        else:
            accounts.append(entry)
        auth.save_file(accounts_path, accounts)
        print(f"stored {label}: title={title or '?'} handle={handle or '?'} id={channel_id or '?'}", flush=True)

    print("\nall done:")
    for a in auth.load_file(accounts_path):
        print(f"  {a['label']:<8} {a.get('channel_title') or '?':<24} {a.get('channel_handle') or '?':<28} {a.get('channel_id') or '?'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
