#!/usr/bin/env python3
"""Run Kismet for a wardrive and keep it capturing on whatever adapters work.

Started by bin/start-wardrive.sh from the wardrive log directory (Kismet writes
its logs into the cwd). It:

  * picks capture adapters fresh at EVERY Kismet start (adapters.pick_capture),
    by stable id (WiFi MAC / Bluetooth USB port) -- not the names seen at launch;
  * watches while Kismet runs: an adapter that is plugged in, re-enumerates
    under a new name, or comes out of quarantine is added to the running
    Kismet once it has been present for two scans in a row (lets USB settle);
  * on a Kismet crash (Kismet 2026.10 segfaults when a capture helper dies),
    reads the console log for the source(s) that errored just before, sets
    those adapters aside for a while (longer each time they repeat), then
    restarts Kismet on the rest. Quarantined adapters come back automatically.

Kismet's console output goes to the terminal and to kismet-console.log, with
[supervise] lines marking every start, crash, quarantine and hot-add.

  * restarts Kismet cleanly when its memory use passes [capture] restart_at_mb:
    it keeps every device it has seen in RAM, so a long drive would otherwise
    end with Linux killing it (SIGKILL, seen on the Pi on 2026-12-29).

A clean exit (Stop button -> SIGTERM, Ctrl-C, or Kismet exiting normally)
stops for good; only crash signals, an unexpected SIGKILL and the memory
restart start it again.

Every start and exit is also written to supervise.json (next to server.py), so
the dashboard can show restarts and the data gaps they cause. Each Kismet start
opens fresh log files, so a drive with crashes ends up as several WigleCSV logs;
when the session ends, those are combined into one upload-ready set with
bin/wigle-split.py (in <log dir>/merged/). To merge after the supervisor was
killed before it could (power loss, closed window):

  python3 bin/kismet-supervise.py --merge-last
"""

import base64
import configparser
import glob
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import adapters  # noqa: E402

cfg = configparser.ConfigParser(interpolation=None)
cfg.read(os.path.join(HERE, "config.ini"))


def opt(section, key, default=""):
    env = os.environ.get(f"{section}_{key}".upper()) or (
        os.environ.get(key.upper()) if section == "kismet" else None)
    if env is not None:
        return env.strip()
    return cfg.get(section, key).strip() if cfg.has_option(section, key) else default


def opt_list(section, key, default):
    raw = opt(section, key, default)
    return [x.strip() for x in re.split(r"[,\s]+", raw) if x.strip()]


KISMET_URL = opt("kismet", "kismet_url", "http://localhost:2501").rstrip("/")
AUTH = "Basic " + base64.b64encode(
    f"{opt('kismet', 'kismet_user')}:{opt('kismet', 'kismet_pass')}".encode()).decode()
# Adapters never handed to Kismet: interface names, MACs, USB ports or drivers.
#   rtw88_8822bu  Realtek 8822BU USB: trips a driver WARN on channel set and its
#                 helper dies -> Kismet crash (2026-11-28). The WARN came from
#                 the HT40/VHT80 hop channels; adapters.SOURCE_OPTIONS now hops
#                 it at 20 MHz on its own interface, so it can be un-excluded.
#   hci_uart_bcm  the built-in serial Bluetooth.
#   wlan0         the built-in WiFi (your internet). Every other adapter
#                 captures; the hotspot borrows one only while it is on
#                 (adapters.ap_hold_*), and pick_capture skips it meanwhile.
EXCLUDE = opt_list("capture", "exclude", "wlan0, rtw88_8822bu, hci_uart_bcm")
adapters.CAPTURE_EXCLUDE = EXCLUDE  # the best band plan covers the same cards
# WiFi bands to hop: 2.4, 5, 6 or "all" (6 GHz off by default, see adapters.py).
adapters.WIFI_BANDS = adapters.parse_bands(opt("capture", "wifi_bands", "2.4, 5"))
# "28" = the short channel list, anything else = every channel.
adapters.SHORT_CHANNELS = adapters.parse_channel_set(opt("capture", "channel_set"))
# Hop speed per interface name, e.g. "wlan2:8" (channels per second).
adapters.HOP_RATES = adapters.parse_hop_rates(opt("capture", "hop_rates"))
QUARANTINE_MIN = float(opt("capture", "quarantine_minutes", "10"))
QUARANTINE_MAX_MIN = 60
WATCH_SECONDS = 10
ADD_RETRY_SECONDS = 120   # wait between hot-add attempts on one adapter
ADD_ATTEMPTS = 3          # then quarantine it instead of retrying forever
CRASH_SIGNALS = {signal.SIGSEGV, signal.SIGABRT, signal.SIGBUS, signal.SIGILL, signal.SIGFPE,
                 signal.SIGKILL}   # SIGKILL: Linux ran out of memory


