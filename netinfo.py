"""One WiFi network in depth, read from Kismet: details, live signal, clients,
channel neighbours, and locking a radio to its channel.

Everything here only listens. The one change it makes is to Kismet's own
radios (lock to a channel / go back to hopping), never to the network.
Kismet is reached through the kismet_get / kismet_post functions passed in,
so this can be tested without a Kismet server.
"""

import json
import re
import urllib.parse

MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$")
MAX_CLIENTS = 60

B = "kismet.device.base."
SIG = "kismet.common.signal."
LOC = "kismet.common.location."
SSID = "dot11.advertisedssid."

LIVE_FIELDS = [
    [B + "signal/" + SIG + "last_signal", "sig"],
    [B + "last_time", "last"],
    [B + "packets.total", "packets"],
    [B + "packets.data", "data_packets"],
    [B + "datasize", "bytes"],
    [B + "channel", "channel"],
]
CLIENT_FIELDS = [
    [B + "macaddr", "mac"],
    [B + "manuf", "manuf"],
    [B + "commonname", "name"],
    [B + "signal/" + SIG + "last_signal", "sig"],
    [B + "first_time", "first"],
    [B + "last_time", "last"],
    [B + "packets.total", "packets"],
    [B + "datasize", "bytes"],
    ["dot11.device/dot11.device.last_probed_ssid_record/dot11.probedssid.ssid", "probe"],
]


def valid_mac(mac):
    return bool(MAC_RE.match(mac or ""))


def _dbm(v):
    try:
        v = int(v)
    except (TypeError, ValueError):
        return None
    return v if v < 0 else None


def _int(v):
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _clean_manuf(m):
    m = m or ""
    return "" if m.lower() == "unknown" else m


def _records(v):
    """Kismet sends some collections as a list and some as a map; give a list."""
    if isinstance(v, dict):
        return [x for x in v.values() if isinstance(x, dict)]
    if isinstance(v, list):
        return [x for x in v if isinstance(x, dict)]
    return []


def _point(loc):
    """A Kismet location record -> [lat, lon], or None for no fix."""
    if not isinstance(loc, dict):
        return None
    gp = loc.get(LOC + "geopoint")
    if not isinstance(gp, list) or len(gp) < 2:
        return None
    lon, lat = gp[0], gp[1]
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if lat == 0 and lon == 0:
        return None
    return [round(lat, 6), round(lon, 6)]


def signal_history(sig):
    """The last minute of signal Kismet keeps per device: [[unix_time, dBm], ...], oldest first.

    minute_vec is a 60-slot ring indexed by second; empty seconds hold 0.
    """
    rrd = (sig or {}).get(SIG + "signal_rrd") or {}
    vec = rrd.get("kismet.common.rrd.minute_vec")
    last = _int(rrd.get("kismet.common.rrd.last_time"))
    if not isinstance(vec, list) or len(vec) != 60 or not last:
        return []
    out = []
    for t in range(last - 59, last + 1):
        v = _dbm(vec[t % 60])
        if v is not None:
            out.append([t, v])
    return out


def sources(kismet_get):
    """Kismet's capture sources: uuid -> {name, interface, wifi, hopping, channel, channels}."""
    try:
        rows = kismet_get("/datasource/all_sources.json") or []
    except Exception:
        return {}
    out = {}
    for s in rows if isinstance(rows, list) else []:
        if not isinstance(s, dict):
            continue
        uuid = s.get("kismet.datasource.uuid") or ""
        drv = s.get("kismet.datasource.type_driver") or {}
        dtype = (drv.get("kismet.datasource.driver.type") if isinstance(drv, dict) else "") or ""
        out[uuid] = {
            "uuid": uuid,
            "name": s.get("kismet.datasource.name") or s.get("kismet.datasource.interface") or uuid[:8],
            "interface": s.get("kismet.datasource.interface") or "",
            "wifi": "wifi" in dtype.lower(),
            "running": bool(s.get("kismet.datasource.running")),
            "paused": bool(s.get("kismet.datasource.paused")),
            "hopping": bool(s.get("kismet.datasource.hopping")),
            "channel": str(s.get("kismet.datasource.channel") or ""),
            # hop_channels too: a band switched on later isn't in "channels"
            "channels": list(dict.fromkeys(
                str(c) for k in ("channels", "hop_channels")
                for c in (s.get("kismet.datasource." + k) or []))),
        }
    return out


def _chan_num(ch):
    m = re.match(r"\d+", str(ch or ""))
    return int(m.group()) if m else None


def _band(freq_khz, channel):
    try:
        f = float(freq_khz) / 1000
    except (TypeError, ValueError):
        f = 0
    if f:
        return "2.4" if f < 3000 else "5" if f < 5925 else "6"
    return "6" if "6e" in str(channel).lower() else ""


