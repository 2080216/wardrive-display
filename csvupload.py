"""
Uploads your drive logs to WiGLE and Wardrift -- only when you press Upload.

Same rules as the WDGWars upload (wdgupload.py), which does the listing, the
splitting and the remembering of what already went up. Only the request differs:

  * WiGLE     multipart file to /api/v2/file/upload, Basic auth with the API
              Name + Token the Rankings panel uses.
  * Wardrift  the plain CSV to /v1/ingest/signals with an API key (wardrift.net ->
              Dashboard -> API Keys). The Rankings login can't upload.

Wardrift also takes mesh nodes, as JSON to /v1/ingest/mesh with the same key. It
publishes no description of that; the format is the one wardrive-uploader
(RocketGod) and Quartermaster Desktop (Valleytech) send. Unlike WDGWars it takes
nodes that never gave a position, so these come from the *.radios.jsonl logs.
Aircraft go to WDGWars only.

Standard library only.
"""

import base64
import calendar
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.request
import uuid

from wdgupload import PAUSE_S, UA, UploadError, Uploader, _opener

TIMEOUT = 180
WIGLE = "https://api.wigle.net"
WARDRIFT = "https://wardrift.net"
MESH_CHUNK = 100             # nodes per request
MESH_AGAIN = 3600            # s: heard this much later than what was sent, a node is offered again
MIN_TIME = 1577836800        # 2020: a node heard before this was logged without a clock


def _post(site, url, headers, data, timeout=TIMEOUT):
    """(status, parsed json object or {}). Redirects are not followed: they would carry the key along."""
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"User-Agent": UA, "Accept": "application/json", **headers})
    try:
        with _opener.open(req, timeout=timeout) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read() or b""
    except Exception as e:
        raise UploadError(f"can't reach {site} ({e.__class__.__name__})", fatal=True)
    try:
        d = json.loads(raw.decode())
    except ValueError:
        d = {}
    return status, d if isinstance(d, dict) else {}


def _reason(d):
    return next((d[k].strip()[:200] for k in ("message", "error", "detail")
                 if isinstance(d.get(k), str) and d[k].strip()), "")


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _refused(site, status, d):
    if status in (401, 403):
        return UploadError(f"{site} didn't accept the API key", fatal=True)
    if status == 429:
        return UploadError(f"{site} asked to slow down, try again later", fatal=True)
    if status >= 500:
        return UploadError(f"{site} is having trouble (HTTP {status}), try again later", fatal=True)
    if status == 413:
        return UploadError(f"{site} says it's too big")
    return UploadError(_reason(d) or f"{site} answered HTTP {status}")


class WigleUploader(Uploader):
    """key() -> "API Name:API Token" or ""."""
    SITE = "WiGLE"
    KINDS = ()
    PART_BYTES = 24_000_000

    def _send_file(self, key, name, csv):
        b = "wd" + secrets.token_hex(12)
        body = (f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
                f"Content-Type: text/csv\r\n\r\n").encode() + csv + f"\r\n--{b}--\r\n".encode()
        status, d = _post(self.SITE, WIGLE + "/api/v2/file/upload", {
            "Authorization": "Basic " + base64.b64encode(key.encode()).decode(),
            "Content-Type": f"multipart/form-data; boundary={b}"}, body)
        if status != 200:
            raise _refused(self.SITE, status, d)
        if d.get("success") is not True:       # WiGLE says no with a 200
            why = _reason(d)
            if "already" in why.lower() or "duplicate" in why.lower():
                return "WiGLE already had it"
            raise UploadError(why or "WiGLE didn't confirm the upload")
        res = d.get("results") if isinstance(d.get("results"), dict) else {}
        ids = [t["transId"] for t in res.get("transids") or () if isinstance(t, dict) and t.get("transId")]
        return "received; WiGLE counts it later" + (f" ({ids[0]})" if ids else "")


def _wardrift_post(key, name, csv, timeout=TIMEOUT):
    return _post("Wardrift", WARDRIFT + "/v1/ingest/signals",
                 {"X-API-Key": key, "Content-Type": "text/csv", "X-File-Name": name}, csv, timeout)


