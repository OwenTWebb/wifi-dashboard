"""
macOS WiFi data collection using system_profiler SPAirPortDataType.
(airport CLI was deprecated and removed in recent macOS versions.)
"""

import subprocess
import re
import time
import threading


# --- WiFi interface detection ---

def _detect_wifi_interface() -> str:
    """Return the system WiFi interface name (e.g. 'en0', 'en1').
    Falls back to 'en0' if detection fails."""
    try:
        result = subprocess.run(
            ["networksetup", "-listallhardwareports"],
            capture_output=True, text=True, timeout=5,
        )
        lines = result.stdout.splitlines()
        for i, line in enumerate(lines):
            if "wi-fi" in line.lower() or "airport" in line.lower():
                for j in range(i + 1, min(i + 4, len(lines))):
                    m = re.match(r"\s*Device:\s*(\S+)", lines[j])
                    if m:
                        return m.group(1)
    except Exception:
        pass
    return "en0"


WIFI_IFACE: str = _detect_wifi_interface()


# --- helpers ---

def _run(cmd: list[str], timeout: int = 20) -> str:
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout
        )
        return result.stdout
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return ""


def _parse_channel_info(channel_str: str) -> tuple[str, str, int]:
    """Parse '120 (5GHz, 20MHz)' → ('120', '5 GHz', 20)"""
    m = re.match(r'(\d+)\s*\((\w+)[^,]*,\s*(\d+)MHz\)', channel_str)
    if m:
        ch_num = m.group(1)
        band   = "5 GHz" if "5" in m.group(2) else "2.4 GHz"
        width  = int(m.group(3))
        return ch_num, band, width
    # Fallback: band only, no width info
    m2 = re.match(r'(\d+)\s*\((\w+)', channel_str)
    if m2:
        ch_num = m2.group(1)
        band   = "5 GHz" if "5" in m2.group(2) else "2.4 GHz"
        return ch_num, band, 20
    # Last resort: infer from channel number
    try:
        ch = int(re.search(r'\d+', channel_str).group())
        return str(ch), "5 GHz" if ch > 14 else "2.4 GHz", 20
    except (AttributeError, ValueError):
        return channel_str, "Unknown", 20


def _estimate_max_rate(phy_mode: str, width_mhz: int) -> int:
    """Estimate theoretical single-stream max PHY rate in Mbps from PHY mode and channel width."""
    m = phy_mode.lower()
    if "ax" in m or "wifi 6" in m:
        return {20: 143, 40: 287, 80: 600, 160: 1201}.get(width_mhz, 600)
    if "ac" in m:
        return {20: 87, 40: 200, 80: 433, 160: 867}.get(width_mhz, 433)
    if "n" in m:
        return {20: 72, 40: 150}.get(width_mhz, 72)
    if "a" in m or "g" in m:
        return 54
    return 0


def _parse_signal_noise(sig_str: str) -> tuple[int, int]:
    """Parse '-70 dBm / -97 dBm' → (-70, -97)"""
    m = re.match(r'(-?\d+)\s*dBm\s*/\s*(-?\d+)\s*dBm', sig_str)
    if m:
        return int(m.group(1)), int(m.group(2))
    return 0, 0


def _rssi_quality(rssi: int) -> dict:
    """Return label, color, and 0-100 quality score for an RSSI value."""
    if rssi >= -50:
        return {"label": "Excellent", "color": "#22c55e", "score": 100}
    elif rssi >= -60:
        return {"label": "Good",      "color": "#84cc16", "score": 75}
    elif rssi >= -70:
        return {"label": "Fair",      "color": "#f59e0b", "score": 50}
    elif rssi >= -80:
        return {"label": "Poor",      "color": "#f97316", "score": 25}
    else:
        return {"label": "Very Poor", "color": "#ef4444", "score": 10}


