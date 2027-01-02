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

3. **Name your WiFi adapters** (optional). `wlan1` and `wlan2` can swap when you
   re-plug or reboot. Plug in your USB adapters and run:
   ```bash
   python3 bin/name-adapters.py
   ```
   It suggests a name for each one (`alfa0`, `panda0`, ...) and saves it by the
   adapter's own MAC, so the name follows the adapter to any port. Re-plug the
   adapters or reboot to switch over. `--list` shows the names, `--set MAC NAME`
   changes one, `--remove NAME` forgets one. Needs systemd, and asks for your
   sudo password. The built-in WiFi keeps its name.

## Run

Start Kismet and your wardrive as usual, then:

```bash
python3 server.py
```

Open **http://localhost:8008**. The tiles update once a second. Use
**Reset miles** to zero the odometer for a new drive (the total is also saved
to `state.json` so it survives a restart mid-drive).

## One-click desktop launcher

`bin/start-wardrive.sh` starts the display and opens the dashboard. **Nothing scans until you press Start**, so you can
open it just to upload finished drives (`autostart = true` under `[capture]` scans right away). Start launches Kismet in wardrive mode under `bin/kismet-supervise.py`, which keeps
capture going on **whatever adapters are plugged in and working**:

- **Opens the dashboard as an app**, in its own window with no tabs or address
  bar, via `bin/open-dashboard.sh`: the first Chromium-family browser it finds
  (Chromium, Chrome, Brave, Edge, Vivaldi, or their Flatpaks) is run with
  `--app=` and a separate profile, so it gets its own taskbar entry and closing
  it doesn't touch your normal browser. With only Firefox installed it falls
  back to a normal tab. `WARDRIVE_BROWSER=/path/to/browser` picks the browser;
  `WARDRIVE_APP=0` forces a tab. The page also ships a web-app manifest, so
  Chrome's **Install** button works from any tab.
- **Picks adapters at every Kismet (re)start**: every WiFi card that supports
  monitor mode and every Bluetooth adapter (`hciN`) except the built-in `wlan0`
  (your internet). Adapters are tracked by stable id (WiFi MAC, Bluetooth USB
  port), so interface names shuffling after a re-plug or reboot don't matter.
- **Lends an adapter to the hotspot.** Tap **📶 AP off** and pick an adapter
  from the menu to start the hotspot on it (tap **AP on** twice to turn it off).
  The adapter scans like the rest until then. When you pick it, the
  dashboard closes its Kismet source, hands it to NetworkManager and starts the
  AP (the supervisor leaves it alone while it's held, `ap-hold.json`). Turning
  the AP off returns it to Kismet scanning straight away. One-time setup: a
  MediaTek mt7921u that has been an AP captures nothing on its old monitor
  interface, so the display deletes it (Kismet then builds a fresh one). That
  needs root, granted narrowly by:
  `sudo install -m0440 deploy/wardrive-iw.sudoers /etc/sudoers.d/wardrive-iw`
  (`bin/name-adapters.py` adds your own adapter names to it; run it again if you
  install this rule afterwards.)
- **Hot-adds** an adapter plugged in (or re-enumerated) mid-drive once it has
  settled for ~20 s.
- **Recovers from Kismet crashes.** Kismet 2026.10 segfaults when a capture
  helper dies. The supervisor reads the console log for the source that errored
  just before the crash, sits that adapter out for 10 min (doubling on repeat
  crashes, max 60), and restarts Kismet on the rest; the adapter rejoins on its
  own afterwards. An adapter that won't start after 3 hot-add attempts is sat
  out too. Quarantine state is in `quarantine.json`.
- The dashboard's WiFi / Bluetooth counts are kept by the display (deduped by
  MAC), so they carry across a Kismet restart instead of dropping to zero.
- **Shows restarts and data gaps.** When Kismet has crashed, the status bar
  shows **⟳ N Kismet restarts · time without data**; click it for each crash
  (signal, which adapter was set aside, when it came back) and each gap. While
  Kismet is down the status reads *Kismet crashed — restarting*. On the route
  map each gap is a dashed red line from the last fix before it to the first
  after; the miles driven across it still count (straight line, so a slight
  under-count on a winding road). The supervisor records its runs in
  `supervise.json`, which the dashboard reads.
