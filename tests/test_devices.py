"""The bus devices: the GSM module, voltages, radio detectors and lines.

Their pages come from the device through the panel, so the request's form
depends on the board, and a device without a page closes the connection.
None of it may disturb the reads of the panel's status.
"""

from collections.abc import AsyncGenerator

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.inim_smartliving_alarm import device_reader
from custom_components.inim_smartliving_alarm.api import create_panel
from custom_components.inim_smartliving_alarm.const import DOMAIN
from custom_components.inim_smartliving_alarm.device_reader import (
    DEVICE_INTERVAL,
    GSM_INTERVAL,
    RETRY_FIRST,
    SLOW_INTERVAL,
    Item,
    ItemKind,
)
from custom_components.inim_smartliving_alarm.protocol.devices import (
    EXPANDER_DEVICE,
    GSM_FAULTS,
    KEYPAD_DEVICE,
    LINE_OPEN,
    READER_DEVICE,
    DeviceSlot,
    RadioDetector,
    decode_detail,
    decode_gsm,
    decode_lines,
    decode_radio,
    detail_request,
    device_slot,
    gsm_request,
    lines_request,
    radio_battery_request,
    radio_signal_request,
)
from custom_components.inim_smartliving_alarm.protocol.errors import ProtocolError
from custom_components.inim_smartliving_alarm.protocol.frames import (
    SMARTLAN_G,
    SMARTLAN_SI,
)
from custom_components.inim_smartliving_alarm.protocol.model import (
    SMARTLIVING_505_FW6,
    SMARTLIVING_515_FW6,
    SMARTLIVING_1050_FW6,
    SMARTLIVING_10100_FW6,
    PanelModel,
)

from .conftest import add_entry, wait_until
from .fake_panel import FakePanel, PanelState, panel_10100
from .fake_panel.server import TRANSPORT_G, TRANSPORT_SI
from .test_config_flow import unload_all
from .test_polling import FakeTime, advance, clock, coordinator_of  # noqa: F401

pytestmark = pytest.mark.usefixtures("socket_enabled")

# A Nexus read from a 10100 6.09: TIM, 4G, no fault, no battery
GSM_PAGE = bytes.fromhex("6e03312e323154494d20202020202020a0ff00af0007")
MODEL = SMARTLIVING_10100_FW6


def gsm_page(**changed: int) -> bytes:
    """The captured page with some bytes changed (b18=1: byte 18 is 1)."""
    page = bytearray(GSM_PAGE)
    for name, value in changed.items():
        page[int(name[1:])] = value
    return bytes(page)


# --------------------------------------------------------------- protocol


def test_requests_on_each_board() -> None:
    """SmartLAN/SI: operation 0x10 and the class less one; SmartLAN/G: a
    plain read of the class."""
    assert gsm_request(SMARTLAN_SI).hex(" ") == "10 00 06 20 00 00 16 4c"
    assert gsm_request(SMARTLAN_G)[:3].hex(" ") == "00 00 07"
    assert detail_request(READER_DEVICE, 2, MODEL, SMARTLAN_SI)[:7].hex(" ") == (
        "10 02 00 20 00 00 07"
    )
    assert radio_battery_request(6, MODEL, SMARTLAN_SI)[:7].hex(" ") == (
        "10 06 02 04 43 00 05"
    )
    assert radio_signal_request(6, 4, MODEL, SMARTLAN_SI)[:7].hex(" ") == (
        "10 06 02 04 11 00 01"
    )
    assert [
        lines_request(device_class, 0, MODEL, SMARTLAN_SI)[0][:7].hex(" ")
        for device_class in (None, EXPANDER_DEVICE, KEYPAD_DEVICE)
    ] == ["00 00 00 0c d4 00 14", "10 00 02 04 16 00 0a", "10 00 01 04 c4 00 04"]


