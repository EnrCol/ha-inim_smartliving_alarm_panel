"""The pages the bus devices keep themselves: the Nexus GSM module, the
keypads', readers' and expanders' supply voltage, the radio detectors'
signal and battery, and the value measured on each input's line.

A page is read from the device through the panel (the board's peripheral
read, see Dialect), except the lines of the panel's own terminals, which are
in its RAM. A device that does not have a page does not answer the request:
the board closes the connection. So the radio pages are only for the radio
expanders, told by the type in the expander's detail page.
"""

from dataclasses import dataclass

from .errors import ProtocolError
from .frames import Dialect, header, read_ram
from .model import PanelModel

# Peripheral classes
READER_DEVICE = 1
KEYPAD_DEVICE = 2
EXPANDER_DEVICE = 3
GSM_DEVICE = 7

GSM_PAGE_ADDRESS = 0x2000
GSM_PAGE_LENGTH = 22
DETAIL_ADDRESS = 0x2000
DETAIL_LENGTH = 7
RADIO_BATTERY_ADDRESS = 0x0443  # one byte per terminal of the expander
RADIO_SIGNAL_ADDRESS = 0x040D  # one byte per terminal, read one at a time
PANEL_LINES_ADDRESS = 0x0CD4  # RAM, two bytes per terminal
EXPANDER_LINES_ADDRESS = 0x0416
KEYPAD_LINES_ADDRESS = 0x04C4

# The physical slots: the panel's terminals, each expander's, each keypad's
PANEL_TERMINALS = 10
EXPANDER_TERMINALS = 5
KEYPAD_TERMINALS = 2

# Expander types (the last byte of the detail page) with radio detectors
RADIO_EXPANDER_TYPES = frozenset({3, 11, 14})

LINE_OPEN = 100.0  # the value the installer software shows for an open line

# The module's faults, by bit of byte 18
GSM_FAULTS = (
    "low_signal",
    "low_battery",
    "gprs_fault",
    "sim_error",
    "no_coverage",
    "no_operator",
    "module_fault",
    "roaming",
)
# The network by the value of byte 21
_GSM_NETWORKS = {
    0: "2g",
    1: "2g",
    2: "3g",
    3: "edge",
    4: "hspa",
    5: "hspa",
    6: "hspa",
    7: "4g",
}
GSM_NETWORKS = tuple(dict.fromkeys(_GSM_NETWORKS.values()))


@dataclass(frozen=True, slots=True)
class GsmModule:
    """The Nexus GSM module, as it describes itself."""

    voltage: float
    firmware: str
    operator: str | None
    signal: int  # percent
    faults: tuple[str, ...]  # of GSM_FAULTS
    network: str | None  # of GSM_NETWORKS
    gprs: bool
    volte: bool
    battery: int | None  # percent; None without a battery
    raw: bytes


@dataclass(frozen=True, slots=True)
class DeviceDetail:
    """A keypad, reader or expander, as it describes itself."""

    device_type: int
    firmware: str
    voltage: float | None  # None for the types that do not measure it

    @property
    def radio(self) -> bool:
        """Whether this type of expander is a radio one."""
        return self.device_type in RADIO_EXPANDER_TYPES


@dataclass(frozen=True, slots=True)
class RadioDetector:
    """A radio detector, as its expander hears it."""

    signal: int  # 0-7
    battery: int  # percent


@dataclass(frozen=True, slots=True)
class DeviceSlot:
    """Where a physical slot is: a terminal of the panel, an expander or a
    keypad (all 0-based)."""

    device_class: int | None  # None: the panel itself
    device: int
    terminal: int


def device_slot(slot: int, model: PanelModel) -> DeviceSlot:
    """The device and terminal of a physical slot (0-based)."""
    if not 0 <= slot < model.physical_slots:
        raise ValueError(f"physical slot out of range: {slot}")
    if slot < PANEL_TERMINALS:
        return DeviceSlot(None, 0, slot)
    first_keypad = model.physical_slots - KEYPAD_TERMINALS * model.keypads
    if slot < first_keypad:
        return DeviceSlot(
            EXPANDER_DEVICE, *divmod(slot - PANEL_TERMINALS, EXPANDER_TERMINALS)
        )
    return DeviceSlot(KEYPAD_DEVICE, *divmod(slot - first_keypad, KEYPAD_TERMINALS))


# --------------------------------------------------------------- requests


def _device_request(
    device_class: int, device: int, address: int, length: int, dialect: Dialect
) -> bytes:
    return header(
        dialect.peripheral_read_op,
        device,
        device_class + dialect.peripheral_device_offset,
        address,
        length,
    )


def _check_device(device_class: int, device: int, model: PanelModel) -> None:
    counts = {
        READER_DEVICE: model.readers,
        KEYPAD_DEVICE: model.keypads,
        EXPANDER_DEVICE: model.expanders,
    }
    if device_class not in counts:
        raise ValueError(f"not a keypad, reader or expander: class {device_class}")
    if not 0 <= device < counts[device_class]:
        raise ValueError(f"device out of range: {device} (class {device_class})")


def gsm_request(dialect: Dialect) -> bytes:
    """Request for the GSM module's page."""
    return _device_request(GSM_DEVICE, 0, GSM_PAGE_ADDRESS, GSM_PAGE_LENGTH, dialect)