def can_tune(src, channel):
    """Whether a Kismet source could be locked to this channel string."""
    if not (src["wifi"] and src["running"] and not src["paused"] and channel):
        return False
    if not src["channels"]:
        return True
    want = _chan_num(channel)
    six = "6e" in channel.lower()
    return any(c == channel or (_chan_num(c) == want and ("6e" in c.lower()) == six) for c in src["channels"])


def _ssid_info(r):
    keys = {
        "ssid": "ssid", "cloaked": "cloaked", "crypt_string": "crypt", "beaconrate": "beacon_rate",
        "beacons_sec": "beacons_sec", "channel": "channel", "ht_mode": "ht_mode", "maxrate": "max_rate",
        "dot11d_country": "country", "wps_state": "wps", "wps_manuf": "wps_maker", "wps_model_name": "wps_model",
        "wps_device_name": "wps_device", "first_time": "first", "last_time": "last",
        "dot11e_qbss_stations": "qbss_stations", "dot11e_channel_utilization_perc": "utilization",
        "ccx_txpower": "tx_power", "meshid": "mesh_id",
    }
    out = {}
    for k, name in keys.items():
        v = r.get(SSID + k)
        if v in (None, "", [], {}):
            continue
        out[name] = v
    if "ssid" in out:
        out["ssid"] = str(out["ssid"]).strip()
    return out


def device_by_mac(mac, kismet_get):
    # mac is checked by valid_mac(); Kismet wants the colons as they are, not %3A.
    rows = kismet_get(f"/devices/by-mac/{mac}/devices.json")
    rows = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    # A MAC can exist on several phys; the 802.11 one carries dot11.device.
    rows.sort(key=lambda r: ("dot11.device" not in r, -_int(r.get(B + "last_time"))))
    return rows[0] if rows else None


def clients(keys, kismet_get, kismet_post):
    """Devices associated with the network, strongest / most recent first."""
    keys = [k for k in keys if isinstance(k, str) and re.fullmatch(r"[0-9A-Fa-f_]{4,40}", k)][:MAX_CLIENTS]
    if not keys:
        return []
    rows = None
    try:
        rows = json.loads(kismet_post("/devices/multikey/devices.json",
                                      {"devices": keys, "fields": CLIENT_FIELDS}, timeout=15) or "[]")
    except (RuntimeError, ValueError):
        rows = None
    if not isinstance(rows, list):  # older Kismet: one at a time
        rows = []
        for k in keys[:25]:
            try:
                d = kismet_get(f"/devices/by-key/{k}/device.json")
            except Exception:
                continue
            if isinstance(d, dict):
                sig = d.get(B + "signal") or {}
                dot11 = d.get("dot11.device") or {}
                probe = (dot11.get("dot11.device.last_probed_ssid_record") or {}).get("dot11.probedssid.ssid")
                rows.append({"mac": d.get(B + "macaddr"), "manuf": d.get(B + "manuf"),
                             "name": d.get(B + "commonname"), "sig": sig.get(SIG + "last_signal"),
                             "first": d.get(B + "first_time"), "last": d.get(B + "last_time"),
                             "packets": d.get(B + "packets.total"), "bytes": d.get(B + "datasize"),
                             "probe": probe})
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        mac = r.get("mac") or ""
        name = (r.get("name") or "").strip()
        out.append({
            "mac": mac, "name": "" if name.upper() == mac.upper() else name,
            "manuf": _clean_manuf(r.get("manuf")), "signal": _dbm(r.get("sig")),
            "first": _int(r.get("first")), "last": _int(r.get("last")),
            "packets": _int(r.get("packets")), "bytes": _int(r.get("bytes")),
            "probe": (r.get("probe") or "").strip() if isinstance(r.get("probe"), str) else "",
        })
    out.sort(key=lambda c: -c["last"])
    return out


def neighbours(net, networks):
    """Other networks sharing (or, on 2.4 GHz, overlapping) the channel."""
    ch, band = _chan_num(net["channel"]), net["band"]
    out = []
    for n in networks:
        if n["mac"].upper() == net["mac"].upper() or n.get("band") != band:
            continue
        nch = _chan_num(n.get("channel"))
        if ch is None or nch is None:
            continue
        gap = abs(nch - ch)
        if gap == 0:
            how = "same"
        elif band == "2.4" and gap < 5:
            how = "overlap"
        else:
            continue
        out.append(dict(n, overlap=how))
    out.sort(key=lambda n: (n["overlap"] != "same", -(n.get("signal") or -999)))
    return out


