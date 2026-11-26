"""Turns smartctl JSON output into a bay light state.

Pure functions only, so the rules can be tested without drives attached.

Codes (match the firmware's H command):
    o  ok        nothing worrying
    w  warn      worth a look, e.g. a cable problem or a drive running warm
    b  bad       the drive is losing sectors or failed a check: back it up
    s  asleep    the drive is in standby and wasn't read
    u  unknown   smartctl couldn't read the drive
"""

# Counters where any growth since the baseline matters. The baseline is set when a
# drive is first seen and reset with `drivelights.py --ack`.
WATCHED = {
    5: "reallocated sectors",
    187: "reported uncorrectable errors",
    188: "command timeouts",
    199: "UDMA CRC errors (cable/adapter)",
}

SEVERITY = {"o": 0, "s": 0, "u": 1, "w": 2, "b": 3}


def worst(a, b):
    return a if SEVERITY[a] >= SEVERITY[b] else b


def attributes(data):
    """Raw attribute values keyed by ID, e.g. {5: 0, 194: 34, ...}."""
    table = ((data or {}).get("ata_smart_attributes") or {}).get("table") or []
    out = {}
    for row in table:
        try:
            out[int(row["id"])] = int(row["raw"]["value"])
        except (KeyError, TypeError, ValueError):
            continue
    return out


def is_asleep(data):
    """True when smartctl skipped the drive because of -n standby."""
    if data.get("ata_smart_attributes") or data.get("nvme_smart_health_information_log"):
        return False
    for msg in (data.get("smartctl") or {}).get("messages") or []:
        text = str(msg.get("string", "")).upper()
        if "STANDBY" in text or "SLEEP" in text:
            return True
    return False


def baseline_from(data):
    attrs = attributes(data)
    return {str(k): attrs[k] for k in WATCHED if k in attrs}


def evaluate(data, baseline, temp_warn=46, temp_bad=55):
    """Returns (code, reasons) for one drive.

    data:     parsed `smartctl -j -a -n standby` output, or None if smartctl failed
    baseline: dict of str(attribute id) -> raw value from when the drive was first seen
    """
    if data is None:
        return "u", ["smartctl could not read the drive"]
    if is_asleep(data):
        return "s", ["asleep"]

    code, reasons = "o", []

    def flag(level, why):
        nonlocal code
        code = worst(code, level)
        reasons.append(why)

    status = data.get("smart_status") or {}
    if status.get("passed") is False:
        flag("b", "drive reports SMART overall-health FAILED")

    attrs = attributes(data)
    nvme = data.get("nvme_smart_health_information_log")

    if not attrs and not nvme:
        return "u", ["no SMART attributes returned (check the USB bridge / -d option)"]

    if attrs.get(197, 0) > 0:
        flag("b", f"{attrs[197]} pending sectors (197)")
    if attrs.get(198, 0) > 0:
        flag("b", f"{attrs[198]} offline uncorrectable sectors (198)")

    for attr_id, name in WATCHED.items():
        if attr_id not in attrs:
            continue
        base = baseline.get(str(attr_id))
        if base is not None and attrs[attr_id] > base:
            level = "b" if attr_id == 5 else "w"
            flag(level, f"{name} rose from {base} to {attrs[attr_id]} ({attr_id})")

    if attrs.get(5, 0) > 0 and code == "o":
        flag("w", f"{attrs[5]} reallocated sectors, stable (5)")

    if nvme:
        if nvme.get("critical_warning", 0):
            flag("b", f"NVMe critical warning {nvme['critical_warning']}")
        if nvme.get("media_errors", 0):
            flag("b", f"{nvme['media_errors']} NVMe media errors")

    temp = (data.get("temperature") or {}).get("current")
    if temp is not None:
        if temp >= temp_bad:
            flag("b", f"temperature {temp} C")
        elif temp >= temp_warn:
            flag("w", f"temperature {temp} C")

    tests = (((data.get("ata_smart_self_test_log") or {}).get("standard") or {}).get("table")) or []
    if tests:
        latest = tests[0].get("status") or {}
        if latest.get("passed") is False:
            flag("b", f"last self-test: {latest.get('string', 'failed')}")

    return code, reasons
