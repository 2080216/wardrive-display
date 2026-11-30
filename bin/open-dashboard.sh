#!/usr/bin/env bash
# Open the dashboard in its own app window (no tabs, no address bar) instead
# of a browser tab. Uses the first Chromium-family browser it finds, with
# `--app=` and a separate profile, so the window has its own taskbar entry
# and remembers its size, and closing it doesn't touch your normal browser.
# Falls back to a normal tab (xdg-open) if none is installed.
#
#   WARDRIVE_BROWSER=/path/to/browser   use this browser (Chromium-family)
#   WARDRIVE_APP=0                      always open a normal browser tab
#
# Usage: open-dashboard.sh [URL]   (default http://localhost:${LISTEN_PORT:-8008})
URL="${1:-http://localhost:${LISTEN_PORT:-8008}}"
PROFILE="${XDG_DATA_HOME:-$HOME/.local/share}/wardrive-display/app-window"

# WSL2: open in Windows (Edge app window if present, else the default browser).
if grep -qi microsoft /proc/version 2>/dev/null; then
  EDGE="/mnt/c/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"
  if [ "${WARDRIVE_APP:-1}" != "0" ] && [ -x "$EDGE" ]; then
    cd /mnt/c && exec "$EDGE" --app="$URL" --window-size=1280,860 >/dev/null 2>&1
  fi
  cd /mnt/c && exec explorer.exe "$URL" >/dev/null 2>&1
fi

if [ "${WARDRIVE_APP:-1}" != "0" ]; then
  for b in "${WARDRIVE_BROWSER:-}" chromium chromium-browser google-chrome google-chrome-stable \
           brave-browser brave microsoft-edge microsoft-edge-stable vivaldi vivaldi-stable; do
    [ -n "$b" ] && command -v "$b" >/dev/null 2>&1 || continue
    mkdir -p "$PROFILE"
    exec "$b" --app="$URL" --class=WardriveDisplay --user-data-dir="$PROFILE" \
         --no-first-run --no-default-browser-check --window-size=1280,860 >/dev/null 2>&1
  done
  # Flatpak Chromium / Chrome / Brave
  if command -v flatpak >/dev/null 2>&1; then
    for id in org.chromium.Chromium com.google.Chrome com.brave.Browser; do
      flatpak info "$id" >/dev/null 2>&1 || continue
      exec flatpak run "$id" --app="$URL" --class=WardriveDisplay --no-first-run \
           --no-default-browser-check --window-size=1280,860 >/dev/null 2>&1
    done
  fi
  echo "[*] No Chromium-family browser found -- opening a normal tab instead." >&2
  echo "    (Install chromium for the app window, or set WARDRIVE_BROWSER.)" >&2
fi
exec xdg-open "$URL" >/dev/null 2>&1
