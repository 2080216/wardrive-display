#!/usr/bin/env python3
"""
Wardrive live count display.

Polls a running Kismet instance (REST API, default http://localhost:2501) for
live radio device counts and GPS, then serves a web dashboard showing:

  - WiFi devices found
  - Bluetooth devices found (BLE + classic BT)
  - Miles driven (accumulated from the GPS track)
  - GPS status (active / no fix)

Standard library only -- no pip installs. Run it alongside Kismet, then open
http://localhost:8008 in a browser.

Config via environment (or a config.ini next to this file):
  KISMET_URL   default http://localhost:2501
  KISMET_USER  Kismet httpd username
  KISMET_PASS  Kismet httpd password
  LISTEN_PORT  default 8008
"""

import atexit
import base64
import configparser
import csv
import datetime
import json
import math
import os
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import adapters
import gpsd_sky
import rankings

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "state.json")
DRIVES_LOG = os.path.join(HERE, "drives.csv")
DRIVE_START = time.time()
DRIVE_FIELDS = [
    "ended_at", "reason", "duration_min",
    "wifi_networks", "wifi_radios", "bluetooth", "ble", "bt", "miles",
]

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
cfg = configparser.ConfigParser(interpolation=None)  # passwords may contain %
cfg.read(os.path.join(HERE, "config.ini"))


def _opt(key, default):
    env = os.environ.get(key)
    if env is not None:
        return env
    if cfg.has_option("kismet", key.lower()):
        return cfg.get("kismet", key.lower())
    return default


KISMET_URL = _opt("KISMET_URL", "http://localhost:2501").rstrip("/")
KISMET_USER = _opt("KISMET_USER", "")
KISMET_PASS = _opt("KISMET_PASS", "")
LISTEN_PORT = int(_opt("LISTEN_PORT", "8008"))
POLL_SECONDS = float(_opt("POLL_SECONDS", "1.0"))
SKY = gpsd_sky.Sky(_opt("GPSD_HOST", "localhost"), int(_opt("GPSD_PORT", "2947")))


def _site_opt(section, key):
    env = os.environ.get(f"{section}_{key}".upper())
    if env is not None:
        return env.strip()
    if cfg.has_option(section, key):
        return cfg.get(section, key).strip()
    return ""


def save_site_config(section, values):
    """Set keys in one config.ini section, keeping comments and other sections."""
    path = os.path.join(HERE, "config.ini")
    try:
        with open(path) as fh:
            lines = fh.read().splitlines()
    except FileNotFoundError:
        lines = []
    todo = dict(values)
    out, in_sec, sec_end = [], False, None
    for line in lines:
        st = line.strip()
        if st.startswith("[") and st.endswith("]"):
            if in_sec:
                sec_end = len(out)
            in_sec = st[1:-1].strip().lower() == section
            out.append(line)
            continue
        if in_sec and "=" in st and not st.startswith(("#", ";")):
            k = st.split("=", 1)[0].strip().lower()
            if k in todo:
                out.append(f"{k} = {todo.pop(k)}")
                continue
        out.append(line)
    if in_sec:
        sec_end = len(out)
    extra = [f"{k} = {v}" for k, v in todo.items()]
    if extra:
        if sec_end is None:
            out += (["", f"[{section}]"] if out else [f"[{section}]"]) + extra
        else:
            while sec_end > 0 and not out[sec_end - 1].strip():
                sec_end -= 1  # insert before the blank gap between sections
            out[sec_end:sec_end] = extra
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        fh.write("\n".join(out) + "\n")
    os.chmod(tmp, 0o600)  # holds API keys / a password
    os.replace(tmp, path)


# Leaderboard accounts (all optional) -- see rankings.py.
RANKINGS = rankings.Rankings(
    {
        "wigle": (_site_opt("wigle", "api_name"), _site_opt("wigle", "api_token")),
        "wdgwars": (_site_opt("wdgwars", "api_key"),),
        "wardrift": (_site_opt("wardrift", "username"), _site_opt("wardrift", "password")),
    },
    refresh_seconds=float(_site_opt("rankings", "refresh_seconds") or 1800),
    save=save_site_config,
)

