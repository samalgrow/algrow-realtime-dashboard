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
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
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
LONGEST = 366 * 24 * HOUR  # the most one graph shows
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
    id TEXT PRIMARY KEY, channel_id TEXT NOT NULL, kind TEXT NOT NULL, title TEXT, published INTEGER,
    views INTEGER NOT NULL, checked INTEGER NOT NULL, lower_since INTEGER);
CREATE INDEX IF NOT EXISTS videos_channel ON videos (channel_id);
-- The log. hour = the hour's start, in seconds since 1970 (UTC).
CREATE TABLE IF NOT EXISTS hourly_views (
    video_id TEXT NOT NULL, hour INTEGER NOT NULL, channel_id TEXT NOT NULL, views INTEGER NOT NULL,
    PRIMARY KEY (video_id, hour)) WITHOUT ROWID;
DROP INDEX IF EXISTS hourly_channel;
CREATE INDEX IF NOT EXISTS hourly_lookup ON hourly_views (hour, channel_id, video_id, views);
-- Hours the dashboard was not running for: their views are spread evenly, not measured.
CREATE TABLE IF NOT EXISTS estimated_hours (
    channel_id TEXT NOT NULL, hour INTEGER NOT NULL, PRIMARY KEY (channel_id, hour)) WITHOUT ROWID;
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
    """The database file. One connection behind one lock: a check writes in milliseconds."""

    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.pictures = path.parent / "pictures"  # thumbnails and channel pictures, <id>.jpg
        self.pictures.mkdir(exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        os.chmod(path, 0o600)  # it holds the API key
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def rows(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args)]

    def run(self, sql, args=()):
        with self.lock, self.db:
            self.db.execute(sql, args)

    def setting(self, name):
        found = self.rows("SELECT value FROM settings WHERE name = ?", (name,))
        return found[0]["value"] if found else None

    def save_setting(self, name, value):
        self.run("INSERT INTO settings VALUES (?, ?) ON CONFLICT (name) DO UPDATE SET value = excluded.value",
                 (name, value))

    def add_channel(self, channel_id, title, avatar=None, subscribers=None):
        self.run("""INSERT INTO channels (id, title, avatar, subscribers) VALUES (?, ?, ?, ?)
                    ON CONFLICT (id) DO NOTHING""", (channel_id, title, avatar, subscribers))

    def record(self, channel_id, found, now, full):
        """Save one check of a channel. `found` = [{id, kind, title, published, views}]."""
        with self.lock, self.db:
            channel = self.db.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
            last = channel["last_check"]
            known = {r["id"]: r for r in self.db.execute("SELECT * FROM videos WHERE channel_id = ?", (channel_id,))}
            for v in found:
                old = known.get(v["id"])
                if old is None:
                    # Uploaded since the last check: all its views are new. Anything older only sets the start.
                    is_new = last and v["published"] and v["published"] >= last - HOUR
                    if is_new:
                        self._gain(channel_id, v["id"], v["views"], v["published"], now)
                    self.db.execute("INSERT OR REPLACE INTO videos VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                                    (v["id"], channel_id, v["kind"], v["title"], v["published"], v["views"], now))
                    continue
                views, lower_since = v["views"], None
                if views > old["views"]:
                    self._gain(channel_id, v["id"], views - old["views"], old["checked"], now)
                elif views < old["views"]:
                    # YouTube's servers disagree for a while, so a lower count is only believed once it stays.
                    lower_since = old["lower_since"] or now
                    if now - lower_since >= LOWER_COUNT_AFTER:
                        lower_since = None
                    else:
                        views = old["views"]
                self.db.execute("UPDATE videos SET title = ?, views = ?, checked = ?, lower_since = ? WHERE id = ?",
                                (v["title"], views, now, lower_since, v["id"]))
            if last and now - last > GAP:
                for hour in range(hour_of(last), now, HOUR):
                    self.db.execute("INSERT OR IGNORE INTO estimated_hours VALUES (?, ?)", (channel_id, hour))
            self.db.execute("""UPDATE channels SET first_check = COALESCE(first_check, ?), last_check = ?,
                               last_full = CASE WHEN ? THEN ? ELSE last_full END, error = NULL WHERE id = ?""",
                            (now, now, full, now, channel_id))

    def _gain(self, channel_id, video_id, views, start, end):
        for hour, part in spread(views, start, end).items():
            self.db.execute("""INSERT INTO hourly_views VALUES (?, ?, ?, ?)
                               ON CONFLICT (video_id, hour) DO UPDATE SET views = views + excluded.views""",
                            (video_id, hour, channel_id, part))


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

    def call(self, path, body=None, key=None, raw=False):
        self._wait_turn()
        request = urllib.request.Request(
            API + path, data=json.dumps(body).encode() if body is not None else None,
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
        except (OSError, ValueError) as e:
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
                     "published": to_seconds(v["published_at"]), "views": v["view_count"]}
                    for v in rows if v.get("published_at") and v.get("view_count") is not None]
        with ThreadPoolExecutor(2) as pool:
            return [v for part in pool.map(read, tabs) for v in part]


