import unittest
from unittest import mock

from zeuscast.device import DeviceDisconnected, DeviceError
from zeuscast.digital import (
    BLANK,
    CMD_INFO,
    CMD_UPDATE,
    DIGITAL_MODELS,
    DigitalDisplay,
    DigitalRunner,
    encode_report,
    parse_reply,
    pick_fan,
    rpm_digits,
    temperature_digits,
)

MODEL = DIGITAL_MODELS[0xB53C]


class FakeDigitalDisplay:
    """Imitates the B53C's side of hidraw: one reply per report, echoing unit and mode."""

    def __init__(self, silent=False):
        self.silent = silent
        self.reports: list[bytes] = []
        self.celsius = 0
        self.mode = 0
        self.fail = False

    def write(self, data):
        if self.fail:
            raise OSError("device unplugged")
        assert len(data) == 65 and data[0] == 0, "hidraw writes are report ID 0 + 64 bytes"
        assert data[13] == sum(data[:13]) & 0xFF, "bad checksum"
        report = bytes(data[1:])
        self.reports.append(report)
        if report[2] == CMD_UPDATE:
            self.celsius, self.mode = report[8], report[10]

    def read(self, timeout):
        if self.silent:
            return None
        reply = bytearray(64)
        reply[:8] = bytes([0x3A, 0xB5, 0x01, 1, 1, self.celsius, int(self.mode == 0), int(self.mode == 1)])
        reply[8] = sum(reply[:8]) & 0xFF
        return bytes(reply)

    def close(self):
        pass

    def shown(self):
        """(digits, dot, celsius, cpu_icon, mode, flashing) of the last update."""
        r = self.reports[-1]
        return tuple(r[3:7]), r[7], r[8], r[9], r[10], r[11]


class WireFormatTests(unittest.TestCase):
    def test_info_request_matches_zeus_cast(self):
        # WriteFirstOutputData: 00 3A B5 FF 20 20 20 20 00 01 01 00 00 CS
        report = encode_report(CMD_INFO, cpu_icon=True)
        expected = bytes([0, 0x3A, 0xB5, 0xFF, 32, 32, 32, 32, 0, 1, 1, 0, 0])
        self.assertEqual(report[:13], expected)
        self.assertEqual(report[13], sum(expected) & 0xFF)
        self.assertEqual(len(report), 65)
        self.assertEqual(report[14:], bytes(51))

    def test_parse_reply(self):
        reply = bytes.fromhex("3ab5010101000100f3") + bytes(55)  # captured from real hardware
        info = parse_reply(reply)
        self.assertEqual(info.firmware, "1.1")
        self.assertFalse(info.celsius)
        self.assertTrue(info.cpu_mode)
        self.assertFalse(info.fan_mode)
        self.assertIsNone(parse_reply(bytes(64)))

    def test_temperature_digits(self):
        self.assertEqual(temperature_digits(42.0), (BLANK, 4, 2, 0))
        self.assertEqual(temperature_digits(105.27), (1, 0, 5, 3))
        self.assertEqual(temperature_digits(5.3), (BLANK, BLANK, 5, 3))
        self.assertEqual(temperature_digits(0), (BLANK, BLANK, 0, 0))
        self.assertEqual(temperature_digits(50, fahrenheit=True), (1, 2, 2, 0))
        self.assertEqual(temperature_digits(9999), (9, 9, 9, 9))
        self.assertEqual(temperature_digits(None), (BLANK,) * 4)

    def test_rpm_digits(self):
        self.assertEqual(rpm_digits(1234), (1, 2, 3, 4))
        self.assertEqual(rpm_digits(860.4), (BLANK, 8, 6, 0))
        self.assertEqual(rpm_digits(0), (BLANK, BLANK, BLANK, 0))
        self.assertEqual(rpm_digits(12000), (9, 9, 9, 9))
        self.assertEqual(rpm_digits(None), (BLANK,) * 4)

    def test_pick_fan(self):
        fans = {"cpu_fan": 900, "chassis 1": 1200}
        self.assertEqual(pick_fan(fans, None), 1200)
        self.assertEqual(pick_fan(fans, "CPU"), 900)
        self.assertEqual(pick_fan(fans, "pump"), 1200)
        self.assertIsNone(pick_fan({}, None))


class DigitalDisplayTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeDigitalDisplay()
        self.display = DigitalDisplay("/dev/fake", MODEL, transport=self.fake)

    def test_hello(self):
        info = self.display.hello()
        self.assertEqual(info.firmware, "1.1")
        self.assertEqual(self.fake.reports[0][2], CMD_INFO)

    def test_hello_without_reply_fails(self):
        display = DigitalDisplay("/dev/fake", MODEL, transport=FakeDigitalDisplay(silent=True))
        with self.assertRaises(DeviceError):
            display.hello()

    def test_show_temperature(self):
        self.display.show_temperature(42.0)
        self.assertEqual(self.fake.shown(), ((BLANK, 4, 2, 0), 1, 1, 1, 0, 0))

    def test_show_temperature_fahrenheit_flashing(self):
        self.display.show_temperature(50.0, fahrenheit=True, flashing=True)
        self.assertEqual(self.fake.shown(), ((1, 2, 2, 0), 1, 0, 1, 0, 1))

    def test_missing_temperature_is_blank_without_dot(self):
        self.display.show_temperature(None)
        self.assertEqual(self.fake.shown()[:2], ((BLANK,) * 4, 0))

    def test_show_rpm(self):
        self.display.show_rpm(1234)
        self.assertEqual(self.fake.shown(), ((1, 2, 3, 4), 0, 0, 0, 1, 0))

    def test_write_failure_is_a_disconnect(self):
        self.fake.fail = True
        with self.assertRaises(DeviceDisconnected):
            self.display.show_rpm(1)


class DigitalRunnerTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeDigitalDisplay()
        opener = mock.patch.object(
            DigitalDisplay, "open_first", side_effect=lambda path=None: DigitalDisplay("/dev/fake", MODEL, self.fake)
        )
        opener.start()
        self.addCleanup(opener.stop)
        self.settings = {"mode": "cpu", "fan": None, "alert_temp": None, "fahrenheit": False}
        self.statuses: list[tuple[bool, str]] = []
        self.temp = 61.5
        self.runner = DigitalRunner(
            lambda: self.settings,
            on_status=lambda *s: self.statuses.append(s),
            cpu_temp=lambda: self.temp,
            fans=lambda: {"cpu_fan": 1500, "sys": 700},
        )

    def test_connect_then_show_cpu_temperature(self):
        self.assertTrue(self.runner.connect())
        self.assertTrue(self.statuses[-1][0])
        self.assertIn("firmware 1.1", self.statuses[-1][1])
        self.runner.update()
        self.assertEqual(self.fake.shown(), ((BLANK, 6, 1, 5), 1, 1, 1, 0, 0))

    def test_alert_flashes_at_threshold(self):
        self.runner.connect()
        self.settings["alert_temp"] = 80
        self.runner.update()
        self.assertEqual(self.fake.shown()[5], 0)
        self.temp = 80.0
        self.runner.update()
        self.assertEqual(self.fake.shown()[5], 1)

    def test_fan_mode_uses_named_fan(self):
        self.runner.connect()
        self.settings.update(mode="fan", fan="sys")
        self.runner.update()
        self.assertEqual(self.fake.shown(), ((BLANK, 7, 0, 0), 0, 0, 0, 1, 0))

    def test_no_display_reports_not_found(self):
        with mock.patch.object(DigitalDisplay, "open_first", side_effect=DeviceError("No display")):
            self.assertFalse(self.runner.connect())
        self.assertEqual(self.statuses[-1], (False, "No display"))

    def test_unplug_drops_and_reconnects(self):
        self.runner.connect()
        self.fake.fail = True
        with self.assertRaises(DeviceDisconnected):
            self.runner.update()
        self.runner._drop("gone")
        self.assertIsNone(self.runner.display)
        self.fake.fail = False
        self.assertTrue(self.runner.connect())


if __name__ == "__main__":
    unittest.main()
