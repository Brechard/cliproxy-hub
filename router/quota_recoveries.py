"""Tells clients of the proxy when a blocked account has quota again, so they can resume work.

Fed by the router's own 5-minute readings: it sends nothing to the providers. An event means
the account is usable and the proxy no longer holds a quota cooldown for it, whether the
provider refilled it early or its window reset on time. GET /v1/quota-history/recoveries
(history_server.py) serves view().

Accounts appear under an opaque alias: file names carry email addresses. All state is in one
file, written in one step, so a restart neither loses nor repeats an event.
"""
import datetime as dt
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import uuid

import quota_history
import reset_router

STATE_FILE = os.path.expanduser(os.environ.get(
    "QUOTA_RECOVERIES_FILE", "~/.local/share/cliproxy-reset-router/recoveries.json"))
INTERVAL = 300
KEEP = dt.timedelta(days=14)
MAX_EVENTS = 200
STALE = dt.timedelta(minutes=15)  # three missed readings: the last one no longer counts
FULL = 100
# An account can run out and be refilled between two readings, so a clear drop counts too.
# Smaller ones are rounding.
DROP = 10
ON_TIME = dt.timedelta(minutes=1)


def utc_now():
    return dt.datetime.now(dt.timezone.utc)


def split(limits):
    """Group normalized limits by scope: {None or model/feature name: {window: limit}}."""
    scopes = {None: {}}
    for limit in limits:
        window, _, scope = limit["label"].partition(" · ")
        scopes.setdefault(scope or None, {})[window] = {
            "percent": limit["percent"], "resets_at": limit["resets_at"]}
    return scopes


def codex_usable(rate_limit):
    allowed = (rate_limit or {}).get("allowed")
    reached = (rate_limit or {}).get("limit_reached")
    if allowed is False or reached is True:
        return False
    return True if allowed is True and reached is False else None


def readings(account, now):
    """[(scope, usable, windows)]; usable is None when the reading does not say."""
    usage = account["usage"]
    if account["provider"] == "codex":
        scopes = split(quota_history.codex_limits(usage))
        verdicts = {None: codex_usable(usage.get("rate_limit"))}
        for extra in usage.get("additional_rate_limits") or []:
            if isinstance(extra, dict):
                verdicts[extra.get("limit_name") or extra.get("metered_feature")] = codex_usable(
                    extra.get("rate_limit"))
    else:
        scopes = split(quota_history.limits(usage))
        verdicts = {scope: all((w["percent"] or 0) < FULL for w in windows.values())
                    for scope, windows in scopes.items()}
        verdicts[None] = (False if reset_router.claude_exhausted(usage, now)
                          else reset_router.quota_available(account, now) or None)
    general = verdicts[None]
    out = [(None, general, scopes[None])]
    for scope, windows in scopes.items():
        if scope is not None:
            # A model's own limit is no use while the account's general one is spent.
            out.append((scope, verdicts.get(scope) if general else general, windows))
    return out


def recovered_windows(before, windows, now):
    """{window: change} for the windows with clearly more quota than at the last reading."""
    out = {}
    for name, window in windows.items():
        old = before.get(name) or {}
        used, was = window["percent"], old.get("percent")
        if used is None or was is None:
            continue
        if not (was >= FULL > used or was - used >= DROP):
            continue
        announced = reset_router.parse_time(old.get("resets_at"))
        kind = "unknown" if announced is None else (
            "early" if now < announced - ON_TIME else "scheduled")
        out[name] = {"window": name, "kind": kind, "percent_before": was, "percent": used,
                     "announced_reset_at": old.get("resets_at")}
    return out


def event_kind(windows):
    kinds = {window["kind"] for window in windows}
    return next((kind for kind in ("early", "scheduled") if kind in kinds), "unknown")


def load(path=None):
    try:
        with open(path or STATE_FILE) as handle:
            state = json.load(handle)
        if isinstance(state["secret"], str) and isinstance(state["units"], dict) \
                and isinstance(state["events"], list):
            return state
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError) as error:
        print("quota recoveries: saved state not readable: %s" % type(error).__name__)
    return {"secret": secrets.token_hex(16), "units": {}, "events": []}


def save(state, path=None):
    path = path or STATE_FILE
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=folder)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(state, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


def record(accounts, now, enabled, blocked, lifted, path=None):
    """Compare this run's readings with the last ones and store an event per recovery.

    now is when the run started. enabled, blocked and lifted hold account file names: those
    not disabled, those the proxy still blocks for quota, and those it blocked until this run.
    Call it after cooldowns are lifted: a request that fails after an event's time then failed
    on a new limit, not on the old block. If saving fails, the next run compares with the old
    state and finds the recovery again.
    """
    state = load(path)
    units = state["units"]
    at = utc_now()

    def alias(name):
        return hmac.new(state["secret"].encode(), name.encode(), hashlib.sha256).hexdigest()[:12]

    active = {alias(name) for name in enabled}
    for unit in units.values():
        unit["enabled"] = unit["account"] in active
    for account in accounts:
        for scope, usable, windows in readings(account, now):
            if usable is None:
                continue
            if account["name"] in blocked:
                usable = False
            name = alias(account["name"])
            key = json.dumps([name, scope])
            before = units.get(key) or {}
            changes = {k: v for k, v in (before.get("changes") or {}).items()
                       if ((windows.get(k) or {}).get("percent") or 0) < FULL}
            changes.update(recovered_windows(before.get("windows") or {}, windows, now))
            back = before.get("usable") is False or bool(changes) or (
                scope is None and account["name"] in lifted)
            if usable and back:
                state["events"].append({
                    "id": str(uuid.uuid4()), "at": at.isoformat(),
                    "provider": account["provider"], "account": name, "scope": scope,
                    "kind": event_kind(changes.values()), "windows": list(changes.values())})
                changes = {}
            units[key] = {
                "provider": account["provider"], "account": name, "scope": scope,
                "enabled": True, "usable": usable, "observed_at": now.isoformat(),
                "windows": windows, "changes": changes}
    cutoff = at - KEEP
    state["events"] = [event for event in state["events"]
                       if reset_router.parse_time(event["at"]) >= cutoff][-MAX_EVENTS:]
    save(state, path)


def view(now=None, path=None):
    """The public contract, version 1. See README.md."""
    now = now or utc_now()
    state = load(path)
    pools = {}
    for unit in state["units"].values():
        if not unit["enabled"]:
            continue
        pool = pools.setdefault(unit["provider"], {"usable": None, "accounts": []})
        if unit["scope"] is None and now - reset_router.parse_time(unit["observed_at"]) <= STALE:
            pool["usable"] = bool(pool["usable"]) or unit["usable"]
        pool["accounts"].append({
            "account": unit["account"], "scope": unit["scope"], "usable": unit["usable"],
            "observed_at": unit["observed_at"],
            "windows": [dict(window=name, **window) for name, window in unit["windows"].items()]})
    return {"version": 1, "now": now.isoformat(), "interval_seconds": INTERVAL,
            "pools": pools, "events": state["events"]}
