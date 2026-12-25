"""Sensors of what the bus devices tell about themselves (see
device_reader.py): the Nexus GSM module, the voltage of the keypads, readers
and expanders, the radio zones' signal and battery, the zones' line
resistance.

Created once the device has answered, as only its answer says what it
measures.
"""

from collections.abc import Callable
from typing import Any, override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfElectricPotential,
)
from homeassistant.core import callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_ZONES
from .coordinator import InimDataUpdateCoordinator
from .device_reader import LINE_CLASSES, Item, ItemKind
from .entity import InimCoordinatorEntity, name_item, panel_device_info
from .protocol.devices import (
    GSM_FAULTS,
    GSM_NETWORKS,
    GsmModule,
    device_slot,
)
from .selection import panel_config, selected
from .stored_config import (
    keypad_names,
    name_table,
    physical_map,
    stored_model,
    zone_names,
    zones_to_create,
)

# The GSM module's state without faults, and with more than one
GSM_OK = "ok"
GSM_SEVERAL_FAULTS = "several_faults"

_KILOOHM = "kΩ"


def _gsm_state(module: GsmModule) -> str:
    if len(module.faults) > 1:
        return GSM_SEVERAL_FAULTS
    return module.faults[0] if module.faults else GSM_OK


class DeviceSensorDescription(SensorEntityDescription, frozen_or_thawed=True):
    """A sensor of a device: its value, and its attributes if it has any."""

    value: Callable[[Any], Any]
    attributes: Callable[[Any], dict[str, Any]] | None = None


GSM_SENSORS = (
    DeviceSensorDescription(
        key="gsm_module_state",
        device_class=SensorDeviceClass.ENUM,
        options=[GSM_OK, *GSM_FAULTS, GSM_SEVERAL_FAULTS],
        value=_gsm_state,
        # The page as read, to check a fault against the installer software
        attributes=lambda module: {
            "faults": list(module.faults),
            "raw_gsm_module_hex": module.raw.hex(),
        },
    ),
    DeviceSensorDescription(key="gsm_operator", value=lambda module: module.operator),
    DeviceSensorDescription(
        key="gsm_network",
        device_class=SensorDeviceClass.ENUM,
        options=list(GSM_NETWORKS),
        value=lambda module: module.network,
        attributes=lambda module: {"gprs": module.gprs, "volte": module.volte},
    ),
    DeviceSensorDescription(
        key="gsm_signal",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value=lambda module: module.signal,
    ),
    DeviceSensorDescription(
        key="gsm_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value=lambda module: module.voltage,
    ),
)
GSM_BATTERY = DeviceSensorDescription(
    key="gsm_battery",
    device_class=SensorDeviceClass.BATTERY,
    native_unit_of_measurement=PERCENTAGE,
    state_class=SensorStateClass.MEASUREMENT,
    value=lambda module: module.battery,
)


def _voltage(kind: ItemKind) -> DeviceSensorDescription:
    return DeviceSensorDescription(
        key=f"{kind}_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value=lambda detail: detail.voltage,
    )


# Kind of device -> its sensor and its name when it has none on the panel
VOLTAGE_SENSORS = {
    ItemKind.KEYPAD: (_voltage(ItemKind.KEYPAD), "Keypad"),
    ItemKind.READER: (_voltage(ItemKind.READER), "Reader"),
    ItemKind.EXPANDER: (_voltage(ItemKind.EXPANDER), "Expander"),
}


def _radio_sensors(terminal: int) -> tuple[DeviceSensorDescription, ...]:
    def reading(name: str) -> Callable[[Any], int | None]:
        return lambda detectors: getattr(detectors[terminal], name, None)

    return (
        DeviceSensorDescription(
            key="zone_radio_signal",
            state_class=SensorStateClass.MEASUREMENT,
            value=reading("signal"),
        ),
        DeviceSensorDescription(
            key="zone_radio_battery",
            device_class=SensorDeviceClass.BATTERY,
            native_unit_of_measurement=PERCENTAGE,
            state_class=SensorStateClass.MEASUREMENT,
            value=reading("battery"),
        ),
    )


def _line_sensor(terminal: int) -> DeviceSensorDescription:
    return DeviceSensorDescription(
        key="zone_line_resistance",
        native_unit_of_measurement=_KILOOHM,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        # For the installer: many zones, seldom looked at
        entity_registry_enabled_default=False,
        value=lambda values: values[terminal],
    )


class DeviceSensor(InimCoordinatorEntity, SensorEntity):
    """A value a bus device tells about itself."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    entity_description: DeviceSensorDescription

    def __init__(
        self,
        coordinator: InimDataUpdateCoordinator,
        entry: ConfigEntry,
        item: Item,
        description: DeviceSensorDescription,
        *,
        number: int | None = None,
        kind: str = "",
        label: str = "",
    ) -> None:
        """A sensor of the panel's device; number (1-based), kind and label
        are of the device or zone, when there are several."""
        super().__init__(coordinator)
        self.entity_description = description
        self._item = item
        key = description.key
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = panel_device_info(entry)
        if number is None:
            self._attr_translation_key = key
            self._object_id = key
            return
        self._attr_unique_id += f"_{number}"
        name_item(self, key, kind, number, label)
        kind_key, _, measure = key.partition("_")
        self._object_id = f"{kind_key}_{number}_{measure}"

    @property
    @override
    def suggested_object_id(self) -> str | None:
        """The ID does not depend on the name the panel gives the device."""
        return self._object_id

    @override
    async def async_added_to_hass(self) -> None:
        """Follow the devices' reads, beside the live status."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.devices.async_add_listener(
                self.async_write_ha_state, self._item
            )
        )

    @property
    @override
    def available(self) -> bool:
        """Available while the panel is read and the device answers."""
        return super().available and self._item in self.coordinator.devices.values

    @property
    @override
    def native_value(self) -> Any:
        """The value last read; unknown when the device has none."""
        found = self.coordinator.devices.values.get(self._item)
        return None if found is None else self.entity_description.value(found)

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """The description's attributes."""
        attributes = self.entity_description.attributes
        found = self.coordinator.devices.values.get(self._item)
        if attributes is None or found is None:
            return None
        return attributes(found)


