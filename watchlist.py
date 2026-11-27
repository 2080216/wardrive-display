"""Flag surveillance / pentest gear and trackers in what Kismet sees.

Detection is best-effort. For Bluetooth LE it matches the parsed fields Kismet
provides -- advertised service UUIDs, the manufacturer company ID, and the
manufacturer data -- which is how AirTags, SmartTags, Tiles, Flippers and Meta
glasses are told apart (they rarely carry a useful name). For WiFi and classic
devices it falls back to name / vendor / OUI. Names, MACs and adverts are all
spoofable, so a flag is a hint to look, not proof. The UUID / company-ID
signatures come from Quartermaster's Recon
(github.com/valleytechsolutions/Quartermaster).
"""

import re

# id -> (badge label, severity: "high" = camera/pentest, "watch" = tracker/other)
CATEGORIES = {
    "flock": ("Flock", "high"),
    "axon": ("Axon", "high"),
    "pineapple": ("Pineapple", "high"),
    "flipper": ("Flipper", "high"),
    "glasses": ("Meta glasses", "high"),
    "biscuit": ("Biscuit", "high"),
    "airtag": ("AirTag", "watch"),
    "samsung_tag": ("SmartTag", "watch"),
    "tile": ("Tile", "watch"),
    "ring": ("Ring", "watch"),
    "motorola": ("Motorola", "watch"),
}

# Flock Safety hardware OUIs (first three MAC octets), from Quartermaster Recon.
FLOCK_OUIS = frozenset((
    0x70c94e, 0x3c9180, 0xd8f3bc, 0x803049, 0xb83532, 0x145afc, 0x744ca1, 0x083a88, 0x9c2f9d, 0xc03532,
    0x940853, 0xe4aaea, 0xf46add, 0xe00af6, 0x24b2b9, 0x00f48d, 0xd03957, 0xe8d0fc, 0xe04f43, 0xb81ea4,
    0x700894, 0x588e81, 0xec1bbd, 0x5800e3, 0x9035ea, 0x5c93a2, 0x646e69, 0x14b5cd, 0xb41e52, 0x00037f))

# 128-bit service UUIDs (big-endian string form).
FLOCK_SERVICE_UUID = "e8ccbb38-9532-46a8-9fe5-1814df172e6f"
BISCUIT_SERVICE_UUID = "4fafc201-1fb5-459e-8fcc-c5c9c331914b"

_NAME = {
    "flock": re.compile(r"\b(flock|penguin|pigvision)\b", re.I),
    "axon": re.compile(r"\b(axon|bodyworn|bodycam)\b|\bAB[234]\b", re.I),
    "pineapple": re.compile(r"\b(pineapple|hak5|marauder)", re.I),
    "ring": re.compile(r"\bring\b", re.I),
    "motorola": re.compile(r"\bmotorola\b", re.I),
    "flipper": re.compile(r"\bflipper\b", re.I),
    "biscuit": re.compile(r"\bbiscuit", re.I),
    "glasses": re.compile(r"ray[\s-]?ban|\bmeta view\b", re.I),
}

_BASE_UUID = re.compile(r"^0000([0-9a-f]{4})-0000-1000-8000-00805f9b34fb$", re.I)


def _oui(mac):
    try:
        a, b, c = (int(x, 16) for x in mac.split(":")[:3])
        return a << 16 | b << 8 | c
    except (ValueError, AttributeError):
        return None


def _uuid_sets(uuids):
    """Split Kismet's service UUID strings into 16-bit ints and full 128-bit strings."""
    u16, u128 = set(), set()
    for u in uuids or []:
        u = str(u).lower()
        if re.fullmatch(r"[0-9a-f]{4}", u):
            u16.add(int(u, 16))
        else:
            m = _BASE_UUID.match(u)
            (u16.add(int(m.group(1), 16)) if m else u128.add(u))
    return u16, u128


def _bytes(hexstr):
    try:
        return bytes.fromhex(hexstr or "")
    except ValueError:
        return b""


