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
and launches Kismet (`sudo kismet --wardrive -c wlan1 -c wlan2 -c wlan3`). Edit
the `KISMET_ARGS` line in that script to match your adapters.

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

## Config (env var or `[kismet]` in config.ini)

| Setting        | Default                  | Meaning                         |
|----------------|--------------------------|---------------------------------|
| `KISMET_URL`   | `http://localhost:2501`  | Kismet REST API base            |
| `KISMET_USER`  | *(empty)*                | Kismet httpd username           |
| `KISMET_PASS`  | *(empty)*                | Kismet httpd password           |
| `LISTEN_PORT`  | `8008`                   | Port this dashboard listens on  |
| `POLL_SECONDS` | `1.0`                    | How often to poll Kismet        |

## Notes

- **Miles** are estimated by summing GPS movement between polls, filtering out
  jitter (<2 m) and glitch jumps. It's an odometer estimate, not survey-grade.
- If the dashboard says *"Kismet auth failed"*, your user/pass is wrong or unset.
  *"Kismet not reachable"* means Kismet isn't running yet.
- Counts are Kismet's **live session** totals, matching what it's logging to the
  WiGLE CSV.
