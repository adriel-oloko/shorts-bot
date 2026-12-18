#!/usr/bin/env python3
"""Local control centre for shorts-bot.

  python3 server.py            # http://127.0.0.1:8787
  python3 server.py --port 9000

Serves ui/index.html and a small JSON API over the bot's own files:
config.json, accounts.json, captions.jsonl, videos/, state/posts.db.
Binds to 127.0.0.1 only.
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import mimetypes
import os
import re
import shutil
import sqlite3
import subprocess
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import auth
import bot as B
import leads_scraper

ROOT = Path(__file__).resolve().parent
UI = ROOT / "ui" / "index.html"
ADD_PAGE = ROOT / "ui" / "add-channel.html"
CONFIG = ROOT / "config.json"
ACCOUNTS = ROOT / "accounts.json"
VIDEOS = ROOT / "videos"
STATE = ROOT / "state"
DB = STATE / "posts.db"
SELECTION = STATE / "selection.json"
PROJECT_ROSTER = STATE / "projects.json"
CONSOLE_JSON_DIR = ROOT / "cloud-console-json"

MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024
MAX_CONSOLE_JSON_BYTES = 64 * 1024
ADD_CHANNEL_PORT = 8765
ADD_CHANNEL_TIMEOUT = 300
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .:_-]{1,63}$")
ALLOWED_CONFIG_KEYS = {"description_template", "telegram_username", "privacy", "made_for_kids", "min_gap_minutes", "max_gap_minutes"}
NON_LEAD_FILES = {"requirements.txt", "captions.txt"}
SKIPPED_PREFIX = "skipped-"
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,120}$")
TELEGRAM_USERNAME = re.compile(r"^[A-Za-z0-9_]{1,64}$")
CHANNEL_ID = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
TITLE_SUFFIX = "want to reach me directly?"
TELEGRAM_BODY = (
    "Message me directly on Telegram through the link in my bio. I'm always available there, "
    "so feel free to get in touch anytime. I'm looking forward to hearing from you and "
    "connecting with you personally. Send me a message and I'll reply as soon as I see it."
)
ONSCREEN_TAIL = "Telegram link is in my bio, message me and I'll reply as soon as I see it."
LOCK = threading.Lock()
ADD_LOCK = threading.Lock()
ADD_STATUS: dict[str, str] = {"state": "idle", "label": "", "channel_title": "", "error": "", "warning": ""}
ADD_RUN: dict = {"thread": None}
DURATIONS: dict[tuple[str, float], float] = {}

log = logging.getLogger("control")


# ------------------------------------------------------------------ helpers

def read_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    if path.name == "accounts.json":
        os.chmod(tmp, 0o600)
    tmp.replace(path)


def selection() -> dict:
    return read_json(SELECTION, {})


def load_project_roster() -> list[str]:
    """Project ids seen so far, kept in state/projects.json."""
    data = read_json(PROJECT_ROSTER, [])
    if not isinstance(data, list):
        return []
    return [pid for pid in data if isinstance(pid, str) and pid.strip()]


def remember_project_ids(ids) -> None:
    """Add ids to the roster. Nothing is ever removed, so a project id stays in
    the dropdown after its channel is reassigned elsewhere."""
    known = set(load_project_roster())
    fresh = sorted({str(pid).strip() for pid in ids if str(pid).strip()} - known)
    if fresh:
        write_json(PROJECT_ROSTER, sorted(known | set(fresh)))


def console_project_ids() -> list[str]:
    """Project ids from the cloud-console-json dump."""
    out = []
    for path in sorted(CONSOLE_JSON_DIR.glob("*.json")):
        try:
            data = read_json(path, {})
        except (OSError, ValueError):
            continue
        inst = data.get("installed") or data.get("web") or data
        pid = str(inst.get("project_id") or "").strip() if isinstance(inst, dict) else ""
        if pid:
            out.append(pid)
    return out


def local_day_start_utc(now: datetime) -> datetime:
    """Midnight in the box's local timezone, i.e. what the user calls today."""
    local = now.astimezone()
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def parse_lead_line(line: str) -> dict[str, str] | None:
    """One lead line -> entry, or None for blank, comment and malformed lines."""
    line = line.strip()
    if not line or line.startswith("#") or "," not in line:
        return None
    parts = line.split(",")
    channel_id = ""
    if len(parts) >= 3 and CHANNEL_ID.fullmatch(parts[-1].strip()):
        channel_id = parts[-1].strip()
        parts = parts[:-1]
    username = parts[0].strip().lstrip("@")
    channel_name = ",".join(parts[1:]).strip()
    if not username or not channel_name:
        return None
    return {"username": username, "channel_name": channel_name, "channel_id": channel_id}


def parse_leads(path: Path) -> list[dict[str, str]]:
    """One lead per line: USERNAME,CHANNEL_NAME[,CHANNEL_ID].

    Blank and # lines are skipped. CHANNEL_ID (a UC... channel id) is optional;
    it is what turns the caption into a real @mention. A username that appears
    twice in the same file is kept once (first line wins).
    """
    entries: list[dict[str, str]] = []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return entries
    seen: set[str] = set()
    for line in text.splitlines():
        entry = parse_lead_line(line)
        if not entry:
            continue
        key = entry["username"].lower()
        if key in seen:
            continue
        seen.add(key)
        entries.append(entry)
    return entries


def lead_files() -> list[str]:
    names = []
    for p in sorted(ROOT.glob("*.txt")):
        if p.name in NON_LEAD_FILES or p.name == "issues-leads.txt" \
                or p.name.endswith(".example.txt") or p.name.startswith(SKIPPED_PREFIX):
            continue
        if p.name == "leads.txt" or parse_leads(p):
            names.append(p.name)
    if "leads.txt" in names:
        names.remove("leads.txt")
        names.insert(0, "leads.txt")
    return names