def default_restart_mb():
    """60% of this computer's RAM (about 4800 MB on an 8 GB Pi)."""
    try:
        return int(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**20 * 0.6)
    except (OSError, ValueError):
        return 0


# Restart Kismet cleanly once it uses this much memory. 0 = never.
RESTART_AT_MB = int(float(opt("capture", "restart_at_mb") or default_restart_mb()))
MEM_CHECK_SECONDS = 5
MEM_STOP_SECONDS = 60     # then it gets killed: it is not finishing by itself

LOG_PATH = os.path.abspath("kismet-console.log")
QFILE = os.path.join(HERE, "quarantine.json")
SFILE = os.path.join(HERE, "supervise.json")   # session record the dashboard reads
WIGLE_SPLIT = os.path.join(HERE, "bin", "wigle-split.py")
AUTO_MERGE = opt("capture", "auto_merge", "true").lower() in ("1", "true", "yes", "on")
# Starts the name of every log this machine writes, so logs from several devices
# can share a folder. Only characters that are safe in a file name.
DEVICE_NAME = re.sub(r"[^A-Za-z0-9_-]+", "-",
                     opt("capture", "device_name") or socket.gethostname()).strip("-") or "Kismet"
_log_lock = threading.Lock()
_tty_gone = False


def echo(text):
    """Write to the terminal. Closing the launcher window leaves stdout pointing
    at a dead pty, where every write fails with EIO; stop echoing then instead
    of dying, so shutdown still records the end and merges the logs."""
    global _tty_gone
    if _tty_gone:
        return
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except (OSError, ValueError):
        _tty_gone = True
        sys.stdout = open(os.devnull, "w")  # keep the exit-time flush quiet too


def say(msg):
    line = f"[supervise {time.strftime('%H:%M:%S')}] {msg}"
    with _log_lock:
        echo(line + "\n")
        with open(LOG_PATH, "a") as fh:
            fh.write(line + "\n")


# --- quarantine: {adapter_id: {"until": ts, "strikes": n, "name": last name}} ---

def q_load():
    try:
        with open(QFILE) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def q_save(q):
    tmp = QFILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(q, fh, indent=1)
    os.replace(tmp, QFILE)


def q_active(q):
    now = time.time()
    return {aid for aid, e in q.items() if e.get("until", 0) > now}


def q_add(q, aid, name, why):
    e = q.get(aid, {"strikes": 0})
    e["strikes"] = e.get("strikes", 0) + 1
    minutes = min(QUARANTINE_MIN * 2 ** (e["strikes"] - 1), QUARANTINE_MAX_MIN)
    e.update(until=time.time() + minutes * 60, name=name, why=why)
    q[aid] = e
    say(f"quarantined {name} ({aid}) for {minutes:g} min -- {why} (strike {e['strikes']})")


# --- session record: supervise.json ---------------------------------------------
# {"pid", "started", "ended", "failed": Kismet's error code or 0, "log_dir",
#  "runs": [{"start", "end", "adapters": [names], "exit": "running"|"crash"|"memory"|"stop",
#            "signal", "blamed": [names], "logs": [WigleCSV paths]}],
#  "merged": {"at", "ok", "out", "inputs", "msg"}}
# Written atomically on every change; read by server.py for the dashboard.

