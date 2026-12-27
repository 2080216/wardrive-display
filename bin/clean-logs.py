#!/usr/bin/env python3
"""
Delete small Kismet WiGLE logs from the wardrive folder. Two rules:

Small wardrives. A log directly in the folder is deleted when its whole drive is
under --drive-kb (default: [capture] delete_under_kb in config.ini, else 200; 0
turns this off). Kismet restarts split a drive into several logs, so logs from the
same device less than 10 minutes apart count as one drive and are kept or deleted
together. A Stop ends the drive: logs from after it are a new one, however soon
Wardrive was started again (drive-starts.json, from bin/kismet-supervise.py). Only Kismet's own file names (NAME-YYYYMMDD-HH-MM-SS-N.wiglecsv) count,
and never logs in subfolders (uploaded/, merged/).

Near-empty logs. A log is deleted when ALL of these are true:
  * it is a .wiglecsv file under the folder (subfolders included)
  * it is smaller than --max-bytes (default 500 bytes: Kismet's two header
    lines are ~305 bytes and each row ~124, so that means an empty log or
    one with a single network)
  * it was last written more than --min-age minutes ago (default 10), so a
    log Kismet is still writing is never touched
  * with --only-empty: it also has no row with a GPS position (empty /
    header-only / recorded without a fix)

Usage: clean-logs.py [FOLDER] [--drive-kb N] [--max-bytes N] [--min-age MIN] [--only-empty] [--dry-run]
Prints each file it deletes (or would delete with --dry-run).
"""

import argparse
import calendar
import configparser
import csv
import glob
import json
import os
import re
import sys
import time

DRIVE_KB = 200
DRIVE_GAP_S = 600
LOG_NAME = re.compile(r"(.+)-(\d{8}-\d\d-\d\d-\d\d)-\d+\.wiglecsv")


def configured_kb():
    cfg = configparser.ConfigParser(interpolation=None)
    try:
        cfg.read(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config.ini"))
        raw = cfg.get("capture", "delete_under_kb", fallback="").strip()
    except (configparser.Error, OSError, UnicodeDecodeError):
        return 0      # can't tell what was asked for: delete nothing
    if not raw:
        return DRIVE_KB
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 0


def drive_starts():
    """When drives began that followed a Stop (unix seconds)."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "drive-starts.json")) as fh:
            return [int(t) for t in json.load(fh)]
    except (OSError, ValueError, TypeError):
        return []


def small_drives(folder, max_bytes, min_age_s):
    """[(path, size)] of the logs whose whole drive is under max_bytes."""
    logs = {}
    # uploaded/ is read too: a drive's other pieces may have been moved there already
    for path in (glob.glob(os.path.join(glob.escape(folder), "*.wiglecsv"))
                 + glob.glob(os.path.join(glob.escape(folder), "uploaded", "**", "*.wiglecsv"), recursive=True)):
        m = LOG_NAME.fullmatch(os.path.basename(path))
        if not m:
            continue
        try:
            start = calendar.timegm(time.strptime(m.group(2), "%Y%m%d-%H-%M-%S"))   # Kismet names logs in UTC
            st = os.stat(path)
        except (ValueError, OSError):
            continue
        logs.setdefault(m.group(1), []).append((start, max(start, st.st_mtime), path, st.st_size, st.st_mtime))
    out, starts = [], drive_starts()
    for rows in logs.values():
        rows.sort()
        drives, end = [], None
        for r in rows:
            if (end is None or r[0] - end > DRIVE_GAP_S
                    or any(drives[-1][-1][0] < t <= r[0] for t in starts)):
                drives.append([])
                end = r[1]
            drives[-1].append(r)
            end = max(end, r[1])
        for d in drives:
            if sum(r[3] for r in d) < max_bytes and all(time.time() - r[4] >= min_age_s for r in d):
                out += [(r[2], r[3]) for r in d if os.path.dirname(r[2]) == folder]
    return sorted(out)


def has_position(path):
    """True if any data row has a non-zero latitude/longitude."""
    with open(path, newline="", errors="replace") as fh:
        first = fh.readline()
        if not first.startswith("WigleWifi"):
            fh.seek(0)  # no pre-header line
        reader = csv.reader(fh)
        header = next(reader, None) or []
        try:
            lat_i = header.index("CurrentLatitude")
            lon_i = header.index("CurrentLongitude")
        except ValueError:
            return True  # not a format we understand -- keep it
        for row in reader:
            if len(row) <= max(lat_i, lon_i):
                continue
            try:
                if float(row[lat_i] or 0) != 0 or float(row[lon_i] or 0) != 0:
                    return True
            except ValueError:
                continue
    return False


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("folder", nargs="?", default=os.path.expanduser("~/WARDRIVES"))
    ap.add_argument("--drive-kb", type=float, default=None, help="delete drives smaller than this (0 = off)")
    ap.add_argument("--max-bytes", type=int, default=500)
    ap.add_argument("--min-age", type=float, default=10, help="minutes")
    ap.add_argument("--only-empty", action="store_true",
                    help="only delete small logs that have no GPS-located rows")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    if not os.path.isdir(a.folder):
        return 0
    a.folder = os.path.abspath(a.folder)
    now, removed, freed = time.time(), 0, 0
    kb = configured_kb() if a.drive_kb is None else a.drive_kb
    gone = set()
    for path, size in small_drives(a.folder, kb * 1000, a.min_age * 60) if kb > 0 and not a.only_empty else []:
        name = os.path.basename(path)
        if a.dry_run:
            print(f"    would delete {name} ({size} bytes, drive under {kb:g} kB)")
        else:
            try:
                os.remove(path)
            except OSError as e:
                print(f"    could not delete {name}: {e.strerror}")
                continue
            print(f"    deleted {name} ({size} bytes, drive under {kb:g} kB)")
        gone.add(path)
        removed += 1
        freed += size
    for root, _dirs, files in os.walk(a.folder):
        for name in sorted(files):
            if not name.endswith(".wiglecsv"):
                continue
            path = os.path.join(root, name)
            if path in gone:
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_size >= a.max_bytes or now - st.st_mtime < a.min_age * 60:
                continue
            located = None
            if a.only_empty:
                try:
                    if has_position(path):
                        continue
                except OSError:
                    continue
                located = False
            why = "no GPS rows" if located is False else f"under {a.max_bytes} bytes"
            rel = os.path.relpath(path, a.folder)
            if a.dry_run:
                print(f"    would delete {rel} ({st.st_size} bytes, {why})")
            else:
                try:
                    os.remove(path)
                except OSError as e:
                    print(f"    could not delete {rel}: {e.strerror}")
                    continue
                print(f"    deleted {rel} ({st.st_size} bytes, {why})")
            removed += 1
            freed += st.st_size
    if removed:
        verb = "would free" if a.dry_run else "freed"
        print(f"    {removed} small log(s), {verb} {freed} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
