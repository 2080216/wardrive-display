"""
Extra radios outside Kismet: a LoRa mesh scanner and an ADS-B receiver,
each switched on and off from the Adapters strip like a WiFi card.

  * LoRa mesh ("lora"): reads the node database and every packet a local
    Meshtastic radio hears through its local API (foxhunt.MeshLink, receive
    only -- this module never asks the radio to send anything). On a uConsole
    with the HackerGadgets AIO board the SX1262 is shared by Meshtastic,
    MeshCore and Reticulum; connecting through mesh-autoswitch's door
    (tcp:127.0.0.1:4404) hands the radio to meshtasticd automatically, and the
    dashboard yields it again whenever another mesh app takes it. Nodes show
    in the LoRa list and on the map.
  * ADS-B ("adsb"): starts/stops a readsb (or dump1090) systemd service on an
    RTL-SDR and reads the aircraft.json it writes. Aircraft show in their own
    list and on the map.

Both are optional: a card only appears when the hardware/software is there.
The on/off choice survives a restart of the display (radios.json).

Settings ([radios] in config.ini, all optional):
  lora_source  = tcp:127.0.0.1:4404   (default: 4404 if mesh-autoswitch is
                                       listening, else meshtasticd on 4403 or a
                                       USB Meshtastic radio)
  adsb_service = readsb               (systemd unit started with sudo -n)
  adsb_json    = /run/readsb/aircraft.json

Standard library only.
"""

import json
import os
import re
import socket
import subprocess
import threading
import time

import aircraftdb
import foxhunt

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "radios.json")

AUTOSWITCH = ("127.0.0.1", 4404)
ADSB_CANDIDATES = (("readsb", "/run/readsb/aircraft.json"),
                   ("dump1090-fa", "/run/dump1090-fa/aircraft.json"),
                   ("dump1090-mutability", "/run/dump1090-mutability/aircraft.json"))
SDR_USB_IDS = {("0bda", "2838"), ("0bda", "2832")}
ADSB_STALE = 60      # s: an aircraft not heard for this long drops off
ADSB_POLL = 2
ADSB_KEEP = 1800    # s: full record + history kept for the detail window
TRAIL_MAX = 400


def _listening(addr):
    try:
        socket.create_connection(addr, timeout=0.5).close()
        return True
    except OSError:
        return False