class _DeviceSensors:
    """The sensors of the devices that have answered, each made once."""

    def __init__(
        self, coordinator: InimDataUpdateCoordinator, entry: ConfigEntry
    ) -> None:
        self._coordinator = coordinator
        self._entry = entry
        self._made: set[str | None] = set()
        config = panel_config(entry.data)
        self._names = {
            ItemKind.KEYPAD: keypad_names(config),
            ItemKind.READER: name_table(config, "readers"),
            ItemKind.EXPANDER: name_table(config, "expanders"),
        }
        self._zone_names = zone_names(config)
        # Zone number, device class, device and terminal of each zone shown.
        # A terminal's second zone is on the same line
        self._zones: list[tuple[int, int | None, int, int]] = []
        model = stored_model(config)
        if model is None or physical_map(config) is None:
            return
        for zone in zones_to_create(
            config, selected(entry.options, config, CONF_ZONES)
        ):
            if zone.slot is None or zone.second_zone:
                continue
            slot = device_slot(zone.slot, model)
            self._zones.append(
                (zone.number, slot.device_class, slot.device, slot.terminal)
            )

    def new(self) -> list[DeviceSensor]:
        """The sensors to add since the last call."""
        found = [
            sensor
            for sensor in (
                *self._gsm(),
                *self._voltages(),
                *self._radio_zones(),
                *self._lines(),
            )
            if sensor.unique_id not in self._made
        ]
        self._made.update(sensor.unique_id for sensor in found)
        return found

    def _sensor(
        self, item: Item, description: DeviceSensorDescription, **name: Any
    ) -> DeviceSensor:
        return DeviceSensor(self._coordinator, self._entry, item, description, **name)

    def _gsm(self) -> list[DeviceSensor]:
        item = Item(ItemKind.GSM)
        module = self._coordinator.devices.values.get(item)
        if module is None:
            return []
        descriptions = list(GSM_SENSORS)
        if module.battery is not None:
            descriptions.append(GSM_BATTERY)
        return [self._sensor(item, description) for description in descriptions]

    def _voltages(self) -> list[DeviceSensor]:
        sensors = []
        for item, detail in self._coordinator.devices.values.items():
            if item.kind not in VOLTAGE_SENSORS or detail.voltage is None:
                continue
            description, kind = VOLTAGE_SENSORS[item.kind]
            names = self._names[item.kind]
            sensors.append(
                self._sensor(
                    item,
                    description,
                    number=item.device + 1,
                    kind=kind,
                    label=names[item.device] if item.device < len(names) else "",
                )
            )
        return sensors

    def _zone_sensor(
        self, zone: int, item: Item, description: DeviceSensorDescription
    ) -> DeviceSensor:
        names = self._zone_names
        return self._sensor(
            item,
            description,
            number=zone,
            kind="Zone",
            label=names[zone - 1] if zone <= len(names) else "",
        )

    def _radio_zones(self) -> list[DeviceSensor]:
        sensors = []
        for zone, _, device, terminal in self._zones_of(ItemKind.RADIO):
            item = Item(ItemKind.RADIO, device)
            detectors = self._coordinator.devices.values.get(item)
            if detectors is None or detectors[terminal] is None:
                continue
            sensors += [
                self._zone_sensor(zone, item, description)
                for description in _radio_sensors(terminal)
            ]
        return sensors

    def _lines(self) -> list[DeviceSensor]:
        """The lines are read only while shown: their sensors do not wait
        for a value."""
        return [
            self._zone_sensor(zone, Item(kind, device), _line_sensor(terminal))
            for kind in LINE_CLASSES
            for zone, _, device, terminal in self._zones_of(kind)
        ]

    def _zones_of(self, kind: ItemKind) -> list[tuple[int, int | None, int, int]]:
        device_class = LINE_CLASSES[
            ItemKind.EXPANDER_LINES if kind is ItemKind.RADIO else kind
        ]
        return [
            zone
            for zone in self._zones
            if zone[1] == device_class
            and self._coordinator.devices.readable(Item(kind, zone[2]))
        ]


@callback
def async_setup_device_sensors(
    coordinator: InimDataUpdateCoordinator,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add the sensors of each device once it has answered."""
    if not coordinator.panel.reads_panel_state:
        return
    sensors = _DeviceSensors(coordinator, entry)

    @callback
    def add_new() -> None:
        if new := sensors.new():
            async_add_entities(new)

    add_new()
    entry.async_on_unload(coordinator.devices.async_add_listener(add_new))
