#!/usr/bin/env bash
# One-click wardrive: start the live display, open the dashboard, run Kismet.
#
# Launched by the "Wardrive" desktop icon (in a konsole window) so the sudo
# password prompt and Kismet console are visible. Closing the window stops the
# display; Kismet stops when you quit it.
set -u

PROJECT="$HOME/Projects/wardrive-display"
PORT="${LISTEN_PORT:-8008}"
# Radio reserved for the field hotspot (config.ini [ap] iface, default wlan0) --
# kept out of Kismet so capture and the AP don't fight over it.
AP_IFACE=$(awk -F= '/^\[ap\]/{a=1;next} /^\[/{a=0} a&&/^[[:space:]]*iface[[:space:]]*=/{v=$2; sub(/[;#].*/,"",v); gsub(/[[:space:]]/,"",v); print v; exit}' "$PROJECT/config.ini" 2>/dev/null)
AP_IFACE="${AP_IFACE:-wlan0}"
URL="http://localhost:$PORT"

# --- Capture settings ----------------------------------------------------------
# Adapters are detected at launch -- only what's plugged in is handed to Kismet:
#   * every WiFi interface that supports monitor mode
#   * every Bluetooth adapter (hciN)
# The WiFi interface carrying your internet connection is skipped so Kismet
# doesn't take it over. List anything else to leave out here:
# Dropped 2026-11-27: these adapters sat at ~0 packets (stuck/flaky) and were
# throwing Kismet SOURCEERRORs — fewer, working sources are far more stable than
# many flaky ones. NOTE: this matches by interface NAME, which can shuffle when
# USB dongles are re-plugged or on reboot; re-check the names if capture looks off.
EXCLUDE=(wlan6 wlan7 hci0)   # e.g. EXCLUDE=(wlan2 hci1)
# Exclude by DRIVER too -- survives interface-name shuffles. rtw88_8822bu (the
# Realtek 8822BU USB chip) is unreliable for monitor-mode channel hopping: the
# driver trips a WARN in its tx-power code on channel set, and when its capture
# helper then dies Kismet's dead-IPC reaper segfaults and takes the whole
# session down (observed 2026-11-28). Keep these drivers out of capture.
EXCLUDE_DRIVERS=(rtw88_8822bu)
# More adapters can still be switched on later from the dashboard's Adapters strip.
# --------------------------------------------------------------------------------

excluded() { local x; for x in "${EXCLUDE[@]}"; do [ "$x" = "$1" ] && return 0; done; return 1; }
# Driver of an interface (empty if none), e.g. driver_of wlan2 -> rtw88_8822bu.
driver_of() { basename "$(readlink -f "/sys/class/net/$1/device/driver" 2>/dev/null)" 2>/dev/null; }
excluded_driver() {  # $1 = driver name; true if it's in EXCLUDE_DRIVERS
  [ "${#EXCLUDE_DRIVERS[@]}" -eq 0 ] && return 1
  local x; for x in "${EXCLUDE_DRIVERS[@]}"; do [ "$x" = "$1" ] && return 0; done; return 1
}

monitor_capable() {  # $1 = phy name; true if "* monitor" is a supported mode
  iw phy "$1" info 2>/dev/null | awk '
    /Supported interface modes:/ {m=1; next}
    m && /^[[:space:]]+\*/ { if ($2 == "monitor") found=1; next }
    m {m=0}
    END {exit !found}'
}

detect_adapters() {
  local route_if dev name phy drv
  route_if=$(ip -o route show default 2>/dev/null | awk '{for(i=1;i<NF;i++) if($i=="dev"){print $(i+1); exit}}')
  # One interface per physical card (phy). Kismet leaves a monitor interface
  # behind (wlan1 -> wlan1mon); handing it both would make two sources fight
  # over one radio. Prefer the normal interface -- Kismet reuses the monitor one.
  declare -A pick=()
  for dev in /sys/class/net/*; do
    name=${dev##*/}
    [ -e "$dev/phy80211" ] || continue
    phy=$(cat "$dev/phy80211/name" 2>/dev/null)
    if [ -z "${pick[$phy]:-}" ] || [ "$(cat "/sys/class/net/${pick[$phy]}/type" 2>/dev/null)" = 803 ]; then
      [ "$(cat "$dev/type" 2>/dev/null)" = 803 ] && [ -n "${pick[$phy]:-}" ] || pick[$phy]=$name
    fi
  done
  for phy in $(printf '%s\n' "${!pick[@]}" | sort); do
    name=${pick[$phy]}
    if excluded "$name"; then echo "    - $name: excluded in launcher" >&2; continue; fi
    if [ "$name" = "$route_if" ]; then echo "    - $name: skipped (your internet connection)" >&2; continue; fi
    if [ "$name" = "$AP_IFACE" ]; then echo "    - $name: skipped (reserved for the field hotspot)" >&2; continue; fi
    drv=$(driver_of "$name")
    if excluded_driver "$drv"; then echo "    - $name: skipped (driver $drv unreliable for capture)" >&2; continue; fi
    if ! monitor_capable "$phy"; then echo "    - $name: skipped (no monitor mode)" >&2; continue; fi
    echo "    + $name: WiFi" >&2
    printf '%s\n' "$name"
  done
  for dev in /sys/class/bluetooth/hci*; do
    [ -e "$dev" ] || continue
    name=${dev##*/}
    case "$name" in *:*) continue ;; esac   # hci0:1 etc. are connections, not adapters
    if excluded "$name"; then echo "    - $name: excluded in launcher" >&2; continue; fi
    echo "    + $name: Bluetooth" >&2
    printf '%s\n' "$name"
  done
}

