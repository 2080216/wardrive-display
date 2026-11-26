#!/usr/bin/env python3
"""
Delete tiny, useless Kismet WiGLE logs from the wardrive folder.

A log is deleted only when ALL of these are true:
  * it is a .wiglecsv file under the folder (subfolders included)
  * it is smaller than --max-kb (default 500 KB)
  * it has no row with a GPS position (lat/lon not 0) -- i.e. it is empty
    or header-only (an aborted run) or was recorded without a GPS fix, so
    WiGLE / WDGWars would ignore it anyway
  * it was last written more than --min-age minutes ago (default 10), so a
    log Kismet is still writing is never touched

Usage: clean-logs.py [FOLDER] [--max-kb N] [--min-age MIN] [--dry-run]
Prints each file it deletes (or would delete with --dry-run).
"""

import argparse
import csv
import os
import sys
import time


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
    ap.add_argument("--max-kb", type=int, default=500)
    ap.add_argument("--min-age", type=float, default=10, help="minutes")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    if not os.path.isdir(a.folder):
        return 0
    now, removed, freed = time.time(), 0, 0
    for root, _dirs, files in os.walk(a.folder):
        for name in sorted(files):
            if not name.endswith(".wiglecsv"):
                continue
            path = os.path.join(root, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_size >= a.max_kb * 1024 or now - st.st_mtime < a.min_age * 60:
                continue
            try:
                if has_position(path):
                    continue
            except OSError:
                continue
            rel = os.path.relpath(path, a.folder)
            if a.dry_run:
                print(f"    would delete {rel} ({st.st_size / 1024:.0f} KB, no GPS rows)")
            else:
                try:
                    os.remove(path)
                except OSError as e:
                    print(f"    could not delete {rel}: {e.strerror}")
                    continue
                print(f"    deleted {rel} ({st.st_size / 1024:.0f} KB, no GPS rows)")
            removed += 1
            freed += st.st_size
    if removed:
        verb = "would free" if a.dry_run else "freed"
        print(f"    {removed} empty log(s), {verb} {freed / 1024:.0f} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
