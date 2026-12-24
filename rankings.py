"""
Leaderboard standings from WiGLE, WDGWars and Wardrift.

Runs in its own background thread (network calls never block the Kismet poll)
and refreshes every RANK_REFRESH seconds. Each site is optional: it is only
queried when its credentials are set in config.ini or the environment.

  WiGLE     [wigle]    api_name / api_token   (wigle.net/account -> API Token)
            Basic auth. /api/v2/stats/user for your ranks, /stats/standings for
            the players around you.
  WDGWars   [wdgwars]  api_key                (wdgwars.pl/profile -> API Keys)
            X-API-Key header. /api/me for your ranks, /api/leaderboard for boards.
  Wardrift  [wardrift] username / password    (your wardrift.net login)
            Signs in once for a session token (kept in memory only), then
            /v1/leaderboard for global standings.

Standard library only.
"""

import base64
import json
import threading
import time
import urllib.error
import urllib.request

UA = "wardrive-display/1.0"
TIMEOUT = 20

WIGLE_API = "https://api.wigle.net/api/v2"
WDGWARS_API = "https://wdgwars.pl"
WARDRIFT_API = "https://wardrift.net/v1"


class SiteError(Exception):
    pass


def _http(method, url, headers=None, body=None):
    """Returns (status, parsed-json-or-{}). Raises SiteError on network failure."""
    data = None
    hdrs = {"User-Agent": UA, "Accept": "application/json"}
    hdrs.update(headers or {})
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read() or b""
    except Exception as e:
        raise SiteError(f"not reachable ({e.__class__.__name__})")
    try:
        parsed = json.loads(raw.decode() or "{}")
    except ValueError:
        parsed = {}
    return status, parsed


def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _check(site, status, auth_msg):
    if status in (401, 403):
        raise SiteError(auth_msg)
    if status == 429:
        raise SiteError("rate limited -- will retry later")
    if status != 200:
        raise SiteError(f"HTTP {status}")


# ---------------------------------------------------------------------------
# WiGLE
# ---------------------------------------------------------------------------
def fetch_wigle(name, token, span=2):
    auth = "Basic " + base64.b64encode(f"{name}:{token}".encode()).decode()
    h = {"Authorization": auth}
    status, j = _http("GET", f"{WIGLE_API}/stats/user", h)
    _check("wigle", status, "API Name / Token not accepted")
    if not j.get("success", True):
        raise SiteError(str(j.get("message") or "request refused"))
    s = j.get("statistics") or {}

    # WiGLE counts an "anonymous" bucket as #1 on every board; the website
    # leaves it out, so shift ranks up one to match what you see there.
    def deanon(r):
        r = _int(r)
        return r - 1 if r > 1 else r

    raw_rank = _int(j.get("rank") or s.get("rank"))
    rank = deanon(raw_rank)
    out = {
        "user": str(j.get("user") or s.get("userName") or name),
        "ranks": [
            {"label": "All-time", "rank": rank, "prev": deanon(s.get("prevRank"))},
            {"label": "This month", "rank": deanon(j.get("monthRank") or s.get("monthRank")),
             "prev": deanon(s.get("prevMonthRank"))},
        ],
        "stats": [
            {"label": "WiFi (GPS)", "value": _int(s.get("discoveredWiFiGPS"))},
            {"label": "Bluetooth", "value": _int(s.get("discoveredBtGPS"))},
            {"label": "Cell", "value": _int(s.get("discoveredCellGPS"))},
            {"label": "This month", "value": _int(s.get("eventMonthCount"))},
        ],
        "board_title": "Around you (all-time WiFi)",
        "board": [],
    }

    # Players just above and below you. Raw row index k (0-based, anonymous
    # at 0) is board rank k.
    if rank > 0:
        start = max(0, rank - span)
        try:
            st, b = _http("GET", f"{WIGLE_API}/stats/standings?sort=discovered"
                          f"&pagestart={start}&pageend={rank + span + 1}", h)
            if st == 200:
                me = str(b.get("myUsername") or out["user"]).lower()
                for i, r in enumerate(b.get("results") or []):
                    n = str(r.get("userName") or "")
                    if n.lower() == "anonymous":
                        continue
                    out["board"].append({
                        "rank": start + i, "name": n,
                        "value": _int(r.get("discoveredWiFiGPS")),
                        "me": bool(r.get("self")) or n.lower() == me,
                    })
        except SiteError:
            pass  # ranks alone are still useful
    return out


