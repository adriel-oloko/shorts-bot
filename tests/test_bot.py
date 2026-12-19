#!/usr/bin/env python3
"""Offline tests for shorts-bot. Runs against tests/fake_youtube.py, no network.

  python tests/test_bot.py
"""
from __future__ import annotations

import contextlib
import http.server
import io
import json
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qsl, urlparse

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import bot as B  # noqa: E402
import fake_youtube  # noqa: E402

NOW = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)


def make_account(label: str, project: str) -> dict:
    return {"label": label, "project": project, "client_id": "cid", "client_secret": "csec", "refresh_token": "rt"}


class Base(unittest.TestCase):
    mode = "ok"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="shortsbot-"))
        self.server, self.yt, self.base = fake_youtube.start(self.mode)
        self._upload_url, self._token_url, self._videos_url = B.UPLOAD_URL, B.OAUTH_TOKEN_URL, B.VIDEOS_URL
        B.UPLOAD_URL = f"{self.base}/upload/youtube/v3/videos"
        B.OAUTH_TOKEN_URL = f"{self.base}/token"
        B.VIDEOS_URL = f"{self.base}/youtube/v3/videos"
        (self.tmp / "videos").mkdir()
        self.video = self.tmp / "videos" / "clip.mp4"
        self.video.write_bytes(bytes(range(256)) * 4096)   # 1 MiB
        self.captions = [
            {"text": "first caption", "tags": ["@one"]},
            {"text": "second caption", "tags": []},
            {"text": "third caption", "tags": ["@two", "three"]},
        ]
        self.cfg = dict(B.DEFAULTS)
        self.cfg.update({"chunk_size_mb": 0.25, "min_gap_minutes": 10, "max_gap_minutes": 20})
        self.store = B.Store(self.tmp / "state" / "posts.db")
        self.now = NOW
        self.bot = B.Bot(
            self.cfg, [make_account("a1", "p1")], self.captions, [self.video], self.store,
            session=requests.Session(), now_fn=lambda: self.now, rng=random.Random(7),
        )

    def tearDown(self):
        B.UPLOAD_URL, B.OAUTH_TOKEN_URL, B.VIDEOS_URL = self._upload_url, self._token_url, self._videos_url
        self.server.shutdown()
        self.server.server_close()
        self.store.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestUpload(Base):
    def test_chunked_upload_completes_and_returns_id(self):
        token = self.bot.tokens.get(self.bot.accounts[0], self.bot.session)
        vid, payload = B.upload_video(
            self.bot.session, token, self.video, "title", "desc", self.cfg, 256 * 1024
        )
        self.assertEqual(vid, "FAKEVIDEO123")
        self.assertEqual(payload["snippet"]["channelId"], "UC_fake_channel")
        self.assertEqual(len(self.yt.uploads), 1)
        sess = self.yt.uploads[0]
        self.assertEqual(sess["received"], self.video.stat().st_size)
        self.assertEqual(sess["chunks"], 4)
        self.assertEqual(sess["meta"]["status"]["privacyStatus"], "public")
        self.assertEqual(sess["meta"]["snippet"]["categoryId"], "24")

    def test_post_once_records_success(self):
        out = self.bot.post_once()
        self.assertTrue(out.ok, out.detail)
        self.assertEqual(out.video_id, "FAKEVIDEO123")
        rows = self.store.recent(1)
        self.assertEqual(rows[0]["status"], "ok")
        self.assertEqual(rows[0]["account"], "a1")
        self.assertEqual(self.store.get_account("a1")["channel_id"], "UC_fake_channel")

    def test_metadata_building(self):
        title = B.build_title({"text": "x" * 200, "tags": []}, self.cfg)
        self.assertLessEqual(len(title), 100)
        self.assertTrue(title.endswith("..."))
        desc = B.build_description(self.captions[2], self.cfg)
        self.assertIn("@two @three", desc)
        self.assertNotIn("#", desc)
        self.assertNotIn("<", B.build_title({"text": "<b>hi</b>", "tags": []}, self.cfg))

    def test_post_once_uses_explicit_caption_video_and_peek_does_not_consume(self):
        first = self.bot.peek_caption()
        self.assertEqual(self.bot.peek_caption()["text"], first["text"])
        out = self.bot.post_once(
            "a1",
            caption={"text": "composer title", "tags": ["@lead"]},
            video=self.video,
        )
        self.assertTrue(out.ok, out.detail)
        sess = self.yt.uploads[0]
        self.assertEqual(sess["meta"]["snippet"]["title"], "composer title")
        self.assertIn("@lead", sess["meta"]["snippet"]["description"])
        self.assertEqual(self.store.recent(1)[0]["video"], "clip.mp4")
        self.assertEqual(self.yt.updates, [], "no mention draft, no follow-up update")
        self.assertEqual(self.yt.status_updates, [], "no mention, no private hold")
        self.assertEqual(sess["meta"]["status"]["privacyStatus"], "public")

    def test_post_once_replaces_plain_mention_with_uc_id_via_update(self):
        mention = "@UC1234567890123456789012"
        out = self.bot.post_once(
            "a1", video=self.video, title="title",
            description=f"{mention} body", insert_description="@handle body",
        )
        self.assertTrue(out.ok, out.detail)
        self.assertEqual(self.yt.uploads[0]["meta"]["snippet"]["description"], "@handle body")
        self.assertEqual(len(self.yt.updates), 1)
        upd = self.yt.updates[0]
        self.assertEqual(upd["meta"]["id"], "FAKEVIDEO123")
        self.assertEqual(upd["meta"]["snippet"]["description"], f"{mention} body")
        self.assertEqual(upd["meta"]["snippet"]["title"], "title")
        self.assertIn("part=snippet", upd["query"])
        self.assertEqual(self.store.recent(1)[0]["caption"], f"{mention} body")

    def test_mention_post_uploads_private_then_publishes_after_snippet_update(self):
        mention = "@UC1234567890123456789012"
        out = self.bot.post_once("a1", video=self.video, title="title",
                                 description=f"{mention} body", insert_description="body")
        self.assertTrue(out.ok, out.detail)
        self.assertEqual(self.yt.uploads[0]["meta"]["status"]["privacyStatus"], "private")
        self.assertEqual(self.yt.updates[0]["meta"]["snippet"]["description"], f"{mention} body")
        self.assertEqual(len(self.yt.status_updates), 1)
        self.assertEqual(self.yt.status_updates[0]["meta"]["status"]["privacyStatus"], "public")
        self.assertEqual(self.yt.status_updates[0]["meta"]["id"], "FAKEVIDEO123")
        self.assertIn("part=status", self.yt.status_updates[0]["query"])

    def test_post_once_without_draft_strips_mention_before_insert_then_updates(self):
        mention = "@UC1234567890123456789012"
        out = self.bot.post_once("a1", video=self.video, title="title", description=f"{mention} body")
        self.assertTrue(out.ok, out.detail)
        self.assertEqual(self.yt.uploads[0]["meta"]["snippet"]["description"], "body")
        self.assertEqual(self.yt.updates[0]["meta"]["snippet"]["description"], f"{mention} body")

    def test_mention_dropped_by_youtube_is_retried_and_lands(self):
        mention = "@UC1234567890123456789012"
        self.yt.drop_mentions = 1
        self.bot.sleep = lambda _s: None
        out = self.bot.post_once(
            "a1", video=self.video, title="title",
            description=f"{mention} body", insert_description="body",
        )
        self.assertTrue(out.ok, out.detail)
        self.assertEqual(out.detail, "")
        self.assertEqual(len(self.yt.updates), 2, "dropped mention is PUT again")
        self.assertEqual(self.yt.descriptions["FAKEVIDEO123"], f"{mention} body")

    def test_mention_keeps_dropping_is_recorded_as_error_not_posted(self):
        mention = "@UC1234567890123456789012"
        self.yt.drop_mentions = -1
        self.bot.sleep = lambda _s: None
        out = self.bot.post_once(
            "a1", video=self.video, title="title",
            description=f"{mention} body", insert_description="body",
        )
        self.assertFalse(out.ok)
        self.assertEqual(out.kind, "lead_error")
        self.assertEqual(out.video_id, "FAKEVIDEO123")
        self.assertIn("mention not applied", out.detail)
        self.assertEqual(len(self.yt.updates), 3)
        self.assertEqual(self.yt.descriptions["FAKEVIDEO123"], "body")
        row = self.store.recent(1)[0]
        self.assertEqual(row["status"], "error")
        self.assertEqual(row["video_id"], "FAKEVIDEO123")
        self.assertIn("mention not applied", row["error"])
        # the upload still spent one of the project's insert calls
        self.assertEqual(self.store.count_upload_since("p1", B.iso(NOW - timedelta(days=1))), 1)
        self.assertEqual(self.store.count_ok_since("p1", B.iso(NOW - timedelta(days=1))), 0)

    def test_mention_is_live_helper(self):
        self.assertTrue(B.mention_is_live("@thetowtank body", "body"))
        self.assertTrue(B.mention_is_live("@UC1234567890123456789012 body", "body"))
        self.assertFalse(B.mention_is_live("body", "body"))
        self.assertFalse(B.mention_is_live(None, "body"))
        self.assertFalse(B.mention_is_live("", "body"))


