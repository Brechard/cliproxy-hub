# Reset router

Soonest-reset-first routing for a CLIProxyAPI Claude pool.

Stock CLIProxyAPI spreads new sessions across accounts. Quota left on an account when its weekly
window resets is lost, so new sessions should go to the usable account that resets soonest. Every
5 minutes the router reads each Claude account's 5-hour and weekly usage through the proxy's
Management API and sets credential priorities (higher wins):

- usable accounts rank by soonest weekly reset; an unknown reset ranks last;
- an account at 100% of its 5-hour or weekly limit drops to priority 0;
- a failed usage read leaves every priority unchanged.

Running sessions keep their account while session affinity holds (`routing.session-affinity`),
so priorities only steer new and idle sessions.

It also records every reading to `~/.local/share/cliproxy-reset-router/history.jsonl` (60 days)
and serves it at `http://127.0.0.1:8318/v1/quota-history?days=N` for the panel's quota history
chart. That endpoint takes the management key as a bearer token, like the Management API.

It also runs the host's model catalog sync for the panel: `POST /v1/quota-history/catalog-sync`
runs `~/.local/bin/cliproxy-catalog-sync --retry-minutes ''` once (override with `CATALOG_SYNC_BIN`)
and returns its exit code, last output lines and status file; `GET` returns the last status. The
panel's catalog refresh buttons call it first, because a proxy reading its catalogs from local
files (`models.catalog`) only re-reads them on `POST /v8/management/models/refresh`. Without the
script the endpoint answers 404 and the panel falls back to the proxy's refresh. The path sits
under the history prefix so a reverse proxy that publishes `/v1/quota-history` publishes it too.

## Stale cooldowns

After a "usage limit reached" answer CLIProxyAPI blocks the account until the reset time in that
answer. It does not notice when the provider refills the quota earlier, or when a reset is used by
hand, and keeps answering 429 `model_cooldown` for hours or days. Each run therefore compares the
usage it has just read with the cooldowns the proxy reports, and calls `reset-quota` for a Codex or
Claude account that is blocked by `credential_quota` but has quota again.

An account that is still exhausted stays blocked, and so does one whose usage cannot be read. Short
rate limits and other errors are not touched. This adds no requests to the providers: usage is read
once per 5-minute run, however many requests are waiting, so a stale block lasts about 5 minutes at
most. Lifted cooldowns are logged.

## Recovery signal

`GET /v1/quota-history/recoveries` tells clients of the proxy when an account has quota again, so
work stopped by a usage limit can resume without waiting for the announced time. It takes the
management key and sits under the history prefix, so it is published wherever the history is. It
uses the readings above and adds no provider requests: a recovery shows up about 5 minutes after
it happens at most, or later if a reading fails.

```json
{
  "version": 1,
  "now": "2026-12-26T10:20:00+00:00",
  "interval_seconds": 300,
  "pools": {"codex": {"usable": true, "accounts": [{
    "account": "3f9c0a1be27d", "scope": null, "usable": true,
    "observed_at": "2026-12-26T10:16:26+00:00",
    "windows": [{"window": "5-hour", "percent": 17, "resets_at": "2026-12-26T15:01:00+00:00"}]}]}},
  "events": [{
    "id": "6f0e…", "at": "2026-12-26T10:01:21+00:00", "provider": "codex",
    "account": "3f9c0a1be27d", "scope": null, "kind": "scheduled",
    "windows": [{"window": "5-hour", "kind": "scheduled", "percent_before": 100, "percent": 0,
      "announced_reset_at": "2026-12-26T10:00:00+00:00"}]}]
}
```

- An event means the account is usable and the proxy no longer blocks it for quota. A refill that
  leaves another window spent gives no event until that one recovers too.
- Resume work that failed on this pool's quota before `at`; a failure after `at` is a new limit.
  Match on `provider`, not on the time in the error: the proxy reports one account's reset, and
  another account may be back days earlier.
- `kind` is `early`, `scheduled` or `unknown`, for information only.
- `scope` is null for the account's general limit, or the model or feature a separate limit is for.
- `usable` of a pool covers general limits only, and is null without a reading in 15 minutes.
- Events keep their `id` across restarts and stay for 14 days (200 at most), oldest first, so a
  client that was off can catch up. One can appear for an account not seen at 100%: it may have
  run out and been refilled between two readings.
- `account` is an opaque alias. State is in `~/.local/share/cliproxy-reset-router/recoveries.json`
  (override with `QUOTA_RECOVERIES_FILE`).

To try a client against it without real accounts, run `python3 fake_proxy.py` in `router/`. It
starts a fake proxy and the real router on local ports, with its own temporary state.

## Banked resets

It also uses banked Codex and Claude limit resets before they expire (`auto_redeem.py`):

- A reset is used 5 minutes before it expires. The panel's Quota page can change this to anything
  from 1 minute to 24 hours. "Wait until the last minute" on the panel's Quotas
  page holds that reset until 1 minute before expiry; then it is always used.
- A failed try is repeated every 10 minutes, every minute in the last 5 minutes and every 10
  seconds in the last minute, until the reset is used or expires. Some resets are refused by the provider while no limit has been reached.
- When several resets of one account expire together, one is used and the others are held until the
  last minute.
- Accounts disabled in the proxy are left alone, so their resets can expire. Antigravity has no
  banked resets.
- Only the machine running this service and the proxy must be awake. Resets are listed hourly and
  again just before use.

`AUTO_REDEEM=off` in the service's environment stops it from using resets. Choices and open
requests are kept in `~/.local/share/cliproxy-reset-router/auto-redeem.json` (override with
`AUTO_REDEEM_FILE`). `GET` and `POST /v1/quota-history/auto-redeem` serve the panel. The tests use
a local fake and refuse any other host, so running them never uses a real reset.

It talks only to the Management API on `127.0.0.1:8317` (override with `CLIPROXY_URL`) and uses
Python 3.9+ stdlib only.

## Install (macOS)

1. Save the management key to `~/.cli-proxy-api/management-key.txt` and `chmod 600` it.
2. Run `router/install.sh`. It copies the scripts to `~/.local/share/cliproxy-reset-router` and
   loads the `local.cliproxy-reset-router` launchd job.

If another machine's router already manages the same accounts, install with
`AUTO_REDEEM=off router/install.sh`. Two routers could otherwise each use a banked reset of one
account at the same time. Later runs of the script keep the setting.

The job runs `reset_router.py --serve`, which keeps running, routes every 5 minutes and serves
history. `python3 reset_router.py --dry-run` prints what it would set without changing anything.
Tests: `cd router && python3 -m unittest`.
