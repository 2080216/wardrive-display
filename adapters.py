"""
Capture adapters: WiFi, Bluetooth and SDR radios.

Two views are merged by interface name:

  * a local hardware scan (sysfs + `iw`), so adapters show even when Kismet
    is not running -- including whether a WiFi card can do monitor mode and
    which USB SDR dongles are plugged in;
  * Kismet's own view: the interfaces it can capture from
    (/datasource/list_interfaces.json) and the sources it is running
    (/datasource/all_sources.json).

Activating an adapter adds it to the running Kismet as a capture source
(add_source.cmd), or re-opens it if Kismet already knows it; deactivating
closes the source. Nothing here touches the hardware directly.

Standard library only.
"""

import json
import os
import re
import subprocess
import time
import urllib.parse

# Known USB SDR dongles: (vendor, product) -> name.
SDR_USB = {
    ("0bda", "2838"): "RTL-SDR (RTL2838)",
    ("0bda", "2832"): "RTL-SDR (RTL2832U)",
    ("1d50", "6089"): "HackRF One",
    ("1d50", "60a1"): "Airspy",
    ("1d50", "cc15"): "RAD1O",
    ("1df7", "2500"): "SDRplay RSP1",
    ("1df7", "3000"): "SDRplay RSP",
    ("2500", "0020"): "Ettus USRP B200",
    ("2cf0", "5250"): "BladeRF 2.0",
    ("1d50", "6066"): "BladeRF",
}

# Kismet driver type -> (kind, short label)
DRIVER_KIND = {
    "linuxwifi": ("wifi", "WiFi"),
    "usbwifi": ("wifi", "WiFi (USB userspace)"),
    "linuxbluetooth": ("bluetooth", "Bluetooth"),
    "sniffle": ("bluetooth", "BLE sniffer"),
    "nrf51822": ("bluetooth", "BLE sniffer"),
    "nrf52840": ("bluetooth", "BLE sniffer"),
    "wchblepro": ("bluetooth", "BLE sniffer"),
    "ticc2540": ("bluetooth", "BLE sniffer"),
    "rtl433": ("sdr", "433 MHz sensors"),
    "rtladsb": ("sdr", "ADS-B aircraft"),
    "rtlais": ("sdr", "AIS ships"),
    "rtlaisadsb": ("sdr", "AIS + ADS-B"),
    "rtlamr": ("sdr", "Utility meters"),
    "antsdrdroneid": ("sdr", "Drone ID"),
    "lorapipe": ("sdr", "LoRa"),
}

# Adapters the Kismet supervisor has sat out after a crash (bin/kismet-supervise.py).
QUARANTINE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "quarantine.json")


def quarantine_load():
    try:
        with open(QUARANTINE_FILE) as fh:
            q = json.load(fh)
        return q if isinstance(q, dict) else {}
    except (OSError, ValueError):
        return {}


def quarantine_release(aid):
    """Let an adapter back in now (the user switched it on by hand)."""
    q = quarantine_load()
    e = q.get(aid)
    if not e or e.get("until", 0) <= time.time():
        return False
    e["until"] = 0  # keep the strike count so a repeat offender still backs off
    tmp = QUARANTINE_FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(q, fh, indent=1)
    os.replace(tmp, QUARANTINE_FILE)
    return True


# The adapter the field hotspot has borrowed from capture (written by the
# display when the AP goes up, removed when it goes down). The supervisor and
# its watcher leave a held adapter alone so Kismet doesn't grab it back.
AP_HOLD_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ap-hold.json")
AP_HOLD_GRACE = 90  # s: a fresh hold counts even before the AP is fully up
AP_CON = "wardrive-ap"  # NetworkManager profile bin/wifi-ap.sh creates


def ap_hold_set(name):
    tmp = AP_HOLD_FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump({"iface": name, "id": adapter_id(name), "since": time.time()}, fh)
    os.replace(tmp, AP_HOLD_FILE)


def ap_hold_clear():
    try:
        os.remove(AP_HOLD_FILE)
    except OSError:
        pass