class TestRateLimit(Base):
    mode = "quota"

    def test_rate_limit_parks_account_30h_and_pauses_60m(self):
        out = self.bot.post_once()
        self.assertFalse(out.ok)
        self.assertEqual(out.kind, "rate_limit")
        row = self.store.get_account("a1")
        self.assertEqual(row["cooldown_until"], B.iso(NOW + timedelta(hours=30)))
        self.assertEqual(self.bot.pause_until, NOW + timedelta(minutes=60))
        self.assertEqual(self.store.recent(1)[0]["status"], "error")
        self.assertEqual(self.bot.eligible(NOW), [])

    def test_account_is_unusable_for_29_hours_then_usable_at_30(self):
        self.bot.post_once()
        self.assertEqual(self.bot.eligible(NOW + timedelta(hours=29)), [])
        self.assertEqual(len(self.bot.eligible(NOW + timedelta(hours=30))), 1)

    def test_project_quota_cooldown_holds_even_with_local_capacity_left(self):
        # YouTube reports the project's daily upload cap while the local ledger
        # is still one insert short; the park must not be lifted on that count.
        self.store.set_cooldown(
            "a1", B.iso(NOW + timedelta(hours=30)),
            "Quota exceeded for quota metric 'Video Uploads' and limit 'Video Uploads per day' of "
            "service 'youtube.googleapis.com' for consumer 'project_number:220816730907'.",
        )
        self.assertEqual(self.bot.eligible(NOW), [])
        self.assertEqual(self.store.get_account("a1")["cooldown_until"], B.iso(NOW + timedelta(hours=30)))

    def test_quota_cooldown_from_retired_project_clears_when_project_changes(self):
        self.store.set_cooldown(
            "a1", B.iso(NOW + timedelta(hours=30)),
            "Quota exceeded for quota metric 'Video Uploads' and limit 'Video Uploads per day' of "
            "service 'youtube.googleapis.com' for consumer 'project_number:220816730907'.",
        )
        B.clear_stale_quota_cooldowns(self.store, [make_account("a1", "p2")], NOW, 100)
        self.assertIsNone(self.store.get_account("a1")["cooldown_until"])

    def test_service_disabled_is_not_fatal(self):
        kind, _ = B.classify_error(403, json.dumps({"error": {
            "message": "YouTube Data API v3 has not been used in project 1 before or it is disabled.",
            "errors": [{"reason": "accessNotConfigured"}],
        }}))
        self.assertEqual(kind, "not_configured")

    def test_pause_then_switch_account(self):
        cfg = dict(self.cfg)
        accounts = [make_account("a1", "p1"), make_account("a2", "p2")]
        store = B.Store(self.tmp / "state" / "switch.db")
        bot = B.Bot(cfg, accounts, self.captions, [self.video], store,
                    session=requests.Session(), now_fn=lambda: self.now, rng=random.Random(1))
        self.yt.mode = "quota"
        first = bot.post_once()
        self.assertEqual(first.kind, "rate_limit")
        self.assertIsNotNone(bot.pause_until)
        # the parked account is out of the pool, the other one is still available
        self.assertEqual([a["label"] for a in bot.eligible(self.now)], ["a2"])
        # after the hour pause, next attempt lands on the other account and succeeds
        self.yt.mode = "ok"
        bot.pause_until = None
        second = bot.post_once()
        self.assertTrue(second.ok, second.detail)
        self.assertEqual(second.account, "a2")
        store.conn.close()

    def test_429_is_treated_as_rate_limit(self):
        self.yt.mode = "rate_429"
        out = self.bot.post_once()
        self.assertEqual(out.kind, "rate_limit")


class TestReauth(Base):
    mode = "bad_token"

    def test_bad_refresh_token_disables_account(self):
        out = self.bot.post_once()
        self.assertEqual(out.kind, "reauth")
        self.assertEqual(self.store.get_account("a1")["needs_reauth"], 1)
        self.assertEqual(self.bot.eligible(NOW), [])
        self.assertIsNone(self.bot.pause_until)


