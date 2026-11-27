"""Spot drones / UAVs in what Kismet sees.

Kismet does the real work: it decodes DJI DroneID elements in WiFi beacons and
FAA/ASTM Open Drone ID (Remote ID) broadcasts over WiFi and Bluetooth LE, and
attaches a `uav.device` record to the transmitting device. This module turns
that record into a compact dict for the dashboard, and falls back to matching
known drone-maker OUIs / names for devices Kismet didn't parse as a UAV.

Remote ID is a legal broadcast beacon, so a hit here is "a drone announced
itself nearby," not proof of anything hostile. The operator (pilot) location is
part of the Remote ID message when the drone sends it.
"""

import re

# Device-level key Kismet attaches the UAV record under (phy_uav_drone.cc).
UAV_KEY = "uav.device"

# Sub-field keys inside the uav.device record (phy_uav_drone.h).
F_MANUF = "uav.manufacturer"
F_MODEL = "uav.model"
F_SERIAL = "uav.serialnumber"
F_MATCH = "uav.match_type"
F_LAST_TELEM = "uav.last_telemetry"
F_HOME = "uav.telemetry.home_location"
F_APP = "uav.telemetry.app_location"          # operator / pilot location
F_REMOTEID = "uav.remoteid"
# inside a telemetry entry
T_LOC = "uav.telemetry.location"
T_HEIGHT = "uav.telemetry.height"
T_AIRBORNE = "uav.telemetry.airborne"
T_MOTOR = "uav.telemetry.motor_on"
# inside the remoteid record
R_SERIAL = "uav.remoteid.serial_number"
R_OPERATOR = "uav.remoteid.operator_id"
R_SELFID = "uav.remoteid.self_id"
R_SPEED = "uav.remoteid.speed_horizontal"
R_ALT_GEO = "uav.remoteid.altitude_geo"
R_HEIGHT = "uav.remoteid.height"
R_DIR = "uav.remoteid.direction"

GEO = "kismet.common.location.geopoint"       # [lon, lat] inside a location triplet

# Known drone-maker OUIs (first three MAC octets) -- a conservative fallback for
# devices Kismet hasn't tagged as a UAV. Best-effort and spoofable.
MAKER_OUIS = {
    0x60601f: "DJI", 0x34d262: "DJI", 0x481cb9: "DJI",
    0x001e73: "Parrot", 0x00121c: "Parrot", 0x00267e: "Parrot",
    0x903ae6: "Parrot", 0xa0143d: "Parrot", 0x9003b7: "Parrot",
    0x90f007: "Autel",
}

_NAME = re.compile(
    r"\b(dji|mavic|phantom|matrice|inspire|avata|tello|parrot|anafi|bebop|"
    r"autel|evo\s?ii|skydio|yuneec|typhoon|hubsan|holy\s?stone|drone|uav|quadcopter)\b",
    re.I)
_MAKER = [
    ("DJI", re.compile(r"\b(dji|mavic|phantom|matrice|inspire|avata|tello)\b", re.I)),
    ("Parrot", re.compile(r"\b(parrot|anafi|bebop)\b", re.I)),
    ("Autel", re.compile(r"\b(autel|evo)\b", re.I)),
    ("Skydio", re.compile(r"\bskydio\b", re.I)),
    ("Yuneec", re.compile(r"\b(yuneec|typhoon)\b", re.I)),
    ("Hubsan", re.compile(r"\bhubsan\b", re.I)),
]


def _oui(mac):
    try:
        a, b, c = (int(x, 16) for x in mac.split(":")[:3])
        return a << 16 | b << 8 | c
    except (ValueError, AttributeError):
        return None


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None  # drop NaN


def _geo(triplet):
    """(lat, lon) from a Kismet location triplet (or a raw [lon, lat]), or None."""
    pt = triplet
    if isinstance(triplet, dict):
        pt = triplet.get(GEO)
    if isinstance(pt, (list, tuple)) and len(pt) == 2:
        try:
            lon, lat = float(pt[0]), float(pt[1])
        except (TypeError, ValueError):
            return None
        if lat or lon:
            return [round(lat, 6), round(lon, 6)]
    return None


def _maker(manuf, name, oui):
    if oui in MAKER_OUIS:
        return MAKER_OUIS[oui]
    for label, rx in _MAKER:
        if rx.search(manuf or "") or rx.search(name or ""):
            return label
    return ""


def classify(row):
    """Turn a Kismet device row into a drone dict, or None if it isn't one.

    `row` uses the short aliases requested in DRONE_FIELDS (server.py): mac,
    name, type, manuf, last, sig, loc (avg_loc geopoint), uav (the whole
    uav.device record, or None).
    """
    mac = row.get("mac") or ""
    name = (row.get("name") or "").strip()
    name = "" if name == mac else name
    manuf = (row.get("manuf") or "").strip()
    dtype = row.get("type") or ""
    oui = _oui(mac)
    uav = row.get("uav")
    heard = _geo(row.get("loc"))

    if isinstance(uav, dict) and uav:
        rid = uav.get(F_REMOTEID) if isinstance(uav.get(F_REMOTEID), dict) else {}
        tel = uav.get(F_LAST_TELEM) if isinstance(uav.get(F_LAST_TELEM), dict) else {}
        maker = (uav.get(F_MANUF) or _maker(manuf, name, oui) or "").strip()
        if maker.lower() in ("", "unknown"):
            maker = "DJI" if "DJI" in dtype.upper() else (maker or "Unknown")
        serial = (rid.get(R_SERIAL) or uav.get(F_SERIAL) or "").strip()
        drone_loc = _geo(tel.get(T_LOC))
        op_loc = _geo(uav.get(F_APP))
        home_loc = _geo(uav.get(F_HOME))
        remote = bool(rid)
        return {
            "mac": mac, "name": name, "maker": maker,
            "model": (uav.get(F_MODEL) or "").strip(),
            "serial": serial,
            "operator_id": (rid.get(R_OPERATOR) or "").strip(),
            "self_id": (rid.get(R_SELFID) or "").strip(),
            "match": (uav.get(F_MATCH) or "").strip(),
            "source": "remoteid" if remote else ("dji" if "DJI" in dtype.upper() else "uav"),
            "signal": _num(row.get("sig")),
            "drone_loc": drone_loc, "op_loc": op_loc, "home_loc": home_loc,
            "heard_loc": heard,
            "height": _num(tel.get(T_HEIGHT)) if tel else _num(rid.get(R_HEIGHT)),
            "altitude": _num(rid.get(R_ALT_GEO)),
            "speed": _num(rid.get(R_SPEED)),
            "heading": _num(rid.get(R_DIR)),
            "airborne": bool(tel.get(T_AIRBORNE)) if tel else None,
            "confident": True,
        }

    # Fallback: vendor / name match only (Kismet didn't decode a UAV record).
    maker = _maker(manuf, name, oui)
    if not maker and not _NAME.search(name):
        return None
    return {
        "mac": mac, "name": name, "maker": maker or "Unknown",
        "model": "", "serial": "", "operator_id": "", "self_id": "", "match": "",
        "source": "oui", "signal": _num(row.get("sig")),
        "drone_loc": None, "op_loc": None, "home_loc": None, "heard_loc": heard,
        "height": None, "altitude": None, "speed": None, "heading": None,
        "airborne": None, "confident": False,
    }
