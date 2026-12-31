#!/usr/bin/env python3
"""Give USB WiFi adapters fixed interface names (alfa0, panda0 ...).

wlan1 / wlan2 swap around when dongles are re-plugged or the machine reboots.
This writes one systemd .link file per adapter, matched on its built-in MAC, so
the name follows the adapter whichever port it is in.

    python3 bin/name-adapters.py              ask for a name for each adapter
    python3 bin/name-adapters.py --list       show adapters and saved names
    python3 bin/name-adapters.py --set MAC NAME   (the adapter needn't be plugged in)
    python3 bin/name-adapters.py --remove NAME

Run it as yourself: it calls sudo only to write the files. Nothing is renamed
live, so a running capture is not disturbed; a name takes effect the next time
the adapter is plugged in, or after a reboot. The built-in WiFi is never listed.
"""
import argparse
import array
import configparser
import fcntl
import glob
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile

LINK_DIR = "/etc/systemd/network"
IW_RULE = "/etc/sudoers.d/wardrive-iw"          # deploy/wardrive-iw.sudoers
NAMES_RULE = "/etc/sudoers.d/wardrive-iw-names"  # written here, same scope
CONFIG = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "config.ini")

MAC_RE = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}")
# 12 characters at most: Kismet adds "mon", and Linux allows 15.
NAME_RE = re.compile(r"[a-z][a-z0-9]{1,11}")
RESERVED = re.compile(r"(wlan|wlp|wlx|eth|enp|enx|hci|phy|kismon)\d.*|lo|.*mon")
# Makers whose adapters carry their own MAC prefix; others are named by driver.
MAKERS = {"00:c0:ca": "alfa", "9c:ef:d5": "panda"}


def read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def permanent_mac(iface):
    """The MAC burned into the adapter (ETHTOOL_GPERMADDR), which stays the same
    when NetworkManager or Kismet changes the one in use."""
    buf = array.array("B", struct.pack("II", 0x20, 32) + bytes(32))
    req = struct.pack("16sP", iface.encode(), buf.buffer_info()[0])
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            fcntl.ioctl(s, 0x8946, req)
    except OSError:
        return ""
    raw = buf.tobytes()
    mac = ":".join(f"{b:02x}" for b in raw[8:14])
    return mac if struct.unpack_from("I", raw, 4)[0] == 6 and any(raw[8:14]) else ""


def adapters():
    """USB WiFi adapters plugged in now, one entry per radio."""
    found = []
    for base in sorted(glob.glob("/sys/class/net/*")):
        n = os.path.basename(base)
        dev = os.path.realpath(os.path.join(base, "device"))
        if not os.path.exists(os.path.join(base, "phy80211")) or "/usb" not in dev:
            continue
        # Kismet's extra monitor interface sits on the same radio.
        if n.endswith("mon") and os.path.exists(f"/sys/class/net/{n[:-3]}"):
            continue
        usb = dev if os.path.exists(os.path.join(dev, "idVendor")) else os.path.dirname(dev)
        driver = os.path.basename(os.path.realpath(os.path.join(base, "device", "driver")))
        found.append({
            "iface": n, "mac": permanent_mac(n),
            "driver": driver if driver not in ("usb", "driver") else "",
            "what": " ".join(filter(None, (read(os.path.join(usb, "manufacturer")),
                                           read(os.path.join(usb, "product"))))),
        })
    return found


def saved(link_dir):
    """{mac: (name, path)} for .link files that only name one adapter by MAC."""
    out = {}
    for path in sorted(glob.glob(os.path.join(link_dir, "*.link"))):
        cp = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            cp.read(path, encoding="utf-8")
        except (configparser.Error, UnicodeDecodeError):
            continue
        match = dict(cp["Match"]) if cp.has_section("Match") else {}
        link = dict(cp["Link"]) if cp.has_section("Link") else {}
        mac = match.get("permanentmacaddress", "").strip().lower()
        if MAC_RE.fullmatch(mac) and list(link) == ["name"] \
                and set(match) <= {"permanentmacaddress", "originalname"}:
            out[mac] = (link["name"].strip(), path)
    return out


