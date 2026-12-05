"""User allow-list (whitelist) of devices to ignore in detections.

MAC-keyed. Each entry has a mode:
  "ignore" -- skipped by the surveillance / tracker watchlist, by tracker
              follow-detection, and by drone detection, so your own AirTag,
              phone or home access point stops getting flagged and notifying.
  "mute"   -- still flagged and listed, but the dashboard raises no pop-up or
              sound for it (the frontend checks the mode).
Persisted to a small git-ignored JSON file so it survives restarts.
"""

import json
import os
import time
import threading

_lock = threading.Lock()
_path = None
_devices = {}   # normalized MAC -> {"mac", "name", "kind", "added", "mode"}
MODES = ("ignore", "mute")


def _norm(mac):
    return (mac or "").strip().upper()


def init(path):
    """Point the allow-list at its JSON file and load it."""
    global _path
    _path = path
    load()


def load():
    global _devices
    out = {}
    try:
        with open(_path) as fh:
            data = json.load(fh)
        items = data.get("devices", []) if isinstance(data, dict) else data
        for it in items or []:
            if isinstance(it, dict):
                mac, name, kind, added = it.get("mac"), it.get("name", ""), it.get("kind", ""), it.get("added", 0)
                mode = it.get("mode") if it.get("mode") in MODES else "ignore"
            else:
                mac, name, kind, added, mode = it, "", "", 0, "ignore"
            mac = _norm(mac)
            if mac:
                out[mac] = {"mac": mac, "name": (name or "").strip(), "kind": kind or "",
                            "added": int(added or 0), "mode": mode}
    except (OSError, ValueError, TypeError):
        out = {}
    with _lock:
        _devices = out


def _save_locked():
    if not _path:
        return
    tmp = _path + ".tmp"
    try:
        with open(tmp, "w") as fh:
            json.dump({"devices": list(_devices.values())}, fh, indent=1)
        os.replace(tmp, _path)
    except OSError:
        pass


def contains(mac):
    """True if the device is ignored (muted devices are still detected)."""
    with _lock:
        d = _devices.get(_norm(mac))
        return bool(d) and d["mode"] == "ignore"


def mode(mac):
    """"ignore", "mute" or "" (not on the list)."""
    with _lock:
        d = _devices.get(_norm(mac))
        return d["mode"] if d else ""


def is_muted(mac):
    with _lock:
        d = _devices.get(_norm(mac))
        return bool(d) and d["mode"] == "mute"


def add(mac, name="", kind="", mode="ignore"):
    """Add or update a device. Re-adding a muted device as "ignore" (or the
    reverse) switches its mode and keeps its label unless a new one is given."""
    mac = _norm(mac)
    if not mac or mode not in MODES:
        return False
    with _lock:
        prev = _devices.get(mac) or {}
        _devices[mac] = {"mac": mac, "name": (name or "").strip() or prev.get("name", ""),
                         "kind": kind or prev.get("kind", ""),
                         "added": prev.get("added") or int(time.time()), "mode": mode}
        _save_locked()
    return True


def remove(mac):
    mac = _norm(mac)
    with _lock:
        existed = _devices.pop(mac, None) is not None
        if existed:
            _save_locked()
    return existed


def items():
    with _lock:
        return sorted(_devices.values(), key=lambda d: -d["added"])


def count():
    with _lock:
        return len(_devices)