def _ap_active_ifaces():
    try:
        out = subprocess.run(["nmcli", "-t", "-f", "NAME,DEVICE", "connection", "show", "--active"],
                             capture_output=True, text=True, timeout=4).stdout
    except (OSError, subprocess.SubprocessError):
        return None  # unknown -- trust the hold file
    return {ln.split(":", 1)[1] for ln in out.splitlines() if ln.startswith(AP_CON + ":")}


def ap_hold_ids():
    """Stable ids of adapters held for the hotspot (empty if none). A hold left
    behind by a crash or reboot -- AP not running and not just started -- is
    ignored and removed, so it can't keep an adapter out of capture forever."""
    try:
        with open(AP_HOLD_FILE) as fh:
            h = json.load(fh)
    except (OSError, ValueError):
        return set()
    if time.time() - float(h.get("since", 0)) > AP_HOLD_GRACE:
        active = _ap_active_ifaces()
        if active is not None and h.get("iface") not in active:
            ap_hold_clear()
            return set()
    return {h["id"]} if h.get("id") else set()


_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.:\-]{1,64}$")


def _read(path):
    try:
        with open(path) as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _link_name(path):
    try:
        return os.path.basename(os.readlink(path))
    except OSError:
        return ""


# Kismet source options for drivers that need them, keyed by kernel driver.
#   rtw88_8822bu  Realtek 8812BU/8822BU USB (in-kernel rtw88). Two problems with
#                 Kismet's defaults, both measured on a Pi 5, kernel 6.18:
#                 * the separate monitor interface Kismet adds (wlan1mon) gets
#                   0 frames on any channel; the card's own interface switched
#                   to monitor mode works. vif=<iface> makes Kismet do that.
#                 * hopping through the HT40/VHT80 channel variants floods
#                   WARN_ON at rtw88 phy.c (rtw_get_tx_power_params) and leaves
#                   the radio deaf; 20 MHz-only hopping captures normally and
#                   the WARNs stop.
SOURCE_OPTIONS = {
    "rtw88_8822bu": "vif={name},ht_channels=false,vht_channels=false",
}


# WiFi bands capture adapters hop ([capture] wifi_bands; 2.4 / 5 / 6 / all).
# 6 GHz is off by default: a Wi-Fi 6E card (MT7921AU...) adds 59 mostly empty
# channels and a sweep takes ~2.5x longer, so passing networks get missed.
# bin/kismet-supervise.py and server.py set this from config.ini at start.
WIFI_BANDS = ["2.4", "5"]
_BAND_OPT = {"2.4": "band24ghz", "2": "band24ghz", "5": "band5ghz", "6": "band6ghz"}


def parse_bands(raw):
    return [b.lower() for b in re.split(r"[,\s]+", raw or "") if b.strip()] or ["2.4", "5"]


def source_definition(name, driver=None):
    """Kismet add_source / -c definition for an interface: the bare name, or
    name:options for drivers listed in SOURCE_OPTIONS and/or the configured
    WIFI_BANDS (WiFi interfaces only)."""
    if driver is None:
        driver = _link_name(f"/sys/class/net/{name}/device/driver")
    opts = [o for o in (SOURCE_OPTIONS.get(driver or "") or "").format(name=name).split(",") if o]
    if "all" not in WIFI_BANDS and os.path.exists(f"/sys/class/net/{name}/phy80211"):
        bands = [_BAND_OPT[b] + "=true" for b in WIFI_BANDS if b in _BAND_OPT]
        if bands:
            # Per-source options replace --wardrive's dot11_datasource_opt
            # defaults, so repeat the ones that keep HT40/VHT80 duplicates out.
            opts += bands + ["ht_channels=false", "vht_channels=false"]
    opts = list(dict.fromkeys(opts))
    return f"{name}:{','.join(opts)}" if opts else name


def _monitor_capable(phy):
    """True/False from `iw phy <phy> info`, or None if unknown."""
    try:
        out = subprocess.run(["iw", "phy", phy, "info"], capture_output=True,
                             text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"Supported interface modes:\n((?:\s+\* .+\n)+)", out)
    if not m:
        return None
    return any(line.strip() == "* monitor" for line in m.group(1).splitlines())


