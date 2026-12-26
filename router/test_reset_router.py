import datetime as dt
import unittest
from unittest import mock

import reset_router
from reset_router import desired_priorities

NOW = dt.datetime(2026, 11, 6, 12, tzinfo=dt.timezone.utc)


def account(name, weekly=None, weekly_reset=None, five=None, five_reset=None):
    def iso(hours):
        return None if hours is None else (NOW + dt.timedelta(hours=hours)).isoformat()
    return {"name": name, "usage": {
        "seven_day": {"utilization": weekly, "resets_at": iso(weekly_reset)},
        "five_hour": {"utilization": five, "resets_at": iso(five_reset)},
    }}


class DesiredPriorities(unittest.TestCase):
    def test_soonest_weekly_reset_ranks_first(self):
        result = desired_priorities([
            account("late", weekly=10, weekly_reset=96),
            account("soon", weekly=70, weekly_reset=8),
        ], NOW)
        self.assertGreater(result["soon"], result["late"])

    def test_exhausted_account_drops_below_usable_ones(self):
        result = desired_priorities([
            account("weekly-out", weekly=100, weekly_reset=2),
            account("five-out", weekly=20, weekly_reset=3, five=100, five_reset=1),
            account("ok", weekly=50, weekly_reset=90),
        ], NOW)
        self.assertEqual(result, {"weekly-out": 0, "five-out": 0, "ok": 10})

    def test_window_that_already_reset_counts_as_usable(self):
        result = desired_priorities([
            account("stale", weekly=100, weekly_reset=-1),
            account("other", weekly=10, weekly_reset=40),
        ], NOW)
        self.assertGreater(result["other"], result["stale"])
        self.assertGreater(result["stale"], 0)

    def test_unknown_weekly_reset_ranks_after_known_ones(self):
        result = desired_priorities([
            account("unknown"),
            account("known", weekly=5, weekly_reset=150),
        ], NOW)
        self.assertGreater(result["known"], result["unknown"])


class RunOnce(unittest.TestCase):
    FILES = [
        {"name": "A.json", "provider": "claude", "auth_index": 1, "priority": 10},
        {"name": "B.json", "provider": "claude", "auth_index": 2, "priority": 20},
        {"name": "codex-x.json", "provider": "codex", "auth_index": 3, "priority": 20,
         "id_token": {"chatgpt_account_id": "acct"}},
        {"name": "codex-off.json", "provider": "codex", "auth_index": 4, "disabled": True},
    ]

    def run_with(self, codex_status=200):
        calls, recorded = [], []

        def management(key, method, path, body=None):
            calls.append((method, path, body))
            if path == "auth-files":
                return {"files": self.FILES}
            if path == "api-call" and "chatgpt.com" in body["url"]:
                return {"status_code": codex_status, "body": {"rate_limit": {}}}
            if path == "api-call":
                reset = (NOW + dt.timedelta(hours=8 if body["auth_index"] == 1 else 90)).isoformat()
                return {"status_code": 200, "body": {
                    "seven_day": {"utilization": 10, "resets_at": reset}}}
            return {}

        import quota_history
        import quota_recoveries
        with mock.patch.object(reset_router, "management", management), \
                mock.patch("builtins.open", mock.mock_open(read_data="key")), \
                mock.patch.object(quota_recoveries, "record"), \
                mock.patch.object(quota_history, "record",
                                  lambda accounts, now, priorities: recorded.append(
                                      (accounts, priorities))):
            status = reset_router.run_once()
        return status, calls, recorded

    def test_routes_claude_and_records_codex_without_changing_its_priority(self):
        status, calls, recorded = self.run_with()
        self.assertEqual(status, 0)
        patches = [c[2] for c in calls if c[0] == "PATCH"]
        self.assertEqual(patches, [{"name": "A.json", "priority": 20},
                                   {"name": "B.json", "priority": 10}])
        codex_reads = [c[2] for c in calls if c[1] == "api-call" and "chatgpt" in c[2]["url"]]
        self.assertEqual(len(codex_reads), 1)
        self.assertEqual(codex_reads[0]["header"]["Chatgpt-Account-Id"], "acct")
        accounts, priorities = recorded[0]
        self.assertEqual([(a["name"], a["provider"]) for a in accounts],
                         [("A.json", "claude"), ("B.json", "claude"), ("codex-x.json", "codex")])
        self.assertEqual(priorities["codex-x.json"], 20)

    def test_codex_failure_does_not_block_claude_routing(self):
        status, calls, recorded = self.run_with(codex_status=401)
        self.assertEqual(status, 0)
        self.assertEqual(len([c for c in calls if c[0] == "PATCH"]), 2)
        self.assertEqual([a["provider"] for a in recorded[0][0]], ["claude", "claude"])


