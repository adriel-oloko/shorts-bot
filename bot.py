#!/usr/bin/env python3
"""YouTube Shorts posting bot.

One process, N accounts, per-project daily quota, per-account cooldown.

  python bot.py dry-run      check config, assets, eligibility. no network.
  python bot.py once         attempt a single post, then exit.
  python bot.py status       print account and project state.
  python bot.py run          loop forever.

Rate limit behaviour: on a quota/rate error the account is put on a 30 hour
cooldown, the loop pauses for 60 minutes, and the next post uses another
account. Both numbers live in config.json.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import mimetypes
import random
import re
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import requests
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
PT = ZoneInfo("America/Los_Angeles")

# Module level so tests can point these at a fake server.
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"

# YouTube's description parser only links channel mentions written as
# @UC{channelId}; plain @handles stay plain text. videos.insert does not run
# mention parsing at all, so a mention post is uploaded first and then
# re-saved with videos.update (which parses only if the description differs).
MENTION_RE = re.compile(r"@UC[A-Za-z0-9_-]{22}(?![A-Za-z0-9_-])")

VIDEO_EXTS = {".mp4", ".mov", ".webm", ".mkv", ".m4v"}
TS_FMT = "%Y-%m-%dT%H:%M:%SZ"

DEFAULTS: dict[str, Any] = {
    "privacy": "public",
    "made_for_kids": False,
    "category_id": "24",
    "daily_limit_per_project": 100,
    "per_minute_limit": 95,
    "rate_limit_pause_minutes": 60,
    "rate_limit_cooldown_hours": 30,
    "min_gap_minutes": 45,
    "max_gap_minutes": 180,
    "chunk_size_mb": 8,
    "description_template": "{text}\n\n{tags}",
    "title_max_chars": 100,
    "device_post_limit": 500,
    "channel_throttle_min_posts": 10,
    "channel_throttle_max_posts": 15,
}

# Presence of this file in the videos folder suspends the device post throttle.
THROTTLE_EXEMPT_FILE = "GULDER.txt"

log = logging.getLogger("shorts-bot")


# ---------------------------------------------------------------- time helpers

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime(TS_FMT)


def parse_iso(text: str | None) -> datetime | None:
    if not text:
        return None
    return datetime.strptime(text, TS_FMT).replace(tzinfo=timezone.utc)


def pt_day_start_utc(now: datetime) -> datetime:
    pt = now.astimezone(PT)
    midnight = pt.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(timezone.utc)


def next_pt_midnight_utc(now: datetime) -> datetime:
    return pt_day_start_utc(now) + timedelta(days=1)


# -------------------------------------------------------------------- config

def load_config(path: Path) -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    if path.exists():
        cfg.update(json.loads(path.read_text(encoding="utf-8")))
    return cfg


def load_accounts(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        raise SystemExit(f"missing {path}. Run: python auth.py add --label NAME --project PROJ --client-secrets FILE")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        raw = raw.get("accounts", [])
    accounts, seen = [], set()
    for i, a in enumerate(raw):
        missing = [k for k in ("label", "project", "client_id", "client_secret", "refresh_token") if not a.get(k)]
        if missing:
            raise SystemExit(f"account #{i + 1} in {path.name} is missing: {', '.join(missing)}")
        if a["label"] in seen:
            raise SystemExit(f"duplicate account label in {path.name}: {a['label']}")
        seen.add(a["label"])
        accounts.append({k: str(v) for k, v in a.items() if v is not None})
    if not accounts:
        raise SystemExit(f"{path.name} has no accounts")
    return accounts


def load_captions(root: Path) -> list[dict[str, Any]]:
    jsonl, txt = root / "captions.jsonl", root / "captions.txt"
    captions: list[dict[str, Any]] = []
    if jsonl.exists():
        for n, line in enumerate(jsonl.read_text(encoding="utf-8").splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError as exc:
                raise SystemExit(f"captions.jsonl line {n}: bad JSON ({exc})")
            text = str(entry.get("text", "")).strip()
            if not text:
                continue
            tags = [str(t).strip() for t in entry.get("tags", []) if str(t).strip()]
            captions.append({"text": text, "tags": tags})
    elif txt.exists():
        for line in txt.read_text(encoding="utf-8").splitlines():
            if line.strip():
                captions.append({"text": line.strip(), "tags": []})
    else:
        raise SystemExit(f"no captions file. Add {jsonl.name} or {txt.name}")
    if not captions:
        raise SystemExit("captions file has no usable captions")
    return captions


def load_videos(vdir: Path) -> list[Path]:
    videos = sorted(p for p in vdir.glob("*") if p.suffix.lower() in VIDEO_EXTS and p.stat().st_size > 0)
    if not videos:
        raise SystemExit(f"no videos in {vdir} (extensions: {', '.join(sorted(VIDEO_EXTS))})")
    return videos


def build_title(caption: dict[str, Any], cfg: dict[str, Any]) -> str:
    text = " ".join(caption["text"].split())
    text = text.replace("<", "").replace(">", "").strip()
    limit = int(cfg["title_max_chars"])
    if len(text) > limit:
        text = text[: limit - 3].rstrip() + "..."
    return text


def build_description(caption: dict[str, Any], cfg: dict[str, Any]) -> str:
    """Description from the config template. Tokens: {text} {tags}.

    A template line whose only content is a token that resolves to nothing is
    dropped, so an empty {tags} does not leave a blank line behind.
    """
    template = str(cfg.get("description_template") or "{text}\n\n{tags}")
    tokens = {
        "{text}": " ".join(caption["text"].split()),
        "{tags}": " ".join(t if t.startswith("@") else "@" + t for t in caption["tags"]),
    }
    lines: list[str] = []
    for line in template.split("\n"):
        replaced, had_token = line, False
        for token, value in tokens.items():
            if token in line:
                had_token = True
                replaced = replaced.replace(token, value)
        if had_token and not replaced.strip():
            continue
        lines.append(replaced)
    out = "\n".join(lines)
    out = re.sub(r"[ \t]+\n", "\n", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


# ------------------------------------------------------------ onscreen text

FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/ubuntu/Ubuntu-B.ttf",
)


def find_font() -> str:
    for path in FONT_CANDIDATES:
        if Path(path).exists():
            return path
    found = subprocess.run(["fc-match", "-f", "%{file}", "sans:bold"], capture_output=True, text=True)
    if found.returncode == 0 and Path(found.stdout.strip()).exists():
        return found.stdout.strip()
    raise ApiError("fatal", "no bold font found for onscreen text")


def wrap_text(text: str, width: int = 22) -> str:
    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if len(candidate) <= width:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    return "\n".join(lines)


_SIZE_CACHE: dict[str, tuple[int, int]] = {}


def video_size(path: Path) -> tuple[int, int] | None:
    """Pixel size of the first video stream, via ffprobe."""
    key = f"{path}:{path.stat().st_size}"
    if key in _SIZE_CACHE:
        return _SIZE_CACHE[key]
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        width, height = (int(v) for v in out.stdout.strip().split(",")[:2])
    except Exception:
        return None
    if width <= 0 or height <= 0:
        return None
    _SIZE_CACHE[key] = (width, height)
    return width, height


ONSCREEN_TOP = 0.055        # top of the text block, as a fraction of clip height
ONSCREEN_WIDTH = 0.70       # widest line, as a fraction of clip width
ONSCREEN_BLOCK_MAX = 0.27   # tallest text block, as a fraction of clip height
ONSCREEN_LAYOUT = "top-box-1"

def layout_onscreen(text: str, src: Path) -> tuple[list[str], int]:
    """Wrap the text inside the top box of the clip and pick a font size that
    scales with it. Explicit newlines start a new line. Long copy shrinks the
    font step by step (down to 4.5% of the width) to fit five lines within the
    box; past that the last line is cut with an ellipsis so it cannot cover
    the whole frame.
    """
    size = video_size(src)
    width = size[0] if size else 1080
    height = size[1] if size else 1920
    base = max(18, int(round(width * 0.075)))
    floor = max(14, int(round(width * 0.045)))
    max_lines = 5
    paragraphs = [line.strip() for line in str(text).splitlines() if line.strip()] or [""]
    fontsize = base
    max_chars = 6
    lines: list[str] = []
    while True:
        max_chars = max(6, int((width * ONSCREEN_WIDTH) / (fontsize * 0.58)))
        lines = []
        for para in paragraphs:
            lines.extend(wrap_text(para, max_chars).split("\n"))
        advance = int(round(fontsize * 1.18))
        block = (min(len(lines), max_lines) - 1) * advance + fontsize
        fits = len(lines) <= max_lines and block <= height * ONSCREEN_BLOCK_MAX
        if fits or fontsize <= floor:
            break
        fontsize = max(floor, int(fontsize * 0.9))
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[max_lines - 1] = lines[max_lines - 1][: max(0, max_chars - 2)].rstrip() + "…"
    return lines, fontsize


def onscreen_text_for(video: Path) -> str:
    """Text the operator set for this clip, stored as videos/<stem>.json."""
    sidecar = video.with_suffix(".json")
    if not sidecar.exists():
        return ""
    try:
        return str(json.loads(sidecar.read_text(encoding="utf-8")).get("onscreen_text") or "").strip()
    except Exception:
        return ""


def set_onscreen_text(video: Path, text: str) -> None:
    sidecar = video.with_suffix(".json")
    payload = json.loads(sidecar.read_text(encoding="utf-8")) if sidecar.exists() else {}
    payload["onscreen_text"] = text.strip()
    sidecar.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def build_onscreen_filters(textfiles: list[Path], font: str, fontsize: int) -> str:
    """One drawtext per line. A single drawtext over a multi-line textfile draws
    the newline as a tofu glyph in ffmpeg 8, so each line gets its own filter."""
    border = max(2, int(round(fontsize * 0.11)))
    shadow = max(1, int(round(fontsize * 0.07)))
    advance = int(round(fontsize * 1.18))
    parts = []
    for i, textfile in enumerate(textfiles):
        safe = str(textfile).replace("\\", "/").replace(":", r"\:")
        y = f"h*{ONSCREEN_TOP}" if i == 0 else f"h*{ONSCREEN_TOP}+{i * advance}"
        parts.append(
            f"drawtext=fontfile={font}:textfile={safe}:fontcolor=white:fontsize={fontsize}"
            f":borderw={border}:bordercolor=black@0.9:shadowx=0:shadowy={shadow}:shadowcolor=black@0.5"
            f":x=(w-text_w)/2:y={y}"
        )
    return ",".join(parts)


def write_line_files(lines: list[str], render_dir: Path, prefix: str, digest: str) -> list[Path]:
    render_dir.mkdir(parents=True, exist_ok=True)
    files = []
    for i, line in enumerate(lines):
        path = render_dir / f"{prefix}-{digest}-{i}.txt"
        path.write_text(line, encoding="utf-8")   # no trailing newline: that becomes a glyph
        files.append(path)
    return files


def render_digest(src: Path, text: str) -> str:
    return hashlib.sha1(f"{ONSCREEN_LAYOUT}:{src.stat().st_size}:{src.name}:{text}".encode()).hexdigest()[:12]


def clear_render_cache(src: Path, text: str, state_dir: Path) -> None:
    """Drop the cached render for this clip + copy (rendered file, its line
    textfiles and the preview frame) once the post has gone out clean."""
    render_dir = state_dir / "render"
    if not render_dir.exists():
        return
    digest = render_digest(src, text)
    for path in render_dir.glob(f"*{digest}*"):
        try:
            path.unlink()
        except OSError:
            pass


def render_onscreen(src: Path, text: str, dest: Path, state_dir: Path) -> Path:
    """Burn text into a copy of the clip. Cached by (clip size, text)."""
    digest = render_digest(src, text)
    render_dir = state_dir / "render"
    render_dir.mkdir(parents=True, exist_ok=True)
    dest = dest.with_name(f"{dest.stem}-{digest}{dest.suffix}")
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    lines, fontsize = layout_onscreen(text, src)
    vf = build_onscreen_filters(write_line_files(lines, render_dir, "text", digest), find_font(), fontsize)
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
        "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", str(dest),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0 or not dest.exists():
        raise ApiError("fatal", f"onscreen render failed: {result.stderr.strip()[:300]}")
    return dest


def render_preview(src: Path, text: str, dest: Path, state_dir: Path) -> Path:
    """Single frame with the same drawtext, for the console preview."""
    digest = render_digest(src, text)
    render_dir = state_dir / "render"
    render_dir.mkdir(parents=True, exist_ok=True)
    dest = dest.with_name(f"preview-{digest}{dest.suffix}")
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    lines, fontsize = layout_onscreen(text, src)
    vf = build_onscreen_filters(write_line_files(lines, render_dir, "preview-text", digest), find_font(), fontsize)
    for seek in ("0.4", "0"):
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", seek,
            "-i", str(src), "-frames:v", "1", "-vf", vf, str(dest),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0 and dest.exists() and dest.stat().st_size > 0:
            return dest
    raise ApiError("fatal", f"preview render failed: {result.stderr.strip()[:300]}")


# ---------------------------------------------------------------------- store

PROJECT_QUOTA_RE = re.compile(r"quota exceeded for quota metric 'video uploads'", re.I)


def is_project_quota_error(text: str | None) -> bool:
    """True for YouTube's per-project daily insert-quota error."""
    return bool(text and PROJECT_QUOTA_RE.search(text))


