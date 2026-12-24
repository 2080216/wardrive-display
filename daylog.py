"""A daily record of what you found that survives the power going out.

The drive tally lives in memory and drives.csv is only written on a clean stop,
so a machine that simply loses power (a Pi on the car's supply) forgot the drive.
totals.py can count finished WigleCSV logs, but only where Kismet writes them.
This keeps the display's own record instead: one append-only file per local day,
days/YYYY-MM-DD.daylog, with a line the first time each device is seen that day
and a line for the miles just driven:

    w AABBCCDDEEFF    WiFi network
    l AABBCCDDEEFF    Bluetooth LE
    b AABBCCDDEEFF    classic Bluetooth
    m 0.142           miles since the previous m line

New lines are forced to the disk every FLUSH_S seconds by a background thread, so
a power cut costs a few seconds at most. A line cut short by one is skipped when
the file is read. totals.py merges these files with the logs (per MAC, so nothing
counts twice).

Days from before this existed can be filled in from Kismet's own .kismet logs:

    python3 daylog.py import ~/WARDRIVES/*.kismet

Standard library only.
"""

import glob
import os
import re
import sqlite3
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
FOLDER = os.path.join(HERE, "days")
EXT = ".daylog"
FLUSH_S = 5
KINDS = {"w": "wifi", "l": "ble", "b": "bt"}
_CODE = {v: k for k, v in KINDS.items()}
_LINE = re.compile(rb"([wlb]) ([0-9A-F]{12})\n")
_MILES = re.compile(rb"m (\d+\.\d+)\n")
_NAME = re.compile(r"\d{4}-\d\d-\d\d")


def local_day(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def parse(path):
    """{day: {"wifi"|"ble"|"bt": set(mac as int), "miles": float}} for one file.
    No "miles" when none were recorded (an imported day, or one spent parked)."""
    day = os.path.basename(path)[:-len(EXT)]
    if not _NAME.fullmatch(day):
        return {}
    d = {"wifi": set(), "ble": set(), "bt": set()}
    with open(path, "rb") as fh:
        for line in fh:
            m = _LINE.fullmatch(line)
            if m:
                d[KINDS[m.group(1).decode()]].add(int(m.group(2), 16))
                continue
            m = _MILES.fullmatch(line)
            if m:
                d["miles"] = d.get("miles", 0.0) + float(m.group(1))
    return {day: d}


class DayLog:
    def __init__(self, folder=FOLDER):
        self.folder = folder
        self._seen = {}      # day -> {kind: set(mac as int)} already recorded
        self._lines = {}     # day -> [line, ...] not on disk yet
        self._miles = {}     # day -> miles not on disk yet
        self._lock = threading.Lock()
        self._io = threading.Lock()

    def files(self):
        return sorted(glob.glob(os.path.join(self.folder, "*" + EXT)))

    def start(self):
        threading.Thread(target=self._loop, name="daylog", daemon=True).start()
        return self

    def add(self, kind, mac, ts):
        """Record a device seen at ts (unix time)."""
        try:
            n = int(mac.replace(":", ""), 16)
        except (AttributeError, ValueError):
            return
        if not 0 <= n < 1 << 48:
            return
        day = local_day(ts)
        with self._lock:
            seen = self._seen.get(day)
            if seen is None:
                seen = self._seen[day] = self._load(day)
            if n not in seen[kind]:
                seen[kind].add(n)
                self._lines.setdefault(day, []).append(f"{_CODE[kind]} {n:012X}\n")

    def add_miles(self, miles, ts):
        if miles > 0:
            day = local_day(ts)
            with self._lock:
                self._miles[day] = self._miles.get(day, 0.0) + miles

    def _load(self, day):
        try:
            return parse(os.path.join(self.folder, day + EXT))[day]
        except (OSError, KeyError):
            return {"wifi": set(), "ble": set(), "bt": set()}

    def flush(self):
        """Write what's new and force it to the disk. Anything that couldn't be
        written (disk full, read-only) is kept and tried again next time."""
        with self._io:
            with self._lock:
                lines, self._lines = self._lines, {}
                miles, self._miles = self._miles, {}
            err = None
            for day in sorted(set(lines) | set(miles)):
                text = "".join(lines.get(day, []))
                if miles.get(day):
                    text += f"m {miles[day]:.4f}\n"
                try:
                    self._append(os.path.join(self.folder, day + EXT), text)
                except OSError as e:
                    err = e
                    with self._lock:
                        self._lines[day] = lines.get(day, []) + self._lines.get(day, [])
                        self._miles[day] = miles.get(day, 0.0) + self._miles.get(day, 0.0)
            with self._lock:   # yesterday's MACs aren't needed once it's over
                for day in sorted(self._seen)[:-2]:
                    if day not in self._lines:
                        del self._seen[day]
            if err:
                raise err

    def _append(self, path, text):
        os.makedirs(self.folder, exist_ok=True)
        new = not os.path.exists(path)
        with open(path, "ab+") as fh:
            start = fh.seek(0, os.SEEK_END)
            if start:
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":     # cut short by a power loss
                    text = "\n" + text
            try:
                fh.write(text.encode())
                fh.flush()
                os.fsync(fh.fileno())
            except OSError:
                # Undo a partial write, or the retry would count its miles twice.
                try:
                    os.truncate(path, start)
                except OSError:
                    pass
                raise
        if new:     # make the new file's name survive too
            fd = os.open(self.folder, os.O_RDONLY)
            try:
                os.fsync(fd)
            except OSError:
                pass
            finally:
                os.close(fd)

    def _loop(self):
        warned = False
        while True:
            time.sleep(FLUSH_S)
            try:
                self.flush()
                warned = False
            except Exception as e:  # never let the thread die
                if not warned:
                    print(f"[daylog] can't save the daily record: {e}", file=sys.stderr)
                warned = True


def import_kismet(paths, log):
    """Add the devices in .kismet logs to the days they were first / last seen."""
    for p in paths:
        try:
            # immutable: read as is, without touching the log or its journal
            uri = "file:" + os.path.abspath(p).replace("%", "%25").replace("?", "%3f").replace("#", "%23")
            db = sqlite3.connect(uri + "?mode=ro&immutable=1", uri=True)
            try:
                rows = db.execute("SELECT phyname, type, devmac, first_time, last_time FROM devices").fetchall()
            finally:
                db.close()
        except sqlite3.Error as e:
            print(f"{os.path.basename(p)}: skipped ({e})")
            continue
        n = 0
        for phy, typ, mac, first, last in rows:
            typ = typ or ""
            if phy == "IEEE802.11" and typ in ("Wi-Fi AP", "Wi-Fi WDS AP"):
                kind = "wifi"
            elif phy in ("Bluetooth", "BTLE"):
                kind = "ble" if phy == "BTLE" or typ.startswith("BTLE") else "bt"
            else:
                continue
            n += 1
            for ts in {first, last}:
                if ts:
                    log.add(kind, mac, ts)
        log.flush()
        print(f"{os.path.basename(p)}: {n} networks and Bluetooth devices")


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] != "import":
        sys.exit("usage: python3 daylog.py import FILE.kismet ...")
    import_kismet(sys.argv[2:], DayLog())