def build_leads(sel: dict) -> dict:
    files = lead_files()
    file_name = sel.get("lead_file") if sel.get("lead_file") in files else (files[0] if files else None)
    entries = parse_leads(ROOT / file_name) if file_name else []
    index = sel.get("lead_index")
    if not isinstance(index, int) or not (0 <= index < len(entries)):
        index = 0 if entries else None
    counts = {name: len(parse_leads(ROOT / name)) for name in files}
    return {
        "files": files,
        "file": file_name,
        "entries": entries,
        "index": index,
        "count": len(entries),
        "total": sum(counts.values()),
        "selected": entries[index] if index is not None else None,
    }


def caption_matches_lead(
    caption: str, username: str, channel_name: str = "", channel_id: str = ""
) -> bool:
    """True when a ledger caption belongs to this lead.

    Manual posts record the description, which opens with @username (older rows)
    or @UC{channel_id} (mention posts). Older rows recorded the title instead,
    so those match on the title form of the lead.
    """
    prefixes = ["@" + username + " "]
    if channel_id:
        prefixes.append("@" + channel_id + " ")
    low = (caption or "").lower()
    if any(low == p.rstrip().lower() or low.startswith(p.lower()) for p in prefixes):
        return True
    if channel_name and caption in (
        f"{channel_name} {TITLE_SUFFIX}",
        f"{channel_name} Want to reach me directly?",
    ):
        return True
    return False


def posted_captions(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT caption FROM posts WHERE status = 'ok' AND caption IS NOT NULL"
    ).fetchall()
    return [r["caption"] for r in rows]


def failed_captions(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT caption FROM posts WHERE status = 'error' AND caption IS NOT NULL"
    ).fetchall()
    return [r["caption"] for r in rows]


def lead_posted(conn: sqlite3.Connection, username: str, channel_name: str = "", channel_id: str = "") -> bool:
    return any(caption_matches_lead(c, username, channel_name, channel_id) for c in posted_captions(conn))


def lead_failed(conn: sqlite3.Connection, username: str, channel_name: str = "", channel_id: str = "") -> bool:
    return any(caption_matches_lead(c, username, channel_name, channel_id) for c in failed_captions(conn))


def store() -> B.Store:
    return B.Store(DB)


def video_duration(path: Path) -> float | None:
    key = (path.name, path.stat().st_mtime)
    if key in DURATIONS:
        return DURATIONS[key]
    if not shutil.which("ffprobe"):
        return None
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True,
    )
    try:
        val = round(float(out.stdout.strip()), 1)
    except ValueError:
        return None
    DURATIONS[key] = val
    return val


def safe_upload_name(raw: str) -> str:
    """Sanitise a browser-supplied file name into one the videos folder accepts.

    Returns "" when the extension is not a video extension; the caller reports that.
    """
    base = Path(str(raw or "").replace("\\", "/")).name
    suffix = Path(base).suffix.lower()
    if suffix not in B.VIDEO_EXTS:
        return ""
    stem = base[: -len(suffix)] if suffix else base
    stem = re.sub(r"[^A-Za-z0-9 ._-]+", "_", stem)
    stem = re.sub(r"[\s_]+", "_", stem).strip("._-")
    if not stem:
        stem = "video-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return stem[:110] + suffix


# ------------------------------------------------------------------ console JSON + add channel

def safe_console_json_name(raw: str) -> str:
    """Browser-supplied name -> safe cloud-console-json/ file name, always .json."""
    base = Path(str(raw or "").replace("\\", "/")).name
    stem = Path(base).stem if Path(base).suffix else base
    stem = re.sub(r"[^A-Za-z0-9 ._-]+", "_", stem)
    stem = re.sub(r"[\s_]+", "_", stem).strip("._-")
    if not stem:
        stem = "console-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return stem[:110] + ".json"


def parse_console_json(data) -> tuple[str, str, str]:
    """(client_id, client_secret, project_id) from a Google console client file.

    Accepts {"installed": {...}}, {"web": {...}} or a bare object. Raises
    ApiBadRequest; callers never echo client_secret back.
    """
    if not isinstance(data, dict):
        raise ApiBadRequest("that file is not a Google OAuth client JSON")
    body = data.get("installed") or data.get("web") or data
    if not isinstance(body, dict):
        raise ApiBadRequest("that file is not a Google OAuth client JSON")
    client_id = str(body.get("client_id") or "").strip()
    client_secret = str(body.get("client_secret") or "").strip()
    if not client_id or not client_secret:
        raise ApiBadRequest("that JSON has no client_id / client_secret (download the Desktop app OAuth client)")
    return client_id, client_secret, str(body.get("project_id") or "").strip()


def console_secrets_list() -> list[dict]:
    """Usable client files in cloud-console-json/: [{file, project_id}]."""
    out = []
    for path in sorted(CONSOLE_JSON_DIR.glob("*.json")):
        if not path.is_file():
            continue
        try:
            _cid, _secret, pid = parse_console_json(read_json(path, None))
        except (OSError, ValueError, ApiBadRequest):
            continue
        out.append({"file": path.name, "project_id": pid})
    return out


def next_channel_label() -> str:
    try:
        accounts = read_json(ACCOUNTS, [])
    except (OSError, ValueError):
        accounts = []
    if isinstance(accounts, dict):
        accounts = accounts.get("accounts", [])
    used = {str(a.get("label") or "") for a in accounts if isinstance(a, dict)}
    n = 1
    while f"chan{n}" in used:
        n += 1
    return f"chan{n}"


def render_add_channel_page() -> str:
    """ui/add-channel.html with the console-JSON select filled in from disk."""
    from_file = ADD_PAGE.read_text(encoding="utf-8")
    secrets = console_secrets_list()
    options = []
    for item in secrets:
        pid = item["project_id"]
        text = item["file"] + (f" · {pid}" if pid else "")
        options.append(
            '<option value="' + html.escape(item["file"], quote=True) + '"'
            ' data-project="' + html.escape(pid, quote=True) + '">'
            + html.escape(text) + "</option>"
        )
    options_html = "\n        ".join(options) if options else '<option value="">No console JSON uploaded yet</option>'
    first_pid = secrets[0]["project_id"] if secrets else ""
    page_html = from_file.replace("<!--SECRETS_OPTIONS-->", options_html)
    page_html = page_html.replace("__NEXT_LABEL__", html.escape(next_channel_label(), quote=True))
    page_html = page_html.replace("__PROJECT_ID__", html.escape(first_pid, quote=True))
    page_html = page_html.replace("__HAS_SECRETS__", "1" if secrets else "0")
    page_html = page_html.replace("__BTN_DISABLED__", "" if secrets else " disabled")
    return page_html


