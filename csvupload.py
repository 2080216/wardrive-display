"""
Uploads your WigleCSV drive logs to WiGLE and Wardrift -- only when you press Upload.

Same rules as the WDGWars upload (wdgupload.py), which does the listing, the
splitting and the remembering of what already went up. Only the request differs:

  * WiGLE     multipart file to /api/v2/file/upload, Basic auth with the API
              Name + Token the Rankings panel uses.
  * Wardrift  the plain CSV to /v1/ingest/signals with an API key (wardrift.net ->
              Dashboard -> API Keys). The Rankings login can't upload.

WiFi + Bluetooth logs only; aircraft and mesh nodes go to WDGWars.

Standard library only.
"""

import base64
import json
import secrets
import urllib.error
import urllib.request

from wdgupload import UA, UploadError, Uploader, _opener

TIMEOUT = 180
WIGLE = "https://api.wigle.net"
WARDRIFT = "https://wardrift.net"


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
    KINDS = ()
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