def _parse_system_profiler() -> tuple[dict, list[dict]]:
    """
    Parse `system_profiler SPAirPortDataType`.
    Returns (current_network_props, [nearby_network_props, ...]).
    Each props dict has 'ssid' plus any keys from the indented block
    (Channel, Signal / Noise, Transmit Rate, Security, PHY Mode, etc.).

    Output structure (indentation matters):
      10sp  Status: Connected
      10sp  Current Network Information:
      12sp    SSID_NAME:
      14sp      Channel: 120 (5GHz, 20MHz)
      14sp      Signal / Noise: -70 dBm / -97 dBm
      10sp  Other Local Wi-Fi Networks:
      12sp    SSID_NAME:
      14sp      Channel: ...
    """
    raw = _run(["system_profiler", "SPAirPortDataType"], timeout=20)
    if not raw:
        return {}, []

    lines = raw.splitlines()

    status_connected = False
    current_info: dict = {}
    nearby: list[dict] = []

    section = None          # 'current' | 'current_net' | 'nearby' | 'nearby_net'
    current_ssid = None
    current_props: dict = {}
    nearby_ssid = None
    nearby_props: dict = {}

    for line in lines:
        if not line.strip():
            continue

        stripped = line.rstrip()
        content  = stripped.lstrip()
        indent   = len(stripped) - len(content)

        # Track which interface is active
        if content == "Status: Connected":
            status_connected = True
            continue

        if not status_connected:
            continue

        # A new interface block at indent 8 means we've left the connected interface
        if indent == 8 and content.endswith(":"):
            if current_ssid and current_props and not current_info:
                current_info = {"ssid": current_ssid, **current_props}
            if nearby_ssid is not None:
                nearby.append({"ssid": nearby_ssid, **nearby_props})
            break

        if content == "Current Network Information:":
            section = "current"
            continue

        if content == "Other Local Wi-Fi Networks:":
            if current_ssid and current_props:
                current_info = {"ssid": current_ssid, **current_props}
                current_ssid = None
                current_props = {}
            section = "nearby"
            continue

        if section == "current":
            if indent == 12 and content.endswith(":"):
                current_ssid = content[:-1]
                current_props = {}
                section = "current_net"

        elif section == "current_net":
            if indent == 14 and ": " in content:
                key, _, val = content.partition(": ")
                current_props[key.strip()] = val.strip()
            elif indent <= 10:
                if current_ssid:
                    current_info = {"ssid": current_ssid, **current_props}
                    current_ssid = None
                    current_props = {}
                section = None

        elif section == "nearby":
            if indent == 12 and content.endswith(":"):
                nearby_ssid = content[:-1]
                nearby_props = {}
                section = "nearby_net"

        elif section == "nearby_net":
            if indent == 14 and ": " in content:
                key, _, val = content.partition(": ")
                nearby_props[key.strip()] = val.strip()
            elif indent == 12 and content.endswith(":"):
                nearby.append({"ssid": nearby_ssid, **nearby_props})
                nearby_ssid = content[:-1]
                nearby_props = {}
            elif indent <= 10:
                if nearby_ssid is not None:
                    nearby.append({"ssid": nearby_ssid, **nearby_props})
                    nearby_ssid = None
                    nearby_props = {}
                section = None

    # Flush anything not yet saved
    if current_ssid and current_props and not current_info:
        current_info = {"ssid": current_ssid, **current_props}
    if nearby_ssid is not None:
        nearby.append({"ssid": nearby_ssid, **nearby_props})

    return current_info, nearby


# --- background poller ---
# system_profiler takes ~3-4s, so we run it in a thread and cache the result.
# All public functions read from this cache instead of calling it directly.

_cache_lock = threading.Lock()
_cached_current: dict = {}
_cached_nearby: list = []
_cache_ts: float = 0.0
_CACHE_TTL = 4.0  # seconds between system_profiler refreshes


def _refresh_cache():
    current, nearby = _parse_system_profiler()
    with _cache_lock:
        global _cached_current, _cached_nearby, _cache_ts
        _cached_current = current
        _cached_nearby  = nearby
        _cache_ts       = time.time()


def _start_background_poller():
    def _loop():
        while True:
            try:
                _refresh_cache()
            except Exception:
                pass
            time.sleep(_CACHE_TTL)

    t = threading.Thread(target=_loop, daemon=True)
    t.start()
    # Do one blocking fetch so the first request has data immediately
    _refresh_cache()


_start_background_poller()


def _get_cached() -> tuple[dict, list]:
    with _cache_lock:
        return dict(_cached_current), list(_cached_nearby)


# --- public API ---

def get_current_connection() -> dict:
    """Return stats for the currently connected WiFi network."""
    info, _ = _get_cached()

    if not info or "ssid" not in info:
        return {"connected": False}

    channel_raw            = info.get("Channel", "?")
    channel_num, band, width_mhz = _parse_channel_info(channel_raw)

    rssi, noise = _parse_signal_noise(info.get("Signal / Noise", ""))
    snr = rssi - noise if noise != 0 else 0

    try:
        tx_rate = int(info.get("Transmit Rate", 0))
    except ValueError:
        tx_rate = 0

    phy_mode = info.get("PHY Mode", "?")
    max_rate = _estimate_max_rate(phy_mode, width_mhz)
    quality  = _rssi_quality(rssi)

    return {
        "connected": True,
        "ssid":      info.get("ssid", "Unknown"),
        "bssid":     "N/A",   # system_profiler does not expose the current BSSID
        "rssi":      rssi,
        "noise":     noise,
        "snr":       snr,
        "channel":   channel_num,
        "band":      band,
        "tx_rate":   tx_rate,
        "max_rate":  max_rate,
        "mcs":       info.get("MCS Index", "?"),
        "phy_mode":  phy_mode,
        "auth":      info.get("Security", "?"),
        "quality":   quality,
        "timestamp": time.time(),
    }