# ---------------------------------------------------------------------------
# Shared live state
# ---------------------------------------------------------------------------
state = {
    "online": False,          # is Kismet reachable
    "error": "",              # last connection error (if any)
    "wifi": 0,                # WiFi networks (access points) -- deduped
    "wifi_devices": 0,        # all 802.11 radios seen (APs + clients + random MACs)
    "bluetooth": 0,           # ble + bt
    "ble": 0,
    "bt": 0,
    "other": 0,
    "miles": 0.0,             # accumulated this session file
    "gps_fix": 0,             # 0 none, 2 = 2D, 3 = 3D
    "gps_active": False,
    "lat": None,
    "lon": None,
    "speed_mph": 0.0,
    "updated": 0,             # unix ts of last successful poll
    "paused": False,          # live feed paused by the user
}
_lock = threading.Lock()
_server = None               # set in main(), used by /api/stop
_last_point = None  # (lat, lon) of previous valid fix, for distance accumulation


def load_state():
    try:
        with open(STATE_FILE) as fh:
            saved = json.load(fh)
        state["miles"] = float(saved.get("miles", 0.0))
    except Exception:
        pass


def save_state():
    try:
        with open(STATE_FILE, "w") as fh:
            json.dump({"miles": state["miles"]}, fh)
    except Exception:
        pass


_last_log_ts = 0.0


def log_drive(reason="manual"):
    """Append the current totals to drives.csv. Skips empty drives."""
    global _last_log_ts
    with _lock:
        if not state["updated"] or (state["wifi"] == 0 and state["bluetooth"] == 0):
            return None  # nothing meaningful to record
        row = {
            "ended_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "reason": reason,
            "duration_min": round((time.time() - DRIVE_START) / 60, 1),
            "wifi_networks": state["wifi"],
            "wifi_radios": state["wifi_devices"],
            "bluetooth": state["bluetooth"],
            "ble": state["ble"],
            "bt": state["bt"],
            "miles": round(state["miles"], 2),
        }
    try:
        new = not os.path.exists(DRIVES_LOG)
        with open(DRIVES_LOG, "a", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=DRIVE_FIELDS)
            if new:
                w.writeheader()
            w.writerow(row)
        _last_log_ts = time.time()
        return row
    except Exception:
        return None


def read_drives(limit=50):
    if not os.path.exists(DRIVES_LOG):
        return []
    try:
        with open(DRIVES_LOG, newline="") as fh:
            rows = list(csv.DictReader(fh))
        return rows[-limit:][::-1]  # most recent first
    except Exception:
        return []


def drive_totals():
    """Sum WiFi/Bluetooth/miles across every logged drive."""
    t = {"count": 0, "wifi": 0, "bluetooth": 0, "miles": 0.0}
    for r in read_drives(limit=10 ** 9):
        t["count"] += 1
        for key, field, cast in (
            ("wifi", "wifi_networks", int),
            ("bluetooth", "bluetooth", int),
            ("miles", "miles", float),
        ):
            try:
                t[key] += cast(float(r.get(field, 0) or 0))
            except (TypeError, ValueError):
                pass
    t["miles"] = round(t["miles"], 1)
    return t


def log_on_exit():
    # Auto-record the final count when the display stops (e.g. Ctrl-C),
    # unless a manual log happened in the last few seconds.
    if time.time() - _last_log_ts > 5:
        log_drive("shutdown")


atexit.register(log_on_exit)


# ---------------------------------------------------------------------------
# Kismet client
# ---------------------------------------------------------------------------
def kismet_get(path):
    url = KISMET_URL + path
    req = urllib.request.Request(url)
    if KISMET_USER:
        token = base64.b64encode(f"{KISMET_USER}:{KISMET_PASS}".encode()).decode()
        req.add_header("Authorization", "Basic " + token)
    with urllib.request.urlopen(req, timeout=4) as resp:
        return json.loads(resp.read().decode())


def kismet_post(path, payload, timeout=25):
    """Run a Kismet command (.cmd). Raises RuntimeError with Kismet's message."""
    body = urllib.parse.urlencode({"json": json.dumps(payload)}).encode()
    req = urllib.request.Request(KISMET_URL + path, data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    if KISMET_USER:
        token = base64.b64encode(f"{KISMET_USER}:{KISMET_PASS}".encode()).decode()
        req.add_header("Authorization", "Basic " + token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        text = (e.read() or b"").decode(errors="replace")
        text = re.sub(r"<[^>]+>", " ", text)  # Kismet errors may be HTML
        text = " ".join(text.split())[:300]
        if e.code in (401, 403):
            raise RuntimeError("Kismet refused the login -- check KISMET_USER / KISMET_PASS")
        raise RuntimeError(text or f"Kismet HTTP {e.code}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Kismet not reachable ({e.reason})")


def _count_phys(phys):
    """Sum device counts per radio, tolerant of Kismet field-name variants."""
    wifi = ble = bt = other = 0
    for p in phys:
        name = (p.get("kismet.phy.phy_name") or p.get("phyname") or "").lower()
        count = (
            p.get("kismet.phy.device_count")
            or p.get("devices")
            or 0
        )
        try:
            count = int(count)
        except (TypeError, ValueError):
            count = 0
        if "802.11" in name or "wi-fi" in name or "wifi" in name:
            wifi += count
        elif "btle" in name or "ble" in name:
            ble += count
        elif "bluetooth" in name or name == "bt":
            bt += count
        else:
            other += count
    return wifi, ble, bt, other


def haversine_miles(a_lat, a_lon, b_lat, b_lon):
    r = 3958.7613  # earth radius, miles
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    dp = math.radians(b_lat - a_lat)
    dl = math.radians(b_lon - a_lon)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(h)))