def detail(mac, kismet_get, kismet_post, networks):
    """Everything about one network. networks is the current AP list (for neighbours)."""
    d = device_by_mac(mac, kismet_get)
    if d is None:
        return None
    sig = d.get(B + "signal") or {}
    loc = d.get(B + "location") or {}
    dot11 = d.get("dot11.device") or {}
    srcs = sources(kismet_get)

    ssids = [_ssid_info(r) for r in _records(dot11.get("dot11.device.advertised_ssid_map"))]
    ssids.sort(key=lambda s: -_int(s.get("last")))
    last_ssid = _ssid_info(dot11.get("dot11.device.last_beaconed_ssid_record") or {})
    ssid = last_ssid.get("ssid") or (ssids[0].get("ssid") if ssids else "") or ""

    seen = []
    for r in _records(d.get(B + "seenby")):
        uuid = r.get("kismet.common.seenby.uuid") or ""
        s = srcs.get(uuid, {})
        rsig = r.get("kismet.common.seenby.signal") or {}
        seen.append({"name": s.get("name") or uuid[:8], "interface": s.get("interface", ""),
                     "packets": _int(r.get("kismet.common.seenby.num_packets")),
                     "last": _int(r.get("kismet.common.seenby.last_time")),
                     "signal": _dbm(rsig.get(SIG + "last_signal")) if isinstance(rsig, dict) else None})
    seen.sort(key=lambda s: -s["packets"])

    raw_channel = str(d.get(B + "channel") or "")
    net = {
        "mac": d.get(B + "macaddr") or mac,
        "key": d.get(B + "key") or "",
        "ssid": ssid,
        "hidden": not ssid or bool(last_ssid.get("cloaked")),
        "manuf": _clean_manuf(d.get(B + "manuf")),
        "type": d.get(B + "type") or "",
        "channel": (re.match(r"\d+", raw_channel) or [raw_channel])[0],
        "raw_channel": raw_channel,
        "freq_mhz": round(_int(d.get(B + "frequency")) / 1000),
        "band": _band(d.get(B + "frequency"), raw_channel),
        "crypt": d.get(B + "crypt") or "",
        "first": _int(d.get(B + "first_time")),
        "last": _int(d.get(B + "last_time")),
        "packets": {k: _int(d.get(B + "packets." + k)) for k in
                    ("total", "data", "crypt", "llc", "error", "rx_total", "tx_total")},
        "bytes": _int(d.get(B + "datasize")),
        "signal": {"last": _dbm(sig.get(SIG + "last_signal")), "min": _dbm(sig.get(SIG + "min_signal")),
                   "max": _dbm(sig.get(SIG + "max_signal"))},
        "history": signal_history(sig),
        "location": {"avg": _point(loc.get(LOC + "avg_loc")), "last": _point(loc.get(LOC + "last_loc")),
                     "peak": _point(sig.get(SIG + "peak_loc"))},
        "ssids": ssids,
        "client_count": _int(dot11.get("dot11.device.num_associated_clients")),
        "seen_by": seen,
    }
    client_map = dot11.get("dot11.device.associated_client_map") or {}
    keys = list(client_map.values()) if isinstance(client_map, dict) else []
    net["clients"] = clients(keys, kismet_get, kismet_post)
    net["neighbours"] = neighbours(net, networks or [])
    net["radios"] = [dict(s, can_lock=can_tune(s, raw_channel), on_it=not s["hopping"] and
                          _chan_num(s["channel"]) == _chan_num(raw_channel))
                     for s in srcs.values() if s["wifi"]]
    return net


def live(mac, kismet_post):
    """The fast-changing numbers for the monitor, read once a second."""
    rows = json.loads(kismet_post(f"/devices/by-mac/{mac}/devices.json",
                                  {"fields": LIVE_FIELDS}, timeout=5) or "[]")
    rows = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    if not rows:
        return None
    r = max(rows, key=lambda r: _int(r.get("packets")))
    return {"signal": _dbm(r.get("sig")), "last": _int(r.get("last")), "packets": _int(r.get("packets")),
            "data_packets": _int(r.get("data_packets")), "bytes": _int(r.get("bytes"))}


def lock(uuid, channel, kismet_get, kismet_post):
    """Lock one Kismet WiFi radio to a channel."""
    src = sources(kismet_get).get(uuid)
    if not src:
        raise RuntimeError("that radio isn't in Kismet any more")
    if not can_tune(src, channel):
        raise RuntimeError(f"{src['name']} can't tune to channel {channel}")
    kismet_post(f"/datasource/by-uuid/{urllib.parse.quote(uuid)}/set_channel.cmd", {"channel": channel})


def hop(uuid, kismet_get, kismet_post):
    """Put a Kismet radio back to channel hopping."""
    src = sources(kismet_get).get(uuid)
    if not src:
        raise RuntimeError("that radio isn't in Kismet any more")
    kismet_post(f"/datasource/by-uuid/{urllib.parse.quote(uuid)}/set_hop.cmd", {})
