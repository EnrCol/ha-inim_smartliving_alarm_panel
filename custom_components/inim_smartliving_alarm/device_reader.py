"""Reads what the bus devices tell about themselves, beside the live status.

The Nexus GSM module, the voltage of keypads, readers and expanders, the
radio detectors' signal and battery, the lines' resistance (see
protocol/devices.py). None of it is part of the panel's live status: a
device that does not answer never makes the panel's entities unavailable,
and never fails a poll.

Each device is an item with its own due time. An item is read between two
reads of the live status, one at a time, so that a command or a zone read
waits for one device at most. An item that fails is read again later and
later; its last value is kept through one failed read, then dropped.
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
import logging
import time
from typing import TYPE_CHECKING, Any

from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later

from .api import PANEL_ERRORS
from .protocol.devices import EXPANDER_DEVICE, KEYPAD_DEVICE, READER_DEVICE
from .selection import panel_config
from .stored_config import peripherals
from .transport.base import ConnectError

if TYPE_CHECKING:
    from .coordinator import InimDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

GSM_INTERVAL = 30.0  # seconds
DEVICE_INTERVAL = 300.0  # every other item
# In slow polling mode nothing is read more often than this: other apps use
# the board meanwhile
SLOW_INTERVAL = 300.0
# After a failed read: this long, doubled for each other failure in a row
RETRY_FIRST = 30.0
RETRY_LONGEST = 3600.0
GSM_RETRY_LONGEST = 300.0  # a module that recovers is seen soon
FAILURES_KEPT = 1  # failed reads in a row the last value is kept through
# Items due within this much are read in the same wake-up
BATCH_WINDOW = 1.0


class ItemKind(StrEnum):
    """What is read of a device."""

    GSM = "gsm"
    KEYPAD = "keypad"
    READER = "reader"
    EXPANDER = "expander"
    RADIO = "radio"  # the detectors of a radio expander
    PANEL_LINES = "panel_lines"
    EXPANDER_LINES = "expander_lines"
    KEYPAD_LINES = "keypad_lines"


DETAIL_CLASSES = {
    ItemKind.KEYPAD: KEYPAD_DEVICE,
    ItemKind.READER: READER_DEVICE,
    ItemKind.EXPANDER: EXPANDER_DEVICE,
}
LINE_CLASSES: dict[ItemKind, int | None] = {
    ItemKind.PANEL_LINES: None,
    ItemKind.EXPANDER_LINES: EXPANDER_DEVICE,
    ItemKind.KEYPAD_LINES: KEYPAD_DEVICE,
}


@dataclass(frozen=True, slots=True)
class Item:
    """One read: what, and of which device (0-based)."""

    kind: ItemKind
    device: int = 0


@dataclass(slots=True)
class _State:
    due: float = float("-inf")
    failures: int = 0  # in a row
    read: bool = False  # read at least once


def _now() -> float:
    return time.monotonic()


class DeviceReader:
    """Keeps the last value read of each device, and who shows it."""

    def __init__(
        self, hass: HomeAssistant, coordinator: "InimDataUpdateCoordinator"
    ) -> None:
        """Plan the reads of the devices enabled on the panel."""
        self.hass = hass
        self._coordinator = coordinator
        self._items: dict[Item, _State] = {}
        self._values: dict[Item, Any] = {}
        self._listeners: dict[CALLBACK_TYPE, Item | None] = {}
        self._unsub: CALLBACK_TYPE | None = None
        self._running = False
        self._ticking = False
        self._job = HassJob(self._async_tick, f"{coordinator.name} devices")
        entry = coordinator.config_entry
        enabled = peripherals(panel_config(entry.data))
        if enabled is None:
            return
        if enabled.gsm_module:
            self._items[Item(ItemKind.GSM)] = _State()
        for kind, devices in (
            (ItemKind.EXPANDER, enabled.expanders),
            (ItemKind.KEYPAD, enabled.keypads),
            (ItemKind.READER, enabled.readers),
        ):
            for device in devices:
                self._items[Item(kind, device)] = _State()
        self._items[Item(ItemKind.PANEL_LINES)] = _State()
        for device in enabled.keypads:
            self._items[Item(ItemKind.KEYPAD_LINES, device)] = _State()

    # ------------------------------------------------------------- values

    @property
    def values(self) -> Mapping[Item, Any]:
        """The values read, without the items that do not answer."""
        return self._values

    def readable(self, item: Item) -> bool:
        """Whether this item is there to be read. An expander's radio
        detectors or lines are once the expander has told its type."""
        return item in self._items

    @callback
    def async_add_listener(
        self, update: CALLBACK_TYPE, item: Item | None = None
    ) -> CALLBACK_TYPE:
        """Call update after each round of reads. The lines are read only
        while a listener names their item."""
        self._listeners[update] = item
        if (
            self._running
            and not self._ticking
            and item in self._items
            and not self._items[item].read
        ):
            self._schedule()

        @callback
        def remove() -> None:
            self._listeners.pop(update, None)

        return remove

    # ----------------------------------------------------------- schedule

    @callback
    def async_start(self) -> None:
        """Read the devices from now until stopped; nothing on a panel
        without a profile of its own."""
        if not self._coordinator.panel.reads_panel_state:
            return
        self._running = True
        self._schedule()

    @callback
    def async_stop(self) -> None:
        """No device is read after the read in progress, which holds the
        coordinator's lock."""
        self._running = False
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    def _wanted(self) -> list[Item]:
        shown = set(self._listeners.values())
        return [i for i in self._items if i.kind not in LINE_CLASSES or i in shown]

    def _schedule(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        wanted = self._wanted()
        if not self._running or not wanted:
            return
        due = min(self._items[item].due for item in wanted)
        self._unsub = async_call_later(self.hass, max(due - _now(), 0.0), self._job)

    async def _async_tick(self, _fired: datetime) -> None:
        self._unsub = None
        self._ticking = True
        try:
            await self._read_due()
        finally:
            self._ticking = False
            self._schedule()

    async def _read_due(self) -> None:
        started = _now()
        tried: set[Item] = set()
        unreachable = False
        # Reading an expander can add its detectors or lines to the items
        while due := [
            item
            for item in self._wanted()
            if item not in tried and self._items[item].due <= started + BATCH_WINDOW
        ]:
            item = due[0]
            tried.add(item)
            if unreachable:
                self._failed(item, started)
                continue
            async with self._coordinator.reading_lock:
                if not self._running or self.hass.is_stopping:
                    return
                try:
                    value = await self._read(item)
                except PANEL_ERRORS as err:
                    _LOGGER.debug(
                        "%s: %s %s not read (%s)",
                        self._coordinator.name,
                        item.kind,
                        item.device + 1,
                        err,
                    )
                    unreachable = isinstance(err, ConnectError)
                    self._failed(item, started)
                    continue
            self._succeeded(item, value, started)
        if tried:
            for update in list(self._listeners):
                update()

    async def _read(self, item: Item) -> Any:
        panel = self._coordinator.panel
        readers: dict[ItemKind, Callable[[], Awaitable[Any]]] = {
            ItemKind.GSM: panel.read_gsm_module,
            ItemKind.RADIO: lambda: panel.read_radio_detectors(item.device),
        }
        if (read := readers.get(item.kind)) is not None:
            return await read()
        if item.kind in DETAIL_CLASSES:
            return await panel.read_device_detail(
                DETAIL_CLASSES[item.kind], item.device
            )
        return await panel.read_lines(LINE_CLASSES[item.kind], item.device)

    def _succeeded(self, item: Item, value: Any, started: float) -> None:
        state = self._items[item]
        if state.failures > FAILURES_KEPT:
            _LOGGER.info(
                "%s: %s %s answers again",
                self._coordinator.name,
                item.kind,
                item.device + 1,
            )
        state.failures = 0
        state.read = True
        interval = GSM_INTERVAL if item.kind is ItemKind.GSM else DEVICE_INTERVAL
        if self._coordinator.slow_polling:
            interval = max(interval, SLOW_INTERVAL)
        state.due = started + interval
        self._values[item] = value
        if item.kind is ItemKind.EXPANDER:
            kind = ItemKind.RADIO if value.radio else ItemKind.EXPANDER_LINES
            self._items.setdefault(Item(kind, item.device), _State())

    def _failed(self, item: Item, started: float) -> None:
        state = self._items[item]
        state.failures += 1
        longest = GSM_RETRY_LONGEST if item.kind is ItemKind.GSM else RETRY_LONGEST
        wait = min(RETRY_FIRST * 2 ** min(state.failures - 1, 10), longest)
        if self._coordinator.slow_polling:
            wait = max(wait, SLOW_INTERVAL)
        state.due = started + wait
        if state.failures <= FAILURES_KEPT:
            return
        self._values.pop(item, None)
        if state.failures == FAILURES_KEPT + 1:
            _LOGGER.info(
                "%s: %s %s does not answer; it is read again later",
                self._coordinator.name,
                item.kind,
                item.device + 1,
            )
