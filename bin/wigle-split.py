#!/usr/bin/env python3
"""Combine WigleCSV wardrive logs and split them into fixed-size sections.

Point it at any WigleCSV files and/or folders of them. It concatenates every
data row (in filename order -- the Kismet names are timestamped, so that is
chronological) and writes them back out as sections that each stay at or under
a size limit (default 25 MB, WiGLE's per-file upload cap).

Each section is a valid standalone WigleCSV: the two WiGLE header lines (the
`WigleWifi-...` preamble and the `MAC,SSID,...` column header) followed by data
rows. Rows are copied byte-for-byte and never split across a section boundary.
No deduplication by default -- WiGLE dedupes observations server-side.

--thin drops repeats that add nothing: Kismet logs a device again every second or
so, and hours parked can fill a whole 25 MB section with ~150 networks, which an
upload site then reports as a nearly empty file. It keeps the strongest sighting
of each device per name and ~10 m spot, so no network, name or place is lost.

Streams line by line, so multi-hundred-MB inputs use almost no memory (--thin
holds the kept rows).
Standard library only, to match the rest of this project.

Examples:
  # Combine everything under a folder into 25 MB sections in ./wigle-sections/
  python3 bin/wigle-split.py ~/WARDRIVES/uploaded

  # Specific drives, 20 MB sections, custom output dir and name
  python3 bin/wigle-split.py --max-mb 20 --out /tmp/up --name iowa a.wiglecsv b.wiglecsv

  # See the plan without writing anything
  python3 bin/wigle-split.py --dry-run ~/WARDRIVES/uploaded
"""

import argparse
import datetime
import glob
import os
import re
import sys

MB = 1024 * 1024


def gather(inputs, recursive):
    """Expand files, directories and globs into a sorted, de-duplicated list."""
    files = []
    for p in inputs:
        p = os.path.expanduser(p)
        if os.path.isdir(p):
            pat = "**/*.wiglecsv" if recursive else "*.wiglecsv"
            files += glob.glob(os.path.join(p, pat), recursive=recursive)
        elif os.path.isfile(p):
            files.append(p)
        else:
            m = glob.glob(p)
            if not m:
                print(f"warning: no match for {p!r}", file=sys.stderr)
            files += m
    seen, out = set(), []
    for f in sorted(files):
        rp = os.path.realpath(f)
        if rp not in seen:
            seen.add(rp)
            out.append(f)
    return out


def read_header(fh):
    """Read the two WigleCSV header lines (bytes, newline kept). None if <2 lines."""
    pre = fh.readline()
    col = fh.readline()
    if not pre or not col:
        return None
    return pre, col


# FirstSeen onward. An SSID may hold commas, so anchor on the timestamp.
_SEEN = re.compile(rb",\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,")


class Thinner:
    """Keeps the strongest row per (MAC, name, ~10 m spot), in time order."""

    def __init__(self):
        self.best = {}   # key -> [order, rssi, line]
        self.odd = []    # rows we can't read are passed through untouched
        self.n = 0

    def add(self, line):
        self.n += 1
        m = _SEEN.search(line, 17)
        try:
            f = line[m.end():].split(b",")
            # Older Kismet has no Frequency column: Channel,RSSI,Lat,Lon,Alt,Acc,Type
            o = 1 if len(f) == 7 else 2
            rssi = float(f[o])
            key = (line[:m.start()], round(float(f[o + 1]), 4), round(float(f[o + 2]), 4))
        except (AttributeError, IndexError, ValueError):
            self.odd.append((self.n, line))
            return
        # RSSI 0 means "not measured", not "very strong"
        rssi = rssi if rssi < 0 else -999
        old = self.best.get(key)
        if old is None or rssi > old[1]:
            self.best[key] = (self.n, rssi, line)

    def rows(self):
        kept = [(n, line) for n, _, line in self.best.values()] + self.odd
        kept.sort(key=lambda x: x[0])
        return (line for _, line in kept)