@pytest.mark.parametrize(
    ("device_class", "device"),
    [(READER_DEVICE, 30), (KEYPAD_DEVICE, 15), (EXPANDER_DEVICE, 40), (7, 0)],
)
def test_requests_out_of_range(device_class: int, device: int) -> None:
    """No request is built for a device the panel cannot have."""
    with pytest.raises(ValueError, match="class"):
        detail_request(device_class, device, MODEL, SMARTLAN_SI)
    with pytest.raises(ValueError, match="terminal"):
        radio_signal_request(0, 5, MODEL, SMARTLAN_SI)
    with pytest.raises(ValueError, match="no lines"):
        lines_request(READER_DEVICE, 0, MODEL, SMARTLAN_SI)


@pytest.mark.parametrize(
    "model",
    [
        SMARTLIVING_505_FW6,
        SMARTLIVING_515_FW6,
        SMARTLIVING_1050_FW6,
        SMARTLIVING_10100_FW6,
    ],
    ids=lambda model: model.name,
)
def test_physical_slots(model: PanelModel) -> None:
    """The panel's 10 terminals, 5 an expander, 2 a keypad, with none left."""
    assert device_slot(9, model) == DeviceSlot(None, 0, 9)
    assert device_slot(10, model) == DeviceSlot(EXPANDER_DEVICE, 0, 0)
    first_keypad = model.physical_slots - 2 * model.keypads
    assert device_slot(first_keypad - 1, model) == DeviceSlot(
        EXPANDER_DEVICE, model.expanders - 1, 4
    )
    assert device_slot(first_keypad, model) == DeviceSlot(KEYPAD_DEVICE, 0, 0)
    assert device_slot(model.physical_slots - 1, model) == DeviceSlot(
        KEYPAD_DEVICE, model.keypads - 1, 1
    )
    with pytest.raises(ValueError, match="slot"):
        device_slot(model.physical_slots, model)


def test_gsm_page_of_a_real_module() -> None:
    """The captured page: what the keypad showed at the time."""
    module = decode_gsm(GSM_PAGE)
    assert module.operator == "TIM"
    assert module.network == "4g"
    assert module.signal == 62
    assert module.voltage == pytest.approx(13.8, abs=0.05)
    assert module.firmware == "1.21"
    assert module.faults == ()
    assert module.volte
    assert module.gprs
    assert module.battery is None


def test_gsm_faults_and_battery() -> None:
    """Each fault bit has its name; several can be set together."""
    for bit, name in enumerate(GSM_FAULTS):
        assert decode_gsm(gsm_page(b18=1 << bit)).faults == (name,)
    assert decode_gsm(gsm_page(b18=0x31)).faults == (
        "low_signal",
        "no_coverage",
        "no_operator",
    )
    assert decode_gsm(gsm_page(b20=85 << 1 | 1)).battery == 85
    assert decode_gsm(gsm_page(b21=9)).network is None
    no_operator = GSM_PAGE[:6] + b" " * 10 + GSM_PAGE[16:]
    assert decode_gsm(no_operator).operator is None


@pytest.mark.parametrize(
    "page",
    [bytes(22), b"\xff" * 22, GSM_PAGE[:18] + b"\xff" * 4, GSM_PAGE[:-1], b""],
    ids=["zeros", "ones", "no state", "short", "empty"],
)
def test_gsm_page_without_data(page: bytes) -> None:
    """Never taken as a module without faults, or with all of them."""
    with pytest.raises(ProtocolError):
        decode_gsm(page)


@pytest.mark.parametrize(
    ("device_class", "device_type", "raw", "volts"),
    [
        (EXPANDER_DEVICE, 3, 850, 13.38),
        (EXPANDER_DEVICE, 24, 13100, 13.1),
        (EXPANDER_DEVICE, 32, 13, 13.0),
        (KEYPAD_DEVICE, 2, 740, 13.38),
        (READER_DEVICE, 1, 740, None),
        (KEYPAD_DEVICE, 1, 740, 13.38),
    ],
)
def test_voltage_scales(
    device_class: int, device_type: int, raw: int, volts: float | None
) -> None:
    """The scale depends on the type; readers of type 0 and 1 have none."""
    page = raw.to_bytes(2, "little") + b"4.00" + bytes((device_type,))
    detail = decode_detail(device_class, page)
    assert detail.voltage == volts
    assert detail.firmware == "4.00"
    assert detail.radio == (device_type == 3)


