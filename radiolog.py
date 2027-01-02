"""
Saves the aircraft and mesh nodes heard on a drive (radios.py only shows them).

Kismet's WigleCSV holds WiFi and Bluetooth only, so these get their own files,
next to Kismet's and named the same way:

  NAME-YYYYMMDD-HH-MM-SS.aircraft.json   readsb's aircraft.json shape: every aircraft
                                         heard, with its last known position
  NAME-YYYYMMDD-HH-MM-SS.mesh.json       WDGWars' mesh records: {"meshcore_nodes": [...]}
                                         (Meshtastic nodes go in that slot too,
                                         marked "network": "meshtastic")
  NAME-YYYYMMDD-HH-MM-SS.radios.jsonl    every sighting, one per line, with where you
                                         were. Never uploaded itself; csvupload.py takes
                                         the mesh nodes for Wardrift from it, without
                                         your position.

A file appears with its first entry and is replaced whole every FLUSH_S seconds,
so a power cut costs seconds. A new Kismet session starts new files.

The mesh file holds only nodes this radio received over the air since the
display started, that reported a position. Left out: your own node, [radios]
mesh_exclude, anything that came through the internet (MQTT), and old entries
in the radio's saved node list. Nodes without a position are in .radios.jsonl.

Standard library only.
"""

import json
import os
import re
import sys
import threading
import time

FLUSH_S = 10
AIR_EVERY = 15       # s between .radios.jsonl lines for one aircraft
ROLES = ("CLIENT", "CLIENT_MUTE", "ROUTER", "ROUTER_CLIENT", "REPEATER", "TRACKER", "SENSOR", "TAK",
         "CLIENT_HIDDEN", "LOST_AND_FOUND", "TAK_TRACKER", "ROUTER_LATE", "CLIENT_BASE")


def _utc(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ts))


def _fix(lat, lon):
    """A real position: both set, both on the globe."""
    return bool(lat and lon and abs(lat) <= 90 and abs(lon) <= 180)


def _node_id(num):
    return f"{num & 0xFFFFFFFF:08x}"


def parse_ids(text):
    """'!12345678, 0a1b2c3d' -> {'12345678', '0a1b2c3d'}"""
    return {x.lstrip("!").lower() for x in re.split(r"[\s,]+", text or "") if x}


