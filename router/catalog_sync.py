"""Runs the host's model catalog sync on request, for the panel's catalog refresh button.

Where the proxy reads its catalogs from local files (models.catalog in config.yaml), its own
POST /v8/management/models/refresh only re-reads those files; the download is done by a host
script (cliproxy-catalog-sync in dev-environment). This module runs that script once, without
its retry delays, and returns the status file it writes, so the panel can download, reload and
verify in one click. No script installed: available is false and the panel falls back to the
proxy's own refresh.

The script never prints the management key; its output is still trimmed to the last lines.
"""
import json
import os
import subprocess
import threading

HOME = os.path.expanduser("~")
SCRIPT = os.environ.get("CATALOG_SYNC_BIN", os.path.join(HOME, ".local/bin/cliproxy-catalog-sync"))
STATUS_FILE = os.environ.get(
    "CATALOG_SYNC_STATUS", os.path.join(HOME, ".local/state/cliproxy-catalog-sync/status.json")
)
TIMEOUT = 240  # one pass: three downloads, a proxy reload and nine channel checks
OUTPUT_LINES = 40

_lock = threading.Lock()


def available(script=None):
    path = script or SCRIPT
    return os.path.isfile(path) and os.access(path, os.X_OK)


def read_status(path=None):
    try:
        with open(path or STATUS_FILE) as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def state(script=None, status_file=None):
    return {
        "available": available(script),
        "running": _lock.locked(),
        "status": read_status(status_file),
    }


def run(script=None, status_file=None, timeout=TIMEOUT):
    """Return (http status, body). 404 without the script, 409 while a run is in progress."""
    path = script or SCRIPT
    if not available(path):
        return 404, {"available": False, "error": "catalog sync script not installed"}
    if not _lock.acquire(blocking=False):
        return 409, {"available": True, "running": True, "error": "a catalog sync is running"}
    try:
        try:
            done = subprocess.run(
                [path, "--retry-minutes", ""],
                capture_output=True,
                text=True,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
            )
            code, output = done.returncode, (done.stdout or "") + (done.stderr or "")
        except subprocess.TimeoutExpired:
            code, output = None, "catalog sync timed out after %d seconds" % timeout
        except OSError as error:
            code, output = None, "catalog sync could not start: %s" % error.strerror
        lines = [line for line in output.splitlines() if line.strip()][-OUTPUT_LINES:]
        return 200, {
            "available": True,
            "running": False,
            "exit_code": code,
            "output": lines,
            "status": read_status(status_file),
        }
    finally:
        _lock.release()
