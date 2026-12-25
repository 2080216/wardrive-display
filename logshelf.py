"""
Moves uploaded WigleCSV logs out of the log folder, into its uploaded/ folder.

A log moves once every upload site with an account on this computer has all of
it (wdgupload.py, csvupload.py remember what each site accepted). It is checked
after each upload and when the display starts. Left alone:

  * logs of the drive in progress: Kismet is writing one, and the others are
    still needed when the drive's pieces are combined at the end;
  * anything written in the last 10 minutes.

Only .wiglecsv files move. Nothing is ever overwritten.

Standard library only.
"""

import os
import shutil
import threading
import time

SETTLE_S = 600


def supervisor_running(rec):
    """Is the drive in supervise.json still going (or its logs being combined)?"""
    try:
        with open(f"/proc/{int(rec.get('pid') or 0)}/cmdline", "rb") as fh:
            return b"kismet-supervise" in fh.read()
    except (OSError, ValueError, TypeError):
        return False


class Shelf:
    """uploaders() -> [wdgupload.Uploader], dest() -> uploaded folder, session() -> supervise.json."""

    def __init__(self, uploaders, dest, session):
        self._uploaders, self._dest, self._session = uploaders, dest, session
        self._lock = threading.Lock()

    def sweep(self):
        """Move what's done. Returns (names moved, problem or "")."""
        with self._lock:
            done = None
            for u in self._uploaders():
                got = u.finished()
                if got is None:         # no account for this site
                    continue
                done = got if done is None else {n: p for n, p in done.items() if n in got}
            if not done:
                return [], ""
            rec = self._session() or {}
            newest = time.time() - SETTLE_S
            if supervisor_running(rec):
                newest = min(newest, float(rec.get("started") or 0))
            dest = os.path.abspath(os.path.expanduser(self._dest()))
            moved, problem = [], ""
            for name, path in sorted(done.items()):
                try:
                    if os.path.getmtime(path) >= newest:
                        continue
                    os.makedirs(dest, exist_ok=True)
                    to = os.path.join(dest, name)
                    if os.path.exists(to):
                        problem = f"{name} is already in {dest}; left where it was"
                        continue
                    shutil.move(path, to)
                    moved.append(name)
                except OSError as e:
                    return moved, f"couldn't move {name} to {dest} ({e.strerror or e.__class__.__name__})"
            return moved, problem
