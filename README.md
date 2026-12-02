# DriveLights

Front-panel lights for up to four drives in the 10" rack: one RGB pixel per bay, cut from a 5 V
WS2812B-type strip. It stays dark while everything is fine, so it only catches your eye when a
drive is busy or something is wrong.

A Wemos D1 mini in the rack drives the pixels. It's plugged into the Proxmox host (the
ThinkCentre m920q) alongside the drives' USB adapters, and Proxmox passes all of them through to
**freeside**, a Windows VM. On freeside, `agent/drivelights.py` reads SMART with smartctl and the
I/O counters with psutil.

## What the lights mean

| Light | Meaning |
|---|---|
| Off | Healthy and idle, asleep, or no drive in this bay |
| Flickering blue | Reading or writing. The busier the drive, the more it's lit |
| Solid red | Back it up: pending or uncorrectable sectors, reallocated sectors growing, a failed self-test, SMART FAILED, or 55 °C+ |
| Solid amber | Worth a look: a few reallocated sectors that aren't growing, CRC errors rising (usually the cable, adapter or 12 V brick, not the disk), command timeouts rising, or 46 °C+ |
| Solid purple | smartctl couldn't read this drive, or a drive listed in `config.json` isn't connected |
| Faint white breathing (every bay) | No data from freeside for 30 s: the VM is off or rebooting, or the agent isn't running |

A busy drive with a fault flickers between blue and red, then settles on red when it goes idle.

"Rising" means compared with the counters when the drive was first seen. A sleeping drive keeps
showing amber or red if that's what its last check said. After you've dealt with a warning (e.g.
replaced a cable), reset the baseline with `drivelights.py --ack`.

## Wiring (D1 mini)

```
D4 (GPIO2) ── 330 Ω ── I [bay 1] O ── I [bay 2] O ── I [bay 3] O ── I [bay 4]
5V ──┬── + of every pixel
     └── 100 µF ── GND        (cap close to the first pixel)
GND ──── G of every pixel
```

The pixels form one chain in bay order: the first one on the chain is bay 1. If you only fit two
or three bays now, end the chain early. The firmware doesn't care, and you can extend it later.

**Cutting pixels from the strip.** Use a 5 V strip with the chip inside each 5050 LED and a cut line
between every pixel. Each pixel has three pads per side: `+` (5 V), `G` (GND), and `I`/`O` for
data in and out.

- **Follow the arrows.** Data enters at the `I` side. Wire D4 to bay 1's `I`, bay 1's `O` to
  bay 2's `I`, and so on. `+` and `G` go to every pixel.
- **Cut through the middle of the copper pads**, so each pixel keeps half a pad on both sides to
  solder to. Each pixel keeps its own small capacitor, so no extra parts are needed per pixel.
- **Mounting:** the pixel is a flat 5×5 mm square. Glue it to the back of the front panel behind a
  5 mm hole, ideally with a short piece of clear acrylic rod or a printed clear/white diffuser in the
  hole, so it reads as a round dot rather than a bare LED.
- **Color order:** WS2812B is GRB, which is the firmware default. The power-up lamp test should go
  red, green, blue. If it doesn't, change `NeoGrbFeature` in `firmware/src/main.cpp` to
  `NeoRgbFeature` (through-hole WS2811 / PL9823) or `NeoBrgFeature`.
- Through-hole 5 V WS2811/PL9823 LEDs (5 mm with a chip inside) also work. Use `NeoRgbFeature`
  for them.
- D4 is fixed: it's the only pin the firmware's glitch-free LED driver (NeoPixelBus UART1) can use.
  The D1 mini's own blue LED is on that pin and will blink faintly when colors change.
- The D1 mini outputs 3.3 V data into 5 V pixels. It usually works over short wires. If the pixels
  flicker randomly or show wrong colors, add a 74AHCT125 level shifter on the data line.
- Power comes from the m920q's USB port, so the board stays lit (breathing white) while freeside is down. Four pixels draw well under 100 mA at the default brightness.

## Parts (four bays)

