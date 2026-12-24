"""Foxhunt: find a transmitter by walking around with signal strength + GPS.

Lists what is heard right now (WiFi / Bluetooth from Kismet, Meshtastic nodes,
drones), strongest first, tagged with what it probably is (Meta glasses, Tile,
AirTag, cameras, phones, drones ...). Pick one and it is "hunted": every second
its signal strength is recorded together with your GPS position, and from that
the page shows:

* an estimated distance (log-distance path-loss model -> feet, with a range),
* a direction, from the signal *gradient* along the path you walked (fit a
  plane rssi = a + b*east + c*north to recent samples; (b, c) points uphill,
  i.e. toward the source). The uConsole's antennas are omnidirectional, so the
  direction only appears once you have moved ~10-15 m, and improves as you
  cover more ground,
* "warmer / colder" from the recent trend,
* or, when the target broadcasts its own GPS position (a Meshtastic node with
  position sharing, a drone with Remote ID), the exact bearing and distance.

It only listens. Kismet is queried only while the Foxhunt page is open (it
"touches" the module on every API call). The Meshtastic link talks to the
*local* radio API (meshtasticd on TCP 4403, or a USB Meshtastic device) to
receive its node list and packets; it never sends anything over the air.
A relayed mesh packet's signal strength is that of the last relay, so only
directly-heard packets count as hunt samples.

Standard library only (Meshtastic protobufs are decoded by hand, field numbers
from meshtastic/protobufs mesh.proto).
"""

import glob
import math
import os
import re
import socket
import struct
import termios
import threading
import time

import devid

LOOKBACK_S = 60          # list devices heard in the last minute
LIST_INTERVAL = 2.0      # refresh the signal list (seconds)
SAMPLE_INTERVAL = 1.0    # hunt sampling rate
IDLE_STOP = 30           # stop querying when the page hasn't asked for this long
MAX_SAMPLES = 900        # ~15 min of hunt samples
GRAD_WINDOW = 90         # samples used for the direction fit

# Path-loss model per kind: (RSSI at 1 m in dBm, exponent n). Real values vary
# a lot with walls, bodies and antennas, hence the lo/hi range.
MODEL = {"wifi": (-38.0, 2.7), "bt": (-59.0, 2.2), "mesh": (-25.0, 2.7), "drone": (-38.0, 2.2)}

M_TO_FT = 3.28084

# ---- extra classification on top of watchlist.py -------------------------

CAMERA_MAKERS = re.compile(
    r"hikvision|dahua|axis communications|hanwha|reolink|wyze|arlo|\bring\b|ring llc|blink|eufy|"
    r"google nest|\bnest labs|gopro|vivotek|amcrest|lorex|uniview|foscam|swann|imou|ezviz|"
    r"verkada|avigilon|insta360|hanwha vision|wisenet", re.I)
CAMERA_NAMES = re.compile(
    r"gopro|dash ?cam|ipcam|ip camera|\bcamera\b|\bcam\b|doorbell|\bring[-_ ]|\bblink\b|\barlo\b|\bwyze\b|"
    r"\beufy\b|reolink|tapo_c|hikvision|dahua|ezviz|\bimou\b|verkada|insta360|osmo", re.I)
DRONE_MAKERS = re.compile(r"\bdji\b|sz dji|parrot|skydio|autel|yuneec|holy ?stone|potensic", re.I)
PHONE_MAKERS = re.compile(
    r"apple|samsung|google|xiaomi|oneplus|motorola mobility|huawei|oppo|vivo mobile|realme|"
    r"nothing tech|lg electronics|sony mobile|zte|tcl|fairphone|honor device", re.I)

# BLE company IDs (Bluetooth SIG) that are mostly phones / phone-ecosystem gear.
PHONE_CIDS = {0x004C: "Apple", 0x0075: "Samsung", 0x00E0: "Google", 0x038F: "Xiaomi",
              0x027D: "Huawei", 0x0008: "Motorola"}


def _cid(v):
    try:
        return int(str(v), 16) if v not in (None, "") else None
    except ValueError:
        return None


def _local_admin(mac):
    try:
        return bool(int(mac.split(":")[0], 16) & 0x02)
    except (ValueError, AttributeError, IndexError):
        return False


def extra_category(kind, dev, cid=None, mdata=None):
    """(cat, label, sev, note) for cameras / drones / phones, or None."""
    name, manuf, mac = dev.get("name") or "", dev.get("manuf") or "", dev.get("mac") or ""
    typ = (dev.get("type") or "").lower()
    if DRONE_MAKERS.search(manuf) or DRONE_MAKERS.search(name):
        return ("drone", "Drone", "high", "Drone maker by vendor/name (no Remote ID decoded)")
    if CAMERA_MAKERS.search(manuf) or CAMERA_NAMES.search(name):
        return ("camera", "Camera", "high", "Camera/doorbell maker or name (spoofable)")
    c = _cid(cid)
    if kind == "bt" and c in PHONE_CIDS:
        md = bytes.fromhex(mdata) if mdata and re.fullmatch(r"[0-9a-fA-F]*", mdata) else b""
        if c == 0x004C and md[:1] == b"\x07":
            return ("audio", "AirPods/Beats", "info", "Apple proximity-pairing advert (earbuds)")
        return ("phone", f"{PHONE_CIDS[c]} device", "info",
                "Phone-ecosystem BLE advert (could also be a watch, tablet or earbuds)")
    if kind == "wifi" and ("client" in typ or "device" in typ):
        if PHONE_MAKERS.search(manuf):
            return ("phone", "Phone", "info", f"WiFi client by {manuf.split()[0]} (likely a phone)")
        if _local_admin(mac):
            return ("phone", "Phone?", "info", "Randomized MAC WiFi client (usually a phone)")
    return None


