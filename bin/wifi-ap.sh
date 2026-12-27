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

AP_CON="wardrive-ap"
PATH="$PATH:/usr/sbin:/sbin"      # iw lives there on Debian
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

# AP radio. Default wlan0, but the laptop's built-in Broadcom (brcmfmac) chip,
# while it reports AP support, does NOT pass client data in AP mode -- phones
# associate but never get a DHCP lease. Point [ap] iface at a USB adapter whose
# driver does softAP properly (MediaTek mt7921u, Realtek rtw88, etc.) instead.
# AP_IFACE in the environment (set by the dashboard when you pick a radio) wins
# over config.ini, so a selection takes effect without a reparse race.
AP_IF="${AP_IFACE:-$(ini_get ap iface)}"; AP_IF="${AP_IF:-wlan0}"
SSID="$(ini_get ap ssid)";          SSID="${SSID:-Wardrive}"
PASS="$(ini_get ap password)"
BAND="$(ini_get ap band)";          BAND="${BAND:-bg}"     # bg = 2.4GHz
CHAN="$(ini_get ap channel)";       CHAN="${CHAN:-6}"

# Is wlan0 currently associated to a *real* network (i.e. not idle, not our AP)?
on_network() {
  local con
  con=$(nmcli -t -f GENERAL.CONNECTION device show "$AP_IF" 2>/dev/null | cut -d: -f2-)
  [ -n "$con" ] && [ "$con" != "--" ] && [ "$con" != "$AP_CON" ]
}

# Create / refresh the NetworkManager AP profile from config.ini. Forces plain
# WPA2-PSK (RSN/CCMP) with PMF disabled: NM otherwise also advertises
# WPA-PSK-SHA256, which brcmfmac's AP and some phones choke on, so the client
# fails to associate.
ensure_profile() {
  if ! nmcli -t -f NAME connection show 2>/dev/null | grep -qx "$AP_CON"; then
    nmcli connection add type wifi ifname "$AP_IF" con-name "$AP_CON" \
      autoconnect no ssid "$SSID" >/dev/null || return 1
  fi
  nmcli connection modify "$AP_CON" \
    connection.interface-name "$AP_IF" connection.autoconnect no \
    802-11-wireless.mode ap 802-11-wireless.ssid "$SSID" \
    802-11-wireless.band "$BAND" 802-11-wireless.channel "$CHAN" \
    ipv4.method shared ipv6.method ignore \
    wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$PASS" \
    wifi-sec.proto rsn wifi-sec.pairwise ccmp wifi-sec.group ccmp wifi-sec.pmf 1 \
    >/dev/null || return 1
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

ap_active() { nmcli -t -f NAME connection show --active 2>/dev/null | grep -qx "$AP_CON"; }

# Put the radio back on a known network. Not with `nmcli device connect`: that takes
# the profile used last, which is the hotspot itself, so it came straight back on.
reconnect() {
  nmcli device set "$AP_IF" autoconnect yes >/dev/null 2>&1
  local i ts type auto uuid
  for i in 1 2 3 4 5 6 7 8; do      # NetworkManager usually rejoins by itself
    on_network && return 0
    sleep 1
  done
  while IFS=: read -r ts type auto uuid; do     # most recently used network first
    [ "$type" = 802-11-wireless ] && [ "$auto" = yes ] && [ "$ts" != 0 ] || continue
    [ "$(nmcli -g 802-11-wireless.mode connection show "$uuid" 2>/dev/null)" = ap ] && continue
    nmcli -w 12 connection up "$uuid" ifname "$AP_IF" >/dev/null 2>&1 && return 0
    break
  done < <(nmcli -t -f TIMESTAMP,TYPE,AUTOCONNECT,UUID connection show 2>/dev/null | sort -t: -k1,1nr | grep -v ":no:")
  log "hotspot is off; no known network in range"
}

down() {
  if ap_active; then
    log "stopping hotspot on $AP_IF ..."
    nmcli connection down "$AP_CON" >/dev/null 2>&1
    if ap_active; then log "NetworkManager didn't stop the hotspot."; return 1; fi
    log "hotspot off"
    # Only the built-in rejoins WiFi; a capture adapter goes back to Kismet.
    if [ "$AP_IF" = wlan0 ] && [ "${AP_RECONNECT:-1}" != 0 ]; then reconnect; fi
    return 0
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

# True if phy $1 lists "AP" among its supported interface modes.
ap_capable() {  # $1 = phy name
  iw phy "$1" info 2>/dev/null | awk '
    /Supported interface modes:/ {m=1; next}
    m && /^[[:space:]]+\*/ { if ($2 == "AP") found=1; next }
    m {m=0}
    END {exit !found}'
}

# List radios that can host the hotspot, one per physical card, tab-separated:
#   <iface>\t<driver>\t<free|busy>
# busy = the radio is attached to a real network (its own uplink) and claiming
# it would drop that connection. The dashboard populates its adapter dropdown
# from this. A radio Kismet is capturing on shows as free: when the AP starts,
# the dashboard (server.py ap_set) first releases it from Kismet and hands it
# to NetworkManager, and gives it back to Kismet when the AP stops.
adapters() {
  local dev name phy drv con
  declare -A seen=()
  for dev in /sys/class/net/*; do
    name=${dev##*/}
    [ -e "$dev/phy80211" ] || continue
    case "$name" in *mon) continue ;; esac          # skip Kismet's monitor ifaces
    phy=$(cat "$dev/phy80211/name" 2>/dev/null)
    [ -n "${seen[$phy]:-}" ] && continue
    ap_capable "$phy" || continue
    seen[$phy]=1
    drv=$(basename "$(readlink -f "$dev/device/driver" 2>/dev/null)" 2>/dev/null)
    con=$(nmcli -t -f GENERAL.CONNECTION device show "$name" 2>/dev/null | cut -d: -f2-)
    if [ -n "$con" ] && [ "$con" != "--" ] && [ "$con" != "$AP_CON" ]; then
      printf '%s\t%s\tbusy\n' "$name" "${drv:-?}"
    else
      printf '%s\t%s\tfree\n' "$name" "${drv:-?}"
    fi
  done
}

case "${1:-auto}" in
  auto)     auto ;;
  up)       up ;;
  down)     down ;;
  adapters) adapters ;;
  status)   nmcli device show "$AP_IF" 2>/dev/null | sed -n '1,10p' ;;
  *) echo "usage: ${0##*/} {auto|up|down|adapters|status}" >&2; exit 2 ;;
esac