def scan_local():
    """Adapters physically present on this machine."""
    found = []
    net = "/sys/class/net"
    for n in sorted(os.listdir(net)) if os.path.isdir(net) else []:
        base = os.path.join(net, n)
        if not os.path.exists(os.path.join(base, "phy80211")):
            continue
        phy = _read(os.path.join(base, "phy80211", "name"))
        found.append({
            "name": n, "kind": "wifi",
            "driver": _link_name(os.path.join(base, "device", "driver")),
            "usb": os.path.realpath(os.path.join(base, "device")).find("/usb") >= 0,
            "monitor": _monitor_capable(phy) if phy else None,
            "mode": {"803": "monitor"}.get(_read(os.path.join(base, "type")), "managed"),
            "phy": phy,
        })
    bt = "/sys/class/bluetooth"
    for n in sorted(os.listdir(bt)) if os.path.isdir(bt) else []:
        if not re.fullmatch(r"hci\d+", n):
            continue
        dev = os.path.join(bt, n, "device")
        found.append({
            "name": n, "kind": "bluetooth",
            "driver": _link_name(os.path.join(dev, "driver"))
                      or _link_name(os.path.join(dev, "..", "driver")),
            "usb": os.path.realpath(dev).find("/usb") >= 0,
        })
    # A card with both a normal and a monitor interface (wlan1 + the wlan1mon
    # Kismet leaves behind) is one adapter: keep the normal one.
    phys = {}
    for a in found:
        phys.setdefault(a.get("phy"), []).append(a)
    found = [a for a in found if not (a.get("mode") == "monitor" and len(phys.get(a.get("phy"), [])) > 1)]
    for a in found:
        a.pop("phy", None)
    usb = "/sys/bus/usb/devices"
    sdr_i = 0
    for d in sorted(os.listdir(usb)) if os.path.isdir(usb) else []:
        vid = _read(os.path.join(usb, d, "idVendor")).lower()
        pid = _read(os.path.join(usb, d, "idProduct")).lower()
        name = SDR_USB.get((vid, pid))
        if name:
            found.append({"name": f"sdr{sdr_i}", "kind": "sdr", "driver": name,
                          "usb": True, "product": _read(os.path.join(usb, d, "product")),
                          "serial": _read(os.path.join(usb, d, "serial"))})
            sdr_i += 1
    return found


def _kind_of(driver_type, hardware=""):
    if driver_type in DRIVER_KIND:
        return DRIVER_KIND[driver_type]
    t = (driver_type or "") + " " + (hardware or "")
    if "wifi" in t or "80211" in t:
        return "wifi", "WiFi"
    if "blue" in t or "ble" in t or "hci" in t:
        return "bluetooth", "Bluetooth"
    if "rtl" in t or "sdr" in t:
        return "sdr", "SDR"
    return "other", driver_type or "other"


SIGNAL_WINDOW = 15  # seconds of recent devices used for the signal meter


def _bars(dbm):
    if dbm is None:
        return 0
    for bars, floor in ((4, -55), (3, -67), (2, -78), (1, -90)):
        if dbm >= floor:
            return bars
    return 0