- **Names logs after the device.** Every log starts with this machine's name
  (`pi16-20261223-….wiglecsv`), so logs from several devices stay apart in one
  folder. It is the hostname unless you set `device_name` under `[capture]`.
- **Combines split logs.** Every restart opens new log files, so a drive with
  crashes ends as several WigleCSVs. When Kismet stops (Stop button, Ctrl-C,
  closing the window) the supervisor runs `bin/wigle-split.py` over just that
  drive's logs and writes one upload-ready set (25 MB parts) to
  `~/WARDRIVES/merged/<device>-drive-<start time>/`. The original logs are left in
  place. Repeat sightings of a device from the same spot are dropped (hours
  parked would otherwise fill a part with a hundred networks); every network
  is kept. Turn it off with `auto_merge = false` under `[capture]`. If the
  supervisor was killed before it could merge (power loss), run
  `python3 bin/kismet-supervise.py --merge-last`.

Kismet's console, plus `[supervise]` lines for every start, crash, quarantine
and hot-add, is appended to `~/WARDRIVES/kismet-console.log`. To leave adapters
out permanently, list interface names, MACs, USB ports or driver names in
`config.ini`:

```ini
[capture]
exclude = wlan0, rtw88_8822bu, hci_uart_bcm
quarantine_minutes = 10
```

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

## Windows / WSL2 desktop icon

Under WSL2, USB WiFi adapters live on the Windows side and are handed to Linux
with [usbipd-win](https://github.com/dorssel/usbipd-win). WSL drops those
attachments every time it restarts, so the launcher re-attaches them itself
(`bin/wsl-usb-attach.sh`, a no-op on real Linux). It attaches every adapter
that is **bound** (`usbipd list` shows `Shared`) and not attached yet.

One time, in an **admin** Windows prompt, bind each capture adapter:

```
usbipd list
usbipd bind --busid <BUSID>
```

Then, from inside WSL, put the icon on the Windows desktop:

```bash
deploy/install-windows-shortcut.sh
```

Double-clicking **Wardrive** opens Windows Terminal, starts the distro,
attaches the adapters, starts the display, opens the dashboard in your
Windows browser, and runs Kismet. The capture adapters need a WSL kernel that
includes their drivers; the stock Microsoft kernel has no USB WiFi drivers.

## ClockworkPi uConsole and other small screens

The dashboard runs on a uConsole (CM5, 5" 1280×720 screen). Two things make
it work well there:

- **Bigger pop-ups.** On screens 800 px tall or less, the WiFi / Bluetooth
  lists, the GPS details and the network detail window are scaled up 1.45×
  (CSS `zoom`, so text, tables and buttons grow together and still fit the
  screen). Larger screens are unchanged. To adjust, change `--dz` in the
  `@media (max-height:800px)` block at the end of the main `<style>` in
  `index.html`.
- **Symlinked installs.** The launcher scripts expect the repo at
  `~/Projects/wardrive-display`; if you keep it elsewhere and symlink that
  path to it, the bundled map library and app icon are still served (the
  route map used to fail with "map library missing from vendor/leaflet").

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
you. Moving or zooming the map by hand pauses that until 10 seconds after your
last touch; the button counts down, and tapping it goes back at once. Tap it
again to turn following off. **Fit route** zooms to the whole drive;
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

### Network window: monitoring and tools

Click any network in the list (or a WiFi row under **All devices**) to open it:

- **Overview** — everything Kismet knows: signal range, packets (data and
  encrypted), data total, the names it advertises with their security,
  802.11 mode, max rate, beacon rate, country and channel load, and which of
  your radios heard it. **Show on map** marks where its signal peaked;
  **Look up on WiGLE** and **Copy BSSID** are there too.
- **Monitor** — a live signal graph (updated every second, starting with the
  last minute Kismet remembers), 2-minute low / average / high, packets and
  bytes per second, and a **signal finder**: a meter, a closer / further
  trend, and optional beeps that speed up as you get nearer the access point.
- **Lock a radio to its channel** (on Monitor) — makes a Kismet radio stop
  hopping and stay on this network's channel, so it hears far more of its
  traffic. That radio stops wardriving other channels meanwhile, so every
  radio locked from the window goes back to hopping when you close it (or
  press **Back to hopping**). Only from the laptop itself, like the other
  controls.
- **Clients** — devices connected to the network: maker, signal, data, and
  the network name each one last probed for.
- **Channel** — other networks on the same channel (and, on 2.4 GHz, those
  within 4 channels that overlap it), with a congestion rating. Click one to
  open it.

It only listens: nothing is ever sent to the network.

## Authorized engagement (deauth + handshake capture)

**Off by default, and for authorized targets only.** When enabled, the
dashboard can send a bounded burst of 802.11 deauthentication frames to force
**one** client on **one** access point to reconnect, so its WPA handshake can
be captured — the standard move during an authorized penetration test of a
network *you own or are contracted to test*. Running it against networks you
don't have permission for is illegal; this is the one part of the dashboard
that transmits.

How it's kept deliberate:

- **Enabling is a choice.** Nothing appears until you add to `config.ini`:
  ```ini
  [engage]
  enabled = true
  sudo    = true     # aireplay-ng / airodump-ng / iw need root
  dry_run = false    # true = only print the commands, never transmit
  ```
  The **Engagement** button then shows in the header.
- **A pinned target.** You enter the BSSID, channel and the client MAC to
  reconnect. There is no broadcast / "everyone" mode.
- **A logged attestation.** Your name and a written authorization reference
  are appended to `engagements.log` (with the target and a timestamp) *before
  any frame is sent*. If that can't be written, nothing is sent.
- **Bounded, not a flood.** A small, capped number of frames (≤ 10 bursts of
  ≤ 10) nudges a reconnect, then it stops on its own. `engagements.log` and
  the captures are git-ignored.
- **Its own adapter.** Pick a WiFi adapter that Kismet isn't using (turn it
  off in the Adapters strip first); the built-in card is refused. The tool
  puts it in monitor mode on the target's channel, captures with
  `airodump-ng`, and nudges with `aireplay-ng`.
- **Preview first.** The **Preview (dry run)** button shows the exact commands
  without transmitting.

Captures land in `engagements/<time>-<bssid>/capture-01.cap`; a captured
handshake is reported in the window.

## Defensive threat notifications

The dashboard also surfaces **wireless attacks** against the air around you,
from Kismet's built-in intrusion detection (Kismet sees the actual 802.11
frames; the dashboard relays and groups its alerts):

