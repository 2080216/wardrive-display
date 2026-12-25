"""
Battery level of the computer running the display, for the full-screen clock and
battery (the desktop's own taskbar is hidden then). Read-only. First that answers:

  1. uconsole-powerguard's file (ClockworkPi uConsole): its corrected level, the
     same one the taskbar icon shows
  2. the Geekworm X1201 board (pi16), if its taskbar icon is installed
  3. any battery Linux knows about (laptops)

snapshot() is None on a machine without a battery. Read from its own thread.
open_screen() starts pi16's full-screen battery animation, the one its taskbar icon
opens ("screen" in the snapshot says it is installed).
Standard library only.
"""

import glob
import os
import subprocess
import threading
import time

EVERY_S = 5
GUARD = "/run/uconsole-powerguard/battery"
X1201_ICON = "~/.local/share/x1201-battery"   # PiPack themes/battery
SCREEN = os.path.expanduser(X1201_ICON + "/lowbatt.py")
_trend = []      # (monotonic time, X1201 level) every 30 s for 20 minutes, since the last plug / unplug
_trend_pin = ""


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def _result(pct, state, hours=None, warn=35, low=15):
    # warn / low: at or below these the icon turns amber / red on battery
    return {"warn": warn, "low": low, "pct": round(max(0.0, min(100.0, pct))), "state": state,   # battery | charging | mains
            "hours": round(hours, 1) if hours is not None and hours >= 0 else None}


def _guard():
    try:
        if abs(time.time() - os.stat(GUARD).st_mtime) > 30:
            return None                      # the guard has stopped
        d = dict(ln.split("=", 1) for ln in _read(GUARD).splitlines() if "=" in ln)
        return _result(float(d["pct"]), d.get("state") or "mains",
                       float(d["hours"]) if d.get("hours") and d.get("state") == "battery" else None)
    except (OSError, ValueError, KeyError):
        return None


def _run(*cmd):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _x1201():
    """Gauge at I2C 1-0x36 (high byte first); GPIO6 is high on mains power."""
    if not os.path.isdir(os.path.expanduser(X1201_ICON)):
        return None

    def reg(r):
        try:
            w = int(_run("/usr/sbin/i2cget", "-y", "1", "0x36", r, "w"), 16)
        except ValueError:
            return None
        return (w & 0xFF) << 8 | w >> 8
    volts, level = reg("0x02"), reg("0x04")
    if level is None or not volts or volts * 78.125e-6 < 2:
        return None
    pin = ""
    for _ in range(5):                       # busy for a moment while the taskbar icon reads it
        pin = _run("gpioget", "--numeric", "-c", "gpiochip0", "6")
        if pin in ("0", "1"):
            break
        time.sleep(0.1)
    pct = level / 256
    _note(pct, pin)
    return dict(_result(pct, "battery" if pin == "0" else "charging" if pin == "1" and pct < 95 else "mains",
                        warn=25, low=10),   # as its taskbar icon
                screen=os.path.isfile(SCREEN))


def _note(pct, pin):
    global _trend_pin
    now = time.monotonic()
    if pin and pin != _trend_pin:
        _trend.clear()
        _trend_pin = pin
    if not _trend or now - _trend[-1][0] >= 30:
        _trend.append((now, pct))
        del _trend[:-41]


def _rate():
    """Percent an hour (negative = draining), or None until there are 5 minutes to go by."""
    pts = list(_trend)
    if not pts or pts[-1][0] - pts[0][0] < 300:
        return None
    return (pts[-1][1] - pts[0][1]) / (pts[-1][0] - pts[0][0]) * 3600


def open_screen():
    """Show the battery animation on this computer's own screen. It allows only one copy
    of itself, so tapping again is harmless. Returns (ok, message)."""
    if not os.path.isfile(SCREEN):
        return False, "The battery screen isn't installed here"
    rate = _rate()
    try:
        p = subprocess.Popen(["/usr/bin/python3", SCREEN, "--status"] + ([f"--rate={rate:.2f}"] if rate is not None else []),
                             env={"DISPLAY": ":0", **os.environ}, start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        return False, f"Could not open the battery screen ({e.strerror})"
    threading.Thread(target=p.wait, daemon=True).start()
    return True, ""


def _sysfs(base="/sys/class/power_supply"):
    for d in sorted(glob.glob(os.path.join(base, "*"))):
        # scope "Device" = the battery of a mouse or keyboard
        if _read(d + "/type") != "Battery" or _read(d + "/scope") == "Device" or _read(d + "/present") == "0":
            continue
        try:
            pct = float(_read(d + "/capacity"))
        except ValueError:
            continue
        state = {"Discharging": "battery", "Charging": "charging"}.get(_read(d + "/status"), "mains")
        hours = None
        if state == "battery":
            for left, rate in (("energy_now", "power_now"), ("charge_now", "current_now")):
                try:
                    hours = float(_read(f"{d}/{left}")) / abs(float(_read(f"{d}/{rate}")))
                    break
                except (ValueError, ZeroDivisionError):
                    continue
        return _result(pct, state, hours)
    return None


class Battery:
    def __init__(self):
        self._now = None

    def snapshot(self):
        return self._now

    def start(self):
        threading.Thread(target=self._loop, name="battery", daemon=True).start()

    def _loop(self):
        while True:
            try:
                self._now = _guard() or _x1201() or _sysfs()
            except Exception:
                self._now = None
            time.sleep(EVERY_S)