# ---------------------------------------------------------------------------
# WDGWars
# ---------------------------------------------------------------------------
def fetch_wdgwars(api_key, span=2):
    h = {"X-API-Key": api_key}
    status, me = _http("GET", f"{WDGWARS_API}/api/me", h)
    _check("wdgwars", status, "API key not accepted")
    yr = me.get("your_rank") or {}
    out = {
        "user": str(me.get("username") or ""),
        "ranks": [
            {"label": "All-time", "rank": _int(yr.get("all_time"))},
            {"label": "This week", "rank": _int(yr.get("week"))},
            {"label": "Today", "rank": _int(yr.get("today"))},
        ],
        "stats": [
            {"label": "Total", "value": _int(me.get("total"))},
            {"label": "WiFi", "value": _int(me.get("wifi"))},
            {"label": "BLE", "value": _int(me.get("ble"))},
            {"label": "ADS-B", "value": _int(me.get("aircraft"))},
            {"label": "Mesh", "value": _int(me.get("mesh"))},
        ],
        "extra": f"Gang: {me['gang']}" if me.get("gang") else "",
        "board_title": "All-time leaderboard",
        "board": [],
    }
    lb = {}
    try:
        st, lb = _http("GET", f"{WDGWARS_API}/api/leaderboard", h)
        if st != 200 or not isinstance(lb, dict):
            lb = {}
        rows = lb.get("all_time")
        if isinstance(rows, list):
            uid, uname = me.get("user_id"), out["user"].lower()
            board = [{
                "rank": i + 1, "name": str(r.get("username") or r.get("name") or "—"),
                "value": _int(r.get("total")),
                "me": (uid is not None and r.get("user_id") == uid)
                      or (bool(uname) and str(r.get("username") or "").lower() == uname),
            } for i, r in enumerate(rows) if isinstance(r, dict)]
            mine = next((i for i, r in enumerate(board) if r["me"]), None)
            if mine is None:
                out["board"] = board[:5]
                out["board_title"] = "All-time top 5"
            else:
                out["board"] = board[max(0, mine - span):mine + span + 1]
    except SiteError:
        pass
    _wdgwars_unranked(out, me, lb)
    return out


def _wdgwars_unranked(out, me, lb):
    """WDGWars ranks only its top N per period (your_rank.top_n, 50) and sends
    null below that, so say why a chip has no number instead of a bare dash:
    "50+" with the gap to the last ranked player, or "no scans yet" today."""
    top = _int((me.get("your_rank") or {}).get("top_n")) or 50
    for r in out["ranks"]:
        if r["rank"]:
            continue
        if r["label"] == "Today" and not _int(me.get("recent_today")):
            r["note"] = "no scans yet"
            continue
        r["text"] = f"{top}+"
        rows = lb.get("all_time") if r["label"] == "All-time" else None
        if isinstance(rows, list) and rows and isinstance(rows[-1], dict):
            gap = _int(rows[-1].get("total")) - _int(me.get("total"))
            if gap > 0:
                short = f"{gap / 1e6:.1f}M" if gap >= 1e6 else f"{round(gap / 1e3):,}k" if gap >= 1e3 else f"{gap:,}"
                r["note"] = f"{short} to #{len(rows)}"


# ---------------------------------------------------------------------------
# Wardrift
# ---------------------------------------------------------------------------
_wardrift_token = {"value": ""}


def _wardrift_sign_in(username, password):
    status, j = _http("POST", f"{WARDRIFT_API}/auth/sign-in/username", body={
        "username": username, "password": password, "remember_me": True})
    if status in (400, 401, 403, 422):
        raise SiteError("username / password not accepted")
    _check("wardrift", status, "sign-in refused")
    sess = j.get("session") if isinstance(j.get("session"), dict) else {}
    token = sess.get("token") or j.get("token")
    if not token:
        raise SiteError("sign-in returned no session")
    _wardrift_token["value"] = token
    return token


