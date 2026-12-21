import json
import os
import stat
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

import catalog_sync
import history_server

STATUS = {"checked_at": "2026-12-21T19:43:57+00:00", "ok": True, "problems": [], "missing": {}}


class Sync(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.status = os.path.join(self.dir, "status.json")
        self.script = os.path.join(self.dir, "sync")

    def write_script(self, body):
        with open(self.script, "w") as handle:
            handle.write("#!/bin/sh\n" + body)
        os.chmod(self.script, stat.S_IRWXU)

    def test_missing_script_is_unavailable(self):
        code, body = catalog_sync.run(self.script, self.status)
        self.assertEqual((code, body["available"]), (404, False))
        self.assertFalse(catalog_sync.state(self.script, self.status)["available"])

    def test_runs_once_without_retries_and_returns_the_status(self):
        args = os.path.join(self.dir, "args")
        status = json.dumps(STATUS).replace("'", "")
        self.write_script(
            'printf "%%s|" "$@" > %s\necho "OK: loaded"\necho \'%s\' > %s\n'
            % (args, status, self.status)
        )
        code, body = catalog_sync.run(self.script, self.status)
        self.assertEqual((code, body["exit_code"], body["output"]), (200, 0, ["OK: loaded"]))
        self.assertEqual(body["status"], STATUS)
        with open(args) as handle:
            self.assertEqual(handle.read(), "--retry-minutes||")

    def test_reports_a_failed_run(self):
        self.write_script('echo "FAIL: proxy misses claude-x" >&2\nexit 1\n')
        code, body = catalog_sync.run(self.script, self.status)
        self.assertEqual((code, body["exit_code"], body["status"]), (200, 1, None))
        self.assertEqual(body["output"], ["FAIL: proxy misses claude-x"])

    def test_timeout_is_reported(self):
        self.write_script("sleep 5\n")
        code, body = catalog_sync.run(self.script, self.status, timeout=0.2)
        self.assertEqual((code, body["exit_code"]), (200, None))
        self.assertIn("timed out", body["output"][0])

    def test_refuses_a_second_run(self):
        self.write_script("exit 0\n")
        with catalog_sync._lock:
            code, _ = catalog_sync.run(self.script, self.status)
        self.assertEqual(code, 409)


class Server(unittest.TestCase):
    def setUp(self):
        for patch in (mock.patch.object(history_server, "management_key", lambda: "secret"),
                      mock.patch.object(catalog_sync, "run", lambda: (200, {"exit_code": 0})),
                      mock.patch.object(catalog_sync, "state", lambda: {"available": True})):
            patch.start()
            self.addCleanup(patch.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), history_server.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = "http://127.0.0.1:%d/v1/quota-history/catalog-sync" % server.server_port

    def call(self, method, token, url=None):
        request = urllib.request.Request(
            url or self.url, method=method, headers={"Authorization": "Bearer " + token}
        )
        with urllib.request.urlopen(request) as response:
            return response.headers, json.load(response)

    def test_get_and_post_with_the_management_key(self):
        headers, body = self.call("GET", "secret")
        self.assertEqual((headers["X-Quota-History"], body), ("1", {"available": True}))
        self.assertIn("POST", headers["Access-Control-Allow-Methods"])
        _, body = self.call("POST", "secret")
        self.assertEqual(body, {"exit_code": 0})

    def test_post_rejects_a_wrong_key(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.call("POST", "wrong")
        self.assertEqual(caught.exception.code, 401)
        caught.exception.close()

    def test_post_elsewhere_is_not_found(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.call("POST", "secret", self.url.replace("/catalog-sync", ""))
        self.assertEqual(caught.exception.code, 404)
        caught.exception.close()


if __name__ == "__main__":
    unittest.main()