- **Deauth attacks** — deauthenticate / disassociate floods (`DEAUTHFLOOD`),
  broadcast disconnects (`BCASTDISCON`), invalid deauth/disassoc reason codes,
  channel-switch floods and spoofs.
- **Spoofing** — evil-twin / unauthorized beacons (`APSPOOF`), KARMA responders,
  encryption downgrades (`CRYPTODROP`), canary SSIDs, country-code conflicts.
- **Beacon anomalies** — beacon-rate changes, plus a dashboard-side
  **beacon-flood** heuristic that fires when a burst of brand-new access points
  appears in a few seconds (beacon spam from tools like a Pineapple or Flipper).
- **Exploits / floods** — WPS brute force, malformed management frames, nonce
  reuse/downgrade (KRACK-like), and other driver-attack alerts.

A red **🛡 count** appears in the header when attacks are seen — click it for the
**Wireless Threats** window (type, description, source MAC, channel, time;
newest first). New attacks also pop a banner with an urgent chime (shared
🔔/🔕 mute). Red = an active attack, amber = suspicious.

Most detection needs Kismet in monitor mode (which the wardrive launcher sets
up); the quality of the alerts is Kismet's, and a flag still means "look," not
proof.

## Flagged devices & notifications

The dashboard watches what Kismet hears for **surveillance / pentest gear and
trackers** and flags it. Red badges are cameras / pentest hardware, amber are
trackers:

| Category | Looks for |
|---|---|
| **Flock** | Flock Safety ALPR cameras (hardware OUIs + 128-bit service + name) |
| **Axon** | Axon body cameras / Tasers (company 0x034D, member services, `BWCDEVICE`, name) |
| **Pineapple** | WiFi Pineapple and similar pentest / rogue-AP devices (name) |
| **Flipper** | Flipper Zero (company 0x0E29, service 0x3080–0x3083, name) |
| **Meta glasses** | Ray-Ban / Meta smart glasses (Meta/Luxottica/Snap company + service) |
| **Biscuit** | Biscuit Pro / Ultra (name, plus its 128-bit service) |
| **AirTag** | Apple Find My tag **away from its owner or unpaired** (manufacturer data) |
| **SmartTag** | Samsung Galaxy SmartTag (BLE service 0xFD5A) |
| **Tile** | Tile trackers (BLE services 0xFEED / 0xFEEC / 0xFD84) |
| **Ring** | Ring doorbells / cameras (name / vendor) |
| **Motorola** | Motorola radios (vendor — also matches consumer Motorola phones) |

