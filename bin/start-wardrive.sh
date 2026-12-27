#!/usr/bin/env bash
# One-click wardrive: start the live display, open the dashboard, and run Kismet
# once Start is pressed there (or at once with [capture] autostart = true).
#
# Launched by the "Wardrive" desktop icon (in a konsole window) so the sudo
# password prompt and Kismet console are visible. Closing the window stops the
# display and Kismet; stopping from the dashboard closes the window.
set -u

PROJECT="$HOME/Projects/wardrive-display"
PORT="${LISTEN_PORT:-8008}"
URL="http://localhost:$PORT"

# Capture adapters are picked by bin/kismet-supervise.py (see config.ini
# [capture] for exclusions); more can be switched on from the dashboard's
# Adapters strip.

# Browser profile the dashboard app window runs in (same path as open-dashboard.sh).
APP_PROFILE="${XDG_DATA_HOME:-$HOME/.local/share}/wardrive-display/app-window"

disp_pid=""
start_dir=""      # holds the file that the Start button makes
problem=""
cleanup() {
  # Restore normal wifi on wlan0 (no-op unless our hotspot is actually up).
  "$PROJECT/bin/wifi-ap.sh" down 2>/dev/null || true
  [ -n "$disp_pid" ] && kill "$disp_pid" 2>/dev/null
  [ -n "$start_dir" ] && rm -rf -- "$start_dir"
  # Close the dashboard's windows (the app window and any Foxhunt window it
  # opened). They run in their own browser profile, so this never touches your
  # normal browser. Only the launcher that started the display does this, so a
  # second launch that finds everything already running doesn't close the
  # first one's windows. Set WARDRIVE_KEEP_WINDOW=1 to leave them open.
  if [ -n "$disp_pid" ] && [ "${WARDRIVE_KEEP_WINDOW:-0}" != "1" ]; then
    pkill -f -- "--user-data-dir=$APP_PROFILE" 2>/dev/null || true
  fi
  # The konsole window closes by itself after a normal stop. If Kismet reported
  # an error, keep it open so the reason can be read.
  if [ -n "$problem" ] && [ -t 0 ] && [ -n "${KONSOLE_VERSION:-}" ]; then
    echo
    read -rp "[!] $problem Press Enter to close." || true
  fi
}
trap cleanup EXIT

# 1) Start the display server unless it's already answering.
waiting=""
if ! stats=$(curl -s -m3 "$URL/api/stats" 2>/dev/null); then
  echo "[*] Starting wardrive display on $URL ..."
  start_dir=$(mktemp -d) || exit 1
  WARDRIVE_START_FILE="$start_dir/start" LISTEN_PORT="$PORT" python3 "$PROJECT/server.py" &
  disp_pid=$!
else
  echo "[*] Display already running on $URL"
  case "$stats" in *'"scan": "waiting"'*) waiting=1 ;; esac
fi

# 1b) Field hotspot is NOT started automatically. Turn it on from the dashboard's
#     "📶 AP" button when you want a phone to reach the display while driving, and
#     pick which adapter hosts it from the dropdown beside that button (persists to
#     config.ini's [ap] iface). cleanup() still tears it down when this window
#     closes, in case it was left running.

# 2) Open the dashboard once it responds -- in its own app window when a
#    Chromium-family browser is installed, else a normal tab (open-dashboard.sh).
(
  for _ in $(seq 1 25); do
    curl -s -m1 "$URL" >/dev/null 2>&1 && break
    sleep 0.3
  done
  "$PROJECT/bin/open-dashboard.sh" "$URL"
) &

# 3) Start Kismet as the current user (no sudo).
#    Requires caps on the capture helper -- one time:
#      sudo setcap cap_net_admin,cap_net_raw+eip /usr/bin/kismet_cap_linux_wifi
#    Logs are then owned by you and freely deletable.
if pgrep -x kismet >/dev/null 2>&1; then
  echo "[*] Kismet is already running -- leaving it as is."
  echo "[*] Dashboard is open. Close this window to stop the display."
  wait "$disp_pid" 2>/dev/null
elif [ -n "$waiting" ]; then
  echo "[*] The Wardrive that's already open is waiting for its Start button."
  wait          # for the dashboard window opened above
else
  WARDIR="$HOME/WARDRIVES"
  mkdir -p "$WARDIR"
  cd "$WARDIR" || true          # Kismet writes its logs into the cwd
  # Clear a stale interface lock left by a crashed user run. A root-owned lock
  # from a past `sudo kismet` can't be removed here -- run once, by hand:
  #   sudo rm /tmp/.kismet_cap_linux_wifi_interface_lock
  rm -f /tmp/.kismet_cap_linux_wifi_interface_lock 2>/dev/null || true
  # Remove small drives (config.ini [capture] delete_under_kb, 200 by default) and near-empty logs.
  echo "[*] Deleting small wardrives in $WARDIR ..."
  python3 "$PROJECT/bin/clean-logs.py" "$WARDIR" --max-bytes 500
  # Nothing scans until Start is pressed, so logs can be uploaded in peace.
  if [ -n "$start_dir" ]; then
    echo "[*] Not scanning yet. Press Start on the dashboard to begin a drive."
    until [ -e "$start_dir/start" ]; do
      kill -0 "$disp_pid" 2>/dev/null || exit 0     # Stop was pressed instead
      sleep 0.5
    done
  fi
  # WSL2: pull bound USB adapters over from Windows (no-op elsewhere).
  "$PROJECT/bin/wsl-usb-attach.sh"
  # Kismet runs under bin/kismet-supervise.py, which re-picks adapters at every
  # (re)start by stable id (WiFi MAC / Bluetooth USB port), hot-adds adapters
  # plugged in or recovered mid-drive, and after a Kismet crash quarantines the
  # adapter whose capture helper died, then restarts on the rest. Kismet's
  # console also goes to $WARDIR/kismet-console.log. Adapter exclusions live in
  # config.ini [capture]; see config.example.ini.
  echo "[*] Starting supervised Kismet as $USER (logs -> $WARDIR)"
  trap ':' INT TERM  # Ctrl-C goes to the supervisor + Kismet; this script just waits
  python3 "$PROJECT/bin/kismet-supervise.py"
  rc=$?
  [ "$rc" -eq 0 ] || problem="Kismet ended with an error (code $rc)."
  trap - INT TERM
fi