class RadioLog:
    """folder() -> log folder, name() -> file name prefix, session() -> a value that
    changes with each Kismet session, gps() -> (lat, lon) or None, offset() ->
    seconds to add to this machine's clock to get GPS time."""

    def __init__(self, folder, name, session=lambda: None, gps=lambda: None,
                 offset=lambda: 0.0, exclude=()):
        self._folder, self._name, self._session = folder, name, session
        self._gps, self._offset = gps, offset
        self.exclude = set(exclude)
        self._lock = threading.RLock()
        self._thread = None
        self._reset()

    def _reset(self):
        self.air = {}        # hex -> {"rec", "heard", "pos", "line"}; times are monotonic
        self.mesh = {}       # node id -> upload record + "_first"
        self._mesh_seen = {} # node id -> last packet time already logged
        self._lines = []
        self._base = None
        self._air_dirty = self._mesh_dirty = False

    def counts(self):
        with self._lock:
            return len(self.air), len(self.mesh)

    # Times are kept on the monotonic clock and turned into dates when written:
    # a Pi with no clock battery can jump by hours when it gets the time.
    @staticmethod
    def _mono(ts):
        return time.monotonic() - (time.time() - ts)

    def _date(self, mono):
        return time.time() - (time.monotonic() - mono) + self._offset()

    def _line(self, kind, mono, rec):
        me = self._gps()
        self._lines.append(json.dumps({"time": _utc(self._date(mono)), "kind": kind,
                                       "my_lat": me[0] if me else None, "my_lon": me[1] if me else None,
                                       **rec}, separators=(",", ":")) + "\n")

    # what was heard --------------------------------------------------------
    def add_aircraft(self, a, now):
        """One record from aircraft.json, whose own "now" was `now`."""
        hx = (a.get("hex") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{6}", hx):   # "~..." is not a real ICAO address
            return
        heard = self._mono(now - (a.get("seen") or 0))
        with self._lock:
            old = self.air.get(hx)
            if old and heard <= old["heard"] + 0.5:
                return                             # nothing new received
            rec = {k: v for k, v in a.items() if k not in ("seen", "seen_pos", "lastPosition")}
            pos = old["pos"] if old else None
            if _fix(a.get("lat"), a.get("lon")):
                pos = self._mono(now - (a.get("seen_pos") or 0))
            elif pos is not None:
                rec["lat"], rec["lon"] = old["rec"]["lat"], old["rec"]["lon"]
            else:
                rec.pop("lat", None)
                rec.pop("lon", None)
            if old and not (rec.get("flight") or "").strip() and old["rec"].get("flight"):
                rec["flight"] = old["rec"]["flight"]
            line = old["line"] if old else None
            if line is None or heard - line >= AIR_EVERY:
                self._line("aircraft", heard, {"hex": hx, **a})
                line = heard
            self.air[hx] = {"rec": rec, "heard": heard, "pos": pos, "line": line}
            self._air_dirty = True

    def add_nodes(self, nodes, my_num):
        """MeshLink.snapshot(). Only nodes with an "rf" entry were heard on air."""
        with self._lock:
            for n in nodes:
                rf, nid = n.get("rf"), _node_id(n["num"])
                if not rf or n["num"] == my_num or nid in self.exclude or self._mesh_seen.get(nid) == rf["last"]:
                    continue
                self._mesh_seen[nid] = rf["last"]
                heard = self._mono(rf["last"])
                pos = n.get("pos") or {}
                lat, lon = pos.get("lat"), pos.get("lon")
                role = n.get("role")
                direct = rf["hops"] == 0
                rec = {"node_id": nid,
                       "node_type": ROLES[role] if isinstance(role, int) and role < len(ROLES) else "UNKNOWN",
                       "name": (n.get("long") or n.get("short") or "").strip() or nid,
                       "lat": round(lat, 7) if _fix(lat, lon) else None,
                       "lon": round(lon, 7) if _fix(lat, lon) else None,
                       # a relayed packet's signal is the relay's, not this node's
                       "rssi": rf["rssi"] if direct else None,
                       "type": "MESHTASTIC", "network": "meshtastic"}
                if rf["hops"] is not None:
                    rec["path_hops"] = rf["hops"]
                self._line("mesh", heard, {**rec, "snr": rf["snr"]})
                if rec["lat"] is None:
                    continue
                old = self.mesh.get(nid)
                if old and rec["rssi"] is None and old["rssi"] is not None:
                    rec["rssi"], rec["path_hops"] = old["rssi"], old["path_hops"]  # keep the direct hearing
                rec["_first"] = old["_first"] if old else self._mono(rf["first"])
                self.mesh[nid] = rec
                self._mesh_dirty = True

    # files -----------------------------------------------------------------
    def _path(self, ext):
        if self._base is None:
            folder = os.path.abspath(os.path.expanduser(self._folder()))
            os.makedirs(folder, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H-%M-%S", time.gmtime(time.time() + self._offset()))
            self._base = os.path.join(folder, f"{self._name()}-{stamp}")
        return self._base + ext

    def _replace(self, ext, data):
        path = self._path(ext)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    def flush(self):
        with self._lock:
            try:
                if self._lines:
                    with open(self._path(".radios.jsonl"), "a") as f:
                        f.writelines(self._lines)
                        f.flush()
                        os.fsync(f.fileno())
                    self._lines = []
                if self._air_dirty:
                    m, out = time.monotonic(), []
                    for d in self.air.values():
                        r = dict(d["rec"], seen=round(m - d["heard"], 1))
                        if d["pos"] is not None:
                            r["seen_pos"] = round(m - d["pos"], 1)
                        out.append(r)
                    self._replace(".aircraft.json", {
                        "now": round(self._date(m), 1),
                        "messages": sum(int(r.get("messages") or 0) for r in out), "aircraft": out})
                    self._air_dirty = False
                if self._mesh_dirty:
                    self._replace(".mesh.json", {"networks": [], "aircraft": [], "meshcore_nodes": [
                        dict({k: v for k, v in r.items() if k != "_first"}, first_seen=_utc(self._date(r["_first"])))
                        for r in self.mesh.values()]})
                    self._mesh_dirty = False
            except OSError as e:
                print(f"[radiolog] can't save aircraft / mesh nodes: {e}", file=sys.stderr)

    def start(self, mesh):
        """mesh() -> the current foxhunt.MeshLink, or None when that radio is off."""
        if self._thread:
            return
        self._thread = threading.Thread(target=self._loop, args=(mesh,), name="radiolog", daemon=True)
        self._thread.start()

    def _loop(self, mesh):
        key = self._session()
        while True:
            time.sleep(FLUSH_S)
            try:
                new = self._session()
                if new != key:
                    self.flush()
                    with self._lock:
                        # packets already logged stay logged, in the old files
                        seen = self._mesh_seen
                        self._reset()
                        self._mesh_seen = seen
                    key = new
                link = mesh()
                if link:
                    self.add_nodes(link.snapshot(), link.my_num)
                self.flush()
            except Exception as e:   # never let one odd record end the logging
                print(f"[radiolog] {e.__class__.__name__}: {e}", file=sys.stderr)