def _wardrift_get(username, password, path):
    token = _wardrift_token["value"] or _wardrift_sign_in(username, password)
    status, j = _http("GET", f"{WARDRIFT_API}/{path}", {"Authorization": f"Bearer {token}"})
    if status in (401, 403):  # session expired -> sign in once more
        token = _wardrift_sign_in(username, password)
        status, j = _http("GET", f"{WARDRIFT_API}/{path}", {"Authorization": f"Bearer {token}"})
    _check("wardrift", status, "session refused")
    return j


def fetch_wardrift(username, password, span=2):
    def board(timeframe):
        return _wardrift_get(username, password,
                             f"leaderboard?scope=global&timeframe={timeframe}&includeStandings=true")

    at = board("all_time")
    me = at.get("my_rank") if isinstance(at.get("my_rank"), dict) else {}
    week_me = {}
    try:
        w = board("7d")
        week_me = w.get("my_rank") if isinstance(w.get("my_rank"), dict) else {}
    except SiteError:
        pass

    out = {
        "user": str(me.get("name") or username),
        "ranks": [
            {"label": "All-time", "rank": _int(me.get("rank"))},
            {"label": "7 days", "rank": _int(week_me.get("rank"))},
        ],
        "stats": [
            {"label": "Influence", "value": _int(me.get("influence"))},
            {"label": "WiFi", "value": _int(me.get("wifi_count"))},
            {"label": "Bluetooth", "value": _int(me.get("bluetooth_count"))},
            {"label": "Level", "value": _int(me.get("level"))},
        ],
        "extra": " · ".join(x for x in (me.get("faction_name"), me.get("guild_name")) if x),
        "board_title": "All-time influence",
        "board": [],
    }
    rows = [r for r in (at.get("standings") or []) if isinstance(r, dict)]
    board_rows = [{
        "rank": _int(r.get("rank")) or i + 1, "name": str(r.get("name") or "—"),
        "value": _int(r.get("influence")),
        "me": bool(me) and r.get("character_id") is not None
              and r.get("character_id") == me.get("character_id"),
    } for i, r in enumerate(rows)]
    mine = next((i for i, r in enumerate(board_rows) if r["me"]), None)
    if mine is None:
        out["board"] = board_rows[:5]
        out["board_title"] = "All-time top 5"
    else:
        out["board"] = board_rows[max(0, mine - span):mine + span + 1]
    return out


# ---------------------------------------------------------------------------
# Background refresher
# ---------------------------------------------------------------------------
SITES = [
    # key, display name, profile URL, setup hint
    ("wigle", "WiGLE", "https://wigle.net/account",
     "Click WiGLE to add your API Name + Token."),
    ("wdgwars", "WDGWars", "https://wdgwars.pl/profile",
     "Click WDGWars to add your API key."),
    ("wardrift", "Wardrift", "https://wardrift.net/",
     "Click Wardrift to sign in."),
]

# Setup form per site: (config key, label, is_secret). Secrets are never sent
# back to the browser; leaving one blank on edit keeps the saved value.
FIELDS = {
    "wigle": [("api_name", "API Name", False), ("api_token", "API Token", True)],
    "wdgwars": [("api_key", "API key", True)],
    "wardrift": [("username", "Username", False), ("password", "Password", True)],
}
KEY_URLS = {
    "wigle": ("https://wigle.net/account", "Get your API Name + Token (Show my token)"),
    "wdgwars": ("https://wdgwars.pl/profile?gen=1#apikeys", "Get your API key"),
    "wardrift": ("https://wardrift.net/", "Your wardrift.net login"),
}


