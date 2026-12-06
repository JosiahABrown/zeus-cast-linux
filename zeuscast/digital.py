"""Driver for GAMDIAS "Digital Display" coolers: a 4-digit readout behind a raw HID interface.

Recovered from ZEUS CAST 3.4.1.2 (``ZEUS_CAST.Page.ChioneDigitalDisplay.HIDB53CII``).
Unlike the LCD models these show no pictures: the PC keeps sending the CPU
temperature (or a fan's RPM) and the cooler shows it.

Every message is one 64-byte output report (no report IDs, so hidraw wants a
leading 0x00)::

    3A B5 | CMD | D1 D2 D3 D4 | DOT | UNIT | CPU | MODE | FLASH | CHECKSUM | 00...

* ``CMD`` 0xFF asks for device info (sent once after opening), 0x01 updates the display.
* ``D1..D4`` are digit values 0-9, or 0x20 for a blank.
* ``DOT`` lights the decimal point (``xx.x``); ``UNIT`` is 1 for °C, 0 for °F.
* ``CPU`` lights the CPU icon; ``MODE`` is 0 for CPU temperature, 1 for fan RPM.
* ``FLASH`` makes the digits blink.
* ``CHECKSUM`` is the low byte of the sum of the report ID (0) and the 12 bytes before it.

The cooler answers every report with ``3A B5 01 FW_HI FW_LO UNIT CPU FAN CHECKSUM``,
echoing the unit and mode it is now in. ZEUS CAST refreshes every 250 ms.
"""

from __future__ import annotations

import glob
import logging
import os
import select
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .device import VENDOR_ID, DeviceDisconnected, DeviceError, DeviceNotFound, DeviceUnavailable

log = logging.getLogger(__name__)

HEADER = (0x3A, 0xB5)
CMD_INFO = 0xFF
CMD_UPDATE = 0x01
BLANK = 0x20
REPORT_SIZE = 64
RESPONSE_TIMEOUT = 0.5
UPDATE_INTERVAL = 0.25  # what ZEUS CAST uses
RECONNECT_DELAY = 3.0
MODES = ("cpu", "fan")


@dataclass(frozen=True)
class DigitalModel:
    product_id: int
    name: str


DIGITAL_MODELS = {model.product_id: model for model in (DigitalModel(0xB53C, "GAMDIAS CHIONE Digital Display"),)}


@dataclass
class DigitalPort:
    path: str
    model: DigitalModel


@dataclass
class DigitalInfo:
    firmware: str
    celsius: bool
    cpu_mode: bool
    fan_mode: bool


# Wire format


def checksum(report: bytes) -> int:
    """Sum of the report ID byte and the 12 bytes after it (ZEUS CAST's GetCSValue)."""
    return sum(report[:13]) & 0xFF


def encode_report(
    command: int,
    digits: tuple[int, int, int, int] = (BLANK,) * 4,
    dot: bool = False,
    celsius: bool = True,
    cpu_icon: bool = False,
    mode: str = "cpu",
    flashing: bool = False,
) -> bytes:
    """A 65-byte hidraw write: report ID 0 followed by the 64-byte report."""
    report = bytearray(REPORT_SIZE + 1)
    report[1:13] = bytes(
        [*HEADER, command, *digits, int(dot), int(celsius), int(cpu_icon), MODES.index(mode), int(flashing)]
    )
    report[13] = checksum(report)
    return bytes(report)


def parse_reply(data: bytes) -> DigitalInfo | None:
    """Decode a 64-byte input report (hidraw strips the report ID on reads)."""
    if len(data) < 9 or tuple(data[:2]) != HEADER:
        return None
    if (sum(data[:8]) & 0xFF) != data[8]:
        log.debug("Digital display reply with a bad checksum: %s", data[:9].hex(" "))
    return DigitalInfo(
        firmware=f"{data[3]}.{data[4]}",
        celsius=bool(data[5]),
        cpu_mode=bool(data[6]),
        fan_mode=bool(data[7]),
    )