def poll_loop():
    global _last_point
    while True:
        with _lock:
            paused = state["paused"]
        if paused:
            _last_point = None  # don't bridge distance across the pause gap
            time.sleep(POLL_SECONDS)
            continue
        try:
            phys = kismet_get("/phy/all_phys.json")
            if isinstance(phys, dict):
                phys = phys.get("phys", []) or list(phys.values())
            wifi_radios, ble, bt, other = _count_phys(phys)

            # WiFi "networks found" = access points only (deduped), not every
            # client/randomized-MAC radio. Kismet tracks this in a device view.
            networks = None
            try:
                views = kismet_get("/devices/views/all_views.json")
                for v in views:
                    if v.get("kismet.devices.view.id") == "phydot11_accesspoints":
                        networks = int(v.get("kismet.devices.view.size", 0))
                        break
            except Exception:
                networks = None
            if networks is None:
                networks = wifi_radios  # fallback if the view isn't available

            loc = kismet_get("/gps/location.json")
            fix = int(loc.get("kismet.common.location.fix", 0) or 0)
            geo = loc.get("kismet.common.location.geopoint")  # [lon, lat]
            lat = lon = None
            if isinstance(geo, (list, tuple)) and len(geo) == 2:
                lon, lat = float(geo[0]), float(geo[1])
            else:
                lat = loc.get("kismet.common.location.lat")
                lon = loc.get("kismet.common.location.lon")
                lat = float(lat) if lat not in (None, 0) else None
                lon = float(lon) if lon not in (None, 0) else None
            speed_ms = float(loc.get("kismet.common.location.speed", 0) or 0)

            with _lock:
                state["online"] = True
                state["error"] = ""
                state["wifi"] = networks
                state["wifi_devices"] = wifi_radios
                state["ble"] = ble
                state["bt"] = bt
                state["bluetooth"] = ble + bt
                state["other"] = other
                state["gps_fix"] = fix
                state["gps_active"] = fix >= 2 and lat is not None
                state["lat"] = lat
                state["lon"] = lon
                state["speed_mph"] = round(speed_ms * 2.2369363, 1)
                state["updated"] = int(time.time())

                # Accumulate distance between successive valid fixes.
                if state["gps_active"] and lat is not None:
                    if _last_point is not None:
                        d = haversine_miles(_last_point[0], _last_point[1], lat, lon)
                        # Ignore GPS jitter (<2 m) and glitch jumps (>0.5 mi/poll).
                        if 0.00124 < d < 0.5:
                            state["miles"] = round(state["miles"] + d, 3)
                    _last_point = (lat, lon)
                else:
                    _last_point = None
            save_state()
        except urllib.error.HTTPError as e:
            with _lock:
                state["online"] = False
                if e.code in (401, 403):
                    state["error"] = "Kismet auth failed -- set KISMET_USER / KISMET_PASS"
                else:
                    state["error"] = f"Kismet HTTP {e.code}"
        except Exception as e:
            with _lock:
                state["online"] = False
                state["error"] = f"Kismet not reachable ({e.__class__.__name__})"
        time.sleep(POLL_SECONDS)


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quiet
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _local_json(self):
        """Body of a state-changing request, or None (and an error sent).
        Only from this machine, and only as JSON -- a foreign web page can't
        send that here without a CORS preflight this server never grants."""
        if self.client_address[0] not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            self._send(403, json.dumps({"ok": False, "error": "only from this computer"}))
            return None
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            self._send(415, json.dumps({"ok": False, "error": "JSON only"}))
            return None
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(min(n, 65536)) or b"{}")
        except ValueError:
            body = {}
        return body if isinstance(body, dict) else {}

    def do_POST(self):
        if self.path == "/api/reset":
            with _lock:
                state["miles"] = 0.0
            save_state()
            self._send(200, json.dumps({"ok": True}))
        elif self.path == "/api/log-drive":
            row = log_drive("manual")
            self._send(200, json.dumps({"ok": True, "logged": row is not None, "drive": row}))
        elif self.path == "/api/pause":
            with _lock:
                state["paused"] = not state["paused"]
                paused = state["paused"]
            self._send(200, json.dumps({"ok": True, "paused": paused}))
        elif self.path in ("/api/rankings/account", "/api/rankings/remove"):
            body = self._local_json()
            if body is None:
                return
            site = str(body.get("site") or "")
            if self.path.endswith("/remove"):
                ok, msg = RANKINGS.clear_credentials(site)
            else:
                ok, msg = RANKINGS.set_credentials(site, body.get("values") or {})
            self._send(200, json.dumps({"ok": ok, "message": msg}))
        elif self.path == "/api/adapters/toggle":
            body = self._local_json()
            if body is None:
                return
            try:
                ok, msg = adapters.set_active(str(body.get("name") or ""), bool(body.get("on")),
                                              kismet_get, kismet_post)
            except RuntimeError as e:
                ok, msg = False, str(e)
            except Exception as e:
                ok, msg = False, f"Kismet error ({e.__class__.__name__})"
            self._send(200, json.dumps({"ok": ok, "message": msg}))
        elif self.path == "/api/rankings/refresh":
            started = RANKINGS.request_refresh()
            self._send(200, json.dumps({"ok": True, "started": started}))
        elif self.path == "/api/stop":
            row = log_drive("stop")
            kismet = kill_kismet()
            threading.Thread(target=_shutdown_server, daemon=True).start()
            self._send(200, json.dumps({
                "ok": True, "stopping": True,
                "logged": row is not None, "kismet": kismet,
            }))
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def do_GET(self):
        if self.path == "/" or self.path == "/index.html":
            try:
                with open(os.path.join(HERE, "index.html"), "rb") as fh:
                    self._send(200, fh.read(), "text/html; charset=utf-8")
            except FileNotFoundError:
                self._send(500, "index.html missing", "text/plain")
        elif self.path.startswith("/api/stats"):
            with _lock:
                body = dict(state, kismet_url=KISMET_URL)
            body["sky"] = SKY.snapshot()
            self._send(200, json.dumps(body))
        elif self.path.startswith("/api/adapters"):
            with _lock:
                online = state["online"]
            self._send(200, json.dumps(adapters.collect(kismet_get, online, kismet_post)))
        elif self.path.startswith("/api/rankings"):
            self._send(200, json.dumps(RANKINGS.snapshot()))
        elif self.path.startswith("/api/drives"):
            self._send(200, json.dumps({"drives": read_drives(), "totals": drive_totals()}))
        else:
            self._send(404, json.dumps({"error": "not found"}))