For Bluetooth LE it matches the **service UUIDs, manufacturer company ID and
manufacturer data** Kismet parses — that's how AirTags, SmartTags, Tiles,
Flippers and Meta glasses are told apart from ordinary phones and earbuds (they
rarely carry a name). AirTags are only flagged when **separated from their
owner or unpaired** — the "with owner" beacon that every nearby iPhone sends is
ignored, so you aren't buried in false hits. WiFi and classic devices fall back
to name / vendor / OUI.

Flagged devices get a coloured badge in the Bluetooth, WiFi and All lists, and
a **⚠ Flagged** filter shows only them. When a *new* one is picked up while you
drive, a banner slides in (with a chime for the red ones) and a **⚠ count**
appears in the header — click it to jump to the flagged list. The 🔔/🔕 button
mutes the chime (remembered in the browser).

Detection is **best-effort**: names, MACs and adverts are all spoofable, so a
flag means "worth a look," not proof. Signatures come from Quartermaster's
Recon. Trackers are BLE, so they only appear when Kismet is capturing Bluetooth
LE.

## Device identification (Fing-style)

The WiFi, Bluetooth and All-devices lists (and the Foxhunt) show a **Product**
for each device with an icon (📱 phone, 🎧 earbuds, 📺 TV, 🖨️ printer, 🚗 car,
📶 router, 🎮 console, ⌚ watch, ❤️ fitness, 🔌 smart-home …). Hover it to see
what the guess is based on.

Fing and UniFi identify devices on *your own* network by querying them. A wardrive
only listens, so `devid.py` works from what devices broadcast, most specific first:

1. **Exact model broadcasts:**
   - **WiFi WPS identity**: many routers, extenders, printers and TVs beacon their maker,
     model name and number (e.g. *NETGEAR R7000*, *HP OfficeJet Pro 9015*); clients
     can include it in probes.
   - **Google Fast Pair** model ID (BLE service data `FE2C`, sent while pairable): the
     exact earbuds/speaker, from ~490 known models (unknown IDs are still shown).
   - **Samsung Galaxy Buds** model from Samsung's EasySetup advert.
   - **Microsoft Swift Pair** beacons, which carry the accessory's own display name.
   - **Apple Continuity adverts**: the exact AirPods / Beats model, and iPhone / Mac,
     Apple Watch, Apple TV / HomePod and Find My devices.
2. **Device and network names**: `[TV] Samsung…`, `HP-Print-…`, `DIRECT-…-Roku`,
   `Galaxy Buds…`, `Tesla…`, `Xfinity…`, `ESP_…` and many more.
3. **Classic Bluetooth device class** (phone, laptop, headset, car audio, …), then
   **Bluetooth service IDs and company IDs**, from the official Bluetooth SIG lists
   bundled in `data/` (about 4,000 companies). Fast Pair / Galaxy Buds model IDs
   (`data/ble_models.json`) are community-collected (RogueMaster Flipper firmware tables). Companies that make one kind of thing
   (Bose, Garmin, Tile, Sonos…) map to a category.
