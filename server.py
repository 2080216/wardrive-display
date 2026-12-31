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
import signal
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import adapters
import gpsd_sky
import lora
import netinfo
import engage
import watchlist
import threats
import drones
import allowlist
import footprint
import daylog
import radiolog
import wdgupload
import csvupload
import logshelf
import battery
import totals
import rankings
import tiles
import foxhunt
import devid
import radios

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "state.json")
TRACK_FILE = os.path.join(HERE, "track.json")
SUPERVISE_FILE = os.path.join(HERE, "supervise.json")  # written by bin/kismet-supervise.py
# bin/start-wardrive.sh opens the dashboard first and starts Kismet once this file
# exists: the Start button makes it (scan_start). Unset when run without the launcher.
START_FILE = os.environ.get("WARDRIVE_START_FILE", "")
DRIVES_LOG = os.path.join(HERE, "drives.csv")
# Devices the user has chosen to ignore in detections (git-ignored).
allowlist.init(os.path.join(HERE, "whitelist.json"))
DRIVE_START = time.time()
# state["miles"] is THIS wardrive's distance: it starts at 0 each launch (a
# new wardrive) and on Reset. state["total_miles"] is the lifetime odometer and
# persists across every wardrive. A logged drive records the miles since launch
# or the last Reset (state["miles"] - _drive_start_miles, the latter staying 0).
_drive_start_miles = 0.0
# Distance only adds up while the GPS says we're moving. Parked, the fix
# wanders 5-15 m (HDOP 3-4 on this receiver), well past the 2 m jitter floor,
# and added ~0.06 mi in 20 minutes on 2026-12-22.
MOVING_MPH = 2.0
DRIVE_FIELDS = [
    "ended_at", "reason", "duration_min",
    "wifi_networks", "wifi_radios", "bluetooth", "ble", "bt", "miles",
]

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
cfg = configparser.ConfigParser(interpolation=None)  # passwords may contain %
cfg.read(os.path.join(HERE, "config.ini"))
adapters.WIFI_BANDS = adapters.parse_bands(
    cfg.get("capture", "wifi_bands", fallback="2.4, 5"))  # same as the supervisor
adapters.SHORT_CHANNELS = adapters.parse_channel_set(cfg.get("capture", "channel_set", fallback=""))
adapters.HOP_RATES = adapters.parse_hop_rates(cfg.get("capture", "hop_rates", fallback=""))
adapters.CAPTURE_EXCLUDE = [x for x in re.split(r"[,\s]+", cfg.get(
    "capture", "exclude", fallback="wlan0, rtw88_8822bu, hci_uart_bcm")) if x]  # same as the supervisor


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
TILES = tiles.TileCache(
    os.path.expanduser(_opt("TILE_CACHE", os.path.join(HERE, "tile-cache"))),
    float(_opt("TILE_CACHE_MB", "500")),
)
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
    "wifi_sig": [],           # recent per-AP signal bars [{s:dBm, f:flagged}], strongest first
    "miles": 0.0,             # distance for THIS wardrive (resets each launch / Reset)
    "total_miles": 0.0,       # lifetime distance across every wardrive (persists)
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

# Surveillance / pentest devices flagged in what Kismet sees (watchlist.py).
WATCH_SECONDS = 4          # how often to re-scan device lists
WATCH_KEEP = 600           # forget a flagged device this many seconds after it was last heard
_watch = {"devices": {}, "updated": 0, "seq": 0}
_watch_lock = threading.Lock()


def watch_summary():
    """A small, current list of flagged devices for the stats poll and the banner."""
    now = int(time.time())
    with _watch_lock:
        items = [d for d in _watch["devices"].values() if now - d["last"] <= WATCH_KEEP]
        seq = _watch["seq"]
    items.sort(key=lambda d: (d["sev"] != "high", -d["last"]))
    cats = {}
    for d in items:
        cats[d["cat"]] = cats.get(d["cat"], 0) + 1
    return {"count": len(items), "cats": cats, "seq": seq, "items": items[:40]}


def watch_scan_loop():
    """Flag Flock/Axon/Pineapple/Ring/Motorola devices among Kismet's Bluetooth and WiFi."""
    while True:
        time.sleep(WATCH_SECONDS)
        with _lock:
            online, paused = state["online"], state["paused"]
            gps_active = state["gps_active"]
            glat, glon = state["lat"], state["lon"]
        if not online or paused:
            continue
        found = []
        for fetch, phy in ((bluetooth_devices, "bt"), (wifi_networks, "wifi")):
            try:
                found += [(d, phy) for d in fetch() if d.get("watch")]
            except (RuntimeError, ValueError, OSError):
                continue
        now = int(time.time())
        with _watch_lock:
            devs, newly = _watch["devices"], 0
            seen_now = set()
            for d, phy in found:
                mac = d.get("mac") or ""
                if not mac:
                    continue
                seen_now.add(mac)
                prev = devs.get(mac)
                rec = {
                    "mac": mac, "phy": phy, "cat": d["watch"], "label": d["watch_label"],
                    "sev": d.get("watch_sev", "watch"), "note": d.get("watch_note", ""),
                    "name": (d.get("name") or d.get("ssid") or "").strip(), "manuf": d.get("manuf", ""),
                    "signal": d.get("signal"), "last": now,
                    "first": prev["first"] if prev else now,
                }
                # Follow bookkeeping for personal trackers (AirTag / SmartTag / Tile):
                # how long it's stayed with us, and how far we've moved meanwhile.
                if watchlist.is_tracker(rec["cat"]):
                    first_pos = prev.get("first_pos") if prev else None
                    moved = prev.get("moved_m") if prev else None
                    had_gps = (prev.get("had_gps") if prev else False) or bool(gps_active)
                    if gps_active and glat is not None and glon is not None:
                        if first_pos is None:
                            first_pos = [glat, glon]
                        d_m = haversine_miles(first_pos[0], first_pos[1], glat, glon) * 1609.344
                        moved = d_m if moved is None else max(moved, d_m)
                    rec["first_pos"] = first_pos
                    rec["moved_m"] = moved
                    rec["had_gps"] = had_gps
                    rec["hits"] = (prev.get("hits", 0) + 1) if prev else 1
                devs[mac] = rec
                if not prev:
                    newly += 1
            for mac in [m for m, v in devs.items() if now - v["last"] > WATCH_KEEP]:
                del devs[mac]
            if newly:
                _watch["seq"] += newly
            _watch["updated"] = now


def trackers_summary():
    """Personal item-trackers (AirTag / SmartTag / Tile) seen recently, with
    follow detection -- flagging any that has stayed with you as you moved."""
    now = int(time.time())
    with _watch_lock:
        raw = [dict(d) for d in _watch["devices"].values()
               if watchlist.is_tracker(d["cat"]) and now - d["last"] <= WATCH_KEEP]
    items, following = [], 0
    for d in raw:
        dur = max(0, d["last"] - d["first"])
        foll, reason = watchlist.follow_status(dur, d.get("moved_m"), d.get("had_gps", False))
        if foll:
            following += 1
        items.append({
            "mac": d["mac"], "cat": d["cat"], "label": d["label"], "name": d["name"],
            "signal": d.get("signal"), "first": d["first"], "last": d["last"],
            "duration": dur, "hits": d.get("hits", 1),
            "moved_m": round(d["moved_m"]) if d.get("moved_m") is not None else None,
            "following": foll, "reason": reason,
        })
    items.sort(key=lambda t: (not t["following"], -t["last"]))
    return {"count": len(items), "following": following, "items": items[:40]}


# Drones / UAVs: Kismet decodes DJI DroneID + Remote ID into a uav.device record;
# we relay it and fall back to drone-maker OUIs / names (drones.py).
DRONE_SECONDS = 4
DRONE_KEEP = 900           # forget a drone this many seconds after it was last heard
DRONE_FIELDS = [
    ["kismet.device.base.macaddr", "mac"],
    ["kismet.device.base.commonname", "name"],
    ["kismet.device.base.type", "type"],
    ["kismet.device.base.manuf", "manuf"],
    ["kismet.device.base.last_time", "last"],
    ["kismet.device.base.signal/kismet.common.signal.last_signal", "sig"],
    ["kismet.device.base.location/kismet.common.location.avg_loc/kismet.common.location.geopoint", "loc"],
    [drones.UAV_KEY, "uav"],
]
# Views to scan: all WiFi (DJI DroneID + WiFi Remote ID) and Bluetooth (BLE Remote ID).
DRONE_VIEWS = ("phy-IEEE802.11", "phy-BTLE", "phy-Bluetooth")
_drones = {"devices": {}, "updated": 0, "seq": 0}
_drones_lock = threading.Lock()


def drones_summary():
    now = int(time.time())
    with _drones_lock:
        items = [d for d in _drones["devices"].values() if now - d["last"] <= DRONE_KEEP]
        seq = _drones["seq"]
    # Remote ID / UAV-confirmed first, then strongest signal.
    items.sort(key=lambda d: (not d.get("confident"), -(d.get("signal") or -200)))
    return {"count": len(items), "seq": seq, "items": items[:40]}


def drone_scan_loop():
    """Flag drones among Kismet's WiFi and Bluetooth devices."""
    while True:
        time.sleep(DRONE_SECONDS)
        with _lock:
            online, paused = state["online"], state["paused"]
        if not online or paused:
            continue
        found = {}
        for view in DRONE_VIEWS:
            try:
                rows = json.loads(kismet_post(f"/devices/views/{view}/devices.json",
                                              {"fields": DRONE_FIELDS}, timeout=8) or "[]")
            except (RuntimeError, ValueError):
                continue
            for r in rows:
                if not isinstance(r, dict):
                    continue
                hit = drones.classify(r)
                if hit and hit["mac"] and not allowlist.contains(hit["mac"]):
                    found[hit["mac"]] = hit
        now = int(time.time())
        with _drones_lock:
            devs, newly = _drones["devices"], 0
            for mac, hit in found.items():
                prev = devs.get(mac)
                hit["first"] = prev["first"] if prev else now
                hit["last"] = now
                devs[mac] = hit
                if not prev:
                    newly += 1
            for mac in [m for m, v in devs.items() if now - v["last"] > DRONE_KEEP]:
                del devs[mac]
            if newly:
                _drones["seq"] += newly
            _drones["updated"] = now


# Defensive WIDS: Kismet's attack alerts + a beacon-flood heuristic (threats.py).
THREAT_SECONDS = 3
THREAT_KEEP = 900          # forget a threat this many seconds after it was raised
_threats = {"items": {}, "seq": 0}
_threats_lock = threading.Lock()
_beacon_flood = threats.BeaconFlood()


def threats_summary():
    now = int(time.time())
    with _threats_lock:
        items = [t for t in _threats["items"].values() if now - t["ts"] <= THREAT_KEEP]
        seq = _threats["seq"]
    items.sort(key=lambda t: (t["sev"] != "high", -t["ts"]))
    cats = {}
    for t in items:
        cats[t["category"]] = cats.get(t["category"], 0) + 1
    return {"count": len(items), "cats": cats, "seq": seq, "items": items[:40]}