def resolve_console_secrets(name: str) -> tuple[Path, str, str]:
    """(path, client_id, client_secret) for a basename in cloud-console-json/."""
    raw = str(name or "").strip()
    if not raw or raw != Path(raw.replace("\\", "/")).name or ".." in raw or not raw.lower().endswith(".json"):
        raise ApiBadRequest("pick a console JSON file from the list")
    base = CONSOLE_JSON_DIR.resolve()
    path = (CONSOLE_JSON_DIR / raw).resolve()
    if path.parent != base or not path.is_file():
        raise ApiBadRequest("unknown console JSON file")
    try:
        data = read_json(path, None)
    except (OSError, ValueError):
        raise ApiBadRequest("console JSON file is not readable JSON")
    client_id, client_secret, _pid = parse_console_json(data)
    return path, client_id, client_secret


def add_channel_status() -> dict:
    with ADD_LOCK:
        out = {
            "state": ADD_STATUS["state"],
            "label": ADD_STATUS["label"],
            "channel_title": ADD_STATUS["channel_title"],
            "error": ADD_STATUS["error"],
        }
        if ADD_STATUS.get("warning"):
            out["warning"] = ADD_STATUS["warning"]
    return out


def _finish_add_channel(run, label: str, project: str, google_account: str) -> None:
    """Daemon worker: wait for the consent, store the channel, record status."""
    try:
        run.wait()
        if run.error or not run.tokens:
            with ADD_LOCK:
                ADD_STATUS.update({
                    "state": "error", "label": label, "channel_title": "",
                    "error": run.error or "consent failed", "warning": "",
                })
            return
        tokens = run.tokens
        client_id, client_secret = run.client_id, run.client_secret
        refresh_token = tokens.get("refresh_token", "")
        warning = ""
        if not refresh_token:
            warning = ("Google did not return a refresh_token; remove the app from "
                       "myaccount.google.com/permissions and consent again.")
        try:
            title, channel_id, handle, identity_error = auth.channel_identity(tokens["access_token"])
        except Exception as exc:
            title, channel_id, handle, identity_error = None, None, None, f"{type(exc).__name__}: {exc}"
        if identity_error:
            warning = (f"channel identity lookup failed ({identity_error}); keeping existing "
                       f"title/id/handle. Enable YouTube Data API v3 in project {project}, then "
                       "run: python3 auth.py identify")
        with LOCK:
            raw = read_json(ACCOUNTS, [])
            holder = raw if isinstance(raw, dict) else None
            accounts = holder.get("accounts", []) if holder is not None else raw
            if not isinstance(accounts, list):
                accounts = []
            existing = next((a for a in accounts if a.get("label") == label), {})
            entry = {
                "label": label,
                "project": project,
                "google_account": google_account or existing.get("google_account") or "",
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "channel_title": title if title is not None else (existing.get("channel_title") or ""),
                "channel_id": channel_id or existing.get("channel_id") or "",
                "channel_handle": handle or existing.get("channel_handle") or "",
            }
            for i, a in enumerate(accounts):
                if a.get("label") == label:
                    accounts[i] = {**a, **entry}
                    break
            else:
                accounts.append(entry)
            if holder is not None:
                holder["accounts"] = accounts
                write_json(ACCOUNTS, holder)
            else:
                write_json(ACCOUNTS, accounts)
        remember_project_ids([project])
        with ADD_LOCK:
            ADD_STATUS.update({
                "state": "done", "label": label, "channel_title": entry["channel_title"],
                "error": "", "warning": warning,
            })
    except Exception as exc:
        log.exception("add-channel worker failed")
        with ADD_LOCK:
            ADD_STATUS.update({
                "state": "error", "label": label, "channel_title": "",
                "error": f"{type(exc).__name__}: {exc}", "warning": "",
            })


def add_channel_start(body: dict, port: int = ADD_CHANNEL_PORT, timeout: float = ADD_CHANNEL_TIMEOUT) -> dict:
    """Validate the form, bind the loopback listener and return the consent url."""
    secrets_name = str(body.get("secrets") or "").strip()
    label = str(body.get("label") or "").strip()
    project = str(body.get("project") or "").strip()
    google_account = str(body.get("google_account") or "").strip()
    if not LABEL_RE.fullmatch(label):
        raise ApiBadRequest("label: letters, numbers, dot, dash or underscore, up to 32 characters")
    if not PROJECT_RE.fullmatch(project):
        raise ApiBadRequest("project id has invalid characters")
    _path, client_id, client_secret = resolve_console_secrets(secrets_name)
    with ADD_LOCK:
        if ADD_STATUS["state"] == "waiting":
            raise ApiBadRequest("an add-channel consent is already running; finish it or wait for it to time out")
        ADD_STATUS.update({"state": "waiting", "label": label, "channel_title": "", "error": "", "warning": ""})
        try:
            run = auth.start_consent(client_id, client_secret, port, timeout=timeout)
        except OSError:
            ADD_STATUS.update({
                "state": "error", "label": label, "channel_title": "", "warning": "",
                "error": f"port {port} is already in use; close whatever else is using it and try again",
            })
            raise ApiBadRequest(f"port {port} is already in use; close whatever else is using it and try again")
        thread = threading.Thread(
            target=_finish_add_channel, args=(run, label, project, google_account), daemon=True,
        )
        ADD_RUN["thread"] = thread
    thread.start()
    return {"ok": True, "url": run.url}


def list_videos() -> list[dict]:
    out = []
    for p in sorted(VIDEOS.iterdir()) if VIDEOS.exists() else []:
        if p.suffix.lower() not in B.VIDEO_EXTS or p.stat().st_size == 0:
            continue
        out.append({
            "name": p.name,
            "size": p.stat().st_size,
            "mtime": datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).strftime(B.TS_FMT),
            "duration": video_duration(p),
            "onscreen_text": B.onscreen_text_for(p),
        })
    return out