def cooldown(reason="credential_quota"):
    return {"scope": "credential", "reason": reason, "retry_at": "2026-11-07T11:00:00Z"}


def codex_usage(allowed, percent):
    return {"rate_limit": {"allowed": allowed, "limit_reached": not allowed,
                           "primary_window": {"used_percent": percent}}}


class StaleCooldowns(unittest.TestCase):
    """run_once against a stateful fake proxy: reset-quota clears what auth-files reports."""

    def setUp(self):
        self.cooldowns = {"cl": [], "cx": [cooldown()], "cy": []}
        self.usage = {"cl": account("", weekly=10)["usage"],
                      "cx": codex_usage(True, 1), "cy": codex_usage(True, 1)}
        self.usage_status = 200
        self.reads, self.resets, self.reset_error = [], [], None
        import quota_history
        import quota_recoveries
        for patch in (mock.patch.object(reset_router, "management", self.management),
                      mock.patch("builtins.open", mock.mock_open(read_data="key")),
                      mock.patch.object(quota_history, "record"),
                      mock.patch.object(quota_recoveries, "record")):
            patch.start()
            self.addCleanup(patch.stop)

    def management(self, key, method, path, body=None):
        if path == "auth-files":
            return {"files": [
                {"name": index + ".json", "auth_index": index, "priority": 10,
                 "provider": "claude" if index == "cl" else "codex",
                 "cooldowns": list(self.cooldowns[index])} for index in self.cooldowns]}
        if path == "api-call":
            self.reads.append(body["auth_index"])
            return {"status_code": self.usage_status, "body": self.usage[body["auth_index"]]}
        if method == "PATCH":
            return {}
        self.assertEqual((method, path), ("POST", "reset-quota"))
        self.resets.append(body["auth_index"])
        if self.reset_error:
            raise self.reset_error
        self.cooldowns[body["auth_index"]] = []
        return {"status": "ok"}

    def test_lifted_once_when_quota_is_back(self):
        reset_router.run_once()
        reset_router.run_once()
        self.assertEqual(self.resets, ["cx"])

    def test_exhausted_account_stays_blocked(self):
        self.usage["cx"] = codex_usage(False, 100)
        self.cooldowns["cl"] = [cooldown()]
        self.usage["cl"] = {"seven_day": {"utilization": 100, "resets_at": "2999-01-01T00:00:00Z"}}
        reset_router.run_once()
        self.assertEqual(self.resets, [])
        self.assertEqual(self.cooldowns["cx"], [cooldown()])

    def test_lifted_after_an_exhausted_account_refills(self):
        self.usage["cx"] = codex_usage(False, 100)
        reset_router.run_once()
        self.assertEqual(self.resets, [])
        self.usage["cx"] = codex_usage(True, 0)
        reset_router.run_once()
        self.assertEqual(self.resets, ["cx"])

    def test_unclear_or_failed_reading_keeps_the_block(self):
        self.usage["cx"] = {"rate_limit": {}}
        reset_router.run_once()
        self.usage["cx"], self.usage_status = codex_usage(True, 0), 500
        reset_router.run_once()
        self.assertEqual(self.resets, [])

    def test_other_cooldowns_are_left_alone(self):
        self.cooldowns["cx"] = [cooldown("quota"), cooldown("unauthorized")]
        reset_router.run_once()
        self.assertEqual(self.resets, [])

    def test_claude_account_is_lifted_too(self):
        self.cooldowns["cl"] = [cooldown()]
        reset_router.run_once()
        self.assertEqual(sorted(self.resets), ["cl", "cx"])

    def test_failed_lift_does_not_stop_the_others(self):
        self.cooldowns["cy"], self.reset_error = [cooldown()], RuntimeError("down")
        self.assertEqual(reset_router.run_once(), 0)
        self.assertEqual(self.resets, ["cx", "cy"])

    def test_usage_is_read_once_per_five_minutes(self):
        import history_server

        class Stop(Exception):
            pass

        self.usage["cx"] = codex_usage(False, 100)
        clock, read_at = [0], []

        def sleep(seconds):
            clock[0] += seconds
            if clock[0] >= 1500:
                raise Stop

        def run():
            before = self.reads.count("cx")
            reset_router.run_once()
            read_at.extend([clock[0]] * (self.reads.count("cx") - before))

        with mock.patch.object(history_server.time, "sleep", sleep), self.assertRaises(Stop):
            history_server.loop(run)
        self.assertEqual(read_at, [0, 300, 600, 900, 1200])


if __name__ == "__main__":
    unittest.main()
