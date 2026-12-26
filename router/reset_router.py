#!/usr/bin/python3
"""Soonest-reset-first routing for a local CLIProxyAPI Claude pool, plus Codex usage history.

Every run reads each pooled Claude account's 5-hour and weekly usage through the
proxy's management API and sets credential priorities so new sessions go to the
usable account whose weekly window resets soonest. Quota left at a reset is lost.
Running sessions keep their account (session affinity outranks priority).
Codex priorities stay as set; those accounts are read for the history chart and for cooldowns.

The proxy blocks an account until the reset time in its last "limit reached" answer, even when
the provider refills the quota earlier. The same readings lift such a cooldown early.

Talks only to the management API on 127.0.0.1. Routing itself never redeems or spends anything.
With --serve it runs every 5 minutes, serves the recorded quota history to the management
panel (see history_server.py) and uses banked resets before they expire (see auto_redeem.py);
without it, it runs once.
"""
import datetime as dt
import json
import os
import re
import sys
import urllib.request

BASE = os.environ.get("CLIPROXY_URL", "http://127.0.0.1:8317")
KEY_FILE = os.path.expanduser("~/.cli-proxy-api/management-key.txt")
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
# The usage endpoint answers 429 without a Claude Code user agent.
USAGE_HEADERS = {
    "Authorization": "Bearer $TOKEN$",
    "anthropic-beta": "oauth-2025-04-20",
    "User-Agent": "claude-code/2.1.318",
}
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CODEX_USAGE_HEADERS = {
    "Authorization": "Bearer $TOKEN$",
    "Content-Type": "application/json",
    "User-Agent": "codex-tui",
}


def parse_time(value):
    if not value:
        return None
    # Python 3.9's fromisoformat accepts only 3- or 6-digit fractions.
    value = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], value)
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def window(usage, name):
    entry = usage.get(name) or {}
    return entry.get("utilization"), parse_time(entry.get("resets_at"))


def claude_exhausted(usage, now):
    for name in ("seven_day", "five_hour"):
        used, reset = window(usage, name)
        if used is not None and used >= 100 and (reset is None or reset > now):
            return True
    return False


def desired_priorities(accounts, now):
    """accounts: [{name, usage}] with usage from /api/oauth/usage.

    Usable accounts rank by soonest weekly reset; an account with no known weekly
    reset ranks after those with one. Exhausted accounts get 0. Higher wins.
    """
    usable, exhausted = [], []
    for account in accounts:
        _, weekly_reset = window(account["usage"], "seven_day")
        if claude_exhausted(account["usage"], now):
            exhausted.append(account["name"])
        else:
            usable.append((weekly_reset is None or weekly_reset <= now,
                           weekly_reset or now, account["name"]))
    usable.sort()
    result = {name: 0 for name in exhausted}
    for index, (_, _, name) in enumerate(usable):
        result[name] = 10 * (len(usable) - index)
    return result