def scan_networks() -> list[dict]:
    """Return list of all visible WiFi networks from system_profiler."""
    current, nearby = _get_cached()
    networks: list[dict] = []

    def _net_dict(props: dict) -> dict:
        ch_num, band, _ = _parse_channel_info(props.get("Channel", "?"))
        rssi, _         = _parse_signal_noise(props.get("Signal / Noise", ""))
        return {
            "ssid":     props.get("ssid", "Unknown"),
            "bssid":    "N/A",
            "rssi":     rssi,
            "channel":  ch_num,
            "band":     band,
            "security": props.get("Security", "?"),
            "quality":  _rssi_quality(rssi),
        }

    if current:
        networks.append(_net_dict(current))

    for net in nearby:
        networks.append(_net_dict(net))

    # Sort strongest first
    networks.sort(key=lambda n: n["rssi"], reverse=True)
    return networks


def get_channel_congestion(networks: list[dict]) -> dict:
    """
    Analyse channel utilization across all visible networks.
    Returns per-channel counts and recommendations.
    """
    channel_counts:   dict[str, int]       = {}
    channel_networks: dict[str, list[str]] = {}

    for net in networks:
        ch = net["channel"].split(",")[0].strip()
        channel_counts[ch] = channel_counts.get(ch, 0) + 1
        channel_networks.setdefault(ch, []).append(net["ssid"])

    preferred_24 = {"1", "6", "11"}
    preferred_5  = {"36", "40", "44", "48", "149", "153", "157", "161"}

    used_channels = set(channel_counts.keys())
    try:
        used_24 = {c for c in used_channels if int(c) <= 14}
        used_5  = {c for c in used_channels if int(c) >  14}
    except ValueError:
        used_24, used_5 = set(), set()

    free_24 = sorted(preferred_24 - used_24, key=int)
    free_5  = sorted(preferred_5  - used_5,  key=int)

    return {
        "channel_counts":   channel_counts,
        "channel_networks": channel_networks,
        "free_24ghz":       free_24,
        "free_5ghz":        free_5,
        "total_networks":   len(networks),
    }


