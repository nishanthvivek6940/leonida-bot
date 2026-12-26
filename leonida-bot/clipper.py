#!/usr/bin/env python3
"""
Clipnidia Stream Clipper Bot
Finds the funniest Twitch clips from your streamers (any game, or one game if set),
converts them to vertical YouTube Shorts, and uploads them.

Run once:      python3 clipper.py
Dry run:       python3 clipper.py --dry-run     (no upload, just builds shorts)
"""

import argparse
import json
import os
import random
import re
import subprocess
import time
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent
CONFIG_FILE = BASE / "config.json"
HISTORY_FILE = BASE / "posted.json"
DOWNLOADS = BASE / "downloads"
SHORTS = BASE / "shorts"
LOG_FILE = BASE / "clipper.log"
FONTS = BASE / "fonts"


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line)
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")


def load_config():
    if not CONFIG_FILE.exists():
        sys.exit("config.json missing — copy config.example.json to config.json and fill it in")
    with open(CONFIG_FILE) as f:
        cfg = json.load(f)
    # in the cloud, keys come from GitHub Secrets instead of config.json
    for key, env in (("twitch_client_id", "TWITCH_CLIENT_ID"), ("twitch_client_secret", "TWITCH_CLIENT_SECRET")):
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    return cfg


def load_history():
    if HISTORY_FILE.exists():
        with open(HISTORY_FILE) as f:
            return json.load(f)
    return {"posted_clip_ids": []}


def save_history(history):
    with open(HISTORY_FILE, "w") as f:
        json.dump(history, f, indent=2)


# ---------------- Twitch ----------------

def twitch_token(cfg):
    r = requests.post(
        "https://id.twitch.tv/oauth2/token",
        data={
            "client_id": cfg["twitch_client_id"],
            "client_secret": cfg["twitch_client_secret"],
            "grant_type": "client_credentials",
        },
        timeout=30,
    )
    r.raise_for_status()
    return r.json()["access_token"]


def twitch_get(cfg, token, endpoint, params):
    r = requests.get(
        f"https://api.twitch.tv/helix/{endpoint}",
        headers={"Client-ID": cfg["twitch_client_id"], "Authorization": f"Bearer {token}"},
        params=params,
        timeout=30,
    )
    r.raise_for_status()
    return r.json()["data"]


def get_game_id(cfg, token, name):
    data = twitch_get(cfg, token, "games", {"name": name})
    if not data:
        sys.exit(f"Game '{name}' not found on Twitch — check the exact category name")
    return data[0]["id"]