_s_lock = threading.Lock()


STARTS_FILE = os.path.join(HERE, "drive-starts.json")   # read by bin/clean-logs.py


def note_drive_start(now):
    """Remember that a new drive starts here, when the last one was ended by Stop.
    After a power cut or a Kismet that gave up, this continues the same drive."""
    try:
        with open(SFILE) as fh:
            last = json.load(fh)
        if not last.get("ended") or last.get("failed"):
            return
    except (OSError, ValueError, AttributeError):
        return
    try:
        with open(STARTS_FILE) as fh:
            starts = [int(t) for t in json.load(fh)]
    except (OSError, ValueError, TypeError):
        starts = []
    try:
        with open(STARTS_FILE + ".tmp", "w") as fh:
            json.dump((starts + [int(now)])[-500:], fh)
        os.replace(STARTS_FILE + ".tmp", STARTS_FILE)
    except OSError:
        pass


def s_save(sess):
    with _s_lock:
        try:
            tmp = SFILE + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(sess, fh, indent=1)
            os.replace(tmp, SFILE)
        except OSError as e:
            say(f"could not write {SFILE}: {e}")


def wigle_logs(log_dir):
    return set(glob.glob(os.path.join(log_dir, "*.wiglecsv")))


def merge_logs(sess):
    """Combine this session's WigleCSV logs with bin/wigle-split.py.

    Only when Kismet restarted and so split the drive over several files. The
    originals are left where they are; the combined set goes to
    <log dir>/merged/<device>-drive-<start time>/ (25 MB parts, WiGLE's upload cap).
    """
    logs = []
    for run in sess.get("runs", []):
        logs += [f for f in run.get("logs", []) if f not in logs and os.path.isfile(f)]
    if len(logs) < 2:
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(sess["started"]))
    name = f"{DEVICE_NAME}-drive-{stamp}"
    out = os.path.join(sess["log_dir"], "merged", name)
    say(f"combining {len(logs)} WigleCSV logs from this drive -> {out}")
    try:
        r = subprocess.run([sys.executable, WIGLE_SPLIT, "--thin", "--out", out, "--name", name]
                           + sorted(logs), capture_output=True, text=True, timeout=600)
        ok = r.returncode == 0
        msg = (r.stdout if ok else r.stderr or r.stdout).strip()
    except (OSError, subprocess.SubprocessError) as e:
        ok, msg = False, f"{e.__class__.__name__}: {e}"
    for ln in msg.splitlines():
        if ln.strip():
            say("  " + ln)
    sess["merged"] = {"at": time.time(), "ok": ok, "out": out,
                      "inputs": len(logs), "msg": msg[-600:]}
    s_save(sess)
    return ok


# --- Kismet REST (only what the watcher needs) ----------------------------------

def k_req(path, payload=None, timeout=5):
    data = None
    if payload is not None:
        data = urllib.parse.urlencode({"json": json.dumps(payload)}).encode()
    req = urllib.request.Request(KISMET_URL + path, data=data)
    req.add_header("Authorization", AUTH)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode(errors="replace")


def kismet_source_ifaces():
    """Interface names Kismet already has a source for (running or retrying)."""
    rows = json.loads(k_req("/datasource/all_sources.json") or "[]")
    names = set()
    for s in rows:
        for k in ("kismet.datasource.interface", "kismet.datasource.capture_interface",
                  "kismet.datasource.name"):
            if s.get(k):
                names.add(s[k])
    return names


# --- crash forensics -------------------------------------------------------------

_ERR = re.compile(r"Data source '([^'/]+?)(?: / [^']*)?'.*?(encountered an error|failed to launch|closed)(.*)")


