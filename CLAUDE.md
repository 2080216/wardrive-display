# CLAUDE.md

Guidance for Claude Code working in this repo. Keep it short and current; update it when the architecture or conventions change.

## What this is

**Wardrive Display** — a local web dashboard for wardriving. A small Python HTTP
server runs next to a live **Kismet** instance, polls Kismet's REST API (and
gpsd directly), and serves a browser dashboard at `http://localhost:8008`:
live WiFi / Bluetooth counts, miles driven (GPS odometer), GPS status, a route
map, per-network tools, threat/tracker alerts, LoRa mesh, and leaderboard
rankings. See `README.md` for the full user-facing feature tour.

It is a **local app on purpose**: a hosted page can't reach `localhost:2501`,
so this serves to your own browser from the same machine as Kismet.

## Running it

```bash
python3 server.py            # serves http://localhost:8008
```

- `bin/start-wardrive.sh` is the one-click launcher: it starts the display,
  opens it as an app window (`bin/open-dashboard.sh`: Chromium-family `--app=`,
  else a normal tab), and launches Kismet under `bin/kismet-supervise.py` once
  the Start button (`/api/start`, or `[capture] autostart`) makes the file named
  in `WARDRIVE_START_FILE`.
  `app/` holds the web-app manifest + icon, served under `/app/`.
- `bin/wardrive.desktop` is the KDE menu/taskbar icon that runs the launcher.
- Kismet login is read from `config.ini` `[kismet]` or `KISMET_USER` / `KISMET_PASS`.

There are **no tests** and **no build step**.

## Hard conventions

- **Standard library only.** No `pip install`, no `requirements.txt`, no new
  third-party Python imports. This is a deliberate constraint — the app must run
  on a fresh machine with just Python 3. The only vendored third-party code is
  the browser map library in `vendor/leaflet/` (served to the page, not imported
  in Python).
- **Python 3.9+** (uses `str.removeprefix`, etc.).
- **It only listens.** The dashboard never transmits to networks it observes.
  The sole exception is `engage.py` (authorized deauth/handshake capture), which
  is off unless `[engage] enabled = true`, requires a pinned target and a logged
  attestation before any frame, and is capped. Treat that module with care; keep
  its guardrails intact.
- **Control actions are local-only.** `_is_local()` in `server.py` gates every
  state-changing request (Stop, Pause, adapter toggles, account forms, engage,
  channel lock) to clients at `127.0.0.1`/`::1` or the host's own LAN address.
  Other devices on the network get a read-only view. Don't loosen this.
- **Never block the Kismet poll.** Slow or networked work (rankings, gpsd, LoRa,
  tile fetches) runs in its own background thread. Keep it that way.

## Architecture map

`server.py` (~1900 lines) is the hub: a `BaseHTTPRequestHandler` server that
holds the dashboard state, polls Kismet every `POLL_SECONDS`, serves the API
under `/api/...`, the map tiles under `/tiles/...`, and the single-file frontend
`index.html`. It imports these feature modules, each self-contained:

