"""python3 -m unittest: the counting rules, and the whole program against a stand-in for the API."""
import io
import json
import re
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
        self.store.db.close()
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

    def test_picked_dates_show_only_those_hours(self):
        self.check(T0, video(5000), video(100, "v2"))
        for n in range(1, 60):
            self.check(T0 + n * HOUR, video(5000 + n), video(100 + 2 * n, "v2"))
        views = dashboard.Views(self.store, dashboard.Checker(self.store, None))
        with unittest.mock.patch("time.time", return_value=T0 + 59 * HOUR):
            live = views.live(None, 48, T0 + 10 * HOUR, T0 + 34 * HOUR)
            self.assertEqual((live["range"], len(live["hours"])), (72, 24))
            self.assertEqual([(v["id"], v["gained"]) for v in live["videos"]], [("v2", 48), ("v1", 24)])
            self.assertEqual(live["h24"], 72)
            # An end after now stops at this hour.
            self.assertEqual(views.live(None, 48, T0 + 50 * HOUR, T0 + 99 * HOUR)["hours"][-1]["hour"], T0 + 59 * HOUR)
            self.assertEqual(views.live(None, 48)["range"], None)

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
        if self.path == "/api/my-channels":
            return self.answer({"channels": [{"channel_id": "UCa", "name": "=Mine", "avatar_url": None, "subscriber_count": 5}]})
        if self.path.endswith("/about"):
            return self.answer({"channel": {"title": "=Mine", "avatar_url": "https://x/y.jpg", "subscriber_count": {"raw": 7}}})
        tab = re.search(r"/(videos|shorts)\?", self.path)[1]
        rows = [{"video_id": tab, "title": tab, "published_at": "2026-01-01T00:00:00Z", "view_count": StandIn.views},
                {"video_id": "rounded", "title": "no date", "view_count": 1_200_000}]
        self.answer({tab: rows})

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.answer({"success": False, "error": "Channel not found"}, 404)

    def log_message(self, *args):
        pass


class WholeProgram(unittest.TestCase):
    def setUp(self):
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
        self.app.store.db.close()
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
        self.app.store.run("UPDATE channels SET last_check = last_check - 600")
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
        self.assertEqual(len(StandIn.seen), 2)  # one check: its videos and its Shorts
        self.assertEqual(self.app.store.rows("SELECT error FROM channels")[0]["error"], "Invalid or inactive API key")

    def test_a_channel_without_shorts_is_not_asked_for_them(self):
        self.app.store.save_setting("key", "good")
        self.app.store.add_channel("UCa", "Mine")
        self.app.store.record("UCa", [video(5)], int(time.time()), True)
        StandIn.seen.clear()
        self.app.checker.check(self.app.store.rows("SELECT * FROM channels")[0])
        self.assertEqual(StandIn.seen, ["/api/channels/UCa/videos?limit=30&counts_only=1"])

    def test_a_huge_channel_stays_live_and_tries_a_shorter_list(self):
        self.app.store.save_setting("key", "good")
        self.app.store.add_channel("UCa", "Mine")
        self.app.checker.check(self.app.store.rows("SELECT * FROM channels")[0])
        channel = self.app.store.rows("SELECT * FROM channels")[0]
        asked = []

        def slow(channel_id, limit):
            asked.append(limit)
            raise dashboard.ApiError(504, "too slow")
        with unittest.mock.patch.object(self.app.api, "videos", slow):
            for _ in range(4):
                self.app.checker.check_everything(channel)
        self.assertEqual(asked, [5000, 1000, 200, 200])
        self.assertIsNone(self.app.store.rows("SELECT error FROM channels")[0]["error"])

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
            self.app.checker.get_pictures("UCa")
            self.app.checker.get_pictures("UCa")
        self.assertEqual(asked, [("/api/channels/UCa/avatar", None),
                                 ("/api/youtube-scraper/thumbnails", {"video_ids": [vid], "size": "small"})])
        self.assertEqual(self.ask(f"/picture/{vid}.jpg"), (200, "thumb"))
        self.assertEqual(sorted(p.name for p in self.app.store.pictures.iterdir()), ["UCa.jpg", f"{vid}.jpg"])
        self.assertEqual(self.ask("/picture/..%2F..%2Fdashboard.jpg")[0], 404)
        for name in ("index.html", "style.css", "app.js"):
            text = (dashboard.WEB / name).read_text(encoding="utf-8")
            self.assertEqual(re.findall(r"(?:src|url|fetch|import)\W{1,3}https?://", text), [], name)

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
