# shorts-bot

Posts YouTube Shorts from one folder of videos and one list of captions, across N
accounts, with per-project quota tracking and automatic account cooldowns.

One process. Python 3.10+ and `requests` only. State lives in SQLite so restarts
keep quota counts and cooldowns.

## Files

    bot.py                  scheduler, uploader, CLI
    auth.py                 OAuth helper, adds a channel to accounts.json
    config.json             pacing, privacy, limits
    accounts.json           your accounts (create with auth.py, never commit)
    captions.jsonl          one JSON object per line: {"text": "...", "tags": ["@handle"]}
    captions.txt            fallback: one caption per line, no tags
    videos/                 your Shorts (.mp4 .mov .webm .mkv .m4v)
    state/posts.db          SQLite ledger created on first run
    state/bot.log           log
    tests/                  offline tests, fake YouTube server, no credentials needed

## Setup

1. Google Cloud: create a project, enable **YouTube Data API v3**, then
   Credentials > Create credentials > OAuth client ID > **Desktop app**, and
   download the JSON.

2. Authorise each channel. One command per account:

       python3 auth.py add --label work1 --project proj-a --client-secrets ~/client_secret_xxx.json --google-account you@gmail.com

   A browser opens. Pick that channel's Google account, accept. The refresh
   token, channel name and channel id go into `accounts.json`. The optional
   `--google-account` email is what groups channels under one Google account in
   the control centre's switcher; without it the channel lands in "Unassigned".

   If the OAuth consent screen is in **Testing** status, Google kills refresh
   tokens after 7 days. Re-run the same command with the same `--label` to
   refresh it. Publishing the app (verification) removes that, and is required
   anyway past 100 accounts.

3. Put videos in `videos/` and captions in `captions.jsonl`.

4. Check, then post:

       python3 bot.py dry-run     # assets, eligibility, effective posts/day
       python3 bot.py once        # one real upload, then exit
       python3 bot.py status      # accounts, cooldowns, quota used today
       python3 bot.py run         # loop forever

## Control centre

    python3 server.py            # http://127.0.0.1:8787

One page over the bot's own files: channel switcher grouped by Google account,
project ID assignment, live quota meter, and the "New post" composer: pick a
clip or upload one, choose a username from a leads file, enter the Telegram
username, then Post. Binds to 127.0.0.1 only; it is a local console, not a
public dashboard.

Manual posts use a fixed copy built from the lead and the Telegram username:

    Title    CHANNEL_NAME want to reach me directly?
    Caption  @USERNAME Message me directly on Telegram through the link in my bio. ... I'll reply as soon as I see it.
    Onscreen CHANNEL_NAME want to reach me directly?
             Telegram link is in my bio, message me and I'll reply as soon as I see it.

The Telegram username is stored as `telegram_username` in config.json (a leading
`@` or a full t.me link is accepted and stripped).

## Leads

    leads.txt               one lead per line: USERNAME,CHANNEL_NAME
    leads.example.txt       the same format, with placeholder rows

Every `*.txt` in the root with at least one `USERNAME,CHANNEL_NAME` line is
offered in the composer's username file selector (requirements.txt,
captions.txt and *.example.txt are ignored). Choosing a username tags
`@USERNAME` in the description and pulls CHANNEL_NAME into the title and
onscreen text.

The Leads scraper card (right of Project ID) turns a YouTube video's commenters
into a leads file: paste a link, press Scrape. Comments are read with yt-dlp
(`leads_scraper.py --write-comments`, top comments first, uploader excluded,
up to 500 comments), one lead per unique commenter. The file is named after the
video id, so `https://www.youtube.com/watch?v=kaBHWdPfw40` becomes
`kaBHWdPfw40.txt`, and it is auto-selected in the composer. Comment authors are
handles, so USERNAME and CHANNEL_NAME are both the handle without `@`.

The UI is `ui/index.html`, a single file with no build step, styled with the
DWSIGN console tokens from `DESIGN-dashboard.md` §11 (dark default, light
toggle, one lime accent on the live action and current state).

Empty until you run `auth.py add`: the page reads `accounts.json`, `config.json`,
`captions.jsonl`, `videos/` and `state/posts.db` directly.

## Onscreen text