def detail_request(
    device_class: int, device: int, model: PanelModel, dialect: Dialect
) -> bytes:
    """Request for the detail page of a keypad, reader or expander (0-based)."""
    _check_device(device_class, device, model)
    return _device_request(device_class, device, DETAIL_ADDRESS, DETAIL_LENGTH, dialect)


def radio_battery_request(expander: int, model: PanelModel, dialect: Dialect) -> bytes:
    """Request for the batteries of a radio expander's (0-based) detectors."""
    _check_device(EXPANDER_DEVICE, expander, model)
    return _device_request(
        EXPANDER_DEVICE, expander, RADIO_BATTERY_ADDRESS, EXPANDER_TERMINALS, dialect
    )


def radio_signal_request(
    expander: int, terminal: int, model: PanelModel, dialect: Dialect
) -> bytes:
    """Request for the signal of one detector of a radio expander (0-based)."""
    _check_device(EXPANDER_DEVICE, expander, model)
    if not 0 <= terminal < EXPANDER_TERMINALS:
        raise ValueError(f"expander terminal out of range: {terminal}")
    return _device_request(
        EXPANDER_DEVICE, expander, RADIO_SIGNAL_ADDRESS + terminal, 1, dialect
    )


def lines_request(
    device_class: int | None, device: int, model: PanelModel, dialect: Dialect
) -> tuple[bytes, int]:
    """Request for the line values of the panel (class None), an expander or
    a keypad (0-based), and the length of its reply."""
    if device_class is None:
        length = 2 * PANEL_TERMINALS
        return read_ram(PANEL_LINES_ADDRESS, length, dialect), length
    _check_device(device_class, device, model)
    if device_class == EXPANDER_DEVICE:
        address, length = EXPANDER_LINES_ADDRESS, 2 * EXPANDER_TERMINALS
    elif device_class == KEYPAD_DEVICE:
        address, length = KEYPAD_LINES_ADDRESS, 2 * KEYPAD_TERMINALS
    else:
        raise ValueError(f"no lines on class {device_class}")
    return _device_request(device_class, device, address, length, dialect), length


# --------------------------------------------------------------- decoders


def _check(data: bytes, length: int, what: str) -> None:
    if len(data) != length:
        raise ProtocolError(f"{what}: {len(data)} bytes, {length} expected")


def _text(data: bytes) -> str:
    return "".join(chr(b) for b in data if 0x20 <= b < 0x7F).strip()


def _volts(value: int) -> float:
    return round(value * 419.1 / 27648 + 0.5, 2)


def decode_gsm(data: bytes) -> GsmModule:
    """Decode the GSM module's page.

    Raises ProtocolError for a page without data: all zero, or with the
    state bytes never written.
    """
    _check(data, GSM_PAGE_LENGTH, "GSM module")
    if not any(data) or data[18:22] == b"\xff" * 4:
        raise ProtocolError("GSM module: no data in its page")
    faults, flags, battery = data[18], data[19], data[20]
    return GsmModule(
        voltage=_volts(int.from_bytes(data[0:2], "little")),
        firmware=_text(data[2:6]),
        operator=_text(data[6:16]) or None,
        signal=data[16] * 100 // 255,
        faults=tuple(name for bit, name in enumerate(GSM_FAULTS) if faults >> bit & 1),
        network=_GSM_NETWORKS.get(data[21]),
        gprs=bool(flags & 0x01),
        volte=bool(flags & 0x08),
        battery=min(battery >> 1, 100) if battery & 0x01 else None,
        raw=bytes(data),
    )


def decode_detail(device_class: int, data: bytes) -> DeviceDetail:
    """Decode the detail page of a keypad, reader or expander.

    The voltage's scale depends on the device's type. Raises ProtocolError
    for a page without data.
    """
    _check(data, DETAIL_LENGTH, "device detail")
    device_type = data[6]
    if device_type == 0xFF or not any(data):
        raise ProtocolError("device detail: no data in its page")
    raw = int.from_bytes(data[0:2], "little")
    voltage: float | None
    if device_class == READER_DEVICE and device_type in (0, 1):
        voltage = None
    elif device_type in (3, 14):
        voltage = _volts(raw)
    elif device_type == 24:
        voltage = round(raw / 1000, 2)
    elif device_type == 32:
        voltage = float(data[0])
    else:
        voltage = round(raw * 695 / 39936 + 0.5, 2)
    return DeviceDetail(device_type, _text(data[2:6]), voltage)


def decode_radio(signal: int, battery: int) -> RadioDetector | None:
    """A radio detector's signal and battery bytes; None where the terminal
    has no radio detector."""
    if signal & 0xF8 != 0x20 or not 1 <= battery <= 100:
        return None
    return RadioDetector(signal & 0x07, battery)


def decode_lines(data: bytes) -> tuple[float, ...]:
    """Decode the line values, in kiloohm; LINE_OPEN for an open line."""
    if len(data) % 2:
        raise ProtocolError(f"line values: odd length {len(data)}")
    values = []
    for start in range(0, len(data), 2):
        value = int.from_bytes(data[start : start + 2], "little", signed=True)
        values.append(LINE_OPEN if value < 0 else value / 100)
    return tuple(values)