def _kismet_running():
    try:
        return subprocess.run(
            ["pgrep", "-x", "kismet"], stdout=subprocess.DEVNULL, timeout=4
        ).returncode == 0
    except Exception:
        return False


def kill_kismet():
    """Stop Kismet. Returns 'killed', 'not_running', or 'no_sudo'.

    Tries a plain `pkill` first -- works when Kismet runs un-privileged (the
    setcap setup). If Kismet is running as root, falls back to passwordless
    sudo, which needs the rule in deploy/wardrive-kismet.sudoers.
    """
    if not _kismet_running():
        return "not_running"
    # 1) As the current user (Kismet running as us).
    try:
        subprocess.run(["/usr/bin/pkill", "-x", "kismet"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    except Exception:
        pass
    time.sleep(0.3)
    if not _kismet_running():
        return "killed"
    # 2) Kismet is privileged -- try passwordless sudo.
    try:
        subprocess.run(["sudo", "-n", "/usr/bin/pkill", "-x", "kismet"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    except Exception:
        pass
    time.sleep(0.3)
    return "killed" if not _kismet_running() else "no_sudo"


def _shutdown_server():
    time.sleep(0.25)  # let the HTTP response flush first
    if _server is not None:
        _server.shutdown()


def main():
    global _server
    load_state()
    t = threading.Thread(target=poll_loop, daemon=True)
    t.start()
    RANKINGS.start()
    SKY.start()
    srv = ThreadingHTTPServer(("0.0.0.0", LISTEN_PORT), Handler)
    _server = srv
    print(f"Wardrive display: http://localhost:{LISTEN_PORT}")
    print(f"Polling Kismet at {KISMET_URL} every {POLL_SECONDS}s")
    if not KISMET_USER:
        print("NOTE: KISMET_USER/KISMET_PASS not set -- the API may reject requests.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