def build_state() -> dict:
    cfg = B.load_config(CONFIG)
    store_ = store()
    now = B.utcnow()
    day_start = B.iso(B.pt_day_start_utc(now))
    post_day_start = B.iso(local_day_start_utc(now))
    sel = selection()
    limit = int(cfg["daily_limit_per_project"])
    try:
        raw_accounts = B.load_accounts(ACCOUNTS) if ACCOUNTS.exists() else []
    except SystemExit as exc:
        raw_accounts = []
        log.warning("accounts.json problem: %s", exc)

    B.clear_stale_quota_cooldowns(store_, raw_accounts, now, limit)
    accounts, projects = [], {}
    for a in raw_accounts:
        row = store_.get_account(a["label"])
        day_posts = store_.conn.execute(
            "SELECT COUNT(*) AS n FROM posts WHERE account = ? AND created_at >= ? "
            "AND (status = 'ok' OR video_id IS NOT NULL)",
            (a["label"], post_day_start),
        ).fetchone()["n"]
        accounts.append({
            "label": a["label"],
            "project": a["project"],
            "google_account": a.get("google_account") or "",
            "channel_title": a.get("channel_title") or "",
            "channel_id": a.get("channel_id") or (row["channel_id"] if row else "") or "",
            "channel_handle": a.get("channel_handle") or "",
            "cooldown_until": row["cooldown_until"] if row else None,
            "needs_reauth": bool(row["needs_reauth"]) if row else False,
            "last_error": (row["last_error"] if row else "") or "",
            "last_ok": store_.last_ok(a["label"]),
            "posts_today": day_posts,
        })
        projects.setdefault(a["project"], None)

    # Every project id stays selectable, not just the ones assigned right now:
    # the roster remembers ids from past assignments and the console dump
    # supplies the rest, so reassigning a channel never deletes an option.
    for pid in load_project_roster() + console_project_ids():
        projects.setdefault(pid, None)
    remember_project_ids(projects.keys())

    project_rows = []
    for pid in sorted(projects):
        used = store_.count_upload_since(pid, day_start)
        project_rows.append({
            "id": pid,
            "used_today": used,
            "limit": limit,
            "remaining": max(0, limit - used),
            "used_last_minute": store_.count_upload_last_minutes(pid, 1, now),
            "per_minute_limit": int(cfg["per_minute_limit"]),
            "resets_at": B.iso(B.next_pt_midnight_utc(now)),
        })

    account_label = sel.get("account") if sel.get("account") in [a["label"] for a in accounts] else (accounts[0]["label"] if accounts else None)
    selected_project = None
    if account_label:
        selected_project = next(a["project"] for a in accounts if a["label"] == account_label)
    videos = list_videos()
    video_names = [v["name"] for v in videos]
    selected_video = sel.get("video") if sel.get("video") in video_names else (video_names[0] if video_names else None)

    captions = []
    if (ROOT / "captions.jsonl").exists() or (ROOT / "captions.txt").exists():
        try:
            captions = B.load_captions(ROOT)
        except SystemExit:
            captions = []
    leads = build_leads(sel)
    captions_posted = posted_captions(store_.conn)
    captions_failed = failed_captions(store_.conn)
    for entry in leads["entries"]:
        posted = any(
            caption_matches_lead(c, entry["username"], entry["channel_name"], entry.get("channel_id", ""))
            for c in captions_posted
        )
        failed = (not posted) and any(
            caption_matches_lead(c, entry["username"], entry["channel_name"], entry.get("channel_id", ""))
            for c in captions_failed
        )
        entry["posted"] = posted
        entry["error"] = failed
        entry["state"] = "posted" if posted else "error" if failed else "not_posted"
    leads["selected_posted"] = bool(leads["selected"]) and leads["selected"]["posted"]
    recent = [
        {
            "created_at": r["created_at"], "account": r["account"], "status": r["status"],
            "video_id": r["video_id"], "error": r["error"], "caption": r["caption"], "video": r["video"],
        }
        for r in store_.recent(14)
    ]

    state = {
        "now": B.iso(now),
        "pt_today_start": day_start,
        "resets_at": B.iso(B.next_pt_midnight_utc(now)),
        "accounts": accounts,
        "projects": project_rows,
        "captions": captions,
        "leads": leads,
        "videos": videos,
        "recent": recent,
        "selection": {"account": account_label, "project": selected_project, "video": selected_video},
        "config": {
            "description_template": cfg.get("description_template"),
            "telegram_username": cfg.get("telegram_username") or "",
            "privacy": cfg.get("privacy"),
            "daily_limit_per_project": limit,
            "per_minute_limit": cfg["per_minute_limit"],
            "rate_limit_cooldown_hours": cfg["rate_limit_cooldown_hours"],
            "rate_limit_pause_minutes": cfg["rate_limit_pause_minutes"],
            "min_gap_minutes": cfg["min_gap_minutes"],
            "max_gap_minutes": cfg["max_gap_minutes"],
        },
        "has_ffmpeg": bool(shutil.which("ffmpeg")),
        "batch": batch_summary(),
    }
    store_.conn.close()
    return state


# ------------------------------------------------------------------ batch

_BATCH_THREAD: threading.Thread | None = None


def batch_path() -> Path:
    return STATE / "batch.json"


def issues_path() -> Path:
    return ROOT / "issues-leads.txt"


def read_batch() -> dict:
    data = read_json(batch_path(), {})
    return data if isinstance(data, dict) else {}


def write_batch(state: dict, keep_stop: bool = False) -> None:
    """Persist batch state. keep_stop=True is for the worker writing progress:
    it re-reads the stop flag under LOCK so a /api/batch/stop that landed while
    the tick was running is not overwritten back to False."""
    with LOCK:
        if keep_stop and read_batch().get("stop_requested"):
            state["stop_requested"] = True
        write_json(batch_path(), state)


