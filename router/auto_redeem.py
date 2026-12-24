"""Uses banked Codex and Claude limit resets just before they expire, so none is lost.

By default a reset is used 5 minutes before it expires; the panel can change that. A reset marked "wait" in the panel is
held until its last minute, to get the most out of the current window; in the last minute it is
always used. A try that fails is repeated every 10 minutes, every minute in the last 5 minutes
and every 10 seconds in the last minute, until the reset is used or expires.

GET and POST /v1/quota-history/auto-redeem (history_server.py) list the resets, set a
reset's mode and set the time before expiry. AUTO_REDEEM=off turns redemption off; resets are still listed.

Spending twice is prevented by the providers' own idempotency: the request ID is saved before
the claim is sent and reused until the provider gives a clear answer, also across restarts.
"""
import datetime as dt
import json
import os
import re
import tempfile
import threading
import time
import traceback
import uuid

import reset_router

LEAD = 300  # seconds before expiry at which a reset is used, unless the panel changed it
MAX_LEAD = 86400
LAST_MINUTE = 60  # a waiting reset is used now, whatever happened before
EARLY_RETRY = 600  # a long lead must not mean hundreds of requests
CLOSE = 300  # from here on, retry every minute
RETRY = 60
LAST_RETRY = 10
DISCOVER = 3600  # resets last for days, and Anthropic throttles frequent usage reads
DISCOVER_RETRY = 300
CLAIM_TIMEOUT = 15  # a hung claim must not use up the last minute
HISTORY = 20
STATE_FILE = os.environ.get("AUTO_REDEEM_FILE", os.path.expanduser(
    "~/.local/share/cliproxy-reset-router/auto-redeem.json"))

CODEX_CREDITS_URL = "https://chatgpt.com/backend-api/wham/rate-limit-reset-credits"
CLAUDE_GRANTS_URL = "https://api.anthropic.com/api/oauth/usage?cedar_ember=1&skip_spend=1"
CLAUDE_PROFILE_URL = "https://api.anthropic.com/api/oauth/profile"
CLAUDE_CLAIM_URL = "https://api.anthropic.com/api/organizations/%s/reset_rate_limits"
# Same headers as the panel; Anthropic only offers resets to Claude Code clients.
CLAUDE_HEADERS = {
    "Authorization": "Bearer $TOKEN$",
    "Content-Type": "application/json",
    "anthropic-beta": "oauth-2025-04-20",
    "User-Agent": "claude-cli/2.1.280 (external, cli)",
}
UUID = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.I)
# "Already used" means an earlier try worked, or that the owner used it by hand.
USED = {"reset", "already_redeemed", "already_used"}
# Short codes only: anything else a provider sends is not logged or shown.
CODE = re.compile(r"^[a-z0-9_]{1,40}$")


class Refused(Exception):
    """The provider clearly did not apply the reset."""


def enabled():
    return os.environ.get("AUTO_REDEEM", "").strip().lower() not in ("off", "0", "false")


