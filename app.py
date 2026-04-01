"""
WiFi Dashboard — Flask backend
Run with:  python app.py
"""

import json
import os
import re
import shutil
import subprocess
import time
import threading
import urllib.request
from flask import Flask, jsonify, render_template, Response, request, stream_with_context

# Tailscale CLI — macOS app bundle path, fall back to PATH
TAILSCALE_CLI = (
    "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
    if os.path.exists("/Applications/Tailscale.app/Contents/MacOS/Tailscale")
    else shutil.which("tailscale") or "tailscale"
)

import wifi_scanner as ws
import speed_test as st
import latency as lt
import ai_optimizer as ai

app = Flask(__name__)
st.start()
lt.start()

# --- scan cache (network scan is slow ~3-5s, cache for 30s) ---
_scan_cache: dict = {"data": [], "ts": 0}
_scan_lock = threading.Lock()
SCAN_TTL = 30  # seconds


def _cached_scan() -> list[dict]:
    with _scan_lock:
        if time.time() - _scan_cache["ts"] > SCAN_TTL:
            _scan_cache["data"] = ws.scan_networks()
            _scan_cache["ts"] = time.time()
        return _scan_cache["data"]


# --- routes ---

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/current")
def api_current():
    """Current WiFi connection stats."""
    return jsonify(ws.get_current_connection())


@app.route("/api/scan")
def api_scan():
    """Scan for nearby networks (cached 30s)."""
    networks = _cached_scan()
    congestion = ws.get_channel_congestion(networks)
    return jsonify({"networks": networks, "congestion": congestion})


@app.route("/api/recommendations")
def api_recommendations():
    """Generate improvement recommendations."""
    current = ws.get_current_connection()
    networks = _cached_scan()
    congestion = ws.get_channel_congestion(networks)
    recs = ws.generate_recommendations(current, networks, congestion)
    return jsonify({"recommendations": recs})


@app.route("/api/stream")
def api_stream():
    """
    Server-Sent Events endpoint — pushes current RSSI every 2 seconds.
    Used by the real-time signal graph.
    """
    def generate():
        while True:
            data  = ws.get_current_connection()
            speed = st.get_speed()
            payload = json.dumps({
                "rssi":      data.get("rssi", 0),
                "noise":     data.get("noise", 0),
                "snr":       data.get("snr", 0),
                "tx_rate":   data.get("tx_rate", 0),
                "connected": data.get("connected", False),
                "speed":     speed,
                "latency":   lt.get_latency(),
                "ts":        time.time(),
            })
            yield f"data: {payload}\n\n"
            time.sleep(1)

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.route("/api/gateway")
def api_gateway():
    """Detect the default gateway IP for the router admin link."""
    try:
        out = subprocess.run(
            ["route", "-n", "get", "default"],
            capture_output=True, text=True, timeout=5
        ).stdout
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("gateway:"):
                ip = line.split(":", 1)[1].strip()
                return jsonify({"gateway": ip, "url": f"http://{ip}"})
    except Exception:
        pass
    return jsonify({"gateway": None, "url": None})


@app.route("/api/wifi/status")
def api_wifi_status():
    """Return current WiFi power state."""
    try:
        out = subprocess.run(
            ["networksetup", "-getairportpower", ws.WIFI_IFACE],
            capture_output=True, text=True, timeout=5
        ).stdout
        return jsonify({"powered": "On" in out})
    except Exception:
        return jsonify({"powered": None})


@app.route("/api/wifi/power", methods=["POST"])
def api_wifi_power():
    """Turn WiFi on or off. Body: {"state": "on"|"off"}"""
    data = request.get_json() or {}
    state = data.get("state", "").lower()
    if state not in ("on", "off"):
        return jsonify({"error": "state must be 'on' or 'off'"}), 400
    try:
        subprocess.run(
            ["networksetup", "-setairportpower", ws.WIFI_IFACE, state],
            capture_output=True, text=True, timeout=10
        )
        return jsonify({"ok": True, "state": state})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/connect", methods=["POST"])