class TestQuota(Base):
    def test_daily_cap_per_project_blocks_then_resets_at_pt_midnight(self):
        self.cfg["daily_limit_per_project"] = 2
        for _ in range(2):
            self.assertTrue(self.bot.post_once().ok)
        self.assertEqual(self.bot.eligible(self.now), [])
        wake = self.bot.next_wake(self.now)
        self.assertEqual(wake, B.next_pt_midnight_utc(self.now))
        self.assertEqual(wake, datetime(2026, 12, 15, 8, 0, 0, tzinfo=timezone.utc))  # 00:00 PT (PST)
        # a second account on the same project does not get extra quota
        two = B.Bot(self.cfg, [make_account("a1", "p1"), make_account("a2", "p1")], self.captions,
                    [self.video], self.store, now_fn=lambda: self.now)
        self.assertEqual(two.eligible(self.now), [])
        # a separate project is unaffected
        three = B.Bot(self.cfg, [make_account("a1", "p1"), make_account("b1", "p2")], self.captions,
                      [self.video], self.store, now_fn=lambda: self.now)
        self.assertEqual([a["label"] for a in three.eligible(self.now)], ["b1"])

    def test_caption_deck_uses_every_caption_once_before_repeating(self):
        seen = [self.bot.pick_caption()["text"] for _ in range(3)]
        self.assertEqual(sorted(seen), sorted(c["text"] for c in self.captions))
        self.assertIn(self.bot.pick_caption()["text"], [c["text"] for c in self.captions])


class TestDeviceThrottle(Base):
    def seed_device_posts(self, n: int, account: str = "seed", when: datetime | None = None) -> None:
        for i in range(n):
            self.store.record_post(
                account, "p9", "clip.mp4", f"SEED{i}", "cap", "ok", None,
                B.iso(when or (NOW - timedelta(days=30))),
            )

    def cycle(self, label: str = "a1") -> dict:
        return json.loads(self.store.kv_get(f"throttle:{label}"))

    def test_under_device_limit_no_throttle(self):
        self.seed_device_posts(499)
        self.assertEqual([a["label"] for a in self.bot.eligible(NOW)], ["a1"])
        self.assertIsNone(self.store.kv_get("throttle:a1"))

    def test_past_device_limit_draws_allowance_between_10_and_15(self):
        self.seed_device_posts(500)
        self.assertEqual([a["label"] for a in self.bot.eligible(NOW)], ["a1"])
        quota = self.cycle()["quota"]
        self.assertGreaterEqual(quota, 10)
        self.assertLessEqual(quota, 15)
        # the allowance sticks across eligibility checks and bot instances
        again = B.Bot(self.cfg, [make_account("a1", "p1")], self.captions, [self.video], self.store,
                      now_fn=lambda: self.now, rng=random.Random(99))
        again.eligible(NOW)
        self.assertEqual(self.cycle()["quota"], quota)

    def test_channel_parks_once_its_allowance_is_used(self):
        self.cfg["channel_throttle_min_posts"] = 3
        self.cfg["channel_throttle_max_posts"] = 3
        self.seed_device_posts(500)
        self.seed_device_posts(3, account="a1", when=NOW)
        self.assertEqual(self.bot.eligible(NOW), [])
        row = self.store.get_account("a1")
        self.assertEqual(row["cooldown_until"], B.iso(NOW + timedelta(hours=30)))
        self.assertIn("device post throttle: 3/3 posts", row["last_error"])

    def test_other_channels_keep_posting_after_one_parks(self):
        self.cfg["channel_throttle_min_posts"] = 2
        self.cfg["channel_throttle_max_posts"] = 2
        self.seed_device_posts(500)
        self.seed_device_posts(2, account="a1", when=NOW)
        two = B.Bot(self.cfg, [make_account("a1", "p1"), make_account("b1", "p2")], self.captions,
                    [self.video], self.store, now_fn=lambda: self.now, rng=random.Random(5))
        self.assertEqual([a["label"] for a in two.eligible(NOW)], ["b1"])
        self.assertIsNotNone(self.store.get_account("a1")["cooldown_until"])
        self.assertIsNone(self.store.get_account("b1")["cooldown_until"])

    def test_park_expiry_opens_a_fresh_cycle(self):
        self.cfg["channel_throttle_min_posts"] = 2
        self.cfg["channel_throttle_max_posts"] = 2
        self.seed_device_posts(500)
        self.seed_device_posts(2, account="a1", when=NOW)
        self.assertEqual(self.bot.eligible(NOW), [])
        later = NOW + timedelta(hours=30, minutes=1)
        self.assertEqual([a["label"] for a in self.bot.eligible(later)], ["a1"])
        self.assertEqual(self.cycle()["since"], B.iso(NOW + timedelta(hours=30)))

    def test_gulder_file_suspends_the_throttle(self):
        self.cfg["channel_throttle_min_posts"] = 2
        self.cfg["channel_throttle_max_posts"] = 2
        self.seed_device_posts(500)
        self.seed_device_posts(5, account="a1", when=NOW)
        (self.tmp / "videos" / "GULDER.txt").write_text("", encoding="utf-8")
        self.assertEqual([a["label"] for a in self.bot.eligible(NOW)], ["a1"])
        self.assertIsNone(self.store.get_account("a1")["cooldown_until"])

    def test_removing_gulder_starts_a_fresh_allowance(self):
        self.cfg["channel_throttle_min_posts"] = 2
        self.cfg["channel_throttle_max_posts"] = 2
        self.seed_device_posts(500)
        gulder = self.tmp / "videos" / "GULDER.txt"
        gulder.write_text("", encoding="utf-8")
        self.seed_device_posts(5, account="a1", when=NOW)
        self.bot.eligible(NOW)
        gulder.unlink()
        later = NOW + timedelta(hours=1)
        self.assertEqual([a["label"] for a in self.bot.eligible(later)], ["a1"])
        self.assertEqual(self.cycle()["since"], B.iso(later))

    def test_throttled_channel_cannot_post(self):
        self.cfg["channel_throttle_min_posts"] = 1
        self.cfg["channel_throttle_max_posts"] = 1
        self.seed_device_posts(500)
        self.seed_device_posts(1, account="a1", when=NOW)
        outcome = self.bot.post_once()
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.kind, "no_account")
        self.assertEqual(len(self.yt.uploads), 0)


class Clock:
    """Deterministic clock: sleep advances time instead of waiting."""

    def __init__(self, start: datetime):
        self.t = start

    def now(self) -> datetime:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)


