"""
Satellite view from gpsd.

Kismet only passes on the position fix, so this reads gpsd directly
(default localhost:2947 -- the same gpsd Kismet uses) and keeps the latest
SKY report: every satellite the receiver can see, its signal strength, and
whether it is used ("locked") in the current fix.

Runs in its own thread and reconnects on its own; if gpsd isn't running the
dashboard simply shows no satellite data. Standard library only.
"""

import json
import socket
import threading
import time

# gpsd gnssid -> (constellation, letter used in satellite labels)
GNSS = {
    0: ("GPS", "G"), 1: ("SBAS", "S"), 2: ("Galileo", "E"), 3: ("BeiDou", "C"),
    4: ("IMES", "I"), 5: ("QZSS", "J"), 6: ("GLONASS", "R"), 7: ("NavIC", "N"),
}
STALE_AFTER = 15  # seconds without a SKY report before the view is dropped


def _constellation(sat):
    g = sat.get("gnssid")
    if g in GNSS:
        return GNSS[g]
    # Older gpsd: infer from the NMEA-style PRN numbering.
    p = int(sat.get("PRN") or 0)
    if 1 <= p <= 32:
        return GNSS[0]
    if 33 <= p <= 64 or 120 <= p <= 158:
        return GNSS[1]
    if 65 <= p <= 96:
        return GNSS[6]
    if 193 <= p <= 202:
        return GNSS[5]
    if 201 <= p <= 237 or 401 <= p <= 437:
        return GNSS[3]
    if 301 <= p <= 336:
        return GNSS[2]
    return ("Other", "?")


def _sat_row(sat):
    name, letter = _constellation(sat)
    num = sat.get("svid") if sat.get("svid") is not None else sat.get("PRN")
    ss = sat.get("ss")
    return {
        "id": f"{letter}{num}",
        "system": name,
        "prn": sat.get("PRN"),
        "snr": round(float(ss)) if isinstance(ss, (int, float)) else None,  # dB-Hz
        "el": sat.get("el"),
        "az": sat.get("az"),
        "used": bool(sat.get("used")),
    }


class Sky:
    def __init__(self, host="localhost", port=2947):
        self.host, self.port = host, int(port)
        self.lock = threading.Lock()
        self.connected = False
        self.devices = []
        self.sats = []
        self.mode = 0          # gpsd TPV mode: 0/1 no fix, 2 = 2D, 3 = 3D
        self.updated = 0.0
        self.tpv = {}          # latest position report (for the GPS details window)
        self.tpv_time = 0.0
        self.dop = {}          # dilution of precision from SKY
        self.device_info = {}  # path -> {driver, subtype, bps}
        # Satellites-used count from a SKY report that has no satellite list.
        # gpsd sends that when the receiver gives a fix ($GGA) but no $GSV
        # sky view, e.g. a CASIC/AT6558 clone left in u-blox binary mode.
        self.used_only = 0
        self.used_only_time = 0.0

    def snapshot(self):
        with self.lock:
            now = time.time()
            fresh = self.updated and now - self.updated < STALE_AFTER
            tpv_fresh = self.tpv_time and now - self.tpv_time < STALE_AFTER
            sats = list(self.sats) if fresh else []
            sats.sort(key=lambda s: (not s["used"], -(s["snr"] or 0), s["id"]))
            by_sys = {}
            for s in sats:
                b = by_sys.setdefault(s["system"], {"seen": 0, "used": 0})
                b["seen"] += 1
                b["used"] += s["used"]
            return {
                "gpsd": self.connected,
                "receiver": bool(self.devices),
                "seen": len(sats),
                "used": sum(s["used"] for s in sats),
                "by_system": by_sys,
                "sats": sats,
                # Count of satellites used when gpsd has no per-satellite list
                # (no signal levels available); 0 when a full list is present.
                "used_only": (self.used_only if not sats and self.used_only_time
                              and now - self.used_only_time < STALE_AFTER else 0),
                "mode": self.mode if tpv_fresh else 0,
                "course": self.tpv.get("track") if tpv_fresh else None,
            }

    def _handle(self, msg):
        cls = msg.get("class")
        with self.lock:
            if cls == "DEVICES":
                self.devices = [d.get("path", "") for d in msg.get("devices") or []]
                for d in msg.get("devices") or []:
                    self._device(d)
            elif cls == "DEVICE":
                path = msg.get("path", "")
                if msg.get("activated") == 0:
                    self.devices = [d for d in self.devices if d != path]
                elif path:
                    if path not in self.devices:
                        self.devices.append(path)
                    self._device(msg)
            elif cls == "TPV":
                self.mode = int(msg.get("mode") or 0)
                keep = ("time", "lat", "lon", "altHAE", "altMSL", "alt", "speed", "track",
                        "climb", "eph", "epx", "epy", "epv", "eps")
                self.tpv = {k: msg[k] for k in keep if k in msg}
                self.tpv["mode"] = self.mode
                self.tpv_time = time.time()
            elif cls == "SKY":
                dop = {k: msg[k] for k in ("hdop", "vdop", "pdop", "gdop", "tdop") if k in msg}
                if dop:
                    self.dop = dop
                if "satellites" in msg:
                    # Some receivers send SKY with only DOPs in between full
                    # reports; only a report with a satellite list replaces ours.
                    self.sats = [_sat_row(s) for s in msg["satellites"] if isinstance(s, dict)]
                    self.updated = time.time()
                elif msg.get("nSat") == 0:
                    # gpsd has a sky view, but it is empty right now
                    self.sats = []
                    self.updated = time.time()
                if "satellites" not in msg and msg.get("uSat"):
                    self.used_only = int(msg["uSat"])
                    self.used_only_time = time.time()

    def _device(self, d):
        info = self.device_info.setdefault(d.get("path", ""), {})
        for k in ("driver", "subtype", "subtype1", "bps"):
            if d.get(k):
                info[k] = d[k]

    def details(self):
        """Everything for the GPS details window."""
        snap = self.snapshot()
        with self.lock:
            fresh = self.tpv_time and time.time() - self.tpv_time < STALE_AFTER
            snap["tpv"] = dict(self.tpv) if fresh else {}
            snap["dop"] = dict(self.dop) if snap["seen"] else {}
            snap["devices"] = [dict(self.device_info.get(p, {}), path=p) for p in self.devices]
        return snap

    def _run_once(self):
        with socket.create_connection((self.host, self.port), timeout=10) as s:
            s.sendall(b'?WATCH={"enable":true,"json":true};\n')
            s.settimeout(30)
            with self.lock:
                self.connected = True
            buf = b""
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    return
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(msg, dict):
                        self._handle(msg)
                if len(buf) > 1 << 20:  # runaway line; resync
                    buf = b""

    def loop(self):
        while True:
            try:
                self._run_once()
            except (OSError, ValueError):
                pass
            with self.lock:
                self.connected = False
                self.devices = []
            time.sleep(5)

    def start(self):
        threading.Thread(target=self.loop, daemon=True).start()
