# Wardrive Display

A live count display for wardriving. It reads your running **Kismet** instance
and shows, in a browser dashboard:

- **WiFi found** — live 802.11 device count
- **Bluetooth found** — BLE + classic BT
- **Miles driven** — accumulated from the GPS track
- **GPS** — live fix status (2D/3D) and current coordinates

Pure Python standard library — nothing to `pip install`.

## Why it's a local app

A dashboard hosted on the web can't read `localhost:2501`, so this runs as a
tiny local server next to Kismet and serves the page to your own browser.

## Setup

1. **Give Kismet a login.** The first time you run Kismet, open its web UI
   (http://localhost:2501) and set a username/password. That writes
   `~/.kismet/kismet_httpd.conf`.

2. **Tell this app the login.** Either:
   ```bash
   cp config.example.ini config.ini     # then edit kismet_user / kismet_pass
   ```
   or export them:
   ```bash
   export KISMET_USER=youruser KISMET_PASS=yourpass
   ```

## Run

Start Kismet and your wardrive as usual, then:

```bash
python3 server.py
```

Open **http://localhost:8008**. The tiles update once a second. Use
**Reset miles** to zero the odometer for a new drive (the total is also saved
to `state.json` so it survives a restart mid-drive).

## One-click desktop launcher

`bin/start-wardrive.sh` starts the display, opens the dashboard in your browser,
and launches Kismet in wardrive mode with **whatever adapters are plugged in**:
every WiFi card that supports monitor mode and every Bluetooth adapter (`hciN`).
It skips the WiFi interface carrying your internet connection and cards without
monitor mode, and prints what it picked. To leave an adapter out, add it to
`EXCLUDE=(...)` near the top of the script. If nothing usable is plugged in,
Kismet still starts and you can switch adapters on later from the dashboard.

Install the KDE icon (app menu + desktop):

```bash
chmod +x bin/start-wardrive.sh
install -m0755 bin/wardrive.desktop ~/.local/share/applications/wardrive.desktop
install -m0755 bin/wardrive.desktop ~/Desktop/wardrive.desktop
```

Click **Wardrive**; a konsole opens, asks for your password once (for Kismet),
and the dashboard appears. Closing the window stops the display.

To skip the password prompt entirely, give Kismet's capture helper the needed
capabilities once (you're already in the `kismet` group):

```bash
sudo setcap cap_net_admin,cap_net_raw+eip /usr/bin/kismet_cap_linux_wifi
```

Then drop the `sudo` from `KISMET_ARGS`'s `kismet` call in the script.

## Running Kismet as your user (recommended)

Running Kismet un-privileged means its logs are owned by you (deletable) and
there's no sudo prompt. Two one-time steps:

1. **Capabilities on the capture helper(s)** so a non-root user can capture:
   ```bash
   sudo setcap cap_net_admin,cap_net_raw+eip /usr/bin/kismet_cap_linux_wifi
   # for Bluetooth capture too:
   sudo setcap cap_net_admin,cap_net_raw+eip /usr/bin/kismet_cap_linux_bluetooth
   ```
   Your user must be in the `kismet` group (`id -nG | grep kismet`); log out/in
   if you were just added.

2. **A user-side API login** (Kismet-as-user reads `~/.kismet/`):
   ```bash
   printf 'httpd_username=admin\nhttpd_password=admin\n' > ~/.kismet/kismet_httpd.conf
   chmod 600 ~/.kismet/kismet_httpd.conf
   ```

The launcher then runs plain `kismet` (no sudo), and **Stop** kills it with a
plain `pkill` — no sudoers rule required.

## Letting Stop kill a root-run Kismet

If instead you run Kismet as root (`sudo kismet`), the **Stop** button needs one
narrow passwordless-sudo rule (only `pkill -x kismet`, nothing else):

```bash
sudo install -m0440 deploy/wardrive-kismet.sudoers /etc/sudoers.d/wardrive-kismet
sudo visudo -c   # verify
```

Stop falls back to this automatically; without it, it reports
*"Kismet NOT killed (no sudo rule)"*. Not needed when Kismet runs as your user.

## Route map

Click the **Miles Driven** tile for a map of the drive (OpenStreetMap, shown
dark to match the dashboard): your route as a green line, a pulsing dot where
you are now, and dots for the WiFi networks (blue; red = open) and Bluetooth
devices (orange) Kismet has located. **Follow me** keeps the map centred on
you (dragging the map turns it off); **Fit route** zooms to the whole drive;
the WiFi / Bluetooth chips show or hide those layers. Click a dot for its
name and MAC.

The route is recorded alongside the odometer (a point every ~10 m, with gaps
where the GPS dropped out or you paused), saved to `track.json`, and cleared by
**Reset miles**.

### Offline map

The map library is bundled in `vendor/leaflet/` (Leaflet 1.9.4), and the
map images go through the dashboard, which saves a copy of each one in
`tile-cache/`. Anywhere you've viewed the map while online then shows with
no internet. Look over the area at home before a drive and the map works
on the road. Areas you haven't viewed stay blank until you're online.

- Saved images are re-checked after 30 days when online. Offline, the saved
  copy is used however old it is.
- The folder is capped at 500 MB (`TILE_CACHE_MB`). Past that, the least
  recently viewed images are deleted.
- The map header shows how much is saved and says **offline** when the map
  server can't be reached. **Clear saved map** deletes it all (from this
  laptop only).
- Only images the map actually displays are downloaded, at most 2 at a time.
  OpenStreetMap's [tile policy](https://operations.osmfoundation.org/policies/tiles/)
  forbids bulk pre-downloading, so there's no "download a region" button.

## WiFi network list

Click the **WiFi Networks** tile to list every access point Kismet has seen
this session: network name (or "hidden network"), BSSID, maker, security
(Open / WEP / WPA / WPA2 / WPA3, "Ent" for enterprise, plus "WPS on"),
channel and band, connected clients, signal, and first/last seen. Filter to
Named, Hidden, Open, WPA3, 2.4 / 5 / 6 GHz or **Nearby now**; sort by last
seen, signal, name, clients, channel or first seen.

## All devices

Click **Total devices** (bottom left) for one combined list of everything
behind that number: WiFi networks, Bluetooth devices, and devices from any
other radio Kismet is capturing (SDR sensors, ADS-B, ...). Each row has a type
badge; filter to WiFi, Bluetooth, Other radios, Named or Nearby now, and sort
by last seen, signal, name, type or first seen.

## Bluetooth device list

Click the **Bluetooth Found** tile to open a list of every Bluetooth / BLE
device Kismet has seen this session: name (or "no name"), MAC, maker, type
(BLE, Classic, or **Tracker** for things like AirTags and Tiles), current
signal, and first/last seen. Search by name, MAC or maker; filter to Named,
Trackers, BLE, Classic or **Nearby now** (heard in the last 30 s); sort by last
seen, signal, name, first seen or packets. It refreshes every 5 seconds while
open.

## GPS satellites

The GPS tile shows how many satellites are **locked** (used in the fix) out of
how many are **seen**, a per-constellation count (GPS, GLONASS, Galileo,
BeiDou, SBAS...), and a bar per satellite: height = signal strength (dB-Hz),
green = locked, grey = seen but not used. Hover a bar for its elevation. This
comes straight from gpsd (Kismet only passes on the position), so it works
with any receiver gpsd supports.

Click the GPS tile for the full details: a **sky plot** (where each satellite
is overhead, green = locked, dot size = signal), position with an
OpenStreetMap link, altitude, speed, heading, estimated accuracy (± ft),
HDOP/PDOP with a plain-English rating, GPS time, the receiver gpsd is using,
and a table of every satellite's signal, elevation, azimuth and status.

## Adapters strip

The top of the dashboard lists every capture adapter: **WiFi** cards, **Bluetooth**
(`hciN`) and **SDR** dongles (RTL-SDR, HackRF, Airspy, ...). Each shows whether
it's capturing (with a packet count), off, or in error, and flags problems such
as a WiFi card with no monitor mode or a source that's no longer plugged in.

The switch turns an adapter on or off **in the running Kismet** (it adds the
adapter as a capture source, or closes it). This lasts until Kismet stops; on
the next launch the launcher picks adapters again from what's plugged in. With Kismet
off, the strip still lists the hardware but the switches are disabled. Like the
account form, the switches only work from this computer.

## Automatic cleanup of empty logs

Each launch deletes WiGLE logs **under 500 bytes** from `~/WARDRIVES`
(subfolders included) before Kismet starts. Kismet's two header lines alone
are ~305 bytes and each row ~124, so these are logs with no data or a single
network, left by runs that were stopped right away. Anything written in the last 10 minutes
is never touched, and each deletion is printed in the launcher window.
Preview without deleting:

```bash
python3 bin/clean-logs.py --dry-run          # options: --max-bytes 500 --min-age 10
```

## Viewing from another device (phone, tablet)

The display listens on the whole network, so another device on the same WiFi
can open `http://<laptop-ip>:8008`. If the
laptop runs a firewall, allow the port from your local network once, e.g.:

```bash
# any private network: home WiFi, phone hotspots (192.168.x.x, 10.x.x.x, 172.16-31.x.x)
for net in 192.168.0.0/16 10.0.0.0/8 172.16.0.0/12; do
  sudo ufw allow from $net to any port 8008 proto tcp comment 'wardrive display'
done
```

The dashboard header shows the address to use ("Other devices: ...:8008"),
updated when the laptop joins a different network.

Other devices can watch everything and open every list, map and window, but
**Pause**, **Stop**, the adapter switches and the Rankings account form only
work on the laptop itself (they show as disabled elsewhere).

## Rankings panel (WiGLE, WDGWars, Wardrift)

The **Rankings** button (next to Reset miles) opens a pop-up showing where you stand on each site:
your rank (all-time plus month/week/today where the site has them), your
totals, and the players just above and below you. Each site is optional.

**Click a site's name** to set it up: a form asks for the API key (or login),
checks it against the site, and saves it to `config.ini` only if it works. Once
set up, clicking the name opens a menu: **Open my profile**, **Edit account…**
(leave a secret blank to keep the saved one) or **Remove account**. The form
only works from this computer, and keys are never sent back to the page.

You can also edit `config.ini` by hand (restart the display afterwards):

```ini
[wigle]          # wigle.net/account -> "Show my token" (API Name + Token, not your login)
api_name  = AID...
api_token = ...

[wdgwars]        # wdgwars.pl/profile -> API Keys
api_key = ...

[wardrift]       # your wardrift.net login; only the session token is kept, in memory
username = ...
password = ...

[rankings]
refresh_seconds = 1800   # minimum 300
```

(Or use env vars: `WIGLE_API_NAME`, `WIGLE_API_TOKEN`, `WDGWARS_API_KEY`,
`WARDRIFT_USERNAME`, `WARDRIFT_PASSWORD`.)
Standings refresh in the background every 30 minutes by default; **Refresh**
fetches now (at most once a minute). WiGLE ranks leave out WiGLE's
"anonymous" bucket, so they match the website.

## Config (env var or `[kismet]` in config.ini)

| Setting        | Default                  | Meaning                         |
|----------------|--------------------------|---------------------------------|
| `KISMET_URL`   | `http://localhost:2501`  | Kismet REST API base            |
| `KISMET_USER`  | *(empty)*                | Kismet httpd username           |
| `KISMET_PASS`  | *(empty)*                | Kismet httpd password           |
| `LISTEN_PORT`  | `8008`                   | Port this dashboard listens on  |
| `POLL_SECONDS` | `1.0`                    | How often to poll Kismet        |
| `GPSD_HOST`    | `localhost`              | gpsd for the satellite view     |
| `GPSD_PORT`    | `2947`                   |                                 |
| `TILE_CACHE`   | `tile-cache/` (in project) | Folder for the saved offline map |
| `TILE_CACHE_MB`| `500`                    | Size cap for the saved map      |

## Notes

- **Miles** are estimated by summing GPS movement between polls, filtering out
  jitter (<2 m) and glitch jumps. It's an odometer estimate, not survey-grade.
- If the dashboard says *"Kismet auth failed"*, your user/pass is wrong or unset.
  *"Kismet not reachable"* means Kismet isn't running yet.
- Counts are Kismet's **live session** totals, matching what it's logging to the
  WiGLE CSV.
