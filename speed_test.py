"""
Background internet speed tester.

Downloads a chunk from Cloudflare's speed endpoint and measures throughput.
Runs once on startup, then repeats every INTERVAL seconds in a daemon thread.
All public access is through get_speed() — non-blocking, always returns cached state.
"""

import ssl
import threading
import time
import urllib.request

# macOS Python doesn't load system certs by default.
# For a local speed-test tool, we disable verification — the payload is just
# random bytes so there's nothing sensitive to protect here.
_ssl_ctx = ssl.create_default_context()
_ssl_ctx.check_hostname = False
_ssl_ctx.verify_mode = ssl.CERT_NONE

_TEST_URL    = "https://speed.cloudflare.com/__down?bytes=25000000"  # 25 MB
_TEST_BYTES  = 25_000_000
_INTERVAL    = 60.0   # seconds between automatic re-tests
_TIMEOUT     = 30     # seconds before giving up on a single test

_UPLOAD_URL   = "https://speed.cloudflare.com/__up"
_UPLOAD_BYTES = 10_000_000   # 10 MB

_lock        = threading.Lock()
_mbps        = None   # float | None  (None = never completed)
_upload_mbps = None   # float | None
_testing     = False  # True while a test is running
_last_ts     = 0.0    # epoch of last completed test


def _run_once() -> float | None:
    """Download the test file and return speed in Mbps, or None on failure."""
    try:
        req = urllib.request.Request(
            _TEST_URL,
            headers={"User-Agent": "wifi-dashboard/1.0"},
        )
        t0 = time.monotonic()
        with urllib.request.urlopen(req, timeout=_TIMEOUT, context=_ssl_ctx) as resp:
            data = resp.read(_TEST_BYTES)
        elapsed = time.monotonic() - t0
        if elapsed <= 0 or len(data) < 1000:
            return None
        return round((len(data) * 8) / (elapsed * 1_000_000), 1)
    except Exception:
        return None


def _run_upload() -> float | None:
    """Upload test data and return speed in Mbps, or None on failure."""
    try:
        payload = b"0" * _UPLOAD_BYTES
        req = urllib.request.Request(
            _UPLOAD_URL,
            data=payload,
            method="POST",
            headers={
                "User-Agent":     "wifi-dashboard/1.0",
                "Content-Type":   "application/octet-stream",
                "Content-Length": str(len(payload)),
            },
        )
        t0 = time.monotonic()
        with urllib.request.urlopen(req, timeout=_TIMEOUT, context=_ssl_ctx) as resp:
            resp.read()
        elapsed = time.monotonic() - t0
        if elapsed <= 0:
            return None
        return round((len(payload) * 8) / (elapsed * 1_000_000), 1)
    except Exception:
        return None


def _loop():
    global _mbps, _upload_mbps, _testing, _last_ts
    while True:
        with _lock:
            _testing = True
        dl = _run_once()
        ul = _run_upload()
        with _lock:
            _mbps        = dl
            _upload_mbps = ul
            _testing     = False
            _last_ts     = time.time()
        time.sleep(_INTERVAL)


def start():
    """Start the background speed test daemon thread."""
    t = threading.Thread(target=_loop, daemon=True)
    t.start()


def get_speed() -> dict:
    """
    Return current speed state (never blocks):
      mbps        — download Mbps or None (None = first test not finished)
      upload_mbps — upload Mbps or None
      testing     — bool, True while a test is running
      age         — seconds since last completed test, or None
    """
    with _lock:
        return {
            "mbps":        _mbps,
            "upload_mbps": _upload_mbps,
            "testing":     _testing,
            "age":         round(time.time() - _last_ts) if _last_ts else None,
        }
