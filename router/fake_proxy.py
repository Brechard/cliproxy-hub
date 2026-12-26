#!/usr/bin/python3
"""A fake CLIProxyAPI with two Codex accounts, "a" and "b", for trying clients of the router.

    python3 fake_proxy.py [--port 18317] [--interval 5]

Starts the fake and the real router against it, with a temporary home. One origin serves
everything, like the real host: /v1/responses (200, or 429 when no account has quota) and
/v1/quota-history/* (passed to the router). The management key is "fake-key"; client keys are not
checked. Nothing here contacts a provider or uses real credentials.

Set an account's windows with POST /_fake, for example:
    {"account": "a", "weekly": 100, "weekly_resets_in": 500000, "five_hour": 0}
GET /_fake shows the accounts, their proxy cooldowns and how often their usage was read.
"""
import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEY = "fake-key"
WINDOWS = {"five_hour": 5 * 3600, "weekly": 7 * 24 * 3600}
# The router as deployed, except for the time between readings.
RUN_ROUTER = ("import sys, history_server, reset_router; "
              "history_server.INTERVAL = float(sys.argv[1]); "
              "history_server.serve(reset_router.run_once)")


class FakeProxy:
    def __init__(self, port=0, router_port=None):
        self.lock = threading.Lock()
        self.router_port = router_port
        now = time.time()
        self.accounts = {name: {
            "percent": {window: 0 for window in WINDOWS},
            "resets_at": {window: now + seconds for window, seconds in WINDOWS.items()},
            "cooldown": None, "reads": 0} for name in ("a", "b")}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def handle_request(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                if self.path.startswith("/v1/quota-history") and fake.router_port:
                    return self.send(*fake.forward(self, raw))
                status, body = fake.answer(self.command, self.path, json.loads(raw or b"{}"),
                                           self.headers.get("Authorization"))
                if status == 200 and self.path == "/v1/responses":
                    return self.send(200, "".join("event: %s\ndata: %s\n\n" % (
                        event["type"], json.dumps(event)) for event in body).encode(),
                        "text/event-stream")
                return self.send(status, json.dumps(body).encode())

            do_GET = do_POST = do_PATCH = handle_request

            def send(self, status, data, kind="application/json"):
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def forward(self, handler, raw):
        request = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.router_port, handler.path), data=raw or None,
            method=handler.command,
            headers={"Authorization": handler.headers.get("Authorization", "")})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read()
        except OSError:
            return 502, b"{}"

    def set(self, name, **change):
        with self.lock:
            account = self.accounts[name]
            for window in WINDOWS:
                if window in change:
                    account["percent"][window] = change[window]
                if window + "_resets_in" in change:
                    account["resets_at"][window] = time.time() + change[window + "_resets_in"]

    def spent(self, account):
        """The spent window that resets last, or None."""
        full = [w for w in WINDOWS if account["percent"][w] >= 100]
        return max(full, key=lambda w: account["resets_at"][w]) if full else None

    def answer(self, method, path, body, authorization):
        with self.lock:
            if path == "/_fake":
                if method == "GET":
                    return 200, self.accounts
            elif path == "/v1/responses":
                return self.respond()
            elif path == "/v1/models":
                return 200, {"object": "list", "data": [{"id": "gpt-fake", "object": "model"}]}
            elif authorization != "Bearer " + KEY:
                return 401, {"error": "unauthorized"}
            elif path == "/v0/management/auth-files":
                return 200, {"files": [self.auth_file(name) for name in self.accounts]}
            elif path == "/v0/management/api-call":
                if not body["url"].endswith("/wham/usage"):
                    return 200, {"status_code": 404, "body": "{}"}
                return 200, {"status_code": 200, "body": json.dumps(self.usage(body))}
            elif path == "/v0/management/reset-quota":
                self.accounts[body["auth_index"]]["cooldown"] = None
                return 200, {"status": "ok"}
            else:
                return 404, {"error": "not found"}
        self.set(body.pop("account"), **body)
        return 200, {"status": "ok"}

    def held(self, account):
        return account["cooldown"] is not None and account["cooldown"] > time.time()

    def respond(self):
        """Like the real proxy: a blocked account stays blocked until its announced reset."""
        resets = []
        for account in self.accounts.values():
            window = self.spent(account)
            if window and not self.held(account):
                account["cooldown"] = account["resets_at"][window]
            if not self.held(account):
                usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
                message = {"type": "message", "id": "msg_fake", "role": "assistant",
                           "status": "completed", "content": [
                               {"type": "output_text", "text": "ok", "annotations": []}]}
                return 200, [
                    {"type": "response.created", "response": {"id": "resp_fake"}},
                    {"type": "response.output_item.done", "output_index": 0, "item": message},
                    {"type": "response.completed", "response": {
                        "id": "resp_fake", "status": "completed", "output": [message],
                        "usage": usage}}]
            resets.append(account["cooldown"])
        return 429, {"error": {
            "type": "usage_limit_reached", "message": "The usage limit has been reached",
            "plan_type": "pro", "resets_at": int(max(resets)),
            "resets_in_seconds": int(max(resets) - time.time())}}

    def auth_file(self, name):
        account = self.accounts[name]
        cooldowns = [{
            "scope": "credential", "reason": "credential_quota",
            "retry_at": dt.datetime.fromtimestamp(
                account["cooldown"], dt.timezone.utc).isoformat(),
        }] if self.held(account) else []
        return {"id": name, "name": "codex-%s@example.test.json" % name, "provider": "codex",
                "auth_index": name, "priority": 0, "cooldowns": cooldowns}

    def usage(self, body):
        account = self.accounts[body["auth_index"]]
        account["reads"] += 1
        spent = self.spent(account) is not None

        def window(name):
            return {"used_percent": account["percent"][name],
                    "limit_window_seconds": WINDOWS[name],
                    "reset_at": int(account["resets_at"][name])}

        return {"rate_limit": {"allowed": not spent, "limit_reached": spent,
                               "primary_window": window("five_hour"),
                               "secondary_window": window("weekly")}}


def start_router(home, proxy_port, port, interval):
    """The real router in its own process, with nothing of the user's in reach."""
    os.makedirs(os.path.join(home, ".cli-proxy-api"), exist_ok=True)
    os.makedirs(os.path.join(home, ".local/share/cliproxy-reset-router"), exist_ok=True)
    with open(os.path.join(home, ".cli-proxy-api/management-key.txt"), "w") as handle:
        handle.write(KEY)
    return subprocess.Popen(
        [sys.executable, "-c", RUN_ROUTER, str(interval)],
        cwd=os.path.dirname(os.path.abspath(__file__)), env={
            "HOME": home, "PATH": os.environ.get("PATH", ""), "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1", "AUTO_REDEEM": "off",
            "CLIPROXY_URL": "http://127.0.0.1:%d" % proxy_port,
            "QUOTA_HISTORY_PORT": str(port)})


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=18317, help="the router uses the next one")
    parser.add_argument("--interval", type=float, default=5, help="seconds between readings")
    options = parser.parse_args()
    fake = FakeProxy(options.port, options.port + 1)
    with tempfile.TemporaryDirectory() as home:
        router = start_router(home, options.port, options.port + 1, options.interval)
        print("fake proxy on http://127.0.0.1:%d, management key %s" % (options.port, KEY))
        try:
            router.wait()
        except KeyboardInterrupt:
            pass
        finally:
            router.terminate()
            router.wait()
            fake.close()


if __name__ == "__main__":
    main()
