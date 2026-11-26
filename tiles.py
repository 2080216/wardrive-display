"""
Offline map tiles: the dashboard serves the map's background images through
/tiles/{z}/{x}/{y}.png and keeps a copy of each one on disk. Anywhere you've
looked at the map while online then still shows with no internet.

Only tiles the map actually asks for are fetched (no bulk pre-download -- the
OpenStreetMap tile policy forbids that), at most 2 at a time, with an
identifying User-Agent. Saved tiles are re-checked upstream after REFRESH_DAYS
when online; offline, the saved copy is used however old. The folder is kept
under a size cap by deleting the least recently used tiles.
"""

import os
import threading
import time
import urllib.error
import urllib.request

UPSTREAM = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
UA = "wardrive-display/1.0 (personal Kismet dashboard; tile cache)"
MAX_ZOOM = 19
REFRESH_DAYS = 30
OFFLINE_BACKOFF = 30  # seconds to stop trying upstream after a network failure
TIMEOUT = 8


class TileCache:
    def __init__(self, folder, max_mb=500, upstream=UPSTREAM):
        self.folder = folder
        self.max_bytes = int(max_mb * 1024 * 1024)
        self.upstream = upstream
        self._fetch_slots = threading.Semaphore(2)  # OSM: max 2 connections
        self._lock = threading.Lock()
        self._offline_until = 0.0
        self._bytes = None    # running total, computed lazily
        self._count = 0
        self._pruning = False

    # -- paths ---------------------------------------------------------------
    @staticmethod
    def parse(path):
        """'/tiles/15/7512/13128.png' -> (15, 7512, 13128), or None if invalid."""
        parts = path.split("?", 1)[0].split("/")
        if len(parts) != 5 or parts[1] != "tiles" or not parts[4].endswith(".png"):
            return None
        try:
            z, x, y = int(parts[2]), int(parts[3]), int(parts[4][:-4])
        except ValueError:
            return None
        if not 0 <= z <= MAX_ZOOM or not (0 <= x < 2 ** z and 0 <= y < 2 ** z):
            return None
        return z, x, y

    def _file(self, z, x, y):
        return os.path.join(self.folder, str(z), str(x), f"{y}.png")

    # -- size accounting -----------------------------------------------------
    def _scan(self):
        total = count = 0
        for root, _dirs, files in os.walk(self.folder):
            for f in files:
                if f.endswith(".png"):
                    try:
                        total += os.path.getsize(os.path.join(root, f))
                        count += 1
                    except OSError:
                        pass
        return total, count

    def stats(self):
        with self._lock:
            if self._bytes is None:
                self._bytes, self._count = self._scan()
            return {
                "tiles": self._count,
                "mb": round(self._bytes / 1048576, 1),
                "max_mb": round(self.max_bytes / 1048576),
                "online": time.time() >= self._offline_until,
            }

    def _added(self, size, replaced):
        with self._lock:
            if self._bytes is None:
                return
            self._bytes += size - replaced
            if not replaced:
                self._count += 1
            over = self._bytes > self.max_bytes and not self._pruning
            if over:
                self._pruning = True
        if over:
            threading.Thread(target=self._prune, daemon=True).start()

    def _prune(self):
        """Delete least recently used tiles until 90% of the cap."""
        try:
            files = []
            for root, _dirs, names in os.walk(self.folder):
                for f in names:
                    if f.endswith(".png"):
                        p = os.path.join(root, f)
                        try:
                            st = os.stat(p)
                        except OSError:
                            continue
                        files.append((max(st.st_atime, st.st_mtime), st.st_size, p))
            total = sum(s for _t, s, _p in files)
            target = self.max_bytes * 0.9
            for _t, size, p in sorted(files):
                if total <= target:
                    break
                try:
                    os.remove(p)
                    total -= size
                except OSError:
                    pass
        finally:
            with self._lock:
                self._bytes, self._count = self._scan()
                self._pruning = False

    def clear(self):
        removed = 0
        for root, _dirs, names in os.walk(self.folder, topdown=False):
            for f in names:
                if f.endswith((".png", ".tmp")):
                    try:
                        os.remove(os.path.join(root, f))
                        removed += f.endswith(".png")
                    except OSError:
                        pass
            if root != self.folder:
                try:
                    os.rmdir(root)
                except OSError:
                    pass
        with self._lock:
            self._bytes, self._count = 0, 0
        return removed

    # -- fetching ------------------------------------------------------------
    def _download(self, z, x, y):
        url = self.upstream.format(z=z, x=x, y=y)
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with self._fetch_slots:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                ctype = resp.headers.get("Content-Type", "")
                data = resp.read(2 * 1024 * 1024)
        if "image" not in ctype or not data:
            raise ValueError("not an image")
        return data

    def get(self, z, x, y):
        """Return (png_bytes, source) or (None, reason).
        source: 'cache' | 'net' | 'stale' (cached copy, upstream unreachable)."""
        path = self._file(z, x, y)
        cached = None
        try:
            age = time.time() - os.path.getmtime(path)
            with open(path, "rb") as fh:
                cached = fh.read()
            try:
                os.utime(path, (time.time(), os.path.getmtime(path)))  # LRU mark
            except OSError:
                pass
            if age < REFRESH_DAYS * 86400:
                return cached, "cache"
        except OSError:
            pass

        if time.time() < self._offline_until:
            return (cached, "stale") if cached else (None, "offline")
        try:
            data = self._download(z, x, y)
        except urllib.error.HTTPError as e:
            # The server answered, so we're online; the tile just isn't there.
            return (cached, "stale") if cached else (None, f"upstream {e.code}")
        except Exception:
            self._offline_until = time.time() + OFFLINE_BACKOFF
            return (cached, "stale") if cached else (None, "offline")

        self._offline_until = 0.0
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = f"{path}.{threading.get_ident()}.tmp"
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, path)
            self._added(len(data), len(cached) if cached else 0)
        except OSError:
            pass
        return data, "net"
