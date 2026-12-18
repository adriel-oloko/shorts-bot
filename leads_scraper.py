#!/usr/bin/env python3
"""Scrape a YouTube video's commenters into a leads file.

Comment authors become lines in the leads.txt format:

    USERNAME,CHANNEL_NAME,CHANNEL_ID

CHANNEL_ID is the commenter's UC channel id; the post builder turns it into a
@UC{channel_id} mention, the only format YouTube's description parser links.

The file is named after the video id: https://www.youtube.com/watch?v=kaBHWdPfw40
is saved as kaBHWdPfw40.txt in the repo root.

Comments are read with yt-dlp (--write-comments). The child process gets a
sitecustomize that resolves YouTube hosts over DoH, because this box's local
resolver hands back a wrong IP for www.youtube.com.
"""
from __future__ import annotations

import concurrent.futures
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

URL_ID = re.compile(r"(?:[?&]v=|youtu\.be/|/shorts/|/embed/|/live/)([A-Za-z0-9_-]{11})")
VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
# yt-dlp's max_comments arg is a 5-tuple:
# max_comments, max_parents, max_replies, max_replies_per_thread, max_depth.
# The third field is a cap across the whole video, so keep all of them unlimited.
MAX_COMMENTS = "all,all,all,all,all"
TIMEOUT_SECONDS = 180
SKIP_USERNAMES = ("bryanandrewsmusic",)
CHANNEL_ID = re.compile(r"^UC[A-Za-z0-9_-]{22}$")

_SHIM = """
import json, socket, urllib.request

_HOSTS = {"www.youtube.com", "youtube.com", "m.youtube.com"}
_CACHE = {}
_orig = socket.getaddrinfo


def _doh(host):
    if host in _CACHE:
        return _CACHE[host]
    ips = []
    for url in (
        "https://dns.google/resolve?name=%s&type=A" % host,
        "https://cloudflare-dns.com/dns-query?name=%s&type=A" % host,
    ):
        try:
            req = urllib.request.Request(url, headers={"accept": "application/dns-json"})
            with urllib.request.urlopen(req, timeout=8) as r:
                data = json.loads(r.read().decode())
            ips = [a["data"] for a in data.get("Answer", []) if a.get("type") == 1]
            if ips:
                break
        except Exception:
            continue
    _CACHE[host] = ips
    return ips


def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if isinstance(host, str) and host.lower() in _HOSTS:
        for ip in _doh(host.lower()):
            try:
                return [_orig(ip, port, socket.AF_INET, type or socket.SOCK_STREAM, proto, flags)[0]]
            except OSError:
                continue
    return _orig(host, port, family, type, proto, flags)


socket.getaddrinfo = getaddrinfo
"""


class ScrapeError(Exception):
    pass


def video_id(value: str) -> str:
    value = (value or "").strip()
    match = URL_ID.search(value)
    if match:
        return match.group(1)
    if VIDEO_ID.fullmatch(value):
        return value
    raise ScrapeError("not a YouTube video link or id")


FEED_URL = "https://youtube.com/feeds/videos.xml?channel_id={}"
FEED_TITLE = re.compile(r"<feed[^>]*>.*?<title>(.*?)</title>", re.S)
FEED_WORKERS = 16
FEED_TIMEOUT = 10
FEED_RETRIES = 2


def parse_commenters(info: dict) -> list[dict[str, str]]:
    """Unique commenters, uploader excluded, in comment order (top first).

    username is the handle without @; channel_id is kept for the display-name
    lookup and dropped before the leads list is returned.
    """
    seen: set[str] = set()
    leads: list[dict[str, str]] = []
    for comment in info.get("comments") or []:
        if comment.get("author_is_uploader"):
            continue
        author = " ".join(str(comment.get("author") or "").split())
        if not author:
            continue
        if author.startswith("@"):
            username = author.lstrip("@").strip()
        else:
            username = str(comment.get("author_id") or "").strip()
        username = re.sub(r"[,\r\n]+", "", username).strip()
        if not username:
            continue
        if any(skip in username.lower() for skip in SKIP_USERNAMES):
            continue
        channel_id = str(comment.get("author_id") or "").strip()
        if not CHANNEL_ID.fullmatch(channel_id):
            continue                 # no channel id means the lead cannot be tagged
        key = username.lower()
        if key in seen:
            continue
        seen.add(key)
        leads.append({
            "username": username,
            "channel_name": username,
            "channel_id": channel_id,
        })
    return leads


