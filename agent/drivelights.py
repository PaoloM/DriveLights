"""DriveLights agent: feeds the rack's bay lights from freeside (Windows VM on Proxmox).

- Every few minutes, reads SMART from each bay's drive with smartctl and sends a
  health code (see health.py) to the D1 mini.
- About 20 times a second, reads per-disk I/O counters and sends each bay's activity
  level, which the board shows as a blue flicker.

Needs admin rights (Windows only allows SMART passthrough to administrators).

    python drivelights.py            run (normally started by the scheduled task)
    python drivelights.py --list     show detected drives, their serials and health
    python drivelights.py --ack      accept the current counters as the new baseline
    python drivelights.py --test     lamp test on the display
"""

import argparse
import json
import logging
import logging.handlers
import math
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import serial
import serial.tools.list_ports

import health

HERE = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("PROGRAMDATA", HERE)) / "DriveLights"

DEFAULTS = {
    # Up to 4 drive serial numbers in bay order (left to right); use "" for an empty
    # bay. Empty list: the first spinning drives smartctl finds, in device order.
    # Run --list to see serials.
    "bays": [],
    # COM port of the D1 mini, e.g. "COM5". Empty: auto-detect.
    "port": "",
    "smartctl": r"C:\Program Files\smartmontools\bin\smartctl.exe",
    # Extra smartctl arguments, e.g. ["-d", "sat"] if auto-detection fails.
    "smartctl_args": [],
    "smart_interval_s": 300,
    "temp_warn_c": 46,
    "temp_bad_c": 55,
    "brightness": 160,
}

BAY_COUNT = 4
# A configured bay whose drive isn't connected (shows purple, like an unreadable drive)
MISSING = "missing"
# A drive that can't be read, and that Windows no longer lists, only shows purple after
# this many SMART checks in a row. Single failures happen, e.g. while a drive spins up.
FAILURES_BEFORE_UNKNOWN = 3
# How often to look for added, removed or renumbered drives
REDISCOVER_S = 3600
ACTIVITY_HZ = 20
HEALTH_RESEND_S = 5
# USB-serial chips found on D1 mini boards and clones: CH340, CP210x, FTDI
SERIAL_VIDS = {0x1A86, 0x10C4, 0x0403}

log = logging.getLogger("drivelights")


# ---------------------------------------------------------------- config / state

def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as e:
        log.warning("could not read %s: %s", path, e)
        return default


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(value, f, indent=2)
    os.replace(tmp, path)


def load_config(path):
    cfg = dict(DEFAULTS)
    cfg.update(load_json(path, {}))
    return cfg


# ---------------------------------------------------------------- smartctl

def run_smartctl(cfg, *args):
    cmd = [cfg["smartctl"], "-j", *cfg["smartctl_args"], *args]
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("smartctl %s failed: %s", " ".join(args), e)
        return None
    try:
        data = json.loads(out.stdout)
    except ValueError:
        log.warning("smartctl %s returned no JSON (exit %s)", " ".join(args), out.returncode)
        return None
    # Exit bits 0-1 mean the command line was bad or the device couldn't be opened.
    # Bit 1 is also set when -n standby skipped a sleeping drive, which health.py detects.
    if out.returncode & 0b01:
        return None
    return data


def physical_drive_index(dev):
    """smartctl on Windows names \\\\.\\PhysicalDriveN as /dev/sda, /dev/sdb, ..."""
    m = re.fullmatch(r"/dev/sd([a-z])", dev)
    return ord(m.group(1)) - ord("a") if m else None


def discover(cfg, wake=False):
    """Returns [{dev, index, serial, model, hdd}] for every drive smartctl can see.

    Sleeping drives are skipped unless wake is True: behind some USB bridges, asking a
    sleeping drive to identify itself wakes it, or hangs until smartctl times out.
    """
    scan = run_smartctl(cfg, "--scan")
    found = []
    for d in (scan or {}).get("devices") or []:
        dev = d.get("name", "")
        info = run_smartctl(cfg, "-i", dev) if wake else run_smartctl(cfg, "-i", "-n", "standby", dev)
        if not info or not info.get("serial_number"):
            continue
        found.append({
            "dev": dev,
            "index": physical_drive_index(dev),
            "serial": str(info.get("serial_number", "")).strip(),
            "model": info.get("model_name", "?"),
            "size_tb": round((info.get("user_capacity") or {}).get("bytes", 0) / 1e12, 1),
            "hdd": (info.get("rotation_rate") or 0) > 0,
        })
    return found