@pytest.mark.parametrize("page", [bytes(7), b"\xff" * 7, b"\x00"])
def test_detail_without_data(page: bytes) -> None:
    """A device that is not there has no voltage."""
    with pytest.raises(ProtocolError):
        decode_detail(EXPANDER_DEVICE, page)


def test_radio_and_lines() -> None:
    """A terminal without a detector has no signal; an open line has a value
    of its own."""
    assert decode_radio(0x26, 90) == RadioDetector(6, 90)
    assert decode_radio(0x06, 90) is None
    assert decode_radio(0x26, 0xFF) is None
    assert decode_radio(0x26, 0) is None
    lines = b"\xae\x02\xff\xff\x00\x00"
    assert decode_lines(lines) == (6.86, LINE_OPEN, 0.0)
    with pytest.raises(ProtocolError):
        decode_lines(b"\x00")


@pytest.mark.parametrize("board", ["smartlan_si", "smartlan_g"])
async def test_reads_on_each_board(board: str) -> None:
    """The same pages through either board."""
    fake = FakePanel(
        device_state(),
        transport=TRANSPORT_G if board == "smartlan_g" else TRANSPORT_SI,
        username="u",
        password="p",
    )
    await fake.start()
    panel = create_panel(
        fake.host, fake.port, "1234", board=board, username="u", password="p"
    )
    try:
        assert (await panel.read_gsm_module()).operator == "TIM"
        assert (await panel.read_device_detail(EXPANDER_DEVICE, 39)).radio
        detectors = await panel.read_radio_detectors(39)
        assert detectors == (RadioDetector(6, 90), None, None, None, None)
        assert (await panel.read_lines(EXPANDER_DEVICE, 0))[0] == 6.9
        assert len(await panel.read_lines(None, 0)) == 10
    finally:
        await panel.close()
        await fake.stop()
    assert fake.protocol_errors == []


# --------------------------------------------------------------- entities


def device_state() -> PanelState:
    """A 10100 with a GSM module, a wired expander (1) and a radio one (40):
    zone 11 is on the first terminal of the wired one, zone 60 on the radio
    one, zone 59 on its second terminal, which has no detector."""
    state = panel_10100()
    state.peripherals["gsm"] = [0]
    state.device_pages[7, 0, 0x2000] = GSM_PAGE
    state.physical_map[58] = state.physical_map[59] = 0xFF
    state.physical_map[10 + 39 * 5] = 59
    state.physical_map[10 + 39 * 5 + 1] = 58
    state.set_device(3, 0, 2, 740)
    state.set_device(3, 39, 3, 850)
    state.set_radio(39, {0: (6, 90)})
    state.device_pages[3, 0, 0x0416] = b"\xb2\x02" + bytes(8)
    for keypad in (0, 1, 2, 14):
        state.set_device(2, keypad, 2, 740)
        state.device_pages[2, keypad, 0x04C4] = bytes(4)
    state.set_device(1, 0, 1, 0)
    state.set_device(1, 29, 2, 740)
    return state


@pytest.fixture
async def fake(
    clock: FakeTime,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[FakePanel]:
    """The panel above, with the devices' clock moved by hand."""
    monkeypatch.setattr(device_reader, "_now", lambda: clock.now)
    monkeypatch.setattr(device_reader, "async_call_later", clock.call_later)
    panel = FakePanel(device_state())
    await panel.start()
    yield panel
    await panel.stop()


def shown(hass: HomeAssistant, entry: ConfigEntry, suffix: str) -> str | None:
    """The state of a sensor by its unique ID's end; None if not created."""
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_{suffix}"
    )
    state = hass.states.get(entity_id) if entity_id else None
    return None if state is None else state.state