4. **The MAC maker** (Kismet's OUI lookup), or a **randomized (private) MAC**: on a
   WiFi client, that's usually a phone.

It's a best guess from spoofable data, and devices with random MACs and no name
often can't be identified.

## Foxhunt (find a transmitter)

The **🦊 Foxhunt** button opens a separate window listing everything heard in the
last minute, **strongest signal first**: WiFi access points and clients, Bluetooth /
BLE devices, drones, and Meshtastic nodes. Each row shows the signal (dBm), a rough
distance in feet, and what it probably is: **cameras** (Hikvision, Dahua, Axis,
Reolink, Wyze, Arlo, Ring, Blink, Eufy, Nest, GoPro…), **Meta / Ray-Ban glasses**,
**trackers** (AirTag, Tile, SmartTag), **Flipper / Flock / Axon** gear, **drones**,
and **phones** (phone-maker BLE adverts and WiFi clients, or a randomized MAC, which
is usually a phone). Filter by kind or *Known*, or search by name/MAC/maker.

Click a row to hunt it. A north-up **radar** puts you at the centre and draws your
walking trail coloured by signal strength (blue = weak, red = strong). The readouts
show:

- **Signal** (median of the last few readings) and **trend**: ▲ warmer / ▼ colder,
  from the last 15 s.
- **Distance (est.)**: log-distance path-loss estimate in feet; hover for the range.
  Walls and bodies move it a lot, so treat it as "about".
- **Direction**: the uConsole's antennas hear all directions equally, so direction
  comes from **walking**. Once you've covered 10–15 m, a plane is fitted to signal
  vs. position, and its slope points toward the source. The red wedge is the
  uncertainty: it narrows as you cover more ground (zig-zag for best results).
  Needs a GPS fix.
- If the target **broadcasts its own position** (a Meshtastic node sharing its
  location, a drone with Remote ID), bearing and distance are exact.

Optional Geiger-style clicks speed up as the signal gets stronger. Only the machine
running the dashboard can choose the target; other viewers get a read-only view.

**Meshtastic.** The Foxhunt reads nodes from the local radio API (it never
transmits): `meshtasticd` on `127.0.0.1:4403` (e.g. the uConsole AIO v2 radio) or a
USB Meshtastic device. Set `[foxhunt] mesh` in `config.ini` (`auto`, `off`,
`tcp:HOST:PORT`, or a serial path; generic CP210x/CH34x boards need the explicit
path). A relayed packet's signal is that of the last hop, so only **directly heard**
packets count while hunting. The radio is only connected while the Foxhunt window is
open; some radios allow one API client at a time, so close other Meshtastic apps if
the mesh shows "reconnecting".

**What it can't see.** Phones' *cellular* signals (LTE/5G are encrypted, scheduled
bursts an RTL-SDR can't decode or attribute to a phone) and *GPS antennas*
(GPS receivers only receive, so there is nothing to detect).

## LoRa / mesh nodes (Cardputer bridge)

This dashboard reads Wi-Fi and Bluetooth from Kismet, which has no idea about
LoRa. If you also run **Quartermaster** on a Cardputer with a LoRa HAT, it can
feed its Meshtastic / MeshCore sightings here.

**On the Cardputer**, run the bridge alongside Quartermaster (it only reads the
mesh journal Quartermaster writes every ~30 s — no changes to Quartermaster):

```bash
python3 tools/lora_bridge.py --logs ~/quartermaster --port 8750
```

**On the laptop**, point this dashboard at it in `config.ini`:

```ini
[lora]
url = http://<cardputer-ip>:8750/lora.json
```

A violet **📡 LoRa** count then shows in the header (dim when the bridge is set
but unreachable) — click it for the **LoRa / Mesh Nodes** window: node name /
ID, network (Meshtastic / MeshCore), role, signal (RSSI + SNR), hop count,
packets heard, and last-heard time. Each node's position is its own reported
GPS if it broadcast one, otherwise where your receiver heard it strongest.
Filter by network, located, or nearby-now.

Freshness is the journal's: live data lags up to ~30 s, which is fine for mesh
nodes that transmit occasionally.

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
Organic Maps link, altitude, speed, heading, estimated accuracy (± ft),
HDOP/PDOP with a plain-English rating, GPS time, the receiver gpsd is using,
and a table of every satellite's signal, elevation, azimuth and status.

## Full screen

Press **F11** for full screen (kiosk launchers start that way). The desktop's
taskbar is hidden then, so the time and, on a machine with a battery, its level
appear at the top of the dashboard and in every pop-up window. Hover over the battery for
the hours left. The time is this browser's; the battery is the computer running
the display. On a Pi with PiPack's battery theme (X1201 board), tap the battery to open
its full-screen battery animation, as the taskbar icon does; **Close** returns to the
dashboard.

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

Each WiFi card also has **2.4 / 5 / 6** buttons for the bands (GHz) it scans, so
with several adapters you can give each its own band. A change applies at once,
without restarting the capture, and is remembered for that card (by MAC, in
`adapter-bands.json`), whatever port or name it comes back with. Bands the card
lacks or its region setting doesn't allow are crossed out, and one band always
stays on. 6 GHz adds up to 59 channels, so a card scanning all three takes much
longer per sweep. Cards you haven't set use `wifi_bands` under `[capture]`.

Under **Hide** are two switches:

- **Band split** — on: each card scans only the bands picked for it (best for
  wardriving). Off (recon): every card scans the same bands, `wifi_bands`, and
  the band buttons are locked; your picks are kept for when it goes back on.
  Applies at once.
- **Auto bands** — when adapters are plugged in or pulled, the display works out
  the best bands for the cards you have: 2.4 GHz (most networks) on the steadiest
  card, 5 GHz next, 6 GHz only once 2.4 and 5 have their own radios (1 card:
  2.4 + 5 · 2: 2.4 / 5 · 3: 2.4 / 5 / 5 + 6 · 4: 2.4 / 2.4 / 5 / 5 + 6 · 5+:
  2.4 ×2, 5 ×2+, 6). Cards keep the band they have when it's a tie. With Auto
  bands on this happens by itself, before Kismet starts or adds a new card and
  live while it runs; with it off, a bar above the adapters offers the plan
  (**Use these** / **Keep mine**), once per change of cards. The plan covers the
  cards Kismet captures on (`[capture] exclude` applies), and turns Band split on.

A stick with both WiFi and Bluetooth is one card, with a switch for each half.
**Tap the top of the card to name the adapter** ("Alfa", "Panda 1"). The buttons in
that window build a name without a keyboard. Names go by the adapter's own MAC
(`adapter-names.json`, git-ignored), so they stay right whatever port or `wlan`
number it gets; copy that file to your other machines to use the same names there.

To make one adapter scan faster than the rest, set `hop_rates` under `[capture]`,
for example `hop_rates = wlan2:8` (channels per second). It goes by interface
name, so it applies to whichever card is `wlan2`. Relaunch to use a new value.

To scan fewer channels, set `channel_set = 28` under `[capture]`: 1, 6 and 11 on
2.4 GHz, and 5 GHz up to channel 165. Each channel comes round sooner, but 2.4 GHz
networks on the channels in between may be missed. The default, `all`, scans every
channel. 6 GHz isn't affected. Relaunch to use a new value.

### LoRa mesh and ADS-B cards (outside Kismet)

Two more cards appear when the hardware is there, and their switches work with
or without Kismet. They're handled by `radios.py`, and the on/off choice is
remembered across restarts (`radios.json`):

- **lora · LoRa · Meshtastic**: a receive-only scan of a local Meshtastic
  radio's API. Every node it has heard joins the **📡 LoRa** list (name, ID,
  signal/SNR, hops). Nodes that broadcast a position show as violet dots on the
  route map (**LoRa** layer). The dashboard only reads the radio's node database
  and the packets it hears. It never asks the radio to send anything, although
  `meshtasticd` keeps sending its own periodic node-info as usual. Source:
  `[radios] lora_source` (`tcp:host:port` or `/dev/ttyACM0`). By default it uses
  mesh-autoswitch's door on `tcp:127.0.0.1:4404` if present, else `meshtasticd`
  on 4403 or a USB Meshtastic radio.
- **adsb · SDR · ADS-B**: starts/stops `readsb` (or `dump1090-fa`) on an RTL-SDR
  with `sudo -n systemctl` and reads its `aircraft.json`. A yellow **✈** count
  appears in the header; click it for the aircraft list (flight, altitude, speed,
  squawk, signal, plus registration / type / operator; filter military or
  emergency squawks). **Click an aircraft** for everything known about it:
  registration, type and airframe, operator (from the callsign), country,
  military/PIA/LADD flags; live position, distance and bearing from you,
  altitudes, vertical rate, speeds (ground/IAS/TAS/Mach), headings, roll;
  autopilot selections (altitude, heading, QNH, modes); wind and temperature
  when the aircraft reports them; signal and accuracy (NIC/NACp/SIL…); this
  session's first/last heard, highest/lowest, closest approach. There's also a
  mini-map with its trail, every raw readsb field, and links to ADS-B Exchange,
  FlightAware, Flightradar24, the FAA registry and photos. The database lookup is
  offline, from tar1090's database (`aircraftdb.py`; set the folder with
  `[radios] aircraft_db`). Aircraft with a position show as
  ✈ icons on the map (**Aircraft** layer). The dashboard's user needs
  passwordless `sudo systemctl` for the unit. Settings: `[radios] adsb_service`,
  `adsb_json`. Only one program can use a dongle, so while this
  card is on, Kismet's own SDR cards for it (`rtladsb-0`, `rtl433-0`) are locked.