def signal_for(uuid, kismet_post):
    """Signal of the devices this source heard in the last SIGNAL_WINDOW s.

    Uses Kismet's per-source device view (seenby-<uuid>) and asks only for
    each device's last signal, so the reply stays small even on busy drives.
    """
    fields = [["kismet.device.base.signal/kismet.common.signal.last_signal", "sig"]]
    raw = kismet_post(f"/devices/views/seenby-{urllib.parse.quote(uuid)}/last-time/"
                      f"-{SIGNAL_WINDOW}/devices.json", {"fields": fields}, timeout=5)
    rows = json.loads(raw or "[]")
    sigs = sorted(int(r.get("sig") or 0) for r in rows if isinstance(r, dict))
    sigs = [x for x in sigs if x < 0]  # 0 = no signal reported (e.g. some SDR modes)
    out = {"heard": len(rows), "window": SIGNAL_WINDOW, "best": None, "typical": None, "bars": 0}
    if sigs:
        out["best"] = sigs[-1]
        out["typical"] = sigs[len(sigs) // 2]  # median
        out["bars"] = _bars(out["best"])
    return out


def collect(kismet_get, kismet_online, kismet_post=None):
    """Merged adapter list for the dashboard."""
    local = scan_local()
    rows = {}
    order = []

    def row(name):
        if name not in rows:
            rows[name] = {"name": name, "kind": "other", "label": "", "driver": "",
                          "present": False, "kismet_can_use": False, "active": False,
                          "running": False, "paused": False, "error": "", "warning": "",
                          "packets": 0, "uuid": "", "monitor": None, "usb": False,
                          "note": ""}
            order.append(name)
        return rows[name]

    for a in local:
        if a["kind"] == "sdr":
            continue  # SDRs appear under Kismet's names (rtl433-0 ...), below
        r = row(a["name"])
        r.update(kind=a["kind"], driver=a["driver"], present=True, usb=a["usb"],
                 monitor=a.get("monitor"),
                 label="WiFi" if a["kind"] == "wifi" else "Bluetooth")

    sdrs = [a for a in local if a["kind"] == "sdr"]
    error = ""
    if kismet_online:
        try:
            ifaces = kismet_get("/datasource/list_interfaces.json") or []
            sources = kismet_get("/datasource/all_sources.json") or []
        except Exception as e:
            ifaces, sources = [], []
            error = f"could not read Kismet sources ({e.__class__.__name__})"
        for i in ifaces:
            name = i.get("kismet.datasource.probed.interface") or ""
            if not name:
                continue
            drv = i.get("kismet.datasource.type_driver") or {}
            dtype = drv.get("kismet.datasource.driver.type", "")
            kind, label = _kind_of(dtype, i.get("kismet.datasource.probed.hardware", ""))
            r = row(name)
            r.update(kind=kind, label=label, present=True, kismet_can_use=True)
            r["driver"] = r["driver"] or i.get("kismet.datasource.probed.hardware", "") or dtype
        for s in sources:
            name = s.get("kismet.datasource.interface") or s.get("kismet.datasource.name") or ""
            if not name:
                continue
            drv = s.get("kismet.datasource.type_driver") or {}
            kind, label = _kind_of(drv.get("kismet.datasource.driver.type", ""),
                                   s.get("kismet.datasource.hardware", ""))
            r = row(name)
            running = bool(s.get("kismet.datasource.running"))
            if r.get("running") and not running:
                # Kismet can list one card twice (same UUID): a live source and
                # a dead leftover. Don't let the leftover mark the card off.
                continue
            if r["kind"] == "other":
                r.update(kind=kind, label=label)
            r.update(
                active=True, running=running,
                paused=bool(s.get("kismet.datasource.paused")),
                uuid=s.get("kismet.datasource.uuid", ""),
                error=s.get("kismet.datasource.error_reason", "")
                      if s.get("kismet.datasource.error") else "",
                warning=s.get("kismet.datasource.warning", "") or "",
                packets=int(s.get("kismet.datasource.num_packets", 0) or 0),
            )
            r["driver"] = r["driver"] or s.get("kismet.datasource.hardware", "")
            if not running and not r["error"]:
                r["active"] = False  # closed by the user: show as off

    # Drop duplicates of one physical card:
    #  * the monitor interface Kismet creates for a source (wlan1 -> wlan1mon)
    #  * Kismet's userspace "usbwifi" listing (e.g. mt7921-0) of a card the
    #    kernel driver already handles, unless the user actually runs it.
    capture_ifaces = set()
    if kismet_online:
        for s_ in sources:
            ci = s_.get("kismet.datasource.capture_interface") or ""
            if ci and ci != (s_.get("kismet.datasource.interface") or ""):
                capture_ifaces.add(ci)
    for name in list(rows):
        r = rows[name]
        if name in capture_ifaces and not r["active"]:
            del rows[name]
        elif r["label"] == "WiFi (USB userspace)" and not r["active"] and \
                any(x["kind"] == "wifi" and x["present"] and x["label"] == "WiFi"
                    for x in rows.values()):
            del rows[name]
    order[:] = [n for n in order if n in rows]

    # Notes for things Kismet can't use (or hardware gone).
    for r in rows.values():
        if r["kind"] == "wifi" and r["monitor"] is False:
            r["note"] = "no monitor mode — can't wardrive"
        elif r["active"] and not r["present"]:
            r["note"] = "not plugged in"
        elif kismet_online and r["present"] and not r["kismet_can_use"] and not r["active"]:
            r["note"] = "Kismet can't use this adapter"

    have_sdr_rows = any(r["kind"] == "sdr" for r in rows.values())
    for a in sdrs:
        if have_sdr_rows:
            continue  # Kismet already lists the dongle's modes
        r = row(a["name"])
        r.update(kind="sdr", label="SDR", driver=a["driver"], present=True, usb=True,
                 note="detected — Kismet has no SDR driver for it yet (install rtl_433 for 433 MHz)"
                      if kismet_online else "detected")

    # Crash quarantine from the Kismet supervisor, matched by stable id so it
    # follows the adapter even if its interface name changed.
    q, now = quarantine_load(), time.time()
    for r in rows.values():
        r["quarantine"] = None
        if not r["present"] or r["kind"] not in ("wifi", "bluetooth"):
            continue
        e = q.get(adapter_id(r["name"]))
        if e and e.get("until", 0) > now:
            r["quarantine"] = {"left": int(e["until"] - now), "why": e.get("why", ""),
                               "strikes": int(e.get("strikes", 1))}

    # Live signal meter for sources that are capturing.
    if kismet_online and kismet_post:
        for r in rows.values():
            if r["active"] and r["running"] and r["uuid"]:
                try:
                    r["signal"] = signal_for(r["uuid"], kismet_post)
                except Exception:
                    r["signal"] = None

    kind_order = {"wifi": 0, "bluetooth": 1, "sdr": 2, "other": 3}
    out = sorted((rows[n] for n in order), key=lambda r: (kind_order.get(r["kind"], 9), r["name"]))
    for r in out:
        r["can_toggle"] = kismet_online and (r["kismet_can_use"] or bool(r["uuid"]))
    return {"kismet_online": kismet_online, "error": error, "adapters": out}


def set_active(name, on, kismet_get, kismet_post):
    """Turn a capture source on/off in the running Kismet. Returns (ok, msg)."""
    if not _SAFE_NAME.match(name or ""):
        return False, "bad adapter name"
    sources = kismet_get("/datasource/all_sources.json") or []
    matches = [s for s in sources
               if name in (s.get("kismet.datasource.interface"),
                           s.get("kismet.datasource.name"))]
    # Prefer the live entry when Kismet lists a card twice (live + leftover).
    src = next((s for s in matches if s.get("kismet.datasource.running")),
               matches[0] if matches else None)
    if on:
        aid = adapter_id(name)
        if aid:
            quarantine_release(aid)  # user overrides: supervisor won't skip it
        if src:
            uuid = urllib.parse.quote(src.get("kismet.datasource.uuid", ""))
            if src.get("kismet.datasource.paused"):
                kismet_post(f"/datasource/by-uuid/{uuid}/resume_source.cmd", {})
            if not src.get("kismet.datasource.running"):
                kismet_post(f"/datasource/by-uuid/{uuid}/open_source.cmd", {})
            return True, f"{name} reopened"
        kismet_post("/datasource/add_source.cmd", {"definition": source_definition(name)})
        return True, f"{name} added"
    if not src:
        return True, f"{name} was not active"
    uuid = urllib.parse.quote(src.get("kismet.datasource.uuid", ""))
    kismet_post(f"/datasource/by-uuid/{uuid}/close_source.cmd", {})
    return True, f"{name} closed"


# ---------------------------------------------------------------------------
# Capture picking (used by bin/kismet-supervise.py at every Kismet start and by
# its hot-plug watcher). Adapters are identified by a stable id -- the WiFi
# card's MAC, or the Bluetooth radio's USB port -- because interface names
# (wlan2, hci1...) shuffle when dongles are re-plugged or the box reboots.
# ---------------------------------------------------------------------------

def adapter_id(name):
    """Stable identity for an interface: 'mac:9c:ef:..' for WiFi, 'usb:1-2.4.2.3'
    (or 'bus:serial0' for built-in radios) for Bluetooth. '' if unknown."""
    if name.startswith("hci"):
        dev = os.path.realpath(f"/sys/class/bluetooth/{name}/device")
        if not os.path.exists(dev):
            return ""
        parent = os.path.basename(os.path.dirname(dev))
        m = re.match(r"\d+-[\d.]+", parent) or re.match(r"\d+-[\d.]+", os.path.basename(dev))
        return f"usb:{m.group(0)}" if m else f"bus:{parent}"
    mac = _read(f"/sys/class/net/{name}/address").lower()
    return f"mac:{mac}" if mac else ""


def _default_route_iface():
    try:
        out = subprocess.run(["ip", "-o", "route", "show", "default"], capture_output=True,
                             text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    m = re.search(r"\bdev (\S+)", out)
    return m.group(1) if m else ""


def _matches(name, aid, driver, entries):
    """True if any entry names this adapter by interface name, MAC, USB port or driver."""
    for e in entries:
        e = e.strip().lower()
        if not e:
            continue
        if e in (name.lower(), aid, driver.lower()) or aid.endswith(":" + e):
            return True
    return False


def pick_capture(exclude=(), skip_ids=()):
    """Adapters Kismet should capture on right now.

    Returns (picked, skipped): picked is [{"name", "kind", "id", "driver"}],
    skipped is [(name, reason)]. One interface per WiFi card (the normal one,
    not the leftover *mon Kismet reuses), skipping the internet connection,
    the adapter the field hotspot is borrowing, cards without monitor mode,
    anything in `exclude` (interface names, MACs, USB ports or driver names)
    and quarantined ids (`skip_ids`).
    """
    picked, skipped = [], []
    route_if = _default_route_iface()
    held = ap_hold_ids()
    by_phy = {}
    for n in sorted(os.listdir("/sys/class/net")):
        base = f"/sys/class/net/{n}"
        if not os.path.exists(f"{base}/phy80211"):
            continue
        phy = _read(f"{base}/phy80211/name")
        cur = by_phy.get(phy)
        # Prefer the managed interface over a monitor (*mon, type 803) one.
        if cur is None or (_read(f"/sys/class/net/{cur}/type") == "803"
                           and _read(f"{base}/type") != "803"):
            by_phy[phy] = n
    for phy, n in sorted(by_phy.items(), key=lambda kv: kv[1]):
        aid = adapter_id(n)
        drv = _link_name(f"/sys/class/net/{n}/device/driver")
        if n == route_if:
            skipped.append((n, "your internet connection"))
        elif aid in held:
            skipped.append((n, "hosting the field hotspot"))
        elif _matches(n, aid, drv, exclude):
            skipped.append((n, f"excluded ({drv or 'by name'})"))
        elif aid in skip_ids:
            skipped.append((n, "quarantined after a crash"))
        elif _monitor_capable(phy) is False:
            skipped.append((n, "no monitor mode"))
        else:
            picked.append({"name": n, "kind": "wifi", "id": aid, "driver": drv})
    bt = "/sys/class/bluetooth"
    for n in sorted(os.listdir(bt)) if os.path.isdir(bt) else []:
        if not re.fullmatch(r"hci\d+", n):
            continue
        aid = adapter_id(n)
        drv = (_link_name(f"{bt}/{n}/device/driver")
               or _link_name(f"{bt}/{n}/device/../driver"))
        if _matches(n, aid, drv, exclude):
            skipped.append((n, f"excluded ({drv or 'by name'})"))
        elif aid in skip_ids:
            skipped.append((n, "quarantined after a crash"))
        else:
            picked.append({"name": n, "kind": "bluetooth", "id": aid, "driver": drv})
    return picked, skipped