def suggest(a, taken):
    stem = MAKERS.get(a["mac"][:8])
    if not stem:
        words = re.findall(r"[a-z]+", (a["driver"] or a["what"]).lower())
        stem = (words[0] if words else "wifi")[:10]
    for i in range(100):
        if f"{stem}{i}" not in taken and not bad_name(f"{stem}{i}"):
            return f"{stem}{i}"
    return ""


def bad_name(name):
    if not NAME_RE.fullmatch(name):
        return "use 2 to 12 lowercase letters and digits, starting with a letter"
    if RESERVED.fullmatch(name):
        return "that name is used by Linux or Kismet"
    return ""


def link_text(mac, name, what):
    what = re.sub(r"[^\x20-\x7e]", "", what).strip()
    # OriginalName: Kismet's monitor interface (wlan1mon) has the same permanent
    # MAC, and must not be given the adapter's name.
    return (f"# {what or 'USB WiFi adapter'} -- wardrive-display bin/name-adapters.py\n"
            f"[Match]\nPermanentMACAddress={mac}\nOriginalName=wlan? wlan??\n\n"
            f"[Link]\nName={name}\n")


def root(cmd):
    if os.geteuid() != 0:
        cmd = ["sudo"] + cmd
    return subprocess.run(cmd).returncode == 0


def install(text, path, mode, as_root=True):
    fd, tmp = tempfile.mkstemp()
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        if path == NAMES_RULE and not root(["visudo", "-cqf", tmp]):
            return False
        cmd = ["install", "-D", "-m", mode, tmp, path]
        return root(cmd) if as_root else subprocess.run(cmd).returncode == 0
    finally:
        os.unlink(tmp)


def update_sudo_rule(names):
    """The hotspot's cleanup may delete wlan1mon ... without a password; allow the
    same for the new names. Only where that rule was installed already."""
    # Checked as root: /etc/sudoers.d is closed to normal users on some systems.
    if not root(["test", "-e", IW_RULE]):
        return
    user = os.environ.get("SUDO_USER") or os.environ.get("USER", "")
    names = sorted(n for n in names if not bad_name(n))
    if not names:
        root(["rm", "-f", NAMES_RULE])
        return
    if not re.fullmatch(r"[a-z_][a-z0-9_-]*", user) or user == "root":
        print("Skipped the hotspot sudo rule: run this as your normal user.")
        return
    cmds = ", \\\n    ".join(f"/usr/bin/iw dev {n}mon del" for n in names)
    if install("# Written by wardrive-display bin/name-adapters.py; goes with wardrive-iw.\n"
               f"Cmnd_Alias WARDRIVE_MONDEL_NAMES = {cmds}\n\n"
               f"{user} ALL=(root) NOPASSWD: WARDRIVE_MONDEL_NAMES\n", NAMES_RULE, "0440"):
        print(f"Updated {NAMES_RULE} for the hotspot's cleanup.")
    else:
        print("Couldn't update the hotspot sudo rule; the names themselves are fine.")


def config_mentions(ifaces):
    for no, line in enumerate(read(CONFIG).splitlines(), 1):
        if line.lstrip().startswith((";", "#")):
            continue
        for i in ifaces:
            if re.search(rf"\b{re.escape(i)}\b", line.partition("=")[2]):
                print(f"Note: config.ini line {no} uses {i}; change it to the new name:  {line.strip()}")


