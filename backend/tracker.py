import os
import io
import sys
import socket
import webbrowser
import re
import csv
import time
import copy
import json
import shutil
import functools
import queue
import errno
import contextlib
import configparser
import tempfile
import sqlite3
import base64
import hashlib
import signal
import atexit
import subprocess
import urllib.request
import urllib.error
import urllib.parse
import threading
from concurrent.futures import ThreadPoolExecutor
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
import difflib
import math
import glob
import gzip
from tinytag import TinyTag
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler
from flask import Flask, jsonify, request, send_from_directory, Response, stream_with_context

FROZEN          = getattr(sys, "frozen", False)
BUNDLE_DIR      = getattr(sys, "_MEIPASS", "")
BASE_DIR        = os.path.dirname(os.path.abspath(__file__))
REPO_DIR        = os.path.dirname(BASE_DIR)

def _pick_static_dir():
    """Bundled UI when frozen, freshly built UI when running from source."""
    for candidate in (
        os.path.join(BUNDLE_DIR, "static") if FROZEN else "",
        os.path.join(REPO_DIR, "frontend", "dist"),
        os.path.join(BASE_DIR, "static"),
    ):
        if candidate and os.path.exists(os.path.join(candidate, "index.html")):
            return candidate
    return os.path.join(BASE_DIR, "static")

def _pick_config_path():
    """A frozen binary cannot write next to itself, so config lives in ~/.config/vlt/vidvlt."""
    override = os.environ.get("VIDVLT_CONFIG")
    if override:
        return os.path.abspath(override)
    legacy = os.path.join(BASE_DIR, "config.json")
    if not FROZEN or os.path.exists(legacy):
        return legacy
    cfg_base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    user_cfg = os.path.join(cfg_base, "vlt", "vidvlt")
    new_path = os.path.join(user_cfg, "config.json")
    if not os.path.exists(new_path):
        for old_name in ("vidvlt", "channelvault"):
            old_dir = os.path.join(cfg_base, old_name)
            old_path = os.path.join(old_dir, "config.json")
            if os.path.exists(old_path):
                try:
                    os.makedirs(os.path.dirname(user_cfg), exist_ok=True)
                    if not os.path.exists(user_cfg):
                        os.replace(old_dir, user_cfg)
                    else:
                        os.replace(old_path, new_path)
                    return new_path
                except OSError:
                    return old_path
    os.makedirs(user_cfg, exist_ok=True)
    return new_path

STATIC_DIR      = _pick_static_dir()
CONFIG_PATH     = _pick_config_path()
USERSCRIPT_DIR  = os.path.join(BUNDLE_DIR, "userscript") if FROZEN else os.path.join(REPO_DIR, "userscript")
PORT            = int(os.environ.get("VIDVLT_PORT", "3360"))
# Release builds rewrite this line with the tag being built.
__version__     = "0.0.0-dev"
DEFAULT_WATCH   = os.path.join(os.path.expanduser("~"), "Downloads")
DEFAULT_DATA    = os.path.join(
    os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share"),
    "vlt",
    "vidvlt",
)
# Upload feed poll interval, hours. A feed holds a channel's 15 latest uploads,
# so a day between polls only misses uploads from a channel posting 15+ a day.
FEED_INTERVAL_DEFAULT = 6
FEED_INTERVAL_MIN     = 1
FEED_INTERVAL_MAX     = 168

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024   # JSON only; nothing here takes uploads


# YouTube ids are exactly 11 URL-safe characters. Refusing anything else at the
# router keeps values like ".." out of every os.path.join that uses a video_id.
from werkzeug.routing import BaseConverter as _BaseConverter

_VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")


class _VideoIdConverter(_BaseConverter):
    regex = r"[A-Za-z0-9_-]{11}"


app.url_map.converters["vid"] = _VideoIdConverter


def _valid_video_id(value):
    """The id itself when well-formed, else None."""
    if not isinstance(value, str):
        return None
    v = value.strip()
    return v if _VIDEO_ID_RE.fullmatch(v) else None


def _clean_err(e):
    """Exception or tool output as display text: control characters become spaces."""
    return re.sub(r"[\x00-\x1f\x7f]+", " ", str(e)).strip()


# Entries that aren't YouTube videos (Twitch VODs, Facebook clips, untagged local
# files) get a minted id in the same 11-char shape so every route keeps working.
# A YouTube id packs 64 bits into 11 chars, so its last char is always one of
# these 16; ending a minted id with "_" means it can never equal a real one.
_YT_LAST_CHARS = set("AEIMQUYcgkosw048")
# Untagged files are marked at import with a "local:<key>" comment tag.
_LOCAL_PREFIX  = "local:"


def _mint_id(key):
    digest = hashlib.sha1(key.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).decode()[:10] + "_"


def _entry_id(url):
    """(video_id, source) for a file's URL tag, or (None, None) if it names nothing.
    source is 'youtube', 'local', or the site's name ('twitch', 'facebook', ...)."""
    url = (url or "").strip()
    if not url:
        return None, None
    vid = _video_id_from_url(url)
    if vid:
        return vid, "youtube"
    if url.startswith(_LOCAL_PREFIX):
        key = url[len(_LOCAL_PREFIX):].strip()
        return (_mint_id(url), "local") if key else (None, None)
    m = re.match(r"https?://([^/?#]+)", url)
    if not m:
        return None, None
    host  = m.group(1).lower().split(":")[0]
    parts = [p for p in host.split(".") if p not in ("www", "m", "mobile")]
    # twitch.tv → twitch, www.facebook.com → facebook, clips.twitch.tv → twitch
    # bbc.co.uk → bbc, not co
    if len(parts) >= 3 and parts[-2] in ("co", "com", "net", "org", "ne", "or", "ac", "gov"):
        parts = parts[:-1]
    source = parts[-2] if len(parts) >= 2 else (parts[0] if parts else host)
    if source == "youtube" or source == "youtu":
        return None, None             # a YouTube URL we couldn't read an id from
    return _mint_id(url.split("#")[0]), source

# ---------------------------------------------------------------------------
# Origin lockdown
#
# This server binds to 127.0.0.1, but the browser is still an attack path: any
# website open in the same browser can script requests to localhost. Two rules
# close that off without needing a login:
#
#   1. Host header must name this machine. Blocks DNS rebinding, where a remote
#      hostname is pointed at 127.0.0.1 so a page on that origin can talk to us.
#   2. Every API request must carry a custom header, whatever the method. A
#      cross-origin page cannot attach one without a CORS preflight, and we never
#      grant CORS, so the preflight fails. It also cannot smuggle one through an
#      <img>, <iframe> or top-level navigation. The dashboard is same-origin and
#      sets it freely; the userscript uses GM_xmlhttpRequest, which is not bound
#      by CORS at all.
#
# The only header-free routes are the ones a browser must reach by URL alone:
# the SPA pages, its assets, the userscript file, media served into <img> and
# <video> tags (cross-origin pages cannot read those pixels or bytes), and the
# export downloads behind <a download>. Everything else is denied by default.
#
# No CORS headers are sent on purpose. The dashboard is served from this same
# origin in production, so none are needed.
# ---------------------------------------------------------------------------

_ALLOWED_HOSTS = {"localhost", "127.0.0.1", "[::1]"}
CSRF_HEADER    = "X-VidVlt"
# The profile a page was loaded in. A tab left open across a profile switch
# must not edit the new library with ids from the old one.
PROFILE_HEADER = "X-VidVlt-Profile"
# The header names from before the rename (ChannelVault): a userscript installed
# then keeps sending them until it updates itself to vidvlt.user.js.
LEGACY_CSRF_HEADER    = "X-ChannelVault"
LEGACY_PROFILE_HEADER = "X-ChannelVault-Profile"
# Writes that are fine from any tab: switching itself, quitting, and progress
# (pinned to its session's own library).
_PROFILE_FREE_ENDPOINTS = {"activate_profile", "shutdown_app", "watch_progress"}

# Flask endpoint names (the view function names) that may be fetched by URL
# alone. Keep this list short; add to it only for things loaded via src/href.
_PUBLIC_ENDPOINTS = {
    "spa_assets", "spa_icon", "serve_userscript",
    "serve_thumb", "serve_thumb_latest", "serve_artist_thumb",
    "serve_thumbnail_version", "import_thumb", "stream_video", "serve_artist_avatar_src",
    "export_json", "export_csv", "stream_audio_track",
    "preview_custom_profile_effect", "preview_custom_background", "agent_profile_effects",
}


def _host_only(host_header):
    host = (host_header or "").strip().lower()
    if host.startswith("["):                  # IPv6 literal, keep brackets
        return host.split("]")[0] + "]"
    return host.rsplit(":", 1)[0] if ":" in host else host


def _is_public_endpoint():
    ep = request.endpoint or ""
    if ep.startswith("spa"):
        return True
    if ep in ("list_playlists", "list_tags") and request.method == "GET" and _wants_html():
        return True                            # /playlists and /tags as pages, not as JSON
    return ep in _PUBLIC_ENDPOINTS


def _accepts_gzip():
    return "gzip" in request.headers.get("Accept-Encoding", "").lower()


@app.after_request
def _keep_to_self(resp):
    """What other sites may do with our answers, which the origin guard can't
    cover: the media routes are header-free by necessity.

    No frames: a hidden frame would make its own same-origin calls, header
    and all, and a page overlaid on it could steer clicks onto Remove or Quit.
    No embedding elsewhere: any site could otherwise try
    <video src="http://localhost:3360/stream/<id>"> and learn from whether it
    loads which videos, artists or files the library has. "same-site", not
    "same-origin", so the --dev UI on localhost:5173 still loads media."""
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    resp.headers["Cross-Origin-Resource-Policy"] = "same-site"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@app.after_request
def _shrink_json(resp):
    """Keep JSON answers off the wire when they can be.

    The page refetches its lists after most actions, and most of the time a
    given list did not change. A GET answer carries an ETag hashed from its
    body; the browser stores it (no-cache: store, but ask every time) and
    sends it back, and an unchanged list comes back as an empty 304 that
    fetch() hands the page as the stored body. A changed or first answer
    goes out gzipped: /videos takes it from megabytes to a fraction."""
    if (resp.direct_passthrough or resp.status_code != 200 or resp.mimetype != "application/json"
            or "Content-Encoding" in resp.headers):
        return resp
    data = resp.get_data()
    if request.method in ("GET", "HEAD"):
        # Weak: the gzipped and plain answers carry the same tag.
        resp.set_etag(hashlib.blake2b(data, digest_size=12).hexdigest(), weak=True)
        resp.headers["Cache-Control"] = "private, no-cache"
        resp.vary.add("Accept-Encoding")
        if request.if_none_match.contains_weak(resp.get_etag()[0]):
            resp.status_code = 304
            resp.set_data(b"")
            resp.headers.pop("Content-Type", None)
            return resp
    if len(data) < 1024 or not _accepts_gzip():
        return resp
    resp.set_data(gzip.compress(data, compresslevel=1))   # local link: speed over size
    resp.headers["Content-Encoding"] = "gzip"
    resp.vary.add("Accept-Encoding")
    return resp


@app.before_request
def _origin_guard():
    if _host_only(request.headers.get("Host")) not in _ALLOWED_HOSTS:
        return jsonify({"ok": False, "error": "forbidden host"}), 403
    # Not HEAD: Flask answers HEAD by running the GET handler, side effects and all.
    if request.method == "OPTIONS" or request.endpoint is None:
        return None                            # nothing to protect; let Flask 404/405
    if _is_public_endpoint():
        return None
    if not (request.headers.get(CSRF_HEADER) or request.headers.get(LEGACY_CSRF_HEADER)):
        return jsonify({"ok": False, "error": f"missing {CSRF_HEADER} header"}), 403
    # Every route reads its body as an object; an array or bare value would
    # crash the first body.get() with a 500.
    body = request.get_json(silent=True)
    if body is not None and not isinstance(body, dict):
        return jsonify({"ok": False, "error": "body must be a JSON object"}), 400
    page_profile = request.headers.get(PROFILE_HEADER) or request.headers.get(LEGACY_PROFILE_HEADER)
    if (page_profile and request.method not in ("GET", "HEAD")
            and request.endpoint not in _PROFILE_FREE_ENDPOINTS
            and page_profile != load_config()["active_profile"]):
        return jsonify({"ok": False, "error": "Another profile is active now; reload the page.",
                        "profile_switched": True}), 409
    return None

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

# A profile is a whole separate library: its own watch folder, media roots and
# data directory (so its own videos.db, thumbs, tags, playlists and stats).
# Everything else in the config (yt-dlp knobs) is shared by all profiles.
# load_config() flattens the active profile into the top level, so the rest of
# the code reads cfg["data_directory"] without knowing profiles exist.
PROFILE_KEYS = ("watch_directory", "data_directory", "media_roots")


# The config is read on every DB connection; parse it again only when the file
# changed. Writes go through os.replace, so a new version is a new inode.
_raw_config_cache = (None, None)   # (file key, parsed), swapped as one tuple

def _read_raw_config():
    global _raw_config_cache
    raw = {}
    try:
        st  = os.stat(CONFIG_PATH)
        key = (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    if key is not None:
        cached_key, cached = _raw_config_cache
        if cached_key == key:
            raw = copy.deepcopy(cached)
        else:
            with open(CONFIG_PATH) as f:
                raw = json.load(f)
            _raw_config_cache = (key, copy.deepcopy(raw))
    if not raw.get("profiles"):
        # Pre-profiles config: its library becomes the "Default" profile.
        default = {"id": "default", "name": "Default"}
        for k in PROFILE_KEYS:
            if k in raw:
                default[k] = raw.pop(k)
        raw["profiles"]       = [default]
        raw["active_profile"] = "default"
    return raw


_config_write_lock = threading.RLock()   # re-entrant: also held around read-modify-write

def _write_raw_config(raw):
    # Own temp name per write + a lock: two saves at once can't interleave
    # into one temp file and leave config.json half-written.
    global _raw_config_cache
    with _config_write_lock:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(CONFIG_PATH) or ".", suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(raw, f, indent=2)
        os.replace(tmp, CONFIG_PATH)
        # Cache what was just written. The temp file may reuse the inode of a
        # config replaced two writes ago, and mtimes are coarse, so an older
        # cache entry could otherwise match this file's key.
        st = os.stat(CONFIG_PATH)
        _raw_config_cache = ((st.st_ino, st.st_mtime_ns, st.st_size), copy.deepcopy(raw))


def _config_locked(fn):
    """Run a config read-modify-write handler under the config lock."""
    @functools.wraps(fn)
    def run(*a, **kw):
        with _config_write_lock:
            return fn(*a, **kw)
    return run


def _copy_db(src, dest):
    """Copy a live SQLite DB including what still sits in its -wal file
    (a plain file copy would drop recent, uncheckpointed changes)."""
    s, d = sqlite3.connect(src), sqlite3.connect(dest)
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()


# A long job (scan, backfill, organize) pins the profile it started in, so a
# switch mid-job can't send the rest of its writes into another library.
_job_profile = threading.local()


def _active_profile(raw):
    pinned = getattr(_job_profile, "id", None)
    want   = pinned or raw.get("active_profile")
    for p in raw["profiles"]:
        if p.get("id") == want:
            return p
    if pinned:
        # The job's library was deleted mid-run: stop rather than carry on in another.
        raise RuntimeError(f"profile {pinned!r} no longer exists")
    return raw["profiles"][0]


@contextlib.contextmanager
def _pinned_profile(profile_id=None):
    prev = getattr(_job_profile, "id", None)
    _job_profile.id = profile_id or load_config()["active_profile"]
    try:
        yield
    finally:
        _job_profile.id = prev


def _stream_in_profile(gen):
    """Run a streaming generator pinned to the profile active right now (when
    the request came in), not whichever is active as it's iterated."""
    pid = load_config()["active_profile"]
    def run():
        with _pinned_profile(pid):
            yield from gen
    return run()


def _profile_defaults(p):
    p.setdefault("watch_directory", DEFAULT_WATCH)
    p.setdefault("data_directory", DEFAULT_DATA)
    p.setdefault("media_roots", [])
    return p


# Artist ratings (Settings → Appearance): on or off as a whole (off, no
# stars, no borders, no rating sort, nothing to rate with), and the border
# color an artist's card takes from its rating. One color per band; a rating
# takes the band with the highest ``min`` at or below it, and one below the
# first band keeps the plain border, as an unrated artist always does. Shared
# by every profile, as the rest of the top level of config.json is.
MAX_RATING = 10
MAX_RATING_BANDS = 10
RATING_DEFAULT = {"enabled": True, "bands": [
    {"min": 1, "color": "#d9534f"},            # red
    {"min": 4, "color": "#f0ad4e"},            # orange: two stars
    {"min": 6, "color": "#e6c84a"},            # yellow: three
    {"min": 8, "color": "#5cb85c"},            # green: four
    {"min": 10, "color": "#d4af37"},           # gold: five
]}
_HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}")


def clean_rating_settings(value):
    """Rating settings from a request, as (value, None) or (None, error):
    {"enabled": bool, "bands": [{"min", "color"}]}, 1 to 10 bands, each
    ``min`` a whole number from 1 to 10, strictly increasing, each color
    ``#rrggbb`` (stored lowercase)."""
    if not isinstance(value, dict) or set(value) != {"enabled", "bands"}:
        return None, "rating must be { enabled: true or false, bands: [{ min, color }] }"
    if not isinstance(value["enabled"], bool):
        return None, "rating.enabled must be true or false"
    bands = value["bands"]
    if not isinstance(bands, list) or not 1 <= len(bands) <= MAX_RATING_BANDS:
        return None, f"rating.bands must be a list of 1 to {MAX_RATING_BANDS} bands"
    out = []
    for b in bands:
        if not isinstance(b, dict) or set(b) != {"min", "color"}:
            return None, "each band must be { min, color }"
        low, color = b["min"], b["color"]
        if not isinstance(low, int) or isinstance(low, bool) or not 1 <= low <= MAX_RATING:
            return None, f"a band's min must be a whole number from 1 to {MAX_RATING} (half stars: 4 is two stars)"
        if out and low <= out[-1]["min"]:
            return None, "the bands' min must go up, each above the one before"
        if not isinstance(color, str) or not _HEX_COLOR.fullmatch(color):
            return None, f"a band's color must be #rrggbb, not {str(color)[:20]!r}"
        out.append({"min": low, "color": color.lower()})
    return {"enabled": value["enabled"], "bands": out}, None


def rating_settings(saved):
    """The rating settings in use: config.json's, else the defaults (also
    for a hand-edited value that doesn't read)."""
    if saved is not None:
        clean, error = clean_rating_settings(saved)
        if error is None:
            return clean
    return {"enabled": RATING_DEFAULT["enabled"], "bands": [dict(b) for b in RATING_DEFAULT["bands"]]}


def load_config():
    raw  = _read_raw_config()
    prof = _profile_defaults(dict(_active_profile(raw)))
    cfg  = {k: v for k, v in raw.items() if k not in ("profiles", "active_profile")}
    for k in PROFILE_KEYS:
        cfg[k] = prof[k]
    cfg["active_profile"] = prof["id"]
    cfg["profile_name"]   = prof.get("name") or prof["id"]
    # yt-dlp knobs. Age-restricted videos need a signed-in cookie jar, and
    # YouTube's "n" challenge needs a JavaScript runtime, or the fetch dies with
    # "The page needs to be reloaded". Both are opt-in and empty by default.
    cfg.setdefault("ytdlp_cookies_from_browser", "")
    cfg.setdefault("ytdlp_js_runtime", "")
    # Upload feed: poll each linked channel's public RSS feed this often.
    cfg.setdefault("feed_enabled", True)
    cfg.setdefault("feed_interval_hours", FEED_INTERVAL_DEFAULT)
    cfg.setdefault("feed_shorts", False)
    cfg["rating"] = rating_settings(cfg.get("rating"))
    return cfg

def save_config(cfg):
    """Profile keys go to the active profile, the rest to the shared top level.
    Read and write under one lock so a concurrent save can't drop this one."""
    with _config_write_lock:
        raw  = _read_raw_config()
        prof = _active_profile(raw)
        for k, v in cfg.items():
            if k in PROFILE_KEYS:
                prof[k] = v
            elif k not in ("active_profile", "profile_name", "profiles"):
                raw[k] = v
        _write_raw_config(raw)

def get_db_path():
    return os.path.join(load_config()["data_directory"], "videos.db")

def get_artist_thumbs_dir():
    return os.path.join(load_config()["data_directory"], "artist_thumbs")

def ensure_data_dir(data_dir):
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(os.path.join(data_dir, "artist_thumbs"), exist_ok=True)

_INVALID_CHARS = re.compile(r'[/\\:*?"<>|\u29f8]')   # \u29f8 is the slash yt-dlp swaps in

def _norm_date(value):
    """A tag date as stored: "YYYY-MM-DD" when the day is known ("20210202",
    "2021-02-02T..."), else "YYYY". None when there's no year."""
    if value is None:
        return None
    s = str(value).strip()
    m = re.match(r"(\d{4})-?(\d{2})-?(\d{2})", s)
    if m and 1 <= int(m.group(2)) <= 12 and 1 <= int(m.group(3)) <= 31:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return s[:4] if s[:4].isdigit() else None


def _clean_name(name):
    """An artist/channel name as stored: outer whitespace (U+3000 too) gone, empty is None."""
    return str(name).strip() or None if name is not None else None

def _safe_dirname(name):
    """An artist name as one folder name. Never "", "." or ".." (those would
    land in the parent folder) and never over the 255-byte name limit."""
    safe = _INVALID_CHARS.sub("-", name or "").strip()
    if safe in ("", ".", ".."):
        return "_"
    raw = safe.encode("utf-8")
    if len(raw) > 240:
        safe = raw[:240].decode("utf-8", "ignore").strip() or "_"
    return safe

def _artist_names(channel):
    """Split a collab credit ("A, B") into individual artist names.

    A video's channel_name may credit multiple collaborating artists as a
    comma-separated list; each should get its own artist folder/thumbnail so
    the video surfaces under every collaborator.
    """
    if not channel:
        return []
    return [n.strip() for n in channel.split(",") if n.strip()]

# A scan and an edit can both reconcile; one at a time, or one run removes a
# stale copy the other is copying from.
_artist_sync_lock = threading.Lock()

def sync_artist_folders():
    with _artist_sync_lock:
        _sync_artist_folders()

def _sync_artist_folders():
    from collections import defaultdict
    cfg = load_config()
    artist_thumbs_dir = os.path.join(cfg["data_directory"], "artist_thumbs")
    thumbs_dir        = os.path.join(cfg["data_directory"], "thumbs")
    os.makedirs(artist_thumbs_dir, exist_ok=True)
    try:
        conn = get_conn()
        rows = conn.execute(
            """SELECT channel_name, video_id FROM downloaded_videos
               WHERE channel_name IS NOT NULL AND channel_name != ''
               ORDER BY downloaded_at ASC"""
        ).fetchall()
        conn.close()
        channels = defaultdict(list)
        for row in rows:
            for name in _artist_names(row["channel_name"]):
                channels[name].append(row["video_id"])

        # A collab thumb belongs to several artists, so copy it into each
        # artist folder rather than move; the source is removed afterwards.
        distributed = set()
        for name, video_ids in channels.items():
            safe = _safe_dirname(name)
            artist_dir = os.path.join(artist_thumbs_dir, safe)
            os.makedirs(artist_dir, exist_ok=True)
            for video_id in video_ids:
                for ext in (".jpg", ".jpeg", ".webp", ".png"):
                    src = os.path.join(thumbs_dir, f"{video_id}{ext}")
                    dest = os.path.join(artist_dir, f"{video_id}{ext}")
                    if os.path.exists(src):
                        if not os.path.exists(dest):
                            shutil.copy2(src, dest)
                        distributed.add(src)

        for src in distributed:
            try:
                os.remove(src)
            except OSError:
                pass

        # Prune orphaned artist folders: anything not backed by a current
        # (split) artist name. Catches old combined collab folders and artists
        # whose videos are all gone. A thumb in there may be the only copy
        # (a renamed channel's), so one whose video is still tracked moves to
        # that video's current artist folders before the folder goes.
        valid = {_safe_dirname(name) for name in channels}
        conn = get_conn()
        tracked_ids = {r[0] for r in conn.execute("SELECT video_id FROM downloaded_videos")}
        conn.close()
        homes = {}
        for name, video_ids in channels.items():
            for video_id in video_ids:
                homes.setdefault(video_id, []).append(os.path.join(artist_thumbs_dir, _safe_dirname(name)))
        if os.path.isdir(artist_thumbs_dir):
            for entry in os.listdir(artist_thumbs_dir):
                path = os.path.join(artist_thumbs_dir, entry)
                if not os.path.isdir(path) or entry in valid:
                    continue
                homeless = False
                for fname in os.listdir(path):
                    vid = os.path.splitext(fname)[0]
                    for home in homes.get(vid, []):
                        dest = os.path.join(home, fname)
                        if not os.path.exists(dest):
                            shutil.copy2(os.path.join(path, fname), dest)
                    # A tracked video with no artist right now (channel cleared)
                    # has nowhere else to keep its thumb: leave the folder be.
                    homeless = homeless or (vid not in homes and vid in tracked_ids)
                if homeless:
                    continue
                shutil.rmtree(path, ignore_errors=True)
                print(f"[artist_folders] Pruned orphan: {entry}")

        # A video's thumb left under an artist it's no longer credited to (a
        # collab split differently, a credit fixed) moves to its current
        # artists' folders.
        for name, video_ids in channels.items():
            artist_dir = os.path.join(artist_thumbs_dir, _safe_dirname(name))
            own = set(video_ids)
            for fname in os.listdir(artist_dir):
                vid, ext = os.path.splitext(fname)
                if vid in own or vid not in homes or ext.lower() not in (".jpg", ".jpeg", ".webp", ".png"):
                    continue
                stale = os.path.join(artist_dir, fname)
                # Two names can share a folder (A/B and A:B both become A-B):
                # then this file is also a current home, never stale.
                if any(os.path.realpath(h) == os.path.realpath(artist_dir) for h in homes[vid]):
                    continue
                for h in homes[vid]:
                    if not os.path.exists(os.path.join(h, fname)):
                        shutil.copy2(stale, os.path.join(h, fname))
                os.remove(stale)

        # Remove thumbs dir if now empty
        if os.path.isdir(thumbs_dir) and not os.listdir(thumbs_dir):
            os.rmdir(thumbs_dir)
            print("[artist_folders] Removed empty thumbs dir")
    except Exception as e:
        print(f"[artist_folders] {e}")

# ---------------------------------------------------------------------------
# Media path resolution
#
# file_path in the DB is whatever absolute path the file had when it was first
# tracked. Move the library (e.g. to /mnt/media) or open the same DB on another
# OS and those paths go stale. Instead of rewriting every row we resolve at read
# time against a list of "media roots": the literal path first, then the longest
# tail of the stored path that exists under a root, then a basename lookup.
# Roots may include both Windows and Linux paths; non-existent ones are skipped,
# so one config works on either machine.
# ---------------------------------------------------------------------------

_media_index      = None
_media_index_lock = threading.Lock()


def get_media_roots():
    """Configured roots plus the watch directory, in order, existing dirs only."""
    cfg   = load_config()
    roots = [str(r).strip() for r in (cfg.get("media_roots") or []) if str(r).strip()]
    wd    = cfg.get("watch_directory")
    if wd and wd not in roots:
        roots.append(wd)
    seen, out = set(), []
    for r in roots:
        if r not in seen and os.path.isdir(r):
            seen.add(r)
            out.append(r)
    return out


def clear_media_index():
    global _media_index
    with _media_index_lock:
        _media_index = None
    _resolve_cache.clear()


def _basename_index():
    """Lazy {filename: [full paths]} map across all roots; last-resort lookup.
    One name can sit in several places (a staging copy, two "intro.m4a")."""
    global _media_index
    with _media_index_lock:
        if _media_index is None:
            idx, seen = {}, set()
            for root in get_media_roots():
                for dirpath, _dirs, files in os.walk(root):
                    for f in files:
                        p = os.path.join(dirpath, f)
                        real = os.path.realpath(p)
                        if real not in seen:          # overlapping roots list a file once
                            seen.add(real)
                            idx.setdefault(f, []).append(p)
            _media_index = idx
        return _media_index


def _exists_norm(path):
    """Existing file matching path under any unicode normalization, else None."""
    for form in ("NFC", "NFD", "NFKC", "NFKD"):
        cand = unicodedata.normalize(form, path)
        if os.path.isfile(cand):
            return cand
    return None


def _split_components(path):
    # Split on both separators so a path stored on one OS resolves on the other.
    return [c for c in re.split(r"[\\/]+", path) if c not in ("", ".")]


# Recent resolutions of paths that weren't where stored. A list page or a data
# check resolves the same stale paths over and over, each costing a stat per
# tail x root x Unicode form. Short-lived, and dropped with the media index.
_resolve_cache = {}
_RESOLVE_TTL   = 10.0

def resolve_media_path(stored):
    """Map a stored (possibly stale / cross-OS / relative) path to a real file
    on this machine. Returns an existing absolute path, or None."""
    if not stored:
        return None
    if os.path.isfile(stored):
        return stored
    key    = (load_config()["active_profile"], stored)   # roots differ per profile
    cached = _resolve_cache.get(key)
    if cached and time.monotonic() - cached[0] < _RESOLVE_TTL \
            and (cached[1] is None or os.path.isfile(cached[1])):
        return cached[1]
    hit = _resolve_uncached(stored)
    if len(_resolve_cache) > 20000:
        _resolve_cache.clear()
    _resolve_cache[key] = (time.monotonic(), hit)
    return hit

def _resolve_uncached(stored):
    hit = _exists_norm(stored)
    if hit:
        return hit
    comps = _split_components(stored)
    if not comps:
        return None
    roots = get_media_roots()
    # Longest matching tail: handles a moved library whose folder layout is kept
    # (e.g. <old>/Chan/vid.mp4 → <root>/Chan/vid.mp4).
    for root in roots:
        for i in range(len(comps)):
            hit = _exists_norm(os.path.join(root, *comps[i:]))
            if hit:
                return hit
    # Last resort: the file was reorganised — match by name anywhere under a root,
    # unless another entry already owns that file (same name, different video).
    cands = [p for p in _basename_index().get(comps[-1], []) if os.path.isfile(p)]
    if not cands:
        return None
    # A file another library entry already points at is that entry's, not this
    # one's. Hidden soundtrack entries share their file with audio_tracks on
    # purpose, so they don't count as owners.
    try:
        conn  = get_conn()
        marks = ",".join("?" * len(cands))
        owned = {r[0] for r in conn.execute(
            f"SELECT file_path FROM downloaded_videos WHERE file_path IN ({marks}) "
            f"AND file_path != ? AND status != 'attached'", (*cands, stored))}
        conn.close()
    except sqlite3.Error:
        owned = set()
    free = [p for p in cands if p not in owned]
    # Two unowned copies: no way to tell which is this entry's, so neither.
    return free[0] if len(free) == 1 else None

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def get_conn():
    conn = sqlite3.connect(get_db_path())
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_conn()
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute('''
        CREATE TABLE IF NOT EXISTS downloaded_videos (
            video_id         TEXT PRIMARY KEY,
            title            TEXT,
            channel_name     TEXT,
            url              TEXT,
            file_path        TEXT,
            genre            TEXT,
            description      TEXT,
            recorded_date    TEXT,
            duration_secs    REAL,
            file_size_bytes  INTEGER,
            downloaded_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            view_count       INTEGER,
            like_count       INTEGER,
            stats_updated_at TIMESTAMP,
            status           TEXT DEFAULT 'downloaded',
            availability     TEXT
        )
    ''')

    # Migrate: add status column to existing DB if missing
    cols = [row[1] for row in conn.execute("PRAGMA table_info(downloaded_videos)").fetchall()]
    if "status" not in cols:
        conn.execute("ALTER TABLE downloaded_videos ADD COLUMN status TEXT DEFAULT 'downloaded'")
        conn.execute("UPDATE downloaded_videos SET status='downloaded' WHERE status IS NULL")

    # Migrate: availability — NULL/'available' = ok; 'private'/'deleted'/'members'/'geo'/'age'/'unavailable' = can't fetch
    if "availability" not in cols:
        conn.execute("ALTER TABLE downloaded_videos ADD COLUMN availability TEXT")

    # Migrate: where the entry comes from — 'youtube', 'twitch', 'local', ...
    # Everything before this column existed was YouTube.
    if "source" not in cols:
        conn.execute("ALTER TABLE downloaded_videos ADD COLUMN source TEXT DEFAULT 'youtube'")
        conn.execute("UPDATE downloaded_videos SET source='youtube' WHERE source IS NULL")

    # Migrate: a file's embedded chapters are offered once. Without this flag
    # every scan re-read every file without segments, and a video whose
    # segments the user deleted got its chapters back.
    if "chapters_checked" not in cols:
        conn.execute("ALTER TABLE downloaded_videos ADD COLUMN chapters_checked INTEGER DEFAULT 0")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='segments'").fetchone():
            conn.execute("UPDATE downloaded_videos SET chapters_checked=1 "
                         "WHERE video_id IN (SELECT DISTINCT video_id FROM segments)")

    # Migrate: absorb wanted_videos table if it still exists
    existing = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='wanted_videos'"
    ).fetchone()
    if existing:
        conn.execute('''
            INSERT OR IGNORE INTO downloaded_videos (video_id, title, channel_name, url, status, downloaded_at)
            SELECT video_id, title, channel_name, url, 'wanted', wanted_at FROM wanted_videos
        ''')
        conn.execute("DROP TABLE wanted_videos")

    conn.execute('''
        CREATE TABLE IF NOT EXISTS playlists (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS playlist_items (
            playlist_id INTEGER NOT NULL,
            video_id    TEXT NOT NULL,
            added_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (playlist_id, video_id),
            FOREIGN KEY (playlist_id) REFERENCES playlists(id) ON DELETE CASCADE
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS watch_sessions (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id      TEXT NOT NULL,
            started_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            watched_secs  REAL DEFAULT 0,
            position_secs REAL DEFAULT 0,
            duration_secs REAL,
            completed     INTEGER DEFAULT 0
        )
    ''')

    # Creator profiles scraped from the channel "About" panel (latest snapshot).
    conn.execute('''
        CREATE TABLE IF NOT EXISTS creators (
            channel_name     TEXT PRIMARY KEY,
            handle           TEXT,
            channel_url      TEXT,
            description      TEXT,
            country          TEXT,
            joined_date      TEXT,
            subscriber_count INTEGER,
            subscribers_text TEXT,
            video_count      INTEGER,
            total_views      INTEGER,
            links            TEXT,
            email            TEXT,
            captured_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Channels the user has marked as the same person (a main channel, a shorts
    # channel, a second ASMR channel). Each name sits in at most one group; the
    # artist page lists the rest of its group as "Also on". Names are channel_name
    # display strings, the same key the artists grouping and creators use.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS artist_links (
            channel_name TEXT PRIMARY KEY,
            group_id     INTEGER NOT NULL
        )
    ''')

    # The user's own mark on a channel's fate: "abandoned" when it is still up
    # but the creator stopped uploading, "deleted" when the creator took it
    # down, "banned" when YouTube terminated it. No row means active.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS channel_status (
            channel_name TEXT PRIMARY KEY,
            status       TEXT NOT NULL,
            marked_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # The picture the user chose for an artist: one of their videos'
    # thumbnails or an uploaded image, framed by a focus point and a zoom.
    # `file` is the square avatar rendered from it; no row means the newest
    # video's thumbnail.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS artist_avatars (
            channel_name TEXT PRIMARY KEY,
            video_id     TEXT,
            upload       TEXT,
            focus_x      REAL NOT NULL DEFAULT 0.5,
            focus_y      REAL NOT NULL DEFAULT 0.5,
            zoom         REAL NOT NULL DEFAULT 1,
            file         TEXT NOT NULL,
            updated_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Tags are the user's own vocabulary: one row per word, library-wide.
    # Segments are time ranges inside one video (embedded chapters or hand-drawn).
    # A tag attaches to a segment or to a whole video; `source` records whether a
    # person or a keyword rule put it there.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS tags (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL UNIQUE COLLATE NOCASE,
            color      TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS tag_rules (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            tag_id     INTEGER NOT NULL,
            keyword    TEXT NOT NULL COLLATE NOCASE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS segments (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id   TEXT NOT NULL,
            start_secs REAL NOT NULL,
            end_secs   REAL NOT NULL,
            title      TEXT,
            source     TEXT NOT NULL DEFAULT 'manual',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    # Migrate: where a chapter segment started in the file. It survives the user
    # moving or retitling it, so a chapter re-import knows it's already there.
    if "chapter_start" not in [r[1] for r in conn.execute("PRAGMA table_info(segments)")]:
        conn.execute("ALTER TABLE segments ADD COLUMN chapter_start REAL")
        conn.execute("UPDATE segments SET chapter_start = start_secs WHERE source = 'chapter'")
    conn.execute('''
        CREATE TABLE IF NOT EXISTS segment_tags (
            segment_id INTEGER NOT NULL,
            tag_id     INTEGER NOT NULL,
            source     TEXT NOT NULL DEFAULT 'manual',
            PRIMARY KEY (segment_id, tag_id)
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS video_tags (
            video_id   TEXT NOT NULL,
            tag_id     INTEGER NOT NULL,
            source     TEXT NOT NULL DEFAULT 'manual',
            PRIMARY KEY (video_id, tag_id)
        )
    ''')
    # A video can carry alternate soundtracks that live in their own files: a
    # re-mixed upload, a dub, a quieter master. The video's own audio is the
    # implicit "Original" track, so only the extra ones get a row. offset_secs
    # shifts the file against the picture when the two were not cut in sync:
    # positive delays the sound, negative brings it earlier.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS audio_tracks (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id      TEXT NOT NULL,
            label         TEXT,
            file_path     TEXT NOT NULL,
            offset_secs   REAL NOT NULL DEFAULT 0,
            duration_secs REAL,
            created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (video_id, file_path)
        )
    ''')
    # A channel's YouTube id ("UC" + 22 chars), the key its upload feed needs.
    # Display names are what everything else keys on, but they change with a
    # rename; the id does not. Filled from pages the userscript sees, from
    # yt-dlp fetches, or pasted by hand. found_via 'manual' is never overwritten.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS channel_ids (
            channel_name TEXT PRIMARY KEY,
            channel_id   TEXT NOT NULL,
            found_via    TEXT,
            updated_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    # Unfollow keeps the row (so the next page visit doesn't link it again)
    # and only stops the feed.
    if "unfollowed" not in [r[1] for r in conn.execute("PRAGMA table_info(channel_ids)")]:
        conn.execute("ALTER TABLE channel_ids ADD COLUMN unfollowed INTEGER NOT NULL DEFAULT 0")
    # The name YouTube shows for that channel now, as last seen by a fetch or
    # the userscript. When it differs from channel_name the channel was
    # renamed, and the artist page offers to follow the rename.
    if "youtube_name" not in [r[1] for r in conn.execute("PRAGMA table_info(channel_ids)")]:
        conn.execute("ALTER TABLE channel_ids ADD COLUMN youtube_name TEXT")
    # The renamed name the user chose not to follow, so it isn't offered again.
    if "rename_dismissed" not in [r[1] for r in conn.execute("PRAGMA table_info(channel_ids)")]:
        conn.execute("ALTER TABLE channel_ids ADD COLUMN rename_dismissed TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_channel_ids_id ON channel_ids(channel_id)")
    # Names the library no longer uses for an artist. A credit naming the alias
    # is stored under `name` instead, and /artist/<alias> redirects there. Made
    # by renaming an artist, or by keeping the old name after a channel rename.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS artist_aliases (
            alias      TEXT PRIMARY KEY,
            name       TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    # Upload feed: one row per channel id polled, one per upload seen. Uploads
    # already out when a channel was first polled are `backlog`, so the inbox
    # starts with what is new rather than every video the user skipped.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS feed_channels (
            channel_id  TEXT PRIMARY KEY,
            checked_at  TIMESTAMP,
            check_error TEXT,
            seeded      INTEGER NOT NULL DEFAULT 0
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS feed_items (
            video_id     TEXT PRIMARY KEY,
            channel_id   TEXT NOT NULL,
            title        TEXT,
            published_at TEXT,
            is_short     INTEGER NOT NULL DEFAULT 0,
            backlog      INTEGER NOT NULL DEFAULT 0,
            found_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    # Every video a channel tab showed when the userscript scanned it: the
    # link outlives the video. `gone_at` is set when a full scan of the same
    # tab no longer lists it (unlisted, private or deleted). Only for keeping
    # links; nothing here is wanted or downloaded.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS channel_uploads (
            video_id   TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            title      TEXT,
            tab        TEXT,
            pos        INTEGER,
            first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_seen  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            gone_at    TIMESTAMP
        )
    ''')
    # Links kept from removed vault entries carry the credit they had, since
    # the channel id may never have been learned.
    if "channel_name" not in [r[1] for r in conn.execute("PRAGMA table_info(channel_uploads)")]:
        conn.execute("ALTER TABLE channel_uploads ADD COLUMN channel_name TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_channel_uploads_ch ON channel_uploads(channel_id)")
    conn.execute('''
        CREATE TABLE IF NOT EXISTS download_jobs (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id     TEXT NOT NULL UNIQUE,
            title        TEXT,
            channel_name TEXT,
            status       TEXT NOT NULL DEFAULT 'queued',
            error        TEXT,
            file_path    TEXT,
            added_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            started_at   TIMESTAMP,
            finished_at  TIMESTAMP
        )
    ''')
    # What a download asked for: 'best' (best H.264, the library's usual),
    # a height cap like '1080', or 'audio'. auto: queued by the feed, not by hand.
    cols = [r[1] for r in conn.execute("PRAGMA table_info(download_jobs)")]
    if "quality" not in cols:
        conn.execute("ALTER TABLE download_jobs ADD COLUMN quality TEXT NOT NULL DEFAULT 'best'")
    if "auto" not in cols:
        conn.execute("ALTER TABLE download_jobs ADD COLUMN auto INTEGER NOT NULL DEFAULT 0")
    # The queue as a whole: "paused" = "1" while the user holds it. Kept in
    # the library's own DB, so each profile's queue pauses on its own.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS download_state (
            key   TEXT PRIMARY KEY,
            value TEXT
        )
    ''')
    # dismissed: taken out of the Inbox by hand, without marking the video
    # (it isn't wanted or ignored, just not something to see there again).
    if "dismissed" not in [r[1] for r in conn.execute("PRAGMA table_info(feed_items)")]:
        conn.execute("ALTER TABLE feed_items ADD COLUMN dismissed INTEGER NOT NULL DEFAULT 0")
    # Per creator: the quality a Download uses unless another is picked, and
    # whether new uploads from the feed download on their own (off unless set).
    conn.execute('''
        CREATE TABLE IF NOT EXISTS download_prefs (
            channel_name TEXT PRIMARY KEY,
            quality      TEXT NOT NULL DEFAULT 'best',
            auto         INTEGER NOT NULL DEFAULT 0
        )
    ''')
    # The user's rating of an artist: 1 to 10, the half stars of five (7 is
    # three and a half). No row means not rated.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS artist_ratings (
            channel_name TEXT PRIMARY KEY,
            rating       INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 10),
            rated_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    # Chapters for the player, worked out on first view: the file's own, or a
    # timestamp list in the description. `cache_key` says what they were worked
    # out from (file, its mtime, ffprobe present, description); any change and
    # they are worked out again. Apart from segments, which the user edits.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS video_chapters (
            video_id  TEXT PRIMARY KEY,
            cache_key TEXT NOT NULL,
            source    TEXT,
            chapters  TEXT NOT NULL
        )
    ''')
    conn.execute("CREATE INDEX IF NOT EXISTS idx_feed_items_channel ON feed_items(channel_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audio_tracks_video ON audio_tracks(video_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_segments_video ON segments(video_id)")
    # resolve_media_path asks "does another entry own this file?" on every fallback hit.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_videos_file_path ON downloaded_videos(file_path)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_segment_tags_tag ON segment_tags(tag_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_video_tags_tag ON video_tags(tag_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_videos_status ON downloaded_videos(status, downloaded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_watch_sessions_video ON watch_sessions(video_id)")

    conn.commit()
    conn.close()

# ---------------------------------------------------------------------------
# Metadata extraction
# ---------------------------------------------------------------------------

def _meta_from_tinytag(file_path):
    """Read tags via TinyTag (mp4/m4a/etc). Raises on unsupported containers."""
    tag = TinyTag.get(file_path)
    other       = tag.other if hasattr(tag, "other") and tag.other else {}
    description = other.get("description") or other.get("longdesc") or other.get("long_description")
    if isinstance(description, list):
        description = description[0] if description else None
    year = tag.year
    if isinstance(year, list):
        year = year[0] if year else None
    # In an mp3 (Open Video Downloader's audio files, say) TinyTag can cut the
    # comment short at the "?": "https://www.youtube.com/watch?". The whole
    # link is still among its other fields, as "_comment" or "purl".
    url = tag.comment
    if not _entry_id(url)[0]:
        extra = [v for key in ("_comment", "purl")
                 for v in (other.get(key) if isinstance(other.get(key), list) else [other.get(key)])]
        url = next((v for v in extra if isinstance(v, str) and _entry_id(v)[0]), url)
    return {
        "url":           url,
        "title":         tag.title,
        "artist":        _clean_name(tag.artist),
        "genre":         tag.genre,
        "description":   description,
        "recorded_date": _norm_date(year),
        "duration":      tag.duration,
        "filesize":      tag.filesize,
    }


def _meta_from_ffprobe(file_path):
    """Fallback reader for containers TinyTag can't parse (webm/mkv)."""
    out = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", file_path],
        capture_output=True, text=True, timeout=30,   # a corrupt file must not hang a scan
    )
    fmt  = (json.loads(out.stdout or "{}")).get("format", {})
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    date = tags.get("date") or ""
    year = _norm_date(date)
    try:
        filesize = int(fmt.get("size"))
    except (TypeError, ValueError):
        filesize = os.path.getsize(file_path)
    try:
        duration = float(fmt.get("duration"))
    except (TypeError, ValueError):
        duration = None
    return {
        "url":           tags.get("comment") or tags.get("purl"),
        "title":         tags.get("title"),
        "artist":        _clean_name(tags.get("artist")),
        "genre":         tags.get("genre"),
        "description":   tags.get("description") or tags.get("synopsis"),
        "recorded_date": year,
        "duration":      duration,
        "filesize":      filesize,
        # Written by "Write tags to file" (MKV/WebM only: MP4 drops custom tags).
        "view_count":    _count(tags.get(_TAG_VIEWS)),
        "like_count":    _count(tags.get(_TAG_LIKES)),
    }


def _read_chapters(file_path):
    """Embedded chapters as [{start, end, title}], oldest first. Empty on any failure.

    Kept apart from _meta_from_ffprobe: mp4 files take the TinyTag path and never
    reach ffprobe, yet they are exactly the files that carry chapters."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_chapters", file_path],
            capture_output=True, text=True, timeout=30,
        )
        chapters = (json.loads(out.stdout or "{}")).get("chapters") or []
    except Exception:
        return []
    result = []
    for ch in chapters:
        try:
            start = float(ch.get("start_time"))
            end   = float(ch.get("end_time"))
        except (TypeError, ValueError):
            continue
        if end <= start:
            continue
        title = ((ch.get("tags") or {}).get("title") or "").strip() or None
        result.append({"start": start, "end": end, "title": title})
    result.sort(key=lambda c: c["start"])
    return result


_COVER_EXTS = {"mjpeg": ".jpg", "png": ".png", "webp": ".webp"}


def _grab_frame(file_path, dest, duration=None):
    """Save one frame, a tenth of the way in, as a stand-in thumbnail.
    Returns dest, or None (audio-only file, ffmpeg failure)."""
    at = min(max((duration or 0) * 0.1, 0), 60)
    try:
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-ss", f"{at:.1f}", "-i", file_path,
             "-frames:v", "1", "-vf", "scale='min(1280,iw)':-2", "-q:v", "3", dest],
            capture_output=True, timeout=60, check=True,
        )
    except Exception:
        return None
    return dest if os.path.isfile(dest) and os.path.getsize(dest) > 0 else None


def _extract_cover(file_path, dest_base):
    """Write the file's embedded cover art (yt-dlp --embed-thumbnail) to
    dest_base + its own extension. Returns the written path, or None.

    Only a stream flagged as attached picture counts: in a video file the first
    video stream is the picture itself, not its thumbnail."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams", file_path],
            capture_output=True, text=True, timeout=30,
        )
        streams = (json.loads(out.stdout or "{}")).get("streams") or []
    except Exception:
        return None
    for st in streams:
        ext = _COVER_EXTS.get(st.get("codec_name"))
        if not ext or not (st.get("disposition") or {}).get("attached_pic"):
            continue
        dest = dest_base + ext
        try:
            subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-i", file_path, "-map", f"0:{st['index']}",
                 "-frames:v", "1", "-c", "copy", dest],
                capture_output=True, timeout=30, check=True,
            )
        except Exception:
            return None
        return dest if os.path.isfile(dest) and os.path.getsize(dest) > 0 else None
    return None


def _is_attached_track(file_path, conn=None):
    """True when this audio file is already an alternate soundtrack of some video.
    Those stay tracks; they must not also turn up as library entries."""
    real = os.path.realpath(file_path)
    own  = conn is None
    conn = conn or get_conn()
    rows = conn.execute("SELECT file_path FROM audio_tracks").fetchall()
    if own:
        conn.close()
    paths = [r["file_path"] for r in rows]
    # Stored paths first; the media-root search only for ones that went stale
    # (it costs several stats per path, and this runs per audio file in a scan).
    if any(os.path.realpath(p) == real for p in paths):
        return True
    return any(os.path.realpath(resolve_media_path(p) or p) == real
               for p in paths if not os.path.exists(p))


def _entries_for_file(conn, path, status):
    """Audio-only library rows (with this status) whose file is path."""
    real = os.path.realpath(path)
    rows = conn.execute(
        "SELECT video_id, title, file_path FROM downloaded_videos WHERE status = ? AND file_path IS NOT NULL",
        (status,),
    ).fetchall()
    return [r for r in rows
            if r["file_path"].lower().endswith(_AUDIO_EXTS)
            and os.path.realpath(resolve_media_path(r["file_path"]) or r["file_path"]) == real]


def process_video_file(file_path):
    result = {"file": file_path, "status": None, "title": None, "video_id": None}
    # File can vanish between discovery and parsing (download still finishing,
    # temp file renamed). Skip quietly instead of logging a scary error.
    if not os.path.isfile(file_path):
        result["status"] = "skipped"
        return result
    if file_path.lower().endswith(_AUDIO_EXTS) and _is_attached_track(file_path):
        result["status"] = "skipped"
        return result
    try:
        try:
            meta = _meta_from_tinytag(file_path)
        except Exception:
            meta = None
        # TinyTag failed (unsupported container) or has no URL → try ffprobe.
        if not meta or not meta.get("url"):
            meta = _meta_from_ffprobe(file_path)

        url = meta.get("url")
        video_id, source = _entry_id(url)
        if not video_id:
            result["status"] = "skipped"
            return result
        if source == "local":
            url = None                    # the marker isn't a link anywhere

        title         = meta.get("title")
        description   = meta.get("description")
        recorded_date = meta.get("recorded_date")

        # A tracked row whose file is gone (moved or renamed outside the app)
        # follows this copy. Finding out can mean searching the whole library
        # for the old path, so that happens before taking _db_lock, which
        # every other write waits on; the update below only lands if the row
        # still points where it did.
        conn = get_conn()
        prev = conn.execute("SELECT file_path FROM downloaded_videos WHERE video_id=? AND status='downloaded'",
                            (video_id,)).fetchone()
        conn.close()
        stale = prev and prev["file_path"] != file_path and not resolve_media_path(prev["file_path"])

        with _db_lock:
            conn = get_conn()
            # Read under the lock so a rename can't slip in between.
            artist = _alias_credit(meta.get("artist"), conn)
            # UPSERT: insert new, or promote wanted/ignored → downloaded
            conn.execute('''
                INSERT INTO downloaded_videos
                    (video_id, title, channel_name, url, file_path,
                     genre, description, recorded_date, duration_secs, file_size_bytes, source,
                     view_count, like_count, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'downloaded')
                ON CONFLICT(video_id) DO UPDATE SET
                    title=excluded.title,
                    source=excluded.source,
                    channel_name=excluded.channel_name,
                    url=excluded.url,
                    file_path=excluded.file_path,
                    genre=excluded.genre,
                    description=excluded.description,
                    recorded_date=excluded.recorded_date,
                    duration_secs=excluded.duration_secs,
                    file_size_bytes=excluded.file_size_bytes,
                    view_count=COALESCE(downloaded_videos.view_count, excluded.view_count),
                    like_count=COALESCE(downloaded_videos.like_count, excluded.like_count),
                    downloaded_at=CURRENT_TIMESTAMP,
                    status='downloaded'
                WHERE downloaded_videos.status != 'downloaded'
            ''', (video_id, title, artist, url, file_path,
                  meta.get("genre"), description, recorded_date, meta.get("duration"), meta.get("filesize"), source,
                  meta.get("view_count"), meta.get("like_count")))
            if stale:
                conn.execute("UPDATE downloaded_videos SET file_path=? WHERE video_id=? AND file_path=?",
                             (file_path, video_id, prev["file_path"]))
            # An already-tracked row keeps its data, but its size follows the
            # file: a size read while the file was still being copied heals here.
            if meta.get("filesize"):
                conn.execute(
                    "UPDATE downloaded_videos SET file_size_bytes=? "
                    "WHERE video_id=? AND file_path=? AND file_size_bytes IS NOT ?",
                    (meta.get("filesize"), video_id, file_path, meta.get("filesize")))
            conn.commit()
            conn.close()

        result.update({"status": "tracked", "title": title, "video_id": video_id})
        print(f"[tracker] Tracked: {title} ({video_id})")
        # Copy thumbnail into each collaborating artist's folder. No sidecar
        # image (audio downloads usually embed theirs) → pull the embedded one.
        src = _sidecar_thumb(file_path)
        for name in _artist_names(artist):
            artist_dir = os.path.join(get_artist_thumbs_dir(), _safe_dirname(name))
            os.makedirs(artist_dir, exist_ok=True)
            dest_base = os.path.join(artist_dir, video_id)
            if any(os.path.exists(dest_base + e) for e in (".jpg", ".jpeg", ".webp", ".png")):
                continue
            if src:
                shutil.copy2(src, dest_base + os.path.splitext(src)[1])
            else:
                src = _extract_cover(file_path, dest_base)
                # Off YouTube there's no thumbnail to fetch later: use a frame.
                if not src and source != "youtube":
                    src = _grab_frame(file_path, dest_base + ".jpg", meta.get("duration"))
    except Exception as e:
        result["status"] = f"error: {_clean_err(e)}"
        print(f"[tracker] Error parsing {file_path}: {e}")
    return result

# ---------------------------------------------------------------------------
# File watcher
# ---------------------------------------------------------------------------

def _is_ignored(path):
    """Return True if any ancestor dir (up to watch root) contains .vaultIgnore."""
    cfg = load_config()
    watch_root = os.path.realpath(cfg.get("watch_directory", DEFAULT_WATCH))
    current = os.path.realpath(os.path.dirname(path) if not os.path.isdir(path) else path)
    while True:
        if os.path.exists(os.path.join(current, ".vaultIgnore")):
            return True
        if current == watch_root or current == os.path.dirname(current):
            break
        current = os.path.dirname(current)
    return False


# In-progress download scratch files (yt-dlp, browsers). These end in a video
# extension but get renamed to the final name once complete, so reacting to them
# just races the download and errors out.
_TEMP_PATTERNS = (".temp.mp4", ".part", ".ytdl", ".crdownload", ".download")


def _is_temp_file(path):
    low = path.lower()
    return low.endswith(_TEMP_PATTERNS) or ".temp." in os.path.basename(low) or low.endswith(".part.mp4")


_VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".avi", ".mov")
_AUDIO_EXTS = (".mp3", ".m4a", ".aac", ".opus", ".ogg", ".oga", ".flac", ".wav", ".weba")
# What becomes a library entry. An audio-only download (sound worth keeping,
# picture not) is tracked like a video and plays over its thumbnail.
_LIBRARY_EXTS = _VIDEO_EXTS + _AUDIO_EXTS


def _wait_until_settled(path, step=2, limit=1800, stop=None):
    """Block until the file's size and mtime stop changing. False if it vanished
    (renamed/removed while waiting) or the watcher was stopped meanwhile."""
    last = None
    for _ in range(int(limit / step)):
        if stop is not None and stop.wait(step):
            return False
        if stop is None:
            time.sleep(step)
        try:
            st = os.stat(path)
        except OSError:
            return False
        now = (st.st_size, st.st_mtime_ns)
        if now == last:
            return True
        last = now
    return os.path.isfile(path)


def _handle_new_path(path, stop=None):
    if not path.lower().endswith(_LIBRARY_EXTS):
        return
    if _is_temp_file(path) or _is_ignored(path):
        return
    # A copy or a slow download keeps growing after the event fires; wait for
    # the size to hold still so the tracked size/duration are the finished file's.
    if not _wait_until_settled(path, stop=stop):
        return
    # A download that lands straight in the library root gets filed into its
    # artist folder, like "Organize loose files" would. Anything deeper, or a
    # file we can't file (no artist tag, already tracked elsewhere, name clash),
    # is tracked where it sits.
    watch_dir = load_config().get("watch_directory", DEFAULT_WATCH)
    if os.path.realpath(os.path.dirname(path)) == os.path.realpath(watch_dir) \
            and not _tracked_elsewhere(path, here_too=True):
        r = _file_into_library(path, watch_dir)
        if r["status"] == "filed":
            clear_media_index()
            print(f"[watcher] Filed {os.path.basename(path)} into {os.path.dirname(r['dest'])}")
            return
    process_video_file(path)


def _tracked_elsewhere(path, here_too=False):
    """True when this file's video is already tracked at a different path that
    still exists. here_too: at this very path as well (a tracked file whose
    tags were just rewritten in place is not a new download to file away)."""
    vid, _src = _entry_id(_read_meta(path).get("url"))
    if not vid:
        return False
    conn = get_conn()
    row  = conn.execute(
        "SELECT file_path FROM downloaded_videos WHERE video_id=? AND status='downloaded'", (vid,)
    ).fetchone()
    conn.close()
    tracked = resolve_media_path(row["file_path"]) if row else None
    return bool(tracked and (here_too or os.path.abspath(tracked) != os.path.abspath(path)))


class VideoDownloadHandler(FileSystemEventHandler):
    """Hands new files to one worker thread, pinned to the profile the watcher
    was started for. Waiting for a slow copy to settle happens there, so the
    observer can stop at once on a profile switch, and a file that settles
    afterwards is never written into the newly active library."""

    def __init__(self, profile_id):
        super().__init__()
        self.profile_id = profile_id
        self.stopped    = threading.Event()
        self.queue      = queue.Queue()
        threading.Thread(target=self._work, daemon=True).start()

    def _work(self):
        while not self.stopped.is_set():
            try:
                path = self.queue.get(timeout=1)
            except queue.Empty:
                continue
            try:
                with _pinned_profile(self.profile_id):
                    _handle_new_path(path, self.stopped)
            except Exception as e:
                print(f"[watcher] {os.path.basename(path)}: {e}")

    def on_created(self, event):
        if not event.is_directory:
            _resolve_cache.clear()        # a path that didn't resolve may now resolve
            self.queue.put(event.src_path)

    # yt-dlp downloads to a .temp/.part file then RENAMES it to the final name.
    # A rename fires on_moved (not on_created), so without this the finished
    # download is never tracked.
    def on_moved(self, event):
        if not event.is_directory:
            _resolve_cache.clear()
            self.queue.put(event.dest_path)

_observer      = None
_handler       = None
_observer_lock = threading.Lock()
_db_lock       = threading.Lock()

def start_observer(directory):
    global _observer, _handler
    with _observer_lock:
        if _handler:
            _handler.stopped.set()       # its worker drops what's left; a scan picks it up
        if _observer and _observer.is_alive():
            _observer.stop()
            _observer.join()
        if not os.path.isdir(directory):
            print(f"[watcher] Directory not found: {directory}")
            return
        _handler  = VideoDownloadHandler(load_config()["active_profile"])
        _observer = Observer()
        _observer.schedule(_handler, path=directory, recursive=True)
        _observer.start()
        print(f"[watcher] Monitoring {directory}")

# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

def _spa():
    if not os.path.exists(os.path.join(STATIC_DIR, "index.html")):
        return (
            "<h1>UI not built</h1><p>Run <code>./run.sh</code> from the repo root, "
            "or <code>cd frontend &amp;&amp; bun run build</code>.</p>",
            503,
        )
    return send_from_directory(STATIC_DIR, "index.html")

def _wants_html():
    """Browser navigation asks for text/html; fetch() from the SPA does not."""
    return "text/html" in request.headers.get("Accept", "")

# Client-side router paths. Anything not listed here stays an API route.
for _rule in (
    "/", "/playlists", "/artists", "/data-quality", "/stats", "/tags",
    "/artist/<path:_spa_rest>", "/video/<path:_spa_rest>", "/playlist/<path:_spa_rest>",
    "/tag/<path:_spa_rest>", "/inbox", "/rediscover", "/wanted-videos",
):
    if _rule in ("/playlists", "/tags"):
        continue  # collide with API routes below; handled there via Accept
    app.add_url_rule(
        _rule, f"spa{_rule}", lambda **_kw: _spa(), methods=["GET"]
    )

# The UI bundle is text that gzip shrinks to about a third. Each file is
# compressed once per build and kept: (path, mtime, size) -> bytes.
_GZIP_STATIC_EXTS = (".js", ".css", ".svg", ".html", ".json", ".map", ".txt")
_static_gz_cache  = {}

def _send_static(directory, filename, immutable=False):
    """A file of the UI bundle, gzipped when the browser takes it.

    Vite names every file under /assets after a hash of its content, so a
    build that changes one gives it a new name: those can be cached for good
    and a page load asks for nothing it already has. index.html keeps its
    name, so the browser always asks for it (and gets a 304 when unchanged)."""
    from werkzeug.security import safe_join
    path = safe_join(directory, filename)
    if not path or not os.path.isfile(path):
        return ("", 404)
    cache = "public, max-age=31536000, immutable" if immutable else "no-cache"
    if not (path.endswith(_GZIP_STATIC_EXTS) and _accepts_gzip()):
        resp = send_from_directory(directory, filename)
        resp.headers["Cache-Control"] = cache
        return resp
    st  = os.stat(path)
    key = (path, st.st_mtime_ns, st.st_size)
    gz  = _static_gz_cache.get(key)
    if gz is None:
        with open(path, "rb") as f:
            gz = gzip.compress(f.read(), compresslevel=9)
        if len(_static_gz_cache) > 200:
            _static_gz_cache.clear()
        _static_gz_cache[key] = gz
    import mimetypes
    resp = Response(gz, mimetype=mimetypes.guess_type(path)[0] or "application/octet-stream")
    resp.headers["Content-Encoding"] = "gzip"
    resp.headers["Cache-Control"]    = cache
    resp.vary.add("Accept-Encoding")
    resp.set_etag(f"{st.st_mtime_ns:x}-{st.st_size:x}", weak=True)
    resp.last_modified = st.st_mtime
    return resp.make_conditional(request)

@app.get("/assets/<path:filename>")
def spa_assets(filename):
    return _send_static(os.path.join(STATIC_DIR, "assets"), filename, immutable=True)

@app.get("/favicon.svg")
def spa_icon():
    return _send_static(STATIC_DIR, "favicon.svg")

@app.get("/config")
def get_config():
    return jsonify(load_config())

def _ffmpeg_missing():
    """Which of ffmpeg/ffprobe aren't on PATH. Without ffprobe webm/mkv files
    read as untagged and stay loose; without ffmpeg there are no chapters,
    frame grabs or tag writing. Every one of those fails quietly, so this is
    where it gets said."""
    return [t for t in ("ffprobe", "ffmpeg") if not shutil.which(t)]


@app.get("/ytdlp/status")
def ytdlp_status():
    """What yt-dlp we have and whether it can get past age gates and the n challenge."""
    cfg     = load_config()
    version = None
    try:
        r = subprocess.run(["yt-dlp", "--no-update", "--version"],
                           capture_output=True, text=True, timeout=15)
        version = (r.stdout or "").strip() or None
    except Exception:
        pass
    runtimes = {name: shutil.which(name) for name in _JS_RUNTIMES}
    return jsonify({
        "ok":            True,
        "ffmpeg_missing": _ffmpeg_missing(),
        "installed":     bool(version),
        "version":       version,
        "cookies_from":  cfg.get("ytdlp_cookies_from_browser") or None,
        "firefox_profiles": _firefox_profiles(),
        "js_runtime":    cfg.get("ytdlp_js_runtime") or None,
        "js_available":  {k: v for k, v in runtimes.items() if v},
        "js_args":       _js_runtime_args(),
    })


# Folders a library must never live in: the app writes and moves files there.
_SYSTEM_DIRS = ("/etc", "/usr", "/bin", "/sbin", "/proc", "/sys", "/dev", "/boot", "/root")


def _system_dir(path):
    """True for /, $HOME itself, or anything in an OS directory."""
    real = os.path.realpath(os.path.expanduser(path))
    if real in ("/", os.path.realpath(os.path.expanduser("~"))):
        return True
    top = "/" + real.split("/")[1] if real.startswith("/") else ""
    return top in _SYSTEM_DIRS or top.startswith("/lib")


def _body_path(body, key):
    """A folder from a request: a string, ~ expanded, made absolute (a relative
    path would mean something else next time the app starts elsewhere)."""
    v = body.get(key)
    if not isinstance(v, str) or not v.strip():
        return None
    return os.path.abspath(os.path.expanduser(v.strip()))


@app.post("/config")
@_config_locked
def set_config():
    body = request.get_json(silent=True) or {}
    cfg  = load_config()

    def bad(msg):
        return jsonify({"ok": False, "error": msg}), 400

    # Validate every key first: a request that is refused must change nothing.
    if "watch_directory" in body:
        directory = _body_path(body, "watch_directory")
        if not directory:
            return bad("watch_directory is required")
        if not os.path.isdir(directory):
            return bad(f"Directory not found: {directory}")
        if _system_dir(directory):
            return bad(f"Not a media folder: {directory}")
        owner = _watch_dir_owner(_read_raw_config(), directory, exclude=cfg["active_profile"])
        if owner:
            return bad(f"Profile \"{owner}\" already watches that folder or one overlapping it")

    if "media_roots" in body:
        roots = body["media_roots"]
        if not isinstance(roots, list):
            return bad("media_roots must be a list")
        # Don't require existence: a Windows root won't exist when running on
        # Linux (and vice-versa). The resolver skips dead roots at read time.
        roots = [str(r).strip() for r in roots if str(r).strip()]
        bad_root = next((r for r in roots if _system_dir(r)), None)
        if bad_root:
            return bad(f"Not a media folder: {bad_root}")

    # yt-dlp: cookie jar for age-gated videos, JS runtime for the "n" challenge.
    # Both end up on yt-dlp's command line, so only known values get stored.
    if "ytdlp_js_runtime" in body:
        runtime = str(body["ytdlp_js_runtime"] or "").strip()
        if runtime and not _check_js_runtime(runtime):
            return bad(f"JS runtime must be one of {', '.join(_JS_RUNTIMES)}, or name:/path/to/executable")

    if "ytdlp_cookies_from_browser" in body:
        browser = str(body["ytdlp_cookies_from_browser"] or "").strip()
        if browser and not _COOKIE_BROWSER_RE.fullmatch(browser):
            return bad(f"Unknown browser: {browser}")

    if "feed_enabled" in body and not isinstance(body["feed_enabled"], bool):
        return bad("feed_enabled must be true or false")
    if "feed_shorts" in body and not isinstance(body["feed_shorts"], bool):
        return bad("feed_shorts must be true or false")
    if "feed_interval_hours" in body:
        hours = body["feed_interval_hours"]
        if isinstance(hours, bool) or not isinstance(hours, (int, float)) \
                or not FEED_INTERVAL_MIN <= hours <= FEED_INTERVAL_MAX:
            return bad(f"feed_interval_hours must be {FEED_INTERVAL_MIN} to {FEED_INTERVAL_MAX}")

    if "rating" in body:
        # null: back to the defaults.
        if body["rating"] is None:
            rating = rating_settings(None)
        else:
            rating, error = clean_rating_settings(body["rating"])
            if error:
                return bad(error)

    if "data_directory" in body:
        data_dir = _body_path(body, "data_directory")
        if not data_dir:
            return bad("data_directory is required")
        if _system_dir(data_dir):
            return bad(f"Not a data directory: {data_dir}")
        owner = _data_dir_owner(_read_raw_config(), data_dir, exclude=cfg["active_profile"])
        if owner:
            return bad(f"Profile \"{owner}\" already uses that data directory")
        try:
            ensure_data_dir(data_dir)
        except Exception as e:
            return bad(f"Cannot create directory: {_clean_err(e)}")

    # Apply.
    if "watch_directory" in body:
        cfg["watch_directory"] = directory
        save_config(cfg)
        clear_media_index()
        start_observer(directory)

    if "media_roots" in body:
        cfg["media_roots"] = roots
        save_config(cfg)
        clear_media_index()

    if "ytdlp_js_runtime" in body:
        cfg["ytdlp_js_runtime"] = _check_js_runtime(runtime) or ""
        save_config(cfg)

    if "ytdlp_cookies_from_browser" in body:
        changed = browser != (cfg.get("ytdlp_cookies_from_browser") or "")
        cfg["ytdlp_cookies_from_browser"] = browser
        save_config(cfg)
        # Videos parked as "age" were only unfetchable because we had no cookies.
        # New cookies put them back in the queue; re-saving the same ones doesn't.
        if browser and changed:
            with _db_lock:
                conn = get_conn()
                conn.execute("UPDATE downloaded_videos SET availability = NULL WHERE availability = 'age'")
                conn.commit()
                conn.close()

    feed_keys = [k for k in ("feed_enabled", "feed_shorts", "feed_interval_hours") if k in body]
    if feed_keys:
        for k in feed_keys:
            cfg[k] = body[k]
        save_config(cfg)
        _feed_wake.set()          # a shorter interval or a re-enable takes effect now

    if "rating" in body:
        cfg["rating"] = rating
        save_config(cfg)

    if "data_directory" in body:
        old_db = os.path.join(cfg["data_directory"], "videos.db")
        new_db = os.path.join(data_dir, "videos.db")
        if os.path.exists(old_db) and not os.path.exists(new_db):
            _copy_db(old_db, new_db)
            # Thumbnails live next to the DB; fetched versions exist nowhere else.
            for sub in ("artist_thumbs", "artist_avatars", "thumbs", "thumb_versions"):
                src = os.path.join(cfg["data_directory"], sub)
                if os.path.isdir(src):
                    shutil.copytree(src, os.path.join(data_dir, sub), dirs_exist_ok=True)
        cfg["data_directory"] = data_dir
        save_config(cfg)
        open_active_library()

    return jsonify({"ok": True, **cfg})

# ---------------------------------------------------------------------------
# Profiles: separate libraries, one active at a time
# ---------------------------------------------------------------------------

def _data_dir_owner(raw, data_dir, exclude=None):
    """Name of another profile whose data directory is data_dir, else None.

    Two profiles on one data directory would share a database, which is exactly
    what profiles exist to prevent.
    """
    want = os.path.realpath(os.path.expanduser(data_dir))
    for p in raw["profiles"]:
        if p.get("id") == exclude:
            continue
        have = _profile_defaults(dict(p))["data_directory"]
        if os.path.realpath(os.path.expanduser(have)) == want:
            return p.get("name") or p["id"]
    return None


def _watch_dir_owner(raw, watch_dir, exclude=None):
    """Name of another profile whose watch folder is, contains, or sits inside
    watch_dir, else None. Overlapping watch folders would track one file into
    two libraries."""
    def norm(p):
        return os.path.realpath(os.path.expanduser(p)).rstrip(os.sep) + os.sep
    want = norm(watch_dir)
    for p in raw["profiles"]:
        if p.get("id") == exclude:
            continue
        have = norm(_profile_defaults(dict(p))["watch_directory"])
        if want.startswith(have) or have.startswith(want):
            return p.get("name") or p["id"]
    return None


def _profile_video_count(data_dir):
    db = os.path.join(data_dir, "videos.db")
    if not os.path.exists(db):
        return 0
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        n = conn.execute("SELECT COUNT(*) FROM downloaded_videos WHERE status='downloaded'").fetchone()[0]
        conn.close()
        return n
    except sqlite3.Error:
        return None


def _profile_json(p, active_id):
    p = _profile_defaults(dict(p))
    return {
        "id":              p["id"],
        "name":            p.get("name") or p["id"],
        "watch_directory": p["watch_directory"],
        "data_directory":  p["data_directory"],
        "media_roots":     p["media_roots"],
        "active":          p["id"] == active_id,
        "video_count":     _profile_video_count(p["data_directory"]),
    }


def open_active_library():
    """Point the database, media lookup and folder watcher at the active profile."""
    cfg = load_config()
    ensure_data_dir(cfg["data_directory"])
    clear_media_index()
    _picked_paths.clear()              # import picks belong to the library they were made in
    init_db()
    sync_artist_folders()
    sweep_avatar_files_on_open()
    start_observer(cfg["watch_directory"])


@app.get("/profiles")
def list_profiles():
    raw    = _read_raw_config()
    active = _active_profile(raw)["id"]
    return jsonify({
        "ok":       True,
        "active":   active,
        "profiles": [_profile_json(p, active) for p in raw["profiles"]],
    })


@app.post("/profiles")
@_config_locked
def create_profile():
    body  = request.get_json(silent=True) or {}
    name  = _body_str(body, "name")
    data  = _body_path(body, "data_directory") or ""
    watch = _body_path(body, "watch_directory") or ""
    roots = body.get("media_roots") or []
    if not name:
        return jsonify({"ok": False, "error": "Name is required"}), 400
    if not data:
        return jsonify({"ok": False, "error": "Data directory is required"}), 400
    if not watch:
        return jsonify({"ok": False, "error": "Watch folder is required"}), 400
    if not os.path.isdir(watch):
        return jsonify({"ok": False, "error": f"Directory not found: {watch}"}), 400
    if not isinstance(roots, list):
        return jsonify({"ok": False, "error": "media_roots must be a list"}), 400
    if _system_dir(data):
        return jsonify({"ok": False, "error": f"Not a data directory: {data}"}), 400
    if _system_dir(watch):
        return jsonify({"ok": False, "error": f"Not a media folder: {watch}"}), 400
    bad = next((str(r).strip() for r in roots if str(r).strip() and _system_dir(str(r).strip())), None)
    if bad:
        return jsonify({"ok": False, "error": f"Not a media folder: {bad}"}), 400

    raw = _read_raw_config()
    if any((p.get("name") or "").lower() == name.lower() for p in raw["profiles"]):
        return jsonify({"ok": False, "error": f"A profile named \"{name}\" already exists"}), 400
    owner = _data_dir_owner(raw, data)
    if owner:
        return jsonify({"ok": False, "error": f"Profile \"{owner}\" already uses that data directory"}), 400
    owner = _watch_dir_owner(raw, watch)
    if owner:
        return jsonify({"ok": False, "error": f"Profile \"{owner}\" already watches that folder or one overlapping it"}), 400
    try:
        ensure_data_dir(data)
    except Exception as e:
        return jsonify({"ok": False, "error": f"Cannot create directory: {_clean_err(e)}"}), 400

    profile = {
        "id":              uuid.uuid4().hex[:8],
        "name":            name,
        "watch_directory": watch,
        "data_directory":  data,
        "media_roots":     [str(r).strip() for r in roots if str(r).strip()],
    }
    raw["profiles"].append(profile)
    _write_raw_config(raw)
    return jsonify({"ok": True, "profile": _profile_json(profile, _active_profile(raw)["id"])})


@app.patch("/profiles/<profile_id>")
@_config_locked
def rename_profile(profile_id):
    body = request.get_json(silent=True) or {}
    name = _body_str(body, "name")
    if not name:
        return jsonify({"ok": False, "error": "Name is required"}), 400
    raw = _read_raw_config()
    if any((p.get("name") or "").lower() == name.lower() and p["id"] != profile_id for p in raw["profiles"]):
        return jsonify({"ok": False, "error": f"A profile named \"{name}\" already exists"}), 400
    for p in raw["profiles"]:
        if p["id"] == profile_id:
            p["name"] = name
            _write_raw_config(raw)
            return jsonify({"ok": True})
    return jsonify({"ok": False, "error": "No such profile"}), 404


@app.delete("/profiles/<profile_id>")
@_config_locked
def delete_profile(profile_id):
    """Forget a profile. Its data directory and videos stay on disk untouched."""
    raw = _read_raw_config()
    if _active_profile(raw)["id"] == profile_id:
        return jsonify({"ok": False, "error": "Switch to another profile before removing this one"}), 400
    kept = [p for p in raw["profiles"] if p["id"] != profile_id]
    if len(kept) == len(raw["profiles"]):
        return jsonify({"ok": False, "error": "No such profile"}), 404
    raw["profiles"] = kept
    _write_raw_config(raw)
    return jsonify({"ok": True})


@app.post("/profiles/<profile_id>/activate")
@_config_locked
def activate_profile(profile_id):
    raw = _read_raw_config()
    if not any(p["id"] == profile_id for p in raw["profiles"]):
        return jsonify({"ok": False, "error": "No such profile"}), 404
    previous = raw.get("active_profile")
    raw["active_profile"] = profile_id
    _write_raw_config(raw)
    try:
        open_active_library()
    except Exception as e:
        # Unreachable library (unmounted drive): stay on the one that works.
        raw = _read_raw_config()
        raw["active_profile"] = previous
        _write_raw_config(raw)
        try:
            open_active_library()
        except Exception:
            pass
        return jsonify({"ok": False, "error": f"Cannot open profile: {_clean_err(e)}"}), 500
    print(f"[profiles] Switched to {load_config()['profile_name']}")
    _dl_wake.set()                     # that library's queued downloads
    return jsonify({"ok": True, "active": profile_id})


@app.get("/browse")
def browse():
    import subprocess
    title = request.args.get("title", "Select folder to watch")
    try:
        result = subprocess.run(
            ["zenity", "--file-selection", "--directory", f"--title={title}"],
            capture_output=True, text=True, timeout=60
        )
        chosen = result.stdout.strip()
        if chosen:
            _remember_picked(chosen)
            return jsonify({"ok": True, "directory": chosen})
    except Exception:
        pass
    return jsonify({"ok": False, "directory": None})

_PICKER_FILTERS = {
    "video": "Video files (mp4 mkv webm avi mov) | *.mp4 *.mkv *.webm *.avi *.mov",
    "audio": "Audio files (mp3 m4a aac opus ogg flac wav) | *.mp3 *.m4a *.aac *.opus *.ogg *.oga *.flac *.wav *.weba",
}


@app.get("/browse-file")
def browse_file():
    import subprocess
    title = request.args.get("title", "Select video file")
    kind  = request.args.get("kind", "video")
    try:
        result = subprocess.run(
            ["zenity", "--file-selection", f"--title={title}",
             "--file-filter=" + _PICKER_FILTERS.get(kind, _PICKER_FILTERS["video"]),
             "--file-filter=All files | *"],
            capture_output=True, text=True, timeout=60
        )
        chosen = result.stdout.strip()
        if chosen:
            _remember_picked(chosen)
            return jsonify({"ok": True, "file": chosen})
    except Exception:
        pass
    return jsonify({"ok": False, "file": None})

def _walk_videos(directory):
    """Every library file (video or audio) under directory, skipping .vaultIgnore'd subtrees and temp files."""
    files = []
    for root_dir, dirs, filenames in os.walk(directory):
        if os.path.exists(os.path.join(root_dir, ".vaultIgnore")):
            dirs.clear()
            continue
        for f in filenames:
            if f.lower().endswith(_LIBRARY_EXTS) and not _is_temp_file(f):
                files.append(os.path.join(root_dir, f))
    return files


def _artist_scan_files(artist):
    """Files that may belong to one artist: everything under <root>/<artist>/ in
    any media root, plus videos tagged with this artist that sit (non-recursively)
    next to the files we already track for them."""
    files, seen = [], set()
    conn = get_conn()
    # Files can still carry a name the artist was renamed from.
    credits = {artist} | {a for a, n in _aliases(conn).items() if n == artist}

    def add(fp):
        key = os.path.realpath(fp)
        if key not in seen:
            seen.add(key)
            files.append(fp)

    for root in get_media_roots():
        for name in credits:
            folder = os.path.join(root, _safe_dirname(name))
            if os.path.isdir(folder):
                for fp in _walk_videos(folder):
                    add(fp)

    rows = conn.execute(
        "SELECT channel_name, file_path FROM downloaded_videos WHERE file_path IS NOT NULL AND channel_name LIKE ?",
        (f"%{artist}%",),
    ).fetchall()
    conn.close()
    dirs = set()
    for row in rows:
        if artist not in _artist_names(row["channel_name"]):
            continue
        real = resolve_media_path(row["file_path"])
        if real:
            dirs.add(os.path.dirname(real))

    # These folders can be shared (a loose-files root), so only take files whose
    # artist tag credits this artist.
    for d in dirs:
        if _is_ignored(os.path.join(d, "_")):
            continue
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for f in names:
            fp = os.path.join(d, f)
            if os.path.realpath(fp) in seen or not f.lower().endswith(_LIBRARY_EXTS) \
                    or _is_temp_file(f) or not os.path.isfile(fp):
                continue
            if credits & set(_artist_names(_read_meta(fp).get("artist"))):
                add(fp)
    return files


@app.post("/scan")
def scan():
    artist = (request.args.get("artist") or "").strip()
    if artist:
        if _INVALID_CHARS.sub("-", artist).strip() in (".", ".."):
            # "<root>/.." would walk the folder above the media root
            return jsonify({"ok": False, "error": "bad artist name"}), 400
        files = _artist_scan_files(artist)
    else:
        cfg       = load_config()
        directory = cfg.get("watch_directory", DEFAULT_WATCH)
        if not os.path.isdir(directory):
            return jsonify({"ok": False, "error": f"Directory not found: {directory}"}), 400
        files = _walk_videos(directory)

    BATCH = 10

    # A tracked file at the same path with the same size has nothing new to
    # give: skip the tag parse (and ffprobe) for it. Unless a thumbnail went
    # missing that its sidecar image could restore.
    conn  = get_conn()
    known = {r["file_path"]: (r["file_size_bytes"], r["video_id"], r["channel_name"])
             for r in conn.execute(
                 "SELECT file_path, file_size_bytes, video_id, channel_name FROM downloaded_videos "
                 "WHERE status = 'downloaded' AND file_path IS NOT NULL AND file_size_bytes IS NOT NULL")}
    conn.close()
    thumbs_dir = get_artist_thumbs_dir()

    def unchanged(fp):
        k = known.get(fp)
        if not k:
            return None
        size, video_id, channel = k
        try:
            if os.path.getsize(fp) != size:
                return None
        except OSError:
            return None
        for name in _artist_names(channel):
            base = os.path.join(thumbs_dir, _safe_dirname(name), video_id)
            if not any(os.path.exists(base + e) for e in (".jpg", ".jpeg", ".webp", ".png")):
                if _sidecar_thumb(fp):
                    return None
                break
        return {"file": fp, "status": "tracked", "title": None, "video_id": video_id}

    def generate():
        total   = len(files)
        tracked = skipped = errors = 0
        yield f"data: {json.dumps({'type': 'start', 'total': total})}\n\n"

        for i, fp in enumerate(files):
            r = unchanged(fp) or process_video_file(fp)
            if r["status"] == "tracked":
                tracked += 1
            elif r["status"] == "skipped":
                skipped += 1
            elif r["status"] and r["status"].startswith("error"):
                errors += 1

            if (i + 1) % BATCH == 0 or (i + 1) == total:
                yield f"data: {json.dumps({'type': 'progress', 'done': i + 1, 'total': total, 'tracked': tracked, 'skipped': skipped, 'errors': errors, 'last': r})}\n\n"

        sync_artist_folders()
        clear_media_index()
        yield f"data: {json.dumps({'type': 'done', 'total': total, 'tracked': tracked, 'skipped': skipped, 'errors': errors})}\n\n"

    return Response(stream_with_context(_stream_in_profile(generate())), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

@app.get("/check-video/<vid:video_id>")
def check_video(video_id):
    conn = get_conn()
    row  = conn.execute(
        "SELECT * FROM downloaded_videos WHERE video_id = ?", (video_id,)
    ).fetchone()
    conn.close()
    if row:
        d = dict(row)
        # An entry folded into another video as its soundtrack is still in the vault.
        status = "downloaded" if d.get("status") == "attached" else d.get("status")
        return jsonify({"downloaded": status == "downloaded", "status": status, "data": d})
    return jsonify({"downloaded": False, "status": None})

@app.post("/update-stats/<vid:video_id>")
def update_stats(video_id):
    body       = request.get_json(silent=True) or {}
    view_count = _count(body.get("view_count"))
    like_count = _count(body.get("like_count"))
    if view_count is None and like_count is None:
        return jsonify({"ok": False, "error": "no counts"}), 400
    conn = get_conn()
    conn.execute('''
        UPDATE downloaded_videos
        SET view_count = COALESCE(?, view_count), like_count = COALESCE(?, like_count),
            stats_updated_at = CURRENT_TIMESTAMP
        WHERE video_id = ? AND status = 'downloaded'
    ''', (view_count, like_count, video_id))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

_OEMBED_URL       = "https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={}&format=json"
_SCAN_MAX_ITEMS   = 20000
_SCAN_MAX_CHECKS  = 60
_SCAN_TABS        = ("videos", "shorts", "streams")
# Seen in a channel's public grid, so none of these can still be true.
_SCAN_CLEARS      = ("deleted", "private", "unavailable")
# video_id -> when oEmbed last answered for it (this process). Missing videos
# are checked least-recently-checked first, so a repeat scan moves on to the
# ones past the per-scan cap instead of re-checking the same first batch.
_scan_checked     = {}


def _oembed_status(video_id):
    """HTTP status of YouTube's public oEmbed endpoint for a video: 200 when
    it exists, 404 when it doesn't, 401/403 when it's private OR public with
    embedding turned off (so those two can't be told apart). None on a
    network error."""
    req = urllib.request.Request(_OEMBED_URL.format(video_id),
                                 headers={"User-Agent": f"VidVlt/{__version__} (oembed)"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return None


def _oembed_author(video_id):
    """The channel name YouTube's public oEmbed endpoint gives for a video, or
    None (gone, private, embedding off, or no network)."""
    req = urllib.request.Request(_OEMBED_URL.format(video_id),
                                 headers={"User-Agent": f"VidVlt/{__version__} (oembed)"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return _clean_name(_text(json.loads(r.read(65536)).get("author_name"), 200)) or None
    except Exception:
        return None


# Ids asked about this run, so one oEmbed can't answer (members-only, gone)
# isn't asked again until the next start.
_channel_asked = set()


def _fill_missing_channels(video_ids=None):
    """Wanted/ignored entries saved without a channel (the page didn't show
    one) get it from oEmbed, so they land under an artist and their link in
    that artist's All uploads. One small request per entry."""
    conn = get_conn()
    rows = [r["video_id"] for r in conn.execute(
        "SELECT video_id FROM downloaded_videos WHERE status IN ('wanted', 'ignored') "
        "AND (channel_name IS NULL OR channel_name = '') AND COALESCE(source, 'youtube') = 'youtube'")]
    conn.close()
    for vid in rows:
        if (video_ids is not None and vid not in video_ids) or vid in _channel_asked:
            continue
        _channel_asked.add(vid)
        name = _oembed_author(vid)
        if name:
            conn = get_conn()
            conn.execute("UPDATE downloaded_videos SET channel_name = ? WHERE video_id = ? "
                         "AND (channel_name IS NULL OR channel_name = '')", (_alias_credit(name, conn), vid))
            conn.commit()
            conn.close()
        time.sleep(0.3)


@app.post("/channel-scan")
def channel_scan():
    """The userscript read a channel tab's grid (Videos/Shorts/Live) while the
    user had it open: every tile's id and view count. Views only grow, and the
    grid rounds them ("918K"), so a stored count is replaced only by a larger
    one. When the whole tab was loaded, the vault's videos of that channel
    missing from it are checked against oEmbed: a 404 marks them deleted."""
    body       = request.get_json(silent=True) or {}
    channel_id = _channel_id_from(body.get("channel_id"))
    tab        = body.get("tab") if body.get("tab") in _SCAN_TABS else None
    raw        = body.get("items")
    if not isinstance(raw, list):
        return jsonify({"ok": False, "error": "items required"}), 400
    views, titles = {}, {}
    for it in raw[:_SCAN_MAX_ITEMS]:
        vid = _valid_video_id(it.get("video_id")) if isinstance(it, dict) else None
        if vid:
            n = _count(it.get("views"))
            views[vid] = max(n, views.get(vid) or 0) if n is not None else views.get(vid)
            titles[vid] = _text(it.get("title"), 300) or titles.get(vid)
    complete = body.get("complete") is True and bool(channel_id) and bool(tab)

    with _db_lock:
        conn = get_conn()
        # Keep every link the tab showed. A full scan that no longer lists one
        # it showed before marks it gone; one seen again is back.
        gone = 0
        if channel_id and tab:
            scan_at = conn.execute("SELECT CURRENT_TIMESTAMP").fetchone()[0]
            # The grid lists newest first and tiles carry no date, so its
            # order is what the list sorts by.
            for pos, vid in enumerate(views):
                conn.execute('''
                    INSERT INTO channel_uploads (video_id, channel_id, title, tab, pos, first_seen, last_seen)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(video_id) DO UPDATE SET
                        title = COALESCE(excluded.title, channel_uploads.title),
                        pos = excluded.pos, last_seen = excluded.last_seen, gone_at = NULL
                ''', (vid, channel_id, titles.get(vid), tab, pos, scan_at, scan_at))
            if complete:
                gone = conn.execute(
                    "UPDATE channel_uploads SET gone_at = ? WHERE channel_id = ? AND tab = ? AND gone_at IS NULL "
                    "AND video_id NOT IN (SELECT value FROM json_each(?))",
                    (scan_at, channel_id, tab, json.dumps(list(views)))).rowcount
        rows = conn.execute(
            "SELECT video_id, view_count, availability FROM downloaded_videos "
            "WHERE status = 'downloaded' AND video_id IN (SELECT value FROM json_each(?))",
            (json.dumps(list(views)),)).fetchall()
        updated = restored = 0
        for r in rows:
            n = views.get(r["video_id"])
            if n is not None and (r["view_count"] is None or n > r["view_count"]):
                conn.execute("UPDATE downloaded_videos SET view_count = ?, stats_updated_at = CURRENT_TIMESTAMP "
                             "WHERE video_id = ?", (n, r["video_id"]))
                updated += 1
            if r["availability"] in _SCAN_CLEARS:
                conn.execute("UPDATE downloaded_videos SET availability = 'available' WHERE video_id = ?",
                             (r["video_id"],))
                restored += 1

        candidates, artist = [], None
        if complete:
            names = {r["channel_name"] for r in conn.execute(
                "SELECT channel_name FROM channel_ids WHERE channel_id = ?", (channel_id,))}
            artist = ", ".join(sorted(names)) or None
            if names:
                for r in conn.execute(
                        "SELECT video_id, title, channel_name FROM downloaded_videos "
                        "WHERE status = 'downloaded' AND COALESCE(source, 'youtube') = 'youtube' "
                        "AND (availability IS NULL OR availability = 'available') ORDER BY title"):
                    if (r["video_id"] not in views and r["video_id"][-1] in _YT_LAST_CHARS
                            and names.intersection(_artist_names(r["channel_name"]))):
                        candidates.append({"video_id": r["video_id"], "title": r["title"]})
        conn.commit()
        conn.close()

    # Not on this tab: a Short or a stream when another tab was scanned, an
    # unlisted video, a collab on someone else's channel, or gone. oEmbed
    # (YouTube's public embed-info endpoint, one small request each) tells
    # gone apart from the rest.
    deleted, not_public, still_up = [], [], 0
    candidates.sort(key=lambda c: _scan_checked.get(c["video_id"], 0))
    for c in candidates[:_SCAN_MAX_CHECKS]:
        status = _oembed_status(c["video_id"])
        if status is not None:
            _scan_checked[c["video_id"]] = time.time()
        if status == 404:
            _set_availability(c["video_id"], "deleted")
            deleted.append(c)
        elif status in (401, 403):
            not_public.append(c)
        elif status == 200:
            still_up += 1
        time.sleep(0.2)

    return jsonify({
        "ok":         True,
        "seen":       len(views),
        "in_vault":   len(rows),
        "updated":    updated,
        "restored":   restored,
        "complete":   complete,
        "artist":     artist,
        "missing":    len(candidates),
        "checked":    min(len(candidates), _SCAN_MAX_CHECKS),
        "still_up":   still_up,
        "deleted":    deleted,
        "not_public": not_public,
        "kept":       len(views) if channel_id and tab else 0,
        "gone":       gone,
    })


@app.get("/artist-uploads/<path:name>")
def artist_uploads(name):
    """Every YouTube link known for an artist: what channel scans kept, what
    the feed brought in, the artist's vault entries (downloaded, wanted,
    ignored) and the ones removed from the vault since. For keeping links, so
    gone videos are listed too."""
    conn = get_conn()
    ids = [r["channel_id"] for r in conn.execute(
        "SELECT channel_id FROM channel_ids WHERE channel_name = ?", (name,))]
    marks = ",".join("?" * len(ids)) or "NULL"
    like = f"%{name}%"
    credited = lambda credit: name in _artist_names(credit)
    rows = [r for r in conn.execute(f'''
        SELECT u.video_id, u.title, u.tab, u.pos, u.first_seen, u.gone_at, NULL AS published_at,
               u.channel_id IN ({marks}) AS on_channel, u.channel_name
          FROM channel_uploads u WHERE u.channel_id IN ({marks}) OR u.channel_name LIKE ?
        UNION ALL
        SELECT f.video_id, f.title, CASE WHEN f.is_short THEN 'shorts' ELSE 'videos' END,
               NULL, f.found_at, NULL, f.published_at, 1, NULL
          FROM feed_items f WHERE f.channel_id IN ({marks})
    ''', ids + ids + [like] + ids).fetchall() if r["on_channel"] or credited(r["channel_name"])]
    vault = {r["video_id"]: r for r in conn.execute(
        "SELECT video_id, title, channel_name, status, availability, "
        "       COALESCE(recorded_date, downloaded_at) AS dated "
        "FROM downloaded_videos WHERE channel_name LIKE ? AND COALESCE(source, 'youtube') = 'youtube' "
        "AND status IN ('downloaded', 'wanted', 'ignored')", (like,)) if credited(r["channel_name"])}
    # Entries filed under another credit can still be on this channel.
    seen = {r["video_id"] for r in rows} - set(vault)
    if seen:
        for r in conn.execute(
                "SELECT video_id, title, channel_name, status, availability, "
                "       COALESCE(recorded_date, downloaded_at) AS dated "
                "FROM downloaded_videos WHERE video_id IN (SELECT value FROM json_each(?))",
                (json.dumps(list(seen)),)):
            vault[r["video_id"]] = r
    conn.close()

    by_id = {}
    for r in rows:
        cur = by_id.get(r["video_id"])
        if cur is None:
            by_id[r["video_id"]] = {k: r[k] for k in ("video_id", "title", "tab", "pos", "first_seen", "gone_at", "published_at")}
        else:   # in both: keep the scan's gone mark and place, the feed's date, any title
            cur["title"] = cur["title"] or r["title"]
            cur["published_at"] = cur["published_at"] or r["published_at"]
            cur["gone_at"] = cur["gone_at"] or r["gone_at"]
            cur["pos"] = cur["pos"] if cur["pos"] is not None else r["pos"]
    for vid, v in vault.items():
        if vid[-1] not in _YT_LAST_CHARS:
            continue
        by_id.setdefault(vid, {"video_id": vid, "title": None, "tab": "videos", "pos": None,
                               "first_seen": None, "gone_at": None, "published_at": None})
    out = []
    for u in by_id.values():
        v = vault.get(u["video_id"])
        u["status"] = v["status"] if v else None
        u["title"] = u["title"] or (v["title"] if v else None)
        u["dated"] = (v["dated"] if v else None) or u["first_seen"] or ""
        # The vault learned it's gone some other way (a fetch, the oEmbed check).
        if not u["gone_at"] and v and v["availability"] in ("deleted", "private", "unavailable"):
            u["gone_at"] = u["first_seen"] or v["dated"] or "1"
        out.append(u)
    # Feed-only uploads are the newest (the feed lists the latest few), by
    # date; then each scanned tab in its grid order (videos, live, shorts);
    # then what no scan has placed, newest first.
    tabs = {"videos": 0, "streams": 1, "shorts": 2}
    feed = sorted((u for u in out if u["pos"] is None and u["published_at"]),
                  key=lambda u: u["published_at"], reverse=True)
    grid = sorted((u for u in out if u["pos"] is not None), key=lambda u: (tabs.get(u["tab"], 3), u["pos"]))
    rest = sorted((u for u in out if u["pos"] is None and not u["published_at"]),
                  key=lambda u: u["dated"], reverse=True)
    out = feed + grid + rest
    for u in out:
        del u["pos"], u["dated"]
    return jsonify({"ok": True, "linked": bool(ids), "uploads": out})


@app.get("/videos/ids")
def list_video_ids():
    conn = get_conn()
    rows = conn.execute("SELECT video_id, status FROM downloaded_videos").fetchall()
    conn.close()
    downloaded = [r["video_id"] for r in rows if r["status"] == "downloaded"]
    wanted     = [r["video_id"] for r in rows if r["status"] == "wanted"]
    ignored    = [r["video_id"] for r in rows if r["status"] == "ignored"]
    return jsonify({"ids": downloaded, "wanted_ids": wanted, "ignored_ids": ignored})

def _body_str(body, key, limit=500):
    """body[key] as a trimmed, capped string; "" when missing or not a string
    (a number or list from a malformed request must not crash the handler)."""
    v = body.get(key)
    return v.strip()[:limit] if isinstance(v, str) else ""


def _count(v):
    """A scraped count as a non-negative integer, else None. A string or float
    from a bad parse must not land in an integer column and break sorting;
    inf or a value past 2**63 must not crash int() or SQLite."""
    if v is None or isinstance(v, bool):
        return None
    try:
        n = int(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if 0 <= n < 2**63 else None


def _positive_num(v, kind=float):
    """A request value as a finite number above zero, else None: a string,
    list, bool or inf from a malformed request is dropped, not stored."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    # Past 2**63 SQLite can't bind it at all.
    if not math.isfinite(v) or v <= 0 or v >= 2**63:
        return None
    return kind(v)


def _text(v, limit=500):
    """A request value as stored text: strings only (a dict/list from a
    malformed request is dropped, not crashed on), trimmed and capped."""
    return v.strip()[:limit] or None if isinstance(v, str) else None


_BARE_COUNT = re.compile(r"^\d[\d.,\s]*[KMB]?$", re.I)


def _duration(v):
    """A video length in seconds from a request body, or None."""
    try:
        d = float(v)
    except (TypeError, ValueError):
        return None
    return d if math.isfinite(d) and 0 < d < 7 * 86400 else None


def _upsert_mark(video_id, title, channel_name, url, status, duration=None):
    title, url = _text(title), _text(url, 2000)
    if url and not re.match(r"https?://", url, re.I):
        url = None
    # A bare view count ("15K") is what an older userscript sent from a
    # channel's own grid, where cards carry no name. Keep what's stored.
    if channel_name and _BARE_COUNT.match(channel_name):
        channel_name = None
    conn = get_conn()
    channel_name = _alias_credit(channel_name, conn)
    conn.execute('''
        INSERT INTO downloaded_videos (video_id, title, channel_name, url, status, duration_secs)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(video_id) DO UPDATE SET
            title=COALESCE(excluded.title, downloaded_videos.title),
            channel_name=COALESCE(excluded.channel_name, downloaded_videos.channel_name),
            url=COALESCE(excluded.url, downloaded_videos.url),
            duration_secs=COALESCE(excluded.duration_secs, downloaded_videos.duration_secs),
            status=excluded.status
        WHERE downloaded_videos.status NOT IN ('downloaded', 'attached')
    ''', (video_id, title, channel_name, url, status, _duration(duration)))
    conn.commit()
    conn.close()
    if not channel_name:
        threading.Thread(target=_fill_missing_channels, args=({video_id},), daemon=True).start()

@app.post("/want-to-download")
def add_wanted():
    body         = request.get_json(silent=True) or {}
    video_id     = _valid_video_id(body.get("video_id"))
    if not video_id:
        return jsonify({"ok": False, "error": "valid video_id required"}), 400
    _upsert_mark(video_id, body.get("title"), _clean_name(_text(body.get("channel_name"))), body.get("url"), "wanted",
                 body.get("duration_secs"))
    return jsonify({"ok": True})

@app.post("/do-not-want")
def add_ignored():
    body         = request.get_json(silent=True) or {}
    video_id     = _valid_video_id(body.get("video_id"))
    if not video_id:
        return jsonify({"ok": False, "error": "valid video_id required"}), 400
    _upsert_mark(video_id, body.get("title"), _clean_name(_text(body.get("channel_name"))), body.get("url"), "ignored",
                 body.get("duration_secs"))
    return jsonify({"ok": True})

@app.delete("/mark/<vid:video_id>")
def remove_mark(video_id):
    # A wanted/ignored entry can carry tags, playlist items or a soundtrack;
    # those go with it, or they'd point at nothing (and a soundtrack entry
    # would stay hidden for good).
    with _db_lock:
        conn = get_conn()
        with conn:
            row = conn.execute("SELECT status FROM downloaded_videos WHERE video_id = ?", (video_id,)).fetchone()
            if row and row["status"] not in ("downloaded", "attached"):
                _purge_entry(conn, video_id)
        conn.close()
    return jsonify({"ok": True})

@app.get("/wanted")
def list_wanted():
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM downloaded_videos WHERE status='wanted' ORDER BY downloaded_at DESC"
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])

@app.get("/ignored")
def list_ignored():
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM downloaded_videos WHERE status='ignored' ORDER BY downloaded_at DESC"
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])

_LIBRARY_SELECT = '''
    SELECT v.*,
           COALESCE(w.watch_count, 0) AS watch_count,
           w.last_watched_at
    FROM downloaded_videos v
    LEFT JOIN (
        SELECT video_id, COUNT(*) AS watch_count, MAX(updated_at) AS last_watched_at
        FROM watch_sessions WHERE completed = 1 {only}
        GROUP BY video_id
    ) w ON w.video_id = v.video_id
    WHERE v.status='downloaded' {only_v}
'''

# Descriptions are half the library's bytes and only the video page and the
# edit form show one, so the list leaves them out: those ask for their video
# alone (/videos/<id>), and search finds description matches server side.
@app.get("/videos")
def list_videos():
    conn = get_conn()
    rows = conn.execute(_LIBRARY_SELECT.format(only="", only_v="") + " ORDER BY v.downloaded_at DESC").fetchall()
    videos = [dict(r) for r in rows]
    for v in videos:
        v.pop("description", None)
    _attach_tags(conn, videos)
    conn.close()
    return jsonify(videos)

@app.get("/videos/<vid:video_id>")
def get_library_video(video_id):
    """One library video in the shape /videos lists it, description included:
    after an action on one video the page refreshes that card alone."""
    conn = get_conn()
    row = conn.execute(_LIBRARY_SELECT.format(only="AND video_id = ?", only_v="AND v.video_id = ?"),
                       (video_id, video_id)).fetchone()
    if not row:
        conn.close()
        return jsonify({"ok": False, "error": "not in the library"}), 404
    video = dict(row)
    _attach_tags(conn, [video])
    conn.close()
    return jsonify(video)


def _search_fold(s):
    """Text as search compares it: accents dropped, lower case. Same as the
    page's fold() in lib/sort.js, so "beyonce" finds "Beyoncé" both sides."""
    return "".join(c for c in unicodedata.normalize("NFD", s or "")
                   if not unicodedata.category(c).startswith("M")).lower()

# Folding every description takes longer than the search itself, so the folded
# set is kept until the database changes (its file or its -wal file).
_folded_desc_cache = (None, [])

def _folded_descriptions():
    global _folded_desc_cache
    db = get_db_path()
    key = [db]
    for f in (db, db + "-wal"):
        try:
            st = os.stat(f)
            key.append((st.st_mtime_ns, st.st_size))
        except OSError:
            key.append(None)
    key = tuple(key)
    cached_key, folded = _folded_desc_cache
    if cached_key == key:
        return folded
    conn = get_conn()
    rows = conn.execute("SELECT video_id, description FROM downloaded_videos "
                        "WHERE description IS NOT NULL AND description != ''").fetchall()
    conn.close()
    folded = [(r["video_id"], _search_fold(r["description"])) for r in rows]
    _folded_desc_cache = (key, folded)
    return folded

@app.get("/search/descriptions")
def search_descriptions():
    """Ids of the videos whose description holds q. Titles, channels and tags
    are matched in the page; descriptions stay here (see list_videos)."""
    q = _search_fold((request.args.get("q") or "")[:200]).strip()
    if len(q) < 2:
        return jsonify({"ids": []})
    return jsonify({"ids": [vid for vid, text in _folded_descriptions() if q in text]})

_STREAM_MIMES = {
    ".mp4":  "video/mp4",
    ".mkv":  "video/x-matroska",
    ".webm": "video/webm",
    ".avi":  "video/x-msvideo",
    ".mov":  "video/quicktime",
}

@app.get("/stream/<vid:video_id>")
def stream_video(video_id):
    conn = get_conn()
    row  = conn.execute(
        "SELECT file_path FROM downloaded_videos WHERE video_id = ? AND status = 'downloaded'",
        (video_id,)
    ).fetchone()
    conn.close()
    if not row or not row["file_path"]:
        return jsonify({"ok": False, "error": "no file for video"}), 404
    path = _under_media_roots(resolve_media_path(row["file_path"]))
    if not path:
        return jsonify({"ok": False, "error": "file missing on disk"}), 404
    ext  = os.path.splitext(path)[1].lower()
    from flask import send_file
    mime = _STREAM_MIMES.get(ext) or _AUDIO_MIMES.get(ext, "application/octet-stream")
    return send_file(path, mimetype=mime, conditional=True)

# ---------------------------------------------------------------------------
# Alternate audio tracks
#
# Some uploads ship the same picture with a second soundtrack in a separate
# file (a remaster, a quieter mix, a dub). Attaching one to a video lets the
# player mute the video and play that file alongside it instead.
# ---------------------------------------------------------------------------

_AUDIO_MIMES = {
    ".mp3":  "audio/mpeg",
    ".m4a":  "audio/mp4",
    ".aac":  "audio/aac",
    ".opus": "audio/ogg",
    ".ogg":  "audio/ogg",
    ".oga":  "audio/ogg",
    ".flac": "audio/flac",
    ".wav":  "audio/wav",
    ".weba": "audio/webm",
}

# Trailing "-<youtube id>" or "-(123k)" that downloaders append to a name.
_NAME_SUFFIX_RE = re.compile(r"-(?:[A-Za-z0-9_-]{11}|\(\d+k\))$")


def _under_media_roots(path):
    """The real path when it is a file inside a configured media root, else None.

    Every path that arrives from the client and gets opened goes through here:
    the browser must not be able to name an arbitrary file on disk and stream
    it back through the audio endpoint."""
    if not path:
        return None
    try:
        real = os.path.realpath(path)
    except OSError:
        return None
    if not os.path.isfile(real):
        return None
    for root in get_media_roots():
        r = os.path.realpath(root)
        if real == r or real.startswith(r + os.sep):
            return real
    return None


# Folders and files the user picked in a native dialog or scanned for import this
# session. Imports come from anywhere (a Downloads folder), so these count as
# reachable alongside the media roots. Only header-carrying calls add to them.
_picked_paths = set()


def _remember_picked(path):
    if path:
        _picked_paths.add(os.path.realpath(path))


def _import_allowed(path):
    """Like _under_media_roots, but also accepts files picked or scanned for import."""
    real = _under_media_roots(path)
    if real:
        return real
    try:
        real = os.path.realpath(path)
    except (OSError, ValueError):
        return None
    if not os.path.isfile(real):
        return None
    for p in _picked_paths:
        if real == p or real.startswith(p.rstrip(os.sep) + os.sep):
            return real
    return None


def _resolve_audio_path(stored):
    """Same stale-path handling as video files, then the media-root check."""
    return _under_media_roots(resolve_media_path(stored) or stored)


def _norm_stem(path):
    """Filename reduced to comparable words: no extension, no download suffix,
    no punctuation or decoration, lowercased."""
    stem = os.path.splitext(os.path.basename(path))[0]
    stem = _NAME_SUFFIX_RE.sub("", stem)
    return re.sub(r"[\W_]+", " ", stem, flags=re.UNICODE).strip().lower()


def _default_audio_label(path):
    """A short name for a track. Alternate mixes are usually marked by a
    parenthetical at the end of the filename, so prefer that."""
    stem  = _NAME_SUFFIX_RE.sub("", os.path.splitext(os.path.basename(path))[0]).strip()
    parts = re.findall(r"[(\[]([^()\[\]]{1,40})[)\]]", stem)
    return ((parts[-1].strip() if parts else stem)[:60]) or "Alternate"


def _parse_offset(value):
    if value is None:
        return None
    try:
        secs = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(secs):
        return None
    # Beyond a few minutes it is a different recording, not a sync nudge.
    return max(-600.0, min(600.0, secs))


def _ffprobe_duration(path):
    """Container duration in seconds via ffprobe, or None."""
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", path],
                           capture_output=True, text=True, timeout=60)
        return float(r.stdout.strip())
    except Exception:
        return None


def _audio_duration(path):
    try:
        return TinyTag.get(path).duration
    except Exception:
        return None


# Name closeness above which two files are offered as the same recording.
_AUDIO_MATCH_MIN = 0.55


def _audio_suggestions(video_path, attached):
    """Audio files in the library whose name is close to the video's.

    An alternate mix keeps almost the whole title and changes one word, so
    comparing normalised names finds it even when it sits in another folder."""
    if not video_path:
        return []
    target = _norm_stem(video_path)
    if not target:
        return []
    vdir = os.path.dirname(os.path.realpath(video_path))
    seen = {os.path.realpath(p) for p in attached if p}
    out  = []
    for path in {p for paths in _basename_index().values() for p in paths}:
        if not path.lower().endswith(_AUDIO_EXTS):
            continue
        real = os.path.realpath(path)
        if real in seen:
            continue
        # The name index is built once and kept, so it outlives a file that was
        # moved or renamed since. Offering one of those ends in a refusal at
        # attach time, which reads as a button that does nothing.
        if not os.path.isfile(real):
            continue
        score = difflib.SequenceMatcher(None, target, _norm_stem(path)).ratio()
        if os.path.dirname(real) == vdir:
            score += 0.1                       # a sibling file is the usual case
        if score >= _AUDIO_MATCH_MIN:
            out.append({
                "file_path": path,
                "name":      os.path.basename(path),
                "label":     _default_audio_label(path),
                "score":     round(min(score, 1.0), 3),
            })
    out.sort(key=lambda s: (-s["score"], s["name"]))
    out = out[:8]
    for s in out:                              # only the shortlist pays for a tag read
        s["duration_secs"] = _audio_duration(s["file_path"])
    return out


def _track_row(row):
    resolved = _resolve_audio_path(row["file_path"])
    return {
        "id":            row["id"],
        "video_id":      row["video_id"],
        "label":         row["label"] or _default_audio_label(row["file_path"]),
        "file_path":     row["file_path"],
        "offset_secs":   row["offset_secs"],
        "duration_secs": row["duration_secs"],
        "missing":       resolved is None,
        "url":           f"/audio-track/{row['id']}",
    }


def _tracks_for(conn, video_id):
    rows = conn.execute(
        "SELECT * FROM audio_tracks WHERE video_id = ? ORDER BY created_at, id", (video_id,)
    ).fetchall()
    return [_track_row(r) for r in rows]


@app.get("/videos/<vid:video_id>/audio-tracks")
def list_audio_tracks(video_id):
    """Attached tracks, plus files that look like they belong to this video."""
    conn = get_conn()
    vrow = conn.execute(
        "SELECT file_path FROM downloaded_videos WHERE video_id = ?", (video_id,)
    ).fetchone()
    tracks = _tracks_for(conn, video_id)
    conn.close()
    video_path = resolve_media_path(vrow["file_path"]) if vrow else None
    suggest    = request.args.get("suggest") != "0"
    attached   = [t["file_path"] for t in tracks]
    if video_path:
        attached.append(video_path)
    return jsonify({
        "ok": True,
        "tracks": tracks,
        "suggestions": _audio_suggestions(video_path, attached) if suggest else [],
    })


@app.post("/videos/<vid:video_id>/audio-tracks")
def add_audio_track(video_id):
    body = request.get_json(silent=True) or {}
    raw  = _body_str(body, "file_path", 4096)
    if not raw:
        return jsonify({"ok": False, "error": "need file_path"}), 400
    path = _under_media_roots(raw) or _resolve_audio_path(raw)
    if not path:
        # Either a path the user should not be able to name, or one the cached
        # index still believes in. Dropping the index costs one rescan and makes
        # the second attempt tell the truth.
        clear_media_index()
        return jsonify({"ok": False, "error": "file is not inside a media root"}), 400
    if not path.lower().endswith(_AUDIO_EXTS):
        return jsonify({"ok": False, "error": "not an audio file"}), 400
    label  = _body_str(body, "label") or _default_audio_label(path)
    offset = _parse_offset(body.get("offset_secs"))
    duration = _audio_duration(path)      # file read stays outside the DB lock
    with _db_lock:
        conn = get_conn()
        # Only a library video takes a soundtrack: on a wanted mark or a hidden
        # (itself attached) entry, it would vanish from view along with the file's entry.
        if not conn.execute("SELECT 1 FROM downloaded_videos WHERE video_id = ? AND status = 'downloaded'",
                            (video_id,)).fetchone():
            conn.close()
            return jsonify({"ok": False, "error": "video not found"}), 404
        try:
            cur = conn.execute(
                "INSERT INTO audio_tracks (video_id, label, file_path, offset_secs, duration_secs)"
                " VALUES (?, ?, ?, ?, ?)",
                (video_id, label, path, offset or 0.0, duration),
            )
            track_id = cur.lastrowid
        except sqlite3.IntegrityError:
            conn.close()
            return jsonify({"ok": False, "error": "already attached"}), 409
        # The file was its own library entry until now. As a soundtrack it lives
        # under this video instead, so the entry drops out of the library; its
        # history and tags stay, and detaching brings it back.
        hidden = [r for r in _entries_for_file(conn, path, "downloaded") if r["video_id"] != video_id]
        for r in hidden:
            conn.execute("UPDATE downloaded_videos SET status = 'attached' WHERE video_id = ?", (r["video_id"],))
        conn.commit()
        row = conn.execute("SELECT * FROM audio_tracks WHERE id = ?", (track_id,)).fetchone()
        conn.close()
    return jsonify({"ok": True, "track": _track_row(row),
                    "hidden": [{"video_id": r["video_id"], "title": r["title"]} for r in hidden]})


@app.patch("/audio-tracks/<int:track_id>")
def update_audio_track(track_id):
    body = request.get_json(silent=True) or {}
    with _db_lock:
        conn = get_conn()
        cur  = conn.execute("SELECT * FROM audio_tracks WHERE id = ?", (track_id,)).fetchone()
        if not cur:
            conn.close()
            return jsonify({"ok": False, "error": "not found"}), 404
        label  = (_body_str(body, "label") or None) if "label" in body else cur["label"]
        offset = cur["offset_secs"]
        if "offset_secs" in body:
            parsed = _parse_offset(body.get("offset_secs"))
            if parsed is None:
                conn.close()
                return jsonify({"ok": False, "error": "bad offset_secs"}), 400
            offset = parsed
        conn.execute("UPDATE audio_tracks SET label = ?, offset_secs = ? WHERE id = ?",
                     (label, offset, track_id))
        conn.commit()
        row = conn.execute("SELECT * FROM audio_tracks WHERE id = ?", (track_id,)).fetchone()
        conn.close()
    return jsonify({"ok": True, "track": _track_row(row)})


def _restore_detached_audio(conn, file_path):
    """Back in the library once no video keeps the file as a soundtrack.
    Call after its audio_tracks row is gone; returns the restored entries."""
    path = resolve_media_path(file_path) or file_path
    if _is_attached_track(path, conn):
        return []
    restored = _entries_for_file(conn, path, "attached")
    for r in restored:
        conn.execute("UPDATE downloaded_videos SET status = 'downloaded' WHERE video_id = ?", (r["video_id"],))
    return restored


@app.delete("/audio-tracks/<int:track_id>")
def delete_audio_track(track_id):
    """Detach only. The audio file itself is left alone on disk."""
    with _db_lock:
        conn = get_conn()
        row = conn.execute("SELECT file_path FROM audio_tracks WHERE id = ?", (track_id,)).fetchone()
        conn.execute("DELETE FROM audio_tracks WHERE id = ?", (track_id,))
        restored = _restore_detached_audio(conn, row["file_path"]) if row else []
        conn.commit()
        conn.close()
    return jsonify({"ok": True, "restored": [r["video_id"] for r in restored]})


@app.get("/audio-track/<int:track_id>")
def stream_audio_track(track_id):
    conn = get_conn()
    row  = conn.execute("SELECT file_path FROM audio_tracks WHERE id = ?", (track_id,)).fetchone()
    conn.close()
    if not row:
        return jsonify({"ok": False, "error": "no such track"}), 404
    path = _resolve_audio_path(row["file_path"])
    if not path:
        return jsonify({"ok": False, "error": "file missing on disk"}), 404
    ext = os.path.splitext(path)[1].lower()
    from flask import send_file
    return send_file(path, mimetype=_AUDIO_MIMES.get(ext, "application/octet-stream"), conditional=True)


# ---------------------------------------------------------------------------
# Watch history
# ---------------------------------------------------------------------------

# A session only counts as "watched" once the user has actually played at
# least this fraction of the video (accumulated playtime, not seek position).
WATCHED_THRESHOLD = 0.7
# Ignore trivially short sessions even when duration is unknown.
MIN_WATCHED_SECS = 30

@app.post("/watch-progress/<vid:video_id>")
def watch_progress(video_id):
    # A session belongs to the library it started in. After a profile switch,
    # the player's last flush (pagehide) or another open tab still reports on
    # it; the update goes back there, not into whichever library is active now.
    body = request.get_json(silent=True) or {}
    pid  = _existing_profile(body.get("profile")) or load_config()["active_profile"]
    with _pinned_profile(pid):
        out, code = _record_progress(video_id, body)
    if code == 200:
        out["profile"] = pid
    return jsonify(out), code


def _existing_profile(profile_id):
    """profile_id when it names a profile whose database exists, else None:
    never create an empty library on an unmounted drive."""
    if not isinstance(profile_id, str):
        return None
    for p in _read_raw_config()["profiles"]:
        if p.get("id") == profile_id:
            data = _profile_defaults(dict(p))["data_directory"]
            return profile_id if os.path.isfile(os.path.join(data, "videos.db")) else None
    return None


def _record_progress(video_id, body):
    try:
        session_id    = _positive_num(body.get("session_id"), int)
        watched_secs  = max(0.0, float(body.get("watched_secs") or 0))
        position_secs = max(0.0, float(body.get("position_secs") or 0))
        duration_secs = float(body["duration_secs"]) if body.get("duration_secs") else None
        # float() takes "inf"/"nan"; stored, they'd turn stats into invalid JSON.
        if not all(math.isfinite(x) for x in (watched_secs, position_secs, duration_secs or 0)):
            raise ValueError
    except (TypeError, ValueError):
        return {"ok": False, "error": "bad numbers"}, 400

    with _db_lock:
        conn = get_conn()
        if session_id:
            row = conn.execute("SELECT watched_secs, duration_secs FROM watch_sessions WHERE id = ? AND video_id = ?",
                               (session_id, video_id)).fetchone()
            # Posts can land out of order (interval + pagehide): never go backwards.
            if row:
                watched_secs  = max(watched_secs, row["watched_secs"] or 0)
                duration_secs = duration_secs or row["duration_secs"]
        if not duration_secs:
            # The player didn't know the length yet: the library does. Only with
            # no length anywhere does a fixed minimum stand in for "most of it".
            v = conn.execute("SELECT duration_secs FROM downloaded_videos WHERE video_id = ?", (video_id,)).fetchone()
            known = v["duration_secs"] if v else None
        else:
            known = duration_secs
        if known:
            completed = 1 if watched_secs >= known * WATCHED_THRESHOLD else 0
        else:
            completed = 1 if watched_secs >= MIN_WATCHED_SECS else 0

        if session_id:
            conn.execute('''
                UPDATE watch_sessions SET
                    watched_secs  = ?,
                    position_secs = ?,
                    duration_secs = COALESCE(?, duration_secs),
                    completed     = MAX(completed, ?),
                    updated_at    = CURRENT_TIMESTAMP
                WHERE id = ? AND video_id = ?
            ''', (watched_secs, position_secs, duration_secs, completed, session_id, video_id))
        else:
            # A player still running on a deleted entry must not leave history behind.
            if not conn.execute("SELECT 1 FROM downloaded_videos WHERE video_id = ? AND status = 'downloaded'",
                                (video_id,)).fetchone():
                conn.close()
                return {"ok": False, "error": "video not found"}, 404
            cur = conn.execute('''
                INSERT INTO watch_sessions (video_id, watched_secs, position_secs, duration_secs, completed)
                VALUES (?, ?, ?, ?, ?)
            ''', (video_id, watched_secs, position_secs, duration_secs, completed))
            session_id = cur.lastrowid
        conn.commit()
        conn.close()

    return {"ok": True, "session_id": session_id, "completed": bool(completed)}, 200

@app.get("/watch-history")
def watch_history():
    # SQLite reads a negative LIMIT as "no limit"; junk is the default.
    limit = request.args.get("limit", 50, type=int) or 50
    limit = max(1, min(limit, 200))
    conn = get_conn()
    rows = conn.execute('''
        SELECT s.id, s.video_id, s.started_at, s.updated_at,
               s.watched_secs, s.position_secs, s.duration_secs, s.completed,
               v.title, v.channel_name
        FROM watch_sessions s
        LEFT JOIN downloaded_videos v ON v.video_id = s.video_id
        WHERE s.completed = 1
        ORDER BY s.updated_at DESC
        LIMIT ?
    ''', (limit,)).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])

# Where "pick up where you left off" may land: not so early that the jump saves
# nothing, not so late that the next thing is the end card.
RESUME_MIN_SECS  = 30
RESUME_TAIL_SECS = 30
RESUME_MAX_FRAC  = 0.95

@app.get("/videos/<vid:video_id>/resume")
def resume_point(video_id):
    """The spot the last session stopped at, or null when it isn't worth a jump."""
    conn = get_conn()
    row = conn.execute('''
        SELECT s.position_secs, COALESCE(s.duration_secs, v.duration_secs) AS duration_secs
        FROM watch_sessions s
        LEFT JOIN downloaded_videos v ON v.video_id = s.video_id
        WHERE s.video_id = ?
        ORDER BY s.updated_at DESC, s.id DESC
        LIMIT 1
    ''', (video_id,)).fetchone()
    conn.close()
    pos = row["position_secs"] if row else None
    dur = row["duration_secs"] if row else None
    if not pos or pos < RESUME_MIN_SECS:
        pos = None
    elif dur and (pos > dur - RESUME_TAIL_SECS or pos > dur * RESUME_MAX_FRAC):
        pos = None
    return jsonify({"ok": True, "position_secs": pos})

@app.delete("/watch-history/<vid:video_id>")
def clear_watch_history(video_id):
    conn = get_conn()
    conn.execute("DELETE FROM watch_sessions WHERE video_id = ?", (video_id,))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

# ---------------------------------------------------------------------------
# Playlists
# ---------------------------------------------------------------------------

@app.get("/playlists")
def list_playlists():
    if _wants_html():
        return _spa()  # browser navigating to the playlists page, not an API call
    conn = get_conn()
    rows = conn.execute('''
        SELECT p.id, p.name, p.created_at, COUNT(v.video_id) AS video_count,
               GROUP_CONCAT(v.video_id, char(31)) AS video_ids_joined,
               (SELECT pi2.video_id FROM playlist_items pi2
                JOIN downloaded_videos v2 ON v2.video_id = pi2.video_id AND v2.status = 'downloaded'
                WHERE pi2.playlist_id = p.id
                ORDER BY pi2.added_at ASC, pi2.rowid ASC LIMIT 1) AS cover_id
        FROM playlists p
        LEFT JOIN playlist_items pi ON pi.playlist_id = p.id
        LEFT JOIN downloaded_videos v ON v.video_id = pi.video_id AND v.status = 'downloaded'
        GROUP BY p.id
        ORDER BY p.created_at ASC
    ''').fetchall()
    conn.close()
    # Which videos each one holds, so an "Add to playlist" menu can tick them.
    out = []
    for r in rows:
        d = dict(r)
        joined = d.pop("video_ids_joined")
        d["video_ids"] = joined.split(chr(31)) if joined else []
        out.append(d)
    return jsonify(out)

@app.post("/playlists")
def create_playlist():
    body = request.get_json(silent=True) or {}
    name = _body_str(body, "name")
    if not name:
        return jsonify({"ok": False, "error": "name required"}), 400
    conn = get_conn()
    cur  = conn.execute("INSERT INTO playlists (name) VALUES (?)", (name,))
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return jsonify({"ok": True, "id": new_id, "name": name})

@app.delete("/playlists/<int:playlist_id>")
def delete_playlist(playlist_id):
    conn = get_conn()
    conn.execute("DELETE FROM playlist_items WHERE playlist_id = ?", (playlist_id,))
    conn.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

@app.get("/playlists/<int:playlist_id>")
def get_playlist(playlist_id):
    conn = get_conn()
    pl = conn.execute("SELECT * FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
    if not pl:
        conn.close()
        return jsonify({"ok": False, "error": "not found"}), 404
    rows = conn.execute('''
        SELECT v.*, pi.added_at AS playlist_added_at,
               COALESCE(w.watch_count, 0) AS watch_count, w.last_watched_at
        FROM playlist_items pi
        JOIN downloaded_videos v ON v.video_id = pi.video_id AND v.status = 'downloaded'
        LEFT JOIN (
            SELECT video_id, COUNT(*) AS watch_count, MAX(updated_at) AS last_watched_at
            FROM watch_sessions WHERE completed = 1 GROUP BY video_id
        ) w ON w.video_id = v.video_id
        WHERE pi.playlist_id = ?
        ORDER BY pi.added_at ASC, pi.rowid ASC
    ''', (playlist_id,)).fetchall()
    videos = [dict(r) for r in rows]
    _attach_tags(conn, videos)
    conn.close()
    return jsonify({"ok": True, "playlist": dict(pl), "videos": videos})

@app.post("/playlists/<int:playlist_id>/videos")
def add_playlist_video(playlist_id):
    body     = request.get_json(silent=True) or {}
    video_id = _valid_video_id(body.get("video_id"))
    if not video_id:
        return jsonify({"ok": False, "error": "valid video_id required"}), 400
    conn = get_conn()
    if not conn.execute("SELECT 1 FROM playlists WHERE id = ?", (playlist_id,)).fetchone():
        conn.close()
        return jsonify({"ok": False, "error": "playlist not found"}), 404
    if not conn.execute("SELECT 1 FROM downloaded_videos WHERE video_id = ?", (video_id,)).fetchone():
        conn.close()
        return jsonify({"ok": False, "error": "video not found"}), 404
    cur = conn.execute(
        "INSERT OR IGNORE INTO playlist_items (playlist_id, video_id) VALUES (?, ?)",
        (playlist_id, video_id)
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "added": cur.rowcount > 0})  # False: it was already there

@app.delete("/playlists/<int:playlist_id>/videos/<vid:video_id>")
def remove_playlist_video(playlist_id, video_id):
    conn = get_conn()
    conn.execute(
        "DELETE FROM playlist_items WHERE playlist_id = ? AND video_id = ?",
        (playlist_id, video_id)
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

def _csv_cell(v):
    """Spreadsheets run a cell starting with = + - @ as a formula: a video id
    like "-B6nJSEpSbI" turns into #NAME?, a crafted title into a formula.
    A leading apostrophe keeps it text."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


EXPORT_FIELDS = [
    "video_id", "title", "channel_name", "url", "file_path",
    "genre", "description", "recorded_date", "duration_secs",
    "file_size_bytes", "downloaded_at", "view_count", "like_count",
    "stats_updated_at", "status", "source", "tags",
]

def _export_rows():
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM downloaded_videos ORDER BY downloaded_at DESC"
    ).fetchall()
    videos = [dict(r) for r in rows]
    _attach_tags(conn, videos)
    segs = conn.execute('''
        SELECT s.id, s.video_id, s.start_secs, s.end_secs, s.title, s.source,
               GROUP_CONCAT(t.name, '; ') AS tag_names
        FROM segments s
        LEFT JOIN segment_tags st ON st.segment_id = s.id
        LEFT JOIN tags t ON t.id = st.tag_id
        GROUP BY s.id ORDER BY s.video_id, s.start_secs
    ''').fetchall()
    conn.close()
    by_video = {}
    for r in segs:
        d = dict(r)
        d["tags"] = [n for n in (d.pop("tag_names") or "").split("; ") if n]
        by_video.setdefault(d.pop("video_id"), []).append(d)
    for v in videos:
        v["segments"] = by_video.get(v["video_id"], [])
        v["tags"]     = [t["name"] for t in v["tags"]]          # names only; CSV-friendly
    return videos

@app.get("/export/json")
def export_json():
    resp = Response(
        json.dumps(_export_rows(), indent=2, ensure_ascii=False),
        mimetype="application/json",
    )
    resp.headers["Content-Disposition"] = 'attachment; filename="vidvlt-export.json"'
    return resp

@app.get("/export/csv")
def export_csv():
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=EXPORT_FIELDS, extrasaction="ignore")
    writer.writeheader()
    writer.writerows({k: _csv_cell(v) for k, v in {**r, "tags": "; ".join(r["tags"])}.items()}
                     for r in _export_rows())
    # BOM so Excel detects UTF-8
    resp = Response("\ufeff" + buf.getvalue(), mimetype="text/csv")
    resp.headers["Content-Disposition"] = 'attachment; filename="vidvlt-export.csv"'
    return resp

@app.get("/userscript/vidvlt.user.js")
@app.get("/vidvlt.user.js")
# Where copies installed before the rename (ChannelVault) check for updates.
@app.get("/userscript/channelvault.user.js")
def serve_userscript():
    userscript_path = USERSCRIPT_DIR
    response = send_from_directory(
        os.path.abspath(userscript_path),
        "vidvlt.user.js",
        mimetype="application/javascript"
    )
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

@app.post("/videos/manual")
def add_video_manual():
    body      = request.get_json(silent=True) or {}
    raw_id    = _text(body.get("video_id")) or ""
    url       = _text(body.get("url"), 2000) or ""
    file_path = _text(body.get("file_path"), 4096) or ""

    if url and not re.match(r"https?://", url, re.I):
        return jsonify({"ok": False, "error": "url must be an http(s) link"}), 400

    # extract bare ID if caller passed a full URL
    m = re.search(r"[?&]v=([A-Za-z0-9_-]{11})", raw_id) or \
        re.search(r"youtu\.be/([A-Za-z0-9_-]{11})", raw_id) or \
        re.search(r"/(?:shorts|embed|v)/([A-Za-z0-9_-]{11})", raw_id)
    video_id = _valid_video_id(m.group(1) if m else raw_id)
    source   = None
    # The edit dialog only ever updates the entry it was opened on.
    editing  = bool(body.get("edit"))
    if editing:
        if not video_id:
            return jsonify({"ok": False, "error": "video_id is required"}), 400
        conn = get_conn()
        exists = conn.execute("SELECT 1 FROM downloaded_videos WHERE video_id=?", (video_id,)).fetchone()
        conn.close()
        if not exists:
            return jsonify({"ok": False, "error": "Video not found"}), 404
    if video_id:
        conn = get_conn()
        row  = conn.execute("SELECT source FROM downloaded_videos WHERE video_id=?", (video_id,)).fetchone()
        conn.close()
        # Editing an existing entry keeps its source; a new bare id is YouTube's.
        if not row:
            source = "youtube" if video_id[-1] in _YT_LAST_CHARS else None
            if not source:
                return jsonify({"ok": False, "error": "not a YouTube video id"}), 400
    else:
        # Not YouTube: a link to another site, or just a file on disk.
        video_id, source = _entry_id(url)
        # A file already carrying a link or local: marker keeps the id the
        # tracker gives it, or adding it here would make a second entry.
        if not video_id and file_path and os.path.isfile(file_path):
            try:
                video_id, source = _entry_id(_read_meta(file_path).get("url"))
            except Exception:
                pass
        if not video_id and file_path:
            video_id, source = _mint_id(_LOCAL_PREFIX + os.path.realpath(file_path)), "local"
        if not video_id:
            return jsonify({"ok": False, "error": "needs a video link or a local file"}), 400

    if not url and source == "youtube":
        url = f"https://www.youtube.com/watch?v={video_id}"

    # A file on disk must be one the user can reach through the app anyway. A
    # path that doesn't exist (another machine's drive) is only stored, and an
    # entry keeping the path it already has is left alone.
    if file_path and os.path.exists(file_path) and not _import_allowed(file_path):
        conn = get_conn()
        row  = conn.execute("SELECT file_path FROM downloaded_videos WHERE video_id=?", (video_id,)).fetchone()
        conn.close()
        if not row or row["file_path"] != file_path:
            return jsonify({"ok": False, "error": "file is not inside a media folder"}), 400

    with _db_lock:
        conn = get_conn()
        before = conn.execute("SELECT channel_name FROM downloaded_videos WHERE video_id=?", (video_id,)).fetchone()
        conn.execute('''
            INSERT INTO downloaded_videos
                (video_id, title, channel_name, url, file_path,
                 genre, description, recorded_date, duration_secs, file_size_bytes, source, status)
            VALUES (:id, :title, :channel, :url, :path, :genre, :desc, :date, :dur, :size,
                    COALESCE(:source, 'youtube'), 'downloaded')
            ON CONFLICT(video_id) DO UPDATE SET
                title            = COALESCE(excluded.title, downloaded_videos.title),
                channel_name     = COALESCE(excluded.channel_name, downloaded_videos.channel_name),
                url              = COALESCE(excluded.url, downloaded_videos.url),
                file_path        = COALESCE(excluded.file_path, downloaded_videos.file_path),
                -- An edit can empty these; adding a file again only fills gaps.
                genre            = CASE WHEN :edit THEN excluded.genre
                                        ELSE COALESCE(excluded.genre, downloaded_videos.genre) END,
                description      = CASE WHEN :edit THEN excluded.description
                                        ELSE COALESCE(excluded.description, downloaded_videos.description) END,
                recorded_date    = CASE WHEN :edit THEN excluded.recorded_date
                                        ELSE COALESCE(excluded.recorded_date, downloaded_videos.recorded_date) END,
                duration_secs    = COALESCE(excluded.duration_secs, downloaded_videos.duration_secs),
                file_size_bytes  = COALESCE(excluded.file_size_bytes, downloaded_videos.file_size_bytes),
                -- An edit keeps the original download date and a hidden (attached)
                -- audio entry stays hidden; wanted/ignored still get promoted.
                downloaded_at    = CASE WHEN downloaded_videos.status IN ('downloaded', 'attached')
                                        THEN downloaded_videos.downloaded_at ELSE CURRENT_TIMESTAMP END,
                status           = CASE WHEN downloaded_videos.status = 'attached'
                                        THEN 'attached' ELSE 'downloaded' END
        ''', {
            "id":      video_id,
            "title":   _text(body.get("title")),
            "channel": _alias_credit(_clean_name(_text(body.get("channel_name")))),
            "url":     url or None,
            "path":    file_path or None,
            "genre":   _text(body.get("genre")),
            "desc":    _text(body.get("description"), 20000),
            "date":    _text(body.get("recorded_date"), 32),
            "dur":     _positive_num(body.get("duration_secs")),
            "size":    _positive_num(body.get("file_size_bytes"), int),
            "source":  source,
            "edit":    editing,
        })
        conn.commit()
        after = conn.execute("SELECT channel_name FROM downloaded_videos WHERE video_id=?", (video_id,)).fetchone()
        conn.close()
    # A changed credit: the thumbnail follows to the new artist folders now, not
    # at the next scan or restart.
    if before and before["channel_name"] != after["channel_name"]:
        sync_artist_folders()

    # Nothing will ever fetch a thumbnail for a non-YouTube entry: take a frame.
    if source and source != "youtube" and os.path.isfile(file_path):
        artist = _body_str(body, "channel_name")
        for name in _artist_names(artist):
            artist_dir = os.path.join(get_artist_thumbs_dir(), _safe_dirname(name))
            dest_base  = os.path.join(artist_dir, video_id)
            if any(os.path.exists(dest_base + e) for e in (".jpg", ".jpeg", ".webp", ".png")):
                continue
            os.makedirs(artist_dir, exist_ok=True)
            side = _sidecar_thumb(file_path)
            if side:
                shutil.copy2(side, dest_base + os.path.splitext(side)[1])
            elif not _extract_cover(file_path, dest_base):
                _grab_frame(file_path, dest_base + ".jpg", _read_meta(file_path).get("duration"))

    return jsonify({"ok": True, "video_id": video_id, "source": source})


@app.post("/read-file-tags")
def read_file_tags():
    body      = request.get_json(silent=True) or {}
    file_path = _body_str(body, "file_path", 4096)
    if not file_path or not os.path.isfile(file_path):
        return jsonify({"ok": False, "error": "File not found"}), 404
    if not _import_allowed(file_path):
        return jsonify({"ok": False, "error": "Not in a media or import folder"}), 403
    try:
        try:
            meta = _meta_from_tinytag(file_path)
        except Exception:
            meta = None
        if not meta or not meta.get("url"):
            meta = _meta_from_ffprobe(file_path)
    except Exception as e:
        return jsonify({"ok": False, "error": _clean_err(e)}), 500

    url              = meta.get("url") or ""
    video_id, source = _entry_id(url)
    if source == "local":
        url = ""

    return jsonify({
        "ok":           True,
        "video_id":     video_id,
        "title":        meta.get("title"),
        "channel_name": meta.get("artist"),
        "url":          url or (f"https://www.youtube.com/watch?v={video_id}" if source == "youtube" else None),
        "source":       source,
        "genre":        meta.get("genre"),
        "description":  meta.get("description"),
        "recorded_date":meta.get("recorded_date"),
        "duration_secs":meta.get("duration"),
    })


# ---------------------------------------------------------------------------
# yt-dlp invocation
# ---------------------------------------------------------------------------

# Runtimes yt-dlp can drive, highest priority first. Only "deno" is enabled by
# default, so an installed node/bun is invisible unless we pass --js-runtimes.
_JS_RUNTIMES = ("deno", "node", "quickjs", "bun")


def _js_runtime_args():
    """--js-runtimes flags for whichever runtime is configured or on PATH.

    Without one, YouTube's "n" challenge cannot be solved and a fetch that got
    past the age gate still fails with "The page needs to be reloaded".
    """
    configured = _check_js_runtime(load_config().get("ytdlp_js_runtime"))
    if configured:
        return ["--js-runtimes", configured]

    found = []
    for name in _JS_RUNTIMES:
        path = shutil.which(name)
        if path:
            found.append(f"{name}:{path}")
    return [arg for f in found for arg in ("--js-runtimes", f)]


def _check_js_runtime(value):
    """value as a --js-runtimes argument ("node" or "node:/path/to/node"), else None.

    Accepts a runtime name, name:path, or a bare path. A path must be an existing
    executable named after its runtime, so the setting can't run any binary."""
    value = (value or "").strip()
    if value in _JS_RUNTIMES:
        return value
    name, sep, path = value.partition(":")
    if not sep:
        name, path = "", value
    path = os.path.expanduser(path.strip())
    base = os.path.basename(path.rstrip("/")).lower()
    base = base[:-4] if base.endswith(".exe") else base
    name = name.strip() or base
    if name not in _JS_RUNTIMES or base != name:
        return None
    if not (os.path.isfile(path) and os.access(path, os.X_OK)):
        return None
    return f"{name}:{path}"


# Browsers yt-dlp reads cookies from, optionally with a ":profile" suffix.
_COOKIE_BROWSER_RE = re.compile(
    r"(?:brave|chrome|chromium|edge|firefox|opera|safari|vivaldi|whale)(?::[^\x00-\x1f]+)?")


# Where Firefox keeps profiles.ini: the classic folder, the newer XDG one, the
# Snap and Flatpak sandboxes, then macOS and Windows.
_FIREFOX_ROOTS = (
    "~/.mozilla/firefox",
    "~/.config/mozilla/firefox",
    "~/snap/firefox/common/.mozilla/firefox",
    "~/.var/app/org.mozilla.firefox/.mozilla/firefox",
    "~/Library/Application Support/Firefox",
    os.path.join(os.environ.get("APPDATA", "~"), "Mozilla", "Firefox"),
)


def _youtube_signed_in(profile_dir):
    """True if this Firefox profile holds a YouTube login cookie.

    Firefox keeps the file open, so read a copy (with its write-ahead log,
    where the newest cookies sit) rather than the live one.
    """
    src = os.path.join(profile_dir, "cookies.sqlite")
    if not os.path.isfile(src):
        return False
    try:
        with tempfile.TemporaryDirectory() as tmp:
            for ext in ("", "-wal"):
                if os.path.isfile(src + ext):
                    shutil.copyfile(src + ext, os.path.join(tmp, "cookies.sqlite" + ext))
            con = sqlite3.connect(os.path.join(tmp, "cookies.sqlite"))
            try:
                return con.execute(
                    "SELECT 1 FROM moz_cookies WHERE host LIKE '%youtube.com' AND name = 'LOGIN_INFO' LIMIT 1"
                ).fetchone() is not None
            finally:
                con.close()
    except Exception:
        return False


def _firefox_profiles():
    """Firefox profiles on this machine: [{name, path, signed_in}].

    yt-dlp given plain "firefox" reads whichever profile was used last, which
    is the wrong one as soon as there is more than one. Naming the folder pins it.
    """
    out, seen = [], set()
    for root in _FIREFOX_ROOTS:
        root = os.path.expanduser(root)
        ini = os.path.join(root, "profiles.ini")
        if not os.path.isfile(ini):
            continue
        cp = configparser.ConfigParser(interpolation=None)
        try:
            cp.read(ini, encoding="utf-8")
        except Exception:
            continue
        # [Install…] Default= is the profile a plain "firefox" launch opens. Its
        # Name is often not "default" (that is usually an old, unused one).
        opens = {os.path.realpath(os.path.join(root, cp.get(sec, "Default")))
                 for sec in cp.sections() if sec.startswith("Install") and cp.has_option(sec, "Default")}
        for sec in cp.sections():
            if not sec.startswith("Profile") or not cp.has_option(sec, "Path"):
                continue
            rel  = cp.get(sec, "Path")
            path = os.path.join(root, rel) if cp.get(sec, "IsRelative", fallback="1") == "1" else rel
            path = os.path.realpath(path)
            if path in seen or not os.path.isdir(path):
                continue
            seen.add(path)
            out.append({"name": cp.get(sec, "Name", fallback=os.path.basename(path)),
                        "path": path, "signed_in": _youtube_signed_in(path),
                        "opens_by_default": path in opens})
    return out


def _cookie_args():
    """--cookies-from-browser flags, if a browser is configured.

    Age-restricted videos ("Sign in to confirm your age") cannot be fetched at
    all without a signed-in cookie jar; no player client bypasses it.
    """
    browser = (load_config().get("ytdlp_cookies_from_browser") or "").strip()
    return ["--cookies-from-browser", browser] if _COOKIE_BROWSER_RE.fullmatch(browser) else []


def _ytdlp(*args, timeout=45):
    """Run yt-dlp with the configured cookie jar and JS runtime."""
    cmd = ["yt-dlp", "--no-update"] + _cookie_args() + _js_runtime_args() + list(args)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _ytdlp_error(stderr):
    """The last ERROR line yt-dlp printed, trimmed for display."""
    for line in reversed((stderr or "").splitlines()):
        line = line.strip()
        if line.startswith("ERROR:"):
            line = line[len("ERROR:"):].strip()
            # Drop the "[youtube] <id>: " prefix and the trailing help links.
            line = re.sub(r"^\[[^\]]+\]\s*[A-Za-z0-9_-]{11}:\s*", "", line)
            line = re.split(r"\s+(?:Use --cookies|See\s+https?://)", line)[0]
            return _clean_err(line)[:300]
    return "yt-dlp failed"


def _ytdlp_formats_hint(text):
    """Why yt-dlp saw no streams, from its warnings, or None.

    YouTube changes its player now and then; until yt-dlp catches up, the
    challenge that unlocks the stream URLs can't be solved and only the
    storyboard images are left: "Requested format is not available"."""
    t = text or ""
    if "n challenge solving failed" in t or "Error solving n challenge" in t:
        return ("yt-dlp could not solve YouTube's player challenge (YouTube changed its player): "
                "update yt-dlp, then retry")
    if "Only images are available" in t:
        return "YouTube gave yt-dlp no video or audio streams, only preview images: update yt-dlp, then retry"
    return None


def _classify_unavailable(text):
    """Map a yt-dlp error message to an availability state, or None if it looks transient."""
    t = (text or "").lower()
    # Throttling and bot checks wear YouTube's "Video unavailable" wording too
    # ("This content isn't available, try again later"). Never mark those.
    if any(m in t for m in ("try again later", "rate-limit", "rate limit", "too many requests",
                            "http error 429", "not a bot", "temporarily")):
        return None
    if "private video" in t or "this video is private" in t:
        return "private"
    if ("members-only" in t or "members only" in t or "join this channel" in t):
        return "members"
    if "not available in your country" in t or "geo" in t and "restrict" in t:
        return "geo"
    if ("video unavailable" in t or "no longer available" in t
            or "has been removed" in t or "removed by the uploader" in t
            or "account associated with this video has been terminated" in t
            or "account associated with this video has been closed" in t
            or "this video has been removed" in t
            or "video has been deleted" in t):
        return "deleted"
    # Age-gated. Only a signed-in cookie jar gets past it, so without one this is
    # permanent, not transient — mark it so the video stops sitting at the top of
    # the "oldest fetch" list forever. Configuring cookies clears the mark.
    if "confirm your age" in t and not _cookie_args():
        return "age"
    # Other failures (network, rate limit, bot check) are likely transient → don't mark.
    return None


def _set_availability(video_id, availability):
    with _db_lock:
        conn = get_conn()
        conn.execute(
            "UPDATE downloaded_videos SET availability = ? WHERE video_id = ?",
            (availability, video_id),
        )
        conn.commit()
        conn.close()


def _not_youtube(video_id):
    """An error response when this entry isn't a YouTube video, else None."""
    conn = get_conn()
    row  = conn.execute("SELECT source FROM downloaded_videos WHERE video_id=?", (video_id,)).fetchone()
    conn.close()
    if (row and (row["source"] or "youtube") != "youtube") or video_id[-1] not in _YT_LAST_CHARS:
        return jsonify({"ok": False, "error": "not a YouTube video"}), 400
    return None


@app.post("/fetch-metadata/<vid:video_id>")
def fetch_metadata(video_id):
    import json as _json
    if (err := _not_youtube(video_id)):
        return err
    url = f"https://www.youtube.com/watch?v={video_id}"
    try:
        result = _ytdlp("--dump-json", "--no-download", "--no-playlist", url, timeout=60)
        if result.returncode != 0:
            reason       = _ytdlp_error(result.stderr)
            availability = _classify_unavailable(result.stderr)
            if availability:
                _set_availability(video_id, availability)
                return jsonify({"ok": False, "error": reason, "availability": availability}), 200
            return jsonify({"ok": False, "error": reason}), 502
        info = _json.loads(result.stdout)
    except Exception as e:
        return jsonify({"ok": False, "error": _clean_err(e)}), 500

    upload_date = info.get("upload_date")  # YYYYMMDD
    recorded_date = f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:]}" if upload_date and len(upload_date) == 8 else None

    # The file's own credit (collabs "A, B", a name from before a channel
    # rename) and its real length win; the fetch only fills them when missing.
    with _db_lock:
        conn = get_conn()
        conn.execute('''
            UPDATE downloaded_videos SET
                title          = COALESCE(?, title),
                channel_name   = COALESCE(NULLIF(TRIM(channel_name), ''), ?),
                url            = COALESCE(?, url),
                description    = COALESCE(?, description),
                recorded_date  = COALESCE(?, recorded_date),
                duration_secs  = COALESCE(duration_secs, ?),
                view_count     = COALESCE(?, view_count),
                like_count     = COALESCE(?, like_count),
                stats_updated_at = CURRENT_TIMESTAMP,
                availability   = 'available'
            WHERE video_id = ?
        ''', (
            info.get("title") or None,
            _alias_credit(_clean_name(info.get("channel") or info.get("uploader")), conn),
            info.get("webpage_url") or url,
            info.get("description") or None,
            recorded_date,
            info.get("duration") or None,
            info.get("view_count") or None,
            info.get("like_count") or None,
            video_id,
        ))
        # yt-dlp names the channel's id too: the key its upload feed needs.
        channel_id = _channel_id_from(info.get("channel_id"))
        uploader = _clean_name(info.get("channel") or info.get("uploader"))
        name = channel_id and _name_for_upload(conn, video_id, uploader)
        if name:
            _link_channel_id(conn, name, channel_id, "ytdlp", uploader)
        conn.commit()
        conn.close()

    return jsonify({"ok": True, "video_id": video_id})


def _keep_link(conn, video_id):
    """Before a YouTube entry leaves the vault (wanted, ignored or downloaded),
    keep its link in the artist's All uploads list."""
    r = conn.execute("SELECT title, channel_name, availability, COALESCE(source, 'youtube') AS source "
                     "FROM downloaded_videos WHERE video_id = ?", (video_id,)).fetchone()
    if not r or r["source"] != "youtube" or video_id[-1] not in _YT_LAST_CHARS:
        return
    names = _artist_names(r["channel_name"])
    ch = names and conn.execute("SELECT channel_id FROM channel_ids WHERE channel_name = ?", (names[0],)).fetchone()
    gone = r["availability"] in ("deleted", "private", "unavailable")
    conn.execute('''
        INSERT INTO channel_uploads (video_id, channel_id, channel_name, title, tab, gone_at)
        VALUES (?, ?, ?, ?, 'videos', CASE WHEN ? THEN CURRENT_TIMESTAMP END)
        ON CONFLICT(video_id) DO UPDATE SET
            title = COALESCE(channel_uploads.title, excluded.title),
            channel_name = COALESCE(channel_uploads.channel_name, excluded.channel_name),
            gone_at = COALESCE(channel_uploads.gone_at, excluded.gone_at)
    ''', (video_id, ch["channel_id"] if ch else "", r["channel_name"], r["title"], 1 if gone else 0))


def _purge_entry(conn, video_id):
    """Delete an entry and every row hanging off it, in the caller's transaction."""
    _keep_link(conn, video_id)
    tracks = conn.execute("SELECT file_path FROM audio_tracks WHERE video_id = ?", (video_id,)).fetchall()
    conn.execute("DELETE FROM audio_tracks WHERE video_id = ?", (video_id,))
    # Its soundtracks were hidden audio entries; unhide the ones it was the last user of.
    for t in tracks:
        _restore_detached_audio(conn, t["file_path"])
    conn.execute("DELETE FROM downloaded_videos WHERE video_id = ?", (video_id,))
    conn.execute("DELETE FROM playlist_items WHERE video_id = ?", (video_id,))
    conn.execute("DELETE FROM watch_sessions WHERE video_id = ?", (video_id,))
    conn.execute("DELETE FROM segment_tags WHERE segment_id IN (SELECT id FROM segments WHERE video_id = ?)", (video_id,))
    conn.execute("DELETE FROM segments WHERE video_id = ?", (video_id,))
    conn.execute("DELETE FROM video_tags WHERE video_id = ?", (video_id,))
    conn.execute("DELETE FROM video_chapters WHERE video_id = ?", (video_id,))
    shutil.rmtree(_thumb_versions_dir(video_id), ignore_errors=True)   # fetched thumbs die with the entry


@app.delete("/videos/<vid:video_id>")
def delete_video(video_id):
    with _db_lock:
        conn = get_conn()
        with conn:
            _purge_entry(conn, video_id)
        conn.close()
    return jsonify({"ok": True})

# Link id per file version, so revisiting the duplicates check doesn't re-parse
# (and ffprobe) the whole library: an unchanged file costs one stat.
_link_id_cache = {}

def _file_link_id(fpath):
    try:
        st = os.stat(fpath)
    except OSError:
        return None
    key = (fpath, st.st_size, st.st_mtime_ns)
    if key in _link_id_cache:
        return _link_id_cache[key]
    vid = None
    try:
        try:
            meta = _meta_from_tinytag(fpath)
        except Exception:
            meta = None
        if not meta or not meta.get("url"):
            meta = _meta_from_ffprobe(fpath)
        vid = _entry_id(meta.get("url"))[0]
    except Exception:
        pass
    if len(_link_id_cache) > 50000:
        _link_id_cache.clear()
    _link_id_cache[key] = vid
    return vid


@app.get("/data-quality/duplicates")
def data_quality_duplicates():
    cfg = load_config()
    watch_dir = cfg.get("watch_directory", DEFAULT_WATCH)
    from collections import defaultdict
    groups = defaultdict(list)
    # A soundtrack carries its video's link on purpose; it's not a second copy.
    conn = get_conn()
    tracks = {os.path.realpath(resolve_media_path(r[0]) or r[0])
              for r in conn.execute("SELECT file_path FROM audio_tracks")}
    # A tracked file at the same path and size carries the id it was tracked
    # under, the rule /scan already goes by: no tag read for it. Only the rest
    # (untracked copies, changed files) gets parsed, which after a launch was
    # every file in the library, ffprobe and all, minutes on a cold disk.
    known = {r["file_path"]: (r["file_size_bytes"], r["video_id"])
             for r in conn.execute(
                 "SELECT file_path, file_size_bytes, video_id FROM downloaded_videos "
                 "WHERE status = 'downloaded' AND file_path IS NOT NULL AND file_size_bytes IS NOT NULL")}
    conn.close()
    found, unknown = {}, []       # path -> id, in walk order
    for root, _dirs, files in os.walk(watch_dir):
        for fname in files:
            if not fname.lower().endswith(_LIBRARY_EXTS):
                continue
            fpath = os.path.join(root, fname)
            if os.path.realpath(fpath) in tracks:
                continue
            k = known.get(fpath)
            try:
                if k and os.path.getsize(fpath) == k[0]:
                    found[fpath] = k[1]
                    continue
            except OSError:
                continue
            found[fpath] = None
            unknown.append(fpath)
    # Mostly waiting on the disk and on ffprobe: a few at a time.
    with ThreadPoolExecutor(max_workers=4) as pool:
        found.update(zip(unknown, pool.map(_file_link_id, unknown)))
    for fpath, vid in found.items():
        if vid:
            groups[vid].append(fpath)
    duplicates = [
        {"video_id": vid, "title": None, "files": paths}
        for vid, paths in groups.items()
        if len(paths) > 1
    ]
    if duplicates:
        conn = get_conn()
        for d in duplicates:
            row = conn.execute(
                "SELECT title, channel_name FROM downloaded_videos WHERE video_id = ?", (d["video_id"],)
            ).fetchone()
            if row:
                d["title"] = row["title"]
                d["channel_name"] = row["channel_name"]
        conn.close()
    return jsonify({"ok": True, "duplicates": duplicates})


@app.get("/data-quality/missing")
def data_quality_missing():
    conn = get_conn()
    rows = conn.execute(
        "SELECT video_id, title, channel_name, file_path FROM downloaded_videos "
        "WHERE file_path IS NOT NULL AND status = 'downloaded'"
    ).fetchall()
    conn.close()
    missing = [
        {"video_id": r["video_id"], "title": r["title"],
         "channel_name": r["channel_name"], "file_path": r["file_path"]}
        for r in rows
        if not resolve_media_path(r["file_path"])
    ]
    return jsonify({"ok": True, "missing": missing})


_GONE = ("deleted", "private", "members", "unavailable")


@app.get("/data-quality/checks")
def data_quality_checks():
    """Cheaper library checks found by the data audit. Each check is a list of
    items {video_id?, title, detail}; the page renders them all the same way."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT video_id, title, channel_name, file_path, file_size_bytes, recorded_date, "
        "availability, source FROM downloaded_videos WHERE status = 'downloaded'"
    ).fetchall()
    profiles = {r["channel_name"] for r in conn.execute("SELECT channel_name FROM creators")}
    marked   = {r["channel_name"] for r in conn.execute("SELECT channel_name FROM channel_status")}
    # Soundtracks and the hidden entries behind them are files in use, not loose ones.
    in_use   = {os.path.realpath(r[0]) for r in conn.execute(
        "SELECT file_path FROM audio_tracks UNION SELECT file_path FROM downloaded_videos "
        "WHERE status = 'attached' AND file_path IS NOT NULL")}
    conn.close()

    def item(r, detail):
        return {"video_id": r["video_id"], "title": r["title"] or r["video_id"], "detail": detail}

    names, dates, stale, sizes = [], [], [], []
    per_artist = {}
    for r in rows:
        ch = r["channel_name"]
        if ch is not None and _clean_name(ch) != ch:
            names.append(item(r, f"{ch!r}"))
        rd = r["recorded_date"]
        if rd and not re.fullmatch(r"\d{4}(-\d{2}-\d{2})?", rd):
            dates.append(item(r, f"{rd} (should be {_norm_date(rd) or 'a date'})"))
        for name in _artist_names(ch):
            a = per_artist.setdefault(name, {"total": 0, "gone": 0, "yt": 0})
            a["total"] += 1
            if (r["source"] or "youtube") == "youtube":
                a["yt"] += 1
                a["gone"] += r["availability"] in _GONE
        fp = r["file_path"]
        if not fp:
            continue
        if os.path.isfile(fp):
            if r["file_size_bytes"] is not None and os.path.getsize(fp) != r["file_size_bytes"]:
                sizes.append(item(r, f"stored {r['file_size_bytes']:,} bytes, file is {os.path.getsize(fp):,}"))
        else:
            hit = resolve_media_path(fp)
            if hit:
                stale.append(item(r, f"{fp} → {hit}"))

    dead = [
        {"title": name, "detail": f"{a['gone']} of {a['yt']} YouTube videos gone, channel not marked"}
        for name, a in sorted(per_artist.items())
        if a["yt"] >= 3 and a["gone"] / a["yt"] >= 0.8 and name not in marked
    ]
    no_profile = [
        {"title": name, "detail": f"{a['total']} video{'s' if a['total'] != 1 else ''}"}
        for name, a in sorted(per_artist.items(), key=lambda kv: -kv[1]["total"])
        if name not in profiles
    ]

    # Leftovers on disk: partial downloads anywhere, media loose in the root.
    watch_dir = load_config().get("watch_directory", DEFAULT_WATCH)
    tracked   = {os.path.realpath(r["file_path"]) for r in rows if r["file_path"]} | in_use
    partial, loose = [], []
    if os.path.isdir(watch_dir):
        for dirpath, _, files in os.walk(watch_dir):
            for f in files:
                p = os.path.join(dirpath, f)
                if f.lower().endswith((".part", ".ytdl")):
                    partial.append({"title": f, "detail": p})
                elif dirpath.rstrip(os.sep) == watch_dir.rstrip(os.sep) \
                        and f.lower().endswith(_LIBRARY_EXTS) and not _is_temp_file(p) \
                        and os.path.realpath(p) not in tracked:
                    loose.append({"title": f, "detail": "untracked, in the library root"})

    checks = [
        ("names",   "channel names with stray spaces", names),
        ("dates",   "dates in an odd format", dates),
        ("dead",    "channels mostly gone but not marked", dead),
        ("stale",   "paths found only by fallback", stale),
        ("sizes",   "stored sizes that don't match the file", sizes),
        ("partial", "leftover partial downloads", partial),
        ("loose",   "untracked files in the library root", loose),
        ("profile", "artists without a creator profile", no_profile),
    ]
    return jsonify({"ok": True, "checks": [
        {"key": k, "label": label, "items": items} for k, label, items in checks]})


# ---------------------------------------------------------------------------
# Organize loose downloads → artist folders, then track
#
# yt-dlp drops finished files straight into the watch root. This reads the
# embedded channel/artist tag, moves each loose file into <watch>/<artist>/,
# VERIFIES the move landed, and only then adds it to the DB as a new entry.
# ---------------------------------------------------------------------------

def _read_meta(file_path):
    """Best-effort metadata: TinyTag first, ffprobe fallback. Never raises."""
    try:
        meta = _meta_from_tinytag(file_path)
    except Exception:
        meta = None
    if not meta or not meta.get("url"):
        try:
            meta = _meta_from_ffprobe(file_path)
        except Exception:
            meta = meta or {}
    return meta or {}


_YT_HOST = re.compile(r"^(?:[a-z0-9-]+\.)*(?:youtube\.com|youtube-nocookie\.com|youtu\.be)$")


def _video_id_from_url(url):
    """The YouTube id in a YouTube link, else None. Another site's "?v=123..."
    is not a YouTube id, and the id must be exactly 11 characters."""
    if not url:
        return None
    m = re.match(r"(?:https?://)?([^/?#:]+)", url.strip(), re.I)
    if not m or not _YT_HOST.match(m.group(1).lower()):
        return None
    m = re.search(r"[?&]v=([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])", url) or \
        re.search(r"(?:youtu\.be/|/(?:shorts|live|embed|v)/)([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])", url)
    return m.group(1) if m else None


def _loose_video_files(watch_dir):
    """Video files sitting directly in the watch root (not already in a subfolder)."""
    out = []
    for fname in sorted(os.listdir(watch_dir)):
        src = os.path.join(watch_dir, fname)
        if not os.path.isfile(src):
            continue
        if not fname.lower().endswith(_LIBRARY_EXTS) or _is_temp_file(fname):
            continue
        out.append(src)
    return out


def _candidate_files(root, recursive):
    """Video files to consider: loose-in-root (organize) or all-of-tree (import)."""
    if not recursive:
        return _loose_video_files(root)
    out = []
    for dirpath, dirs, files in os.walk(root):
        if os.path.exists(os.path.join(dirpath, ".vaultIgnore")):
            dirs.clear()
            continue
        for f in files:
            if f.lower().endswith(_LIBRARY_EXTS) and not _is_temp_file(f):
                out.append(os.path.join(dirpath, f))
    return sorted(out)


_filing_lock = threading.Lock()


def _place(src, dest, mode):
    """Move or copy one file to dest without ever overwriting anything there.

    A same-drive move is a rename. Otherwise the bytes go to a fresh dest.*.part first
    (the watcher skips .part) and only a complete copy is renamed into place,
    so a crash or a slow copy never leaves a half file under the real name.
    The lock keeps the watcher and an organize run from filing two different
    files onto one name at the same moment."""
    with _filing_lock:
        if os.path.exists(dest):
            raise FileExistsError(f"already exists: {dest}")
        if mode == "move":
            try:
                os.rename(src, dest)
                return
            except OSError as e:
                if e.errno != errno.EXDEV:
                    raise
        # A fresh name: "<dest>.part" could be someone else's download in progress.
        fd, part = tempfile.mkstemp(prefix=os.path.basename(dest) + ".", suffix=".part",
                                    dir=os.path.dirname(dest) or ".")
        os.close(fd)
        try:
            shutil.copy2(src, part)
            if os.path.getsize(part) != os.path.getsize(src):
                raise OSError("copy came out short")
            if os.path.exists(dest):
                raise FileExistsError(f"already exists: {dest}")
            os.replace(part, dest)
        finally:
            if os.path.exists(part):
                os.remove(part)
        if mode == "move":
            os.remove(src)


# What may sit next to a video as "<stem>.<ext>" or "<stem>.<lang>.<ext>".
_SIDECAR_RE = re.compile(r"(?:[a-z0-9_-]{1,12}\.)?(?:jpe?g|webp|png|info\.json|description|vtt|srt|ass|ssa|lrc|nfo)")


def _transfer(src, dest, mode):
    """Move or copy the video plus any companion files sharing its stem
    (thumbnail, info json). mode is 'move' or 'copy'."""
    _place(src, dest, mode)
    src_base = os.path.splitext(src)[0]
    dst_base = os.path.splitext(dest)[0]
    left = []
    # Every "<stem>.<ext>" / "<stem>.<lang>.<ext>" companion: thumbnail, info
    # json, description, subtitles, nfo. Other videos sharing the stem stay.
    folder = os.path.dirname(src) or "."
    stem   = os.path.basename(src_base) + "."
    names  = [os.path.basename(p) for p in glob.glob(glob.escape(src_base) + ".*")]
    videos = {os.path.splitext(n)[0] + "." for n in names if n.lower().endswith(_LIBRARY_EXTS)}
    for name in sorted(names):
        s = os.path.join(folder, name)
        if not name.startswith(stem) or s == src or not os.path.isfile(s):
            continue
        rest = name[len(stem):]
        if not _SIDECAR_RE.fullmatch(rest.lower()):
            continue
        # "A.part2.jpg" belongs to "A.part2.mp4", not to "A.mp4"
        if "." in rest and any(name.startswith(v) and len(v) > len(stem) for v in videos):
            continue
        try:
            _place(s, dst_base + name[len(stem) - 1:], mode)
        except Exception:
            left.append(name)               # name taken at the destination; never overwrite
    return left


def _file_into_library(src, watch_dir, mode="move"):
    """Move (or copy) one file into <watch>/<artist>/, verify it landed, then track it.
    Returns a per-file result dict; never raises."""
    r = {"file": src, "dest": None, "moved": False, "verified": False,
         "added": False, "video_id": None, "status": None}
    if not os.path.isfile(src):
        r["status"] = "missing-source"; return r

    meta   = _read_meta(src)
    artist = (meta.get("artist") or "").strip()
    if not artist:
        r["status"] = "no-artist"; return r
    # The tracker would skip it after the move: no link and no local marker yet.
    if not _entry_id(meta.get("url"))[0]:
        r["status"] = "no-link"; return r

    folder = _safe_dirname(artist)
    if _INVALID_CHARS.sub("-", artist).strip() in ("", ".", ".."):
        r["status"] = "bad-artist"; return r          # "<watch>/.." is outside the library
    # Filing a second copy would move the entry onto it and orphan the first;
    # filing a soundtrack would bring its hidden entry back.
    if _tracked_elsewhere(src):
        r["status"] = "duplicate"; return r
    if src.lower().endswith(_AUDIO_EXTS) and _is_attached_track(src):
        r["status"] = "soundtrack"; return r

    dest_dir = os.path.join(watch_dir, folder)
    dest     = os.path.join(dest_dir, os.path.basename(src))
    r["dest"] = dest

    if os.path.abspath(dest) == os.path.abspath(src):
        r["verified"] = True              # already in the right folder
    elif os.path.exists(dest):
        r["status"] = "dest-exists"; return r
    else:
        try:
            os.makedirs(dest_dir, exist_ok=True)
            r["sidecars_left"] = _transfer(src, dest, mode)
            r["moved"] = True
        except Exception as e:
            r["status"] = f"{mode}-failed: {_clean_err(e)}"; return r
        # Verify the file actually landed BEFORE writing to the DB.
        r["verified"] = os.path.isfile(dest)
        if not r["verified"]:
            r["status"] = "verify-failed"; return r

    pr  = process_video_file(dest)
    vid = pr.get("video_id")
    r["video_id"] = vid
    if pr["status"] in ("skipped",) or (pr["status"] or "").startswith("error"):
        r["status"] = pr["status"]; return r
    # process_video_file won't overwrite the path of an already-'downloaded'
    # row, so force file_path to the verified new location here.
    if vid:
        with _db_lock:
            conn = get_conn()
            conn.execute(
                "UPDATE downloaded_videos SET file_path=? WHERE video_id=?", (dest, vid)
            )
            conn.commit()
            conn.close()
    r["added"]  = True
    r["status"] = "filed"
    return r


@app.get("/organize/preview")
def organize_preview():
    cfg       = load_config()
    watch_dir = cfg.get("watch_directory", DEFAULT_WATCH)
    if not os.path.isdir(watch_dir):
        return jsonify({"ok": False, "error": f"Library folder not found: {watch_dir}"}), 400

    # Optional source = "import" mode: pull from another folder (recursively) into
    # the library. No source = "organize" mode: tidy loose files in the library root.
    source = (request.args.get("source") or "").strip() or watch_dir
    if not os.path.isdir(source):
        return jsonify({"ok": False, "error": f"Source folder not found: {source}"}), 400
    if _system_dir(source):
        return jsonify({"ok": False, "error": f"Not a media folder: {source}"}), 400
    _remember_picked(source)
    recursive = os.path.abspath(source) != os.path.abspath(watch_dir)

    items = []
    conn  = get_conn()
    # Apply handles files in this order: a later copy of a video filed earlier in
    # the batch is a duplicate, and a name taken earlier in the batch is taken.
    batch_ids, batch_dests = set(), set()
    for src in _candidate_files(source, recursive):
        fname  = os.path.basename(src)
        meta   = _read_meta(src)
        artist = (meta.get("artist") or "").strip()
        vid, _src = _entry_id(meta.get("url"))

        row   = conn.execute(
            "SELECT file_path FROM downloaded_videos WHERE video_id=? AND status='downloaded'", (vid,)
        ).fetchone() if vid else None
        in_db = bool(row)
        # Is the tracked copy a *different* file that still exists on disk? Then
        # this loose file is a real duplicate. If the tracked path resolves back
        # to this same file (or is missing), moving + repointing is safe.
        tracked = resolve_media_path(row["file_path"]) if row else None
        duplicate = bool(tracked and os.path.abspath(tracked) != os.path.abspath(src))

        if not artist:
            dest, status = None, "no-artist"
        elif not vid:
            dest, status = None, "no-link"
        elif _INVALID_CHARS.sub("-", artist).strip() in ("", ".", ".."):
            dest, status = None, "bad-artist"
        elif src.lower().endswith(_AUDIO_EXTS) and _is_attached_track(src, conn):
            dest, status = None, "soundtrack"
        else:
            dest = os.path.join(watch_dir, _safe_dirname(artist), fname)
            if duplicate or vid in batch_ids:
                status = "duplicate"
            elif os.path.abspath(dest) == os.path.abspath(src):
                status = "in-place"
            elif os.path.exists(dest) or os.path.abspath(dest) in batch_dests:
                status = "dest-exists"
            else:
                status = "ready"
            if status in ("ready", "in-place"):
                batch_ids.add(vid)
                batch_dests.add(os.path.abspath(dest))
        items.append({
            "file": src, "basename": fname, "artist": artist or None,
            "video_id": vid, "dest": dest, "status": status,
            "in_db": in_db, "duplicate": duplicate,
        })
    conn.close()
    return jsonify({"ok": True, "items": items})


@app.post("/organize/apply")
def organize_apply():
    with _pinned_profile():
        return _organize_apply()


def _organize_apply():
    body      = request.get_json(silent=True) or {}
    cfg       = load_config()
    watch_dir = cfg.get("watch_directory", DEFAULT_WATCH)
    if not os.path.isdir(watch_dir):
        return jsonify({"ok": False, "error": f"Directory not found: {watch_dir}"}), 400

    mode    = "copy" if body.get("mode") == "copy" else "move"
    files   = body.get("files")
    # This moves files: a malformed request is refused, never widened to the
    # whole source folder.
    if "source" in body and body["source"] is not None and not isinstance(body["source"], str):
        return jsonify({"ok": False, "error": "source must be a path"}), 400
    if files is not None and not (isinstance(files, list) and files):
        return jsonify({"ok": False, "error": "files must be a non-empty list"}), 400
    source  = _body_str(body, "source", 4096) or watch_dir
    # Only files the app can already see: media roots, or a folder scanned for import.
    if files:
        targets = [str(f) for f in files]
        bad     = next((f for f in targets if not _import_allowed(f)), None)
        if bad:
            return jsonify({"ok": False, "error": f"Not in a media or import folder: {bad}"}), 400
    else:
        real = os.path.realpath(source)
        if not os.path.isdir(real) or not (
                any(real == os.path.realpath(r) or real.startswith(os.path.realpath(r) + os.sep)
                    for r in get_media_roots())
                or any(real == p or real.startswith(p.rstrip(os.sep) + os.sep) for p in _picked_paths)):
            return jsonify({"ok": False, "error": f"Not a media or import folder: {source}"}), 400
        targets = _candidate_files(source, os.path.abspath(source) != os.path.abspath(watch_dir))

    results = [_file_into_library(src, watch_dir, mode) for src in targets]

    clear_media_index()
    return jsonify({"ok": True, "results": results})


# ---------------------------------------------------------------------------
# Inspect / enrich a single source file before importing
# ---------------------------------------------------------------------------

def _meta_payload(meta):
    artist = (meta.get("artist") or "").strip()
    vid, source = _entry_id(meta.get("url"))
    return {
        "title":         meta.get("title"),
        "artist":        artist or None,
        "url":           None if source == "local" else meta.get("url"),
        "video_id":      vid,
        "source":        source,
        "genre":         meta.get("genre"),
        "description":   meta.get("description"),
        "recorded_date": meta.get("recorded_date"),
        "duration":      meta.get("duration"),
        "filesize":      meta.get("filesize"),
    }


def _sidecar_thumb(path):
    base = os.path.splitext(path)[0]
    for ext in (".webp", ".jpg", ".jpeg", ".png"):
        if os.path.exists(base + ext):
            return base + ext
    return None


@app.get("/import/inspect")
def import_inspect():
    path = (request.args.get("file") or "").strip()
    if not path or not os.path.isfile(path):
        return jsonify({"ok": False, "error": "file not found"}), 404
    if not _import_allowed(path):
        return jsonify({"ok": False, "error": "Not in a media or import folder"}), 403
    cfg       = load_config()
    watch_dir = cfg.get("watch_directory", DEFAULT_WATCH)
    meta      = _read_meta(path)
    payload   = _meta_payload(meta)
    artist    = payload["artist"]
    vid       = payload["video_id"]
    dest      = os.path.join(watch_dir, _safe_dirname(artist), os.path.basename(path)) if artist else None
    in_db     = False
    if vid:
        conn  = get_conn()
        in_db = bool(conn.execute(
            "SELECT 1 FROM downloaded_videos WHERE video_id=? AND status='downloaded'", (vid,)
        ).fetchone())
        conn.close()
    return jsonify({
        "ok": True, "file": path, "basename": os.path.basename(path),
        "meta": payload, "dest": dest, "in_db": in_db,
        "has_thumb": bool(_sidecar_thumb(path)),
    })


@app.get("/import/thumb")
def import_thumb():
    path = _import_allowed((request.args.get("file") or "").strip())
    thumb = _sidecar_thumb(path) if path else None
    if thumb:
        return send_from_directory(os.path.dirname(thumb), os.path.basename(thumb))
    return ("", 404)


@app.post("/import/fetch-meta")
def import_fetch_meta():
    """Suggest metadata from YouTube (yt-dlp) WITHOUT writing anything."""
    body = request.get_json(silent=True) or {}
    path = _body_str(body, "file", 4096)
    vid  = _valid_video_id(str(body.get("video_id") or ""))
    if not vid and path and os.path.isfile(path):
        vid = _video_id_from_url(_read_meta(path).get("url"))
    # Minted ids (non-YouTube entries) end in "_", which no YouTube id can.
    if not vid or vid[-1] not in _YT_LAST_CHARS:
        return jsonify({"ok": False, "error": "no YouTube id — add a URL first"}), 400
    url = f"https://www.youtube.com/watch?v={vid}"
    try:
        res = _ytdlp("--dump-json", "--no-download", "--no-playlist", url, timeout=60)
    except Exception as e:
        return jsonify({"ok": False, "error": _clean_err(e)}), 500
    if res.returncode != 0:
        avail = _classify_unavailable(res.stderr)
        if avail and path:
            # remember unavailability if this id is already tracked
            _set_availability(vid, avail)
        return jsonify({"ok": False, "error": _ytdlp_error(res.stderr), "availability": avail}), 200
    info = json.loads(res.stdout)
    ud   = info.get("upload_date")
    rec  = f"{ud[:4]}-{ud[4:6]}-{ud[6:]}" if ud and len(ud) == 8 else None
    return jsonify({"ok": True, "suggested": {
        "title":         info.get("title"),
        "artist":        _clean_name(info.get("channel") or info.get("uploader")),
        "url":           info.get("webpage_url") or url,
        "video_id":      vid,
        "description":   info.get("description"),
        "genre":         (info.get("categories") or [None])[0],
        "recorded_date": rec,
    }})


def _ffmeta_args(fields):
    mapping = {
        "title":       fields.get("title"),
        "artist":      fields.get("artist"),
        "comment":     fields.get("url"),          # tracker reads the URL from the comment tag
        "description": fields.get("description"),
        "date":        fields.get("recorded_date"),
        "genre":       fields.get("genre"),
    }
    out = []
    for k, v in mapping.items():
        if v not in (None, ""):
            out += ["-metadata", f"{k}={v}"]
    return out


def _tracked_row_for_file(conn, path):
    """The library row whose file is path, or None."""
    real = os.path.realpath(path)
    rows = conn.execute(
        "SELECT video_id, file_path FROM downloaded_videos WHERE status = 'downloaded' "
        "AND instr(file_path, ?) > 0", (os.path.basename(path),)).fetchall()
    for r in rows:
        if os.path.realpath(resolve_media_path(r["file_path"]) or r["file_path"]) == real:
            return r
    return None


_rewrite_lock = threading.Lock()              # one tag rewrite at a time, whichever route


_MP4_EXTS = (".mp4", ".m4v", ".m4a", ".mov")


def _stream_layout(path):
    """(signature, chapter count, chapter-track indices) or None. The signature
    lists every stream's kind, codec and cover-art flag, so a rewrite that
    drops a stream or turns cover art into a plain video track shows. MP4's
    chapter text track is rebuilt by the muxer from the chapters, so it is
    listed apart: copying it too would leave two."""
    try:
        out = subprocess.run(["ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams",
                              "-show_chapters", path], capture_output=True, text=True, timeout=60)
        data = json.loads(out.stdout or "{}")
    except Exception:
        return None
    streams  = data.get("streams") or []
    chapters = len(data.get("chapters") or [])
    sig = [(s.get("codec_type"), s.get("codec_name"), (s.get("disposition") or {}).get("attached_pic", 0))
           for s in streams]
    chapter_tracks = [s["index"] for s in streams
                      if chapters and path.lower().endswith(_MP4_EXTS) and s.get("codec_type") == "data"
                      and s.get("codec_tag_string") == "text" and isinstance(s.get("index"), int)]
    return sig, chapters, chapter_tracks


def _rewrite_tags(path, metargs):
    """Rewrite path's tags in place: ffmpeg stream copy into a temp file next
    to it, check it, swap it over the original. The original stays untouched
    on any failure. Returns None, or an error message."""
    if not _rewrite_lock.acquire(blocking=False):
        return "another tag write is still running; try again when it's done"
    try:
        return _rewrite_tags_locked(path, metargs)
    finally:
        _rewrite_lock.release()


def _rewrite_tags_locked(path, metargs):
    # Swapping a new file over a link would cut it from what it points at, and
    # over one of several hard links would split the copies apart.
    if os.path.islink(path):
        return "the file is a symlink; write tags on the file it points to"
    try:
        st = os.stat(path)
    except OSError as e:
        return _clean_err(e)
    if st.st_nlink > 1:
        return "the file has other hard links, which would keep the old tags; left it untouched"
    folder = os.path.dirname(path) or "."
    try:
        if shutil.disk_usage(folder).free < st.st_size + 64 * 1024 * 1024:
            return "not enough free space next to the file for the rewritten copy"
    except OSError:
        pass
    old_d, old_layout = _ffprobe_duration(path), _stream_layout(path)
    if not old_d or not old_layout or not old_layout[0]:
        return "couldn't read the file's length or streams, so the result couldn't be checked; left it untouched"

    # Only one rewrite runs at a time, so any copy left here is from a run that
    # died midway (killed, power cut): it's a stale duplicate, not the file.
    try:
        for f in os.listdir(folder):
            if f.startswith(".cv-tags.") and ".temp." in f:
                try: os.remove(os.path.join(folder, f))
                except OSError: pass
    except OSError:
        pass

    ext = os.path.splitext(path)[1]
    # ".temp." keeps the watcher and scans off it. A short prefix keeps the
    # name under the 255-byte limit whatever the original is called.
    try:
        fd, tmp = tempfile.mkstemp(prefix=".cv-tags.", suffix=".temp" + ext, dir=folder)
        os.close(fd)
    except OSError as e:
        return _clean_err(e)

    def drop_tmp():
        if os.path.exists(tmp):
            try: os.remove(tmp)
            except OSError: pass

    # -map 0 -c copy: keep every stream, no re-encode. -map_metadata 0: preserve
    # existing tags, then the -metadata flags override only the provided fields.
    # (No -movflags use_metadata_tags: it moves MP4's standard tags where
    # TinyTag and most players don't look.)
    # MP4's chapter text track is left out: the muxer writes a fresh one from
    # the chapters, and copying the old one as well would leave two.
    skip = [a for i in old_layout[2] for a in ("-map", f"-0:{i}")]
    args = ["ffmpeg", "-y", "-i", path, "-map", "0"] + skip + ["-c", "copy", "-map_metadata", "0"] + metargs + [tmp]
    try:
        res = subprocess.run(args, capture_output=True, text=True, timeout=600)
    except Exception as e:
        drop_tmp()
        return _clean_err(e)

    if res.returncode != 0 or not os.path.isfile(tmp) or os.path.getsize(tmp) < 1024:
        drop_tmp()
        return "ffmpeg failed: " + _clean_err((res.stderr or "")[-300:])

    # The original is the only copy: refuse a rewrite that came out shorter or
    # lost a stream.
    new_d, new_layout = _ffprobe_duration(tmp), _stream_layout(tmp)
    if not new_d or abs(old_d - new_d) > 1.0 or not new_layout or new_layout[:2] != old_layout[:2]:
        drop_tmp()
        if new_layout and new_layout[1] == old_layout[1] and len(new_layout[0]) == len(old_layout[0]) \
                and any(a[2] for a in old_layout[0]):
            return ("ffmpeg can't keep this file's cover art as cover art when rewriting it "
                    "(it would become a second video track); left it untouched")
        return "rewritten file doesn't match the original (length, streams or chapters); left it untouched"
    # The link tag is what the library tracks the file by: unless this write
    # sets it, the rewritten file must still carry the same one.
    if not any(a.startswith(("comment=", "purl=")) for a in metargs):
        if _entry_id(_read_meta(path).get("url"))[0] != _entry_id(_read_meta(tmp).get("url"))[0]:
            drop_tmp()
            return "the rewritten file lost its link tag; left it untouched"

    try:
        shutil.copymode(path, tmp)         # mkstemp made it owner-only
        with open(tmp, "rb") as f:         # on disk before it takes the original's place
            os.fsync(f.fileno())
        os.replace(tmp, path)              # atomic swap over the original
        try:
            dfd = os.open(folder, os.O_RDONLY)
            try: os.fsync(dfd)
            finally: os.close(dfd)
        except OSError:
            pass
    except OSError as e:
        drop_tmp()
        return _clean_err(e)
    return None


@app.post("/import/enrich")
def import_enrich():
    """Write metadata tags into the file itself (ffmpeg stream copy), then verify."""
    body   = request.get_json(silent=True) or {}
    path   = _body_str(body, "file", 4096)
    fields = body.get("fields") or {}
    if not path or not os.path.isfile(path):
        return jsonify({"ok": False, "error": "file not found"}), 404
    if not _import_allowed(path):
        return jsonify({"ok": False, "error": "Not in a media or import folder"}), 403
    # No link anywhere (a rip, a clip from a dead site): mark the file as a local
    # entry so the tracker can still give it a stable id.
    fields = dict(fields)
    if not (fields.get("url") or "").strip():
        if _read_meta(path).get("url"):
            fields.pop("url", None)                 # keep the existing tag as is
        else:
            fields["url"] = _LOCAL_PREFIX + uuid.uuid4().hex
    metargs = _ffmeta_args(fields)
    if not metargs:
        return jsonify({"ok": False, "error": "no fields to write"}), 400
    # A tracked file keeps its id: a new link would make the watcher add the
    # same file again as a second entry, with none of the first one's history.
    conn = get_conn()
    tracked = _tracked_row_for_file(conn, path)
    conn.close()
    if tracked and fields.get("url") and _entry_id(fields["url"])[0] != tracked["video_id"]:
        return jsonify({"ok": False, "error": "this file is already in the library under another link; "
                                              "the link can't be changed here"}), 409

    err = _rewrite_tags(path, metargs)
    if err:
        return jsonify({"ok": False, "error": err}), 500
    meta = _read_meta(path)
    if tracked:
        # A rescan never re-reads a tracked file, so the library row follows here.
        with _db_lock:
            conn = get_conn()
            before = conn.execute("SELECT channel_name FROM downloaded_videos WHERE video_id = ?",
                                  (tracked["video_id"],)).fetchone()
            conn.execute('''
                UPDATE downloaded_videos SET title = COALESCE(?, title),
                    channel_name = COALESCE(?, channel_name), genre = COALESCE(?, genre),
                    description = COALESCE(?, description), recorded_date = COALESCE(?, recorded_date),
                    file_size_bytes = ?
                WHERE video_id = ?
            ''', (meta.get("title"), _alias_credit(_clean_name(meta.get("artist"))), meta.get("genre"),
                  meta.get("description"), _norm_date(meta.get("recorded_date")),
                  os.path.getsize(path), tracked["video_id"]))
            conn.commit()
            after = conn.execute("SELECT channel_name FROM downloaded_videos WHERE video_id = ?",
                                 (tracked["video_id"],)).fetchone()
            conn.close()
        if before and after and before["channel_name"] != after["channel_name"]:
            sync_artist_folders()
    return jsonify({"ok": True, "meta": _meta_payload(meta)})


# Library -> file. The dashboard is where titles, credits and dates get fixed
# and where fetched data lands; this copies it into the file's own tags, so a
# new database (or another player) reads the same thing. Only ever on request.
_TAG_VIEWS = "vidvlt_views"
_TAG_LIKES = "vidvlt_likes"
_CUSTOM_TAG_EXTS = (".mkv", ".webm")          # containers that keep tags of any name


def _tag_plan(row, path):
    """[{field, tag, file, library}] for every tag the write would change."""
    meta = _read_meta(path)
    plan = [
        ("Title",       "title",       meta.get("title"),               row["title"]),
        ("Artist",      "artist",      meta.get("artist"),              row["channel_name"]),
        ("Date",        "date",        _norm_date(meta.get("recorded_date")), _norm_date(row["recorded_date"])),
        ("Genre",       "genre",       meta.get("genre"),               row["genre"]),
        ("Description", "description", meta.get("description"),         row["description"]),
    ]
    if path.lower().endswith(_CUSTOM_TAG_EXTS):
        plan += [
            ("Views", _TAG_VIEWS, meta.get("view_count"), row["view_count"]),
            ("Likes", _TAG_LIKES, meta.get("like_count"), row["like_count"]),
        ]
    out = []
    for field, tag, have, want in plan:
        if want in (None, ""):
            continue                           # never blank a tag the library has nothing for
        if str(have or "").strip() == str(want).strip():
            continue
        # A library date that only knows the year doesn't overwrite a full date.
        if tag == "date" and have and str(have).startswith(str(want)):
            continue
        out.append({"field": field, "tag": tag, "file": have, "library": want})
    return out


@app.post("/videos/<vid:video_id>/write-tags")
def write_tags(video_id):
    """Write the library's title, artist, date, genre and description (and on
    MKV/WebM the fetched views/likes) into the video file's tags. The link tag
    the file is tracked by is never touched. dry_run lists the changes."""
    body = request.get_json(silent=True) or {}
    conn = get_conn()
    row = conn.execute("SELECT * FROM downloaded_videos WHERE video_id = ? AND status = 'downloaded'",
                       (video_id,)).fetchone()
    conn.close()
    if not row:
        return jsonify({"ok": False, "error": "not in the library"}), 404
    path = resolve_media_path(row["file_path"])
    if not path:
        return jsonify({"ok": False, "error": "the file is missing"}), 404
    # The path can come from a name match after a move: only write into a file
    # whose own link says it is this entry.
    if _entry_id(_read_meta(path).get("url"))[0] != video_id:
        return jsonify({"ok": False, "error": "the file found for this entry carries another link; left it untouched"}), 409
    missing = _ffmpeg_missing()
    if missing:
        return jsonify({"ok": False, "error": f"{' and '.join(missing)} not found: install ffmpeg to write tags"}), 503
    plan = _tag_plan(row, path)
    stats_in_file = path.lower().endswith(_CUSTOM_TAG_EXTS)
    if body.get("dry_run") or not plan:
        return jsonify({"ok": True, "changes": plan, "stats_in_file": stats_in_file,
                        "file": os.path.basename(path)})
    # Write exactly what the user reviewed: an edit or rescan since then makes
    # them look again.
    expect = body.get("expect")
    if isinstance(expect, list) and sorted((str(e.get("tag")), str(e.get("library"))) for e in expect if isinstance(e, dict)) \
            != sorted((c["tag"], str(c["library"])) for c in plan):
        return jsonify({"ok": False, "error": "the library changed since you looked; check the list again",
                        "changes": plan}), 409
    metargs = []
    for c in plan:
        metargs += ["-metadata", f"{c['tag']}={c['library']}"]
    err = _rewrite_tags(path, metargs)
    if err:
        return jsonify({"ok": False, "error": err}), 500
    with _db_lock:
        conn = get_conn()
        conn.execute("UPDATE downloaded_videos SET file_size_bytes = ? WHERE video_id = ?",
                     (os.path.getsize(path), video_id))
        conn.commit()
        conn.close()
    left = _tag_plan(row, path)                # what didn't take (a container without that tag)
    return jsonify({"ok": True, "written": len(plan) - len(left), "not_kept": [c["field"] for c in left],
                    "stats_in_file": stats_in_file, "file": os.path.basename(path)})


@app.get("/artist-thumb/<path:name>")
def serve_artist_thumb(name):
    # A picture the user picked wins over the newest video's thumbnail.
    conn = get_conn()
    chosen = conn.execute("SELECT file FROM artist_avatars WHERE channel_name = ?", (name,)).fetchone()
    conn.close()
    if chosen and _AVATAR_FILE_RE.match(chosen["file"]):
        avatars_dir = get_artist_avatars_dir()
        if os.path.isfile(os.path.join(avatars_dir, chosen["file"])):
            return _send_thumb(avatars_dir, chosen["file"], crop=False)
    artist_thumbs_dir = os.path.realpath(get_artist_thumbs_dir())
    safe = _safe_dirname(name)
    if not safe or safe.startswith("."):          # also rules out "." and ".."
        return ("", 404)
    artist_dir = os.path.realpath(os.path.join(artist_thumbs_dir, safe))
    if artist_dir == artist_thumbs_dir or \
            os.path.commonpath([artist_dir, artist_thumbs_dir]) != artist_thumbs_dir:
        return ("", 404)
    if not os.path.isdir(artist_dir):
        return ("", 404)
    images = sorted(f for f in os.listdir(artist_dir)
                    if f.lower().endswith((".jpg", ".jpeg", ".webp", ".png")))
    if not images:
        return ("", 404)
    # The folder holds one thumbnail per video, plus leftovers of videos since
    # removed. Show the newest video still in the library; directory order is
    # arbitrary and could pick a removed one.
    by_id = {}
    for f in images:
        by_id.setdefault(os.path.splitext(f)[0], f)
    ids   = list(by_id)[:900]
    marks = ",".join("?" * len(ids))
    conn  = get_conn()
    row   = conn.execute(
        f"SELECT video_id FROM downloaded_videos WHERE status = 'downloaded' AND video_id IN ({marks}) "
        "ORDER BY COALESCE(recorded_date, '') DESC, downloaded_at DESC LIMIT 1", ids
    ).fetchone()
    conn.close()
    return _send_thumb(artist_dir, by_id[row["video_id"]] if row else images[0])


# 4:3 fallbacks (sddefault/hqdefault) are a 16:9 frame with black bars baked
# in; in a 16:9 player they end up small in the middle. Crop the bars at serve
# time: files on disk stay byte-identical (OVD matching, dedup hashes).
_letterbox_cache = {}
_letterbox_bytes = 0

def _letterbox_crop(path):
    """JPEG bytes of path without baked-in letterbox bars, or None to send the
    file as is (not 4:3, no bars, or a crop that wouldn't come out 16:9)."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (path, st.st_mtime_ns, st.st_size)
    if key in _letterbox_cache:
        return _letterbox_cache[key]
    out = None
    try:
        with _pil_image().open(path) as im:
            w, h = im.size
            if h and abs(w / h - 4 / 3) < 0.02:
                # Rows holding anything brighter than near-black are picture.
                box = im.convert("L").point(lambda v: 255 if v > 30 else 0).getbbox()
                if box:
                    top, bottom = box[1], box[3]
                    # Letterbox bars are equal top and bottom; a dark band on
                    # one side is part of a genuine 4:3 picture.
                    if bottom - top < h * 0.95 and abs(top - (h - bottom)) <= max(4, h * 0.03) \
                            and abs(w / (bottom - top) - 16 / 9) < 0.08:
                        buf = io.BytesIO()
                        im.convert("RGB").crop((0, top, w, bottom)).save(buf, "JPEG", quality=90)
                        out = buf.getvalue()
    except Exception:
        out = None
    # Bounded by bytes, not entries: cropped JPEGs are tens of KB each.
    global _letterbox_bytes
    if len(_letterbox_cache) > 5000 or _letterbox_bytes > 32 * 1024 * 1024:
        _letterbox_cache.clear()
        _letterbox_bytes = 0
    _letterbox_cache[key] = out
    _letterbox_bytes += len(out or b"")
    return out


# Thumbnails on disk are YouTube's full size (1280x720, ~100 KB), but a card
# shows one a few hundred pixels wide and an avatar under a hundred. "?size="
# asks for a copy whose shorter side is this many pixels: enough for a 2x
# screen, a fraction of the bytes. Named sizes only, so the cache stays small.
_THUMB_SIZES = {"card": 360, "avatar": 192}


def _thumb_cache_dir():
    return os.path.join(load_config()["data_directory"], "thumb_cache")


def _small_thumb(path, side, crop):
    """Path of a WebP copy of the image at path, scaled so its shorter side is
    `side` (letterbox bars cropped first when crop), or None to send the
    original: already small enough, or not decodable.

    A copy costs ~25 ms to make, so it is made once and kept on disk, named
    after the source's path, mtime and size: a changed source gets a new
    copy, and _warm_thumb_cache clears the ones nothing points at anymore."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    name = hashlib.blake2b(f"{path}|{st.st_mtime_ns}|{st.st_size}|{side}|{int(crop)}".encode(),
                           digest_size=12).hexdigest()
    cache_dir = _thumb_cache_dir()
    out  = os.path.join(cache_dir, name + ".webp")
    skip = os.path.join(cache_dir, name + ".full")   # marker: send the original
    if os.path.exists(out):
        return out
    if os.path.exists(skip):
        return None
    result = None
    try:
        cropped = _letterbox_crop(path) if crop else None
        Image = _pil_image()
        with Image.open(io.BytesIO(cropped) if cropped else path) as im:
            w, h = im.size
            scale = side / min(w, h) if min(w, h) else 1
            if scale < 0.85:                   # anything less saves too little to re-encode
                im.draft("RGB", (max(1, int(w * scale)), max(1, int(h * scale))))   # JPEG: decode smaller
                scale = side / min(im.size)
                im = im.convert("RGBA" if im.mode in ("RGBA", "LA", "P") else "RGB")
                im = im.resize((max(1, round(im.size[0] * scale)), max(1, round(im.size[1] * scale))),
                               Image.LANCZOS, reducing_gap=2.0)
                buf = io.BytesIO()
                # method 2: a quarter faster to encode than the default 4 for ~3% more bytes.
                im.save(buf, "WEBP", quality=80, method=2)
                result = buf.getvalue()
    except Exception:
        return None                            # unreadable now; maybe not next time, so no marker
    try:
        os.makedirs(cache_dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=cache_dir, suffix=".tmp")
        with os.fdopen(fd, "wb") as f:
            f.write(result or b"")
        os.replace(tmp, out if result else skip)
    except OSError:
        return None
    return out if result else None


def _warm_thumb_cache():
    """Make the card copy of every library thumbnail ahead of the first page
    that shows it, then drop copies of sources that changed or went away.
    Runs once at startup at the lowest CPU priority: a first run over a big
    library takes a minute of one core, later runs only stat files."""
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 19)   # this thread only (Linux)
    except (AttributeError, OSError):
        pass
    try:
        conn = get_conn()
        ids = [r["video_id"] for r in conn.execute(
            "SELECT video_id FROM downloaded_videos WHERE status = 'downloaded' ORDER BY downloaded_at DESC")]
        conn.close()
        made = 0
        for vid in ids:
            path = _latest_thumb_path(vid)
            if path and _small_thumb(path, _THUMB_SIZES["card"], True):
                made += 1
        # Anything not touched in a month belongs to a source that changed or left.
        cache_dir = _thumb_cache_dir()
        cutoff = time.time() - 30 * 86400
        for f in os.listdir(cache_dir) if os.path.isdir(cache_dir) else ():
            fp = os.path.join(cache_dir, f)
            try:
                if os.path.getatime(fp) < cutoff and os.path.getmtime(fp) < cutoff:
                    os.remove(fp)
            except OSError:
                pass
        print(f"[thumbs] {made} card thumbnails ready")
    except Exception as e:
        print(f"[thumbs] warm-up stopped: {_clean_err(e)}")


def _send_thumb(directory, fname, crop=True):
    """send_from_directory for thumbnails: letterbox bars cropped off, and
    scaled down when the page asked for a ?size=."""
    from flask import send_file
    path = os.path.join(directory, fname)
    side = _THUMB_SIZES.get(request.args.get("size", ""))
    small = _small_thumb(path, side, crop) if side else None
    if small:
        # Tagged by the cache key, not the copy's own mtime: two requests can
        # race to write the same copy, and the second write must not read as
        # a new picture to a browser holding the first.
        return send_file(small, mimetype="image/webp", conditional=True,
                         etag=os.path.splitext(os.path.basename(small))[0],
                         last_modified=os.stat(path).st_mtime)
    data = _letterbox_crop(path) if crop else None
    if data is None:
        return send_from_directory(directory, fname)
    st = os.stat(path)
    return send_file(io.BytesIO(data), mimetype="image/jpeg", conditional=True,
                     etag=f"crop-{st.st_mtime_ns:x}-{st.st_size:x}", last_modified=st.st_mtime)


@app.get("/thumb/<vid:video_id>")
def serve_thumb(video_id):
    conn = get_conn()
    row = conn.execute(
        "SELECT channel_name, file_path FROM downloaded_videos WHERE video_id = ?", (video_id,)
    ).fetchone()
    conn.close()
    # Look in artist folder (a collab's copies sit under each split name)
    for name in _artist_names(row["channel_name"] if row else None):
        artist_dir = os.path.join(get_artist_thumbs_dir(), _safe_dirname(name))
        for ext in (".jpg", ".jpeg", ".webp", ".png"):
            candidate = os.path.join(artist_dir, f"{video_id}{ext}")
            if os.path.exists(candidate):
                return _send_thumb(artist_dir, f"{video_id}{ext}")
    # Fallback to the sidecar next to the (resolved) video file
    if row and row["file_path"]:
        resolved = resolve_media_path(row["file_path"])
        if resolved:
            base = os.path.splitext(resolved)[0]
            for ext in (".jpg", ".jpeg", ".webp", ".png"):
                candidate = base + ext
                if os.path.exists(candidate):
                    return _send_thumb(os.path.dirname(os.path.abspath(candidate)), os.path.basename(candidate))
    return ("", 404)


def _latest_thumb_path(video_id):
    """Newest fetched thumbnail's path if one exists, else the original's."""
    vdir = _thumb_versions_dir(video_id)
    if os.path.isdir(vdir):
        files = [f for f in os.listdir(vdir) if f.lower().endswith((".jpg", ".jpeg", ".webp", ".png"))]
        if files:
            return os.path.join(vdir, max(files, key=lambda f: os.path.getmtime(os.path.join(vdir, f))))
    return _original_thumb_path(video_id)


@app.get("/thumb-latest/<vid:video_id>")
def serve_thumb_latest(video_id):
    """Newest fetched thumbnail if one exists, else the original."""
    path = _latest_thumb_path(video_id)
    if path:
        return _send_thumb(os.path.dirname(path), os.path.basename(path))
    return ("", 404)

# ---------------------------------------------------------------------------
# Chosen artist pictures
#
# By default an artist's picture is their newest video's thumbnail. The user
# can pick another video's thumbnail or upload an image, and frame it: a
# focus point (fractions of the source's width/height) and a zoom. The square
# avatar is rendered once on save, so every place that shows /artist-thumb
# gets it without knowing about the framing.
# ---------------------------------------------------------------------------

_AVATAR_SIZE      = 512
_AVATAR_FILE_RE   = re.compile(r"^[0-9a-f]{32}\.jpg$")
_AVATAR_UPLOAD_RE = re.compile(r"^[0-9a-f]{40}\.(?:jpg|png|webp)$")
_AVATAR_FORMATS   = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}


def get_artist_avatars_dir():
    return os.path.join(load_config()["data_directory"], "artist_avatars")


def _avatar_uploads_dir():
    return os.path.join(get_artist_avatars_dir(), "src")


def _render_avatar(source, fx, fy, zoom, letterbox):
    """JPEG bytes of the square cut of `source` centred on (fx, fy), its side
    the source's short side divided by zoom, pushed back inside the picture
    when the focus sits near an edge. letterbox: crop baked-in bars first, as
    /thumb-latest does, so the framing matches what the picker showed."""
    from PIL import ImageOps
    Image = _pil_image()
    data = _letterbox_crop(source) if letterbox else None
    with Image.open(io.BytesIO(data) if data else source) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        w, h = im.size
        side = min(w, h) / zoom
        left = min(max(fx * w - side / 2, 0), w - side)
        top  = min(max(fy * h - side / 2, 0), h - side)
        out = im.crop((round(left), round(top), round(left + side), round(top + side)))
        out = out.resize((_AVATAR_SIZE, _AVATAR_SIZE), Image.LANCZOS)
        buf = io.BytesIO()
        out.save(buf, "JPEG", quality=90)
        return buf.getvalue()


def _drop_avatar_files(conn, row):
    """Remove a replaced/cleared row's rendered avatar, and its uploaded
    source when no other artist uses that upload."""
    d = get_artist_avatars_dir()
    if row["file"] and _AVATAR_FILE_RE.match(row["file"]):
        try:
            os.remove(os.path.join(d, row["file"]))
        except OSError:
            pass
    up = row["upload"]
    if up and _AVATAR_UPLOAD_RE.match(up) and not conn.execute(
            "SELECT 1 FROM artist_avatars WHERE upload = ?", (up,)).fetchone():
        try:
            os.remove(os.path.join(_avatar_uploads_dir(), up))
        except OSError:
            pass


# An upload sits unused from the moment it is added until the picker saves it.
_AVATAR_ORPHAN_GRACE = 3600


def _sweep_avatar_files(conn, grace=_AVATAR_ORPHAN_GRACE):
    """Delete rendered avatars and uploaded images no artist uses: uploads
    the picker was cancelled on, leftovers of a crash. Files younger than
    `grace` seconds stay, so a picker still open keeps its upload. Callers
    hold _db_lock: set_artist_avatar writes its file before the row."""
    d = get_artist_avatars_dir()
    rows = conn.execute("SELECT file, upload FROM artist_avatars").fetchall()
    used = {r["file"] for r in rows} | {r["upload"] for r in rows if r["upload"]}
    cutoff = time.time() - grace
    for folder, pattern in ((d, _AVATAR_FILE_RE), (_avatar_uploads_dir(), _AVATAR_UPLOAD_RE)):
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for n in names:
            if n in used or not pattern.match(n):
                continue
            path = os.path.join(folder, n)
            try:
                if os.path.getmtime(path) <= cutoff:
                    os.remove(path)
            except OSError:
                pass


def sweep_avatar_files_on_open():
    """On opening a library no picker is open yet: every unused file goes."""
    with _db_lock:
        conn = get_conn()
        try:
            _sweep_avatar_files(conn, grace=0)
        finally:
            conn.close()


@app.get("/artist-avatars")
def list_artist_avatars():
    conn = get_conn()
    rows = conn.execute("SELECT * FROM artist_avatars").fetchall()
    conn.close()
    return jsonify({r["channel_name"]: {
        "video_id": r["video_id"], "upload": r["upload"],
        "focus_x": r["focus_x"], "focus_y": r["focus_y"], "zoom": r["zoom"],
        "v": r["file"][:8],
    } for r in rows})


@app.post("/artist-avatar/upload")
def upload_artist_avatar():
    """Keep an uploaded image (base64 in JSON, the page downsizes it first)
    as a picture source. Returns its token for /artist-avatar."""
    body = request.get_json(silent=True) or {}
    raw = body.get("data")
    if not isinstance(raw, str) or not raw:
        return jsonify({"ok": False, "error": "data required"}), 400
    if raw.startswith("data:"):
        raw = raw.split(",", 1)[-1]
    try:
        blob = base64.b64decode(raw, validate=True)
        Image = _pil_image()
        with Image.open(io.BytesIO(blob)) as im:
            ext = _AVATAR_FORMATS.get(im.format)
            im.verify()
    except Exception:
        return jsonify({"ok": False, "error": "Not an image this app can read"}), 400
    if not ext:
        return jsonify({"ok": False, "error": "Use a JPEG, PNG or WebP image"}), 400
    token = f"{hashlib.sha1(blob).hexdigest()}.{ext}"
    d = _avatar_uploads_dir()
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, token)
    with _db_lock:
        if os.path.exists(path):
            os.utime(path)    # added again: a fresh grace period before the sweep may take it
        else:
            with open(path, "wb") as f:
                f.write(blob)
        conn = get_conn()
        try:
            _sweep_avatar_files(conn)
        finally:
            conn.close()
    return jsonify({"ok": True, "upload": token})


@app.get("/artist-avatar-src/<token>")
def serve_artist_avatar_src(token):
    """An uploaded picture source, for re-framing it in the picker."""
    if not _AVATAR_UPLOAD_RE.match(token):
        return ("", 404)
    d = _avatar_uploads_dir()
    if not os.path.isfile(os.path.join(d, token)):
        return ("", 404)
    return send_from_directory(d, token)


@app.post("/artist-avatar")
def set_artist_avatar():
    """Choose an artist's picture: {name, video_id | upload, focus_x, focus_y, zoom}."""
    body = request.get_json(silent=True) or {}
    name = _body_name(body, "name")
    video_id, upload = body.get("video_id"), body.get("upload")
    if not name:
        return jsonify({"ok": False, "error": "name required"}), 400
    if bool(video_id) == bool(upload):
        return jsonify({"ok": False, "error": "give one of video_id or upload"}), 400
    try:
        fx   = min(max(float(body.get("focus_x", 0.5)), 0.0), 1.0)
        fy   = min(max(float(body.get("focus_y", 0.5)), 0.0), 1.0)
        zoom = min(max(float(body.get("zoom", 1)), 1.0), 8.0)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "focus and zoom must be numbers"}), 400
    if video_id:
        if not isinstance(video_id, str) or not _VIDEO_ID_RE.fullmatch(video_id):
            return jsonify({"ok": False, "error": "bad video_id"}), 400
        source = _latest_thumb_path(video_id)
        if not source:
            return jsonify({"ok": False, "error": "That video has no thumbnail"}), 404
    else:
        if not isinstance(upload, str) or not _AVATAR_UPLOAD_RE.match(upload):
            return jsonify({"ok": False, "error": "bad upload"}), 400
        source = os.path.join(_avatar_uploads_dir(), upload)
        if not os.path.isfile(source):
            return jsonify({"ok": False, "error": "Upload not found, add it again"}), 404
    try:
        jpeg = _render_avatar(source, fx, fy, zoom, letterbox=bool(video_id))
    except Exception:
        return jsonify({"ok": False, "error": "Could not read that image"}), 400
    fname = f"{uuid.uuid4().hex}.jpg"
    d = get_artist_avatars_dir()
    os.makedirs(d, exist_ok=True)
    with _db_lock:
        conn = get_conn()
        try:
            if not _known_artist(conn, name):
                return jsonify({"ok": False, "error": f"no videos from {name}"}), 404
            with open(os.path.join(d, fname), "wb") as f:
                f.write(jpeg)
            old = conn.execute("SELECT * FROM artist_avatars WHERE channel_name = ?", (name,)).fetchone()
            with conn:
                conn.execute('''
                    INSERT INTO artist_avatars (channel_name, video_id, upload, focus_x, focus_y, zoom, file)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(channel_name) DO UPDATE SET
                        video_id = excluded.video_id, upload = excluded.upload,
                        focus_x = excluded.focus_x, focus_y = excluded.focus_y, zoom = excluded.zoom,
                        file = excluded.file, updated_at = CURRENT_TIMESTAMP
                ''', (name, video_id or None, upload or None, fx, fy, zoom, fname))
            if old:
                _drop_avatar_files(conn, old)
            _sweep_avatar_files(conn)
        finally:
            conn.close()
    return jsonify({"ok": True, "v": fname[:8]})


@app.delete("/artist-avatar/<path:name>")
def clear_artist_avatar(name):
    """Back to the default picture: the newest video's thumbnail."""
    with _db_lock:
        conn = get_conn()
        try:
            old = conn.execute("SELECT * FROM artist_avatars WHERE channel_name = ?", (name,)).fetchone()
            if old:
                with conn:
                    conn.execute("DELETE FROM artist_avatars WHERE channel_name = ?", (name,))
                _drop_avatar_files(conn, old)
            _sweep_avatar_files(conn)
        finally:
            conn.close()
    return jsonify({"ok": True})

# ---------------------------------------------------------------------------
# Thumbnail versions (original stays with the video; fetched ones kept here)
# ---------------------------------------------------------------------------

def _thumb_versions_dir(video_id):
    return os.path.join(load_config()["data_directory"], "thumb_versions", video_id)


def _original_thumb_path(video_id):
    """Path of the original thumbnail (artist-folder copy, then file sidecar)."""
    conn = get_conn()
    row  = conn.execute(
        "SELECT channel_name, file_path FROM downloaded_videos WHERE video_id = ?", (video_id,)
    ).fetchone()
    conn.close()
    for name in _artist_names(row["channel_name"] if row else None):
        ad = os.path.join(get_artist_thumbs_dir(), _safe_dirname(name))
        for ext in (".jpg", ".jpeg", ".webp", ".png"):
            p = os.path.join(ad, f"{video_id}{ext}")
            if os.path.exists(p):
                return p
    if row and row["file_path"]:
        resolved = resolve_media_path(row["file_path"])
        if resolved:
            base = os.path.splitext(resolved)[0]
            for ext in (".jpg", ".jpeg", ".webp", ".png"):
                if os.path.exists(base + ext):
                    return base + ext
    return None


_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024   # thumbnails are well under this


# Only YouTube's image CDNs: the fallback url comes from yt-dlp output, so it
# must not be able to point (or redirect) us at localhost or the LAN.
_THUMB_HOSTS = ("ytimg.com", "ggpht.com", "googleusercontent.com")


def _check_thumb_url(url):
    parts = urllib.parse.urlsplit(str(url))
    host  = (parts.hostname or "").lower()
    if parts.scheme != "https" or not any(host == h or host.endswith("." + h) for h in _THUMB_HOSTS):
        raise ValueError("thumbnail host not allowed")


class _ThumbRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-check the host on every redirect hop."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_thumb_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_thumb_opener = urllib.request.build_opener(_ThumbRedirectHandler)


def _download_bytes(url):
    _check_thumb_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with _thumb_opener.open(req, timeout=20) as r:
        data = r.read(_MAX_DOWNLOAD_BYTES + 1)
    if len(data) > _MAX_DOWNLOAD_BYTES:
        raise ValueError("thumbnail too large")
    return data


# Thumbnails come off the network. Cap decoded size so a crafted image cannot
# balloon into gigabytes of pixels (Pillow decompression-bomb DoS).
_MAX_THUMB_PIXELS = 40_000_000   # ~ 8000x5000


def _pil_image():
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = _MAX_THUMB_PIXELS
    return Image


def _to_webp(raw):
    """Re-encode arbitrary image bytes to webp; None if Pillow can't decode."""
    try:
        import io
        Image = _pil_image()
        img = Image.open(io.BytesIO(raw))
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGB")
        buf = io.BytesIO()
        img.save(buf, "WEBP", quality=80, method=6)
        return buf.getvalue()
    except Exception:
        return None


def _fetch_youtube_thumb(video_id, fallback_url=None):
    """Return (bytes, ext). Prefers YouTube's native webp (matches Open Video
    Downloader byte-for-byte); falls back to the resolved url re-encoded to webp."""
    for variant in ("maxresdefault", "sddefault", "hqdefault"):
        try:
            return _download_bytes(f"https://i.ytimg.com/vi_webp/{video_id}/{variant}.webp"), ".webp"
        except Exception:
            continue
    if fallback_url and fallback_url not in ("", "NA"):
        raw = _download_bytes(fallback_url)          # may raise → caller handles
        conv = _to_webp(raw)
        if conv is not None:
            return conv, ".webp"
        ext = ".jpg"
        m = re.search(r"\.(jpg|jpeg|png|webp)(\?|$)", fallback_url, re.I)
        if m:
            ext = "." + m.group(1).lower()
        return raw, ext
    raise ValueError("no thumbnail available")


# Perceptual dedup: byte hashing misses the same image saved in a different
# format/resolution (e.g. original .webp vs fetched maxres .jpg). A dHash
# compares the actual pixels so visually-identical thumbnails are caught.
# dHash is coarse (8x8), so use two bands:
_PHASH_STRONG    = 2  # <= this: definitely the same image → silent dedup
_PHASH_THRESHOLD = 6  # STRONG < d <= this: ambiguous → ask the user (modal)


def _dhash(img_source):
    """64-bit difference hash from raw bytes or a file path; None if undecodable."""
    try:
        import io
        Image = _pil_image()
        src = io.BytesIO(img_source) if isinstance(img_source, (bytes, bytearray)) else img_source
        img = Image.open(src).convert("L").resize((9, 8))
        px = list(img.getdata())
        bits = 0
        for row in range(8):
            base = row * 9
            for col in range(8):
                bits = (bits << 1) | (1 if px[base + col] > px[base + col + 1] else 0)
        return bits
    except Exception:
        return None


def _phash_min_distance(new_hash, paths):
    """Smallest Hamming distance from new_hash to any existing image; None if uncomparable."""
    if new_hash is None:
        return None
    best = None
    for p in paths:
        h = _dhash(p)
        if h is not None:
            d = bin(new_hash ^ h).count("1")
            best = d if best is None else min(best, d)
    return best


@app.post("/fetch-thumbnail/<vid:video_id>")
def fetch_thumbnail(video_id):
    if (err := _not_youtube(video_id)):
        return err
    body  = request.get_json(silent=True) or {}
    force = bool(body.get("force")) or request.args.get("force") in ("1", "true")
    # YouTube's image CDN first: no yt-dlp call, so no bot check or rate limit
    # in the way. yt-dlp only resolves an odd thumbnail URL when that fails.
    try:
        data, ext = _fetch_youtube_thumb(video_id)
    except Exception:
        url = f"https://www.youtube.com/watch?v={video_id}"
        try:
            res = _ytdlp("--no-warnings", "--skip-download", "--print", "%(thumbnail)s", url, timeout=60)
        except Exception as e:                  # yt-dlp missing or hung
            return jsonify({"ok": False, "error": _clean_err(e)}), 502
        if res.returncode != 0:
            avail = _classify_unavailable(res.stderr)
            if avail:
                _set_availability(video_id, avail)
                return jsonify({"ok": False, "error": _ytdlp_error(res.stderr), "availability": avail}), 200
            return jsonify({"ok": False, "error": _ytdlp_error(res.stderr)}), 502
        thumb_url = (res.stdout or "").strip().splitlines()[0] if res.stdout.strip() else ""
        try:
            data, ext = _fetch_youtube_thumb(video_id, thumb_url)
        except Exception as e:
            return jsonify({"ok": False, "error": _clean_err(e)}), 502

    digest = hashlib.sha1(data).hexdigest()[:12]
    # Collect existing thumbnails: the original plus any fetched version.
    existing_paths = []
    op = _original_thumb_path(video_id)
    if op:
        existing_paths.append(op)
    vdir = _thumb_versions_dir(video_id)
    if os.path.isdir(vdir):
        existing_paths += [os.path.join(vdir, f) for f in os.listdir(vdir)]

    # 1) exact byte match (fast).
    seen = set()
    if op:
        try:
            with open(op, "rb") as fh:
                seen.add(hashlib.sha1(fh.read()).hexdigest()[:12])
        except OSError:
            pass
    if os.path.isdir(vdir):
        for f in os.listdir(vdir):
            seen.add(os.path.splitext(f)[0])
    if digest in seen:
        return jsonify({"ok": True, "added": False, "reason": "duplicate", "hash": digest})

    # 2) perceptual bands — same image in a different format/resolution.
    if not force:
        dist = _phash_min_distance(_dhash(bytes(data)), existing_paths)
        if dist is not None and dist <= _PHASH_STRONG:
            return jsonify({"ok": True, "added": False, "reason": "duplicate-visual", "hash": digest})
        if dist is not None and dist <= _PHASH_THRESHOLD:
            # Looks similar but might be a genuinely new thumbnail — let the user decide.
            import base64
            mime = "image/webp" if ext == ".webp" else ("image/png" if ext == ".png" else "image/jpeg")
            preview = "data:%s;base64,%s" % (mime, base64.b64encode(bytes(data)).decode())
            return jsonify({
                "ok": True, "added": False, "reason": "maybe-duplicate",
                "hash": digest, "distance": dist, "preview": preview,
            })

    os.makedirs(vdir, exist_ok=True)
    with open(os.path.join(vdir, digest + ext), "wb") as fh:
        fh.write(data)
    return jsonify({"ok": True, "added": True, "hash": digest, "file": digest + ext})


@app.get("/thumbnails/<vid:video_id>")
def list_thumbnails(video_id):
    items = []
    if _original_thumb_path(video_id):
        items.append({"kind": "original", "url": f"/thumb/{video_id}"})
    vdir = _thumb_versions_dir(video_id)
    if os.path.isdir(vdir):
        files = sorted(os.listdir(vdir), key=lambda n: os.path.getmtime(os.path.join(vdir, n)))
        for f in files:
            items.append({"kind": "fetched", "file": f, "url": f"/thumbnail-version/{video_id}/{f}"})
    return jsonify({"ok": True, "thumbnails": items})


@app.get("/thumbnail-version/<vid:video_id>/<path:fname>")
def serve_thumbnail_version(video_id, fname):
    vdir = _thumb_versions_dir(video_id)
    safe = os.path.basename(fname)
    if os.path.exists(os.path.join(vdir, safe)):
        return _send_thumb(vdir, safe)
    return ("", 404)


# ---------------------------------------------------------------------------
# Creator profiles (scraped from channel "About" panel)
# ---------------------------------------------------------------------------

_CREATOR_FIELDS = [
    "handle", "channel_url", "description", "country", "joined_date",
    "subscriber_count", "subscribers_text", "video_count", "total_views",
    "links", "email",
]


_SAFE_LINK_SCHEMES = ("http://", "https://")


def _unwrap_yt_redirect(url):
    """YouTube wraps every About-panel link as youtube.com/redirect?...&q=<target>.
    Return the real target so the link opens directly and its site is visible."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    host = (parts.hostname or "").lower()
    if not (host == "youtube.com" or host.endswith(".youtube.com")) or parts.path != "/redirect":
        return url
    target = (urllib.parse.parse_qs(parts.query).get("q") or [""])[0].strip()
    if not target:
        return url
    if "://" not in target:
        target = "https://" + target
    return target


def _safe_link(url):
    """Only keep web URLs. Scraped About-panel links are attacker-controlled and
    a javascript: href would execute in the dashboard when clicked."""
    if not isinstance(url, str):
        return None
    u = _unwrap_yt_redirect(url.strip()[:2000])
    return u if u.lower().startswith(_SAFE_LINK_SCHEMES) else None


def _safe_links(links):
    if not isinstance(links, list):
        return []
    out = []
    for item in links:
        if isinstance(item, dict):
            u = _safe_link(item.get("url"))
            if u:
                out.append({"title": str(item.get("title") or u), "url": u})
        elif isinstance(item, str):
            u = _safe_link(item)
            if u:
                out.append({"title": u, "url": u})
    return out


def _creator_row_to_dict(row):
    d = dict(row)
    try:
        # Re-run the filter on read: rows saved before redirect unwrapping still
        # hold youtube.com/redirect wrappers.
        d["links"] = _safe_links(json.loads(d["links"])) if d.get("links") else []
    except (TypeError, ValueError):
        d["links"] = []
    return d


@app.post("/creator")
def upsert_creator():
    body         = request.get_json(silent=True) or {}
    channel_name = _clean_name(body.get("channel_name") if isinstance(body.get("channel_name"), str) else "")
    if not channel_name:
        return jsonify({"ok": False, "error": "channel_name required"}), 400

    links      = _safe_links(body.get("links"))
    links_json = json.dumps(links) if links else None
    vals = {
        "channel_name":     channel_name,
        "handle":           _text(body.get("handle"), 200),
        "channel_url":      _safe_link(body.get("channel_url")),
        "description":      _text(body.get("description"), 10000),
        "country":          _text(body.get("country"), 100),
        "joined_date":      _text(body.get("joined_date"), 100),
        "subscriber_count": _count(body.get("subscriber_count")),
        "subscribers_text": _text(body.get("subscribers_text"), 100),
        "video_count":      _count(body.get("video_count")),
        "total_views":      _count(body.get("total_views")),
        "links":            links_json,
        "email":            _text(body.get("email"), 320),
    }
    # Only overwrite a stored field when the new payload actually carries a value,
    # so a partial capture never blanks out previously-saved data.
    set_clauses = ", ".join(
        f"{f}=COALESCE(excluded.{f}, creators.{f})" for f in _CREATOR_FIELDS
    )
    with _db_lock:
        conn = get_conn()
        # A profile captured under a channel's old name belongs to its new one.
        vals["channel_name"] = _aliases(conn).get(channel_name, channel_name)
        conn.execute(f'''
            INSERT INTO creators
                (channel_name, handle, channel_url, description, country, joined_date,
                 subscriber_count, subscribers_text, video_count, total_views, links, email)
            VALUES (:channel_name, :handle, :channel_url, :description, :country, :joined_date,
                    :subscriber_count, :subscribers_text, :video_count, :total_views, :links, :email)
            ON CONFLICT(channel_name) DO UPDATE SET
                {set_clauses},
                captured_at=CURRENT_TIMESTAMP
        ''', vals)
        conn.commit()
        conn.close()
    return jsonify({"ok": True})


@app.get("/creators")
def list_creators():
    conn = get_conn()
    rows = conn.execute("SELECT * FROM creators ORDER BY channel_name").fetchall()
    conn.close()
    return jsonify([_creator_row_to_dict(r) for r in rows])


@app.get("/creator/<path:channel_name>")
def get_creator(channel_name):
    conn = get_conn()
    row  = conn.execute(
        "SELECT * FROM creators WHERE channel_name = ?", (channel_name,)
    ).fetchone()
    conn.close()
    if not row:
        return jsonify({"ok": False, "error": "not found"}), 404
    return jsonify(_creator_row_to_dict(row))


def _linked_artists(conn, channel_name):
    row = conn.execute(
        "SELECT group_id FROM artist_links WHERE channel_name = ?", (channel_name,)
    ).fetchone()
    if not row:
        return []
    rows = conn.execute(
        "SELECT channel_name FROM artist_links WHERE group_id = ? AND channel_name != ? "
        "ORDER BY channel_name COLLATE NOCASE",
        (row["group_id"], channel_name),
    ).fetchall()
    return [r["channel_name"] for r in rows]


@app.get("/artist-links/<path:channel_name>")
def get_artist_links(channel_name):
    conn = get_conn()
    names = _linked_artists(conn, channel_name)
    conn.close()
    return jsonify(names)


def _body_name(body, key):
    v = body.get(key)
    return _clean_name(v) if isinstance(v, str) else None


def _known_artist(conn, name):
    """A name some video credits (alone or in a collab) or a captured creator.
    Rows keyed by a typo or a stale name would never show anywhere."""
    if conn.execute("SELECT 1 FROM creators WHERE channel_name = ?", (name,)).fetchone():
        return True
    rows = conn.execute(
        "SELECT DISTINCT channel_name FROM downloaded_videos WHERE instr(channel_name, ?) > 0", (name,))
    return any(name in _artist_names(r[0]) for r in rows)


@app.post("/artist-links")
def link_artists():
    """Mark two channels as the same person. Linking into an existing group
    pulls the whole other group along, so A-B plus B-C ends as one A-B-C group."""
    body = request.get_json(silent=True) or {}
    a, b = _body_name(body, "a"), _body_name(body, "b")
    if not a or not b or a == b:
        return jsonify({"ok": False, "error": "two different channel names required"}), 400
    with _db_lock:
        conn = get_conn()
        unknown = [n for n in (a, b) if not _known_artist(conn, n)]
        if unknown:
            conn.close()
            return jsonify({"ok": False, "error": f"no videos from {unknown[0]}"}), 404
        groups = {
            r["channel_name"]: r["group_id"]
            for r in conn.execute(
                "SELECT channel_name, group_id FROM artist_links WHERE channel_name IN (?, ?)", (a, b)
            )
        }
        ga, gb = groups.get(a), groups.get(b)
        if ga is None and gb is None:
            gid = (conn.execute("SELECT MAX(group_id) FROM artist_links").fetchone()[0] or 0) + 1
            conn.executemany(
                "INSERT INTO artist_links (channel_name, group_id) VALUES (?, ?)", [(a, gid), (b, gid)]
            )
        elif ga is None:
            conn.execute("INSERT INTO artist_links (channel_name, group_id) VALUES (?, ?)", (a, gb))
            gid = gb
        elif gb is None:
            conn.execute("INSERT INTO artist_links (channel_name, group_id) VALUES (?, ?)", (b, ga))
            gid = ga
        else:
            conn.execute("UPDATE artist_links SET group_id = ? WHERE group_id = ?", (ga, gb))
            gid = ga
        conn.commit()
        names = _linked_artists(conn, a)
        conn.close()
    return jsonify({"ok": True, "linked": names})


@app.delete("/artist-links/<path:channel_name>")
def unlink_artist(channel_name):
    """Take one channel out of its group. A group left with a single member is
    dissolved, since one channel linked to nothing means nothing."""
    with _db_lock:
        conn = get_conn()
        row = conn.execute(
            "SELECT group_id FROM artist_links WHERE channel_name = ?", (channel_name,)
        ).fetchone()
        if row:
            conn.execute("DELETE FROM artist_links WHERE channel_name = ?", (channel_name,))
            left = conn.execute(
                "SELECT COUNT(*) FROM artist_links WHERE group_id = ?", (row["group_id"],)
            ).fetchone()[0]
            if left < 2:
                conn.execute("DELETE FROM artist_links WHERE group_id = ?", (row["group_id"],))
            conn.commit()
        conn.close()
    return jsonify({"ok": True})


_CHANNEL_STATUSES = ("abandoned", "deleted", "banned")


@app.get("/channel-status")
def list_channel_status():
    conn = get_conn()
    rows = conn.execute("SELECT channel_name, status, marked_at FROM channel_status").fetchall()
    conn.close()
    return jsonify({r["channel_name"]: {"status": r["status"], "marked_at": r["marked_at"]} for r in rows})


@app.post("/channel-status")
def set_channel_status():
    """Mark a channel abandoned, deleted or banned; a null status clears the mark."""
    body         = request.get_json(silent=True) or {}
    channel_name = _body_name(body, "channel_name")
    status       = body.get("status")
    if not channel_name:
        return jsonify({"ok": False, "error": "channel_name required"}), 400
    if status is not None and status not in _CHANNEL_STATUSES:
        return jsonify({"ok": False, "error": "status must be abandoned, deleted, banned or null"}), 400
    with _db_lock:
        conn = get_conn()
        if status is not None and not _known_artist(conn, channel_name):
            conn.close()
            return jsonify({"ok": False, "error": f"no videos from {channel_name}"}), 404
        if status is None:
            conn.execute("DELETE FROM channel_status WHERE channel_name = ?", (channel_name,))
        else:
            conn.execute('''
                INSERT INTO channel_status (channel_name, status) VALUES (?, ?)
                ON CONFLICT(channel_name) DO UPDATE SET status = excluded.status, marked_at = CURRENT_TIMESTAMP
            ''', (channel_name, status))
        conn.commit()
        conn.close()
    return jsonify({"ok": True})


@app.get("/artist-ratings")
def list_artist_ratings():
    """Every rated artist: {channel_name: rating}, 1 to 10 (half stars)."""
    conn = get_conn()
    rows = conn.execute("SELECT channel_name, rating FROM artist_ratings").fetchall()
    conn.close()
    return jsonify({r["channel_name"]: r["rating"] for r in rows})


@app.post("/artist-ratings")
def set_artist_rating():
    """Rate an artist 1 to 10 (half stars: 7 is three and a half); a null
    rating clears it."""
    body         = request.get_json(silent=True) or {}
    channel_name = _body_name(body, "channel_name")
    rating       = body.get("rating")
    if not channel_name:
        return jsonify({"ok": False, "error": "channel_name required"}), 400
    if rating is not None and (not isinstance(rating, int) or isinstance(rating, bool)
                               or not 1 <= rating <= MAX_RATING):
        return jsonify({"ok": False, "error": f"rating must be a whole number from 1 to {MAX_RATING}, or null"}), 400
    with _db_lock:
        conn = get_conn()
        if rating is not None and not _known_artist(conn, channel_name):
            conn.close()
            return jsonify({"ok": False, "error": f"no videos from {channel_name}"}), 404
        if rating is None:
            conn.execute("DELETE FROM artist_ratings WHERE channel_name = ?", (channel_name,))
        else:
            conn.execute('''
                INSERT INTO artist_ratings (channel_name, rating) VALUES (?, ?)
                ON CONFLICT(channel_name) DO UPDATE SET rating = excluded.rating, rated_at = CURRENT_TIMESTAMP
            ''', (channel_name, rating))
        conn.commit()
        conn.close()
    return jsonify({"ok": True, "rating": rating})


# ---------------------------------------------------------------------------
# Upload feed
#
# YouTube publishes each channel's 15 latest uploads as a public RSS feed: no
# account, cookie or API key. The poller reads the feed of every channel whose
# id the library knows, one request a second, and keeps what it finds in
# feed_items. The inbox lists the uploads that aren't in the library yet.
#
# Channel ids come from pages the userscript sees, from yt-dlp fetches, or are
# pasted by hand. The backend never loads a channel page to look one up.
# ---------------------------------------------------------------------------

_CHANNEL_ID_RE  = re.compile(r"UC[A-Za-z0-9_-]{22}")
_CHANNEL_URL_RE = re.compile(
    r"(?:https?://)?(?:(?:www|m)\.)?youtube\.com/channel/(UC[A-Za-z0-9_-]{22})/?(?:[?#].*)?", re.I)
_FEED_URL       = "https://www.youtube.com/feeds/videos.xml?channel_id={}"
_FEED_MAX_BYTES = 2 * 1024 * 1024
_FEED_GAP_SECS  = 1.0
# Uploads this recent count as new even on a channel's first poll, so linking
# a channel shows what it posted this week rather than nothing.
_FEED_FRESH_DAYS = 3
_FEED_ATOM = "{http://www.w3.org/2005/Atom}"
_FEED_YT   = "{http://www.youtube.com/xml/schemas/2015}"
_feed_wake     = threading.Event()
_feed_run_lock = threading.Lock()          # one poll pass at a time
_feed_running  = threading.Event()
_feed_force    = threading.Event()         # "Check now" waiting for the poller


def _channel_id_from(value):
    """A channel id from the bare id or a /channel/ URL, else None. An @handle
    can't be turned into an id without loading the channel page."""
    if not isinstance(value, str):
        return None
    v = value.strip()
    m = _CHANNEL_URL_RE.fullmatch(v)
    if m:
        return m.group(1)
    return v if _CHANNEL_ID_RE.fullmatch(v) else None


def _link_channel_id(conn, channel_name, channel_id, via, youtube_name=None):
    """Record which channel id a name is, and the name YouTube shows for it
    now. Automatic sources only fill a name that has none: one video of an
    artist can sit on someone else's channel (a reupload, a label), and a
    channel keeps its id through a rename, so a different id reported later is
    more likely wrong than new. Only a link made by hand replaces one. The
    YouTube name is kept only when it comes with the stored id. True when the
    stored id changed.

    Knowing the id is not following: a link found automatically starts
    unfollowed, so the Inbox only polls channels the user chose (the artist
    page's Follow button, one click once the id is known)."""
    row = conn.execute("SELECT channel_id FROM channel_ids WHERE channel_name = ?",
                       (channel_name,)).fetchone()
    changed = not row or (row["channel_id"] != channel_id and via == "manual")
    if changed:
        conn.execute('''
            INSERT INTO channel_ids (channel_name, channel_id, found_via, unfollowed) VALUES (?, ?, ?, ?)
            ON CONFLICT(channel_name) DO UPDATE SET
                channel_id = excluded.channel_id, found_via = excluded.found_via,
                unfollowed = 0, youtube_name = NULL, updated_at = CURRENT_TIMESTAMP
        ''', (channel_name, channel_id, via, 0 if via == "manual" else 1))
    if youtube_name:
        conn.execute("UPDATE channel_ids SET youtube_name = ? WHERE channel_name = ? AND channel_id = ?",
                     (youtube_name, channel_name, channel_id))
    return changed


def _name_for_upload(conn, video_id, uploader):
    """The library name a video's channel goes by: its credit when that is one
    artist, the matching part of a collab credit, or the uploader's own name
    when no video is given but the library knows it. None when unsure."""
    row = conn.execute(
        "SELECT channel_name FROM downloaded_videos WHERE video_id = ? AND status IN ('downloaded', 'attached')",
        (video_id,)).fetchone() if video_id else None
    # A channel still shown under a name the library renamed from.
    uploader = _aliases(conn).get(uploader, uploader) if uploader else uploader
    if row:
        names = _artist_names(row["channel_name"])
        if len(names) == 1:
            return names[0]
        return uploader if uploader in names else None
    return uploader if uploader and _known_artist(conn, uploader) else None


def _parse_feed(data):
    import xml.etree.ElementTree as ET
    # A feed has no reason to declare entities; refusing them keeps expansion
    # tricks out of the parser.
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise ValueError("unexpected DTD in feed")
    out = []
    for e in ET.fromstring(data).findall(f"{_FEED_ATOM}entry"):
        vid = _valid_video_id(e.findtext(f"{_FEED_YT}videoId"))
        if not vid:
            continue
        link = e.find(f"{_FEED_ATOM}link[@rel='alternate']")
        href = link.get("href", "") if link is not None else ""
        out.append({
            "video_id":     vid,
            "title":        _text(e.findtext(f"{_FEED_ATOM}title")),
            "published_at": _text(e.findtext(f"{_FEED_ATOM}published"), 40),
            # The feed links a Short as /shorts/<id>, everything else as watch?v=.
            "is_short":     "/shorts/" in href,
        })
    return out


def _fetch_feed(channel_id):
    req = urllib.request.Request(_FEED_URL.format(channel_id),
                                 headers={"User-Agent": f"VidVlt/{__version__} (feed reader)"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = r.read(_FEED_MAX_BYTES + 1)
    if len(data) > _FEED_MAX_BYTES:
        raise ValueError("feed too large")
    return _parse_feed(data)


def _due_feed_channels(hours, force):
    """Channel ids to poll, longest-unchecked first. A channel the user marked
    abandoned, deleted or banned is left alone."""
    conn = get_conn()
    rows = conn.execute('''
        SELECT DISTINCT c.channel_id, f.checked_at FROM channel_ids c
        LEFT JOIN feed_channels f ON f.channel_id = c.channel_id
        WHERE c.unfollowed = 0
          AND c.channel_name NOT IN (SELECT channel_name FROM channel_status)
          AND (? OR f.checked_at IS NULL OR f.checked_at <= datetime('now', ?))
        ORDER BY f.checked_at IS NOT NULL, f.checked_at
    ''', (1 if force else 0, f"-{round(hours * 60)} minutes")).fetchall()
    conn.close()
    return [r["channel_id"] for r in rows]


def _feed_fresh(published_at):
    """Published in the last few days (an old video turning up in a feed,
    made public late, is not a new upload)."""
    try:
        when = datetime.fromisoformat((published_at or "").replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - when < timedelta(days=_FEED_FRESH_DAYS)


def _store_feed(channel_id, items, error):
    with _db_lock:
        conn = get_conn()
        with conn:
            if items is None:
                conn.execute('''
                    INSERT INTO feed_channels (channel_id, checked_at, check_error)
                    VALUES (?, CURRENT_TIMESTAMP, ?)
                    ON CONFLICT(channel_id) DO UPDATE SET
                        checked_at = CURRENT_TIMESTAMP, check_error = excluded.check_error
                ''', (channel_id, error))
            else:
                seeded = conn.execute(
                    "SELECT seeded FROM feed_channels WHERE channel_id = ?", (channel_id,)).fetchone()
                first = not (seeded and seeded["seeded"])
                queued = False
                for it in items:
                    new = not conn.execute("SELECT 1 FROM feed_items WHERE video_id = ?",
                                           (it["video_id"],)).fetchone()
                    conn.execute('''
                        INSERT INTO feed_items (video_id, channel_id, title, published_at, is_short, backlog)
                        VALUES (?, ?, ?, ?, ?,
                                ? AND COALESCE(julianday(?) < julianday('now', ?), 1))
                        ON CONFLICT(video_id) DO UPDATE SET
                            title = COALESCE(excluded.title, feed_items.title),
                            is_short = excluded.is_short
                    ''', (it["video_id"], channel_id, it["title"], it["published_at"],
                          1 if it["is_short"] else 0,
                          1 if first else 0, it["published_at"], f"-{_FEED_FRESH_DAYS} days"))
                    # Auto-download (off unless turned on for this creator):
                    # fresh uploads new since the last check, never Shorts.
                    if not first and not it["is_short"] and _feed_fresh(it["published_at"]):
                        queued = _dl_auto_queue(conn, channel_id, it["video_id"], it["title"], new) or queued
                conn.execute('''
                    INSERT INTO feed_channels (channel_id, checked_at, check_error, seeded)
                    VALUES (?, CURRENT_TIMESTAMP, NULL, 1)
                    ON CONFLICT(channel_id) DO UPDATE SET
                        checked_at = CURRENT_TIMESTAMP, check_error = NULL, seeded = 1
                ''', (channel_id,))
                if queued:
                    _dl_wake.set()
        conn.close()


def _feed_pass(force=False):
    """Poll every due channel of the library active when the pass starts.
    False when a pass is already running."""
    if not _feed_run_lock.acquire(blocking=False):
        return False
    _feed_running.set()
    try:
        cfg = load_config()
        with _pinned_profile(cfg["active_profile"]):
            for i, cid in enumerate(_due_feed_channels(cfg["feed_interval_hours"], force)):
                if i:
                    time.sleep(_FEED_GAP_SECS)
                items, error = None, None
                try:
                    items = _fetch_feed(cid)
                except urllib.error.HTTPError as e:
                    error = "Channel not found on YouTube" if e.code == 404 else f"YouTube answered HTTP {e.code}"
                except Exception as e:
                    error = _clean_err(e)[:300] or "fetch failed"
                _store_feed(cid, items, error)
    finally:
        _feed_running.clear()
        _feed_run_lock.release()
    return True


def _feed_loop():
    """Background poller. Wakes every few minutes (or when told) and polls the
    channels whose interval has passed; most wakes find nothing due."""
    time.sleep(20)                         # let startup and the first scan settle
    while True:
        # Cleared before the pass, so a wake that lands during it isn't lost.
        _feed_wake.clear()
        force = _feed_force.is_set()
        _feed_force.clear()
        try:
            if force or load_config().get("feed_enabled", True):
                _feed_pass(force)
        except Exception as e:
            print(f"[feed] {_clean_err(e)}")
        _feed_wake.wait(timeout=300)


def _feed_artists(conn):
    """YouTube artists in the library the feed could cover: not marked
    abandoned, deleted or banned."""
    marked = {r[0] for r in conn.execute("SELECT channel_name FROM channel_status")}
    names = set()
    for r in conn.execute(
            "SELECT DISTINCT channel_name FROM downloaded_videos "
            "WHERE status = 'downloaded' AND COALESCE(source, 'youtube') = 'youtube'"):
        names.update(_artist_names(r[0]))
    return sorted(names - marked, key=str.casefold)


def _inbox_rows(conn, where="1"):
    """Feed uploads not in the library under any status and not removed from
    the inbox, newest first, each with the library name of its channel."""
    return conn.execute(f'''
        SELECT f.*, n.channel_name FROM feed_items f
        JOIN (SELECT channel_id, MIN(channel_name) AS channel_name FROM channel_ids
              WHERE unfollowed = 0 AND channel_name NOT IN (SELECT channel_name FROM channel_status)
              GROUP BY channel_id) n ON n.channel_id = f.channel_id
        WHERE f.video_id NOT IN (SELECT video_id FROM downloaded_videos) AND f.dismissed = 0 AND {where}
        ORDER BY f.published_at DESC
    ''').fetchall()


@app.post("/feed/dismiss")
def feed_dismiss():
    """Take an upload out of the Inbox, or put it back ({"dismissed": false},
    the Undo). Nothing else changes: the video isn't marked anywhere."""
    body     = request.get_json(silent=True) or {}
    video_id = str(body.get("video_id") or "").strip()
    if not _valid_video_id(video_id):
        return jsonify({"ok": False, "error": "bad video id"}), 400
    with _db_lock:
        conn = get_conn()
        n = conn.execute("UPDATE feed_items SET dismissed = ? WHERE video_id = ?",
                         (0 if body.get("dismissed") is False else 1, video_id)).rowcount
        conn.commit()
        conn.close()
    return jsonify({"ok": bool(n)}), (200 if n else 404)


@app.get("/feed")
def get_feed():
    cfg  = load_config()
    conn = get_conn()
    items   = [dict(r) for r in _inbox_rows(conn)]
    artists = _feed_artists(conn)
    linked  = {r["channel_name"]: dict(r) for r in conn.execute('''
        SELECT c.channel_name, c.channel_id, f.checked_at, f.check_error FROM channel_ids c
        LEFT JOIN feed_channels f ON f.channel_id = c.channel_id
        WHERE c.unfollowed = 0''')}
    last = conn.execute("SELECT MAX(checked_at) FROM feed_channels").fetchone()[0]
    # Who the poller checks: the same rows as _due_feed_channels.
    followed = [dict(r) for r in conn.execute('''
        SELECT c.channel_name, c.channel_id, f.checked_at, f.check_error FROM channel_ids c
        LEFT JOIN feed_channels f ON f.channel_id = c.channel_id
        WHERE c.unfollowed = 0 AND c.channel_name NOT IN (SELECT channel_name FROM channel_status)''')]
    followed.sort(key=lambda r: r["channel_name"].casefold())
    conn.close()
    return jsonify({
        "items":        items,
        "followed":     followed,
        "artists":      len(artists),
        "unlinked":     [n for n in artists if n not in linked],
        "errors":       [{"channel_name": n, "error": linked[n]["check_error"]}
                         for n in artists if n in linked and linked[n]["check_error"]],
        "last_checked": last,
        "checking":     _feed_running.is_set() or _feed_force.is_set(),
        "enabled":      cfg["feed_enabled"],
        "interval_hours": cfg["feed_interval_hours"],
        "shorts":       cfg["feed_shorts"],
    })


@app.get("/feed/count")
def feed_count():
    """New uploads waiting in the inbox: not backlog, Shorts only if shown."""
    shorts = load_config()["feed_shorts"]
    conn = get_conn()
    n = len(_inbox_rows(conn, "f.backlog = 0" + ("" if shorts else " AND f.is_short = 0")))
    conn.close()
    return jsonify({"count": n, "checking": _feed_running.is_set() or _feed_force.is_set()})


@app.post("/feed/check")
def feed_check():
    """Poll every channel now. The poller thread runs it, right away or right
    after the pass in progress. Works with polling switched off: the user
    asked for this one."""
    _feed_force.set()
    _feed_wake.set()
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Download queue
# ---------------------------------------------------------------------------
# YouTube videos only, one at a time, with the yt-dlp already on the PATH (the
# app never ships or updates one). Each job downloads into its own folder under
# the data directory, out of the watcher's sight, then goes through the same
# filing as an import: <watch>/<artist>/, tracked, thumbnail and all.

_DL_FORMAT   = "bv*[vcodec^=avc1]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b"


def _dl_quality_ok(q):
    """'best', 'audio', or a height cap ('1080'; any height the size list offers)."""
    # ASCII digits only: str.isdigit() also takes "²" (int() then raises) and
    # other scripts' digits, which would reach yt-dlp's -S as is.
    return q in ("best", "audio") or (re.fullmatch(r"[0-9]{3,4}", q) is not None and 100 <= int(q) <= 4320)
_DL_TEMPLATE = "%(title).{}B-%(id)s.%(ext)s"


def _dl_template(folder):
    """The output template, its title cut to fit the folder's filesystem.
    Most allow 255 bytes a name, but an encrypted home (eCryptfs) only 143.
    64 bytes are kept for "-<id>", yt-dlp's ".f251.webm.part-Frag12.part"
    style suffixes, and the "/" -> "⧸" swaps that grow the title after the cut."""
    try:
        name_max = os.pathconf(folder, "PC_NAME_MAX")
    except (OSError, ValueError):
        name_max = 255
    return _DL_TEMPLATE.format(max(40, min(180, name_max - 64)))
# "|" between fields: yt-dlp pads them with spaces, and "Unknown B/s" has one.
_DL_PROG_TPL = ("download:cvprog|%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s"
                "|%(progress._downloaded_bytes_str)s|%(progress._total_bytes_str,progress._total_bytes_estimate_str)s"
                "|%(info.vcodec)s")
_DL_PROGRESS = re.compile(r"cvprog\|\s*([\d.]+)%?\|([^|]*)\|([^|]*)\|([^|]*)\|([^|]*)\|([^|]*)")
_DL_UNKNOWN  = ("", "NA", "N/A", "Unknown", "Unknown B/s", "None")
_DL_ANSI     = re.compile(r"\x1b\[[0-9;]*m")

_dl_wake  = threading.Event()
_dl_state = threading.Lock()                # guards _dl_live
_dl_live  = {}                              # the running job: id, profile, proc, progress, cancel


def _dl_folder(job_id):
    return os.path.join(load_config()["data_directory"], "downloads", str(int(job_id)))


def _dl_quality_args(quality):
    if quality == "audio":
        # The m4a stream as is (no re-encode); the library files it as an audio entry.
        return ["-f", "ba[ext=m4a]/ba", "-x", "--audio-format", "m4a"]
    if quality.isdigit():
        # The biggest picture up to the cap, H.264 when that size has it.
        # Above 1080p YouTube has only VP9/AV1, still muxed into an mp4.
        return ["-f", "bv*+ba/b", "-S", f"res:{quality},vcodec:h264,acodec:aac",
                "--merge-output-format", "mp4"]
    return ["-f", _DL_FORMAT, "--merge-output-format", "mp4"]


# Signed in, yt-dlp also asks YouTube's embedded-player client for formats,
# and some of its stream URLs (seen on videos with dubbed audio tracks) answer
# 403 Forbidden. A 403 retries once without that client; the other clients'
# URLs work, and the stream already downloaded is resumed, not fetched again.
_DL_403_RETRY = ["--extractor-args", "youtube:player_client=default,-web_embedded"]


def _dl_argv(video_id, folder, quality="best", auto=False, extra=()):
    # Queued by the feed: a stream still live or a premiere not out yet is
    # skipped (and tried again later) rather than recorded for hours.
    wait = ["--match-filters", "!is_live & live_status != is_upcoming"] if auto else []
    return (["yt-dlp", "--no-update"] + _cookie_args() + _js_runtime_args() + wait + list(extra) + [
        "--no-playlist", "--newline", "--progress",
        "--progress-template", _DL_PROG_TPL,
    ] + _dl_quality_args(quality) + [
        "--embed-metadata", "--embed-chapters", "--embed-thumbnail", "--write-thumbnail",
        # The library files a video under its channel; yt-dlp's own artist
        # field would put a music video under the song's artist instead.
        "--parse-metadata", "%(channel,uploader)s:%(meta_artist)s",
        "-P", folder, "-o", _dl_template(folder),
        "--", f"https://www.youtube.com/watch?v={video_id}",
    ])


def _dl_result(folder):
    """The one finished video yt-dlp left in a job's folder, or None."""
    try:
        names = os.listdir(folder)
    except OSError:
        return None
    # "<name>.f137.mp4": one stream of a download that never got merged.
    vids = [n for n in names if n.lower().endswith(_LIBRARY_EXTS)
            and not _is_temp_file(os.path.join(folder, n))
            and not re.search(r"\.f\d+\.\w+$", n)]
    return os.path.join(folder, vids[0]) if len(vids) == 1 else None


def _dl_finish(job_id, status, error=None, file_path=None):
    with _db_lock:
        conn = get_conn()
        conn.execute("UPDATE download_jobs SET status=?, error=?, file_path=?, "
                     "finished_at=CURRENT_TIMESTAMP WHERE id=?", (status, error, file_path, job_id))
        conn.commit()
        conn.close()


class _DlStopped(Exception):
    """The app is quitting: leave the job "running" so the next launch redoes it."""


class _DlPaused(Exception):
    """The user paused the queue midway: the job goes back in line, its partial
    download kept so yt-dlp picks up where it stopped."""


def _dl_paused(conn):
    row = conn.execute("SELECT value FROM download_state WHERE key='paused'").fetchone()
    return bool(row and row["value"] == "1")


def _dl_flag(name):
    with _dl_state:
        return bool(_dl_live.get(name))


def _dl_interrupted():
    with _dl_state:
        return any(_dl_live.get(k) for k in ("cancel", "stopping", "pausing"))


def _dl_spawn(argv):
    """Run one yt-dlp download, feeding _dl_live its progress.
    Returns (exit code, the last lines it printed)."""
    tail = []
    proc = subprocess.Popen(_die_with_parent() + argv,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, text=True, errors="replace",
                            bufsize=1, start_new_session=True)
    with _dl_state:
        _dl_live["proc"] = proc
        if _dl_live.get("cancel") or _dl_live.get("stopping") or _dl_live.get("pausing"):
            _dl_kill(proc)
    try:
        for line in proc.stdout:
            line = _DL_ANSI.sub("", line).strip()
            m = _DL_PROGRESS.match(line)
            if m:
                try:
                    pct = float(m.group(1))
                except ValueError:
                    continue
                speed, eta, done_b, total_b, vcodec = (
                    "" if g.strip() in _DL_UNKNOWN else g.strip() for g in m.groups()[1:])
                with _dl_state:
                    # A "best" download is two passes, the picture then the
                    # sound, each from 0 to 100 %; say which one this is.
                    _dl_live["progress"] = {"percent": pct, "speed": speed, "eta": eta,
                                            "downloaded": done_b, "total": total_b,
                                            "stream": "audio" if vcodec == "none" else "video" if vcodec else ""}
            elif line:
                tail = (tail + [line])[-30:]
                # Streams are down; ffmpeg merges them and embeds the tags.
                if re.match(r"\[(Merger|Metadata|EmbedThumbnail|Fixup\w*|ThumbnailsConvertor)\]", line):
                    with _dl_state:
                        _dl_live["progress"] = {"percent": 100.0, "speed": "", "eta": "", "finishing": True}
    finally:
        with _dl_state:
            if proc.poll() is None:
                _dl_kill(proc)
            proc.wait()
            _dl_live.pop("proc", None)     # reaped: its pid may belong to someone else now
    return proc.returncode, "\n".join(tail)


def _dl_run(job):
    """Download one job and file it. Returns the columns to store."""
    folder  = _dl_folder(job["id"])
    quality = job.get("quality") or "best"
    marker  = os.path.join(folder, ".quality")
    try:
        with open(marker) as f:
            kept = f.read().strip()
    except OSError:
        kept = None
    if kept != quality:
        shutil.rmtree(folder, ignore_errors=True)    # a file kept from a try at another quality
    os.makedirs(folder, exist_ok=True)
    with open(marker, "w") as f:
        f.write(quality)
    # Retried after a filing failure: the file is already here, and yt-dlp
    # would only say so. File it again rather than download it again.
    if not _dl_result(folder):
        argv = _dl_argv(job["video_id"], folder, quality, bool(job.get("auto")))
        code, text = _dl_spawn(argv)
        if code != 0 and "HTTP Error 403" in text and not _dl_interrupted():
            print(f"[downloads] {job['video_id']}: 403, retrying without the embedded-player client")
            argv = _dl_argv(job["video_id"], folder, quality, bool(job.get("auto")), _DL_403_RETRY)
            code, text = _dl_spawn(argv)
        if _dl_flag("stopping"):
            raise _DlStopped()
        if _dl_flag("cancel"):
            return {"status": "canceled"}
        # Paused after yt-dlp was already done: nothing to lose, file it.
        if code != 0 and _dl_flag("pausing"):
            raise _DlPaused()
        if job.get("auto") and ("does not pass filter" in text
                                or re.search(r"Premieres in|live event will begin|is_upcoming", text)):
            return {"status": "failed", "error": _DL_NOT_OUT}
        if code != 0:
            hint = _ytdlp_formats_hint(text)
            err  = _ytdlp_error(text)
            return {"status": "failed", "error": f"{err} ({hint})" if hint else err}
    if _dl_flag("cancel"):
        return {"status": "canceled"}
    path = _dl_result(folder)
    if not path:
        return {"status": "failed",
                "error": "yt-dlp finished without leaving a video (a download archive in your yt-dlp config?)"}
    r = _file_into_library(path, load_config()["watch_directory"])
    if r["status"] == "filed":
        shutil.rmtree(folder, ignore_errors=True)
        return {"status": "done", "file_path": r["dest"]}
    if r["status"] == "duplicate":
        shutil.rmtree(folder, ignore_errors=True)
        return {"status": "done", "error": "Already in the library: the new copy was dropped"}
    if r["moved"] or not os.path.exists(path):
        # In the library folder but not tracked: downloading again won't help.
        return {"status": "done", "file_path": r["dest"],
                "error": f"Saved to {r['dest']} but not added ({r['status']}): try Scan folder on its artist page"}
    if r["status"] == "dest-exists":
        return {"status": "failed",
                "error": f"{r['dest']} already exists: move or rename it, then Retry. The download is in {folder}"}
    # Keep the file: Retry files it again without downloading it again.
    return {"status": "failed", "error": f"Downloaded but not filed ({r['status']}). The file is in {folder}"}


def _die_with_parent():
    """Linux: run yt-dlp through setpriv so it gets SIGTERM if the app dies
    without stopping it (kill -9, a closed terminal) instead of carrying on
    into a folder the next launch downloads into again."""
    if sys.platform.startswith("linux") and shutil.which("setpriv"):
        return ["setpriv", "--pdeathsig", "TERM", "--"]
    return []


def _dl_stop_live():
    """The app is quitting: stop the running download without marking it, so
    it starts over on the next launch."""
    with _dl_state:
        _dl_live["stopping"] = True
        if _dl_live.get("proc"):
            _dl_kill(_dl_live["proc"])


def _dl_kill(proc):
    """Callers hold _dl_state; proc is never reaped while it's in _dl_live."""
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)    # yt-dlp and the ffmpeg it started
    except (ProcessLookupError, PermissionError):
        pass


def _dl_next():
    """Run the oldest queued job of the active library. False when none is queued."""
    pid = load_config()["active_profile"]
    with _pinned_profile(pid):
        with _db_lock:
            conn = get_conn()
            # Only this thread runs jobs, so one still "running" was cut off
            # by a quit or crash: it goes back in line.
            conn.execute("UPDATE download_jobs SET status='queued' WHERE status='running'")
            # Paused: nothing starts. Checked under _db_lock, as the pause is
            # set, so a job either starts before it (and is stopped) or not at all.
            row = None if _dl_paused(conn) else conn.execute(
                "SELECT * FROM download_jobs WHERE status='queued' ORDER BY added_at, id LIMIT 1").fetchone()
            if row:
                conn.execute("UPDATE download_jobs SET status='running', error=NULL, "
                             "started_at=CURRENT_TIMESTAMP, finished_at=NULL WHERE id=?", (row["id"],))
                # Live before the row reads "running", so a cancel always finds it.
                with _dl_state:
                    stopping = _dl_live.get("stopping")
                    _dl_live.clear()
                    _dl_live.update({"id": row["id"], "profile": pid, "progress": None, "stopping": stopping})
            conn.commit()
            conn.close()
        if not row:
            return False
        job = dict(row)
        try:
            if not shutil.which("yt-dlp"):
                done = {"status": "failed", "error": "yt-dlp is not installed (not on the PATH)"}
            else:
                done = _dl_run(job)
        except _DlStopped:
            return False
        except _DlPaused:
            # Back in line, at the front (its added_at is unchanged); the
            # folder and its .part files stay for the resume.
            with _db_lock:
                conn = get_conn()
                conn.execute("UPDATE download_jobs SET status='queued', started_at=NULL "
                             "WHERE id=? AND status='running'", (job["id"],))
                conn.commit()
                conn.close()
            print(f"[downloads] {job['video_id']}: paused")
            return False
        except Exception as e:
            done = {"status": "failed", "error": _clean_err(e)[:300] or "download failed"}
        finally:
            with _dl_state:
                stopping = _dl_live.get("stopping")
                _dl_live.clear()
                _dl_live["stopping"] = stopping
        if done["status"] == "canceled":
            shutil.rmtree(_dl_folder(job["id"]), ignore_errors=True)
        else:
            folder = _dl_folder(job["id"])
            try:
                if set(os.listdir(folder)) <= {".quality"}:
                    shutil.rmtree(folder)           # a failure that left nothing behind
            except OSError:
                pass
        _dl_finish(job["id"], **done)
        print(f"[downloads] {job['video_id']}: {done['status']}" + (f" ({done['error']})" if done.get("error") else ""))
    return True


def _download_loop():
    while True:
        _dl_wake.clear()
        try:
            while _dl_next():
                pass
        except Exception as e:
            print(f"[downloads] {_clean_err(e)}")
        _dl_wake.wait(timeout=600)


def _dl_jobs(conn):
    rows = conn.execute('''
        SELECT * FROM download_jobs
        ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'queued' THEN 1 WHEN 'failed' THEN 2 ELSE 3 END,
                 COALESCE(finished_at, added_at) DESC, id DESC
        LIMIT 100''').fetchall()
    pid = load_config()["active_profile"]
    with _dl_state:
        live = dict(_dl_live) if _dl_live.get("profile") == pid else {}
    jobs = []
    for r in rows:
        j = dict(r)
        j["progress"] = live.get("progress") if live.get("id") == j["id"] else None
        jobs.append(j)
    return jobs


@app.get("/downloads")
def list_downloads():
    conn = get_conn()
    jobs = _dl_jobs(conn)
    paused = _dl_paused(conn)
    conn.close()
    return jsonify({"ok": True, "installed": bool(shutil.which("yt-dlp")), "jobs": jobs, "paused": paused})


@app.post("/downloads/pause")
def pause_downloads():
    """Hold or release the queue. {"paused": true} stops the running download
    midway (it resumes from where it got to) and starts nothing after it;
    {"paused": true, "now": false} lets the running one finish first."""
    body   = request.get_json(silent=True) or {}
    paused = body.get("paused") is True
    now    = body.get("now", True) is not False
    pid    = load_config()["active_profile"]
    # Same lock order as _dl_next, so a job can't start between the two steps.
    with _db_lock:
        conn = get_conn()
        conn.execute("INSERT INTO download_state (key, value) VALUES ('paused', ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", ("1" if paused else "0",))
        conn.commit()
        conn.close()
        with _dl_state:
            if paused and now and _dl_live.get("id") and _dl_live.get("profile") == pid:
                _dl_live["pausing"] = True
                if _dl_live.get("proc"):
                    _dl_kill(_dl_live["proc"])
    if not paused:
        _dl_wake.set()
    return jsonify({"ok": True, "paused": paused})


@app.post("/downloads")
def add_download():
    body     = request.get_json(silent=True) or {}
    video_id = str(body.get("video_id") or "").strip()
    if not _valid_video_id(video_id) or video_id.endswith("_"):
        return jsonify({"ok": False, "error": "Only YouTube videos can be downloaded"}), 400
    if not shutil.which("yt-dlp"):
        return jsonify({"ok": False, "error": "yt-dlp is not installed (not on the PATH)"}), 400
    title, channel = _text(body.get("title")), _text(body.get("channel_name"))
    quality = str(body.get("quality") or "")
    if quality and not _dl_quality_ok(quality):
        return jsonify({"ok": False, "error": "Unknown quality"}), 400
    with _db_lock:
        conn = get_conn()
        if _dl_in_library(conn, video_id):
            conn.close()
            return jsonify({"ok": False, "error": "Already in the library"}), 409
        # A credit under a name the library renamed from goes by the new one.
        channel = _alias_credit(channel, conn)
        # No quality picked: the creator's own default, else the library's usual.
        _dl_queue(conn, video_id, title, channel, quality or _dl_pref(conn, channel)["quality"])
        conn.commit()
        job = dict(conn.execute("SELECT * FROM download_jobs WHERE video_id=?", (video_id,)).fetchone())
        conn.close()
    _dl_wake.set()
    return jsonify({"ok": True, "job": job})


def _dl_in_library(conn, video_id):
    have = conn.execute("SELECT status FROM downloaded_videos WHERE video_id=?", (video_id,)).fetchone()
    return bool(have and have["status"] in ("downloaded", "attached"))


def _dl_pref(conn, channel_name):
    """The creator's settings; for a collab credit ("A, B"), the first one who has any."""
    for name in [channel_name or ""] + _artist_names(channel_name):
        row = conn.execute("SELECT quality, auto FROM download_prefs WHERE channel_name=?", (name,)).fetchone()
        if row:
            return {"quality": row["quality"], "auto": bool(row["auto"])}
    return {"quality": "best", "auto": False}


def _dl_queue(conn, video_id, title, channel, quality, auto=False):
    """Queue a job, or requeue a finished one. One already waiting or running
    is left as it is."""
    conn.execute('''
        INSERT INTO download_jobs (video_id, title, channel_name, quality, auto) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(video_id) DO UPDATE SET
            title        = COALESCE(excluded.title, download_jobs.title),
            channel_name = COALESCE(excluded.channel_name, download_jobs.channel_name),
            quality      = excluded.quality,
            auto         = excluded.auto,
            status = 'queued', error = NULL, added_at = CURRENT_TIMESTAMP, finished_at = NULL
        WHERE download_jobs.status NOT IN ('queued', 'running')
    ''', (video_id, title, channel, quality, 1 if auto else 0))


_DL_NOT_OUT = "Not out yet (a premiere or a live stream): tried again on the next feed check"


def _dl_auto_queue(conn, channel_id, video_id, title, new):
    """An upload in the feed: queue it if its creator has auto-download on and
    it is new, or try again one that wasn't out yet the last time."""
    row = conn.execute('''
        SELECT p.channel_name, p.quality FROM channel_ids c
        JOIN download_prefs p ON p.channel_name = c.channel_name
        WHERE c.channel_id = ? AND p.auto = 1 AND c.unfollowed = 0
          AND c.channel_name NOT IN (SELECT channel_name FROM channel_status)
        LIMIT 1
    ''', (channel_id,)).fetchone()
    if not row:
        return False
    # In the library, or marked Skip (from the userscript, before the feed saw
    # it): never on its own. A wanted one is exactly what this is for.
    have = conn.execute("SELECT status FROM downloaded_videos WHERE video_id=?", (video_id,)).fetchone()
    if have and have["status"] != "wanted":
        return False
    job = conn.execute("SELECT status, auto, error FROM download_jobs WHERE video_id=?", (video_id,)).fetchone()
    if job:
        # Downloaded, canceled or failed once: not again on its own, except an
        # automatic one that was only waiting for the premiere or stream to end.
        if not (job["auto"] and job["status"] == "failed" and job["error"] == _DL_NOT_OUT):
            return False
    elif not new:
        return False
    _dl_queue(conn, video_id, title, row["channel_name"], row["quality"], auto=True)
    return True


@app.get("/download-prefs")
def list_download_prefs():
    conn = get_conn()
    rows = conn.execute("SELECT channel_name, quality, auto FROM download_prefs").fetchall()
    conn.close()
    return jsonify({"ok": True, "prefs": {r["channel_name"]: {"quality": r["quality"], "auto": bool(r["auto"])}
                                          for r in rows}})


@app.post("/download-prefs")
def set_download_prefs():
    body    = request.get_json(silent=True) or {}
    name    = _text(body.get("channel_name"))
    quality = str(body.get("quality") or "best")
    auto    = bool(body.get("auto"))
    if not name:
        return jsonify({"ok": False, "error": "channel_name is required"}), 400
    if not _dl_quality_ok(quality):
        return jsonify({"ok": False, "error": "Unknown quality"}), 400
    with _db_lock:
        conn = get_conn()
        if quality == "best" and not auto:
            conn.execute("DELETE FROM download_prefs WHERE channel_name=?", (name,))
        else:
            conn.execute('''
                INSERT INTO download_prefs (channel_name, quality, auto) VALUES (?, ?, ?)
                ON CONFLICT(channel_name) DO UPDATE SET quality = excluded.quality, auto = excluded.auto
            ''', (name, quality, 1 if auto else 0))
        conn.commit()
        conn.close()
    return jsonify({"ok": True, "quality": quality, "auto": auto})


_dl_formats_cache = {}                      # video_id -> (fetched at, answer)


@app.get("/downloads/formats/<vid:video_id>")
def download_formats(video_id):
    """What YouTube has for one video, per height, with the size each choice
    would download. One yt-dlp lookup, only when the user asks for it."""
    if video_id.endswith("_"):
        return jsonify({"ok": False, "error": "Only YouTube videos can be downloaded"}), 400
    if not shutil.which("yt-dlp"):
        return jsonify({"ok": False, "error": "yt-dlp is not installed (not on the PATH)"}), 400
    hit = _dl_formats_cache.get(video_id)
    if hit and time.time() - hit[0] < 600:
        return jsonify({**hit[1], "cached": True})
    t0 = time.monotonic()
    try:
        r = _ytdlp("-J", "--no-playlist", "--", f"https://www.youtube.com/watch?v={video_id}", timeout=60)
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": "yt-dlp took too long to answer"}), 504
    if r.returncode != 0:
        return jsonify({"ok": False, "error": _ytdlp_error(r.stderr)}), 502
    try:
        info = json.loads(r.stdout)
    except ValueError:
        return jsonify({"ok": False, "error": "yt-dlp gave an unreadable answer"}), 502
    # How long yt-dlp took, kept so a cached answer can still say it.
    answer = {"ok": True, **_dl_summarize_formats(info), "took": round(time.monotonic() - t0, 2)}
    if not answer["heights"] and not answer["audio"]:
        # Nothing to download: say why, and ask again next time rather than
        # keep an answer an updated yt-dlp would no longer give.
        answer["problem"] = (_ytdlp_formats_hint(r.stderr)
                             or "yt-dlp listed no video or audio streams for this video")
    else:
        _dl_formats_cache[video_id] = (time.time(), answer)
    # Keep the length on a wanted or skipped entry that has none; a
    # downloaded one has its file's.
    secs = _duration(answer.get("duration"))
    if secs:
        with _db_lock:
            conn = get_conn()
            conn.execute("UPDATE downloaded_videos SET duration_secs = ? WHERE video_id = ? "
                         "AND duration_secs IS NULL AND status IN ('wanted', 'ignored')", (secs, video_id))
            conn.commit()
            conn.close()
    if len(_dl_formats_cache) > 200:
        _dl_formats_cache.pop(next(iter(_dl_formats_cache), None), None)
    return jsonify(answer)


def _dl_size(f, duration):
    size = f.get("filesize") or f.get("filesize_approx")
    if not size and f.get("tbr") and duration:
        size = f["tbr"] * 1000 / 8 * duration
    return int(size) if size else None


def _dl_summarize_formats(info):
    """Per height, the stream a capped download picks (H.264 when there is
    one) plus the m4a audio it is merged with; and the audio-only choice."""
    duration = info.get("duration")
    fmts  = [f for f in info.get("formats") or [] if str(f.get("protocol") or "https").startswith("http")]
    audio = [f for f in fmts if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")]
    m4a   = [f for f in audio if f.get("ext") == "m4a"] or audio
    best_audio = max(m4a, key=lambda f: f.get("abr") or f.get("tbr") or 0, default=None)
    audio_size = _dl_size(best_audio, duration) if best_audio else None
    by_height = {}
    for f in fmts:
        h = f.get("height")
        if not h or f.get("vcodec") in (None, "none") or f.get("acodec") not in (None, "none"):
            continue
        key = (str(f.get("vcodec") or "").startswith("avc1"), f.get("fps") or 0, f.get("tbr") or 0)
        if h not in by_height or key > by_height[h][0]:
            by_height[h] = (key, f)
    heights = []
    for h, (_, f) in sorted(by_height.items(), reverse=True):
        v  = _dl_size(f, duration)
        vc = str(f.get("vcodec") or "").split(".")[0]
        heights.append({
            "height": h,
            "fps":    round(f["fps"]) if f.get("fps") else None,
            "codec":  {"avc1": "H.264", "vp9": "VP9", "vp09": "VP9", "av01": "AV1"}.get(vc, vc),
            "size":   v + (audio_size or 0) if v else None,
        })
    return {"duration": duration, "heights": heights,
            "audio": {"size": audio_size, "abr": round(best_audio["abr"]) if best_audio.get("abr") else None}
                     if best_audio else None}


@app.post("/downloads/<int:job_id>/cancel")
def cancel_download(job_id):
    pid = load_config()["active_profile"]
    # Same lock order as _dl_next, so the job can't turn live between the two checks.
    with _db_lock:
        with _dl_state:
            if _dl_live.get("id") == job_id and _dl_live.get("profile") == pid:
                _dl_live["cancel"] = True
                if _dl_live.get("proc"):
                    _dl_kill(_dl_live["proc"])
                return jsonify({"ok": True})
        conn = get_conn()
        n = conn.execute("UPDATE download_jobs SET status='canceled', finished_at=CURRENT_TIMESTAMP "
                         "WHERE id=? AND status='queued'", (job_id,)).rowcount
        conn.commit()
        conn.close()
    return jsonify({"ok": bool(n)}), (200 if n else 404)


@app.post("/downloads/<int:job_id>/retry")
def retry_download(job_id):
    with _db_lock:
        conn = get_conn()
        n = conn.execute("UPDATE download_jobs SET status='queued', error=NULL, finished_at=NULL, "
                         "added_at=CURRENT_TIMESTAMP WHERE id=? AND status IN ('failed', 'canceled')",
                         (job_id,)).rowcount
        conn.commit()
        conn.close()
    _dl_wake.set()
    return jsonify({"ok": bool(n)}), (200 if n else 404)


@app.post("/downloads/<int:job_id>/remove")
def remove_download(job_id):
    """Forget one finished job (done, canceled or failed) and any file it left."""
    with _db_lock:
        conn = get_conn()
        n = conn.execute("DELETE FROM download_jobs WHERE id=? AND status IN ('done', 'canceled', 'failed')",
                         (job_id,)).rowcount
        conn.commit()
        conn.close()
    if n:
        shutil.rmtree(_dl_folder(job_id), ignore_errors=True)
    return jsonify({"ok": bool(n)}), (200 if n else 404)


@app.post("/downloads/clear")
def clear_downloads():
    """Forget finished jobs (done, canceled, and failed ones too), and the files
    a failed job left behind."""
    with _db_lock:
        conn = get_conn()
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM download_jobs WHERE status IN ('done', 'canceled', 'failed')")]
        conn.execute("DELETE FROM download_jobs WHERE status IN ('done', 'canceled', 'failed')")
        conn.commit()
        conn.close()
    for i in ids:
        shutil.rmtree(_dl_folder(i), ignore_errors=True)
    return jsonify({"ok": True, "cleared": len(ids)})


@app.get("/channel-ids")
def list_channel_ids():
    conn = get_conn()
    rows = conn.execute('''
        SELECT c.channel_name, c.channel_id, c.found_via, c.unfollowed, f.checked_at, f.check_error
        FROM channel_ids c LEFT JOIN feed_channels f ON f.channel_id = c.channel_id''').fetchall()
    conn.close()
    return jsonify({r["channel_name"]: {k: r[k] for k in ("channel_id", "found_via", "unfollowed", "checked_at", "check_error")}
                    for r in rows})


@app.post("/channel-id")
def report_channel_id():
    """The userscript saw which channel a video or channel page belongs to.
    Linked only when the library already knows that channel by name."""
    body       = request.get_json(silent=True) or {}
    channel_id = _channel_id_from(body.get("channel_id"))
    if not channel_id:
        return jsonify({"ok": False, "error": "valid channel_id required"}), 400
    video_id = _valid_video_id(body.get("video_id"))
    uploader = _body_name(body, "channel_name")
    with _db_lock:
        conn = get_conn()
        name = _name_for_upload(conn, video_id, uploader)
        if name:
            _link_channel_id(conn, name, channel_id, "userscript", uploader)
        conn.commit()
        conn.close()
    return jsonify({"ok": True, "channel_name": name})


@app.post("/channel-ids")
def set_channel_id():
    """Link an artist to a channel by hand: the id or a /channel/ URL. A null
    channel_id unfollows: the id stays known, so a later page visit doesn't
    follow it again; pasting an id follows it again."""
    body = request.get_json(silent=True) or {}
    name = _body_name(body, "channel_name")
    if not name:
        return jsonify({"ok": False, "error": "channel_name required"}), 400
    raw = body.get("channel_id")
    with _db_lock:
        conn = get_conn()
        if raw is None:
            conn.execute("UPDATE channel_ids SET unfollowed = 1 WHERE channel_name = ?", (name,))
        else:
            channel_id = _channel_id_from(raw)
            if not channel_id:
                conn.close()
                return jsonify({"ok": False, "error":
                                "Paste a channel id (UC…) or a youtube.com/channel/UC… link. "
                                "An @handle link can't be used; open the channel on YouTube "
                                "with the userscript installed instead."}), 400
            if not _known_artist(conn, name):
                conn.close()
                return jsonify({"ok": False, "error": f"no videos from {name}"}), 404
            _link_channel_id(conn, name, channel_id, "manual")
            conn.execute("UPDATE channel_ids SET unfollowed = 0 WHERE channel_name = ?", (name,))
        conn.commit()
        conn.close()
    _feed_wake.set()
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Renaming artists
#
# An artist is a display name, and YouTube channels change theirs. Renaming
# moves every credit plus the name-keyed rows (profile, "Also on" links, status
# mark, channel id) in one transaction, and leaves the old name as an alias so
# its URL and any file still tagged with it land on the new name. Renaming onto
# a name that already exists merges the two.
# ---------------------------------------------------------------------------

def _aliases(conn):
    return dict(conn.execute("SELECT alias, name FROM artist_aliases").fetchall())


def _alias_credit(credit, conn=None):
    """A credit with every aliased part replaced by the name it now goes by."""
    if not credit:
        return credit
    own = conn is None
    conn = conn or get_conn()
    try:
        aliases = _aliases(conn)
    finally:
        if own:
            conn.close()
    if not aliases:
        return credit
    out = []
    for part in _artist_names(credit):
        part = aliases.get(part, part)
        if part not in out:
            out.append(part)
    return ", ".join(out) or credit


def _credit_rows(conn, name):
    """(video_id, channel_name) of every entry crediting name, alone or in a collab."""
    rows = conn.execute("SELECT video_id, channel_name FROM downloaded_videos WHERE instr(channel_name, ?) > 0",
                        (name,)).fetchall()
    return [r for r in rows if name in _artist_names(r["channel_name"])]


def _merge_row(conn, table, src, dst, fields):
    """Move src's row in a channel_name-keyed table to dst. When dst already
    has one, dst's values win and src only fills its gaps."""
    if not conn.execute(f"SELECT 1 FROM {table} WHERE channel_name = ?", (src,)).fetchone():
        return
    if conn.execute(f"SELECT 1 FROM {table} WHERE channel_name = ?", (dst,)).fetchone():
        if fields:
            sets = ", ".join(f"{f} = COALESCE({f}, (SELECT {f} FROM {table} WHERE channel_name = :src))"
                             for f in fields)
            conn.execute(f"UPDATE {table} SET {sets} WHERE channel_name = :dst", {"src": src, "dst": dst})
        conn.execute(f"DELETE FROM {table} WHERE channel_name = ?", (src,))
    else:
        conn.execute(f"UPDATE {table} SET channel_name = ? WHERE channel_name = ?", (dst, src))


def _rename_artist(conn, src, dst):
    """Rename src to dst inside the caller's transaction. Returns the number of
    entries whose credit changed."""
    rows = _credit_rows(conn, src)
    for r in rows:
        parts = []
        for p in _artist_names(r["channel_name"]):
            p = dst if p == src else p
            if p not in parts:
                parts.append(p)
        conn.execute("UPDATE downloaded_videos SET channel_name = ? WHERE video_id = ?",
                     (", ".join(parts), r["video_id"]))

    _merge_row(conn, "creators", src, dst, [f for f in _CREATOR_FIELDS])
    _merge_row(conn, "channel_status", src, dst, [])
    _merge_row(conn, "artist_ratings", src, dst, [])
    _merge_row(conn, "artist_avatars", src, dst, [])
    _merge_row(conn, "channel_ids", src, dst, [])
    _merge_row(conn, "download_prefs", src, dst, [])
    # Download jobs carry the credit they were queued under; keep it in step.
    for j in conn.execute("SELECT id, channel_name FROM download_jobs WHERE instr(channel_name, ?) > 0",
                          (src,)).fetchall():
        names = _artist_names(j["channel_name"])
        if src in names:
            parts = []
            for p in names:
                p = dst if p == src else p
                if p not in parts:
                    parts.append(p)
            conn.execute("UPDATE download_jobs SET channel_name = ? WHERE id = ?", (", ".join(parts), j["id"]))

    # "Also on": src's group joins dst's, and a group left with one member goes.
    g_src = conn.execute("SELECT group_id FROM artist_links WHERE channel_name = ?", (src,)).fetchone()
    g_dst = conn.execute("SELECT group_id FROM artist_links WHERE channel_name = ?", (dst,)).fetchone()
    if g_src and g_dst:
        conn.execute("UPDATE artist_links SET group_id = ? WHERE group_id = ?", (g_dst[0], g_src[0]))
        conn.execute("DELETE FROM artist_links WHERE channel_name = ?", (src,))
    elif g_src:
        conn.execute("UPDATE artist_links SET channel_name = ? WHERE channel_name = ?", (dst, src))
    conn.execute('''DELETE FROM artist_links WHERE group_id IN
                    (SELECT group_id FROM artist_links GROUP BY group_id HAVING COUNT(*) < 2)''')

    # src now points at dst, and so does anything that pointed at src. dst
    # itself is a live name again, not an alias of anything.
    conn.execute("UPDATE artist_aliases SET name = ? WHERE name = ?", (dst, src))
    conn.execute("DELETE FROM artist_aliases WHERE alias = ?", (dst,))
    conn.execute('''INSERT INTO artist_aliases (alias, name) VALUES (?, ?)
                    ON CONFLICT(alias) DO UPDATE SET name = excluded.name, created_at = CURRENT_TIMESTAMP''',
                 (src, dst))
    return len(rows)


def _pending_rename(conn, name):
    """The name YouTube now shows for this artist's channel, when it differs
    and the user hasn't already answered for that name."""
    row = conn.execute("SELECT youtube_name, rename_dismissed FROM channel_ids WHERE channel_name = ?",
                       (name,)).fetchone()
    yt = row and row["youtube_name"]
    if not yt or yt == name or yt == row["rename_dismissed"] or _aliases(conn).get(yt) == name:
        return None
    return yt


@app.get("/artist-name/<path:name>")
def artist_name_info(name):
    """Where an artist name stands: an alias of another name (the page
    redirects), or a channel YouTube now shows under another name."""
    name = _clean_name(name)
    conn = get_conn()
    alias_of = _aliases(conn).get(name)
    rename = None
    yt = None if alias_of else _pending_rename(conn, name)
    if yt:
        rename = {"to": yt, "existing": _known_artist(conn, yt)}
    conn.close()
    return jsonify({"alias_of": alias_of, "rename": rename})


@app.post("/artist-rename")
def rename_artist():
    """Rename an artist, merging into the new name when it already exists.
    dry_run reports what would happen without changing anything."""
    body = request.get_json(silent=True) or {}
    src  = _body_name(body, "from")
    dst  = _body_name(body, "to")
    if not src or not dst:
        return jsonify({"ok": False, "error": "from and to are required"}), 400
    if "," in dst:
        return jsonify({"ok": False, "error": "A name can't contain a comma: commas separate collab credits"}), 400
    if src == dst:
        return jsonify({"ok": False, "error": "That is already the name"}), 400
    with _db_lock:
        conn = get_conn()
        try:
            if not _known_artist(conn, src):
                return jsonify({"ok": False, "error": f"no videos from {src}"}), 404
            merge = _known_artist(conn, dst)
            if body.get("dry_run"):
                # Both names linked to different channels: only dst's link stays.
                ids = dict(conn.execute("SELECT channel_name, channel_id FROM channel_ids WHERE channel_name IN (?, ?)",
                                        (src, dst)).fetchall())
                drops = ids.get(src) if ids.get(dst) and ids.get(src) != ids.get(dst) else None
                return jsonify({"ok": True, "videos": len(_credit_rows(conn, src)), "merge": merge,
                                "drops_channel": drops})
            # Merging two artists that both have a chosen picture keeps dst's;
            # src's files go once the merge is committed.
            pictures = {r["channel_name"]: r for r in conn.execute(
                "SELECT * FROM artist_avatars WHERE channel_name IN (?, ?)", (src, dst))}
            with conn:
                moved = _rename_artist(conn, src, dst)
            if src in pictures and dst in pictures:
                _drop_avatar_files(conn, pictures[src])
        finally:
            conn.close()
    sync_artist_folders()                  # the thumbnails follow their videos' new name
    return jsonify({"ok": True, "name": dst, "videos": moved, "merged": merge})


@app.post("/artist-rename/keep")
def keep_artist_name():
    """Keep the library's name for a channel YouTube renamed. Files tagged
    with the new name join this artist from now on, unless that name is
    already an artist of its own."""
    body = request.get_json(silent=True) or {}
    name = _body_name(body, "name")
    if not name:
        return jsonify({"ok": False, "error": "name required"}), 400
    with _db_lock:
        conn = get_conn()
        with conn:
            yt = _pending_rename(conn, name)
            if yt:
                conn.execute("UPDATE channel_ids SET rename_dismissed = ? WHERE channel_name = ?", (yt, name))
                if not _known_artist(conn, yt):
                    conn.execute("INSERT OR IGNORE INTO artist_aliases (alias, name) VALUES (?, ?)", (yt, name))
        conn.close()
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Tags and segments
#
# A tag is a word the user invents; it lives once, library-wide, with a colour
# and optional keyword rules. A segment is a time range inside one video, either
# an embedded chapter or hand-drawn. Tags attach to segments or to whole videos.
# ---------------------------------------------------------------------------

_TAG_PALETTE = [
    "#4ade80", "#5b9dff", "#f59e0b", "#f472b6", "#a78bfa",
    "#22d3ee", "#fb7185", "#84cc16", "#e879f9", "#fbbf24",
]


def _tag_row(row):
    return {"id": row["id"], "name": row["name"], "color": row["color"]}


def _ensure_tag(conn, name, color=None):
    """Return the tag row for `name`, creating it (case-insensitive) if missing."""
    name = (name or "").strip()[:60]          # same cap as creating one by hand
    if not name:
        return None
    row = conn.execute("SELECT id, name, color FROM tags WHERE name = ? COLLATE NOCASE", (name,)).fetchone()
    if row:
        return _tag_row(row)
    if not color:
        n = conn.execute("SELECT COUNT(*) FROM tags").fetchone()[0]
        color = _TAG_PALETTE[n % len(_TAG_PALETTE)]
    cur = conn.execute("INSERT INTO tags (name, color) VALUES (?, ?)", (name, color))
    return {"id": cur.lastrowid, "name": name, "color": color}


def _attach_tags(conn, videos):
    """Add `tags: [{id, name, color}]` to each video dict: direct tags plus any
    tag carried by one of its segments."""
    if not videos:
        return videos
    rows = conn.execute('''
        SELECT x.video_id, t.id, t.name, t.color
        FROM (
            SELECT video_id, tag_id FROM video_tags
            UNION
            SELECT s.video_id, st.tag_id FROM segment_tags st JOIN segments s ON s.id = st.segment_id
            WHERE s.source != 'chapter'
        ) x
        JOIN tags t ON t.id = x.tag_id
        ORDER BY t.name COLLATE NOCASE
    ''').fetchall()
    by_video = {}
    for r in rows:
        by_video.setdefault(r["video_id"], []).append(_tag_row(r))
    for v in videos:
        v["tags"] = by_video.get(v["video_id"], [])
    return videos


# Parts the scan once made out of a file's chapters, never touched since
# (source 'chapter'), are kept but hidden: chapters are only for finding your
# way in a video, they don't show up as parts, in tags or in search. Editing
# or tagging one made it 'manual', the user's own.
def _segments_for(conn, video_id):
    segs = [dict(r) for r in conn.execute(
        "SELECT * FROM segments WHERE video_id = ? AND source != 'chapter' ORDER BY start_secs, end_secs", (video_id,)
    ).fetchall()]
    if segs:
        ids = [s["id"] for s in segs]
        marks = ",".join("?" * len(ids))
        rows = conn.execute(f'''
            SELECT st.segment_id, st.source, t.id, t.name, t.color
            FROM segment_tags st JOIN tags t ON t.id = st.tag_id
            WHERE st.segment_id IN ({marks}) ORDER BY t.name COLLATE NOCASE
        ''', ids).fetchall()
        by_seg = {}
        for r in rows:
            by_seg.setdefault(r["segment_id"], []).append({**_tag_row(r), "source": r["source"]})
        for s in segs:
            s["tags"] = by_seg.get(s["id"], [])
    return segs


def _fold(text):
    """Case and accents ignored: "CAFE" matches "Café"."""
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c)).casefold()


def _apply_rules(conn, video_ids=None, segment_ids=None):
    """Attach tags by keyword: any segment title or video title containing a
    rule's keyword (case- and accent-insensitive) gets that rule's tag with
    source='rule'. Idempotent; only adds. Returns {"segments": n, "videos": n}
    newly tagged.

    segment_ids limits it to those segments and leaves video titles alone, so
    editing one segment can't bring back a tag the user took off the video."""
    rules = conn.execute("SELECT tag_id, keyword FROM tag_rules").fetchall()
    if not rules:
        return {"segments": 0, "videos": 0}
    if segment_ids is not None:
        marks = ",".join("?" * len(segment_ids)) or "NULL"
        segs  = conn.execute(f"SELECT id, title FROM segments WHERE id IN ({marks}) AND source != 'chapter'", list(segment_ids)).fetchall()
        vids  = []
    elif video_ids:
        marks  = ",".join("?" * len(video_ids))
        params = list(video_ids)
        segs = conn.execute(f"SELECT id, title FROM segments WHERE video_id IN ({marks}) AND source != 'chapter'", params).fetchall()
        vids = conn.execute(f"SELECT video_id, title FROM downloaded_videos WHERE status = 'downloaded' AND video_id IN ({marks})", params).fetchall()
    else:
        segs = conn.execute("SELECT id, title FROM segments WHERE source != 'chapter'").fetchall()
        vids = conn.execute("SELECT video_id, title FROM downloaded_videos WHERE status = 'downloaded'").fetchall()
    added = {"segments": 0, "videos": 0}
    for rule in rules:
        kw = _fold((rule["keyword"] or "").strip())
        if not kw:
            continue
        for s in segs:
            if kw in _fold(s["title"]):
                cur = conn.execute("INSERT OR IGNORE INTO segment_tags (segment_id, tag_id, source) VALUES (?, ?, 'rule')",
                                   (s["id"], rule["tag_id"]))
                added["segments"] += max(cur.rowcount, 0)
        for v in vids:
            if kw in _fold(v["title"]):
                cur = conn.execute("INSERT OR IGNORE INTO video_tags (video_id, tag_id, source) VALUES (?, ?, 'rule')",
                                   (v["video_id"], rule["tag_id"]))
                added["videos"] += max(cur.rowcount, 0)
    return added


def _parse_secs(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v >= 0 else None   # "inf"/"nan" parse as floats too


# ---- tags ------------------------------------------------------------------

@app.get("/tags")
def list_tags():
    if _wants_html():
        return _spa()  # browser navigating to the tags page, not an API call
    conn = get_conn()
    rows = conn.execute('''
        SELECT t.id, t.name, t.color, t.created_at,
               (SELECT COUNT(*) FROM segment_tags st JOIN segments s ON s.id = st.segment_id
                    JOIN downloaded_videos v ON v.video_id = s.video_id AND v.status = 'downloaded'
                    WHERE st.tag_id = t.id AND s.source != 'chapter') AS segment_count,
               (SELECT COUNT(DISTINCT x.video_id) FROM (
                    SELECT video_id FROM video_tags WHERE tag_id = t.id
                    UNION
                    SELECT s.video_id FROM segment_tags st JOIN segments s ON s.id = st.segment_id
                    WHERE st.tag_id = t.id AND s.source != 'chapter'
               ) x JOIN downloaded_videos v ON v.video_id = x.video_id AND v.status = 'downloaded') AS video_count
        FROM tags t ORDER BY t.name COLLATE NOCASE
    ''').fetchall()
    rules = conn.execute("SELECT id, tag_id, keyword FROM tag_rules ORDER BY keyword COLLATE NOCASE").fetchall()
    conn.close()
    by_tag = {}
    for r in rules:
        by_tag.setdefault(r["tag_id"], []).append({"id": r["id"], "keyword": r["keyword"]})
    out = []
    for r in rows:
        d = dict(r)
        d["rules"] = by_tag.get(d["id"], [])
        out.append(d)
    return jsonify(out)


@app.post("/tags")
def create_tag():
    body = request.get_json(silent=True) or {}
    name = _body_str(body, "name")
    if not name:
        return jsonify({"ok": False, "error": "name required"}), 400
    if len(name) > 60:
        return jsonify({"ok": False, "error": "name too long"}), 400
    with _db_lock:
        conn = get_conn()
        tag = _ensure_tag(conn, name, body.get("color"))
        conn.commit()
        conn.close()
    return jsonify({"ok": True, **tag})


@app.patch("/tags/<int:tag_id>")
def update_tag(tag_id):
    body = request.get_json(silent=True) or {}
    sets, params = [], []
    if "name" in body:
        name = _body_str(body, "name")
        if not name:
            return jsonify({"ok": False, "error": "name required"}), 400
        if len(name) > 60:
            return jsonify({"ok": False, "error": "name too long"}), 400
        sets.append("name = ?"); params.append(name)
    if "color" in body:
        color = _body_str(body, "color")
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            return jsonify({"ok": False, "error": "color must be #rrggbb"}), 400
        sets.append("color = ?"); params.append(color)
    if not sets:
        return jsonify({"ok": False, "error": "nothing to update"}), 400
    with _db_lock:
        conn = get_conn()
        try:
            conn.execute(f"UPDATE tags SET {', '.join(sets)} WHERE id = ?", params + [tag_id])
            conn.commit()
        except sqlite3.IntegrityError:
            conn.close()
            return jsonify({"ok": False, "error": "a tag with that name already exists"}), 409
        row = conn.execute("SELECT id, name, color FROM tags WHERE id = ?", (tag_id,)).fetchone()
        conn.close()
    if not row:
        return jsonify({"ok": False, "error": "not found"}), 404
    return jsonify({"ok": True, **_tag_row(row)})


@app.delete("/tags/<int:tag_id>")
def delete_tag(tag_id):
    with _db_lock:
        conn = get_conn()
        conn.execute("DELETE FROM segment_tags WHERE tag_id = ?", (tag_id,))
        conn.execute("DELETE FROM video_tags WHERE tag_id = ?", (tag_id,))
        conn.execute("DELETE FROM tag_rules WHERE tag_id = ?", (tag_id,))
        conn.execute("DELETE FROM tags WHERE id = ?", (tag_id,))
        conn.commit()
        conn.close()
    return jsonify({"ok": True})


@app.get("/tags/<int:tag_id>/videos")
def tag_videos(tag_id):
    """Every downloaded video carrying the tag, with the segments that match."""
    conn = get_conn()
    tag = conn.execute("SELECT id, name, color FROM tags WHERE id = ?", (tag_id,)).fetchone()
    if not tag:
        conn.close()
        return jsonify({"ok": False, "error": "not found"}), 404
    rows = conn.execute('''
        SELECT v.*, COALESCE(w.watch_count, 0) AS watch_count, w.last_watched_at
        FROM downloaded_videos v
        LEFT JOIN (
            SELECT video_id, COUNT(*) AS watch_count, MAX(updated_at) AS last_watched_at
            FROM watch_sessions WHERE completed = 1 GROUP BY video_id
        ) w ON w.video_id = v.video_id
        WHERE v.status = 'downloaded' AND v.video_id IN (
            SELECT video_id FROM video_tags WHERE tag_id = ?
            UNION
            SELECT s.video_id FROM segment_tags st JOIN segments s ON s.id = st.segment_id WHERE st.tag_id = ? AND s.source != 'chapter'
        )
        ORDER BY v.downloaded_at DESC
    ''', (tag_id, tag_id)).fetchall()
    videos = [dict(r) for r in rows]
    _attach_tags(conn, videos)
    segs = conn.execute('''
        SELECT s.id, s.video_id, s.start_secs, s.end_secs, s.title
        FROM segment_tags st JOIN segments s ON s.id = st.segment_id
        WHERE st.tag_id = ? AND s.source != 'chapter' ORDER BY s.video_id, s.start_secs
    ''', (tag_id,)).fetchall()
    direct = {r["video_id"] for r in conn.execute("SELECT video_id FROM video_tags WHERE tag_id = ?", (tag_id,))}
    conn.close()
    by_video = {}
    for r in segs:
        by_video.setdefault(r["video_id"], []).append(dict(r))
    for v in videos:
        v["matched_segments"] = by_video.get(v["video_id"], [])
        v["tagged_whole"]     = v["video_id"] in direct
    return jsonify({"ok": True, "tag": _tag_row(tag), "videos": videos})


@app.get("/tags/<int:tag_id>/segments")
def tag_segments(tag_id):
    """Flat play queue: every tagged segment across the library, newest video
    first, then by start time. A video tagged as a whole (and with no tagged
    segments of its own) contributes one item spanning its full length."""
    conn = get_conn()
    tag = conn.execute("SELECT id, name, color FROM tags WHERE id = ?", (tag_id,)).fetchone()
    if not tag:
        conn.close()
        return jsonify({"ok": False, "error": "not found"}), 404
    rows = conn.execute('''
        SELECT s.id AS segment_id, s.video_id, s.start_secs, s.end_secs, s.title,
               v.title AS video_title, v.channel_name, v.downloaded_at
        FROM segment_tags st
        JOIN segments s ON s.id = st.segment_id
        JOIN downloaded_videos v ON v.video_id = s.video_id AND v.status = 'downloaded'
        WHERE st.tag_id = ? AND s.source != 'chapter'
    ''', (tag_id,)).fetchall()
    items = [dict(r) for r in rows]
    covered = {i["video_id"] for i in items}
    whole = conn.execute('''
        SELECT v.video_id, v.title AS video_title, v.channel_name, v.duration_secs, v.downloaded_at
        FROM video_tags vt JOIN downloaded_videos v ON v.video_id = vt.video_id AND v.status = 'downloaded'
        WHERE vt.tag_id = ?
    ''', (tag_id,)).fetchall()
    conn.close()
    for r in whole:
        if r["video_id"] in covered:
            continue
        items.append({
            "segment_id": None, "video_id": r["video_id"], "start_secs": 0.0,
            "end_secs": r["duration_secs"], "title": None,
            "video_title": r["video_title"], "channel_name": r["channel_name"],
            "downloaded_at": r["downloaded_at"],
        })
    # Newest video first, then chronological inside the video.
    items.sort(key=lambda i: (-(_ts(i["downloaded_at"])), i["start_secs"] or 0.0))
    for i in items:
        i.pop("downloaded_at", None)
    return jsonify({"ok": True, "tag": _tag_row(tag), "items": items})


def _ts(value):
    """Sortable number from a SQLite timestamp string; 0 when unknown."""
    try:
        return time.mktime(time.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S"))
    except Exception:
        return 0.0


@app.post("/tags/<int:tag_id>/rules")
def add_tag_rule(tag_id):
    body    = request.get_json(silent=True) or {}
    keyword = _body_str(body, "keyword")
    if not keyword:
        return jsonify({"ok": False, "error": "keyword required"}), 400
    with _db_lock:
        conn = get_conn()
        if not conn.execute("SELECT 1 FROM tags WHERE id = ?", (tag_id,)).fetchone():
            conn.close()
            return jsonify({"ok": False, "error": "not found"}), 404
        dup = next((r for r in conn.execute("SELECT id, keyword FROM tag_rules WHERE tag_id = ?", (tag_id,))
                    if _fold(r["keyword"]) == _fold(keyword)), None)   # NOCASE is ASCII-only
        if dup:
            conn.close()
            return jsonify({"ok": True, "id": dup["id"], "keyword": keyword, "duplicate": True})
        cur = conn.execute("INSERT INTO tag_rules (tag_id, keyword) VALUES (?, ?)", (tag_id, keyword))
        conn.commit()
        conn.close()
    return jsonify({"ok": True, "id": cur.lastrowid, "keyword": keyword})


@app.delete("/tags/<int:tag_id>/rules/<int:rule_id>")
def delete_tag_rule(tag_id, rule_id):
    with _db_lock:
        conn = get_conn()
        conn.execute("DELETE FROM tag_rules WHERE id = ? AND tag_id = ?", (rule_id, tag_id))
        conn.commit()
        conn.close()
    return jsonify({"ok": True})


@app.post("/tags/apply-rules")
def apply_tag_rules():
    """Run every keyword rule over the whole library. Only adds; a tag the user
    removed by hand comes back only if they press this again."""
    with _db_lock:
        conn = get_conn()
        added = _apply_rules(conn)
        conn.commit()
        conn.close()
    return jsonify({"ok": True, **added})


# ---- segments ---------------------------------------------------------------

@app.get("/videos/<vid:video_id>/segments")
def list_segments(video_id):
    """Segments with their tags, plus the tags attached to the video as a whole
    (kept apart so the UI can offer to remove exactly those)."""
    conn = get_conn()
    segs = _segments_for(conn, video_id)
    direct = [
        {**_tag_row(r), "source": r["source"]} for r in conn.execute('''
            SELECT t.id, t.name, t.color, vt.source FROM video_tags vt JOIN tags t ON t.id = vt.tag_id
            WHERE vt.video_id = ? ORDER BY t.name COLLATE NOCASE
        ''', (video_id,)).fetchall()
    ]
    conn.close()
    return jsonify({"ok": True, "segments": segs, "video_tags": direct})


@app.post("/videos/<vid:video_id>/segments")
def create_segment(video_id):
    body  = request.get_json(silent=True) or {}
    start = _parse_secs(body.get("start_secs"))
    end   = _parse_secs(body.get("end_secs"))
    if start is None or end is None or end <= start:
        return jsonify({"ok": False, "error": "need 0 <= start_secs < end_secs"}), 400
    title = _body_str(body, "title") or None
    # Made from a chapter: remember where it started, so the chapter list and
    # the part keep knowing they match after the part is moved.
    chap  = _parse_secs(body.get("chapter_start")) if "chapter_start" in body else None
    tags  = body.get("tags")
    names = [n for n in (tags if isinstance(tags, list) else []) if isinstance(n, str) and n.strip()]
    with _db_lock:
        conn = get_conn()
        row = conn.execute("SELECT duration_secs FROM downloaded_videos WHERE video_id = ?", (video_id,)).fetchone()
        if not row:
            conn.close()
            return jsonify({"ok": False, "error": "video not found"}), 404
        if row["duration_secs"] and end > row["duration_secs"] + 1:
            end = float(row["duration_secs"])
            if end <= start:
                conn.close()
                return jsonify({"ok": False, "error": "start is past the end of the video"}), 400
        cur = conn.execute(
            "INSERT INTO segments (video_id, start_secs, end_secs, title, source, chapter_start) "
            "VALUES (?, ?, ?, ?, 'manual', ?)",
            (video_id, start, end, title, chap),
        )
        seg_id = cur.lastrowid
        for n in names:
            tag = _ensure_tag(conn, n)
            conn.execute("INSERT OR IGNORE INTO segment_tags (segment_id, tag_id, source) VALUES (?, ?, 'manual')",
                         (seg_id, tag["id"]))
        _apply_rules(conn, segment_ids=[seg_id])
        conn.commit()
        seg = next(s for s in _segments_for(conn, video_id) if s["id"] == seg_id)
        conn.close()
    return jsonify({"ok": True, "segment": seg})


@app.patch("/segments/<int:segment_id>")
def update_segment(segment_id):
    body = request.get_json(silent=True) or {}
    with _db_lock:
        conn = get_conn()
        cur = conn.execute("SELECT * FROM segments WHERE id = ?", (segment_id,)).fetchone()
        if not cur:
            conn.close()
            return jsonify({"ok": False, "error": "not found"}), 404
        start = _parse_secs(body.get("start_secs")) if "start_secs" in body else cur["start_secs"]
        end   = _parse_secs(body.get("end_secs"))   if "end_secs"   in body else cur["end_secs"]
        if start is None or end is None or end <= start:
            conn.close()
            return jsonify({"ok": False, "error": "need 0 <= start_secs < end_secs"}), 400
        dur = conn.execute("SELECT duration_secs FROM downloaded_videos WHERE video_id = ?",
                           (cur["video_id"],)).fetchone()
        if dur and dur["duration_secs"] and end > dur["duration_secs"] + 1:
            end = float(dur["duration_secs"])            # same clamp as creating one
            if end <= start:
                conn.close()
                return jsonify({"ok": False, "error": "start is past the end of the video"}), 400
        title = (_body_str(body, "title") or None) if "title" in body else cur["title"]
        # An edited chapter is the user's now: re-importing chapters must not replace it.
        changed = (start, end, title) != (cur["start_secs"], cur["end_secs"], cur["title"])
        source  = "manual" if changed else cur["source"]
        conn.execute("UPDATE segments SET start_secs = ?, end_secs = ?, title = ?, source = ? WHERE id = ?",
                     (start, end, title, source, segment_id))
        _apply_rules(conn, segment_ids=[segment_id])   # a renamed segment can now match a rule
        conn.commit()
        seg = next(s for s in _segments_for(conn, cur["video_id"]) if s["id"] == segment_id)
        conn.close()
    return jsonify({"ok": True, "segment": seg})


@app.delete("/segments/<int:segment_id>")
def delete_segment(segment_id):
    with _db_lock:
        conn = get_conn()
        conn.execute("DELETE FROM segment_tags WHERE segment_id = ?", (segment_id,))
        conn.execute("DELETE FROM segments WHERE id = ?", (segment_id,))
        conn.commit()
        conn.close()
    return jsonify({"ok": True})


@app.post("/segments/<int:segment_id>/tags")
def add_segment_tag(segment_id):
    body = request.get_json(silent=True) or {}
    name = _body_str(body, "name")
    if not name:
        return jsonify({"ok": False, "error": "name required"}), 400
    with _db_lock:
        conn = get_conn()
        if not conn.execute("SELECT 1 FROM segments WHERE id = ?", (segment_id,)).fetchone():
            conn.close()
            return jsonify({"ok": False, "error": "not found"}), 404
        tag = _ensure_tag(conn, name)
        # Picked by hand: it's manual now, even if a rule got there first.
        conn.execute("INSERT INTO segment_tags (segment_id, tag_id, source) VALUES (?, ?, 'manual') "
                     "ON CONFLICT(segment_id, tag_id) DO UPDATE SET source = 'manual'", (segment_id, tag["id"]))
        # A chapter the user tags is theirs; re-importing chapters keeps it.
        conn.execute("UPDATE segments SET source = 'manual' WHERE id = ? AND source = 'chapter'", (segment_id,))
        conn.commit()
        conn.close()
    return jsonify({"ok": True, "tag": tag})


@app.delete("/segments/<int:segment_id>/tags/<int:tag_id>")
def remove_segment_tag(segment_id, tag_id):
    with _db_lock:
        conn = get_conn()
        conn.execute("DELETE FROM segment_tags WHERE segment_id = ? AND tag_id = ?", (segment_id, tag_id))
        conn.commit()
        conn.close()
    return jsonify({"ok": True})


@app.post("/videos/<vid:video_id>/tags")
def add_video_tag(video_id):
    body = request.get_json(silent=True) or {}
    name = _body_str(body, "name")
    if not name:
        return jsonify({"ok": False, "error": "name required"}), 400
    with _db_lock:
        conn = get_conn()
        if not conn.execute("SELECT 1 FROM downloaded_videos WHERE video_id = ?", (video_id,)).fetchone():
            conn.close()
            return jsonify({"ok": False, "error": "video not found"}), 404
        tag = _ensure_tag(conn, name)
        conn.execute("INSERT INTO video_tags (video_id, tag_id, source) VALUES (?, ?, 'manual') "
                     "ON CONFLICT(video_id, tag_id) DO UPDATE SET source = 'manual'", (video_id, tag["id"]))
        conn.commit()
        conn.close()
    return jsonify({"ok": True, "tag": tag})


@app.delete("/videos/<vid:video_id>/tags/<int:tag_id>")
def remove_video_tag(video_id, tag_id):
    with _db_lock:
        conn = get_conn()
        conn.execute("DELETE FROM video_tags WHERE video_id = ? AND tag_id = ?", (video_id, tag_id))
        conn.commit()
        conn.close()
    return jsonify({"ok": True})


# ---- chapters ---------------------------------------------------------------
# Read-only chapters for the player (list, seek bar ticks, current title).

_DESC_CHAPTER_RE = re.compile(r"^\s*(\d{1,2}:\d{2}(?::\d{2})?)\s*[-–:]?\s*(.+)$")


def _hms(text):
    secs = 0
    for part in text.split(":"):
        secs = secs * 60 + int(part)
    return secs


def _desc_chapters(description, duration=None):
    """Chapters from a "0:00 Intro" list in the description, YouTube's rule:
    starts at 0:00, goes up, at least two. The list runs from its 0:00 line to
    the first line that goes back in time. [] when there is no such list."""
    found = []
    for line in (description or "").splitlines():
        m = _DESC_CHAPTER_RE.match(line)
        if not m:
            continue
        start, title = _hms(m.group(1)), m.group(2).strip()
        if not found:
            if start == 0:
                found.append((start, title))
            continue
        if start <= found[-1][0] or (duration and start >= duration):
            break
        found.append((start, title))
    if len(found) < 2:
        return []
    ends = [s for s, _ in found[1:]] + [duration or None]
    return [{"start": float(s), "end": float(e) if e else None, "title": t or None}
            for (s, t), e in zip(found, ends)]


def _file_chapters(path):
    """The file's embedded chapters, a chapter muxed in twice (MP4 text track
    and chpl) kept once. [] without ffprobe or with fewer than two."""
    if not path or not shutil.which("ffprobe"):
        return []
    seen, out = set(), []
    for c in _read_chapters(path):
        key = (round(c["start"], 2), c["title"])
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out if len(out) >= 2 else []


@app.get("/chapters/<vid:video_id>")
def get_chapters(video_id):
    """Chapters as [{start, end, title}] plus where they came from ('file',
    'description' or null). Cached until the file or description changes."""
    conn = get_conn()
    row = conn.execute("SELECT file_path, description, duration_secs FROM downloaded_videos WHERE video_id = ?",
                       (video_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({"ok": False, "error": "not in the library"}), 404
    path = _under_media_roots(resolve_media_path(row["file_path"])) if row["file_path"] else None
    try:
        mtime = os.path.getmtime(path) if path else None
    except OSError:
        path = mtime = None
    desc = row["description"] or ""
    key = json.dumps([path, mtime, bool(shutil.which("ffprobe")),
                      hashlib.sha1(desc.encode("utf-8", "replace")).hexdigest()])
    hit = conn.execute("SELECT cache_key, source, chapters FROM video_chapters WHERE video_id = ?",
                       (video_id,)).fetchone()
    conn.close()
    if hit and hit["cache_key"] == key:
        return jsonify({"ok": True, "source": hit["source"], "chapters": json.loads(hit["chapters"])})

    chapters, source = _file_chapters(path), "file"
    if not chapters:
        chapters, source = _desc_chapters(desc, row["duration_secs"]), "description"
    if not chapters:
        source = None
    with _db_lock:
        conn = get_conn()
        conn.execute("INSERT OR REPLACE INTO video_chapters (video_id, cache_key, source, chapters) VALUES (?, ?, ?, ?)",
                     (video_id, key, source, json.dumps(chapters)))
        conn.commit()
        conn.close()
    return jsonify({"ok": True, "source": source, "chapters": chapters})



# ---------------------------------------------------------------------------
# Profile effects (custom banner overlays + live preview)
# ---------------------------------------------------------------------------

_PFX_LOCK = threading.Lock()
_PFX_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_PFX_MAX_CODE = 200_000
_PFX_MAX_CUSTOM = 100


def _pfx_path():
    return os.path.join(load_config()["data_directory"], "profile_effects.json")


def _pfx_shared_styles_dir():
    override = os.environ.get("VLT_STYLES_DIR")
    if override:
        return os.path.expanduser(override)
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = os.path.expanduser(xdg) if xdg else os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "vlt", "styles")


def _pfx_shared_styles_path():
    return os.path.join(_pfx_shared_styles_dir(), "custom_styles.json")


def _pfx_atomic_write(path, payload):
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def _pfx_merge_custom(shared, legacy):
    if not legacy:
        return shared
    seen = {item["id"] for item in shared}
    merged = list(shared)
    for item in legacy:
        if item["id"] not in seen:
            seen.add(item["id"])
            merged.append(item)
    return merged[:_PFX_MAX_CUSTOM]


def _pfx_clean_custom(raw):
    if not isinstance(raw, list):
        return []
    out, seen = [], set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        eid = str(item.get("id") or "").strip()
        if not eid or eid in seen or not _PFX_ID_RE.match(eid):
            continue
        seen.add(eid)
        out.append({
            "id": eid,
            "name": str(item.get("name") or "Untitled effect").strip()[:40] or "Untitled effect",
            "hint": str(item.get("hint") or "").strip()[:120],
            "html": str(item.get("html") or "")[:_PFX_MAX_CODE],
            "css": str(item.get("css") or "")[:_PFX_MAX_CODE],
            "js": str(item.get("js") or "")[:_PFX_MAX_CODE],
            "custom": True,
        })
    return out[:_PFX_MAX_CUSTOM]


def _pfx_load_unlocked():
    try:
        with open(_pfx_path(), "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    try:
        with open(_pfx_shared_styles_path(), "r", encoding="utf-8") as f:
            shared_raw = json.load(f)
    except (OSError, ValueError):
        shared_raw = {}
    if not isinstance(shared_raw, dict):
        shared_raw = {}
    artists_raw = raw.get("artists")
    artists = (
        {str(k): str(v) for k, v in artists_raw.items() if isinstance(v, str) and v}
        if isinstance(artists_raw, dict) else {}
    )
    fallback = raw.get("fallback")
    if not isinstance(fallback, str) or not fallback:
        fallback = "celestial"
    background = raw.get("background")
    if not isinstance(background, str) or not background:
        background = "cyber-rain"
    shared_custom = _pfx_clean_custom(shared_raw.get("custom"))
    shared_bgs = _pfx_clean_custom(shared_raw.get("custom_backgrounds"))
    custom = _pfx_merge_custom(shared_custom, _pfx_clean_custom(raw.get("custom")))
    custom_bgs = _pfx_merge_custom(shared_bgs, _pfx_clean_custom(raw.get("custom_backgrounds")))
    if len(custom) != len(shared_custom) or len(custom_bgs) != len(shared_bgs):
        try:
            _pfx_atomic_write(
                _pfx_shared_styles_path(),
                {"custom": custom, "custom_backgrounds": custom_bgs},
            )
        except OSError:
            pass
    return {
        "enabled": raw.get("enabled", True) is not False,
        "fallback": fallback,
        "artists": artists,
        "custom": custom,
        "background": background,
        "custom_backgrounds": custom_bgs,
    }


def _pfx_save_unlocked(state):
    _pfx_atomic_write(
        _pfx_shared_styles_path(),
        {
            "custom": state["custom"],
            "custom_backgrounds": state["custom_backgrounds"],
        },
    )
    _pfx_atomic_write(
        _pfx_path(),
        {
            "enabled": state["enabled"],
            "fallback": state["fallback"],
            "artists": state["artists"],
            "background": state["background"],
        },
    )


@app.get("/profile-effects")
def get_profile_effects():
    with _PFX_LOCK:
        return jsonify(_pfx_load_unlocked())


@app.get("/profile-effects/agent")
def agent_profile_effects():
    base = request.host_url.rstrip("/")
    with _PFX_LOCK:
        state = _pfx_load_unlocked()
    return jsonify({
        "app": "VidVlt",
        "summary": (
            "Create, tweak, preview, and activate custom artist banner overlays (profile effects) "
            "and full-screen app backgrounds using plain HTML, CSS, and JS."
        ),
        "required_headers": {
            "X-VidVlt": "1",
            "note": "Required on API calls (not needed for this /agent endpoint or /preview/... HTML pages).",
        },
        "endpoints": {
            "get_state": {"method": "GET", "url": f"{base}/profile-effects"},
            "update_prefs": {
                "method": "PATCH",
                "url": f"{base}/profile-effects",
                "body": {
                    "enabled": "bool (optional)",
                    "fallback": "string effect id or 'none' (optional)",
                    "artist": "string artist name (optional, pairs with 'effect')",
                    "effect": "string effect id, 'none', or null to reset (optional)",
                    "background": "string background id or 'none' (optional)",
                },
            },
            "save_profile_effect": {
                "method": "POST",
                "url": f"{base}/profile-effects/custom",
                "body": {"id": "optional (omit to create)", "name": "string", "hint": "string", "html": "string", "css": "string", "js": "string"},
            },
            "delete_profile_effect": {"method": "DELETE", "url": f"{base}/profile-effects/custom/<id>"},
            "preview_profile_effect": {"method": "GET", "url": f"{base}/profile-effects/preview/<id>?w=820&h=172&seed=Artist"},
            "save_background": {
                "method": "POST",
                "url": f"{base}/profile-effects/backgrounds",
                "body": {"id": "optional (omit to create)", "name": "string", "hint": "string", "html": "string", "css": "string", "js": "string", "activate": "bool (optional)"},
            },
            "delete_background": {"method": "DELETE", "url": f"{base}/profile-effects/backgrounds/<id>"},
            "preview_background": {"method": "GET", "url": f"{base}/profile-effects/backgrounds/preview/<id>?w=960&h=540"},
        },
        "runtime": {
            "sandbox": "Transparent sandboxed iframe (pointer-events: none) over the banner or behind the app.",
            "css_vars": [
                "--accent", "--accent-hover", "--accent-rgb", "--glow", "--glow-rgb",
                "--bg", "--surface", "--border", "--text", "--muted",
            ],
            "js_ctx": {
                "root": "HTMLElement filling the overlay",
                "w": "number width in px",
                "h": "number height in px",
                "avoid": "{ x1, x2, y1, y2 } safe zone over avatar & name (null for full-app backgrounds)",
                "seed": "string artist name",
                "rng": "(seed?) => () => 0..1 deterministic PRNG",
                "starPath": "(size) => string 4-point sparkle SVG path",
                "reducedMotion": "boolean prefers-reduced-motion",
                "onCleanup": "(fn) => void register teardown callback",
                "pointer": "{ x, y, inside } | null last cursor position in frame px (hover only, no clicks)",
                "onPointer": "(fn) => unsubscribe; fn({ x, y, inside }) while the cursor is over the frame, once with inside:false when it leaves",
            },
        },
        "builtins": {
            "profile_effects": ["celestial", "aurora", "stardust"],
            "backgrounds": ["cyber-rain", "grid-pulse", "ambient-orbs", "starfield", "none"],
        },
        "state": {
            "enabled": state["enabled"],
            "default_effect": state["fallback"],
            "active_background": state["background"],
            "artists": state["artists"],
            "custom_effects": [
                {"id": e["id"], "name": e["name"], "hint": e["hint"], "preview_url": f"{base}/profile-effects/preview/{e['id']}"}
                for e in state["custom"]
            ],
            "custom_backgrounds": [
                {"id": b["id"], "name": b["name"], "hint": b["hint"], "preview_url": f"{base}/profile-effects/backgrounds/preview/{b['id']}"}
                for b in state["custom_backgrounds"]
            ],
        },
    })


@app.patch("/profile-effects")
def patch_profile_effects():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "send a JSON object"}), 400
    with _PFX_LOCK:
        cur = _pfx_load_unlocked()
        if "enabled" in body and isinstance(body["enabled"], bool):
            cur["enabled"] = body["enabled"]
        if "fallback" in body and isinstance(body["fallback"], str) and body["fallback"].strip():
            cur["fallback"] = body["fallback"].strip()[:64]
        if "background" in body and isinstance(body["background"], str) and body["background"].strip():
            cur["background"] = body["background"].strip()[:64]
        if "artists" in body and isinstance(body["artists"], dict):
            cur["artists"] = {str(k): str(v) for k, v in body["artists"].items() if isinstance(v, str) and v.strip()}
        if "artist" in body:
            key = str(body["artist"])
            val = body.get("effect")
            if val is None or val == "":
                cur["artists"].pop(key, None)
            elif isinstance(val, str):
                cur["artists"][key] = val.strip()[:64]
        _pfx_save_unlocked(cur)
        return jsonify({"ok": True, "state": cur})


@app.post("/profile-effects/custom")
def save_custom_profile_effect():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "send a JSON object"}), 400
    name = str(body.get("name") or "").strip()[:40] or "Untitled effect"
    hint = str(body.get("hint") or "").strip()[:120]
    html = str(body.get("html") or "")
    css = str(body.get("css") or "")
    js = str(body.get("js") or "")
    if len(html) > _PFX_MAX_CODE or len(css) > _PFX_MAX_CODE or len(js) > _PFX_MAX_CODE:
        return jsonify({"ok": False, "error": f"Each code tab must be at most {_PFX_MAX_CODE} characters"}), 400
    raw_id = body.get("id")
    if raw_id is not None and str(raw_id).strip():
        eid = str(raw_id).strip()
        if not _PFX_ID_RE.match(eid):
            return jsonify({"ok": False, "error": "Invalid effect id"}), 400
    else:
        eid = f"custom-{int(time.time()):x}-{os.urandom(2).hex()}"
    item = {"id": eid, "name": name, "hint": hint, "html": html, "css": css, "js": js, "custom": True}
    with _PFX_LOCK:
        cur = _pfx_load_unlocked()
        exists = any(e["id"] == eid for e in cur["custom"])
        if exists:
            cur["custom"] = [item if e["id"] == eid else e for e in cur["custom"]]
        else:
            if len(cur["custom"]) >= _PFX_MAX_CUSTOM:
                return jsonify({"ok": False, "error": f"At most {_PFX_MAX_CUSTOM} custom effects allowed"}), 400
            cur["custom"].append(item)
        _pfx_save_unlocked(cur)
        return jsonify({"ok": True, "effect": item, "state": cur})


@app.delete("/profile-effects/custom/<eid>")
def delete_custom_profile_effect(eid):
    with _PFX_LOCK:
        cur = _pfx_load_unlocked()
        cur["custom"] = [e for e in cur["custom"] if e["id"] != eid]
        cur["artists"] = {k: v for k, v in cur["artists"].items() if v != eid}
        if cur["fallback"] == eid:
            cur["fallback"] = "celestial"
        _pfx_save_unlocked(cur)
        return jsonify({"ok": True, "state": cur})


@app.get("/profile-effects/preview/<eid>")
def preview_custom_profile_effect(eid):
    with _PFX_LOCK:
        state = _pfx_load_unlocked()
    eff = next((e for e in state["custom"] if e["id"] == eid), None)
    if eff is None:
        return jsonify({"ok": False, "error": "no such custom profile effect"}), 404
    w = max(280, min(request.args.get("w", 820, type=int) or 820, 1400))
    h = max(120, min(request.args.get("h", 172, type=int) or 172, 500))
    seed = request.args.get("seed", "Sample Artist") or "Sample Artist"
    avoid = {"x1": 0, "x2": min(w, 340), "y1": 0, "y2": min(h, 130)}
    init_json = json.dumps({"w": w, "h": h, "avoid": avoid, "seed": seed})
    safe_css = re.sub(r"</style", r"<\/style", eff.get("css", ""), flags=re.IGNORECASE)
    safe_js = re.sub(r"</script", r"<\/script", eff.get("js", ""), flags=re.IGNORECASE)
    html_doc = f"""<!doctype html>
<html><head><meta charset="utf-8" /><title>{eff.get("name", "Preview")}</title>
<style>
  :root {{ --bg:#0c0e14; --surface:#131620; --border:#252b3b; --text:#eef1f7; --muted:#7c859e;
    --accent:#7c6cf6; --accent-hover:#9082ff; --accent-rgb:124,108,246; --glow:#9f93ff; --glow-rgb:159,147,255; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:28px; min-height:100vh; background:#080a0f; color:var(--text);
    font-family:system-ui,-apple-system,sans-serif; display:flex; justify-content:center; }}
  .banner {{ position:relative; width:{w}px; height:{h}px; border-radius:12px; border:1px solid var(--border);
    overflow:hidden; background:var(--bg); padding:18px 20px; display:flex; align-items:center; gap:18px; }}
  .avatar {{ position:relative; z-index:2; width:88px; height:88px; border-radius:50%; flex:none;
    background:rgba(var(--glow-rgb),0.25); display:grid; place-items:center; font-size:30px; font-weight:700; }}
  .meta {{ position:relative; z-index:2; text-shadow:0 0 4px var(--bg), 0 0 10px var(--bg); }}
  #root {{ position:absolute; inset:0; z-index:1; pointer-events:none; overflow:hidden; }}
</style><style>{safe_css}</style></head>
<body><div class="banner"><div id="root">{eff.get("html", "")}</div>
<div class="avatar">{(seed[:1] or "A").upper()}</div>
<div class="meta"><div style="font-size:20px;font-weight:700">{seed}</div>
<div style="color:var(--accent-hover);font-size:13.5px">@{(seed.lower().replace(" ", "_"))}</div></div></div>
<script>(function(){{
  var INIT={init_json};
  function rng(s){{var v=1,x=s==null?INIT.seed:String(s);for(var i=0;i<x.length;i++)v=(v*31+x.charCodeAt(i))%2147483647||1;return function(){{return(v=(v*16807)%2147483647)/2147483647;}};}}
  function starPath(s){{var k=s*0.12;return"M0 "+(-s)+"C"+k+" "+(-k)+" "+k+" "+(-k)+" "+s+" 0C"+k+" "+k+" "+k+" "+k+" 0 "+s+"C"+(-k)+" "+k+" "+(-k)+" "+k+" "+(-s)+" 0C"+(-k)+" "+(-k)+" "+(-k)+" "+(-k)+" 0 "+(-s)+"Z";}}
  window.ctx={{root:document.getElementById("root"),w:INIT.w,h:INIT.h,avoid:INIT.avoid,seed:INIT.seed,rng:rng,starPath:starPath,reducedMotion:false,onCleanup:function(){{}},pointer:null,onPointer:function(f){{if(typeof f!=="function")return function(){{}};P.push(f);return function(){{var k=P.indexOf(f);if(k>=0)P.splice(k,1);}};}}}};
  var ctx=window.ctx;
  var P=[];function tell(x,y,i){{var p={{x:x,y:y,inside:i}};ctx.pointer={{x:x,y:y,inside:i}};for(var k=0;k<P.length;k++){{try{{P[k](p);}}catch(_){{}}}}}}window.addEventListener("pointermove",function(e){{var r=ctx.root.getBoundingClientRect(),x=e.clientX-r.left,y=e.clientY-r.top,i=x>=0&&y>=0&&x<r.width&&y<r.height;if(i||(ctx.pointer&&ctx.pointer.inside))tell(x,y,i);}},{{passive:true}});
  {safe_js}
}})();</script></body></html>"""
    return Response(html_doc, mimetype="text/html; charset=utf-8")


@app.post("/profile-effects/backgrounds")
def save_custom_background():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "send a JSON object"}), 400
    name = str(body.get("name") or "").strip()[:40] or "Untitled background"
    hint = str(body.get("hint") or "").strip()[:120]
    html = str(body.get("html") or "")
    css = str(body.get("css") or "")
    js = str(body.get("js") or "")
    if len(html) > _PFX_MAX_CODE or len(css) > _PFX_MAX_CODE or len(js) > _PFX_MAX_CODE:
        return jsonify({"ok": False, "error": f"Each code tab must be at most {_PFX_MAX_CODE} characters"}), 400
    raw_id = body.get("id")
    if raw_id is not None and str(raw_id).strip():
        bid = str(raw_id).strip()
        if not _PFX_ID_RE.match(bid):
            return jsonify({"ok": False, "error": "Invalid background id"}), 400
    else:
        bid = f"custom-bg-{int(time.time()):x}-{os.urandom(2).hex()}"
    item = {"id": bid, "name": name, "hint": hint, "html": html, "css": css, "js": js, "custom": True}
    with _PFX_LOCK:
        cur = _pfx_load_unlocked()
        bgs = cur["custom_backgrounds"]
        exists = any(b["id"] == bid for b in bgs)
        if exists:
            cur["custom_backgrounds"] = [item if b["id"] == bid else b for b in bgs]
        else:
            if len(bgs) >= _PFX_MAX_CUSTOM:
                return jsonify({"ok": False, "error": f"At most {_PFX_MAX_CUSTOM} custom backgrounds allowed"}), 400
            cur["custom_backgrounds"].append(item)
        if body.get("activate") is True:
            cur["background"] = bid
        _pfx_save_unlocked(cur)
        return jsonify({"ok": True, "background": item, "state": cur})


@app.delete("/profile-effects/backgrounds/<bid>")
def delete_custom_background(bid):
    with _PFX_LOCK:
        cur = _pfx_load_unlocked()
        cur["custom_backgrounds"] = [b for b in cur["custom_backgrounds"] if b["id"] != bid]
        if cur["background"] == bid:
            cur["background"] = "cyber-rain"
        _pfx_save_unlocked(cur)
        return jsonify({"ok": True, "state": cur})


@app.get("/profile-effects/backgrounds/preview/<bid>")
def preview_custom_background(bid):
    with _PFX_LOCK:
        state = _pfx_load_unlocked()
    bg = next((b for b in state["custom_backgrounds"] if b["id"] == bid), None)
    if bg is None:
        return jsonify({"ok": False, "error": "no such custom background"}), 404
    w = max(320, min(request.args.get("w", 960, type=int) or 960, 1600))
    h = max(240, min(request.args.get("h", 540, type=int) or 540, 1000))
    init_json = json.dumps({"w": w, "h": h, "avoid": None, "seed": "app-bg"})
    safe_css = re.sub(r"</style", r"<\/style", bg.get("css", ""), flags=re.IGNORECASE)
    safe_js = re.sub(r"</script", r"<\/script", bg.get("js", ""), flags=re.IGNORECASE)
    html_doc = f"""<!doctype html>
<html><head><meta charset="utf-8" /><title>{bg.get("name", "Background Preview")}</title>
<style>
  :root {{ --bg:#0c0e14; --surface:#131620; --border:#252b3b; --text:#eef1f7; --muted:#7c859e;
    --accent:#7c6cf6; --accent-rgb:124,108,246; --glow:#9f93ff; --glow-rgb:159,147,255; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:24px; min-height:100vh; background:#06080c; color:var(--text);
    font-family:system-ui,-apple-system,sans-serif; display:flex; justify-content:center; }}
  .stage {{ position:relative; width:{w}px; height:{h}px; border-radius:12px; border:1px solid var(--border);
    overflow:hidden; background:var(--bg); display:flex; flex-direction:column; }}
  #root {{ position:absolute; inset:0; z-index:0; pointer-events:none; overflow:hidden; }}
  .head {{ position:relative; z-index:2; height:44px; padding:0 16px; background:rgba(19,22,32,0.82);
    border-bottom:1px solid var(--border); display:flex; align-items:center; font-weight:700; }}
  .grid {{ position:relative; z-index:2; flex:1; padding:16px; display:grid; grid-template-columns:repeat(3,1fr); gap:12px; align-content:start; }}
  .card {{ height:100px; border-radius:10px; background:rgba(19,22,32,0.75); border:1px solid var(--border); }}
</style><style>{safe_css}</style></head>
<body><div class="stage"><div id="root">{bg.get("html", "")}</div>
<div class="head">{bg.get("name", "Background Preview")}</div>
<div class="grid"><div class="card"></div><div class="card"></div><div class="card"></div><div class="card"></div><div class="card"></div><div class="card"></div></div></div>
<script>(function(){{
  var INIT={init_json};
  function rng(s){{var v=1,x=s==null?INIT.seed:String(s);for(var i=0;i<x.length;i++)v=(v*31+x.charCodeAt(i))%2147483647||1;return function(){{return(v=(v*16807)%2147483647)/2147483647;}};}}
  function starPath(s){{var k=s*0.12;return"M0 "+(-s)+"C"+k+" "+(-k)+" "+k+" "+(-k)+" "+s+" 0C"+k+" "+k+" "+k+" "+k+" 0 "+s+"C"+(-k)+" "+k+" "+(-k)+" "+k+" "+(-s)+" 0C"+(-k)+" "+(-k)+" "+(-k)+" "+(-k)+" 0 "+(-s)+"Z";}}
  window.ctx={{root:document.getElementById("root"),w:INIT.w,h:INIT.h,avoid:null,seed:INIT.seed,rng:rng,starPath:starPath,reducedMotion:false,onCleanup:function(){{}},pointer:null,onPointer:function(f){{if(typeof f!=="function")return function(){{}};P.push(f);return function(){{var k=P.indexOf(f);if(k>=0)P.splice(k,1);}};}}}};
  var ctx=window.ctx;
  var P=[];function tell(x,y,i){{var p={{x:x,y:y,inside:i}};ctx.pointer={{x:x,y:y,inside:i}};for(var k=0;k<P.length;k++){{try{{P[k](p);}}catch(_){{}}}}}}window.addEventListener("pointermove",function(e){{var r=ctx.root.getBoundingClientRect(),x=e.clientX-r.left,y=e.clientY-r.top,i=x>=0&&y>=0&&x<r.width&&y<r.height;if(i||(ctx.pointer&&ctx.pointer.inside))tell(x,y,i);}},{{passive:true}});
  {safe_js}
}})();</script></body></html>"""
    return Response(html_doc, mimetype="text/html; charset=utf-8")


# ---------------------------------------------------------------------------
# Shutdown
# ---------------------------------------------------------------------------

@app.route("/shutdown", methods=["POST"])
def shutdown_app():
    """Quit the app from the dashboard.

    Werkzeug removed its shutdown function in 2.1 and the watcher runs in a
    daemon thread, so there is nothing to unwind: exit the process. The timer
    exists only so Flask can flush this response before the interpreter dies.
    os._exit skips atexit handlers, which is safe here because every request
    commits its own SQLite transaction. A move or rename is a file operation
    plus a commit, so the locks around those are taken first: exiting waits
    for one in progress (up to a limit) and no new one can start.
    """
    def quit_now():
        with _observer_lock:
            if _observer:
                _observer.stop()
        _dl_stop_live()
        for lock in (_filing_lock, _config_write_lock, _db_lock):
            lock.acquire(timeout=15)
        os._exit(0)

    threading.Timer(0.4, quit_now).start()
    print("[api] Shutdown requested from the dashboard")
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _single_instance_lock():
    """Hold a lock next to the config for the life of the process.

    The port only binds at app.run, after the database and watcher are up, so
    two quick launches could both pass the port check. The lock can't race.
    Returns the open file (keep it), None if another instance holds it, or
    False when no lock could be made at all (then the port check is all
    there is).
    """
    try:
        f = open(CONFIG_PATH + ".lock", "a+")
    except OSError:
        return False
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f

def _port_busy(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        return sock.connect_ex(("127.0.0.1", port)) == 0

def _serve():
    """Serve until the process exits.

    Werkzeug's own server closes the connection after every answer, so each
    request pays a fresh connection: nothing locally, a full round trip from
    another machine, and a library page asks for dozens of thumbnails.
    waitress keeps connections open, and hands a file (a video, a thumbnail)
    to its I/O loop instead of holding a worker thread for the whole send.
    It writes progress streams out as they come (send_bytes=1, its default)."""
    try:
        from waitress import serve
    except ImportError:
        print("[api] waitress not installed; using the development server")
        app.run(host="127.0.0.1", port=PORT, debug=False, threaded=True)
        return
    # Threads only run handlers: a long scan or yt-dlp stream holds one, a
    # video or file send holds none. Idle kept-alive connections close after
    # channel_timeout; a progress stream that goes quiet that long is cut too.
    serve(app, host="127.0.0.1", port=PORT, threads=16, channel_timeout=300,
          connection_limit=200, ident="VidVlt")


if __name__ == "__main__":
    if "--version" in sys.argv:
        print(f"VidVlt {__version__}")
        sys.exit(0)
    url = f"http://localhost:{PORT}"
    # Before touching the database: a second launch must leave the running one's alone.
    os.makedirs(os.path.dirname(CONFIG_PATH) or ".", exist_ok=True)
    _instance_lock = _single_instance_lock()
    if _port_busy(PORT) or _instance_lock is None:
        print(f"[api] Port {PORT} already in use — VidVlt may already be running."
              if _instance_lock is not None else "[api] VidVlt is already running with this config.")
        print(f"[api] Opening {url}")
        webbrowser.open(url)
        sys.exit(1)
    cfg = load_config()
    ensure_data_dir(cfg["data_directory"])
    # One-time migration: copy old backend/videos.db to data_directory if new location is empty
    legacy_db = os.path.join(BASE_DIR, "videos.db")
    new_db    = get_db_path()
    if os.path.exists(legacy_db) and not os.path.exists(new_db):
        _copy_db(legacy_db, new_db)
        print(f"[init] Migrated DB to {new_db}")
    init_db()
    sync_artist_folders()
    sweep_avatar_files_on_open()
    if _ffmpeg_missing():
        print(f"[init] WARNING: {' and '.join(_ffmpeg_missing())} not found on PATH. "
              "Install ffmpeg: webm/mkv files can't be read and chapters, frame grabs "
              "and tag writing won't work.")
    watcher_thread = threading.Thread(
        target=start_observer, args=(cfg["watch_directory"],), daemon=True
    )
    watcher_thread.start()
    threading.Thread(target=_feed_loop, daemon=True).start()
    threading.Thread(target=_download_loop, daemon=True).start()
    threading.Thread(target=_warm_thumb_cache, daemon=True).start()
    threading.Thread(target=_fill_missing_channels, daemon=True).start()
    atexit.register(_dl_stop_live)       # Ctrl+C
    if "--no-browser" not in sys.argv and os.environ.get("VIDVLT_NO_BROWSER") != "1":
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    print(f"[api] VidVlt {__version__}")
    print(f"[api] Dashboard → {url}")
    print(f"[api] UI files    {STATIC_DIR}")
    print(f"[api] Config      {CONFIG_PATH}")
    print(f"[api] Profile     {cfg['profile_name']} ({cfg['data_directory']})")
    _serve()