def kismet_sdr_running():
    """Name of a Kismet source that has an RTL-SDR open, or ""."""
    with _lock:
        if not state["online"]:
            return ""
    try:
        rows = kismet_get("/datasource/all_sources.json") or []
    except Exception:
        return ""
    return next((s["kismet.datasource.interface"] for s in rows if s.get("kismet.datasource.running")
                 and str(s.get("kismet.datasource.interface")).startswith("rtl")), "")


def bands_loop():
    """Keep each adapter on the bands picked for it (see adapters.sync_bands),
    and re-plan them when cards come and go (adapters.plan_tick)."""
    n = 0
    while True:
        time.sleep(5)
        with _lock:
            online = state["online"]
        n += 1
        if n % 3 == 0:  # every 15 s: USB has settled by the second look
            try:
                adapters.plan_tick(online, kismet_get, kismet_post)
            except Exception:
                pass
        if online:
            try:
                adapters.sync_bands(kismet_get, kismet_post)
            except Exception:
                pass  # Kismet busy or restarting: next round


def threats_loop():
    """Poll Kismet's alert ring buffer and watch the new-AP rate for beacon floods."""
    while True:
        time.sleep(THREAT_SECONDS)
        with _lock:
            online, paused, wifi = state["online"], state["paused"], state["wifi"]
        if not online or paused:
            continue
        found = []
        try:
            for a in kismet_get("/alerts/all_alerts.json") or []:
                t = threats.summarize(a) if isinstance(a, dict) else None
                if t:
                    found.append(t)
        except Exception:
            pass
        flood = _beacon_flood.check(wifi)
        if flood:
            found.append(flood)
        now = int(time.time())
        with _threats_lock:
            items, newly = _threats["items"], 0
            for t in found:
                if t["key"] not in items:
                    newly += 1
                items[t["key"]] = t
            for k in [k for k, v in items.items() if now - v["ts"] > THREAT_KEEP]:
                del items[k]
            if newly:
                _threats["seq"] += newly


# LoRa / mesh nodes pulled from a Quartermaster lora_bridge (lora.py). Off unless
# [lora] url is set in config.ini.
LORA_URL = _site_opt("lora", "url")
LORA_SECONDS = 5
_lora = {"online": False, "nodes": [], "updated": 0}
_lora_lock = threading.Lock()


# The uConsole/AIO LoRa radio and an RTL-SDR ADS-B receiver, switched from the
# Adapters strip (radios.py). Mesh nodes it hears join the LoRa list.
RADIOS = radios.Radios(_site_opt)


def lora_devices():
    """Bridge nodes plus the local mesh scanner's, newest first."""
    with _lora_lock:
        nodes = list(_lora["nodes"])
    seen = {d["mac"] for d in nodes}
    nodes += [d for d in RADIOS.lora_nodes() if d["mac"] not in seen]
    nodes.sort(key=lambda d: -d["last"])
    return nodes


def lora_summary():
    with _lora_lock:
        online, updated = _lora["online"], _lora["updated"]
    local = RADIOS.lora_on()
    return {"configured": bool(LORA_URL) or local, "online": online or local,
            "local": local, "count": len(lora_devices()), "updated": updated}


def lora_loop():
    while True:
        time.sleep(LORA_SECONDS)
        if not LORA_URL:
            continue
        online, nodes = lora.fetch(LORA_URL)
        with _lora_lock:
            _lora["online"], _lora["nodes"], _lora["updated"] = online, nodes, int(time.time())


# --- Field hotspot (wlan0 AP) control, driven by bin/wifi-ap.sh ----------------
_ap_lock = threading.Lock()
_ap_cache = {"t": 0.0, "st": None}


def _ap_script():
    return os.path.join(HERE, "bin", "wifi-ap.sh")


def ap_summary(force=False):
    """Hotspot state for the dashboard button. nmcli is slow, so cache ~5 s;
    a toggle clears the cache so the button reflects it at once."""
    if not force and _ap_cache["st"] is not None and time.time() - _ap_cache["t"] < 5:
        return _ap_cache["st"]
    pw = _site_opt("ap", "password")
    iface = _site_opt("ap", "iface") or "wlan0"
    st = {"on": False, "ssid": _site_opt("ap", "ssid") or "Wardrive",
          "ip": "", "iface": iface, "configured": bool(pw and len(pw) >= 8)}
    try:
        active = subprocess.run(["nmcli", "-t", "-f", "NAME", "connection", "show", "--active"],
                                capture_output=True, text=True, timeout=4).stdout.splitlines()
        st["on"] = "wardrive-ap" in active
        if st["on"]:
            out = subprocess.run(["nmcli", "-t", "-f", "IP4.ADDRESS", "device", "show", iface],
                                 capture_output=True, text=True, timeout=4).stdout
            for line in out.splitlines():
                if line.startswith("IP4.ADDRESS"):
                    st["ip"] = line.split(":", 1)[1].split("/")[0]
                    break
    except (OSError, subprocess.SubprocessError):
        pass
    _ap_cache.update(t=time.time(), st=st)
    return st


