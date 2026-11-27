"""User allow-list (whitelist) of devices to ignore in detections.

MAC-keyed. A device on this list is skipped by the surveillance / tracker
watchlist, by tracker follow-detection, and by drone detection -- so your own
AirTag, phone or home access point stops getting flagged and notifying.
Persisted to a small git-ignored JSON file so it survives restarts.
"""

import json
import os
import time
import threading

_lock = threading.Lock()
_path = None
_devices = {}   # normalized MAC -> {"mac", "name", "kind", "added"}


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
            else:
                mac, name, kind, added = it, "", "", 0
            mac = _norm(mac)
            if mac:
                out[mac] = {"mac": mac, "name": (name or "").strip(), "kind": kind or "",
                            "added": int(added or 0)}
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
    with _lock:
        return _norm(mac) in _devices


def add(mac, name="", kind=""):
    mac = _norm(mac)
    if not mac:
        return False
    with _lock:
        prev = _devices.get(mac)
        _devices[mac] = {"mac": mac, "name": (name or "").strip(),
                         "kind": kind or (prev or {}).get("kind", ""),
                         "added": (prev or {}).get("added") or int(time.time())}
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