class Sectioner:
    """Streams data rows into size-capped WigleCSV sections."""

    def __init__(self, out_dir, name, pre, col, max_bytes, dry):
        self.out_dir, self.name = out_dir, name
        self.pre, self.col = pre, col
        self.header_len = len(pre) + len(col)
        self.max_bytes, self.dry = max_bytes, dry
        self.idx = 0
        self.started = False
        self.fh = None
        self.size = 0
        self.rows = 0
        self.total = 0
        self.sections = []  # (path, size, rows)

    def _roll(self):
        self._finish()
        self.idx += 1
        path = os.path.join(self.out_dir, f"{self.name}-part-{self.idx:03d}.wiglecsv")
        if not self.dry:
            self.fh = open(path, "wb")
            self.fh.write(self.pre)
            self.fh.write(self.col)
        self.size = self.header_len
        self.rows = 0
        self.started = True
        self._cur_path = path

    def _finish(self):
        if not self.started:
            return
        if self.fh:
            self.fh.close()
            self.fh = None
        self.sections.append((self._cur_path, self.size, self.rows))

    def add(self, line):
        n = len(line)
        # Roll to a new section when this row would overflow -- but only if the
        # current one already holds a row, so a single oversized row still lands
        # somewhere (and progress is guaranteed).
        if (not self.started) or (self.rows > 0 and self.size + n > self.max_bytes):
            self._roll()
            if self.header_len + n > self.max_bytes:
                print(
                    f"warning: one row is larger than the limit; "
                    f"section {self.idx} will exceed {self.max_bytes} bytes",
                    file=sys.stderr,
                )
        if self.fh:
            self.fh.write(line)
        self.size += n
        self.rows += 1
        self.total += 1

    def close(self):
        self._finish()


def main():
    ap = argparse.ArgumentParser(
        description="Combine WigleCSV logs and split them into size-capped sections.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__[__doc__.index("Examples:"):],
    )
    ap.add_argument("inputs", nargs="+", help="WigleCSV files, folders, or globs")
    ap.add_argument("--max-mb", type=float, default=25.0,
                    help="section size cap in MB (default 25, WiGLE's upload cap)")
    ap.add_argument("--out", default=None,
                    help="output folder (default ./wigle-sections-YYYYMMDD)")
    ap.add_argument("--name", default="wardrive",
                    help="section filename prefix (default 'wardrive')")
    ap.add_argument("--recursive", action="store_true",
                    help="descend into sub-folders when an input is a directory")
    ap.add_argument("--thin", action="store_true",
                    help="drop repeat sightings of a device from the same ~10 m spot")
    ap.add_argument("--dry-run", action="store_true",
                    help="report the plan without writing any files")
    args = ap.parse_args()

    max_bytes = int(args.max_mb * MB)
    if max_bytes <= 0:
        sys.exit("--max-mb must be positive")

    files = gather(args.inputs, args.recursive)
    if not files:
        sys.exit("no WigleCSV files found")

    # Canonical header: the first file that actually has the two header lines.
    header = None
    for f in files:
        with open(f, "rb") as fh:
            h = read_header(fh)
        if h:
            header = h
            break
    if not header:
        sys.exit("no input had the two WigleCSV header lines")
    pre, col = header
    if len(pre) + len(col) >= max_bytes:
        sys.exit("the header lines alone exceed the size limit")

    out_dir = args.out or f"wigle-sections-{datetime.date.today():%Y%m%d}"
    if not args.dry_run:
        os.makedirs(out_dir, exist_ok=True)

    print(f"inputs: {len(files)} file(s), cap {args.max_mb} MB per section")
    sec = Sectioner(out_dir, args.name, pre, col, max_bytes, args.dry_run)
    thin = Thinner() if args.thin else None
    skipped = []
    data_in = 0
    for f in files:
        with open(f, "rb") as fh:
            h = read_header(fh)
            if h is None:
                skipped.append((f, "fewer than 2 lines"))
                continue
            if h[1] != col:
                print(f"warning: {f} has a different column header; copying its "
                      f"rows anyway", file=sys.stderr)
            rows_here = 0
            for line in fh:
                if not line.endswith(b"\n"):   # cut short by a power loss
                    line += b"\n"
                (thin or sec).add(line)
                rows_here += 1
            data_in += rows_here
            if rows_here == 0:
                skipped.append((f, "header only, no data rows"))
    if thin:
        for line in thin.rows():
            sec.add(line)
    sec.close()

    verb = "would write" if args.dry_run else "wrote"
    print(f"\nread {data_in} data row(s); {verb} {len(sec.sections)} section(s) "
          f"to {out_dir}/")
    if thin:
        print(f"dropped {data_in - sec.total} repeat sighting(s), kept {sec.total}")
    for path, size, rows in sec.sections:
        print(f"  {os.path.basename(path):<28} {size/MB:6.2f} MB  {rows:>8} rows")
    if skipped:
        print(f"\nskipped {len(skipped)} file(s):")
        for f, why in skipped:
            print(f"  {os.path.basename(f)} ({why})")


if __name__ == "__main__":
    main()
