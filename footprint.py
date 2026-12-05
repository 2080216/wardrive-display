"""Device footprint: everywhere *you* have seen one device, from your own logs.

Searches WigleCSV logs for one MAC address and returns each sighting -- time,
place, signal -- grouped by log file (one drive, or one Kismet run of a drive).
Works for WiFi, BLE and classic Bluetooth rows, offline. Two scopes:

  latest   -- the logs directly in the Kismet log folder (~/WARDRIVES, not its
              subfolders): the drive in progress, written live by Kismet.
  uploaded -- everything under ~/WARDRIVES/uploaded, where finished
              logs end up.

No index: the logs are memory-mapped and scanned for "\\n<MAC>," which takes
about a second for half a gigabyte. Split/merged copies of the same drive are
de-duplicated on (time, place, signal). Results are cached briefly per MAC.
Standard library only.
"""

import glob
import mmap
import os
import re
import threading
import time

TS_RE = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d")
MAC_RE = re.compile(r"[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}")
MAX_POINTS = 3000      # points returned for the map (thinned beyond this)
CACHE_S = {"latest": 10, "uploaded": 120}   # the latest logs grow as you drive



class Footprint:
    def __init__(self, scopes):
        """scopes: {name: (folders, recursive)}, or a callable returning that."""
        self._scopes = scopes
        self._cache = {}
        self._lock = threading.Lock()

    def scopes(self):
        sc = self._scopes() if callable(self._scopes) else self._scopes
        out = {}
        for name, (folders, recursive) in (sc or {}).items():
            ds = []
            for d in folders or []:
                d = os.path.abspath(os.path.expanduser(d or ""))
                if d and os.path.isdir(d) and d not in ds:
                    ds.append(d)
            out[name] = (ds, recursive)
        return out

    def _files(self, scope):
        folders, recursive = self.scopes().get(scope, ([], False))
        seen, out = set(), []
        for d in folders:
            pat = os.path.join(d, "**", "*.wiglecsv") if recursive else os.path.join(d, "*.wiglecsv")
            for p in glob.glob(pat, recursive=recursive):
                rp = os.path.realpath(p)
                if rp not in seen:
                    seen.add(rp)
                    out.append(p)
        return sorted(out)

    @staticmethod
    def _scan(path, needles):
        """Yield the CSV lines in one file that start with the MAC."""
        try:
            with open(path, "rb") as fh:
                if os.fstat(fh.fileno()).st_size == 0:
                    return
                with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as m:
                    for nd in needles:
                        i = m.find(nd)
                        while i != -1:
                            j = m.find(b"\n", i + 1)
                            yield m[i + 1: j if j != -1 else len(m)].decode("utf-8", "replace").rstrip("\r")
                            i = m.find(nd, i + 1)
        except (OSError, ValueError):
            return

    def lookup(self, mac, scope="uploaded"):
        mac = (mac or "").strip().upper()
        if not MAC_RE.fullmatch(mac):
            return {"ok": False, "error": "not a MAC address"}
        if scope not in CACHE_S:
            return {"ok": False, "error": "unknown scope"}
        with self._lock:
            hit = self._cache.get((scope, mac))
            if hit and time.time() - hit[0] < CACHE_S[scope]:
                return hit[1]
        t0 = time.time()
        needles = {("\n" + mac + ",").encode(), ("\n" + mac.lower() + ",").encode()}
        files = self._files(scope)
        seen = set()
        drives, points = [], []
        names, types, auths = {}, {}, {}
        for path in files:
            d = None
            for line in self._scan(path, needles):
                f = line.split(",")
                # MAC,SSID,AuthMode,FirstSeen,Channel,Frequency,RSSI,Lat,Lon,Alt,Accuracy,...,Type
                # Kismet's WiFi rows have 12 columns, Bluetooth rows 14, and an SSID
                # may contain commas -- so anchor on the FirstSeen timestamp.
                i = next((k for k in range(3, len(f)) if TS_RE.fullmatch(f[k])), None)
                if i is None or len(f) < i + 6:
                    continue
                # Older Kismet (e.g. 2025.09) writes WigleWifi-1.4 rows with no
                # Frequency column: FirstSeen,Channel,RSSI,Lat,Lon,Alt,Accuracy,Type
                # -- exactly 8 fields from FirstSeen. Newer rows have 9 or 11.
                o = 2 if len(f) - i == 8 else 3
                try:
                    rssi = int(float(f[i + o]))
                    lat, lon = float(f[i + o + 1]), float(f[i + o + 2])
                except ValueError:
                    continue
                when, auth, typ = f[i], f[i - 1].strip(), f[-1].strip()
                ssid = ",".join(f[1:i - 1]).strip()
                if ssid.upper() == mac:
                    ssid = ""  # Kismet puts the MAC in the name column of unnamed BLE devices
                key = (when, round(lat, 5), round(lon, 5), rssi)
                if key in seen:
                    continue  # the same sighting in a split/merged copy of a log
                seen.add(key)
                if d is None:
                    d = {"file": os.path.basename(path), "folder": os.path.basename(os.path.dirname(path)),
                         "first": when, "last": when, "count": 0, "located": 0, "best": None, "best_at": None}
                    drives.append(d)
                d["count"] += 1
                d["first"], d["last"] = min(d["first"], when), max(d["last"], when)
                if ssid:
                    names[ssid] = names.get(ssid, 0) + 1
                if typ:
                    types[typ] = types.get(typ, 0) + 1
                if auth:
                    auths[auth] = auths.get(auth, 0) + 1
                if lat or lon:
                    d["located"] += 1
                    points.append([round(lat, 6), round(lon, 6), rssi, when, d])
                    if d["best"] is None or rssi > d["best"]:
                        d["best"], d["best_at"] = rssi, [round(lat, 6), round(lon, 6)]
        drives = [x for x in drives if x["count"]]
        drives.sort(key=lambda x: x["first"])
        idx = {id(x): i for i, x in enumerate(drives)}
        for p in points:
            p[4] = idx[id(p[4])]   # point -> index of its drive in the sorted list
        points.sort(key=lambda p: p[3])
        out_points = points
        if len(out_points) > MAX_POINTS:  # thin evenly for the map
            step = len(out_points) / MAX_POINTS
            out_points = [out_points[int(i * step)] for i in range(MAX_POINTS)]
        res = {"ok": True, "mac": mac, "scope": scope, "folders": self.scopes().get(scope, ([], 0))[0], "sightings": sum(x["count"] for x in drives),
               "located": len(points), "drives": drives,
               "points": out_points, "names": sorted(names, key=lambda n: -names[n])[:20],
               "types": types, "auth": max(auths, key=auths.get) if auths else "",
               "first": drives[0]["first"] if drives else "", "last": drives[-1]["last"] if drives else "",
               "files_searched": len(files), "ms": round((time.time() - t0) * 1000)}
        if points:
            lats, lons = [p[0] for p in points], [p[1] for p in points]
            res["bounds"] = [[min(lats), min(lons)], [max(lats), max(lons)]]
        with self._lock:
            self._cache[(scope, mac)] = (time.time(), res)
            if len(self._cache) > 200:
                self._cache.pop(next(iter(self._cache)))
        return res
