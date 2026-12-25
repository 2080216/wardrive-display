"""
Offline aircraft lookup for ADS-B: registration, type, owner/operator,
country and military flag for an ICAO hex address, from the database tar1090
installs (wiedehopf/tar1090-db, gzipped JSON split by hex prefix), plus the
plain-language meaning of the codes readsb reports.

Owner groups (federal, state, county, city, other government, news helicopters) come
from data/owner_aircraft.json.gz, built from the FAA registry by
bin/build-owner-aircraft.py. US aircraft only.

Nothing here goes online. If tar1090 isn't installed the lookup just returns
what readsb itself knows. Set a different folder with [radios] aircraft_db.

Standard library only.
"""

import glob
import gzip
import json
import os
import re
import threading

DB_DIRS = ("/usr/local/share/tar1090/git-db/db", "/usr/share/tar1090/git-db/db",
           "/usr/local/share/tar1090/html/db2")
OWNERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "owner_aircraft.json.gz")
OWNER_GROUPS = ("federal", "state", "county", "city", "other", "news")
FLAGS_GLOBS = ("/usr/local/share/tar1090/html/flags*.js", "/usr/share/tar1090/html/flags*.js")

CATEGORY = {
    "A0": "No category info", "A1": "Light aircraft (< 15,500 lb)", "A2": "Small aircraft (15,500–75,000 lb)",
    "A3": "Large aircraft (75,000–300,000 lb)", "A4": "High-vortex large (e.g. B757)",
    "A5": "Heavy aircraft (> 300,000 lb)", "A6": "High performance (> 5 g, > 400 kt)", "A7": "Rotorcraft (helicopter)",
    "B0": "No category info", "B1": "Glider / sailplane", "B2": "Lighter-than-air (balloon/blimp)",
    "B3": "Parachutist / skydiver", "B4": "Ultralight / hang-glider / paraglider", "B6": "Drone (UAV)",
    "B7": "Space / trans-atmospheric vehicle", "C0": "No category info", "C1": "Surface vehicle — emergency",
    "C2": "Surface vehicle — service", "C3": "Point obstacle (incl. tethered balloon)",
    "C4": "Cluster obstacle", "C5": "Line obstacle",
}
SQUAWK = {"7500": "HIJACK", "7600": "RADIO FAILURE", "7700": "GENERAL EMERGENCY",
          "1200": "VFR (US)", "7000": "VFR (Europe)", "1202": "Glider (US)"}
SOURCE = {
    "adsb_icao": "ADS-B (transponder)", "adsb_icao_nt": "ADS-B (non-transponder emitter)",
    "adsr_icao": "ADS-R (rebroadcast)", "tisb_icao": "TIS-B (ground radar rebroadcast)",
    "adsc": "ADS-C (satellite)", "mlat": "MLAT (multilateration)", "other": "Other",
    "mode_s": "Mode S only (no position broadcast)", "adsb_other": "ADS-B (non-ICAO address)",
    "adsr_other": "ADS-R (non-ICAO address)", "tisb_other": "TIS-B (non-ICAO address)",
    "tisb_trackfile": "TIS-B track file",
}
EMERGENCY = {"general": "General emergency", "lifeguard": "Medical (lifeguard)", "minfuel": "Minimum fuel",
             "nordo": "No radio", "unlawful": "Hijack (unlawful interference)", "downed": "Downed aircraft",
             "reserved": "Emergency (reserved code)"}
WTC = {"L": "Light", "M": "Medium", "H": "Heavy", "J": "Super"}
DESC_KIND = {"L": "Landplane", "S": "Seaplane", "A": "Amphibian", "H": "Helicopter", "G": "Gyrocopter",
             "T": "Tilt-rotor", "D": "Drone"}
ENGINE = {"J": "jet", "T": "turboprop", "P": "piston", "E": "electric", "R": "rocket"}
NAV_MODES = {"autopilot": "Autopilot", "vnav": "VNAV", "althold": "Altitude hold", "approach": "Approach",
             "lnav": "LNAV", "tcas": "TCAS"}


def _load_gz_json(path):
    try:
        with open(path, "rb") as f:
            raw = f.read()
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, EOFError):
        return None


