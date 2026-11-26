#!/usr/bin/env python3
"""
Delete small Kismet WiGLE logs from the wardrive folder.

A log is deleted when ALL of these are true:
  * it is a .wiglecsv file under the folder (subfolders included)
  * it is smaller than --max-bytes (default 500 bytes: Kismet's two header
    lines are ~305 bytes and each row ~124, so that means an empty log or
    one with a single network)
  * it was last written more than --min-age minutes ago (default 10), so a
    log Kismet is still writing is never touched
  * with --only-empty: it also has no row with a GPS position (empty /
    header-only / recorded without a fix)

Usage: clean-logs.py [FOLDER] [--max-bytes N] [--min-age MIN] [--only-empty] [--dry-run]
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
    ap.add_argument("--max-bytes", type=int, default=500)
    ap.add_argument("--min-age", type=float, default=10, help="minutes")
    ap.add_argument("--only-empty", action="store_true",
                    help="only delete small logs that have no GPS-located rows")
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