def pages_read(panel: FakePanel, start: int = 0) -> list[tuple[int, int, int]]:
    """The device pages asked for since start."""
    return [
        (r.device, r.instance, r.address)
        for r in panel.requests[start:]
        if r.space == "peripheral" and r.address != 0x075A
    ]


@pytest.mark.scheduled_polling
async def test_sensors_appear_as_devices_answer(
    hass: HomeAssistant,
    fake: FakePanel,
    clock: FakeTime,  # noqa: F811
) -> None:
    """Each device's sensors, and none for what it does not measure."""
    entry = await add_entry(hass, fake, zones=range(1, 61))
    assert shown(hass, entry, "gsm_operator") is None
    await advance(hass, clock, 0.1)
    assert shown(hass, entry, "gsm_module_state") == "ok"
    assert shown(hass, entry, "gsm_operator") == "TIM"
    assert shown(hass, entry, "gsm_network") == "4g"
    assert shown(hass, entry, "gsm_signal") == "62"
    assert shown(hass, entry, "gsm_battery") is None
    assert float(shown(hass, entry, "gsm_voltage")) == pytest.approx(13.8, abs=0.05)
    assert float(shown(hass, entry, "expander_voltage_40")) == 13.38
    assert float(shown(hass, entry, "keypad_voltage_15")) == 13.38
    assert shown(hass, entry, "reader_voltage_1") is None  # not measured
    assert shown(hass, entry, "reader_voltage_30") is not None
    assert shown(hass, entry, "zone_radio_signal_60") == "6"
    assert shown(hass, entry, "zone_radio_battery_60") == "90"
    assert shown(hass, entry, "zone_radio_signal_59") is None  # no detector
    # The lines are disabled by default, and then never read
    registry = er.async_get(hass)
    line = registry.async_get(
        registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_zone_line_resistance_11"
        )
    )
    assert line.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert not {0x0416, 0x04C4} & {page[2] for page in pages_read(fake)}
    # The radio pages only of the radio expander
    assert {p[1] for p in pages_read(fake) if p[2] == 0x0443} == {39}
    assert fake.programming_writes == fake.no_programming_writes == []
    await unload_all(hass)


@pytest.mark.scheduled_polling
async def test_gsm_fault_and_its_reason(
    hass: HomeAssistant,
    fake: FakePanel,
    clock: FakeTime,  # noqa: F811
) -> None:
    """A fault shows within the module's interval, with its reason."""
    entry = await add_entry(hass, fake)
    await advance(hass, clock, 0.1)
    fake.state.device_pages[7, 0, 0x2000] = gsm_page(b18=0x20)
    await advance(hass, clock, GSM_INTERVAL)
    assert shown(hass, entry, "gsm_module_state") == "no_operator"
    fake.state.device_pages[7, 0, 0x2000] = gsm_page(b18=0x30)
    await advance(hass, clock, GSM_INTERVAL)
    assert shown(hass, entry, "gsm_module_state") == "several_faults"
    (state,) = [
        s
        for s in hass.states.async_all("sensor")
        if "raw_gsm_module_hex" in s.attributes
    ]
    assert state.attributes["faults"] == ["no_coverage", "no_operator"]
    assert state.attributes["raw_gsm_module_hex"] == gsm_page(b18=0x30).hex()
    await unload_all(hass)


