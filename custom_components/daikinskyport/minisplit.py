"""Support for Daikin ductless mini-splits on Skyport (Wi-Fi adapter model DENEB).

These units report a different data shape from the ONE+ thermostats: fields are
prefixed adpt* (Wi-Fi adapter), idu* (indoor unit) and odu* (outdoor unit), and
none of the thermostat fields (mode, tempIndoor, cspHome, ...) are present.

Mapping, worked out by changing settings in the Daikin app and diffing the API:
  iduOnOff                      power
  iduOperatingMode              0 fan only, 1 heat, 2 cool, 3 auto, 5 dry
                                (reads 3 while the unit is off: judge off by iduOnOff)
  iduHeatSetpoint / iduCoolSetpoint / iduAutoSetpoint
                                setpoint for each mode, deg C in 0.5 steps; dry and
                                fan only have none. iduTargetTemp lags a change
                                behind and is not the user's setpoint.
  iduEconoModeSetting           Econo (not available in fan only)
  oduPowerfulOperationRequest   Powerful
  iduThermoState                actively conditioning
  iduHeatPumpCycleMode          the cycle the unit is in (lags iduOperatingMode)
  iduControlModeRefusalState    blocked: units sharing an outdoor unit can't run
                                opposite modes (heat in one room, cool in another)
  iduRoomTemp, iduRoomHum, oduOutdoorTemp, oduConsumedPower (shared outdoor unit)

Writes are PUT /deviceData/<id> with the same field names, e.g.
{"iduOnOff": true, "iduOperatingMode": 1}. The cloud reflects a write within
seconds; after being switched off the unit may wait a few minutes before its
compressor restarts.
"""

from __future__ import annotations

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.components.climate.const import (
    PRESET_BOOST,
    PRESET_ECO,
    PRESET_NONE,
)
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    ATTR_TEMPERATURE,
    PERCENTAGE,
    PRECISION_HALVES,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.helpers.device_registry import DeviceInfo

from .const import _LOGGER, DOMAIN, MANUFACTURER

MINISPLIT_MODELS = ("DENEB",)

MODE_FAN, MODE_HEAT, MODE_COOL, MODE_AUTO, MODE_DRY = 0, 1, 2, 3, 5
DAIKIN_TO_HVAC = {
    MODE_FAN: HVACMode.FAN_ONLY,
    MODE_HEAT: HVACMode.HEAT,
    MODE_COOL: HVACMode.COOL,
    MODE_AUTO: HVACMode.HEAT_COOL,
    MODE_DRY: HVACMode.DRY,
}
HVAC_TO_DAIKIN = {v: k for k, v in DAIKIN_TO_HVAC.items()}
SETPOINT_FIELD = {
    MODE_HEAT: "iduHeatSetpoint",
    MODE_COOL: "iduCoolSetpoint",
    MODE_AUTO: "iduAutoSetpoint",
}
# Values the API uses for "no reading".
INVALID = (127.5, 65535, 655350)


def is_minisplit(thermostat: dict) -> bool:
    """Whether a Skyport device is a mini-split rather than a ONE+ thermostat."""
    return (
        thermostat.get("model") in MINISPLIT_MODELS or "iduOperatingMode" in thermostat
    )


class _MiniSplitBase:
    """Shared plumbing: find this unit's data by id, and its device."""

    def __init__(self, data, thermostat: dict) -> None:
        self.data = data
        self._id = thermostat["id"]
        self._room = thermostat.get("adptDeviceName") or thermostat["name"]
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._id)},
            manufacturer=MANUFACTURER,
            model=thermostat.get("model"),
            name=self._room,
            sw_version=thermostat.get("adptSWversion"),
        )

    @property
    def _index(self) -> int | None:
        # Look the unit up by id: list positions can shift if a unit is offline.
        for i, t in enumerate(self.data.daikinskyport.thermostats):
            if t["id"] == self._id:
                return i
        return None

    @property
    def _unit(self) -> dict:
        i = self._index
        return {} if i is None else self.data.daikinskyport.thermostats[i]

    @property
    def available(self) -> bool:
        return bool(self._unit)