def expiry(value):
    """Epoch seconds, or None for a reset that never expires. Raises on an unreadable date."""
    if value is None:
        return None
    parsed = reset_router.parse_time(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()


def call(key, entry, method, url, headers, data=None):
    """One provider request through the proxy, which adds the account's token."""
    body = {"auth_index": entry["auth_index"], "method": method, "url": url, "header": headers}
    if data is not None:
        body["data"] = json.dumps(data)
    response = reset_router.management(key, "POST", "api-call", body, timeout=CLAIM_TIMEOUT)
    status = response.get("status_code", 0)
    if 400 <= status < 500 and status != 408:
        raise Refused("http_%d" % status)
    if not 200 <= status < 300:
        raise RuntimeError("http_%s" % status)
    reply = response.get("body")
    reply = json.loads(reply) if isinstance(reply, str) else reply
    if not isinstance(reply, dict):
        raise RuntimeError("unexpected_reply")
    return reply


class Codex:
    @staticmethod
    def headers(entry):
        header = dict(reset_router.CODEX_USAGE_HEADERS)
        id_token = entry.get("id_token") if isinstance(entry.get("id_token"), dict) else {}
        if id_token.get("chatgpt_account_id"):
            header["Chatgpt-Account-Id"] = id_token["chatgpt_account_id"]
        return header

    @classmethod
    def list(cls, key, entry):
        header = dict(cls.headers(entry), Accept="application/json")
        header.update({"OpenAI-Beta": "codex-1", "Originator": "Codex Desktop"})
        credits = call(key, entry, "GET", CODEX_CREDITS_URL, header).get("credits")
        if not isinstance(credits, list):
            raise RuntimeError("unexpected_reply")
        return [(c["id"], expiry(c.get("expires_at")), 1) for c in credits
                if c.get("id") and c.get("status") == "available"
                and c.get("reset_type") == "codex_rate_limits"]

    @classmethod
    def claim(cls, key, entry, reset_id, request_id):
        return call(key, entry, "POST", CODEX_CREDITS_URL + "/consume", cls.headers(entry),
                    {"credit_id": reset_id, "redeem_request_id": request_id}).get("code")


class Claude:
    @staticmethod
    def list(key, entry):
        block = call(key, entry, "GET", CLAUDE_GRANTS_URL, CLAUDE_HEADERS).get("cedar_ember")
        if block is None:
            return []  # the account is not offered banked resets
        # Eligibility can change before the expiry, so it does not hide a grant here.
        return [(g["id"], expiry(g.get("ends_at")), g["resets_left"])
                for g in block.get("grants") or [] if g.get("id") and g.get("resets_left", 0) > 0]

    @staticmethod
    def claim(key, entry, reset_id, request_id):
        try:
            profile = call(key, entry, "GET", CLAUDE_PROFILE_URL, CLAUDE_HEADERS)
        except Exception:
            raise Refused("organization_unreadable")  # nothing was claimed
        organization = (profile.get("organization") or {}).get("uuid")
        if not isinstance(organization, str) or not UUID.match(organization):
            raise Refused("organization_unreadable")
        return call(key, entry, "POST", CLAUDE_CLAIM_URL % organization.lower(), CLAUDE_HEADERS, {
            "program": "cedar_ember", "grant_id": reset_id, "request_id": request_id,
        }).get("result")


# Antigravity has no banked resets (December 2026). If Google adds them, add its class here.
PROVIDERS = {"codex": Codex, "claude": Claude}


class Redeemer:
    def __init__(self, path=None, clock=time.time):
        self.path = path or STATE_FILE
        self.clock = clock
        self.lock = threading.RLock()
        self.resets = {}  # "auth_index:reset id" -> reset
        self.accounts = {}  # auth_index -> when to list its resets again
        self.busy = set()  # accounts a thread is working on
        self.saved = {"wait": {}, "claims": {}, "history": [], "lead": LEAD}
        self.load()

    # Saved state: modes and open claims by reset key, with the expiry so old ones are dropped.

    def load(self):
        try:
            with open(self.path) as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as error:
            # Routing and history must still start. Unwritable state blocks claims in redeem().
            print("auto-redeem: saved state not readable: %s" % type(error).__name__)
            try:
                os.replace(self.path, self.path + ".unreadable")
            except OSError:
                pass
            return
        if not isinstance(data, dict):
            return
        for name, empty in self.saved.items():
            if isinstance(data.get(name), type(empty)):
                self.saved[name] = data[name]
        if not LAST_MINUTE <= self.saved["lead"] <= MAX_LEAD:
            self.saved["lead"] = LEAD

    def save(self):
        """Raises if the state cannot be written: a claim must not be sent unrecorded."""
        cutoff = self.clock() - 86400
        for name in ("wait", "claims"):
            self.saved[name] = {k: v for k, v in self.saved[name].items()
                                if v["expires"] > cutoff}
        self.saved["history"] = self.saved["history"][-HISTORY:]
        folder = os.path.dirname(self.path) or "."
        os.makedirs(folder, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=folder)
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(self.saved, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        except BaseException:
            os.unlink(temporary)
            raise

    # Schedule

    def fires_at(self, key):
        """When the next try is due."""
        reset = self.resets[key]
        last_minute = reset["expires"] - LAST_MINUTE
        due = reset["expires"] - self.saved["lead"]
        tried = reset["tried"]
        if tried is not None:
            if tried >= last_minute:
                retry = tried + LAST_RETRY
            elif tried >= reset["expires"] - CLOSE:
                retry = min(tried + RETRY, last_minute)
            else:
                retry = min(tried + EARLY_RETRY, reset["expires"] - CLOSE)
            due = max(due, retry)
        if key in self.saved["wait"] or reset["held"]:
            due = max(due, last_minute)
        return due

    def set_mode(self, auth_index, reset_id, mode):
        key = "%s:%s" % (auth_index, reset_id)
        with self.lock:
            if key not in self.resets:
                return False
            before = dict(self.saved["wait"])
            if mode == "wait":
                self.saved["wait"][key] = {"expires": self.resets[key]["expires"]}
            else:
                self.saved["wait"].pop(key, None)
            try:
                self.save()
            except OSError:
                self.saved["wait"] = before
                raise
            return True

    def set_lead(self, seconds):
        with self.lock:
            before, self.saved["lead"] = self.saved["lead"], seconds
            try:
                self.save()
            except OSError:
                self.saved["lead"] = before
                raise

    def state(self):
        with self.lock:
            return {
                "enabled": enabled(), "lead_seconds": self.saved["lead"], "last_minute_seconds": LAST_MINUTE,
                "resets": [{
                    "auth_index": reset["auth_index"], "id": reset["id"],
                    "provider": reset["provider"], "expires_at": reset["expires"],
                    "mode": "wait" if key in self.saved["wait"] else "auto",
                    "next_try_at": self.fires_at(key), "tries": reset["tries"],
                    "last_error": reset["error"],
                } for key, reset in sorted(self.resets.items(), key=lambda i: i[1]["expires"])],
                "history": self.saved["history"][-HISTORY:],
            }

    # Work

    def discover(self, key, entry):
        """List one account's resets. A failed read keeps what is known."""
        index, provider = str(entry["auth_index"]), entry["provider"]
        try:
            found = PROVIDERS[provider].list(key, entry)
        except Exception as error:
            print("auto-redeem %s: could not list resets: %s" % (index, reason(error)))
            with self.lock:
                self.accounts[index] = self.clock() + DISCOVER_RETRY
            return False
        with self.lock:
            now, before = self.clock(), self.resets
            self.resets = {k: r for k, r in before.items() if r["auth_index"] != index}
            for reset_id, expires, left in found:
                if expires is None or expires <= now:
                    continue
                name = "%s:%s" % (index, reset_id)
                reset = before.get(name) or {
                    "auth_index": index, "id": reset_id, "provider": provider,
                    "tried": None, "tries": 0, "error": None, "held": False}
                reset.update(expires=expires, left=left)
                self.resets[name] = reset
            self.accounts[index] = now + DISCOVER
        return True

    def redeem(self, key, entry, name):
        """One try at one reset. True once it is used."""
        with self.lock:
            reset = self.resets[name]
            claim = self.saved["claims"].get(name) or {
                "id": str(uuid.uuid4()), "expires": reset["expires"], "sent": False}
            # "sent": an earlier claim got no clear answer and may have been applied.
            unclear = claim["sent"]
            claim["sent"] = True
            self.saved["claims"][name] = claim
            reset["tried"], reset["tries"] = self.clock(), reset["tries"] + 1
            try:
                self.save()
            except OSError as error:
                claim["sent"] = unclear
                reset["error"] = "state_not_saved"
                print("auto-redeem %s: not tried, state not saved: %s" % (name, error.strerror))
                return False
        settled = True
        try:
            answer = PROVIDERS[reset["provider"]].claim(key, entry, reset["id"], claim["id"])
            answer = answer if isinstance(answer, str) and CODE.match(answer) else None
            if answer is None:
                settled, answer = False, "unexpected_reply"
        except Refused as error:
            answer = str(error)
        except Exception as error:
            settled, answer = False, reason(error)
        used = settled and answer in USED
        with self.lock:
            if used or (settled and not unclear):
                self.saved["claims"].pop(name, None)
            reset["error"] = None if used else answer
            if used:
                self.saved["wait"].pop(name, None)
                self.saved["history"].append({
                    "at": self.clock(), "auth_index": reset["auth_index"], "id": reset["id"],
                    "provider": reset["provider"], "result": answer, "tries": reset["tries"]})
                reset["left"] -= 1
                reset["tried"], reset["tries"] = None, 0
                if reset["left"] <= 0:
                    self.resets.pop(name, None)
                # The limits are clear now, so another reset would refill nothing yet.
                for other in self.resets.values():
                    if (other["auth_index"] == reset["auth_index"]
                            and other["expires"] - self.clock() <= self.saved["lead"]):
                        other["held"] = True
            try:
                self.save()
            except OSError as error:
                print("auto-redeem: state not saved: %s" % error.strerror)
        print("auto-redeem %s: %s" % (name, answer))
        if used:
            try:
                # Routing would otherwise skip the account until its old limit runs out.
                reset_router.management(key, "POST", "reset-quota",
                                        {"auth_index": entry["auth_index"]})
            except Exception as error:
                print("auto-redeem %s: cooldown not cleared: %s" % (name, reason(error)))
        return used

    def due(self, index):
        """This account's resets to try now, soonest expiry first."""
        now = self.clock()
        names = [n for n, r in self.resets.items() if r["auth_index"] == index
                 and r["expires"] > now and self.fires_at(n) <= now]
        return sorted(names, key=lambda n: self.resets[n]["expires"])

    def work(self, key, entry):
        """Everything one account needs now."""
        index = str(entry["auth_index"])
        with self.lock:
            stale = self.accounts.get(index, 0) <= self.clock()
            first = enabled() and any(self.resets[n]["tried"] is None for n in self.due(index))
        # Look again before the first try: the owner may have used the reset by hand. If that
        # read fails the claim still goes ahead, because it names this exact reset.
        if stale or first:
            self.discover(key, entry)
        if not enabled():
            return
        with self.lock:
            names = self.due(index)
        for name in names:
            with self.lock:
                ready = name in self.due(index)  # a success above can hold the others back
            if ready:
                self.redeem(key, entry, name)

    def tick(self, key, files):
        """Start one thread per account that needs work. Returns the threads."""
        with self.lock:
            now = self.clock()
            for name, reset in list(self.resets.items()):
                if reset["expires"] <= now and reset["auth_index"] not in self.busy:
                    if enabled():
                        print("auto-redeem %s: expired unused (%s)" % (name, reset["error"]))
                    del self.resets[name]
            live = {}
            for entry in files:
                if (entry.get("provider") in PROVIDERS and not entry.get("disabled")
                        and entry.get("auth_index") is not None):
                    live[str(entry["auth_index"])] = entry
            for name, reset in list(self.resets.items()):
                if reset["auth_index"] not in live and reset["auth_index"] not in self.busy:
                    del self.resets[name]
                    self.accounts.pop(reset["auth_index"], None)
            todo = [(i, e) for i, e in live.items() if i not in self.busy and (
                self.accounts.get(i, 0) <= now or (enabled() and self.due(i)))]
            self.busy.update(i for i, _ in todo)
        threads = [threading.Thread(target=self.guarded, args=(key, i, e), daemon=True)
                   for i, e in todo]
        for thread in threads:
            thread.start()
        return threads

    def guarded(self, key, index, entry):
        try:
            self.work(key, entry)
        except Exception:
            traceback.print_exc()
            with self.lock:
                self.accounts[index] = self.clock() + DISCOVER_RETRY
        finally:
            with self.lock:
                self.busy.discard(index)


def reason(error):
    """A short cause without provider text, which could carry account details."""
    text = str(error)
    return text if CODE.match(text) else type(error).__name__


def loop(redeemer, files_every=60):
    files, key, read_at = [], None, 0
    while True:
        try:
            if time.time() - read_at >= files_every or read_at > time.time():
                read_at = time.time()
                try:
                    with open(reset_router.KEY_FILE) as handle:
                        key = handle.read().strip()
                    files = reset_router.management(key, "GET", "auth-files", timeout=5)["files"]
                except Exception as error:
                    # Keep the last list: a reset may be about to expire.
                    print("auto-redeem: could not list accounts: %s" % reason(error))
            if key:
                redeemer.tick(key, files)
        except Exception:
            traceback.print_exc()
        time.sleep(1)


_instance = None
_instance_lock = threading.Lock()


def instance():
    global _instance
    with _instance_lock:
        if _instance is None:
            _instance = Redeemer()
        return _instance


def start():
    threading.Thread(target=loop, args=(instance(),), daemon=True).start()


def update(raw):
    """Handle a POST body. Returns (http status, body)."""
    try:
        body = json.loads(raw)
        if isinstance(body, dict) and "lead_minutes" in body:
            minutes = body["lead_minutes"]
            if type(minutes) is not int or not LAST_MINUTE <= minutes * 60 <= MAX_LEAD:
                return 400, {"error": "lead_minutes must be 1 to %d" % (MAX_LEAD // 60)}
            try:
                instance().set_lead(minutes * 60)
            except OSError:
                return 500, {"error": "could not save"}
            return 200, instance().state()
        index, reset_id, mode = str(body["auth_index"]), body["id"], body["mode"]
    except (ValueError, KeyError, TypeError):
        return 400, {"error": "auth_index, id and mode are required"}
    if not isinstance(reset_id, str) or mode not in ("auto", "wait"):
        return 400, {"error": "mode must be auto or wait"}
    try:
        if not instance().set_mode(index, reset_id, mode):
            return 404, {"error": "unknown reset"}
    except OSError:
        return 500, {"error": "could not save"}
    return 200, instance().state()