def batch_summary() -> dict:
    state = read_batch()
    if not state:
        return {
            "running": False, "stop_requested": False, "clip": "", "lead_file": "", "account": "",
            "cursor": 0, "total": 0, "posted": 0, "skipped": 0, "errors": 0,
            "stop_reason": "", "started_at": "", "updated_at": "", "current": "", "recent": [],
        }
    results = state.get("results") or []
    return {
        "running": bool(state.get("running")),
        "stop_requested": bool(state.get("stop_requested")),
        "clip": state.get("clip") or "",
        "lead_file": state.get("lead_file") or "",
        "account": state.get("account") or "",
        "cursor": int(state.get("cursor") or 0),
        "total": len(state.get("queue") or []),
        "posted": int(state.get("posted") or 0),
        "skipped": int(state.get("skipped") or 0),
        "errors": int(state.get("errors") or 0),
        "stop_reason": state.get("stop_reason") or "",
        "started_at": state.get("started_at") or "",
        "updated_at": state.get("updated_at") or "",
        "current": state.get("current") or "",
        "recent": results[-20:],
    }


def build_post_payload(cfg: dict, channel_name: str, channel_id: str) -> tuple[str, str, str, str]:
    """Title, @UC description, mention-free insert draft and onscreen copy."""
    title = B.build_title({"text": f"{channel_name} {TITLE_SUFFIX}", "tags": []}, cfg)
    description = f"@{channel_id} {TELEGRAM_BODY}"
    onscreen = f"{channel_name} {TITLE_SUFFIX}\n{ONSCREEN_TAIL}"
    return title, description, TELEGRAM_BODY, onscreen


def lead_line(item: dict) -> str:
    if item.get("channel_id"):
        return f"{item['username']},{item['channel_name']},{item['channel_id']}"
    return f"{item['username']},{item['channel_name']}"