def _feed_title(channel_id: str) -> str:
    req = urllib.request.Request(
        FEED_URL.format(channel_id),
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=FEED_TIMEOUT) as resp:
        body = resp.read().decode("utf-8", "replace")
    match = FEED_TITLE.search(body)
    if not match:
        return ""
    return " ".join(html.unescape(match.group(1)).split())


def channel_titles(channel_ids: list[str]) -> dict[str, str]:
    """Channel display name per channel id, via the channel RSS feed."""
    ids = [cid for cid in dict.fromkeys(channel_ids) if cid]

    def lookup(cid: str) -> tuple[str, str]:
        for _ in range(FEED_RETRIES):
            try:
                title = _feed_title(cid)
                if title:
                    return cid, title
            except Exception:
                continue
        return cid, ""

    titles: dict[str, str] = {}
    if not ids:
        return titles
    with concurrent.futures.ThreadPoolExecutor(max_workers=FEED_WORKERS) as pool:
        for cid, title in pool.map(lookup, ids):
            if title:
                titles[cid] = title
    return titles


def fetch_info(vid: str, timeout: int = TIMEOUT_SECONDS) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, "sitecustomize.py").write_text(_SHIM, encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONPATH"] = tmp + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        cmd = [
            sys.executable, "-m", "yt_dlp",
            "--skip-download", "--write-comments", "--dump-single-json",
            "--no-warnings", "--no-progress", "--no-update",
            "--ignore-no-formats-error",
            "--extractor-args",
            f"youtube:player_client=web_safari;comment_sort=new;max_comments={MAX_COMMENTS}",
            f"https://www.youtube.com/watch?v={vid}",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            raise ScrapeError("timed out reading comments")
        except FileNotFoundError:
            raise ScrapeError("yt-dlp is not installed")
    if proc.returncode != 0:
        errors = [ln.strip() for ln in (proc.stderr or "").splitlines() if ln.strip().startswith("ERROR:")]
        if errors:
            detail = errors[-1][len("ERROR:"):].strip()
        else:
            tail = (proc.stderr or "").strip().splitlines()
            detail = tail[-1] if tail else "yt-dlp failed"
        raise ScrapeError(detail[:300])
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise ScrapeError("yt-dlp returned unreadable output")


def scrape(url: str, root: Path) -> dict:
    """Scrape commenters of `url` and write <video_id>.txt under `root`."""
    vid = video_id(url)
    info = fetch_info(vid)
    leads = parse_commenters(info)
    if not leads:
        raise ScrapeError("no comments from other channels on that video")
    titles = channel_titles([lead["channel_id"] for lead in leads])
    for lead in leads:
        title = titles.get(lead["channel_id"], "")
        title = re.sub(r"[,\r\n]+", "", title).strip()
        if title:
            lead["channel_name"] = title
    body = "".join(
        f"{lead['username']},{lead['channel_name']},{lead['channel_id']}\n"
        if lead.get("channel_id") else f"{lead['username']},{lead['channel_name']}\n"
        for lead in leads
    )
    target = Path(root) / f"{vid}.txt"
    tmp = target.with_suffix(".txt.tmp")
    tmp.write_text(body, encoding="utf-8")
    tmp.replace(target)
    return {"file": target.name, "video_id": vid, "count": len(leads), "leads": leads}


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python3 leads_scraper.py <youtube-url-or-id>")
        return 2
    try:
        result = scrape(argv[1], Path(__file__).resolve().parent)
    except ScrapeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"{result['file']}: {result['count']} leads")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
