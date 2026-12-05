"""Identify what a device probably is, Fing-style, from what it broadcasts.

Fing / UniFi identify devices on *your own* network by querying them (DHCP,
mDNS, UPnP fingerprints). A wardrive only listens to devices that aren't yours,
so this works from passive evidence instead, most specific first:

1. Apple Continuity adverts (BLE manufacturer data, company 0x004C): exact
   AirPods / Beats model from proximity-pairing adverts, and the device class
   from Nearby / Handoff / AirPlay / Watch messages.
2. Device or network names ("[TV] Samsung", "HP-Print-3A", "Galaxy Buds2",
   "DIRECT-xx-Roku", "Tesla Model 3" ...).
3. BLE 16-bit service UUIDs (Bluetooth SIG list) and the manufacturer company
   ID (Bluetooth SIG company identifiers, ~4,000 companies), mapped to a
   category where the company makes one kind of thing.
4. The MAC prefix maker (Kismet's OUI lookup) and randomized-MAC detection.

Everything here is spoofable and much of it is "probably": the result carries
`how` so the UI can say what the guess is based on.

Data: data/bt_companies.json and data/bt_uuids.json are the Bluetooth SIG
assigned numbers (bitbucket.org/bluetooth-SIG/public). Apple proximity-pairing
model IDs are from ECTO-1A/AppleJuice and hexway/apple_bleee; Fast Pair and
Galaxy Buds model IDs (data/ble_models.json) from the community-collected tables in
RogueMaster flipperzero-firmware-wPlugins ble_spam. Standard library only.
"""

import json
import os
import re

_HERE = os.path.dirname(os.path.abspath(__file__))