def assign_bays(cfg, drives):
    """List of BAY_COUNT entries: a drive dict, MISSING for a configured drive that
    isn't connected, or None for an empty bay (its lights stay dark)."""
    if cfg["bays"]:
        by_serial = {d["serial"]: d for d in drives}
        bays = [by_serial.get(s, MISSING) if s else None for s in cfg["bays"][:BAY_COUNT]]
    else:
        bays = [d for d in drives if d["hdd"]][:BAY_COUNT]
    return (bays + [None] * BAY_COUNT)[:BAY_COUNT]


# ---------------------------------------------------------------- the D1 mini

class Display:
    def __init__(self, cfg):
        self.cfg = cfg
        self.port = None
        self.lock = threading.Lock()

    def candidates(self):
        if self.cfg["port"]:
            return [self.cfg["port"]]
        return [p.device for p in serial.tools.list_ports.comports() if p.vid in SERIAL_VIDS]

    def connect(self):
        names = self.candidates()
        if not names:
            self.complain("no USB serial port found (is the D1 mini passed through?)")
        for name in names:
            try:
                s = serial.Serial()
                s.port, s.baudrate, s.timeout = name, 115200, 0.5
                s.dtr = s.rts = False  # don't reset the board on open
                s.open()
            except serial.SerialException as e:
                self.complain(f"can't open {name}: {e}")
                continue
            time.sleep(2.5)  # in case it reset anyway
            s.reset_input_buffer()
            for _ in range(3):
                s.write(b"?\n")
                reply = s.readline().decode(errors="replace").strip()
                if reply.startswith("DRIVELIGHTS"):
                    log.info("display found on %s: %s", name, reply)
                    self.port = s
                    self.send(f"L {int(self.cfg['brightness'])}")
                    self.complained = None
                    return True
            s.close()
            self.complain(f"{name} opened but didn't answer as DriveLights")
        return False

    complained = None

    def complain(self, why):
        # Retries happen every 10 s: log each distinct problem once, not every time
        if why != self.complained:
            log.warning("display: %s", why)
            self.complained = why

    def send(self, text):
        with self.lock:
            if not self.port:
                return False
            try:
                self.port.write((text + "\n").encode())
                return True
            except serial.SerialException as e:
                log.warning("display lost: %s", e)
                try:
                    self.port.close()
                except serial.SerialException:
                    pass
                self.port = None
                return False


# ---------------------------------------------------------------- agent