class Checker:
    """Checks every channel, over and over, until the program is closed.

    Two loops: `newest` keeps the live numbers going every 10 minutes, and `everything` reads the full lists beside it,
    which takes half a minute for a channel with hundreds of videos."""

    def __init__(self, store, api):
        self.store, self.api = store, api
        self.wake, self.running, self.next_check = threading.Event(), False, None
        self.tried = {}  # channel id: when it was last asked for, so one that fails also waits its 10 minutes
        self.tried_full, self.sizes = {}, {}
        self.no_picture = set()

    def start(self):
        for loop in (self.newest, self.everything):
            threading.Thread(target=loop, daemon=True).start()

    def channels(self):
        return self.store.rows("SELECT * FROM channels WHERE active = 1") if self.store.setting("key") else []

    def failed(self, channel, e):
        """Say on the page why a channel wasn't read. One odd answer must not stop the log for the others."""
        if not isinstance(e, ApiError):
            print(f"{channel['title']}: {type(e).__name__}: {e}")
        text = str(e) if isinstance(e, ApiError) else "This check didn't work. Trying again soon."
        self.store.run("UPDATE channels SET error = ? WHERE id = ?", (text, channel["id"]))

    def check(self, channel):
        """The newest videos. A channel with no Shorts (or only Shorts) is asked for the other kind once an hour."""
        self.tried[channel["id"]] = time.time()
        kinds = {r["kind"] for r in self.store.rows("SELECT DISTINCT kind FROM videos WHERE channel_id = ?",
                                                    (channel["id"],))} if channel["last_full"] else None
        tabs = [tab for tab, kind in (("videos", "long"), ("shorts", "short")) if not kinds or kind in kinds]
        try:
            self.store.record(channel["id"], self.api.videos(channel["id"], NEWEST, tabs), int(time.time()), False)
        except Exception as e:
            return self.failed(channel, e)
        self.get_pictures(channel["id"])

    def get_pictures(self, channel_id):
        """Pictures come through Algrow and are kept here, so the page never loads one from YouTube. Each video that
        has gained views (only those are shown) is asked for once, the channel's own picture once a day."""
        folder = self.store.pictures
        try:
            face = folder / f"{channel_id}.jpg"
            if not face.exists() or time.time() - face.stat().st_mtime > 24 * HOUR:
                face.write_bytes(self.api.call(f"/api/channels/{channel_id}/avatar", raw=True))
            ids = [r["video_id"] for r in self.store.rows(
                "SELECT video_id FROM hourly_views WHERE channel_id = ? GROUP BY video_id ORDER BY MAX(hour) DESC", (channel_id,))]
            missing = [v for v in ids if v not in self.no_picture and not (folder / f"{v}.jpg").exists()]
            for i in range(0, len(missing), 100):
                part = missing[i:i + 100]
                try:
                    packed = self.api.call("/api/youtube-scraper/thumbnails", {"video_ids": part, "size": "small"}, raw=True)
                except ApiError as e:
                    if e.status == 502:  # none of these has a picture
                        self.no_picture.update(part)
                        continue
                    raise
                self.no_picture.update(part)
                with ZipFile(io.BytesIO(packed)) as pictures:
                    for name in pictures.namelist():
                        video = name[-15:-4]  # 001-<title>-<video id>.jpg
                        if video in part:
                            (folder / f"{video}.jpg").write_bytes(pictures.read(name))
        except (ApiError, OSError, BadZipFile) as e:
            print(f"Pictures: {e}")  # the log goes on without them

    def check_everything(self, channel):
        """The channel's own numbers and every video. The live numbers go on without it, so a failure waits an hour."""
        self.tried_full[channel["id"]] = time.time()
        try:
            about = self.api.call(f"/api/channels/{channel['id']}/about")["channel"]
            self.store.run("UPDATE channels SET title = ?, avatar = ?, subscribers = ? WHERE id = ?",
                           (about.get("title") or channel["title"], about.get("avatar_url") or channel["avatar"],
                            (about.get("subscriber_count") or {}).get("raw"), channel["id"]))
            size = self.sizes.get(channel["id"], 0)
            found = self.api.videos(channel["id"], EVERY_VIDEO[size])
            self.store.record(channel["id"], found, int(time.time()), True)
            self.get_pictures(channel["id"])
        except ApiError as e:
            if e.status == 0 or e.status >= 500:
                self.sizes[channel["id"]] = min(self.sizes.get(channel["id"], 0) + 1, len(EVERY_VIDEO) - 1)
        except Exception as e:
            print(f"{channel['title']}: {type(e).__name__}: {e}")

    def full_due(self, channel):
        if not channel["last_check"]:
            return False  # its newest videos come first
        count = self.store.rows("SELECT COUNT(*) AS n FROM videos WHERE channel_id = ?", (channel["id"],))[0]["n"]
        every = BIG_FULL_EVERY if count > BIG else FULL_EVERY
        if not channel["last_full"] and self.sizes.get(channel["id"]):
            every = CHECK_EVERY  # the whole list was too slow: try the shorter one soon
        return time.time() - max(channel["last_full"] or 0, self.tried_full.get(channel["id"], 0)) >= every

    def newest(self):
        while True:
            self.wake.clear()
            started = time.time()
            # A channel just added is read now; the others keep their own 10 minutes.
            due = [c for c in self.channels()
                   if max(c["last_check"] or 0, self.tried.get(c["id"], 0)) <= started - CHECK_EVERY + 30]
            self.running = bool(due)
            with ThreadPoolExecutor(4) as pool:
                list(pool.map(self.check, due))
            self.running = False
            last = min((max(c["last_check"] or 0, self.tried.get(c["id"], 0)) for c in self.channels()), default=started)
            wait = min(max(last + CHECK_EVERY - time.time(), 5), CHECK_EVERY)
            self.next_check = int(time.time() + wait)
            self.wake.wait(wait)

    def everything(self):
        for c in self.channels():
            self.get_pictures(c["id"])
        while True:
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(self.check_everything, [c for c in self.channels() if self.full_due(c)]))
            time.sleep(5)


