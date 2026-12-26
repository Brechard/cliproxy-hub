"""The recovery signal: readings in, events out, and the real router against a fake proxy."""
import contextlib
import datetime as dt
import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

import history_server
import quota_recoveries as qr
from fake_proxy import KEY, FakeProxy, start_router

START = dt.datetime(2026, 12, 26, 9, tzinfo=dt.timezone.utc)
HOUR = 3600


def codex(five=0, weekly=0, five_reset=1, weekly_reset=100, name="codex-me@example.test.json",
          extra=None):
    """Resets are in hours from START."""
    def window(percent, seconds, reset):
        return {"used_percent": percent, "limit_window_seconds": seconds,
                "reset_at": START.timestamp() + reset * HOUR}

    def limit(*windows):
        spent = any(w["used_percent"] >= 100 for w in windows)
        return {"allowed": not spent, "limit_reached": spent,
                "primary_window": windows[0], "secondary_window": (windows + (None,))[1]}

    usage = {"rate_limit": limit(window(five, 5 * HOUR, five_reset),
                                 window(weekly, 168 * HOUR, weekly_reset))}
    if extra is not None:
        usage["additional_rate_limits"] = [{
            "limit_name": "Spark", "rate_limit": limit(window(extra, 5 * HOUR, five_reset))}]
    return {"name": name, "provider": "codex", "usage": usage}


class Signal(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "state", "recoveries.json")

    def read(self, minute, *accounts, blocked=(), lifted=(), enabled=None):
        """One router run at START + minute. Returns the public view right after it."""
        now = START + dt.timedelta(minutes=minute)
        names = {a["name"] for a in accounts} if enabled is None else enabled
        with mock.patch.object(qr, "utc_now", lambda: now + dt.timedelta(seconds=3)):
            qr.record(accounts, now, names, set(blocked), set(lifted), self.path)
            return qr.view(path=self.path)

    def test_early_refill_is_signalled_once(self):
        self.assertFalse(self.read(0, codex(weekly=100))["pools"]["codex"]["usable"])
        view = self.read(5, codex(weekly=0, weekly_reset=168))
        self.assertTrue(view["pools"]["codex"]["usable"])
        event, = view["events"]
        self.assertEqual((event["provider"], event["scope"], event["kind"]),
                         ("codex", None, "early"))
        window, = event["windows"]
        self.assertEqual((window["window"], window["percent_before"], window["percent"]),
                         ("Weekly", 100, 0))
        self.assertEqual(window["announced_reset_at"], "2026-12-30T13:00:00+00:00")
        self.assertEqual(self.read(10, codex(weekly=1, weekly_reset=168))["events"], [event])

    def test_normal_reset_is_signalled_as_scheduled(self):
        self.read(55, codex(five=100, weekly=32))
        event, = self.read(61, codex(five=0, weekly=32, five_reset=6))["events"]
        self.assertEqual(event["kind"], "scheduled")
        self.assertEqual([w["window"] for w in event["windows"]], ["5-hour"])

    def test_exhausted_account_gives_no_event(self):
        for minute in (0, 5, 10):
            view = self.read(minute, codex(weekly=100))
        self.assertEqual(view["events"], [])
        self.assertFalse(view["pools"]["codex"]["usable"])

    def test_partial_refill_waits_for_the_other_window(self):
        self.read(0, codex(five=100, weekly=100))
        view = self.read(5, codex(five=100, weekly=0))
        self.assertEqual(view["events"], [])
        account, = view["pools"]["codex"]["accounts"]
        self.assertEqual({w["window"]: w["percent"] for w in account["windows"]},
                         {"5-hour": 100, "Weekly": 0})
        event, = self.read(62, codex(five=0, weekly=0, five_reset=6))["events"]
        self.assertEqual({w["window"]: w["kind"] for w in event["windows"]},
                         {"5-hour": "scheduled", "Weekly": "early"})

    def test_refill_to_less_than_full_quota_counts(self):
        self.read(0, codex(weekly=100))
        self.assertEqual(len(self.read(5, codex(weekly=60))["events"]), 1)

    def test_running_out_again_gives_a_new_event_next_time(self):
        self.read(0, codex(weekly=100))
        first = self.read(5, codex(weekly=0))["events"]
        view = self.read(10, codex(weekly=100))
        self.assertEqual(view["events"], first)
        self.assertFalse(view["pools"]["codex"]["usable"])
        events = self.read(15, codex(weekly=0))["events"]
        self.assertEqual(events[0], first[0])
        self.assertEqual(len({e["id"] for e in events}), 2)

    def test_refill_between_two_readings_that_never_showed_100(self):
        self.read(0, codex(weekly=96))
        self.assertEqual(len(self.read(5, codex(weekly=0))["events"]), 1)

    def test_small_drop_is_not_a_refill(self):
        self.read(0, codex(weekly=50))
        self.assertEqual(self.read(5, codex(weekly=49))["events"], [])

    def test_no_event_while_the_proxy_still_blocks_the_account(self):
        name = codex()["name"]
        self.read(0, codex(weekly=100), blocked=[name])
        view = self.read(5, codex(weekly=0), blocked=[name])
        self.assertEqual(view["events"], [])
        self.assertFalse(view["pools"]["codex"]["usable"])
        self.assertEqual(len(self.read(10, codex(weekly=0), lifted=[name])["events"]), 1)

    def test_lifted_block_counts_on_the_first_run(self):
        self.assertEqual(self.read(0, codex())["events"], [])
        os.unlink(self.path)
        self.assertEqual(len(self.read(5, codex(), lifted=[codex()["name"]])["events"]), 1)

    def test_accounts_are_told_apart(self):
        view = self.read(0, codex(weekly=100, name="a.json"), codex(five=100, name="b.json"))
        self.assertFalse(view["pools"]["codex"]["usable"])
        view = self.read(61, codex(weekly=100, name="a.json"), codex(name="b.json"))
        self.assertTrue(view["pools"]["codex"]["usable"])
        event, = view["events"]
        usable = {a["account"]: a["usable"] for a in view["pools"]["codex"]["accounts"]}
        self.assertEqual(sorted(usable.values()), [False, True])
        self.assertTrue(usable[event["account"]])

    def test_a_models_own_limit_has_its_own_scope(self):
        view = self.read(0, codex(extra=100))
        self.assertTrue(view["pools"]["codex"]["usable"])
        event, = self.read(5, codex(extra=0))["events"]
        self.assertEqual(event["scope"], "Spark")

    def test_claude_pool(self):
        def claude(weekly):
            return {"name": "c.json", "provider": "claude", "usage": {"seven_day": {
                "utilization": weekly, "resets_at": "2026-12-30T00:00:00Z"}}}
        self.assertFalse(self.read(0, claude(100))["pools"]["claude"]["usable"])
        event, = self.read(5, claude(0))["events"]
        self.assertEqual((event["provider"], event["kind"]), ("claude", "early"))

    def test_unclear_reading_changes_nothing(self):
        self.read(0, codex(weekly=100))
        unclear = dict(codex(), usage={"rate_limit": {}})
        view = self.read(5, unclear)
        self.assertEqual(view["events"], [])
        self.assertFalse(view["pools"]["codex"]["usable"])
        self.assertEqual(len(self.read(10, codex())["events"]), 1)

    def test_old_reading_and_disabled_account_do_not_count(self):
        name = codex()["name"]
        self.read(0, codex())
        self.assertIsNone(self.read(20, enabled={name})["pools"]["codex"]["usable"])
        self.assertEqual(self.read(25, enabled=set())["pools"], {})

    def test_failed_save_is_made_up_for_on_the_next_run(self):
        self.read(0, codex(weekly=100))
        with mock.patch.object(qr.os, "replace", side_effect=OSError), \
                self.assertRaises(OSError):
            self.read(5, codex(weekly=0))
        self.assertEqual(os.listdir(os.path.dirname(self.path)), ["recoveries.json"])
        self.assertEqual(len(self.read(10, codex(weekly=0))["events"]), 1)

    def test_unreadable_state_starts_over(self):
        os.makedirs(os.path.dirname(self.path))
        for text in ("{", "[]", "{}"):
            with open(self.path, "w") as handle:
                handle.write(text)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(self.read(0, codex())["events"], [])

    def test_old_events_are_dropped(self):
        self.read(0, codex(weekly=100))
        self.read(5, codex(weekly=0))
        self.assertEqual(self.read(5 + 15 * 24 * 60, codex(weekly=0))["events"], [])

    def test_no_account_details_in_the_view(self):
        self.read(0, codex(weekly=100))
        self.assertNotIn("example.test", json.dumps(self.read(5, codex(weekly=0))))