class WardriftUploader(Uploader):
    """key() -> API key or ""."""
    SITE = "Wardrift"
    KINDS = ("mesh",)
    PART_BYTES = 9_500_000       # the site takes 10 MB at most

    def _send_file(self, key, name, csv):
        status, d = _wardrift_post(key, name, csv)
        if status != 200:
            raise _refused(self.SITE, status, d)
        if d.get("duplicate") is True:
            return "Wardrift already had it"
        if d.get("ok") is False or d.get("success") is False or d.get("error"):
            raise UploadError(_reason(d) or "Wardrift didn't confirm the upload")
        n = d.get("item_count")
        return f"{n} signals received" if isinstance(n, int) else "received"

    # mesh nodes ------------------------------------------------------------
    _mesh_logs = {}              # .radios.jsonl path -> (size, {node id: record})

    @staticmethod
    def _mesh_log(path):
        """{node id: Wardrift record} of the nodes in one .radios.jsonl, as last heard."""
        out = {}
        with open(path, errors="replace") as fh:
            for line in fh:
                if '"kind":"mesh"' not in line:
                    continue
                try:
                    r = json.loads(line)
                    nid, net = str(r["node_id"]), r.get("network")
                    heard = calendar.timegm(time.strptime(r["time"], "%Y-%m-%d %H:%M:%S"))
                except (ValueError, KeyError, TypeError):
                    continue     # cut off by a power loss
                if net != "meshtastic" or not re.fullmatch(r"[0-9a-f]{8}", nid) or heard < MIN_TIME:
                    continue
                old = out.get(nid) or {}
                rec = {"network": net, "node_id": nid, "node_type": r.get("node_type") or "UNKNOWN",
                       "name": str(r.get("name") or nid)[:64], "_heard": max(heard, old.get("_heard", 0))}
                if r.get("lat") is not None and r.get("lon") is not None:
                    rec["lat"], rec["lon"] = round(r["lat"], 6), round(r["lon"], 6)
                elif "lat" in old:
                    rec["lat"], rec["lon"] = old["lat"], old["lon"]
                if isinstance(r.get("snr"), (int, float)):
                    rec["snr"] = r["snr"]
                if isinstance(r.get("path_hops"), int) and 0 <= r["path_hops"] <= 7:
                    rec["hops"] = r["path_hops"]
                out[nid] = rec
        return out

    def _records(self, kind, sent):
        """Nodes not sent yet, or heard again an hour or more later. None are left out for having no position."""
        found = {}
        for path in self._paths(".radios.jsonl").values():
            try:
                size = os.path.getsize(path)
                if self._mesh_logs.get(path, (None,))[0] != size:
                    self._mesh_logs[path] = (size, self._mesh_log(path))
                for nid, r in self._mesh_logs[path][1].items():
                    a, b = sorted((r, found.get(nid) or r), key=lambda x: x["_heard"])
                    found[nid] = {**({"lat": a["lat"], "lon": a["lon"]} if "lat" in a else {}), **b}
            except OSError:
                continue
        return {n: r for n, r in found.items() if r["_heard"] > (sent[n] + MESH_AGAIN if sent.get(n) else 0)}, 0

    def _mesh_reporter(self, key):
        """(id, number): who sends, which stays, and a number that only goes up. Saved before use."""
        me = self._sent(key, ("reporter",))["reporter"]
        rid, seq = me.get("id") or str(uuid.uuid4()), max(int(time.time()), int(me.get("seq") or 0) + 1)
        self._mark(key, "reporter", {"id": rid, "seq": seq})
        return rid, seq

    def _send_records(self, key, kind):
        rec, _ = self._records(kind, self._sent(key)[kind])
        ids, taken = list(rec), 0
        self.job["step"] = f"mesh nodes ({len(ids)})"
        for i in range(0, len(ids), MESH_CHUNK):
            part = ids[i:i + MESH_CHUNK]
            now = time.time()
            rid, seq = self._mesh_reporter(key)
            body = {"now": _iso(now), "batch_id": str(uuid.uuid4()), "reporter_id": rid, "sequence_no": seq,
                    "nodes": [{**{k: v for k, v in rec[n].items() if k != "_heard"},
                               "last_heard": _iso(min(rec[n]["_heard"], now))} for n in part]}
            status, d = _post(self.SITE, WARDRIFT + "/v1/ingest/mesh",
                              {"X-API-Key": key, "Content-Type": "application/json"}, json.dumps(body).encode())
            try:
                if status == 409:
                    raise UploadError("Wardrift is busy with another upload, try again in a minute")
                if status == 403 and not d:
                    raise UploadError("Wardrift's web protection blocked it, try again later")
                if not 200 <= status < 300:
                    raise _refused(self.SITE, status, d)
                if not d or d.get("ok") is False or d.get("accepted") is False or d.get("error"):
                    raise UploadError(_reason(d) or "Wardrift didn't confirm the nodes")
            except UploadError as e:
                self._say(False, f"Mesh nodes: {e}")
                if e.fatal:
                    raise UploadError("Stopped; the rest wasn't sent.")
                return
            n = d.get("reports_accepted")
            taken += n if isinstance(n, int) else len(part)
            self._mark(key, kind, {n: rec[n]["_heard"] for n in part})
            time.sleep(PAUSE_S)
        if ids:
            self._say(True, f"Mesh nodes: {len(ids)} sent, {taken} accepted")


def check_wardrift_key(key):
    """(ok, message). Wardrift has no key check: a log without rows is refused
    with 400, but only once the key is accepted, and adds nothing."""
    csv = (b"WigleWifi-1.6,appRelease=1,model=wardrive-display,release=1,device=keycheck,display=,board=,brand=,"
           b"star=Sol,body=3,subBody=0\n"
           b"MAC,SSID,AuthMode,FirstSeen,Channel,Frequency,RSSI,CurrentLatitude,CurrentLongitude,"
           b"AltitudeMeters,AccuracyMeters,RCOIs,MfgrId,Type\n")
    try:
        status, d = _wardrift_post(key, "keycheck.csv", csv, 30)
        if status in (200, 400):
            return True, "saved"
        raise _refused("Wardrift", status, d)
    except UploadError as e:
        return False, str(e)
