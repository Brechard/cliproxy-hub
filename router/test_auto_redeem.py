"""No test here can use a real reset: the proxy is a local fake, and any request that is not
to this machine fails the test."""
import datetime as dt
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import urlparse

import auto_redeem
import history_server
import reset_router

START = 1_800_000_000
ORG = "0a1b2c3d-0000-4000-8000-00000000abcd"
CODEX = {"name": "codex.json", "provider": "codex", "auth_index": "cx",
         "id_token": {"chatgpt_account_id": "acct"}}
CLAUDE = {"name": "claude.json", "provider": "claude", "auth_index": "cl"}
real_urlopen = urllib.request.urlopen


def local_only(request, *args, **kwargs):
    url = request if isinstance(request, str) else request.full_url
    if urlparse(url).hostname != "127.0.0.1":
        raise AssertionError("a test tried to reach " + url)
    return real_urlopen(request, *args, **kwargs)


def iso(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat().replace("+00:00", "Z")


class FakeProxy:
    """Stands in for the Management API and, behind it, for both providers."""

    def __init__(self):
        self.codex, self.grants = {}, {}  # id -> expiry; id -> [expiry, left]
        self.answers = []  # scripted (status, body) replies to claims, first one first
        self.claims, self.cooldowns, self.reads = [], [], 0
        self.list_status = 200
        self.now = START
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/v0/management/reset-quota":
                    fake.cooldowns.append(body["auth_index"])
                    status, reply = 200, {}
                else:
                    assert self.path == "/v0/management/api-call", self.path
                    status, reply = fake.provider(body)
                    status, reply = 200, {"status_code": status, "body": json.dumps(reply)}
                data = json.dumps(reply).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def provider(self, body):
        url, method = body["url"], body["method"]
        assert body["header"]["Authorization"] == "Bearer $TOKEN$"
        if method == "GET" and url == auto_redeem.CLAUDE_PROFILE_URL:
            return 200, {"organization": {"uuid": ORG}}
        if method == "GET":
            self.reads += 1
            if self.list_status != 200:
                return self.list_status, {}
            if url == auto_redeem.CODEX_CREDITS_URL:
                return 200, {"credits": [
                    {"id": i, "status": "available", "reset_type": "codex_rate_limits",
                     "expires_at": e and iso(e)} for i, e in self.codex.items()]}
            assert url == auto_redeem.CLAUDE_GRANTS_URL, url
            return 200, {"cedar_ember": {"eligible": True, "grants": [
                {"id": i, "resets_left": left, "ends_at": iso(e)}
                for i, (e, left) in self.grants.items()]}}
        data = json.loads(body["data"])
        self.claims.append((self.now - START, data))
        if self.answers:
            status, reply = self.answers.pop(0)
            if status != 200 or reply.get("code", reply.get("result")) != "reset":
                return status, reply
        if url == auto_redeem.CODEX_CREDITS_URL + "/consume":
            assert body["header"]["Chatgpt-Account-Id"] == "acct"
            self.codex.pop(data["credit_id"], None)
            return 200, {"code": "reset"}
        assert url == auto_redeem.CLAUDE_CLAIM_URL % ORG, url
        assert data["program"] == "cedar_ember"
        self.grants[data["grant_id"]][1] -= 1
        if self.grants[data["grant_id"]][1] <= 0:
            del self.grants[data["grant_id"]]
        return 200, {"result": "reset"}


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "state", "auto-redeem.json")
        self.fake = FakeProxy()
        self.addCleanup(self.fake.server.server_close)
        self.addCleanup(self.fake.server.shutdown)
        for patch in (
            mock.patch.object(reset_router, "BASE",
                              "http://127.0.0.1:%d" % self.fake.server.server_port),
            mock.patch.object(urllib.request, "urlopen", local_only),
            mock.patch.dict(os.environ, {"AUTO_REDEEM": ""}),
            mock.patch("builtins.print"),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.redeemer = self.restart()

    def restart(self):
        self.redeemer = auto_redeem.Redeemer(self.path, clock=lambda: self.fake.now)
        return self.redeemer

    def run_until(self, second, files=(CODEX, CLAUDE), step=1):
        """Tick once per simulated second up to `second` after START."""
        while self.fake.now < START + second:
            for thread in self.redeemer.tick("key", list(files)):
                thread.join()
            self.fake.now += step

    def times(self):
        return [t for t, _ in self.fake.claims]


class Schedule(Case):
    def test_uses_codex_and_claude_resets_five_minutes_before_expiry(self):
        self.fake.codex["c1"] = START + 1000
        self.fake.grants["g1"] = [START + 1000, 1]
        self.run_until(1100)
        self.assertEqual(self.times(), [700, 700])
        self.assertEqual(sorted(self.fake.cooldowns), ["cl", "cx"])
        self.assertEqual({h["result"] for h in self.redeemer.state()["history"]}, {"reset"})
        self.assertEqual(self.redeemer.state()["resets"], [])

    def test_waiting_reset_is_used_in_its_last_minute(self):
        self.fake.codex["c1"] = START + 1000
        self.run_until(10)
        self.assertTrue(self.redeemer.set_mode("cx", "c1", "wait"))
        self.restart()  # the choice survives a restart
        self.run_until(1100)
        self.assertEqual(self.times(), [940])

    def test_back_to_auto_uses_it_at_once_when_already_due(self):
        self.fake.codex["c1"] = START + 1000
        self.run_until(10)
        self.redeemer.set_mode("cx", "c1", "wait")
        self.run_until(800)
        self.redeemer.set_mode("cx", "c1", "auto")
        self.run_until(1100)
        self.assertEqual(self.times(), [800])

    def test_failure_retries_every_minute_then_every_ten_seconds_until_expiry(self):
        self.fake.codex["c1"] = START + 1000
        self.fake.answers = [(200, {"code": "nothing_to_reset"})] * 50
        self.run_until(1100)
        self.assertEqual(self.times(),
                         [700, 760, 820, 880, 940, 950, 960, 970, 980, 990])

    def test_the_time_before_expiry_can_be_changed_and_survives_a_restart(self):
        self.fake.codex["c1"] = START + 5000
        self.run_until(10)
        self.redeemer.set_lead(1800)
        self.restart()
        self.run_until(5100, step=5)
        self.assertEqual(self.times(), [3200])

    def test_one_minute_lead(self):
        self.fake.codex["c1"] = START + 1000
        self.redeemer.set_lead(60)
        self.run_until(1100)
        self.assertEqual(self.times(), [940])

    def test_shortening_the_time_stops_early_retries(self):
        self.fake.codex["c1"] = START + 1000
        self.fake.answers = [(200, {"code": "nothing_to_reset"})]
        self.run_until(710)
        self.redeemer.set_lead(120)
        self.run_until(1100)
        self.assertEqual(self.times(), [700, 880])

    def test_a_long_time_retries_slowly_at_first(self):
        self.fake.codex["c1"] = START + 2000
        self.fake.answers = [(200, {"code": "nothing_to_reset"})] * 50
        self.redeemer.set_lead(1800)
        self.run_until(1950)
        self.assertEqual(self.times(), [200, 800, 1400, 1700, 1760, 1820, 1880, 1940])

    def test_other_resets_are_untouched(self):
        self.fake.codex.update(soon=START + 1000, later=START + 90000, never=None)
        self.run_until(2000)
        self.assertEqual([d["credit_id"] for _, d in self.fake.claims], ["soon"])
        self.assertEqual([r["id"] for r in self.redeemer.state()["resets"]], ["later"])

    def test_resets_expiring_together_are_not_all_used_at_once(self):
        self.fake.codex.update(a=START + 1000, b=START + 1000)
        self.fake.grants["g"] = [START + 1000, 2]
        self.run_until(1100)
        self.assertEqual(self.times(), [700, 700, 940, 940])

    def test_a_late_start_still_uses_it(self):
        self.fake.codex["c1"] = START + 5
        self.run_until(10)
        self.assertEqual(self.times(), [0])


class Safety(Case):
    def test_reset_used_by_hand_is_not_claimed(self):
        self.fake.codex["c1"] = START + 1000
        self.run_until(10)
        self.fake.codex.clear()
        self.run_until(1100)
        self.assertEqual(self.fake.claims, [])

    def test_unreadable_list_does_not_stop_the_claim(self):
        self.fake.codex["c1"] = START + 1000
        self.run_until(10)
        self.fake.list_status = 429
        self.run_until(1100)
        self.assertEqual(self.times(), [700])

    def test_unclear_answer_repeats_the_same_request_id_even_after_a_restart(self):
        self.fake.codex["c1"] = START + 1000
        self.fake.answers = [(502, {}), (429, {}), (200, {"code": "already_redeemed"})]
        self.run_until(730)
        self.restart()
        self.run_until(1100)
        self.assertEqual(len(self.fake.claims), 3)
        self.assertEqual(len({d["redeem_request_id"] for _, d in self.fake.claims}), 1)
        self.assertEqual(self.redeemer.state()["history"][0]["result"], "already_redeemed")

    def test_clear_refusal_gets_a_new_request_id(self):
        self.fake.grants["g1"] = [START + 1000, 1]
        self.fake.answers = [(200, {"result": "not_limited"})]
        self.run_until(1100)
        self.assertEqual(self.times(), [700, 760])
        self.assertEqual(len({d["request_id"] for _, d in self.fake.claims}), 2)

    def test_nothing_is_sent_when_the_request_id_cannot_be_saved(self):
        self.fake.codex["c1"] = START + 1000
        self.run_until(10)
        with mock.patch.object(auto_redeem.os, "replace", side_effect=OSError(28, "full")):
            self.run_until(1100)
        self.assertEqual(self.fake.claims, [])

    def test_switched_off_lists_but_never_claims(self):
        self.fake.codex["c1"] = START + 1000
        with mock.patch.dict(os.environ, {"AUTO_REDEEM": "off"}):
            self.run_until(20)
            self.assertEqual(len(self.redeemer.state()["resets"]), 1)
            self.assertFalse(self.redeemer.state()["enabled"])
            self.run_until(1100)
        self.assertEqual(self.fake.claims, [])

    def test_disabled_and_unsupported_accounts_are_left_alone(self):
        self.fake.codex["c1"] = START + 400
        self.run_until(500, files=[dict(CODEX, disabled=True),
                                   {"provider": "antigravity", "auth_index": "ag"}])
        self.assertEqual((self.fake.claims, self.fake.reads), ([], 0))

    def test_providers_are_read_hourly(self):
        self.fake.codex["c1"] = START + 90000
        self.run_until(7200, files=[CODEX], step=10)
        self.assertEqual(self.fake.reads, 2)

    def test_damaged_state_file_does_not_stop_the_service(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as handle:
            handle.write("{")
        self.restart()
        self.assertTrue(os.path.exists(self.path + ".unreadable"))

    def test_guard_blocks_real_hosts(self):
        with self.assertRaises(AssertionError):
            urllib.request.urlopen("https://chatgpt.com/")


class Endpoint(Case):
    def setUp(self):
        super().setUp()
        for patch in (mock.patch.object(history_server, "management_key", lambda: "secret"),
                      mock.patch.object(auto_redeem, "_instance", self.redeemer)):
            patch.start()
            self.addCleanup(patch.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), history_server.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = "http://127.0.0.1:%d/v1/quota-history/auto-redeem" % server.server_port
        self.fake.codex["c1"] = START + 1000
        self.run_until(1)

    def call(self, body=None, token="secret"):
        request = urllib.request.Request(
            self.url, data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": "Bearer " + token})
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.load(error)

    def test_lists_and_sets_the_mode(self):
        status, body = self.call()
        self.assertEqual((status, body["resets"][0]["mode"]), (200, "auto"))
        self.assertEqual(body["resets"][0]["next_try_at"], START + 700)
        status, body = self.call({"auth_index": "cx", "id": "c1", "mode": "wait"})
        self.assertEqual((status, body["resets"][0]["mode"]), (200, "wait"))
        self.assertEqual(body["resets"][0]["next_try_at"], START + 940)

    def test_sets_the_time_before_expiry(self):
        status, body = self.call({"lead_minutes": 12})
        self.assertEqual((status, body["lead_seconds"]), (200, 720))
        self.assertEqual(body["resets"][0]["next_try_at"], START + 280)
        for bad in (0, 1441, 2.5, "5", True, None):
            self.assertEqual(self.call({"lead_minutes": bad})[0], 400)
        self.assertEqual(self.redeemer.state()["lead_seconds"], 720)

    def test_refuses_bad_requests(self):
        self.assertEqual(self.call(token="wrong")[0], 401)
        self.assertEqual(self.call({"auth_index": "cx", "id": "c1", "mode": "wait"}, "wrong")[0], 401)
        self.assertEqual(self.call({"auth_index": "cx", "id": "nope", "mode": "wait"})[0], 404)
        self.assertEqual(self.call({"auth_index": "cx", "id": "c1", "mode": "never"})[0], 400)
        self.assertEqual(self.call([1])[0], 400)
        self.assertEqual(self.redeemer.state()["resets"][0]["mode"], "auto")


if __name__ == "__main__":
    unittest.main()
