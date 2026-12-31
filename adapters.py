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

import array
import fcntl
import glob
import json
import os
import re
import socket
import struct
import shutil
import subprocess
import threading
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


# WiFi bands capture adapters hop ([capture] wifi_bands; 2.4 / 5 / 6 / all),
# unless an adapter has its own choice from the Adapters strip (BANDS_FILE).
# 6 GHz is off by default: a Wi-Fi 6E card (MT7921AU...) adds 59 mostly empty
# channels and a sweep takes ~2.5x longer, so passing networks get missed.
# bin/kismet-supervise.py and server.py set this from config.ini at start.
WIFI_BANDS = ["2.4", "5"]
_BAND_OPT = {"2.4": "band24ghz", "5": "band5ghz", "6": "band6ghz"}


def parse_bands(raw):
    return [b.lower() for b in re.split(r"[,\s]+", raw or "") if b.strip()] or ["2.4", "5"]


# Shorter hop list ([capture] channel_set = 28): on 2.4 GHz only 1, 6 and 11,
# on 5 GHz nothing above 165. In the US that is 28 channels instead of 39, so
# each is revisited sooner, but networks on 2.4 GHz channels in between may be
# missed. 6 GHz is not affected. Off by default.
SHORT_CHANNELS = False


def parse_channel_set(raw):
    """True for the short list ("28"); anything else means every channel."""
    return (raw or "").strip() == "28"


# Hop speed for chosen interfaces ([capture] hop_rates, e.g. "wlan2:8"), in
# channels per second. By interface name, not by card: whatever is plugged in as
# wlan2 gets it. Interfaces not listed use Kismet's channel_hop_speed.
# Capped: asked for 15/sec, an RTL8822BU managed about 10 real hops (8 gave
# about 6.5, 5 gave 4.4; uConsole, 2026-12-24).
HOP_RATES = {}
MAX_HOP_RATE = 10


def parse_hop_rates(raw):
    out = {}
    for name, rate in re.findall(r"([A-Za-z0-9_.\-]+)\s*:\s*(\d+(?:\.\d+)?)", raw or ""):
        if float(rate) > 0:
            out[name] = min(max(float(rate), 1.0), float(MAX_HOP_RATE))
    return out


# Per-adapter band choice made on the Adapters strip: {adapter id: ["2.4", "5"]}.
# Keyed by stable id, so it follows the card across ports, renames and restarts.
BANDS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "adapter-bands.json")
BANDS = ("2.4", "5", "6")
_bands_lock = threading.Lock()


# Band split switch (Adapters strip, next to Hide), saved in BANDS_FILE as
# "_split". On: each card hops the bands picked for it. Off (recon): every card
# hops WIFI_BANDS and the picks are kept for when it goes back on.
_SPLIT_KEY = "_split"


def _bands_raw():
    try:
        with open(BANDS_FILE) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _bands_save(d):
    tmp = BANDS_FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(d, fh, indent=1)
    os.replace(tmp, BANDS_FILE)


def split_on():
    return _bands_raw().get(_SPLIT_KEY) is not False


def bands_saved():
    """Every card's picked bands, whether or not the band split is on."""
    try:
        return {k: [b for b in BANDS if b in v] for k, v in _bands_raw().items() if isinstance(v, list)}
    except (TypeError, AttributeError):
        return {}


def bands_load():
    """The picked bands in force: none while the band split is off."""
    return bands_saved() if split_on() else {}


# Names you give your adapters on the strip: {"00:c0:ca:..": "Alfa"}. Keyed by
# the hardware's own addresses, so a name follows the adapter across ports,
# interface numbers and machines (copy the file). A stick with WiFi and
# Bluetooth is one adapter: naming either half names both.
NAMES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "adapter-names.json")
MAX_NAME = 24
_names_lock = threading.Lock()


def names_load():
    try:
        with open(NAMES_FILE) as fh:
            d = json.load(fh)
        return {k.lower(): v for k, v in d.items() if isinstance(v, str) and v}
    except (OSError, ValueError, AttributeError):
        return {}


def _wifi_mac(name):
    """A WiFi card's permanent MAC (ethtool GPERMADDR): the current address can
    be a random one set by NetworkManager. Falls back to the current address."""
    try:
        buf = array.array("B", struct.pack("II", 0x20, 32) + bytes(32))
        req = struct.pack("16sP", name.encode()[:15], buf.buffer_info()[0]) + bytes(16)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            fcntl.ioctl(s, 0x8946, req)  # SIOCETHTOOL
        mac = buf.tobytes()[8:14]
        if any(mac):
            return mac.hex(":")
    except (OSError, ValueError):
        pass
    return _read(f"/sys/class/net/{name}/address").lower()