def _load(name):
    try:
        with open(os.path.join(_HERE, "data", name), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


COMPANIES = _load("bt_companies.json")   # "004c" -> "Apple, Inc."
UUIDS = _load("bt_uuids.json")           # "fe2c" -> "Google LLC" / "Heart Rate"
_MODELS = _load("ble_models.json")
FASTPAIR = _MODELS.get("fastpair", {})   # "cd8256" -> "Bose NC 700 Headphones"
SAMSUNG_BUDS = _MODELS.get("samsung_buds", {})

# category -> icon
ICONS = {
    "phone": "📱", "tablet": "📱", "computer": "💻", "watch": "⌚", "audio": "🎧", "speaker": "🔊",
    "tv": "📺", "printer": "🖨️", "camera": "📷", "car": "🚗", "router": "📶", "hotspot": "📶",
    "gaming": "🎮", "tracker": "📍", "drone": "🛸", "glasses": "🕶️", "fitness": "❤️",
    "smarthome": "🏠", "iot": "🔌", "beacon": "📡", "peripheral": "🖱️", "medical": "🩺",
    "mesh": "📡", "unknown": "",
}

# Apple proximity pairing (Continuity type 0x07) model IDs.
APPLE_MODELS = {
    0x0220: "AirPods", 0x0F20: "AirPods (2nd gen)", 0x1320: "AirPods (3rd gen)",
    0x0E20: "AirPods Pro", 0x1420: "AirPods Pro (2nd gen)", 0x0A20: "AirPods Max",
    0x0320: "Powerbeats", 0x0B20: "Powerbeats Pro", 0x0520: "BeatsX", 0x0620: "Beats Solo3",
    0x0920: "Beats Studio3", 0x0C20: "Beats Solo Pro", 0x1020: "Beats Flex",
    0x1120: "Beats Studio Buds", 0x1220: "Beats Fit Pro", 0x1620: "Beats Studio Buds+",
    0x1720: "Beats Studio Pro",
}
# Apple Continuity message types (first byte of the manufacturer data).
APPLE_TYPES = {
    0x05: ("phone", "Apple device (AirDrop)"),
    0x06: ("smarthome", "HomeKit accessory"),
    0x09: ("tv", "Apple TV / HomePod (AirPlay)"),
    0x0B: ("watch", "Apple Watch"),
    0x0C: ("phone", "iPhone / Mac (Handoff)"),
    0x0E: ("hotspot", "iPhone hotspot"),
    0x10: ("phone", "iPhone / iPad / Mac"),
    0x12: ("tracker", "Find My device"),
}

# Name / SSID rules: (regex, category, product). First match wins; product may use
# {0} for the matched text.
NAME_RULES = [
    (r"\bairpods(?: pro| max)?\b", "audio", "{0}"),
    (r"\bapple watch\b", "watch", "Apple Watch"),
    (r"\biphone\b", "phone", "iPhone"),
    (r"\bipad\b", "tablet", "iPad"),
    (r"\b(macbook(?: air| pro)?|imac|mac ?mini|mac studio)\b", "computer", "{0}"),
    (r"\bgalaxy buds\w*", "audio", "Samsung Galaxy Buds"),
    (r"\bgalaxy watch\w*", "watch", "Samsung Galaxy Watch"),
    (r"\bgalaxy tab\b", "tablet", "Samsung Galaxy Tab"),
    (r"\bgalaxy (?:[saz]\d+|note|fold|flip)\w*", "phone", "Samsung {0}"),
    (r"\bpixel buds\b", "audio", "Google Pixel Buds"),
    (r"\bpixel watch\b", "watch", "Google Pixel Watch"),
    (r"\bpixel ?\d+\w*", "phone", "Google {0}"),
    (r"\boneplus\b", "phone", "OnePlus phone"),
    (r"\b(moto ?[a-z]\d*|motorola edge|razr)\b", "phone", "Motorola phone"),
    (r"\bandroid ?ap\b|androidap", "hotspot", "Android hotspot"),
    (r"\bray[\s-]?ban\b|\bmeta view\b", "glasses", "Ray-Ban Meta glasses"),
    (r"^\[tv\]|\bsamsung (?:q\w+ )?tv\b|\bbravia\b|\blg[_ -]?(?:tv|webos)|\bwebos\b|\bvizio\b|\bhisense\b|\btcl\b(?=.*tv)", "tv", "Smart TV"),
    (r"\broku\b", "tv", "Roku"),
    (r"\bfire ?tv\b|\bfire ?stick\b|\bafts\b", "tv", "Amazon Fire TV"),
    (r"\bchromecast\b|\bgoogle tv\b", "tv", "Chromecast / Google TV"),
    (r"\bapple ?tv\b", "tv", "Apple TV"),
    (r"\bshield\b.*\b(tv|android)\b|\bandroid ?tv\b", "tv", "Android TV"),
    (r"\bhomepod\b", "speaker", "HomePod"),
    (r"\becho (?:dot|show|studio|pop)\b|\balexa\b|\bamazon echo\b", "speaker", "Amazon Echo"),
    (r"\bgoogle (?:home|nest) (?:mini|hub|audio|max)\b|\bnest (?:mini|hub|audio)\b|\bgoogle home\b", "speaker", "Google/Nest speaker"),
    (r"\bsonos\b", "speaker", "Sonos speaker"),
    (r"\bjbl\b", "audio", "JBL audio"),
    (r"\bbose\b|\bquietcomfort\b|\bsoundlink\b", "audio", "Bose audio"),
    (r"\bbeats\b", "audio", "Beats audio"),
    (r"\b(wh|wf)-\d{3,4}\w*\b|\bsony (?:wh|wf|linkbuds)", "audio", "Sony headphones"),
    (r"\bsoundcore\b|\bmarshall\b|\bue boom\b|\bultimate ears\b|\bskullcandy\b|\bjabra\b|\bsennheiser\b|\bbang ?& ?olufsen\b", "audio", "Headphones / speaker"),
    (r"\bhp[-_ ]?print\b|\bdirect-..-hp\b|\b(officejet|deskjet|laserjet|envy \d)\b", "printer", "HP printer"),
    (r"\bepson\b|\bcanon\b(?=.*(print|mx|ts|g\d))|\bbrother\b|\bxerox\b", "printer", "Printer"),
    (r"\btesla\b|\bmodel [3sxy]\b", "car", "Tesla"),
    (r"\b(bmw|audi|mercedes|mbux|toyota|lexus|honda|acura|ford|sync ?\d|chevrolet|mychevrolet|gmc|cadillac|subaru|hyundai|kia|volkswagen|vw[_ ]|nissan|mazda|jeep|uconnect|volvo|rivian|porsche)\b", "car", "Car ({0})"),
    (r"\bcarplay\b|\bandroid auto\b", "car", "Car head unit"),
    (r"\bnintendo\b|\bswitch\b(?= ?(pro|controller|oled|$))|\bjoy-?con\b", "gaming", "Nintendo"),
    (r"\bplaystation\b|\bps[45]\b|\bdualsense\b|\bdualshock\b", "gaming", "PlayStation"),
    (r"\bxbox\b", "gaming", "Xbox"),
    (r"\bsteam deck\b", "gaming", "Steam Deck"),
    (r"\bfitbit\b|\bcharge \d\b|\bversa\b|\bsense \d\b", "fitness", "Fitbit"),
    (r"\bgarmin\b|\bforerunner\b|\bfenix\b|\bvivoactive\b|\bedge \d{3,4}\b", "fitness", "Garmin"),
    (r"\bamazfit\b|\bmi (?:smart )?band\b|\bwhoop\b|\bpolar\b|\bsuunto\b|\boura\b|\bwahoo\b", "fitness", "Fitness tracker"),
    (r"\bgopro\b|\bhero\d+\b", "camera", "GoPro"),
    (r"\b(ring|blink|wyze|arlo|eufy|reolink|nest cam|tapo_c\w*)\b", "camera", "Camera ({0})"),
    (r"\btello\b|\bmavic\b|\bdji\b|\banafi\b|\bskydio\b", "drone", "Drone ({0})"),
    (r"\btile\b", "tracker", "Tile"),
    (r"\b(esp[_-]?\w*|esp32\w*|esp8266\w*|tasmota\w*|shelly\w*|sonoff\w*|tuya\w*|smartlife\w*|meross\w*|kasa\w*|govee\w*|hue\b|lifx\w*|wemo\w*|wiz\w*|myq\w*|ecobee\w*)", "iot", "Smart-home device ({0})"),
    (r"\bmeshtastic\b", "mesh", "Meshtastic node"),
    (r"\b(xfinity|spectrum|att|at&t|verizon|fios|t-?mobile|cox|optimum|frontier|centurylink|starlink|eero|orbi|google ?wifi|nest ?wifi|deco|linksys|netgear|tp-?link|asus|ubnt|unifi|mikrotik)\b", "router", "Router / AP ({0})"),
    (r"^direct-", "iot", "WiFi Direct device"),
    (r"'s (?:iphone|galaxy|pixel|phone)|hotspot", "hotspot", "Phone hotspot"),
]
NAME_RULES = [(re.compile(p, re.I), c, prod) for p, c, prod in NAME_RULES]

# Company name -> category, for companies that mostly make one kind of thing.
COMPANY_RULES = [
    (r"\b(bose|sony corporation|sennheiser|jabra|gn audio|skullcandy|plantronics|poly\b|shure|bang & olufsen|harman|jbl|beats|anker|soundcore|nothing technology|qcy|edifier|audio-technica|marshall)", "audio"),
    (r"\b(fitbit|anhui huami|zepp|polar electro|suunto|whoop|oura|wahoo|garmin|coros)", "fitness"),
    (r"\b(tile, inc|chipolo|pebblebee|cube tracker)", "tracker"),
    (r"\b(tesla|bayerische motoren|bmw|volkswagen|audi|daimler|mercedes|ford motor|general motors|toyota|honda|hyundai|kia|nissan|volvo cars|rivian|stellantis|porsche|mazda|subaru)", "car"),
    (r"\b(sonos)", "speaker"),
    (r"\b(nintendo|sony interactive|valve corporation)", "gaming"),
    (r"\b(xiaomi|huawei|oppo|vivo mobile|oneplus|realme|honor device|motorola mobility|nothing tech)", "phone"),
    (r"\b(logitech|razer|corsair)", "peripheral"),
    (r"\b(dexcom|abbott|medtronic|omron|insulet|tandem diabetes)", "medical"),
    (r"\b(sz dji|dji\b|parrot|skydio|autel)", "drone"),
    (r"\b(meta platforms|luxottica)", "glasses"),
    (r"\b(espressif|tuya|signify|philips lighting|shelly|ecobee|august home|yale|chamberlain|ring llc|wyze|arlo|eufy|govee|lifx)", "smarthome"),
]
COMPANY_RULES = [(re.compile(p, re.I), c) for p, c in COMPANY_RULES]

# BLE 16-bit service UUIDs that say a lot about the device.
UUID_HINTS = {
    0xFD6F: ("phone", "Phone (exposure notifications)"),
    0xFE2C: ("audio", "Google Fast Pair accessory"),
    0xFEAA: ("beacon", "Eddystone beacon"),
    0x180D: ("fitness", "Heart-rate sensor"),
    0x1816: ("fitness", "Cycling speed/cadence sensor"),
    0x1818: ("fitness", "Cycling power meter"),
    0x1814: ("fitness", "Running speed sensor"),
    0x1810: ("medical", "Blood pressure monitor"),
    0x1808: ("medical", "Glucose meter"),
    0x1809: ("medical", "Thermometer"),
    0x1812: ("peripheral", "Keyboard / mouse / controller (HID)"),
    0xFE07: ("speaker", "Sonos speaker"),
    0xFE03: ("speaker", "Amazon Echo / Alexa device"),
    0xFD44: ("tracker", "Find My device"),
    0xFEED: ("tracker", "Tile"), 0xFEEC: ("tracker", "Tile"), 0xFD84: ("tracker", "Tile"),
    0xFD5A: ("tracker", "Samsung SmartTag"),
    0xFE9F: ("phone", "Google / Android device"),
    0xFE59: ("iot", "Nordic DFU device"),
    0xFFF0: ("iot", "Generic BLE gadget"),
}

# Kismet's OUI manufacturer name -> category, for makers that mostly make one thing.
MAKER_RULES = [
    (r"apple", "phone", "Apple device"),
    (r"samsung", "phone", "Samsung device"),
    (r"google", "phone", "Google device"),
    (r"(xiaomi|huawei|oppo|vivo|oneplus|realme|motorola mobility|honor)", "phone", "{0} phone"),
    (r"(hp inc|hewlett|epson|brother|canon|lexmark|xerox|kyocera|ricoh)", "printer", "{0} printer"),
    (r"(roku|amazon technologies|sonos|vizio|tcl|hisense)", "tv", "{0}"),
    (r"(nintendo|sony interactive|microsoft)", "gaming", "{0}"),
    (r"(tesla|harman|continental automotive|lg innotek|bosch car)", "car", "{0}"),
    (r"(espressif|tuya|shelly|itead|signify|lifx|wiz|ecobee|chamberlain|ring|wyze|arlo|eufy|hikvision|dahua)", "iot", "{0} device"),
    (r"(netgear|tp-link|tp link|ubiquiti|cisco|aruba|ruckus|eero|arris|commscope|sagemcom|technicolor|actiontec|askey|calix|asustek|linksys|mikrotik|juniper|fortinet|meraki|zyxel|d-link)", "router", "{0} router/AP"),
    (r"(raspberry pi|intel corporate|liteon|azurewave|realtek|mediatek|qualcomm|broadcom|murata|dell|lenovo|hp\b|asus)", "computer", "{0}"),
]
MAKER_RULES = [(re.compile(p, re.I), c, prod) for p, c, prod in MAKER_RULES]


def _cid(v):
    try:
        return int(str(v), 16) if v not in (None, "") else None
    except ValueError:
        return None


def _uuid16(uuids):
    out = []
    for u in uuids or []:
        u = str(u).lower()
        m = re.fullmatch(r"([0-9a-f]{4})", u) or re.fullmatch(r"0000([0-9a-f]{4})-0000-1000-8000-00805f9b34fb", u)
        if m:
            out.append(int(m.group(1), 16))
    return out


def randomized(mac):
    """Locally administered (randomized / private) MAC address."""
    try:
        return bool(int(mac.split(":")[0], 16) & 0x02)
    except (ValueError, AttributeError, IndexError):
        return False


def company_name(cid):
    c = _cid(cid)
    return COMPANIES.get(f"{c:04x}") if c is not None else None


def _short_company(name):
    return re.sub(r"[,.]?\s*(inc|ltd|llc|corp(oration)?|co|gmbh|s\.?p\.?a|ab|oy|a/s|b\.?v)\.?$", "", name or "",
                  flags=re.I).strip(" ,.")


def _res(cat, product, how, vendor=""):
    return {"cat": cat, "icon": ICONS.get(cat, ""), "product": product, "how": how, "vendor": vendor}


def _svc_bytes(svc_data, uuid16):
    """Bytes of one BLE service-data entry from Kismet's service_data_bytes map
    (keys are UUID strings; values hex or base64, depending on Kismet build)."""
    if not isinstance(svc_data, dict):
        return b""
    for k, v in svc_data.items():
        m = re.fullmatch(r"(?:0x)?(?:0000)?([0-9a-f]{4})(?:-0000-1000-8000-00805f9b34fb)?", str(k).lower())
        if not m or int(m.group(1), 16) != uuid16 or not isinstance(v, str):
            continue
        h = v.replace(":", "").replace(" ", "")
        if re.fullmatch(r"(?:[0-9a-fA-F]{2})+", h):
            return bytes.fromhex(h)
        try:
            import base64
            return base64.b64decode(v, validate=True)
        except (ValueError, TypeError):
            return b""
    return b""


# Classic Bluetooth Class of Device (Kismet's major/minor class text) -> category
COD_RULES = [
    (r"smart ?phone|cellular|phone", "phone"),
    (r"laptop|desktop|computer|server|palm|tablet|handheld", "computer"),
    (r"car audio|hands-?free", "car"),
    (r"loudspeaker|speaker", "speaker"),
    (r"headset|headphone|audio|video|microphone|hifi|vcr|set-top|camcorder", "audio"),
    (r"display|monitor|television|\btv\b", "tv"),
    (r"printer", "printer"), (r"camera|scanner", "camera"),
    (r"watch|wearable|jacket|glasses|helmet", "watch"),
    (r"gaming|toy|game|joystick|gamepad", "gaming"),
    (r"keyboard|pointing|mouse|peripheral|remote|digitizer", "peripheral"),
    (r"health|blood|thermometer|weigh|glucose|pulse|heart", "medical"),
    (r"network|access point|lan", "router"),
]
COD_RULES = [(re.compile(p, re.I), c) for p, c in COD_RULES]


def _wps_product(wps):
    """'Maker Model Number' from WPS fields broadcast by the device, or ''."""
    if not isinstance(wps, dict):
        return ""
    parts = []
    for k in ("manuf", "model_name", "model_number"):
        v = (wps.get(k) or "").strip()
        if v and v.lower() not in ("n/a", "none", "0", "123456", "1234", "wps", "default") \
                and not any(v.lower() in p.lower() for p in parts):
            parts.append(v)
    if len(parts) < 2 and (wps.get("device_name") or "").strip():
        parts.append(wps["device_name"].strip())
    return " ".join(parts)[:64] if len(parts) >= 2 else ""


def identify(kind, mac="", name="", manuf="", dtype="", uuids=None, cid=None, mdata=None,
             wps=None, bt_class=None, svc_data=None):
    """Best guess of what a device is. kind: 'wifi' | 'bt'. Returns a dict
    (cat, icon, product, how, vendor) or None when there's nothing to go on."""
    name = (name or "").strip()
    manuf = "" if (manuf or "").lower() == "unknown" else (manuf or "").strip()
    company = _cid(cid)
    md = b""
    if mdata and re.fullmatch(r"[0-9a-fA-F]*", str(mdata)):
        md = bytes.fromhex(str(mdata))

    # 0) WiFi WPS identity block: the device broadcasts its own maker / model
    if kind == "wifi":
        wp = _wps_product(wps)
        if wp:
            blob = f"{wp} {(wps or {}).get('device_name') or ''}"
            cat = "router"
            for rx, c in ((r"print|officejet|deskjet|laserjet|epson|brother|canon|xerox|lexmark", "printer"),
                          (r"\btv\b|bravia|samsung (?:q|tu|au|cu)\w*|webos|roku|fire ?tv|chromecast", "tv"),
                          (r"camera|\bcam\b|doorbell", "camera"), (r"xbox|playstation|nintendo", "gaming"),
                          (r"extender|repeater|mesh", "router")):
                if re.search(rx, blob, re.I):
                    cat = c
                    break
            if "client" in (dtype or "").lower() and cat == "router":
                cat = "unknown"
            return _res(cat, wp, "WPS model info (broadcast by the device)", (wps or {}).get("manuf", ""))

    # 1a) Google Fast Pair model ID (service data FE2C, 3 bytes while pairable)
    if kind == "bt":
        fp = _svc_bytes(svc_data, 0xFE2C)
        if len(fp) == 3:
            model = FASTPAIR.get(fp.hex())
            return _res("audio", model or f"Fast Pair device (model {fp.hex().upper()})",
                        "Google Fast Pair model ID" if model else "Google Fast Pair (model not in list)")
        # 1b) Samsung Galaxy Buds (manufacturer data 42 09 ..., model at bytes 10, 11, 13)
        if company == 0x0075 and len(md) >= 14 and md[:2] == b"\x42\x09":
            model = SAMSUNG_BUDS.get(f"{md[10]:02x}{md[11]:02x}{md[13]:02x}")
            if model:
                return _res("audio", f"Galaxy {model}", "Samsung EasySetup advert", "Samsung")
        # 1c) Microsoft Swift Pair beacon (0x0006, beacon ID 0x03): carries a display name
        if company == 0x0006 and md[:1] == b"\x03":
            nm = md[3:].decode("utf-8", "ignore").strip("\x00 ") if len(md) > 3 else ""
            return _res("peripheral", f"{nm} (Swift Pair)" if nm and nm.isprintable() else "Windows Swift Pair accessory",
                        "Microsoft Swift Pair beacon", "Microsoft")

    # 1) Apple Continuity
    if kind == "bt" and company == 0x004C and md:
        t = md[0]
        if t == 0x07 and len(md) >= 5:
            model = APPLE_MODELS.get((md[3] << 8) | md[4])
            if model:
                return _res("audio", model, "Apple proximity-pairing advert", "Apple")
            return _res("audio", "AirPods / Beats", "Apple proximity-pairing advert", "Apple")
        if t in APPLE_TYPES:
            cat, prod = APPLE_TYPES[t]
            return _res(cat, prod, "Apple Continuity advert", "Apple")
        return _res("phone", "Apple device", "Apple manufacturer data", "Apple")

    # 2) device / network name
    if name:
        for rx, cat, prod in NAME_RULES:
            m = rx.search(name)
            if m:
                return _res(cat, prod.format(m.group(0)), "name" if kind == "bt" else
                            ("network name" if "ap" in (dtype or "").lower() else "name"), manuf)

    # 2b) classic Bluetooth Class of Device
    if kind == "bt" and bt_class:
        major, minor = (bt_class + ("",))[:2] if isinstance(bt_class, tuple) else (str(bt_class), "")
        text = f"{minor} {major}".strip()
        if text and not re.search(r"uncategori[sz]ed|unknown|^misc", text, re.I):
            for rx, cat in COD_RULES:
                if rx.search(text):
                    label = (minor or major).strip()
                    return _res(cat, f"{label[:1].upper()}{label[1:]}" + (f" ({major})" if minor and major else ""),
                                "Bluetooth device class", _short_company(company_name(cid) or "") or manuf)

    # 3) BLE service UUIDs and company ID
    if kind == "bt":
        for u in _uuid16(uuids):
            if u in UUID_HINTS:
                cat, prod = UUID_HINTS[u]
                return _res(cat, prod, f"BLE service 0x{u:04X}", _short_company(company_name(cid) or ""))
        cname = company_name(cid)
        if cname:
            short = _short_company(cname)
            for rx, cat in COMPANY_RULES:
                if rx.search(cname):
                    return _res(cat, f"{short} device", "BLE company ID", short)
            if company == 0x0006:
                return _res("computer", "Windows PC / Microsoft device", "BLE company ID (Microsoft)", "Microsoft")
            if company == 0x0075:
                return _res("phone", "Samsung device", "BLE company ID", "Samsung")
            if company == 0x00E0:
                return _res("phone", "Google / Android device", "BLE company ID", "Google")
            if company == 0x0171:
                return _res("speaker", "Amazon device (Echo / Fire)", "BLE company ID", "Amazon")
            return _res("unknown", f"{short} device", "BLE company ID", short)
        for u in _uuid16(uuids):
            nm = UUIDS.get(f"{u:04x}")
            if nm:
                return _res("unknown", nm, f"BLE service 0x{u:04X}")

    # 4) MAC maker / randomized
    if manuf:
        for rx, cat, prod in MAKER_RULES:
            m = rx.search(manuf)
            if m:
                c = cat
                if kind == "wifi" and "ap" in (dtype or "").lower() and cat in ("phone",):
                    c = "hotspot"
                return _res(c, prod.format(manuf.split(",")[0]), "MAC maker", manuf)
        return _res("unknown", manuf, "MAC maker", manuf)
    if kind == "wifi" and randomized(mac):
        t = (dtype or "").lower()
        if "client" in t or "device" in t:
            return _res("phone", "Phone (private MAC)", "randomized MAC on a WiFi client")
        return _res("unknown", "Private MAC", "randomized MAC")
    return None
