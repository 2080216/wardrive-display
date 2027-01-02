"""
Uploads your drives to WDGWars (wdgwars.pl) -- only when you press Upload.

Three kinds of data, two routes:

  * WiFi + Bluetooth   *.wiglecsv, as a gzipped file to /api/v2/upload-csv. The
                       site queues it as a job; its result is shown if the site
                       lets this key read it.
  * Aircraft + mesh    records from *.aircraft.json / *.mesh.json (radiolog.py) to
                       the signed endpoint /endpoint/upload/: {data: base64 json,
                       nonce, sig: HMAC-SHA256(key, nonce + data)}. It answers with
                       real counts. (The website's own upload form refuses mesh.)

What went up is remembered per API key in wdgwars-uploads.json, so pressing Upload
again sends only what's new: a log still being written continues from the row it
got to, and an aircraft or node is sent again only after HOLD_DAYS. Nothing is
marked as sent unless the site accepted it.

Standard library only.
"""

import base64
import glob
import gzip
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request

BASE = "https://wdgwars.pl"
UA = "wardrive-display/1.0"
TIMEOUT = 120
PART_BYTES = 25_000_000   # of CSV per upload, before gzip
CHUNK = 400               # aircraft / nodes per request
PAUSE_S = 1.0             # between requests
JOB_WAIT_S = 45           # how long to wait for one file's result
HOLD_DAYS = 30            # the site counts an aircraft / node once; don't re-offer it daily
KINDS = ("aircraft", "mesh")


class UploadError(Exception):
    """fatal: stop everything (bad key, rate limit, no internet)."""
    def __init__(self, msg, fatal=False):
        super().__init__(msg)
        self.fatal = fatal


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # A redirect here is the login page. Never carry the key along to it.
    def redirect_request(self, *a, **k):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _http(path, key, data=None, ctype=None, timeout=TIMEOUT):
    """(status, parsed json object or None)."""
    hdrs = {"User-Agent": UA, "Accept": "application/json", "X-API-Key": key}
    if ctype:
        hdrs["Content-Type"] = ctype
    req = urllib.request.Request(BASE + path, data=data, headers=hdrs)
    try:
        with _opener.open(req, timeout=timeout) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read() or b""
    except Exception as e:
        raise UploadError(f"can't reach wdgwars.pl ({e.__class__.__name__})", fatal=True)
    try:
        d = json.loads(raw.decode())
    except ValueError:
        d = None
    return status, d if isinstance(d, dict) else None


def _refused(status, d):
    """The UploadError for an answer that isn't a success."""
    d = d or {}
    if status in (401, 403):
        return UploadError("WDGWars didn't accept the API key", fatal=True)
    if status == 429:
        wait = d.get("retry_after")
        return UploadError("WDGWars asked to slow down" + (f", try again in {wait} s" if wait else ", try again later"),
                           fatal=True)
    if status == 413:
        return UploadError("WDGWars says it's too big")
    return UploadError(str(d.get("error") or d.get("message") or f"WDGWars answered HTTP {status}")[:200])


def _n(d, *keys):
    for k in keys:
        try:
            return int(d[k])
        except (KeyError, TypeError, ValueError):
            continue
    return None


def _num(*vals):
    for v in vals:
        try:
            return int(float(v))
        except (TypeError, ValueError):  # None, or "ground"
            continue
    return 0


def _utc(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ts))


def aircraft_record(a, now):
    """A readsb aircraft -> the site's record, or None without a position."""
    hx = str(a.get("hex") or "").strip().upper()
    if not re.fullmatch(r"[0-9A-F]{6}", hx) or a.get("lat") is None or a.get("lon") is None:
        return None
    return {"icao": hx, "callsign": str(a.get("flight") or "").strip(),
            "lat": a["lat"], "lon": a["lon"],
            "alt_ft": _num(a.get("alt_baro"), a.get("alt_geom")), "speed_kt": _num(a.get("gs")),
            "heading": _num(a.get("track")),
            "first_seen": _utc(now - (a.get("seen") or 0)), "type": "ADSB"}