class Agent:
    def __init__(self, cfg, state_path):
        self.cfg = cfg
        self.state_path = state_path
        self.state = load_json(state_path, {"baselines": {}, "last_awake": {}})
        self.bays = [None] * BAY_COUNT
        self.codes = ["-"] * BAY_COUNT
        self.lock = threading.Lock()
        self.known = {}     # serial -> drive dict from the last time smartctl identified it
        self.discovered_at = -REDISCOVER_S
        self.failures = {}  # serial -> failed reads in a row
        self.shown = {}     # serial -> code currently shown

    def check_once(self):
        # Identifying drives is slow and can wake them, so only do it when needed:
        # at startup, when a configured drive hasn't been seen yet, and once an hour.
        wanted = [s for s in self.cfg["bays"] if s]
        stale = time.monotonic() - self.discovered_at > REDISCOVER_S
        if not self.known or stale or not wanted or any(s not in self.known for s in wanted):
            for d in discover(self.cfg):
                self.known[d["serial"]] = d
            self.discovered_at = time.monotonic()
        drives = list(self.known.values())
        bays = assign_bays(self.cfg, drives)
        present = set(psutil.disk_io_counters(perdisk=True) or {})
        codes = []
        for i, drive in enumerate(bays):
            if drive is None:
                codes.append("-")
                continue
            if drive == MISSING:
                # smartctl didn't list it this time. A sleeping drive behind some USB
                # bridges doesn't answer identify, so try the last device it was seen on.
                serial_no = self.cfg["bays"][i]
                drive = self.known.get(serial_no)
                if drive is None:
                    code, reasons = self.tolerate(serial_no, None, ["never identified"])
                    codes.append(code)
                    log.info("bay %d %s: %s %s", i + 1, serial_no, code, "; ".join(reasons))
                    continue
                bays[i] = drive
            code, reasons = self.check_drive(drive, present)
            codes.append(code)
            log.info("bay %d %s %s (%s): %s %s", i + 1, drive["model"], drive["serial"],
                     drive["dev"], code, "; ".join(reasons))
        save_json(self.state_path, self.state)
        with self.lock:
            self.bays, self.codes = bays, codes

    def tolerate(self, serial_no, present, reasons):
        """Code for a drive that couldn't be read this time.

        present: True if Windows still lists the disk, False if not, None if unknown.
        """
        n = self.failures.get(serial_no, 0) + 1
        self.failures[serial_no] = n
        if present:
            # Windows still has the disk, so it's there; most likely asleep behind a
            # USB bridge that won't answer until it spins up.
            prev = self.state["last_awake"].get(serial_no, "o")
            code = prev if prev in ("w", "b") else "s"
            return code, reasons + [f"unreadable but present, treating as asleep ({n} in a row)"]
        if n < FAILURES_BEFORE_UNKNOWN:
            code = self.shown.get(serial_no, "-")
            return code, reasons + [f"failed {n} of {FAILURES_BEFORE_UNKNOWN} before showing unknown"]
        return "u", reasons + [f"failed {n} checks in a row"]

    def check_drive(self, drive, present_disks=None):
        code, reasons = self._check_drive(drive, present_disks)
        self.shown[drive["serial"]] = code
        return code, reasons

    def _check_drive(self, drive, present_disks):
        data = run_smartctl(self.cfg, "-a", "-n", "standby", drive["dev"])
        serial_no = drive["serial"]
        present = None
        if present_disks is not None and drive["index"] is not None:
            present = f"PhysicalDrive{drive['index']}" in present_disks

        if data and not health.is_asleep(data):
            got = str(data.get("serial_number", "")).strip()
            if got and got != serial_no:
                # The device names moved (a drive was added or removed): this is a
                # different disk now. Rediscovery on the next check sorts it out.
                self.known.pop(serial_no, None)
                return self.tolerate(serial_no, None, [f"{drive['dev']} is now {got}"])
        if data is None:
            return self.tolerate(serial_no, present, ["smartctl could not read the drive"])

        baselines = self.state["baselines"]
        if data and not health.is_asleep(data):
            fresh = health.baseline_from(data)
            base = baselines.setdefault(serial_no, {})
            for k, v in fresh.items():
                base.setdefault(k, v)  # new attributes join the baseline, old ones stay
        code, reasons = health.evaluate(
            data, baselines.get(serial_no, {}), self.cfg["temp_warn_c"], self.cfg["temp_bad_c"])
        last = self.state["last_awake"]
        if code == "u":
            # smartctl answered but returned no attributes: same treatment as no answer
            return self.tolerate(serial_no, present, reasons)
        if code == "s":
            # A sleeping drive keeps showing its last warning, so problems don't hide.
            prev = last.get(serial_no, "o")
            if prev in ("w", "b"):
                code, reasons = prev, ["asleep; last check: " + prev]
        else:
            last[serial_no] = code
        self.failures[serial_no] = 0
        return code, reasons

    def smart_loop(self, stop):
        while not stop.is_set():
            try:
                self.check_once()
            except Exception:
                log.exception("SMART check failed")
            stop.wait(self.cfg["smart_interval_s"])

    def run(self):
        stop = threading.Event()
        threading.Thread(target=self.smart_loop, args=(stop,), daemon=True).start()
        display = Display(self.cfg)
        prev_io = {}
        last_health = 0.0
        was_active = False
        period = 1.0 / ACTIVITY_HZ
        try:
            while True:
                if not display.port:
                    if not display.connect():
                        time.sleep(10)
                        continue
                    last_health = 0.0

                now = time.monotonic()
                with self.lock:
                    bays, codes = list(self.bays), list(self.codes)

                if now - last_health >= HEALTH_RESEND_S:
                    display.send("H " + " ".join(codes))
                    last_health = now

                io = psutil.disk_io_counters(perdisk=True) or {}
                levels = []
                for drive in bays:
                    known = isinstance(drive, dict) and drive["index"] is not None
                    key = f"PhysicalDrive{drive['index']}" if known else None
                    cur = io.get(key)
                    old = prev_io.get(key)
                    if cur and old:
                        moved = (cur.read_bytes - old.read_bytes) + (cur.write_bytes - old.write_bytes)
                        levels.append(activity_level(moved / period))
                    else:
                        levels.append(0)
                prev_io = io

                active = any(levels)
                if active or was_active:
                    display.send("A " + " ".join(str(v) for v in levels))
                was_active = active

                time.sleep(max(0.0, period - (time.monotonic() - now)))
        finally:
            stop.set()


