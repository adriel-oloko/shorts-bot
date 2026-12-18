#!/usr/bin/env python3
"""Fake YouTube/OAuth server used by the tests. Not part of the bot."""
from __future__ import annotations

import http.server
import json
import re
import threading
import uuid


class State:
    def __init__(self):
        self.mode = "ok"           # ok | quota | rate_429 | bad_token
        self.sessions: dict[str, dict] = {}
        self.uploads: list[dict] = []
        self.updates: list[dict] = []
        self.status_updates: list[dict] = []
        self.descriptions: dict[str, str] = {}
        self.drop_mentions = 0     # mention-bearing updates YouTube silently drops
        self.token_calls = 0
        self.failed_once = False


class Handler(http.server.BaseHTTPRequestHandler):
    state: State = State()

    def log_message(self, *args):
        pass

    def _send(self, code, payload=None, headers=None):
        body = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        st = self.state
        if self.path.startswith("/token"):
            st.token_calls += 1
            if st.mode == "bad_token":
                return self._send(400, {"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
            return self._send(200, {"access_token": "fake-access-token", "expires_in": 3600})
        if self.path.startswith("/upload/youtube/v3/videos"):
            if st.mode == "quota_once" and not st.failed_once:
                st.failed_once = True
                return self._send(403, {"error": {"code": 403, "message": "The request cannot be completed because you have exceeded your quota.",
                                                  "errors": [{"reason": "quotaExceeded"}]}})
            if st.mode == "quota":
                return self._send(403, {"error": {"code": 403, "message": "The request cannot be completed because you have exceeded your quota.",
                                                  "errors": [{"reason": "quotaExceeded"}]}})
            if st.mode == "rate_429":
                return self._send(429, {"error": {"code": 429, "message": "Too Many Requests", "errors": [{"reason": "rateLimitExceeded"}]}})
            sid = uuid.uuid4().hex
            st.sessions[sid] = {"received": 0, "total": int(self.headers.get("X-Upload-Content-Length", "0")),
                                "meta": json.loads(raw or b"{}"), "chunks": 0}
            host, port = self.server.server_address
            return self._send(200, {}, {"Location": f"http://{host}:{port}/session/{sid}"})
        return self._send(404, {"error": {"message": "not found"}})

    def do_PUT(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        data = self.rfile.read(length) if length else b""
        st = self.state
        if self.path.startswith("/youtube/v3/videos"):
            body = json.loads(data or b"{}")
            if "part=status" in self.path:
                st.status_updates.append({"meta": body, "query": self.path})
                return self._send(200, {"id": body.get("id"), "status": body.get("status", {})})
            st.updates.append({"meta": body, "query": self.path})
            desc = (body.get("snippet") or {}).get("description", "")
            if re.search(r"@UC[A-Za-z0-9_-]{22}", desc) and st.drop_mentions != 0:
                if st.drop_mentions > 0:
                    st.drop_mentions -= 1
                desc = re.sub(r"@UC[A-Za-z0-9_-]{22}", "", desc).strip()   # 200, mention gone
            st.descriptions[body.get("id")] = desc
            return self._send(200, {"id": body.get("id"), "snippet": body.get("snippet", {})})
        sid = self.path.rsplit("/", 1)[-1]
        sess = st.sessions.get(sid)
        if not sess:
            return self._send(404, {"error": {"message": "unknown session"}})
        cr = self.headers.get("Content-Range", "")
        # bytes START-END/TOTAL
        spec = cr.split(" ", 1)[1]
        span, total = spec.split("/")
        start_s, end_s = span.split("-")
        start, end, total = int(start_s), int(end_s), int(total)
        if start != sess["received"]:
            return self._send(400, {"error": {"message": f"bad offset {start} expected {sess['received']}"}})
        sess["received"] = end + 1
        sess["chunks"] += 1
        if sess["received"] >= total:
            st.uploads.append(sess)
            desc = ((sess["meta"].get("snippet") or {}).get("description", ""))
            st.descriptions["FAKEVIDEO123"] = desc
            return self._send(200, {"id": "FAKEVIDEO123", "snippet": {"channelId": "UC_fake_channel"}})
        return self._send(308, {}, {"Range": f"bytes=0-{end}"})

    def do_GET(self):  # noqa: N802
        if self.path.startswith("/youtube/v3/videos"):
            query = self.path.split("?", 1)[1] if "?" in self.path else ""
            params = dict(part.split("=", 1) for part in query.split("&") if "=" in part)
            vid = params.get("id", "")
            desc = self.state.descriptions.get(vid)
            items = [{"id": vid, "snippet": {"description": desc}}] if desc is not None else []
            return self._send(200, {"items": items})
        return self._send(404, {"error": {"message": "not found"}})


def start(mode: str = "ok"):
    state = State()
    state.mode = mode
    handler = type("BoundHandler", (Handler,), {"state": state})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address
    return server, state, f"http://{host}:{port}"


if __name__ == "__main__":
    server, state, base = start()
    print(base)
    threading.Event().wait()