@pytest.mark.scheduled_polling
async def test_intervals(
    hass: HomeAssistant,
    fake: FakePanel,
    clock: FakeTime,  # noqa: F811
) -> None:
    """The module every 30 seconds, the others every 5 minutes, all of them
    every 5 minutes in slow polling mode."""
    entry = await add_entry(hass, fake)
    await advance(hass, clock, 0.1)
    start = len(fake.requests)
    await advance(hass, clock, DEVICE_INTERVAL - GSM_INTERVAL)
    assert set(pages_read(fake, start)) == {(7, 0, 0x2000)}
    assert len(pages_read(fake, start)) == 9
    start = len(fake.requests)
    await advance(hass, clock, GSM_INTERVAL)
    assert (3, 39, 0x2000) in pages_read(fake, start)
    coordinator = coordinator_of(hass, entry)
    await coordinator.async_set_slow_polling(True)
    await advance(hass, clock, GSM_INTERVAL)
    start = len(fake.requests)
    await advance(hass, clock, SLOW_INTERVAL)
    assert pages_read(fake, start).count((7, 0, 0x2000)) == 1
    await unload_all(hass)


@pytest.mark.scheduled_polling
async def test_silent_device_leaves_the_rest_alone(
    hass: HomeAssistant,
    fake: FakePanel,
    clock: FakeTime,  # noqa: F811
) -> None:
    """One failed read keeps the last value, two drop it; the panel and the
    other devices stay available, and the module comes back by itself."""
    entry = await add_entry(hass, fake)
    await advance(hass, clock, 0.1)
    page = fake.state.device_pages.pop((7, 0, 0x2000))
    await advance(hass, clock, GSM_INTERVAL)
    assert shown(hass, entry, "gsm_operator") == "TIM"
    await advance(hass, clock, RETRY_FIRST)
    assert shown(hass, entry, "gsm_operator") == STATE_UNAVAILABLE
    assert shown(hass, entry, "keypad_voltage_1") != STATE_UNAVAILABLE
    coordinator = coordinator_of(hass, entry)
    assert coordinator.last_update_success
    assert coordinator.link.as_dict()["unavailable"]["count"] == 0
    fake.state.device_pages[7, 0, 0x2000] = page
    await advance(hass, clock, 300)
    assert shown(hass, entry, "gsm_operator") == "TIM"
    await unload_all(hass)


@pytest.mark.scheduled_polling
async def test_lines_read_once_enabled(
    hass: HomeAssistant,
    fake: FakePanel,
    clock: FakeTime,  # noqa: F811
) -> None:
    """Enabling a zone's sensor reads its device's lines, not the others'."""
    entry = await add_entry(hass, fake)
    await advance(hass, clock, 0.1)
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_zone_line_resistance_11"
    )
    registry.async_update_entity(entity_id, disabled_by=None)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    start = len(fake.requests)
    await advance(hass, clock, 1)
    assert shown(hass, entry, "zone_line_resistance_11") == "6.9"
    assert {p for p in pages_read(fake, start) if p[2] in (0x0416, 0x04C4)} == {
        (3, 0, 0x0416)
    }
    await unload_all(hass)


@pytest.mark.scheduled_polling
async def test_nothing_read_after_unload(
    hass: HomeAssistant,
    fake: FakePanel,
    clock: FakeTime,  # noqa: F811
) -> None:
    """Unloading stops the devices' reads and frees the connection."""
    entry = await add_entry(hass, fake)
    await advance(hass, clock, 0.1)
    await hass.config_entries.async_unload(entry.entry_id)
    start = len(fake.requests)
    await advance(hass, clock, 2 * DEVICE_INTERVAL)
    assert fake.requests[start:] == []
    await wait_until(lambda: not fake.has_client)


@pytest.mark.scheduled_polling
async def test_no_module_enrolled(
    hass: HomeAssistant,
    fake: FakePanel,
    clock: FakeTime,  # noqa: F811
) -> None:
    """Without the GSM module its page is never asked for."""
    del fake.state.peripherals["gsm"]
    entry = await add_entry(hass, fake)
    await advance(hass, clock, 60)
    assert (7, 0, 0x2000) not in pages_read(fake)
    assert Item(ItemKind.GSM) not in coordinator_of(hass, entry).devices.values
    assert shown(hass, entry, "gsm_module_state") is None
    await unload_all(hass)
