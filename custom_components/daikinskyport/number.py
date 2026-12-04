"""Support for Daikin Skyport number entities."""
from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import DaikinSkyportData
from .const import COORDINATOR, DOMAIN


HUMIDITY_NUMBERS = [
    {
        "key": "humSP",
        "name": "Humidify Setpoint",
        "min": 25.0,
        "max": 75.0,
        "step": 1.0,
        "icon": "mdi:water-plus",
    },
    {
        "key": "dehumSP",
        "name": "Dehumidify Setpoint",
        "min": 25.0,
        "max": 75.0,
        "step": 1.0,
        "icon": "mdi:water-minus",
    },
]


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Add Daikin Skyport Number entities from a config_entry."""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator: DaikinSkyportData = data[COORDINATOR]
    entities = []

    for index in range(len(coordinator.daikinskyport.thermostats)):
        thermostat = coordinator.daikinskyport.get_thermostat(index)
        for desc in HUMIDITY_NUMBERS:
            if desc["key"] in thermostat and thermostat[desc["key"]] is not None:
                entities.append(DaikinSkyportHumidityNumber(coordinator, index, desc))

    async_add_entities(entities, True)


class DaikinSkyportHumidityNumber(NumberEntity):
    """Representation of a Daikin Skyport humidity setpoint number."""

    _attr_device_class = NumberDeviceClass.HUMIDITY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.SLIDER

    def __init__(self, data: DaikinSkyportData, thermostat_index: int, desc: dict) -> None:
        """Initialize the humidity number entity."""
        self.data = data
        self._index = thermostat_index
        self._key = desc["key"]
        thermostat = self.data.daikinskyport.get_thermostat(self._index)
        self._name = f"{thermostat['name']} {desc['name']}"
        self._attr_unique_id = f"{thermostat['id']}-{self._key}"
        self._attr_native_min_value = desc["min"]
        self._attr_native_max_value = desc["max"]
        self._attr_native_step = desc["step"]
        self._attr_icon = desc["icon"]
        self._state = thermostat.get(self._key)

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information for this Daikin Skyport thermostat."""
        return self.data.device_info

    @property
    def name(self) -> str:
        """Return the name of the number entity."""
        return self._name

    @property
    def native_value(self) -> float | None:
        """Return the current setpoint value."""
        return self._state

    async def async_update(self) -> None:
        """Get the latest state from the thermostat."""
        await self.data._async_update_data()
        thermostat = self.data.daikinskyport.get_thermostat(self._index)
        self._state = thermostat.get(self._key)

    async def async_set_native_value(self, value: float) -> None:
        """Update the humidity or dehumidify setpoint."""
        int_val = int(round(value))
        if self._key == "humSP":
            await self.hass.async_add_executor_job(
                self.data.daikinskyport.set_humidity, self._index, int_val, None
            )
        elif self._key == "dehumSP":
            await self.hass.async_add_executor_job(
                self.data.daikinskyport.set_humidity, self._index, None, int_val
            )
        self._state = int_val
        self.async_write_ha_state()