def _blank_leading_zeros(digits: list[int], keep: int) -> tuple[int, int, int, int]:
    """Blank leading zeros, always keeping the last ``keep`` digits."""
    for i in range(len(digits) - keep):
        if digits[i] != 0:
            break
        digits[i] = BLANK
    return tuple(digits)  # type: ignore[return-value]


def temperature_digits(celsius: float | None, fahrenheit: bool = False) -> tuple[int, int, int, int]:
    """Digits for ``xxx.x`` (the decimal point sits before the last digit)."""
    if celsius is None:
        return (BLANK,) * 4
    value = celsius * 9 / 5 + 32 if fahrenheit else celsius
    tenths = max(0, min(9999, round(value * 10)))
    return _blank_leading_zeros([tenths // 1000, tenths // 100 % 10, tenths // 10 % 10, tenths % 10], keep=2)


def rpm_digits(rpm: float | None) -> tuple[int, int, int, int]:
    if rpm is None:
        return (BLANK,) * 4
    value = max(0, min(9999, round(rpm)))
    return _blank_leading_zeros([value // 1000, value // 100 % 10, value // 10 % 10, value % 10], keep=1)


# Device


def find_digital_displays() -> list[DigitalPort]:
    found = []
    for node in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            uevent = Path(node, "device", "uevent").read_text()
        except OSError:
            continue
        for line in uevent.splitlines():
            if not line.startswith("HID_ID="):
                continue
            # HID_ID=0003:00001B80:0000B53C
            try:
                _, vendor, product = (int(part, 16) for part in line.split("=", 1)[1].split(":"))
            except ValueError:
                break
            if vendor == VENDOR_ID and product in DIGITAL_MODELS:
                found.append(DigitalPort("/dev/" + os.path.basename(node), DIGITAL_MODELS[product]))
    return found


class HidrawTransport:
    def __init__(self, path: str) -> None:
        try:
            self.fd = os.open(path, os.O_RDWR)
        except PermissionError as e:
            raise DeviceUnavailable(
                f"Permission denied opening {path}. Install packaging/60-zeuscast.rules (see README) and replug the cooler."
            ) from e
        except OSError as e:
            raise DeviceError(f"Can't open {path}: {e}") from e

    def write(self, data: bytes) -> None:
        os.write(self.fd, data)

    def read(self, timeout: float) -> bytes | None:
        if select.select([self.fd], [], [], timeout)[0]:
            return os.read(self.fd, REPORT_SIZE)
        return None

    def close(self) -> None:
        os.close(self.fd)


class DigitalDisplay:
    def __init__(self, path: str, model: DigitalModel, transport=None) -> None:
        self.path = path
        self.model = model
        self.info: DigitalInfo | None = None
        self._transport = transport

    @classmethod
    def open_first(cls, path: str | None = None) -> DigitalDisplay:
        displays = find_digital_displays()
        if path:
            model = next((d.model for d in displays if d.path == path), DIGITAL_MODELS[0xB53C])
        elif displays:
            path, model = displays[0].path, displays[0].model
        else:
            raise DeviceNotFound("No GAMDIAS digital display found (USB 1b80:b53c)")
        display = cls(path, model)
        display.open()
        return display

    def open(self) -> None:
        if self._transport is None:
            self._transport = HidrawTransport(self.path)

    def close(self) -> None:
        if self._transport is not None:
            try:
                self._transport.close()
            except OSError:
                pass
            self._transport = None

    def __enter__(self) -> DigitalDisplay:
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _send(self, report: bytes) -> DigitalInfo | None:
        if self._transport is None:
            raise DeviceDisconnected("Device is not open")
        try:
            self._transport.write(report)
            reply = self._transport.read(RESPONSE_TIMEOUT)
        except OSError as e:
            raise DeviceDisconnected(f"{self.path} failed: {e}") from e
        return parse_reply(reply) if reply else None

    def hello(self) -> DigitalInfo:
        info = self._send(encode_report(CMD_INFO, cpu_icon=True))
        if info is None:
            raise DeviceError(f"No reply from {self.path}")
        self.info = info
        return info

    def show_temperature(self, celsius: float | None, fahrenheit: bool = False, flashing: bool = False) -> None:
        self._send(
            encode_report(
                CMD_UPDATE,
                temperature_digits(celsius, fahrenheit),
                dot=celsius is not None,
                celsius=not fahrenheit,
                cpu_icon=True,
                mode="cpu",
                flashing=flashing,
            )
        )

    def show_rpm(self, rpm: float | None) -> None:
        self._send(encode_report(CMD_UPDATE, rpm_digits(rpm), celsius=False, mode="fan"))


# Background loop


def pick_fan(fans: dict[str, int], label: str | None) -> int | None:
    """The fan whose label starts with ``label`` (case-insensitive), else the fastest one."""
    if not fans:
        return None
    if label:
        for name, rpm in fans.items():
            if name.lower().startswith(label.lower()):
                return rpm
    return max(fans.values())


def read_fans() -> dict[str, int]:
    import psutil

    try:
        sensors = psutil.sensors_fans()
    except (AttributeError, OSError):
        return {}
    return {
        entry.label or f"{chip} {index}": int(entry.current)
        for chip, entries in sensors.items()
        for index, entry in enumerate(entries, 1)
        if entry.current
    }


class DigitalRunner:
    """Keeps a digital display connected and fed with readings from a background thread."""

    def __init__(
        self,
        settings: Callable[[], dict],
        path: str | None = None,
        on_status: Callable[[bool, str], None] | None = None,
        cpu_temp: Callable[[], float | None] | None = None,
        fans: Callable[[], dict[str, int]] = read_fans,
    ) -> None:
        from .sensors import SensorReader

        self.settings = settings
        self.path = path
        self.on_status = on_status
        self.cpu_temp = cpu_temp or SensorReader._cpu_temp
        self.fans = fans
        self.display: DigitalDisplay | None = None
        self._status: tuple[bool, str] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name="zeuscast-digital", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    def run(self) -> None:
        while not self._stop.is_set():
            if self.display is None and not self.connect():
                self._stop.wait(RECONNECT_DELAY)
                continue
            try:
                self.update()
            except DeviceError as e:
                self._drop(f"Digital display disconnected: {e}")
            self._stop.wait(UPDATE_INTERVAL)
        if self.display:
            self.display.close()
            self.display = None

    def connect(self) -> bool:
        try:
            display = DigitalDisplay.open_first(self.path)
        except DeviceError as e:
            self._set_status(False, str(e))
            return False
        try:
            info = display.hello()
        except DeviceError as e:
            display.close()
            self._set_status(False, f"Found {display.model.name} on {display.path}, but it didn't answer: {e}")
            return False
        self.display = display
        self._set_status(True, f"Connected to {display.model.name} on {display.path} (firmware {info.firmware})")
        return True

    def update(self) -> None:
        settings = self.settings()
        if settings.get("mode") == "fan":
            self.display.show_rpm(pick_fan(self.fans(), settings.get("fan")))
            return
        celsius = self.cpu_temp()
        alert = settings.get("alert_temp")
        flashing = celsius is not None and alert is not None and celsius >= float(alert)
        self.display.show_temperature(celsius, bool(settings.get("fahrenheit")), flashing)

    def _drop(self, reason: str) -> None:
        if self.display:
            self.display.close()
        self.display = None
        self._set_status(False, reason)

    def _set_status(self, connected: bool, message: str) -> None:
        if self._status != (connected, message):
            self._status = (connected, message)
            log.info("%s", message)
            if self.on_status:
                self.on_status(connected, message)