On manual posts, the built onscreen text is written to `videos/<stem>.json` as
`{"onscreen_text": "..."}` before upload; the loop reads the same sidecar on
later posts. The bot burns it in at post time with ffmpeg (white, black outline,
centred in the top box of the clip (from 5.5% height, lines at most 70% of the
width; long copy shrinks the font down to 4.5% of the width to fit five lines
inside the box, past that the last line gets an ellipsis) and caches the
rendered copy in `state/render/` keyed by clip size and text. One `drawtext`
filter per line: a single drawtext over a multi-line textfile draws the newline
as a tofu glyph in ffmpeg 8.

Needs `ffmpeg` on PATH. Without it the text is ignored and the console shows the
preview as the plain frame.

## How the limits work

Quota belongs to the Cloud project, not the channel: 100 uploads/day and
100/minute per project, resetting at 00:00 Pacific. The `project` field in
`accounts.json` is what the bot counts against. Two accounts sharing a project
share the 100. Give each account its own project for 100 each.

On a quota error (403 `quotaExceeded`, 400 `uploadLimitExceeded`, 429) the bot:

- parks that account for `rate_limit_cooldown_hours` (default 30),
- pauses the whole loop for `rate_limit_pause_minutes` (default 60),
- and the next post after the pause uses a different account.

A rejected refresh token (`invalid_grant`) disables that account until you
re-run `auth.py add`, and does not pause the others.

Device post throttle: once the device has made `device_post_limit` (default
500) uploads in total, each channel gets a random allowance of
`channel_throttle_min_posts`..`channel_throttle_max_posts` (default 10-15)
posts per cycle. When a channel spends its allowance it is parked for the same
`rate_limit_cooldown_hours` park as a quota error, and the next cycle starts at
that park expiry with a fresh draw. An empty `GULDER.txt` in `videos/` suspends
the throttle entirely: channels post as usual, and per-channel cycles are
dropped so removing the file starts everyone on a fresh allowance.

Daily counters are read from the ledger, so a restart cannot double-spend the
day's quota. The per-minute cap is checked against the last 60 seconds of
successful posts per project.

## Pacing

`min_gap_minutes` / `max_gap_minutes` is the real day-rate limiter. The default
45-180 gives roughly 12 posts/day no matter how many accounts you have. Lower it
to raise volume; `dry-run` prints the resulting figure. Quota is the ceiling,
not the target: a fresh channel fed 100 uploads/day of reposted clips is the
thing that gets terminated, not the one that gets rate limited.

## Config

    privacy                      public | unlisted | private
    made_for_kids                bool, sent as status.selfDeclaredMadeForKids
    category_id                  24 Entertainment
    daily_limit_per_project      100 (Google's default bucket)
    per_minute_limit             95
    rate_limit_pause_minutes     60
    rate_limit_cooldown_hours    30
    min_gap_minutes              45
    max_gap_minutes              180
    chunk_size_mb                8
    telegram_username            Telegram handle used by the composer's caption link
    title_max_chars              100, YouTube's title limit
    device_post_limit            500 uploads on this device before the throttle arms
    channel_throttle_min_posts   10, per-channel allowance floor once throttled
    channel_throttle_max_posts   15, per-channel allowance ceiling once throttled

Title is the caption text collapsed to one line and cut to `title_max_chars`.
Description comes from `description_template`, with two tokens: `{text}` and
`{tags}` (the `@` handles). Default is `{text}\n\n{tags}`. A template line that
only holds a token which resolves to nothing is dropped, so an empty `{tags}`
leaves no blank gap.

## Captions

    {"text": "Nobody talks about this part of the deal.", "tags": ["@handle1", "@handle2"]}
    {"text": "Three things I wish I knew earlier.", "tags": []}

Captions are drawn from a shuffled deck: every caption is used once before any
repeats. The deck survives restarts.

## Running it in the background

systemd (WSL with systemd, or any Linux box):

    cp deploy/shorts-bot.service ~/.config/systemd/user/
    # edit WorkingDirectory / ExecStart to your path
    systemctl --user daemon-reload
    systemctl --user enable --now shorts-bot
    journalctl --user -u shorts-bot -f

Windows Task Scheduler: run `python.exe bot.py run` with "Start in" set to this
folder, trigger At startup, restart on failure.

## Tests

    python3 tests/test_bot.py

24 tests, all offline: chunked resumable upload against a fake server, 308
continuation, quota/429 parking and 30h expiry, switch-after-pause, invalid
grant disabling an account, per-project daily cap with a PT-midnight reset,
caption deck, description template tokens, onscreen text render and cache
(real ffmpeg on a 1s clip), OAuth loopback flow, CLI `once`.


python3 auth.py add --label chan1 --project yt-poster-1-517909 --client-secrets "cloud-console-json/G-PROFILE_1.json" --google-account gallahadbachenko@gmail.com
python3 auth.py add --label chan2 --project yt-poster-2-517910 --client-secrets "cloud-console-json G-PROFILE_2.json" --google-account gallahadbachenko@gmail.com
python3 auth.py add --label chan3 --project yt-poster-3-517910 --client-secrets "cloud-console-json/G-PROFILE_3.json" --google-account gallahadbachenko@gmail.com
python3 auth.py add --label chan4 --project yt-poster-4-517910 --client-secrets "cloud-console-json/YT Poster 4.json" --google-account gallahadbachenko@gmail.com
python3 auth.py add --label chan5 --project yt-poster-5 --client-secrets "cloud-console-json/YT Poster 5.json" --google-account gallahadbachenko@gmail.com
python3 auth.py add --label chan6 --project yt-poster-6 --client-secrets "cloud-console-json/YT Poster 6.json" --google-account gallahadbachenko@gmail.com