class MiniSplitClimate(_MiniSplitBase, ClimateEntity):
    """One indoor unit of a Daikin mini-split."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_precision = PRECISION_HALVES
    _attr_min_temp = 10
    _attr_max_temp = 32
    _attr_hvac_modes = [HVACMode.OFF, *DAIKIN_TO_HVAC.values()]
    _attr_preset_modes = [PRESET_NONE, PRESET_ECO, PRESET_BOOST]
    _enable_turn_on_off_backwards_compatibility = False

    def __init__(self, data, thermostat: dict) -> None:
        super().__init__(data, thermostat)
        self._attr_unique_id = f"{self._id}-climate"

    @property
    def _mode(self) -> int | None:
        return self._unit.get("iduOperatingMode")

    @property
    def supported_features(self) -> ClimateEntityFeature:
        features = (
            ClimateEntityFeature.TURN_ON
            | ClimateEntityFeature.TURN_OFF
            | ClimateEntityFeature.PRESET_MODE
        )
        if self._mode in SETPOINT_FIELD:
            features |= ClimateEntityFeature.TARGET_TEMPERATURE
        return features

    @property
    def hvac_mode(self) -> HVACMode:
        if not self._unit.get("iduOnOff"):
            return HVACMode.OFF
        return DAIKIN_TO_HVAC.get(self._mode, HVACMode.HEAT_COOL)

    @property
    def hvac_action(self) -> HVACAction | None:
        u = self._unit
        if not u.get("iduOnOff"):
            return HVACAction.OFF
        if u.get("iduThermoState"):
            mode = self._mode
            if mode == MODE_AUTO:
                mode = u.get("iduHeatPumpCycleMode")
            return {
                MODE_HEAT: HVACAction.HEATING,
                MODE_COOL: HVACAction.COOLING,
                MODE_DRY: HVACAction.DRYING,
                MODE_FAN: HVACAction.FAN,
            }.get(mode, HVACAction.IDLE)
        if u.get("iduFanMotorCurrentRotationSpeed"):
            return HVACAction.FAN
        return HVACAction.IDLE

    @property
    def native_current_temperature(self) -> float | None:
        value = self._unit.get("iduRoomTemp")
        return None if value in INVALID else value

    @property
    def current_humidity(self) -> float | None:
        value = self._unit.get("iduRoomHum")
        return None if value in INVALID else value

    @property
    def native_target_temperature(self) -> float | None:
        field = SETPOINT_FIELD.get(self._mode)
        return self._unit.get(field) if field else None

    @property
    def preset_mode(self) -> str:
        if self._unit.get("oduPowerfulOperationRequest"):
            return PRESET_BOOST
        if self._unit.get("iduEconoModeSetting"):
            return PRESET_ECO
        return PRESET_NONE

    @property
    def extra_state_attributes(self) -> dict:
        u = self._unit
        return {
            "blocked_by_shared_outdoor_unit": u.get("iduControlModeRefusalState"),
            "compressor_running": u.get("oduCompOnOff"),
            "outdoor_unit_mode": u.get("oduOperatingMode"),
            "error_code": u.get("iduErrorCode"),
        }

    async def _write(self, body: dict, what: str) -> None:
        index = self._index
        if index is None:
            _LOGGER.warning("Daikin mini-split %s is not available", self._room)
            return
        result = await self.hass.async_add_executor_job(
            self.data.daikinskyport.make_request, index, body, what
        )
        if result is None:
            _LOGGER.warning("Daikin did not accept %s for %s", what, self._room)
            return
        # make_request skips the next poll (the cloud can still report the old
        # value for a moment), so show the change now.
        self.data.daikinskyport.thermostats[index].update(body)
        self.async_write_ha_state()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            await self._write({"iduOnOff": False}, "turn off")
            return
        await self._write(
            {"iduOnOff": True, "iduOperatingMode": HVAC_TO_DAIKIN[hvac_mode]},
            f"set mode {hvac_mode}",
        )

    async def async_turn_on(self) -> None:
        await self._write({"iduOnOff": True}, "turn on")

    async def async_turn_off(self) -> None:
        await self._write({"iduOnOff": False}, "turn off")

    async def async_set_temperature(self, **kwargs) -> None:
        if (temperature := kwargs.get(ATTR_TEMPERATURE)) is None:
            return
        field = SETPOINT_FIELD.get(self._mode)
        if field is None:
            _LOGGER.warning("%s has no setpoint in its current mode", self._room)
            return
        await self._write({field: round(temperature * 2) / 2}, f"set {field}")

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        await self._write(
            {
                "iduEconoModeSetting": preset_mode == PRESET_ECO,
                "oduPowerfulOperationRequest": preset_mode == PRESET_BOOST,
            },
            f"set preset {preset_mode}",
        )

    async def async_update(self) -> None:
        await self.data._async_update_data()


# (key, name, unit, device class, field)
SENSORS = (
    (
        "room_temperature",
        "Room temperature",
        UnitOfTemperature.CELSIUS,
        SensorDeviceClass.TEMPERATURE,
        "iduRoomTemp",
    ),
    (
        "room_humidity",
        "Room humidity",
        PERCENTAGE,
        SensorDeviceClass.HUMIDITY,
        "iduRoomHum",
    ),
    (
        "outdoor_temperature",
        "Outdoor temperature",
        UnitOfTemperature.CELSIUS,
        SensorDeviceClass.TEMPERATURE,
        "oduOutdoorTemp",
    ),
    (
        "outdoor_unit_power",
        "Outdoor unit power",
        UnitOfPower.WATT,
        SensorDeviceClass.POWER,
        "oduConsumedPower",
    ),
)


class MiniSplitSensor(_MiniSplitBase, SensorEntity):
    """A reading from a mini-split's indoor or outdoor unit."""

    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, data, thermostat: dict, key, name, unit, device_class, field):
        super().__init__(data, thermostat)
        self._field = field
        self._attr_unique_id = f"{self._id}-{key}"
        self._attr_name = name
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class

    @property
    def native_value(self):
        value = self._unit.get(self._field)
        return None if value in INVALID else value

    async def async_update(self) -> None:
        await self.data._async_update_data()


def minisplit_sensors(data, thermostat: dict) -> list[MiniSplitSensor]:
    """The sensors one mini-split unit has data for."""
    return [
        MiniSplitSensor(data, thermostat, *spec)
        for spec in SENSORS
        if spec[4] in thermostat
    ]