def _unit_exists(unit):
    try:
        r = subprocess.run(["systemctl", "cat", unit + ".service"], capture_output=True, timeout=4)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _unit_active(unit):
    try:
        return subprocess.run(["systemctl", "is-active", "--quiet", unit + ".service"],
                              timeout=4).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _systemctl(verb, unit):
    try:
        r = subprocess.run(["sudo", "-n", "systemctl", verb, unit + ".service"],
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    if r.returncode != 0:
        msg = (r.stderr or r.stdout).strip().splitlines()
        return False, msg[-1] if msg else f"systemctl {verb} failed"
    return True, ""


def _rtlsdr_count():
    n = 0
    base = "/sys/bus/usb/devices"
    for d in os.listdir(base) if os.path.isdir(base) else []:
        try:
            with open(os.path.join(base, d, "idVendor")) as f:
                v = f.read().strip().lower()
            with open(os.path.join(base, d, "idProduct")) as f:
                p = f.read().strip().lower()
        except OSError:
            continue
        if (v, p) in SDR_USB_IDS:
            n += 1
    return n


def _rtlsdr_present():
    return _rtlsdr_count() > 0


class Radios:
    def __init__(self, opt=lambda section, key: ""):
        self._opt = opt
        self._lock = threading.Lock()
        self.want = self._load()
        self.mesh = None
        self.mesh_where = ""
        self.mesh_first = {}       # node num -> first time we saw it
        self.mesh_heard = {}       # node num -> packets heard
        unit = (opt("radios", "adsb_service") or "").strip()
        path = (opt("radios", "adsb_json") or "").strip()
        if not unit:
            unit, path0 = next(((u, p) for u, p in ADSB_CANDIDATES if _unit_exists(u)), ("", ""))
            path = path or path0
        self.adsb_unit = unit
        self.adsb_json = path or f"/run/{unit}/aircraft.json"
        self.adsb = {"aircraft": [], "updated": 0, "messages": 0, "error": ""}
        self.adsb_started = 0.0
        self._adsb_thread = None
        self.adsb_hist = {}        # hex -> {"raw", "first", "last", "trail", "max_alt", "min_alt", "closest"}
        self.log = None            # radiolog.RadioLog, set by server.py: saves what is heard
        raw = (opt("radios", "aircraft_alerts") or "all").lower()
        on = set(raw.replace(",", " ").split())
        self.alert_groups = [g for g in aircraftdb.OWNER_GROUPS if "all" in on or g in on]
        self.acdb = aircraftdb.AircraftDB((opt("radios", "aircraft_db") or "").strip())

    # persistence -----------------------------------------------------------
    def _load(self):
        try:
            with open(STATE_FILE) as f:
                d = json.load(f)
            return {"lora": bool(d.get("lora")), "adsb": bool(d.get("adsb"))}
        except (OSError, ValueError, AttributeError):
            return {"lora": False, "adsb": False}

    def _save(self):
        tmp = STATE_FILE + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(self.want, f)
            os.replace(tmp, STATE_FILE)
        except OSError:
            pass

    def restore(self):
        """Bring back what was on when the display last ran (background thread)."""
        if self.want["lora"]:
            self._lora_on()
        if self.want["adsb"]:
            ok, msg = self._adsb_on()
            if not ok:
                self.adsb["error"] = msg

    # LoRa mesh -------------------------------------------------------------
    def lora_available(self):
        if (self._opt("radios", "lora_source") or "").strip():
            return True
        return _listening(AUTOSWITCH) or _unit_exists("meshtasticd") or os.path.exists("/dev/spidev1.0")

    def _lora_source(self):
        src = (self._opt("radios", "lora_source") or "").strip()
        if src:
            return src
        return f"tcp:{AUTOSWITCH[0]}:{AUTOSWITCH[1]}" if _listening(AUTOSWITCH) else "auto"

    def _lora_on(self):
        if self.mesh and self.mesh._thread and self.mesh._thread.is_alive():
            return
        self.mesh = foxhunt.MeshLink(self._lora_source())
        self.mesh_where = self.mesh.source
        self.mesh.start()

    def _lora_off(self):
        if self.mesh:
            self.mesh.stop()

    def lora_on(self):
        return bool(self.want["lora"] and self.mesh)

    def lora_nodes(self):
        """Mesh nodes in the shape lora.normalise() gives the LoRa list."""
        if not self.lora_on():
            return []
        out, now = [], int(time.time())
        my = self.mesh.my_num
        for n in self.mesh.snapshot():
            num = n["num"]
            if num == my:
                continue
            last = int(n.get("last") or 0)
            self.mesh_first.setdefault(num, last or now)
            pos = n.get("pos") or {}
            out.append({
                "mac": n.get("id") or f"!{num:08x}",
                "name": (n.get("long") or "").strip(),
                "network": "meshtastic", "role": "",
                "short": (n.get("short") or "").strip(),
                "signal": n.get("rssi"), "snr": n.get("snr"),
                "hops": n.get("hops") if isinstance(n.get("hops"), int) else None,
                "heard": len(n.get("samples") or []),
                "first": self.mesh_first[num], "last": last,
                "lat": round(pos["lat"], 6) if pos.get("lat") is not None else None,
                "lon": round(pos["lon"], 6) if pos.get("lon") is not None else None,
                "located": "reported" if pos.get("lat") is not None else "",
            })
        out.sort(key=lambda d: -d["last"])
        return out

    def _lora_row(self):
        on = self.lora_on()
        st = self.mesh.status if (on and self.mesh) else "off"
        nodes = len(self.lora_nodes()) if on else 0
        recent = sum(1 for d in self.lora_nodes() if time.time() - d["last"] < 900) if on else 0
        if not on:
            stat, cls = "off", ""
        elif st == "connected":
            stat, cls = f"{nodes} nodes · {recent} in 15 min" + self._saved(1), "on"
        elif st in ("reconnecting", "no radio") and self.mesh_where == f"tcp:{AUTOSWITCH[0]}:{AUTOSWITCH[1]}":
            # mesh-autoswitch refuses us while another mesh app is using the radio
            stat, cls = "radio in use by another mesh app — waiting", "warn"
        elif st == "reconnecting":
            stat, cls = "reconnecting…", "warn"
        elif st == "no radio":
            stat, cls = "no Meshtastic radio answering", "bad"
        else:
            stat, cls = "starting…", "warn"
        return {"name": "lora", "kind": "lora", "label": "Meshtastic", "extra": True,
                "driver": "LoRa via " + (self.mesh_where or self._lora_source()),
                "present": True, "active": on, "running": on and st == "connected",
                "can_toggle": True, "stat": stat, "stat_cls": cls}

    # ADS-B -----------------------------------------------------------------
    def adsb_available(self):
        return bool(self.adsb_unit) and _unit_exists(self.adsb_unit)

    def _adsb_on(self):
        if not _rtlsdr_present():
            return False, "no RTL-SDR plugged in (AIO: is the SDR power rail on?)"
        ok, msg = _systemctl("start", self.adsb_unit)
        if not ok:
            return False, f"could not start {self.adsb_unit}: {msg}"
        self.adsb_started = time.time()
        self.adsb["error"] = ""
        if not (self._adsb_thread and self._adsb_thread.is_alive()):
            self._adsb_thread = threading.Thread(target=self._adsb_loop, name="adsb", daemon=True)
            self._adsb_thread.start()
        return True, f"{self.adsb_unit} started"

    def _adsb_off(self):
        ok, msg = _systemctl("stop", self.adsb_unit)
        with self._lock:
            self.adsb["aircraft"] = []
        return ok, (f"{self.adsb_unit} stopped" if ok else f"could not stop {self.adsb_unit}: {msg}")

    def _adsb_loop(self):
        while self.want["adsb"]:
            try:
                with open(self.adsb_json) as f:
                    d = json.load(f)
                rows = []
                made = d.get("now")
                fresh = isinstance(made, (int, float)) and abs(time.time() - made) < 30
                for a in d.get("aircraft") or []:
                    if not isinstance(a, dict) or (a.get("seen") or 0) > ADSB_STALE:
                        continue
                    if self.log and fresh:
                        self.log.add_aircraft(a, made)
                    alt = a.get("alt_baro", a.get("altitude"))
                    h = self._remember(a) or {}
                    db = h.get("db") or {}
                    rows.append({
                        "reg": db.get("registration", ""), "actype": db.get("type", ""),
                        "acname": db.get("type_name") or db.get("type_desc") or "",
                        "group": db.get("group", ""), "owner": db.get("owner", ""),
                        "operator": db.get("operator", ""), "military": bool(db.get("military")),
                        "mac": (a.get("hex") or "").upper(),
                        "name": (a.get("flight") or "").strip(),
                        "squawk": a.get("squawk") or "",
                        "alt": alt if isinstance(alt, (int, float)) else ("ground" if alt == "ground" else None),
                        "speed": round(a["gs"]) if isinstance(a.get("gs"), (int, float)) else None,
                        "track": round(a["track"]) if isinstance(a.get("track"), (int, float)) else None,
                        "lat": a.get("lat"), "lon": a.get("lon"),
                        "signal": a.get("rssi"), "heard": int(a.get("messages") or 0),
                        "category": a.get("category") or "",
                        "last": int(time.time() - (a.get("seen") or 0)),
                        "pos_age": a.get("seen_pos"),
                    })
                rows.sort(key=lambda r: -r["last"])
                now = time.time()
                for k in [k for k, h in self.adsb_hist.items() if now - h["last"] > ADSB_KEEP]:
                    del self.adsb_hist[k]
                with self._lock:
                    self.adsb.update(aircraft=rows, updated=int(time.time()),
                                     messages=int(d.get("messages") or 0), error="")
            except FileNotFoundError:
                if time.time() - self.adsb_started > 20:
                    self.adsb["error"] = "no data — SDR in use by another program?"
            except (OSError, ValueError):
                pass
            time.sleep(ADSB_POLL)

    def _remember(self, a):
        """Keep the latest full readsb record and a short history per aircraft."""
        hx = (a.get("hex") or "").upper()
        if not hx:
            return
        now = time.time()
        seen = now - (a.get("seen") or 0)
        h = self.adsb_hist.get(hx)
        if h is None:
            h = self.adsb_hist[hx] = {"first": seen, "trail": [], "max_alt": None, "min_alt": None,
                                      "closest": None, "callsigns": []}
        h["raw"], h["last"] = dict(a), seen
        cs = (a.get("flight") or "").strip()
        if cs and cs not in h["callsigns"]:
            h["callsigns"].append(cs)
        if "db" not in h or h.get("db_cs") != cs:
            h["db"], h["db_cs"] = self.acdb.lookup(hx, cs), cs
        alt = a.get("alt_baro")
        if isinstance(alt, (int, float)):
            h["max_alt"] = alt if h["max_alt"] is None else max(h["max_alt"], alt)
            h["min_alt"] = alt if h["min_alt"] is None else min(h["min_alt"], alt)
        if isinstance(a.get("r_dst"), (int, float)):
            if h["closest"] is None or a["r_dst"] < h["closest"]["nm"]:
                h["closest"] = {"nm": round(a["r_dst"], 2), "dir": a.get("r_dir"), "t": int(seen),
                                "alt": alt if isinstance(alt, (int, float)) else None}
        if a.get("lat") is not None and (a.get("seen_pos") or 0) < 10:
            pt = [round(a["lat"], 5), round(a["lon"], 5), alt if isinstance(alt, (int, float)) else None,
                  int(now - (a.get("seen_pos") or 0))]
            if not h["trail"] or h["trail"][-1][:2] != pt[:2]:
                h["trail"].append(pt)
                del h["trail"][:-TRAIL_MAX]
        return h

    def adsb_detail(self, hexid):
        """Everything known about one aircraft: readsb's live record, the
        offline database (registration, type, operator, country), plain-language
        codes, and what we've seen of it this session."""
        hx = (hexid or "").strip().upper()
        h = self.adsb_hist.get(hx)
        if not h:
            return None
        a = dict(h["raw"])
        return {"hex": hx, "now": int(time.time()), "live": time.time() - h["last"] <= ADSB_STALE,
                "raw": a, "db": h.get("db") or self.acdb.lookup(hx, a.get("flight")), "explain": aircraftdb.explain(a),
                "first": int(h["first"]), "last": int(h["last"]), "trail": list(h["trail"]),
                "max_alt": h["max_alt"], "min_alt": h["min_alt"], "closest": h["closest"],
                "callsigns": list(h["callsigns"])}

    def adsb_aircraft(self):
        with self._lock:
            return list(self.adsb["aircraft"]) if self.want["adsb"] else []

    def _adsb_row(self):
        on = self.want["adsb"]
        running = on and _unit_active(self.adsb_unit)
        n = len(self.adsb_aircraft())
        located = sum(1 for a in self.adsb_aircraft() if a["lat"] is not None)
        if not on:
            stat, cls = ("off", "") if _rtlsdr_present() else ("SDR not detected", "warn")
        elif self.adsb["error"]:
            stat, cls = self.adsb["error"], "bad"
        elif not running:
            stat, cls = f"{self.adsb_unit} not running", "bad"
        elif not self.adsb["updated"]:
            stat, cls = "starting…", "warn"
        else:
            stat, cls = f"{n} aircraft · {located} on map" + self._saved(0), "on"
        return {"name": "adsb", "kind": "sdr", "label": "ADS-B", "extra": True,
                "driver": f"RTL-SDR · {self.adsb_unit} 1090 MHz", "present": True,
                "active": on, "running": bool(running and self.adsb["updated"]),
                "can_toggle": True, "stat": stat, "stat_cls": cls}

    def _saved(self, i):
        n = self.log.counts()[i] if self.log else 0
        return f" · {n} saved" if n else ""

    # strip + toggle --------------------------------------------------------
    def rows(self):
        # which cards exist is re-checked every 30 s (the strip polls every 3 s)
        if time.time() - getattr(self, "_avail_t", 0) > 30:
            self._avail = (self.lora_available(), self.adsb_available())
            self._avail_t = time.time()
        out = []
        if self._avail[0] or self.want["lora"]:
            out.append(self._lora_row())
        if self._avail[1] or self.want["adsb"]:
            out.append(self._adsb_row())
        return out

    def holds_sdr(self, name):
        """True if a Kismet SDR source (rtladsb-0, rtl433-0...) needs the dongle the
        ADS-B card is using. Only one program can open a dongle: Kismet would fail
        and retry every few seconds for good, and a source that never opened can't
        be switched off again. readsb uses the first dongle; others are free."""
        m = re.fullmatch(r"rtl[a-z0-9]*-(\w+)", name or "")
        if not m or not self.want["adsb"]:
            return False
        return m.group(1) == "0" or _rtlsdr_count() < 2

    def owns(self, name):
        return name in ("lora", "adsb")

    def set_active(self, name, on):
        if name == "lora":
            self.want["lora"] = on
            self._save()
            (self._lora_on if on else self._lora_off)()
            return True, "LoRa mesh scan " + ("on" if on else "off")
        if name == "adsb":
            if on:
                self.want["adsb"] = True
                ok, msg = self._adsb_on()
                if not ok:
                    self.want["adsb"] = False
            else:
                self.want["adsb"] = False
                ok, msg = self._adsb_off()
            self._save()
            return ok, msg
        return False, "unknown radio"

    def summary(self):
        ac = self.adsb_aircraft()
        return {"lora": self.lora_on(), "adsb": self.want["adsb"],
                "aircraft": len(ac), "aircraft_located": sum(1 for a in ac if a["lat"] is not None),
                "alerts": [{k: a[k] for k in ("mac", "name", "reg", "acname", "category", "alt", "group", "owner")}
                           for a in ac if a["group"] in self.alert_groups]}
