#!/usr/bin/env bash
# One-click wardrive: start the live display, open the dashboard, run Kismet.
#
# Launched by the "Wardrive" desktop icon (in a konsole window) so the sudo
# password prompt and Kismet console are visible. Closing the window stops the
# display; Kismet stops when you quit it.
set -u

PROJECT="$HOME/Projects/wardrive-display"
PORT="${LISTEN_PORT:-8008}"
URL="http://localhost:$PORT"

# --- Capture settings: edit to match your adapters ---------------------------
# wlan1/2/3 = WiFi monitor adapters, hci1 = Bluetooth adapter (BLE scanning).
KISMET_ARGS=(--wardrive -c wlan1 -c wlan2 -c wlan3 -c hci1)
# -----------------------------------------------------------------------------

disp_pid=""
cleanup() { [ -n "$disp_pid" ] && kill "$disp_pid" 2>/dev/null; }
trap cleanup EXIT

# 1) Start the display server unless it's already answering.
if ! curl -s -m1 "$URL/api/stats" >/dev/null 2>&1; then
  echo "[*] Starting wardrive display on $URL ..."
  LISTEN_PORT="$PORT" python3 "$PROJECT/server.py" &
  disp_pid=$!
else
  echo "[*] Display already running on $URL"
fi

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
  echo "[*] Starting Kismet as $USER (logs -> $WARDIR) ..."
  kismet "${KISMET_ARGS[@]}"
fi