def culprits(log_lines):
    """Source names that errored in this run's log, most recent last."""
    # Kismet wraps long lines with a 6-space indent; rejoin them first.
    joined = []
    for ln in log_lines:
        if ln.startswith("      ") and joined:
            joined[-1] += " " + ln.strip()
        else:
            joined.append(ln.rstrip("\n"))
    hits = []
    for ln in joined:
        m = _ERR.search(ln)
        if m and "closed cleanly" not in ln:
            hits.append((m.group(1).strip(), (m.group(2) + m.group(3)).strip()[:160]))
    return hits


# --- main loop ------------------------------------------------------------------

stop = False


def reap_orphan_helpers():
    """Kill Kismet capture helpers (kismet_cap_*) left behind by an exited Kismet.

    Seen on a Pi 5 (2026-12-21): kismet_cap_usbwifi outlived Kismet, holding
    the console pipe and port 3501, so the supervisor never saw EOF (no log
    merge) and the next Kismet failed with "bind: Address already in use".
    Only our own helpers whose parent is no longer a running Kismet are
    touched -- without their Kismet they do nothing useful.
    """
    def procs():
        for d in glob.glob("/proc/[0-9]*"):
            try:
                with open(d + "/stat") as fh:
                    st = fh.read()
                # comm is in parens and may contain spaces; fields after it are fixed
                comm = st[st.index("(") + 1:st.rindex(")")]
                ppid = int(st[st.rindex(")") + 2:].split()[1])
                # Real uid, not the /proc owner: a setuid-root helper (the
                # Debian kismet_cap_usbwifi is) shows /proc/<pid> as root, but
                # we may still signal it because its real uid is ours.
                with open(d + "/status") as fh:
                    ruid = next(int(l.split()[1]) for l in fh if l.startswith("Uid:"))
                if ruid != os.getuid():
                    continue
                yield int(os.path.basename(d)), comm, ppid
            except (OSError, ValueError):
                continue

    plist = list(procs())
    kismets = {pid for pid, comm, _ in plist if comm == "kismet"}
    orphans = [(pid, comm) for pid, comm, ppid in plist
               if comm.startswith("kismet_cap_") and ppid not in kismets]
    for pid, comm in orphans:
        say(f"stopping leftover capture helper {comm} (pid {pid})")
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    if orphans:
        time.sleep(2)
        for pid, _ in orphans:
            try:
                os.kill(pid, signal.SIGKILL)  # no-op error if it already exited
            except OSError:
                pass


def on_signal(signum, _frame):
    global stop
    stop = True  # Kismet gets the same signal from the terminal / pkill


def watcher(proc, run_ids, pending):
    """While Kismet runs: hot-add adapters that appear or leave quarantine."""
    tries = {}  # adapter id -> [attempts, last attempt ts]; adds that didn't take
    time.sleep(20)  # let Kismet bring its startup sources up first
    while proc.poll() is None and not stop:
        try:
            picked, _ = adapters.pick_capture(EXCLUDE, q_active(q_load()))
            have = kismet_source_ifaces()
            if pending and any(a["id"] in pending and a["name"] not in have
                               and a["name"] + "mon" not in have for a in picked):
                # a card is about to be hot-added: auto bands re-plans first, so it
                # opens on its band (server.py moves the running ones)
                msg = adapters.auto_check()
                if msg:
                    say(msg)
            seen_now = set()
            for a in picked:
                if a["name"] in have or a["name"] + "mon" in have:
                    run_ids[a["id"]] = a["name"]
                    tries.pop(a["id"], None)
                    continue
                seen_now.add(a["id"])
                if a["id"] not in pending:
                    continue  # wait until present two scans running: USB has settled
                n, last = tries.get(a["id"], (0, 0))
                if n >= ADD_ATTEMPTS:
                    # Every failed launch is a dying helper -- the thing that
                    # crashes Kismet. Stop poking it; quarantine and move on.
                    q = q_load()
                    q_add(q, a["id"], a["name"], f"would not start after {n} hot-add attempts")
                    q_save(q)
                    tries.pop(a["id"], None)
                    continue
                if time.time() - last < ADD_RETRY_SECONDS:
                    continue
                tries[a["id"]] = [n + 1, time.time()]
                say(f"adding {a['name']} ({a['kind']}, {a['id']}) to the running Kismet"
                    + (f" (attempt {n + 1})" if n else ""))
                k_req("/datasource/add_source.cmd",
                      {"definition": adapters.source_definition(a["name"], a.get("driver"))},
                      timeout=15)
                run_ids[a["id"]] = a["name"]
            pending.clear()
            pending.update(seen_now)
        except Exception as e:  # Kismet busy / restarting -- just try next round
            if proc.poll() is None:
                say(f"watcher: {e.__class__.__name__}: {e}")
        for _ in range(WATCH_SECONDS):
            if proc.poll() is not None or stop:
                return
            time.sleep(1)