def _nm_managed(iface, on):
    """Hand a radio to NetworkManager (for the AP) or take it back (for Kismet,
    which also marks it unmanaged when it opens a source)."""
    try:
        subprocess.run(["nmcli", "device", "set", iface, "managed", "yes" if on else "no"],
                       capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass


_MONVIF = re.compile(r"^(wlan\d+mon|kismon\d+)$")


def _drop_monitor_vifs(iface):
    """Delete the monitor interfaces Kismet left on this radio (wlan1mon...).
    A MediaTek mt7921u that has been in AP mode stays stuck on one channel in a
    reused monitor interface and captures nothing; deleting it makes Kismet
    build a fresh one on reopen. Needs deploy/wardrive-iw.sudoers (root-only
    operation). Returns "" on success / nothing to do, else a hint."""
    phy = ""
    try:
        with open(f"/sys/class/net/{iface}/phy80211/name") as fh:
            phy = fh.read().strip()
    except OSError:
        return ""
    failed = []
    for n in os.listdir("/sys/class/net"):
        try:
            with open(f"/sys/class/net/{n}/phy80211/name") as fh:
                same = fh.read().strip() == phy
            with open(f"/sys/class/net/{n}/type") as fh:
                mon = fh.read().strip() == "803"
        except OSError:
            continue
        # Only Kismet's own names (what the sudo rule covers); a monitor
        # interface someone else made is left alone.
        if not (same and mon and n != iface and (n == iface + "mon" or _MONVIF.match(n))):
            continue
        ok = False
        try:
            ok = subprocess.run(["sudo", "-n", "/usr/bin/iw", "dev", n, "del"],
                                capture_output=True, timeout=10).returncode == 0
        except (OSError, subprocess.SubprocessError):
            pass
        if not ok:
            failed.append(n)
    if failed:
        return (f"couldn't remove {', '.join(failed)} -- install deploy/wardrive-iw.sudoers "
                f"or {iface} may capture nothing after the hotspot")
    return ""


def _kismet_release(iface):
    """Close Kismet's capture source on `iface`, if it has one. Returns True if
    a source was closed."""
    try:
        sources = kismet_get("/datasource/all_sources.json") or []
    except RuntimeError:
        return False  # Kismet not running -- nothing to release
    for s in sources:
        if iface in (s.get("kismet.datasource.interface"), s.get("kismet.datasource.name")) \
                and s.get("kismet.datasource.running"):
            uuid = urllib.parse.quote(s.get("kismet.datasource.uuid", ""))
            try:
                kismet_post(f"/datasource/by-uuid/{uuid}/close_source.cmd", {})
                return True
            except RuntimeError:
                return False
    return False


def ap_set(action):
    """Switch the selected adapter between Kismet capture and the hotspot.

    up:   hold the adapter (so the Kismet supervisor won't re-add it), close its
          Kismet source, hand it to NetworkManager, start the AP. If the AP
          fails, the hold is dropped and the adapter goes back to capturing.
    down: stop the AP, take the radio back from NetworkManager, drop the hold
          and reopen it in Kismet straight away.
    wlan0 (the built-in, your internet) is never captured on, so it's simply
    used as-is. Returns (ok, last_message)."""
    if action not in ("up", "down"):
        return False, "bad action"
    env = dict(os.environ)
    iface = _site_opt("ap", "iface") or "wlan0"
    env["AP_IFACE"] = iface  # pass the pick explicitly, no reparse race
    capture = iface != "wlan0"  # a capture adapter on loan, not the built-in
    if capture:
        env["AP_RECONNECT"] = "0"  # going back to Kismet, not joining a network
    with _ap_lock:
        if action == "up" and capture:
            adapters.ap_hold_set(iface)
            if _kismet_release(iface):
                time.sleep(2)  # let the capture helper exit and drop the radio
            _drop_monitor_vifs(iface)  # AP gets the radio to itself
            _nm_managed(iface, True)
            time.sleep(2)      # NM needs a moment to take over the device
        try:
            r = subprocess.run([_ap_script(), action], env=env,
                               capture_output=True, text=True, timeout=60)
            ok = r.returncode == 0
            lines = (r.stderr or r.stdout or "").strip().splitlines()
            msg = lines[-1].removeprefix("[ap] ") if lines else ""
        except subprocess.TimeoutExpired:
            ok, msg = False, "timed out"
        except OSError as e:
            ok, msg = False, str(e)
        if capture and (action == "down" or not ok):
            _nm_managed(iface, False)
            hint = _drop_monitor_vifs(iface)  # Kismet must build a fresh one
            if hint:
                msg += (" -- " if msg else "") + hint
            adapters.ap_hold_clear()
            try:  # back to scanning now rather than at the supervisor's next pass
                adapters.set_active(iface, True, kismet_get, kismet_post)
                msg += (" -- " if msg else "") + f"{iface} back to Kismet"
            except RuntimeError:
                pass  # Kismet down: the supervisor picks it up when it starts
    _ap_cache["st"] = None  # next read re-checks nmcli
    return ok, msg


def ap_candidates():
    """Radios that can host the hotspot, via `wifi-ap.sh adapters`.
    Returns [{iface, driver, busy}], busy = on its own uplink right now."""
    try:
        r = subprocess.run([_ap_script(), "adapters"],
                           capture_output=True, text=True, timeout=8)
    except (OSError, subprocess.SubprocessError):
        return []
    out = []
    for line in r.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and parts[0]:
            out.append({"iface": parts[0], "driver": parts[1], "busy": parts[2] == "busy",
                        "nick": adapters.nick_of(parts[0])})
    return out


def ap_select(iface):
    """Persist the chosen hotspot adapter to config.ini [ap] iface. Validated
    against the AP-capable adapters actually present. Returns (ok, message)."""
    iface = (iface or "").strip()
    if not iface:
        return False, "no adapter given"
    if iface not in {a["iface"] for a in ap_candidates()}:
        return False, f"{iface} is not an available AP-capable adapter"
    if ap_summary(force=True)["on"] and iface != (_site_opt("ap", "iface") or "wlan0"):
        # Turning the AP off hands its radio back to Kismet; switching the pick
        # mid-way would hand back the wrong one.
        return False, "turn the hotspot off before switching its adapter"
    save_site_config("ap", {"iface": iface})
    if not cfg.has_section("ap"):
        cfg.add_section("ap")
    cfg.set("ap", "iface", iface)  # keep the in-memory config in step
    _ap_cache["st"] = None
    return True, iface



def load_state():
    global _drive_start_miles
    try:
        with open(STATE_FILE) as fh:
            saved = json.load(fh)
        # Lifetime total persists; seed it from the old per-session "miles"
        # key for state files written before total_miles existed.
        state["total_miles"] = float(saved.get("total_miles", saved.get("miles", 0.0)))
    except Exception:
        pass
    # Each launch is a new wardrive: this drive's odometer starts at zero.
    state["miles"] = 0.0
    _drive_start_miles = 0.0


_state_saved = None
_state_lock = threading.Lock()


def save_state():
    """Write the lifetime miles when they changed. Via a temp file: rewriting
    state.json in place left it empty if the power went out at that moment."""
    global _state_saved
    with _state_lock:
        total = state["total_miles"]
        if total == _state_saved:
            return
        try:
            tmp = STATE_FILE + ".tmp"
            with open(tmp, "w") as fh:
                json.dump({"total_miles": total}, fh)
            os.replace(tmp, STATE_FILE)
            _state_saved = total
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Route for the map: points recorded along with the odometer, reset with it.
# A None entry marks a break (GPS lost / paused) so the map doesn't draw a
# straight line across the gap.
# ---------------------------------------------------------------------------
track = {"id": 0, "points": [], "break": True, "gaps": []}
_track_saved = 0.0
TRACK_STEP_MI = 0.0062  # record a point every ~10 m of movement
TRACK_MAX = 200000


def load_track():
    try:
        with open(TRACK_FILE) as fh:
            saved = json.load(fh)
        track["points"] = [p if p is None else [float(p[0]), float(p[1])]
                           for p in saved.get("points", [])]
        track["id"] = int(saved.get("id", 0))
        track["gaps"] = [g for g in saved.get("gaps", []) if isinstance(g, dict)]
    except Exception:
        pass
    track["break"] = True


def save_track(force=False):
    global _track_saved
    if not force and time.time() - _track_saved < 15:
        return
    _track_saved = time.time()
    try:
        with _lock:
            data = json.dumps({"id": track["id"], "points": track["points"],
                               "gaps": track["gaps"]})
        tmp = TRACK_FILE + ".tmp"
        with open(tmp, "w") as fh:
            fh.write(data)
        os.replace(tmp, TRACK_FILE)
    except Exception:
        pass


def track_add(lat, lon):
    """Call with _lock held, for each valid fix."""
    pts = track["points"]
    last = next((p for p in reversed(pts) if p is not None), None)
    if last is not None and not track["break"]:
        d = haversine_miles(last[0], last[1], lat, lon)
        if d < TRACK_STEP_MI:
            return
        if d >= 0.5:          # glitch jump -- same filter as the odometer
            return
    if track["break"] and pts and pts[-1] is not None:
        pts.append(None)
    track["break"] = False
    if len(pts) < TRACK_MAX:
        pts.append([round(lat, 6), round(lon, 6)])


def track_reset():
    with _lock:
        track["points"] = []
        track["id"] = int(time.time())
        track["break"] = True
        track["gaps"] = []
    save_track(force=True)


# ---------------------------------------------------------------------------
# Kismet restarts and data gaps. bin/kismet-supervise.py records every Kismet
# start / crash in supervise.json; the poll loop records each stretch where
# Kismet was unreachable mid-drive (a "gap": nothing was captured or counted).
# Gaps live with the route so the map can mark where they happened.
# ---------------------------------------------------------------------------
GAP_MIN_SECONDS = 5        # shorter outages are just a slow poll, not a gap
GAP_MAX_KEEP = 500
GAP_BRIDGE_MPH = 100       # count miles across a gap only if this is plausible
_gap_open = None           # {"start": ts, "a": [lat, lon] | None} while Kismet is down
_ever_online = False       # no gap before Kismet first answers this launch
_sup_cache = {"mtime": None, "data": None}


def _gap_begin():
    """Call with _lock held when a poll fails."""
    global _gap_open
    if _ever_online and _gap_open is None:
        _gap_open = {"start": time.time(),
                     "a": [state["lat"], state["lon"]] if state["gps_active"] else None}


def _gap_end(lat, lon, active):
    """Call with _lock held on the first good poll after a failure."""
    global _gap_open, _last_point
    g, _gap_open = _gap_open, None
    if g is None:
        return
    end = time.time()
    secs = end - g["start"]
    if secs < GAP_MIN_SECONDS:
        return
    b = [lat, lon] if active and lat is not None else None
    gap = {"start": round(g["start"], 1), "end": round(end, 1), "secs": round(secs),
           "a": g["a"], "b": b, "miles": 0.0}
    # Still on the odometer: you drove it, Kismet just wasn't listening.
    # Straight line between the last and first fix, so an under-count on a
    # winding road; skipped when the jump is implausible for the time.
    if g["a"] and b:
        d = haversine_miles(g["a"][0], g["a"][1], b[0], b[1])
        # >= 0.01 mi (16 m): a parked Kismet restart is drift, not a drive.
        if d >= 0.01 and d / (secs / 3600) <= GAP_BRIDGE_MPH:
            gap["miles"] = round(d, 3)
            state["miles"] = round(state["miles"] + d, 3)
            state["total_miles"] = round(state["total_miles"] + d, 3)
            DAYLOG.add_miles(d, end + clock_offset())
    _last_point = None
    track["break"] = True     # the route line stops and restarts across the gap
    track["gaps"].append(gap)
    del track["gaps"][:-GAP_MAX_KEEP]


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except (OSError, TypeError, ValueError):
        return False


def _supervise_session():
    """The supervisor's record for this drive, or None (re-read on change)."""
    try:
        mt = os.path.getmtime(SUPERVISE_FILE)
    except OSError:
        return None
    if mt != _sup_cache["mtime"]:
        try:
            with open(SUPERVISE_FILE) as fh:
                _sup_cache["data"] = json.load(fh)
        except (OSError, ValueError):
            return _sup_cache["data"]  # mid-write; keep the last good copy
        _sup_cache["mtime"] = mt
    sess = _sup_cache["data"]
    if not isinstance(sess, dict):
        return None
    alive = not sess.get("ended") and _pid_alive(sess.get("pid"))
    # An old session from an earlier drive doesn't belong on this dashboard.
    if not alive and float(sess.get("started") or 0) < DRIVE_START - 60:
        return None
    return dict(sess, alive=alive)


def _crashes(sess):
    """Kismet crashes from the supervisor record, oldest first."""
    runs = (sess or {}).get("runs") or []
    out = []
    for i, r in enumerate(runs):
        if r.get("exit") != "crash":
            continue
        nxt = runs[i + 1]["start"] if i + 1 < len(runs) else None
        out.append({"at": r.get("end"), "signal": r.get("signal"),
                    "after_min": round(((r.get("end") or 0) - (r.get("start") or 0)) / 60, 1),
                    "blamed": r.get("blamed") or [], "restarted": nxt})
    return out


def _tag_gaps(gaps, crashes):
    """Mark the gaps that a Kismet crash explains."""
    out = []
    for g in gaps:
        c = next((c for c in crashes if c["at"] and g["start"] - 15 <= c["at"] <= g["end"]), None)
        out.append(dict(g, crash=bool(c), signal=c["signal"] if c else None,
                        blamed=c["blamed"] if c else []))
    return out


def kismet_health():
    """Restarts + data gaps for this drive, for the status bar and its dialog."""
    sess = _supervise_session()
    crashes = _crashes(sess)
    with _lock:
        gaps = list(track["gaps"])
        down = dict(_gap_open) if _gap_open else None
    now = time.time()
    tagged = _tag_gaps(gaps, crashes)
    gap_secs = sum(g["secs"] for g in gaps)
    if down and now - down["start"] >= GAP_MIN_SECONDS:
        gap_secs += now - down["start"]
    runs = (sess or {}).get("runs") or []
    last = runs[-1] if runs else None
    return {
        "supervised": bool(sess and sess.get("alive")),
        "restarts": len(crashes),
        "restarting": bool(sess and sess.get("alive") and last and last.get("exit") in ("crash", "memory")),
        "down_since": down["start"] if down else None,
        "gaps": len(gaps),
        "gap_secs": round(gap_secs),
        "gap_miles": round(sum(g.get("miles", 0) for g in gaps), 2),
        "crashes": crashes[-30:][::-1],
        "gap_list": tagged[-30:][::-1],
        "logs": sum(len(r.get("logs") or []) for r in runs),
        "merged": (sess or {}).get("merged"),
        "log_dir": (sess or {}).get("log_dir"),
    }


_last_log_ts = 0.0
_log_lock = threading.Lock()  # serialises writers so two requests can't both append
DEDUPE_WINDOW = 60  # seconds: an identical row this soon after the last is a repeat
_COUNT_FIELDS = DRIVE_FIELDS[3:]  # wifi_networks .. miles


def _last_logged_row():
    try:
        with open(DRIVES_LOG, newline="") as fh:
            rows = list(csv.DictReader(fh))
        return rows[-1] if rows else None
    except (OSError, csv.Error):
        return None


def _is_repeat(row, last):
    """True if `last` has the same counts as `row` and was logged moments ago."""
    if not last:
        return False
    if any(str(last.get(f)) != str(row[f]) for f in _COUNT_FIELDS):
        return False
    try:
        then = datetime.datetime.fromisoformat(last["ended_at"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return False
    return 0 <= time.time() - then <= DEDUPE_WINDOW


def log_drive(reason="manual"):
    """Append the current totals to drives.csv. Skips empty drives and
    repeats (e.g. a double-clicked Log drive), returning the existing row."""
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
            "miles": round(max(0.0, state["miles"] - _drive_start_miles), 2),
        }
    with _log_lock:
        last = _last_logged_row()
        if _is_repeat(row, last):
            _last_log_ts = time.time()
            return last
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
# Cap how many requests the dashboard fires at Kismet at once. The poll, watch,
# drone and threat loops plus any open device list / map can otherwise hit
# Kismet with a dozen parallel queries and push a busy Kismet over; this keeps a
# ceiling and, when Kismet is wedged, fails a caller fast instead of piling on.
_KISMET_GATE = threading.BoundedSemaphore(6)


def _kismet_auth(req):
    if KISMET_USER:
        token = base64.b64encode(f"{KISMET_USER}:{KISMET_PASS}".encode()).decode()
        req.add_header("Authorization", "Basic " + token)


def kismet_get(path):
    req = urllib.request.Request(KISMET_URL + path)
    _kismet_auth(req)
    if not _KISMET_GATE.acquire(timeout=3):
        raise RuntimeError("Kismet busy (too many requests in flight)")
    try:
        with urllib.request.urlopen(req, timeout=4) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.URLError as e:
        raise RuntimeError(f"Kismet not reachable ({e.reason})")
    except OSError as e:  # ConnectionResetError / TimeoutError when Kismet dies
        raise RuntimeError(f"Kismet connection lost ({e})")
    finally:
        _KISMET_GATE.release()


def kismet_post(path, payload, timeout=12):
    """Run a Kismet command (.cmd). Raises RuntimeError with Kismet's message."""
    body = urllib.parse.urlencode({"json": json.dumps(payload)}).encode()
    req = urllib.request.Request(KISMET_URL + path, data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    _kismet_auth(req)
    if not _KISMET_GATE.acquire(timeout=3):
        raise RuntimeError("Kismet busy (too many requests in flight)")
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
    except OSError as e:
        # Kismet dying mid-response raises ConnectionResetError (and timeouts
        # raise TimeoutError) straight from read()/getresponse() -- not wrapped
        # by URLError. Surface them as RuntimeError so poll loops that catch
        # RuntimeError survive a Kismet crash instead of the thread dying.
        raise RuntimeError(f"Kismet connection lost ({e})")
    finally:
        _KISMET_GATE.release()


BT_FIELDS = [
    ["kismet.device.base.macaddr", "mac"],
    ["kismet.device.base.name", "name"],
    ["kismet.device.base.manuf", "manuf"],
    ["kismet.device.base.type", "type"],
    ["kismet.device.base.signal/kismet.common.signal.last_signal", "sig"],
    ["kismet.device.base.signal/kismet.common.signal.max_signal", "best"],
    ["kismet.device.base.first_time", "first"],
    ["kismet.device.base.last_time", "last"],
    ["kismet.device.base.packets.total", "packets"],
    ["bluetooth.device/bluetooth.device.service_uuid_strs", "uuids"],
    ["bluetooth.device/bluetooth.device.manuf_company_id", "cid"],
    ["bluetooth.device/bluetooth.device.manuf_data", "mdata"],
    ["bluetooth.device/bluetooth.device.major_class", "bt_major"],
    ["bluetooth.device/bluetooth.device.minor_class", "bt_minor"],
    ["bluetooth.device/bluetooth.device.service_data_bytes", "svc_data"],
    ["bluetooth.device/bluetooth.device.txpower", "txpower"],
]


def _wps(r):
    """WPS identity fields from a Kismet row (WIFI_FIELDS / foxhunt aliases)."""
    return {k: (r.get("wps_" + k) or "") for k in ("manuf", "model_name", "model_number", "device_name")}


def _add_product(dev, kind, dtype="", uuids=None, cid=None, mdata=None, row=None):
    """Fing-style guess of what the device is (devid.py) -> prod / prod_icon / prod_cat / prod_how."""
    row = row or {}
    r = devid.identify(kind, dev.get("mac"), dev.get("name"), dev.get("manuf"), dtype,
                       uuids=uuids, cid=cid, mdata=mdata, wps=_wps(row) if kind == "wifi" else None,
                       bt_class=(row.get("bt_major") or "", row.get("bt_minor") or "") if kind == "bt" else None,
                       svc_data=row.get("svc_data"))
    if r:
        dev.update(prod=r["product"], prod_icon=r["icon"], prod_cat=r["cat"], prod_how=r["how"])
    return dev


def bluetooth_devices():
    """Every Bluetooth / BLE device Kismet has seen this session, newest first."""
    out, seen = [], set()
    for view in ("phy-Bluetooth", "phy-BTLE"):
        try:
            rows = json.loads(kismet_post(f"/devices/views/{view}/devices.json",
                                          {"fields": BT_FIELDS}, timeout=8) or "[]")
        except RuntimeError:
            continue  # view absent (e.g. no BTLE source) -- not an error
        for r in rows:
            if not isinstance(r, dict) or r.get("mac") in seen:
                continue
            seen.add(r.get("mac"))

            manuf = r.get("manuf") or ""
            out.append({
                "mac": r.get("mac") or "",
                "name": (r.get("name") or "").strip(),
                "manuf": "" if manuf.lower() == "unknown" else manuf,
                "type": r.get("type") or "",
                "signal": _dbm(r.get("sig")),
                "best": _dbm(r.get("best")),
                "first": int(r.get("first") or 0),
                "last": int(r.get("last") or 0),
                "packets": int(r.get("packets") or 0),
            })
            watchlist.tag(out[-1], uuids=r.get("uuids"), cid=r.get("cid"), mdata=r.get("mdata"))
            _add_product(out[-1], "bt", r.get("type") or "", r.get("uuids"), r.get("cid"), r.get("mdata"), row=r)
            if out[-1].get("watch") and allowlist.contains(out[-1]["mac"]):
                out[-1]["watch"] = ""  # user chose to ignore this device
    out.sort(key=lambda d: -d["last"])
    return out


_SSID = "dot11.device/dot11.device.last_beaconed_ssid_record/dot11.advertisedssid."
WIFI_FIELDS = [
    ["kismet.device.base.macaddr", "mac"],
    ["kismet.device.base.name", "name"],
    ["kismet.device.base.manuf", "manuf"],
    ["kismet.device.base.channel", "channel"],
    ["kismet.device.base.frequency", "freq"],
    ["kismet.device.base.crypt", "crypt"],
    ["kismet.device.base.signal/kismet.common.signal.last_signal", "sig"],
    ["kismet.device.base.signal/kismet.common.signal.max_signal", "best"],
    ["kismet.device.base.first_time", "first"],
    ["kismet.device.base.last_time", "last"],
    ["kismet.device.base.packets.total", "packets"],
    ["dot11.device/dot11.device.num_associated_clients", "clients"],
    [_SSID + "ssid", "ssid"],
    [_SSID + "cloaked", "cloaked"],
    [_SSID + "wps_state", "wps"],
    [_SSID + "wps_manuf", "wps_manuf"],
    [_SSID + "wps_model_name", "wps_model_name"],
    [_SSID + "wps_model_number", "wps_model_number"],
    [_SSID + "wps_device_name", "wps_device_name"],
]


def _dbm(v):
    try:
        v = int(v)
    except (TypeError, ValueError):
        return None
    return v if v < 0 else None  # 0 / 127 = no reading


def _security(crypt):
    """Kismet's crypt string -> (short label, enterprise?)."""
    c = (crypt or "").upper()
    ent = any(k in c for k in ("EAP", "MGT", "802.1X", "ENTERPRISE"))
    for label in ("WPA3", "WPA2", "WPA", "WEP"):
        if label in c:
            return label, ent
    return ("Open" if c in ("", "NONE", "OPEN") else (crypt or "").split()[0]), ent


def _band(freq_khz, channel):
    try:
        f = float(freq_khz) / 1000  # MHz
    except (TypeError, ValueError):
        f = 0
    if f:
        return "2.4" if f < 3000 else "5" if f < 5925 else "6"
    return "6" if "6e" in str(channel).lower() else ""


def wifi_networks():
    """Every WiFi access point Kismet has seen this session, newest first."""
    rows = json.loads(kismet_post("/devices/views/phydot11_accesspoints/devices.json",
                                  {"fields": WIFI_FIELDS}, timeout=8) or "[]")
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        sec, ent = _security(r.get("crypt"))
        ssid = (r.get("ssid") or r.get("name") or "").strip()
        manuf = r.get("manuf") or ""
        out.append({
            "mac": r.get("mac") or "",
            "name": ssid,
            "hidden": bool(r.get("cloaked")) or not ssid,
            "manuf": "" if manuf.lower() == "unknown" else manuf,
            # Kismet writes 6 GHz channels like "37W6e"; the band is shown separately.
            "channel": (re.match(r"\d+", str(r.get("channel") or "")) or [str(r.get("channel") or "")])[0],
            "band": _band(r.get("freq"), r.get("channel")),
            "security": sec,
            "enterprise": ent,
            "crypt": r.get("crypt") or "",
            "wps": bool(r.get("wps")),
            "clients": int(r.get("clients") or 0),
            "signal": _dbm(r.get("sig")),
            "best": _dbm(r.get("best")),
            "first": int(r.get("first") or 0),
            "last": int(r.get("last") or 0),
            "packets": int(r.get("packets") or 0),
        })
        watchlist.tag(out[-1])
        _add_product(out[-1], "wifi", "Wi-Fi AP", row=r)
        if out[-1].get("watch") and allowlist.contains(out[-1]["mac"]):
            out[-1]["watch"] = ""  # user chose to ignore this device
    out.sort(key=lambda d: -d["last"])
    return out


# Per-AP signal readings for the WiFi tile's ghosted "signal" backdrop. Kept
# slim (a few fields) and polled on its own slow loop so it doesn't weigh on the
# 1 s stats poll. Prefers APs heard recently (a live snapshot, like the Kismet
# terminal's signal column), strongest first, capped.
WIFI_SIG_FIELDS = [
    ["kismet.device.base.macaddr", "mac"],
    ["kismet.device.base.signal/kismet.common.signal.last_signal", "sig"],
    ["kismet.device.base.last_time", "last"],
    ["kismet.device.base.frequency", "freq"],
    ["kismet.device.base.channel", "channel"],
]
WIFI_SIG_SECONDS = 5
WIFI_SIG_FRESH = 120   # seconds: prefer APs heard this recently
WIFI_SIG_MAX = 48      # most bars the backdrop ever shows


def _flagged_wifi_macs():
    """MACs of WiFi APs the watchlist has flagged (Flock, cameras, Pineapple...)."""
    now = time.time()
    with _watch_lock:
        return {(d.get("mac") or "").upper()
                for d in _watch["devices"].values()
                if d.get("phy") == "wifi" and now - d["last"] <= WATCH_KEEP}


def collect_wifi_signals():
    rows = json.loads(kismet_post("/devices/views/phydot11_accesspoints/devices.json",
                                  {"fields": WIFI_SIG_FIELDS}, timeout=8) or "[]")
    now = time.time()
    flagged = _flagged_wifi_macs()
    fresh, any_sig = [], []
    for r in rows:
        if not isinstance(r, dict):
            continue
        d = _dbm(r.get("sig"))
        if d is None:
            continue
        item = {"s": d, "f": (r.get("mac") or "").upper() in flagged,
                "b": _band(r.get("freq"), r.get("channel"))}
        any_sig.append(item)
        if now - int(r.get("last") or 0) <= WIFI_SIG_FRESH:
            fresh.append(item)
    picked = fresh or any_sig
    picked.sort(key=lambda i: -i["s"])  # strongest (closest to 0) first
    # Keep every flagged AP in the capped set so an alert bar is never dropped.
    flag_items = [i for i in picked if i["f"]]
    rest = [i for i in picked if not i["f"]]
    out = (flag_items + rest)[:WIFI_SIG_MAX]
    out.sort(key=lambda i: -i["s"])  # re-sort for the left-to-right spectrum
    return out


def wifi_sig_loop():
    while True:
        time.sleep(WIFI_SIG_SECONDS)
        with _lock:
            online, paused = state["online"], state["paused"]
        if not online or paused:
            continue
        try:
            sigs = collect_wifi_signals()
        except (RuntimeError, ValueError):
            continue
        with _lock:
            state["wifi_sig"] = sigs


_LOC = "kismet.device.base.location/kismet.common.location.avg_loc/kismet.common.location.geopoint"
MAP_FIELDS = [
    ["kismet.device.base.macaddr", "mac"],
    ["kismet.device.base.commonname", "name"],
    ["kismet.device.base.crypt", "crypt"],
    ["kismet.device.base.type", "type"],
    ["kismet.device.base.last_time", "last"],
    ["kismet.device.base.signal/kismet.common.signal.max_signal", "best"],
    ["kismet.device.base.signal/kismet.common.signal.last_signal", "sig"],
    [_LOC, "loc"],
]


def map_devices(limit=3000):
    """WiFi APs and Bluetooth devices that have a GPS location (Kismet's
    average of where each was heard), newest first."""
    out = {"wifi": [], "bt": []}
    for key, views in (("wifi", ("phydot11_accesspoints",)), ("bt", ("phy-Bluetooth", "phy-BTLE"))):
        for view in views:
            try:
                rows = json.loads(kismet_post(f"/devices/views/{view}/devices.json",
                                              {"fields": MAP_FIELDS}, timeout=8) or "[]")
            except (RuntimeError, ValueError):
                continue
            for r in rows:
                loc = r.get("loc") if isinstance(r, dict) else None
                if not (isinstance(loc, list) and len(loc) == 2 and (loc[0] or loc[1])):
                    continue  # never located (no GPS fix while heard)
                name = r.get("name") or ""
                # Strongest reading preferred (last can be a weak final sighting);
                # used to weight the signal heatmap. None when never measured.
                sig = _dbm(r.get("best"))
                if sig is None:
                    sig = _dbm(r.get("sig"))
                out[key].append({
                    "lat": round(float(loc[1]), 6), "lon": round(float(loc[0]), 6),
                    "name": "" if name == r.get("mac") else name, "mac": r.get("mac") or "",
                    "sec": _security(r.get("crypt"))[0] if key == "wifi" else "",
                    "type": r.get("type") or "", "last": int(r.get("last") or 0),
                    "sig": sig,
                })
        out[key].sort(key=lambda d: -d["last"])
        out[key] = out[key][:limit]
    return out


OTHER_FIELDS = [
    ["kismet.device.base.macaddr", "mac"],
    ["kismet.device.base.name", "name"],
    ["kismet.device.base.manuf", "manuf"],
    ["kismet.device.base.type", "type"],
    ["kismet.device.base.phyname", "phy"],
    ["kismet.device.base.signal/kismet.common.signal.last_signal", "sig"],
    ["kismet.device.base.first_time", "first"],
    ["kismet.device.base.last_time", "last"],
]


def all_devices():
    """Everything behind the 'Total devices' count: WiFi networks, Bluetooth
    devices, and devices from any other radio (SDR sensors, ADS-B, ...)."""
    out = []
    try:
        for d in wifi_networks():
            sec = d["security"] + (" Ent" if d["enterprise"] else "")
            out.append(dict(d, kind="wifi", detail=sec + (f" · ch {d['channel']}" if d["channel"] else "")))
    except (RuntimeError, ValueError):
        pass
    for d in bluetooth_devices():
        out.append(dict(d, kind="bt", detail=d["type"]))
    try:
        views = kismet_get("/devices/views/all_views.json") or []
    except Exception:
        views = []
    skip = {"phy-IEEE802.11", "phy-Bluetooth", "phy-BTLE"}
    for v in views:
        vid = v.get("kismet.devices.view.id", "")
        if not vid.startswith("phy-") or vid in skip or not int(v.get("kismet.devices.view.size", 0) or 0):
            continue
        try:
            rows = json.loads(kismet_post(f"/devices/views/{urllib.parse.quote(vid)}/devices.json",
                                          {"fields": OTHER_FIELDS}, timeout=8) or "[]")
        except (RuntimeError, ValueError):
            continue
        for r in rows:
            if not isinstance(r, dict):
                continue
            manuf = r.get("manuf") or ""
            out.append({
                "kind": "other", "mac": r.get("mac") or "", "name": (r.get("name") or "").strip(),
                "manuf": "" if manuf.lower() == "unknown" else manuf,
                "detail": " · ".join(x for x in (r.get("phy"), r.get("type")) if x),
                "signal": _dbm(r.get("sig")), "best": None,
                "first": int(r.get("first") or 0), "last": int(r.get("last") or 0),
            })
    out.sort(key=lambda d: -d["last"])
    return out


_lan_cache = {"t": 0.0, "ips": []}


def lan_addresses():
    """This laptop's current private network addresses (what another device
    on the same WiFi / hotspot would type). Re-checked every 10 s, since the
    laptop can change networks mid-drive."""
    if time.time() - _lan_cache["t"] < 10:
        return _lan_cache["ips"]
    ips = []
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show", "scope", "global"],
                             capture_output=True, text=True, timeout=3).stdout
        for line in out.splitlines():
            parts = line.split()
            if "inet" in parts:
                ip = parts[parts.index("inet") + 1].split("/")[0]
                a, b = (int(x) for x in ip.split(".")[:2])
                if a == 10 or (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168):
                    ips.append({"ip": ip, "iface": parts[1]})
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    _lan_cache.update(t=time.time(), ips=ips)
    return ips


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


# Drive tally: the unique devices seen this drive, kept by the display rather
# than read from Kismet's own totals. Kismet's counts live in its memory, so a
# Kismet crash + supervisor restart (see bin/start-wardrive.sh) used to zero the
# WiFi / Bluetooth tiles mid-drive. Each poll pulls only the devices Kismet has
# updated since the previous poll (a cheap, MAC-only query) and adds them to
# these sets, which survive Kismet restarts. Deduped by MAC, so a device heard
# again after a restart isn't counted twice.
_TALLY_VIEWS = {
    "ap": "phydot11_accesspoints",   # WiFi networks
    "wifi": "phy-IEEE802.11",        # every 802.11 radio
    "bt": "phy-Bluetooth",
    "ble": "phy-BTLE",
}
_tally = {k: set() for k in _TALLY_VIEWS}
_tally_since = 0  # unix ts; 0 = fetch everything Kismet has (first poll)

# The same devices, per day and on disk, so a power cut doesn't lose them.
DAYLOG = daylog.DayLog()


def clock_offset():
    """Seconds to add to this machine's clock to get GPS time; 0 when they agree
    or there's no fix. A Pi that lost power with no internet boots with an old
    clock, which would file the drive under the wrong day."""
    with SKY.lock:
        when, at, mode = SKY.tpv.get("time"), SKY.tpv_time, SKY.mode
    if mode < 2 or not when or time.time() - at > gpsd_sky.STALE_AFTER:
        return 0.0
    try:
        gps = datetime.datetime.fromisoformat(when.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return 0.0
    return gps - at if abs(gps - at) > 120 else 0.0


def tally_update():
    """Add devices Kismet updated since the last call to the drive tally.
    Returns the counts, or raises RuntimeError if Kismet can't be read (the
    tally is then left as it was and the window retried next poll)."""
    global _tally_since
    started = int(time.time())
    fresh = {}
    for key, view in _TALLY_VIEWS.items():
        try:
            rows = json.loads(kismet_post(
                f"/devices/views/{view}/last-time/{_tally_since}/devices.json",
                {"fields": [["kismet.device.base.macaddr", "mac"],
                            ["kismet.device.base.last_time", "last"],
                            ["kismet.device.base.type", "type"]]}, timeout=8) or "[]")
        except RuntimeError as e:
            if "not reachable" in str(e) or "connection lost" in str(e) or "busy" in str(e):
                raise
            rows = []  # view absent (e.g. no BTLE source) -- not an error
        rows = [r for r in rows if isinstance(r, dict) and r.get("mac")]
        fresh[key] = {r["mac"] for r in rows}
        if key == "wifi":
            continue  # clients and other radios aren't in the daily totals
        off = clock_offset()
        for r in rows:
            kind = ("wifi" if key == "ap" else
                    "ble" if key == "ble" or str(r.get("type") or "").startswith("BTLE") else "bt")
            DAYLOG.add(kind, r["mac"], (r.get("last") or started) + off)
    for key, macs in fresh.items():
        _tally[key] |= macs
    # Small overlap so a device updated right at the boundary isn't missed.
    _tally_since = started - 3
    return {k: len(v) for k, v in _tally.items()}


def bearing(a, b):
    """Compass heading in degrees (0 = N) from point a to point b, each [lat, lon]."""
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    dlon = lon2 - lon1
    y = math.sin(dlon) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
    return round((math.degrees(math.atan2(y, x)) + 360) % 360, 1)


def heading_now():
    """Direction of travel: gpsd's course if it reports one, else the bearing of
    the last leg of the track. None when there's no fix or we're not moving."""
    sky = SKY.snapshot()
    if sky.get("course") is not None:
        return sky["course"]
    with _lock:
        if not state["gps_active"] or (state["speed_mph"] or 0) < 1:
            return None
        pts = [p for p in track["points"][-8:] if p]
    return bearing(pts[-2], pts[-1]) if len(pts) >= 2 else None


def haversine_miles(a_lat, a_lon, b_lat, b_lon):
    r = 3958.7613  # earth radius, miles
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    dp = math.radians(b_lat - a_lat)
    dl = math.radians(b_lon - a_lon)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(h)))


def poll_loop():
    global _last_point, _ever_online
    while True:
        with _lock:
            paused = state["paused"]
        if paused:
            _last_point = None  # don't bridge distance across the pause gap
            track["break"] = True
            time.sleep(POLL_SECONDS)
            continue
        try:
            phys = kismet_get("/phy/all_phys.json")
            if isinstance(phys, dict):
                phys = phys.get("phys", []) or list(phys.values())
            other = _count_phys(phys)[3]

            # WiFi "networks found" = access points only (deduped), not every
            # client/randomized-MAC radio. Counts come from the drive tally so
            # they carry across a Kismet restart instead of dropping to zero.
            counts = tally_update()
            networks, wifi_radios = counts["ap"], counts["wifi"]
            ble, bt = counts["ble"], counts["bt"]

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
            # Kismet reports kismet.common.location.speed in km/h (not m/s --
            # treating it as m/s overstated speed by exactly 3.6x, the m/s->km/h
            # constant: a true 5 mph showed as ~18). Convert km/h -> mph.
            speed_kmh = float(loc.get("kismet.common.location.speed", 0) or 0)

            with _lock:
                _gap_end(lat, lon, fix >= 2 and lat is not None)
                _ever_online = True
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
                state["speed_mph"] = round(speed_kmh * 0.62137119, 1)
                state["updated"] = int(time.time())

                # Accumulate distance between successive valid fixes, only while
                # moving (MOVING_MPH). Below that the last point stays where you
                # stopped, so the first leg after pulling away still counts.
                if state["gps_active"] and lat is not None:
                    moving = (state["speed_mph"] or 0) >= MOVING_MPH
                    if _last_point is None:
                        _last_point = (lat, lon)
                    elif moving:
                        d = haversine_miles(_last_point[0], _last_point[1], lat, lon)
                        # Ignore GPS jitter (<2 m) and glitch jumps (>0.5 mi/poll).
                        if 0.00124 < d < 0.5:
                            state["miles"] = round(state["miles"] + d, 3)
                            state["total_miles"] = round(state["total_miles"] + d, 3)
                            DAYLOG.add_miles(d, time.time() + clock_offset())
                        _last_point = (lat, lon)
                    if moving or track["break"]:
                        track_add(lat, lon)  # parked: one point, no drift scribble
                else:
                    _last_point = None
                    track["break"] = True
            save_state()
            save_track()
        except urllib.error.HTTPError as e:
            with _lock:
                _gap_begin()
                state["online"] = False
                if e.code in (401, 403):
                    state["error"] = "Kismet auth failed -- set KISMET_USER / KISMET_PASS"
                else:
                    state["error"] = f"Kismet HTTP {e.code}"
        except Exception as e:
            with _lock:
                _gap_begin()
                state["online"] = False
                state["error"] = f"Kismet not reachable ({e.__class__.__name__})"
        time.sleep(POLL_SECONDS)


def _fox_gps():
    """Current position for the foxhunt (heading_now takes _lock itself)."""
    heading = heading_now()
    with _lock:
        return {"lat": state["lat"], "lon": state["lon"], "fix": bool(state["gps_active"]),
                "heading": heading}


# Footprint: everywhere you've seen one device, searched from your own WigleCSV
# logs (footprint.py), in two scopes: "latest" = the logs directly in Kismet's
# log folder (the drive in progress), "uploaded" = ~/WARDRIVES/uploaded, where all
# finished logs end up. Override with config [footprint] latest / uploaded.
def _footprint_scopes():
    log_dir = ""
    try:
        with open(os.path.join(HERE, "supervise.json")) as fh:
            log_dir = (json.load(fh) or {}).get("log_dir") or ""
    except (OSError, ValueError, AttributeError):
        pass
    split = lambda v: [x.strip() for x in v.split(",") if x.strip()]
    latest = split(_site_opt("footprint", "latest")) or [log_dir or "~/WARDRIVES"]
    uploaded = split(_site_opt("footprint", "uploaded"))
    if not uploaded:       # next to the logs; ~/WARDRIVES/uploaded too when they're elsewhere
        uploaded = [os.path.join(latest[0], "uploaded")]
        if os.path.expanduser(uploaded[0]) != os.path.expanduser("~/WARDRIVES/uploaded"):
            uploaded.append("~/WARDRIVES/uploaded")
    return {"latest": (latest, False), "uploaded": (uploaded, True)}


FOOT = footprint.Footprint(_footprint_scopes)

# Aircraft and mesh nodes, saved next to Kismet's logs (radiolog.py).
def _supervise_rec():
    try:
        with open(SUPERVISE_FILE) as fh:
            return json.load(fh) or {}
    except (OSError, ValueError):
        return {}


def _radiolog_folder():
    return _supervise_rec().get("log_dir") or _footprint_scopes()["latest"][0][0]


def _radiolog_name():  # same rule as bin/kismet-supervise.py
    return re.sub(r"[^A-Za-z0-9_-]+", "-",
                  _site_opt("capture", "device_name") or socket.gethostname()).strip("-") or "Kismet"


def _radiolog_gps():
    g = _fox_gps()
    return (g["lat"], g["lon"]) if g["fix"] and g["lat"] is not None else None


RADIOS.log = radiolog.RadioLog(_radiolog_folder, _radiolog_name, lambda: _supervise_rec().get("started"),
                               _radiolog_gps, clock_offset,
                               radiolog.parse_ids(_site_opt("radios", "mesh_exclude")))

BATTERY = battery.Battery()   # shown with the time in full screen

# "Upload" button: these logs to WDGWars / WiGLE / Wardrift, only when pressed
# (wdgupload.py, csvupload.py). Wardrift uploads need an API key of their own; the
# login in [wardrift] only reads the standings.
_wardrift_key = {"value": _site_opt("wardrift", "api_key")}


def set_wardrift_key(key):
    """Checks the key with Wardrift, then saves it ("" removes it). Returns (ok, message)."""
    if key:
        if not re.fullmatch(r"[!-~]{1,300}", key):
            return False, "that doesn't look like an API key"
        ok, msg = csvupload.check_wardrift_key(key)
        if not ok:
            return False, msg
    try:
        save_site_config("wardrift", {"api_key": key})
    except OSError as e:
        return False, f"could not write config.ini ({e.strerror})"
    _wardrift_key["value"] = key
    return True, "saved" if key else "removed"


def _wigle_key():
    c = RANKINGS.creds.get("wigle") or ()
    return ":".join(c) if c and all(c) else ""


def _uploader(cls, site, key):
    return cls(lambda: [_radiolog_folder(), *_footprint_scopes()["latest"][0]], key,
               os.path.join(HERE, f"{site}-uploads.json"), done=RANKINGS.request_refresh,
               tidy=lambda: SHELF.sweep())


UPLOADERS = {
    "wdgwars": _uploader(wdgupload.Uploader, "wdgwars", lambda: (RANKINGS.creds.get("wdgwars") or ("",))[0]),
    "wigle": _uploader(csvupload.WigleUploader, "wigle", _wigle_key),
    "wardrift": _uploader(csvupload.WardriftUploader, "wardrift", lambda: _wardrift_key["value"]),
}
# Logs that every site with an account has go to the uploaded folder (logshelf.py).
SHELF = logshelf.Shelf(lambda: UPLOADERS.values(), lambda: _footprint_scopes()["uploaded"][0][0], _supervise_rec)
UPLOAD_PATHS = {f"/api/{site}/upload": up for site, up in UPLOADERS.items()}


def uploads_running():
    """[{"site", "step"}] of the uploads that stopping the display would cut off."""
    return [{"site": up.SITE, "step": step} for up in UPLOADERS.values() for step in [up.running()] if step]


# Per-day / all-time unique WiFi + Bluetooth counts from the same logs plus the
# display's own daily record (totals.py, daylog.py). Own thread, started on the first /api/totals request.
TOTALS = totals.Totals(lambda: FOOT._files("latest") + FOOT._files("uploaded") + DAYLOG.files())
_totals_started = threading.Lock()


# Foxhunt: signal list + direction/distance finding for one target (foxhunt.py).
# Its thread only queries Kismet / the Meshtastic radio while the page is open.
FOX = foxhunt.Foxhunt(
    kismet_post=kismet_post, gps=_fox_gps,
    drones=lambda: drones_summary()["items"],
    tag=watchlist.tag, allowed=allowlist.contains,
    mesh_source=_site_opt("foxhunt", "mesh") or "auto")


# Authorized engagement (off unless [engage] enabled = true). This is the only
# part of the dashboard that transmits; see engage.py.
ENGAGE_ON = _site_opt("engage", "enabled").lower() in ("1", "true", "yes", "on")
ENGAGE = engage.Engagement(
    out_dir=os.path.join(HERE, "engagements"),
    log_path=os.path.join(HERE, "engagements.log"),
    sudo=_site_opt("engage", "sudo").lower() in ("1", "true", "yes", "on"),
    dry_run=_site_opt("engage", "dry_run").lower() in ("1", "true", "yes", "on"),
) if ENGAGE_ON else None


def engage_adapter_check(name):
    """Pick the monitor interface for a capture adapter, or refuse. The engagement
    never takes the built-in card or one Kismet is actively using."""
    if name in ("wlan0", "eth0") or not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", name or ""):
        return False, "Choose an external WiFi adapter, not the built-in card."
    try:
        with _lock:
            online = state["online"]
        rows = adapters.collect(kismet_get, online, kismet_post).get("adapters", [])
    except Exception:
        rows = []
    row = next((r for r in rows if r.get("name") == name), None)
    if row is None:
        return False, f"{name} isn't plugged in."
    if row.get("kind") != "wifi":
        return False, f"{name} isn't a WiFi adapter."
    if row.get("active") and row.get("running"):
        return False, f"{name} is wardriving in Kismet. Turn it off in the Adapters strip first, then use it here."
    # Prefer an existing monitor vif (wlan1 -> wlan1mon); else switch the card itself.
    try:
        dev = subprocess.run([adapters._iw(), "dev"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        dev = ""
    ifaces = re.findall(r"Interface (\S+)", dev)
    mon = name + "mon" if (name + "mon") in ifaces else name
    return True, mon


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

    VENDOR_TYPES = {".js": "text/javascript", ".css": "text/css", ".png": "image/png",
                    ".svg": "image/svg+xml", ".webmanifest": "application/manifest+json"}

    def _send_vendor(self):
        """Serve bundled libraries (the map code) so the map works offline, and
        the app-window manifest + icon under /app/."""
        rel = self.path.split("?", 1)[0].lstrip("/")
        # realpath on both sides: a symlinked install (HERE via a link) must
        # still match the resolved file path below
        root = os.path.realpath(os.path.join(HERE, rel.split("/", 1)[0]))
        full = os.path.realpath(os.path.join(HERE, rel))
        ctype = self.VENDOR_TYPES.get(os.path.splitext(full)[1])
        if not full.startswith(root + os.sep) or not ctype or not os.path.isfile(full):
            self._send(404, "not found", "text/plain")
            return
        with open(full, "rb") as fh:
            data = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=86400")
        self.end_headers()
        self.wfile.write(data)

    def _is_local(self):
        """True when the request comes from this laptop itself -- via
        localhost or via its own network address (e.g. 192.168.1.66:8008 in
        the laptop's browser): the client's address is then the address it
        connected to. Other devices on the network are not local."""
        client = self.client_address[0].removeprefix("::ffff:")
        if client in ("127.0.0.1", "::1"):
            return True
        try:
            return client == self.connection.getsockname()[0].removeprefix("::ffff:")
        except OSError:
            return False

    def _local_json(self):
        """Body of a state-changing request, or None (and an error sent).
        Only from this machine, and only as JSON -- a foreign web page can't
        send that here without a CORS preflight this server never grants."""
        if not self._is_local():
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

    def _wifi_one(self):
        """One network: /api/wifi/detail?mac=.. (everything) or /api/wifi/live?mac=.. (signal, packets)."""
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        mac = (q.get("mac") or [""])[0].upper()
        if not netinfo.valid_mac(mac):
            self._send(400, json.dumps({"ok": False, "error": "bad MAC address"}))
            return
        with _lock:
            online = state["online"]
        if not online:
            self._send(200, json.dumps({"ok": False, "online": False, "error": "Kismet is offline"}))
            return
        try:
            if self.path.startswith("/api/wifi/live"):
                net = netinfo.live(mac, kismet_post)
            else:
                try:
                    networks = wifi_networks()
                except (RuntimeError, ValueError):
                    networks = []
                net = netinfo.detail(mac, kismet_get, kismet_post, networks)
        except urllib.error.HTTPError as e:
            net = None if e.code == 404 else e
        except (RuntimeError, ValueError, OSError) as e:
            net = e
        if isinstance(net, Exception):
            self._send(200, json.dumps({"ok": False, "online": True,
                                        "error": f"Kismet error ({net.__class__.__name__})"}))
        elif net is None:
            self._send(200, json.dumps({"ok": False, "online": True, "error": "Kismet doesn't know that network"}))
        else:
            self._send(200, json.dumps({"ok": True, "online": True, "now": int(time.time()), "net": net}))

    def do_POST(self):
        if self.path == "/api/reset":
            global _drive_start_miles
            with _lock:
                # Start a fresh drive: zero this wardrive's odometer. The
                # lifetime total (total_miles) is untouched.
                state["miles"] = 0.0
                _drive_start_miles = 0.0
            save_state()
            track_reset()  # the map's route follows the odometer
            self._send(200, json.dumps({"ok": True}))
        elif self.path == "/api/log-drive":
            row = log_drive("manual")
            self._send(200, json.dumps({"ok": True, "logged": row is not None, "drive": row}))
        elif self.path == "/api/foxhunt/target":
            body = self._local_json()  # choosing what to hunt: this machine only
            if body is None:
                return
            FOX.touch()
            ok = FOX.set_target(str(body.get("key") or ""))
            self._send(200 if ok else 404, json.dumps({"ok": ok}))
        elif self.path == "/api/start":
            if self._local_json() is None:  # only from this laptop
                return
            ok, err = scan_start()
            self._send(200 if ok else 400, json.dumps({"ok": ok, "error": err}))
        elif self.path == "/api/pause":
            if self._local_json() is None:  # only from this laptop
                return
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
                if ok and site == "wardrift" and _wardrift_key["value"]:
                    ok, msg = set_wardrift_key("")   # "Remove account" forgets the upload key too
            else:
                ok, msg = RANKINGS.set_credentials(site, body.get("values") or {})
            self._send(200, json.dumps({"ok": ok, "message": msg}))
        elif self.path == "/api/adapters/toggle":
            body = self._local_json()
            if body is None:
                return
            try:
                name = str(body.get("name") or "")
                on = bool(body.get("on"))
                if on and RADIOS.holds_sdr(name):
                    ok, msg = False, "the adsb card is using the SDR; switch that off first"
                elif on and name == "adsb" and (busy := kismet_sdr_running()):
                    ok, msg = False, f"Kismet's {busy} is using the SDR; switch that off first"
                elif RADIOS.owns(name):
                    ok, msg = RADIOS.set_active(name, bool(body.get("on")))
                else:
                    ok, msg = adapters.set_active(name, bool(body.get("on")),
                                                  kismet_get, kismet_post)
            except RuntimeError as e:
                ok, msg = False, str(e)
            except Exception as e:
                ok, msg = False, f"Kismet error ({e.__class__.__name__})"
            self._send(200, json.dumps({"ok": ok, "message": msg}))
        elif self.path == "/api/battery/screen":
            if self._local_json() is None:  # opens on this computer's own screen
                return
            ok, msg = battery.open_screen()
            self._send(200, json.dumps({"ok": ok, "message": msg}))
        elif self.path == "/api/wardrift/key":
            body = self._local_json()
            if body is None:
                return
            key = str((body.get("values") or {}).get("api_key") or "").strip()
            ok, msg = set_wardrift_key(key) if key else (False, "API key is required")
            self._send(200, json.dumps({"ok": ok, "message": msg}))
        elif self.path in UPLOAD_PATHS:
            body = self._local_json()   # sends your logs out: only from this computer
            if body is None:
                return
            RADIOS.log.flush()          # up to the last second
            ok, msg = UPLOAD_PATHS[self.path].start(body.get("files"), body.get("aircraft") is True,
                                                    body.get("mesh") is True)
            self._send(200, json.dumps({"ok": ok, "message": msg}))
        elif self.path == "/api/adapters/bands":
            body = self._local_json()
            if body is None:
                return
            with _lock:
                online = state["online"]
            try:
                ok, msg = adapters.set_bands(str(body.get("name") or ""), body.get("bands"),
                                             online, kismet_get, kismet_post)
            except Exception as e:
                ok, msg = False, f"could not change bands ({e.__class__.__name__})"
            self._send(200, json.dumps({"ok": ok, "message": msg}))
        elif self.path == "/api/adapters/split":
            body = self._local_json()
            if body is None:
                return
            with _lock:
                online = state["online"]
            try:
                ok, msg = adapters.set_split(body.get("on") is True, online, kismet_get, kismet_post)
            except Exception as e:
                ok, msg = False, f"could not change the band split ({e.__class__.__name__})"
            self._send(200, json.dumps({"ok": ok, "message": msg}))
        elif self.path in ("/api/adapters/plan", "/api/adapters/auto"):
            body = self._local_json()
            if body is None:
                return
            with _lock:
                online = state["online"]
            try:
                if self.path == "/api/adapters/auto":
                    ok, msg = adapters.set_auto(body.get("on") is True, online, kismet_get, kismet_post)
                elif body.get("action") == "keep":
                    ok, msg = adapters.decline_plan()
                else:
                    ok, msg = adapters.apply_plan(None, online, kismet_get, kismet_post)
            except Exception as e:
                ok, msg = False, f"could not plan the bands ({e.__class__.__name__})"
            self._send(200, json.dumps({"ok": ok, "message": msg}))
        elif self.path == "/api/adapters/name":
            body = self._local_json()
            if body is None:
                return
            ok, msg = adapters.set_name(body.get("name"), body.get("nick"))
            self._send(200, json.dumps({"ok": ok, "message": msg}))
        elif self.path in ("/api/engage/start", "/api/engage/stop"):
            body = self._local_json()  # transmits / changes radios: only from this laptop
            if body is None:
                return
            if ENGAGE is None:
                self._send(200, json.dumps({"ok": False, "message": "Engagement is off. Set [engage] enabled = true in config.ini."}))
                return
            try:
                if self.path == "/api/engage/start":
                    ok, msg = ENGAGE.start(body, engage_adapter_check)
                else:
                    ok, msg = ENGAGE.stop()
            except Exception as e:
                ok, msg = False, f"error ({e.__class__.__name__})"
            self._send(200, json.dumps({"ok": ok, "message": msg, "status": ENGAGE.status() if ENGAGE else {}}))
        elif self.path in ("/api/wifi/lock", "/api/wifi/hop"):
            body = self._local_json()  # changes Kismet's radios: only from this laptop
            if body is None:
                return
            uuid = str(body.get("uuid") or "")
            try:
                if self.path == "/api/wifi/lock":
                    netinfo.lock(uuid, str(body.get("channel") or ""), kismet_get, kismet_post)
                else:
                    netinfo.hop(uuid, kismet_get, kismet_post)
                ok, msg = True, ""
            except RuntimeError as e:
                ok, msg = False, str(e)
            except Exception as e:
                ok, msg = False, f"Kismet error ({e.__class__.__name__})"
            self._send(200, json.dumps({"ok": ok, "message": msg}))
        elif self.path == "/api/whitelist":
            body = self._local_json()  # changes what gets flagged: only from this laptop
            if body is None:
                return
            action = str(body.get("action") or "add")
            # One MAC, or several at once ("macs") from the device lists' multi-select.
            macs = body.get("macs") if isinstance(body.get("macs"), list) else [body.get("mac")]
            macs = [str(m or "").strip() for m in macs[:500] if str(m or "").strip()]
            names = body.get("names") if isinstance(body.get("names"), dict) else {}
            ok = False
            for mac in macs:
                name = str(names.get(mac) or body.get("name") or "")
                if action == "remove":
                    ok = allowlist.remove(mac) or ok
                elif action == "mute":
                    ok = allowlist.add(mac, name, str(body.get("kind") or ""), mode="mute") or ok
                else:
                    ok = allowlist.add(mac, name, str(body.get("kind") or "")) or ok
            if action not in ("remove", "mute"):
                # Drop it from the live detections now, so it stops showing at once
                # (the scan loops would otherwise keep it until its KEEP timeout).
                norms = {m.upper() for m in macs}
                with _watch_lock:
                    for k in [k for k in _watch["devices"] if k.upper() in norms]:
                        del _watch["devices"][k]
                with _drones_lock:
                    for k in [k for k in _drones["devices"] if k.upper() in norms]:
                        del _drones["devices"][k]
            self._send(200, json.dumps({"ok": ok, "count": allowlist.count(), "devices": allowlist.items()}))
        elif self.path == "/api/tiles/clear":
            if self._local_json() is None:  # only from this laptop
                return
            removed = TILES.clear()
            self._send(200, json.dumps({"ok": True, "removed": removed, **TILES.stats()}))
        elif self.path == "/api/rankings/refresh":
            started = RANKINGS.request_refresh()
            self._send(200, json.dumps({"ok": True, "started": started}))
        elif self.path == "/api/ap":
            body = self._local_json()  # toggling wlan0's radio: only from this laptop
            if body is None:
                return
            action = body.get("action")
            if action == "select":
                ok, msg = ap_select(body.get("iface"))
                self._send(200 if ok else 400, json.dumps({
                    "ok": ok, "error": None if ok else msg, "msg": msg,
                    "ap": ap_summary(force=True)}))
                return
            if action == "toggle":
                action = "down" if ap_summary(force=True)["on"] else "up"
            elif action == "on":
                action = "up"
            elif action == "off":
                action = "down"
            if action not in ("up", "down"):
                self._send(400, json.dumps({"ok": False, "error": "action must be on / off / toggle"}))
                return
            if action == "up" and body.get("iface"):     # the adapter picked in the menu
                ok, msg = ap_select(body.get("iface"))
                if not ok:
                    self._send(400, json.dumps({"ok": False, "error": msg, "ap": ap_summary(force=True)}))
                    return
            if action == "up" and not ap_summary()["configured"]:
                self._send(400, json.dumps({"ok": False,
                    "error": "set an [ap] password (>= 8 chars) in config.ini first",
                    "ap": ap_summary(force=True)}))
                return
            ok, msg = ap_set(action)
            self._send(200, json.dumps({"ok": ok, "msg": msg, "ap": ap_summary(force=True)}))
        elif self.path == "/api/stop":
            body = self._local_json()       # only from this laptop
            if body is None:
                return
            busy = uploads_running()
            if busy and body.get("cut_uploads") is not True:   # the page asks first
                self._send(409, json.dumps({"ok": False, "error": "an upload is still running", "uploads": busy}))
                return
            row = log_drive("stop")
            stop_supervisor()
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
        elif self.path.startswith("/tiles/"):
            zxy = TILES.parse(self.path)
            if not zxy:
                self._send(404, "bad tile", "text/plain")
                return
            data, src = TILES.get(*zxy)
            if data is None:
                self._send(503 if src == "offline" else 404, src, "text/plain")
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "max-age=86400")
            self.send_header("X-Tile-Source", src)
            self.end_headers()
            self.wfile.write(data)
        elif self.path.startswith(("/vendor/", "/app/")):
            self._send_vendor()
        elif self.path == "/api/ap/adapters":
            if not self._is_local():  # choosing wlan radios: this laptop only
                self._send(403, json.dumps({"error": "local only"}))
                return
            self._send(200, json.dumps({
                "adapters": ap_candidates(),
                "current": _site_opt("ap", "iface") or "wlan0"}))
        elif self.path.startswith("/api/tiles"):
            self._send(200, json.dumps(TILES.stats()))
        elif self.path.startswith("/api/stats"):
            with _lock:
                body = dict(state, kismet_url=KISMET_URL)
            body["local"] = self._is_local()  # can this viewer use Pause / Stop?
            body["lan"] = [dict(a, url=f"http://{a['ip']}:{LISTEN_PORT}") for a in lan_addresses()]
            body["sky"] = SKY.snapshot()
            body["heading"] = heading_now()
            body["battery"] = BATTERY.snapshot()
            body["uploads"] = uploads_running()
            body["scan"] = "waiting" if scan_waiting() else "on"
            body["watch"] = watch_summary()
            body["trackers"] = trackers_summary()
            body["drones"] = drones_summary()
            body["threats"] = threats_summary()
            body["lora"] = lora_summary()
            body["radios"] = RADIOS.summary()
            body["ap"] = ap_summary()
            body["health"] = kismet_health()
            self._send(200, json.dumps(body))
        elif self.path.startswith("/api/track") and not self.path.startswith("/api/trackers"):
            # Incremental: the page sends how many points it has (?from=N for
            # route id ?id=X) and gets only the new ones.
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                start = int((q.get("from") or ["0"])[0])
                cid = int((q.get("id") or ["-1"])[0])
            except ValueError:
                start, cid = 0, -1
            with _lock:
                tid, pts = track["id"], track["points"]
                if cid != tid or start > len(pts):
                    start = 0
                body = {"id": tid, "from": start, "points": pts[start:], "total": len(pts),
                        "pos": [state["lat"], state["lon"]] if state["gps_active"] else None,
                        "fix": state["gps_fix"], "miles": state["miles"],
                        "speed_mph": state["speed_mph"]}
                gaps = list(track["gaps"])
            body["gaps"] = _tag_gaps(gaps, _crashes(_supervise_session()))
            self._send(200, json.dumps(body))
        elif self.path.startswith("/api/gps"):
            body = SKY.details()
            with _lock:
                body["kismet"] = {"fix": state["gps_fix"], "lat": state["lat"], "lon": state["lon"],
                                  "speed_mph": state["speed_mph"], "active": state["gps_active"]}
            self._send(200, json.dumps(body))
        elif self.path.startswith("/api/map-devices"):
            with _lock:
                online = state["online"]
            body = map_devices() if online else {"wifi": [], "bt": []}
            body["lora"] = [d for d in lora_devices() if d.get("lat") is not None]
            body["air"] = [a for a in RADIOS.adsb_aircraft() if a.get("lat") is not None]
            self._send(200, json.dumps(body))
        elif self.path.startswith("/api/all-devices"):
            with _lock:
                online = state["online"]
            self._send(200, json.dumps({"online": online, "now": int(time.time()),
                                        "devices": all_devices() if online else []}))
        elif self.path.startswith("/api/engage/status"):
            self._send(200, json.dumps(ENGAGE.status() if ENGAGE else {"enabled": False}))
        elif self.path.startswith("/api/watch"):
            self._send(200, json.dumps(watch_summary()))
        elif self.path.startswith("/api/trackers"):
            self._send(200, json.dumps(trackers_summary()))
        elif self.path.startswith("/api/drones"):
            self._send(200, json.dumps(drones_summary()))
        elif self.path == "/foxhunt" or self.path.startswith("/foxhunt?"):
            try:
                with open(os.path.join(HERE, "foxhunt.html"), "rb") as fh:
                    self._send(200, fh.read(), "text/html; charset=utf-8")
            except FileNotFoundError:
                self._send(500, "foxhunt.html missing", "text/plain")
        elif self.path.startswith("/api/foxhunt/signals"):
            FOX.touch()
            body = FOX.signals()
            body["local"] = self._is_local()
            self._send(200, json.dumps(body))
        elif self.path.startswith("/api/totals"):
            if _totals_started.acquire(blocking=False):
                TOTALS.start()   # the lock is never released: start once
            self._send(200, json.dumps(TOTALS.get()))
        elif self.path.startswith("/api/footprint"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            self._send(200, json.dumps(FOOT.lookup((q.get("mac") or [""])[0], (q.get("scope") or ["uploaded"])[0])))
        elif self.path.startswith("/api/foxhunt/info"):
            FOX.touch()
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            body = FOX.info((q.get("key") or [""])[0])
            body["whitelist"] = allowlist.mode((body.get("info") or {}).get("mac") or "")
            self._send(200, json.dumps(body))
        elif self.path.startswith("/api/foxhunt/hunt"):
            FOX.touch()
            self._send(200, json.dumps(FOX.hunt()))
        elif self.path.startswith("/api/whitelist"):
            self._send(200, json.dumps({"devices": allowlist.items(), "count": allowlist.count()}))
        elif self.path.startswith("/api/threats"):
            self._send(200, json.dumps(threats_summary()))
        elif self.path.startswith("/api/lora"):
            l = lora_summary()
            self._send(200, json.dumps({"configured": l["configured"], "online": l["online"],
                                        "now": int(time.time()), "devices": lora_devices()}))
        elif self.path.startswith("/api/adsb/info"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            d = RADIOS.adsb_detail((q.get("hex") or [""])[0])
            self._send(200 if d else 404, json.dumps(d or {"error": "aircraft not seen this session"}))
        elif self.path.startswith("/api/adsb"):
            self._send(200, json.dumps({"online": RADIOS.summary()["adsb"], "now": int(time.time()),
                                        "devices": RADIOS.adsb_aircraft()}))
        elif self.path.startswith(("/api/wifi/detail", "/api/wifi/live")):
            self._wifi_one()
        elif self.path.startswith("/api/wifi"):
            with _lock:
                online = state["online"]
            try:
                devices = wifi_networks() if online else []
            except (RuntimeError, ValueError):
                devices = []
            self._send(200, json.dumps({"online": online, "now": int(time.time()),
                                        "devices": devices}))
        elif self.path.startswith("/api/bluetooth"):
            with _lock:
                online = state["online"]
            devices = bluetooth_devices() if online else []
            self._send(200, json.dumps({"online": online, "now": int(time.time()),
                                        "devices": devices}))
        elif self.path.startswith("/api/adapters"):
            with _lock:
                online = state["online"]
            body = adapters.collect(kismet_get, online, kismet_post)
            extra = RADIOS.rows()
            if any(r["name"] == "adsb" for r in extra):
                # the ADS-B card stands for the dongle; drop the bare "detected" placeholder
                body["adapters"] = [r for r in body["adapters"]
                                    if not (r["kind"] == "sdr" and re.fullmatch(r"sdr\d+", r["name"])
                                            and not r["active"])]
            for r in body["adapters"]:
                if r["kind"] == "sdr" and not r["active"] and RADIOS.holds_sdr(r["name"]):
                    r.update(can_toggle=False, note="SDR in use by adsb")
            body["adapters"] += extra
            self._send(200, json.dumps(body))
        elif self.path in UPLOAD_PATHS:
            self._send(200, json.dumps(dict(UPLOAD_PATHS[self.path].status(), local=self._is_local())))
        elif self.path.startswith("/api/rankings"):
            self._send(200, json.dumps(RANKINGS.snapshot()))
        elif self.path.startswith("/api/drives"):
            self._send(200, json.dumps({"drives": read_drives(), "totals": drive_totals()}))
        else:
            self._send(404, json.dumps({"error": "not found"}))


def scan_waiting():
    """Is the launcher waiting for the Start button?"""
    return bool(START_FILE) and not os.path.exists(START_FILE)


def scan_start():
    """Tell the launcher to start Kismet. Returns (ok, error)."""
    global DRIVE_START
    if not START_FILE:
        return False, "Wardrive wasn't opened with its launcher, so start Kismet yourself"
    if scan_waiting():
        DRIVE_START = time.time()      # the drive begins now, not when the app was opened
        try:
            open(START_FILE, "w").close()
        except OSError as e:
            return False, f"couldn't start ({e.strerror})"
    return True, None


def _kismet_running():
    try:
        return subprocess.run(
            ["pgrep", "-x", "kismet"], stdout=subprocess.DEVNULL, timeout=4
        ).returncode == 0
    except Exception:
        return False


def stop_supervisor():
    """Tell the supervisor this is a real Stop, so it can't start Kismet again
    (it may be between two runs, after a crash or to free memory)."""
    try:
        with open(SUPERVISE_FILE) as fh:
            sess = json.load(fh)
        pid = int(sess["pid"])
        if sess.get("ended") or pid <= 1:
            return
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            if b"kismet-supervise" in fh.read():     # not a recycled pid
                os.kill(pid, signal.SIGTERM)
    except (OSError, KeyError, TypeError, ValueError):
        pass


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


class DashboardServer(ThreadingHTTPServer):
    # A bigger accept backlog so a burst of requests (the 1s poll + a device
    # list + the map + vendor files) isn't refused while some handler threads
    # are briefly blocked on a slow Kismet -- that backlog filling is what made
    # the whole page freeze. daemon_threads lets the server exit cleanly even
    # with a handler stuck on Kismet.
    daemon_threads = True
    request_queue_size = 128


def main():
    global _server
    if START_FILE and _site_opt("capture", "autostart").lower() in ("1", "true", "yes", "on"):
        scan_start()
    load_state()
    load_track()
    DAYLOG.start()
    atexit.register(DAYLOG.flush)
    RADIOS.log.start(lambda: RADIOS.mesh if RADIOS.lora_on() else None)
    atexit.register(RADIOS.log.flush)
    t = threading.Thread(target=poll_loop, daemon=True)
    t.start()
    threading.Thread(target=watch_scan_loop, daemon=True).start()
    threading.Thread(target=wifi_sig_loop, daemon=True).start()
    threading.Thread(target=drone_scan_loop, daemon=True).start()
    threading.Thread(target=threats_loop, daemon=True).start()
    threading.Thread(target=bands_loop, daemon=True).start()
    threading.Thread(target=lora_loop, daemon=True).start()
    threading.Thread(target=RADIOS.restore, daemon=True).start()
    RANKINGS.start()
    FOX.start()
    SKY.start()
    BATTERY.start()
    threading.Thread(target=SHELF.sweep, daemon=True).start()   # what the last drive left behind
    srv = DashboardServer(("0.0.0.0", LISTEN_PORT), Handler)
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