**Government and news aircraft.** When one is first heard, a notification scrolls by
with its owner, e.g. "State government aircraft — Iowa State Patrol"; tap it for the
details. The same aircraft notifies again only after half an hour out of range. The
aircraft list marks them and can filter them. Owners come from an offline list of US
aircraft (`data/owner_aircraft.json.gz`) made from the FAA registry: federal, state,
county, city, other local government (tribes, districts, airports), and TV news
helicopters. Schools are left out. An aircraft registered to a holding company or
leased under another name can't be recognised. Choose groups with
`[radios] aircraft_alerts` (e.g. `state, county, city, news`; `off` for none). Refresh
the list with `python3 bin/build-owner-aircraft.py`.

**Saved with the drive.** Kismet's logs hold WiFi and Bluetooth only, so
`radiolog.py` saves these next to them, under the same kind of name:

| File | What's in it |
|---|---|
| `NAME-DATE-TIME.aircraft.json` | Every aircraft heard, with its last known position, in readsb's format |
| `NAME-DATE-TIME.mesh.json` | Mesh nodes heard over the air that reported a position, as WDGWars mesh records |
| `NAME-DATE-TIME.radios.jsonl` | Every sighting, with where you were. The file itself is never uploaded; Wardrift gets the mesh nodes named in it, without where you were |