class Views:
    """What the page shows, read from the log."""

    def __init__(self, store, checker):
        self.store, self.checker = store, checker

    def live(self, channel_id, hours, start=None, end=None):
        """The last `hours` hours, or the hours from `start` up to `end` for dates the user picked."""
        now = int(time.time())
        this_hour, passed = hour_of(now), (now % HOUR) / HOUR
        channels = self.store.rows("""SELECT id, title, avatar, subscribers, first_check, last_check, error
                                      FROM channels WHERE active = 1 ORDER BY title COLLATE NOCASE""")
        log = self.store.rows("""SELECT h.channel_id, h.hour, SUM(h.views) AS views FROM hourly_views h
                                 JOIN channels c ON c.id = h.channel_id AND c.active = 1
                                 WHERE h.hour >= ? GROUP BY 1, 2""", (this_hour - 168 * HOUR,))
        by_channel = {c["id"]: {} for c in channels}
        for r in log:
            by_channel[r["channel_id"]][r["hour"]] = r["views"]

        def last(by_hour, n):
            """The last n hours up to this minute: the oldest hour counts for the part still inside."""
            return round(sum(by_hour.get(this_hour - i * HOUR, 0) for i in range(n))
                         + by_hour.get(this_hour - n * HOUR, 0) * (1 - passed))

        for c in channels:
            c["avatar"] = (self.store.pictures / f"{c['id']}.jpg").exists()
            mine = by_channel[c["id"]]
            c["h1"] = last(mine, 1)
        picked = [c for c in channels if channel_id in (None, c["id"])]
        total = {}
        for c in picked:
            for hour, views in by_channel[c["id"]].items():
                total[hour] = total.get(hour, 0) + views
        marks = ",".join("?" * len(picked))
        ids = [c["id"] for c in picked]
        estimated = {r["hour"] for r in self.store.rows(
            f"SELECT DISTINCT hour FROM estimated_hours WHERE channel_id IN ({marks})", ids)}
        since = min((c["first_check"] for c in picked if c["first_check"]), default=None)
        first, stop = this_hour - (hours - 1) * HOUR, this_hour + HOUR
        if start is not None:
            stop = min(hour_of(end + HOUR - 1), stop)
            first = max(hour_of(start), stop - LONGEST)
            total = {r["hour"]: r["views"] for r in self.store.rows(
                f"""SELECT hour, SUM(views) AS views FROM hourly_views
                    WHERE hour >= ? AND hour < ? AND channel_id IN ({marks}) GROUP BY hour""", [first, stop, *ids])}
        videos = self._videos(ids, marks, this_hour, passed) if start is None else self._top(ids, marks, first, stop)
        return {
            "has_key": bool(self.store.setting("key")), "now": now, "since": since, "channels": channels,
            "checking": self.checker.running, "next_check": self.checker.next_check,
            "last_check": max((c["last_check"] or 0 for c in picked), default=0) or None,
            **{f"h{n}": sum(last(by_channel[c["id"]], n) for c in picked) for n in (1, 24, 48)},
            "range": sum(total.values()) if start is not None else None,
            "hours": [{"hour": h, "views": total.get(h, 0), "estimated": h in estimated,
                       "before": since is None or h + HOUR <= since}
                      for h in range(first, stop, HOUR)],
            "videos": videos,
        }

    def _top(self, ids, marks, first, stop):
        """Every video with views in the hours picked, the most first."""
        return self.store.rows(f"""
            SELECT v.id, v.channel_id, c.title AS channel, v.kind, v.title, v.views, h.gained
            FROM (SELECT video_id, SUM(views) AS gained FROM hourly_views
                  WHERE hour >= ? AND hour < ? AND channel_id IN ({marks}) GROUP BY video_id) h
            JOIN videos v ON v.id = h.video_id JOIN channels c ON c.id = v.channel_id
            ORDER BY h.gained DESC, v.id""", [first, stop, *ids])

    def _videos(self, ids, marks, this_hour, passed):
        """Every video with views in the last 24 hours, the fastest in the last 60 minutes first."""
        rows = self.store.rows(f"""
            SELECT v.id, v.channel_id, c.title AS channel, v.kind, v.title, v.published, v.views, c.first_check,
                   SUM(CASE h.hour WHEN ? THEN h.views WHEN ? THEN h.views * ? ELSE 0 END) AS h1,
                   SUM(CASE WHEN h.hour = ? THEN h.views * ? ELSE h.views END) AS h24,
                   SUM(CASE WHEN h.hour BETWEEN ? AND ? THEN h.views ELSE 0 END) AS before
            FROM hourly_views h JOIN videos v ON v.id = h.video_id JOIN channels c ON c.id = v.channel_id
            WHERE h.hour >= ? AND h.channel_id IN ({marks}) GROUP BY v.id ORDER BY h1 DESC, h24 DESC""",
            [this_hour, this_hour - HOUR, 1 - passed, this_hour - 24 * HOUR, 1 - passed,
             this_hour - 24 * HOUR, this_hour - 2 * HOUR, this_hour - 24 * HOUR, *ids])
        for v in rows:
            v["h1"], v["h24"] = round(v["h1"]), round(v["h24"])
            # How many times its usual hour (the day before this one) the video runs at, once there are 6 hours to say so.
            began = max(v.pop("first_check"), v["published"] or 0)
            usual_hours = min(23, (this_hour - HOUR - began) / HOUR)
            before = v.pop("before")
            v["times"] = round(v["h1"] * usual_hours / before, 1) if usual_hours >= 6 and before > 0 else None
        return rows

    def log(self, channel_id, before, days=7):
        """Hours newest first: views, the video that gained most, and whether the hour was measured."""
        end = before or hour_of(int(time.time())) + HOUR
        # From a midnight, so a day is never split over two pages and its total is the whole day's.
        start = hour_of(int(datetime.fromtimestamp(end - days * 24 * HOUR).replace(hour=0, minute=0).timestamp()))
        where, args = ("AND h.channel_id = ?", [channel_id]) if channel_id else ("", [])
        rows = self.store.rows(f"""
            SELECT hour, views, videos, id, title, gained FROM (
                SELECT h.hour, h.video_id AS id, v.title, h.views AS gained,
                       SUM(h.views) OVER (PARTITION BY h.hour) AS views, COUNT(*) OVER (PARTITION BY h.hour) AS videos,
                       ROW_NUMBER() OVER (PARTITION BY h.hour ORDER BY h.views DESC, h.video_id) AS place
                FROM hourly_views h JOIN videos v ON v.id = h.video_id
                JOIN channels c ON c.id = h.channel_id AND c.active = 1
                WHERE h.hour >= ? AND h.hour < ? {where})
            WHERE place = 1 ORDER BY hour DESC""", [start, end, *args])
        only, one = ("AND id = ?", [channel_id]) if channel_id else ("", [])
        estimated = {r["hour"] for r in self.store.rows(
            f"""SELECT DISTINCT hour FROM estimated_hours WHERE hour >= ? AND hour < ?
                AND channel_id IN (SELECT id FROM channels WHERE active = 1 {only})""", [start, end, *one])}
        first = self.store.rows(f"SELECT MIN(first_check) AS t FROM channels WHERE active = 1 {only}", one)[0]["t"]
        found = {r["hour"]: r for r in rows}
        hours = []
        if first:
            for hour in range(end - HOUR, max(start, hour_of(first)) - 1, -HOUR):
                row = found.get(hour) or {"hour": hour, "views": 0, "videos": 0, "id": None, "title": None, "gained": 0}
                hours.append({**row, "estimated": hour in estimated})
        return {"hours": hours, "older": start if first and hour_of(first) < start else None}

    def hour(self, channel_id, hour):
        where, args = ("AND h.channel_id = ?", [channel_id]) if channel_id else ("", [])
        return {"videos": self.store.rows(f"""
            SELECT v.id, v.title, v.kind, c.title AS channel, h.views AS gained FROM hourly_views h
            JOIN videos v ON v.id = h.video_id JOIN channels c ON c.id = h.channel_id AND c.active = 1
            WHERE h.hour = ? {where} ORDER BY h.views DESC""", [hour, *args])}

    def csv(self, channel_id):
        where, args = ("WHERE h.channel_id = ?", [channel_id]) if channel_id else ("WHERE c.active = 1", [])
        out = io.StringIO()
        sheet = csv.writer(out)
        sheet.writerow(["hour", "channel", "video", "type", "link", "views", "estimated"])

        def text(value):
            """A title that starts like a formula must not run as one when the file is opened in a spreadsheet."""
            return "'" + value if value and value[0] in "=+-@\t\r" else value

        for r in self.store.rows(f"""
                SELECT h.hour, c.title AS channel, v.title, v.kind, v.id, h.views, e.hour AS estimated
                FROM hourly_views h JOIN videos v ON v.id = h.video_id JOIN channels c ON c.id = h.channel_id
                LEFT JOIN estimated_hours e ON e.channel_id = h.channel_id AND e.hour = h.hour
                {where} ORDER BY h.hour, c.title, h.views DESC""", args):
            sheet.writerow([datetime.fromtimestamp(r["hour"]).strftime("%Y-%m-%d %H:%M"), text(r["channel"]),
                            text(r["title"]), "Short" if r["kind"] == "short" else "Video",
                            f"https://www.youtube.com/watch?v={r['id']}", r["views"], "yes" if r["estimated"] else ""])
        return out.getvalue()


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
        self.checker.tried.clear()
        self.checker.tried_full.clear()
        self.checker.wake.set()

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
        def reply(self, body, kind="application/json", status=200, extra=(), keep="no-store"):
            body = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", keep)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", ONLY_HERE)
            self.send_header("Referrer-Policy", "no-referrer")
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
            self.reply({"error": "Open the dashboard at the address it printed when it started."}, status=403)

        def do_GET(self):
            if not self.allowed():
                return
            url = urllib.parse.urlparse(self.path)
            asked = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
            channel = asked.get("channel") or None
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
                    dates = (int(asked["from"]), int(asked["to"])) if "from" in asked else ()
                    self.reply(app.views.live(channel, min(max(int(asked.get("hours", 48)), 1), 168), *dates))
                elif url.path == "/api/log":
                    self.reply(app.views.log(channel, int(asked["before"]) if asked.get("before") else None))
                elif url.path == "/api/hour":
                    self.reply(app.views.hour(channel, int(asked["hour"])))
                elif url.path == "/hourly-views.csv":
                    self.reply("\ufeff" + app.views.csv(channel), "text/csv; charset=utf-8",
                               extra=[("Content-Disposition", 'attachment; filename="hourly-views.csv"')])
                else:
                    self.reply({"error": "Not found"}, status=404)
            except (KeyError, ValueError):
                self.reply({"error": "That address isn't right."}, status=400)

        def do_POST(self):
            if not self.allowed():
                return
            try:
                size = int(self.headers.get("Content-Length") or 0)
                sent = json.loads(self.rfile.read(min(size, 10000)) or b"{}")
                if self.path == "/api/key":
                    app.save_key(re.sub(r"\s", "", sent["key"]))
                    self.reply({"ok": True})
                elif self.path == "/api/channels":
                    self.reply({"id": app.add(sent["channel"].strip())})
                elif self.path == "/api/channels/remove":
                    app.store.run("UPDATE channels SET active = 0 WHERE id = ?", (sent["id"],))
                    self.reply({"ok": True})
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
        with urllib.request.urlopen(address + "/api/live", timeout=5) as reply:
            return "has_key" in json.load(reply)
    except (OSError, ValueError):
        return False