disp_pid=""
cleanup() {
  # Restore normal wifi on wlan0 (no-op unless our hotspot is actually up).
  "$PROJECT/bin/wifi-ap.sh" down 2>/dev/null || true
  [ -n "$disp_pid" ] && kill "$disp_pid" 2>/dev/null
}
trap cleanup EXIT

# 1) Start the display server unless it's already answering.
if ! curl -s -m1 "$URL/api/stats" >/dev/null 2>&1; then
  echo "[*] Starting wardrive display on $URL ..."
  LISTEN_PORT="$PORT" python3 "$PROJECT/server.py" &
  disp_pid=$!
else
  echo "[*] Display already running on $URL"
fi

# 1b) Field hotspot is NOT started automatically. Turn it on from the dashboard's
#     "📶 AP" button when you want a phone to reach the display while driving, and
#     pick which adapter hosts it from the dropdown beside that button (persists to
#     config.ini's [ap] iface). cleanup() still tears it down when this window
#     closes, in case it was left running.

# 2) Open the dashboard in the browser once it responds.
(
  for _ in $(seq 1 25); do
    curl -s -m1 "$URL" >/dev/null 2>&1 && break
    sleep 0.3
  done
  xdg-open "$URL" >/dev/null 2>&1
) &

# 3) Start Kismet as the current user (no sudo).
#    Requires caps on the capture helper -- one time:
#      sudo setcap cap_net_admin,cap_net_raw+eip /usr/bin/kismet_cap_linux_wifi
#    Logs are then owned by you and freely deletable.
if pgrep -x kismet >/dev/null 2>&1; then
  echo "[*] Kismet is already running -- leaving it as is."
  echo "[*] Dashboard is open. Close this window to stop the display."
  wait "$disp_pid" 2>/dev/null
else
  WARDIR="$HOME/WARDRIVES"
  mkdir -p "$WARDIR"
  cd "$WARDIR" || true          # Kismet writes its logs into the cwd
  # Clear a stale interface lock left by a crashed user run. A root-owned lock
  # from a past `sudo kismet` can't be removed here -- run once, by hand:
  #   sudo rm /tmp/.kismet_cap_linux_wifi_interface_lock
  rm -f /tmp/.kismet_cap_linux_wifi_interface_lock 2>/dev/null || true
  # Remove near-empty logs (< 500 bytes: header + at most one row) from aborted runs.
  echo "[*] Deleting near-empty logs (under 500 bytes) in $WARDIR ..."
  python3 "$PROJECT/bin/clean-logs.py" "$WARDIR" --max-bytes 500
  echo "[*] Looking for capture adapters ..."
  KISMET_ARGS=(--wardrive)
  while IFS= read -r a; do KISMET_ARGS+=(-c "$a"); done < <(detect_adapters)
  if [ ${#KISMET_ARGS[@]} -eq 1 ]; then
    echo "[!] No usable adapters plugged in. Kismet will start anyway; plug one in"
    echo "    and switch it on from the dashboard's Adapters strip."
  fi
  echo "[*] Starting Kismet as $USER (logs -> $WARDIR): kismet ${KISMET_ARGS[*]}"
  # Supervise Kismet. Kismet 2026.10 has a datasource-teardown bug: when any
  # capture helper dies ("Remote side closed read pipe") its dead-IPC reaper can
  # segfault and crash the whole process. Until that's fixed upstream, relaunch
  # on a crash (signal death, exit code >= 128) so the wardrive keeps capturing.
  # A clean exit or Ctrl-C (handled via the flag below) stops for good.
  kismet_stop=0
  trap 'kismet_stop=1' INT TERM
  while true; do
    kismet "${KISMET_ARGS[@]}"
    rc=$?
    if [ "$kismet_stop" -eq 1 ] || [ "$rc" -lt 128 ]; then
      break                                    # user quit / Kismet chose to exit
    fi
    echo "[!] Kismet crashed (signal $((rc - 128))). Restarting in 3s -- Ctrl-C to stop." >&2
    sleep 3
  done
  trap - INT TERM
fi