They're saved every 10 seconds while the cards are on, and each card shows how
many are saved. The mesh file leaves out your own node, nodes that only reached
the radio through the internet (MQTT), and old entries in its saved node list.
List any other nodes you own in `[radios] mesh_exclude`: their position can be
your home. Nodes from the Cardputer LoRa bridge aren't saved.

**uConsole AIO v2:** the SX1262 LoRa radio is shared by Meshtastic, MeshCore and
Reticulum. `mesh-autoswitch` (a local helper on the uConsole, not part of this
repo) hands it to `meshtasticd` when the dashboard connects on port 4404. When
another app (e.g. Mesh-client on MeshCore) takes the radio, the card shows
*radio in use by another mesh app — waiting* and picks back up once that app is
idle. The RTL-SDR is the AIO's built-in dongle (its power rail must be on).

## Automatic cleanup of small wardrives

Each launch deletes drives whose `.wiglecsv` logs come to **under 200 kB** (about
1,600 sightings) from the log folder, before Kismet starts. This is for good. When Kismet
restarted mid-drive and split it into several logs (less than 10 minutes apart), they
count as one drive, so a short piece of a long drive is kept. Pressing Stop ends the drive:
what's recorded after it counts as a new one, even if you start again right away. Logs in subfolders
(`uploaded/`, `merged/`), renamed logs and other file types are left alone. Set
the size with `delete_under_kb` under `[capture]` in `config.ini`; 0 turns it off.

It also deletes any WiGLE log **under 500 bytes** from `~/WARDRIVES`
(subfolders included) before Kismet starts. Kismet's two header lines alone
are ~305 bytes and each row ~124, so these are logs with no data or a single
network, left by runs that were stopped right away. Anything written in the last 10 minutes
is never touched, and each deletion is printed in the launcher window.
Preview without deleting:

```bash
python3 bin/clean-logs.py --dry-run          # options: --drive-kb 200 --max-bytes 500 --min-age 10
```

## Combining & splitting WigleCSV logs for upload

Each wardrive run leaves its own `.wiglecsv` file, and WiGLE caps uploads at
**25 MB** per file. `bin/wigle-split.py` combines any set of WigleCSV files into
one dataset and writes it back out as **25 MB sections**, each a valid
standalone WigleCSV (both WiGLE header lines, then data rows). It's the same
operation either way: a pile of small files becomes **one** combined file (or
several 25 MB parts if the total is bigger). Rows are copied byte-for-byte and
never split across a section; no deduplication (WiGLE dedupes server-side).
Standard library only, and it streams line by line so multi-hundred-MB inputs
use almost no memory.