class TestLoop(Base):
    mode = "ok"

    def test_run_loop_posts_with_random_gaps(self):
        clock = Clock(NOW)
        b = B.Bot(self.cfg, [make_account("a1", "p1")], self.captions, [self.video], self.store,
                  session=requests.Session(), now_fn=clock.now, rng=random.Random(3), sleep_fn=clock.sleep)
        b.run(max_posts=3)
        self.assertEqual(self.store.count_ok_since("p1", B.iso(NOW - timedelta(days=1))), 3)
        self.assertGreaterEqual(clock.t, NOW + timedelta(minutes=20))

    def test_run_loop_pauses_an_hour_then_switches_account(self):
        self.yt.mode = "quota_once"
        clock = Clock(NOW)
        store = B.Store(self.tmp / "state" / "loop.db")
        b = B.Bot(self.cfg, [make_account("a1", "p1"), make_account("a2", "p2")], self.captions,
                  [self.video], store, session=requests.Session(), now_fn=clock.now,
                  rng=random.Random(5), sleep_fn=clock.sleep)
        b.run(max_posts=1)
        ok = [r for r in store.recent(5) if r["status"] == "ok"]
        errs = [r for r in store.recent(5) if r["status"] == "error"]
        self.assertEqual(len(ok), 1)
        self.assertEqual(len(errs), 1)
        self.assertNotEqual(ok[0]["account"], errs[0]["account"])
        self.assertGreaterEqual(clock.t, NOW + timedelta(minutes=60))   # the hour pause was observed
        parked = [r["label"] for r in store.all_accounts() if r["cooldown_until"] == B.iso(NOW + timedelta(hours=30))]
        self.assertEqual(parked, [errs[0]["account"]])
        store.conn.close()


