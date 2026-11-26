# DriveLights

Front-panel lights for the two 8 TB drives in the 10" rack. Each bay gets:

- **an activity LED** (3 mm), flickering with live disk I/O; brighter means more throughput
- **an RGB LED** (5 mm PL9823), showing SMART health

A Wemos D1 mini in the rack drives the LEDs. It's connected by USB to **Neuromancer**, where
`agent/drivelights.py` reads SMART with smartctl and the I/O counters with psutil.

## What the RGB LED means

| Light | Meaning |
|---|---|
| Steady green | Healthy |
| Very dim green | Drive asleep (standby), last check was fine |
| Steady amber | Worth a look: a few reallocated sectors that aren't growing, CRC errors rising (usually the cable, adapter or 12 V brick, not the disk), command timeouts rising, or 46 °C+ |
| Blinking red | Back it up: pending or uncorrectable sectors, reallocated sectors growing, a failed self-test, SMART FAILED, or 55 °C+ |
| Purple | smartctl couldn't read this drive (unplugged, or the bridge isn't passing SMART through) |
| Slow blue breathing (both bays) | No data from Neuromancer for 30 s: PC off or asleep, or the agent isn't running |

"Rising" means compared with the counters when the drive was first seen. A sleeping drive keeps
showing amber or red if that's what its last check said. After you've dealt with a warning (e.g.
replaced a cable), reset the baseline with `drivelights.py --ack`.

## Wiring (D1 mini)

```
D5 (GPIO14) ── 220–330 Ω ── activity LED bay 1 (+) ── (−) GND
D6 (GPIO12) ── 220–330 Ω ── activity LED bay 2 (+) ── (−) GND
D4 (GPIO2)  ── 330 Ω ── DIN  RGB LED 1  DOUT ── DIN  RGB LED 2
5V ──┬── VDD of both RGB LEDs
     └── 100 µF ── GND        (cap close to the LEDs)
```

PL9823 pinout, flat side on the left, from that side: DIN, VDD (5 V), GND, DOUT. The longest leg is VDD.
Check the datasheet for your batch, since clones vary.

- D4 is fixed: it's the only pin the firmware's glitch-free LED driver (NeoPixelBus UART1) can use.
  The D1 mini's own blue LED is on that pin and will blink faintly when colors change.
- The D1 mini outputs 3.3 V data into 5 V LEDs. It usually works over short wires. If the RGB
  LEDs flicker or show wrong colors, add a 74AHCT125 level shifter on the data line.
- For WS2812B/SK6812 LEDs instead of PL9823, change `NeoRgbFeature` to `NeoGrbFeature` in
  `firmware/src/main.cpp`.
- Power comes from Neuromancer's USB port. Two LEDs draw well under 100 mA.

## Setup

### 1. Flash the D1 mini

```powershell
cd firmware
pio run -t upload
```

On power-up it runs a lamp test (red, green, blue, with the activity LEDs on), then breathes blue
until the agent connects.

### 2. Install the agent on Neuromancer

Copy the `agent` folder to Neuromancer (e.g. `C:\DriveLights`) and run this in an **admin** PowerShell there:

```powershell
.\install.ps1
```

This installs smartmontools if needed, creates a Python environment, writes `config.json`, and
registers a `DriveLights` scheduled task. The task runs as SYSTEM at boot and restarts if it crashes.

### 3. Pin the drives to their bays

By default the first two spinning drives smartctl finds become bays 1 and 2. To fix the order:

```powershell
.venv\Scripts\python.exe drivelights.py --list
```

Copy the two serial numbers, left bay first, into `"bays"` in `config.json`. Then restart the task:

```powershell
Restart-ScheduledTask DriveLights
```

`--list` also shows each drive's current health and the reasons, which is the quickest way to see
*why* a light is amber.

## Settings (`agent/config.json`)

| Key | Default | |
|---|---|---|
| `bays` | `[]` | Drive serials, left to right |
| `port` | `""` | COM port; empty auto-detects CH340/CP210x/FTDI boards that answer as DriveLights |
| `smartctl_args` | `[]` | e.g. `["-d", "sat"]` if smartctl can't auto-detect the USB bridge |
| `smart_interval_s` | `300` | How often SMART is read. Sleeping drives are skipped (`-n standby`), not woken |
| `temp_warn_c` / `temp_bad_c` | `46` / `55` | Temperature thresholds |
| `brightness` | `160` | RGB brightness ceiling, 0–255 |

Log: `%ProgramData%\DriveLights\drivelights.log`. Baselines: `%ProgramData%\DriveLights\state.json`.

## Serial protocol

115200 baud, one line per command. Handy for testing from `pio device monitor`.

| Command | |
|---|---|
| `?` | Replies `DRIVELIGHTS <version> <bays>` |
| `A 200 0` | Activity brightness per bay (0–255); held for 120 ms |
| `H o w` | Health per bay: `o` ok, `w` warn, `b` bad, `s` asleep, `u` unknown. Must repeat within 30 s |
| `L 160` | RGB brightness ceiling |
| `T` | Lamp test |

## Tests

```powershell
cd agent
python -m unittest test_health
```