def show(found, names):
    macs = {a["mac"] for a in found}
    for a in found:
        name = names.get(a["mac"], ("", ""))[0]
        state = "no fixed name" if not name else "fixed name" if name == a["iface"] \
            else f"becomes {name} when re-plugged"
        print(f"  {a['iface']:<10} {a['mac'] or 'no permanent MAC':<18} "
              f"{a['driver'] or a['what'] or '?':<22} {state}")
    for mac, (name, _) in names.items():
        if mac not in macs:
            print(f"  {name:<10} {mac:<18} {'':<22} not plugged in")
    if not found and not names:
        print("  No USB WiFi adapters plugged in.")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--list", action="store_true", help="show adapters and saved names")
    g.add_argument("--set", nargs=2, metavar=("MAC", "NAME"), help="name one adapter")
    g.add_argument("--remove", metavar="NAME", help="forget a fixed name")
    ap.add_argument("--dir", default=LINK_DIR, help=argparse.SUPPRESS)  # for trying it out
    args = ap.parse_args()
    real = os.path.abspath(args.dir) == LINK_DIR
    if real and not shutil.which("udevadm"):
        sys.exit("This needs systemd's udev (udevadm), which isn't on this machine.")

    names, found = saved(args.dir), adapters()
    if args.list:
        show(found, names)
        return
    todo = []       # (mac, name, what)
    drop = []       # .link files to delete
    if args.remove:
        drop = [p for n, p in names.values() if n == args.remove]
        if not drop:
            sys.exit(f"No fixed name {args.remove!r} here.")
    elif args.set:
        mac, name = args.set[0].lower().replace("-", ":"), args.set[1]
        if not MAC_RE.fullmatch(mac):
            sys.exit(f"{args.set[0]!r} is not a MAC address.")
        why = bad_name(name) or ("another adapter has it"
                                 if any(n == name and m != mac for m, (n, _) in names.items()) else "")
        if why:
            sys.exit(f"Can't use {name!r}: {why}.")
        todo = [(mac, name, next((a["what"] for a in found if a["mac"] == mac), ""))]
    else:
        show(found, names)
        new = [a for a in found if a["mac"] and a["mac"] not in names]
        if not new:
            print("\nNothing new to name. Plug in the adapters first; --set changes a name.")
            if real and names:
                update_sudo_rule(n for n, _ in names.values())
            return
        print("\nEnter keeps the suggestion, - skips the adapter.")
        taken = {n for n, _ in names.values()}
        for a in new:
            hint = suggest(a, taken)
            while True:
                try:
                    got = input(f"Name for {a['iface']} ({a['mac']}, {a['what'] or a['driver']}) [{hint}]: ").strip()
                except (EOFError, KeyboardInterrupt):
                    print("\nStopped; nothing saved.")
                    return
                got = got or hint
                if got == "-":
                    break
                why = bad_name(got) or ("another adapter has it" if got in taken else "")
                if not why:
                    taken.add(got)
                    todo.append((a["mac"], got, a["what"]))
                    break
                print(f"  Can't use {got!r}: {why}.")

    for mac, name, what in todo:
        path = os.path.join(args.dir, f"10-{name}.link")
        old = names.get(mac, ("", ""))[1]
        if os.path.exists(path) and path != old:
            sys.exit(f"{path} already exists and is for something else; not touched.")
        if not install(link_text(mac, name, what), path, "0644", real):
            sys.exit(f"Couldn't write {path}.")
        if old and old != path:
            drop.append(old)
        print(f"Saved {name} for {mac}.")
    for path in drop:
        if not (root(["rm", "-f", path]) if real else not os.unlink(path)):
            sys.exit(f"Couldn't remove {path}.")
        print(f"Removed {path}.")
    if not (todo or drop):
        return
    if real:
        root(["udevadm", "control", "--reload"])
        update_sudo_rule(n for n, _ in saved(args.dir).values())
    renamed = {m: n for m, n, _ in todo}
    config_mentions([a["iface"] for a in found if renamed.get(a["mac"], a["iface"]) != a["iface"]])
    print("Re-plug the adapter (or reboot) to switch over. If a drive is running, stop it first.")


if __name__ == "__main__":
    main()