class TestCli(Base):
    def test_cli_once_posts_and_exits_zero(self):
        accounts = self.tmp / "accounts.json"
        accounts.write_text(json.dumps([make_account("a1", "p1"), make_account("b1", "p2")]))
        (self.tmp / "captions.jsonl").write_text(
            (ROOT / "captions.jsonl").read_text(encoding="utf-8"), encoding="utf-8"
        )
        cfg = self.tmp / "config.json"
        cfg.write_text(json.dumps({"chunk_size_mb": 0.25}), encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = B.main([
                "once", "--accounts", str(accounts), "--config", str(cfg),
                "--state", str(self.tmp / "cli.db"), "--videos-dir", str(self.tmp / "videos"),
                "--captions-dir", str(self.tmp), "--seed", "1",
            ])
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertIn("FAKEVIDEO123", buf.getvalue())
        self.assertEqual(len(self.yt.uploads), 1)


class TestAuthFlow(unittest.TestCase):
    """Loopback consent flow against the fake token endpoint."""

    def test_consent_exchanges_code_and_returns_refresh_token(self):
        import socket
        import urllib.parse
        import auth as A

        server, yt, base = fake_youtube.start()
        old_token_url, old_open = A.TOKEN_URL, A.webbrowser.open
        A.TOKEN_URL = base + "/token"
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        seen = {}

        def fake_browser(url: str) -> bool:
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
            seen.update(q)
            # act as Google redirecting back to the loopback listener
            requests.get(q["redirect_uri"], params={"code": "fake-code", "state": q["state"]}, timeout=5)
            return True

        A.webbrowser.open = fake_browser
        try:
            tokens = A.consent("cid", "csec", port)
        finally:
            A.TOKEN_URL, A.webbrowser.open = old_token_url, old_open
            server.shutdown()
            server.server_close()
        self.assertEqual(tokens["access_token"], "fake-access-token")
        self.assertEqual(seen["code_challenge_method"], "S256")
        self.assertEqual(seen["access_type"], "offline")
        self.assertIn("youtube.upload", seen["scope"])
        self.assertTrue(seen["redirect_uri"].startswith("http://127.0.0.1:"))


class TestTemplate(Base):
    def test_default_template_places_text_and_tags(self):
        desc = B.build_description({"text": "hello there", "tags": ["@a"]}, self.cfg)
        self.assertEqual(desc, "hello there\n\n@a")
        self.assertEqual(B.build_description({"text": "hello there", "tags": []}, self.cfg), "hello there")

    def test_custom_template_and_empty_tags_collapse(self):
        cfg = dict(self.cfg, description_template="WATCH: {text}\n{tags}")
        desc = B.build_description({"text": "line one", "tags": []}, cfg)
        self.assertEqual(desc, "WATCH: line one")
        desc2 = B.build_description({"text": "x", "tags": ["@two", "three"]}, cfg)
        self.assertEqual(desc2, "WATCH: x\n@two @three")

    def test_wrap_text(self):
        self.assertEqual(B.wrap_text("one two three four five six", width=9), "one two\nthree\nfour five\nsix")
        self.assertEqual(B.wrap_text("", width=9), "")


class TestOnscreen(Base):
    """Real ffmpeg render of a 1s 180x320 clip."""

    def setUp(self):
        super().setUp()
        self.src = self.tmp / "videos" / "clip_real.mp4"
        subprocess.run([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=black:s=180x320:d=1:r=12",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(self.src),
        ], check=True, capture_output=True)

    def _bright_pixels(self, path: Path) -> int:
        out = subprocess.run([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", "0.5", "-i", str(path),
            "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-",
        ], capture_output=True)
        return sum(1 for b in out.stdout if b > 180)

    def test_render_burns_visible_text_and_caches(self):
        self.assertEqual(self._bright_pixels(self.src), 0, "source clip is black")
        rendered = B.render_onscreen(self.src, "STOP DOING THIS TODAY", self.tmp / "state" / "render" / "clip_real.mp4", self.tmp / "state")
        self.assertTrue(rendered.exists())
        self.assertGreater(self._bright_pixels(rendered), 200, "text pixels rendered")
        first_mtime = rendered.stat().st_mtime_ns
        again = B.render_onscreen(self.src, "STOP DOING THIS TODAY", self.tmp / "state" / "render" / "clip_real.mp4", self.tmp / "state")
        self.assertEqual(again, rendered)
        self.assertEqual(again.stat().st_mtime_ns, first_mtime, "cached, not re-rendered")
        other = B.render_onscreen(self.src, "different text", self.tmp / "state" / "render" / "clip_real.mp4", self.tmp / "state")
        self.assertNotEqual(other, rendered)

    def test_layout_scales_to_clip_width_and_caps_lines(self):
        lines, fontsize = B.layout_onscreen("Nobody tells you this part of the deal at all", self.src)
        self.assertEqual(fontsize, 18)                       # 180px wide * 0.075, floor 18
        self.assertLessEqual(len(lines), 5)
        longest, small = B.layout_onscreen("word " * 80, self.src)
        self.assertEqual(len(longest), 5)
        self.assertLess(small, 18, "long copy shrinks the font before truncating")
        self.assertTrue(longest[-1].endswith("…"), "fifth line is truncated with an ellipsis")

    def test_long_two_paragraph_copy_fits_without_truncation(self):
        src = self.tmp / "videos" / "wide.mp4"
        subprocess.run([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=black:s=1080x1920:d=1:r=12",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(src),
        ], check=True, capture_output=True)
        text = ("Bob Clips want to reach me directly?\n"
                "Telegram link is in my bio, message me and I'll reply as soon as I see it.")
        lines, fontsize = B.layout_onscreen(text, src)
        self.assertLessEqual(len(lines), 5)
        self.assertFalse(any(line.endswith("…") for line in lines), lines)
        self.assertEqual(" ".join(lines).replace("  ", " ").split(), text.split())

    def test_filters_are_one_drawtext_per_line_without_newline_glyphs(self):
        lines, fontsize = B.layout_onscreen("Nobody tells you this", self.src)
        self.assertEqual(len(lines), 2)
        files = B.write_line_files(lines, self.tmp / "state" / "render", "t", "abc")
        self.assertTrue(all("\n" not in f.read_text() for f in files))
        vf = B.build_onscreen_filters(files, B.find_font(), fontsize)
        self.assertEqual(vf.count("drawtext="), 2)
        self.assertIn("h*0.055+", vf)

    def test_preview_frame_renders(self):
        frame = B.render_preview(self.src, "hook text", self.tmp / "state" / "render" / "p.jpg", self.tmp / "state")
        self.assertTrue(frame.exists())
        self.assertGreater(frame.stat().st_size, 1000)

    def test_sidecar_roundtrip(self):
        B.set_onscreen_text(self.src, " hook line ")
        self.assertEqual(B.onscreen_text_for(self.src), "hook line")
        B.set_onscreen_text(self.src, "")
        self.assertEqual(B.onscreen_text_for(self.src), "")
        self.assertEqual(B.onscreen_text_for(self.tmp / "videos" / "nope.mp4"), "")

    def test_post_once_uploads_the_rendered_copy_and_clears_the_cache(self):
        B.set_onscreen_text(self.src, "ONSCREEN HOOK")
        store = B.Store(self.tmp / "state" / "os.db")
        b = B.Bot(self.cfg, [make_account("a1", "p1"), make_account("b2", "p2")], self.captions,
                  [self.src], store, session=requests.Session(), now_fn=lambda: self.now,
                  rng=random.Random(2), state_dir=self.tmp / "state")
        out = b.post_once("b2")
        self.assertTrue(out.ok, out.detail)
        self.assertEqual(out.account, "b2")
        # the rendered copy went up, not the raw clip, and the cache is dropped
        self.assertNotEqual(self.yt.uploads[0]["total"], self.src.stat().st_size)
        self.assertEqual(list((self.tmp / "state" / "render").glob("clip_real-*.mp4")), [],
                         "render cache cleared after a successful post")
        store.conn.close()


class TestClassify(unittest.TestCase):
    def test_buckets(self):
        self.assertEqual(B.classify_error(403, json.dumps({"error": {"errors": [{"reason": "quotaExceeded"}]}}))[0], "rate_limit")
        self.assertEqual(B.classify_error(400, json.dumps({"error": {"errors": [{"reason": "uploadLimitExceeded"}]}}))[0], "rate_limit")
        self.assertEqual(B.classify_error(429, "{}")[0], "rate_limit")
        self.assertEqual(B.classify_error(401, json.dumps({"error": "invalid_grant"}))[0], "reauth")
        self.assertEqual(B.classify_error(503, "upstream")[0], "transient")
        self.assertEqual(B.classify_error(400, json.dumps({"error": {"message": "invalid title"}}))[0], "fatal")


class TestLeadChannelIds(unittest.TestCase):
    def test_parse_leads_keeps_optional_channel_id(self):
        import server as S

        tmp = Path(tempfile.mkdtemp(prefix="shortsbot-leads-"))
        try:
            f = tmp / "leads.txt"
            f.write_text(
                "alice,Alice Daily,UCabcdefghijklmnopqrstuv\n"
                "bob,Bob Clips\n"
                "carol,Carol, Inc\n",
                encoding="utf-8",
            )
            entries = S.parse_leads(f)
            self.assertEqual(entries[0]["channel_id"], "UCabcdefghijklmnopqrstuv")
            self.assertEqual(entries[1]["channel_id"], "")
            self.assertEqual(entries[2]["channel_name"], "Carol, Inc")
            self.assertTrue(S.caption_matches_lead(
                "@UCabcdefghijklmnopqrstuv Click the link", "alice", "Alice Daily",
                "UCabcdefghijklmnopqrstuv",
            ))
            self.assertTrue(S.caption_matches_lead("@alice Click the link", "alice", "Alice Daily"))
            self.assertFalse(S.caption_matches_lead("@other Click the link", "alice", "Alice Daily"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestBatch(Base):
    mode = "ok"

    def setUp(self):
        super().setUp()
        import server as S
        self.S = S
        self.saved = {k: getattr(S, k) for k in
                      ("ROOT", "STATE", "DB", "CONFIG", "ACCOUNTS", "VIDEOS", "SELECTION")}
        S.ROOT = self.tmp
        S.STATE = self.tmp / "state"
        S.DB = self.tmp / "state" / "posts.db"
        S.CONFIG = self.tmp / "config.json"
        S.ACCOUNTS = self.tmp / "accounts.json"
        S.VIDEOS = self.tmp / "videos"
        S.SELECTION = self.tmp / "state" / "selection.json"
        (self.tmp / "state").mkdir(exist_ok=True)
        subprocess.run([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=black:s=180x320:d=0.6:r=12",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(self.video),
        ], check=True, capture_output=True)
        S.ACCOUNTS.write_text(json.dumps([
            make_account("a1", "p1"), make_account("b1", "p2"),
        ]), encoding="utf-8")
        self.set_daily(1)
        (self.tmp / "captions.jsonl").write_text(json.dumps({"text": "hello", "tags": []}) + "\n", encoding="utf-8")
        self.uc = lambda ch: "UC" + ch * 22
        (self.tmp / "leads.txt").write_text(
            "# scratch\n"
            f"alice,Alice Daily,{self.uc('a')}\n"
            f"bob,Bob Clips,{self.uc('b')}\n"
            "carol,\"Carol, Inc\"\n"
            f"alice,Alice Again,{self.uc('a')}\n",
            encoding="utf-8",
        )

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(self.S, k, v)
        super().tearDown()

    def set_daily(self, n):
        (self.tmp / "config.json").write_text(json.dumps({
            "chunk_size_mb": 0.25, "telegram_username": "handle", "daily_limit_per_project": n,
        }), encoding="utf-8")

    def state(self):
        return {
            "running": True, "stop_requested": False, "clip": "clip.mp4", "lead_file": "leads.txt",
            "account": "a1", "telegram_username": "handle",
            "started_at": "", "updated_at": "", "cursor": 0,
            "queue": self.S.parse_leads(self.tmp / "leads.txt"),
            "posted": 0, "skipped": 0, "errors": 0, "stop_reason": "", "current": "", "results": [],
        }

    def test_parse_leads_dedupes_repeated_username(self):
        entries = self.S.parse_leads(self.tmp / "leads.txt")
        self.assertEqual([e["username"] for e in entries], ["alice", "bob", "carol"])

    def test_batch_posts_preferred_then_switches_project_at_the_cap(self):
        state = self.state()
        state = self.S.batch_tick(state)
        self.assertEqual(state["posted"], 1)
        self.assertEqual(state["cursor"], 1)
        state = self.S.batch_tick(state)
        self.assertEqual(state["posted"], 2)
        self.assertEqual(state["cursor"], 2)
        rows = [dict(r) for r in self.store.recent(5) if r["status"] == "ok"]
        self.assertEqual(sorted(r["account"] for r in rows), ["a1", "b1"],
                         "p1 capped at 1, the second lead goes out on the other project")
        # leads stay in the file when they post; only failures get removed
        self.assertEqual(len(self.S.parse_leads(self.tmp / "leads.txt")), 3)

    def test_batch_skips_lead_already_in_the_ledger(self):
        state = self.state()
        state = self.S.batch_tick(state)
        self.assertEqual(state["posted"], 1)
        before = len(self.yt.uploads)
        again = self.state()
        again = self.S.batch_tick(again)
        self.assertEqual(len(self.yt.uploads), before, "no second upload for the same lead")
        self.assertEqual(again["results"][-1]["detail"], "already posted")

    def test_start_batch_refuses_when_every_lead_is_already_posted(self):
        S = self.S
        (self.tmp / "leads.txt").write_text(
            f"alice,Alice Daily,{self.uc('a')}\nbob,Bob Clips,{self.uc('b')}\n", encoding="utf-8"
        )
        state = S.batch_tick(self.state())
        state = S.batch_tick(state)
        self.assertEqual(state["posted"], 2)
        with self.assertRaises(S.ApiBadRequest) as ctx:
            S.start_batch({
                "clip": "clip.mp4", "lead_file": "leads.txt", "account": "a1", "telegram_username": "handle",
            })
        self.assertIn("already posted", str(ctx.exception))
        self.assertFalse(S.read_batch().get("running"))

    def test_batch_moves_lead_errors_to_issues_and_skipped_report(self):
        self.set_daily(100)
        state = self.state()
        state["queue"] = [e for e in state["queue"] if e["username"] != "alice"]
        self.yt.drop_mentions = -1
        self.bot.sleep = lambda _s: None
        # bob: uploads, mention never sticks -> error posting -> out of the list
        state = self.S.batch_tick(state)
        self.assertEqual(state["skipped"], 1)
        self.assertEqual(state["results"][-1]["status"], "skipped")
        self.assertIn("mention not applied", state["results"][-1]["detail"])
        remaining = [e["username"] for e in self.S.parse_leads(self.tmp / "leads.txt")]
        self.assertNotIn("bob", remaining)
        self.assertTrue((self.tmp / "issues-leads.txt").exists())
        self.assertIn("bob,Bob Clips", (self.tmp / "issues-leads.txt").read_text(encoding="utf-8"))
        report = (self.tmp / "skipped-clip.txt").read_text(encoding="utf-8")
        self.assertIn("bob,Bob Clips", report)
        self.assertIn("mention not applied", report)
        row = [dict(r) for r in self.store.recent(5)][0]
        self.assertEqual(row["status"], "error")
        self.assertEqual(row["video_id"], "FAKEVIDEO123")
        # carol has no channel id -> never uploaded, straight to issues
        state = self.S.batch_tick(state)
        self.assertEqual(state["skipped"], 2)
        self.assertEqual(len(self.yt.uploads), 1)
        remaining = [e["username"] for e in self.S.parse_leads(self.tmp / "leads.txt")]
        self.assertNotIn("carol", remaining)
        self.assertIn("carol", (self.tmp / "issues-leads.txt").read_text(encoding="utf-8"))
        # queue is finished
        state = self.S.batch_tick(state)
        self.assertFalse(state["running"])
        self.assertEqual(state["stop_reason"], "all leads exhausted")

    def test_issues_and_skipped_files_are_not_selectable_lead_files(self):
        (self.tmp / "issues-leads.txt").write_text(f"bob,Bob Clips,{self.uc('b')}\n", encoding="utf-8")
        (self.tmp / "skipped-clip.txt").write_text("bob,Bob Clips,reason\n", encoding="utf-8")
        self.assertEqual(self.S.lead_files(), ["leads.txt"])

    def test_worker_write_does_not_clear_stop_flag(self):
        S = self.S
        S.write_batch(self.state())
        S.stop_batch()
        stale = self.state()  # snapshot read before the Stop click landed
        stale["cursor"] = 2
        S.write_batch(stale, keep_stop=True)
        disk = S.read_batch()
        self.assertTrue(disk["stop_requested"], "progress write keeps the stop request")
        self.assertEqual(disk["cursor"], 2)

    def test_stop_requested_mid_tick_is_honoured(self):
        S = self.S
        S.write_batch(self.state())
        calls = []

        def tick(st):
            calls.append(st["cursor"])
            self.assertTrue(S.stop_batch()["stop_requested"], "Stop click lands mid-tick")
            st["cursor"] = int(st["cursor"]) + 1
            return st

        real_tick = S.batch_tick
        S.batch_tick = tick
        try:
            S._batch_worker()
        finally:
            S.batch_tick = real_tick
        final = S.read_batch()
        self.assertEqual(calls, [0], "no second lead after the stop request")
        self.assertFalse(final["running"])
        self.assertEqual(final["stop_reason"], "stopped")
        self.assertEqual(final["cursor"], 1)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestConsoleJson(unittest.TestCase):
    """Browser upload of the Google console client JSON + the add-channel page."""

    INSTALLED = {
        "installed": {
            "client_id": "cid-test.apps.googleusercontent.com",
            "client_secret": "sec-test",
            "project_id": "proj-test",
            "redirect_uris": ["http://localhost"],
        }
    }

    def setUp(self):
        import server as S
        self.S = S
        self.tmp = Path(tempfile.mkdtemp(prefix="shortsbot-console-"))
        self.saved = {k: getattr(S, k) for k in
                      ("CONSOLE_JSON_DIR", "PROJECT_ROSTER", "ACCOUNTS")}
        self.saved_status = dict(S.ADD_STATUS)
        S.CONSOLE_JSON_DIR = self.tmp / "cloud-console-json"
        S.CONSOLE_JSON_DIR.mkdir()
        S.PROJECT_ROSTER = self.tmp / "state" / "projects.json"
        (self.tmp / "state").mkdir()
        S.ACCOUNTS = self.tmp / "accounts.json"
        S.ACCOUNTS.write_text(json.dumps([
            {"label": "chan1", "project": "proj-one"},
            {"label": "chan2", "project": "proj-two"},
            {"label": "chan3", "project": "proj-old", "google_account": "old@example.com",
             "client_id": "cid-old", "client_secret": "sec-old", "refresh_token": "tok-old",
             "channel_title": "Old Title", "channel_id": "UC" + "o" * 22, "channel_handle": "@old"},
            {"label": "chan4", "project": "proj-four"},
            {"label": "chan5", "project": "proj-five"},
            {"label": "chan6", "project": "proj-six"},
        ]), encoding="utf-8")
        S.ADD_STATUS.update({"state": "idle", "label": "", "channel_title": "", "error": "", "warning": ""})
        self.srv = S.ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        for k, v in self.saved.items():
            setattr(self.S, k, v)
        self.S.ADD_STATUS.clear()
        self.S.ADD_STATUS.update(self.saved_status)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers

    def upload(self, payload, name="G Profile.json"):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return requests.post(f"{self.base}/api/console-json", params={"name": name},
                             data=body, headers={"Content-Type": "application/json"}, timeout=10)

    def wait_status(self, timeout=10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = self.S.add_channel_status()
            if st["state"] in ("done", "error"):
                return st
            time.sleep(0.03)
        self.fail(f"add-channel status never settled: {self.S.add_channel_status()}")

    def token_stub(self):
        class _H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                body = json.dumps({"access_token": "tok-access-test", "refresh_token": "tok-refresh-test",
                                   "expires_in": 3600}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        return f"http://127.0.0.1:{srv.server_address[1]}/token"

    def finish_consent(self, result):
        q = dict(parse_qsl(urlparse(result["url"]).query))
        resp = requests.get(q["redirect_uri"], params={"code": "fake-code", "state": q["state"]}, timeout=5)
        self.assertIn("Done. You can close this tab.", resp.text)

    # -- pure validation

    def test_parse_console_json_accepts_installed_web_and_bare_shapes(self):
        S = self.S
        self.assertEqual(S.parse_console_json(self.INSTALLED), ("cid-test.apps.googleusercontent.com", "sec-test", "proj-test"))
        self.assertEqual(S.parse_console_json({"web": {"client_id": "w", "client_secret": "s"}}), ("w", "s", ""))
        self.assertEqual(S.parse_console_json({"client_id": "b", "client_secret": "c", "project_id": "p"}), ("b", "c", "p"))
        for bad in ({}, {"installed": {"client_id": "only"}}, {"installed": {"client_secret": "only"}}, [], "x", None):
            with self.assertRaises(S.ApiBadRequest):
                S.parse_console_json(bad)

    def test_safe_console_json_name_sanitises_and_forces_json(self):
        S = self.S
        self.assertEqual(S.safe_console_json_name("G Profile 1.json"), "G_Profile_1.json")
        self.assertEqual(S.safe_console_json_name("C:\\Users\\me\\Downloads\\My Client (1).json"), "My_Client_1.json")
        self.assertEqual(S.safe_console_json_name("client_secret_123.apps.googleusercontent.com.json"),
                         "client_secret_123.apps.googleusercontent.com.json")
        self.assertEqual(S.safe_console_json_name("notes.txt"), "notes.json")
        self.assertEqual(S.safe_console_json_name(""), S.safe_console_json_name("."))
        self.assertTrue(S.safe_console_json_name("").startswith("console-"))
        self.assertTrue(S.safe_console_json_name("").endswith(".json"))

    # -- POST /api/console-json

    def test_upload_saves_sanitised_file_chmod_600_and_remembers_project(self):
        r = self.upload(self.INSTALLED, name="C:\\Downloads\\My Client (1).json")
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual(data, {"ok": True, "file": "My_Client_1.json", "project_id": "proj-test"})
        self.assertNotIn("sec-test", r.text, "client_secret must never be echoed back")
        saved = self.S.CONSOLE_JSON_DIR / "My_Client_1.json"
        self.assertTrue(saved.exists())
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8"))["installed"]["client_id"],
                         "cid-test.apps.googleusercontent.com")
        self.assertIn("proj-test", self.S.load_project_roster())

    def test_upload_dedupes_collisions(self):
        names = [self.upload(self.INSTALLED, name="G Profile.json").json()["file"] for _ in range(3)]
        self.assertEqual(names, ["G_Profile.json", "G_Profile-2.json", "G_Profile-3.json"])
        self.assertEqual(sorted(p.name for p in self.S.CONSOLE_JSON_DIR.glob("*.json")), sorted(names))

    def test_upload_rejects_bad_json_missing_secret_and_oversize(self):
        bad = self.upload(b"{not json")
        self.assertEqual(bad.status_code, 400)
        self.assertIn("not valid JSON", bad.json()["error"])

        missing = self.upload({"installed": {"client_id": "only"}})
        self.assertEqual(missing.status_code, 400)
        self.assertIn("client_secret", missing.json()["error"])

        oversize = self.upload(b"x" * (64 * 1024 + 10))
        self.assertEqual(oversize.status_code, 400)
        self.assertIn("64 KB", oversize.json()["error"])

        self.assertEqual(list(self.S.CONSOLE_JSON_DIR.glob("*.json")), [])
        self.assertEqual(self.S.load_project_roster(), [])

    # -- GET /add-channel

    def test_add_channel_page_lists_secrets_next_label_and_project(self):
        self.upload(self.INSTALLED, name="G Profile.json")
        r = requests.get(f"{self.base}/add-channel", timeout=10)
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/html", r.headers.get("Content-Type", ""))
        page = r.text
        self.assertIn('<option value="G_Profile.json" data-project="proj-test">', page)
        self.assertIn('value="chan7"', page)
        self.assertIn('value="proj-test"', page)
        self.assertIn("Continue with Google", page)
        self.assertIn('data-has-secrets="1"', page)
        self.assertNotIn("__BTN_DISABLED__", page)
        self.assertNotIn("<!--SECRETS_OPTIONS-->", page)
        self.assertNotIn("sec-test", page, "client_secret must never reach the page")

    def test_add_channel_page_without_secrets_hints_and_disables(self):
        r = requests.get(f"{self.base}/add-channel", timeout=10)
        self.assertEqual(r.status_code, 200)
        self.assertIn('data-has-secrets="0"', r.text)
        self.assertIn('<option value="">No console JSON uploaded yet</option>', r.text)
        self.assertIn("disabled>Continue with Google", r.text)
        self.assertIn("Upload your Google console client JSON", r.text)

    # -- POST /api/add-channel validation

    def test_add_channel_rejects_bad_input(self):
        S = self.S
        self.upload(self.INSTALLED, name="G Profile.json")
        good = {"secrets": "G_Profile.json", "label": "chan7", "project": "proj-test"}
        cases = [
            ({**good, "secrets": ""}, "JSON"),
            ({**good, "secrets": "nope.json"}, "unknown console JSON"),
            ({**good, "secrets": "../accounts.json"}, "JSON"),
            ({**good, "secrets": "sub/G_Profile.json"}, "JSON"),
            ({**good, "secrets": "../cloud-console-json/G_Profile.json"}, "JSON"),
            ({**good, "label": ""}, "label"),
            ({**good, "label": "-bad"}, "label"),
            ({**good, "label": "a" * 33}, "label"),
            ({**good, "label": "has space"}, "label"),
            ({**good, "project": ""}, "project"),
            ({**good, "project": "bad id!"}, "project"),
            ({**good, "project": "x"}, "project"),
        ]
        for body, needle in cases:
            r = requests.post(f"{self.base}/api/add-channel", json=body, timeout=10)
            self.assertEqual(r.status_code, 400, f"{body} -> {r.status_code} {r.text}")
            self.assertIn(needle, r.json()["error"])
        self.assertEqual(S.add_channel_status()["state"], "idle", "rejected input must not arm a run")

    def test_add_channel_refuses_busy_port(self):
        S = self.S
        self.upload(self.INSTALLED, name="G Profile.json")
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen(1)
            port = busy.getsockname()[1]
            with self.assertRaises(S.ApiBadRequest) as ctx:
                S.add_channel_start({"secrets": "G_Profile.json", "label": "chan7", "project": "proj-test"},
                                    port=port, timeout=5)
        self.assertIn(f"port {port} is already in use", str(ctx.exception))
        self.assertEqual(S.add_channel_status()["state"], "error")

    def test_add_channel_rejects_duplicate_run(self):
        S = self.S
        self.upload(self.INSTALLED, name="G Profile.json")
        with mock.patch.object(self.S.auth, "TOKEN_URL", self.token_stub()), \
                mock.patch.object(self.S.auth, "channel_identity", return_value=("Dup Channel", "UC" + "d" * 22, "@dup", "")):
            result = S.add_channel_start({"secrets": "G_Profile.json", "label": "chan7", "project": "proj-test"},
                                         port=_free_port(), timeout=10)
            self.assertEqual(S.add_channel_status()["state"], "waiting")
            with self.assertRaises(S.ApiBadRequest) as ctx:
                S.add_channel_start({"secrets": "G_Profile.json", "label": "chan8", "project": "proj-test"},
                                    port=_free_port(), timeout=10)
            self.assertIn("already running", str(ctx.exception))
            self.assertEqual(S.add_channel_status()["label"], "chan7")
            self.finish_consent(result)
            st = self.wait_status()
        self.assertEqual(st["state"], "done")
        self.assertEqual(st["label"], "chan7")

    # -- scripted consent

    def test_scripted_consent_stores_channel_and_marks_done(self):
        S = self.S
        self.upload(self.INSTALLED, name="G Profile.json")
        with mock.patch.object(S.auth, "TOKEN_URL", self.token_stub()), \
                mock.patch.object(S.auth, "channel_identity", return_value=("Test Channel", "UC" + "t" * 22, "@testchan", "")):
            result = S.add_channel_start({
                "secrets": "G_Profile.json", "label": "chan7", "project": "proj-test",
                "google_account": "  new@example.com  ",
            }, port=_free_port(), timeout=10)
            self.assertEqual(result["ok"], True)
            q = dict(parse_qsl(urlparse(result["url"]).query))
            self.assertTrue(result["url"].startswith(S.auth.AUTH_URL))
            self.assertEqual(q["client_id"], "cid-test.apps.googleusercontent.com")
            self.assertEqual(q["code_challenge_method"], "S256")
            self.assertEqual(S.add_channel_status()["state"], "waiting")
            self.finish_consent(result)
            st = self.wait_status()
        self.assertEqual(st["state"], "done")
        self.assertEqual(st["label"], "chan7")
        self.assertEqual(st["channel_title"], "Test Channel")
        self.assertEqual(st["error"], "")
        self.assertNotIn("warning", st)
        entry = next(a for a in json.loads(S.ACCOUNTS.read_text(encoding="utf-8")) if a["label"] == "chan7")
        self.assertEqual(entry, {
            "label": "chan7", "project": "proj-test", "google_account": "new@example.com",
            "client_id": "cid-test.apps.googleusercontent.com", "client_secret": "sec-test",
            "refresh_token": "tok-refresh-test", "channel_title": "Test Channel",
            "channel_id": "UC" + "t" * 22, "channel_handle": "@testchan",
        })
        self.assertEqual(S.ACCOUNTS.stat().st_mode & 0o777, 0o600)
        self.assertIn("proj-test", S.load_project_roster())
        self.assertEqual(len(json.loads(S.ACCOUNTS.read_text(encoding="utf-8"))), 7)

    def test_scripted_consent_keeps_metadata_when_identity_fails(self):
        S = self.S
        self.upload(self.INSTALLED, name="G Profile.json")
        with mock.patch.object(S.auth, "TOKEN_URL", self.token_stub()), \
                mock.patch.object(S.auth, "channel_identity",
                                  return_value=(None, None, None, "HTTP 403: accessNotConfigured")):
            result = S.add_channel_start(
                {"secrets": "G_Profile.json", "label": "chan3", "project": "proj-test"},
                port=_free_port(), timeout=10)
            self.finish_consent(result)
            st = self.wait_status()
        self.assertEqual(st["state"], "done")
        self.assertEqual(st["channel_title"], "Old Title")
        self.assertIn("channel identity lookup failed", st["warning"])
        entry = next(a for a in json.loads(S.ACCOUNTS.read_text(encoding="utf-8")) if a["label"] == "chan3")
        self.assertEqual(entry["channel_title"], "Old Title")
        self.assertEqual(entry["channel_id"], "UC" + "o" * 22)
        self.assertEqual(entry["channel_handle"], "@old")
        self.assertEqual(entry["google_account"], "old@example.com")
        self.assertEqual(entry["project"], "proj-test")
        self.assertEqual(entry["refresh_token"], "tok-refresh-test")

    def test_consent_timeout_marks_error(self):
        S = self.S
        self.upload(self.INSTALLED, name="G Profile.json")
        with mock.patch.object(S.auth, "TOKEN_URL", self.token_stub()):
            S.add_channel_start({"secrets": "G_Profile.json", "label": "chan7", "project": "proj-test"},
                                port=_free_port(), timeout=0.2)
            st = self.wait_status(timeout=10)
        self.assertEqual(st["state"], "error")
        self.assertEqual(st["error"], "timed out waiting for the OAuth redirect")
        labels = [a["label"] for a in json.loads(S.ACCOUNTS.read_text(encoding="utf-8"))]
        self.assertNotIn("chan7", labels)


if __name__ == "__main__":
    unittest.main(verbosity=2)