def management(key, method, path, body=None, timeout=30):
    request = urllib.request.Request(
        BASE + "/v0/management/" + path,
        data=None if body is None else json.dumps(body).encode(),
        method=method,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def read_usage(key, auth_index):
    response = management(key, "POST", "api-call", {
        "auth_index": auth_index, "method": "GET", "url": USAGE_URL, "header": USAGE_HEADERS,
    })
    if not 200 <= response.get("status_code", 0) < 300:
        raise RuntimeError("usage read returned HTTP %s" % response.get("status_code"))
    body = response.get("body")
    return json.loads(body) if isinstance(body, str) else body


def read_codex_usage(key, entry):
    """Codex usage for one ChatGPT login. Read-only: never touches reset credits."""
    id_token = entry.get("id_token") if isinstance(entry.get("id_token"), dict) else {}
    header = dict(CODEX_USAGE_HEADERS)
    if id_token.get("chatgpt_account_id"):
        header["Chatgpt-Account-Id"] = id_token["chatgpt_account_id"]
    response = management(key, "POST", "api-call", {
        "auth_index": entry["auth_index"], "method": "GET", "url": CODEX_USAGE_URL, "header": header,
    })
    if not 200 <= response.get("status_code", 0) < 300:
        raise RuntimeError("usage read returned HTTP %s" % response.get("status_code"))
    body = response.get("body")
    return json.loads(body) if isinstance(body, str) else body


def route_claude(key, files, now, dry_run):
    """Set Claude priorities. Returns (accounts read, priorities set or None)."""
    accounts = []
    for entry in files:
        try:
            accounts.append({"name": entry["name"], "provider": "claude",
                             "usage": read_usage(key, entry["auth_index"])})
        except Exception as error:
            # Ranking on partial data could route away from the right account.
            print("%s: %s; leaving priorities unchanged" % (entry["name"], error))
            return accounts, None
    desired = desired_priorities(accounts, now)
    for entry in files:
        current = entry.get("priority") or 0
        target = desired[entry["name"]]
        usage = next(a["usage"] for a in accounts if a["name"] == entry["name"])
        weekly_used, weekly_reset = window(usage, "seven_day")
        five_used, _ = window(usage, "five_hour")
        if target != current or dry_run or sys.stdout.isatty():
            print("%s %s: weekly %s%% resets %s, 5h %s%%, priority %s -> %s" % (
                now.isoformat(timespec="seconds"), entry["name"], weekly_used, weekly_reset,
                five_used, current, target))
        if target != current and not dry_run:
            management(key, "PATCH", "auth-files/fields", {"name": entry["name"], "priority": target})
    return accounts, desired


def read_codex(key, files):
    """Codex accounts are recorded for the chart only; their priorities are left alone."""
    accounts = []
    for entry in files:
        try:
            accounts.append({"name": entry["name"], "provider": "codex",
                             "usage": read_codex_usage(key, entry)})
        except Exception as error:
            print("%s: %s; not recorded this run" % (entry["name"], error))
    return accounts


def quota_available(account, now):
    """True only when the reading clearly says so; a cooldown stays on an unclear one."""
    usage = account["usage"]
    if account["provider"] == "codex":
        limit = usage.get("rate_limit") or {}
        return limit.get("allowed") is True and limit.get("limit_reached") is False
    return window(usage, "seven_day")[0] is not None and not claude_exhausted(usage, now)


def lift_stale_cooldowns(key, files, accounts, now):
    """Clear quota cooldowns the proxy still holds for accounts that have quota again.

    files must be listed before the usage in accounts was read, so that a reading is
    never older than the cooldown it lifts. Only the account-wide "limit reached"
    cooldown counts: short rate limits and other errors are left to run out.
    Returns the names (still blocked, lifted).
    """
    read = {account["name"]: account for account in accounts}
    blocked, lifted = set(), set()
    for entry in files:
        account = read.get(entry["name"])
        held = [c for c in entry.get("cooldowns") or [] if c.get("reason") == "credential_quota"]
        if not held:
            continue
        blocked.add(entry["name"])
        if account is None:
            continue
        try:
            if not quota_available(account, now):
                continue
            management(key, "POST", "reset-quota", {"auth_index": entry["auth_index"]})
            blocked.discard(entry["name"])
            lifted.add(entry["name"])
            print("%s %s: quota is available again, cooldown until %s lifted" % (
                now.isoformat(timespec="seconds"), entry["name"], held[0].get("retry_at")))
        except Exception as error:
            print("%s: cooldown not lifted: %s" % (entry["name"], error))
    return blocked, lifted


def run_once(dry_run=False):
    with open(KEY_FILE) as handle:
        key = handle.read().strip()
    now = dt.datetime.now(dt.timezone.utc)
    files = [f for f in management(key, "GET", "auth-files")["files"] if not f.get("disabled")]
    claude, desired = route_claude(
        key, [f for f in files if f.get("provider") == "claude"], now, dry_run)
    if dry_run:
        return 0 if desired is not None else 1
    try:
        codex = read_codex(key, [f for f in files if f.get("provider") == "codex"])
    except Exception as error:
        print("codex usage: %s" % error)
        codex = []
    blocked, lifted = lift_stale_cooldowns(key, files, claude + codex, now)
    try:
        import quota_recoveries
        quota_recoveries.record(
            claude + codex, now, {f["name"] for f in files}, blocked, lifted)
    except Exception as error:
        # Clients then wait for the announced reset; routing must go on.
        print("quota recoveries: %s" % error)
    priorities = dict(desired or {})
    priorities.update({f["name"]: f.get("priority") for f in files if f.get("provider") == "codex"})
    try:
        import quota_history
        quota_history.record(claude + codex, now, priorities)
    except Exception as error:
        # History is a view; it must never block routing.
        print("quota history: %s" % error)
    return 0 if desired is not None else 1


def main():
    if "--serve" in sys.argv:
        import history_server
        return history_server.serve(run_once)
    return run_once("--dry-run" in sys.argv)


if __name__ == "__main__":
    sys.exit(main())
