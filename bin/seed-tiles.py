#!/usr/bin/env python3
"""
Pre-seed the offline map tile cache for a bounding box and zoom range.

The dashboard normally only caches tiles you've actually looked at (OSM's tile
policy forbids bulk downloads). This script lets you deliberately pre-fetch a
region so the map works offline there without browsing it first. Use it
sparingly and politely: it fetches ONE tile at a time with a delay and an
identifying User-Agent, and it SKIPS tiles already on disk, so it's resumable.

Default region is the state of Iowa, zoom 0-12 (a statewide overview: cities and
major roads, ~5k tiles / ~75 MB). Street-level zoom statewide is hundreds of
thousands of tiles -- don't pull that from OSM's public server.

Examples:
  # Iowa overview (default) into the dashboard's cache:
  python3 bin/seed-tiles.py
  # A tighter area at street level:
  python3 bin/seed-tiles.py --bbox -93.8 41.4 -93.4 41.7 --max-zoom 16
  # Dry run -- just count what would be fetched:
  python3 bin/seed-tiles.py --dry-run
"""
import argparse
import math
import os
import sys
import time
import urllib.error
import urllib.request

UPSTREAM = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
UA = "wardrive-display/1.0 (personal Kismet dashboard; offline cache seeder)"
# Iowa bounding box: west, south, east, north
IOWA = (-96.639, 40.375, -90.140, 43.501)
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CACHE = os.path.join(HERE, "tile-cache")


def xtile(lon, z):
    return int((lon + 180.0) / 360.0 * (1 << z))


def ytile(lat, z):
    r = math.radians(lat)
    return int((1.0 - math.asinh(math.tan(r)) / math.pi) / 2.0 * (1 << z))


def tiles_for(bbox, zmin, zmax):
    """Yield (z, x, y) for every tile covering bbox across the zoom range."""
    w, s, e, n = bbox
    for z in range(zmin, zmax + 1):
        x1, x2 = xtile(w, z), xtile(e, z)
        y1, y2 = ytile(n, z), ytile(s, z)  # north is the smaller y
        lim = (1 << z) - 1
        for x in range(max(0, min(x1, x2)), min(lim, max(x1, x2)) + 1):
            for y in range(max(0, min(y1, y2)), min(lim, max(y1, y2)) + 1):
                yield z, x, y


def fetch(z, x, y, timeout):
    url = UPSTREAM.format(z=z, x=x, y=y)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        ctype = resp.headers.get("Content-Type", "")
        data = resp.read(2 * 1024 * 1024)
    if "image" not in ctype or not data:
        raise ValueError(f"not an image ({ctype or 'no content-type'})")
    return data


def main():
    ap = argparse.ArgumentParser(description="Pre-seed offline map tiles for a region.")
    ap.add_argument("--cache", default=DEFAULT_CACHE, help="tile cache folder (default: the dashboard's tile-cache)")
    ap.add_argument("--bbox", nargs=4, type=float, metavar=("W", "S", "E", "N"),
                    default=list(IOWA), help="west south east north (default: Iowa)")
    ap.add_argument("--min-zoom", type=int, default=0)
    ap.add_argument("--max-zoom", type=int, default=12)
    ap.add_argument("--delay", type=float, default=0.7, help="seconds between requests (be polite)")
    ap.add_argument("--timeout", type=float, default=15.0)
    ap.add_argument("--dry-run", action="store_true", help="count tiles, download nothing")
    args = ap.parse_args()

    if not 0 <= args.min_zoom <= args.max_zoom <= 19:
        ap.error("zoom range must be within 0..19 and min <= max")

    plan = list(tiles_for(tuple(args.bbox), args.min_zoom, args.max_zoom))
    total = len(plan)
    print(f"Region {tuple(args.bbox)}  zoom {args.min_zoom}-{args.max_zoom}")
    print(f"Cache: {args.cache}")
    print(f"Tiles covering region: {total:,}")

    if args.dry_run:
        # Report how many are missing without fetching.
        missing = sum(
            1 for z, x, y in plan
            if not os.path.exists(os.path.join(args.cache, str(z), str(x), f"{y}.png"))
        )
        print(f"Already cached: {total - missing:,}   To fetch: {missing:,}")
        est = missing * args.delay
        print(f"Estimated time at {args.delay}s/tile: ~{est/60:.0f} min")
        return 0

    os.makedirs(args.cache, exist_ok=True)
    fetched = skipped = failed = 0
    backoff = 0.0
    start = time.time()
    for i, (z, x, y) in enumerate(plan, 1):
        path = os.path.join(args.cache, str(z), str(x), f"{y}.png")
        if os.path.exists(path) and os.path.getsize(path) > 0:
            skipped += 1
            continue

        data = None
        for attempt in range(4):
            try:
                data = fetch(z, x, y, args.timeout)
                backoff = 0.0
                break
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    break  # tile genuinely absent upstream; skip it
                wait = 5.0 * (attempt + 1) if e.code == 429 else 2.0 * (attempt + 1)
                if e.code == 429:
                    backoff = min(backoff + 2.0, 10.0)  # ease off the pace
                time.sleep(wait)
            except Exception:
                time.sleep(2.0 * (attempt + 1))
        if data is None:
            failed += 1
        else:
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                tmp = f"{path}.{os.getpid()}.tmp"
                with open(tmp, "wb") as fh:
                    fh.write(data)
                os.replace(tmp, path)
                fetched += 1
            except OSError as ex:
                failed += 1
                print(f"\n  write failed {z}/{x}/{y}: {ex}", file=sys.stderr)

        if i % 25 == 0 or i == total:
            rate = fetched / max(1e-9, time.time() - start)
            print(f"\r  {i:,}/{total:,}  fetched {fetched:,}  skipped {skipped:,}  "
                  f"failed {failed:,}  ({rate:.1f}/s)   ", end="", flush=True)
        if data is not None:  # only pace real network hits
            time.sleep(args.delay + backoff)

    print(f"\nDone. fetched {fetched:,}, already had {skipped:,}, failed {failed:,}.")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