def api_connect():
    """Connect to a WiFi network. Body: {"ssid": "...", "password": "..."}"""
    data = request.get_json() or {}
    ssid = data.get("ssid", "").strip()
    password = data.get("password", "").strip()
    if not ssid:
        return jsonify({"error": "ssid required"}), 400

    cmd = ["networksetup", "-setairportnetwork", ws.WIFI_IFACE, ssid]
    if password:
        cmd.append(password)

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        stderr = result.stderr.strip()
        if result.returncode == 0 and not stderr:
            return jsonify({"ok": True})
        return jsonify({"error": stderr or "Connection failed"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/speedtest")
def api_speedtest():
    """Return latest speed test result."""
    return jsonify(st.get_speed())


@app.route("/api/network")
def api_network():
    """Return local network config: IP, subnet, gateway, DNS."""
    return jsonify(ws.get_network_info())


@app.route("/api/latency")
def api_latency():
    """Return cached latency readings."""
    return jsonify(lt.get_latency())


@app.route("/api/ping", methods=["POST"])
def api_ping():
    """Ping a host. Body: {"host": "...", "count": 4}"""
    data = request.get_json() or {}
    host = data.get("host", "").strip()
    if not host:
        return jsonify({"error": "host required"}), 400
    if not re.match(r'^[a-zA-Z0-9.\-_]+$', host):
        return jsonify({"error": "invalid host"}), 400

    count = min(max(int(data.get("count", 4)), 1), 10)
    try:
        out = subprocess.run(
            ["ping", "-c", str(count), "-t", "5", host],
            capture_output=True, text=True, timeout=count * 6 + 5,
        ).stdout
        packets_m = re.search(r'(\d+) packets transmitted, (\d+) packets received', out)
        rtt_m     = re.search(r'round-trip[^=]+=\s*([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+)', out)
        transmitted = int(packets_m.group(1)) if packets_m else count
        received    = int(packets_m.group(2)) if packets_m else 0
        return jsonify({
            "host":        host,
            "transmitted": transmitted,
            "received":    received,
            "loss_pct":    round((1 - received / max(transmitted, 1)) * 100),
            "min_ms":      float(rtt_m.group(1)) if rtt_m else None,
            "avg_ms":      float(rtt_m.group(2)) if rtt_m else None,
            "max_ms":      float(rtt_m.group(3)) if rtt_m else None,
        })
    except subprocess.TimeoutExpired:
        return jsonify({"host": host, "error": "timeout"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# --- Smart Connect AI ---

@app.route("/api/ai/status")
def api_ai_status():
    """Return Smart Connect optimizer state."""
    return jsonify(ai.get_state())


@app.route("/api/ai/toggle", methods=["POST"])
def api_ai_toggle():
    """Enable or disable Smart Connect. Body: {"enabled": true|false}"""
    data    = request.get_json() or {}
    enabled = bool(data.get("enabled", False))
    if enabled:
        ai.enable()
    else:
        ai.disable()
    return jsonify({"ok": True, "enabled": enabled})


# --- VPN / Tailscale helpers ---

def _tailscale_json_status():
    """Run `tailscale status --json` and return parsed dict, or None on error."""
    try:
        out = subprocess.run(
            [TAILSCALE_CLI, "status", "--json"],
            capture_output=True, text=True, timeout=5
        ).stdout
        return json.loads(out)
    except Exception:
        return None


def _get_tailscale_status():
    """Return Tailscale VPN status dict, or None if not installed."""
    if not os.path.exists(TAILSCALE_CLI):
        return None
    data = _tailscale_json_status()
    if data is None:
        return None
    connected = data.get("BackendState") == "Running"
    ips = data.get("TailscaleIPs", [])
    ip = next((i for i in ips if ":" not in i), None)  # first IPv4
    return {"type": "tailscale", "name": "Tailscale", "connected": connected, "ip": ip}


def _get_system_vpn_status():
    """Return first macOS system VPN service status, or None if none configured."""
    try:
        out = subprocess.run(
            ["scutil", "--nc", "list"],
            capture_output=True, text=True, timeout=5
        ).stdout
        vpn_protocols = {"ipsec", "ikev2", "l2tp", "pptp", "vpn"}
        for line in out.splitlines():
            m = re.match(r'^\*?\s*([A-Fa-f0-9-]{36})\s+(\S+)\s+"([^"]+)"', line.strip())
            if not m:
                continue
            uuid, proto, name = m.groups()
            if any(p in proto.lower() for p in vpn_protocols):
                status_out = subprocess.run(
                    ["scutil", "--nc", "status", uuid],
                    capture_output=True, text=True, timeout=5
                ).stdout
                connected = "Connected" in status_out
                return {
                    "type": "system",
                    "name": name,
                    "service_id": uuid,
                    "connected": connected,
                    "ip": None,
                }
    except Exception:
        pass
    return None


@app.route("/api/vpn/status")
def api_vpn_status():
    """Return VPN status — checks Tailscale first, then macOS system VPN."""
    status = _get_tailscale_status() or _get_system_vpn_status()
    if status:
        return jsonify({"available": True, **status})
    return jsonify({"available": False})


@app.route("/api/vpn/toggle", methods=["POST"])
def api_vpn_toggle():
    """Connect or disconnect VPN. Body: {"action": "connect"|"disconnect"}"""
    data = request.get_json() or {}
    action = data.get("action", "").lower()
    if action not in ("connect", "disconnect"):
        return jsonify({"error": "action must be 'connect' or 'disconnect'"}), 400

    if os.path.exists(TAILSCALE_CLI):
        cmd = [TAILSCALE_CLI, "up"] if action == "connect" else [TAILSCALE_CLI, "down"]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            return jsonify({"ok": True, "output": result.stdout.strip()})
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    else:
        service_id = data.get("service_id") or (
            (_get_system_vpn_status() or {}).get("service_id")
        )
        if not service_id:
            return jsonify({"error": "No VPN service found"}), 404
        verb = "start" if action == "connect" else "stop"
        try:
            subprocess.run(
                ["scutil", "--nc", verb, service_id],
                capture_output=True, text=True, timeout=30
            )
            return jsonify({"ok": True})
        except Exception as e:
            return jsonify({"error": str(e)}), 500


@app.route("/api/tailscale/status")
def api_tailscale_status():
    """Return rich Tailscale status: self info, peers, tailnet, health."""
    if not os.path.exists(TAILSCALE_CLI):
        return jsonify({"available": False, "error": "Tailscale not installed"})

    data = _tailscale_json_status()
    if data is None:
        return jsonify({"available": False, "error": "Could not reach Tailscale daemon"})

    backend = data.get("BackendState", "Stopped")
    connected = backend == "Running"
    self_info = data.get("Self", {})
    ips = data.get("TailscaleIPs", [])
    ipv4 = next((i for i in ips if ":" not in i), None)

    peers = []
    for peer in (data.get("Peer") or {}).values():
        peer_ips = peer.get("TailscaleIPs", [])
        peer_ipv4 = next((i for i in peer_ips if ":" not in i), None)
        peers.append({
            "id":           peer.get("ID"),
            "hostname":     peer.get("HostName", ""),
            "dns_name":     peer.get("DNSName", "").rstrip("."),
            "os":           peer.get("OS", ""),
            "ip":           peer_ipv4,
            "online":       peer.get("Online", False),
            "active":       peer.get("Active", False),
            "exit_node":    peer.get("ExitNode", False),
            "exit_node_option": peer.get("ExitNodeOption", False),
            "rx_bytes":     peer.get("RxBytes", 0),
            "tx_bytes":     peer.get("TxBytes", 0),
            "relay":        peer.get("Relay", ""),
            "last_handshake": peer.get("LastHandshake", ""),
        })

    tailnet = (data.get("CurrentTailnet") or {}).get("Name", "")
    health = data.get("Health") or []
    self_exit = self_info.get("ExitNode", False)

    return jsonify({
        "available":     True,
        "connected":     connected,
        "backend_state": backend,
        "ip":            ipv4,
        "hostname":      self_info.get("HostName", ""),
        "dns_name":      self_info.get("DNSName", "").rstrip("."),
        "tailnet":       tailnet,
        "health":        health,
        "self_exit_node": self_exit,
        "peers":         peers,
    })


@app.route("/api/tailscale/exit-node", methods=["POST"])
def api_tailscale_exit_node():
    """Set or clear exit node. Body: {"ip": "100.x.x.x"} or {"ip": ""}"""
    if not os.path.exists(TAILSCALE_CLI):
        return jsonify({"error": "Tailscale not installed"}), 404

    data = request.get_json() or {}
    ip = data.get("ip", "").strip()

    try:
        if ip:
            cmd = [TAILSCALE_CLI, "set", "--exit-node", ip]
        else:
            cmd = [TAILSCALE_CLI, "set", "--exit-node="]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if result.returncode != 0:
            err = result.stderr.strip() or result.stdout.strip()
            return jsonify({"error": err or "Failed to set exit node"}), 500
        return jsonify({"ok": True, "exit_node": ip or None})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/tailscale/exit-nodes")
def api_tailscale_exit_nodes():
    """List available Tailscale exit nodes (peers + Mullvad if configured)."""
    if not os.path.exists(TAILSCALE_CLI):
        return jsonify({"available": False, "nodes": []})
    try:
        out = subprocess.run(
            [TAILSCALE_CLI, "exit-node", "list", "--json"],
            capture_output=True, text=True, timeout=10
        )
        if out.returncode == 0 and out.stdout.strip():
            nodes_raw = json.loads(out.stdout)
            nodes = []
            for n in (nodes_raw or []):
                ips = n.get("TailscaleIPs") or []
                ipv4 = next((i for i in ips if ":" not in i), None)
                nodes.append({
                    "ip":       ipv4,
                    "hostname": n.get("HostName", ""),
                    "country":  n.get("Location", {}).get("Country", "") if n.get("Location") else "",
                    "country_code": n.get("Location", {}).get("CountryCode", "") if n.get("Location") else "",
                    "city":     n.get("Location", {}).get("City", "") if n.get("Location") else "",
                    "online":   n.get("Online", False),
                    "priority": n.get("Location", {}).get("Priority", 0) if n.get("Location") else 0,
                })
            return jsonify({"available": True, "nodes": nodes})
    except Exception:
        pass

    # Fallback: parse peers from status that advertise ExitNodeOption=true
    data = _tailscale_json_status()
    if not data:
        return jsonify({"available": True, "nodes": []})
    nodes = []
    for peer in (data.get("Peer") or {}).values():
        if peer.get("ExitNodeOption"):
            peer_ips = peer.get("TailscaleIPs", [])
            ipv4 = next((i for i in peer_ips if ":" not in i), None)
            nodes.append({
                "ip":       ipv4,
                "hostname": peer.get("HostName", ""),
                "country":  "",
                "country_code": "",
                "city":     "",
                "online":   peer.get("Online", False),
                "priority": 0,
            })
    return jsonify({"available": True, "nodes": nodes})


# --- Public IP / Location ---

_location_cache: dict = {"data": None, "ts": 0}
_location_lock = threading.Lock()
LOCATION_TTL = 60  # seconds


@app.route("/api/location")
def api_location():
    """Return public IP and geolocation (city, region, country, ISP). Cached 60s."""
    with _location_lock:
        if time.time() - _location_cache["ts"] < LOCATION_TTL and _location_cache["data"]:
            return jsonify(_location_cache["data"])

    try:
        import ssl
        try:
            import certifi
            ctx = ssl.create_default_context(cafile=certifi.where())
        except ImportError:
            # macOS: try system certs, fall back to unverified for local dashboard
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE

        req = urllib.request.Request(
            "https://ipinfo.io/json",
            headers={"Accept": "application/json", "User-Agent": "wifi-dashboard/1.0"},
        )
        with urllib.request.urlopen(req, timeout=5, context=ctx) as resp:
            raw = json.loads(resp.read().decode())

        # Parse "lat,lon" from loc field
        lat, lon = None, None
        if raw.get("loc"):
            parts = raw["loc"].split(",")
            if len(parts) == 2:
                lat, lon = float(parts[0]), float(parts[1])

        result = {
            "ip":       raw.get("ip"),
            "city":     raw.get("city"),
            "region":   raw.get("region"),
            "country":  raw.get("country"),
            "org":      raw.get("org"),      # e.g. "AS7922 Comcast Cable"
            "timezone": raw.get("timezone"),
            "lat":      lat,
            "lon":      lon,
        }
        with _location_lock:
            _location_cache["data"] = result
            _location_cache["ts"]   = time.time()
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.errorhandler(404)
def not_found(e):
    return jsonify({"error": "Not found"}), 404


@app.errorhandler(405)
def method_not_allowed(e):
    return jsonify({"error": "Method not allowed"}), 405


if __name__ == "__main__":
    print(f"WiFi Dashboard running at http://localhost:5000 (interface: {ws.WIFI_IFACE})")
    app.run(debug=False, host="0.0.0.0", port=5000, threaded=True)