def remove_lead_from_file(path: Path, item: dict) -> bool:
    """Rewrite a lead file without the matching username, keeping every other
    line and its order."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    keep, removed = [], False
    for line in lines:
        entry = parse_lead_line(line)
        if entry and entry["username"].lower() == str(item["username"]).lower():
            removed = True
            continue
        keep.append(line)
    if not removed:
        return False
    with LOCK:
        path.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")
    return True


def append_unique_line(path: Path, username: str, line: str) -> None:
    """Append a line unless a line for that username is already in the file."""
    key = username.lower()
    existing = []
    if path.exists():
        try:
            existing = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            existing = []
    for row in existing:
        first = row.split(",")[0].strip().lstrip("@").lower()
        if first == key:
            return
    with LOCK:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line.rstrip("\n") + "\n")


def _batch_result(state: dict, item: dict, status: str, detail: str, video_id: str, account: str = "") -> None:
    results = state.setdefault("results", [])
    results.append({
        "at": B.iso(B.utcnow()),
        "username": item["username"],
        "channel_name": item["channel_name"],
        "status": status,
        "detail": detail,
        "video_id": video_id,
        "account": account,
    })


def _record_issue(state: dict, item: dict, clip_name: str, lead_file: str, reason: str) -> None:
    """A lead-level failure: drop the line from the active list, park it in
    issues-leads.txt, and report it under skipped-<clip stem>.txt."""
    if lead_file:
        remove_lead_from_file(ROOT / lead_file, item)
    line = lead_line(item)
    append_unique_line(issues_path(), item["username"], line)
    if clip_name:
        report = ROOT / f"{SKIPPED_PREFIX}{Path(clip_name).stem}.txt"
        append_unique_line(report, item["username"], f"{line},{reason}")
    state["skipped"] = int(state.get("skipped") or 0) + 1
    _batch_result(state, item, "skipped", reason, "")


def pick_batch_account(cfg: dict, accounts: list[dict], preferred: str, tried: set[str]) -> dict | None:
    """The selected channel if it is eligible, else any eligible account (so a
    capped project falls through to the next project) in accounts.json order."""
    fresh = [a for a in accounts if a["label"] not in tried]
    if not fresh:
        return None
    store_ = B.Store(DB)
    try:
        probe = B.Bot(cfg, fresh, [], [], store_, state_dir=STATE)
        pool = probe.eligible(B.utcnow())
    finally:
        store_.conn.close()
    if not pool:
        return None
    for acct in pool:
        if acct["label"] == preferred:
            return acct
    return pool[0]


def batch_tick(state: dict) -> dict:
    """Process the lead at the cursor once. Mutates and returns state."""
    queue = state.get("queue") or []
    cursor = int(state.get("cursor") or 0)
    state["updated_at"] = B.iso(B.utcnow())
    if cursor >= len(queue):
        state["running"] = False
        state["stop_reason"] = state.get("stop_reason") or "all leads exhausted"
        return state
    item = queue[cursor]
    username = str(item.get("username") or "")
    channel_name = str(item.get("channel_name") or "")
    channel_id = str(item.get("channel_id") or "")
    clip_name = str(state.get("clip") or "")
    lead_file = str(state.get("lead_file") or "")
    state["current"] = username
    try:
        cfg = B.load_config(CONFIG)
        accounts = B.load_accounts(ACCOUNTS)
        store_ = B.Store(DB)
    except SystemExit as exc:
        state.update(running=False, stop_reason=f"config: {exc}")
        return state
    try:
        if lead_file and username.lower() not in {
            e["username"].lower() for e in parse_leads(ROOT / lead_file)
        }:
            state["skipped"] = int(state.get("skipped") or 0) + 1
            _batch_result(state, item, "skipped", "removed from lead file", "")
            state["cursor"] = cursor + 1
            return state
        if any(s in username.lower() for s in leads_scraper.SKIP_USERNAMES):
            state["skipped"] = int(state.get("skipped") or 0) + 1
            _batch_result(state, item, "skipped", "skip list", "")
            state["cursor"] = cursor + 1
            return state
        if lead_posted(store_.conn, username, channel_name, channel_id):
            state["skipped"] = int(state.get("skipped") or 0) + 1
            _batch_result(state, item, "skipped", "already posted", "")
            state["cursor"] = cursor + 1
            return state
        if not CHANNEL_ID.fullmatch(channel_id):
            _record_issue(state, item, clip_name, lead_file, "no channel id")
            state["cursor"] = cursor + 1
            return state
        video = VIDEOS / clip_name
        if not clip_name or not video.exists():
            state.update(running=False, stop_reason="clip missing")
            return state
        try:
            captions = B.load_captions(ROOT)
        except SystemExit:
            captions = []
        title, description, insert_description, onscreen = build_post_payload(cfg, channel_name, channel_id)
        B.set_onscreen_text(video, onscreen)
        tried: set[str] = set()
        while True:
            acct = pick_batch_account(cfg, accounts, str(state.get("account") or ""), tried)
            if not acct:
                state.update(running=False, stop_reason="no eligible account")
                return state
            bot_ = B.Bot(cfg, accounts, captions, [video], store_, state_dir=STATE)
            outcome = bot_.post_once(
                acct["label"], video=video, title=title, description=description,
                insert_description=insert_description,
            )
            if outcome.ok:
                state["posted"] = int(state.get("posted") or 0) + 1
                _batch_result(state, item, "posted", "", outcome.video_id or "", acct["label"])
                state["cursor"] = cursor + 1
                return state
            if outcome.kind in ("lead_error", "fatal"):
                _record_issue(state, item, clip_name, lead_file, f"{outcome.kind}: {outcome.detail}"[:300])
                state["cursor"] = cursor + 1
                return state
            if outcome.kind in ("transient", "render"):
                state["errors"] = int(state.get("errors") or 0) + 1
                _batch_result(state, item, "error", outcome.detail, "", acct["label"])
                state.update(running=False, stop_reason=f"{outcome.kind} error: {outcome.detail}"[:200])
                return state
            # account-level (rate_limit / reauth / no_account): that account is
            # parked or flagged now, so try the next eligible one on this lead
            tried.add(acct["label"])
    finally:
        store_.conn.close()


def _batch_worker() -> None:
    while True:
        state = read_batch()
        if not state or not state.get("running"):
            return
        if state.get("stop_requested"):
            state.update(running=False, stop_requested=False, stop_reason="stopped", updated_at=B.iso(B.utcnow()))
            write_batch(state)
            return
        try:
            state = batch_tick(state)
        except Exception as exc:  # keep the run's state file truthful
            log.exception("batch tick failed")
            state.update(running=False, stop_reason=f"{type(exc).__name__}: {exc}")
        write_batch(state, keep_stop=True)
        if not state.get("running"):
            return


def spawn_batch_thread() -> None:
    global _BATCH_THREAD
    if _BATCH_THREAD and _BATCH_THREAD.is_alive():
        return
    _BATCH_THREAD = threading.Thread(target=_batch_worker, name="shorts-batch", daemon=True)
    _BATCH_THREAD.start()


def start_batch(body: dict) -> dict:
    clip = str(body.get("clip") or "")
    lead_file = str(body.get("lead_file") or "")
    account = str(body.get("account") or "")
    handle = str(body.get("telegram_username") or "").strip()
    if read_batch().get("running"):
        raise ApiBadRequest("a batch is already running")
    if not clip or not (VIDEOS / clip).exists():
        raise ApiBadRequest("pick a clip first")
    if lead_file not in lead_files():
        raise ApiBadRequest("pick a leads file first")
    accounts = B.load_accounts(ACCOUNTS)
    if account not in [a["label"] for a in accounts]:
        raise ApiBadRequest("pick a channel first")
    handle = re.sub(r"^https?://t\.me/", "", handle).lstrip("@").strip("/")
    if not handle or not TELEGRAM_USERNAME.fullmatch(handle):
        raise ApiBadRequest("enter a valid Telegram username")
    entries = parse_leads(ROOT / lead_file)
    if not entries:
        raise ApiBadRequest("this leads file has no usable leads")
    conn_ = store().conn
    try:
        pending = [e for e in entries if not lead_posted(conn_, e["username"], e["channel_name"], e.get("channel_id", ""))]
    finally:
        conn_.close()
    if not pending:
        raise ApiBadRequest(f"all {len(entries)} leads in this file are already posted, nothing to do")
    now = B.iso(B.utcnow())
    state = {
        "running": True,
        "stop_requested": False,
        "clip": clip,
        "lead_file": lead_file,
        "account": account,
        "telegram_username": handle,
        "started_at": now,
        "updated_at": now,
        "cursor": 0,
        "queue": entries,
        "posted": 0,
        "skipped": 0,
        "errors": 0,
        "stop_reason": "",
        "current": "",
        "results": [],
    }
    write_batch(state)
    spawn_batch_thread()
    return state


def stop_batch() -> dict:
    # read-modify-write under LOCK so this cannot clobber worker progress
    with LOCK:
        state = read_batch()
        if state.get("running") and not state.get("stop_requested"):
            state["stop_requested"] = True
            state["updated_at"] = B.iso(B.utcnow())
            write_json(batch_path(), state)
    return state


def resume_batch() -> None:
    """Pick a batch up where it stopped when the server restarts."""
    state = read_batch()
    if not state.get("running"):
        return
    if state.get("stop_requested"):
        state.update(running=False, stop_requested=False, stop_reason="stopped")
        write_batch(state)
        return
    if int(state.get("cursor") or 0) >= len(state.get("queue") or []):
        state.update(running=False, stop_reason="all leads exhausted")
        write_batch(state)
        return
    log.info("resuming batch %s at %s/%s", state.get("lead_file"), state.get("cursor"), len(state.get("queue") or []))
    spawn_batch_thread()


def save_config(patch: dict) -> dict:
    cfg = B.load_config(CONFIG)
    for key, value in patch.items():
        if key not in ALLOWED_CONFIG_KEYS:
            continue
        if key == "made_for_kids":
            cfg[key] = bool(value)
        elif key in ("min_gap_minutes", "max_gap_minutes"):
            cfg[key] = max(1, int(value))
        elif key == "telegram_username":
            handle = str(value).strip()
            handle = re.sub(r"^https?://t\.me/", "", handle).lstrip("@").strip("/")
            if handle and not TELEGRAM_USERNAME.fullmatch(handle):
                raise ApiBadRequest("telegram username: letters, numbers and underscores only")
            cfg[key] = handle
        else:
            cfg[key] = str(value)
    write_json(CONFIG, cfg)
    return cfg


# ------------------------------------------------------------------ handler

class Handler(BaseHTTPRequestHandler):
    server_version = "shorts-control/1.0"

    def log_message(self, fmt, *args):
        log.info("%s %s", self.address_string(), fmt % args)

    # -- plumbing
    def _json(self, payload, code=200):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _bytes(self, body: bytes, ctype: str, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        if length > 2 * 1024 * 1024:
            raise ValueError("body too large")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    # -- GET
    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        try:
            if parsed.path in ("/", "/index.html"):
                return self._bytes(UI.read_bytes(), "text/html; charset=utf-8")
            if parsed.path == "/api/state":
                return self._json(build_state())
            if parsed.path in ("/add-channel", "/add-channel/"):
                return self._bytes(render_add_channel_page().encode("utf-8"), "text/html; charset=utf-8")
            if parsed.path == "/api/add-channel/status":
                return self._json(add_channel_status())
            if parsed.path == "/api/preview":
                return self._preview(query.get("video", [""])[0], query.get("text", [""])[0])
            if parsed.path == "/api/thumb":
                return self._thumb(query.get("video", [""])[0])
            if parsed.path.startswith("/ui/"):
                target = (ROOT / "ui" / parsed.path[len("/ui/"):]).resolve()
                if UI.parent in target.parents and target.exists():
                    return self._bytes(target.read_bytes(), mimetypes.guess_type(str(target))[0] or "application/octet-stream")
            return self._json({"error": "not found"}, 404)
        except ApiBadRequest as exc:
            return self._json({"error": str(exc)}, 400)
        except Exception as exc:  # keep the page usable, report the failure
            log.exception("GET %s failed", parsed.path)
            return self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

    # -- POST
    def do_POST(self):  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        try:
            if parsed.path == "/api/select":
                return self._select(self._body_json())
            if parsed.path == "/api/project":
                return self._set_project(self._body_json())
            if parsed.path == "/api/config":
                with LOCK:
                    cfg = save_config(self._body_json())
                return self._json({"ok": True, "config": {k: cfg.get(k) for k in ALLOWED_CONFIG_KEYS}})
            if parsed.path == "/api/onscreen":
                return self._onscreen(self._body_json())
            if parsed.path == "/api/scrape-leads":
                return self._scrape_leads(self._body_json())
            if parsed.path == "/api/upload":
                return self._upload(query.get("name", [""])[0])
            if parsed.path == "/api/console-json":
                return self._console_json(query.get("name", [""])[0])
            if parsed.path == "/api/add-channel":
                return self._json(add_channel_start(self._body_json()))
            if parsed.path == "/api/post":
                return self._post(self._body_json())
            if parsed.path == "/api/batch/start":
                start_batch(self._body_json())
                return self._json({"ok": True, "batch": batch_summary()})
            if parsed.path == "/api/batch/stop":
                stop_batch()
                return self._json({"ok": True, "batch": batch_summary()})
            return self._json({"error": "not found"}, 404)
        except ApiBadRequest as exc:
            return self._json({"error": str(exc)}, 400)
        except Exception as exc:
            log.exception("POST %s failed", parsed.path)
            return self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

    # -- endpoints
    def _select(self, body: dict):
        with LOCK:
            sel = selection()
            if body.get("account"):
                sel["account"] = str(body["account"])
            if body.get("video"):
                sel["video"] = str(body["video"])
            if "lead_file" in body:
                sel["lead_file"] = str(body["lead_file"] or "")
                sel["lead_index"] = 0
            if "lead_index" in body:
                try:
                    sel["lead_index"] = max(0, int(body["lead_index"]))
                except (TypeError, ValueError):
                    raise ApiBadRequest("lead_index must be a number")
            write_json(SELECTION, sel)
        return self._json({"ok": True, "selection": sel})

    def _set_project(self, body: dict):
        account, project = str(body.get("account") or ""), str(body.get("project") or "").strip()
        if not account or not project:
            raise ApiBadRequest("account and project are required")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .:_-]{1,63}", project):
            raise ApiBadRequest("project id has invalid characters")
        with LOCK:
            accounts = read_json(ACCOUNTS, [])
            found = False
            previous = []
            for a in accounts:
                if a.get("label") == account:
                    if a.get("project"):
                        previous.append(a["project"])
                    a["project"] = project
                    found = True
            if not found:
                raise ApiBadRequest("unknown account")
            write_json(ACCOUNTS, accounts)
        remember_project_ids(previous + [project])
        return self._json({"ok": True, "account": account, "project": project})

    def _scrape_leads(self, body: dict):
        url = str(body.get("url") or "").strip()
        if not url:
            raise ApiBadRequest("paste a YouTube video link")
        try:
            result = leads_scraper.scrape(url, ROOT)
        except leads_scraper.ScrapeError as exc:
            raise ApiBadRequest(str(exc))
        with LOCK:
            sel = selection()
            sel["lead_file"] = result["file"]
            sel["lead_index"] = 0
            write_json(SELECTION, sel)
        return self._json({
            "ok": True, "file": result["file"], "video_id": result["video_id"], "count": result["count"],
        })

    def _onscreen(self, body: dict):
        name, text = str(body.get("video") or ""), str(body.get("text") or "")
        target = self._video(name)
        if len(text) > 200:
            raise ApiBadRequest("onscreen text is capped at 200 characters")
        with LOCK:
            B.set_onscreen_text(target, " ".join(text.split()))
        return self._json({"ok": True, "video": name, "onscreen_text": B.onscreen_text_for(target)})

    def _drain(self, length: int) -> None:
        """Read and discard an unread request body so the browser sees our reply
        instead of a connection reset."""
        remaining = max(0, length)
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 1024 * 1024))
            if not chunk:
                break
            remaining -= len(chunk)

    def _upload(self, name: str):
        length = int(self.headers.get("Content-Length") or 0)
        clean = safe_upload_name(name)
        if not clean:
            self._drain(length)
            raise ApiBadRequest(f"extension must be one of {', '.join(sorted(B.VIDEO_EXTS))}")
        if length <= 0:
            raise ApiBadRequest("empty upload")
        if length > MAX_UPLOAD_BYTES:
            self._drain(length)
            raise ApiBadRequest("file larger than 2 GB")
        VIDEOS.mkdir(parents=True, exist_ok=True)
        dest = VIDEOS / clean
        n = 2
        while dest.exists():
            dest = VIDEOS / f"{Path(clean).stem}-{n}{Path(clean).suffix}"
            n += 1
        tmp = dest.with_suffix(dest.suffix + ".part")
        remaining = length
        with tmp.open("wb") as fh:
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 1024 * 1024))
                if not chunk:
                    break
                fh.write(chunk)
                remaining -= len(chunk)
        if remaining != 0:
            tmp.unlink(missing_ok=True)
            raise ApiBadRequest("upload interrupted")
        tmp.replace(dest)
        record = next((v for v in list_videos() if v["name"] == dest.name), {"name": dest.name, "size": length})
        return self._json({"ok": True, "video": record})

    def _console_json(self, name: str):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            raise ApiBadRequest("empty upload")
        if length > MAX_CONSOLE_JSON_BYTES:
            self._drain(length)
            raise ApiBadRequest("console JSON must be 64 KB or smaller")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ApiBadRequest("upload interrupted")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ApiBadRequest("that file is not valid JSON")
        _client_id, _client_secret, project_id = parse_console_json(data)
        CONSOLE_JSON_DIR.mkdir(parents=True, exist_ok=True)
        with LOCK:
            clean = safe_console_json_name(name)
            dest = CONSOLE_JSON_DIR / clean
            n = 2
            while dest.exists():
                dest = CONSOLE_JSON_DIR / f"{Path(clean).stem}-{n}.json"
                n += 1
            tmp = dest.with_name(dest.name + ".part")
            tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            os.chmod(tmp, 0o600)
            tmp.replace(dest)
        if project_id:
            remember_project_ids([project_id])
        return self._json({"ok": True, "file": dest.name, "project_id": project_id})

    def _post(self, body: dict):
        label = str(body.get("account") or "")
        cfg = B.load_config(CONFIG)
        accounts = B.load_accounts(ACCOUNTS)
        captions = B.load_captions(ROOT)
        videos = B.load_videos(VIDEOS)
        store_ = B.Store(DB)
        username = str(body.get("username") or "").strip().lstrip("@")
        channel_name = " ".join(str(body.get("channel_name") or "").split())
        if not username or not channel_name:
            store_.conn.close()
            raise ApiBadRequest("pick a lead first")
        channel_id = str(body.get("channel_id") or "").strip()
        if not CHANNEL_ID.fullmatch(channel_id):
            lead_file = str(selection().get("lead_file") or "")
            match_entry = next(
                (e for e in parse_leads(ROOT / lead_file)
                 if e["username"].lower() == username.lower() and e["channel_name"] == channel_name),
                None,
            ) if lead_file else None
            channel_id = match_entry.get("channel_id", "") if match_entry else ""
        if not CHANNEL_ID.fullmatch(channel_id):
            store_.conn.close()
            raise ApiBadRequest("this lead has no channel id, so it cannot be tagged")

        handle = str(body.get("telegram_username") or cfg.get("telegram_username") or "").strip()
        handle = re.sub(r"^https?://t\.me/", "", handle).lstrip("@").strip("/")
        if not handle or not TELEGRAM_USERNAME.fullmatch(handle):
            store_.conn.close()
            raise ApiBadRequest("enter a valid Telegram username")

        # YouTube only links mentions written as @UC{channelId}, and only
        # videos.update parses them. Insert the mention-free body first, then
        # re-save with the @UC mention right after upload. A lead without a
        # channel id is not posted at all: no plain-text mentions.
        title, description, insert_description, onscreen = build_post_payload(cfg, channel_name, channel_id)

        video = None
        video_name = str(body.get("video") or "")
        if video_name:
            video = self._video(video_name)
            B.set_onscreen_text(video, onscreen)

        bot_ = B.Bot(cfg, accounts, captions, videos, store_, state_dir=STATE)
        outcome = bot_.post_once(
            label or None, video=video, title=title, description=description,
            insert_description=insert_description,
        )
        store_.conn.close()
        return self._json({
            "ok": outcome.ok, "kind": outcome.kind, "account": outcome.account,
            "video_id": outcome.video_id, "detail": outcome.detail,
        })

    def _video(self, name: str) -> Path:
        if not SAFE_NAME.match(name):
            raise ApiBadRequest("bad video name")
        target = VIDEOS / name
        if not target.exists():
            raise ApiBadRequest("unknown video")
        return target

    def _preview(self, name: str, text: str):
        target = self._video(name)
        dest = STATE / "render" / "preview.jpg"
        try:
            frame = B.render_preview(target, " ".join(text.split()) or " ", dest, STATE)
        except B.ApiError as exc:
            return self._json({"error": exc.message}, 500)
        return self._bytes(frame.read_bytes(), "image/jpeg")

    def _thumb(self, name: str):
        target = self._video(name)
        dest = STATE / "render" / f"thumb-{target.stem}.jpg"
        if not dest.exists():
            STATE.joinpath("render").mkdir(parents=True, exist_ok=True)
            subprocess.run([
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", "0.2",
                "-i", str(target), "-frames:v", "1", "-vf", "scale=-2:220", str(dest),
            ], capture_output=True)
        if not dest.exists():
            return self._json({"error": "no frame"}, 500)
        return self._bytes(dest.read_bytes(), "image/jpeg")


class ApiBadRequest(Exception):
    pass


def main() -> int:
    parser = argparse.ArgumentParser(description="shorts-bot control centre")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s")
    STATE.mkdir(parents=True, exist_ok=True)
    resume_batch()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"control centre: http://{args.host}:{args.port}/   (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
