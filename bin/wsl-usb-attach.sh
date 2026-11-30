#!/usr/bin/env bash
# WSL2 only: attach USB WiFi adapters from Windows into this distro via
# usbipd-win, so Kismet can see them. A no-op on real Linux.
#
# WSL drops every usbipd attachment when it restarts, so the launcher calls this
# each time. It attaches every device that is *bound* on the Windows side
# (usbipd list shows "Shared") but not yet attached. Binding needs admin and is
# done once per adapter in an elevated Windows prompt:
#     usbipd list
#     usbipd bind --busid <BUSID>
# Attaching does not need admin, so no UAC prompt here.
set -u

grep -qi microsoft /proc/version 2>/dev/null || exit 0

USBIPD="/mnt/c/Program Files/usbipd-win/usbipd.exe"
if [ ! -x "$USBIPD" ]; then
  USBIPD=$(command -v usbipd.exe 2>/dev/null) || {
    echo "[!] usbipd-win not found -- install it in Windows: winget install --id dorssel.usbipd-win" >&2
    exit 0
  }
fi

# vhci_hcd (the USB/IP client) must be loaded before an attach can land.
lsmod | grep -q '^vhci_hcd' || sudo -n modprobe vhci_hcd 2>/dev/null || true

wifi_count() { local n=0 d; for d in /sys/class/net/*/phy80211; do [ -e "$d" ] && n=$((n+1)); done; echo "$n"; }

# Windows binaries complain when the cwd is a \\wsl$ path; run them from C:.
win() { (cd /mnt/c && "$USBIPD" "$@"); }

mapfile -t shared < <(win list 2>/dev/null | tr -d '\r' |
  awk '/^Connected:/{c=1; next} /^Persisted:/{c=0} c && / Shared$/ && !/Not shared$/ {print $1}')

if [ ${#shared[@]} -eq 0 ]; then
  echo "[*] usbipd: no bound adapters waiting to attach" >&2
  exit 0
fi

before=$(wifi_count)
for busid in "${shared[@]}"; do
  echo "[*] usbipd: attaching $busid to WSL ..." >&2
  win attach --wsl --busid "$busid" 2>&1 | grep -v '^usbipd: info:' >&2
done

# Give the drivers time to load firmware and create their interfaces.
for _ in $(seq 1 30); do
  [ "$(wifi_count)" -gt "$before" ] && break
  sleep 0.5
done
sleep 1
echo "[*] usbipd: $(( $(wifi_count) - before )) new WiFi interface(s)" >&2
exit 0