def classify(name, manuf, mac, uuids=None, cid=None, mdata=None):
    """Return (category_id, label, severity, note) for a device, or None.

    uuids/cid/mdata are the BLE fields from Kismet (optional; absent for WiFi):
    uuids a list of UUID strings, cid the manufacturer company id as a hex
    string, mdata the manufacturer data as a hex string (type byte first).
    """
    name = (name or "").strip()
    manuf = (manuf or "").strip()
    oui = _oui(mac)
    u16, u128 = _uuid_sets(uuids)
    company = int(cid, 16) if cid and re.fullmatch(r"[0-9a-f]{1,4}", str(cid), re.I) else None
    md = _bytes(mdata)

    # --- high severity: surveillance / pentest gear -----------------------
    if (oui in FLOCK_OUIS) or FLOCK_SERVICE_UUID in u128 or _NAME["flock"].search(name):
        return ("flock", "Flock", "high", "Flock camera signature (spoofable)")

    if (company == 0x034d or {0xfc81, 0xfe6b, 0xfe6c} & u16 or b"BWCDEVICE" in md
            or _NAME["axon"].search(name) or _NAME["axon"].search(manuf)):
        return ("axon", "Axon", "high", "Axon body-camera company/service/name (spoofable)")

    if _NAME["pineapple"].search(name) or _NAME["pineapple"].search(manuf):
        return ("pineapple", "Pineapple", "high", "WiFi Pineapple / pentest device name (spoofable)")

    if company == 0x0e29 or {0x3080, 0x3081, 0x3082, 0x3083} & u16 or _NAME["flipper"].search(name):
        return ("flipper", "Flipper", "high", "Flipper Zero company/service/name (spoofable)")

    if ((company in (0x01ab, 0x0d53) and {0xfd5f, 0xfeb7, 0xfeb8} & u16)
            or (company == 0x03c2 and 0xfe45 in u16) or _NAME["glasses"].search(name)):
        return ("glasses", "Meta glasses", "high", "Meta / Ray-Ban glasses signature (recording unknown)")

    if _NAME["biscuit"].search(name):
        note = "Biscuit name + service" if BISCUIT_SERVICE_UUID in u128 else "Biscuit name (Pro/Ultra unverified)"
        return ("biscuit", "Biscuit", "high", note)

    # --- watch severity: trackers -----------------------------------------
    # Only separated / unpaired tags -- not "with owner" (0x12 0x02), which is any nearby Apple device.
    airtag = (0xfd44 in u16)
    if company == 0x004c and len(md) >= 2:
        airtag = airtag or (md[0] == 0x12 and md[1] == 0x19) or (md[0] == 0x07 and md[1] == 0x19)
    if airtag:
        return ("airtag", "AirTag", "watch", "Apple Find My tag away from its owner or unpaired")

    if 0xfd5a in u16:
        return ("samsung_tag", "SmartTag", "watch", "Samsung SmartTag service (FD5A)")

    if {0xfeed, 0xfeec, 0xfd84} & u16:
        return ("tile", "Tile", "watch", "Tile tracker service")

    if _NAME["ring"].search(name) or _NAME["ring"].search(manuf):
        return ("ring", "Ring", "watch", "Ring-style name/vendor (spoofable)")

    if _NAME["motorola"].search(manuf) or _NAME["motorola"].search(name):
        note = ("Motorola Solutions (radio) vendor" if re.search(r"solution", manuf, re.I)
                else "Motorola vendor — may be a consumer phone")
        return ("motorola", "Motorola", "watch", note)

    return None


# --- Tracker follow detection ---------------------------------------------
# Which watchlist categories are personal item-trackers (as opposed to cameras
# or pentest gear). These are the ones that matter for "is something tailing me".
TRACKER_CATS = frozenset(("airtag", "samsung_tag", "tile"))

# A tracker seen this long while you've moved this far is flagged as following
# you. With a GPS fix, movement is required (so a tag sitting next to you at
# home doesn't alert); with no fix, fall back to a longer time-only threshold.
FOLLOW_SECONDS = 300        # ~5 min seen, with movement
FOLLOW_METERS = 120         # moved at least this far while it stayed with you
FOLLOW_NO_GPS_SECONDS = 600  # ~10 min seen, when there's no GPS to measure motion


def is_tracker(cat):
    return cat in TRACKER_CATS


def follow_status(duration_s, moved_m, had_gps):
    """(following, reason) for a tracker seen `duration_s`, that has moved
    `moved_m` metres from where it was first heard. `had_gps` is whether any
    GPS fix was available while it was tracked."""
    if had_gps:
        if duration_s >= FOLLOW_SECONDS and moved_m is not None and moved_m >= FOLLOW_METERS:
            mins = int(duration_s // 60)
            return True, f"with you for {mins} min over {int(moved_m)} m"
        return False, ""
    if duration_s >= FOLLOW_NO_GPS_SECONDS:
        return True, f"seen for {int(duration_s // 60)} min (no GPS to confirm movement)"
    return False, ""


def tag(device, uuids=None, cid=None, mdata=None):
    """Add watch_* fields to a device dict in place and return it."""
    hit = classify(device.get("name") or device.get("ssid"), device.get("manuf"), device.get("mac"),
                   uuids=uuids, cid=cid, mdata=mdata)
    if hit:
        device["watch"], device["watch_label"], device["watch_sev"], device["watch_note"] = hit
    else:
        device["watch"] = ""
    return device