def generate_recommendations(current: dict, networks: list[dict], congestion: dict) -> list[dict]:
    """
    Return a list of recommendation dicts with keys:
      priority (high/medium/low), icon, title, detail
    """
    recs = []

    if not current.get("connected"):
        return [{"priority": "high", "icon": "⚠️", "title": "Not connected to WiFi",
                 "detail": "No active WiFi connection detected."}]

    rssi     = current["rssi"]
    snr      = current["snr"]
    band     = current["band"]
    channel  = current["channel"].split(",")[0].strip()
    tx_rate  = current["tx_rate"]
    max_rate = current["max_rate"]
    auth     = current.get("auth", "?")

    # Open/unencrypted network warning
    if auth in ("None", "Open", "", "?"):
        recs.append({
            "priority": "high", "icon": "🔓",
            "title": "Connected to an open (unencrypted) network",
            "detail": f"'{current['ssid']}' has no encryption — your traffic is visible to anyone nearby. Avoid sensitive activities (banking, logins) on this network, or use a VPN.",
        })

    # Signal strength advice
    if rssi < -80:
        recs.append({
            "priority": "high", "icon": "📶",
            "title": "Very poor signal strength",
            "detail": f"Your signal is {rssi} dBm. Move closer to your router, remove physical obstructions, or add a WiFi extender/mesh node.",
        })
    elif rssi < -70:
        recs.append({
            "priority": "high", "icon": "📶",
            "title": "Poor signal strength",
            "detail": f"Signal is {rssi} dBm. Try moving closer to your router or reducing obstacles (walls, furniture, appliances) between you and it.",
        })
    elif rssi < -60:
        recs.append({
            "priority": "medium", "icon": "📶",
            "title": "Fair signal — room for improvement",
            "detail": f"Signal is {rssi} dBm. You may see better performance by repositioning closer to the router.",
        })

    # SNR advice
    if snr > 0 and snr < 15:
        recs.append({
            "priority": "high", "icon": "🔊",
            "title": "High interference / low SNR",
            "detail": f"Signal-to-noise ratio is only {snr} dB (ideal: >25 dB). Sources of interference include microwaves, baby monitors, and Bluetooth devices. Try changing your router's channel.",
        })
    elif snr > 0 and snr < 25:
        recs.append({
            "priority": "medium", "icon": "🔊",
            "title": "Moderate interference detected",
            "detail": f"SNR is {snr} dB. Reducing nearby wireless interference or switching channels may help.",
        })

    # Band advice
    if band == "2.4 GHz":
        ssid = current["ssid"]
        has_5ghz = any(
            n["band"] == "5 GHz" and (
                n["ssid"] == ssid or
                n["ssid"].replace("_5G", "") == ssid or
                n["ssid"] == ssid + "_5G" or
                n["ssid"] == ssid + "-5G"
            )
            for n in networks
        )
        if has_5ghz:
            recs.append({
                "priority": "high", "icon": "📡",
                "title": "Switch to 5 GHz band",
                "detail": f"A 5 GHz version of '{ssid}' is available. The 5 GHz band offers faster speeds and less congestion (though shorter range).",
            })
        else:
            recs.append({
                "priority": "low", "icon": "📡",
                "title": "You're on 2.4 GHz",
                "detail": "The 2.4 GHz band has longer range but is more congested and slower than 5 GHz. If your router supports 5 GHz, consider enabling it.",
            })

    # Channel congestion
    channel_counts = congestion.get("channel_counts", {})
    neighbors_on_channel = channel_counts.get(channel, 0) - 1  # exclude self
    if neighbors_on_channel >= 3:
        if band == "2.4 GHz":
            better = congestion.get("free_24ghz", [])
            suggestion = f" Try channel {better[0]}." if better else " All non-overlapping channels (1, 6, 11) are busy — consider switching to 5 GHz."
        else:
            better = congestion.get("free_5ghz", [])
            suggestion = f" Try channel {better[0]}." if better else ""
        recs.append({
            "priority": "high", "icon": "🚦",
            "title": f"Channel {channel} is congested",
            "detail": f"{neighbors_on_channel} other network(s) share your channel.{suggestion} Change the channel in your router's admin panel.",
        })
    elif neighbors_on_channel >= 1:
        recs.append({
            "priority": "low", "icon": "🚦",
            "title": f"Mild channel congestion on ch {channel}",
            "detail": f"{neighbors_on_channel} other network(s) on the same channel. Performance impact is minimal.",
        })

    # Link rate efficiency (only meaningful when max_rate is known)
    if max_rate > 0 and tx_rate > 0:
        efficiency = (tx_rate / max_rate) * 100
        if efficiency < 40:
            recs.append({
                "priority": "medium", "icon": "⚡",
                "title": "Low link speed efficiency",
                "detail": f"Current TX rate is {tx_rate} Mbps out of a maximum {max_rate} Mbps ({efficiency:.0f}%). Poor signal or interference is limiting your connection speed.",
            })

    if not recs:
        recs.append({
            "priority": "low", "icon": "✅",
            "title": "Your WiFi looks great!",
            "detail": f"Signal is {rssi} dBm with an SNR of {snr} dB. No major issues detected.",
        })

    order = {"high": 0, "medium": 1, "low": 2}
    recs.sort(key=lambda r: order.get(r["priority"], 3))
    return recs


def get_network_info() -> dict:
    """Return local network configuration: IP, subnet, gateway, DNS servers."""
    info: dict = {}

    try:
        ip = subprocess.run(
            ["ipconfig", "getifaddr", WIFI_IFACE],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
        info["local_ip"] = ip or None
    except Exception:
        info["local_ip"] = None

    try:
        subnet = subprocess.run(
            ["ipconfig", "getoption", WIFI_IFACE, "subnet_mask"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
        info["subnet"] = subnet or None
    except Exception:
        info["subnet"] = None

    try:
        out = subprocess.run(
            ["route", "-n", "get", "default"],
            capture_output=True, text=True, timeout=5,
        ).stdout
        info["gateway"] = None
        for line in out.splitlines():
            if line.strip().startswith("gateway:"):
                info["gateway"] = line.split(":", 1)[1].strip()
                break
    except Exception:
        info["gateway"] = None

    try:
        dns_raw = subprocess.run(
            ["scutil", "--dns"],
            capture_output=True, text=True, timeout=5,
        ).stdout
        servers = re.findall(r"nameserver\[\d+\]\s*:\s*(\S+)", dns_raw)
        seen, unique = set(), []
        for s in servers:
            if s not in seen and not s.startswith("127.") and s != "::1":
                seen.add(s)
                unique.append(s)
        info["dns"] = unique[:3]
    except Exception:
        info["dns"] = []

    return info