def fetch_clips(cfg, token):
    """Top clips from the lookback window, by game and/or specific broadcasters."""
    started_at = (
        datetime.now(timezone.utc) - timedelta(hours=cfg.get("lookback_hours", 6))
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    clips = []

    game_id = None
    if cfg.get("game_name"):
        game_id = get_game_id(cfg, token, cfg["game_name"])

    broadcasters = cfg.get("streamers", [])
    list_ids = set()
    rank = {}                                   # broadcaster_id -> position in your ranked list (0 = top)
    live_ids = set()                            # list streamers live in this game right now
    if broadcasters:
        users = twitch_get(cfg, token, "users", [("login", b.lower()) for b in broadcasters])
        list_ids = {u["id"] for u in users}
        order = {b.lower(): i for i, b in enumerate(broadcasters)}
        rank = {u["id"]: order.get(u["login"].lower(), 999) for u in users}
        if users:
            live = twitch_get(cfg, token, "streams", [("user_id", u["id"]) for u in users])
            live_ids = {st["user_id"] for st in live if not game_id or st.get("game_id") == game_id}
            if live_ids:
                on = sorted((rank[i], st["user_name"]) for st in live for i in [st["user_id"]] if i in live_ids)
                log("ranked streamers live now: " + ", ".join(f"#{r + 1} {n}" for r, n in on))
        for u in users:
            clips += twitch_get(
                cfg, token, "clips",
                {"broadcaster_id": u["id"], "started_at": started_at, "first": 20},
            )
    if game_id:
        # whoever is BIG right now: top live English streams in this game with lots of viewers
        min_viewers = cfg.get("big_streamer_min_viewers", 5000)
        live = twitch_get(cfg, token, "streams",
                          {"game_id": game_id, "language": cfg.get("language", "en"), "first": 100})
        live_big = [st for st in live if st.get("viewer_count", 0) >= min_viewers]
        live_big.sort(key=lambda st: st["viewer_count"], reverse=True)
        live_big = live_big[: cfg.get("max_live_streamers", 15)]
        new_ids = [st["user_id"] for st in live_big if st["user_id"] not in list_ids]
        for uid in new_ids:
            clips += twitch_get(cfg, token, "clips",
                                {"broadcaster_id": uid, "started_at": started_at, "first": 20})
        if cfg.get("trust_big_live", False):           # off: someone not on your list needs a clip that's blowing up
            list_ids |= {st["user_id"] for st in live_big}
        if live_big:
            names = ", ".join(f"{st['user_name']} ({st['viewer_count']:,})" for st in live_big[:8])
            log(f"big live streamers right now: {names}")

        clips += twitch_get(
            cfg, token, "clips",
            {"game_id": game_id, "started_at": started_at, "first": 50},
        )
        # keep only clips of this game, even from the streamer list
        clips = [c for c in clips if c.get("game_id") == game_id]

    # remember which game each clip is from (for hashtags / titles)
    gids = sorted({c.get("game_id") for c in clips if c.get("game_id")})
    names = {}
    for i in range(0, len(gids), 100):
        try:
            for g in twitch_get(cfg, token, "games", [("id", x) for x in gids[i:i + 100]]):
                names[g["id"]] = g["name"]
        except Exception:
            pass
    for c in clips:
        c["_game"] = names.get(c.get("game_id"), "")
    skip_games = {g.lower() for g in cfg.get("skip_games", [])}
    if skip_games:
        clips = [c for c in clips if c["_game"].lower() not in skip_games]

    # dedupe by id, filter by views, sort best first
    seen, unique = set(), []
    for c in clips:
        if c["id"] not in seen:
            seen.add(c["id"])
            unique.append(c)
    log(f"clips from Twitch ({cfg.get('game_name') or 'your streamers, any game'}, last {cfg.get('lookback_hours', 6)}h): {len(unique)}")
    # judge by SPEED, not total: a 20-minute-old clip can't have 1000 views yet.
    # need = min_views scaled by age (full amount once the clip is `ramp_hours` old), never below the floor
    now = datetime.now(timezone.utc)
    ramp = cfg.get("ramp_hours", 3)
    floor = cfg.get("min_fresh_views", 150)
    for c in unique:
        try:
            made = datetime.strptime(c["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            age_h = max(0.1, (now - made).total_seconds() / 3600)
        except Exception:
            age_h = ramp
        c["_age_h"] = age_h
        c["_vph"] = c["view_count"] / age_h                    # views per hour = how hot it is
        c["_need"] = max(floor, cfg.get("min_views", 1000) * min(1.0, age_h / ramp))
    unique = [c for c in unique if c["view_count"] >= c["_need"]]
    log(f"  after min views (scaled by age, {floor}+ when fresh): {len(unique)}")
    # big names first: streamers on your list always count, anyone else only if the clip is blowing up
    viral = cfg.get("category_min_views", 20000)
    unique = [c for c in unique if c.get("broadcaster_id") in list_ids or c["view_count"] >= viral
              or c["_vph"] >= viral / ramp]
    log(f"  after big-streamer filter (your list, or {viral}+ views): {len(unique)}")
    max_len = cfg.get("max_clip_seconds", 30)
    unique = [c for c in unique if 5 <= c.get("duration", 0) <= max_len]
    log(f"  after length (5-{max_len}s): {len(unique)}")
    lang = cfg.get("language", "en")
    if lang:
        unique = [c for c in unique if c.get("language", "").startswith(lang)]
        log(f"  after language ({lang}): {len(unique)}")
    # hierarchy: ranked + live first (in rank order), then ranked but offline, then everyone else
    def priority(c):
        bid = c.get("broadcaster_id")
        if bid in rank and bid in live_ids:
            tier = 0
        elif bid in rank:
            tier = 1
        else:
            tier = 2
        c["_tier"], c["_rank"] = tier, rank.get(bid, 999)
        return (tier, rank.get(bid, 999), -c.get("_vph", c["view_count"]))
    unique.sort(key=priority)
    return unique


# ---------------- Download + convert ----------------

_FFMPEG = None

def ffmpeg_path():
    """Use system ffmpeg if present, else the pip-installed static build."""
    global _FFMPEG
    if _FFMPEG:
        return _FFMPEG
    import shutil
    p = shutil.which("ffmpeg")
    if not p:
        from static_ffmpeg import run
        p, _ = run.get_or_fetch_platform_executables_else_raise()
    _FFMPEG = p
    return p


def vod_piece(video_id, a, b, out, timeout=90):
    """Download just seconds a..b of a Twitch stream recording: find the few small video pieces
    that cover that time and fetch only those (fast, even for a 12-hour stream)."""
    import time
    t0 = time.time()
    r = subprocess.run([sys.executable, "-m", "yt_dlp", "-q", "--no-warnings", "-g",
                        "-f", "best[height<=1080]/best", f"https://www.twitch.tv/videos/{video_id}"],
                       capture_output=True, text=True, timeout=60)
    url = (r.stdout.strip().splitlines() or [""])[0]
    if r.returncode != 0 or ".m3u8" not in url:
        raise RuntimeError("no stream recording link")
    pl = requests.get(url, timeout=30).text
    base = url.rsplit("/", 1)[0] + "/"
    t, dur, picks, first_start = 0.0, None, [], None
    for line in pl.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            dur = float(line[8:].split(",")[0])
        elif line and not line.startswith("#") and dur is not None:
            if t + dur > a and t < b:
                if first_start is None:
                    first_start = t
                picks.append(line if line.startswith("http") else base + line)
            t += dur
            dur = None
            if t >= b:
                break
    if not picks:
        raise RuntimeError("clip time not in the recording yet")
    joined = out.with_suffix(".ts")
    with open(joined, "wb") as f:
        for u in picks:
            if time.time() - t0 > timeout:
                raise RuntimeError("recording download too slow")
            seg = requests.get(u, timeout=30)
            seg.raise_for_status()
            f.write(seg.content)
    subprocess.run([ffmpeg_path(), "-y", "-loglevel", "error", "-ss", f"{a - first_start:.2f}", "-i", str(joined),
                    "-t", f"{b - a:.2f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                    "-c:a", "aac", "-b:a", "192k", str(out)], check=True, timeout=180)
    joined.unlink(missing_ok=True)


def download_clip(clip, cfg=None):
    """Download the clip. If the stream recording (VOD) exists, grab the clip PLUS extra seconds
    after it, so a reaction that kept going past where the clipper stopped isn't lost."""
    cfg = cfg or {}
    out = DOWNLOADS / f"{clip['id']}.mp4"
    if out.exists():
        return out
    extra, before = cfg.get("extend_after_seconds", 20), cfg.get("extend_before_seconds", 2)
    off, vid = clip.get("vod_offset"), clip.get("video_id")
    if extra and vid and off is not None:
        a = max(0, int(off) - before)
        b = int(off) + int(round(clip.get("duration", 30))) + extra
        try:
            vod_piece(vid, a, b, out, cfg.get("vod_timeout", 90))
            if out.exists() and out.stat().st_size > 200_000:
                start = off - a                                   # where the original clip starts in our file
                clip["_window"] = (start, start + clip.get("duration", 30))
                log(f"  got clip + {extra}s after it from the stream recording")
                return out
        except Exception as e:
            log(f"  (couldn't use the stream recording: {str(e)[:100]}; using the plain clip)")
        out.unlink(missing_ok=True)
        out.with_suffix(".ts").unlink(missing_ok=True)
    cmd = [sys.executable, "-m", "yt_dlp", "-q", "--no-warnings", "-o", str(out), clip["url"]]
    subprocess.run(cmd, check=True, timeout=300)
    clip.pop("_window", None)
    return out


def find_font():
    for p in [
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Supplemental/Impact.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ]:
        if Path(p).exists():
            return p
    return None


def clip_loudness(src):
    """Mean volume in dB — louder clip = more chaotic moment."""
    try:
        r = subprocess.run(
            [ffmpeg_path(), "-i", str(src), "-af", "volumedetect", "-f", "null", "-"],
            capture_output=True, text=True, timeout=120,
        )
        for line in r.stderr.splitlines():
            if "mean_volume" in line:
                return float(line.split("mean_volume:")[1].split("dB")[0])
    except Exception:
        pass
    return None


def track_duration(path):
    """Length of an audio file in seconds, or None if unreadable."""
    try:
        r = subprocess.run([ffmpeg_path(), "-i", str(path)], capture_output=True, text=True, timeout=30)
        for line in r.stderr.splitlines():
            if "Duration:" in line:
                h, m, sec = line.split("Duration:")[1].split(",")[0].strip().split(":")
                return int(h) * 3600 + int(m) * 60 + float(sec)
    except Exception:
        pass
    return None


def pick_music(src=None):
    """Random track, but matched to clip energy: loud clip -> hype_ track, quiet -> chill_."""
    music_dir = BASE / "music"
    if not music_dir.exists():
        return None
    tracks = [
        f for f in music_dir.iterdir()
        if f.suffix.lower() in (".mp3", ".m4a", ".wav", ".aac")
        and f.stat().st_size > 100_000          # skip broken/empty downloads
        and track_duration(f) is not None       # skip files ffmpeg can't read
    ]
    if not tracks:
        return None
    hype = [t for t in tracks if t.name.lower().startswith("hype_")]
    chill = [t for t in tracks if t.name.lower().startswith("chill_")]
    if src is not None and hype and chill:
        vol = clip_loudness(src)
        if vol is not None:
            pool = hype if vol > -20 else chill
            return random.choice(pool)
    return random.choice(tracks)


# ---------------- Captions ----------------

_TRANSCRIBE_SCRIPT = r"""
import json, subprocess, sys
import numpy as np
from faster_whisper import WhisperModel
src, ffmpeg = sys.argv[1], sys.argv[2]
# decode audio with ffmpeg ourselves (16 kHz mono) instead of faster-whisper's own decoder
raw = subprocess.run([ffmpeg, "-v", "error", "-i", src, "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
                     capture_output=True, check=True).stdout
audio = np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0
m = WhisperModel("base", device="cpu", compute_type="int8")
segs, _ = m.transcribe(audio, word_timestamps=True, language="en")
out = []
try:
    for seg in segs:
        for w in seg.words or []:
            t = w.word.strip()
            if t:
                out.append([t, w.start, w.end])
except Exception as e:
    # whisper sometimes trips on a weird bit of audio; keep the words we already got
    sys.stderr.write(f"partial transcript: {type(e).__name__}: {e}\n")
print(json.dumps(out))
"""


_WORDS_CACHE = {}


def transcribe_words(src, timeout=240):
    """Speech-to-text in a separate process with a time limit, so a hang can't stall the bot.
    Remembers the answer per file, so scoring, cutting and captions don't each redo it."""
    try:
        st = Path(src).stat()
        key = (str(src), st.st_mtime, st.st_size)
    except OSError:
        key = None
    if key and key in _WORDS_CACHE:
        return list(_WORDS_CACHE[key])
    words = _transcribe_words(src, timeout)
    if key:
        _WORDS_CACHE[key] = list(words)
    return words


def _transcribe_words(src, timeout=240):
    r = subprocess.run(
        [sys.executable, "-c", _TRANSCRIBE_SCRIPT, str(src), ffmpeg_path()],
        capture_output=True, text=True, timeout=timeout,
    )
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip().splitlines()[-1] if r.stderr.strip() else "transcribe failed")
    return [tuple(w) for w in json.loads(r.stdout.strip().splitlines()[-1])]


SWEARS = ["fuck", "shit", "bitch", "nigga", "nigger", "cunt", "pussy", "whore", "slut", "fag"]


def clean_word(w):
    """F***ING instead of the full swear (keeps reach up on YouTube/Instagram)."""
    def bleep(m):
        word = m.group(0)
        return word[0] + "*" * (len(word) - 1)
    pat = r"\b\w*(" + "|".join(SWEARS) + r")\w*"
    return re.sub(pat, bleep, w, flags=re.IGNORECASE)


def _ass_time(t):
    h = int(t // 3600); m = int(t % 3600 // 60); s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def build_ass(words, out_path, size=136, margin=480, outline=7, per_line=None):
    """Clipper-style captions: 1-2 words at a time, the word being said turns yellow and pops."""
    per_line = per_line or 2
    header = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, BackColour,"
        " Bold, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, BorderStyle\n"
        f"Style: Cap,Anton,{size},&H00FFFFFF,&H00000000,&H80000000,"
        f"-1,{outline},3,2,60,60,{margin},1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Text\n"
    )
    chunks, chunk = [], []
    for i, (w, s, e) in enumerate(words):
        chunk.append((w, s, e))
        gap_next = i + 1 < len(words) and words[i + 1][1] - e > 0.5
        if len(chunk) == per_line or gap_next or i == len(words) - 1:
            chunks.append(chunk)
            chunk = []
    lines = []
    for chunk in chunks:
        texts = [clean_word(cw).upper().replace("{", "").replace("}", "").strip() for cw, _, _ in chunk]
        for j, (_, ws, we) in enumerate(chunk):
            start = ws
            end = chunk[j + 1][1] if j + 1 < len(chunk) else max(we, ws + 0.3)
            if end - start < 0.12:
                continue
            parts = []
            for k, txt in enumerate(texts):
                if k == j:   # the word being said right now: yellow, a bit bigger, pops in
                    pop = r"\fscx85\fscy85\t(0,80,\fscx118\fscy118)\t(80,140,\fscx112\fscy112)" if k == 0 else ""
                    parts.append(r"{\c&H00E5FF&" + pop + r"}" + txt + r"{\c&HFFFFFF&\fscx100\fscy100}")
                else:
                    parts.append(txt)
            lines.append(f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Cap,{' '.join(parts)}")
    out_path.write_text(header + "\n".join(lines))
    return out_path


def game_subtitle_profile(src):
    """For every 0.1 s: is the GAME showing its own subtitle (white text, bottom middle)?
    GTA prints subtitles whenever a character talks, so that's game dialogue, not the streamer."""
    try:
        import cv2
        import numpy as np
    except Exception:
        return []
    cap = cv2.VideoCapture(str(src))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    W, H = int(cap.get(3)), int(cap.get(4))
    if not W or not H:
        return []
    step = max(1, int(round(fps / 5)))                   # look 5 times a second
    y0, y1, x0, x1 = int(H * 0.86), int(H * 0.97), int(W * 0.2), int(W * 0.8)
    scale = 1080 / H
    out, i, last = [], 0, False
    while True:
        ok = cap.grab()
        if not ok:
            break
        if i % step == 0:
            ok, f = cap.retrieve()
            if not ok:
                break
            band = cv2.cvtColor(f[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY)
            if scale != 1:
                band = cv2.resize(band, (0, 0), fx=scale, fy=scale)
            n, _, st, _ = cv2.connectedComponentsWithStats((band > 190).astype(np.uint8))
            pts = [(sx + sw / 2, sy + sh / 2) for sx, sy, sw, sh, sa in st[1:] if 3 <= sh <= 30 and sw <= 40 and sa >= 4]
            last = False
            if len(pts) >= 6:                             # letters on one line, centred = a game subtitle
                mid = sorted(p[1] for p in pts)[len(pts) // 2]
                row = [p[0] for p in pts if abs(p[1] - mid) <= 14]
                if len(row) >= 6:
                    centre = (min(row) + max(row)) / 2 / band.shape[1]
                    last = 0.4 <= centre <= 0.6          # chat/alert overlays sit to one side
        t = i / fps
        while len(out) < int(t * 10) + 1:
            out.append(last)
        i += 1
    cap.release()
    return out


def streamer_words_only(words, src, clip, cfg, quiet=False):
    """Drop lines spoken by the game (cutscenes, NPCs). Trick: when the streamer talks, their
    face on the cam moves; when a game character talks, the streamer is usually just watching."""
    if not words or not cfg.get("skip_game_captions", True):
        return words
    subs = game_subtitle_profile(src)
    cam = clip.get("_cam")
    if not cam:                                        # no face-cam: game subtitles are our only clue
        is_game = lambda avg: False
        motion, base = [], 1
        return _drop_game_lines(words, subs, motion, is_game, quiet)
    face = clip.get("_face")
    if face:                                           # watch the MOUTH: talking moves it, watching doesn't
        fx, fy, fw, fh = face
        region = (int(fx + fw * 0.2) // 2 * 2, int(fy + fh * 0.55) // 2 * 2,
                  max(8, int(fw * 0.6) // 2 * 2), max(8, int(fh * 0.45) // 2 * 2))
        motion = motion_profile(src, region)
        if len(motion) < 10:
            return words
        base = sorted(motion)[len(motion) // 4] or 1e-6       # mouth at rest
        factor = cfg.get("mouth_talk_factor", 1.2)            # careful: head/hand moves fool this
        is_game = lambda avg: avg < base * factor
    else:
        x, y, w, h, _, _ = cam
        motion = motion_profile(src, (x, y, w, h))
        if len(motion) < 10:
            return words
        base = sorted(motion)[len(motion) // 2] or 1e-6       # typical face movement in this clip
        factor = cfg.get("game_voice_factor", 0.6)
        is_game = lambda avg: avg < base * factor
    return _drop_game_lines(words, subs, motion, is_game, quiet)


def _drop_game_lines(words, subs, motion, is_game, quiet):
    """Split words into lines (pauses) and drop the ones the game said."""
    lines, cur = [], []
    for wd in words:
        if cur and wd[1] - cur[-1][2] > 0.6:
            lines.append(cur)
            cur = []
        cur.append(wd)
    if cur:
        lines.append(cur)
    keep, dropped = [], 0
    for ln in lines:
        a, b = int(ln[0][1] * 10), int(ln[-1][2] * 10) + 1
        sub = subs[a:b]
        subtitle_up = bool(sub) and sum(sub) / len(sub) >= 0.4
        seg = motion[a:b]
        if motion:                                       # we can see the streamer: need BOTH signs
            quiet = bool(seg) and is_game(sum(seg) / len(seg))
            if subtitle_up and quiet:
                dropped += 1
                continue
        elif subtitle_up:                                # no cam: the subtitle is all we have
            dropped += 1
            continue
        keep += ln
    if words and len(keep) < 0.2 * len(words) and motion:
        keep, dropped = [w for ln in lines for w in ln], 0   # dropping almost everything = filter's wrong
    if dropped and not quiet:
        log(f"  captions: skipped {dropped} game-voice line(s)")
    return keep


def make_captions(src, clip, cfg):
    """Returns path to .ass subtitle file, or None."""
    if not cfg.get("captions", True):
        return None
    if not clip.get("_cam") and not cfg.get("captions_without_cam", False):
        log("  captions: off (no face-cam, can't tell the streamer from game voices)")
        return None
    try:
        words = transcribe_words(src, cfg.get("caption_timeout", 240))
        words = streamer_words_only(words, src, clip, cfg)
        if not words:
            return None
        ass = SHORTS / f"{clip['id']}.ass"
        if clip.get("_layout") == "meme":                 # small, under the video, in the black space
            return build_ass(words, ass, size=78, margin=500, outline=4, per_line=3)
        return build_ass(words, ass, size=cfg.get("caption_size", 128), per_line=cfg.get("caption_words", 2))
    except Exception as e:
        log(f"captions skipped ({e})")
        return None


def rms_profile(src, win_s=0.1):
    """Loudness of each 0.1 s slice of the clip's audio."""
    import array, math
    try:
        r = subprocess.run(
            [ffmpeg_path(), "-v", "error", "-i", str(src), "-ac", "1", "-ar", "8000",
             "-f", "s16le", "-"],
            capture_output=True, timeout=120,
        )
        samples = array.array("h", r.stdout)
    except Exception:
        return []
    win = int(8000 * win_s)
    out = []
    for i in range(0, len(samples) - win, win):
        chunk = samples[i:i + win]
        out.append(math.sqrt(sum(x * x for x in chunk) / win))
    return out


def motion_profile(src, crop=None):
    """How much the picture changes every 0.1 s (0 = frozen). crop=(x, y, w, h) to only watch
    one area, e.g. the streamer's face-cam (big jump = big physical reaction)."""
    try:
        import numpy as np
        vf = "fps=10"
        if crop:
            x, y, w, h = crop
            vf += f",crop={w}:{h}:{x}:{y}"
        vf += ",scale=96:54,format=gray"
        r = subprocess.run([ffmpeg_path(), "-v", "error", "-i", str(src), "-vf", vf,
                            "-f", "rawvideo", "-"], capture_output=True, timeout=180)
        frames = np.frombuffer(r.stdout, np.uint8)
        n = len(frames) // (96 * 54)
        if n < 3:
            return []
        frames = frames[: n * 96 * 54].reshape(n, 54, 96).astype(np.float32)
        diff = np.abs(np.diff(frames, axis=0)).mean(axis=(1, 2))
        return [0.0] + [float(v) for v in diff]
    except Exception:
        return []


def spike(values, around=None, window=15):
    """How much the biggest jump stands out from normal (1 = no spike). Optionally only
    look within `window` steps of index `around` (e.g. near the loud moment)."""
    if len(values) < 5:
        return 1.0
    mean = sum(values) / len(values) or 1e-6
    vals = values
    if around is not None:
        vals = values[max(0, around - window): around + window] or values
    return max(vals) / mean


def laugh_times(src):
    """Where someone is laughing: voice that pulses 'ha-ha-ha' 3.5-7 times a second, loud enough
    to matter. Returns a list of (start, end) seconds."""
    try:
        import numpy as np
        r = subprocess.run([ffmpeg_path(), "-v", "error", "-i", str(src), "-ac", "1", "-ar", "8000",
                            "-af", "highpass=f=250,lowpass=f=3500", "-f", "s16le", "-"],
                           capture_output=True, timeout=120)
        x = np.frombuffer(r.stdout, np.int16).astype(np.float32)
    except Exception:
        return []
    if len(x) < 8000 * 2:
        return []
    hop = 80                                              # 10 ms
    n = len(x) // hop
    env = np.sqrt((x[: n * hop].reshape(n, hop) ** 2).mean(1))
    loud = float(np.median(env)) or 1.0
    spans, win, step = [], 100, 25                        # 1 s windows, every 0.25 s
    for i in range(0, n - win, step):
        seg = env[i:i + win]
        if seg.mean() < loud * 0.9:
            continue
        z = seg - seg.mean()
        denom = float((z * z).sum()) or 1.0
        ac = [float((z[:-lag] * z[lag:]).sum()) / denom for lag in range(14, 29)]   # 3.5-7 pulses/sec
        best = max(ac)
        lag = 14 + int(np.argmax(ac))
        again = float((z[:-2 * lag] * z[2 * lag:]).sum()) / denom if 2 * lag < win else 0.0   # rhythm repeats
        depth = (np.percentile(seg, 90) - np.percentile(seg, 10)) / (seg.mean() + 1e-6)
        if best >= 0.55 and again >= 0.35 and depth >= 0.8:
            t = i / 100
            if spans and t - spans[-1][1] <= 0.3:
                spans[-1][1] = t + 1.0
            else:
                spans.append([t, t + 1.0])
    return [(round(a, 2), round(b, 2)) for a, b in spans if b - a >= 1.2]


def window_range(rms, window):
    """Indices (0.1 s steps) of the original Twitch clip inside our (maybe longer) download."""
    if not window:
        return range(len(rms))
    a, b = max(0, int(window[0] * 10)), min(len(rms), int(window[1] * 10))
    return range(a, b) if b - a > 10 else range(len(rms))


def find_peak(src, window=None):
    """Time (s) of the loudest moment (inside the original clip), or None if no clear spike."""
    rms = rms_profile(src)
    if len(rms) < 10:
        return None
    mean = sum(rms) / len(rms)
    peak_i = max(window_range(rms, window), key=lambda i: rms[i])
    if mean == 0 or rms[peak_i] / mean < 1.8:
        return None  # no real spike, effects would look random
    return max(0.0, peak_i * 0.1 - 0.05)


def snap_to_speech(start, end, words, dur, cfg):
    """Don't start or end in the middle of someone talking: let the sentence finish."""
    if not words:
        return start, end
    gap = 0.7                                         # a pause this long = sentence over
    max_extra = cfg.get("max_finish_seconds", 8)      # never drag on more than this past the payoff window
    limit = min(dur, end + max_extra)
    talking = True
    while talking:
        talking = False
        for w, a, b in words:
            if a < end + gap and b > end and b <= limit:   # someone still talking at the cut
                end = min(limit, b + 0.4)
                talking = True
    for w, a, b in words:                             # start at the beginning of a sentence
        if a < start < b + gap:
            start = max(0.0, a - 0.2)
    return round(start, 2), round(end, 2)


def let_it_finish(end, rms, dur, cfg, motion=None, face=None):
    """Keep going until the moment is REALLY over. Funny can be quiet (a frozen stare, silent
    wheezing, the game doing something dumb), so we only stop when ALL THREE are calm for ~1.5 s:
    the sound, the streamer's face-cam, and the gameplay. No such dead stretch = play to the end
    (the person who made the Twitch clip already chose a good ending)."""
    if not rms:
        return end
    def calm_line(vals, factor):
        if not vals or len(vals) < 10:
            return None
        busy = sorted(vals)[int(len(vals) * 0.75)] or 1e-6   # how much it moves when stuff happens
        return [v < busy * factor for v in vals]
    mean = sum(rms) / len(rms) or 1
    sound_calm = [v < mean * cfg.get("still_funny_level", 0.9) for v in rms]
    game_calm = calm_line(motion, 0.5)
    face_calm = calm_line(face, 0.5)
    need = int(cfg.get("dead_seconds_to_stop", 1.5) * 10)
    run = 0
    for i in range(int(end * 10), len(rms)):
        calm = sound_calm[i]
        if game_calm is not None and i < len(game_calm):
            calm = calm and game_calm[i]
        if face_calm is not None and i < len(face_calm):
            calm = calm and face_calm[i]
        run = run + 1 if calm else 0
        if run >= need:                                  # truly dead: end just after it went calm
            stop = (i - run + 1) * 0.1 + 0.6
            stop = max(end, min(dur, stop))
            return dur if dur - stop < cfg.get("play_to_end_seconds", 4) else round(stop, 2)
    return dur                                           # never went fully dead: play the whole thing


def plan_cuts(rms, peak, cfg, words=None, motion=None, face=None, bounds=None):
    """Which parts of the clip to keep: short build-up, the payoff, the reaction; no boring bits.
    Boring = dead quiet, OR fairly quiet while nothing much moves on screen. Speech is never cut."""
    dur = len(rms) * 0.1
    pre = cfg.get("max_buildup_seconds", 10)
    post = cfg.get("after_payoff_seconds", 6)
    if bounds:                                           # the AI watched it and told us where the joke is
        start = max(0.0, bounds[0] - cfg.get("lead_in_seconds", 0.8))
        end = min(dur, bounds[1] + cfg.get("tail_seconds", 1.5))
        start, end = snap_to_speech(start, end, words, dur, cfg)
        end = min(let_it_finish(end, rms, dur, cfg, motion, face), end + 4)   # a bit more if still going
        start, end = snap_to_speech(start, end, words, dur, cfg)
    else:
        start, end = max(0.0, peak - pre), min(dur, peak + post)
        start, end = snap_to_speech(start, end, words, dur, cfg)
        end = let_it_finish(end, rms, dur, cfg, motion, face)
        start, end = snap_to_speech(start, end, words, dur, cfg)
    longest = cfg.get("max_short_seconds", 45 if bounds else 35)   # funny shorts are short
    if end - start > longest:
        start = max(start, min(peak - 3, end - longest))  # trim build-up first, keep the payoff + reaction
        end = min(end, start + longest)

    # dead air = quiet stretches before the payoff (quiet = under 35% of the clip's average loudness)
    mean = sum(rms) / len(rms)
    quiet = [v < mean * 0.35 for v in rms]
    if motion and len(motion) > 5:
        mmean = sum(motion) / len(motion) or 1e-6
        for k in range(len(quiet)):
            mv = motion[k] if k < len(motion) else mmean
            if rms[k] < mean * 0.6 and mv < mmean * 0.45:   # quiet-ish AND nothing happening
                quiet[k] = True
    for w, a, b in words or []:                       # speech is never dead air
        for k in range(max(0, int(a * 10)), min(len(quiet), int(b * 10) + 1)):
            quiet[k] = False
    min_gap = cfg.get("min_dead_air_seconds", 0.8)
    keep, cur = [], start
    i = int(start * 10)
    stop = int(max(start, peak - 0.5) * 10)          # never cut the moment right before the payoff
    while i < stop:
        if quiet[i]:
            j = i
            while j < stop and quiet[j]:
                j += 1
            if (j - i) * 0.1 >= min_gap:              # long enough to be boring: cut it (keep 0.15 s each side)
                a, b = i * 0.1 + 0.15, j * 0.1 - 0.15
                if a > cur:
                    keep.append((cur, a))
                cur = b
            i = j
        else:
            i += 1
    keep.append((cur, end))
    keep = [(round(a, 2), round(b, 2)) for a, b in keep if b - a >= 0.3]
    total = sum(b - a for a, b in keep)
    return keep if total >= cfg.get("min_short_seconds", 6) else [(round(start, 2), round(end, 2))]


def tighten_clip(src, clip, cfg):
    """Story cut: setup -> (skip boring) -> it happens -> (skip) -> payoff -> reaction.
    Optionally opens with a 1-second teaser of the payoff so people stay to see how it happened."""
    if not cfg.get("jump_cuts", True):
        return src
    rms = rms_profile(src)
    window = clip.get("_window")
    peak = find_peak(src, window)
    if len(rms) < 20:
        return src
    if peak is None:
        if not window:
            return src                                # no clear payoff: leave the clip alone
        peak = (window[0] + window[1]) / 2            # extended download: centre on the original clip
    try:
        words = transcribe_words(src, cfg.get("caption_timeout", 240))
    except Exception:
        words = []
    motion = motion_profile(src)
    face = []
    if clip.get("_cam"):                                 # the streamer's face-cam movement
        x, y, w, h, _, _ = clip["_cam"]
        face = motion_profile(src, (x, y, w, h))
    bounds = clip.get("_bounds")
    if bounds:
        rng = range(int(bounds[0] * 10), min(len(rms), int(bounds[1] * 10)))
        if len(rng) > 5:
            peak = max(rng, key=lambda i: rms[i]) * 0.1    # the payoff = loudest point inside the joke
        log(f"  AI says the funny part is {bounds[0]:.1f}s-{bounds[1]:.1f}s")
    keep = plan_cuts(rms, peak, cfg, words, motion, face, bounds)
    dur = len(rms) * 0.1

    # teaser: flash the payoff first ("how did we get here"), only if the payoff is far enough in
    teaser = None
    kept_before_peak = sum(min(b, peak) - a for a, b in keep if a < peak)
    replay_on = cfg.get("replay", True)
    if cfg.get("teaser", not replay_on) and kept_before_peak >= cfg.get("teaser_min_buildup", 4):
        t0 = max(0.0, peak - 0.25)
        teaser = (round(t0, 2), round(min(dur, t0 + cfg.get("teaser_seconds", 1.2)), 2))

    # instant replay: show the punchline once more, a bit slowed down, right after the clip ends
    replay = None
    if replay_on and any(a <= peak <= b for a, b in keep):
        slow = cfg.get("replay_speed", 0.8)
        r0 = max(0.0, peak - cfg.get("replay_before", 0.8))
        r1 = min(dur, peak + cfg.get("replay_after", 1.8))
        if r1 - r0 >= 1.0:
            replay = (round(r0, 2), round(r1, 2), slow)

    if not teaser and not replay and len(keep) == 1 and keep[0][0] < 0.3 and keep[0][1] > dur - 0.3:
        return src                                    # nothing worth cutting
    pieces = ([(*teaser, 1.0)] if teaser else []) + [(a, b, 1.0) for a, b in keep] + ([replay] if replay else [])
    parts, labels = [], []
    for k, (a, b, sp) in enumerate(pieces):
        if sp == 1.0:
            parts.append(f"[0:v]trim={a}:{b},setpts=PTS-STARTPTS[v{k}];"
                         f"[0:a]atrim={a}:{b},asetpts=PTS-STARTPTS[a{k}]")
        else:                                         # slowed-down replay
            parts.append(f"[0:v]trim={a}:{b},setpts=(PTS-STARTPTS)/{sp}[v{k}];"
                         f"[0:a]atrim={a}:{b},asetpts=PTS-STARTPTS,atempo={sp}[a{k}]")
        labels.append(f"[v{k}][a{k}]")
    fc = ";".join(parts) + ";" + "".join(labels) + f"concat=n={len(pieces)}:v=1:a=1[v][a]"
    out = DOWNLOADS / f"{clip['id']}_cut.mp4"
    cmd = [ffmpeg_path(), "-y", "-loglevel", "error", "-i", str(src), "-filter_complex", fc,
           "-map", "[v]", "-map", "[a]",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-c:a", "aac", "-b:a", "192k", str(out)]
    subprocess.run(cmd, check=True, timeout=600)
    new_len = sum((b - a) / sp for a, b, sp in pieces)
    log(f"  story cut: {dur:.0f}s -> {new_len:.0f}s ({len(keep)} pieces"
        f"{', teaser opening' if teaser else ''}{', punchline replay' if replay else ''})")
    return out


# ---------------- Finding the funny part (humour signals) ----------------

CHAT_LAUGH = {"kekw", "kek", "kekl", "lul", "lulw", "omegalul", "lmao", "lmfao", "lol", "icant", "pepelaugh",
              "xd", "xdd", "haha", "hahaha", "hahahaha", "dead", "deadge", "crying", "aware", "classic",
              "😂", "🤣", "💀", "😭"}
GQL_URL = "https://gql.twitch.tv/gql"
GQL_CLIENT = "kimne78kx3ncx6brgo4mv6wki5h1ko"     # Twitch's own public web client id (what yt-dlp uses too)
GQL_COMMENTS = "b70a3591ff0f4e0313d126c6a1502d79a1c02baebb288227c582044aa76adf6a"


def _is_chat_laugh(msg):
    low = msg.lower()
    if any(e in msg for e in ("😂", "🤣", "💀", "😭")):
        return True
    for tok in re.findall(r"[a-z]+", low):
        if tok in CHAT_LAUGH or re.fullmatch(r"(ha){3,}h?|a?h(ah){2,}|l+m+a+o+|(lo)+l+", tok):
            return True
    return False


def chat_laughs(clip, cfg):
    """How hard Twitch chat laughed, second by second, around the clip (KEKW / LUL / OMEGALUL / 💀...).
    Read from the stream recording's chat replay. Returns {second in our download: laughs}, or {}."""
    vid, off = clip.get("video_id"), clip.get("vod_offset")
    if not cfg.get("chat_signal", True) or not vid or off is None:
        return {}
    window = clip.get("_window")
    file_start = int(off) - (window[0] if window else 0)          # stream second where our download starts
    span = int(round(clip.get("_dur") or (clip.get("duration", 30) + 25)))
    delay = cfg.get("chat_delay_seconds", 5)                       # chat reacts a few seconds after the moment
    want_to = file_start + span + delay
    counts, cursor_off, pages = {}, max(0, file_start), 0
    try:
        while cursor_off < want_to and pages < 8:
            body = [{"operationName": "VideoCommentsByOffsetOrCursor",
                     "variables": {"videoID": str(vid), "contentOffsetSeconds": int(cursor_off)},
                     "extensions": {"persistedQuery": {"version": 1, "sha256Hash": GQL_COMMENTS}}}]
            r = requests.post(GQL_URL, json=body, headers={"Client-Id": GQL_CLIENT}, timeout=20)
            data = r.json()
            data = data[0] if isinstance(data, list) else data
            comments = (((data.get("data") or {}).get("video") or {}).get("comments") or {})
            edges = comments.get("edges") or []
            if not edges:
                if pages == 0:
                    log(f"  (chat replay not readable: {str(data.get('errors', 'empty'))[:120]})")
                break
            last = cursor_off
            for e in edges:
                n = e.get("node") or {}
                t = n.get("contentOffsetSeconds")
                if t is None:
                    continue
                last = max(last, t)
                msg = "".join(f.get("text") or "" for f in ((n.get("message") or {}).get("fragments") or []))
                if _is_chat_laugh(msg):
                    sec = int(t) - delay - file_start
                    if 0 <= sec <= span:
                        counts[sec] = counts.get(sec, 0) + 1
            pages += 1
            if last <= cursor_off:
                cursor_off += 5
            else:
                cursor_off = last + 1
    except Exception as e:
        log(f"  (chat replay failed: {str(e)[:120]})")
        return {}
    if counts:
        top = max(counts.values())
        log(f"  chat laughed hardest at {max(counts, key=counts.get)}s ({top} laughs that second)")
    return counts


def chat_spike_score(counts):
    """0 = chat didn't care, up to ~5 = chat exploded at one moment."""
    if not counts:
        return 0.0
    vals = list(counts.values())
    span = max(counts) - min(counts) + 1
    mean = sum(vals) / max(span, 1)
    best = max(sum(counts.get(s + k, 0) for k in range(3)) for s in counts)   # best 3 seconds
    return round(min(5.0, best / 6.0 + max(0.0, best / 3 / max(mean, 0.3) - 1.5) * 0.5), 2)


def funny_curve(rms, words, laughs, face, chat, bounds, window):
    """For every 0.1 s: how much is going on that's likely funny. Higher = funnier."""
    n = len(rms)
    if not n:
        return []
    mean = sum(rms) / n or 1.0
    cur = [min(3.0, v / mean) * 0.6 for v in rms]                           # yelling / loud reaction
    if face and len(face) > 5:
        fmean = sum(face) / len(face) or 1e-6
        for i in range(min(n, len(face))):
            cur[i] += min(3.0, face[i] / fmean) * 0.4                       # big physical reaction on cam
    for a, b in laughs or []:                                               # real laughing = strongest sign
        for i in range(max(0, int(a * 10)), min(n, int(b * 10) + 1)):
            cur[i] += 2.5
    cue = set(w.strip() for w in FUNNY_WORDS + FAIL_WORDS + HYPE_WORDS if " " not in w)
    for w, a, b in words or []:
        if re.sub(r"[^a-z']", "", w.lower()) in cue:
            for i in range(max(0, int(a * 10)), min(n, int(b * 10) + 1)):
                cur[i] += 1.0
    if chat:
        top = max(chat.values()) or 1
        for sec, c in chat.items():
            for i in range(max(0, sec * 10), min(n, sec * 10 + 10)):
                cur[i] += 3.0 * c / top                                     # chat lost it here
    if bounds:                                                              # the AI watched it: funny part is here
        for i in range(max(0, int(bounds[0] * 10)), min(n, int(bounds[1] * 10) + 1)):
            cur[i] += 1.5
    elif window:                                                            # the clipper's own pick
        for i in range(max(0, int(window[0] * 10)), min(n, int(window[1] * 10) + 1)):
            cur[i] += 0.5
    k = 10                                                                  # smooth over ~1 s
    out, acc = [], 0.0
    for i in range(n):
        acc += cur[i]
        if i >= k:
            acc -= cur[i - k]
        out.append(acc / min(i + 1, k))
    return out


def punch_plan(rms, words, curve, laughs, dur, cfg, max_len, bounds=None, min_len=None, chat=None):
    """The tightest piece that still lands the joke: a short lead-in, the payoff, the reaction.
    Returns (keep segments, payoff time in the original file)."""
    min_len = min_len or cfg.get("punch_min_seconds", 4)
    n = len(curve)
    lo, hi = 0, n
    if bounds:
        lo, hi = max(0, int(bounds[0] * 10) - 5), min(n, int(bounds[1] * 10) + 10)
    peak_i = max(range(lo, hi), key=lambda i: curve[i]) if hi > lo else max(range(n), key=lambda i: curve[i])
    # payoff = loudest instant in the second before the funniest stretch peaks
    near = range(max(0, peak_i - 12), min(len(rms), peak_i + 3))
    pay = (max(near, key=lambda i: rms[i]) if near else peak_i) * 0.1
    # reaction: keep going while they laugh / it stays lively, up to a cap
    top = curve[peak_i] or 1e-6
    tail_cap = cfg.get("punch_tail_seconds", 6.0)
    reach = pay + tail_cap + 3.0                                # furthest the ending may stretch
    end = pay + cfg.get("punch_min_reaction", 2.0)              # always let the reaction land
    i = int(end * 10)
    while i < n and (i * 0.1 - pay) < tail_cap and curve[i] >= top * 0.45:
        i += 1
    end = max(end, i * 0.1)
    if bounds:                                                  # the AI said where the joke ends
        end = max(end, min(bounds[1], reach))
    if chat:                                                    # chat still laughing = still funny
        peak_c = max(chat.values() or [0])
        for sec, cnt in chat.items():
            if cnt >= max(2, 0.4 * peak_c) and pay <= sec <= pay + tail_cap:
                end = max(end, sec + 1.0)
    for _ in range(3):
        for a, b in laughs or []:                               # never cut a laugh off mid-way
            if a <= end <= b:
                end = min(b + 0.3, reach)
        for w, a, b in sorted(words or [], key=lambda x: x[1]):  # finish the sentence being said
            if a <= end + 0.45 and b > end and b <= pay + tail_cap + 1.5:
                end = b + 0.3
    end = min(dur, end)
    # lead-in: as short as it can be; the AI's start if we have one, else what fits the length
    lead_max = cfg.get("punch_lead_seconds", 6.0)
    start = max(0.0, end - max_len, pay - lead_max)
    if bounds:
        start = max(start, bounds[0] - 0.3)
    start = min(start, max(0.0, pay - 1.0))                    # always at least 1 s before the payoff
    # don't start or end halfway through a word
    snapped_end = False
    for w, a, b in words or []:
        if a < start < b:
            start = a if end - a <= max_len + 1 else b
        if not snapped_end and a < end < b and b - end < 1.5:
            end = min(dur, b + 0.25)
            snapped_end = True
    if end - start > max_len + 0.5:                            # too long: trim the set-up, never the punchline
        start = min(max(start, end - max_len - 0.5), max(0.0, pay - 1.5))
        end = min(end, start + max_len + 0.5)
    if end - start < min_len:                                   # too short to follow: add lead-in
        start = max(0.0, end - min_len)
    # cut dead air before the payoff: no speech, quiet, nothing happening
    mean = sum(rms) / len(rms) or 1.0
    spoken = [False] * len(rms)
    for w, a, b in words or []:
        for k in range(max(0, int(a * 10) - 2), min(len(rms), int(b * 10) + 3)):
            spoken[k] = True
    keep, cur, i = [], start, int(start * 10)
    stop = int(max(start, pay - 0.6) * 10)
    while i < stop:
        if not spoken[i] and rms[i] < mean * 0.5 and curve[i] < top * 0.3:
            j = i
            while j < stop and not spoken[j] and rms[j] < mean * 0.5:
                j += 1
            if (j - i) * 0.1 >= cfg.get("punch_dead_air_seconds", 0.5):
                a, b = i * 0.1 + 0.08, j * 0.1 - 0.08
                if a > cur:
                    keep.append((cur, a))
                cur = b
            i = j
        else:
            i += 1
    keep.append((cur, end))
    keep = [(round(a, 2), round(b, 2)) for a, b in keep if b - a >= 0.25]
    return keep, round(pay, 2)


def punch_cut(src, clip, cfg, max_len):
    """Cut the clip down to just the funny part (max_len seconds or less). Sets clip['_payoff'] to
    where the payoff lands in the new file, for the zoom + boom. Returns the new file."""
    rms = rms_profile(src)
    if len(rms) < 20:
        return src
    dur = len(rms) * 0.1
    try:
        words = transcribe_words(src, cfg.get("caption_timeout", 240))
    except Exception:
        words = []
    laughs = clip.get("_laughs")
    if laughs is None:
        laughs = laugh_times(src)
    face = []
    if clip.get("_cam"):
        x, y, w, h, _, _ = clip["_cam"]
        face = motion_profile(src, (x, y, w, h))
    if "_chat" not in clip:
        clip["_chat"] = chat_laughs(clip, cfg)
    curve = funny_curve(rms, words, laughs, face, clip.get("_chat"), clip.get("_bounds"), clip.get("_window"))
    keep, pay = punch_plan(rms, words, curve, laughs, dur, cfg, max_len, clip.get("_bounds"),
                           cfg.get("punch_min_seconds"), clip.get("_chat"))
    # where the payoff ends up after the cuts
    t, payoff = 0.0, None
    for a, b in keep:
        if a <= pay <= b:
            payoff = t + (pay - a)
        t += b - a
    clip["_payoff"] = round(payoff, 2) if payoff is not None else None
    parts = [f"[0:v]trim={a}:{b},setpts=PTS-STARTPTS[v{k}];[0:a]atrim={a}:{b},asetpts=PTS-STARTPTS[a{k}]"
             for k, (a, b) in enumerate(keep)]
    fc = ";".join(parts) + ";" + "".join(f"[v{k}][a{k}]" for k in range(len(keep))) + \
        f"concat=n={len(keep)}:v=1:a=1[v][a]"
    out = DOWNLOADS / f"{clip['id']}_cut.mp4"
    subprocess.run([ffmpeg_path(), "-y", "-loglevel", "error", "-i", str(src), "-filter_complex", fc,
                    "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                    "-c:a", "aac", "-b:a", "192k", str(out)], check=True, timeout=600)
    log(f"  punch cut: {dur:.0f}s -> {t:.1f}s ({len(keep)} piece{'s' * (len(keep) > 1)}, "
        f"payoff at {clip['_payoff']}s)")
    return out


# ---------------- Nudity check ----------------

NUDE_CLASSES = {"BUTTOCKS_EXPOSED", "FEMALE_BREAST_EXPOSED", "FEMALE_GENITALIA_EXPOSED",
                "MALE_GENITALIA_EXPOSED", "ANUS_EXPOSED"}   # underwear shows up as *_COVERED = fine
_NUDE = None


def has_nudity(src, cfg):
    """True if the clip shows full nudity in 2+ frames (checked twice a second)."""
    global _NUDE
    import shutil, tempfile
    try:
        from nudenet import NudeDetector
    except Exception:
        return False                                   # tool missing: don't block posting
    if _NUDE is None:
        _NUDE = NudeDetector()
    tmp = Path(tempfile.mkdtemp())
    try:
        subprocess.run([ffmpeg_path(), "-v", "error", "-i", str(src), "-vf", "fps=2,scale=-2:720",
                        str(tmp / "f%03d.jpg")], check=True, timeout=180)
        min_score = cfg.get("nudity_min_score", 0.5)
        hits = 0
        for f in sorted(tmp.glob("*.jpg")):
            if any(d["class"] in NUDE_CLASSES and d["score"] >= min_score for d in _NUDE.detect(str(f))):
                hits += 1
                if hits >= cfg.get("nudity_min_frames", 2):
                    return True
        return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def nudity_fraction(src, cfg):
    """Share of the clip (0-1) that shows full nudity, checked twice a second."""
    global _NUDE
    import shutil, tempfile
    try:
        from nudenet import NudeDetector
    except Exception:
        return 0.0
    if _NUDE is None:
        _NUDE = NudeDetector()
    tmp = Path(tempfile.mkdtemp())
    try:
        subprocess.run([ffmpeg_path(), "-v", "error", "-i", str(src), "-vf", "fps=2,scale=-2:720",
                        str(tmp / "f%03d.jpg")], check=True, timeout=180)
        frames = sorted(tmp.glob("*.jpg"))
        if not frames:
            return 0.0
        min_score = cfg.get("nudity_min_score", 0.5)
        hits = sum(1 for f in frames
                   if any(d["class"] in NUDE_CLASSES and d["score"] >= min_score for d in _NUDE.detect(str(f))))
        return hits / len(frames)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def censor_clip(src, clip, cfg):
    """Pixelate exposed body parts frame by frame (underwear is left alone).
    Returns the censored file, or src unchanged if nothing needed covering."""
    global _NUDE
    import cv2
    from nudenet import NudeDetector
    if _NUDE is None:
        _NUDE = NudeDetector()
    min_score = cfg.get("nudity_min_score", 0.5)
    every = cfg.get("censor_every_frames", 3)          # check every 3rd frame, hold the box in between
    cap = cv2.VideoCapture(str(src))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    W, H = int(cap.get(3)), int(cap.get(4))
    tmp = DOWNLOADS / f"{clip['id']}_censor_tmp.mp4"
    out = DOWNLOADS / f"{clip['id']}_censored.mp4"
    wr = cv2.VideoWriter(str(tmp), cv2.VideoWriter_fourcc(*"mp4v"), fps, (W, H))
    boxes, prev, i, covered = [], [], 0, 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        if i % every == 0:
            prev, boxes = boxes, []
            for d in _NUDE.detect(frame):
                if d["class"] in NUDE_CLASSES and d["score"] >= min_score:
                    boxes.append(d["box"])               # [x, y, w, h]
        for (x, y, w, h) in boxes + prev:                # last two checks together = no flicker
            px, py = int(w * 0.3), int(h * 0.3)          # a bit bigger than the detection
            x0, y0 = max(0, int(x) - px), max(0, int(y) - py)
            x1, y1 = min(W, int(x + w) + px), min(H, int(y + h) + py)
            if x1 - x0 < 4 or y1 - y0 < 4:
                continue
            roi = frame[y0:y1, x0:x1]
            small = cv2.resize(roi, (max(1, (x1 - x0) // 24), max(1, (y1 - y0) // 24)))
            frame[y0:y1, x0:x1] = cv2.resize(small, (x1 - x0, y1 - y0), interpolation=cv2.INTER_NEAREST)
        if boxes or prev:
            covered += 1
        wr.write(frame)
        i += 1
    cap.release()
    wr.release()
    if covered == 0:
        tmp.unlink(missing_ok=True)
        return src
    subprocess.run([ffmpeg_path(), "-y", "-loglevel", "error", "-i", str(tmp), "-i", str(src),
                    "-map", "0:v", "-map", "1:a?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                    "-c:a", "copy", "-shortest", str(out)], check=True, timeout=600)
    tmp.unlink(missing_ok=True)
    log(f"  censored nudity in {covered / fps:.1f}s of the clip")
    return out


# ---------------- Is this clip actually good? ----------------

FUNNY_WORDS = ["haha", "hahaha", "lmao", "lol", "bro", "bruh", "nah", "why", "wtf", "yo",
               "what", "dude", "stop", "help", "noo", "dead", "crying", "chat", "dawg", "bro what",
               "what the", "are you serious", "i can't", "this game", "who did", "huh"]
FAIL_WORDS = ["wasted", "busted", "died", "dead", "crash", "crashed", "arrested", "cops", "police",
              "oh no", "no no", "noo", "i'm done", "it's over", "why would", "not again", "run"]
HYPE_WORDS = ["let's go", "lets go", "no way", "oh my god", "omg", "clutch", "insane", "gg",
              "we did it", "finally", "first try", "yes", "easy", "cracked", "goated", "let's gooo"]
TITLE_FUNNY = ["lol", "lmao", "funny", "fail", "dies", "died", "crash", "💀", "😭", "bro", "why", "wtf", "rip",
               "arrested", "busted", "wasted", "cops", "glitch", "troll", "betray"]
TITLE_HYPE = ["insane", "clutch", "first try", "no way", "crazy", "best", "perfect", "world record", "god"]


def best_quote(words, peak):
    """The streamer's own punchline: a short line said right around the big moment.
    e.g. 'BRO WHAT IS THIS GAME'. Returns '' if nothing quotable."""
    if not words or peak is None:
        return ""
    lines, cur = [], []
    for i, (w, a, b) in enumerate(words):
        if cur and a - cur[-1][2] > 0.6:             # pause = new line
            lines.append(cur)
            cur = []
        cur.append((w, a, b))
    if cur:
        lines.append(cur)
    best, best_score = "", 0.0
    for ln in lines:
        text = " ".join(w for w, _, _ in ln).strip(" .,!?")
        n = len(text.split())
        if not 2 <= n <= 8:
            continue
        start, end = ln[0][1], ln[-1][2]
        near = 1.0 / (1.0 + abs((start + end) / 2 - peak))     # closer to the payoff = better
        low = " " + text.lower() + " "
        punch = sum(low.count(f" {k}") for k in FUNNY_WORDS + FAIL_WORDS + HYPE_WORDS)
        sc = near * 3 + punch + (1 if 3 <= n <= 6 else 0)
        if sc > best_score:
            best, best_score = text, sc
    return clean_word(best) if best_score >= 1.5 else ""


def score_moment(raw, clip, cfg):
    """Free heuristic for the 7 things that make a clip funny. Returns (score, category)."""
    import math
    text, words, heard = "", [], False
    try:
        words = transcribe_words(raw, cfg.get("caption_timeout", 240))
        heard = True
    except Exception as e:
        log(f"  (scoring without speech: {e})")
    # find the face-cam first, so we only count what the STREAMER says (not game characters)
    clip["_cam"] = find_facecam(raw) if cfg.get("layout", "split") == "split" else None
    clip["_face"] = _LAST_FACE if clip["_cam"] else None
    all_words = len(words)
    clip["_heard_all"] = " ".join(w for w, _, _ in words)
    clip["_timed_words"] = [tuple(w) for w in words]
    words = streamer_words_only(words, raw, clip, cfg, quiet=True)
    if all_words > len(words):
        log(f"  ({all_words - len(words)} of {all_words} words were the game talking, ignored)")
    text = " " + " ".join(w for w, _, _ in words).lower() + " "
    clip["_said"] = " ".join(w for w, _, _ in words) if clip["_cam"] else ""
    title = clip.get("title", "").lower()
    funny = sum(text.count(f" {w}") for w in FUNNY_WORDS) + 2 * sum(k in title for k in TITLE_FUNNY)
    fail = sum(text.count(f" {w}") for w in FAIL_WORDS)                       # 3. fails / karma
    hype = sum(text.count(f" {w}") for w in HYPE_WORDS) + 2 * sum(k in title for k in TITLE_HYPE)

    rms = rms_profile(raw)
    excite, peak_i = 0.0, None
    if len(rms) >= 10:
        mean = sum(rms) / len(rms) or 1
        rng = window_range(rms, clip.get("_window"))         # judge the original clip part
        peak_i = max(rng, key=lambda i: rms[i])
        clip["_peak_t"] = peak_i * 0.1
        clip["_dur"] = len(rms) * 0.1
        excite = max(0.0, rms[peak_i] / mean - 1.5)           # 1. yelling / screaming
        excite += sum(1 for v in rms if v > mean * 2.2) / 10   # how long it stays loud

    # 1. big physical reaction: the face-cam suddenly moves a lot near the loud moment
    reaction = 0.0
    if clip["_cam"]:
        x, y, w, h, _, _ = clip["_cam"]
        cam_motion = motion_profile(raw, (x, y, w, h))
        reaction = max(0.0, spike(cam_motion, peak_i) - 2.0)
    # 2. something unexpected: the game picture suddenly changes a lot (crash, explosion, chaos)
    chaos = max(0.0, spike(motion_profile(raw), peak_i) - 2.5)
    # 4. chaos with friends: lots of talking packed into the clip
    dur = len(rms) * 0.1 or 1
    density = len(words) / dur                             # words per second
    group = max(0.0, density - 2.5)
    # 8. real laughter (streamer or friends cracking up) = the strongest sign it's funny
    laughs = laugh_times(raw)
    clip["_laughs"] = laughs
    laugh_secs = sum(b - a for a, b in laughs)
    laugh = min(laugh_secs, 5.0)
    # 5. a quotable one-liner near the payoff
    clip["_quote"] = best_quote(words, peak_i * 0.1 if peak_i is not None else None) if clip["_cam"] else ""
    quote = 3.0 if clip["_quote"] else 0.0
    # the streamer's voice is half the joke: silent clips lose, talking / yelling clips win
    talk_secs = sum(b - a for _, a, b in words)
    if heard and (len(words) < cfg.get("min_words", 5) or talk_secs < 2.0):
        talking = -cfg.get("silent_penalty", 8)          # barely says anything
    else:
        talking = min(len(words) / 10, 2.0) + (1.5 if excite >= 1.5 and words else 0)
    if not clip["_cam"]:
        talking = min(talking, 0.0)                    # no cam: those words might all be the game

    moment = (1.5 * min(funny, 8) + 2.0 * min(fail, 5) + 1.5 * min(hype, 8) + 2 * min(excite, 4)
              + 1.5 * min(reaction, 4) + 1.0 * min(chaos, 4) + 1.0 * min(group, 3) + quote + talking
              + 2.0 * laugh)
    if ((funny == 0 and hype == 0 and fail == 0 and excite < 0.5 and reaction < 0.5 and laugh < 1)
            or (heard and talking < 0 and reaction < 1 and laugh < 1)):
        category = "boring"
    elif hype > funny + fail:
        category = "achievement"
    else:
        category = "funny"
    ladder = {0: 4, 1: 1.5}.get(clip.get("_tier", 2), 0)        # 6. ranked + live streamers get a head start
    ladder += max(0, 2 - clip.get("_rank", 999) * 0.1)
    cam_bonus = cfg.get("facecam_bonus", 4) if clip["_cam"] else 0
    crowd = 3 * math.log10(max(clip.get("_vph", clip["view_count"]), 1))   # people rewatching = people laughing
    ai = ai_judge(raw, clip, cfg)
    clip["_ai"] = ai
    if ai:                                         # the AI actually watched it: trust it most
        funny_ai, alone, why_ai = ai
        score = 0.5 * moment + ladder + cam_bonus + crowd + 3 * funny_ai + 1.5 * alone
        clip["_ai_funny"] = funny_ai
        if funny_ai < cfg.get("ai_min_funny", 6) or alone < cfg.get("ai_min_standalone", 5):
            category = "boring"                    # not funny, or needs stream context to get it
    else:
        score = moment + ladder + cam_bonus + crowd
    clip["_why"] = ((f"AI: funny {ai[0]:.0f}/10, makes sense alone {ai[1]:.0f}/10 - {ai[2]} | " if ai else "")
                    + f"laughing {laugh_secs:.1f}s, talk {talking:+.1f} ({len(words)} words), react {reaction:.1f}, chaos {chaos:.1f}, fail {fail}, funny {funny}, "
                    f"hype {hype}, loud {excite:.1f}" + (f', quote "{clip["_quote"]}"' if clip["_quote"] else ""))
    return round(score, 1), category


GENERIC_TITLES = {"", "lol", "lmao", "w", "l", "clip", "omg", "bruh", "wtf", "xd", "kek",
                  "pog", "poggers", "lul", "omegalul", "kekw", "haha", "wow", "nice", "gg"}

ACHIEVEMENT_HOOKS = [
    "{name} ACTUALLY DID IT",
    "NO WAY HE PULLED THIS OFF",
    "THIS WAS INSANE",
    "{name} WENT CRAZY HERE",
    "FIRST TRY?!",
]

HOOK_TEMPLATES = [
    "WAIT FOR IT...",
    "{name} WAS NOT READY FOR THIS",
    "THIS WENT HORRIBLY WRONG",
    "{name} CAN'T BELIEVE WHAT JUST HAPPENED",
    "WATCH TILL THE END",
    "{name} LOST IT",
]


def pick_hook(clip):
    """Returns (HOOK IN CAPS for the video, Title text in normal casing). Picked once per clip."""
    import re
    if "_hook" in clip:
        return clip["_hook"], clip["_title_text"]
    display = re.sub(r"[^A-Za-z0-9_ ]", "", clip.get("broadcaster_name", "")) or "He"
    title = clip.get("title", "")
    title = re.sub(r"https?://\S+", "", title)                 # drop links
    title = re.sub(r"[^\x20-\x7E]", "", title)                 # drop emojis / non-latin
    title = re.sub(r"\s+", " ", title).strip(" -|:")
    words = title.split()
    lowered = re.sub(r"[^a-z ]", "", title.lower()).strip()
    if len(words) >= 3 and lowered not in GENERIC_TITLES:
        text = title.lower() if title.isupper() else title     # tame ALL-CAPS Twitch titles
        text = text[0].upper() + text[1:]
        if display != "He":   # keep the streamer's own spelling (xQc, not Xqc)
            text = re.sub(rf"\b{re.escape(display)}\b", display, text, flags=re.IGNORECASE)
        hook = title.upper()
        if len(hook) > 60:
            hook = hook[:57].rsplit(" ", 1)[0] + "..."
    elif clip.get("_quote"):                                   # streamer's own punchline
        q = clip["_quote"]
        hook = f'"{q.upper()}"'
        text = f'{display}: "{q[0].upper() + q[1:]}"'
    else:
        pool = ACHIEVEMENT_HOOKS if clip.get("_category") == "achievement" else HOOK_TEMPLATES
        t = random.choice(pool)
        hook = t.format(name=display.upper())
        text = t.format(name="{N}").lower()
        text = (text[0].upper() + text[1:]).replace("{n}", display)
    hook, text = clean_word(hook), clean_word(text)
    clip["_hook"], clip["_title_text"] = hook, text
    return hook, text


def make_hook(clip):
    return pick_hook(clip)[0]


def build_top_ass(clip, out_path, split=False, hook=True, meme=False):
    """Streamer name + hook text. meme layout: hook above the video, small grey @name at the bottom."""
    import re
    def esc(t):
        return t.replace("\\", "").replace("{", "(").replace("}", ")")
    show_hook = hook
    name = re.sub(r"[^A-Za-z0-9_ ]", "", clip.get("broadcaster_name", "")).upper()
    hook = esc(make_hook(clip))
    if meme:
        name_style = "Style: Name,Anton,46,&H00B4B4B4,&H00000000,&H00000000,0,0,0,2,60,60,150,1\n"
    else:
        name_style = "Style: Name,Anton,68,&H0000DFFF,&H00000000,&H80000000,-1,5,2,2,60,60,340,1\n"
    header = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 0\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, BackColour,"
        " Bold, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, BorderStyle\n"
        + name_style +
        "Style: Hook,Anton,120,&H00FFFFFF,&H00000000,&H80000000,-1,7,3,8,70,70,190,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Text\n"
    )
    lines = []
    if name:
        lines.append(f"Dialogue: 0,0:00:00.00,9:59:59.00,Name,@{esc(name)}")
    pop = r"{\fscx70\fscy70\t(0,120,\fscx105\fscy105)\t(120,200,\fscx100\fscy100)}"
    if meme:    # text sits just above the video, in the black space
        pop = r"{\an2\pos(540,620)\fs86}" + pop
    elif split:   # sit the hook right on the line between face-cam and gameplay
        pop = r"{\an5\pos(540,672)\fs92}" + pop
    if show_hook:
        lines.append(f"Dialogue: 0,0:00:00.00,9:59:59.00,Hook,{pop}{hook}")
    out_path.write_text(header + "\n".join(lines))
    return out_path


def find_peaks(src, n=3, gap=3.0):
    """Up to n loud moments (seconds), loudest first, at least `gap` apart."""
    rms = rms_profile(src)
    if len(rms) < 10:
        return []
    mean = sum(rms) / len(rms) or 1
    order = sorted(range(len(rms)), key=lambda i: rms[i], reverse=True)
    peaks = []
    for i in order:
        if rms[i] / mean < 1.8:
            break
        t = max(0.0, i * 0.1 - 0.05)
        if all(abs(t - q) >= gap for q in peaks):
            peaks.append(t)
        if len(peaks) >= n:
            break
    return peaks


_LAST_FACE = None


def find_facecam(src):
    """Never let face detection kill a clip: on any error, fall back to the blur layout."""
    try:
        return _find_facecam(src)
    except Exception as e:
        log(f"  (face-cam check failed: {type(e).__name__}: {e})")
        return None


def webcam_box(smalls, face, W, H):
    """Find the webcam's real rectangle: inside it the room barely changes, while the game around it
    keeps changing. Frames are 1/4 size. Returns (x, y, w, h) in full pixels, or None."""
    try:
        import cv2
        import numpy as np
    except Exception:
        return None
    if len(smalls) < 6:
        return None
    sd = np.stack([f.astype(np.float32) for f in smalls]).std(0)
    thr = max(8.0, 0.45 * float(np.median(sd)))
    static = (sd < thr).astype(np.uint8)
    fx, fy, fw, fh = [v / 4 for v in face]
    k = max(3, int(fw * 1.2)) | 1                      # fill the hole where the streamer moves
    closed = cv2.morphologyEx(static, cv2.MORPH_CLOSE, np.ones((k, k), np.uint8))
    n, lab, st, _ = cv2.connectedComponentsWithStats(closed)
    cx, cy = int(fx + fw / 2), int(fy + fh / 2)
    best = None
    for i in range(1, n):
        x, y, w, h, area = st[i]
        if x <= cx <= x + w and y <= cy <= y + h:
            if best is None or area < st[best][4]:
                best = i
    if best is None:
        return None
    x, y, w, h, area = st[best]
    sh, sw = static.shape
    face_area = fw * fh
    if not (2.5 * face_area <= w * h <= 45 * face_area):   # way too small/big to be a webcam box
        return None
    if w > sw * 0.6 or h > sh * 0.75 or area / (w * h) < 0.6:  # not a solid rectangle
        return None
    if w / max(h, 1) < 0.8 or w / max(h, 1) > 2.6:
        return None
    pad = 0.02                                         # step in a little so the frame's border line is gone
    x, y, w, h = x + w * pad, y + h * pad, w * (1 - 2 * pad), h * (1 - 2 * pad)
    return x * 4, y * 4, w * 4, h * 4


def _find_facecam(src):
    """Find the streamer's webcam: a face that keeps showing up in the same spot, near the
    edges of the screen (game characters move around and sit in the middle; webcams don't).
    Returns (x, y, w, h, W, H) crop box in source pixels, or None."""
    import cv2
    cap = cv2.VideoCapture(str(src))
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 0
    W, H = cap.get(3), cap.get(4)
    if n < 10 or not W or not H:
        cap.release()
        return None
    front = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    side = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_profileface.xml")
    min_face = int(H * 0.035)
    samples = 12
    dets, smalls = [], []
    for k in range(samples):
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(n * (k + 0.5) / samples))
        ok, frame = cap.read()
        if not ok:
            continue
        gray = cv2.equalizeHist(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
        smalls.append(cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (0, 0), fx=0.25, fy=0.25))
        found = list(front.detectMultiScale(gray, 1.08, 4, minSize=(min_face, min_face)))
        found += list(side.detectMultiScale(gray, 1.08, 4, minSize=(min_face, min_face)))
        flipped = side.detectMultiScale(cv2.flip(gray, 1), 1.08, 4, minSize=(min_face, min_face))
        found += [(int(W - x - w), y, w, h) for (x, y, w, h) in flipped]   # faces turned the other way
        keep = []
        for (x, y, w, h) in found:
            cx, cy = x + w / 2, y + h / 2
            edge = cx < W * 0.3 or cx > W * 0.7          # webcams live at the sides, characters in the middle
            if edge and w < H * 0.4:
                keep.append((int(x), int(y), int(w), int(h)))
        dets.append(keep)
    cap.release()
    if not dets:
        return None
    best = None
    for f in [f for fs in dets for f in fs]:
        cx, cy = f[0] + f[2] / 2, f[1] + f[3] / 2
        hits = []
        for fs in dets:
            m = [g for g in fs if abs(g[0] + g[2] / 2 - cx) < W * 0.06 and abs(g[1] + g[3] / 2 - cy) < H * 0.10]
            if m:
                hits.append(m[0])
        if len(hits) >= max(3, int(0.3 * len(dets))) and (best is None or len(hits) > len(best)):
            best = hits
    if not best:
        return None                                   # no steady face = no webcam (or face hidden)
    med = lambda i: sorted(h[i] for h in best)[len(best) // 2]
    fx, fy, fw, fh = med(0), med(1), med(2), med(3)
    box = webcam_box(smalls, (fx, fy, fw, fh), W, H)
    if box:                                            # crop exactly the webcam rectangle (no game bits)
        bx, by, bw, bh = box
        want = 1080 / 672
        if bw / bh > want:                             # too wide: trim the sides, keep the face centred
            cw, ch = bh * want, bh
            x = min(max(bx, fx + fw / 2 - cw / 2), bx + bw - cw)
            y = by
        else:                                          # too tall: trim top/bottom around the face
            cw, ch = bw, bw / want
            x = bx
            y = min(max(by, fy + fh / 2 + fh * 0.3 - ch / 2), by + bh - ch)
    else:
        # no clear webcam rectangle (cut-out cam): crop around the face
        cw = min(W, max(fw * 3.0, min(W * 0.22, fw * 8.0)))
        ch = cw * 672 / 1080
        if ch > H:
            ch, cw = H, H * 1080 / 672
        cx, cy = fx + fw / 2, fy + fh / 2 + fh * 0.3
        x = min(max(0, cx - cw / 2), W - cw)
        y = min(max(0, cy - ch / 2), H - ch)
    ev = lambda v: int(v) // 2 * 2
    box = (ev(x), ev(y), ev(cw), ev(ch))
    # real webcam = a room that barely moves; a game scene keeps moving / cutting between shots
    cam_m, frame_m = motion_profile(src, box), motion_profile(src)
    if cam_m and frame_m:
        med = lambda v: sorted(v)[len(v) // 2]
        if med(cam_m) > 1.3 * max(med(frame_m), 0.3):
            return None                               # that "face" was a game character, not a webcam
    global _LAST_FACE
    _LAST_FACE = (fx, fy, fw, fh)                     # the face itself (for the mouth check)
    return box[0], box[1], box[2], box[3], ev(W), ev(H)


def make_vertical(src, clip, cfg):
    """16:9 clip -> 1080x1920 short: blur bg, peak zoom/shake/flash/boom, captions, banner, music."""
    import re
    out = SHORTS / f"{clip['id']}_short.mp4"

    layout = cfg.get("layout", "meme")
    if layout == "meme":
        # clean meme-page look: the whole clip in the middle of a black screen, text above, subtitles below
        vf = "[0:v]scale=1080:-2,setsar=1,pad=1080:1920:0:(oh-ih)/2:black,fps=30[v1]"
        clip["_layout"], clip["_split"] = "meme", False
        log("  layout: meme (whole clip, black background)")
        cam = None
    elif "_cam" in clip:                                 # already found while scoring
        cam = clip["_cam"]
    else:
        cam = find_facecam(src) if layout == "split" else None
    if layout == "meme":
        pass
    elif cam:
        # streamer's face on top, gameplay underneath (reaction + moment at the same time)
        x, y, w, h, W, H = cam
        gw = int(H * 1080 / 1248) // 2 * 2
        gx = int((W - gw) / 2) // 2 * 2
        vf = (
            f"[0:v]split=2[fa][fb];"
            f"[fa]crop={w}:{h}:{x}:{y},scale=1080:672,setsar=1[top];"
            f"[fb]crop={gw}:{H}:{gx}:0,scale=1080:1248,setsar=1[bot];"
            f"[top][bot]vstack=inputs=2,fps=30[v1]"
        )
        log("  layout: split screen (face-cam found)")
    else:
        vf = (
            "[0:v]scale=-2:1920,crop=1080:1920,boxblur=24:6,eq=brightness=-0.08[bg];"
            "[0:v]scale=1080:-2[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2,fps=30[v1]"
        )
        log("  layout: blur (no face-cam found)")
    if layout != "meme":
        clip["_split"] = bool(cam)
    last_v = "[v1]"

    if cfg.get("effects", False) and clip.get("_payoff") is not None:
        peaks = [clip["_payoff"]]                  # punch cut already found the payoff
    else:
        peaks = find_peaks(src, cfg.get("max_booms", 3)) if cfg.get("effects", False) else []
    peak = peaks[0] if peaks else None
    if peak is not None:
        T = f"{peak:.2f}"
        # punch-in zoom on every big moment (eases back out), shake on the biggest one
        z = "1" + "".join(f"+if(between(it,{q:.2f},{q:.2f}+0.7),0.25*(1-(it-{q:.2f})/0.7),0)" for q in peaks)
        shake = f"if(between(it,{T},{T}+0.4),18*sin(it*95),0)"
        vf += (
            f";{last_v}zoompan=z='{z}':d=1:s=1080x1920:fps=30"
            f":x='iw/2-(iw/zoom/2)+{shake}':y='ih/2-(ih/zoom/2)+{shake}'[vz];"
            f"[vz]drawbox=x=0:y=0:w=iw:h=ih:color=white@0.55:t=fill"
            f":enable='between(t,{T},{T}+0.08)'[vfx]"
        )
        last_v = "[vfx]"

    ass = make_captions(src, clip, cfg)
    if ass:
        vf += f";{last_v}ass='{ass}':fontsdir='{FONTS}'[vcap]"
        last_v = "[vcap]"

    hook_png = None
    if "_hook" not in clip:
        ai = ai_meme_caption(src, clip, cfg)
        if ai:
            clip["_hook"], clip["_title_text"] = ai
            try:
                hook_png, (pw, ph) = render_hook_png(ai[0], SHORTS / f"{clip['id']}_hook.png")
            except Exception as e:
                log(f"  (couldn't draw the AI caption: {e})")
                hook_png = None
    top = build_top_ass(clip, SHORTS / f"{clip['id']}_top.ass", split=clip.get("_split", False),
                        hook=not hook_png, meme=clip.get("_layout") == "meme")
    vf += f";{last_v}ass='{top}':fontsdir='{FONTS}'[vtop]"
    last_v = "[vtop]"

    cmd = [ffmpeg_path(), "-y", "-loglevel", "error", "-i", str(src)]
    audio_parts = ["[0:a]"]
    n_in = 1

    music = pick_music(src) if cfg.get("music", False) else None   # off by default: the streamer's voice is the content
    if music:
        vol = cfg.get("music_volume", 0.10)
        dur = track_duration(music) or 0
        offset = random.randint(0, max(0, int(dur) - 60))  # random start so shorts don't all sound the same
        cmd += ["-stream_loop", "-1", "-ss", str(offset), "-i", str(music)]
        # duck the music whenever the streamer talks (sidechain on the clip audio)
        vf += (
            f";[0:a]asplit=2[voice][sc]"
            f";[{n_in}:a]volume={vol}[mraw]"
            f";[mraw][sc]sidechaincompress=threshold=0.03:ratio=6:attack=10:release=350[m]"
        )
        audio_parts[0] = "[voice]"
        audio_parts.append("[m]")
        n_in += 1

    if hook_png:                               # the AI meme caption, on the face-cam/game line (or top)
        cmd += ["-loop", "1", "-i", str(hook_png)]
        if clip.get("_layout") == "meme":
            hy = max(40, int(636 - ph))                  # just above the video
        else:
            hy = int(672 - ph / 2) if clip.get("_split") else 150
        vf += f";{last_v}[{n_in}:v]overlay=(W-w)/2:{hy}:shortest=1[vhook]"
        last_v = "[vhook]"
        n_in += 1

    for k, q in enumerate(peaks):              # a bass "boom" on each big moment
        ms = int(q * 1000)
        cmd += ["-f", "lavfi", "-i",
                "aevalsrc='0.9*sin(2*PI*55*t)*exp(-5*t)+0.35*(random(0)*2-1)*exp(-18*t)'"
                ":d=1:s=44100"]
        vf += f";[{n_in}:a]adelay={ms}|{ms},volume=1.4[boom{k}]"
        audio_parts.append(f"[boom{k}]")
        n_in += 1

    if len(audio_parts) > 1:
        vf += (
            f";{''.join(audio_parts)}amix=inputs={len(audio_parts)}"
            ":duration=first:dropout_transition=0:normalize=0[aout]"
        )
        maps = ["-map", last_v, "-map", "[aout]"]
    else:
        maps = ["-map", last_v, "-map", "0:a?"]

    cmd += [
        "-filter_complex", vf, *maps,
        "-c:v", "libx264", "-preset", "fast", "-crf", "20",
        "-c:a", "aac", "-b:a", "160k", "-shortest",
        str(out),
    ]
    try:
        subprocess.run(cmd, check=True, timeout=900)
    finally:
        for f in (top, ass, hook_png):
            if f:
                Path(f).unlink(missing_ok=True)   # temp files, not needed after render
    return out


# ---------------- AI meme captions (free, GitHub Models) ----------------

AI_URL = "https://models.github.ai/inference/chat/completions"
AI_STYLE = """You write the on-screen caption for viral Twitch streamer clips (any game or IRL) on Instagram Reels / YouTube Shorts.
Style = meme clip pages: a short POV or relatable joke ABOUT what happens, not a plain description.
Examples of the vibe:
- "Pov: Bro After 22 Hours Non-Stop."
- "Pov: Gold Digger.. GTA 6"
- "They didn't let me press it..? 😭"
- "Speed when the cops pull up ☠️"
- "Wtf bruh what is this..? 😭"
Rules: 3-10 words, sentence case, 1-2 emojis from 😭 💀 ☠️ 😂 🔥 🌽 🤣 😳 at the end, no hashtags,
no quotes around it, nothing hateful, no slurs, swear words censored (f***). Use the streamer's name only
if it makes the joke better. Base it on what you SEE in the frames and what the streamer SAYS.
Reply with JSON only: {"hook": "...", "title": "..."} where title is a YouTube title (max 70 chars)
that starts with the hook and naturally includes the streamer name (and the game if it helps)."""


def frames_b64(src, times, width=640):
    """A few still frames from the clip as small JPEGs (for the AI to look at)."""
    import base64, tempfile, shutil
    out, tmp = [], Path(tempfile.mkdtemp())
    try:
        for k, t in enumerate(times):
            jpg = tmp / f"f{k}.jpg"
            subprocess.run([ffmpeg_path(), "-v", "error", "-y", "-ss", f"{max(0.0, t):.2f}", "-i", str(src),
                            "-frames:v", "1", "-vf", f"scale={width}:-2", "-q:v", "5", str(jpg)], timeout=60)
            if jpg.exists():
                out.append(base64.b64encode(jpg.read_bytes()).decode())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return out


_HISTORY = {}


def ai_budget_ok(cfg, key="ai_calls", limit=None):
    """GitHub's free AI has daily limits (~150/day small models, ~50/day big ones); stay under them."""
    now = datetime.now(timezone.utc)
    calls = [t for t in _HISTORY.get(key, []) if now - datetime.fromisoformat(t) < timedelta(hours=24)]
    _HISTORY[key] = calls
    return len(calls) < (limit if limit is not None else cfg.get("ai_daily_limit", 120))


def ai_json(system, info, images, cfg, temperature=0.7, smart=False):
    """Ask GitHub's free AI and get a JSON answer back. smart=True tries the bigger model first
    (better at getting jokes, fewer free uses a day), then falls back to the small one."""
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        raise RuntimeError("no GITHUB_TOKEN")
    if not ai_budget_ok(cfg):
        raise RuntimeError("daily free AI limit reached - using normal scoring until it resets")
    _HISTORY.setdefault("ai_calls", []).append(datetime.now(timezone.utc).isoformat())
    big = cfg.get("ai_judge_model", "openai/gpt-4.1")
    use_big = smart and ai_budget_ok(cfg, "ai_big_calls", cfg.get("ai_big_daily_limit", 40))
    content = [{"type": "text", "text": info}] + [
        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b}", "detail": "low"}} for b in images]
    txt, last = None, ""
    small = cfg.get("ai_model", "openai/gpt-4o-mini")
    tries = ([(big, content)] if use_big else []) + [(small, content), ("openai/gpt-4.1-mini", content),
                                                      (small, [content[0]])]
    for model, msg in tries:
        if model == big and use_big:
            _HISTORY.setdefault("ai_big_calls", []).append(datetime.now(timezone.utc).isoformat())
        body = {"model": model, "temperature": temperature,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": msg}]}
        r = requests.post(AI_URL, json=body, timeout=60, headers={
            "Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json"})
        try:
            txt = r.json()["choices"][0]["message"]["content"]
            break
        except Exception:
            last = f"{model}: HTTP {r.status_code} {r.headers.get('content-type', '')} {r.text[:150]!r}"
    if txt is None:
        raise RuntimeError(last)
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        raise RuntimeError(f"no JSON in answer: {txt[:120]!r}")
    return json.loads(m.group(0))


RUN_STARTED = time.time()
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta"
_GEMINI_MODEL = []


def gemini_model(key, cfg):
    """Find a Gemini 'flash' model this key can use (names change over time, so ask Google)."""
    if cfg.get("gemini_model"):
        return cfg["gemini_model"]
    if _GEMINI_MODEL:
        return _GEMINI_MODEL[0]
    r = requests.get(f"{GEMINI_URL}/models", params={"key": key, "pageSize": 200}, timeout=30)
    try:
        listed = r.json().get("models", [])
    except Exception:
        listed = []
    names = [m["name"].split("/")[-1] for m in listed
             if "generateContent" in m.get("supportedGenerationMethods", [])]
    if not names:
        log(f"  (Gemini model list failed: HTTP {r.status_code} {r.text[:160]!r} - trying known names)")
        _GEMINI_MODEL.append(cfg.get("gemini_fallback_model", "gemini-2.5-flash"))
        return _GEMINI_MODEL[0]
    flash = [n for n in names if "flash" in n and not any(x in n for x in ("lite", "image", "tts", "live",
                                                                             "audio", "thinking", "exp"))]
    if not flash:
        flash = [n for n in names if "flash" in n]
    if not flash:
        raise RuntimeError("no Gemini flash model found for this key")
    def ver(n):
        m = re.search(r"gemini-(\d+(?:\.\d+)?)", n)
        return (float(m.group(1)) if m else 0, "preview" not in n, "latest" in n)
    ranked = sorted(set(flash), key=ver, reverse=True)
    # backups for when the newest one is overloaded (503) or slow: older flash, then flash-lite
    lite = sorted({n for n in names if "flash-lite" in n and not any(x in n for x in ("image", "tts", "live", "audio"))},
                  key=ver, reverse=True)
    stable = [n for n in ranked if "preview" not in n]
    oldest = stable[-1:] if stable and stable[-1] not in ranked[:3] else []   # older models are often less busy
    _GEMINI_MODEL.extend(ranked[:3] + oldest + lite[:1])
    log(f"  Gemini model: {_GEMINI_MODEL[0]} (backups: {', '.join(_GEMINI_MODEL[1:]) or 'none'})")
    return _GEMINI_MODEL[0]


def gemini_judge(raw, info, cfg):
    """Gemini actually WATCHES the clip with sound. Returns the judge's JSON dict, or raises."""
    import base64, tempfile
    key = os.environ.get("GEMINI_API_KEY")
    if not key or not cfg.get("gemini_judge", True):
        raise RuntimeError("no GEMINI_API_KEY")
    if not ai_budget_ok(cfg, "gemini_calls", cfg.get("gemini_daily_limit", 200)):
        raise RuntimeError("Gemini daily limit reached")
    if time.time() < _HISTORY.get("gemini_pause_until", 0):
        raise RuntimeError("Gemini rate-limited, cooling down")
    small = Path(tempfile.mkdtemp()) / "judge.mp4"
    subprocess.run([ffmpeg_path(), "-v", "error", "-y", "-i", str(raw), "-vf", "scale=-2:360,fps=15",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "32", "-c:a", "aac", "-b:a", "64k",
                    "-ac", "1", str(small)], timeout=180)
    data = small.read_bytes()
    if len(data) > 15 * 1024 * 1024:
        raise RuntimeError(f"clip too big for Gemini ({len(data) // 1048576}MB)")
    model = gemini_model(key, cfg)
    _HISTORY.setdefault("gemini_calls", []).append(datetime.now(timezone.utc).isoformat())
    body = {
        "system_instruction": {"parts": [{"text": AI_JUDGE_VIDEO}]},
        "contents": [{"role": "user", "parts": [
            {"inline_data": {"mime_type": "video/mp4", "data": base64.b64encode(data).decode()}},
            {"text": info}]}],
        "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"}}
    tries = [model] + [m for m in _GEMINI_MODEL if m != model]
    r, err = None, ""
    for k, name in enumerate(tries):
        try:
            r = requests.post(f"{GEMINI_URL}/models/{name}:generateContent", params={"key": key},
                              json=body, timeout=cfg.get("gemini_timeout", 90))
        except requests.RequestException as e:
            r, err = None, f"{name}: {str(e)[:80]}"
            continue
        if r.status_code in (429, 500, 502, 503, 504) or (r.status_code == 404 and k + 1 < len(tries)):
            err = f"{name}: HTTP {r.status_code}"
            continue
        if k and name in _GEMINI_MODEL:            # a backup worked - use it first from now on
            _GEMINI_MODEL.remove(name)
            _GEMINI_MODEL.insert(0, name)
            log(f"  (Gemini {tries[0]} was busy, switched to {name})")
        break
    if r is None or r.status_code in (500, 502, 503, 504):
        _HISTORY["gemini_pause_until"] = time.time() + 900   # don't burn the run's 40 minutes waiting
        raise RuntimeError(f"Gemini busy on every model ({err}) - skipping it for 15 min")
    if r.status_code == 429:
        _HISTORY["gemini_pause_until"] = time.time() + 3600
        raise RuntimeError("Gemini free limit hit (429) - pausing it for an hour")
    try:
        txt = "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])
    except Exception:
        raise RuntimeError(f"Gemini HTTP {r.status_code} {r.text[:150]!r}")
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        raise RuntimeError(f"no JSON from Gemini: {txt[:120]!r}")
    return json.loads(m.group(0))


AI_JUDGE_VIDEO = """You judge Twitch stream clips for a meme clip page (YouTube Shorts / Instagram Reels).
You get the whole clip as a VIDEO WITH SOUND, plus some notes. Watch AND listen: tone of voice,
yelling, timing, laughter, what happens on screen. Video time = clip seconds.
Score honestly, most clips are NOT funny:
- funny (0-10): would a random person scrolling actually laugh OUT LOUD? Funny = a clear setup and a
  punchline you get in one watch: something absurd/unexpected, a fail, karma, a perfect one-liner, a huge
  genuine reaction, great comedic timing. NOT funny (score 0-3) = normal gameplay, cutscenes, talking or
  ranting to chat, reading donations, menus, loading, the streamer just watching, low energy, inside jokes,
  anything that needs you to know the stream or the streamer's lore. Mildly amusing = 4-5, not more.
  Only give 7+ if you'd send it to a friend.
- standalone (0-10): does it make sense with zero context about the stream?
- start / end (seconds): where the funny part BEGINS (the setup a viewer needs, as late as possible)
  and where it is FULLY over (punchline + the reaction finished, never cut a laugh or a sentence).
Reply with JSON only: {"funny": n, "standalone": n, "start": s, "end": s, "why": "max 12 words"}"""


AI_JUDGE = """You judge Twitch stream clips for a meme clip page (YouTube Shorts / Instagram Reels).
You get 4 frames (in order, around the big moment) and what is said in the clip.
Score honestly, most clips are NOT funny:
- funny (0-10): would a random person scrolling actually laugh OUT LOUD? Funny = a clear setup and a
  punchline: something absurd/unexpected, a fail, karma, a perfect one-liner, a huge genuine reaction.
  NOT funny (0-3) = normal gameplay, cutscenes, talking to chat, menus, loading, the streamer just
  watching, low energy, inside jokes or lore. Mildly amusing = 4-5. Only 7+ if you'd send it to a friend.
- standalone (0-10): does it make sense with zero context about the stream?
- start / end (seconds): where the funny part BEGINS (the setup a viewer needs, as late as possible)
  and where it is FULLY over (punchline + the reaction finished). Use the frame times and the timed lines.
Reply with JSON only: {"funny": n, "standalone": n, "start": s, "end": s, "why": "max 12 words"}"""


def ai_judge(raw, clip, cfg):
    """The AI watches the moment and rates how funny it really is. Returns (funny, standalone, why) or None."""
    if not cfg.get("ai_judge", True) or not (os.environ.get("GITHUB_TOKEN") or os.environ.get("GEMINI_API_KEY")):
        return None
    dur = clip.get("_dur") or 30.0
    n = min(12, max(6, int(dur / 3)))
    times = [round(dur * (k + 0.5) / n, 1) for k in range(n)]
    images = frames_b64(raw, times, width=448)
    lines, cur = [], []
    for w in clip.get("_timed_words", []):               # everything heard, with times
        if cur and w[1] - cur[-1][2] > 0.6:
            lines.append(cur)
            cur = []
        cur.append(w)
    if cur:
        lines.append(cur)
    timed = "\n".join(f"[{ln[0][1]:.1f}-{ln[-1][2]:.1f}s] " + " ".join(x[0] for x in ln) for ln in lines)[:1500]
    said = clip.get("_said") or ""
    info = (f"Streamer: {clip.get('broadcaster_name')}\nTwitch clip title (written by a viewer): {clip.get('title', '')}\n"
            f"Clip length: {dur:.0f}s. Loudest moment at {clip.get('_peak_t') or 0:.1f}s.\n"
            + (f"Laughter detected at: {', '.join(f'{a:.1f}-{b:.1f}s' for a, b in clip.get('_laughs', []))}\n"
               if clip.get("_laughs") else "Laughter detected: none\n") +
            f"Frames are at these seconds, in order: {', '.join(str(t) for t in times)}\n"
            f"Streamer's own words: {said[:400] or '(nothing / silent)'}\n"
            f"Everything heard (incl. game characters), with times:\n{timed or '(nothing)'}")
    try:
        taste = _HISTORY.get("taste", [])
        yes = [t for t in taste if t["v"] == "yes"][-8:]
        no = [t for t in taste if t["v"] == "no"][-8:]
        if yes or no:
            fmt = lambda t: f"- {t.get('s', '')} ({t.get('g') or 'stream'}): {t.get('t', '')} | {t.get('why', '')}"
            info += ("\n\nThe page owner's taste (learn from it, judge like HIM):\n"
                     + ("He POSTED these (funny to him):\n" + "\n".join(map(fmt, yes)) + "\n" if yes else "")
                     + ("He SKIPPED these (not funny to him):\n" + "\n".join(map(fmt, no)) if no else ""))
        w0 = round((clip.get("_window") or (0.0,))[0], 1)
        cached = _HISTORY.get("judged", {}).get(clip.get("id", ""))
        d = cached["d"] if cached and cached.get("w0") == w0 else None
        if d is not None:
            log("  (AI already watched this one - reusing its verdict)")
        elif os.environ.get("GEMINI_API_KEY") and cfg.get("gemini_judge", True):
            try:
                d = gemini_judge(raw, info, cfg)
                log("  (judged by Gemini - watched the video with sound)")
            except Exception as e:
                log(f"  (Gemini failed, using GPT instead: {str(e)[:160]})")
        if d is None:
            d = ai_json(AI_JUDGE, info, images, cfg, temperature=0.2, smart=True)
        if not cached and clip.get("id"):
            judged = _HISTORY.setdefault("judged", {})
            judged[clip["id"]] = {"w0": w0, "d": {k: d.get(k) for k in ("funny", "standalone", "start", "end", "why")}}
            for old_id in list(judged)[:-300]:
                judged.pop(old_id, None)
        funny = max(0.0, min(10.0, float(d.get("funny", 0))))
        alone = max(0.0, min(10.0, float(d.get("standalone", 0))))
        try:
            a, b = float(d.get("start")), float(d.get("end"))
            if 0 <= a < b <= dur + 1 and b - a >= 3:
                clip["_bounds"] = (a, min(b, dur))
        except Exception:
            pass
        return funny, alone, str(d.get("why", ""))[:80]
    except Exception as e:
        log(f"  (AI judge failed: {str(e)[:200]})")
        return None


def ai_meme_caption(src, clip, cfg):
    """Ask a free AI model (GitHub Models) for a POV-style meme caption. Returns (hook, title) or None."""
    if not os.environ.get("GITHUB_TOKEN") or not cfg.get("ai_captions", True):
        return None
    rms = rms_profile(src)
    dur = len(rms) * 0.1 or 10
    peak = find_peak(src) or dur / 2
    images = frames_b64(src, [max(0.2, peak - 3), peak + 0.3, min(dur - 0.2, peak + 3)])
    said = (clip.get("_said") or "").strip() or "(nothing clear / mostly silent)"
    info = (f"Streamer: {clip.get('broadcaster_name')}\nGame/category: {clip.get('_game') or 'unknown'}\n"
            f"Twitch clip title: {clip.get('title', '')}\n"
            f"What the streamer says: {said[:600]}\nThe 3 frames are before / during / after the moment."
            + (f"\nWhy it's funny (from the judge): {clip['_ai'][2]}" if clip.get("_ai") else ""))
    try:
        data = ai_json(AI_STYLE, info, images, cfg, temperature=0.9)
        hook = clean_word(str(data.get("hook", "")).strip().strip('"'))
        title = clean_word(str(data.get("title", "")).strip().strip('"')) or hook
        if not 2 <= len(hook.split()) <= 14:
            return None
        log(f"  AI caption: {hook}")
        return hook, title[:100]
    except Exception as e:
        log(f"  (AI caption failed: {str(e)[:300]}; using the normal hook)")
        return None


def _is_emoji(ch):
    o = ord(ch)
    return o >= 0x2600 and not (0x3000 <= o <= 0x30FF) or o in (0x200D, 0xFE0F)


def render_hook_png(text, out_path, width=1000):
    """Draw the hook like meme pages do: white text, thick black outline, real colour emojis."""
    from PIL import Image, ImageDraw, ImageFont
    size = 78
    font = ImageFont.truetype(str(FONTS / "Anton-Regular.ttf"), size)
    emoji_font = None
    for p in ["/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf", "/usr/share/fonts/noto/NotoColorEmoji.ttf",
              "/System/Library/Fonts/Apple Color Emoji.ttc"]:
        if Path(p).exists():
            try:
                emoji_font = ImageFont.truetype(p, 109)
                break
            except Exception:
                pass
    # split into words; each word = list of (is_emoji, text) pieces
    words = []
    for w in text.split():
        pieces, cur, cur_e = [], "", None
        for ch in w:
            if ch in ("\ufe0f", "\u200d"):
                continue
            e = _is_emoji(ch)
            if cur and e != cur_e:
                pieces.append((cur_e, cur))
                cur = ""
            cur, cur_e = cur + ch, e
        if cur:
            pieces.append((cur_e, cur))
        words.append(pieces)
    space = font.getlength(" ")
    def piece_w(e, t):
        return size * 1.05 * len(t) if e else font.getlength(t)
    word_w = lambda pcs: sum(piece_w(e, t) for e, t in pcs)
    lines, cur, cur_w = [], [], 0
    for pcs in words:
        w = word_w(pcs)
        if cur and cur_w + space + w > width - 40:
            lines.append(cur)
            cur, cur_w = [], 0
        cur.append(pcs)
        cur_w += (space if cur_w else 0) + w
    if cur:
        lines.append(cur)
    line_h = int(size * 1.25)
    img = Image.new("RGBA", (width, line_h * len(lines) + 30), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    y = 10
    for ln in lines:
        total = sum(word_w(p) for p in ln) + space * (len(ln) - 1)
        x = (width - total) / 2
        for pcs in ln:
            for e, t in pcs:
                if e and emoji_font:
                    for ch in t:
                        g = Image.new("RGBA", (136, 128), (0, 0, 0, 0))
                        ImageDraw.Draw(g).text((0, 0), ch, font=emoji_font, embedded_color=True)
                        g = g.crop(g.getbbox() or (0, 0, 1, 1)).resize((int(size * 0.95), int(size * 0.95)))
                        img.alpha_composite(g, (int(x), int(y + size * 0.12)))
                        x += size * 1.05
                elif not e:
                    d.text((x, y), t, font=font, fill="white", stroke_width=7, stroke_fill="black")
                    x += font.getlength(t)
            x += space
        y += line_h
    img.save(out_path)
    return out_path, img.size


# ---------------- YouTube ----------------

def youtube_service():
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build

    token_file = BASE / "yt_token.json"
    if not token_file.exists() and os.environ.get("YT_TOKEN_JSON"):
        token_file.write_text(os.environ["YT_TOKEN_JSON"])   # from GitHub Secrets
    if not token_file.exists():
        sys.exit("yt_token.json missing — run: python3 auth_youtube.py")
    creds = Credentials.from_authorized_user_file(
        str(token_file), ["https://www.googleapis.com/auth/youtube.upload"]
    )
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        with open(token_file, "w") as f:
            f.write(creds.to_json())
    return build("youtube", "v3", credentials=creds)


TITLE_EMOJIS = ["💀", "😭", "🔥", "😂", "😳", "🤣", "😱", "", ""]   # "" = sometimes no emoji

KEYWORD_LINES = [
    "{streamer} playing {game} on stream",
    "{streamer} {game} funny moment",
    "{streamer} live on Twitch, {game}",
    "Best {game} moment from {streamer}'s stream",
]
KEYWORD_LINES_ANY = [
    "{streamer} funny moment on stream",
    "{streamer} live on Twitch",
    "Funniest moment from {streamer}'s stream",
    "{streamer} stream highlights",
]

COMMENT_HOOKS = [
    "Would you have survived this? 😂",
    "Rate this moment 1-10 👇",
    "Tag a friend who plays like this 💀",
    "What would you have done here? 👀",
    "Who's the funniest streamer right now? 👇",
    "Funniest part? Comment the timestamp 😭",
]

CREDIT_LINES = [
    "All credit to the streamer. Want a clip taken down? Comment and it'll be removed.",
    "Clip belongs to the streamer. Ask in the comments and it'll be taken down.",
    "Credit to the creator. Removal requests in the comments are honored.",
]


GAME_SHORT = {"grand theft auto vi": ("GTA 6", "#gta6"), "grand theft auto v": ("GTA 5", "#gta5"),
              "just chatting": ("", "#justchatting"), "irl": ("IRL", "#irl"),
              "minecraft": ("Minecraft", "#minecraft"), "fortnite": ("Fortnite", "#fortnite"),
              "call of duty: warzone": ("Warzone", "#warzone"), "ea sports fc 26": ("FC 26", "#fc26"),
              "nba 2k26": ("NBA 2K26", "#nba2k26"), "counter-strike": ("CS2", "#cs2")}


def game_labels(cfg, clip=None):
    """('GTA 6', '#gta6') from the clip's own game (or the configured one)."""
    name = (clip or {}).get("_game") or cfg.get("game_name", "")
    if name.lower() in GAME_SHORT:
        return GAME_SHORT[name.lower()]
    if name.endswith(" VI"):
        return "GTA 6", "#gta6"
    short = re.sub(r"[^A-Za-z0-9]", "", name)
    return name, ("#" + short.lower() if short else "#streamerclips")


# how people actually type these names when searching (Twitch display names have no spaces)
NICE_NAMES = {
    "kaicenat": "Kai Cenat", "caseoh_": "CaseOh", "stableronaldo": "Stable Ronaldo",
    "plaqueboymax": "Plaqueboymax", "yourragegaming": "YourRAGE", "agent00": "Agent 00",
    "moistcr1tikal": "penguinz0", "loltyler1": "Tyler1", "hasanabi": "HasanAbi",
}


def post_text(clip, cfg):
    """Shared pieces for YouTube + Instagram: title, keyword line, comment hook, tags."""
    raw_name = clip["broadcaster_name"]
    handle = re.sub(r"[^A-Za-z0-9_]", "", raw_name).lower()
    names = {**NICE_NAMES, **{k.lower(): v for k, v in cfg.get("streamer_names", {}).items()}}
    streamer = names.get(handle, raw_name)
    game, game_tag = game_labels(cfg, clip)
    _, text = pick_hook(clip)
    if streamer != raw_name:      # "KaiCenat was..." -> "Kai Cenat was..."
        text = re.sub(rf"\b{re.escape(raw_name.rstrip('_'))}_?\b", streamer, text, flags=re.IGNORECASE)
    emoji = "" if any(_is_emoji(ch) for ch in text) else random.choice(TITLE_EMOJIS)

    # searchable suffix: "| Kai Cenat GTA 6", without repeating what the hook already says
    has_name = streamer.lower() in text.lower() or raw_name.lower() in text.lower()
    has_game = not game or game.lower() in text.lower() or ("gta" in text.lower() and "GTA" in game)
    suffix = " ".join(x for x in ([] if has_name else [streamer]) + ([] if has_game else [game]) if x)
    title = f"{text} {emoji}".strip() + (f" | {suffix}" if suffix else "")
    if len(title) > 100:
        title = title[:97].rsplit(" ", 1)[0] + "..."

    return {
        "streamer": streamer, "handle": handle, "game": game, "game_tag": game_tag,
        "title": title, "text": text, "emoji": emoji,
        "keyword": random.choice(KEYWORD_LINES if game else KEYWORD_LINES_ANY).format(streamer=streamer, game=game),
        "comment": random.choice(COMMENT_HOOKS).format(game=game),
        "url": f"https://twitch.tv/{handle}" if handle else "https://twitch.tv",
        "clips_tag": (game_tag + "clips") if game else "#twitchclips",   # e.g. #gta6clips
    }


def yt_safe(text, limit):
    """YouTube refuses a title or description with < or > in it (Twitch titles often have "<3"),
    control characters, or too many bytes. Clean it so the upload goes through."""
    text = str(text or "").replace("<3", "\u2764\ufe0f").replace("<", "").replace(">", "")
    text = "".join(ch for ch in text if ch in "\n\t" or ord(ch) >= 32)
    while len(text.encode("utf-8")) > limit:
        text = text[:-1]
    return text.strip()


def yt_snippet(title, description, tags):
    clean_tags, total = [], 0
    for t in tags:
        t = yt_safe(t, 100).replace(",", " ").strip()
        if t and total + len(t) + 1 <= 450:
            clean_tags.append(t)
            total += len(t) + 1
    return {"title": yt_safe(title, 100) or "Funny stream moment #shorts",
            "description": yt_safe(description, 4900), "tags": clean_tags, "categoryId": "20"}


def yt_insert(yt, video_path, snippet, cfg):
    """Upload; if YouTube still rejects the text, try once more with a plain one."""
    from googleapiclient.http import MediaFileUpload
    from googleapiclient.errors import HttpError, ResumableUploadError
    status = {"privacyStatus": cfg.get("privacy", "public"), "selfDeclaredMadeForKids": False}
    for attempt in (0, 1):
        body = {"snippet": snippet, "status": status}
        media = MediaFileUpload(str(video_path), chunksize=-1, resumable=True)
        req = yt.videos().insert(part="snippet,status", body=body, media_body=media)
        try:
            resp = None
            while resp is None:
                _, resp = req.next_chunk()
            return resp["id"]
        except (HttpError, ResumableUploadError) as e:
            msg = str(e)
            if attempt or not re.search(r"invalid(Description|Title|Tags)", msg):
                raise
            log(f"  (YouTube rejected the text, retrying with a plain one: {msg[:160]})")
            plain = re.sub(r"[^\w\s#|!?.,'@:/-]", "", snippet["title"]).strip() or "Funny stream moment"
            snippet = {"title": plain[:100], "description": "All credit to the streamer. #shorts",
                       "tags": [], "categoryId": "20"}


def upload_short(yt, video_path, clip, cfg):

    t = post_text(clip, cfg)
    # first 3 hashtags show above the title on YouTube, so most important first
    tags = [t["game_tag"]] + ([f"#{t['handle']}"] if t["handle"] else []) + [t["clips_tag"], "#shorts"]
    tags.append(random.choice(["#gaming", "#twitch", "#funnymoments", "#streamer"]))
    description = (
        f"🔔 Subscribe to {cfg.get('channel_handle', '@clipnidia')} for new {t['streamer']} clips every day\n\n"
        f"{t['keyword']}\n{t['comment']}\n\n"
        f"🎥 Streamer: {t['streamer']} | {t['url']}\n"
        f"New streamer clips every day.\n\n"
        f"{' '.join(tags)}\n\n{random.choice(CREDIT_LINES)}"
    )
    g, st = t["game"].lower(), t["streamer"].lower()
    search_tags = [st, f"{st} funny moments", f"{st} clips", "twitch clips", "streamer funny moments",
                   "funny stream moments"] + ([f"{st} {g}", f"{g} funny moments", g] if g else [])

    return yt_insert(yt, video_path, yt_snippet(t["title"], description, search_tags), cfg)


# ---------------- Instagram Reels ----------------

IG_API = "https://graph.facebook.com/v27.0"
IG_UPLOAD = "https://rupload.facebook.com/ig-api-upload/v27.0"


SEXY_WORDS = ["strip club", "stripper", "strip", "lap dance", "lapdance", "naked", "nude", "sex", "gyatt",
              "hooker", "boob", "booty", "twerk", "onlyfans", "porn", "por*", "nsfw", "thirst", "brothel",
              "escort", "hoe", "freak", "lust", "gold digger", "bedroom"]


def instagram_safe(clip, cfg):
    """Instagram strikes accounts for nudity AND sexual scenes even when blurred, so anything
    with nudity or a sexual-sounding title/speech skips Instagram (it still goes to YouTube)."""
    if (clip.get("_nude") or 0) > cfg.get("ig_nudity_limit", 0.0):
        return False, "nudity in the clip"
    text = " ".join(str(clip.get(k) or "") for k in ("title", "_said", "_title_text")).lower()
    hit = next((w for w in SEXY_WORDS if re.search(rf"\b{re.escape(w)}", text)), None)
    if hit:
        return False, f'sexual word "{hit}"'
    return True, ""


def instagram_enabled(cfg):
    return cfg.get("instagram", True) and os.environ.get("IG_USER_ID") and os.environ.get("IG_ACCESS_TOKEN")


def post_reel(video_path, caption):
    """Upload a local video as an Instagram Reel (Facebook Login resumable upload). Returns media id."""
    import time
    ig_id, token = os.environ["IG_USER_ID"], os.environ["IG_ACCESS_TOKEN"]
    auth = {"Authorization": f"OAuth {token}"}

    # 1. create an upload container
    r = requests.post(f"{IG_API}/{ig_id}/media", headers=auth, timeout=60, data={
        "media_type": "REELS", "upload_type": "resumable",
        "caption": caption[:2200], "share_to_feed": "true",
    })
    r.raise_for_status()
    container = r.json()["id"]

    # 2. send the video file
    data = Path(video_path).read_bytes()
    r = requests.post(f"{IG_UPLOAD}/{container}", timeout=600, data=data,
                      headers={**auth, "offset": "0", "file_size": str(len(data))})
    r.raise_for_status()

    # 3. wait for Instagram to finish processing
    for _ in range(60):                       # up to ~10 minutes
        st = requests.get(f"{IG_API}/{container}", headers=auth, timeout=30,
                          params={"fields": "status_code,status"}).json()
        code = st.get("status_code")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram processing failed: {st.get('status')}")
        time.sleep(10)
    else:
        raise RuntimeError("Instagram processing timed out")

    # 4. publish
    r = requests.post(f"{IG_API}/{ig_id}/media_publish", headers=auth, timeout=60,
                      data={"creation_id": container})
    r.raise_for_status()
    return r.json()["id"]


def reel_caption(clip, cfg):
    t = post_text(clip, cfg)
    me = cfg.get("channel_handle", "@clipnidia")
    tags = " ".join(dict.fromkeys([t["game_tag"], t["clips_tag"]] + ([f"#{t['handle']}"] if t["handle"] else [])
                                  + ["#streamer", "#reels"]))
    return (
        f"{t['text']} {t['emoji']}".strip() + "\n"
        f"{t['keyword']} 🎮\n\n"
        f"{t['comment']}\n"
        f"Follow {me} for daily streamer clips\n\n"
        f"🎥 twitch.tv/{t['handle']}\n"
        f"All credit to the streamer. DM for removal.\n\n{tags}"
    )


# ---------------- Discord review (you tap ✅ / ❌, the bot posts the ✅ ones) ----------------

DISCORD_API = "https://discord.com/api/v10"
YES, NO = "✅", "❌"


def review_enabled(cfg):
    return cfg.get("review", True) and os.environ.get("DISCORD_BOT_TOKEN") and os.environ.get("DISCORD_CHANNEL_ID")


def _dc(method, path, **kw):
    """Call Discord's API as your bot (waits politely if Discord says 'slow down')."""
    import time
    headers = {"Authorization": f"Bot {os.environ['DISCORD_BOT_TOKEN']}"}
    for _ in range(4):
        r = requests.request(method, DISCORD_API + path, headers=headers, timeout=120, **kw)
        if r.status_code == 429:
            time.sleep(float(r.json().get("retry_after", 2)) + 0.5)
            continue
        return r
    return r


def _gh(method, url, **kw):
    """GitHub API with the run's own token (used to park finished shorts until you approve them)."""
    headers = {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"}
    headers.update(kw.pop("headers", {}))
    return requests.request(method, url, headers=headers, timeout=300, **kw)


def _queue_release():
    """A hidden 'review-queue' release on your repo where full-quality shorts wait for your tap."""
    repo = os.environ["GITHUB_REPOSITORY"]
    r = _gh("GET", f"https://api.github.com/repos/{repo}/releases/tags/review-queue")
    if r.status_code == 200:
        return r.json()
    r = _gh("POST", f"https://api.github.com/repos/{repo}/releases",
            json={"tag_name": "review-queue", "name": "Shorts waiting for review",
                  "body": "Parked by the bot until you approve them on Discord. Don't delete.", "prerelease": True})
    r.raise_for_status()
    return r.json()


def park_short(short, clip_id):
    rel = _queue_release()
    up = rel["upload_url"].split("{")[0]
    data = Path(short).read_bytes()
    r = _gh("POST", f"{up}?name={clip_id}.mp4", data=data, headers={"Content-Type": "video/mp4"})
    r.raise_for_status()
    return r.json()["id"]


def fetch_parked(asset_id, out):
    repo = os.environ["GITHUB_REPOSITORY"]
    r = _gh("GET", f"https://api.github.com/repos/{repo}/releases/assets/{asset_id}",
            headers={"Accept": "application/octet-stream"})
    r.raise_for_status()
    Path(out).write_bytes(r.content)
    return out


def unpark(asset_id):
    repo = os.environ["GITHUB_REPOSITORY"]
    try:
        _gh("DELETE", f"https://api.github.com/repos/{repo}/releases/assets/{asset_id}")
    except Exception:
        pass


def discord_preview(short, out, limit_mb=8.0):
    """A smaller copy that fits Discord's upload limit (the full-quality one is what gets posted)."""
    rms = rms_profile(short)
    dur = max(1.0, len(rms) * 0.1)
    kbps = int(limit_mb * 8 * 1024 / dur) - 96
    subprocess.run([ffmpeg_path(), "-y", "-loglevel", "error", "-i", str(short), "-vf", "scale=720:-2",
                    "-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{max(300, kbps)}k",
                    "-maxrate", f"{max(300, kbps)}k", "-bufsize", f"{max(600, kbps * 2)}k",
                    "-c:a", "aac", "-b:a", "96k", str(out)], check=True, timeout=300)
    return out


def send_for_review(short, clip, cfg):
    """Post the short in your Discord channel with ✅ ❌ under it. Returns the message id."""
    t = post_text(clip, cfg)
    ok_ig, why = instagram_safe(clip, cfg)
    ig = "YouTube + Instagram" if ok_ig else f"YouTube only ({why})"
    text = (f"**{t['title']}**\n{clip['broadcaster_name']} · {clip['view_count']:,} Twitch views · "
            f"score {clip.get('_score', '?')}\n"
            + (f"AI: funny {clip['_ai'][0]:.0f}/10 - {clip['_ai'][2]}\n" if clip.get("_ai") else "")
            + f"Would go to: {ig}\n"
            f"Tap {YES} to post it, {NO} to skip it.\n`id: {clip['id']}`")
    prev = discord_preview(short, Path(short).with_name(f"{clip['id']}_preview.mp4"))
    cid = os.environ["DISCORD_CHANNEL_ID"]
    with open(prev, "rb") as f:
        r = _dc("POST", f"/channels/{cid}/messages", data={"payload_json": json.dumps({"content": text})},
                files={"files[0]": (f"{clip['id']}.mp4", f, "video/mp4")})
    Path(prev).unlink(missing_ok=True)
    r.raise_for_status()
    mid = r.json()["id"]
    for e in (YES, NO):
        _dc("PUT", f"/channels/{cid}/messages/{mid}/reactions/{requests.utils.quote(e)}/@me")
    return mid


def review_answer(mid):
    """'yes', 'no', 'gone' (message deleted) or None (no tap yet)."""
    r = _dc("GET", f"/channels/{os.environ['DISCORD_CHANNEL_ID']}/messages/{mid}")
    if r.status_code == 404:
        return "gone"
    r.raise_for_status()
    votes = {x["emoji"].get("name"): x.get("count", 0) - (1 if x.get("me") else 0) for x in r.json().get("reactions", [])}
    if votes.get(NO, 0) > 0:
        return "no"
    if votes.get(YES, 0) > 0:
        return "yes"
    return None


def note_on_review(mid, extra):
    cid = os.environ["DISCORD_CHANNEL_ID"]
    r = _dc("GET", f"/channels/{cid}/messages/{mid}")
    if r.status_code == 200:
        _dc("PATCH", f"/channels/{cid}/messages/{mid}", json={"content": r.json().get("content", "") + "\n" + extra})


KEEP_FIELDS = ["id", "broadcaster_name", "broadcaster_id", "title", "view_count", "url", "_hook", "_title_text",
               "_nude", "_said", "_score", "_category", "_ai", "_game"]


# ---------------- Posting ----------------

def youtube_blocked(history, cfg):
    """Reason we can't upload right now (daily limit / pause), or None."""
    now = datetime.now(timezone.utc)
    until = history.get("yt_cooldown_until")
    if until and datetime.fromisoformat(until) > now:
        return f"YouTube's daily upload limit was hit - paused until {until[:16]} UTC"
    recent = [t for t in history.get("upload_times", []) if now - datetime.fromisoformat(t) < timedelta(hours=24)]
    cap = cfg.get("max_uploads_per_day", 10)
    if len(recent) >= cap:
        return f"already posted {len(recent)} shorts in the last 24h (limit {cap})"
    gap = cfg.get("min_hours_between_posts", 0)
    if gap and recent:
        last = max(datetime.fromisoformat(t) for t in recent)
        wait = last + timedelta(hours=gap)
        if wait > now:
            return f"last short went up less than {gap}h ago - next one after {wait.isoformat()[:16]} UTC"
    return None


def post_everywhere(yt, short, clip, cfg, history):
    """Upload to YouTube, then Instagram if it's clean. Returns True, or False if YouTube's limit hit."""
    try:
        vid = upload_short(yt, short, clip, cfg)
    except Exception as e:
        if "uploadLimitExceeded" in str(e) or "exceeded the number of videos" in str(e):
            pause = cfg.get("limit_pause_hours", 12)
            history["yt_cooldown_until"] = (datetime.now(timezone.utc) + timedelta(hours=pause)).isoformat()
            save_history(history)
            log(f"YouTube says the channel hit its daily upload limit - pausing uploads for {pause}h")
            return False
        raise
    log(f"uploaded: https://youtube.com/shorts/{vid}")
    clip["_yt"] = f"https://youtube.com/shorts/{vid}"
    remember_upload(history, vid, clip.get("_login") or clip.get("broadcaster_name", ""))
    history["upload_times"] = (history.get("upload_times", []) + [datetime.now(timezone.utc).isoformat()])[-60:]
    history["posted_clip_ids"].append(clip["id"])        # mark it NOW, so nothing can ever post it twice
    remember_moments(history, [clip])
    save_history(history)
    ok_ig, why = instagram_safe(clip, cfg)
    if instagram_enabled(cfg) and not ok_ig:
        log(f"instagram: skipped this one ({why}) - Instagram strikes sexual content even blurred")
    elif instagram_enabled(cfg):
        try:
            rid = post_reel(short, reel_caption(clip, cfg))
            log(f"instagram reel posted: {rid}")
        except Exception as e:                      # Instagram trouble never blocks YouTube
            detail = getattr(getattr(e, "response", None), "text", "")[:300]
            log(f"instagram failed: {e} {detail}")
    return True


def handle_reviews(history, cfg):
    """Post what you ✅'d, drop what you ❌'d, forget anything left untouched too long."""
    pending = history.setdefault("pending", {})
    if not pending:
        return
    yt, now = None, datetime.now(timezone.utc)
    for cid_, item in list(pending.items()):
        try:
            ans = review_answer(item["discord_id"])
        except Exception as e:
            log(f"  (couldn't read Discord for {cid_}: {str(e)[:80]})")
            continue
        age_h = (now - datetime.fromisoformat(item["sent"])).total_seconds() / 3600
        if ans in ("yes", "no") and not item.get("learned"):   # remember your taste for the AI judge
            cl = item["clip"]
            history.setdefault("taste", []).append({
                "v": ans, "t": (cl.get("_title_text") or cl.get("title") or "")[:90], "s": cl.get("broadcaster_name"),
                "g": cl.get("_game"), "why": ((cl.get("_ai") or [None, None, ""])[2] or "")[:80]})
            history["taste"] = history["taste"][-60:]
            item["learned"] = True
        if ans in ("no", "gone") or (ans is None and age_h > cfg.get("review_expire_hours", 36)):
            log(f"review: {'skipped' if ans == 'no' else 'expired'} {item['clip']['broadcaster_name']} - {item['clip']['title'][:40]}")
            history.setdefault("skipped_clip_ids", []).append(cid_)
            unpark(item["asset_id"])
            if ans != "gone":
                note_on_review(item["discord_id"], "❌ skipped" if ans == "no" else "⌛ expired")
            del pending[cid_]
            save_history(history)
            continue
        if ans != "yes":
            continue
        why = youtube_blocked(history, cfg)
        if why:
            log(f"review: approved {cid_} but {why} - will post it next run")
            continue
        try:
            yt = yt or youtube_service()
            short = fetch_parked(item["asset_id"], SHORTS / f"{cid_}_approved.mp4")
            clip = item["clip"]
            log(f"review: you approved {clip['broadcaster_name']} - {clip['title'][:40]}, posting")
            if not post_everywhere(yt, short, clip, cfg, history):
                continue
            note_on_review(item["discord_id"], f"✅ posted: {clip.get('_yt', '')}")
            unpark(item["asset_id"])
            del pending[cid_]
            save_history(history)
            Path(short).unlink(missing_ok=True)
        except Exception as e:
            log(f"review: ERROR posting {cid_}: {e}")
            if cid_ in history["posted_clip_ids"]:          # YouTube got it: never retry this one
                unpark(item["asset_id"])
                pending.pop(cid_, None)
                save_history(history)


# ---------------- Ranked compilations ("Top 5 CaseOh moments this week") ----------------

def moment_key(clip):
    """Same stream + roughly the same second = the same moment, even if two people clipped it."""
    vid, off = clip.get("video_id"), clip.get("vod_offset")
    if vid and off is not None:
        return f"{vid}:{int(off) // 30}"          # 30-second buckets
    return None


def already_used_moment(clip, used):
    key = moment_key(clip)
    if not key:
        return False
    vid, bucket = key.split(":")
    b = int(bucket)
    return any(f"{vid}:{x}" in used for x in (b - 1, b, b + 1))


def dedupe_moments(clips, history):
    """Drop clips of a moment we already posted, and extra clips of the same moment in this batch."""
    used = set(history.get("posted_moments", []))
    seen = {}
    for c in clips:
        key = moment_key(c)
        if key:
            seen[key] = seen.get(key, 0) + 1
    out = []
    for c in clips:
        if already_used_moment(c, used):
            continue
        key = moment_key(c)
        if key:
            used.add(key)
            c["_clipped_by"] = seen.get(key, 1)            # how many people clipped this same moment
        out.append(c)
    return out


def remember_moments(history, clips):
    keys = [k for k in (moment_key(c) for c in clips) if k]
    history["posted_moments"] = (history.get("posted_moments", []) + keys)[-2000:]


def channel_stats(cfg):
    """Views of the channel's latest Shorts, from its public feed: [(video id, title, published, views)]."""
    import xml.etree.ElementTree as ET
    cid = cfg.get("youtube_channel_id")
    if not cid:
        return []
    r = requests.get("https://www.youtube.com/feeds/videos.xml", params={"channel_id": cid}, timeout=30,
                     headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    ns = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015",
          "media": "http://search.yahoo.com/mrss/"}
    out = []
    for e in ET.fromstring(r.content).findall("a:entry", ns):
        vid = e.findtext("yt:videoId", "", ns)
        title = e.findtext("a:title", "", ns)
        pub = datetime.fromisoformat(e.findtext("a:published", "", ns).replace("Z", "+00:00"))
        st = e.find("media:group/media:community/media:statistics", ns)
        views = int(st.get("views", 0)) if st is not None else 0
        out.append((vid, title, pub, views))
    return out


def rank_streamers(cfg, history):
    """Order the streamers by how their Shorts are doing on OUR channel lately, best first.
    Every few posts one slot goes to someone else, so a new streamer can earn a spot."""
    pool = list(cfg.get("focus_streamers") or cfg.get("streamers", [])[:1])
    try:
        stats = channel_stats(cfg)
    except Exception as e:
        log(f"(couldn't read channel views: {str(e)[:120]} - using the list order)")
        return pool
    known = {u["id"]: u["who"] for u in history.get("uploads", [])}
    names = {login: [login.lower().rstrip("_"), nice_name(login, cfg).lower()] for login in pool}
    now = datetime.now(timezone.utc)
    days = cfg.get("results_days", 10)
    views = {login: [] for login in pool}
    for vid, title, pub, v in stats:
        age_h = (now - pub).total_seconds() / 3600
        if age_h < cfg.get("results_min_age_hours", 12) or age_h > days * 24:
            continue                                   # too new to judge, or too old to matter
        who = known.get(vid) or next((l for l, ns in names.items()
                                      if any(re.search(rf"\b{re.escape(n)}\b", title.lower()) for n in ns)), None)
        if who in views:
            views[who].append(v)
    avg = {l: (sum(v) / len(v)) for l, v in views.items() if v}
    tried = sorted(avg, key=lambda l: -avg[l])
    untried = [l for l in pool if l not in avg]
    order = tried + untried
    log("results last %d days: %s" % (days, ", ".join(f"{nice_name(l, cfg)} {avg[l]:.0f} avg ({len(views[l])})"
                                                       for l in tried) or "no data yet"))
    # every Nth post, let the next streamer in line go first (a test slot), so others can prove themselves
    every = cfg.get("test_slot_every", 4)
    others = [l for l in order if l != order[0]] if order else []
    if others and every and len(history.get("upload_times", [])) % every == every - 1:
        pick = others[history.get("focus_turn", 0) % len(others)]
        history["focus_turn"] = history.get("focus_turn", 0) + 1
        log(f"test slot: {nice_name(pick, cfg)} goes first this time")
        order = [pick] + [l for l in order if l != pick]
    return order


def remember_upload(history, vid, who):
    history["uploads"] = (history.get("uploads", []) + [{"id": vid, "who": who.lower(),
                          "at": datetime.now(timezone.utc).isoformat()}])[-200:]


def nice_name(login, cfg):
    names = {**NICE_NAMES, **{k.lower(): v for k, v in cfg.get("streamer_names", {}).items()}}
    return names.get(login.lower(), login.rstrip("_"))


def fetch_streamer_clips(cfg, token, login):
    """This streamer's most viewed clips from the last week (Twitch returns them most-viewed first)."""
    users = twitch_get(cfg, token, "users", {"login": login.lower()})
    if not users:
        log(f"  {login}: not found on Twitch")
        return []
    hours = cfg.get("compilation_lookback_hours", 168)
    started = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    clips = twitch_get(cfg, token, "clips", {"broadcaster_id": users[0]["id"], "started_at": started, "first": 100})
    max_len = cfg.get("max_clip_seconds", 60)
    lang = cfg.get("language", "en")
    clips = [c for c in clips
             if c.get("view_count", 0) >= cfg.get("compilation_min_views", 500)
             and 5 <= c.get("duration", 0) <= max_len
             and (not lang or c.get("language", "").startswith(lang))]
    now = datetime.now(timezone.utc)
    for c in clips:
        try:
            made = datetime.strptime(c["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            c["_vph"] = c["view_count"] / max(1.0, (now - made).total_seconds() / 3600)
        except Exception:
            pass
    clips.sort(key=lambda c: c.get("view_count", 0), reverse=True)
    return clips


def has_audio(path):
    r = subprocess.run([ffmpeg_path(), "-hide_banner", "-i", str(path)], capture_output=True, text=True)
    return "Audio:" in r.stderr


def banner_ass(text, out_path):
    """Title bar across the very top for the whole compilation."""
    text = text.replace("\\", "").replace("{", "(").replace("}", ")")
    out_path.write_text(
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 0\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, BackColour,"
        " Bold, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, BorderStyle\n"
        "Style: Banner,Anton,78,&H0000DFFF,&H80000000,&H80000000,-1,14,0,8,40,40,40,3\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Text\n"
        f"Dialogue: 0,0:00:00.00,9:59:59.00,Banner,{text}\n"
    )
    return out_path


def media_seconds(path):
    """Length of a video in seconds (0 if unknown)."""
    r = subprocess.run([ffmpeg_path(), "-hide_banner", "-i", str(path)], capture_output=True, text=True)
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else 0.0


def join_parts(parts, banner, out, part_seconds):
    """Stack the ranked parts one after another (each at most part_seconds), with the banner on top,
    a white flash + whoosh on every cut between parts."""
    cmd = [ffmpeg_path(), "-y", "-loglevel", "error"]
    for p in parts:
        cmd += ["-i", str(p)]
    fc, labels, starts, t = [], [], [], 0.0
    for i, p in enumerate(parts):
        length = min(part_seconds, media_seconds(p) or part_seconds)
        starts.append(t)
        t += length
        flash = ",drawbox=x=0:y=0:w=iw:h=ih:color=white@0.6:t=fill:enable='lt(t,0.07)'" if i else ""
        fc.append(f"[{i}:v]trim=0:{length:.2f},setpts=PTS-STARTPTS,scale=1080:1920,setsar=1,fps=30{flash}[v{i}]")
        if has_audio(p):
            fc.append(f"[{i}:a]atrim=0:{length:.2f},asetpts=PTS-STARTPTS,"
                      f"aresample=44100,aformat=channel_layouts=stereo[a{i}]")
        else:                                    # silent part: give it silence so the join still works
            fc.append(f"anullsrc=r=44100:cl=stereo,atrim=0:{length:.2f}[a{i}]")
        labels.append(f"[v{i}][a{i}]")
    fc.append("".join(labels) + f"concat=n={len(parts)}:v=1:a=1[vc][ac]")
    fc.append(f"[vc]ass='{banner}':fontsdir='{FONTS}'[v]")
    mix = ["[ac]"]
    for k, st in enumerate(starts[1:]):          # whoosh just before each new part
        ms = max(0, int((st - 0.18) * 1000))
        fc.append(f"anoisesrc=d=0.4:c=pink:a=0.6:r=44100,highpass=f=700,lowpass=f=5000,"
                  f"afade=t=in:d=0.2,afade=t=out:st=0.2:d=0.2,aformat=channel_layouts=stereo,"
                  f"adelay={ms}|{ms}[w{k}]")
        mix.append(f"[w{k}]")
    if len(mix) > 1:
        fc.append(f"{''.join(mix)}amix=inputs={len(mix)}:duration=first:dropout_transition=0:normalize=0[a]")
    else:
        fc.append("[ac]anull[a]")
    cmd += ["-filter_complex", ";".join(fc), "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-c:a", "aac", "-b:a", "160k",
            "-movflags", "+faststart", str(out)]
    subprocess.run(cmd, check=True, timeout=1200)
    log(f"  joined {len(parts)} parts: {t:.1f}s total")
    return out


def judge_candidates(cands, cfg, history):
    """Download + score each candidate: laughter, chat going crazy, the AI watching it, reactions.
    Returns [(clip, raw file)], funniest first."""
    scored = []
    for c in cands:
        if time.time() - RUN_STARTED > cfg.get("judge_hard_stop_minutes", 30) * 60:
            log("  stopping judging here to leave time to edit and upload")
            break
        try:
            log(f"judging: {c['title'][:50]} ({c['view_count']} views)")
            raw = download_clip(c, cfg)
            mode = cfg.get("nudity", "blur")
            nude = nudity_fraction(raw, cfg) if mode in ("blur", "skip") else 0.0
            c["_nude"] = nude
            if mode == "skip" and nude > 0.05:
                log(f"  skip (nudity in {nude:.0%} of clip)")
                history.setdefault("skipped_clip_ids", []).append(c["id"])
                raw.unlink(missing_ok=True)
                continue
            score, category = score_moment(raw, c, cfg)
            c["_chat"] = chat_laughs(c, cfg)
            chat = chat_spike_score(c["_chat"])
            clipped = min(c.get("_clipped_by", 1) - 1, 3)
            c["_score"] = round(score + cfg.get("chat_weight", 2.0) * chat + 1.5 * clipped, 1)
            c["_chat_score"] = chat
            if category == "boring" and chat >= 2.5 and not c.get("_ai"):
                category = "funny"                       # chat lost it even if our ears didn't catch it
            if not c.get("_ai") and category != "boring" and chat < cfg.get("no_ai_min_chat", 2.0):
                category = "boring"                      # no AI verdict and chat barely reacted: too risky
            c["_category"] = category
            log(f"  score {c['_score']} [{category}] chat {chat}, clipped by {clipped + 1} | {c.get('_why', '')[:200]}")
            scored.append((c, raw))
        except Exception as e:
            log(f"  skip {c['id']}: {e}")
    scored.sort(key=lambda x: -x[0]["_score"])
    return scored


def build_compilation(picked, name, cfg, history):
    """picked = [(clip, raw)], funniest first. Each part is cut to its funniest few seconds, gets a
    zoom + boom on the payoff and word-by-word captions; plays #N first, the funniest (#1) last.
    Returns (video path, clips used in play order)."""
    part_len = cfg.get("compilation_part_seconds", 9)
    part_cfg = {**cfg, "replay": False, "teaser": False, "effects": cfg.get("effects", True)}
    parts = []
    for clip, raw in reversed(picked):
        try:
            cut = punch_cut(raw, clip, part_cfg, part_len)
            clean = cut
            if cfg.get("nudity", "blur") == "blur" and clip.get("_nude", 0) > 0:
                try:
                    clean = censor_clip(cut, clip, part_cfg)
                except ImportError:
                    pass
            parts.append((clip, clean))
        except Exception as e:
            log(f"  skip part {clip['id']}: {e}")
    if len(parts) < cfg.get("compilation_min_parts", 3):
        return None, []
    total = len(parts)
    rendered = []
    for i, (clip, clean) in enumerate(parts):
        clip["_hook"] = f"#{total - i}"
        clip["_title_text"] = clip.get("title", "")
        rendered.append(make_vertical(clean, clip, part_cfg))
    title = f"TOP {total} {name.upper()} MOMENTS THIS WEEK"
    banner = banner_ass(title, SHORTS / "banner.ass")
    out = SHORTS / f"top{total}_{re.sub(r'[^a-z0-9]', '', name.lower())}_{datetime.now(timezone.utc):%Y%m%d%H%M}.mp4"
    try:
        join_parts(rendered, banner, out, part_len + 1)
    finally:
        banner.unlink(missing_ok=True)
        for p in rendered:
            Path(p).unlink(missing_ok=True)
    return out, [c for c, _ in parts]


def build_solo(clip, raw, cfg):
    """One moment as its own short Short (when there aren't enough funny ones for a top list)."""
    solo_cfg = {**cfg, "effects": cfg.get("effects", True), "punch_min_seconds": cfg.get("solo_min_seconds", 10)}
    cut = punch_cut(raw, clip, solo_cfg, cfg.get("solo_max_seconds", 30))
    clean = cut
    if cfg.get("nudity", "blur") == "blur" and clip.get("_nude", 0) > 0:
        try:
            clean = censor_clip(cut, clip, solo_cfg)
        except ImportError:
            pass
    return add_follow_card(make_vertical(clean, clip, solo_cfg), cfg, clip)


def add_follow_card(video, cfg, clip=None):
    """'FOLLOW FOR MORE' over the last couple of seconds, so people who liked it subscribe."""
    if not cfg.get("follow_card", True):
        return video
    dur = media_seconds(video) or 0
    if dur < 4:
        return video
    show = cfg.get("follow_card_seconds", 3.0)
    st = max(0.0, dur - show)
    name = nice_name((clip or {}).get("broadcaster_login") or (clip or {}).get("broadcaster_name", ""), cfg) if clip else ""
    clean = lambda x: x.replace(":", " ").replace("'", "")
    line2 = clean(f"NEW {name.upper()} CLIPS EVERY DAY" if name else "NEW CLIPS EVERY DAY")
    font = str(FONTS / "Anton-Regular.ttf")
    on_end = f"enable='gte(t,{st:.2f})'"
    # end card: big red SUBSCRIBE bar, like a subscribe button
    f = [f"drawbox=x=iw*0.08:y=ih*0.765:w=iw*0.84:h=ih*0.085:color=0xE62117@0.95:t=fill:{on_end}",
         f"drawtext=fontfile='{font}':text='SUBSCRIBE FOR MORE':fontsize=100:fontcolor=white:"
         f"borderw=4:bordercolor=black:x=(w-text_w)/2:y=h*0.773:{on_end}",
         f"drawtext=fontfile='{font}':text='{line2}':fontsize=58:fontcolor=0xFFE500:"
         f"borderw=5:bordercolor=black:x=(w-text_w)/2:y=h*0.858:{on_end}"]
    # early nudge: a small pill a couple of seconds in, gone before the punchline
    a, b = cfg.get("sub_nudge_start", 2.0), cfg.get("sub_nudge_end", 4.5)
    if cfg.get("sub_nudge", True) and dur > b + show + 2:
        on_early = f"enable='between(t,{a},{b})'"
        f += [f"drawbox=x=iw*0.22:y=ih*0.785:w=iw*0.56:h=ih*0.05:color=0xE62117@0.9:t=fill:{on_early}",
              f"drawtext=fontfile='{font}':text='{clean('SUBSCRIBE FOR DAILY ' + (name.upper() or 'CLIPS'))}':"
              f"fontsize=50:fontcolor=white:borderw=3:bordercolor=black:x=(w-text_w)/2:y=h*0.792:{on_early}"]
    out = Path(str(video).replace(".mp4", "_follow.mp4"))
    try:
        subprocess.run([ffmpeg_path(), "-y", "-loglevel", "error", "-i", str(video), "-vf", ",".join(f),
                        "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-c:a", "copy",
                        "-movflags", "+faststart", str(out)], check=True, timeout=600)
    except Exception as e:
        log(f"  (follow card failed, posting without it: {str(e)[:120]})")
        return video
    log(f"  subscribe nudge at {a}-{b}s + end card (last {show:.1f}s) added")
    return out


COMP_TITLES = [
    "Watch till #1 {e} | {name}",
    "{name} had the craziest week {e}",
    "{n} times {name} lost it {e}",
    "{name} moments that broke chat {e}",
    "Wait for #1... {e} | {name}",
    "{name}'s funniest moments this week {e}",
    "{name} can't be serious {e}",
    "Top {n} {name} moments this week {e}",
    "{name} did WHAT? {e}",
    "Chat couldn't handle these {e} | {name}",
]


def compilation_text(name, login, clips, cfg, history=None, record=False):
    n = len(clips)
    tag = "#" + re.sub(r"[^a-z0-9]", "", login.lower())
    emoji = random.choice(["😭", "💀", "😂", "🤣"])
    # a different title every time: the same "Top 3 X Moments" over and over looks like spam to YouTube and viewers
    used = (history or {}).get("title_picks", [])[-(len(COMP_TITLES) - 2):]
    fresh = [i for i in range(len(COMP_TITLES)) if i not in used] or list(range(len(COMP_TITLES)))
    pick = random.choice(fresh)
    if record and history is not None:
        history["title_picks"] = (history.get("title_picks", []) + [pick])[-30:]
    title = f"{COMP_TITLES[pick].format(name=name, n=n, e=emoji)} {tag} #shorts"
    if len(title) > 100:
        title = f"{COMP_TITLES[pick].format(name=name, n=n, e=emoji)} #shorts"[:100]
    # clips come in countdown order (#n first, #1 last), the same order they play in the video
    lines = [f"#{n - i} {(c.get('title') or '').strip()[:80]}" for i, c in enumerate(clips)]
    hashtags = [tag, "#shorts", f"{tag}clips", "#twitchclips", "#funnymoments"]
    return {
        "title": title,
        "tags": [name.lower(), f"{name.lower()} funny moments", f"{name.lower()} clips",
                 f"best of {name.lower()}", "twitch clips", "streamer funny moments"],
        "description": (
            f"🔔 Subscribe to {cfg.get('channel_handle', '@clipnidia')} for new {name} clips every day\n\n"
            f"The {n} funniest {name} moments from this week's streams, ranked.\n"
            f"Which one was the best? 👇\n\n"
            + "\n".join(lines) + "\n\n"
            f"🎥 Streamer: {name} | https://twitch.tv/{login.lower()}\n"
            f"New ranked {name} clips every day.\n\n{' '.join(hashtags)}\n\n{random.choice(CREDIT_LINES)}"
        ),
        "reel": (
            f"Top {n} {name} moments this week {emoji}\nWhich one was the best? 👇\n"
            f"Follow {cfg.get('channel_handle', '@clipnidia')} for daily {name} clips\n\n"
            f"🎥 twitch.tv/{login.lower()}\nAll credit to the streamer. DM for removal.\n\n"
            f"{tag} {tag}clips #streamer #reels"
        ),
    }


def upload_compilation(yt, video_path, text, cfg):
    return yt_insert(yt, video_path, yt_snippet(text["title"], text["description"], text["tags"]), cfg)


def run_compilation(cfg, history, dry_run):
    """One Short per run for the next focus streamer: a fast Top 3 of their funniest moments this week,
    or the single funniest moment on its own if only one or two are actually funny."""
    token = twitch_token(cfg)
    done = set(history["posted_clip_ids"]) | set(history.get("skipped_clip_ids", []))
    want = cfg.get("compilation_size", 3)
    need = cfg.get("compilation_min_parts", 3)
    # whoever's Shorts are doing best on the channel goes first; the rest follow by results
    order = rank_streamers(cfg, history)
    budget = cfg.get("judge_budget_minutes", 24) * 60
    for k, login in enumerate(order):
        if k and time.time() - RUN_STARTED > budget:
            log(f"out of time this run - {login} next time")
            break
        name = nice_name(login, cfg)
        clips = [c for c in fetch_streamer_clips(cfg, token, login) if c["id"] not in done]
        for c in clips:
            c["_login"] = login
        clips = dedupe_moments(clips, history)
        log(f"{name}: {len(clips)} fresh moments this week")
        if not clips:
            continue
        # most viewed + fastest growing + clipped by several people = where to look first
        clips.sort(key=lambda c: -(c.get("view_count", 0) + 24 * c.get("_vph", 0)) * (1 + 0.3 * (c.get("_clipped_by", 1) - 1)))
        n_cands = cfg.get("compilation_candidates", 7) if k == 0 else cfg.get("other_candidates", 5)
        scored = judge_candidates(clips[:n_cands], cfg, history)
        funny = [(c, raw) for c, raw in scored if c["_category"] != "boring"]
        for c, raw in scored:                     # the AI watched it and it isn't funny: don't look again
            if c["_category"] == "boring":
                if c.get("_ai"):
                    history.setdefault("skipped_clip_ids", []).append(c["id"])
                raw.unlink(missing_ok=True)
        log(f"{name}: {len(funny)} of {len(scored)} judged funny")
        video, used, solo = None, [], None
        strong = [(c, raw) for c, raw in funny
                  if c.get("_ai_funny", 0) >= cfg.get("compilation_min_funny", 7)
                  or (not c.get("_ai") and c.get("_chat_score", 0) >= cfg.get("no_ai_min_chat_top", 3.0))]
        if len(funny) >= need:
            log(f"{name}: {len(strong)} strong enough for a Top {want}")
        if len(strong) >= need:                   # a Top 3 only when all three are strong: no weak filler
            video, used = build_compilation(strong[:want], name, cfg, history)
            if video:
                video = add_follow_card(video, cfg, {"broadcaster_name": name})
        if not video and funny and cfg.get("solo_fallback", True):
            solo, raw = funny[0]
            video, used = build_solo(solo, raw, cfg), [solo]
        if not dry_run:
            save_history(history)
        if not video:
            log(f"{name}: nothing funny enough this run")
            continue
        if dry_run:
            log(f"dry run - built {'solo short' if solo else 'compilation'} at {video} ({media_seconds(video):.1f}s)")
            if not solo:
                log(f"  title: {compilation_text(name, login, used, cfg)['title']}")
            return
        yt = youtube_service()
        if solo:
            post_everywhere(yt, video, solo, cfg, history)
        else:
            text = compilation_text(name, login, used, cfg, history, record=True)
            try:
                vid = upload_compilation(yt, video, text, cfg)
            except Exception as e:
                if "uploadLimitExceeded" in str(e) or "exceeded the number of videos" in str(e):
                    pause = cfg.get("limit_pause_hours", 12)
                    history["yt_cooldown_until"] = (datetime.now(timezone.utc) + timedelta(hours=pause)).isoformat()
                    save_history(history)
                    log(f"YouTube says the channel hit its daily upload limit - pausing uploads for {pause}h")
                    return
                raise
            log(f"uploaded: https://youtube.com/shorts/{vid}")
            history["upload_times"] = (history.get("upload_times", []) + [datetime.now(timezone.utc).isoformat()])[-60:]
            remember_upload(history, vid, login)
            history["posted_clip_ids"] += [c["id"] for c in used]
            remember_moments(history, used)
            save_history(history)
            if instagram_enabled(cfg):
                unsafe = next((why for ok, why in (instagram_safe(c, cfg) for c in used) if not ok), None)
                if unsafe:
                    log(f"instagram: skipped ({unsafe})")
                else:
                    try:
                        log(f"instagram reel posted: {post_reel(video, text['reel'])}")
                    except Exception as e:
                        detail = getattr(getattr(e, "response", None), "text", "")[:300]
                        log(f"instagram failed: {e} {detail}")
        for c, _ in scored:
            for suffix in ("", "_cut", "_censored"):
                (DOWNLOADS / f"{c['id']}{suffix}.mp4").unlink(missing_ok=True)
        return
    log("no focus streamer has anything funny enough right now")


# ---------------- Main ----------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="build shorts but don't upload")
    args = ap.parse_args()

    cfg = load_config()
    history = load_history()
    global _HISTORY
    _HISTORY = history                              # so the AI can count its daily uses
    DOWNLOADS.mkdir(exist_ok=True)
    SHORTS.mkdir(exist_ok=True)

    log("=== run started ===")
    review = bool(review_enabled(cfg)) and not args.dry_run
    if review:
        log("review mode: shorts go to your Discord first; only the ones you ✅ get posted")
        handle_reviews(history, cfg)
        if len(history.get("pending", {})) >= cfg.get("max_waiting", 6):
            log(f"{len(history['pending'])} shorts already waiting for your tap on Discord - not making more yet")
            log("=== run finished ===")
            return
    elif not args.dry_run:
        why = youtube_blocked(history, cfg)
        if why:
            log(f"{why} - skipping this run (saves GitHub minutes)")
            return

    if cfg.get("mode") == "compilation" and not review:
        run_compilation(cfg, history, args.dry_run)
        log("=== run finished ===")
        return

    token = twitch_token(cfg)
    clips = fetch_clips(cfg, token)
    done = (set(history["posted_clip_ids"]) | set(history.get("skipped_clip_ids", []))
            | set(history.get("pending", {})))
    fallback = cfg.get("fallback_lookback_hours", 12)
    if not [c for c in clips if c["id"] not in done] and fallback > cfg.get("lookback_hours", 6):
        log(f"nothing fresh: looking back {fallback}h instead")
        clips = fetch_clips({**cfg, "lookback_hours": fallback}, token)
    log(f"found {len(clips)} candidate clips")

    new_clips = dedupe_moments([c for c in clips if c["id"] not in done], history)
    if len(new_clips) < len(clips):
        log(f"  skipping {len(clips) - len(new_clips)} already posted / skipped / waiting")
    max_uploads = cfg.get("review_per_run", 2) if review else cfg.get("max_uploads_per_run", 2)
    per_streamer = cfg.get("max_per_streamer", 1)

    # 1) shortlist from the top of the hierarchy (a couple per streamer so we can choose their best)
    shortlist, count = [], {}
    for c in new_clips:
        bid = c.get("broadcaster_id")
        if count.get(bid, 0) >= 2:
            continue
        shortlist.append(c)
        count[bid] = count.get(bid, 0) + 1
        if len(shortlist) >= cfg.get("candidates_per_run", 6):
            break
    if not shortlist:
        log("nothing new to post")
        log("=== run finished ===")
        return

    # 2) score each one: funny / achievement / boring
    scored = []
    for c in shortlist:
        try:
            raw = download_clip(c, cfg)
            mode = cfg.get("nudity", "blur")
            nude = nudity_fraction(raw, cfg) if mode in ("blur", "skip") else 0.0
            c["_nude"] = nude
            too_much = nude > 0.05 if mode == "skip" else nude >= cfg.get("nudity_skip_fraction", 1.01)
            if too_much:
                log(f"  skip (nudity in {nude:.0%} of clip) {c['broadcaster_name']} - {c['title'][:50]}")
                history.setdefault("skipped_clip_ids", []).append(c["id"])
                save_history(history)
                raw.unlink(missing_ok=True)
                continue
            c["_score"], c["_category"] = score_moment(raw, c, cfg)
            cam = "cam" if c.get("_cam") else "no cam"
            log(f"  score {c['_score']:>5} [{c['_category']}, {cam}] {c['broadcaster_name']} - {c['title'][:50]}")
            log(f"        ({c.get('_why', '')})")
            scored.append(c)
        except Exception as e:
            log(f"  skip {c['id']}: {e}")

    # 3) best moments first; boring ones only if nothing else
    scored.sort(key=lambda c: (c["_category"] == "boring", -c["_score"]))
    picked, used = [], {}
    for c in scored:
        bid = c.get("broadcaster_id")
        if used.get(bid, 0) >= per_streamer:
            continue
        if c["_category"] == "boring" and not cfg.get("allow_boring", False) and (picked or review or c.get("_ai")):
            continue                                # never post a clip the AI judged not funny (or bother you with it)
        picked.append(c)
        used[bid] = used.get(bid, 0) + 1
        if len(picked) >= max_uploads:
            break
    for c in scored:                               # delete downloads we didn't pick
        if c not in picked:
            (DOWNLOADS / f"{c['id']}.mp4").unlink(missing_ok=True)
            if (review or c.get("_ai")) and c["_category"] == "boring":
                history.setdefault("skipped_clip_ids", []).append(c["id"])   # don't re-check it every hour
    save_history(history)
    if not picked:
        log("nothing worth posting this run")
        log("=== run finished ===")
        return

    yt = None if (args.dry_run or review) else youtube_service()

    for clip in picked:
        try:
            log(f"processing: {clip['broadcaster_name']} — {clip['title']} ({clip['view_count']} views)")
            raw = download_clip(clip, cfg)
            tight = tighten_clip(raw, clip, cfg)
            clean = tight
            if cfg.get("nudity", "blur") == "blur":
                try:
                    clean = censor_clip(tight, clip, cfg)
                except ImportError:
                    pass                                  # tool missing: post as-is
            short = make_vertical(clean, clip, cfg)
            if args.dry_run:
                log(f"dry run — short built at {short}")
            elif review:
                pick_hook(clip)                            # lock in the hook/title shown on Discord
                asset = park_short(short, clip["id"])
                mid = send_for_review(short, clip, cfg)
                history.setdefault("pending", {})[clip["id"]] = {
                    "discord_id": mid, "asset_id": asset, "sent": datetime.now(timezone.utc).isoformat(),
                    "clip": {k: clip.get(k) for k in KEEP_FIELDS}}
                save_history(history)
                log(f"sent to Discord for review: {clip['broadcaster_name']} - {clip['title'][:40]}")
            else:
                if not post_everywhere(yt, short, clip, cfg, history):
                    break
            raw.unlink(missing_ok=True)  # keep disk clean, keep the short
            for f in {tight, clean} - {raw}:
                Path(f).unlink(missing_ok=True)
        except Exception as e:
            log(f"ERROR on clip {clip['id']}: {e}")

    log("=== run finished ===")


if __name__ == "__main__":
    main()