```bash
# Combine every .wiglecsv in a folder (-> ./wigle-sections-YYYYMMDD/)
python3 bin/wigle-split.py ~/WARDRIVES

# Combine specific files
python3 bin/wigle-split.py drive1.wiglecsv drive2.wiglecsv drive3.wiglecsv

# See the plan without writing anything
python3 bin/wigle-split.py --dry-run ~/WARDRIVES
```

Options: `--max-mb 25` (section cap), `--out DIR` (output folder),
`--name PREFIX` (section filename prefix, default `wardrive`), `--recursive`
(descend into sub-folders), `--dry-run`. Header-only / empty files are skipped
and reported.

### Desktop shortcut (combine by selecting files)

The installed **Wigle Combine + Split** action runs it from your file manager:
select one or more `.wiglecsv` files together, then **Open With → Wigle Combine
+ Split** (or drop the selection onto the Desktop icon). It merges them and
writes the result to a `wigle-sections-<timestamp>/` folder beside the files —
one combined file when it all fits under 25 MB, otherwise 25 MB parts. Select
the files **all at once**; opening them one at a time processes each separately
instead of merging. Install it with:

```bash
# MIME type so the action shows for *.wiglecsv files
install -Dm644 deploy/wiglecsv-mime.xml ~/.local/share/mime/packages/wiglecsv.xml
update-mime-database ~/.local/share/mime

# The desktop action (app menu + Open With) and a Desktop drop target
chmod +x bin/wigle-split-gui.sh
install -Dm755 bin/wigle-split.desktop ~/.local/share/applications/wigle-split.desktop
install -m755  bin/wigle-split.desktop ~/Desktop/wigle-split.desktop
update-desktop-database ~/.local/share/applications
```

The `.desktop` and wrapper use the project's absolute path, so re-run these if
you move the project.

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

## Uploading to WDGWars, WiGLE and Wardrift

The **Upload** button (next to Rankings) has a tab per site. Each lists what
hasn't gone to that site from here yet and sends it when you press **Upload** in
that window, never by itself. It only works from this computer.

| Site | Takes | Needs |
|---|---|---|
| WDGWars | WiFi + Bluetooth, aircraft, mesh | The API key from Rankings |
| WiGLE | WiFi + Bluetooth | The API Name + Token from Rankings |
| Wardrift | WiFi + Bluetooth, mesh | An API key (wardrift.net, Dashboard, API Keys), saved as `[wardrift] api_key`. The Rankings login can't upload |

Once every site with an account on this computer has all of a log, the log moves
to the `uploaded` folder inside your log folder and leaves the list. That happens
right after an upload, or at the next launch for the drive in progress. Only
`.wiglecsv` files move.

Big logs are sent in parts (24 MB for WiGLE, 9.5 MB for Wardrift).

- **WiFi + Bluetooth**: the `.wiglecsv` logs in your log folder (not its
  subfolders). Untick any you don't want to send. A log still being written is
  sent up to now; next time only the rows added since go up.
- **Stop during an upload** cuts it off, so the first tap on Stop then says which
  site is still being sent to; tap again to stop anyway. Closing the launcher
  window doesn't ask.
- **Aircraft** from the `.aircraft.json` files, and **mesh nodes** from the
  `.mesh.json` files, if they reported a position. The window says how many mesh
  nodes were heard without one; WDGWars can't place those on its map. Each is sent once per 30 days.
- **Mesh nodes to Wardrift** come from the `.radios.jsonl` files and include nodes
  without a position. A node is offered again when it is heard an hour or more later.

Afterwards it shows what the site answered (WDGWars: new or already known). Whatever
wasn't accepted stays on the list. What was sent is remembered in
`wdgwars-uploads.json`, `wigle-uploads.json` and `wardrift-uploads.json`. By hand, the WDGWars upload form takes `.wiglecsv` and
`.aircraft.json`, but not mesh files.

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
- **Daily totals survive a power cut.** The *Today / All-time* line under the WiFi
  and Bluetooth counts (click it for every day) comes from a record the display
  saves to `days/` every 5 seconds: each device once per day, plus miles. If the
  machine just loses power, the day carries on from there at the next start.
  WigleCSV logs are merged in, never counted twice. To fill in days from before
  this existed, from `.kismet` logs: `python3 daylog.py import ~/WARDRIVES/*.kismet`
- Counts are Kismet's **live session** totals, matching what it's logging to the
  WiGLE CSV.
