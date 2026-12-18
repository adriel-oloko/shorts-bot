#!/usr/bin/env python3
"""Add or re-authorise a YouTube account in accounts.json.

  python auth.py add --label work1 --project proj-a --client-secrets client_secret_xxx.json
  python auth.py add --label work1 --project proj-a --client-secrets client_secret_xxx.json --google-account you@gmail.com
  python auth.py list

The 'client-secrets' file is the OAuth client JSON you download from Google Cloud
Console (APIs & Services > Credentials > OAuth client ID > Desktop app).

Flow: opens a browser to Google's consent screen, catches the redirect on
http://127.0.0.1:PORT/, exchanges the code, stores the refresh token.

Re-run 'add' with the same --label to refresh a token that stopped working
(Testing-mode apps expire refresh tokens every 7 days).
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import os
import secrets
import sys
import threading
import urllib.parse
import webbrowser
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
ACCOUNTS = ROOT / "accounts.json"

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"
SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/youtube.force-ssl",   # videos.update (mentions)
]


def read_client_secrets(path: Path) -> tuple[str, str]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    body = raw.get("installed") or raw.get("web") or raw
    client_id, client_secret = body.get("client_id"), body.get("client_secret")
    if not client_id or not client_secret:
        raise SystemExit(f"{path} has no client_id/client_secret")
    if raw.get("web"):
        print("note: this is a 'Web' OAuth client. Add http://127.0.0.1:PORT/ to its "
              "Authorized redirect URIs or the consent screen will fail.", file=sys.stderr)
    return client_id, client_secret


class _Handler(http.server.BaseHTTPRequestHandler):
    captured: dict[str, str] = {}

    def do_GET(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        if "code" in query or "error" in query:
            captured = type(self).captured
            captured.clear()
            captured.update({k: v[0] for k, v in query.items()})
            body = b"<h2>Done. You can close this tab.</h2>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, *args):
        pass


def build_auth_url(client_id: str, redirect_uri: str, state: str, challenge: str) -> str:
    """The Google consent URL for one loopback PKCE round."""
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"


class ConsentRun:
    """One in-flight loopback consent: the url to open, then wait() for the result.

    error is "" on success (tokens then holds the token endpoint response).
    """

    def __init__(self, url: str, port: int, client_id: str, client_secret: str,
                 state: str, timeout: float = 300):
        self.url = url
        self.port = port
        self.client_id = client_id
        self.client_secret = client_secret
        self.state = state
        self.timeout = timeout
        self.tokens: dict | None = None
        self.error = ""
        self._done = threading.Event()

    def wait(self, timeout: float | None = None) -> bool:
        return self._done.wait(timeout)

    @property
    def done(self) -> bool:
        return self._done.is_set()


def _consent_worker(run: ConsentRun, server: http.server.HTTPServer, serve_thread: threading.Thread,
                    captured: dict[str, str], verifier: str, redirect_uri: str) -> None:
    """Wait for the redirect, exchange the code, record the outcome on run."""
    try:
        serve_thread.join(timeout=run.timeout)
        try:
            server.shutdown()
        finally:
            server.server_close()
        if not captured:
            run.error = "timed out waiting for the OAuth redirect"
            return
        if captured.get("error"):
            run.error = f"consent failed: {captured['error']}"
            return
        if captured.get("state") != run.state:
            run.error = "state mismatch on redirect, aborting"
            return
        resp = requests.post(
            TOKEN_URL,
            data={
                "client_id": run.client_id,
                "client_secret": run.client_secret,
                "code": captured["code"],
                "code_verifier": verifier,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
            },
            timeout=60,
        )
        if resp.status_code != 200:
            run.error = f"token exchange failed ({resp.status_code}): {resp.text[:300]}"
            return
        run.tokens = resp.json()
    except Exception as exc:  # never leave a waiter hanging
        run.error = f"{type(exc).__name__}: {exc}"
    finally:
        run._done.set()


def start_consent(client_id: str, client_secret: str, port: int, timeout: float = 300) -> ConsentRun:
    """Bind 127.0.0.1:port, build the consent URL and catch the redirect in a
    daemon thread. Does not open a browser and does not block; the caller hands
    run.url to the browser and reads run.wait()/run.tokens/run.error later.

    Raises OSError when the port is already bound (or otherwise unusable).
    """
    redirect_uri = f"http://127.0.0.1:{port}/"
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    url = build_auth_url(client_id, redirect_uri, state, challenge)
    captured: dict[str, str] = {}
    handler = type("_RunHandler", (_Handler,), {"captured": captured})
    server = http.server.HTTPServer(("127.0.0.1", port), handler)
    run = ConsentRun(url, port, client_id, client_secret, state, timeout)
    serve_thread = threading.Thread(target=server.serve_forever, daemon=True)
    serve_thread.start()
    threading.Thread(
        target=_consent_worker,
        args=(run, server, serve_thread, captured, verifier, redirect_uri),
        daemon=True,
    ).start()
    return run


def consent(client_id: str, client_secret: str, port: int) -> dict:
    run = start_consent(client_id, client_secret, port)
    print("\nOpen this URL in the browser and pick the channel's Google account:\n")
    print(run.url)
    print()
    try:
        webbrowser.open(run.url)
    except Exception:
        pass
    run.wait()
    if run.error:
        raise SystemExit(run.error)
    return run.tokens or {}


def channel_identity(access_token: str) -> tuple[str | None, str | None, str | None, str]:
    """(title, channel_id, handle, error). error is "" on success."""
    try:
        resp = requests.get(
            CHANNELS_URL,
            params={"part": "snippet", "mine": "true"},
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=30,
        )
    except Exception as exc:
        return None, None, None, f"network error: {exc}"
    if resp.status_code != 200:
        try:
            message = str((resp.json().get("error") or {}).get("message") or resp.text)
        except Exception:
            message = resp.text
        return None, None, None, f"HTTP {resp.status_code}: {message[:300]}"
    items = resp.json().get("items") or []
    if not items:
        return None, None, None, "this Google account has no YouTube channel (pick the brand account on consent)"
    snippet = items[0]["snippet"]
    return snippet.get("title") or "", items[0]["id"], snippet.get("customUrl") or "", ""


def refresh_access_token(account: dict, token_url: str = TOKEN_URL) -> tuple[str, str]:
    resp = requests.post(
        token_url,
        data={
            "client_id": account["client_id"],
            "client_secret": account["client_secret"],
            "refresh_token": account["refresh_token"],
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if resp.status_code != 200:
        return "", f"HTTP {resp.status_code}: {resp.text[:200]}"
    return resp.json().get("access_token") or "", ""


def load_file(path: Path) -> list[dict]:
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return data.get("accounts", []) if isinstance(data, dict) else data


def save_file(path: Path, accounts: list[dict]) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(accounts, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def cmd_add(args) -> int:
    client_id, client_secret = read_client_secrets(Path(args.client_secrets))
    tokens = consent(client_id, client_secret, args.port)
    if "refresh_token" not in tokens:
        print("warning: Google did not return a refresh_token. Remove the app from "
              "myaccount.google.com/permissions and run again with prompt=consent.", file=sys.stderr)
    title, channel_id, handle, error = channel_identity(tokens["access_token"])
    accounts = load_file(Path(args.accounts))
    existing = next((a for a in accounts if a.get("label") == args.label), {})
    if error:
        print(f"warning: channel identity lookup failed ({error}); keeping existing "
              f"title/id/handle for {args.label}. Enable YouTube Data API v3 in project "
              f"{args.project}, then run: python3 auth.py identify", file=sys.stderr)
    entry = {
        "label": args.label,
        "project": args.project,
        "google_account": args.google_account or "",
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": tokens.get("refresh_token", ""),
        "channel_title": title if title is not None else (existing.get("channel_title") or ""),
        "channel_id": channel_id or existing.get("channel_id") or "",
        "channel_handle": handle or existing.get("channel_handle") or "",
    }
    for i, a in enumerate(accounts):
        if a.get("label") == args.label:
            accounts[i] = {**a, **entry}
            break
    else:
        accounts.append(entry)
    save_file(Path(args.accounts), accounts)
    print(f"\nstored {args.label} in {args.accounts}  channel={title or '?'}  handle={handle or '?'}  id={channel_id or '?'}")
    print("if the app is in Testing status the token dies in 7 days; re-run this command with the same --label.")
    return 0


def cmd_list(args) -> int:
    accounts = load_file(Path(args.accounts))
    if not accounts:
        print(f"{args.accounts} has no accounts")
        return 1
    for a in accounts:
        print(f"{a['label']:<12} project={a['project']:<10} channel={a.get('channel_title') or '?'}")
    return 0


def cmd_identify(args) -> int:
    """Backfill channel_title / channel_id / channel_handle for every account
    from its stored refresh token. Run after enabling YouTube Data API v3 in a
    project that was created without it."""
    accounts = load_file(Path(args.accounts))
    if not accounts:
        print(f"{args.accounts} has no accounts")
        return 1
    failed = 0
    for a in accounts:
        token, token_error = refresh_access_token(a)
        if token_error:
            print(f"{a['label']:<12} token failed: {token_error}")
            failed += 1
            continue
        title, channel_id, handle, error = channel_identity(token)
        if error:
            print(f"{a['label']:<12} identity failed: {error}")
            failed += 1
            continue
        a["channel_title"], a["channel_id"], a["channel_handle"] = title or "", channel_id or "", handle or ""
        print(f"{a['label']:<12} {title}  {handle}  {channel_id}")
    save_file(Path(args.accounts), accounts)
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="YouTube OAuth helper for shorts-bot")
    sub = parser.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser("add", help="authorise a channel and store its refresh token")
    add.add_argument("--label", required=True)
    add.add_argument("--project", required=True)
    add.add_argument("--client-secrets", required=True)
    add.add_argument("--google-account", default="",
                     help="email of the Google account that owns this channel; groups channels in the control centre")
    add.add_argument("--port", type=int, default=8765)
    add.add_argument("--accounts", default=str(ACCOUNTS))
    add.set_defaults(func=cmd_add)
    lst = sub.add_parser("list", help="show stored accounts")
    lst.add_argument("--accounts", default=str(ACCOUNTS))
    lst.set_defaults(func=cmd_list)
    identify = sub.add_parser("identify", help="refresh channel title/id/handle from each stored token")
    identify.add_argument("--accounts", default=str(ACCOUNTS))
    identify.set_defaults(func=cmd_identify)
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