def activity_level(bytes_per_s):
    """LED brightness for a transfer rate: any I/O is clearly visible, 100 MB/s+ is full."""
    if bytes_per_s <= 0:
        return 0
    lo, hi = 16e3, 100e6
    t = (math.log10(max(bytes_per_s, lo)) - math.log10(lo)) / (math.log10(hi) - math.log10(lo))
    return int(70 + 185 * min(t, 1.0))


# ---------------------------------------------------------------- CLI

def cmd_list(cfg, state_path):
    state = load_json(state_path, {"baselines": {}})
    drives = discover(cfg)
    if not drives:
        print("smartctl found no drives. Is it installed, and is this an admin prompt?")
        return
    bays = assign_bays(cfg, drives)
    for d in drives:
        bay = next((f"bay {i + 1}" for i, b in enumerate(bays) if b is d), "-")
        data = run_smartctl(cfg, "-a", "-n", "standby", d["dev"])
        code, reasons = health.evaluate(
            data, state["baselines"].get(d["serial"], {}), cfg["temp_warn_c"], cfg["temp_bad_c"])
        kind = "HDD" if d["hdd"] else "SSD"
        print(f"{d['dev']:9} {bay:6} {kind} {d['size_tb']:>5} TB  {d['model']}  serial {d['serial']}")
        print(f"          health {code}: {'; '.join(reasons) or 'ok'}")


def cmd_ack(cfg, state_path):
    state = load_json(state_path, {"baselines": {}, "last_awake": {}})
    for d in assign_bays(cfg, discover(cfg)):
        if not isinstance(d, dict):
            continue
        data = run_smartctl(cfg, "-a", d["dev"])  # wakes the drive on purpose
        if data:
            state["baselines"][d["serial"]] = health.baseline_from(data)
            state.setdefault("last_awake", {}).pop(d["serial"], None)
            print(f"baseline reset for {d['model']} {d['serial']}")
    save_json(state_path, state)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", type=Path, default=HERE / "config.json")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--ack", action="store_true")
    ap.add_argument("--test", action="store_true")
    args = ap.parse_args()

    cfg = load_config(args.config)
    state_path = DATA_DIR / "state.json"

    handlers = [logging.StreamHandler(sys.stdout)] if sys.stdout else []
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    handlers.append(logging.handlers.RotatingFileHandler(
        DATA_DIR / "drivelights.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8"))
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(message)s")

    if args.list:
        cmd_list(cfg, state_path)
    elif args.ack:
        cmd_ack(cfg, state_path)
    elif args.test:
        d = Display(cfg)
        print("lamp test sent" if d.connect() and d.send("T") else "display not found")
    else:
        Agent(cfg, state_path).run()


if __name__ == "__main__":
    main()
