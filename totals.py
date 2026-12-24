"""Per-day and all-time totals of unique devices, counted from your own logs.

The live tiles count only the drive in progress (and the drives.csv sums count
a device again on every drive it shows up in). This reads the WigleCSV logs --
the same folders as the footprint search: the Kismet log folder (the drive in
progress) and ~/WARDRIVES/uploaded (finished logs, recursive) -- and
counts each MAC once per day and once overall, split into WiFi networks, BLE
and classic Bluetooth. Split/merged copies of a log contain the same MACs, so
they don't inflate anything. The display's own daily record (daylog.py) is merged
in the same way: it covers machines where Kismet writes no WigleCSV and drives
that ended in a power cut, and it is where the miles per day come from.

Runs in its own thread. Each file is parsed once and its result kept until the
file's size or mtime changes, so only the live logs are re-read as they grow.
Standard library only.
"""

import datetime
import os
import re
import threading
import time

import daylog

# ",<date> hh:mm:ss," -- the FirstSeen column (an SSID may hold commas, so the
# column index isn't fixed; anchor on the timestamp instead).
_TS = re.compile(rb",(\d{4}-\d\d-\d\d \d\d):\d\d:\d\d,")
_TYPES = {b"WIFI": "wifi", b"BLE": "ble", b"BT": "bt"}
RESCAN_S = 60


_local_day = {}


def _day(utc_hour):
    """b"2026-12-05 20" (UTC, as Kismet logs it) -> local date "2026-12-05"."""
    d = _local_day.get(utc_hour)
    if d is None:
        try:
            t = datetime.datetime.strptime(utc_hour.decode(), "%Y-%m-%d %H").replace(tzinfo=datetime.timezone.utc)
            d = t.astimezone().strftime("%Y-%m-%d")
        except ValueError:
            d = utc_hour[:10].decode()
        _local_day[utc_hour] = d
    return d


def _parse(path):
    """{day: {"wifi"|"ble"|"bt": set(mac as int)}} for one log file."""
    days = {}
    with open(path, "rb") as fh:
        for line in fh:
            if len(line) < 30 or line[2:3] != b":":
                continue  # the two header lines, blanks
            line = line.rstrip(b"\r\n")
            kind = _TYPES.get(line[line.rfind(b",") + 1:])
            if not kind:
                continue
            m = _TS.search(line, 18)
            if not m:
                continue
            try:
                mac = int(line[:17].replace(b":", b""), 16)
            except ValueError:
                continue
            day = _day(m.group(1))
            d = days.get(day)
            if d is None:
                d = days[day] = {"wifi": set(), "ble": set(), "bt": set()}
            d[kind].add(mac)
    return days


class Totals:
    def __init__(self, files_fn):
        """files_fn() -> list of WigleCSV and .daylog paths to count."""
        self._files_fn = files_fn
        self._cache = {}        # realpath -> ((size, mtime), days)
        self._result = {"ok": False, "scanning": True, "days": [], "all": {}}
        self._lock = threading.Lock()
        self._wake = threading.Event()

    def start(self):
        threading.Thread(target=self._loop, name="totals", daemon=True).start()
        return self

    def refresh(self):
        self._wake.set()

    def get(self):
        with self._lock:
            return self._result

    def _loop(self):
        try:   # parsing is CPU work: yield to the Kismet poll
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
        except (AttributeError, OSError):
            pass
        while True:
            try:
                self._scan()
            except Exception as e:  # never let the thread die
                with self._lock:
                    self._result = dict(self._result, error=str(e), scanning=False)
            self._wake.wait(RESCAN_S)
            self._wake.clear()

    def _scan(self):
        t0 = time.time()
        paths = {}
        for p in self._files_fn():
            rp = os.path.realpath(p)
            try:
                st = os.stat(rp)
            except OSError:
                continue
            paths[rp] = (st.st_size, int(st.st_mtime))
        changed = False
        for rp, sig in paths.items():
            hit = self._cache.get(rp)
            if hit and hit[0] == sig:
                continue
            try:
                self._cache[rp] = (sig, (daylog.parse if rp.endswith(daylog.EXT) else _parse)(rp))
                changed = True
            except OSError:
                pass
        for rp in [k for k in self._cache if k not in paths]:
            del self._cache[rp]
            changed = True
        if not changed and self._result.get("ok"):
            return
        # Merge every file: unique MACs per day, and the day each MAC was first seen.
        per_day, miles, first = {}, {}, {"wifi": {}, "ble": {}, "bt": {}}
        for _, days in self._cache.values():
            for day, kinds in days.items():
                agg = per_day.setdefault(day, {"wifi": set(), "ble": set(), "bt": set()})
                if "miles" in kinds:
                    miles[day] = miles.get(day, 0.0) + kinds["miles"]
                for k, macs in kinds.items():
                    if k == "miles":
                        continue
                    agg[k] |= macs
                    f = first[k]
                    for mac in macs:
                        if day < f.get(mac, "9999"):
                            f[mac] = day
        btf = dict(first["bt"])
        for mac, day in first["ble"].items():   # a MAC seen as both counts once
            if day < btf.get(mac, "9999"):
                btf[mac] = day
        new = {}
        for k, f in (("wifi", first["wifi"]), ("bluetooth", btf)):
            for day in f.values():
                new.setdefault(day, {"wifi": 0, "bluetooth": 0})[k] += 1
        out_days = []
        for day in sorted(per_day, reverse=True):
            a, n = per_day[day], new.get(day, {"wifi": 0, "bluetooth": 0})
            out_days.append({"day": day, "wifi": len(a["wifi"]), "ble": len(a["ble"]), "bt": len(a["bt"]),
                             "bluetooth": len(a["ble"] | a["bt"]),
                             "new_wifi": n["wifi"], "new_bluetooth": n["bluetooth"],
                             # None = no miles recorded that day
                             "miles": round(miles[day], 1) if day in miles else None})
        ble, bt = first["ble"], first["bt"]
        res = {"ok": True, "scanning": False, "days": out_days,
               "all": {"wifi": len(first["wifi"]), "ble": len(ble), "bt": len(bt),
                       "bluetooth": len(btf), "days": len(out_days)},
               "files": sum(not p.endswith(daylog.EXT) for p in paths), "updated": int(time.time()), "ms": round((time.time() - t0) * 1000)}
        with self._lock:
            self._result = res