class AircraftDB:
    def __init__(self, folder=""):
        self.dir = folder or next((d for d in DB_DIRS if os.path.isfile(os.path.join(d, "files.js"))), "")
        self._lock = threading.Lock()
        self._files = {}        # prefix -> dict
        self._types = None
        self._ops = None
        self._mil = None
        self._countries = None
        self._owners = None

    @property
    def available(self):
        return bool(self.dir)

    def _file(self, prefix):
        with self._lock:
            if prefix not in self._files:
                if len(self._files) > 40:  # each is 0.1–1 MB of JSON once loaded
                    self._files.pop(next(iter(self._files)))
                self._files[prefix] = _load_gz_json(os.path.join(self.dir, prefix + ".js")) or {}
            return self._files[prefix]

    def _aux(self, name):
        attr = "_" + name
        if getattr(self, attr) is None:
            setattr(self, attr, (_load_gz_json(os.path.join(self.dir, name_file(name))) or {}) if self.dir else {})
        return getattr(self, attr)

    def _record(self, hexid):
        """[reg, type, flags, desc, ...] from the prefix tree (tar1090's dbloader)."""
        if not self.dir:
            return None
        prefix = hexid[:1]
        while True:
            data = self._file(prefix)
            if not data:
                return None
            kids = data.get("children") or []
            nxt = hexid[:len(prefix) + 1]
            if nxt in kids and len(nxt) < len(hexid):
                prefix = nxt
                continue
            return data.get(hexid[len(prefix):])

    def _military_range(self, n):
        if self._mil is None:
            r = _load_gz_json(os.path.join(self.dir, "ranges.js")) if self.dir else None
            self._mil = [(int(a, 16), int(b, 16)) for a, b in (r or {}).get("military", [])]
        return any(a <= n <= b for a, b in self._mil)

    def _country(self, n):
        if self._countries is None:
            self._countries = []
            for g in FLAGS_GLOBS:
                for path in glob.glob(g):
                    try:
                        with open(path, encoding="utf-8", errors="replace") as f:
                            txt = f.read()
                    except OSError:
                        continue
                    for m in re.finditer(r"start:\s*0x([0-9A-Fa-f]+),\s*end:\s*0x([0-9A-Fa-f]+),\s*"
                                         r"country:\s*\"([^\"]+)\"(?:,\s*country_code:\s*\"(\w*)\")?", txt):
                        self._countries.append((int(m.group(1), 16), int(m.group(2), 16),
                                                m.group(3), m.group(4) or ""))
                    if self._countries:
                        break
                if self._countries:
                    break
        for a, b, name, code in self._countries:
            if a <= n <= b:
                return name, code
        return "", ""

    def _owner(self, hexid):
        """(group, owner name) of a government or news aircraft, else ("", "")."""
        if self._owners is None:
            self._owners = _load_gz_json(OWNERS_FILE) or {}
        try:
            group, name = self._owners["owners"][self._owners["aircraft"][hexid]]
            return group, name
        except (KeyError, IndexError, TypeError, ValueError):
            return "", ""

    def lookup(self, hexid, callsign=""):
        real = not (hexid or "").startswith("~")     # "~" = not an ICAO address
        hexid = (hexid or "").strip().upper().lstrip("~")
        out = {"db": self.available}
        try:
            n = int(hexid, 16)
        except ValueError:
            return out
        rec = self._record(hexid)
        if isinstance(rec, list):
            reg, typ, flags, desc = (rec + [None] * 4)[:4]
            flags = flags or ""
            out.update(registration=reg or "", type=typ or "", type_desc=desc or "",
                       military=flags[:1] == "1", interesting=flags[1:2] == "1",
                       pia=flags[2:3] == "1", ladd=flags[3:4] == "1")
            if len(rec) > 4 and rec[4]:
                out["owner"] = rec[4]
            if len(rec) > 5 and rec[5]:
                out["year"] = rec[5]
        out["military"] = bool(out.get("military")) or (self._military_range(n) if self.dir else False)
        out["country"], out["country_code"] = self._country(n)
        out["group"], owner = self._owner(hexid) if real else ("", "")
        if owner:
            out["owner"] = owner
        typ = out.get("type")
        if typ:
            t = self._aux("types").get(typ)
            if isinstance(t, list) and t:
                out["type_name"] = t[0] or ""
                code = t[1] if len(t) > 1 else ""
                if code and len(code) == 3:
                    out["airframe"] = (f"{DESC_KIND.get(code[0], code[0])}, {code[1]} "
                                       f"{ENGINE.get(code[2], code[2])} engine{'s' if code[1] not in '1' else ''}")
                if len(t) > 2 and t[2]:
                    out["wake"] = WTC.get(t[2], t[2])
        cs = (callsign or "").strip().upper()
        m = re.match(r"^([A-Z]{3})\d", cs)
        if m:
            op = self._aux("ops").get(m.group(1))
            if isinstance(op, dict):
                out["operator"] = op.get("n") or ""
                out["operator_country"] = op.get("c") or ""
                out["radio_callsign"] = op.get("r") or ""
        return out


def name_file(name):
    return {"types": "icao_aircraft_types2.js", "ops": "operators.js"}[name]


def explain(a):
    """Plain-language notes for readsb fields in one aircraft record."""
    out = {}
    if a.get("category"):
        out["category"] = CATEGORY.get(a["category"], a["category"])
    if a.get("squawk"):
        out["squawk"] = SQUAWK.get(a["squawk"], "")
    if a.get("type"):
        out["source"] = SOURCE.get(a["type"], a["type"])
    if a.get("emergency") and a["emergency"] != "none":
        out["emergency"] = EMERGENCY.get(a["emergency"], a["emergency"].replace("_", " "))
    if a.get("nav_modes"):
        out["nav_modes"] = ", ".join(NAV_MODES.get(m, m) for m in a["nav_modes"])
    return out