def _bt_mac(name):
    """A Bluetooth radio's address (HCIGETDEVINFO), or "" if it can't be read."""
    try:
        buf = bytearray(struct.pack("H", int(name[3:])) + bytes(126))
        with socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI) as s:
            fcntl.ioctl(s, 0x800448d3, buf)
        mac = bytes(buf[10:16])[::-1]
        return mac.hex(":") if any(mac) else ""
    except (OSError, ValueError, AttributeError):  # AttributeError: Python without Bluetooth
        return ""


def device_macs(name):
    """Every address of the physical adapter behind an interface: its own, plus
    the other half's when WiFi and Bluetooth share one USB device. The machine's
    own (non-USB) radios count as one adapter."""
    bt = bool(re.fullmatch(r"hci\d+", name))
    dev = os.path.realpath(f"/sys/class/{'bluetooth' if bt else 'net'}/{name}/device")
    if not _SAFE_NAME.match(name) or not os.path.exists(dev):
        return []
    macs = [_bt_mac(name) if bt else _wifi_mac(name)]
    usb = os.path.dirname(dev)  # .../3-2.3/3-2.3:1.0 -> the USB device itself
    if os.path.exists(os.path.join(usb, "idVendor")):
        base = glob.escape(usb) + "/*/"
        macs += [_wifi_mac(os.path.basename(p)) for p in sorted(glob.glob(base + "net/*"))]
        macs += [_bt_mac(os.path.basename(p)) for p in sorted(glob.glob(base + "bluetooth/hci*"))]
    elif "/usb" not in dev:
        for p in sorted(glob.glob("/sys/class/net/*/phy80211") + glob.glob("/sys/class/bluetooth/hci*/device")):
            n = os.path.basename(os.path.dirname(p))
            if "/usb" not in os.path.realpath(os.path.join(os.path.dirname(p), "device")):
                macs.append(_bt_mac(n) if "/bluetooth/" in p else _wifi_mac(n))
    return [m for m in dict.fromkeys(macs) if m]


def nick_of(name):
    """The name given to the physical adapter behind an interface, or ""."""
    names = names_load()
    return next((names[m] for m in device_macs(name) if m in names), "") if names else ""


def set_name(name, nick):
    """Name the physical adapter behind an interface ("" clears it). (ok, msg)."""
    macs = device_macs(str(name or ""))
    if not macs:
        return False, "can't tell which adapter this is, is it still plugged in?"
    nick = " ".join("".join(c if c.isprintable() else " " for c in str(nick or "")).split())[:MAX_NAME].strip()
    try:
        with _names_lock:
            saved = names_load()
            for m in macs:
                saved.pop(m, None)
                if nick:
                    saved[m] = nick
            tmp = NAMES_FILE + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(saved, fh, indent=1, ensure_ascii=False)
            os.replace(tmp, NAMES_FILE)
    except OSError as e:
        return False, f"couldn't save the name ({e.strerror})"
    return True, nick


def _iw():
    # iw lives in /usr/sbin, which a plain user's PATH (ssh, cron) may not have
    return shutil.which("iw") or next((p for p in ("/usr/sbin/iw", "/sbin/iw") if os.path.exists(p)), "iw")


