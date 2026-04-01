"""
Background latency monitor.

Pings the default gateway and 1.1.1.1 every INTERVAL seconds in a daemon thread.
get_latency() is non-blocking and always returns cached state.
"""

import re
import subprocess
import threading
import time

_INTERVAL = 5.0
_TIMEOUT  = 2      # seconds per ping attempt

_lock    = threading.Lock()
_gw_ms   = None   # float | None
_inet_ms = None   # float | None


def _get_gateway() -> str | None:
    try:
        out = subprocess.run(
            ["route", "-n", "get", "default"],
            capture_output=True, text=True, timeout=5,
        ).stdout
        for line in out.splitlines():
            if line.strip().startswith("gateway:"):
                return line.split(":", 1)[1].strip()
    except Exception:
        pass
    return None


def _ping(host: str) -> float | None:
    """Return RTT in ms for a single ICMP echo, or None on timeout/failure."""
    try:
        out = subprocess.run(
            ["ping", "-c", "1", "-t", str(_TIMEOUT), host],
            capture_output=True, text=True, timeout=_TIMEOUT + 1,
        ).stdout
        m = re.search(r"time=([\d.]+)\s*ms", out)
        if m:
            return round(float(m.group(1)), 1)
    except Exception:
        pass
    return None


def _loop():
    global _gw_ms, _inet_ms
    while True:
        gw      = _get_gateway()
        gw_ms   = _ping(gw) if gw else None
        inet_ms = _ping("1.1.1.1")
        with _lock:
            _gw_ms   = gw_ms
            _inet_ms = inet_ms
        time.sleep(_INTERVAL)


def start():
    """Start the background latency monitoring thread."""
    t = threading.Thread(target=_loop, daemon=True)
    t.start()


def get_latency() -> dict:
    """Return cached latency state (never blocks): {gateway_ms, internet_ms}."""
    with _lock:
        return {"gateway_ms": _gw_ms, "internet_ms": _inet_ms}
