#!/usr/bin/env bash
# Wardrive field hotspot: turn wlan0 into a WPA2 access point *only when it is
# not already attached to a WiFi network*, so a phone can reach the dashboard
# while you drive. Uses NetworkManager in "shared" mode -- it runs a dnsmasq
# DHCP server for the hotspot clients (works with no internet at all) and, if
# the laptop happens to have another uplink (ethernet / USB tether), NATs that
# out to the clients too.
#
# The hotspot name + password come from the [ap] section of config.ini (which
# is git-ignored), so no secrets live in the repo. See config.example.ini.
#
#   wifi-ap.sh auto     bring the hotspot up IFF wlan0 has no network (launcher)
#   wifi-ap.sh up       force the hotspot up now
#   wifi-ap.sh down     stop the hotspot, let NM reconnect to known networks
#   wifi-ap.sh status   show wlan0's NetworkManager state
#
# NOTE: wlan0 is the laptop's own internet. `auto` deliberately never touches it
# while it is connected -- it only claims the radio when it is otherwise idle.
set -u

AP_IF="wlan0"
AP_CON="wardrive-ap"
PROJECT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CFG="$PROJECT/config.ini"

log() { echo "[ap] $*" >&2; }

# --- read one key from an [ini] section, comments and whitespace stripped -----
ini_get() {  # $1 = section, $2 = key
  awk -v s="[$1]" -v k="$2" '
    $0==s {inside=1; next}
    /^[[:space:]]*\[/ {inside=0}
    inside {
      line=$0; sub(/[#;].*/,"",line)
      n=index(line,"="); if(!n) next
      key=substr(line,1,n-1); val=substr(line,n+1)
      gsub(/^[ \t]+|[ \t]+$/,"",key); gsub(/^[ \t]+|[ \t]+$/,"",val)
      if(key==k){print val; exit}
    }' "$CFG" 2>/dev/null
}

SSID="$(ini_get ap ssid)";         SSID="${SSID:-Wardrive}"
PASS="$(ini_get ap password)"
BAND="$(ini_get ap band)";          BAND="${BAND:-bg}"     # bg = 2.4GHz (brcmfmac safe)
CHAN="$(ini_get ap channel)";       CHAN="${CHAN:-6}"

# Is wlan0 currently associated to a *real* network (i.e. not idle, not our AP)?
on_network() {
  local con
  con=$(nmcli -t -f GENERAL.CONNECTION device show "$AP_IF" 2>/dev/null | cut -d: -f2-)
  [ -n "$con" ] && [ "$con" != "--" ] && [ "$con" != "$AP_CON" ]
}

# Create / refresh the NetworkManager AP profile from config.ini.
ensure_profile() {
  if nmcli -t -f NAME connection show 2>/dev/null | grep -qx "$AP_CON"; then
    nmcli connection modify "$AP_CON" \
      802-11-wireless.ssid "$SSID" \
      802-11-wireless.band "$BAND" 802-11-wireless.channel "$CHAN" \
      wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$PASS" >/dev/null || return 1
  else
    nmcli connection add type wifi ifname "$AP_IF" con-name "$AP_CON" \
      autoconnect no ssid "$SSID" >/dev/null || return 1
    nmcli connection modify "$AP_CON" \
      802-11-wireless.mode ap \
      802-11-wireless.band "$BAND" 802-11-wireless.channel "$CHAN" \
      ipv4.method shared ipv6.method ignore \
      wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$PASS" >/dev/null || return 1
  fi
}

up() {
  if [ -z "$PASS" ] || [ "${#PASS}" -lt 8 ]; then
    log "no usable [ap] password in config.ini (WPA2 needs >= 8 chars). Not starting hotspot."
    return 1
  fi
  ensure_profile || { log "could not create the '$AP_CON' NM profile."; return 1; }
  log "starting hotspot '$SSID' on $AP_IF (band $BAND ch $CHAN) ..."
  if nmcli connection up "$AP_CON" >/dev/null 2>&1; then
    local ip port
    ip=$(nmcli -t -f IP4.ADDRESS device show "$AP_IF" 2>/dev/null | head -1 | cut -d: -f2- | cut -d/ -f1)
    port="${LISTEN_PORT:-8008}"
    log "hotspot up. Join '$SSID', then open  http://${ip:-10.42.0.1}:${port}"
  else
    log "failed to bring up hotspot. Try:  nmcli connection up $AP_CON"
    log "(if it asks for a password, NetworkManager/polkit is blocking it -- see config.example.ini)"
    return 1
  fi
}

down() {
  if nmcli -t -f NAME connection show --active 2>/dev/null | grep -qx "$AP_CON"; then
    log "stopping hotspot, restoring normal wifi on $AP_IF ..."
    nmcli connection down "$AP_CON" >/dev/null 2>&1
    nmcli device connect "$AP_IF"  >/dev/null 2>&1 || true   # nudge reconnect
  fi
}

auto() {
  if on_network; then
    local con; con=$(nmcli -t -f GENERAL.CONNECTION device show "$AP_IF" 2>/dev/null | cut -d: -f2-)
    log "$AP_IF is on '$con' -- keeping your internet, no hotspot."
  else
    log "$AP_IF is not attached to a network -- bringing up the hotspot."
    up
  fi
}

case "${1:-auto}" in
  auto)   auto ;;
  up)     up ;;
  down)   down ;;
  status) nmcli device show "$AP_IF" 2>/dev/null | sed -n '1,10p' ;;
  *) echo "usage: ${0##*/} {auto|up|down|status}" >&2; exit 2 ;;
esac