def rss_mb(pid):
    """Memory a process holds in RAM and swap, in MB (0 if it is gone)."""
    try:
        with open(f"/proc/{pid}/status") as fh:
            return sum(int(l.split()[1]) for l in fh if l.startswith(("VmRSS:", "VmSwap:"))) // 1024
    except (OSError, ValueError, IndexError):
        return 0


def memory_guard(proc, full):
    """Ask Kismet to exit once it is over RESTART_AT_MB; sets `full` first."""
    while proc.poll() is None and not stop:
        mb = rss_mb(proc.pid)
        if mb >= RESTART_AT_MB:
            say(f"Kismet is using {mb} MB (limit {RESTART_AT_MB}) -- restarting it to free memory")
            full.set()
            proc.terminate()
            try:
                proc.wait(timeout=MEM_STOP_SECONDS)
            except subprocess.TimeoutExpired:
                say(f"Kismet did not exit in {MEM_STOP_SECONDS} s -- killing it")
                proc.kill()
            return
        time.sleep(MEM_CHECK_SECONDS)


def main():
    if "--merge-last" in sys.argv[1:]:
        try:
            with open(SFILE) as fh:
                sess = json.load(fh)
        except (OSError, ValueError) as e:
            sys.exit(f"no session record to merge ({SFILE}: {e})")
        # A run cut off without an exit record (only ever the last one) never
        # had its logs collected: take the WigleCSVs written since it started
        # that no other run claims.
        claimed = {f for r in sess.get("runs", []) for f in r.get("logs", [])}
        for run in sess.get("runs", []):
            if run.get("exit") == "running":
                run["logs"] = sorted(f for f in wigle_logs(sess["log_dir"]) - claimed
                                     if os.path.getmtime(f) >= run["start"] - 5)
                run["exit"] = "lost"
        if merge_logs(sess) is None:
            print("only one log in that session -- nothing to combine")
        return

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGHUP, on_signal)  # terminal window closed
    crashes = []
    failed = 0
    sess = {"pid": os.getpid(), "started": time.time(), "ended": None,
            "log_dir": os.getcwd(), "runs": [], "merged": None}
    note_drive_start(sess["started"])      # reads the last session's record, so before s_save
    s_save(sess)
    while not stop:
        q = q_load()
        picked, skipped = adapters.pick_capture(EXCLUDE, q_active(q))
        try:
            msg = adapters.auto_check()  # auto bands: re-plan if the cards changed
            if msg:
                say(msg)
        except Exception as e:
            say(f"band plan: {e.__class__.__name__}: {e}")
        for n, why in skipped:
            say(f"  - {n}: {why}")
        for a in picked:
            say(f"  + {a['name']}: {a['kind']} {a['driver']} ({a['id']})")
        if not picked:
            say("no usable adapters right now -- starting Kismet anyway; "
                "plugged-in adapters will be added automatically")
        args = ["kismet", "--wardrive", "-t", DEVICE_NAME]
        for a in picked:
            args += ["-c", adapters.source_definition(a["name"], a.get("driver"))]
        # Stale lock from a crashed run blocks the wifi helper from starting.
        try:
            os.remove("/tmp/.kismet_cap_linux_wifi_interface_lock")
        except OSError:
            pass
        say("starting: " + " ".join(args))
        run_ids = {a["id"]: a["name"] for a in picked}
        run_log = []
        started = time.time()
        logs_before = wigle_logs(sess["log_dir"])
        run = {"start": started, "end": None, "adapters": [a["name"] for a in picked],
               "exit": "running", "signal": None, "blamed": [], "logs": []}
        sess["runs"].append(run)
        s_save(sess)
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace", bufsize=1)
        threading.Thread(target=watcher, args=(proc, run_ids, set()), daemon=True).start()
        full = threading.Event()
        if RESTART_AT_MB > 0:
            threading.Thread(target=memory_guard, args=(proc, full), daemon=True).start()
        if stop:            # Stop was pressed while Kismet was being launched
            proc.terminate()

        def pump():
            with open(LOG_PATH, "a") as logf:
                for line in proc.stdout:
                    echo(line)
                    logf.write(line)
                    logf.flush()
                    run_log.append(line)
                    del run_log[:-400]  # keep the tail for crash forensics

        # Read the console in a thread and wait on Kismet itself: a capture
        # helper that outlives Kismet keeps the console pipe (and Kismet's
        # remote-capture port 3501) open, so EOF alone would never come.
        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        rc = proc.wait()
        reap_orphan_helpers()
        reader.join(timeout=5)
        sig = -rc if rc < 0 else (rc - 128 if rc >= 128 else 0)
        refresh = full.is_set() and not stop
        crashed = not stop and not refresh and sig in {int(s) for s in CRASH_SIGNALS}
        run.update(end=time.time(), exit="memory" if refresh else "crash" if crashed else "stop",
                   signal=signal.Signals(sig).name if sig in {int(s) for s in signal.Signals} else None,
                   logs=sorted(wigle_logs(sess["log_dir"]) - logs_before))
        s_save(sess)
        if refresh:
            say(f"Kismet stopped after {(time.time() - started) / 60:.1f} min to free memory -- starting it again")
            continue
        if not crashed:
            say(f"Kismet exited (code {rc}) -- not restarting")
            if rc > 0 and not stop:
                failed = rc     # it gave up by itself: tell start-wardrive.sh
            break

        say(f"Kismet crashed ({signal.Signals(sig).name}) after "
            f"{(time.time() - started) / 60:.1f} min")
        # Blame the source(s) whose errors were the last thing logged before the
        # crash. Name -> id via the ids of this run (names may already be gone).
        q = q_load()
        # SIGKILL comes from outside (out of memory), so no adapter is to blame.
        hits = [] if sig == signal.SIGKILL else culprits(run_log)
        blamed = set()
        for name, why in reversed(hits[-3:]):
            aid = next((i for i, n in run_ids.items() if n == name or n + "mon" == name), "")
            aid = aid or adapters.adapter_id(name)
            if aid and aid not in blamed:
                blamed.add(aid)
                q_add(q, aid, name, why)
                run["blamed"].append(name)
        s_save(sess)
        if not blamed:
            say("no source error logged before the crash -- restarting on all adapters")
        q_save(q)

        crashes = [t for t in crashes if time.time() - t < 300] + [time.time()]
        wait = 3 if len(crashes) < 3 else 30  # back off if it's crash-looping
        say(f"restarting in {wait}s (crash {len(crashes)} in the last 5 min)")
        for _ in range(wait):
            if stop:
                break
            time.sleep(1)

    sess["ended"], sess["failed"] = time.time(), failed
    s_save(sess)
    if AUTO_MERGE:
        try:
            merge_logs(sess)
        except Exception as e:  # never let a merge problem hide Kismet's exit
            say(f"combining logs failed: {e.__class__.__name__}: {e}")
    return failed


if __name__ == "__main__":
    sys.exit(main())