class Rankings:
    def __init__(self, creds, refresh_seconds=1800, save=None):
        """creds: {"wigle": (name, token), "wdgwars": (key,), "wardrift": (user, pass)}
        save: callable(site, {field: value}) that persists credentials."""
        self.creds = creds
        self.save = save
        self.started = False
        self.refresh = max(300.0, float(refresh_seconds))
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.last_manual = 0.0
        self.data = {}
        for key, name, url, hint in SITES:
            self.data[key] = {
                "key": key, "name": name, "url": url, "hint": hint,
                "key_url": KEY_URLS[key][0], "key_label": KEY_URLS[key][1],
                "configured": self._configured(key), "ok": False,
                "loading": self._configured(key), "error": "", "fetched": 0,
            }

    def _configured(self, key):
        c = self.creds.get(key) or ()
        return bool(c) and all(c)

    def _form(self, key):
        c = self.creds.get(key) or ()
        return [{"name": f, "label": label, "secret": secret,
                 "value": "" if secret else (c[i] if i < len(c) else ""),
                 "saved": i < len(c) and bool(c[i])}
                for i, (f, label, secret) in enumerate(FIELDS[key])]

    def snapshot(self):
        with self.lock:
            sites = []
            for k, *_ in SITES:
                d = dict(self.data[k])
                d["fields"] = self._form(k)
                sites.append(d)
            return {"sites": sites, "refresh_seconds": int(self.refresh)}

    def set_credentials(self, key, values):
        """Validate new credentials against the site, then save them.
        Returns (ok, message). Blank secret fields keep the saved value."""
        if key not in FIELDS:
            return False, "unknown site"
        old = self.creds.get(key) or ()
        new = []
        for i, (f, label, secret) in enumerate(FIELDS[key]):
            v = str(values.get(f) or "").strip()
            if not v and secret and i < len(old):
                v = old[i]
            if not v:
                return False, f"{label} is required"
            new.append(v)
        new = tuple(new)
        saved_token = _wardrift_token["value"]
        if key == "wardrift":
            _wardrift_token["value"] = ""  # sign in with the new login
        try:
            result = self._fetch(key, new)
        except SiteError as e:
            _wardrift_token["value"] = saved_token
            return False, str(e)
        except Exception as e:
            _wardrift_token["value"] = saved_token
            return False, f"unexpected response ({e.__class__.__name__})"
        if self.save:
            try:
                self.save(key, dict(zip((f for f, *_ in FIELDS[key]), new)))
            except OSError as e:
                return False, f"could not write config.ini ({e.strerror})"
        with self.lock:
            self.creds[key] = new
            self.data[key].update(result, configured=True, ok=True, error="",
                                  loading=False, fetched=int(time.time()))
        self.start()
        return True, "saved"

    def clear_credentials(self, key):
        if key not in FIELDS:
            return False, "unknown site"
        if self.save:
            try:
                self.save(key, {f: "" for f, *_ in FIELDS[key]})
            except OSError as e:
                return False, f"could not write config.ini ({e.strerror})"
        if key == "wardrift":
            _wardrift_token["value"] = ""
        with self.lock:
            self.creds[key] = ()
            name, url, hint = next((n, u, h) for k, n, u, h in SITES if k == key)
            self.data[key] = {"key": key, "name": name, "url": url, "hint": hint,
                              "key_url": KEY_URLS[key][0], "key_label": KEY_URLS[key][1],
                              "configured": False, "ok": False, "loading": False,
                              "error": "", "fetched": 0}
        return True, "removed"

    def request_refresh(self):
        """Manual refresh, at most once a minute (be polite to the sites)."""
        if time.time() - self.last_manual < 60:
            return False
        self.last_manual = time.time()
        self.wake.set()
        return True

    def _fetch(self, key, creds=None):
        c = creds or self.creds[key]
        if key == "wigle":
            return fetch_wigle(*c)
        if key == "wdgwars":
            return fetch_wdgwars(*c)
        return fetch_wardrift(*c)

    def refresh_all(self):
        for key, *_ in SITES:
            if not self._configured(key):
                continue
            with self.lock:
                self.data[key]["loading"] = True
            try:
                result = self._fetch(key)
                update = dict(result, ok=True, error="", fetched=int(time.time()))
            except SiteError as e:
                update = {"error": str(e)}
            except Exception as e:  # unexpected response shape
                update = {"error": f"unexpected response ({e.__class__.__name__})"}
            with self.lock:
                self.data[key].update(update, loading=False)

    def loop(self):
        while True:
            self.refresh_all()
            self.wake.wait(self.refresh)
            self.wake.clear()

    def start(self):
        if not self.started and any(self._configured(k) for k, *_ in SITES):
            self.started = True
            threading.Thread(target=self.loop, daemon=True).start()