| Part | Qty |
|---|---|
| Wemos D1 mini | 1 |
| Pixels cut from a 5 V WS2812B-type strip | 4 (+ spares) |
| 330 Ω resistor (data line) | 1 |
| 100 µF electrolytic capacitor, 10 V+ | 1 |
| 74AHCT125 level shifter (only if the pixels misbehave) | 0–1 |

## Setup

### 1. Flash the D1 mini

```powershell
cd firmware
pio run -t upload
```

On power-up every pixel flashes red, green, blue, then breathes faint white until the agent connects.

### 2. Pass the drives and the board through to freeside

On the Proxmox host shell, list the USB devices:

```sh
lsusb
lsusb -t
```

The drive adapters show up as `174c:55aa ASMedia` (one per drive) and the D1 mini as
`1a86:7523 QinHeng CH340` (or `10c4:ea60` for a CP210x clone).

**Pass them through by port, not by ID.** All the drive adapters share one ID, and an ID-based
mapping only grabs one of them. In the Proxmox web UI: freeside → Hardware → Add → USB Device →
**Use USB Port**, once per adapter and once for the D1 mini. Tick **Use USB3** for the drive
adapters. The same from the shell, with your VM ID and the bus-port paths `lsusb -t` shows:

```sh
qm set <vmid> -usb0 host=2-1,usb3=1     # drive adapter, bay 1
qm set <vmid> -usb1 host=2-2,usb3=1     # drive adapter, bay 2
qm set <vmid> -usb2 host=1-3            # D1 mini
```

Keep each device in the same physical port afterwards, since the mapping follows the port.
USB passthrough changes need the VM to be shut down and started again (not just rebooted from
inside Windows).

Then check inside freeside, in PowerShell:

```powershell
Get-Disk | Select-Object Number, FriendlyName, BusType, Size
```

The 8 TB drives must show **BusType USB** with their real model names. If they show as
`QEMU HARDDISK` (BusType SCSI or SATA), they're attached as virtual disks
(`qm set ... -scsi1 /dev/disk/by-id/...`), and SMART can't reach them. Remove those disks
from the VM and use USB passthrough instead.

If a drive disconnects under load or `--list` shows CRC errors (199) rising with no cable
problem, the emulated USB controller may not be handling the adapter's UAS mode well. The more
robust fix is passing the m920q's whole USB controller through with PCIe passthrough, but that
takes every USB port away from the host.

### 3. Install the agent on freeside

Copy the `agent` folder to freeside (e.g. `C:\DriveLights`) and run this in an **admin** PowerShell there:

```powershell
.\install.ps1
```

This installs smartmontools if needed, creates a Python environment, writes `config.json`, and
registers a `DriveLights` scheduled task. The task runs as SYSTEM at boot and restarts if it crashes.

### 4. Pin the drives to their bays

By default the first spinning drives smartctl finds (up to four) fill the bays in device order,
which can change when you replug drives. To fix the order:

```powershell
.venv\Scripts\python.exe drivelights.py --list
```

Copy the serial numbers, left bay first, into `"bays"` in `config.json`. Use `""` for a bay that's
empty for now, e.g. `["ZR5ABC12", "ZR5DEF34", "", ""]`. A configured drive that isn't connected
shows purple, so an unplugged drive stands out. Then restart the task:

```powershell
Stop-ScheduledTask DriveLights; Start-ScheduledTask DriveLights
```

`--list` also shows each drive's current health and the reasons, which is the quickest way to see
*why* a light is amber.

## Settings (`agent/config.json`)

| Key | Default | |
|---|---|---|
| `bays` | `[]` | Up to 4 drive serials, left to right; `""` for an empty bay |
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
| `A 200 0 0 0` | Activity level per bay (0–255): how much of the time the blue flicker is lit; held for 120 ms |
| `H o w - -` | Health per bay: `o` ok, `w` warn, `b` bad, `s` asleep, `u` unknown, `-` no drive. Missing bays count as `-`. Must repeat within 30 s |
| `L 160` | RGB brightness ceiling |
| `T` | Lamp test |

## Tests

```powershell
cd agent
python -m unittest test_health
```
