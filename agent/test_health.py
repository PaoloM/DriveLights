"""Run with:  python -m unittest test_health"""

import unittest

import health


def drive(attrs=None, temp=34, passed=True, test_passed=None):
    data = {
        "smart_status": {"passed": passed},
        "temperature": {"current": temp},
        "ata_smart_attributes": {"table": [
            {"id": k, "raw": {"value": v}} for k, v in (attrs or {}).items()
        ]},
    }
    if test_passed is not None:
        data["ata_smart_self_test_log"] = {"standard": {"table": [
            {"status": {"passed": test_passed, "string": "Completed: read failure"}}]}}
    return data


HEALTHY = {5: 0, 9: 21000, 187: 0, 188: 0, 193: 4100, 194: 34, 197: 0, 198: 0, 199: 0}


class Evaluate(unittest.TestCase):
    def code(self, data, baseline=None):
        return health.evaluate(data, baseline or health.baseline_from(data))[0]

    def test_healthy_drive_is_ok(self):
        self.assertEqual(self.code(drive(HEALTHY)), "o")

    def test_smartctl_failure_is_unknown(self):
        self.assertEqual(health.evaluate(None, {})[0], "u")

    def test_no_attributes_is_unknown(self):
        self.assertEqual(health.evaluate({"smart_status": {"passed": True}}, {})[0], "u")

    def test_standby_is_asleep(self):
        data = {"smartctl": {"messages": [{"string": "Device is in STANDBY mode, exit(2)"}]}}
        self.assertEqual(health.evaluate(data, {})[0], "s")

    def test_pending_sectors_are_bad(self):
        self.assertEqual(self.code(drive({**HEALTHY, 197: 8})), "b")

    def test_uncorrectable_sectors_are_bad(self):
        self.assertEqual(self.code(drive({**HEALTHY, 198: 1})), "b")

    def test_stable_reallocated_sectors_warn(self):
        self.assertEqual(self.code(drive({**HEALTHY, 5: 16})), "w")

    def test_growing_reallocated_sectors_are_bad(self):
        base = health.baseline_from(drive({**HEALTHY, 5: 16}))
        self.assertEqual(self.code(drive({**HEALTHY, 5: 24}), base), "b")

    def test_crc_errors_rising_warn(self):
        base = health.baseline_from(drive({**HEALTHY, 199: 3}))
        code, reasons = health.evaluate(drive({**HEALTHY, 199: 5}), base)
        self.assertEqual(code, "w")
        self.assertIn("cable", reasons[0])

    def test_old_crc_errors_are_ok(self):
        self.assertEqual(self.code(drive({**HEALTHY, 199: 3})), "o")

    def test_temperatures(self):
        self.assertEqual(self.code(drive(HEALTHY, temp=47)), "w")
        self.assertEqual(self.code(drive(HEALTHY, temp=56)), "b")

    def test_failed_self_test_is_bad(self):
        self.assertEqual(self.code(drive(HEALTHY, test_passed=False)), "b")

    def test_smart_failed_is_bad(self):
        self.assertEqual(self.code(drive(HEALTHY, passed=False)), "b")

    def test_worst_reason_wins(self):
        base = health.baseline_from(drive(HEALTHY))
        data = drive({**HEALTHY, 199: 2, 197: 1}, temp=48)
        code, reasons = health.evaluate(data, base)
        self.assertEqual(code, "b")
        self.assertEqual(len(reasons), 3)


class Activity(unittest.TestCase):
    def test_levels(self):
        import importlib, sys, types
        # drivelights imports psutil/serial; stub them so this runs anywhere
        for name in ("psutil", "serial", "serial.tools", "serial.tools.list_ports"):
            sys.modules.setdefault(name, types.ModuleType(name))
        dl = importlib.import_module("drivelights")
        self.assertEqual(dl.activity_level(0), 0)
        self.assertEqual(dl.activity_level(1), 70)
        self.assertEqual(dl.activity_level(500e6), 255)
        self.assertLess(dl.activity_level(1e6), dl.activity_level(50e6))
        self.assertEqual(dl.physical_drive_index("/dev/sdc"), 2)
        self.assertIsNone(dl.physical_drive_index("/dev/nvme0"))

    def test_bays(self):
        import importlib, sys, types
        for name in ("psutil", "serial", "serial.tools", "serial.tools.list_ports"):
            sys.modules.setdefault(name, types.ModuleType(name))
        dl = importlib.import_module("drivelights")
        ssd = {"serial": "S0", "hdd": False}
        a, b, c = ({"serial": s, "hdd": True} for s in ("A", "B", "C"))
        drives = [ssd, a, b, c]

        # auto: spinning drives only, rest of the 4 bays empty
        self.assertEqual(dl.assign_bays({"bays": []}, drives), [a, b, c, None])
        # configured: order kept, "" is an empty bay, unplugged drive is MISSING
        self.assertEqual(dl.assign_bays({"bays": ["C", "", "X"]}, drives),
                         [c, None, dl.MISSING, None])


if __name__ == "__main__":
    unittest.main()