def clear_stale_quota_cooldowns(store: "Store", accounts: Iterable[dict[str, str]], now: datetime, limit: int) -> None:
    """Drop a project-quota cooldown only when the account now points at a
    different project (the park belonged to a retired project's bucket).

    The local ledger's insert count is not evidence that YouTube's bucket has
    room: YouTube starts answering quota-exceeded while our count is still a
    couple of inserts short (failed inserts are not counted, and a row whose
    follow-up update failed still spent one). Unparking on that reading retries
    the capped account in a loop, spending quota on every tick. The cooldown
    runs its full length instead; a day's park outlives the PT reset anyway.
    """
    for acct in accounts:
        row = store.get_account(acct["label"])
        if row is None or not row["cooldown_until"] or not is_project_quota_error(row["last_error"]):
            continue
        if row["project"] != acct["project"]:
            store.clear_cooldown(acct["label"])


SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    label TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    cooldown_until TEXT,
    needs_reauth INTEGER NOT NULL DEFAULT 0,
    channel_id TEXT,
    last_error TEXT
);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL,
    project TEXT NOT NULL,
    video TEXT NOT NULL,
    video_id TEXT,
    caption TEXT,
    status TEXT NOT NULL,
    error TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_posts_created ON posts(created_at);
CREATE INDEX IF NOT EXISTS idx_posts_project_created ON posts(project, created_at);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def sync_accounts(self, accounts: Iterable[dict[str, str]]) -> None:
        for a in accounts:
            row = self.get_account(a["label"])
            if row is not None and row["project"] != a["project"] \
                    and is_project_quota_error(row["last_error"]):
                # the park was the old project's daily insert quota; a new
                # project has its own 100/day bucket, so the cooldown is stale
                self.conn.execute(
                    "UPDATE accounts SET cooldown_until = NULL, last_error = NULL WHERE label = ?",
                    (a["label"],),
                )
            self.conn.execute(
                "INSERT INTO accounts (label, project) VALUES (?, ?) "
                "ON CONFLICT(label) DO UPDATE SET project = excluded.project",
                (a["label"], a["project"]),
            )
        self.conn.commit()

    def all_accounts(self) -> list[sqlite3.Row]:
        return list(self.conn.execute("SELECT * FROM accounts ORDER BY label"))

    def get_account(self, label: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM accounts WHERE label = ?", (label,)).fetchone()

    def set_cooldown(self, label: str, until: str, reason: str) -> None:
        self.conn.execute(
            "UPDATE accounts SET cooldown_until = ?, last_error = ? WHERE label = ?", (until, reason, label)
        )
        self.conn.commit()

    def clear_cooldown(self, label: str) -> None:
        self.conn.execute(
            "UPDATE accounts SET cooldown_until = NULL, last_error = NULL WHERE label = ?", (label,)
        )
        self.conn.commit()

    def mark_reauth(self, label: str, flag: bool, reason: str = "") -> None:
        self.conn.execute(
            "UPDATE accounts SET needs_reauth = ?, last_error = ? WHERE label = ?",
            (1 if flag else 0, reason or None, label),
        )
        self.conn.commit()

    def set_channel_id(self, label: str, channel_id: str) -> None:
        self.conn.execute("UPDATE accounts SET channel_id = ? WHERE label = ?", (channel_id, label))
        self.conn.commit()

    def record_post(
        self, account: str, project: str, video: str, video_id: str | None,
        caption: str, status: str, error: str | None, created_at: str,
    ) -> None:
        self.conn.execute(
            "INSERT INTO posts (account, project, video, video_id, caption, status, error, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (account, project, video, video_id, caption, status, error, created_at),
        )
        self.conn.commit()

    def count_ok_since(self, project: str, since_iso: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM posts WHERE project = ? AND status = 'ok' AND created_at >= ?",
            (project, since_iso),
        ).fetchone()
        return int(row["n"])

    def count_ok_last_minutes(self, project: str, minutes: int, now: datetime) -> int:
        since = iso(now - timedelta(minutes=minutes))
        return self.count_ok_since(project, since)

    def count_upload_since(self, project: str, since_iso: str) -> int:
        """Uploads that consumed a videos.insert call since the given time.

        Every insert spends one of the 100 daily insert calls, including posts
        that uploaded and then failed the mention or the publish step, so count
        any row that produced a video id, not only the clean ones.
        """
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM posts WHERE project = ? AND created_at >= ? "
            "AND (status = 'ok' OR video_id IS NOT NULL)",
            (project, since_iso),
        ).fetchone()
        return int(row["n"])

    def count_upload_last_minutes(self, project: str, minutes: int, now: datetime) -> int:
        return self.count_upload_since(project, iso(now - timedelta(minutes=minutes)))

    def count_device_uploads(self) -> int:
        """Every upload this device has made, across all accounts and projects."""
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM posts WHERE status = 'ok' OR video_id IS NOT NULL"
        ).fetchone()
        return int(row["n"])

    def count_account_uploads_since(self, label: str, since_iso: str) -> int:
        """Uploads by one channel since the given time, for the post throttle."""
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM posts WHERE account = ? AND created_at >= ? "
            "AND (status = 'ok' OR video_id IS NOT NULL)",
            (label, since_iso),
        ).fetchone()
        return int(row["n"])

    def last_ok(self, label: str) -> str | None:
        row = self.conn.execute(
            "SELECT created_at FROM posts WHERE account = ? AND status = 'ok' ORDER BY id DESC LIMIT 1", (label,)
        ).fetchone()
        return row["created_at"] if row else None

    def recent(self, limit: int = 10) -> list[sqlite3.Row]:
        return list(self.conn.execute("SELECT * FROM posts ORDER BY id DESC LIMIT ?", (limit,)))

    def kv_get(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def kv_set(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.conn.commit()

    def kv_delete(self, key: str) -> None:
        self.conn.execute("DELETE FROM kv WHERE key = ?", (key,))
        self.conn.commit()

    def clear_throttle_cycles(self) -> None:
        """Drop every per-channel post-throttle counter."""
        self.conn.execute("DELETE FROM kv WHERE key LIKE 'throttle:%'")
        self.conn.commit()


# ----------------------------------------------------------------------- api

class ApiError(Exception):
    def __init__(self, kind: str, message: str, status: int | None = None):
        super().__init__(message)
        self.kind = kind          # rate_limit | reauth | transient | fatal
        self.message = message
        self.status = status


RATE_LIMIT_MARKERS = (
    "quotaexceeded", "ratelimitexceeded", "userratelimitexceeded", "dailylimitexceeded",
    "uploadlimitexceeded", "toomanyrequests", "too many requests", "rate limit", "quota",
)


def classify_error(status: int | None, body_text: str) -> tuple[str, str]:
    reason, message = "", ""
    try:
        data = json.loads(body_text)
        err = data.get("error", data)
        if isinstance(err, dict):
            message = str(err.get("message") or "")
            errors = err.get("errors") or []
            if errors and isinstance(errors, list) and isinstance(errors[0], dict):
                reason = str(errors[0].get("reason") or "")
    except Exception:
        message = (body_text or "")[:300]
    blob = f"{reason} {message}".lower()
    text = message or f"HTTP {status}"
    if status == 403 and any(m in blob for m in (
        "has not been used in project", "accessnotconfigured", "service_disabled",
    )):
        # a project with the YouTube Data API switched off, not the lead's fault
        return "not_configured", text
    if status == 429 or any(m in blob for m in RATE_LIMIT_MARKERS):
        # 400/403 quota errors and 429s all take the same path
        return "rate_limit", text
    if status == 401 or "invalid_grant" in blob:
        return "reauth", text
    if status is not None and status >= 500:
        return "transient", text
    return "fatal", text


def refresh_access_token(account: dict[str, str], session: requests.Session) -> tuple[str, float]:
    resp = session.post(
        OAUTH_TOKEN_URL,
        data={
            "client_id": account["client_id"],
            "client_secret": account["client_secret"],
            "refresh_token": account["refresh_token"],
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if resp.status_code != 200:
        kind, message = classify_error(resp.status_code, resp.text)
        if kind == "fatal":
            kind = "reauth"   # a rejected refresh token means consent is gone
        raise ApiError(kind, message, resp.status_code)
    payload = resp.json()
    return payload["access_token"], time.time() + int(payload.get("expires_in", 3600))


class TokenCache:
    def __init__(self) -> None:
        self._cache: dict[str, tuple[str, float]] = {}

    def get(self, account: dict[str, str], session: requests.Session) -> str:
        hit = self._cache.get(account["label"])
        if hit and hit[1] > time.time() + 60:
            return hit[0]
        token, expires = refresh_access_token(account, session)
        self._cache[account["label"]] = (token, expires)
        return token

    def invalidate(self, label: str) -> None:
        self._cache.pop(label, None)


def upload_video(
    session: requests.Session, token: str, video_path: Path, title: str, description: str,
    cfg: dict[str, Any], chunk_bytes: int, privacy: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Resumable upload, chunked with retries. Returns (video_id, api_payload)."""
    size = video_path.stat().st_size
    if size == 0:
        raise ApiError("fatal", f"{video_path.name} is empty")
    mime = mimetypes.guess_type(str(video_path))[0] or "video/mp4"
    metadata = {
        "snippet": {"title": title, "description": description, "categoryId": str(cfg["category_id"])},
        "status": {
            "privacyStatus": str(privacy or cfg["privacy"]),
            "selfDeclaredMadeForKids": bool(cfg["made_for_kids"]),
        },
    }
    init = session.post(
        UPLOAD_URL,
        params={"uploadType": "resumable", "part": "snippet,status"},
        json=metadata,
        headers={
            "Authorization": f"Bearer {token}",
            "X-Upload-Content-Length": str(size),
            "X-Upload-Content-Type": mime,
        },
        timeout=60,
    )
    if init.status_code not in (200, 201):
        kind, message = classify_error(init.status_code, init.text)
        raise ApiError(kind, message, init.status_code)
    location = init.headers.get("Location")
    if not location:
        raise ApiError("fatal", "resumable init returned no Location header")

    offset = 0
    with video_path.open("rb") as fh:
        while offset < size:
            fh.seek(offset)
            data = fh.read(min(chunk_bytes, size - offset))
            end = offset + len(data) - 1
            headers = {
                "Content-Range": f"bytes {offset}-{end}/{size}",
                "Content-Type": mime,
                "Content-Length": str(len(data)),
            }
            last_error: ApiError | None = None
            progress = False
            for attempt in range(1, 5):
                try:
                    resp = session.put(location, data=data, headers=headers, timeout=300)
                except requests.RequestException as exc:
                    last_error = ApiError("transient", f"network error: {exc}")
                    time.sleep(min(2 ** attempt, 30))
                    continue
                if resp.status_code in (200, 201):
                    payload = resp.json()
                    video_id = payload.get("id")
                    if not video_id:
                        raise ApiError("fatal", "upload finished without a video id")
                    return video_id, payload
                if resp.status_code == 308:
                    rng = resp.headers.get("Range")
                    if rng and "-" in rng:
                        try:
                            offset = int(rng.split("-")[1]) + 1
                        except ValueError:
                            offset = end + 1
                    else:
                        offset = end + 1
                    if offset <= end - (len(data) - 1):   # no forward progress, force it
                        offset = end + 1
                    progress = True
                    break
                kind, message = classify_error(resp.status_code, resp.text)
                if kind == "transient":
                    last_error = ApiError(kind, message, resp.status_code)
                    time.sleep(min(2 ** attempt, 30))
                    continue
                raise ApiError(kind, message, resp.status_code)
            if not progress:
                raise last_error or ApiError("transient", "chunk upload failed after retries")
    raise ApiError("fatal", "upload loop exited without completion")


def update_video_description(
    session: requests.Session, token: str, video_id: str, title: str, description: str,
    cfg: dict[str, Any],
) -> None:
    """videos.update(part=snippet) to re-save the description.

    This is what makes @UC{channelId} mentions clickable: videos.insert stores
    the description verbatim without mention parsing, videos.update parses it
    when the new description differs from the stored one.
    """
    body = {
        "id": video_id,
        "snippet": {
            "title": title,
            "description": description,
            "categoryId": str(cfg["category_id"]),
        },
    }
    last_error: ApiError | None = None
    for attempt in range(1, 5):
        try:
            resp = session.put(
                VIDEOS_URL,
                params={"part": "snippet"},
                json=body,
                headers={"Authorization": f"Bearer {token}"},
                timeout=60,
            )
        except requests.RequestException as exc:
            last_error = ApiError("transient", f"network error: {exc}")
            time.sleep(min(2 ** attempt, 30))
            continue
        if resp.status_code in (200, 204):
            return
        kind, message = classify_error(resp.status_code, resp.text)
        if kind == "transient":
            last_error = ApiError(kind, message, resp.status_code)
            time.sleep(min(2 ** attempt, 30))
            continue
        raise ApiError(kind, message, resp.status_code)
    raise last_error or ApiError("transient", "description update failed after retries")


def set_video_privacy(
    session: requests.Session, token: str, video_id: str, cfg: dict[str, Any],
) -> None:
    """videos.update(part=status) to flip the configured privacy (private -> public).

    Used so the mention is already in the description when the video goes public:
    the publish transition is what can notify a mentioned channel, a later
    description edit on an already-public Short never notified in testing.
    """
    body = {
        "id": video_id,
        "status": {
            "privacyStatus": str(cfg["privacy"]),
            "selfDeclaredMadeForKids": bool(cfg["made_for_kids"]),
        },
    }
    last_error: ApiError | None = None
    for attempt in range(1, 5):
        try:
            resp = session.put(
                VIDEOS_URL,
                params={"part": "status"},
                json=body,
                headers={"Authorization": f"Bearer {token}"},
                timeout=60,
            )
        except requests.RequestException as exc:
            last_error = ApiError("transient", f"network error: {exc}")
            time.sleep(min(2 ** attempt, 30))
            continue
        if resp.status_code in (200, 204):
            return
        kind, message = classify_error(resp.status_code, resp.text)
        if kind == "transient":
            last_error = ApiError(kind, message, resp.status_code)
            time.sleep(min(2 ** attempt, 30))
            continue
        raise ApiError(kind, message, resp.status_code)
    raise last_error or ApiError("transient", "privacy update failed after retries")


def fetch_video_description(session: requests.Session, token: str, video_id: str) -> str | None:
    """Read the stored snippet description back (videos.list, 1 quota unit)."""
    last_error: ApiError | None = None
    for attempt in range(1, 4):
        try:
            resp = session.get(
                VIDEOS_URL,
                params={"part": "snippet", "id": video_id},
                headers={"Authorization": f"Bearer {token}"},
                timeout=60,
            )
        except requests.RequestException as exc:
            last_error = ApiError("transient", f"network error: {exc}")
            time.sleep(min(2 ** attempt, 30))
            continue
        if resp.status_code == 200:
            items = (resp.json() or {}).get("items") or []
            if not items:
                return None
            return ((items[0].get("snippet") or {}).get("description"))
        kind, message = classify_error(resp.status_code, resp.text)
        if kind == "transient":
            last_error = ApiError(kind, message, resp.status_code)
            time.sleep(min(2 ** attempt, 30))
            continue
        raise ApiError(kind, message, resp.status_code)
    raise last_error or ApiError("transient", "description fetch failed after retries")


def mention_is_live(stored: str | None, draft: str) -> bool:
    """True when the stored description kept the channel mention.

    YouTube can answer 200 to videos.update and still store the description with
    the @UC token discarded, which leaves the mention-free text we uploaded
    (stored == draft). When the mention survives, YouTube rewrites the token to
    the channel handle (@name) or keeps it, so the stored text opens with "@"
    and differs from the draft.
    """
    if not stored:
        return False
    return stored.strip().startswith("@") and stored.strip() != draft.strip()


# ----------------------------------------------------------------------- bot

@dataclass
class Outcome:
    ok: bool
    kind: str
    account: str | None = None
    video_id: str | None = None
    detail: str = ""


class Bot:
    def __init__(
        self, cfg: dict[str, Any], accounts: list[dict[str, str]], captions: list[dict[str, Any]],
        videos: list[Path], store: Store, session: requests.Session | None = None,
        now_fn: Callable[[], datetime] | None = None, rng: random.Random | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        state_dir: Path | None = None,
    ):
        self.cfg = cfg
        self.accounts = accounts
        self.captions = captions
        self.videos = videos
        self.store = store
        self.state_dir = state_dir or (ROOT / "state")
        self.session = session or requests.Session()
        self.now = now_fn or utcnow
        self.rng = rng or random.Random()
        self.sleep = sleep_fn or time.sleep
        self.tokens = TokenCache()
        self.chunk_bytes = max(1, int(cfg["chunk_size_mb"])) * 1024 * 1024
        self.pause_until: datetime | None = None
        self.next_post_at: datetime = self.now()
        self.store.sync_accounts(accounts)

    # device post throttle ------------------------------------------------
    def videos_dir(self) -> Path:
        if self.videos:
            return Path(self.videos[0]).parent
        return self.state_dir.parent / "videos"

    def throttle_exempt(self) -> bool:
        """True while GULDER.txt sits in the videos folder."""
        return (self.videos_dir() / THROTTLE_EXEMPT_FILE).exists()

    def _throttle_armed(self) -> bool:
        """True when the device is past device_post_limit and not exempted.

        Once the device has made device_post_limit posts every channel is
        limited to a random channel_throttle_min_posts..channel_throttle_max_posts
        allowance per cycle and then parked for the usual park time. While the
        throttle is off (exempted or under the device limit) the per-channel
        cycles are dropped, so a channel always starts a full allowance when the
        throttle comes back on.
        """
        off = self.throttle_exempt() or \
            self.store.count_device_uploads() < int(self.cfg["device_post_limit"])
        if off:
            if self.store.kv_get("throttle_off") != "1":
                self.store.clear_throttle_cycles()
                self.store.kv_set("throttle_off", "1")
            return False
        if self.store.kv_get("throttle_off") == "1":
            self.store.kv_delete("throttle_off")
        return True

    def _new_throttle_cycle(self, start: datetime) -> dict[str, Any]:
        lo = int(self.cfg["channel_throttle_min_posts"])
        hi = int(self.cfg["channel_throttle_max_posts"])
        quota = self.rng.randint(min(lo, hi), max(lo, hi))
        return {"quota": quota, "since": iso(start)}

    def _throttle_cycle(self, label: str, now: datetime) -> dict[str, Any]:
        raw = self.store.kv_get(f"throttle:{label}")
        try:
            cycle = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            cycle = None
        if not isinstance(cycle, dict) or "quota" not in cycle or "since" not in cycle:
            cycle = self._new_throttle_cycle(now)
            self.store.kv_set(f"throttle:{label}", json.dumps(cycle))
        return cycle

    def _throttle_channel(self, acct: dict[str, str], now: datetime) -> bool:
        """Park a channel that used its allowance for this cycle.

        Returns True when the channel is throttled now. The next cycle opens at
        the park expiry, with a fresh quota drawn from the configured range.
        """
        label = acct["label"]
        cycle = self._throttle_cycle(label, now)
        used = self.store.count_account_uploads_since(label, cycle["since"])
        quota = int(cycle["quota"])
        if used < quota:
            return False
        cooldown = now + timedelta(hours=float(self.cfg["rate_limit_cooldown_hours"]))
        reason = f"device post throttle: {used}/{quota} posts since {cycle['since']}"
        self.store.set_cooldown(label, iso(cooldown), reason[:500])
        self.store.kv_set(f"throttle:{label}", json.dumps(self._new_throttle_cycle(cooldown)))
        log.warning("throttled %s: %s | parked until %s", label, reason, iso(cooldown))
        return True

    # eligibility ---------------------------------------------------------
    def eligible(self, now: datetime) -> list[dict[str, str]]:
        day_start = iso(pt_day_start_utc(now))
        limit = int(self.cfg["daily_limit_per_project"])
        per_minute = int(self.cfg["per_minute_limit"])
        clear_stale_quota_cooldowns(self.store, self.accounts, now, limit)
        throttled = self._throttle_armed()
        state = {r["label"]: r for r in self.store.all_accounts()}
        out = []
        for acct in self.accounts:
            row = state.get(acct["label"])
            if row is None or row["needs_reauth"]:
                continue
            cooldown = parse_iso(row["cooldown_until"])
            if cooldown and cooldown > now:
                continue
            if throttled and self._throttle_channel(acct, now):
                continue
            if self.store.count_upload_since(acct["project"], day_start) >= limit:
                continue
            if per_minute and self.store.count_upload_last_minutes(acct["project"], 1, now) >= per_minute:
                continue
            out.append(acct)
        return out

    def next_wake(self, now: datetime) -> datetime:
        """Earliest moment some account can post again. now+15m if nothing will."""
        if self.eligible(now):
            return now
        limit = int(self.cfg["daily_limit_per_project"])
        day_start = iso(pt_day_start_utc(now))
        midnight = next_pt_midnight_utc(now)
        projects = {a["project"] for a in self.accounts}
        capped = {p: self.store.count_upload_since(p, day_start) >= limit for p in projects}
        wakes: list[datetime] = []
        for acct in self.accounts:
            row = self.store.get_account(acct["label"])
            if row is None or row["needs_reauth"]:
                continue
            ready = now
            cd = parse_iso(row["cooldown_until"])
            if cd and cd > ready:
                ready = cd
            if capped.get(acct["project"]):
                ready = max(ready, midnight)
            wakes.append(ready)
        if not wakes:
            return now + timedelta(minutes=15)
        earliest = min(wakes)
        if earliest <= now:                      # only blocked by the per-minute bucket
            return now + timedelta(seconds=60)
        return earliest

    # picks ---------------------------------------------------------------
    def pick_caption(self) -> dict[str, Any]:
        raw = self.store.kv_get("caption_deck")
        try:
            deck = json.loads(raw) if raw else []
        except json.JSONDecodeError:
            deck = []
        deck = [i for i in deck if isinstance(i, int) and 0 <= i < len(self.captions)]
        if not deck:                      # reshuffle: every caption used once before any repeats
            deck = list(range(len(self.captions)))
            self.rng.shuffle(deck)
        idx = deck.pop()
        self.store.kv_set("caption_deck", json.dumps(deck))
        return self.captions[idx]

    def peek_caption(self) -> dict[str, Any]:
        """The caption pick_caption would return next, without consuming it."""
        raw = self.store.kv_get("caption_deck")
        try:
            deck = json.loads(raw) if raw else []
        except json.JSONDecodeError:
            deck = []
        deck = [i for i in deck if isinstance(i, int) and 0 <= i < len(self.captions)]
        if not deck:
            deck = list(range(len(self.captions)))
            self.rng.shuffle(deck)
            self.store.kv_set("caption_deck", json.dumps(deck))
        return self.captions[deck[-1]]

    # one attempt ---------------------------------------------------------
    def post_once(
        self,
        account_label: str | None = None,
        caption: dict[str, Any] | None = None,
        video: Path | None = None,
        title: str | None = None,
        description: str | None = None,
        insert_description: str | None = None,
    ) -> Outcome:
        now = self.now()
        pool = self.eligible(now)
        if account_label:
            pool = [a for a in pool if a["label"] == account_label]
        if not pool:
            return Outcome(False, "no_account")
        acct = self.rng.choice(pool)
        if caption is None and (title is None or description is None):
            caption = self.pick_caption()
        if video is None:
            video = self.rng.choice(self.videos)
        if title is None:
            title = build_title(caption, self.cfg)
        if description is None:
            description = build_description(caption, self.cfg)
        log.info("posting %s as %s (%s): %s", video.name, acct["label"], acct["project"], title[:60])
        upload_path = video
        onscreen = onscreen_text_for(video)
        if onscreen:
            try:
                upload_path = render_onscreen(
                    video, onscreen, self.state_dir / "render" / video.name, self.state_dir
                )
            except ApiError as exc:
                # clip-level failure (bad file, missing ffmpeg), not the lead's
                # fault: the batch stops the run instead of quarantining leads
                return self._on_error(acct, video, description, ApiError("render", exc.message))
        try:
            token = self.tokens.get(acct, self.session)
            draft = description if insert_description is None else insert_description
            if insert_description is None and MENTION_RE.search(description):
                # never leave a mention-looking token as plain text in the insert
                draft = MENTION_RE.sub("", description).lstrip()
            # When a mention still has to be written, upload private and publish
            # only once the mention is live: the private -> public transition is
            # the event that can notify the mentioned channel, a description edit
            # on an already-public Short never did.
            hold_private = draft != description and str(self.cfg["privacy"]) == "public"
            video_id, payload = upload_video(
                self.session, token, upload_path, title, draft, self.cfg, self.chunk_bytes,
                privacy="private" if hold_private else None,
            )
        except ApiError as exc:
            return self._on_error(acct, video, description, exc)
        except requests.RequestException as exc:
            return self._on_error(acct, video, description, ApiError("transient", f"network error: {exc}"))

        mention_note = ""
        if draft != description:
            mention_note = self._apply_mention(token, video_id, title, description, draft)
        publish_note = ""
        if hold_private:
            try:
                set_video_privacy(self.session, token, video_id, self.cfg)
            except (ApiError, requests.RequestException) as exc:
                reason = exc.message if isinstance(exc, ApiError) else str(exc)
                publish_note = f"left private: publish failed: {reason}"
                log.error("posted %s but could not publish it: %s", video_id, reason)

        # Only an absolute success counts as posted: video out, mention live,
        # published. Anything less is recorded as an error so the lead is not
        # treated as done, while the video id stays on the row because the
        # upload still spent one of the project's insert calls.
        failure = "; ".join(n for n in (mention_note, publish_note) if n)
        status = "ok" if not failure else "error"
        self.store.record_post(
            acct["label"], acct["project"], video.name, video_id, description, status,
            failure or None, iso(self.now()),
        )
        channel_id = ((payload or {}).get("snippet") or {}).get("channelId")
        if channel_id:
            self.store.set_channel_id(acct["label"], channel_id)
        if failure:
            log.error("posted %s as partial (%s): %s", video_id, acct["label"], failure)
            return Outcome(False, "lead_error", acct["label"], video_id, failure)
        if onscreen and upload_path != video:
            clear_render_cache(video, onscreen, self.state_dir)
        log.info("posted https://youtube.com/shorts/%s as %s", video_id, acct["label"])
        return Outcome(True, "ok", acct["label"], video_id, "")

    def _apply_mention(
        self, token: str, video_id: str, title: str, description: str, draft: str, attempts: int = 3,
    ) -> str:
        """Re-save the snippet with the mention and verify it stuck.

        YouTube answers 200 to videos.update and can still store the description
        without the mention (the @UC token is dropped, leaving the mention-free
        draft). Read the description back with videos.list and PUT again until
        the mention is present. Returns "" on success, else a note for the UI.
        """
        for attempt in range(1, attempts + 1):
            try:
                update_video_description(self.session, token, video_id, title, description, self.cfg)
                stored = fetch_video_description(self.session, token, video_id)
            except (ApiError, requests.RequestException) as exc:
                reason = exc.message if isinstance(exc, ApiError) else str(exc)
                if attempt == attempts:
                    note = f"mention not applied: {reason}"
                    log.error("posted %s but description update failed: %s", video_id, reason)
                    return note
                log.warning("mention update attempt %d on %s failed: %s", attempt, video_id, reason)
                self.sleep(min(2 ** attempt, 10))
                continue
            if mention_is_live(stored, draft):
                if attempt > 1:
                    log.info("mention applied on attempt %d for %s", attempt, video_id)
                return ""
            log.warning("mention missing after update attempt %d on %s", attempt, video_id)
            if attempt < attempts:
                self.sleep(min(2 ** attempt, 10))
        note = f"mention not applied: youtube dropped it after {attempts} attempts"
        log.error("posted %s but %s", video_id, note)
        return note

    def _on_error(self, acct: dict[str, str], video: Path, caption: str, exc: ApiError) -> Outcome:
        now = self.now()
        self.store.record_post(
            acct["label"], acct["project"], video.name, None, caption, "error",
            f"{exc.kind}: {exc.message}"[:500], iso(now),
        )
        self.tokens.invalidate(acct["label"])
        if exc.kind == "rate_limit":
            cooldown = now + timedelta(hours=float(self.cfg["rate_limit_cooldown_hours"]))
            self.store.set_cooldown(acct["label"], iso(cooldown), exc.message[:500])
            self.pause_until = now + timedelta(minutes=float(self.cfg["rate_limit_pause_minutes"]))
            log.warning(
                "rate limited on %s: %s | account parked until %s, loop paused until %s",
                acct["label"], exc.message, iso(cooldown), iso(self.pause_until),
            )
        elif exc.kind == "reauth":
            self.store.mark_reauth(acct["label"], True, exc.message[:500])
            log.error("refresh token rejected for %s: re-run auth.py add --label %s", acct["label"], acct["label"])
        else:
            self.store.conn.execute(
                "UPDATE accounts SET last_error = ? WHERE label = ?", (exc.message[:500], acct["label"])
            )
            self.store.conn.commit()
            log.error("upload failed on %s (%s): %s", acct["label"], exc.kind, exc.message)
        return Outcome(False, exc.kind, acct["label"], None, exc.message)

    # loop ----------------------------------------------------------------
    def _sleep_until(self, when: datetime) -> None:
        while True:
            now = self.now()
            remaining = (when - now).total_seconds()
            if remaining <= 0:
                return
            self.sleep(min(remaining, 30.0))

    def run(self, max_posts: int | None = None) -> None:
        posted = 0
        while True:
            if max_posts is not None and posted >= max_posts:
                return
            now = self.now()
            if self.pause_until and now < self.pause_until:
                self._sleep_until(self.pause_until)
                continue
            if now < self.next_post_at:
                self._sleep_until(self.next_post_at)
                continue
            outcome = self.post_once()
            if outcome.ok:
                posted += 1
                gap = self.rng.uniform(float(self.cfg["min_gap_minutes"]), float(self.cfg["max_gap_minutes"]))
                self.next_post_at = self.now() + timedelta(minutes=gap)
                log.info("next post after %s", iso(self.next_post_at))
            elif outcome.kind == "no_account":
                wake = self.next_wake(self.now())
                log.info("no eligible account; sleeping until %s", iso(wake))
                self._sleep_until(wake)
            else:
                self.next_post_at = self.now() + timedelta(minutes=1)


# -------------------------------------------------------------------- reports

def print_status(cfg: dict[str, Any], bot: Bot, store: Store) -> None:
    now = utcnow()
    day_start = iso(pt_day_start_utc(now))
    limit = int(cfg["daily_limit_per_project"])
    print(f"now {iso(now)}  PT day started {day_start}  resets {iso(next_pt_midnight_utc(now))}")
    print("\nACCOUNTS")
    for acct in bot.accounts:
        row = store.get_account(acct["label"])
        if row is None:
            continue
        cd = parse_iso(row["cooldown_until"])
        cooling = f"until {row['cooldown_until']}" if cd and cd > now else "none"
        print(
            f"  {acct['label']:<12} project={acct['project']:<10} cooldown={cooling:<30} "
            f"reauth={'YES' if row['needs_reauth'] else 'no':<4} last_ok={store.last_ok(acct['label']) or '-'}"
        )
    print("\nPROJECTS")
    for project in sorted({a["project"] for a in bot.accounts}):
        used = store.count_ok_since(project, day_start)
        print(f"  {project:<12} used_today={used}/{limit}")
    recent = store.recent(8)
    if recent:
        print("\nLAST POSTS")
        for r in recent:
            print(f"  {r['created_at']}  {r['account']:<12} {r['status']:<11} {r['video_id'] or '-'}  {(r['error'] or '')[:60]}")


def dry_run(cfg: dict[str, Any], bot: Bot) -> int:
    now = utcnow()
    pool = bot.eligible(now)
    projects = {a["project"] for a in bot.accounts}
    n_projects = len(projects)
    lo, hi = float(cfg["min_gap_minutes"]), float(cfg["max_gap_minutes"])
    mid = max(1.0, (lo + hi) / 2)
    print(f"accounts        {len(bot.accounts)} ({n_projects} projects)")
    print(f"captions        {len(bot.captions)}")
    print(f"videos          {len(bot.videos)} -> {', '.join(v.name for v in bot.videos[:5])}")
    print(f"eligible now    {len(pool)}: {', '.join(a['label'] for a in pool) or '-'}")
    print(f"daily cap       {cfg['daily_limit_per_project']} per project, reset {iso(next_pt_midnight_utc(now))}")
    print(f"nominal ceiling {n_projects * int(cfg['daily_limit_per_project'])} posts/day")
    print(f"gap             {cfg['min_gap_minutes']}-{cfg['max_gap_minutes']} min -> about {int(24 * 60 / mid)} posts/day at that pace")
    print(f"on rate limit   pause {cfg['rate_limit_pause_minutes']} min, park account {cfg['rate_limit_cooldown_hours']} h")
    return 0


# ----------------------------------------------------------------------- main

def setup_logging(logfile: Path) -> None:
    logfile.parent.mkdir(parents=True, exist_ok=True)
    fmt = "%(asctime)sZ %(levelname)-7s %(message)s"
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(level=logging.INFO, format=fmt, handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(logfile, encoding="utf-8"),
    ])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="YouTube Shorts posting bot")
    parser.add_argument("cmd", nargs="?", default="run", choices=["run", "once", "status", "dry-run"])
    parser.add_argument("--config", default=str(ROOT / "config.json"))
    parser.add_argument("--accounts", default=str(ROOT / "accounts.json"))
    parser.add_argument("--state", default=str(ROOT / "state" / "posts.db"))
    parser.add_argument("--videos-dir", default=str(ROOT / "videos"))
    parser.add_argument("--captions-dir", default=str(ROOT))
    parser.add_argument("--seed", type=int, default=None)
    args = parser.parse_args(argv)

    setup_logging(ROOT / "state" / "bot.log")
    cfg = load_config(Path(args.config))
    accounts = load_accounts(Path(args.accounts))
    captions = load_captions(Path(args.captions_dir))
    videos = load_videos(Path(args.videos_dir))
    store = Store(Path(args.state))
    rng = random.Random(args.seed) if args.seed is not None else random.Random()
    bot = Bot(cfg, accounts, captions, videos, store, rng=rng, state_dir=Path(args.state).parent)

    if args.cmd == "status":
        print_status(cfg, bot, store)
        return 0
    if args.cmd == "dry-run":
        return dry_run(cfg, bot)
    if args.cmd == "once":
        outcome = bot.post_once()
        print(f"{outcome.kind} account={outcome.account} video_id={outcome.video_id} {outcome.detail}")
        return 0 if outcome.ok else 1
    try:
        bot.run()
    except KeyboardInterrupt:
        log.info("stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
