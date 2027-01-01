"""python3 -m unittest: the counting rules, and the whole program against a stand-in for the API."""
import http.client
import io
import json
import random
import re
import sqlite3
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import dashboard
from dashboard import HOUR, spread

T0 = 1_800_000_000 - 1_800_000_000 % HOUR  # the start of an hour


def video(views, vid="v1", published=T0 - 90 * HOUR, kind="long"):
    return {"id": vid, "kind": kind, "title": vid, "published": published, "views": views}


class Counting(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.store = dashboard.Store(Path(self.folder.name) / "t.db")
        self.store.add_channel("UC1", "One")

    def tearDown(self):
        self.store.close()
        self.folder.cleanup()

    def check(self, at, *found, full=True):
        self.store.record("UC1", list(found), at, full)

    def hours(self, vid="v1"):
        return {r["hour"]: r["views"] for r in
                self.store.rows("SELECT hour, views FROM hourly_views WHERE video_id = ?", (vid,))}

    def test_spread_always_adds_up(self):
        for views, start, end in ((7, 0, 3 * HOUR), (1, 10, 9 * HOUR), (1000, 1800, 1801), (5, 100, 100), (999, 50, 7 * HOUR + 3)):
            self.assertEqual(sum(spread(views, start, end).values()), views)
        self.assertEqual(spread(60, 1800, 5400), {0: 30, HOUR: 30})

    def test_first_check_only_sets_the_start(self):
        self.check(T0, video(5000))
        self.assertEqual(self.hours(), {})

    def test_views_land_in_the_hour_they_came(self):
        self.check(T0, video(5000))
        self.check(T0 + 600, video(5100))
        self.check(T0 + 1200, video(5150))
        self.check(T0 + HOUR + 600, video(5150))
        self.check(T0 + HOUR + 1200, video(5200))
        self.assertEqual(self.hours(), {T0: 150, T0 + HOUR: 50})

    def test_a_new_upload_counts_from_its_first_view(self):
        self.check(T0, video(5000))
        self.check(T0 + 600, video(5000), video(40, "new", T0 + 300))
        self.assertEqual(self.hours("new"), {T0: 40})

    def test_an_old_video_seen_late_is_not_new_views(self):
        self.check(T0, video(5000))
        self.check(T0 + 600, video(5000), video(90000, "was-private", T0 - 500 * HOUR))
        self.assertEqual(self.hours("was-private"), {})

    def test_a_count_that_dips_and_returns_adds_nothing(self):
        self.check(T0, video(5000))
        self.check(T0 + 600, video(4990))
        self.check(T0 + 1200, video(5000))
        self.assertEqual(self.hours(), {})

    def test_removed_views_do_not_hide_new_ones_for_ever(self):
        self.check(T0, video(5000))
        for n in range(1, 8):
            self.check(T0 + n * HOUR, video(4000))
        self.check(T0 + 8 * HOUR, video(4100))
        self.assertEqual(sum(self.hours().values()), 100)

    def test_hours_it_was_off_are_marked(self):
        self.check(T0, video(5000))
        self.check(T0 + 600, video(5000))
        self.assertEqual(self.store.rows("SELECT * FROM estimated_hours"), [])
        self.check(T0 + 4 * HOUR, video(5230))
        self.assertEqual(sum(self.hours().values()), 230)
        self.assertEqual([r["hour"] for r in self.store.rows("SELECT hour FROM estimated_hours ORDER BY hour")],
                         [T0 + n * HOUR for n in range(4)])

    def test_removing_a_channel_keeps_its_log(self):
        self.check(T0, video(5000))
        self.check(T0 + 600, video(5100))
        self.store.run("UPDATE channels SET active = 0")
        self.store.add_channel("UC1", "One")
        self.assertEqual(self.hours(), {T0: 100})
        self.assertEqual(self.store.rows("SELECT active FROM channels")[0]["active"], 0)

    def logged(self, vid="v1"):
        return sum(self.hours(vid).values())

    def views(self):
        return dashboard.Views(self.store, dashboard.Checker(self.store, None))

    def test_a_video_two_channels_list_is_counted_once(self):
        self.store.add_channel("UC2", "Two")
        for n in range(8):
            for channel in ("UC1", "UC2"):
                shared = [video(5000 + 100 * n, "both")] + ([video(200 * n, "both-new", T0 + 300)] if n else [])
                self.store.record(channel, shared, T0 + n * 600, True)
        self.assertEqual((self.logged("both"), self.logged("both-new")), (700, 1400))
        # The channel it is logged for is taken off: the other one goes on with it.
        self.store.run("UPDATE channels SET active = 0 WHERE id = 'UC1'")
        self.store.record("UC2", [video(5800, "both")], T0 + 8 * 600, True)
        self.assertEqual(self.logged("both"), 800)
        self.assertEqual(self.store.rows("SELECT channel_id FROM videos WHERE id = 'both'")[0]["channel_id"], "UC2")

    def test_a_new_channel_may_share_a_video_that_moved_on(self):
        self.check(T0, video(5000, "both"))
        self.store.add_channel("UC2", "Two")
        self.store.record("UC2", [video(5300, "both")], T0 + 1800, False)
        self.assertEqual(self.logged("both"), 300)

    def test_an_upload_found_late_keeps_its_first_views(self):
        self.check(T0, video(5000))
        self.check(T0 + 9 * HOUR, video(5000), full=False)  # asleep, then the small check comes first
        self.check(T0 + 9 * HOUR + 60, video(5000), video(25000, "short", T0 + 2 * HOUR, "short"))
        self.assertEqual(self.logged("short"), 25000)

    def test_views_that_came_during_a_drop_are_not_lost(self):
        count, true = 100000, 0
        self.check(T0, video(count))
        for n in range(1, 61):
            count += 100 - (50000 if n == 5 else 0)
            true += 100
            self.check(T0 + n * 600, video(count))
        self.assertAlmostEqual(self.logged(), true, delta=100)

    def test_a_long_run_of_everything_adds_up(self):
        """A month of random gaps, dips and failed checks: what is logged is what was gained, in every table."""
        for seed in range(8):
            rnd, now = random.Random(seed), T0
            self.store.add_channel(f"UC{seed}x", "X")
            true = {f"{seed}v{i}": rnd.randrange(10**6) for i in range(12)}
            start = dict(true)
            self.store.record(f"UC{seed}x", [video(n, v) for v, n in true.items()], now, True)
            for step in range(700):
                gap = rnd.choice([600] * 12 + [1200, 4000, 9 * HOUR, 30 * HOUR])
                now += gap
                for v in true:
                    true[v] += rnd.randrange(1 + gap // 20)
                if step == 300:
                    true[f"{seed}new"], start[f"{seed}new"] = 777, 0
                if rnd.random() < 0.1:
                    continue  # this check failed
                full = rnd.random() < 0.3 or step == 699
                seen = [v for v in true if full or hash((seed, v)) % 3]
                dip = 5 if rnd.random() < 0.05 and step < 690 else 0
                self.store.record(f"UC{seed}x", [video(true[v] - dip, v, now - 900 if v.endswith("new") else T0 - HOUR * 99) for v in seen], now, full)
            for v in true:
                self.assertEqual(self.logged(v), true[v] - start[v], (seed, v))
        sums = [self.store.rows(f"SELECT SUM(views) AS n FROM {t}")[0]["n"] for t in ("log", "log_days", "log_channels", "hourly_views")]
        self.assertEqual(len(set(sums)), 1, sums)

    def test_the_last_60_minutes_do_not_shrink_between_reads(self):
        self.check(T0 - 40 * HOUR, video(0), video(0, "old"))
        for n in range(1, 41 * 6):  # 600 an hour each; the old one is only read once an hour
            at = T0 - 40 * HOUR + n * 600
            self.check(at, video(100 * n), *([video(100 * n, "old")] if n % 6 == 0 else []))
            if n > 200:
                with unittest.mock.patch("time.time", return_value=at + 300):
                    live = self.views().live(None, 48)
                self.assertEqual({v["id"]: v["h1"] for v in live["videos"]}, {"v1": 600, "old": 600}, n)
                self.assertEqual((live["h1"], live["h24"]), (1200, 28800))

    def test_days_do_not_overlap_where_the_clock_is_half_an_hour_off(self):
        self.check(T0, video(0))
        for n in range(1, 100):
            self.check(T0 + n * HOUR, video(100 * n))
        midnight, day = T0 + 20 * HOUR + HOUR // 2, 24 * HOUR
        with unittest.mock.patch("time.time", return_value=T0 + 99 * HOUR):
            one, two, both = (self.views().live(None, 48, midnight + a * day, midnight + b * day) for a, b in ((0, 1), (1, 2), (0, 2)))
            self.assertEqual((one["views"], two["views"], both["views"]), (2400, 2400, 4800))
            self.assertEqual(sum(v["gained"] for v in both["videos"]), 4800)
            self.assertEqual(len(self.views().log(None, midnight + day, midnight)["hours"]), 24)
        with unittest.mock.patch("time.time", return_value=midnight + 60):  # just after midnight, only today
            self.assertEqual(len(self.views().live(None, 48, midnight, midnight + day)["hours"]), 1)

    def test_long_dates_use_days_and_still_add_up(self):
        self.check(T0, video(0), video(0, "v2"))
        for n in range(1, 24 * 12):
            self.check(T0 + n * HOUR, video(7 * n), video(3 * n, "v2"))
        with unittest.mock.patch("time.time", return_value=T0 + 24 * 12 * HOUR):
            for a, b in ((0, 5), (3, 90), (13, 200), (24, 240), (1, 26)):
                live = self.views().live(None, 48, T0 + a * HOUR, T0 + b * HOUR)
                self.assertEqual([v["gained"] for v in live["videos"]], [7 * (b - a), 3 * (b - a)])
                self.assertEqual(live["views"], 10 * (b - a))

    def test_a_wrong_clock_or_a_slow_list_does_not_stop_a_channel(self):
        checker, now = dashboard.Checker(self.store, None), time.time()
        self.assertGreater(checker.since(now + 5 * HOUR), 10**8)
        self.assertGreater(checker.since(None), 10**8)
        self.assertLess(checker.since(now - 5, None, now + 5 * HOUR), 10)

    def test_a_step_that_fails_is_tried_again(self):
        done, checker = threading.Event(), dashboard.Checker(self.store, None)

        def step():
            step.n = getattr(step, "n", 0) + 1
            if step.n > 2:
                done.set()
                return 999
            raise sqlite3.OperationalError("database is locked")
        with unittest.mock.patch("builtins.print"), unittest.mock.patch("time.sleep"):
            clock = iter(range(0, 10**6, 20))
            with unittest.mock.patch("time.time", lambda: next(clock)):
                threading.Thread(target=checker.keep, args=(step,), daemon=True).start()
                self.assertTrue(done.wait(5))

    def test_an_old_log_is_converted_and_adds_up(self):
        path = Path(self.folder.name) / "old.db"
        old = sqlite3.connect(path)
        old.executescript("""
            CREATE TABLE settings (name TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE channels (id TEXT PRIMARY KEY, title TEXT, avatar TEXT, subscribers INTEGER, active INTEGER NOT NULL DEFAULT 1,
                first_check INTEGER, last_check INTEGER, last_full INTEGER, error TEXT);
            CREATE TABLE videos (id TEXT PRIMARY KEY, channel_id TEXT NOT NULL, kind TEXT NOT NULL, title TEXT, published INTEGER,
                views INTEGER NOT NULL, checked INTEGER NOT NULL, lower_since INTEGER);
            CREATE INDEX videos_channel ON videos (channel_id);
            CREATE TABLE hourly_views (video_id TEXT NOT NULL, hour INTEGER NOT NULL, channel_id TEXT NOT NULL, views INTEGER NOT NULL,
                PRIMARY KEY (video_id, hour)) WITHOUT ROWID;
            CREATE INDEX hourly_lookup ON hourly_views (hour, channel_id, video_id, views);
            CREATE TABLE estimated_hours (channel_id TEXT NOT NULL, hour INTEGER NOT NULL, PRIMARY KEY (channel_id, hour)) WITHOUT ROWID;
            INSERT INTO settings VALUES ('key', 'k');""")
        old.execute("INSERT INTO channels VALUES ('UC1', 'One', NULL, 5, 1, ?, ?, ?, NULL)", (T0, T0 + 99 * HOUR, T0))
        old.execute("INSERT INTO videos VALUES ('a', 'UC1', 'long', 'A', 1, 900, ?, NULL)", (T0 + 99 * HOUR,))
        old.executemany("INSERT INTO hourly_views VALUES ('a', ?, 'UC1', ?)", [(T0 + n * HOUR, n + 1) for n in range(50)])
        old.commit()
        old.close()
        with unittest.mock.patch("builtins.print"):
            new = dashboard.Store(path)
        self.assertEqual([r["views"] for r in new.rows("SELECT views FROM hourly_views WHERE video_id = 'a' ORDER BY hour")], list(range(1, 51)))
        self.assertEqual(new.setting("key"), "k")
        new.record("UC1", [video(1000, "a")], T0 + 99 * HOUR + 600, True)
        self.assertEqual(new.rows("SELECT SUM(views) AS n FROM log_channels")[0]["n"], 1275 + 100)
        new.close()
        again = dashboard.Store(path)  # and only once
        self.assertEqual(again.rows("SELECT COUNT(*) AS n FROM log")[0]["n"], 51)
        again.close()

    def test_the_spreadsheet_comes_in_pieces_and_has_every_row(self):
        self.check(T0, video(0))
        for n in range(1, 2500):
            self.check(T0 + n * HOUR, video(n))
        pieces = list(self.views().csv("UC1"))
        self.assertGreater(len(pieces), 1)
        self.assertEqual("".join(pieces).count("watch?v=v1"), 2499)
        self.assertEqual("".join(self.views().csv(None, T0, T0 + 10 * HOUR)).count("watch?v=v1"), 10)

    def test_a_channel_that_stopped_answering_has_no_last_hour(self):
        self.store.add_channel("UC2", "Two")
        for n in range(30):
            for channel, vid in (("UC1", "dead"), ("UC2", "alive")):
                if channel == "UC2" or n < 5:
                    self.store.record(channel, [video(5000 + 100 * n, vid)], T0 + n * HOUR, True)
        with unittest.mock.patch("time.time", return_value=T0 + 29 * HOUR):
            live = self.views().live(None, 48)
        self.assertEqual([v["id"] for v in live["videos"]], ["alive"])
        self.assertEqual({c["title"]: c["h1"] for c in live["channels"]}, {"One": 0, "Two": 100})

    def test_two_first_reads_that_differ_are_not_new_views(self):
        self.check(T0, video(5000), full=False)
        self.check(T0 + 8, video(5040), video(7, "new", T0 + 2))
        self.assertEqual((self.logged(), self.logged("new")), (0, 7))
        self.check(T0 + 600, video(5100), video(9, "new", T0 + 2))
        self.assertEqual((self.logged(), self.logged("new")), (60, 9))

    def test_a_clock_that_ran_fast_leaves_no_marks(self):
        self.check(T0, video(0))
        self.check(T0 + 9 * HOUR, video(0))
        self.check(T0 + 600, video(0))
        self.assertEqual([r["hour"] for r in self.store.rows("SELECT hour FROM estimated_hours")], [T0])

    def test_a_download_ignores_what_is_saved_meanwhile(self):
        self.check(T0, video(0))
        self.check(T0 + HOUR, video(5))
        views, real = self.views(), self.store.each

        def each(sql, args=()):
            if "FROM log WHERE" in sql:
                self.check(T0 + 2 * HOUR, video(9), video(50, "late", T0 + HOUR))
            return real(sql, args)
        with unittest.mock.patch.object(self.store, "each", each):
            self.assertNotIn("late", "".join(views.csv(None)))
        self.assertIn("late", "".join(views.csv(None)))

    def test_the_old_port_is_found(self):
        for text in ('ExecStart="/usr/bin/python3" "/x/dashboard.py" "--no-browser" "--port" "4748" "--host" "127.0.0.1"',
                     "<string>--port</string>\n\t\t<string>4748</string>\n\t\t<string>--host</string>"):
            file = Path(self.folder.name) / "startup"
            file.write_text(text)
            with unittest.mock.patch.object(dashboard, "startup_file", lambda: file):
                self.assertEqual(dashboard.installed_port(), 4748)
        with unittest.mock.patch.object(dashboard, "startup_file", lambda: Path(self.folder.name) / "none"):
            self.assertIsNone(dashboard.installed_port())

    def test_more_or_less_than_before(self):
        self.store.add_channel("UC2", "Two")
        self.store.add_channel("UC3", "Late")
        a = b = 0
        for n in range(24 * 5 * 6 + 1):  # five days, every 10 minutes: One gets 100 an hour and 130 on the last day
            a, b = a + (0 if n == 0 else 130 / 6 if n > 24 * 4 * 6 else 100 / 6), b + (0 if n == 0 else 2)
            self.store.record("UC1", [video(int(a))], T0 + n * 600, n % 6 == 0)
            self.store.record("UC2", [video(int(b), "v2")], T0 + n * 600, n % 6 == 0)
            if n >= 24 * 4 * 6:
                self.store.record("UC3", [video(n, "v3")], T0 + n * 600, True)
        with unittest.mock.patch("time.time", return_value=T0 + 24 * 5 * HOUR + 60):
            live = self.views().live(None, 24)
            by = {c["title"]: c for c in live["channels"]}
            self.assertEqual([c["title"] for c in live["channels"]], ["One", "Two", "Late"])  # most views first
            self.assertAlmostEqual(by["One"]["views"], 3120, delta=1)
            self.assertEqual((by["One"]["change"], by["Two"]["change"], by["Late"]["change"]), (30, 0, None))
            self.assertEqual(live["change"], round(((3120 + 288) / (2400 + 288) - 1) * 100))
            self.assertEqual(self.views().live("UC1", 24)["h1_change"], 30)
            self.assertEqual(self.views().live("UC1", 168)["change"], None)  # the log doesn't go back that far
            day = 24 * HOUR
            picked = self.views().live("UC1", 24, T0 + 4 * day, T0 + 5 * day)
            self.assertAlmostEqual(picked["views"], 3120, delta=1)
            self.assertEqual(picked["change"], 30)
            self.assertAlmostEqual(self.views().live("UC1", 24, T0 + 4 * day, T0 + 6 * day)["change"], 30, delta=1)

    def test_the_hour_still_going_is_not_a_drop(self):
        """A steady 600 an hour is the same as yesterday at any minute of the hour."""
        for n in range(24 * 3 * 6 + 5):
            self.check(T0 + n * 600, video(100 * n), full=n % 6 == 0)
            if n > 24 * 2 * 6 + 12:
                with unittest.mock.patch("time.time", return_value=T0 + n * 600 + 30):
                    live = self.views().live(None, 24)
                self.assertLessEqual(abs(live["h1_change"]), 1, n)
                self.assertLessEqual(abs(live["change"]), 1, n)

    def test_today_so_far_is_held_against_the_same_hours(self):
        total = 0
        for n in range(24 * 3 + 9):  # nights are quiet: 10 an hour until 6, then 100
            total += 10 if n % 24 < 6 else 100
            self.check(T0 + (n + 1) * HOUR, video(total))
        today = T0 + 72 * HOUR
        with unittest.mock.patch("time.time", return_value=T0 + 81 * HOUR + 5):
            live = self.views().live(None, 24, today, today + 24 * HOUR)
        self.assertEqual(live["change"], 0)

    def test_a_big_channel_does_not_fill_the_list(self):
        self.store.add_channel("UC2", "Two")
        for n in range(24 * 6):
            self.check(T0 + n * 600, *[video(n * (9000 - i), f"big{i}") for i in range(5)])
            self.store.record("UC2", [video(n * 10, "little")], T0 + n * 600, True)
        with unittest.mock.patch("time.time", return_value=T0 + 143 * 600 + 5):
            self.assertEqual([v["id"] for v in self.views().live(None, 24)["videos"]][:3], ["big0", "little", "big1"])

    def test_climbing_is_above_its_usual_not_big(self):
        big = small = 0
        for n in range(24 * 3 * 6):
            big, small = big + 5000, small + (30 if n > 24 * 3 * 6 - 7 else 2)
            found = [video(big, "big"), video(small, "small")]
            if n > 24 * 3 * 6 - 12:
                found.append(video(5 * n, "new", T0 + (24 * 3 * 6 - 12) * 600))
            self.check(T0 + n * 600, *found)
        end = T0 + (24 * 3 * 6 - 1) * 600
        with unittest.mock.patch("time.time", return_value=end + 5):
            live = self.views().live(None, 24)
            self.assertEqual(([v["id"] for v in live["videos"]], live["climbing"]), (["new", "small", "big"], 2))
            self.assertEqual([v["id"] for v in self.views().live(None, 24, order="top")["videos"]][0], "big")
            self.assertEqual([v["id"] for v in self.views().live(None, 168, order="newest")["videos"]][0], "new")

    def test_picked_dates_show_only_those_hours(self):
        self.check(T0, video(5000), video(100, "v2"))
        for n in range(1, 60):
            self.check(T0 + n * HOUR, video(5000 + n), video(100 + 2 * n, "v2"))
        views = dashboard.Views(self.store, dashboard.Checker(self.store, None))
        with unittest.mock.patch("time.time", return_value=T0 + 59 * HOUR):
            live = views.live(None, 48, T0 + 10 * HOUR, T0 + 34 * HOUR)
            self.assertEqual((live["views"], len(live["hours"])), (72, 24))
            self.assertEqual([(v["id"], v["gained"]) for v in live["videos"]], [("v2", 48), ("v1", 24)])
            self.assertEqual(live["h24"], 72)
            # An end after now stops at this hour.
            self.assertEqual(views.live(None, 48, T0 + 50 * HOUR, T0 + 99 * HOUR)["hours"][-1]["hour"], T0 + 59 * HOUR)
            self.assertEqual(views.live(None, 48)["views"], 144)

    def test_log_pages_start_at_midnight_and_miss_no_hour(self):
        self.check(T0, video(5000))
        for n in range(1, 24 * 20):
            self.check(T0 + n * HOUR, video(5000 + n))
        views, before, seen = dashboard.Views(self.store, None), T0 + 24 * 20 * HOUR, []
        while before:
            page = views.log(None, before)
            seen += [h["hour"] for h in page["hours"]]
            before = page["older"]
            if before:
                self.assertEqual(dashboard.datetime.fromtimestamp(before).hour, 0)
        self.assertEqual(seen, [T0 + n * HOUR for n in range(24 * 20 - 1, -1, -1)])


class StandIn(BaseHTTPRequestHandler):
    """Answers like the Algrow API (shapes copied from live answers, 31 Dec 2026)."""
    views, seen = 1000, []
    hosted, pages, spots, broken = None, {}, 2, False  # the log kept on Algrow: {channel}, {channel: its reads}

    def answer(self, body, status=200):
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        if self.path.endswith("/avatar"):
            return self.answer({"error": "none"}, 404)
        StandIn.seen.append(self.path)
        if self.headers["Authorization"] != "Bearer good":
            return self.answer({"success": False, "code": "invalid_api_key", "error": "Invalid or inactive API key"}, 401)
        if self.path.startswith("/api/view-log"):
            return self.view_log("GET")
        if self.path == "/api/my-channels":
            return self.answer({"channels": [{"channel_id": "UCa", "name": "=Mine", "avatar_url": None, "subscriber_count": 5}]})
        if self.path.endswith("/about"):
            return self.answer({"channel": {"title": "=Mine", "avatar_url": "https://x/y.jpg", "subscriber_count": {"raw": 7}}})
        tab = re.search(r"/(videos|shorts)\?", self.path)[1]
        rows = [{"video_id": tab, "title": tab, "published_at": "2026-01-01T00:00:00Z", "view_count": StandIn.views},
                {"video_id": "rounded", "title": "no date", "view_count": 1_200_000}]
        self.answer({tab: rows})

    def view_log(self, method):
        if StandIn.hosted is None:
            return self.answer({"success": False, "code": "not_open", "error": "closed"}, 403)
        if StandIn.broken:
            return self.answer({"error": "broken"}, 500)
        channel = (self.path.split("/") + [""] * 5)[4]
        if "/reads" in self.path:
            after = int(self.path.split("after=")[1])
            if channel not in StandIn.hosted:
                return self.answer({"error": "not kept"}, 404)
            left = [r for r in StandIn.pages.get(channel, []) if r["at"] > after]
            return self.answer({"reads": left[:2], "more": len(left) > 2,
                                "videos": {v: {"title": v, "kind": "long", "published": T0 - 90 * HOUR} for r in left[:2] for v in r["counts"]}})
        if method == "PUT":
            if len(StandIn.hosted) >= StandIn.spots:
                return self.answer({"error": "full", "code": "full"}, 409)
            StandIn.hosted.add(channel)
        if method == "DELETE":
            StandIn.hosted.discard(channel)
        self.answer({"spots": StandIn.spots, "spots_left": StandIn.spots - len(StandIn.hosted),
                     "channels": [{"channel_id": c, "title": f"Kept {c}", "read_at": None} for c in sorted(StandIn.hosted)]})

    def do_PUT(self):
        self.view_log("PUT")

    def do_DELETE(self):
        self.view_log("DELETE")

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.answer({"success": False, "error": "Channel not found"}, 404)

    def log_message(self, *args):
        pass


class WholeProgram(unittest.TestCase):
    def setUp(self):
        StandIn.hosted, StandIn.pages, StandIn.spots, StandIn.broken = None, {}, 2, False
        self.folder = tempfile.TemporaryDirectory()
        self.api = ThreadingHTTPServer(("127.0.0.1", 0), StandIn)
        dashboard.API = f"http://127.0.0.1:{self.api.server_port}"
        self.app = dashboard.App(Path(self.folder.name) / "t.db")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.handler(self.app, {"127.0.0.1"}))
        for server in (self.api, self.server):
            threading.Thread(target=server.serve_forever, daemon=True).start()

    def tearDown(self):
        for server in (self.api, self.server):
            server.shutdown()
            server.server_close()
        self.app.store.close()
        self.folder.cleanup()

    def ask(self, path, body=None, **headers):
        request = urllib.request.Request(f"http://127.0.0.1:{self.server.server_port}{path}",
                                         data=json.dumps(body).encode() if body is not None else None, headers=headers)
        try:
            with urllib.request.urlopen(request) as reply:
                return reply.status, reply.read().decode()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read().decode()

    def test_shorts_switch(self):
        store, now = self.app.store, int(time.time())
        store.add_channel("UCa", "a")
        store.add_channel("UCb", "b")
        for ago, n in ((60, 0), (30, 1), (2, 2), (1, 3), (0, 4)):
            for c in ("UCa", "UCb"):
                store.record(c, [video(100 + 70 * n, f"{c}long", now - 900 * HOUR), video(10 + 9 * n, f"{c}short", now - 900 * HOUR, "short")], now - ago * HOUR, True)
        for path in ("/api/live?hours=24", "/api/live?hours=48", "/api/live?hours=168", "/api/live?hours=48&channel=UCa", f"/api/live?from={now - 40 * HOUR}&to={now}"):
            every, long, short = (json.loads(self.ask(f"{path}&kind={k}")[1]) for k in ("", "long", "short"))
            self.assertEqual(every["kinds"], ["long", "short"])
            self.assertEqual({v["kind"] for v in short["videos"]}, {"short"})
            self.assertGreater(short["views"], 0)
            self.assertLessEqual(abs(every["views"] - long["views"] - short["views"]), 2)
            self.assertEqual([h["views"] for h in every["hours"]], [a["views"] + b["views"] for a, b in zip(long["hours"], short["hours"])])
            newest = json.loads(self.ask(f"{path}&kind=short&order=newest")[1])
            self.assertTrue(newest["videos"] and all(v["kind"] == "short" for v in newest["videos"]))
        log = {k: json.loads(self.ask(f"/api/log?kind={k}")[1])["hours"] for k in ("", "long", "short")}
        self.assertEqual([h["views"] for h in log[""]], [a["views"] + b["views"] for a, b in zip(log["long"], log["short"])])
        hour = next(h["hour"] for h in log["short"] if h["views"])
        self.assertEqual({v["kind"] for v in json.loads(self.ask(f"/api/hour?hour={hour}&kind=short")[1])["videos"]}, {"short"})
        self.assertNotIn(",Video,", self.ask("/hourly-views.csv?kind=short")[1])
        # A log from before the switch is split when it is first opened.
        want = store.db_rows("SELECT * FROM log_shorts")
        store.run("DROP TABLE log_shorts")
        again = dashboard.Store(store.path)
        self.assertEqual(again.db_rows("SELECT * FROM log_shorts"), want)
        again.close()

    def log_of(self, channel="UCa"):
        return {r["hour"]: r["views"] for r in self.app.store.rows("SELECT hour, views FROM log_channels WHERE channel_id = ?", (channel,))}

    def switch(self, on):
        return json.loads(self.ask("/api/hosted", {"on": on})[1])["hosted"]

    def test_no_switch_while_algrow_keeps_no_logs(self):
        self.app.save_key("good")
        self.app.checker.sync()
        self.assertIsNone(json.loads(self.ask("/api/channels")[1])["hosted"])

    def test_switched_on_off_and_out_of_spots(self):
        StandIn.hosted = {"UCother"}
        self.app.store.save_setting("key", "good")
        for c in ("UCa", "UCb"):
            self.app.store.add_channel(c, c)
        self.assertEqual(self.switch(True), {"spots": 2, "spots_left": 0, "waiting": 1, "on": True})
        self.assertEqual(StandIn.hosted, {"UCother", "UCa"})
        self.ask("/api/channels/remove", {"id": "UCa"})
        self.app.checker.sync()
        self.app.checker.sync()
        self.assertEqual(StandIn.hosted, {"UCother", "UCb"})  # its spot went to the one that waited
        self.assertEqual(self.switch(False)["on"], False)
        self.assertEqual(StandIn.hosted, {"UCother"})  # another computer's channel stays
        self.app.checker.sync()
        self.assertEqual(StandIn.hosted, {"UCother"})

    def test_switched_off_without_internet_is_told_later(self):
        StandIn.hosted = {"UCa"}
        self.app.store.save_setting("key", "good")
        self.app.store.save_setting("hosted", "1")
        self.app.store.add_channel("UCa", "a")
        StandIn.broken = True
        self.switch(False)
        self.assertEqual(StandIn.hosted, {"UCa"})
        StandIn.broken = False
        self.app.checker.sync()
        self.assertEqual(StandIn.hosted, set())

    def off_for_hours(self):
        """Checked at T0, then off. Algrow read it every hour, and it got all its views in the third one."""
        StandIn.hosted = {"UCa"}
        self.app.store.save_setting("key", "good")
        self.app.store.save_setting("hosted", "1")
        self.app.store.add_channel("UCa", "a")
        old = [video(100, "videos"), video(50, "quiet")]
        for at in (T0 - 600, T0):
            self.app.store.record("UCa", old, at, True)
        StandIn.pages = {"UCa": [{"at": T0 + n * HOUR, "missed": [], "counts": c} for n, c in
                                 ((1, {}), (2, {}), (3, {"videos": 900}), (4, {}), (5, {"new": 7}))]}
        return self.app.store.rows("SELECT * FROM channels")[0]

    def test_hours_it_was_off_come_from_algrow(self):
        channel = self.off_for_hours()
        with unittest.mock.patch("dashboard.time.time", lambda: T0 + 5 * HOUR + 600):
            self.app.checker.check(channel)
        log = self.log_of()
        self.assertEqual(log[T0 + 2 * HOUR], 800)
        self.assertEqual({h for h in log if h < T0 + 5 * HOUR}, {T0 + 2 * HOUR})
        self.assertEqual(self.app.store.rows("SELECT * FROM estimated_hours"), [])

    def test_without_it_they_are_estimated(self):
        channel = self.off_for_hours()
        self.app.store.save_setting("hosted", "")
        with unittest.mock.patch("dashboard.time.time", lambda: T0 + 5 * HOUR + 600):
            self.app.checker.check(channel)
        self.assertGreater(len(self.app.store.rows("SELECT * FROM estimated_hours")), 4)

    def test_a_broken_log_on_algrow_does_not_stop_the_dashboard(self):
        channel = self.off_for_hours()
        StandIn.broken = True
        with unittest.mock.patch("dashboard.time.time", lambda: T0 + 5 * HOUR + 600):
            for done in (False, False, True):
                self.app.checker.check(channel)
                self.assertEqual(self.app.store.rows("SELECT last_check FROM channels")[0]["last_check"] > T0, done)

    def test_a_video_it_missed_is_not_taken_for_still(self):
        channel = self.off_for_hours()
        StandIn.pages["UCa"] = [{"at": T0 + HOUR, "missed": ["videos"], "counts": {}}, {"at": T0 + 2 * HOUR, "missed": [], "counts": {"videos": 300}}]
        with unittest.mock.patch("dashboard.time.time", lambda: T0 + 2 * HOUR + 600):
            self.app.checker.check(channel)
        log = self.log_of()
        self.assertEqual((log[T0], log[T0 + HOUR]), (100, 100))

    def test_a_new_computer_gets_everything_back(self):
        StandIn.hosted = {"UCa", "UCkept"}
        StandIn.pages = {"UCkept": [{"at": T0 + n * HOUR, "missed": [], "counts": {"v": 10 * n}} for n in range(5)]}
        self.app.save_key("good")
        self.assertEqual(self.app.store.setting("hosted"), "1")
        channel = self.app.store.rows("SELECT * FROM channels WHERE id = 'UCkept'")[0]
        self.assertEqual(channel["title"], "Kept UCkept")
        self.app.checker.catch_up(channel)
        self.assertEqual(self.log_of("UCkept"), {T0 + n * HOUR: 10 for n in range(4)})

    def test_key_to_log(self):
        self.assertFalse(json.loads(self.ask("/api/live")[1])["has_key"])
        status, body = self.ask("/api/key", {"key": "bad"})
        self.assertEqual((status, json.loads(body)["error"]), (400, "Invalid or inactive API key"))
        self.assertEqual(self.ask("/api/key", {"key": " good\n"})[0], 200)
        channel = self.app.store.rows("SELECT * FROM channels")[0]
        self.assertEqual(channel["title"], "=Mine")
        self.app.checker.check(channel)
        self.assertEqual(sorted(StandIn.seen[-2:]), ["/api/channels/UCa/shorts?limit=30&counts_only=1", "/api/channels/UCa/videos?limit=30&counts_only=1"])
        channel = self.app.store.rows("SELECT * FROM channels")[0]
        self.assertTrue(self.app.checker.full_due(channel))
        self.app.checker.check_everything(channel)
        self.assertFalse(self.app.checker.full_due(self.app.store.rows("SELECT * FROM channels")[0]))
        StandIn.views += 60
        self.app.store.run("UPDATE channels SET last_check = last_check - 600, first_check = first_check - 4000")
        self.app.store.run("UPDATE videos SET checked = checked - 600")
        StandIn.seen.clear()
        self.app.checker.check(self.app.store.rows("SELECT * FROM channels")[0])
        self.assertEqual(sorted(StandIn.seen), ["/api/channels/UCa/shorts?limit=30&counts_only=1", "/api/channels/UCa/videos?limit=30&counts_only=1"])
        live = json.loads(self.ask("/api/live?hours=24")[1])
        self.assertEqual((live["h24"], len(live["hours"]), len(live["videos"])), (120, 24, 2))
        self.assertNotIn("good", json.dumps(live))
        log = json.loads(self.ask("/api/log")[1])
        self.assertEqual(sum(h["views"] for h in log["hours"]), 120)
        hour = next(h["hour"] for h in log["hours"] if h["views"])
        self.assertEqual(len(json.loads(self.ask(f"/api/hour?hour={hour}")[1])["videos"]), 2)
        sheet = self.ask("/hourly-views.csv")[1]
        self.assertIn("'=Mine", sheet)
        self.assertNotIn("rounded", sheet)

    def test_a_failing_channel_waits_its_turn(self):
        self.app.store.save_setting("key", "revoked")
        self.app.store.add_channel("UCa", "Mine")
        StandIn.seen.clear()
        threading.Thread(target=self.app.checker.newest, daemon=True).start()
        time.sleep(1)
        self.app.checker.wake.set()
        time.sleep(1)
        self.assertEqual(len([p for p in StandIn.seen if "view-log" not in p]), 2)  # one check: its videos and its Shorts
        self.assertEqual(self.app.store.rows("SELECT error FROM channels")[0]["error"], "Invalid or inactive API key")

    def test_a_channel_without_shorts_is_not_asked_for_them(self):
        self.app.store.save_setting("key", "good")
        self.app.store.add_channel("UCa", "Mine")
        self.app.store.record("UCa", [video(5)], int(time.time()), True)
        StandIn.seen.clear()
        self.app.checker.check(self.app.store.rows("SELECT * FROM channels")[0])
        self.assertEqual(StandIn.seen, ["/api/channels/UCa/videos?limit=30&counts_only=1"])

    def test_pictures_come_through_algrow_once_and_the_page_loads_nothing_else(self):
        self.app.store.save_setting("key", "good")
        self.app.store.add_channel("UCa", "Mine")
        now, vid = int(time.time()), "abcdefghijk"
        self.app.store.record("UCa", [video(5, vid)], now - 600, True)
        self.app.store.record("UCa", [video(9, vid)], now, False)
        packed = io.BytesIO()
        with zipfile.ZipFile(packed, "w") as z:
            z.writestr(f"001-{vid}.jpg", b"thumb")
            z.writestr("002-../../../evil0.jpg", b"no")
        asked = []

        def call(path, body=None, key=None, raw=False):
            asked.append((path, body))
            return packed.getvalue() if body else b"face"
        with unittest.mock.patch.object(self.app.api, "call", call):
            self.app.checker.get_pictures()
            self.app.checker.get_pictures()
        self.assertEqual(asked, [("/api/channels/UCa/avatar", None),
                                 ("/api/youtube-scraper/thumbnails", {"video_ids": [vid], "size": "small"})])
        self.assertEqual(self.ask(f"/picture/{vid}.jpg"), (200, "thumb"))
        self.assertEqual(sorted(p.name for p in self.app.store.pictures.iterdir()), ["UCa.jpg", f"{vid}.jpg"])
        self.assertEqual(self.ask("/picture/..%2F..%2Fdashboard.jpg")[0], 404)
        for name in ("index.html", "style.css", "app.js"):
            text = (dashboard.WEB / name).read_text(encoding="utf-8")
            self.assertEqual(re.findall(r"(?:src|url|fetch|import)\W{1,3}https?://", text), [], name)

    def test_a_huge_channel_is_asked_for_less(self):
        self.app.store.save_setting("key", "good")
        self.app.store.add_channel("UCa", "Mine")
        self.app.checker.check(self.app.store.rows("SELECT * FROM channels")[0])
        channel, asked = self.app.store.rows("SELECT * FROM channels")[0], []

        def slow(channel_id, limit):
            asked.append(limit)
            raise dashboard.ApiError(502, "too slow")
        with unittest.mock.patch.object(self.app.api, "videos", slow), unittest.mock.patch.object(dashboard, "TOO_SLOW", -1):
            for _ in range(4):
                self.app.checker.check_everything(channel)
        self.assertEqual(asked, [5000, 1000, 200, 200])
        self.assertIsNone(self.app.store.rows("SELECT error FROM channels")[0]["error"])

    def test_no_internet_does_not_shorten_the_list(self):
        self.app.store.save_setting("key", "good")
        self.app.store.add_channel("UCa", "Mine")
        channel = {"id": "UCa", "title": "Mine", "avatar": None, "last_check": int(time.time())}
        with unittest.mock.patch.object(self.app.api, "videos", side_effect=dashboard.ApiError(0, "offline")), \
                unittest.mock.patch("builtins.print"):
            for _ in range(5):
                self.app.checker.check_everything(channel)
        self.assertEqual(self.app.checker.sizes, {})

    def test_a_cut_off_picture_does_not_stop_anything(self):
        self.app.store.save_setting("key", "good")
        with unittest.mock.patch("urllib.request.urlopen", side_effect=http.client.IncompleteRead(b"")):
            with self.assertRaises(dashboard.ApiError):
                self.app.api.call("/x", raw=True)

    def test_it_starts_without_looking_up_names(self):
        with unittest.mock.patch("socket.getfqdn", side_effect=AssertionError("35 seconds on a Mac")):
            dashboard.LocalServer(("127.0.0.1", 0), dashboard.handler(self.app, {"127.0.0.1"})).server_close()

    def test_one_connection_serves_many_requests(self):
        line = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        for path, status in (("/", 200), ("/app.js", 200), ("/api/live", 200), ("/picture/abcdefghijk.jpg", 404), ("/api/log", 200)):
            line.request("GET", path)
            reply = line.getresponse()
            reply.read()
            self.assertEqual((reply.status, reply.getheader("Cross-Origin-Resource-Policy")), (status, "same-origin"))
        line.request("GET", "/hourly-views.csv")
        self.assertTrue(line.getresponse().read().startswith("\ufeffhour (".encode()))
        line.close()

    def test_other_sites_cannot_use_it(self):
        self.assertEqual(self.ask("/api/live", Host="evil.example")[0], 403)
        self.assertEqual(self.ask("/api/channels/remove", {"id": "UCa"}, Origin="https://evil.example")[0], 403)
        self.assertEqual(self.ask("/../dashboard.py")[0], 404)
        self.assertEqual(self.ask("/api/log?before=x")[0], 400)

    def test_unknown_channel_says_so(self):
        self.app.store.save_setting("key", "good")
        status, body = self.ask("/api/channels", {"channel": "@nobody"})
        self.assertEqual((status, json.loads(body)["error"]), (400, "Couldn't find that channel. Try its @handle or a link to it."))


if __name__ == "__main__":
    unittest.main()