# ---- geometry --------------------------------------------------------------

def _xy(lat, lon, lat0, lon0):
    """Metres east/north of (lat0, lon0)."""
    k = 111320.0
    return ((lon - lon0) * k * math.cos(math.radians(lat0)), (lat - lat0) * k)


def _bearing(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def _dist_m(lat1, lon1, lat2, lon2):
    x, y = _xy(lat2, lon2, lat1, lon1)
    return math.hypot(x, y)


def distance_ft(rssi, kind):
    """(estimate, low, high) in feet from RSSI, or None."""
    if rssi is None:
        return None
    p1, n = MODEL.get(kind, MODEL["wifi"])
    d = lambda nn: 10 ** ((p1 - rssi) / (10 * nn)) * M_TO_FT
    est, lo, hi = d(n), d(n + 0.6), d(max(1.6, n - 0.5))
    return {"est": round(est), "lo": round(lo), "hi": round(hi)}


def _median(v):
    v = sorted(v)
    return v[len(v) // 2] if v else None


def gradient_fit(samples):
    """Least-squares plane rssi = a + b*x + c*y over samples [(x, y, rssi)].
    Returns (bearing_deg, slope_db_per_m, r2, spread_m) or None."""
    if len(samples) < 6:
        return None
    xs = [s[0] for s in samples]
    ys = [s[1] for s in samples]
    spread = math.hypot(max(xs) - min(xs), max(ys) - min(ys))
    if spread < 10:
        return None
    n = len(samples)
    mx, my = sum(xs) / n, sum(ys) / n
    mr = sum(s[2] for s in samples) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    sxr = sum((s[0] - mx) * (s[2] - mr) for s in samples)
    syr = sum((s[1] - my) * (s[2] - mr) for s in samples)
    det = sxx * syy - sxy * sxy
    if abs(det) < 1e-6:
        return None
    b = (sxr * syy - syr * sxy) / det
    c = (syr * sxx - sxr * sxy) / det
    ss_tot = sum((s[2] - mr) ** 2 for s in samples)
    ss_res = sum((s[2] - (mr + b * (s[0] - mx) + c * (s[1] - my))) ** 2 for s in samples)
    r2 = 1 - ss_res / ss_tot if ss_tot > 0 else 0.0
    return ((math.degrees(math.atan2(b, c)) + 360) % 360, math.hypot(b, c), max(0.0, r2), spread)


# ---- minimal protobuf reader ----------------------------------------------

def _varint(b, i):
    v = s = 0
    while i < len(b):
        x = b[i]
        i += 1
        v |= (x & 0x7F) << s
        if not x & 0x80:
            return v, i
        s += 7
    raise ValueError("truncated varint")


def _pb_fields(b):
    """Yield (field, wiretype, value): varint int, fixed32/64 raw int, or bytes."""
    i = 0
    while i < len(b):
        key, i = _varint(b, i)
        f, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _varint(b, i)
        elif wt == 1:
            v = struct.unpack_from("<Q", b, i)[0]
            i += 8
        elif wt == 2:
            ln, i = _varint(b, i)
            v = bytes(b[i:i + ln])
            i += ln
        elif wt == 5:
            v = struct.unpack_from("<I", b, i)[0]
            i += 4
        else:
            raise ValueError("unsupported wire type")
        yield f, wt, v


def _f32(raw):
    return struct.unpack("<f", struct.pack("<I", raw))[0]


def _s32(raw):
    return raw - (1 << 32) if raw & 0x80000000 else raw


def _i32(v):
    """int32 varint (negative numbers arrive as 64-bit two's complement)."""
    v &= (1 << 64) - 1
    return v - (1 << 64) if v >= 1 << 63 else v


def _user(b):
    u = {}
    for f, _wt, v in _pb_fields(b):
        if f == 1:
            u["id"] = v.decode(errors="replace")
        elif f == 2:
            u["long"] = v.decode(errors="replace")
        elif f == 3:
            u["short"] = v.decode(errors="replace")
        elif f == 5:
            u["hw"] = v
        elif f == 7:
            u["role"] = v
    return u


def _position(b):
    p = {}
    for f, _wt, v in _pb_fields(b):
        if f == 1:
            p["lat"] = _s32(v) * 1e-7
        elif f == 2:
            p["lon"] = _s32(v) * 1e-7
        elif f == 4:
            p["time"] = v
    return p if p.get("lat") or p.get("lon") else None


def _nodeinfo(b):
    n = {}
    for f, _wt, v in _pb_fields(b):
        if f == 1:
            n["num"] = v
        elif f == 2:
            n["user"] = _user(v)
        elif f == 3:
            n["pos"] = _position(v)
        elif f == 4:
            n["snr"] = round(_f32(v), 1)
        elif f == 5:
            n["last_heard"] = v
        elif f == 9:
            n["hops"] = v
    return n


def _meshpacket(b):
    p = {}
    for f, _wt, v in _pb_fields(b):
        if f == 1:
            p["from"] = v
        elif f == 4:
            d = {}
            for g, _w, x in _pb_fields(v):
                if g == 1:
                    d["port"] = x
                elif g == 2:
                    d["payload"] = x
            p["data"] = d
        elif f == 7:
            p["rx_time"] = v
        elif f == 8:
            p["snr"] = round(_f32(v), 1)
        elif f == 9:
            p["hop_limit"] = v
        elif f == 12:
            p["rssi"] = _i32(v)
        elif f == 14:
            p["via_mqtt"] = bool(v)
        elif f == 15:
            p["hop_start"] = v
        elif f == 21:
            p["transport"] = v
    return p


def _frame(payload):
    return b"\x94\xc3" + struct.pack(">H", len(payload)) + payload


def _venc(v):
    out = bytearray()
    while True:
        x = v & 0x7F
        v >>= 7
        out.append(x | (0x80 if v else 0))
        if not v:
            return bytes(out)


# ---- Meshtastic link (local API, receive-only) -----------------------------

MESH_SERIAL_NAMES = re.compile(r"meshtastic|rakwireless|rak4631|heltec|lilygo|t-echo|t-beam|seeed|wio|"
                               r"station.g|espressif_usb_jtag", re.I)


class MeshLink:
    """Reads node info + packets from a Meshtastic radio's local API."""

    def __init__(self, source="auto"):
        self.source = (source or "auto").strip()
        self.nodes = {}      # num -> dict
        self.my_num = None
        self.status = "off"
        self.where = ""
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None

    # sources ---------------------------------------------------------------
    def _candidates(self):
        s = self.source.lower()
        if s == "off":
            return []
        if s.startswith("tcp:"):
            host, _, port = self.source[4:].rpartition(":")
            return [("tcp", (host or "127.0.0.1", int(port or 4403)))]
        if s.startswith("/dev/"):
            return [("serial", self.source)]
        out = [("tcp", ("127.0.0.1", 4403))]
        for p in sorted(glob.glob("/dev/serial/by-id/*")):
            if MESH_SERIAL_NAMES.search(os.path.basename(p)) and "u-blox" not in p.lower():
                out.append(("serial", p))
        return out

    def _open(self, kind, where):
        if kind == "tcp":
            s = socket.create_connection(where, timeout=2)
            s.settimeout(1.0)

            def rd_tcp(n):
                try:
                    data = s.recv(n)
                except socket.timeout:
                    return b""
                if not data:  # peer closed: end the session so we reconnect
                    raise OSError("connection closed")
                return data

            return s, rd_tcp, s.sendall, s.close
        fd = os.open(where, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        a = termios.tcgetattr(fd)
        a[0] = 0  # iflag
        a[1] = 0  # oflag
        a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
        a[3] = 0  # lflag (raw)
        a[4] = a[5] = termios.B115200
        a[6][termios.VMIN], a[6][termios.VTIME] = 0, 5
        termios.tcsetattr(fd, termios.TCSANOW, a)
        os.set_blocking(fd, True)

        def rd(n):
            return os.read(fd, n)

        def wr(data):
            os.write(fd, data)

        wr(b"\xc3" * 32)  # wake the serial API (Meshtastic serial protocol)
        time.sleep(0.1)
        return fd, rd, wr, (lambda: os.close(fd))

    # lifecycle -------------------------------------------------------------
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="foxhunt-mesh", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        while not self._stop.is_set():
            cands = self._candidates()
            if not cands:
                self.status = "off"
                return
            for kind, where in cands:
                if self._stop.is_set():
                    break
                try:
                    h, rd, wr, close = self._open(kind, where)
                except OSError:
                    continue
                self.where = f"{kind}:{where[0]}:{where[1]}" if kind == "tcp" else where
                self.status = "connected"
                try:
                    self._session(rd, wr)
                except (OSError, ValueError):
                    pass
                finally:
                    try:
                        close()
                    except OSError:
                        pass
                self.status = "reconnecting"
            self.status = "no radio" if self.status != "connected" else self.status
            self._stop.wait(10)
        self.status = "off"

    def _session(self, rd, wr):
        # Ask the local radio for its node database (local API, not over the air).
        wr(_frame(b"\x18" + _venc(int(time.time()) & 0x7FFFFFFF)))
        buf = bytearray()
        last_hb = time.time()
        while not self._stop.is_set():
            buf += rd(1024) or b""
            while True:
                i = buf.find(b"\x94\xc3")
                if i < 0:
                    del buf[:-1]
                    break
                if len(buf) < i + 4:
                    del buf[:i]
                    break
                ln = (buf[i + 2] << 8) | buf[i + 3]
                if ln > 512:
                    del buf[:i + 1]
                    continue
                if len(buf) < i + 4 + ln:
                    del buf[:i]
                    break
                self._fromradio(bytes(buf[i + 4:i + 4 + ln]))
                del buf[:i + 4 + ln]
            if time.time() - last_hb > 300:
                wr(_frame(b"\x3a\x00"))  # ToRadio.heartbeat keeps the local API session open
                last_hb = time.time()

    def _fromradio(self, b):
        try:
            for f, _wt, v in _pb_fields(b):
                if f == 3:  # my_info
                    for g, _w, x in _pb_fields(v):
                        if g == 1:
                            self.my_num = x
                elif f == 4:
                    self._node(_nodeinfo(v))
                elif f == 2:
                    self._packet(_meshpacket(v))
        except (ValueError, struct.error):
            pass

    def _node(self, n):
        num = n.get("num")
        if num is None:
            return
        with self._lock:
            d = self.nodes.setdefault(num, {"num": num, "samples": []})
            u = n.get("user") or {}
            d["id"] = u.get("id") or d.get("id") or f"!{num:08x}"
            d["long"] = u.get("long") or d.get("long", "")
            d["short"] = u.get("short") or d.get("short", "")
            if u:
                d["role"] = u.get("role", 0)  # protobuf leaves out 0 = CLIENT
            if n.get("pos"):
                d["pos"] = n["pos"]
            if n.get("snr") is not None:
                d["snr"] = n["snr"]
            if n.get("last_heard"):
                d["last"] = max(d.get("last", 0), n["last_heard"])
            if n.get("hops") is not None:
                d["hops"] = n["hops"]

    def _packet(self, p):
        num = p.get("from")
        if num is None or num == self.my_num:
            return
        now = int(time.time())
        hops = None
        if p.get("hop_start"):
            hops = p["hop_start"] - p.get("hop_limit", 0)
        with self._lock:
            d = self.nodes.setdefault(num, {"num": num, "id": f"!{num:08x}", "samples": []})
            d["last"] = now
            d["hops"] = hops if hops is not None else d.get("hops")
            data = p.get("data") or {}
            try:
                if data.get("port") == 3 and data.get("payload"):
                    pos = _position(data["payload"])
                    if pos:
                        d["pos"] = pos
                elif data.get("port") == 4 and data.get("payload"):
                    u = _user(data["payload"])
                    d["long"] = u.get("long") or d.get("long", "")
                    d["short"] = u.get("short") or d.get("short", "")
                    d["role"] = u.get("role", 0)
            except (ValueError, struct.error):
                pass
            # Received over the air by this radio, for radiolog.py: it measured the
            # signal, and the packet never crossed the internet (5-7 = MQTT/UDP/API).
            if (p.get("rssi") or p.get("snr")) and not p.get("via_mqtt") and p.get("transport") not in (5, 6, 7):
                d["rf"] = {"first": (d.get("rf") or {}).get("first", now), "last": now,
                           "rssi": p.get("rssi"), "snr": p.get("snr"), "hops": hops}
            if p.get("rssi"):
                d["rssi"] = p["rssi"]
                d["snr"] = p.get("snr", d.get("snr"))
                d["direct"] = hops == 0
                if hops == 0:
                    d["samples"].append((now, p["rssi"]))
                    del d["samples"][:-200]

    def snapshot(self):
        with self._lock:
            return [dict(v, samples=list(v.get("samples", []))) for v in self.nodes.values()]


# ---- the foxhunt itself ---------------------------------------------------

KISMET_FIELDS = [
    ["kismet.device.base.macaddr", "mac"],
    ["kismet.device.base.commonname", "name"],
    ["kismet.device.base.manuf", "manuf"],
    ["kismet.device.base.type", "type"],
    ["kismet.device.base.phyname", "phy"],
    ["kismet.device.base.last_time", "last"],
    ["kismet.device.base.signal/kismet.common.signal.last_signal", "sig"],
    ["bluetooth.device/bluetooth.device.service_uuid_strs", "uuids"],
    ["bluetooth.device/bluetooth.device.manuf_company_id", "cid"],
    ["bluetooth.device/bluetooth.device.manuf_data", "mdata"],
    ["bluetooth.device/bluetooth.device.major_class", "bt_major"],
    ["bluetooth.device/bluetooth.device.minor_class", "bt_minor"],
    ["bluetooth.device/bluetooth.device.service_data_bytes", "svc_data"],
    # WPS identity: what an AP beacons, or what a client puts in its probes
    ["dot11.device/dot11.device.last_beaconed_ssid_record/dot11.advertisedssid.wps_manuf", "wps_manuf"],
    ["dot11.device/dot11.device.last_beaconed_ssid_record/dot11.advertisedssid.wps_model_name", "wps_model_name"],
    ["dot11.device/dot11.device.last_beaconed_ssid_record/dot11.advertisedssid.wps_model_number", "wps_model_number"],
    ["dot11.device/dot11.device.last_beaconed_ssid_record/dot11.advertisedssid.wps_device_name", "wps_device_name"],
    ["dot11.device/dot11.device.last_probed_ssid_record/dot11.probedssid.wps_manuf", "pwps_manuf"],
    ["dot11.device/dot11.device.last_probed_ssid_record/dot11.probedssid.wps_model_name", "pwps_model_name"],
    ["dot11.device/dot11.device.last_probed_ssid_record/dot11.probedssid.wps_model_number", "pwps_model_number"],
    ["dot11.device/dot11.device.last_probed_ssid_record/dot11.probedssid.wps_device_name", "pwps_device_name"],
]
TARGET_FIELDS = [
    ["kismet.device.base.macaddr", "mac"],
    ["kismet.device.base.last_time", "last"],
    ["kismet.device.base.signal/kismet.common.signal.last_signal", "sig"],
]


def _dbm(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return int(v) if -150 < v < 0 else None

# Everything worth showing about one device in the Foxhunt "device lookup"
# panel. Fields a device doesn't have come back missing/zero; that's fine.
INFO_FIELDS = KISMET_FIELDS + [
    ["kismet.device.base.phyname", "phy"],
    ["kismet.device.base.first_time", "first"],
    ["kismet.device.base.packets.total", "packets"],
    ["kismet.device.base.datasize", "bytes"],
    ["kismet.device.base.channel", "channel"],
    ["kismet.device.base.frequency", "freq"],
    ["kismet.device.base.crypt", "crypt"],
    ["kismet.device.base.signal/kismet.common.signal.min_signal", "sig_min"],
    ["kismet.device.base.signal/kismet.common.signal.max_signal", "sig_max"],
    ["kismet.device.base.location/kismet.common.location.avg_loc/kismet.common.location.geopoint", "avg_loc"],
    ["kismet.device.base.seenby", "seenby"],
    ["bluetooth.device/bluetooth.device.txpower", "txpower"],
    ["dot11.device/dot11.device.last_beaconed_ssid_record/dot11.advertisedssid.ssid", "ssid"],
    ["dot11.device/dot11.device.last_beaconed_ssid_record/dot11.advertisedssid.beacon_info", "beacon_info"],
    ["dot11.device/dot11.device.advertised_ssid_map", "adv_ssids"],
    ["dot11.device/dot11.device.probed_ssid_map", "probed_ssids"],
    ["dot11.device/dot11.device.num_associated_clients", "clients"],
    ["dot11.device/dot11.device.last_bssid", "last_bssid"],
    ["dot11.device/dot11.device.client_map", "client_map"],
]


def _records(v):
    """Kismet maps come back as a dict or a list depending on the field."""
    if isinstance(v, dict):
        return [x for x in v.values() if isinstance(x, dict)]
    if isinstance(v, list):
        return [x for x in v if isinstance(x, dict)]
    return []


def mac_facts(mac):
    """What the MAC address itself says."""
    try:
        b0 = int(mac.split(":")[0], 16)
    except (ValueError, AttributeError, IndexError):
        return {}
    local = bool(b0 & 0x02)
    return {"oui": mac[:8].upper(), "randomized": local, "multicast": bool(b0 & 0x01),
            "note": ("Private / randomized address: the maker can't be read from the MAC, "
                     "and it may change (phones rotate it every ~15 min)") if local else
                    "Globally unique address: the first half (OUI) is registered to the maker"}


def device_info(r, kind):
    """Turn one Kismet device record into the lookup panel's facts."""
    mac = r.get("mac") or ""
    manuf = r.get("manuf") or ""
    name = (r.get("name") or "").strip()
    info = {"mac": mac, "kind": kind, "name": "" if name == mac else name,
            "manuf": "" if manuf.lower() == "unknown" else manuf, "type": r.get("type") or "",
            "phy": r.get("phy") or "", "first": int(r.get("first") or 0), "last": int(r.get("last") or 0),
            "packets": int(r.get("packets") or 0), "bytes": int(r.get("bytes") or 0),
            "channel": str(r.get("channel") or ""), "freq": int(r.get("freq") or 0),
            "sig": _dbm(r.get("sig")), "sig_min": _dbm(r.get("sig_min")), "sig_max": _dbm(r.get("sig_max")),
            "radios": len(_records(r.get("seenby"))), "mac_facts": mac_facts(mac)}
    loc = r.get("avg_loc")
    if isinstance(loc, list) and len(loc) == 2 and any(loc):
        info["avg_loc"] = {"lat": round(float(loc[1]), 6), "lon": round(float(loc[0]), 6)}
    wps = {k: (r.get("wps_" + k) or r.get("pwps_" + k) or "")
           for k in ("manuf", "model_name", "model_number", "device_name")} if kind == "wifi" else None
    if wps and any(wps.values()):
        info["wps"] = {k: v for k, v in wps.items() if v}
    pr = devid.identify(kind, mac, info["name"], info["manuf"], info["type"],
                        uuids=r.get("uuids"), cid=r.get("cid"), mdata=r.get("mdata"), wps=wps,
                        bt_class=(r.get("bt_major") or "", r.get("bt_minor") or "") if kind == "bt" else None,
                        svc_data=r.get("svc_data"))
    if pr:
        info.update(prod=pr["product"], prod_icon=pr["icon"], prod_cat=pr["cat"], prod_how=pr["how"],
                    prod_vendor=pr.get("vendor") or "")
    if kind == "bt":
        cid = _cid(r.get("cid"))
        if cid is not None and r.get("cid") not in ("", "0", 0):
            info["company"] = {"id": f"0x{cid:04X}", "name": "none registered (test / hobby ID 0xFFFF)" if cid == 0xFFFF
                               else devid.company_name(r.get("cid")) or "unknown company ID"}
        svcs = []
        for u in r.get("uuids") or []:
            u = str(u)
            m = re.fullmatch(r"(?:0000)?([0-9a-fA-F]{4})(?:-0000-1000-8000-00805f9b34fb)?", u)
            svcs.append({"uuid": u, "name": devid.UUIDS.get(m.group(1).lower(), "") if m
                         else "custom (vendor-specific) service"})
        if svcs:
            info["services"] = svcs
        if r.get("mdata"):
            info["mdata"] = str(r.get("mdata"))[:96]
        if r.get("bt_major"):
            info["bt_class"] = " / ".join(str(x) for x in (r.get("bt_major"), r.get("bt_minor")) if x)
        if r.get("txpower"):
            info["txpower"] = r.get("txpower")
    else:
        info["crypt"] = r.get("crypt") or ""
        adv = sorted({(x.get("dot11.advertisedssid.ssid") or "") for x in _records(r.get("adv_ssids"))} - {""})
        if r.get("ssid") and r["ssid"] not in adv:
            adv.insert(0, r["ssid"])
        if adv:
            info["ssids"] = adv[:20]
        probed = sorted({(x.get("dot11.probedssid.ssid") or "") for x in _records(r.get("probed_ssids"))} - {""})
        if probed:
            info["probed"] = probed[:30]
        if r.get("beacon_info"):
            info["beacon_info"] = r["beacon_info"]
        info["clients"] = int(r.get("clients") or 0)
        cm = r.get("client_map")
        aps = sorted(k for k in cm.keys()) if isinstance(cm, dict) else []
        if aps:
            info["connected_to"] = aps[:10]
        lb = r.get("last_bssid") or ""
        if lb and lb != mac and lb != "00:00:00:00:00:00":
            info["last_bssid"] = lb
    return info



class Foxhunt:
    def __init__(self, kismet_post, gps, drones=None, tag=None, allowed=None, mesh_source="auto"):
        """kismet_post(path, payload, timeout) -> str; gps() -> dict(lat, lon, fix, heading);
        drones() -> list of drone dicts; tag(dev, uuids, cid, mdata) adds watch_* fields;
        allowed(mac) -> bool for user-whitelisted devices."""
        self._kpost, self._gps = kismet_post, gps
        self._drones, self._tag, self._allowed = drones, tag, allowed
        self.mesh = MeshLink(mesh_source)
        self._lock = threading.Lock()
        self._touched = 0.0
        self._list = []
        self._list_err = ""
        self._target = None       # dict(key, kind, mac/num, label ...)
        self._samples = []        # (t, lat, lon, rssi)
        self._last_seen = None    # Kismet last_time of the last sample (dedupe)
        self._thread = threading.Thread(target=self._loop, name="foxhunt", daemon=True)

    def start(self):
        self._thread.start()

    def touch(self):
        self._touched = time.time()
        if self.mesh.source.lower() != "off":
            self.mesh.start()

    def _active(self):
        return time.time() - self._touched < IDLE_STOP

    # list -------------------------------------------------------------------
    def _kismet_list(self):
        import json
        rows = json.loads(self._kpost(f"/devices/last-time/-{LOOKBACK_S}/devices.json",
                                      {"fields": KISMET_FIELDS}, 8) or "[]")
        now = int(time.time())
        out = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            phy = (r.get("phy") or "").lower()
            kind = "bt" if ("bluetooth" in phy or "btle" in phy) else ("wifi" if "802.11" in phy else None)
            if not kind:
                continue
            rssi = _dbm(r.get("sig"))
            if rssi is None:
                continue
            mac = r.get("mac") or ""
            manuf = r.get("manuf") or ""
            name = (r.get("name") or "").strip()
            dev = {"key": f"k:{mac}", "kind": kind, "mac": mac, "name": "" if name == mac else name,
                   "manuf": "" if manuf.lower() == "unknown" else manuf, "type": r.get("type") or "",
                   "rssi": rssi, "age": max(0, now - int(r.get("last") or now))}
            if self._tag:
                self._tag(dev, uuids=r.get("uuids"), cid=r.get("cid"), mdata=r.get("mdata"))
            if dev.get("watch") and self._allowed and self._allowed(mac):
                dev["watch"] = ""
            wps = {k: (r.get("wps_" + k) or r.get("pwps_" + k) or "")
                   for k in ("manuf", "model_name", "model_number", "device_name")} if kind == "wifi" else None
            pr = devid.identify(kind, mac, dev["name"], dev["manuf"], dev["type"],
                                uuids=r.get("uuids"), cid=r.get("cid"), mdata=r.get("mdata"), wps=wps,
                                bt_class=(r.get("bt_major") or "", r.get("bt_minor") or "") if kind == "bt" else None,
                                svc_data=r.get("svc_data"))
            if pr:
                dev.update(prod=pr["product"], prod_icon=pr["icon"], prod_cat=pr["cat"], prod_how=pr["how"])
            if not dev.get("watch"):
                hit = extra_category(kind, dev, r.get("cid"), r.get("mdata"))
                if hit:
                    dev["watch"], dev["watch_label"], dev["watch_sev"], dev["watch_note"] = hit
            out.append(dev)
        return out

    def _mesh_list(self):
        now = int(time.time())
        out = []
        for n in self.mesh.snapshot():
            if n.get("rssi") is None and n.get("snr") is None:
                continue
            age = now - int(n.get("last") or 0)
            if age > 900:
                continue
            out.append({"key": f"m:{n['num']}", "kind": "mesh", "mac": n.get("id", ""),
                        "name": n.get("long") or n.get("short") or n.get("id", ""),
                        "manuf": "Meshtastic", "type": f"{n.get('hops', '?')} hop(s)" if not n.get("direct")
                        else "direct", "rssi": n.get("rssi"), "snr": n.get("snr"), "age": max(0, age),
                        "direct": bool(n.get("direct")), "pos": n.get("pos"),
                        "prod": "Meshtastic node", "prod_icon": "📡", "prod_cat": "mesh", "prod_how": "Meshtastic radio",
                        "watch": "mesh", "watch_label": "Meshtastic", "watch_sev": "info",
                        "watch_note": "Directly heard" if n.get("direct") else "Relayed: signal is from the last hop"})
        return out

    def _drone_list(self):
        out = []
        for d in (self._drones() if self._drones else []) or []:
            if d.get("signal") is None:
                continue
            out.append({"key": f"k:{d.get('mac', '')}", "kind": "drone", "mac": d.get("mac", ""),
                        "name": d.get("model") or d.get("name") or d.get("maker") or "Drone",
                        "manuf": d.get("maker") or "", "type": d.get("source", ""), "rssi": d["signal"],
                        "age": 0, "drone_loc": d.get("drone_loc"), "op_loc": d.get("op_loc"),
                        "prod": " ".join(x for x in (d.get("maker"), d.get("model")) if x) or "Drone",
                        "prod_icon": "🛸", "prod_cat": "drone", "prod_how": d.get("source", ""),
                        "watch": "drone", "watch_label": "Drone", "watch_sev": "high",
                        "watch_note": "Remote ID (position broadcast)" if d.get("drone_loc") else "Drone by vendor/name"})
        return out

    def _refresh_list(self):
        items, err = [], ""
        try:
            items = self._kismet_list()
        except (RuntimeError, ValueError) as e:
            err = f"Kismet: {e}"
        drones = self._drone_list()
        dkeys = {d["key"] for d in drones}
        items = [d for d in items if d["key"] not in dkeys] + drones + self._mesh_list()
        for d in items:
            d["dist_ft"] = distance_ft(d.get("rssi"), d["kind"])
        items.sort(key=lambda d: -(d.get("rssi") if d.get("rssi") is not None else -200))
        with self._lock:
            self._list, self._list_err = items, err
            if self._target:  # keep the hunted target's details/reported position current
                fresh = next((d for d in items if d["key"] == self._target["key"]), None)
                if fresh:
                    keep_pos = self._target.get("pos")
                    self._target.update(fresh)
                    if not fresh.get("pos") and keep_pos:
                        self._target["pos"] = keep_pos

    # hunting ------------------------------------------------------------------
    def set_target(self, key):
        with self._lock:
            hit = next((d for d in self._list if d["key"] == key), None)
            if key and not hit:
                return False
            self._target = dict(hit) if hit else None
            self._samples, self._last_seen = [], None
        return True

    def _sample(self):
        with self._lock:
            t = dict(self._target) if self._target else None
        if not t:
            return
        g = self._gps() or {}
        rssi = None
        now = time.time()
        if t["key"].startswith("k:"):
            import json
            mac = t["mac"]
            try:
                rows = json.loads(self._kpost(f"/devices/by-mac/{mac}/devices.json",
                                              {"fields": TARGET_FIELDS}, 5) or "[]")
            except (RuntimeError, ValueError):
                rows = []
            best = max((r for r in rows if isinstance(r, dict)), key=lambda r: r.get("last") or 0, default=None)
            if best and best.get("last") != self._last_seen and now - (best.get("last") or 0) < 10:
                self._last_seen = best.get("last")
                rssi = _dbm(best.get("sig"))
        else:
            num = int(t["key"][2:])
            node = next((n for n in self.mesh.snapshot() if n["num"] == num), None)
            if node:
                fresh = [s for s in node.get("samples", []) if self._last_seen is None or s[0] > self._last_seen]
                if fresh:
                    self._last_seen = fresh[-1][0]
                    rssi = fresh[-1][1]
                with self._lock:
                    if self._target:
                        self._target["pos"] = node.get("pos")
        if rssi is None:
            return
        lat = g.get("lat") if g.get("fix") else None
        lon = g.get("lon") if g.get("fix") else None
        with self._lock:
            self._samples.append((now, lat, lon, rssi))
            del self._samples[:-MAX_SAMPLES]

    def hunt(self):
        with self._lock:
            t = dict(self._target) if self._target else None
            samples = list(self._samples)
        g = self._gps() or {}
        me = {"lat": g.get("lat"), "lon": g.get("lon"), "fix": bool(g.get("fix")), "heading": g.get("heading")}
        if not t:
            return {"target": None, "me": me}  # the page shows GPS status before a target is picked
        now = time.time()
        rs = [s[3] for s in samples]
        cur = rs[-1] if rs else None
        smooth = _median(rs[-5:]) if rs else None
        # trend over the last 15 s
        recent = [(s[0] - now, s[3]) for s in samples if now - s[0] <= 15]
        trend, slope = "steady", 0.0
        if len(recent) >= 4:
            mt = sum(a for a, _ in recent) / len(recent)
            mr = sum(b for _, b in recent) / len(recent)
            den = sum((a - mt) ** 2 for a, _ in recent)
            slope = sum((a - mt) * (b - mr) for a, b in recent) / den if den else 0.0
            trend = "warmer" if slope > 0.15 else ("colder" if slope < -0.15 else "steady")
        out = {"target": t, "rssi": cur, "rssi_smooth": smooth, "trend": trend,
               "trend_db_s": round(slope, 2), "samples_n": len(samples), "me": me,
               "dist_ft": distance_ft(smooth, t["kind"]), "bearing": None, "bearing_src": "none",
               "conf": "none", "spread_m": 0, "trail": [], "target_pos": None,
               "age": round(now - samples[-1][0], 1) if samples else None}
        geo = [s for s in samples if s[1] is not None]
        if me["fix"] and me["lat"] is not None:
            for s in geo[-300:]:
                x, y = _xy(s[1], s[2], me["lat"], me["lon"])
                out["trail"].append([round(x, 1), round(y, 1), s[3], round(now - s[0])])
        # 1) the target reports its own position (mesh position / drone Remote ID)
        rep = None
        if t["kind"] == "mesh" and t.get("pos"):
            rep = (t["pos"]["lat"], t["pos"]["lon"])
        elif t["kind"] == "drone" and t.get("drone_loc"):
            rep = tuple(t["drone_loc"])
        if rep and me["fix"]:
            d = _dist_m(me["lat"], me["lon"], rep[0], rep[1])
            out.update(bearing=round(_bearing(me["lat"], me["lon"], rep[0], rep[1])), bearing_src="reported",
                       conf="high", target_pos={"lat": rep[0], "lon": rep[1]})
            out["dist_reported_ft"] = round(d * M_TO_FT)
            x, y = _xy(rep[0], rep[1], me["lat"], me["lon"])
            out["target_pos"].update(x=round(x, 1), y=round(y, 1))
            return out
        # 2) signal gradient along your path
        if me["fix"] and len(geo) >= 6:
            lat0, lon0 = geo[-1][1], geo[-1][2]
            pts = [(*_xy(s[1], s[2], lat0, lon0), s[3]) for s in geo[-GRAD_WINDOW:]]
            fit = gradient_fit(pts)
            if fit:
                brg, mag, r2, spread = fit
                out["spread_m"] = round(spread)
                out["gradient_db_m"] = round(mag, 3)
                out["fit_r2"] = round(r2, 2)
                if spread >= 30 and r2 >= 0.4 and mag >= 0.05:
                    out["conf"] = "high"
                elif spread >= 15 and r2 >= 0.2 and mag >= 0.03:
                    out["conf"] = "medium"
                else:
                    out["conf"] = "low"
                out["bearing"], out["bearing_src"] = round(brg), "gradient"
        return out

    def info(self, key):
        """Device lookup for the Foxhunt panel: everything Kismet knows about one
        device (all its records, merged), decoded. Mesh / drone entries come from
        the live list. Runs on the request thread; it's one small Kismet query."""
        import json
        with self._lock:
            item = next((d for d in self._list if d["key"] == key), None)
            if not item and self._target and self._target["key"] == key:
                item = dict(self._target)
        if key.startswith("m:") or (item and item.get("kind") in ("mesh", "drone")):
            return {"ok": bool(item), "source": "list", "info": item}
        mac = key[2:] if key.startswith("k:") else ""
        if not re.fullmatch(r"[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}", mac):
            return {"ok": False, "error": "unknown device"}
        try:
            rows = json.loads(self._kpost(f"/devices/by-mac/{mac}/devices.json",
                                          {"fields": INFO_FIELDS}, 8) or "[]")
        except Exception as e:  # Kismet down / busy
            return {"ok": False, "error": f"Kismet: {e}", "info": item}
        rows = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
        if not rows:
            return {"ok": False, "error": "Kismet has no record of this device", "info": item}
        # A MAC can have several records (e.g. an AP and the client it also is).
        rows.sort(key=lambda r: -int(r.get("packets") or 0))
        r = rows[0]
        phy = (r.get("phy") or "").lower()
        kind = "bt" if ("bluetooth" in phy or "btle" in phy) else "wifi"
        info = device_info(r, kind)
        if self._tag:
            self._tag(info, uuids=r.get("uuids"), cid=r.get("cid"), mdata=r.get("mdata"))
        if item:
            for k in ("watch", "watch_label", "watch_sev", "watch_note"):
                if item.get(k) and not info.get(k):
                    info[k] = item[k]
        # Name the access points a client is connected to (one small query each).
        for f in ("connected_to",):
            named = []
            for bssid in info.get(f) or []:
                ssid = ""
                try:
                    ap = json.loads(self._kpost(f"/devices/by-mac/{bssid}/devices.json",
                                                {"fields": [["kismet.device.base.commonname", "name"]]}, 4) or "[]")
                    ssid = next((a.get("name") for a in ap if isinstance(a, dict) and a.get("name") != bssid), "") or ""
                except Exception:
                    pass
                named.append({"mac": bssid, "name": ssid})
            if named:
                info[f] = named
        info["records"] = len(rows)
        info["other_types"] = sorted({x.get("type") or "" for x in rows[1:]} - {"", info["type"]})
        return {"ok": True, "source": "kismet", "info": info}

    def signals(self):
        with self._lock:
            items, err = list(self._list), self._list_err
            tk = self._target["key"] if self._target else None
        return {"items": items, "error": err, "target": tk, "mesh": {"status": self.mesh.status,
                "where": self.mesh.where, "nodes": len(self.mesh.nodes)}, "now": int(time.time())}

    # thread ---------------------------------------------------------------------
    def _loop(self):
        next_list = 0.0
        while True:
            if not self._active():
                if self.mesh.status not in ("off",):
                    self.mesh.stop()
                time.sleep(1)
                continue
            now = time.time()
            if now >= next_list:
                self._refresh_list()
                next_list = now + LIST_INTERVAL
            try:
                self._sample()
            except Exception:  # never let one bad sample kill the hunt thread
                pass
            time.sleep(SAMPLE_INTERVAL)
