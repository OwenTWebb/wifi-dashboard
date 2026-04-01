"""
Smart Connect — automatic WiFi band optimizer.

Monitors signal quality every CHECK_INTERVAL seconds and switches bands:
  • 2.4 GHz → 5 GHz when a 5 GHz variant exists with signal ≥ MIN_5G_RSSI
  • 5 GHz   → 2.4 GHz when 5 GHz signal drops below WEAK_5G_RSSI and
              the 2.4 GHz alternative is meaningfully stronger

Switches use `networksetup -setairportnetwork`, which only works if the
target network is already saved in the macOS keychain (i.e. connected before).
"""

import subprocess
import threading
import time

import wifi_scanner as ws

# ── Config ────────────────────────────────────────────────────────────────────
_CHECK_INTERVAL = 30     # seconds between monitoring cycles
_MIN_5G_RSSI    = -72    # don't switch to 5 GHz unless signal ≥ this (dBm)
_WEAK_5G_RSSI   = -76    # trigger fallback to 2.4 GHz below this (dBm)
_SWITCH_COOLDOWN = 120   # seconds to wait between consecutive switches

# ── State ─────────────────────────────────────────────────────────────────────
_lock            = threading.Lock()
_enabled         = False
_status          = "Disabled"
_log: list[dict] = []
_last_switch_ts  = 0.0


# ── Helpers ───────────────────────────────────────────────────────────────────

def _add_log(message: str, action: str = "info"):
    global _log
    _log = ([{"ts": time.time(), "message": message, "action": action}] + _log)[:25]


def _switch_to(ssid: str) -> bool:
    try:
        r = subprocess.run(
            ["networksetup", "-setairportnetwork", ws.WIFI_IFACE, ssid],
            capture_output=True, text=True, timeout=20,
        )
        return r.returncode == 0 and not r.stderr.strip()
    except Exception:
        return False


def _find_5g(ssid: str, networks: list[dict]) -> dict | None:
    """Return the 5 GHz variant of ssid from the network list, or None."""
    variants = {
        ssid + "_5G", ssid + "-5G", ssid + " 5G",
        ssid + "_5GHz", ssid + "-5GHz",
    }
    for n in networks:
        if n["band"] != "5 GHz":
            continue
        ns = n["ssid"]
        base = ns.replace("_5G","").replace("-5G","").replace(" 5G","") \
                 .replace("_5GHz","").replace("-5GHz","")
        if ns in variants or base == ssid:
            return n
    return None


def _find_24g(ssid: str, networks: list[dict]) -> dict | None:
    """Return the 2.4 GHz variant of ssid from the network list, or None."""
    base = ssid.replace("_5G","").replace("-5G","").replace(" 5G","") \
               .replace("_5GHz","").replace("-5GHz","")
    for n in networks:
        if n["band"] == "2.4 GHz" and n["ssid"] in (ssid, base):
            return n
    return None


# ── Core check logic ──────────────────────────────────────────────────────────

def _run_check() -> str:
    global _last_switch_ts

    current = ws.get_current_connection()
    if not current.get("connected"):
        _add_log("Not connected to WiFi — nothing to optimize", "info")
        return "Not connected"

    ssid     = current["ssid"]
    band     = current["band"]
    rssi     = current["rssi"]
    networks = ws.scan_networks()
    now      = time.time()
    cooldown = max(0.0, _SWITCH_COOLDOWN - (now - _last_switch_ts))

    # ── Currently on 2.4 GHz ──────────────────────────────────────────────────
    if band == "2.4 GHz":
        five_g = _find_5g(ssid, networks)

        if five_g and five_g["rssi"] >= _MIN_5G_RSSI:
            if cooldown > 0:
                _add_log(
                    f"5 GHz available ({five_g['ssid']}, {five_g['rssi']} dBm)"
                    f" — cooldown {int(cooldown)}s remaining", "wait"
                )
                return f"Upgrade ready in {int(cooldown)}s"

            _add_log(
                f"Upgrading: {ssid} (2.4 GHz, {rssi} dBm)"
                f" → {five_g['ssid']} (5 GHz, {five_g['rssi']} dBm)", "switch"
            )
            if _switch_to(five_g["ssid"]):
                _last_switch_ts = now
                _add_log(f"Switched to {five_g['ssid']} (5 GHz) ✓", "success")
                return f"On {five_g['ssid']} (5 GHz)"
            else:
                _add_log(
                    f"Switch to {five_g['ssid']} failed — "
                    "connect to it manually once to save credentials", "error"
                )
                return "Switch failed — see log"

        if five_g:
            _add_log(
                f"5 GHz available ({five_g['ssid']}) but signal too weak"
                f" ({five_g['rssi']} dBm vs threshold {_MIN_5G_RSSI} dBm)", "info"
            )
        else:
            _add_log(
                f"On 2.4 GHz ({ssid}, {rssi} dBm)"
                " — no 5 GHz variant detected", "info"
            )
        return f"On {ssid} (2.4 GHz) — monitoring"

    # ── Currently on 5 GHz ───────────────────────────────────────────────────
    if rssi < _WEAK_5G_RSSI:
        two_g = _find_24g(ssid, networks)
        if two_g and two_g["rssi"] > rssi + 12:
            if cooldown > 0:
                _add_log(
                    f"Weak 5 GHz ({rssi} dBm), 2.4 GHz stronger"
                    f" — fallback in {int(cooldown)}s", "wait"
                )
                return f"Fallback in {int(cooldown)}s"

            _add_log(
                f"5 GHz signal weak ({rssi} dBm) — falling back to"
                f" {two_g['ssid']} (2.4 GHz, {two_g['rssi']} dBm)", "switch"
            )
            if _switch_to(two_g["ssid"]):
                _last_switch_ts = now
                _add_log(
                    f"Fell back to {two_g['ssid']} (2.4 GHz)"
                    " for better coverage ✓", "success"
                )
                return f"On {two_g['ssid']} (2.4 GHz)"
            else:
                _add_log(f"Fallback to {two_g['ssid']} failed", "error")
                return "Fallback failed — see log"

    _add_log(f"On {ssid} (5 GHz, {rssi} dBm) — optimal", "good")
    return f"On {ssid} (5 GHz) — optimal"


# ── Background thread ─────────────────────────────────────────────────────────

def _loop():
    global _enabled, _status
    _add_log("Smart Connect enabled — first scan starting", "info")

    while True:
        with _lock:
            if not _enabled:
                break
        try:
            new_status = _run_check()
        except Exception as e:
            new_status = f"Error: {e}"
            _add_log(str(e), "error")

        with _lock:
            _status = new_status

        time.sleep(_CHECK_INTERVAL)

    with _lock:
        _status = "Disabled"
    _add_log("Smart Connect disabled", "info")


# ── Public API ────────────────────────────────────────────────────────────────

def enable():
    global _enabled, _status
    with _lock:
        if _enabled:
            return
        _enabled = True
        _status  = "Starting…"
    threading.Thread(target=_loop, daemon=True).start()


def disable():
    global _enabled
    with _lock:
        _enabled = False


def get_state() -> dict:
    with _lock:
        return {
            "enabled": _enabled,
            "status":  _status,
            "log":     list(_log),
        }
