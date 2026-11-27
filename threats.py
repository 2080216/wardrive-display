"""Defensive notifications: surface Kismet's WIDS alerts (deauth floods,
broadcast disconnects, spoofed APs, channel-switch floods, crypto downgrades,
WPS brute force, ...) and a dashboard-side beacon-flood heuristic.

Kismet sees the actual 802.11 frames, so its alert engine does the real
detection; this just classifies and relays. The beacon-flood check is a
heuristic on the rate of brand-new access points, since Kismet has no single
alert for beacon spam.
"""

import time

# Kismet alert header -> (category, friendly label, severity). Severity:
# "high" = an active attack, "watch" = suspicious / worth noting.
ALERTS = {
    # deauth / disconnect attacks
    "DEAUTHFLOOD": ("deauth", "Deauth flood", "high"),
    "BCASTDISCON": ("deauth", "Broadcast disconnect", "high"),
    "DEAUTHCODEINVALID": ("deauth", "Invalid deauth reason code", "high"),
    "DISCONCODEINVALID": ("deauth", "Invalid disassoc reason code", "high"),
    "NOCLIENTMFP": ("deauth", "Client has no MFP (deauth-spoofable)", "watch"),
    "DOT11CSAFLOOD": ("deauth", "Channel-switch flood", "high"),
    "DOT11CSASPOOF": ("deauth", "Spoofed channel switch", "high"),
    "DOT11CSACH14": ("deauth", "Channel-switch to ch 14", "high"),
    # spoofing / evil twin / karma / downgrade
    "APSPOOF": ("spoof", "Spoofed AP (evil twin)", "high"),
    "KARMAOUI": ("spoof", "KARMA attack responder", "high"),
    "SSIDCANARY": ("spoof", "Canary SSID seen", "high"),
    "CRYPTODROP": ("spoof", "Encryption dropped (downgrade)", "high"),
    "ADVCRYPTCHANGE": ("spoof", "Advertised encryption changed", "watch"),
    "ADHOCCONFLICT": ("spoof", "AP/ad-hoc SSID conflict", "watch"),
    "AIRJACKSSID": ("spoof", "AirJack tool SSID", "watch"),
    "NETSTUMBLER": ("spoof", "NetStumbler probes", "watch"),
    "DOT11D": ("spoof", "Conflicting country (802.11d)", "watch"),
    "APSPOOFCHAN": ("spoof", "AP on unexpected channel", "watch"),
    "PROBECHAN": ("spoof", "Probe/beacon channel mismatch", "watch"),
    "CHANCHANGE": ("spoof", "AP changed channel", "watch"),
    # beacon / rate anomalies
    "BEACONRATE": ("beacon", "Beacon rate changed", "watch"),
    "BSSTIMESTAMP": ("beacon", "BSS timestamp anomaly", "watch"),
    # exploit / malformed frame floods (driver attacks, WPS, known CVEs)
    "WPSBRUTE": ("exploit", "WPS brute force", "high"),
    "MALFORMMGMT": ("exploit", "Malformed management frames", "watch"),
    "LONGSSID": ("exploit", "Oversized SSID", "watch"),
    "NULLPROBERESP": ("exploit", "Null-SSID probe response", "watch"),
    "RSNLOOP": ("exploit", "RSN loop exploit", "high"),
    "WMMOVERFLOW": ("exploit", "Oversized WMM field", "watch"),
    "NONCEREUSE": ("exploit", "WPA nonce reuse (KRACK-like)", "high"),
    "NONCEDEGRADE": ("exploit", "WPA nonce downgrade", "high"),
    "FORMATSTRING": ("exploit", "Format-string in SSID/field", "watch"),
    "OVERPOWERED": ("exploit", "Abnormally strong signal", "watch"),
}
# Kismet alerts that are housekeeping, not threats. SOURCE* are SYSTEM-class
# datasource events (SOURCEERROR, SOURCEOPEN, SOURCEPAUSE, ...) -- a capture
# adapter erroring or recovering, not a wireless attack, so don't notify on them.
SKIP = {"KISMET", "DEVICEFOUND", "DEVICELOST"}

# Beacon-flood heuristic: this many brand-new APs within the window => flood.
FLOOD_NEW_APS = 35
FLOOD_WINDOW = 10
FLOOD_COOLDOWN = 30


def classify(header):
    """(category, label, severity) for a Kismet alert header; None to ignore."""
    header = header or ""
    if header in SKIP or header.startswith("SOURCE"):
        return None
    return ALERTS.get(header, ("other", header.title(), "watch"))


def _mac(a, *keys):
    for k in keys:
        v = a.get("kismet.alert." + k)
        if isinstance(v, str) and v and v not in ("00:00:00:00:00:00",):
            return v
    return ""


def summarize(a):
    """Turn a Kismet alert record into a compact threat dict, or None to skip."""
    header = a.get("kismet.alert.header") or a.get("kismet.alert.class") or ""
    cat = classify(header)
    if not cat:
        return None
    category, label, sev = cat
    try:
        ts = float(a.get("kismet.alert.timestamp") or 0)
    except (TypeError, ValueError):
        ts = 0.0
    chan = a.get("kismet.alert.channel")
    text = (a.get("kismet.alert.text") or "").strip()
    key = a.get("kismet.alert.hash") or f"{header}:{ts}:{text[:40]}"
    return {
        "key": str(key), "header": header, "category": category, "label": label, "sev": sev,
        "text": text[:240], "ts": int(ts) if ts else int(time.time()),
        "source": _mac(a, "source_mac", "transmitter_mac"),
        "dest": _mac(a, "dest_mac"),
        "channel": "" if chan in (None, "", 0, "0") else str(chan),
    }


class BeaconFlood:
    """Flags a sudden burst of new access points as a possible beacon-spam attack."""

    def __init__(self):
        self.samples = []       # (time, wifi_ap_count)
        self.last_alert = 0

    def check(self, wifi_count, now=None):
        now = now or time.time()
        self.samples.append((now, wifi_count))
        self.samples = [(t, c) for t, c in self.samples if now - t <= FLOOD_WINDOW]
        if len(self.samples) < 2 or now - self.last_alert < FLOOD_COOLDOWN:
            return None
        gained = wifi_count - min(c for _, c in self.samples)
        if gained < FLOOD_NEW_APS:
            return None
        self.last_alert = now
        return {
            "key": f"beaconflood:{int(now)}", "header": "BEACONFLOOD", "category": "beacon",
            "label": "Possible beacon flood", "sev": "high",
            "text": f"{gained} new access points appeared in {FLOOD_WINDOW}s — possible beacon spam.",
            "ts": int(now), "source": "", "dest": "", "channel": "",
        }