| Module | Responsibility |
|---|---|
| `adapters.py` | Capture adapters (WiFi/BT/SDR): merges a local sysfs+`iw` scan with Kismet's source list; the Adapters strip. Per-card 2.4/5/6 GHz choice (`/api/adapters/bands`, saved by adapter id in `adapter-bands.json`) feeds `source_definition()` and is applied live with `set_channel.cmd` (no helper restart); `sync_bands()` re-applies it after Kismet re-opens a source. Band split switch (`_split` in that file; off = every card on `WIFI_BANDS`, picks kept) via `/api/adapters/split`. Best band plan (`best_plan()`/`plan_state()`, `_auto`/`_plan_for` in the same file): offered on the strip or auto-applied when the set of capture cards changes — `plan_tick()` from server.py `bands_loop`, `auto_check()` from the supervisor before launch/hot-add; `/api/adapters/plan` (apply/keep), `/api/adapters/auto`. |
| `netinfo.py` | One WiFi network in depth: details, live signal, clients, channel neighbours, radio channel-lock. Kismet accessed via injected get/post fns (testable without a server). |
| `rankings.py` | WiGLE / WDGWars / Wardrift standings, own thread, each site optional. |
| `threats.py` | Relays Kismet WIDS alerts + a dashboard-side beacon-flood heuristic. |
| `watchlist.py` | Flags surveillance/pentest gear + trackers (AirTag, Flipper, Flock…) from Kismet's parsed BLE fields / OUIs. Signatures from Quartermaster's Recon. |
| `allowlist.py` | User whitelist (MAC-keyed). Each entry has a mode: `ignore` (skipped by all detections; `contains()`) or `mute` (still flagged, but the frontend raises no pop-up/sound). `/api/whitelist` takes one `mac` or a `macs` list. |
| `footprint.py` | Device footprint: every sighting of one MAC (time, place, signal) searched from your own WigleCSV logs via mmap, no index. Scopes `latest` (logs directly in Kismet's log folder) and `uploaded` (`~/WARDRIVES/uploaded`, recursive); `/api/footprint?mac=&scope=`. Split/merged copies de-duplicated. |
| `totals.py` | Per-day + all-time unique WiFi/Bluetooth counts from the same WigleCSV logs as `footprint.py` plus `daylog.py`'s files (UTC log times bucketed to local days). Own low-priority thread, started on the first `/api/totals`; each file parsed once and re-read only when it changes. The big tile numbers stay the live per-drive tally. |
| `daylog.py` | The display's own per-day record, `days/YYYY-MM-DD.daylog` (git-ignored): append-only, each device once per day + miles, fsynced every 5 s from its own thread so a power cut loses seconds. Fed by `tally_update()` and the odometer, merged by `totals.py`. Days follow GPS time when the system clock is off by > 2 min. `python3 daylog.py import *.kismet` backfills older days. |
| `drones.py` | Drone/UAV spotting from Kismet's Remote ID / DroneID records. |
| `gpsd_sky.py` | Satellite sky view read straight from gpsd (own thread). |
| `lora.py` | LoRa/mesh nodes pulled from a Cardputer Quartermaster `lora_bridge`. |
| `devid.py` | Fing-style product/category guess per device (Apple Continuity, names/SSIDs, BLE service + company IDs from the bundled Bluetooth SIG lists in `data/`, MAC maker, randomized MAC). Used by `server.py` (`_add_product` → `prod*` fields) and `foxhunt.py`. |
| `foxhunt.py` | Foxhunt window (`foxhunt.html`, `/api/foxhunt/*`): signal list strongest-first + camera/phone/drone tags on top of `watchlist`, RSSI distance, GPS signal-gradient direction, receive-only Meshtastic local-API client (hand-decoded protobufs). Own thread; queries only while the page is open. `/api/foxhunt/info` is the device-lookup panel (one Kismet by-mac query, decoded). `foxhunt.html?track=<MAC>` opens with that device hunted/looked up. |
| `radios.py` | Non-Kismet radios on the Adapters strip: receive-only LoRa mesh scan (foxhunt `MeshLink` via mesh-autoswitch `tcp:127.0.0.1:4404` → feeds the LoRa list/map) and ADS-B (`sudo -n systemctl start/stop readsb`, reads `aircraft.json` → `/api/adsb`, map). Cards named `lora` / `adsb`, `extra: true`; state in git-ignored `radios.json`. |
| `radiolog.py` | Saves aircraft + over-the-air mesh nodes to `<log dir>/NAME-STAMP.{aircraft.json,mesh.json,radios.jsonl}` (10 s atomic rewrites, own thread; new files per Kismet session). Fed by `radios.py` and `MeshLink` `rf` entries (never MQTT or the stored node DB). |
| `battery.py` | Battery level for the full-screen clock/battery (`.hud` in `index.html`; `battery` in `/api/stats`): uconsole-powerguard's file, the X1201 board, or sysfs. Own thread. `open_screen()` (local-only `POST /api/battery/screen`) starts pi16's battery animation, `lowbatt.py --status`. |
| `csvupload.py` | WiGLE (`/api/wigle/upload`) and Wardrift (`/api/wardrift/upload`) tabs of the Upload window: subclasses of `wdgupload.Uploader`. WigleCSV logs; Wardrift also gets mesh nodes (`/v1/ingest/mesh`, from `.radios.jsonl`, undocumented format taken from two open-source clients). WiGLE uses the Rankings token; Wardrift needs `[wardrift] api_key` (`/api/wardrift/key`), since its login only reads standings. Sent state in `wigle-uploads.json` / `wardrift-uploads.json`. |
| `logshelf.py` | Moves a WigleCSV log to the uploaded folder once every site with an account has all of it (`Uploader.finished()`); runs after an upload and at display start, never on the drive in progress. Small drives are deleted by `bin/clean-logs.py` at launch (`[capture] delete_under_kb`). |
| `wdgupload.py` | The **Upload** button (`/api/wdgwars/upload`, POST local-only): WigleCSV logs to `/api/v2/upload-csv`, aircraft + mesh to the HMAC-signed `/endpoint/upload/`. User-pressed only, own thread, never automatic. A live log is sent up to its size when its turn starts, never chased. `/api/stop` answers 409 while an upload runs unless the body has `cut_uploads: true`; the page warns first (`stopTap()`). Sent state per API key in `wdgwars-uploads.json` (CSV byte offsets, ICAO / node ids). |
| `aircraftdb.py` | Offline ICAO-hex lookup (registration, type, operator from callsign, country, military) from tar1090's gzipped JSON db + plain-language readsb codes. Used by `radios.py` for the list and `/api/adsb/info?hex=` (aircraft detail window). Also the owner group (federal/state/county/city/other/news) from `data/owner_aircraft.json.gz`, built by `bin/build-owner-aircraft.py` from the FAA registry; `summary()["alerts"]` drives the notifications (`airAlerts` in index.html). |
| `tiles.py` | Offline OSM map tile cache served through `/tiles/{z}/{x}/{y}.png`. |
| `engage.py` | Authorized engagement (the one transmitter) — see guardrails above. |
| `bin/name-adapters.py` | Setup tool: fixed names for USB WiFi adapters, one `/etc/systemd/network/10-NAME.link` per permanent MAC. `OriginalName=wlan? wlan??` keeps Kismet's `wlan1mon` (same MAC) from matching. Also writes `/etc/sudoers.d/wardrive-iw-names` when `wardrive-iw` is installed. |
| `bin/kismet-supervise.py` | Supervises Kismet: picks adapters each (re)start, hot-adds, quarantines crash-culprit adapters (Kismet 2026.10 segfaults on helper death). |

Frontend is a single large `index.html` served as a static file (not templated).

## Known issue: Kismet crashes (why the supervisor exists)

Kismet **v2026.10.R1 segfaults** when any capture helper dies — a use-after-free
in its dead-IPC reaper (`kis_datasource::close_external()` on the timer thread).
That is an upstream Kismet bug, not fixable here. The whole Kismet process dies,
taking the dashboard's poll threads with it, so the supervisor relaunches Kismet
(each relaunch opens fresh log files — that's why new logs appear mid-drive).

The most frequent *trigger* on the wardrive laptop is the **Realtek 8822BU USB
adapters (`rtw88_8822bu`)**: hopping that radio to a monitor channel trips a
`WARN_ON` in the driver, the `kismet_cap_linux_wifi` helper dies, and the reaper
bug above then fires. But the reaper bug fires on *any* helper death (it has also
hit with only mt7921u + Bluetooth), so excluding rtw88 reduces frequency, not all
crashes. That's why the design assumes crashes happen rather than trying to
prevent them: `bin/kismet-supervise.py` relaunches, quarantines the adapter that
errored just before the crash, and restarts on the rest; `rtw88_8822bu` is
excluded from launch-time auto-detect by default. rtw88 is fine as the
hotspot/AP radio. For capture, `adapters.SOURCE_OPTIONS` gives rtw88_8822bu
`vif=<iface>,ht_channels=false,vht_channels=false` (found 2026-12-22 on a Pi 5):
its separate monitor vif receives nothing, and the WARN fires on the HT40/VHT80
hop channels. With those options it captures and the WARNs stop; take it out of
`[capture] exclude` to use it.

Kismet also never forgets a device, so its memory grows all drive (about 115 KB
per device: 6.7 GB at 60k devices, when Linux killed it on an 8 GB Pi on
2026-12-29). The supervisor restarts it cleanly at `[capture] restart_at_mb`
(run exit `"memory"`), and treats an unexpected SIGKILL as a crash. Stop signals
the supervisor as well as Kismet, so neither restart can undo a Stop.

To soften the impact, the supervisor writes `supervise.json` (each run, crash,
blamed adapter and its WigleCSV logs); `server.py` turns it plus its own
Kismet-unreachable stretches into restarts/data gaps on the dashboard and map,
and at session end the supervisor combines the drive's split logs with
`bin/wigle-split.py` into `<log dir>/merged/drive-<start>/`.

## Config & runtime files

- **Config:** `config.ini` next to `server.py` (copy `config.example.ini`), or
  the equivalent env vars. `config.ini` is git-ignored (it holds secrets).
- **Git-ignored runtime/state** (don't commit, don't rely on their presence):
  `state.json`, `days/`, `track.json`, `drives.csv`, `tile-cache/`, `quarantine.json`,
  `ap-hold.json`, `adapter-bands.json`, `adapter-names.json`, `whitelist.json`, `engagements.log`, `engagements/`, `.server.log`,
  `radios.json`, `*-uploads.json`, `supervise.json` (the supervisor's run record: starts, crashes, logs, merge
  result; `server.py` reads it to show restarts and data gaps).

## Git

Remote: `github.com/2080216/wardrive-display`. Commit/push only when asked.