class Uploader:
    """folders() -> log folders (looked in, not below), key() -> API key or "".

    csvupload.py builds the WiGLE and Wardrift uploads on this class.
    """
    SITE = "WDGWars"
    KINDS = KINDS              # record kinds this site takes besides the CSV logs
    PART_BYTES = PART_BYTES
    _rows = {}                 # (path, size, start) -> row count; shared, logs are the same for every site

    def __init__(self, folders, key, state_file, done=lambda: None, tidy=lambda: ([], "")):
        self._folders, self._key, self._file, self._done = folders, key, state_file, done
        self._tidy = tidy     # after an upload: moves finished logs away (logshelf.py)
        self._lock = threading.Lock()
        self.job = None   # {"running", "started", "ended", "step", "lines": [{"ok", "text"}]}

    # what was sent ---------------------------------------------------------
    def _load(self):
        try:
            with open(self._file) as fh:
                d = json.load(fh)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _sent(self, key, kinds=None):
        me = self._load().get(hashlib.sha256(key.encode()).hexdigest()[:12]) or {}
        return {k: dict(me.get(k) or {}) for k in kinds or ("csv", *KINDS)}

    def _mark(self, key, kind, items):
        d = self._load()
        me = d.setdefault(hashlib.sha256(key.encode()).hexdigest()[:12], {})
        me.setdefault(kind, {}).update(items)
        tmp = self._file + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(d, fh, indent=1)
        os.replace(tmp, self._file)

    # what is there -----------------------------------------------------------
    def _paths(self, ext):
        out = {}
        for f in self._folders():
            for p in glob.glob(os.path.join(glob.escape(os.path.abspath(os.path.expanduser(f))), "*" + ext)):
                out.setdefault(os.path.basename(p), p)
        return out

    def _csv_pending(self, sent):
        out = []
        for name, path in self._paths(".wiglecsv").items():
            try:
                size, start = os.path.getsize(path), int(sent.get(name) or 0)
                if start > size:
                    start = 0     # replaced by another file
                if start == size:
                    continue
                with open(path, "rb") as fh:
                    head = len(fh.readline()) + len(fh.readline())
                    rows = self._rows.get((path, size, start))
                    if rows is None:
                        fh.seek(max(start, head))
                        rows = sum(b.count(b"\n") for b in iter(lambda: fh.read(1 << 20), b""))
                        self._rows[(path, size, start)] = rows
                if rows:
                    out.append({"name": name, "path": path, "start": max(start, head), "rows": rows,
                                "bytes": size - max(start, head), "partly": start > head,
                                "at": os.path.getmtime(path)})
            except OSError:
                continue
        return sorted(out, key=lambda x: -x["at"])

    def finished(self):
        """{name: path} of the logs this site has all of, or None without an account."""
        key = self._key()
        if not key:
            return None
        sent = self._sent(key)["csv"]
        left = {f["name"] for f in self._csv_pending(sent)}
        return {n: p for n, p in self._paths(".wiglecsv").items() if sent.get(n) and n not in left}

    _heard = {}                # .radios.jsonl path -> (size, mesh node ids heard)

    def _mesh_heard(self):
        """Every mesh node id in the *.radios.jsonl logs. Nodes that never sent a
        position are only there, not in the *.mesh.json files."""
        ids = set()
        for path in self._paths(".radios.jsonl").values():
            try:
                size = os.path.getsize(path)
                if self._heard.get(path, (None,))[0] != size:
                    got = set()
                    with open(path, errors="replace") as fh:
                        for line in fh:
                            if '"kind":"mesh"' not in line:
                                continue
                            try:
                                got.add(str(json.loads(line)["node_id"]))
                            except (ValueError, KeyError, TypeError):
                                continue     # cut off by a power loss
                    self._heard[path] = (size, got)
                ids |= self._heard[path][1]
            except OSError:
                continue
        return ids

    def _records(self, kind, sent):
        """({id: record} not sent yet, how many were left out for having no position)."""
        found, nopos, newest = {}, self._mesh_heard() - set(sent) if kind == "mesh" else set(), {}
        for path in self._paths(f".{kind}.json").values():
            try:
                with open(path) as fh:
                    d = json.load(fh)
                if kind == "aircraft":
                    rows = []
                    for a in d["aircraft"]:
                        r = aircraft_record(a, d["now"])
                        if r:
                            rows.append((r["icao"], r))
                        else:
                            nopos.add(str(a.get("hex") or "").upper())
                else:
                    rows = [(r["node_id"], r) for r in d["meshcore_nodes"]]
                for i, r in rows:
                    if i not in found or r.get("first_seen", "") > newest[i]:
                        found[i], newest[i] = r, r.get("first_seen", "")
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue     # half-written or not ours
        hold = time.time() - HOLD_DAYS * 86400
        return {i: r for i, r in found.items() if (sent.get(i) or 0) < hold}, len(nopos - set(found))

    def status(self):
        key = self._key()
        sent = self._sent(key) if key else {k: {} for k in ("csv", *KINDS)}
        out = {"configured": bool(key), "job": self.job, "kinds": list(self.KINDS),
               "csv": [{k: f[k] for k in ("name", "rows", "bytes", "partly", "at")}
                       for f in self._csv_pending(sent["csv"])]}
        for kind in self.KINDS:
            rec, nopos = self._records(kind, sent[kind])
            out[kind] = {"new": len(rec), "no_position": nopos, "sent": len(sent[kind])}
        return out

    def running(self):
        """What is being sent right now, or "" when no upload is running."""
        job = self.job
        return (job["step"] or "finishing") if job and job["running"] else ""

    # sending -------------------------------------------------------------------
    def start(self, files, aircraft, mesh):
        """Returns (ok, msg). Runs in its own thread; follow it with status()."""
        key = self._key()
        if not key:
            return False, f"add your {self.SITE} account first"
        names = {f for f in files if isinstance(f, str)} if isinstance(files, list) else set()
        kinds = [k for k, on in (("aircraft", aircraft), ("mesh", mesh)) if on and k in self.KINDS]
        if not names and not kinds:
            return False, "nothing picked"
        with self._lock:
            if self.job and self.job["running"]:
                return False, "an upload is already running"
            self.job = {"running": True, "started": time.time(), "ended": None, "step": "starting", "lines": []}
        threading.Thread(target=self._run, args=(key, names, kinds), name="wdgupload", daemon=True).start()
        return True, "started"

    def _say(self, ok, text):
        self.job["lines"].append({"ok": ok, "text": text})

    def _run(self, key, names, kinds):
        try:
            # Small and answered at once, so these go first.
            for kind in kinds:
                self._send_records(key, kind)
            files = [f for f in self._csv_pending(self._sent(key)["csv"]) if f["name"] in names]
            for i, f in enumerate(files):
                self.job["step"] = f"log {i + 1} of {len(files)}: {f['name']}"
                try:
                    self._send_csv(key, f)
                except UploadError as e:
                    self._say(False, f"{f['name']}: {e}")
                    if e.fatal:
                        break
                time.sleep(PAUSE_S)
        except UploadError as e:
            self._say(False, str(e))
        except Exception as e:
            self._say(False, f"stopped by an unexpected problem ({e.__class__.__name__})")
        finally:
            try:
                self.job["step"] = "moving finished logs"
                moved, problem = self._tidy()
                if moved:
                    self._say(True, f"Moved {len(moved)} finished log{'s' if len(moved) > 1 else ''} to the uploaded folder")
                if problem:
                    self._say(False, problem)
            except Exception as e:
                self._say(False, f"couldn't move finished logs ({e.__class__.__name__})")
            self.job.update(running=False, ended=time.time(), step="")
            try:
                self._done()
            except Exception:
                pass

    def _send_records(self, key, kind):
        label, field, pre = (("Aircraft", "aircraft", "aircraft") if kind == "aircraft"
                             else ("Mesh nodes", "meshcore_nodes", "meshcore"))
        rec, _ = self._records(kind, self._sent(key)[kind])
        ids = list(rec)
        new = seen = rejected = 0
        self.job["step"] = f"{label.lower()} ({len(ids)})"
        for i in range(0, len(ids), CHUNK):
            part = ids[i:i + CHUNK]
            payload = {"networks": [], "aircraft": [], "meshcore_nodes": []}
            payload[field] = [rec[x] for x in part]
            data = base64.b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode()
            nonce = secrets.token_hex(8)
            sig = hmac.new(key.encode(), (nonce + data).encode(), hashlib.sha256).hexdigest()
            try:
                status, d = _http("/endpoint/upload/", key,   # the slash at the end is required
                                  json.dumps({"data": data, "nonce": nonce, "sig": sig}).encode(),
                                  "application/json")
                if status != 200 or not d or not d.get("ok"):
                    raise _refused(status, d)
                a, b = _n(d, pre + "_imported") or 0, _n(d, pre + "_already_seen") or 0
                c, m = _n(d, pre + "_rejected") or 0, _n(d, pre + "_merged") or 0
                note = " ".join(str(d.get(k) or "") for k in ("info", "message", "note")).lower()
                if not (a or b or c or m) and "already uploaded" not in note and "no new processing" not in note:
                    raise UploadError(f"WDGWars took the request but counted none of the {len(part)}")
            except UploadError as e:
                self._say(False, f"{label}: {e}")
                if e.fatal:
                    raise UploadError("Stopped; the rest wasn't sent.")
                return
            new, seen, rejected = new + a, seen + b + m, rejected + c
            if not c:       # which ones were rejected isn't known: offer them again
                self._mark(key, kind, {x: int(time.time()) for x in part})
            time.sleep(PAUSE_S)
        if ids:
            self._say(not rejected, f"{label}: {len(ids)} sent, {new} new, {seen} already known"
                      + (f", {rejected} rejected" if rejected else ""))

    def _send_csv(self, key, f):
        with open(f["path"], "rb") as fh:
            header = fh.readline() + fh.readline()
            pos, part = f["start"], 0
            # Only up to where the log ends now: Kismet adds rows to the live log faster
            # than they're sent, so chasing its end never got to the other logs.
            end = os.path.getsize(f["path"])
            while pos < end:
                fh.seek(pos)
                body = fh.read(min(self.PART_BYTES, end - pos))
                body = body[:body.rfind(b"\n") + 1]    # whole rows; the log may still be growing
                if not body:
                    break
                part += 1
                name = f["name"].removesuffix(".wiglecsv") + (f"-from{pos}" if pos > len(header) else "") + ".csv"
                text = self._send_file(key, name, header + body)
                pos += len(body)
                self._mark(key, "csv", {f["name"]: pos})
                self._say(True, f"{f['name']}{f' part {part}' if part > 1 else ''}: {text}")

    def _send_file(self, key, name, csv):
        name, gz = name + ".gz", gzip.compress(csv)
        b = "wd" + secrets.token_hex(12)
        body = (f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
                f"Content-Type: application/gzip\r\n\r\n").encode() + gz + f"\r\n--{b}--\r\n".encode()
        status, d = _http("/api/v2/upload-csv", key, body, f"multipart/form-data; boundary={b}")
        if status == 409:
            return "WDGWars already had it"
        if status not in (200, 202) or not d or d.get("ok") is False:
            raise _refused(status, d)
        job = _n(d, "job_id")
        end = time.time() + JOB_WAIT_S
        while job is not None and time.time() < end:
            time.sleep(2)
            try:
                st, j = _http(f"/api/v2/upload-job/{job}", key, timeout=20)
            except UploadError:
                continue
            if st != 200 or j is None:
                break         # this key may not read job results; the file itself was taken
            if j.get("status") == "failed":
                raise UploadError(f"WDGWars couldn't process it: {str(j.get('error') or j.get('result') or '')[:160]}")
            if j.get("status") == "done":
                d = j
                break
        r = d.get("result") if isinstance(d.get("result"), dict) else d
        bits = [f"{_n(r, k)} {word}" for k, word in (("imported", "new"), ("already_seen", "already known"),
                                                     ("skipped", "skipped")) if _n(r, k) is not None]
        return ", ".join(bits) or "received; WDGWars is still counting it"