class Server(unittest.TestCase):
    def test_needs_the_management_key(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patch in (mock.patch.object(qr, "STATE_FILE", os.path.join(tmp.name, "r.json")),
                      mock.patch.object(history_server, "management_key", lambda: "secret")):
            patch.start()
            self.addCleanup(patch.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), history_server.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = "http://127.0.0.1:%d/v1/quota-history/recoveries" % server.server_port

        def get(key):
            request = urllib.request.Request(url, headers={"Authorization": "Bearer " + key})
            with urllib.request.urlopen(request) as response:
                return json.load(response)

        body = get("secret")
        self.assertEqual((body["version"], body["pools"], body["events"]), (1, {}, []))
        with self.assertRaises(urllib.error.HTTPError) as caught:
            get("wrong")
        self.assertEqual(caught.exception.code, 401)
        caught.exception.close()


class EndToEnd(unittest.TestCase):
    """The router process, restarted while the quota comes back."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self.port = free.getsockname()[1]
        self.fake = FakeProxy(router_port=self.port)
        self.addCleanup(self.fake.close)
        self.router = None
        self.addCleanup(self.stop)

    def start(self):
        self.router = start_router(self.home, self.fake.port, self.port, 0.2)

    def stop(self):
        if self.router:
            self.router.terminate()
            self.router.wait()
            self.router = None

    def call(self, path):
        request = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.fake.port, path),
            data=b"{}" if path == "/v1/responses" else None,
            headers={"Authorization": "Bearer " + KEY})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read()

    def wait(self, wanted):
        deadline = time.time() + 20
        while time.time() < deadline:
            status, body = self.call("/v1/quota-history/recoveries")
            if status == 200 and wanted(json.loads(body)):
                return json.loads(body)
            time.sleep(0.05)
        self.fail("the router did not get there")

    def test_refill_while_the_router_is_down(self):
        self.fake.set("a", weekly=100)
        self.fake.set("b", five_hour=100)
        self.assertEqual(self.call("/v1/responses")[0], 429)
        self.start()
        view = self.wait(lambda v: v["pools"].get("codex", {}).get("usable") is False)
        self.assertEqual(view["events"], [])
        self.stop()
        self.fake.set("a", weekly=0)
        # The proxy itself does not notice the refill.
        self.assertEqual(self.call("/v1/responses")[0], 429)
        self.start()
        event, = self.wait(lambda v: v["events"])["events"]
        self.assertEqual(event["kind"], "early")
        self.assertEqual(self.call("/v1/responses")[0], 200)
        self.stop()
        reads = self.fake.accounts["a"]["reads"]
        self.start()
        self.wait(lambda v: self.fake.accounts["a"]["reads"] > reads + 1)
        self.assertEqual(self.wait(lambda v: True)["events"], [event])


if __name__ == "__main__":
    unittest.main()
