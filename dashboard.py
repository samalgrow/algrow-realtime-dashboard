#!/usr/bin/env python3
"""Algrow Realtime Dashboard: live and hourly views for all your YouTube channels.

    python3 dashboard.py             open it, and log views while this window is open
    python3 dashboard.py --install   run it in the background, now and every time the computer starts

Every 10 minutes it asks the Algrow API for the public view counts of your videos,
works out what changed, and keeps the views of every video for every hour in
data/dashboard.db on this computer. Python 3.9 or newer, nothing to install.
"""
import argparse
import csv
import io
import json
import os
import plistlib
import re
import signal
import socket
import socketserver
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zipfile import BadZipFile, ZipFile

HOUR = 3600
CHECK_EVERY = 600         # the newest videos of every channel
FULL_EVERY = HOUR         # every video, so old ones are logged by the hour too
BIG_FULL_EVERY = 6 * HOUR  # the same for a channel with more than BIG videos
BIG = 1000
NEWEST = 30               # one page of YouTube's own list
EVERY_VIDEO = (5000, 1000, 200)  # 5000 is the most the API returns; less when a huge channel takes too long
GAP = CHECK_EVERY * 2     # a longer silence means the dashboard was not running
LOWER_COUNT_AFTER = 6 * HOUR
SETTLING = 300
TOO_SLOW = 45             # seconds after which a list that fails was too long, not unlucky
LONGEST = 366 * 24 * HOUR  # the most one graph shows
DAY = 24 * HOUR
RISING, RISING_VIEWS = 3, 100  # a video is taking off at 3 times its usual hour, from 100 views an hour
CLIMBING, CLIMBING_VIEWS = 1.5, 20  # and climbing from here
CATCH_UP = 1.5 * HOUR     # off for longer than this: ask for the hours Algrow logged meanwhile
ENOUGH_TO_COMPARE = 50         # fewer views before than this, and a percentage says nothing
API = os.environ.get("ALGROW_API_URL", "https://api.algrow.online")
WEB = Path(__file__).parent / "web"
FILES = {"/": ("index.html", "text/html; charset=utf-8"),
         "/app.js": ("app.js", "text/javascript; charset=utf-8"),
         "/style.css": ("style.css", "text/css; charset=utf-8"),
         "/inter.woff2": ("inter.woff2", "font/woff2"),
         "/algrow.png": ("algrow.png", "image/png")}
# The browser may load nothing from anywhere but this program: not YouTube, not Google, nobody.
ONLY_HERE = "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS channels (
    id TEXT PRIMARY KEY, title TEXT, avatar TEXT, subscribers INTEGER,
    active INTEGER NOT NULL DEFAULT 1,   -- 0 = taken off the dashboard, its log is kept
    first_check INTEGER, last_check INTEGER, last_full INTEGER, error TEXT);
CREATE TABLE IF NOT EXISTS videos (
    n INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, channel_id TEXT NOT NULL, kind TEXT NOT NULL, title TEXT,
    published INTEGER, views INTEGER NOT NULL, checked INTEGER NOT NULL,
    lower_since INTEGER, lower_views INTEGER, lower_at INTEGER,  -- a count below `views`, until it is believed
    gained INTEGER);                                             -- the last hour it got views in
CREATE INDEX IF NOT EXISTS videos_channel ON videos (channel_id);
-- The log. hour = the hour's start, in seconds since 1970 (UTC); video = videos.n.
CREATE TABLE IF NOT EXISTS log (
    hour INTEGER NOT NULL, video INTEGER NOT NULL, views INTEGER NOT NULL, PRIMARY KEY (hour, video)) WITHOUT ROWID;