def startup_file():
    """The file this computer reads to start a program when the user signs in."""
    if sys.platform == "darwin":
        return Path.home() / "Library/LaunchAgents/online.algrow.realtime-dashboard.plist"
    if os.name == "nt":
        return Path(os.environ["APPDATA"]) / f"Microsoft/Windows/Start Menu/Programs/Startup/{NAME}.cmd"
    return Path.home() / f".config/systemd/user/{NAME}.service"


def stop(store, address):
    """Stop the background copy, if there is one."""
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
    file = startup_file()
    stop(store, address)
    file.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        with open(file, "wb") as f:
            plistlib.dump({"Label": "online.algrow.realtime-dashboard", "ProgramArguments": program, "RunAtLoad": True,
                           "KeepAlive": True, "StandardOutPath": str(log), "StandardErrorPath": str(log)}, f)
        start = ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(file)]
    elif os.name == "nt":
        quiet = Path(sys.executable).with_name("pythonw.exe")  # python.exe without a window
        program[0] = str(quiet if quiet.exists() else sys.executable)
        file.write_text('@start "" ' + " ".join(f'"{part}"' for part in program) + "\n", encoding="mbcs")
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
    ask.add_argument("--port", type=int, default=4747)
    ask.add_argument("--host", default="127.0.0.1",
                     help="address to open it on; anyone who can reach another address can see the dashboard")
    ask.add_argument("--data", default=str(Path(__file__).parent / "data" / "dashboard.db"), help="database file")
    ask.add_argument("--no-browser", action="store_true", help="don't open the page")
    options = ask.parse_args()
    address = f"http://{'localhost' if options.host == '127.0.0.1' else options.host}:{options.port}"
    app = App(options.data)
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
        return install(options, app.store, address)
    if running(address):
        print(f"It is already running: {address}")
        if not options.no_browser:
            webbrowser.open(address)
        return
    try:
        server = ThreadingHTTPServer((options.host, options.port), handler(app, {options.host, "localhost", "127.0.0.1"}))
    except OSError:
        sys.exit(f"Another program is using port {options.port}. Try: python3 dashboard.py --port {options.port + 1}")
    app.store.save_setting("pid", str(os.getpid()))
    app.checker.start()
    print(f"Your dashboard: {address}\nKeep this window open: it logs views while it runs. Ctrl+C stops it.", flush=True)
    if not options.no_browser:
        webbrowser.open(address)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped. Your log is saved.")


if __name__ == "__main__":
    main()
