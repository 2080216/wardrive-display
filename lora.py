"""Pull LoRa / mesh nodes from a Quartermaster lora_bridge and normalise them
into the same shape the dashboard uses for Wi-Fi / Bluetooth devices.

The bridge runs on the Cardputer (tools/lora_bridge.py in the Quartermaster
repo) and serves GET /lora.json. Set its URL with [lora] url in config.ini.
"""

import json
import urllib.request


def _num(v):
    try:
        return round(float(v), 1)
    except (TypeError, ValueError):
        return None


def _place(node):
    """Best (lat, lon, how) for a node: its own reported GPS if it sent one,
    else where our receiver heard it strongest."""
    rep = node.get("reported")
    if isinstance(rep, dict) and rep.get("lat") is not None:
        return rep.get("lat"), rep.get("lon"), "reported"
    near = node.get("closest")
    if isinstance(near, dict) and near.get("lat") is not None:
        return near.get("lat"), near.get("lon"), "heard"
    return None, None, ""


def normalise(node):
    name = (node.get("name") or node.get("short_name") or "").strip()
    lat, lon, how = _place(node)
    return {
        "mac": node.get("node_id") or "",
        "name": name,
        "network": node.get("network") or "",
        "role": (node.get("role") or "").strip(),
        "short": (node.get("short_name") or "").strip(),
        "signal": _num(node.get("rssi")),
        "snr": _num(node.get("snr")),
        "hops": node.get("hops") if isinstance(node.get("hops"), int) else None,
        "heard": int(node.get("heard") or 0),
        "first": int(node.get("first_seen") or 0),
        "last": int(node.get("last_seen") or 0),
        "lat": lat, "lon": lon, "located": how,
    }


def fetch(url, timeout=4):
    """(online, nodes) from a bridge, or (False, []) if it can't be reached."""
    if not url:
        return False, []
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read(8 * 1024 * 1024).decode("utf-8"))
    except (OSError, ValueError):
        return False, []
    if not isinstance(data, dict):
        return False, []
    nodes = [normalise(n) for n in data.get("nodes", []) if isinstance(n, dict)]
    nodes.sort(key=lambda d: -d["last"])
    return bool(data.get("online")), nodes