-- The same views added up, so a long graph doesn't read the whole log. day = the UTC day's start.
CREATE TABLE IF NOT EXISTS log_days (
    day INTEGER NOT NULL, video INTEGER NOT NULL, views INTEGER NOT NULL, PRIMARY KEY (day, video)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS log_channels (
    hour INTEGER NOT NULL, channel_id TEXT NOT NULL, views INTEGER NOT NULL, PRIMARY KEY (hour, channel_id)) WITHOUT ROWID;
-- The part of log_channels that is Shorts. The rest is normal videos.
CREATE TABLE IF NOT EXISTS log_shorts (
    hour INTEGER NOT NULL, channel_id TEXT NOT NULL, views INTEGER NOT NULL, PRIMARY KEY (hour, channel_id)) WITHOUT ROWID;
-- Hours the dashboard was not running for: their views are spread evenly, not measured.
CREATE TABLE IF NOT EXISTS estimated_hours (
    channel_id TEXT NOT NULL, hour INTEGER NOT NULL, PRIMARY KEY (channel_id, hour)) WITHOUT ROWID;
-- For reading the log by hand.
CREATE VIEW IF NOT EXISTS hourly_views AS
    SELECT v.id AS video_id, l.hour, v.channel_id, l.views FROM log l JOIN videos v ON v.n = l.video;
"""


def certificates():
    """Python from python.org on a Mac has no certificates of its own until a second installer is run, and then every
    https address fails. macOS keeps a list in this file, so use that as well."""
    context = ssl.create_default_context()
    if os.path.exists("/etc/ssl/cert.pem"):
        context.load_verify_locations("/etc/ssl/cert.pem")
    return context


class ApiError(Exception):
    def __init__(self, status, message, code=None):
        super().__init__(message)
        self.status, self.code = status, code


def hour_of(at):
    return at - at % HOUR


def spread(views, start, end):
    """Share views gained between two checks over the hours they cover: {hour: views}, adding up to `views`."""
    start = min(start, end - 1)
    out, done, hour = {}, 0, hour_of(start)
    while hour < end:
        upto = views * (min(hour + HOUR, end) - start) // (end - start)
        if upto != done:
            out[hour] = upto - done
        done, hour = upto, hour + HOUR
    return out


def to_seconds(iso):
    try:
        when = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return int((when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp())


class Store:
    """The database file. One connection writes, behind a lock; pages read on their own, so neither waits for the other."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock, self.readers = threading.RLock(), []
        self.pictures = self.path.parent / "pictures"  # thumbnails and channel pictures, <id>.jpg
        self.pictures.mkdir(exist_ok=True)
        self.version = 1  # goes up with every change, so nothing is worked out twice
        self.db = self._open()
        os.chmod(self.path, 0o600)  # it holds the API key
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA synchronous = NORMAL")
        old = self.db.execute("SELECT type FROM sqlite_master WHERE name = 'hourly_views'").fetchone()
        if old and old["type"] == "table":
            self._convert()
        tables = {r["name"] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "log" in tables and "log_shorts" not in tables:
            self._split_shorts()
        self.db.executescript(SCHEMA)

    def _open(self):
        db = sqlite3.connect(self.path, check_same_thread=False, timeout=60, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA temp_store = MEMORY")
        db.execute("PRAGMA cache_size = -32000")
        return db

    def _split_shorts(self):
        """A log from before the Shorts switch: add up which of its views were Shorts."""
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute(re.search(r"CREATE TABLE IF NOT EXISTS log_shorts.*?ROWID", SCHEMA, re.S)[0])
        self._fill_shorts()
        self.db.execute("COMMIT")

    def _fill_shorts(self):
        self.db.execute("""INSERT INTO log_shorts SELECT l.hour, v.channel_id, SUM(l.views) FROM log l
                           CROSS JOIN videos v ON v.n = l.video WHERE v.kind = 'short' GROUP BY 1, 2""")

    def _convert(self):
        """A log from before 1 January 2027 took ten times the room. Nothing old goes until the new one adds up."""
        print("Converting your log, once. This can take a minute...", flush=True)
        db = self.db
        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute("DROP INDEX IF EXISTS videos_channel")
            db.execute("ALTER TABLE videos RENAME TO old_videos")
            db.execute("ALTER TABLE hourly_views RENAME TO old_log")
            for statement in re.sub("--.*", "", SCHEMA).split(";"):
                if statement.strip():
                    db.execute(statement)
            db.execute("""INSERT INTO videos (id, channel_id, kind, title, published, views, checked, gained)
                          SELECT id, channel_id, kind, title, published, views, checked, g.hour FROM old_videos
                          LEFT JOIN (SELECT video_id, MAX(hour) AS hour FROM old_log GROUP BY 1) g ON g.video_id = id""")
            db.execute("INSERT INTO log SELECT o.hour, v.n, o.views FROM old_log o JOIN videos v ON v.id = o.video_id ORDER BY 1, 2")
            db.execute("INSERT INTO log_days SELECT hour - hour % 86400, video, SUM(views) FROM log GROUP BY 1, 2")
            db.execute("""INSERT INTO log_channels SELECT l.hour, v.channel_id, SUM(l.views) FROM log l
                          JOIN videos v ON v.n = l.video GROUP BY 1, 2""")
            sums = [db.execute(f"SELECT COALESCE(SUM(views), 0) FROM {t}").fetchone()[0]
                    for t in ("old_log", "log", "log_days", "log_channels")]
            if len(set(sums)) != 1:
                raise RuntimeError(f"the converted log doesn't add up: {sums}")
            db.execute("DROP TABLE old_log")
            db.execute("DROP TABLE old_videos")
            self._fill_shorts()
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:  # a full disk has already undone it
                db.execute("ROLLBACK")
            raise
        db.execute("VACUUM")

    def close(self):
        for db in [self.db, *self.readers]:
            db.close()
        self.readers = []

    def each(self, sql, args=()):
        """Rows one at a time, on a connection of its own."""
        try:
            db = self.readers.pop()
        except IndexError:
            db = self._open()
        try:
            yield from db.execute(sql, args)
        finally:
            self.readers.append(db)

    def rows(self, sql, args=()):
        return [dict(r) for r in self.each(sql, args)]

    def db_rows(self, sql, args=()):
        """The same as plain tuples, for columns without a name."""
        return [tuple(r) for r in self.each(sql, args)]

    def run(self, sql, args=()):
        with self.lock:
            self.db.execute(sql, args)
            self.version += 1

    def setting(self, name):
        found = self.rows("SELECT value FROM settings WHERE name = ?", (name,))
        return found[0]["value"] if found else None

    def save_setting(self, name, value):
        self.run("INSERT INTO settings VALUES (?, ?) ON CONFLICT (name) DO UPDATE SET value = excluded.value",
                 (name, value))

    def add_channel(self, channel_id, title, avatar=None, subscribers=None):
        self.run("""INSERT INTO channels (id, title, avatar, subscribers) VALUES (?, ?, ?, ?)
                    ON CONFLICT (id) DO NOTHING""", (channel_id, title, avatar, subscribers))

    def record(self, channel_id, found, now, full, gap=GAP):
        """Save one check of a channel. `found` = [{id, kind, title, published, views}]. `gap`: a longer silence before
        it makes its hours estimated."""
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self._record(channel_id, found, now, full, gap)
                self.db.execute("COMMIT")
            except BaseException:
                if self.db.in_transaction:
                    self.db.execute("ROLLBACK")
                raise
            self.version += 1

    def _record(self, channel_id, found, now, full, gap):
        db = self.db
        channel = db.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
        first, last = channel["first_check"], channel["last_check"]
        known, ids = {}, [v["id"] for v in found]
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            known.update((r["id"], r) for r in db.execute(
                f"""SELECT v.*, c.active FROM videos v JOIN channels c ON c.id = v.channel_id
                    WHERE v.id IN ({",".join("?" * len(part))})""", part))
        gains = {}  # (channel, video, hour): views

        def gain(owner, n, views, start, end):
            for hour, part in spread(views, start, end).items():
                gains[owner, n, hour] = gains.get((owner, n, hour), 0) + part

        for v in {v["id"]: v for v in found}.values():
            old, views = known.get(v["id"]), v["views"]
            if old is None:
                n = db.execute("INSERT INTO videos (id, channel_id, kind, title, published, views, checked) VALUES (?, ?, ?, ?, ?, ?, ?)",
                               (v["id"], channel_id, v["kind"], v["title"], v["published"], views, now)).lastrowid
                # Uploaded since this channel's log began: all its views are new. Anything older only sets the start.
                if last and v["published"] and v["published"] >= min(first, last - HOUR):
                    gain(channel_id, n, views, v["published"], now)
                continue
            owner = old["channel_id"]
            if owner != channel_id and not old["active"]:
                owner = channel_id  # two channels list it, and the one it was logged for is gone
            since, low, low_at = None, None, None
            if views > old["views"] and owner == channel_id and first and now - first < SETTLING and (v["published"] or 0) < first:
                pass  # the first two reads come seconds apart: a difference is YouTube's, not new views
            elif views > old["views"]:
                gain(owner, old["n"], views - old["views"], old["checked"], now)
            elif views < old["views"]:
                # YouTube's servers disagree for a while, so a lower count is only believed once it stays. Then what
                # came on top of the lowest one is new.
                since = old["lower_since"] or now
                low, low_at = (views, now) if old["lower_views"] is None or views < old["lower_views"] \
                    else (old["lower_views"], old["lower_at"])
                if now - since >= LOWER_COUNT_AFTER:
                    if views > low:
                        gain(owner, old["n"], views - low, low_at, now)
                    since = low = low_at = None
                else:
                    views = old["views"]
            db.execute("""UPDATE videos SET channel_id = ?, title = ?, views = ?, checked = ?, lower_since = ?, lower_views = ?,
                          lower_at = ? WHERE n = ?""", (owner, v["title"], views, now, since, low, low_at, old["n"]))
        self._add(gains)
        db.execute("DELETE FROM estimated_hours WHERE channel_id = ? AND hour > ?", (channel_id, now))  # a clock that ran fast
        if last and now - last > gap:
            db.executemany("INSERT OR IGNORE INTO estimated_hours VALUES (?, ?)",
                           [(channel_id, hour) for hour in range(hour_of(last), now, HOUR)])
        db.execute("""UPDATE channels SET first_check = COALESCE(first_check, ?), last_check = ?,
                      last_full = CASE WHEN ? THEN ? ELSE last_full END, error = NULL WHERE id = ?""",
                   (now, now, full, now, channel_id))

    def _add(self, gains):
        days, channels, shorts, latest = {}, {}, {}, {}
        ids = list({n for _, n, _ in gains})
        short = {r[0] for i in range(0, len(ids), 500) for r in self.db.execute(
            f"SELECT n FROM videos WHERE kind = 'short' AND n IN ({','.join('?' * len(ids[i:i + 500]))})", ids[i:i + 500])}
        for (owner, n, hour), views in gains.items():
            days[hour - hour % DAY, n] = days.get((hour - hour % DAY, n), 0) + views
            channels[hour, owner] = channels.get((hour, owner), 0) + views
            if n in short:
                shorts[hour, owner] = shorts.get((hour, owner), 0) + views
            latest[n] = max(latest.get(n, 0), hour)
        for table, key, rows in (("log", "hour, video", [(h, n, x) for (_, n, h), x in gains.items()]),
                                 ("log_days", "day, video", [(*k, x) for k, x in days.items()]),
                                 ("log_channels", "hour, channel_id", [(*k, x) for k, x in channels.items()]),
                                 ("log_shorts", "hour, channel_id", [(*k, x) for k, x in shorts.items()])):
            self.db.executemany(f"INSERT INTO {table} VALUES (?, ?, ?) ON CONFLICT ({key}) DO UPDATE SET views = views + excluded.views", rows)
        self.db.executemany("UPDATE videos SET gained = ? WHERE n = ?", [(h, n) for n, h in latest.items()])


class Algrow:
    """The Algrow API, at a pace that stays under its limit of 100 requests a minute."""

    PER_MINUTE = 80

    def __init__(self, store):
        self.store, self.lock, self.sent = store, threading.Lock(), []
        self.certificates = certificates()

    def _wait_turn(self):
        while True:
            with self.lock:
                now = time.monotonic()
                self.sent = [t for t in self.sent if now - t < 60]
                if len(self.sent) < self.PER_MINUTE:
                    self.sent.append(now)
                    return
                wait = 60 - (now - self.sent[0])
            time.sleep(wait)

    def call(self, path, body=None, key=None, raw=False, method=None):
        self._wait_turn()
        request = urllib.request.Request(
            API + path, data=json.dumps(body).encode() if body is not None else None, method=method,
            headers={"Authorization": f"Bearer {key or self.store.setting('key')}", "Content-Type": "application/json",
                     "User-Agent": "algrow-realtime-dashboard/1.0"})
        try:
            with urllib.request.urlopen(request, timeout=120, context=self.certificates) as reply:
                return reply.read() if raw else json.load(reply)
        except urllib.error.HTTPError as e:
            try:
                answer = json.load(e)
            except ValueError:
                answer = {}
            raise ApiError(e.code, answer.get("error") or "Algrow couldn't answer. Trying again soon.",
                           answer.get("code"))
        except (OSError, ValueError, HTTPException) as e:
            if isinstance(getattr(e, "reason", None), ssl.SSLCertVerificationError):
                raise ApiError(0, "Python on this computer has no security certificates. On a Mac, open Applications, "
                                  "then the Python folder, and double-click Install Certificates.command.")
            raise ApiError(0, "Can't reach Algrow. Check your internet connection.")

    def videos(self, channel_id, limit, tabs=("videos", "shorts")):
        """[{id, kind, title, published, views}] for the newest `limit` of each tab."""
        def read(tab):
            rows = self.call(f"/api/channels/{channel_id}/{tab}?limit={limit}&counts_only=1")[tab]
            # A row with no date only has YouTube's rounded count ("1.2M"), which would log views nobody watched.
            return [{"id": v["video_id"], "kind": "short" if tab == "shorts" else "long", "title": v.get("title") or "",
                     "published": to_seconds(v["published_at"]), "views": int(v["view_count"])}
                    for v in rows if v.get("video_id") and v.get("published_at") and v.get("view_count") is not None]
        with ThreadPoolExecutor(2) as pool:
            return [v for part in pool.map(read, tabs) for v in part]


class Checker:
    """Checks every channel, over and over, until the program is closed.

    Three loops: `newest` keeps the live numbers going every 10 minutes, `everything` reads the full lists beside it,
    which takes half a minute for a channel with hundreds of videos, and `pictures` fetches what the page shows."""

    def __init__(self, store, api):
        self.store, self.api = store, api
        self.wake, self.running, self.next_check = threading.Event(), False, None
        self.tried = {}  # channel id: when it was last asked for, so one that fails also waits its 10 minutes
        self.tried_full, self.sizes = {}, {}  # sizes: channel id -> (place in EVERY_VIDEO, since when)
        self.no_picture = {}  # id: when it was last asked for
        self.behind = {}  # channel id: times in a row Algrow's log could not be read
        self.hosted = None  # the log kept on Algrow: its answer to /api/view-log, None while there is none to use

    def start(self):
        for step in (self.newest, self.everything, self.get_pictures):
            threading.Thread(target=self.keep, args=(step,), daemon=True).start()

    def keep(self, step):
        """Run one loop's step for ever. Nothing that goes wrong in it may end the log."""
        while True:
            try:
                pause = step()
            except Exception as e:
                print(f"{step.__name__}: {type(e).__name__}: {e}", flush=True)
                pause = 30
            # By the clock, not by a timer: a timer stands still while the computer sleeps.
            until = time.time() + pause
            while 0 < until - time.time() <= pause:
                if step == self.newest and self.wake.wait(min(until - time.time(), 15)):
                    break
                if step != self.newest:
                    time.sleep(min(max(until - time.time(), 0), 15))

    def channels(self):
        return self.store.rows("SELECT * FROM channels WHERE active = 1") if self.store.setting("key") else []

    @staticmethod
    def since(*times):
        """Seconds since the latest of these. A time still to come means the clock was wrong then: long ago."""
        now = time.time()
        return now - max((t for t in times if t and t <= now + 60), default=0)

    def failed(self, channel, e):
        """Say on the page why a channel wasn't read."""
        if not isinstance(e, ApiError):
            print(f"{channel['title']}: {type(e).__name__}: {e}", flush=True)
        text = str(e) if isinstance(e, ApiError) else "This check didn't work. Trying again soon."
        self.store.run("UPDATE channels SET error = ? WHERE id = ?", (text, channel["id"]))

    def check(self, channel):
        """The newest videos. A channel with no Shorts (or only Shorts) is asked for the other kind once an hour."""
        self.tried[channel["id"]] = time.time()
        try:
            caught_up = self.catch_up(channel)
            if caught_up:
                channel = self.store.rows("SELECT * FROM channels WHERE id = ?", (channel["id"],))[0]
            kinds = {r["kind"] for r in self.store.rows("SELECT DISTINCT kind FROM videos WHERE channel_id = ?",
                                                        (channel["id"],))} if channel["last_full"] else None
            tabs = [tab for tab, kind in (("videos", "long"), ("shorts", "short")) if not kinds or kind in kinds]
            self.store.record(channel["id"], self.api.videos(channel["id"], NEWEST, tabs), int(time.time()), False,
                              CATCH_UP if caught_up else GAP)
        except Exception as e:
            self.failed(channel, e)

    def check_everything(self, channel):
        """The channel's own numbers and every video. The live numbers go on without it, so a failure waits an hour."""
        self.tried_full[channel["id"]] = time.time()
        try:
            about = self.api.call(f"/api/channels/{channel['id']}/about")["channel"]
            self.store.run("UPDATE channels SET title = ?, avatar = ?, subscribers = ? WHERE id = ?",
                           (about.get("title") or channel["title"], about.get("avatar_url") or channel["avatar"],
                            (about.get("subscriber_count") or {}).get("raw"), channel["id"]))
        except (ApiError, KeyError, AttributeError) as e:
            print(f"{channel['title']}: {e}", flush=True)
        size, when = self.sizes.get(channel["id"], (0, 0))
        if self.since(when) > DAY:
            size = 0  # the whole list gets another chance every day
        started = time.monotonic()
        try:
            found = self.api.videos(channel["id"], EVERY_VIDEO[size])
        except ApiError:
            if time.monotonic() - started > TOO_SLOW:  # a huge channel: ask for less
                self.sizes[channel["id"]] = min(size + 1, len(EVERY_VIDEO) - 1), time.time()
            return
        self.store.record(channel["id"], found, int(time.time()), True)

    def catch_up(self, channel):
        """Log the hours this computer was off from the reads Algrow kept, each as if it was made here. True if any."""
        if not self.store.setting("hosted") or self.since(channel["last_check"]) < CATCH_UP:
            return False
        after, known, more, any_read = channel["last_check"] or 0, None, True, False
        while more:
            try:
                page = self.api.call(f"/api/view-log/channels/{channel['id']}/reads?after={after}")
            except ApiError as e:
                # Going on without it spreads the missed views evenly over those hours, so it gets three tries.
                self.behind[channel["id"]] = self.behind.get(channel["id"], 0) + 1
                if e.status in (403, 404) or e.status and self.behind[channel["id"]] > 2:
                    return any_read
                raise
            if known is None:
                known = {v["id"]: v for v in self.store.rows(
                    "SELECT id, kind, title, published, views FROM videos WHERE channel_id = ?", (channel["id"],))}
            for read in page["reads"]:
                for vid, views in read["counts"].items():
                    known[vid] = {"id": vid, **page["videos"][vid], "views": views}
                missed = set(read["missed"])
                self.store.record(channel["id"], [v for v in known.values() if v["id"] not in missed], read["at"], True, CATCH_UP)
                after, any_read = read["at"], True
            more = page["more"] and page["reads"]
        self.behind.pop(channel["id"], None)
        return any_read

    def sync(self):
        """Ask Algrow about the log it keeps, and have it keep the channels shown here while that is switched on."""
        if not self.store.setting("key"):
            return
        drop = json.loads(self.store.setting("hosted_drop") or "[]")
        try:
            answer, waiting = self.api.call("/api/view-log"), 0
            there, active = {c["channel_id"] for c in answer["channels"]}, {c["id"] for c in self.channels()}
            on = self.store.setting("hosted")
            for c in drop:
                if c in there and not (on and c in active):
                    answer = self.api.call(f"/api/view-log/channels/{c}", method="DELETE")
            if drop:
                self.store.save_setting("hosted_drop", "")
            for c in sorted(active - there) if on else ():
                try:
                    answer = self.api.call(f"/api/view-log/channels/{c}", method="PUT")
                except ApiError as e:
                    if e.status != 409:
                        raise
                    waiting += 1
        except ApiError as e:
            if e.status in (403, 404):
                self.hosted = None
            return
        self.hosted = {"spots": answer["spots"], "spots_left": answer["spots_left"], "waiting": waiting}

    def drop(self, ids):
        """Have Algrow stop logging these. Kept until it has heard it."""
        before = json.loads(self.store.setting("hosted_drop") or "[]")
        self.store.save_setting("hosted_drop", json.dumps(sorted({*before, *ids})))

    def full_due(self, channel):
        if not channel["last_check"]:
            return False  # its newest videos come first
        count = self.store.rows("SELECT COUNT(*) AS n FROM videos WHERE channel_id = ?", (channel["id"],))[0]["n"]
        every = BIG_FULL_EVERY if count > BIG else FULL_EVERY
        if not channel["last_full"] and self.sizes.get(channel["id"]):
            every = CHECK_EVERY  # the whole list was too slow: try the shorter one soon
        return self.since(channel["last_full"], self.tried_full.get(channel["id"])) >= every

    def newest(self):
        self.wake.clear()
        self.sync()
        # A channel just added is read now; the others keep their own 10 minutes.
        due = [c for c in self.channels() if self.since(c["last_check"], self.tried.get(c["id"])) >= CHECK_EVERY - 30]
        self.running = bool(due)
        try:
            with ThreadPoolExecutor(4) as pool:
                list(pool.map(self.check, due))
        finally:
            self.running = False
        waited = max((self.since(c["last_check"], self.tried.get(c["id"])) for c in self.channels()), default=0)
        pause = min(max(CHECK_EVERY - waited, 5), CHECK_EVERY)
        self.next_check = int(time.time() + pause)
        return pause

    def everything(self):
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(self.check_everything, [c for c in self.channels() if self.full_due(c)]))
        return 5

    def get_pictures(self):
        """Pictures come through Algrow and are kept here, so the page never loads one from YouTube: every channel's
        own, once a day, and one for each video that is shown."""
        folder, have = self.store.pictures, {}
        for f in os.scandir(self.store.pictures):
            have[f.name[:-4]] = f.stat().st_mtime
        channels = self.channels()
        for c in channels:
            if self.since(have.get(c["id"])) > DAY and self.since(self.no_picture.get(c["id"])) > HOUR:
                self.no_picture[c["id"]] = time.time()
                try:
                    self._save(folder / f"{c['id']}.jpg", self.api.call(f"/api/channels/{c['id']}/avatar", raw=True))
                    if c["id"] not in have:
                        self.store.version += 1  # so the page hears of it
                except ApiError as e:
                    print(f"Picture of {c['title']}: {e}", flush=True)
        if not channels:
            return 5
        # The ones with views, and the newest: a new dashboard starts with those.
        missing = [r["id"] for r in self.store.each("""
                       SELECT id FROM videos WHERE gained IS NOT NULL
                       OR n IN (SELECT n FROM videos ORDER BY published DESC LIMIT 200) ORDER BY gained DESC, published DESC""")
                   if r["id"] not in have and self.since(self.no_picture.get(r["id"])) > DAY]
        for i in range(0, len(missing), 100):
            part = missing[i:i + 100]
            try:
                packed = self.api.call("/api/youtube-scraper/thumbnails", {"video_ids": part, "size": "small"}, raw=True)
                with ZipFile(io.BytesIO(packed)) as pictures:
                    for name in pictures.namelist():
                        video = name[-15:-4]  # 001-<title>-<video id>.jpg
                        if video in part:
                            self._save(folder / f"{video}.jpg", pictures.read(name))
            except (ApiError, BadZipFile, zlib.error) as e:
                print(f"Pictures: {e}", flush=True)  # the log goes on without them
                if getattr(e, "status", None) != 502:  # 502: none of these has a picture
                    return 300
            self.no_picture.update((v, time.time()) for v in part)
        return 5

    @staticmethod
    def _save(file, data):
        """Whole or not at all: the page may ask for it this moment."""
        part = file.with_suffix(".part")
        part.write_bytes(data)
        os.replace(part, file)


class Views:
    """What the page shows, read from the log. Answers are kept until the log changes."""

    def __init__(self, store, checker):
        self.store, self.checker = store, checker
        self.lock, self.kept, self.kept_version = threading.Lock(), {}, 0
        self.asked = 0  # when a page last asked for something

    def once(self, key, work):
        """`work()`, or its last answer while nothing has changed."""
        with self.lock:
            if self.kept_version != self.store.version or len(self.kept) > 60:
                self.kept, self.kept_version = {}, self.store.version
            if key not in self.kept:
                self.kept[key] = work()
            return self.kept[key]

    def get_ready(self):
        """Work out the page's numbers right after a check, so the next click doesn't wait for it."""
        if time.time() - self.asked < 300 and self.kept_version != self.store.version and not self.checker.running:
            self.once("latest", self._latest)
        return 1

    def _latest(self):
        """Every video's last 1, 24 and 48 hours. They end when that video was last read, not now: one that is read once
        an hour would seem to lose views in between. A video that is no longer listed ends with its channel."""
        def last(n):
            return f"SUM(l.views * MIN(1.0, MAX(0.0, (l.hour + 3600 - v.ends + {n} * 3600) / 3600.0)))"
        videos = self.store.rows(f"""
            WITH v AS (SELECT v.n, v.id, v.channel_id, c.title AS channel, v.kind, v.title, v.published, v.views, c.first_check,
                              CASE WHEN c.last_check - v.checked BETWEEN 0 AND {BIG_FULL_EVERY + HOUR} THEN v.checked
                                   ELSE c.last_check END AS ends
                       FROM videos v JOIN channels c ON c.id = v.channel_id AND c.active = 1
                       WHERE v.gained >= c.last_check - 60 * 3600
                       -- A channel that stopped answering has no last 60 minutes.
                       AND c.last_check > {int(time.time()) - BIG_FULL_EVERY - HOUR})
            SELECT v.*, {last(1)} AS h1, {last(24)} AS h24, {last(48)} AS h48
            FROM log l JOIN v ON v.n = l.video
            WHERE l.hour >= (SELECT MIN(ends) FROM v) - 49 * 3600 GROUP BY v.n""")
        sums = {None: {}, "long": {}, "short": {}}
        for v in videos:
            for kind in (None, v["kind"]):
                of_channel = sums[kind].setdefault(v["channel_id"], [0, 0, 0])
                for i, k in enumerate(("h1", "h24", "h48")):
                    of_channel[i] += v[k]
            # How many times its usual hour (the day before this one) it runs at, once there are 6 hours to say so.
            usual_hours = min(23, (v["ends"] - HOUR - max(v.pop("first_check"), v["published"] or 0)) / HOUR)
            before = v["h24"] - v["h1"]
            v["times"] = round(v["h1"] * usual_hours / before, 1) if usual_hours >= 6 and before > 0 else None
            v["h1"], v["h24"] = round(v["h1"]), round(v["h24"])
            v["h48"] = round(v["h48"])
            del v["n"], v["ends"]
        videos = [v for v in videos if v["h48"] > 0]
        videos.sort(key=lambda v: (-v["h1"], -v["h24"], v["id"]))
        return videos, {kind: {c: [round(x) for x in n] for c, n in channels.items()} for kind, channels in sums.items()}

    @staticmethod
    def _hours_of(kind):
        """The views of each channel in each hour: all of them, or only its Shorts or its normal videos."""
        return {None: "log_channels", "short": "log_shorts", "long": """(SELECT hour, channel_id, views FROM log_channels
                UNION ALL SELECT hour, channel_id, -views FROM log_shorts)"""}[kind]

    def live(self, channel_id, hours, start=None, end=None, limit=None, order=None, kind=None):
        """The last `hours` hours, or the hours from `start` up to `end` for dates the user picked. `order` of the
        videos: climbing (far above their usual hour, or new), top (most views in that time) or newest."""
        now = self.asked = int(time.time())
        this_hour = hour_of(now)
        first, stop = this_hour - (hours - 1) * HOUR, this_hour + HOUR
        if start is not None:
            # Whole hours, both ends rounded up: where the clock is half an hour off, two days still don't overlap.
            stop = min(hour_of(end + HOUR - 1), stop)
            first = max(min(hour_of(start + HOUR - 1), stop - HOUR), stop - LONGEST)
        picked = start is not None
        order = order if order in ("top", "newest") or not picked else "top"
        answer = self.once(("live", channel_id, first, stop, picked, order, kind),
                           lambda: self._live(channel_id, first, stop, picked, order, kind))
        return {**answer, "videos": answer["videos"][:limit], "now": now,
                "checking": self.checker.running, "next_check": self.checker.next_check}

    def _live(self, channel_id, first, stop, picked_dates, order, kind):
        every_video, sums = self._latest_once()
        videos, sums = [v for v in every_video if kind in (None, v["kind"])], sums[kind]
        channels = self.store.rows("""SELECT id, title, subscribers, first_check, last_check, error
                                      FROM channels WHERE active = 1 ORDER BY title COLLATE NOCASE""")
        n = (stop - first) // HOUR
        views, compared = self._compared(first, stop, None if picked_dates else n, kind)
        _, compared_hour = self._compared(first, stop, 1, kind)
        for c in channels:
            c["avatar"] = (self.store.pictures / f"{c['id']}.jpg").exists()
            c["h1"] = sums.get(c["id"], [0])[0]
            if n in (24, 48) and not picked_dates:
                c["views"] = sums.get(c["id"], [0, 0, 0])[1 if n == 24 else 2]
            else:
                c["views"] = views.get(c["id"], 0)
            c["change"] = self._change([compared.get(c["id"])])
        channels.sort(key=lambda c: -c["views"])
        picked = [c for c in channels if channel_id in (None, c["id"])]
        ids = [c["id"] for c in picked]
        marks = ",".join("?" * len(ids))
        total = {r["hour"]: r["views"] for r in self.store.each(
            f"""SELECT hour, SUM(views) AS views FROM {self._hours_of(kind)}
                WHERE hour >= ? AND hour < ? AND channel_id IN ({marks}) GROUP BY hour""", [first, stop, *ids])}
        estimated = {r["hour"] for r in self.store.each(
            f"SELECT DISTINCT hour FROM estimated_hours WHERE channel_id IN ({marks}) AND hour >= ? AND hour < ?", [*ids, first, stop])}
        since = min((c["first_check"] for c in picked if c["first_check"]), default=None)
        last_check = max((c["last_check"] or 0 for c in picked), default=0) or None
        shown, climbing = self._videos(channel_id, first, stop, None if picked_dates else n, order, videos, last_check or 0, kind)
        return {
            "version": self.store.version, "has_key": bool(self.store.setting("key")), "since": since, "channels": channels,
            "last_check": last_check, "logged": bool(self.store.rows("SELECT 1 FROM log LIMIT 1")),
            "kinds": [k for k in ("long", "short") if self.store.rows("""SELECT 1 FROM videos v JOIN channels c
                ON c.id = v.channel_id AND c.active = 1 WHERE v.kind = ? LIMIT 1""", (k,))],
            **{f"h{n}": sum(sums.get(c, [0, 0, 0])[i] for c in ids) for i, n in enumerate((1, 24, 48))},
            "h1_change": self._change([compared_hour.get(c) for c in ids]),
            "views": sum(total.values()) if picked_dates else sum(c["views"] for c in picked),
            "change": self._change([compared.get(c) for c in ids]),
            "hours": [{"hour": h, "views": total.get(h, 0), "estimated": h in estimated,
                       "before": since is None or h + HOUR <= since} for h in range(first, stop, HOUR)],
            "order": order or "climbing", "videos": shown, "videos_total": len(shown), "climbing": climbing,
            "rising": [v for v in every_video if (v["times"] or 0) >= RISING and v["h1"] >= RISING_VIEWS],
        }

    def _compared(self, first, stop, n, kind=None):
        """Views of each channel in the time shown, and {channel: (views, views in as much time before it)}.

        `n` = the last n hours, None = from `first` to `stop`. The comparison ends at the channel's last full read, when
        every video was counted: later than that, the older ones would seem to have lost views. The last hour is held
        against the same hour yesterday. A channel whose log doesn't go back that far isn't compared."""
        now = int(time.time())
        full, last = "COALESCE(c.last_full, c.last_check)", "c.last_check"
        if n:
            size, back = n * HOUR, DAY if n == 1 else n * HOUR
            spans = (f"{last} - {size}", last), (f"{full} - {size}", full), (f"{full} - {size + back}", f"{full} - {back}")
            begins, low, high = f"{full} - {size + back}", now - size - back - BIG_FULL_EVERY - 2 * HOUR, now + HOUR
        else:
            end = f"MIN({stop}, MAX({full}, {first}))"
            back = (stop - first + DAY - 1) // DAY * DAY  # whole days, so today so far is held against the same hours
            spans = (first, stop), (first, end), (first - back, f"{end} - {back}")
            begins, low, high = str(first - back), first - back, stop
        # The hour still going holds the views of its minutes so far, not of an hour.
        parts = ", ".join(f"SUM(l.views * MAX(0.0, MIN(l.hour + 3600, {last}, {b}) - MAX(l.hour, {a})) / "
                          f"MAX(1.0, MIN(3600.0, {last} - l.hour)))" for a, b in spans)
        rows = self.store.db_rows(f"""
            SELECT c.id, c.first_check <= {begins} AND {full} > {now - BIG_FULL_EVERY - HOUR} AS enough, {parts}
            FROM {self._hours_of(kind)} l CROSS JOIN channels c ON c.id = l.channel_id
            WHERE l.hour > {low - HOUR} AND l.hour < {high} AND c.active = 1 GROUP BY c.id""")
        return {r[0]: round(r[2]) for r in rows}, {r[0]: (r[3], r[4]) for r in rows if r[1]}

    @staticmethod
    def _change(pairs):
        """How much more or less than before, in percent, over the channels that can be compared."""
        pairs = [p for p in pairs if p]
        now, before = sum(p[0] for p in pairs), sum(p[1] for p in pairs)
        return round((now / before - 1) * 100) if before >= ENOUGH_TO_COMPARE else None

    def _videos(self, channel_id, first, stop, n, order, latest, last_check, kind):
        """The videos in the order asked for, and how many at the top are climbing."""
        now = {v["id"]: v for v in latest}
        gained = {v["id"]: v[f"h{n}"] for v in latest} if n in (24, 48) else None
        if order == "newest":
            shown = self.store.rows(f"""
                SELECT v.id, v.channel_id, c.title AS channel, v.kind, v.title, v.published, v.views
                FROM videos v JOIN channels c ON c.id = v.channel_id AND c.active = 1
                WHERE ? IN ('', v.channel_id) AND ? IN ('', v.kind) ORDER BY v.published DESC, v.id""", [channel_id or "", kind or ""])
        elif gained is None:
            shown = self._top(channel_id, first, stop, kind)
        else:
            shown = [v for v in latest if channel_id in (None, v["channel_id"])]
        if gained is None:
            gained = {v["id"]: v["gained"] for v in (self._top(channel_id, first, stop, kind) if order == "newest" else shown)}
        shown = [{**v, "h1": now.get(v["id"], {}).get("h1", 0), "times": now.get(v["id"], {}).get("times"),
                  "gained": gained.get(v["id"], 0)} for v in shown]
        if order == "newest":
            return shown, 0
        if order == "top":
            shown = [v for v in shown if v["gained"] > 0]
            shown.sort(key=lambda v: (-v["gained"], v["id"]))
            return shown, 0

        def new(v):
            return v["h1"] > 0 and last_check - (v["published"] or 0) < DAY
        up = [v for v in shown if new(v) or (v["times"] or 0) >= CLIMBING and v["h1"] >= CLIMBING_VIEWS]
        up.sort(key=lambda v: (not new(v), -(v["times"] or 0), -v["h1"], v["id"]))
        there = {v["id"] for v in up}
        rest = sorted((v for v in shown if v["id"] not in there and v["h1"] > 0), key=lambda v: (-v["h1"], -v["gained"], v["id"]))
        # The best of every channel first, or one big channel fills the whole list.
        best, others = {}, []
        for v in rest:
            others.append(v) if v["channel_id"] in best else best.setdefault(v["channel_id"], v)
        return up + list(best.values()) + others, len(up)

    def _latest_once(self):
        # Called inside `once`, which already holds the lock (that is also why this isn't `once`).
        if "latest" not in self.kept:
            self.kept["latest"] = self._latest()
        return self.kept["latest"]

    def _of(self, channel_id, kind=None):
        """The videos to count: one channel's, or those of every channel on the dashboard. Of one kind, or both."""
        if kind:
            of, args = self._of(channel_id)
            return f"{of} AND video IN (SELECT n FROM videos WHERE kind = ?)", [*args, kind]
        if channel_id:
            return "video IN (SELECT n FROM videos WHERE channel_id = ?)", [channel_id]
        if self.store.rows("SELECT 1 FROM channels WHERE active = 0 LIMIT 1"):
            return "video IN (SELECT n FROM videos WHERE channel_id IN (SELECT id FROM channels WHERE active = 1))", []
        return "1", []

    def _top(self, channel_id, first, stop, kind=None):
        """Every video with views in the hours picked, the most first. Whole days come added up."""
        of, args = self._of(channel_id, kind)
        day, last_day = first + -first % DAY, stop - stop % DAY
        if day >= last_day:
            day = last_day = stop
        return self.store.rows(f"""
            SELECT v.id, v.channel_id, c.title AS channel, v.kind, v.title, v.published, v.views, g.gained FROM (
                SELECT video, SUM(views) AS gained FROM (
                    SELECT video, views FROM log WHERE hour >= ? AND hour < ? AND {of}
                    UNION ALL SELECT video, views FROM log_days WHERE day >= ? AND day < ? AND {of}
                    UNION ALL SELECT video, views FROM log WHERE hour >= ? AND hour < ? AND {of}) GROUP BY video) g
            JOIN videos v ON v.n = g.video JOIN channels c ON c.id = v.channel_id
            ORDER BY g.gained DESC, v.id""", [first, day, *args, day, last_day, *args, last_day, stop, *args])

    def log(self, channel_id, before, start=None, days=7, kind=None):
        """Hours newest first: views, the video that gained most, and whether the hour was measured."""
        end = hour_of(before + HOUR - 1) if before else hour_of(int(time.time())) + HOUR
        if start is None:
            # From a midnight, so a day is never split over two pages and its total is the whole day's.
            start = int(datetime.fromtimestamp(end - days * DAY).replace(hour=0, minute=0, second=0).timestamp())
        start = hour_of(start + HOUR - 1)
        return self.once(("log", channel_id, start, end, kind), lambda: self._log(channel_id, start, end, kind))

    def _log(self, channel_id, start, end, kind):
        of, args = self._of(channel_id, kind)
        # SQLite answers `video` from the same row as MAX(views).
        found = {r["hour"]: r for r in self.store.rows(f"""
            SELECT g.hour, g.views, g.videos, v.id, v.title, g.gained FROM (
                SELECT hour, SUM(views) AS views, COUNT(*) AS videos, video, MAX(views) AS gained
                FROM log WHERE hour >= ? AND hour < ? AND {of} GROUP BY hour) g JOIN videos v ON v.n = g.video""",
            [start, end, *args])}
        only, one = ("AND id = ?", [channel_id]) if channel_id else ("", [])
        estimated = {r["hour"] for r in self.store.each(
            f"""SELECT DISTINCT hour FROM estimated_hours WHERE hour >= ? AND hour < ?
                AND channel_id IN (SELECT id FROM channels WHERE active = 1 {only})""", [start, end, *one])}
        first = self.store.rows(f"SELECT MIN(first_check) AS t FROM channels WHERE active = 1 {only}", one)[0]["t"]
        hours = []
        if first:
            for hour in range(end - HOUR, max(start, hour_of(first)) - 1, -HOUR):
                row = found.get(hour) or {"hour": hour, "views": 0, "videos": 0, "id": None, "title": None, "gained": 0}
                hours.append({**row, "estimated": hour in estimated})
        return {"hours": hours, "older": start if first and hour_of(first) < start else None}

    def hour(self, channel_id, hour, kind=None):
        of, args = self._of(channel_id, kind)
        return self.once(("hour", channel_id, hour, kind), lambda: {"videos": self.store.rows(f"""
            SELECT v.id, v.title, v.kind, c.title AS channel, l.views AS gained FROM log l
            JOIN videos v ON v.n = l.video JOIN channels c ON c.id = v.channel_id
            WHERE l.hour = ? AND {of} ORDER BY l.views DESC, v.id""", [hour, *args])})

    def csv(self, channel_id, start=0, end=1 << 40, kind=None):
        """The log as a spreadsheet, a piece at a time: a year of it doesn't fit in memory."""
        out = io.StringIO()
        sheet = csv.writer(out)
        sheet.writerow([f"hour ({time.tzname[0]})", "channel", "video", "type", "link", "views", "estimated"])

        def text(value):
            """A title that starts like a formula must not run as one when the file is opened in a spreadsheet."""
            return "'" + value if value and value[0] in "=+-@\t\r" else value

        of, args = self._of(channel_id, kind)
        names = {r["n"]: (r["channel_id"], text(r["channel"]), text(r["title"]), "Short" if r["kind"] == "short" else "Video",
                          f"https://www.youtube.com/watch?v={r['id']}")
                 for r in self.store.each("""SELECT v.n, v.id, v.channel_id, v.kind, v.title, c.title AS channel
                                             FROM videos v JOIN channels c ON c.id = v.channel_id""")}
        estimated = {(r["channel_id"], r["hour"]) for r in self.store.each("SELECT * FROM estimated_hours")}
        hour, when = None, ""
        # A video saved since the names were read waits for the next download.
        for i, r in enumerate(self.store.each(f"""SELECT * FROM log WHERE hour >= ? AND hour < ? AND video <= ? AND {of}
                                                  ORDER BY hour, views DESC""", [start, end, max(names, default=0), *args])):
            if r["hour"] != hour:
                hour = r["hour"]
                when = datetime.fromtimestamp(hour).strftime("%Y-%m-%d %H:%M")
            owner, *shown = names[r["video"]]
            sheet.writerow([when, *shown, r["views"], "yes" if (owner, hour) in estimated else ""])
            if i % 2000 == 1999:
                yield out.getvalue()
                out.seek(0)
                out.truncate()
        yield out.getvalue()


class App:
    def __init__(self, database):
        self.store = Store(database)
        self.api = Algrow(self.store)
        self.checker = Checker(self.store, self.api)
        self.views = Views(self.store, self.checker)

    def save_key(self, key):
        """Try the key, keep it, and start with the channels already connected on Algrow. A channel taken off the
        dashboard stays off when the key is replaced."""
        mine = self.api.call("/api/my-channels", key=key)["channels"]
        self.store.save_setting("key", key)
        for c in mine:
            self.store.add_channel(c["channel_id"], c["name"], c.get("avatar_url"), c.get("subscriber_count"))
        try:  # a log kept on Algrow comes back on a new computer, before the first check here
            kept = self.api.call("/api/view-log", key=key)["channels"]
        except ApiError:
            kept = []
        for c in kept:
            self.store.add_channel(c["channel_id"], c["title"] or c["channel_id"])
        if kept:
            self.store.save_setting("hosted", "1")
        self.checker.tried.clear()
        self.checker.tried_full.clear()
        self.checker.no_picture.clear()
        self.checker.wake.set()

    def keep_on_algrow(self, on):
        self.store.save_setting("hosted", "1" if on else "")
        if not on:
            self.checker.drop([c["id"] for c in self.store.rows("SELECT id FROM channels")])
        self.checker.sync()

    def hosted(self):
        return self.checker.hosted and {**self.checker.hosted, "on": bool(self.store.setting("hosted"))}

    def add(self, text):
        try:
            found = self.api.call("/api/channels/resolve", {"input": text})
        except ApiError as e:
            if e.status in (400, 404):
                raise ApiError(e.status, "Couldn't find that channel. Try its @handle or a link to it.")
            raise
        self.store.add_channel(found["channel_id"], found.get("channel_title") or text)
        self.store.run("UPDATE channels SET active = 1 WHERE id = ?", (found["channel_id"],))
        self.checker.wake.set()
        return found["channel_id"]


def handler(app, hosts):
    class Handler(BaseHTTPRequestHandler):
        # One connection for many requests, each answer sent in one piece.
        protocol_version, timeout, wbufsize, disable_nagle_algorithm = "HTTP/1.1", 120, 1 << 16, True

        def handle_one_request(self):
            try:
                super().handle_one_request()
            except ConnectionError:
                self.close_connection = True  # the page was closed

        def reply(self, body, kind="application/json", status=200, extra=(), keep="no-store"):
            body = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", keep)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", ONLY_HERE)
            self.send_header("Referrer-Policy", "no-referrer")
            # Without this another site could load /picture/<channel> to find out whether that channel is on here.
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            for name, value in extra:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def allowed(self):
            """Only this dashboard's own page may talk to it, not another site open in the same browser."""
            host = self.headers.get("Host", "")
            origin = self.headers.get("Origin")
            if host.rsplit(":", 1)[0] in hosts and origin in (None, f"http://{host}"):
                return True
            self.close_connection = True  # what it sent with the request was not read
            self.reply({"error": "Open the dashboard at the address it printed when it started."}, status=403)

        def do_GET(self):
            if not self.allowed():
                return
            url = urllib.parse.urlparse(self.path)
            asked = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
            channel, kind = asked.get("channel") or None, asked.get("kind") if asked.get("kind") in ("long", "short") else None
            try:
                if url.path in FILES:
                    name, kind = FILES[url.path]
                    self.reply((WEB / name).read_bytes(), kind)
                elif re.fullmatch(r"/picture/[\w-]{11,24}\.jpg", url.path):
                    picture = app.store.pictures / url.path.rsplit("/", 1)[1]
                    if picture.exists():
                        self.reply(picture.read_bytes(), "image/jpeg", keep="max-age=86400")
                    else:
                        self.reply({"error": "Not found"}, status=404)
                elif url.path == "/api/live":
                    dates = (int(asked["from"]), int(asked["to"])) if "from" in asked else (None, None)
                    self.reply(app.views.live(channel, min(max(int(asked.get("hours", 48)), 1), 168), *dates,
                                              limit=max(int(asked["videos"]), 1) if "videos" in asked else None,
                                              order=asked.get("order"), kind=kind))
                elif url.path == "/api/channels":
                    rows = app.store.rows("SELECT id, title, active FROM channels ORDER BY title COLLATE NOCASE")
                    self.reply({"channels": [{**c, "avatar": (app.store.pictures / f"{c['id']}.jpg").exists()} for c in rows],
                                "hosted": app.hosted()})
                elif url.path == "/api/log":
                    self.reply(app.views.log(channel, *(int(asked[k]) if asked.get(k) else None for k in ("before", "from")), kind=kind))
                elif url.path == "/api/hour":
                    self.reply(app.views.hour(channel, int(asked["hour"]), kind))
                elif url.path == "/hourly-views.csv":
                    pieces = app.views.csv(channel, int(asked.get("from", 0)), int(asked.get("to", 1 << 40)), kind)
                    self.close_connection = True  # its end is the end of the file
                    self.send_response(200)
                    for name, value in (("Content-Type", "text/csv; charset=utf-8"), ("Connection", "close"),
                                        ("Content-Disposition", 'attachment; filename="hourly-views.csv"'),
                                        ("Cache-Control", "no-store"), ("Cross-Origin-Resource-Policy", "same-origin")):
                        self.send_header(name, value)
                    self.end_headers()
                    self.wfile.write("\ufeff".encode())
                    for piece in pieces:
                        self.wfile.write(piece.encode())
                else:
                    self.reply({"error": "Not found"}, status=404)
            except (KeyError, ValueError):
                self.reply({"error": "That address isn't right."}, status=400)
            except ConnectionError:
                self.close_connection = True  # the page was closed or went on to something else

        def do_POST(self):
            if not self.allowed():
                return
            try:
                size = int(self.headers.get("Content-Length") or 0)
                if not 0 <= size <= 10000:
                    self.close_connection = True
                    raise ValueError("size")
                sent = json.loads(self.rfile.read(size) or b"{}")
                if self.path == "/api/key":
                    app.save_key(re.sub(r"\s", "", sent["key"]))
                    self.reply({"ok": True})
                elif self.path == "/api/channels":
                    self.reply({"id": app.add(sent["channel"].strip())})
                elif self.path == "/api/channels/remove":
                    app.store.run("UPDATE channels SET active = 0 WHERE id = ?", (sent["id"],))
                    if app.store.setting("hosted"):
                        app.checker.drop([sent["id"]])
                        app.checker.wake.set()
                    self.reply({"ok": True})
                elif self.path == "/api/hosted":
                    app.keep_on_algrow(bool(sent["on"]))
                    self.reply({"hosted": app.hosted()})
                elif self.path == "/api/channels/restore":
                    app.store.run("UPDATE channels SET active = 1 WHERE id = ?", (sent["id"],))
                    app.checker.wake.set()
                    self.reply({"ok": True})
                else:
                    self.reply({"error": "Not found"}, status=404)
            except ApiError as e:
                self.reply({"error": str(e), "code": e.code}, status=400)
            except (KeyError, ValueError, AttributeError, TypeError):
                self.reply({"error": "That didn't work. Please try again."}, status=400)

        def log_message(self, *args):
            pass

    return Handler


NAME = "algrow-realtime-dashboard"


def running(address):
    """Whether a dashboard already answers there."""
    try:
        with urllib.request.urlopen(address.replace("//localhost:", "//127.0.0.1:") + "/api/live?hours=1&videos=1", timeout=5) as reply:
            return "has_key" in json.load(reply)
    except (OSError, ValueError):
        return False


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows this lets a second copy open the same port without an error.
    allow_reuse_address = os.name != "nt"
    request_queue_size = 128

    def server_bind(self):
        """Without the look-up of this computer's name that Python does here: it takes a Mac 35 seconds, for nothing."""
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class LocalServer6(LocalServer):
    """`localhost` is tried as ::1 first, and on Windows a refusal there costs a second or two."""
    address_family = socket.AF_INET6


def startup_file():
    """The file this computer reads to start a program when the user signs in."""
    if sys.platform == "darwin":
        return Path.home() / "Library/LaunchAgents/online.algrow.realtime-dashboard.plist"
    if os.name == "nt":
        return Path(os.environ["APPDATA"]) / f"Microsoft/Windows/Start Menu/Programs/Startup/{NAME}.cmd"
    return Path.home() / f".config/systemd/user/{NAME}.service"


def installed_port():
    """The port in the startup file: the first version didn't save it anywhere else."""
    try:
        found = re.search(r"--port\D{1,40}(\d+)", startup_file().read_text(encoding="utf-8", errors="ignore"))
    except OSError:
        return None
    return int(found[1]) if found else None


def stop(store, address):
    """Stop the background copy, if there is one, also when it was on another port than `address`."""
    ports = {store.setting("port"), installed_port()} - {None}
    for old in {f"http://{store.setting('host') or '127.0.0.1'}:{port}" for port in ports} - {address}:
        if running(old):
            stop_at(store, old)
    stop_at(store, address)


def stop_at(store, address):
    if sys.platform == "darwin":
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/online.algrow.realtime-dashboard"], capture_output=True)
    elif os.name != "nt":
        subprocess.run(["systemctl", "--user", "stop", NAME], capture_output=True)
    pid = int(store.setting("pid") or 0)
    if pid and running(address):  # only a dashboard that answers: an old number can be another program's by now
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass  # it went by itself just now
    for _ in range(50):
        if not running(address):
            return
        time.sleep(0.2)
    sys.exit(f"Something still answers at {address}. Close it, then try again.")


def install(options, store, address):
    program = [sys.executable, str(Path(__file__).resolve()), "--no-browser", "--port", str(options.port),
               "--host", options.host, "--data", str(Path(options.data).resolve())]
    log = Path(options.data).resolve().parent / "dashboard.log"
    program += ["--log", str(log)]
    here = Path(__file__).resolve()
    if sys.platform == "darwin" and any((Path.home() / part) in here.parents for part in ("Desktop", "Documents", "Downloads")):
        sys.exit("macOS stops background programs from reading Desktop, Documents and Downloads. Move this folder to your "
                 "home folder, then run --install again there.")
    file = startup_file()
    stop(store, address)
    file.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        with open(file, "wb") as f:
            plistlib.dump({"Label": "online.algrow.realtime-dashboard", "ProgramArguments": program, "RunAtLoad": True,
                           "KeepAlive": True, "StandardErrorPath": str(log)}, f)
        start = ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(file)]
    elif os.name == "nt":
        quiet = Path(sys.executable).with_name("pythonw.exe")  # python.exe without a window
        program[0] = str(quiet if quiet.exists() else sys.executable)
        file.write_text('@start "" ' + " ".join(f'"{part}"' for part in program) + "\n", encoding="oem")
        start = None
        subprocess.Popen(program, close_fds=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
    else:
        words = " ".join('"' + part.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"' for part in program)
        file.write_text(f"[Unit]\nDescription=Algrow Realtime Dashboard\n\n[Service]\nExecStart={words}\nRestart=always\n"
                        "RestartSec=5\n\n[Install]\nWantedBy=default.target\n")
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
        start = ["systemctl", "--user", "enable", "--now", NAME]
    if start:
        try:
            done = subprocess.run(start, capture_output=True, text=True)
        except OSError as e:
            sys.exit(f"Couldn't start it in the background: {e}")
        if done.returncode:
            sys.exit(f"Couldn't start it in the background: {done.stderr.strip()}")
    for _ in range(75):
        if running(address):
            print(f"Running in the background: {address}\nIt starts by itself when you sign in. To stop it for good: "
                  "python3 dashboard.py --uninstall")
            return
        time.sleep(0.2)
    sys.exit(f"It was set up but doesn't answer at {address}. What it said is in {log}")


def main():
    ask = argparse.ArgumentParser(description="Live and hourly views for all your YouTube channels.",
                                  epilog="With ALGROW_API_KEY set, that key is saved first, so nobody has to paste it into the page.")
    ask.add_argument("--install", action="store_true", help="run it in the background, now and at every sign-in")
    ask.add_argument("--uninstall", action="store_true", help="stop running in the background; the log is kept")
    ask.add_argument("--port", type=int, help="4747, or the one it was installed with")
    ask.add_argument("--host", help="address to open it on; anyone who can reach another address than this computer's own can see the dashboard")
    ask.add_argument("--data", default=str(Path(__file__).parent / "data" / "dashboard.db"), help="database file")
    ask.add_argument("--no-browser", action="store_true", help="don't open the page")
    ask.add_argument("--log", help="write what it says to this file")
    options = ask.parse_args()
    if options.log:
        Path(options.log).parent.mkdir(parents=True, exist_ok=True)
        old = os.path.getsize(options.log) if os.path.exists(options.log) else 0
        sys.stdout = sys.stderr = open(options.log, "a" if old < 2_000_000 else "w", encoding="utf-8", buffering=1)
    elif hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # a title can hold letters this window can't show
    app = App(options.data)
    options.port = options.port or int(app.store.setting("port") or installed_port() or 4747)
    options.host = options.host or app.store.setting("host") or "127.0.0.1"
    address = f"http://{'localhost' if options.host == '127.0.0.1' else options.host}:{options.port}"
    if options.uninstall:
        stop(app.store, address)
        if sys.platform not in ("darwin", "win32"):
            subprocess.run(["systemctl", "--user", "disable", NAME], capture_output=True)
        startup_file().unlink(missing_ok=True)
        print("Stopped. Your log is kept.")
        return
    key = re.sub(r"\s", "", os.environ.get("ALGROW_API_KEY", ""))
    if key and key != app.store.setting("key"):
        try:
            app.save_key(key)
        except ApiError as e:
            sys.exit(f"ALGROW_API_KEY: {e}")
    if options.install:
        install(options, app.store, address)
        app.store.save_setting("port", str(options.port))
        app.store.save_setting("host", options.host)
        return
    if running(address):
        print(f"It is already running: {address}")
        if not options.no_browser:
            webbrowser.open(address)
        return
    try:
        serve = handler(app, {options.host, "localhost", "127.0.0.1"})
        server = LocalServer((options.host, options.port), serve)
        if options.host == "127.0.0.1":
            try:
                threading.Thread(target=LocalServer6(("::1", options.port), serve).serve_forever, daemon=True).start()
            except OSError:
                pass  # no IPv6 here
    except OSError:
        sys.exit(f"Another program is using port {options.port}. Try: python3 dashboard.py --port {options.port + 1}")
    app.store.save_setting("pid", str(os.getpid()))
    app.checker.start()
    threading.Thread(target=app.checker.keep, args=(app.views.get_ready,), daemon=True).start()
    print(f"Your dashboard: {address}\nKeep this window open: it logs views while it runs. Ctrl+C stops it.", flush=True)
    if not options.no_browser:
        webbrowser.open(address)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped. Your log is saved.")


if __name__ == "__main__":
    main()