def _phy_info(phy):
    """Text of `iw phy <phy> info`, or "" if it can't be read."""
    try:
        return subprocess.run([_iw(), "phy", phy, "info"], capture_output=True,
                              text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _phy_of(name):
    return _read(f"/sys/class/net/{name}/phy80211/name")


def band_channels(info):
    """{"2.4": ["1", ...], "5": ["36", ...], "6": ["1W6e", ...]}: the 20 MHz
    channels a card may use here, in Kismet's channel names. Bands the card
    lacks, or the regulatory domain disables, are left out, and so are the
    channels SHORT_CHANNELS skips."""
    out = {}
    for mhz, ch, rest in re.findall(r"\* (\d+)(?:\.\d+)? MHz \[(\d+)\](.*)", info):
        f = int(mhz)
        if "disabled" in rest or not 2400 <= f <= 7125:
            continue
        band = "2.4" if f < 3000 else "5" if f < 5925 else "6"
        if SHORT_CHANNELS and (band == "2.4" and ch not in ("1", "6", "11")
                               or band == "5" and int(ch) > 165):
            continue
        out.setdefault(band, []).append(ch + "W6e" if band == "6" else ch)
    return out


def bands_for(name, supported=None, saved=None):
    """Bands this adapter should hop: its own saved choice, else the configured
    WIFI_BANDS -- limited to `supported` when that is known."""
    want = (bands_load() if saved is None else saved).get(adapter_id(name))
    if not want:
        want = BANDS if "all" in WIFI_BANDS else ["2.4" if b == "2" else b for b in WIFI_BANDS]
    want = [b for b in BANDS if b in want]
    if supported:
        want = [b for b in want if b in supported] or [b for b in BANDS if b in supported]
    return want


def _channel_band(ch):
    """Band of a Kismet channel name ("6", "36HT40+", "5W6e")."""
    m = re.match(r"\d+", str(ch))
    if not m:
        return ""
    return "6" if "6e" in str(ch).lower() else "2.4" if int(m.group()) <= 14 else "5"


def _hop_bands(src, chans, bands, kismet_post, rate=None):
    """Point a running Kismet source at these bands' channels. Kismet swaps the
    hop list in place: the capture helper isn't restarted (a dying helper is
    what crashes Kismet), and it keeps its hop rate unless given a new one."""
    uuid = urllib.parse.quote(src.get("kismet.datasource.uuid", ""))
    cmd = {"channels": [c for b in bands for c in chans[b]]}
    if rate:
        cmd["rate"] = rate
    kismet_post(f"/datasource/by-uuid/{uuid}/set_channel.cmd", cmd)


def set_bands(name, bands, kismet_online, kismet_get, kismet_post):
    """Save which bands an adapter hops and apply it now if it is capturing.
    Returns (ok, msg)."""
    if not _SAFE_NAME.match(name or "") or not _phy_of(name):
        return False, "not a WiFi adapter on this machine"
    want = [b for b in BANDS if isinstance(bands, list) and b in bands]
    if not want:
        return False, "keep at least one band on"
    chans = band_channels(_phy_info(_phy_of(name)))
    missing = [b for b in want if b not in chans]
    if missing:
        return False, f"can't use {' / '.join(missing)} GHz here"
    aid = adapter_id(name)
    if not aid:
        return False, "adapter has no address yet, try again"
    if not split_on():
        return False, "band split is off: all cards scan the same bands. Turn it on to pick bands per card"
    with _bands_lock:
        saved = _bands_raw()
        saved[aid] = want
        _bands_save(saved)
    label = " + ".join(want) + " GHz"
    if kismet_online:
        for s in kismet_get("/datasource/all_sources.json") or []:
            if s.get("kismet.datasource.interface") == name and s.get("kismet.datasource.running"):
                _hop_bands(s, chans, want, kismet_post)
                return True, f"{name} now scans {label}"
    return True, f"{name} will scan {label} when it's on"


_band_tries = {}  # source uuid -> last time sync_bands corrected it


def sync_bands(kismet_get, kismet_post):
    """Re-apply saved band choices, the short channel list and hop_rates. Kismet re-opens a source
    (switched back on, or recovering from an error) with the options it was first added with.
    Adapters with neither, and radios locked to a channel, are left alone.
    With the band split off, cards that have picks are held on WIFI_BANDS instead."""
    saved = bands_load()
    held = not split_on() and bool(bands_saved())  # picks exist, but the split is off
    if not saved and not held and not HOP_RATES and not SHORT_CHANNELS:
        return
    for s in kismet_get("/datasource/all_sources.json") or []:
        name, uuid = s.get("kismet.datasource.interface") or "", s.get("kismet.datasource.uuid")
        hop = s.get("kismet.datasource.hop_channels") or []
        if not (s.get("kismet.datasource.running") and s.get("kismet.datasource.hopping") and hop):
            continue
        rate = HOP_RATES.get(name)
        if not _SAFE_NAME.match(name) or not (
                rate or SHORT_CHANNELS or held or saved.get(adapter_id(name))):
            continue
        chans = band_channels(_phy_info(_phy_of(name)))
        want = bands_for(name, chans, saved)
        bands_ok = (not (held or saved.get(adapter_id(name)))
                    or {_channel_band(c) for c in hop} == set(want))
        if SHORT_CHANNELS:
            bands_ok = {str(c) for c in hop} == {c for b in want for c in chans[b]}
        rate_ok = not rate or abs(float(s.get("kismet.datasource.hop_rate") or 0) - rate) < 0.05
        if not chans or (bands_ok and rate_ok):
            continue
        if bands_ok:  # only the speed is off: keep the channels it has
            chans, want = {"": hop}, [""]
        if time.time() - _band_tries.get(uuid, 0) < 90:
            continue  # can take 30 s+ to land, and Kismet queues every repeat
        _band_tries[uuid] = time.time()
        _hop_bands(s, chans, want, kismet_post, rate)


def set_split(on, kismet_online, kismet_get, kismet_post):
    """Band split on (each card its own bands) or off (every card WIFI_BANDS).
    Saved, then applied to every hopping WiFi source now. Returns (ok, msg)."""
    with _bands_lock:
        d = _bands_raw()
        d[_SPLIT_KEY] = bool(on)
        _bands_save(d)
    moved = _apply_live(kismet_get, kismet_post) if kismet_online else 0
    what = ("on: each card scans its own bands" if on
            else "off: every card scans " + " + ".join(bands_for_default()) + " GHz")
    return True, f"Band split {what}" + (f" ({moved} moved)" if moved else "")


def _apply_live(kismet_get, kismet_post):
    """Point every hopping WiFi source at the bands now in force. Returns how many moved."""
    _band_tries.clear()
    moved = 0
    for s in kismet_get("/datasource/all_sources.json") or []:
        name = s.get("kismet.datasource.interface") or ""
        hop = s.get("kismet.datasource.hop_channels") or []
        if not (_SAFE_NAME.match(name) and s.get("kismet.datasource.running")
                and s.get("kismet.datasource.hopping") and hop):
            continue  # off, opening, or locked to one channel: leave it
        chans = band_channels(_phy_info(_phy_of(name)))
        want = bands_for(name, chans)
        if not chans or not want or {_channel_band(c) for c in hop} == set(want):
            continue
        _hop_bands(s, chans, want, kismet_post)
        moved += 1
    return moved


def bands_for_default():
    return [b for b in BANDS if "all" in WIFI_BANDS or b in ["2.4" if x == "2" else x for x in WIFI_BANDS]]


# --- Best band plan ----------------------------------------------------------
# When the set of capture WiFi cards changes, work out which bands each should
# hop so together they sweep fastest: 2.4 GHz (most networks) on the most
# reliable card, 5 GHz next, 6 GHz (59 mostly empty channels) only once 2.4 and
# 5 have their own radios. With "_auto" on it is applied by itself (supervisor
# before Kismet starts or hot-adds, server.py bands_loop while it runs);
# otherwise the Adapters strip offers it. "_plan_for" is the set of card ids
# the last plan was taken or declined for, so the offer comes once per change.
_AUTO_KEY, _PLAN_FOR_KEY = "_auto", "_plan_for"

# Exclusions for planning; the supervisor and server.py set this from
# [capture] exclude, so the plan covers exactly the cards Kismet captures on.
CAPTURE_EXCLUDE = ["wlan0", "rtw88_8822bu", "hci_uart_bcm"]

# How steady a driver is in monitor mode while hopping (higher = steadier).
# The steadiest free card gets 2.4 GHz, the band that matters most.
DRIVER_RANK = {"mt7921u": 3, "mt7921e": 3, "mt7925u": 3, "mt7612u": 3, "mt76x2u": 3,
               "mt76x0u": 2, "88XXau": 2, "8812au": 2, "8814au": 2, "rtl8812au": 2,
               "rtl88xxau": 2, "rtl8814au": 2, "aic8800_fdrv": 1, "rtw88_8822bu": 0}


def _roles(n):
    """Band sets for n cards, most important first."""
    if n <= 0:
        return []
    if n == 1:
        return [["2.4", "5"]]
    if n == 2:
        return [["2.4"], ["5"]]
    if n == 3:
        return [["2.4"], ["5"], ["5", "6"]]
    roles = [["2.4"], ["2.4"], ["5"], ["5", "6"]] if n == 4 else [["2.4"], ["2.4"], ["5"], ["5"], ["6"]]
    while len(roles) < n:  # more cards: share the busy bands out
        roles.append(["5"] if roles.count(["5"]) <= roles.count(["2.4"]) else ["2.4"])
    return roles


def best_plan(cards, current=None):
    """{name: bands} for cards [{"name", "driver", "bands": supported}].
    `current` ({name: bands}) breaks ties: a card keeps the band it has."""
    cards = [c for c in cards if c.get("bands")]
    roles = _roles(len(cards))
    cur = current or {}
    rank = lambda c: DRIVER_RANK.get(c.get("driver") or "", 1)
    # 6 GHz roles first (few cards have it), then 2.4 (best card), then 5.
    order = sorted(roles, key=lambda r: 0 if "6" in r else 1 if r == ["2.4"] else 2)
    free, out = list(cards), {}
    for r in order:
        if not free:
            break
        if "6" in r:
            pick = max(free, key=lambda c: ("6" in c["bands"], rank(c), cur.get(c["name"]) == r, not cur.get(c["name"])))
        elif r == ["2.4"]:
            # a card with no 5 GHz belongs here; else the steadiest one
            pick = max(free, key=lambda c: ("5" not in c["bands"], rank(c), cur.get(c["name"]) == r, not cur.get(c["name"])))
        else:
            # keep 6 GHz cards for 6 GHz roles where possible
            pick = max(free, key=lambda c: ("5" in c["bands"], "6" not in c["bands"], rank(c),
                                            cur.get(c["name"]) == r, not cur.get(c["name"])))
        free.remove(pick)
        got = [b for b in r if b in pick["bands"]]
        out[pick["name"]] = got or ["2.4" if "2.4" in pick["bands"] else pick["bands"][0]]
    return out


def plan_cards():
    """The WiFi cards Kismet captures on (or will), with their bands here. A
    quarantined card still counts: it comes back by itself."""
    picked, _ = pick_capture(CAPTURE_EXCLUDE)
    out = []
    for a in picked:
        if a["kind"] != "wifi" or not a["id"]:
            continue
        sup = [b for b in BANDS if b in band_channels(_phy_info(_phy_of(a["name"])))]
        if sup:
            out.append({"name": a["name"], "id": a["id"], "driver": a["driver"], "bands": sup})
    return out


def plan_state(cards=None):
    """What the Adapters strip shows: the best plan, whether it differs from
    the bands in force, and whether these cards are new since the last plan."""
    cards = plan_cards() if cards is None else cards
    raw = _bands_raw()
    fp = sorted(c["id"] for c in cards)
    saved = bands_saved()
    plan = best_plan(cards, {c["name"]: saved.get(c["id"]) for c in cards})
    now = {c["name"]: bands_for(c["name"], c["bands"]) for c in cards}
    return {"auto": raw.get(_AUTO_KEY) is True, "cards": plan,
            "differs": bool(plan) and (not split_on() or any(now.get(n) != b for n, b in plan.items())),
            "new": raw.get(_PLAN_FOR_KEY) != fp, "fp": fp}


def apply_plan(cards=None, kismet_online=False, kismet_get=None, kismet_post=None):
    """Save the best plan as every card's picks (band split on) and move running
    sources onto it. Returns (ok, msg)."""
    cards = plan_cards() if cards is None else cards
    saved = bands_saved()
    plan = best_plan(cards, {c["name"]: saved.get(c["id"]) for c in cards})
    if not plan:
        return False, "no WiFi capture cards to plan for"
    ids = {c["name"]: c["id"] for c in cards}
    with _bands_lock:
        d = _bands_raw()
        for name, bands in plan.items():
            d[ids[name]] = bands
        d[_SPLIT_KEY] = True
        d[_PLAN_FOR_KEY] = sorted(ids.values())
        _bands_save(d)
    moved = _apply_live(kismet_get, kismet_post) if kismet_online and kismet_get else 0
    label = " · ".join(f"{n} {'+'.join(b)}" for n, b in plan.items())
    return True, f"Best bands: {label}" + (f" ({moved} moved)" if moved else "")


def decline_plan(cards=None):
    """Keep the current picks for this set of cards; don't offer again until it changes."""
    cards = plan_cards() if cards is None else cards
    with _bands_lock:
        d = _bands_raw()
        d[_PLAN_FOR_KEY] = sorted(c["id"] for c in cards)
        _bands_save(d)
    return True, "Kept your band picks"


def set_auto(on, kismet_online=False, kismet_get=None, kismet_post=None):
    with _bands_lock:
        d = _bands_raw()
        d[_AUTO_KEY] = bool(on)
        _bands_save(d)
    if on:
        ok, msg = apply_plan(None, kismet_online, kismet_get, kismet_post)
        return True, "Auto bands on. " + msg if ok else "Auto bands on"
    return True, "Auto bands off: new adapters get a suggestion to accept"


def auto_check(kismet_online=False, kismet_get=None, kismet_post=None):
    """With auto bands on, re-plan when the set of cards changed. Quiet: returns
    the apply message, or "" when nothing was done."""
    raw = _bands_raw()
    if raw.get(_AUTO_KEY) is not True:
        return ""
    cards = plan_cards()
    if not cards or raw.get(_PLAN_FOR_KEY) == sorted(c["id"] for c in cards):
        return ""
    return apply_plan(cards, kismet_online, kismet_get, kismet_post)[1]


def plan_tick(kismet_online=False, kismet_get=None, kismet_post=None):
    """Run every few seconds by server.py: auto-apply, or quietly note a new set
    of cards whose bands are already the best (nothing to offer)."""
    msg = auto_check(kismet_online, kismet_get, kismet_post)
    if not msg:
        st = plan_state()
        if st["new"] and not st["differs"] and st["cards"]:
            decline_plan()
    return msg


def source_definition(name, driver=None):
    """Kismet add_source / -c definition for an interface: the bare name, or
    name:options for drivers listed in SOURCE_OPTIONS and/or the bands and
    speed it should hop (WiFi interfaces only)."""
    if driver is None:
        driver = _link_name(f"/sys/class/net/{name}/device/driver")
    opts = [o for o in (SOURCE_OPTIONS.get(driver or "") or "").format(name=name).split(",") if o]
    if os.path.exists(f"/sys/class/net/{name}/phy80211") and (
            SHORT_CHANNELS or "all" not in WIFI_BANDS or bands_load().get(adapter_id(name))):
        chans = band_channels(_phy_info(_phy_of(name)))
        want = bands_for(name, chans)
        bands = [_BAND_OPT[b] + "=true" for b in want]
        if SHORT_CHANNELS and chans:
            bands = ['channels="' + ",".join(c for b in want for c in chans[b]) + '"']
        if bands:
            # Per-source options replace --wardrive's dot11_datasource_opt
            # defaults, so repeat the ones that keep HT40/VHT80 duplicates out.
            opts += bands + ["ht_channels=false", "vht_channels=false"]
    if HOP_RATES.get(name):
        opts += ["ht_channels=false", "vht_channels=false",
                 f"channel_hoprate={HOP_RATES[name]:g}/sec"]
    opts = list(dict.fromkeys(opts))
    return f"{name}:{','.join(opts)}" if opts else name


def _monitor_capable(phy, info=None):
    """True/False from `iw phy <phy> info`, or None if unknown."""
    out = _phy_info(phy) if info is None else info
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
        info = _phy_info(phy) if phy else ""
        found.append({
            "name": n, "kind": "wifi",
            "driver": _link_name(os.path.join(base, "device", "driver")),
            "usb": os.path.realpath(os.path.join(base, "device")).find("/usb") >= 0,
            "monitor": _monitor_capable(phy, info),
            "bands": [b for b in BANDS if b in band_channels(info)],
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
    saved = bands_load()
    names = names_load()
    rows = {}
    order = []

    def row(name):
        if name not in rows:
            rows[name] = {"name": name, "kind": "other", "label": "", "driver": "",
                          "present": False, "kismet_can_use": False, "active": False,
                          "running": False, "paused": False, "error": "", "warning": "",
                          "packets": 0, "uuid": "", "monitor": None, "usb": False,
                          "note": "", "bands": None}
            order.append(name)
        return rows[name]

    for a in local:
        if a["kind"] == "sdr":
            continue  # SDRs appear under Kismet's names (rtl433-0 ...), below
        r = row(a["name"])
        r.update(kind=a["kind"], driver=a["driver"], present=True, usb=a["usb"],
                 monitor=a.get("monitor"),
                 label="WiFi" if a["kind"] == "wifi" else "Bluetooth")

        # Band picker: which bands the card has here, and which it hops.
        if a["kind"] == "wifi" and a["bands"] and a.get("monitor") is not False:
            r["bands"] = {"supported": a["bands"], "on": bands_for(a["name"], a["bands"], saved)}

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
            if not running and r["error"] in ("", "Source disabled"):
                r["error"] = ""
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
        macs = device_macs(r["name"]) if r["kind"] in ("wifi", "bluetooth") else []
        r["can_name"] = bool(macs)
        r["device"] = min(macs, default="")  # same for both halves: one card on the strip
        r["nick"] = next((names[m] for m in macs if m in names), "")
    try:
        plan = plan_state()
    except Exception:
        plan = None
    return {"kismet_online": kismet_online, "error": error, "adapters": out,
            "band_split": split_on(), "plan": plan}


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
