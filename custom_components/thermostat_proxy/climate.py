"""Thermostat Proxy climate platform."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import contextlib
from dataclasses import dataclass
import datetime
import logging
import math
import time
from typing import Any, Final

import voluptuous as vol

from homeassistant.components.climate import PLATFORM_SCHEMA, ClimateEntity
from homeassistant.components.climate.const import (
    ATTR_CURRENT_HUMIDITY,
    ATTR_CURRENT_TEMPERATURE,
    ATTR_FAN_MODE,
    ATTR_HVAC_ACTION,
    ATTR_HVAC_MODE,
    ATTR_MAX_TEMP,
    ATTR_MIN_TEMP,
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
    ATTR_TARGET_TEMP_STEP,
    DOMAIN as CLIMATE_DOMAIN,
    SERVICE_SET_FAN_MODE,
    SERVICE_SET_HVAC_MODE,
    SERVICE_SET_TEMPERATURE,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.components.logbook import DOMAIN as LOGBOOK_DOMAIN

try:
    from homeassistant.components.logbook import SERVICE_LOG as LOGBOOK_SERVICE_LOG
except ImportError:  # Older HA versions don't expose SERVICE_LOG
    LOGBOOK_SERVICE_LOG = "log"
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_TEMPERATURE,
    ATTR_UNIT_OF_MEASUREMENT,
    CONF_NAME,
    PRECISION_TENTHS,
    PRECISION_WHOLE,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import (
    CoreState,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    ATTR_ACTIVE_HUMIDITY_SENSOR,
    ATTR_ACTIVE_HUMIDITY_SENSOR_ENTITY_ID,
    ATTR_ACTIVE_SENSOR,
    ATTR_ACTIVE_SENSOR_ENTITY_ID,
    ATTR_HUMIDITY_OVERDRIVE_ACTIVE,
    ATTR_REAL_CURRENT_HUMIDITY,
    ATTR_REAL_CURRENT_TEMPERATURE,
    ATTR_REAL_TARGET_TEMPERATURE,
    ATTR_SELECTED_SENSOR_OPTIONS,
    ATTR_UNAVAILABLE_ENTITIES,
    CONF_COOLDOWN_PERIOD,
    CONF_DEFAULT_SENSOR,
    CONF_DEFAULT_TARGET_HUMIDITY,
    CONF_DISABLE_AUTO_SWITCH,
    CONF_FALLBACK_TIMEOUT,
    CONF_MAX_HUMIDITY_OVERCOOL,
    CONF_MAX_SYNC_OFFSET,
    CONF_MAX_TEMP,
    CONF_MIN_DUAL_TEMP_SPREAD,
    CONF_MIN_TEMP,
    CONF_OVERDRIVE_OFFSET,
    CONF_PHYSICAL_SENSOR_NAME,
    CONF_PHYSICAL_TARGET_CHANGE_BEHAVIOR,
    CONF_PHYSICAL_TEMPERATURE_SENSOR,
    CONF_PRESERVE_VIRTUAL_TARGET,
    CONF_SENSOR_CHANGE_THRESHOLD,
    CONF_SENSOR_ENTITY_ID,
    CONF_SENSOR_HUMIDITY_ENTITY_ID,
    CONF_SENSOR_NAME,
    CONF_SENSORS,
    CONF_THERMOSTAT,
    CONF_UNIQUE_ID,
    CONF_USE_LAST_ACTIVE_SENSOR,
    DEFAULT_COOLDOWN_PERIOD,
    DEFAULT_DISABLE_AUTO_SWITCH,
    DEFAULT_FALLBACK_TIMEOUT,
    DEFAULT_HUMIDITY_DEADBAND,
    DEFAULT_MAX_HUMIDITY_OVERCOOL,
    DEFAULT_MIN_DUAL_TEMP_SPREAD_CELSIUS,
    DEFAULT_MIN_DUAL_TEMP_SPREAD_FAHRENHEIT,
    DEFAULT_NAME,
    DEFAULT_OVERDRIVE_OFFSET,
    DEFAULT_PRESERVE_VIRTUAL_TARGET,
    DEFAULT_SENSOR_CHANGE_THRESHOLD,
    DEFAULT_TARGET_HUMIDITY,
    MAX_FALLBACK_TIMEOUT_MINUTES,
    MAX_TARGET_HUMIDITY,
    MIN_TARGET_HUMIDITY,
    OVERDRIVE_ADJUSTMENT_COOL,
    PHYSICAL_SENSOR_NAME,
    PHYSICAL_SENSOR_SENTINEL,
    SPREAD_TOLERANCE,
    TARGET_CHANGE_BEHAVIOR_AUTO_SWITCH,
    TARGET_CHANGE_BEHAVIOR_DISABLE_AUTO_SWITCH,
    TARGET_CHANGE_BEHAVIOR_PRESERVE_VIRTUAL_TARGET,
    UNINITIALIZED_TEMP_CELSIUS,
    UNINITIALIZED_TEMP_FAHRENHEIT,
)
from .helpers import extract_entity_config

# Defined locally because homeassistant.components.climate.const does not
# export these constants in all supported HA versions.
ATTR_HUMIDITY = "humidity"
ATTR_MIN_HUMIDITY = "min_humidity"
ATTR_MAX_HUMIDITY = "max_humidity"
SERVICE_SET_HUMIDITY = "set_humidity"

_LOGGER = logging.getLogger(__name__)

DEFAULT_PRECISION = 0.1
PENDING_REQUEST_TOLERANCE_MIN = 0.05
PENDING_REQUEST_TOLERANCE_MAX = 0.5
MAX_TRACKED_REAL_TARGET_REQUESTS = 5
PENDING_REQUEST_TIMEOUT = 120.0  # Seconds before a pending request expires
EXTERNAL_CHANGE_TOLERANCE = (
    0.2  # Degrees to ignore as noise/rounding for external detection
)
POST_WRITE_GRACE_PERIOD = 45.0  # Seconds to ignore external changes after a write
REALIGN_TARGET_TOLERANCE = (
    0.1  # Tolerance for "already at target" checks during realignment
)
REAL_ROUNDING_HYSTERESIS_FRACTION = (
    0.25  # Extra fraction of step required to flip target on real-only jitter
)
OVERDRIVE_IDLE_ACTIONS = (HVACAction.IDLE, HVACAction.FAN)
_UNSET: Final = object()

# Attributes supplied by ClimateEntity itself that must NOT be overridden by
# forwarding the physical thermostat's attributes, otherwise the front-end sees
# the wrong preset/temperature metadata.
_RESERVED_REAL_ATTRIBUTES = {
    "temperature",
    "current_temperature",
    "hvac_modes",
    "hvac_mode",
    "preset_modes",
    "preset_mode",
    "target_temp_step",
    "supported_features",
    "fan_mode",
    "fan_modes",
    "swing_mode",
    "swing_modes",
    "swing_horizontal_mode",
    "swing_horizontal_modes",
    "target_temp_high",
    "target_temp_low",
    "current_humidity",
    "humidity",
    "min_humidity",
    "max_humidity",
    "min_temp",
    "max_temp",
    "temperature_unit",
}

# Extensibility hook: add HVACMode values here to block remote sensors in those modes.
UNSUPPORTED_REMOTE_MODES: set[HVACMode] = set()

SENSOR_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_SENSOR_NAME): cv.string,
        vol.Required(CONF_SENSOR_ENTITY_ID): cv.entity_id,
        vol.Optional(CONF_SENSOR_HUMIDITY_ENTITY_ID): vol.Any(cv.entity_id, None),
    }
)

PLATFORM_SCHEMA = PLATFORM_SCHEMA.extend(
    {
        vol.Required(CONF_THERMOSTAT): cv.entity_id,
        vol.Required(CONF_SENSORS): vol.All(
            cv.ensure_list, vol.Length(min=1), [SENSOR_SCHEMA]
        ),
        vol.Optional(CONF_NAME, default=DEFAULT_NAME): cv.string,
        vol.Optional(CONF_UNIQUE_ID): cv.string,
        vol.Optional(CONF_DEFAULT_SENSOR): cv.string,
        vol.Optional(CONF_PHYSICAL_SENSOR_NAME): cv.string,
        vol.Optional(CONF_PHYSICAL_TEMPERATURE_SENSOR): vol.Any(
            cv.entity_domain("sensor"), None
        ),
        vol.Optional(CONF_USE_LAST_ACTIVE_SENSOR, default=False): cv.boolean,
        vol.Optional(CONF_COOLDOWN_PERIOD, default=DEFAULT_COOLDOWN_PERIOD): vol.All(
            cv.time_period, cv.positive_timedelta
        ),
        vol.Optional(CONF_FALLBACK_TIMEOUT, default=DEFAULT_FALLBACK_TIMEOUT): vol.All(
            vol.Coerce(int),
            vol.Range(min=0, max=MAX_FALLBACK_TIMEOUT_MINUTES),
        ),
        vol.Optional(CONF_MIN_TEMP): vol.Coerce(float),
        vol.Optional(CONF_MAX_TEMP): vol.Coerce(float),
        vol.Optional(CONF_MAX_SYNC_OFFSET): vol.Coerce(float),
        vol.Optional(
            CONF_DISABLE_AUTO_SWITCH, default=DEFAULT_DISABLE_AUTO_SWITCH
        ): cv.boolean,
        vol.Optional(
            CONF_PRESERVE_VIRTUAL_TARGET, default=DEFAULT_PRESERVE_VIRTUAL_TARGET
        ): cv.boolean,
        vol.Optional(CONF_PHYSICAL_TARGET_CHANGE_BEHAVIOR): vol.In(
            [
                TARGET_CHANGE_BEHAVIOR_AUTO_SWITCH,
                TARGET_CHANGE_BEHAVIOR_DISABLE_AUTO_SWITCH,
                TARGET_CHANGE_BEHAVIOR_PRESERVE_VIRTUAL_TARGET,
            ]
        ),
        vol.Optional(
            CONF_SENSOR_CHANGE_THRESHOLD, default=DEFAULT_SENSOR_CHANGE_THRESHOLD
        ): vol.Coerce(float),
        vol.Optional(
            CONF_MAX_HUMIDITY_OVERCOOL, default=DEFAULT_MAX_HUMIDITY_OVERCOOL
        ): vol.Coerce(float),
        vol.Optional(
            CONF_DEFAULT_TARGET_HUMIDITY, default=DEFAULT_TARGET_HUMIDITY
        ): vol.All(
            vol.Coerce(int),
            vol.Range(min=MIN_TARGET_HUMIDITY, max=MAX_TARGET_HUMIDITY),
        ),
        vol.Optional(CONF_MIN_DUAL_TEMP_SPREAD): vol.Coerce(float),
        vol.Optional(
            CONF_OVERDRIVE_OFFSET, default=DEFAULT_OVERDRIVE_OFFSET
        ): vol.Coerce(float),
    }
)


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Set up a Thermostat Proxy entity from YAML."""
    entity_config = extract_entity_config(config)

    async_add_entities(
        [
            CustomThermostatEntity(
                hass=hass,
                name=config.get(CONF_NAME, DEFAULT_NAME),
                real_thermostat=config[CONF_THERMOSTAT],
                sensors=config[CONF_SENSORS],
                unique_id=config.get(CONF_UNIQUE_ID),
                **entity_config,
            )
        ]
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up a Thermostat Proxy entity from a config entry."""
    data = entry.data
    sensors = data.get(CONF_SENSORS) or []
    if not sensors:
        _LOGGER.error(
            "Config entry %s is missing sensors; skipping Thermostat Proxy creation",
            entry.entry_id,
        )
        return

    config = {**entry.data, **entry.options}
    physical_sensor_name = config.get(CONF_PHYSICAL_SENSOR_NAME, PHYSICAL_SENSOR_NAME)
    valid_sensor_names = [sensor[CONF_SENSOR_NAME] for sensor in sensors]
    if physical_sensor_name not in valid_sensor_names:
        valid_sensor_names.append(physical_sensor_name)

    entity_config = extract_entity_config(
        config,
        valid_sensor_names=valid_sensor_names,
        entry_id=entry.entry_id,
        physical_sensor_name=physical_sensor_name,
    )

    async_add_entities(
        [
            CustomThermostatEntity(
                hass=hass,
                name=data.get(CONF_NAME, DEFAULT_NAME),
                real_thermostat=data[CONF_THERMOSTAT],
                sensors=sensors,
                unique_id=data.get(CONF_UNIQUE_ID) or entry.entry_id,
                **entity_config,
            )
        ]
    )


@dataclass
class SensorConfig:
    """Configuration for a temperature and optional humidity sensor."""

    name: str
    entity_id: str | None
    humidity_entity_id: str | None = None
    is_physical: bool = False


@dataclass
class ThermostatProxyExtraStoredData(ExtraStoredData):
    """Extra stored data persisted independently of entity availability."""

    virtual_target_temperature: float | None = None
    virtual_target_temperature_low: float | None = None
    virtual_target_temperature_high: float | None = None
    selected_sensor_name: str | None = None
    virtual_target_humidity: int | None = None
    last_real_target_temp: float | None = None
    last_real_target_temp_low: float | None = None
    last_real_target_temp_high: float | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict of extra stored data."""
        return {
            "virtual_target_temperature": self.virtual_target_temperature,
            "virtual_target_temperature_low": self.virtual_target_temperature_low,
            "virtual_target_temperature_high": self.virtual_target_temperature_high,
            "selected_sensor_name": self.selected_sensor_name,
            "virtual_target_humidity": self.virtual_target_humidity,
            "last_real_target_temp": self.last_real_target_temp,
            "last_real_target_temp_low": self.last_real_target_temp_low,
            "last_real_target_temp_high": self.last_real_target_temp_high,
        }

    @classmethod
    def from_dict(cls, data: Any) -> ThermostatProxyExtraStoredData:
        """Build validated extra stored data from a mapping."""
        if not isinstance(data, Mapping):
            return cls()
        raw_sensor = data.get("selected_sensor_name")
        raw_humidity = data.get("virtual_target_humidity")
        humidity: int | None = None
        if raw_humidity is not None and not isinstance(raw_humidity, bool):
            with contextlib.suppress(ValueError, TypeError):
                humidity = int(raw_humidity)
        return cls(
            virtual_target_temperature=_coerce_temperature(
                data.get("virtual_target_temperature")
            ),
            virtual_target_temperature_low=_coerce_temperature(
                data.get("virtual_target_temperature_low")
            ),
            virtual_target_temperature_high=_coerce_temperature(
                data.get("virtual_target_temperature_high")
            ),
            selected_sensor_name=raw_sensor if isinstance(raw_sensor, str) else None,
            virtual_target_humidity=humidity,
            last_real_target_temp=_coerce_temperature(
                data.get("last_real_target_temp")
            ),
            last_real_target_temp_low=_coerce_temperature(
                data.get("last_real_target_temp_low")
            ),
            last_real_target_temp_high=_coerce_temperature(
                data.get("last_real_target_temp_high")
            ),
        )


class CustomThermostatEntity(RestoreEntity, ClimateEntity):
    """Thermostat proxy that can borrow any temperature sensor."""

    _attr_should_poll = False
    _attr_translation_key = "thermostat_proxy"

    def __init__(
        self,
        hass: HomeAssistant,
        name: str,
        real_thermostat: str,
        sensors: list[dict[str, Any]],
        default_sensor: str | None,
        unique_id: str | None,
        physical_sensor_name: str | None,
        use_last_active_sensor: bool,
        cooldown_period: float | int | datetime.timedelta = 0,
        fallback_timeout: float | int = DEFAULT_FALLBACK_TIMEOUT,
        user_min_temp: float | None = None,
        user_max_temp: float | None = None,
        max_sync_offset: float | None = None,
        disable_auto_switch: bool = False,
        preserve_virtual_target: bool = DEFAULT_PRESERVE_VIRTUAL_TARGET,
        sensor_change_threshold: float = DEFAULT_SENSOR_CHANGE_THRESHOLD,
        max_humidity_overcool: float = DEFAULT_MAX_HUMIDITY_OVERCOOL,
        default_target_humidity: int = DEFAULT_TARGET_HUMIDITY,
        min_dual_temp_spread: float | None = None,
        overdrive_offset: float = DEFAULT_OVERDRIVE_OFFSET,
        physical_temperature_sensor: str | None = None,
    ) -> None:
        self.hass = hass
        if isinstance(cooldown_period, (int, float)):
            self._cooldown_period = float(cooldown_period)
        else:
            self._cooldown_period = cooldown_period.total_seconds()
        self._fallback_timeout_seconds: float = max(0.0, float(fallback_timeout) * 60.0)
        self._fallback_timer_unsub: Callable[[], None] | None = None
        self._last_real_write_time = 0.0
        self._attr_name = name
        self._attr_unique_id = unique_id
        self._real_entity_id = real_thermostat
        self._physical_temperature_sensor_entity_id = physical_temperature_sensor
        self._physical_sensor_name = physical_sensor_name or PHYSICAL_SENSOR_NAME
        base_sensors: list[SensorConfig] = [
            SensorConfig(
                name=item[CONF_SENSOR_NAME],
                entity_id=item[CONF_SENSOR_ENTITY_ID],
                humidity_entity_id=item.get(CONF_SENSOR_HUMIDITY_ENTITY_ID),
            )
            for item in sensors
        ]
        self._sensors = self._add_physical_sensor(base_sensors)
        self._sensor_lookup: dict[str, SensorConfig] = {
            sensor.name: sensor for sensor in self._sensors
        }
        self._configured_default_sensor = (
            default_sensor if default_sensor in self._sensor_lookup else None
        )
        self._use_last_active_sensor = use_last_active_sensor
        if self._configured_default_sensor:
            self._selected_sensor_name = self._configured_default_sensor
        else:
            self._selected_sensor_name = self._sensors[0].name
        self._sensor_states: dict[str, State | None] = {}
        # TARGET_HUMIDITY is always advertised so the UI exposes the
        # humidity slider even before a remote humidity sensor is paired.
        # The overdrive logic itself guards against activating without a
        # valid humidity source via _active_preset_has_humidity().
        self._attr_supported_features = (
            ClimateEntityFeature.TARGET_TEMPERATURE
            | ClimateEntityFeature.PRESET_MODE
            | ClimateEntityFeature.TARGET_HUMIDITY
        )
        self._virtual_target_temperature: float | None = None
        self._virtual_target_temperature_low: float | None = None
        self._virtual_target_temperature_high: float | None = None
        self._temperature_unit: str | None = None
        self._real_state: State | None = None
        self._last_requested_real_target: float | None = None
        self._recent_real_target_requests: list[tuple[float, float]] = (
            []
        )  # (target, timestamp)
        self._last_real_target_temp: float | None = None
        self._last_real_target_temp_low: float | None = None
        self._last_real_target_temp_high: float | None = None
        self._unsub_listeners: list[Callable[[], None]] = []
        self._min_temp: float | None = None
        self._max_temp: float | None = None
        self._user_min_temp: float | None = user_min_temp
        self._user_max_temp: float | None = user_max_temp
        self._max_sync_offset: float | None = max_sync_offset
        self._disable_auto_switch: bool = disable_auto_switch
        self._preserve_virtual_target: bool = preserve_virtual_target
        self._sensor_change_threshold: float = float(sensor_change_threshold)
        self._max_humidity_overcool: float = float(max_humidity_overcool)
        self._default_target_humidity: int = int(default_target_humidity)
        self._virtual_target_humidity: int = int(default_target_humidity)
        self._active_overdrive_humidity: bool = False
        self._sensor_humidity_states: dict[str, State | None] = {}
        self._last_acted_sensor_temp: float | None = None
        self._target_temp_step: float | None = None
        self._precision_override: float | None = None
        self._entity_health: dict[str, bool] = {}
        self._command_lock = asyncio.Lock()
        self._sensor_realign_task: asyncio.Task | None = None
        self._realign_trigger_source: str | None = None
        self._cooldown_timer_unsub: Callable[[], None] | None = None
        self._pending_cooldown_trigger_source: str | None = None
        self._sensor_precisions: dict[str, float] = {}
        self._active_overdrive_heat: bool = False
        self._active_overdrive_cool: bool = False
        self._min_dual_temp_spread: float | None = (
            float(min_dual_temp_spread) if min_dual_temp_spread is not None else None
        )
        self._overdrive_offset: float = (
            float(overdrive_offset)
            if overdrive_offset is not None
            else DEFAULT_OVERDRIVE_OFFSET
        )
        self._last_commanded_real_target: float | None = None
        self._last_snapped_real_target: float | None = None
        self._last_commanded_real_target_low: float | None = None
        self._last_commanded_real_target_high: float | None = None
        self._last_snapped_real_target_low: float | None = None
        self._last_snapped_real_target_high: float | None = None
        self._awaiting_fallback_recovery: bool = False
        self._fallback_recovery_grace_until: float = 0.0

    def _log_debug(self, msg: str, *args: Any) -> None:
        """Log diagnostic information."""
        _LOGGER.debug(msg, *args)

    async def async_added_to_hass(self) -> None:
        """Finish setup when entity is added."""

        await super().async_added_to_hass()
        self._real_state = self.hass.states.get(self._real_entity_id)
        self._update_real_temperature_limits()
        self._temperature_unit = self._discover_temperature_unit()
        await self._async_restore_state()
        for sensor in self._sensors:
            if sensor.is_physical:
                continue
            self._sensor_states[sensor.entity_id] = self.hass.states.get(
                sensor.entity_id
            )
            self._update_sensor_health_from_state(
                sensor.entity_id, self._sensor_states[sensor.entity_id]
            )
            self._sensor_precisions[sensor.entity_id] = self._infer_sensor_precision(
                self._sensor_states[sensor.entity_id]
            )
            if sensor.humidity_entity_id:
                self._sensor_humidity_states[sensor.humidity_entity_id] = (
                    self.hass.states.get(sensor.humidity_entity_id)
                )
        if self._physical_temperature_sensor_entity_id:
            phys_state = self.hass.states.get(
                self._physical_temperature_sensor_entity_id
            )
            self._sensor_precisions[self._physical_temperature_sensor_entity_id] = (
                self._infer_sensor_precision(phys_state)
            )
            self._get_real_current_temperature()
        if (live_real_target := self._get_real_target_temperature()) is not None:
            self._last_real_target_temp = live_real_target
        if (live_real_low := self._get_real_target_temperature_low()) is not None:
            self._last_real_target_temp_low = live_real_low
        if (live_real_high := self._get_real_target_temperature_high()) is not None:
            self._last_real_target_temp_high = live_real_high

        if self._virtual_target_temperature is None:
            seed_temp = self._get_real_target_temperature()
            if seed_temp is None:
                seed_temp = self._get_active_sensor_temperature()
            if seed_temp is None:
                seed_temp = self._get_real_current_temperature()
            self._virtual_target_temperature = self._apply_target_constraints(seed_temp)
        if self._virtual_target_humidity is None:
            self._virtual_target_humidity = self._default_target_humidity
        self._initialize_missing_virtual_range_targets()
        self._enforce_hvac_mode_restrictions()
        await self._async_subscribe_to_states()
        if self._is_in_sensor_fallback():
            self._schedule_fallback_timer()

    def _initialize_missing_virtual_range_targets(self) -> None:
        """Seed missing endpoints without replacing established virtual targets."""
        if self._virtual_target_temperature_low is None:
            real_low = self._get_real_target_temperature_low()
            if real_low is not None:
                self._virtual_target_temperature_low = self._apply_target_constraints(
                    real_low
                )
        if self._virtual_target_temperature_high is None:
            real_high = self._get_real_target_temperature_high()
            if real_high is not None:
                self._virtual_target_temperature_high = self._apply_target_constraints(
                    real_high
                )

    async def _async_subscribe_to_states(self) -> None:
        """Listen for updates to real thermostat and sensors."""

        self._unsub_listeners.append(
            async_track_state_change_event(
                self.hass,
                [self._real_entity_id],
                self._async_handle_real_state_event,
            )
        )

        if self._physical_temperature_sensor_entity_id:
            self._unsub_listeners.append(
                async_track_state_change_event(
                    self.hass,
                    [self._physical_temperature_sensor_entity_id],
                    self._async_handle_physical_temperature_event,
                )
            )

        sensor_entity_ids = [
            sensor.entity_id
            for sensor in self._sensors
            if not sensor.is_physical and sensor.entity_id
        ]
        self._unsub_listeners.append(
            async_track_state_change_event(
                self.hass,
                sensor_entity_ids,
                self._async_handle_sensor_state_event,
            )
        )

        humidity_entity_ids = [
            sensor.humidity_entity_id
            for sensor in self._sensors
            if not sensor.is_physical and sensor.humidity_entity_id
        ]
        if humidity_entity_ids:
            self._unsub_listeners.append(
                async_track_state_change_event(
                    self.hass,
                    humidity_entity_ids,
                    self._async_handle_humidity_sensor_state_event,
                )
            )

    async def async_will_remove_from_hass(self) -> None:
        """Clean up listeners when entity is removed."""

        await super().async_will_remove_from_hass()
        if self._sensor_realign_task and not self._sensor_realign_task.done():
            self._sensor_realign_task.cancel()
        self._cancel_cooldown_timer()
        self._cancel_fallback_timer()
        while self._unsub_listeners:
            unsubscribe = self._unsub_listeners.pop()
            unsubscribe()

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Handle entity_id change in place."""
        if hasattr(super(), "async_entity_id_changed"):
            super().async_entity_id_changed(old_entity_id)

    def _enforce_hvac_mode_restrictions(self, hvac_mode_str: str | None = None) -> None:
        """Ensure proxy is restricted to the physical sensor if in an unsupported mode."""
        if not hvac_mode_str and self._real_state:
            hvac_mode_str = self._real_state.state

        if not hvac_mode_str:
            return

        try:
            current_mode = HVACMode(hvac_mode_str)
        except ValueError:
            current_mode = None

        if (
            current_mode in UNSUPPORTED_REMOTE_MODES
            and self._selected_sensor_name != self._physical_sensor_name
        ):
            _LOGGER.info(
                "Physical thermostat is in %s mode (unsupported for remote sensors); "
                "forcing '%s' preset to ensure safety",
                hvac_mode_str,
                self._physical_sensor_name,
            )
            self._selected_sensor_name = self._physical_sensor_name
            self._reset_fallback_recovery_state()
            self._cancel_fallback_timer()
            self._schedule_logbook(
                f"Automatically reverted to '{self._physical_sensor_name}' because '{hvac_mode_str}' mode does not support remote sensors"
            )

    def _sync_virtual_targets_on_mode_transition(
        self, old_mode_str: str, new_mode_str: str
    ) -> None:
        """Handle mode transition target sync between dual and single setpoint modes."""
        if old_mode_str in (HVACMode.HEAT_COOL, HVACMode.AUTO) and new_mode_str in (
            HVACMode.COOL,
            HVACMode.HEAT,
        ):
            if new_mode_str == HVACMode.COOL:
                if self._virtual_target_temperature_high is not None:
                    self._virtual_target_temperature = (
                        self._virtual_target_temperature_high
                    )
                else:
                    rt = self._get_real_target_temperature()
                    if rt is not None:
                        self._virtual_target_temperature = (
                            self._apply_target_constraints(rt)
                        )
            elif new_mode_str == HVACMode.HEAT:
                if self._virtual_target_temperature_low is not None:
                    self._virtual_target_temperature = (
                        self._virtual_target_temperature_low
                    )
                else:
                    rt = self._get_real_target_temperature()
                    if rt is not None:
                        self._virtual_target_temperature = (
                            self._apply_target_constraints(rt)
                        )
        elif old_mode_str in (HVACMode.COOL, HVACMode.HEAT) and new_mode_str in (
            HVACMode.HEAT_COOL,
            HVACMode.AUTO,
        ):
            if (
                old_mode_str == HVACMode.COOL
                and self._virtual_target_temperature is not None
            ):
                self._virtual_target_temperature_high = self._virtual_target_temperature
            elif (
                old_mode_str == HVACMode.HEAT
                and self._virtual_target_temperature is not None
            ):
                self._virtual_target_temperature_low = self._virtual_target_temperature

    @callback
    def _async_handle_real_state_event(
        self, event: Event[EventStateChangedData]
    ) -> None:
        """Handle updates to the linked thermostat."""

        old_state: State | None = event.data.get("old_state")
        new_state: State | None = event.data.get("new_state")

        self._log_debug(
            "Real thermostat state event: old_state=%s, new_state=%s",
            old_state.state if old_state else None,
            new_state.state if new_state else None,
        )

        self._real_state = new_state
        self._update_real_temperature_limits()
        if not new_state:
            self.async_write_ha_state()
            return

        self._enforce_hvac_mode_restrictions(new_state.state)

        mode_changed = old_state is not None and old_state.state != new_state.state
        if mode_changed:
            self._reset_overdrive_state()
            self._reset_commanded_targets()
            self._reset_fallback_recovery_state()

        # Handle mode transition target sync between dual and single setpoint modes
        if mode_changed and old_state is not None:
            self._sync_virtual_targets_on_mode_transition(
                old_state.state, new_state.state
            )

        # Targets may arrive after the mode changes, or on first appearance.
        if self.is_range_mode:
            self._initialize_missing_virtual_range_targets()

        self._temperature_unit = self._discover_temperature_unit()
        real_target = self._get_real_target_temperature()
        if self._virtual_target_temperature is None and real_target is not None:
            self._virtual_target_temperature = self._apply_target_constraints(
                real_target
            )

        # Check if the device just became available, switched from Off, or changed HVAC mode
        was_not_controlling = old_state is None or old_state.state in (
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
            HVACMode.OFF,
        )
        skip_external_change = was_not_controlling or mode_changed

        old_real_target = (
            _coerce_temperature(old_state.attributes.get(ATTR_TEMPERATURE))
            if old_state
            else None
        )

        if real_target is not None:
            # Compare reported state transitions, not an optimistic command value.
            previous_real_target = (
                old_real_target
                if old_real_target is not None
                else self._last_real_target_temp
            )
            self._last_real_target_temp = real_target
            strict_tolerance = self._pending_request_tolerance()

            # 75% of step size accounts for rounding drift without swallowing real changes
            step_size = self.target_temperature_step or 0
            loose_tolerance = self._loose_request_tolerance()
            abs_tol = (step_size * 0.5) if step_size else EXTERNAL_CHANGE_TOLERANCE

            # Two-tiered matching: strict consumes, loose suppresses.
            if self._consume_real_target_request(real_target, strict_tolerance):
                self._last_snapped_real_target = real_target
                self._log_debug(
                    "Real target %s matched pending request (strict)", real_target
                )
            elif self._has_pending_real_target_request(real_target, loose_tolerance):
                self._consume_real_target_request(real_target, loose_tolerance)
                self._last_snapped_real_target = real_target
                self._log_debug(
                    "Real target %s matched pending request (loose) - ignoring potential external change",
                    real_target,
                )
            elif previous_real_target is not None:
                # Compare to last known target
                time_since_write = time.monotonic() - self._last_real_write_time
                is_recent_write = time_since_write < POST_WRITE_GRACE_PERIOD

                if skip_external_change:
                    self._log_debug(
                        "Thermostat mode changed or returned to active state; updated target to %s without triggering external change",
                        real_target,
                    )
                elif self._should_suppress_external_target_sync():
                    self._last_snapped_real_target = self._resolve_snapped_target(
                        real_target,
                        self._last_commanded_real_target,
                        loose_tolerance,
                    )
                    self._log_debug(
                        "Real target %s changed during automatic sensor fallback or recovery - ignoring potential external change",
                        real_target,
                    )
                elif is_recent_write:
                    self._last_snapped_real_target = self._resolve_snapped_target(
                        real_target,
                        self._last_commanded_real_target,
                        loose_tolerance,
                        default=self._last_snapped_real_target,
                    )
                    self._log_debug(
                        "Real target %s changed during post-write grace period (%.1fs < %.1fs) - ignoring potential echo",
                        real_target,
                        time_since_write,
                        POST_WRITE_GRACE_PERIOD,
                    )
                else:
                    if not math.isclose(
                        real_target,
                        previous_real_target,
                        abs_tol=abs_tol,
                    ):
                        if self._is_snapped_target_readback(
                            real_val=real_target,
                            commanded_val=self._last_commanded_real_target,
                            snapped_val=self._last_snapped_real_target,
                            previous_val=previous_real_target,
                            old_val=old_real_target,
                            loose_tolerance=loose_tolerance,
                            abs_tol=abs_tol,
                        ):
                            self._last_snapped_real_target = real_target
                            self._log_debug(
                                "Real target %s matches snapped/commanded target %s - ignoring as read-back",
                                real_target,
                                self._last_commanded_real_target,
                            )
                        else:
                            _LOGGER.info(
                                "Detected potential external change: %s -> %s (tolerance %s)",
                                previous_real_target,
                                real_target,
                                abs_tol,
                            )
                            self._handle_external_real_target_change(
                                real_target, previous_real_target
                            )
            else:
                self._log_debug("Initial real target captured: %s", real_target)

        # Track dual setpoint changes on the physical thermostat
        old_real_low = (
            _coerce_temperature(old_state.attributes.get(ATTR_TARGET_TEMP_LOW))
            if old_state
            else None
        )
        old_real_high = (
            _coerce_temperature(old_state.attributes.get(ATTR_TARGET_TEMP_HIGH))
            if old_state
            else None
        )
        real_target_low = self._get_real_target_temperature_low()
        real_target_high = self._get_real_target_temperature_high()
        if real_target_low is not None or real_target_high is not None:
            self._detect_external_dual_target_change(
                real_target_low,
                real_target_high,
                skip_external_change,
                old_real_low=old_real_low,
                old_real_high=old_real_high,
            )

        if new_state.state in (HVACMode.OFF, STATE_UNAVAILABLE, STATE_UNKNOWN):
            self._cancel_cooldown_timer()
            self._reset_fallback_recovery_state()
        else:
            self._schedule_target_realign(trigger_source="real")
        self.async_write_ha_state()

    @callback
    def _async_handle_physical_temperature_event(
        self, event: Event[EventStateChangedData]
    ) -> None:
        """Realign measurements without treating them as setpoint changes."""
        new_state: State | None = event.data.get("new_state")
        if self._physical_temperature_sensor_entity_id:
            self._sensor_precisions[self._physical_temperature_sensor_entity_id] = (
                self._infer_sensor_precision(new_state)
            )
            self._read_physical_temperature_sensor(new_state)
        trigger = "sensor" if self._is_physical_sensor_preset_selected() else "real"
        self._schedule_target_realign(trigger_source=trigger)
        self.async_write_ha_state()

    @callback
    def _async_handle_sensor_state_event(
        self, event: Event[EventStateChangedData]
    ) -> None:
        """Handle updates to any configured sensor."""

        entity_id = event.data.get("entity_id")
        new_state: State | None = event.data.get("new_state")

        self._log_debug(
            "Sensor %s state event: new_state=%s",
            entity_id,
            new_state.state if new_state else None,
        )

        was_in_fallback = self._is_in_sensor_fallback()
        if entity_id:
            self._sensor_states[entity_id] = new_state
            self._sensor_precisions[entity_id] = self._infer_sensor_precision(new_state)
        self._update_sensor_health_from_state(entity_id, new_state)
        is_in_fallback = self._is_in_sensor_fallback()
        if is_in_fallback != was_in_fallback:
            self._last_acted_sensor_temp = None
        if is_in_fallback:
            if not was_in_fallback:
                self._reset_overdrive_state()
            self._reset_fallback_recovery_state()
            self._schedule_fallback_timer()
        elif was_in_fallback:
            self._cancel_fallback_timer()
            self._awaiting_fallback_recovery = True
            self._fallback_recovery_grace_until = (
                time.monotonic() + POST_WRITE_GRACE_PERIOD
            )
        if self._is_active_sensor_entity(entity_id):
            self._schedule_target_realign(trigger_source="sensor")
        self.async_write_ha_state()

    def _is_physical_sensor_preset_selected(self) -> bool:
        """Return True if the physical thermostat preset is currently selected."""
        sensor = self._sensor_lookup.get(self._selected_sensor_name)
        return not sensor or sensor.is_physical

    def _is_remote_sensor_controlling(self) -> bool:
        """Return True if a healthy remote sensor preset is actively controlling."""
        return self.preset_mode != self._physical_sensor_name

    def _is_in_sensor_fallback(self) -> bool:
        """Return True when a remote preset is selected but falling back to physical."""
        return (
            not self._is_physical_sensor_preset_selected()
            and not self._is_remote_sensor_controlling()
        )

    def _should_suppress_external_target_sync(self) -> bool:
        """Return True if external target detection should be suppressed for fallback."""
        if self._is_in_sensor_fallback() or self._awaiting_fallback_recovery:
            return True
        return time.monotonic() < self._fallback_recovery_grace_until

    def _reset_fallback_recovery_state(self) -> None:
        """Clear pending post-fallback recovery suppression state."""
        self._awaiting_fallback_recovery = False
        self._fallback_recovery_grace_until = 0.0

    def _clear_awaiting_fallback_recovery_if_active(self) -> None:
        """Clear pending recovery flag once remote control is no longer in fallback."""
        if not self._is_in_sensor_fallback():
            self._awaiting_fallback_recovery = False

    def _cancel_fallback_timer(self) -> None:
        """Cancel any pending permanent-fallback timer."""
        if self._fallback_timer_unsub:
            self._fallback_timer_unsub()
            self._fallback_timer_unsub = None

    def _schedule_fallback_timer(self) -> None:
        """Schedule permanent switch to physical preset if sensor stays unavailable."""
        if (
            self._fallback_timeout_seconds <= 0
            or self._fallback_timer_unsub is not None
        ):
            return
        self._fallback_timer_unsub = async_call_later(
            self.hass,
            self._fallback_timeout_seconds,
            self._async_commit_permanent_fallback,
        )

    @callback
    def _async_commit_permanent_fallback(self, _now: datetime.datetime) -> None:
        """Permanently switch to the physical preset after prolonged sensor dropout."""
        self._fallback_timer_unsub = None
        if not self._is_in_sensor_fallback():
            return

        dropped_sensor = self._selected_sensor_name
        self._selected_sensor_name = self._physical_sensor_name
        self._reset_overdrive_state()
        self._reset_commanded_targets()
        self._reset_fallback_recovery_state()
        self._last_acted_sensor_temp = None

        minutes = self._fallback_timeout_seconds / 60.0
        duration_display = (
            f"{int(minutes)} minute{'s' if int(minutes) != 1 else ''}"
            if minutes.is_integer()
            else f"{minutes:.1f} minutes"
        )
        message = (
            f"Permanently switched to '{self._physical_sensor_name}' because "
            f"'{dropped_sensor}' remained unavailable for {duration_display}"
        )
        _LOGGER.warning("%s %s", self.entity_id, message)
        self._schedule_logbook(message)
        self._schedule_target_realign(trigger_source="preset")
        self.async_write_ha_state()

    @staticmethod
    def _resolve_snapped_target(
        real_val: float,
        commanded_val: float | None,
        loose_tolerance: float,
        *,
        default: float | None = None,
    ) -> float | None:
        """Return real_val when within loose_tolerance of commanded_val, else default."""
        if commanded_val is not None and math.isclose(
            real_val, commanded_val, abs_tol=loose_tolerance
        ):
            return real_val
        return default

    def _reset_overdrive_state(self) -> None:
        """Reset all active overdrive flags."""
        self._active_overdrive_heat = False
        self._active_overdrive_cool = False
        self._active_overdrive_humidity = False

    def _reset_commanded_targets(
        self, *, single: bool = True, dual: bool = True
    ) -> None:
        """Reset tracked commanded and snapped real thermostat targets."""
        if single:
            self._last_commanded_real_target = None
            self._last_snapped_real_target = None
        if dual:
            self._last_commanded_real_target_low = None
            self._last_commanded_real_target_high = None
            self._last_snapped_real_target_low = None
            self._last_snapped_real_target_high = None

    @staticmethod
    def _is_snapped_target_readback(
        real_val: float,
        commanded_val: float | None,
        snapped_val: float | None,
        previous_val: float | None,
        old_val: float | None,
        loose_tolerance: float,
        abs_tol: float,
    ) -> bool:
        """Return True if real_val is a hardware-snapped read-back of commanded_val."""
        if commanded_val is None or not math.isclose(
            real_val, commanded_val, abs_tol=loose_tolerance
        ):
            return False
        return (
            (
                snapped_val is not None
                and math.isclose(real_val, snapped_val, abs_tol=abs_tol)
            )
            or (
                old_val is not None and math.isclose(real_val, old_val, abs_tol=abs_tol)
            )
            or (
                previous_val is not None
                and math.isclose(previous_val, commanded_val, abs_tol=abs_tol)
            )
        )

    def _is_active_sensor_entity(self, entity_id: str | None) -> bool:
        if not entity_id:
            return False
        sensor = self._sensor_lookup.get(self._selected_sensor_name)
        if not sensor or sensor.is_physical:
            return False
        return sensor.entity_id == entity_id

    def _loose_request_tolerance(self) -> float:
        """Return the loose tolerance used when matching hardware-snapped targets."""
        step_size = self.target_temperature_step or 0
        return max(PENDING_REQUEST_TOLERANCE_MAX, step_size * 0.75)

    @staticmethod
    def _matches_snapped_target(
        current: float | None,
        desired: float,
        commanded: float | None,
        snapped: float | None,
        tolerance: float = REALIGN_TARGET_TOLERANCE,
    ) -> bool:
        """Return True if current already equals desired or its known snapped readback."""
        if current is None:
            return False
        if math.isclose(current, desired, abs_tol=tolerance):
            return True
        return (
            commanded is not None
            and snapped is not None
            and math.isclose(desired, commanded, abs_tol=tolerance)
            and math.isclose(current, snapped, abs_tol=tolerance)
        )

    def _consume_pending_for_endpoint(
        self, real_val: float | None, strict_tolerance: float, loose_tolerance: float
    ) -> bool:
        """Consume a matching pending request for one dual-setpoint endpoint."""
        if real_val is None:
            return False
        if self._consume_real_target_request(real_val, strict_tolerance):
            return True
        if self._has_pending_real_target_request(real_val, loose_tolerance):
            self._consume_real_target_request(real_val, loose_tolerance)
            return True
        return False

    async def _async_log_logbook(self, message: str) -> None:
        """Write an entry to the Home Assistant logbook for this entity."""
        await self.hass.services.async_call(
            LOGBOOK_DOMAIN,
            LOGBOOK_SERVICE_LOG,
            {
                "name": self.name,
                "entity_id": self.entity_id,
                "message": message,
            },
            blocking=False,
        )

    def _schedule_logbook(self, message: str) -> None:
        """Schedule a logbook entry without awaiting from synchronous callbacks."""
        self.hass.async_create_task(self._async_log_logbook(message))

    @callback
    def _async_handle_humidity_sensor_state_event(
        self, event: Event[EventStateChangedData]
    ) -> None:
        """Handle updates to any configured humidity sensor."""
        entity_id = event.data.get("entity_id")
        new_state: State | None = event.data.get("new_state")

        self._log_debug(
            "Humidity sensor %s state event: new_state=%s",
            entity_id,
            new_state.state if new_state else None,
        )

        if entity_id:
            self._sensor_humidity_states[entity_id] = new_state
        if self._is_active_humidity_sensor_entity(entity_id):
            self._schedule_target_realign(trigger_source="humidity")
        self.async_write_ha_state()

    def _is_active_humidity_sensor_entity(self, entity_id: str | None) -> bool:
        if not entity_id:
            return False
        sensor = self._sensor_lookup.get(self._selected_sensor_name)
        if not sensor or sensor.is_physical:
            return False
        return sensor.humidity_entity_id == entity_id

    def _get_active_sensor_humidity(self) -> float | None:
        sensor = self._sensor_lookup.get(self._selected_sensor_name)
        if not sensor or sensor.is_physical or not sensor.humidity_entity_id:
            return None
        state = self._sensor_humidity_states.get(sensor.humidity_entity_id)
        if state is None and self.hass is not None:
            state = self.hass.states.get(sensor.humidity_entity_id)
        if not state or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        try:
            return float(state.state)
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _coalesce_trigger_source(
        current: str | None, incoming: str | None
    ) -> str | None:
        """Coalesce queued realignment trigger sources while preserving 'preset'."""
        if current == "preset" or incoming == "preset":
            return "preset"
        if current == incoming:
            return current
        return None

    def _schedule_target_realign(
        self, retry: bool = False, trigger_source: str | None = None
    ) -> None:
        if self._sensor_realign_task and not self._sensor_realign_task.done():
            self._realign_trigger_source = self._coalesce_trigger_source(
                self._realign_trigger_source, trigger_source
            )
            return

        self._realign_trigger_source = trigger_source

        async def _run():
            try:
                current_trigger = self._realign_trigger_source
                self._realign_trigger_source = None
                await self._async_realign_real_target_from_sensor(
                    retry=retry, trigger_source=current_trigger
                )
            finally:
                self._sensor_realign_task = None

        self._sensor_realign_task = self.hass.async_create_task(_run())

    def _handle_external_real_target_change(
        self, real_target: float, previous_real_target: float | None = None
    ) -> None:
        """React to target changes made outside the proxy."""

        if (
            self._disable_auto_switch
            and self._selected_sensor_name != self._physical_sensor_name
        ):
            if self._preserve_virtual_target:
                self._log_debug(
                    "Ignoring external real target change while preserving the virtual target: %s -> %s",
                    previous_real_target,
                    real_target,
                )
                self._last_snapped_real_target = None
                return
            if (
                previous_real_target is not None
                and self._virtual_target_temperature is not None
            ):
                delta = real_target - previous_real_target
                derived = self._virtual_target_temperature + delta
                new_virtual = self._apply_target_constraints(derived)
                if new_virtual is not None:
                    tolerance = (self.precision or DEFAULT_PRECISION) * 0.5
                    if not math.isclose(
                        self._virtual_target_temperature, new_virtual, abs_tol=tolerance
                    ):
                        self.hass.async_create_task(
                            self._async_log_virtual_target_sync(
                                new_virtual,
                                real_target,
                                previous_real_target=previous_real_target,
                            )
                        )
                        self._virtual_target_temperature = new_virtual
                        self._last_real_write_time = time.monotonic()
                        self._reset_overdrive_state()
                        self._reset_commanded_targets(single=True, dual=False)
                        self.async_write_ha_state()
            else:
                self._log_debug(
                    "Skipping external change delta: previous_real_target=%s, virtual_target=%s",
                    previous_real_target,
                    self._virtual_target_temperature,
                )
            return

        self._reset_overdrive_state()
        self._reset_commanded_targets()

        self._virtual_target_temperature = self._apply_target_constraints(real_target)

        switched = self._selected_sensor_name != self._physical_sensor_name
        self._selected_sensor_name = self._physical_sensor_name
        self.async_write_ha_state()

        self.hass.async_create_task(
            self._async_log_physical_override(real_target, switched)
        )

    def _detect_external_dual_target_change(
        self,
        real_low: float | None,
        real_high: float | None,
        was_not_controlling: bool,
        old_real_low: float | None = None,
        old_real_high: float | None = None,
    ) -> None:
        """Detect and react to external changes to dual setpoint targets."""

        previous_low = (
            old_real_low
            if old_real_low is not None
            else self._last_real_target_temp_low
        )
        previous_high = (
            old_real_high
            if old_real_high is not None
            else self._last_real_target_temp_high
        )

        if real_low is not None:
            self._last_real_target_temp_low = real_low
        if real_high is not None:
            self._last_real_target_temp_high = real_high

        strict_tolerance = self._pending_request_tolerance()
        step_size = self.target_temperature_step or 0
        loose_tolerance = self._loose_request_tolerance()

        # Always try to consume pending requests for the current real targets
        # so they don't leak and falsely suppress future changes.
        low_pending_consumed = self._consume_pending_for_endpoint(
            real_low, strict_tolerance, loose_tolerance
        )
        if low_pending_consumed:
            self._last_snapped_real_target_low = real_low

        high_pending_consumed = self._consume_pending_for_endpoint(
            real_high, strict_tolerance, loose_tolerance
        )
        if high_pending_consumed:
            self._last_snapped_real_target_high = real_high

        if was_not_controlling:
            return

        if self._should_suppress_external_target_sync():
            if real_low is not None:
                self._last_snapped_real_target_low = self._resolve_snapped_target(
                    real_low,
                    self._last_commanded_real_target_low,
                    loose_tolerance,
                )
            if real_high is not None:
                self._last_snapped_real_target_high = self._resolve_snapped_target(
                    real_high,
                    self._last_commanded_real_target_high,
                    loose_tolerance,
                )
            self._log_debug(
                "Dual real targets (low=%s, high=%s) changed during automatic sensor fallback or recovery - ignoring potential external change",
                real_low,
                real_high,
            )
            return

        time_since_write = time.monotonic() - self._last_real_write_time
        if time_since_write < POST_WRITE_GRACE_PERIOD:
            if real_low is not None:
                self._last_snapped_real_target_low = self._resolve_snapped_target(
                    real_low,
                    self._last_commanded_real_target_low,
                    loose_tolerance,
                    default=self._last_snapped_real_target_low,
                )
            if real_high is not None:
                self._last_snapped_real_target_high = self._resolve_snapped_target(
                    real_high,
                    self._last_commanded_real_target_high,
                    loose_tolerance,
                    default=self._last_snapped_real_target_high,
                )
            return

        abs_tol = (step_size * 0.5) if step_size else EXTERNAL_CHANGE_TOLERANCE

        low_changed = (
            real_low is not None
            and previous_low is not None
            and not math.isclose(real_low, previous_low, abs_tol=abs_tol)
            and not low_pending_consumed
            and not self._has_pending_real_target_request(real_low, loose_tolerance)
        )
        high_changed = (
            real_high is not None
            and previous_high is not None
            and not math.isclose(real_high, previous_high, abs_tol=abs_tol)
            and not high_pending_consumed
            and not self._has_pending_real_target_request(real_high, loose_tolerance)
        )

        if (
            low_changed
            and real_low is not None
            and self._is_snapped_target_readback(
                real_val=real_low,
                commanded_val=self._last_commanded_real_target_low,
                snapped_val=self._last_snapped_real_target_low,
                previous_val=previous_low,
                old_val=old_real_low,
                loose_tolerance=loose_tolerance,
                abs_tol=abs_tol,
            )
        ):
            self._last_snapped_real_target_low = real_low
            self._log_debug(
                "Real low target %s matches snapped/commanded target %s - ignoring as read-back",
                real_low,
                self._last_commanded_real_target_low,
            )
            low_changed = False

        if (
            high_changed
            and real_high is not None
            and self._is_snapped_target_readback(
                real_val=real_high,
                commanded_val=self._last_commanded_real_target_high,
                snapped_val=self._last_snapped_real_target_high,
                previous_val=previous_high,
                old_val=old_real_high,
                loose_tolerance=loose_tolerance,
                abs_tol=abs_tol,
            )
        ):
            self._last_snapped_real_target_high = real_high
            self._log_debug(
                "Real high target %s matches snapped/commanded target %s - ignoring as read-back",
                real_high,
                self._last_commanded_real_target_high,
            )
            high_changed = False

        if not low_changed and not high_changed:
            return

        self._reset_overdrive_state()

        _LOGGER.info(
            "Detected external dual setpoint change: low %s -> %s, high %s -> %s",
            previous_low,
            real_low,
            previous_high,
            real_high,
        )

        if (
            self._disable_auto_switch
            and self._selected_sensor_name != self._physical_sensor_name
        ):
            if self._preserve_virtual_target:
                self._log_debug(
                    "Ignoring external dual target change while preserving the virtual targets"
                )
                self._last_snapped_real_target_low = None
                self._last_snapped_real_target_high = None
                return
            if low_changed and previous_low is not None and real_low is not None:
                delta = real_low - previous_low
                if self._virtual_target_temperature_low is not None:
                    derived = self._virtual_target_temperature_low + delta
                    new_low = self._apply_target_constraints(derived)
                    if new_low is not None:
                        self._virtual_target_temperature_low = new_low
                        self._last_commanded_real_target_low = None
                        self._last_snapped_real_target_low = None
            if high_changed and previous_high is not None and real_high is not None:
                delta = real_high - previous_high
                if self._virtual_target_temperature_high is not None:
                    derived = self._virtual_target_temperature_high + delta
                    new_high = self._apply_target_constraints(derived)
                    if new_high is not None:
                        self._virtual_target_temperature_high = new_high
                        self._last_commanded_real_target_high = None
                        self._last_snapped_real_target_high = None

            self._last_real_write_time = time.monotonic()
            self.async_write_ha_state()

            if low_changed or high_changed:
                parts = []
                if high_changed and self._virtual_target_temperature_high is not None:
                    parts.append(f"High={self._virtual_target_temperature_high}")
                if low_changed and self._virtual_target_temperature_low is not None:
                    parts.append(f"Low={self._virtual_target_temperature_low}")

                if parts:
                    self._schedule_logbook(
                        f"Updated dual setpoints: {', '.join(parts)} (by Physical Thermostat Override)"
                    )

            return

        if real_low is not None:
            self._virtual_target_temperature_low = self._apply_target_constraints(
                real_low
            )
        if real_high is not None:
            self._virtual_target_temperature_high = self._apply_target_constraints(
                real_high
            )

        self._reset_commanded_targets(single=False, dual=True)

        switched = self._selected_sensor_name != self._physical_sensor_name
        self._selected_sensor_name = self._physical_sensor_name
        self.async_write_ha_state()

        real_target = self._get_real_target_temperature()
        self.hass.async_create_task(
            self._async_log_physical_override(real_target, switched)
        )

    def _record_real_target_request(self, real_target: float) -> None:
        """Track target values we have explicitly requested from the thermostat."""

        self._last_requested_real_target = real_target
        self._recent_real_target_requests.append((real_target, time.monotonic()))
        if len(self._recent_real_target_requests) > MAX_TRACKED_REAL_TARGET_REQUESTS:
            self._recent_real_target_requests.pop(0)

    def _pending_request_tolerance(self) -> float:
        """Return the tolerance used when matching pending requests."""

        precision = self.precision or DEFAULT_PRECISION
        return max(
            PENDING_REQUEST_TOLERANCE_MIN,
            min(PENDING_REQUEST_TOLERANCE_MAX, precision / 2),
        )

    def _remove_real_target_request(self, real_target: float) -> None:
        """Remove a pending request after failures so we don't ignore real updates."""

        tolerance = self._pending_request_tolerance()
        for index, (pending, _ts) in enumerate(self._recent_real_target_requests):
            if math.isclose(real_target, pending, abs_tol=tolerance):
                del self._recent_real_target_requests[index]
                break
        if self._recent_real_target_requests:
            self._last_requested_real_target = self._recent_real_target_requests[-1][0]
        else:
            self._last_requested_real_target = None

    def _cleanup_expired_pending_requests(self) -> None:
        """Remove pending requests older than PENDING_REQUEST_TIMEOUT."""

        now = time.monotonic()
        self._recent_real_target_requests = [
            (target, ts)
            for target, ts in self._recent_real_target_requests
            if now - ts < PENDING_REQUEST_TIMEOUT
        ]
        if self._recent_real_target_requests:
            self._last_requested_real_target = self._recent_real_target_requests[-1][0]
        else:
            self._last_requested_real_target = None

    def _consume_real_target_request(
        self, real_target: float, tolerance: float
    ) -> bool:
        """Return True if a state update matches one of our pending requests."""

        self._cleanup_expired_pending_requests()
        for index, (pending, _ts) in enumerate(self._recent_real_target_requests):
            if math.isclose(real_target, pending, abs_tol=tolerance):
                del self._recent_real_target_requests[index]
                if self._recent_real_target_requests:
                    self._last_requested_real_target = (
                        self._recent_real_target_requests[-1][0]
                    )
                else:
                    self._last_requested_real_target = None
                return True
        return False

    def _has_pending_real_target_request(
        self, real_target: float, tolerance: float
    ) -> bool:
        """Return True if we've already asked the thermostat for this target."""

        self._cleanup_expired_pending_requests()
        return any(
            math.isclose(real_target, pending, abs_tol=tolerance)
            for pending, _ts in self._recent_real_target_requests
        )

    def _discover_temperature_unit(self) -> str:
        if self._real_state:
            if unit := self._real_state.attributes.get("temperature_unit"):
                return unit
            if unit := self._real_state.attributes.get(ATTR_UNIT_OF_MEASUREMENT):
                return unit
        return self.hass.config.units.temperature_unit or UnitOfTemperature.CELSIUS

    def _is_uninitialized_temperature(self, value: float) -> bool:
        """Return True if value looks like an uninitialized or below-min sensor reading."""
        is_uninitialized_temp = (
            self.native_temperature_unit == UnitOfTemperature.FAHRENHEIT
            and math.isclose(value, UNINITIALIZED_TEMP_FAHRENHEIT, abs_tol=0.1)
        ) or (
            self.native_temperature_unit == UnitOfTemperature.CELSIUS
            and math.isclose(value, UNINITIALIZED_TEMP_CELSIUS, abs_tol=0.1)
        )
        is_below_min = self._min_temp is not None and value < (self._min_temp - 0.1)
        return is_uninitialized_temp or is_below_min

    def _read_physical_temperature_sensor(
        self, sensor_state: State | None | object = _UNSET
    ) -> float | None:
        """Read, validate, and track health for the optional physical temperature sensor."""
        entity_id = self._physical_temperature_sensor_entity_id
        if not entity_id:
            return None
        sensor: State | None
        if sensor_state is _UNSET:
            sensor = self.hass.states.get(entity_id)
        else:
            sensor = sensor_state  # type: ignore[assignment]
        raw_value = _coerce_temperature(sensor.state) if sensor else None
        unit = sensor.attributes.get(ATTR_UNIT_OF_MEASUREMENT) if sensor else None
        valid_units = (UnitOfTemperature.CELSIUS, UnitOfTemperature.FAHRENHEIT)
        if (
            raw_value is not None
            and math.isfinite(raw_value)
            and unit in valid_units
            and self.native_temperature_unit in valid_units
        ):
            converted = TemperatureConverter.convert(
                raw_value, unit, self.native_temperature_unit
            )
            if self._is_uninitialized_temperature(converted):
                _LOGGER.warning(
                    "Thermostat Proxy (%s): Physical temperature sensor %s reported current temperature %.1f%s; ignoring as uninitialized reading",
                    self.entity_id,
                    entity_id,
                    converted,
                    self.native_temperature_unit or "",
                )
                self._mark_entity_health(entity_id, False)
                return None
            self._mark_entity_health(entity_id, True)
            if entity_id not in self._sensor_precisions:
                self._sensor_precisions[entity_id] = self._infer_sensor_precision(
                    sensor
                )
            return converted
        self._mark_entity_health(entity_id, False)
        return None

    def _get_real_current_temperature(self) -> float | None:
        phys_sensor_value = self._read_physical_temperature_sensor()
        if not self._real_state:
            self._mark_entity_health(self._real_entity_id, False)
            return None
        if self._real_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            self._mark_entity_health(self._real_entity_id, False)
            return None
        if phys_sensor_value is not None:
            self._mark_entity_health(self._real_entity_id, True)
            return phys_sensor_value
        value = _coerce_temperature(
            self._real_state.attributes.get(ATTR_CURRENT_TEMPERATURE)
        )
        if value is not None and self._is_uninitialized_temperature(value):
            humidity = self._real_state.attributes.get(ATTR_CURRENT_HUMIDITY)
            _LOGGER.warning(
                "Thermostat Proxy (%s): Real thermostat %s reported current temperature %.1f%s (humidity: %s%%); ignoring as uninitialized reading",
                self.entity_id,
                self._real_entity_id,
                value,
                self.native_temperature_unit or "",
                humidity,
            )
            self._mark_entity_health(self._real_entity_id, False)
            return None

        self._mark_entity_health(self._real_entity_id, value is not None)
        return value

    def _get_real_target_temperature(self) -> float | None:
        if not self._real_state or self._real_state.state in (
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
        ):
            self._mark_entity_health(self._real_entity_id, False)
            return None
        value = _coerce_temperature(self._real_state.attributes.get(ATTR_TEMPERATURE))
        if value is None:
            if (
                not self.is_range_mode
                and self._get_real_target_temperature_low() is None
            ):
                self._mark_entity_health(self._real_entity_id, False)
        else:
            self._mark_entity_health(self._real_entity_id, True)
        return value

    def _get_real_target_temperature_low(self) -> float | None:
        if not self._real_state or self._real_state.state in (
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
        ):
            return None
        value = _coerce_temperature(
            self._real_state.attributes.get(ATTR_TARGET_TEMP_LOW)
        )
        if value is not None:
            self._mark_entity_health(self._real_entity_id, True)
        return value

    def _get_real_target_temperature_high(self) -> float | None:
        if not self._real_state or self._real_state.state in (
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
        ):
            return None
        value = _coerce_temperature(
            self._real_state.attributes.get(ATTR_TARGET_TEMP_HIGH)
        )
        if value is not None:
            self._mark_entity_health(self._real_entity_id, True)
        return value

    def _get_real_current_humidity(self) -> float | None:
        if not self._real_state:
            return None
        return self._real_state.attributes.get(ATTR_CURRENT_HUMIDITY)

    def _active_preset_has_humidity(self) -> bool:
        """Return True if the active preset has a paired remote humidity sensor.

        The physical preset always returns False so that humidity overdrive
        never engages using only the real thermostat's built-in reading.
        """
        active_sensor = self._sensor_lookup.get(self._selected_sensor_name)
        if not active_sensor:
            return False
        if active_sensor.is_physical:
            return False
        return bool(active_sensor.humidity_entity_id)

    def _evaluate_humidity_overdrive(
        self,
        reference_temp: float | None,
        sensor_temp: float | None,
        real_action: str | None,
    ) -> float:
        """Evaluate humidity overdrive and return the cooling offset to apply.

        Returns OVERDRIVE_ADJUSTMENT_COOL when humidity overdrive should be
        active, 0.0 otherwise.  Sets ``_active_overdrive_humidity`` as a
        side-effect.
        """
        if (
            self.hvac_mode != HVACMode.COOL
            or self._max_humidity_overcool <= 0
            or reference_temp is None
        ):
            self._active_overdrive_humidity = False
            return 0.0

        has_local_humidity = self._active_preset_has_humidity()
        curr_humidity = self.current_humidity
        if not (
            has_local_humidity
            and self._virtual_target_humidity is not None
            and curr_humidity is not None
        ):
            self._active_overdrive_humidity = False
            return 0.0

        if not self._active_overdrive_humidity:
            want_dehum = curr_humidity > (
                self._virtual_target_humidity + DEFAULT_HUMIDITY_DEADBAND
            )
        else:
            want_dehum = curr_humidity > self._virtual_target_humidity

        min_overcool_target = reference_temp - self._max_humidity_overcool
        can_overcool = (
            sensor_temp > min_overcool_target if sensor_temp is not None else False
        )

        cooling_is_idle = real_action in OVERDRIVE_IDLE_ACTIONS
        cooling_is_active = real_action == HVACAction.COOLING

        if (
            want_dehum
            and can_overcool
            and (
                cooling_is_idle
                or (cooling_is_active and self._active_overdrive_humidity)
            )
        ):
            was_active = self._active_overdrive_humidity
            self._active_overdrive_humidity = True
            if not was_active:
                _LOGGER.info(
                    "Humidity Overdrive active: Dehumidification required "
                    "(current: %s%%, target: %s%%) while thermostat action is '%s'. "
                    "Applying %s offset.",
                    curr_humidity,
                    self._virtual_target_humidity,
                    real_action,
                    OVERDRIVE_ADJUSTMENT_COOL,
                )
            return OVERDRIVE_ADJUSTMENT_COOL

        self._active_overdrive_humidity = False
        return 0.0

    def _get_active_sensor_temperature(self) -> float | None:
        sensor = self._sensor_lookup.get(self._selected_sensor_name)
        if not sensor:
            return None
        if sensor.is_physical:
            return self._get_real_current_temperature()
        state = self._sensor_states.get(sensor.entity_id)
        if not state or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            self._mark_entity_health(sensor.entity_id, False)
            return self._get_real_current_temperature()
        value = _coerce_temperature(state.state)
        if value is None:
            self._mark_entity_health(sensor.entity_id, False)
            return self._get_real_current_temperature()
        self._mark_entity_health(sensor.entity_id, True)
        return value

    def _sync_virtual_target_from_real(self, real_target: float) -> float | None:
        sensor_temp = self._get_active_sensor_temperature()
        real_current = self._get_real_current_temperature()
        fallback = self._virtual_target_temperature
        if sensor_temp is None:
            sensor_temp = real_current
        if sensor_temp is None or real_current is None:
            return None
        derived = sensor_temp + (real_target - real_current)
        new_target = (
            self._apply_target_constraints(derived) if derived is not None else fallback
        )
        if new_target is None:
            return None

        previous_target = self._virtual_target_temperature
        tolerance = (self.precision or DEFAULT_PRECISION) * 0.5
        if previous_target is not None and math.isclose(
            previous_target, new_target, abs_tol=tolerance
        ):
            return None

        self._virtual_target_temperature = new_target
        return new_target

    @property
    def native_temperature_unit(self) -> str:
        return self._temperature_unit or self.hass.config.units.temperature_unit

    @property
    def temperature_unit(self) -> str:
        """Backward compatibility for Home Assistant < 2026.11."""
        return self.native_temperature_unit

    @property
    def min_temp(self) -> float:
        if self._user_min_temp is not None:
            return self._user_min_temp
        if self._min_temp is not None:
            return self._min_temp
        return super().min_temp

    @property
    def max_temp(self) -> float:
        if self._user_max_temp is not None:
            return self._user_max_temp
        if self._max_temp is not None:
            return self._max_temp
        return super().max_temp

    def _get_real_target_step(self) -> float:
        """Return the physical thermostat's effective target step or precision.

        If target_temp_step or precision is not directly exposed by the physical
        thermostat's state attributes, fall back to standard Home Assistant climate
        precision for the thermostat's temperature unit (1.0 for Fahrenheit, 0.1 for Celsius).
        """
        if self._target_temp_step is not None:
            return self._target_temp_step
        if self._precision_override is not None:
            return self._precision_override
        if super().target_temperature_step is not None:
            return super().target_temperature_step
        if self.native_temperature_unit == UnitOfTemperature.CELSIUS:
            return PRECISION_TENTHS
        return PRECISION_WHOLE

    @property
    def target_temperature_step(self) -> float | None:
        """Return the physical thermostat's supported target step.

        A remote sensor's state formatting describes measurement/display
        precision, not the resolution that the physical thermostat can accept.
        In particular, a sensor may report an integer temporarily even though
        the physical thermostat still supports half-degree targets.
        """
        return self._get_real_target_step()

    @property
    def precision(self) -> float:
        """Return a display precision supported by Home Assistant.

        Keep the displayed remote-sensor reading as granular as a normal
        Celsius climate value (tenths), but never let a coarse or noisy sensor
        state hide valid half-degree thermostat targets.
        """
        base = self._target_temp_step or self._precision_override or super().precision
        sensor = self._sensor_lookup.get(self._selected_sensor_name)
        if sensor and (
            not sensor.is_physical
            or (
                self._physical_temperature_sensor_entity_id
                and self._entity_health.get(self._physical_temperature_sensor_entity_id)
            )
        ):
            sensor_precision = self._get_active_sensor_display_precision()
            if base is not None:
                return min(base, sensor_precision)
            return sensor_precision
        return base

    def _get_active_sensor_precision(self) -> float:
        """Return the active sensor's inferred precision, or DEFAULT_PRECISION."""
        sensor = self._sensor_lookup.get(self._selected_sensor_name)
        if not sensor:
            return 0
        if sensor.is_physical:
            if self._physical_temperature_sensor_entity_id:
                return self._sensor_precisions.get(
                    self._physical_temperature_sensor_entity_id,
                    DEFAULT_PRECISION,
                )
            return 0
        return self._sensor_precisions.get(sensor.entity_id, DEFAULT_PRECISION)

    def _get_active_sensor_display_precision(self) -> float:
        """Return a Home Assistant-compatible precision for the active sensor."""
        inferred = self._get_active_sensor_precision()
        # Home Assistant climate display precision is whole degrees or tenths
        # (with half-degree support where the physical entity requires it).
        # Floating-point artifacts such as 23.2000007629395 must not become a
        # tiny precision that makes the frontend round targets to whole degrees.
        return 1.0 if inferred >= 1.0 else DEFAULT_PRECISION

    def _infer_sensor_precision(self, state: State | None) -> float:
        """Infer precision from a sensor state's decimal places."""
        if not state or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return DEFAULT_PRECISION
        try:
            state_str = str(state.state)
            if "." in state_str:
                decimals = len(state_str.split(".")[1])
                return round(10 ** (-decimals), decimals)
            return 1.0
        except (ValueError, IndexError):
            return DEFAULT_PRECISION

    @property
    def native_current_temperature(self) -> float | None:
        active_temp = self._get_active_sensor_temperature()
        if active_temp is not None:
            return active_temp
        return self._get_real_current_temperature()

    @property
    def current_temperature(self) -> float | None:
        """Backward compatibility for Home Assistant < 2026.11."""
        return self.native_current_temperature

    @property
    def current_humidity(self) -> float | None:
        active_humidity = self._get_active_sensor_humidity()
        if active_humidity is not None:
            return active_humidity
        return self._get_real_current_humidity()

    @property
    def target_humidity(self) -> int | None:
        return self._virtual_target_humidity

    @property
    def min_humidity(self) -> int:
        if self._real_state and ATTR_MIN_HUMIDITY in self._real_state.attributes:
            try:
                return int(self._real_state.attributes[ATTR_MIN_HUMIDITY])
            except (ValueError, TypeError):
                pass
        return MIN_TARGET_HUMIDITY

    @property
    def max_humidity(self) -> int:
        if self._real_state and ATTR_MAX_HUMIDITY in self._real_state.attributes:
            try:
                return int(self._real_state.attributes[ATTR_MAX_HUMIDITY])
            except (ValueError, TypeError):
                pass
        return MAX_TARGET_HUMIDITY

    @property
    def is_range_mode(self) -> bool:
        """Return True if active HVAC mode uses range (dual) setpoints."""
        if not (
            self.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
        ):
            return False
        return self.hvac_mode in (HVACMode.HEAT_COOL, HVACMode.AUTO)

    @property
    def native_target_temperature(self) -> float | None:
        if self.is_range_mode:
            return None
        if self._virtual_target_temperature is not None:
            return self._virtual_target_temperature
        return self._get_real_target_temperature()

    @property
    def target_temperature(self) -> float | None:
        """Backward compatibility for Home Assistant < 2026.11."""
        return self.native_target_temperature

    @property
    def native_target_temperature_high(self) -> float | None:
        if self.is_range_mode:
            if self._virtual_target_temperature_high is not None:
                return self._virtual_target_temperature_high
            return self._get_real_target_temperature_high()
        return None

    @property
    def target_temperature_high(self) -> float | None:
        """Backward compatibility for Home Assistant < 2026.11."""
        return self.native_target_temperature_high

    @property
    def native_target_temperature_low(self) -> float | None:
        if self.is_range_mode:
            if self._virtual_target_temperature_low is not None:
                return self._virtual_target_temperature_low
            return self._get_real_target_temperature_low()
        return None

    @property
    def target_temperature_low(self) -> float | None:
        """Backward compatibility for Home Assistant < 2026.11."""
        return self.native_target_temperature_low

    @property
    def hvac_mode(self) -> HVACMode | None:
        if self._real_state:
            try:
                return HVACMode(self._real_state.state)
            except ValueError:
                return None
        return None

    @property
    def hvac_modes(self) -> list[HVACMode]:
        if not self._real_state:
            return []
        modes = self._real_state.attributes.get("hvac_modes")
        if not isinstance(modes, list):
            return []
        result: list[HVACMode] = []
        for mode in modes:
            try:
                result.append(HVACMode(mode))
            except ValueError:
                continue
        return result

    @property
    def preset_modes(self) -> list[str] | None:
        return [sensor.name for sensor in self._sensors]

    @property
    def preset_mode(self) -> str | None:
        sensor = self._sensor_lookup.get(self._selected_sensor_name)
        if not sensor or sensor.is_physical:
            return self._selected_sensor_name

        state = self._sensor_states.get(sensor.entity_id)
        if (
            not state
            or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
            or _coerce_temperature(state.state) is None
        ):
            return self._physical_sensor_name

        return self._selected_sensor_name

    @property
    def available(self) -> bool:
        if not self._real_state:
            return False
        return self._real_state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self._real_state:
            forwarded = {
                key: value
                for key, value in self._real_state.attributes.items()
                if key not in _RESERVED_REAL_ATTRIBUTES
            }
            attrs.update(forwarded)
        sensor = self._sensor_lookup.get(self._selected_sensor_name)
        if sensor and not sensor.is_physical and sensor.humidity_entity_id:
            active_humidity_name = self._selected_sensor_name
            active_humidity_entity_id = sensor.humidity_entity_id
        else:
            active_humidity_name = self._physical_sensor_name
            active_humidity_entity_id = self._real_entity_id
        attrs.update(
            {
                ATTR_ACTIVE_SENSOR: self._selected_sensor_name,
                ATTR_ACTIVE_SENSOR_ENTITY_ID: sensor.entity_id if sensor else None,
                ATTR_ACTIVE_HUMIDITY_SENSOR: active_humidity_name,
                ATTR_ACTIVE_HUMIDITY_SENSOR_ENTITY_ID: active_humidity_entity_id,
                ATTR_HUMIDITY_OVERDRIVE_ACTIVE: self._active_overdrive_humidity,
                ATTR_REAL_CURRENT_TEMPERATURE: self._get_real_current_temperature(),
                ATTR_REAL_TARGET_TEMPERATURE: (
                    self._last_real_target_temp
                    if self._last_real_target_temp is not None
                    else self._get_real_target_temperature()
                ),
                ATTR_REAL_CURRENT_HUMIDITY: self._get_real_current_humidity(),
                ATTR_SELECTED_SENSOR_OPTIONS: {
                    item.name: (
                        self._real_entity_id if item.is_physical else item.entity_id
                    )
                    for item in self._sensors
                },
                ATTR_UNAVAILABLE_ENTITIES: sorted(
                    entity
                    for entity, healthy in self._entity_health.items()
                    if not healthy
                ),
            }
        )
        return attrs

    async def _async_set_dual_temperature(
        self, high: Any, low: Any, kwargs: dict[str, Any]
    ) -> None:
        """Handle dual setpoints for range-based modes (Auto/Heat-Cool)."""
        requested_high = _coerce_temperature(high)
        requested_low = _coerce_temperature(low)

        display_current = self.native_current_temperature
        real_current = self._get_real_current_temperature()

        payload: dict[str, Any] = {ATTR_ENTITY_ID: self._real_entity_id}
        parts = []
        new_virtual_high: float | None = None
        new_virtual_low: float | None = None

        if requested_high is not None:
            constrained_high, real_high = self._calculate_dual_target_real_temperature(
                requested_high,
                display_current,
                real_current,
                is_cooling=True,
            )
            if constrained_high is not None and real_high is not None:
                payload[ATTR_TARGET_TEMP_HIGH] = real_high
                parts.append(f"High={constrained_high}")
                new_virtual_high = constrained_high

        if requested_low is not None:
            constrained_low, real_low = self._calculate_dual_target_real_temperature(
                requested_low,
                display_current,
                real_current,
                is_cooling=False,
            )
            if constrained_low is not None and real_low is not None:
                payload[ATTR_TARGET_TEMP_LOW] = real_low
                parts.append(f"Low={constrained_low}")
                new_virtual_low = constrained_low

        if ATTR_TARGET_TEMP_LOW not in payload and ATTR_TARGET_TEMP_HIGH not in payload:
            _LOGGER.warning(
                "Set dual temperature called with invalid values (low='%s', high='%s') for %s",
                low,
                high,
                self.entity_id,
            )
            return

        if ATTR_TARGET_TEMP_LOW in payload and ATTR_TARGET_TEMP_HIGH in payload:
            p_low = payload[ATTR_TARGET_TEMP_LOW]
            p_high = payload[ATTR_TARGET_TEMP_HIGH]
            p_heat = False
            p_cool = False
            if display_current is not None:
                ref_low = (
                    new_virtual_low
                    if new_virtual_low is not None
                    else (
                        self._virtual_target_temperature_low
                        if self._virtual_target_temperature_low is not None
                        else p_low
                    )
                )
                ref_high = (
                    new_virtual_high
                    if new_virtual_high is not None
                    else (
                        self._virtual_target_temperature_high
                        if self._virtual_target_temperature_high is not None
                        else p_high
                    )
                )
                if display_current <= ref_low:
                    p_heat = True
                elif display_current >= ref_high:
                    p_cool = True
            adj_low, adj_high = self._enforce_min_dual_spread(
                p_low, p_high, prioritize_heat=p_heat, prioritize_cool=p_cool
            )
            payload[ATTR_TARGET_TEMP_LOW] = adj_low
            payload[ATTR_TARGET_TEMP_HIGH] = adj_high
        elif ATTR_TARGET_TEMP_LOW in payload:
            current_high = self._get_real_target_temperature_high()
            if current_high is not None:
                adj_low, adj_high = self._enforce_min_dual_spread(
                    payload[ATTR_TARGET_TEMP_LOW],
                    current_high,
                    prioritize_heat=True,
                )
                payload[ATTR_TARGET_TEMP_LOW] = adj_low
                if adj_high != current_high:
                    payload[ATTR_TARGET_TEMP_HIGH] = adj_high
        elif ATTR_TARGET_TEMP_HIGH in payload:
            current_low = self._get_real_target_temperature_low()
            if current_low is not None:
                adj_low, adj_high = self._enforce_min_dual_spread(
                    current_low,
                    payload[ATTR_TARGET_TEMP_HIGH],
                    prioritize_cool=True,
                )
                payload[ATTR_TARGET_TEMP_HIGH] = adj_high
                if adj_low != current_low:
                    payload[ATTR_TARGET_TEMP_LOW] = adj_low

        if ATTR_HVAC_MODE in kwargs and kwargs[ATTR_HVAC_MODE] is not None:
            payload[ATTR_HVAC_MODE] = kwargs[ATTR_HVAC_MODE]

        actor_name = await self._get_actor_name()
        suffix = f" (by {actor_name})" if actor_name else ""

        await self._async_log_logbook(
            f"Updated dual setpoints: {', '.join(parts)}{suffix}"
        )

        previous_state = (
            self._last_commanded_real_target,
            self._last_snapped_real_target,
            self._last_commanded_real_target_low,
            self._last_snapped_real_target_low,
            self._last_commanded_real_target_high,
            self._last_snapped_real_target_high,
            self._last_real_target_temp_low,
            self._last_real_target_temp_high,
            self._last_real_write_time,
        )

        self._reset_commanded_targets()

        if ATTR_TARGET_TEMP_HIGH in payload:
            self._record_real_target_request(payload[ATTR_TARGET_TEMP_HIGH])
            self._last_commanded_real_target_high = payload[ATTR_TARGET_TEMP_HIGH]
            self._last_snapped_real_target_high = None
            self._last_real_target_temp_high = payload[ATTR_TARGET_TEMP_HIGH]
        if ATTR_TARGET_TEMP_LOW in payload:
            self._record_real_target_request(payload[ATTR_TARGET_TEMP_LOW])
            self._last_commanded_real_target_low = payload[ATTR_TARGET_TEMP_LOW]
            self._last_snapped_real_target_low = None
            self._last_real_target_temp_low = payload[ATTR_TARGET_TEMP_LOW]

        self._last_real_write_time = time.monotonic()

        try:
            await self.hass.services.async_call(
                CLIMATE_DOMAIN,
                SERVICE_SET_TEMPERATURE,
                payload,
                blocking=True,
            )
        except Exception:
            (
                self._last_commanded_real_target,
                self._last_snapped_real_target,
                self._last_commanded_real_target_low,
                self._last_snapped_real_target_low,
                self._last_commanded_real_target_high,
                self._last_snapped_real_target_high,
                self._last_real_target_temp_low,
                self._last_real_target_temp_high,
                self._last_real_write_time,
            ) = previous_state
            if ATTR_TARGET_TEMP_HIGH in payload:
                self._remove_real_target_request(payload[ATTR_TARGET_TEMP_HIGH])
            if ATTR_TARGET_TEMP_LOW in payload:
                self._remove_real_target_request(payload[ATTR_TARGET_TEMP_LOW])
            raise

        self._cancel_cooldown_timer()
        self._reset_fallback_recovery_state()
        if new_virtual_high is not None:
            self._virtual_target_temperature_high = new_virtual_high
        if new_virtual_low is not None:
            self._virtual_target_temperature_low = new_virtual_low
        self.async_write_ha_state()

    async def async_set_temperature(self, **kwargs: Any) -> None:
        async with self._command_lock:
            # Reset overdrive state on manual temperature change
            self._reset_overdrive_state()

            # Handle dual setpoints for range-based modes (Auto/Heat-Cool)
            high = kwargs.get(ATTR_TARGET_TEMP_HIGH)
            low = kwargs.get(ATTR_TARGET_TEMP_LOW)

            if high is not None or low is not None:
                await self._async_set_dual_temperature(high, low, kwargs)
                return

            temperature = kwargs.get(ATTR_TEMPERATURE)
            self._log_debug(
                "async_set_temperature called: temperature=%s, hvac_mode=%s",
                temperature,
                kwargs.get(ATTR_HVAC_MODE),
            )
            requested = _coerce_temperature(temperature)
            if requested is None:
                _LOGGER.warning(
                    "Set temperature called with invalid value '%s' for %s",
                    temperature,
                    self.entity_id,
                )
                return

            constrained_target = self._apply_target_constraints(requested)
            if requested != constrained_target:
                _LOGGER.info(
                    "%s target adjusted from %s to %s to honor thermostat limits",
                    self.entity_id,
                    requested,
                    constrained_target,
                )

            display_current = self.native_current_temperature
            real_current = self._get_real_current_temperature()
            is_remote_controlling = self._is_remote_sensor_controlling()
            if not is_remote_controlling:
                calculated_real_target = constrained_target
            else:
                if display_current is None or real_current is None:
                    _LOGGER.warning(
                        "Cannot compute temperature delta for %s because sensor or thermostat is missing",
                        self.entity_id,
                    )
                    return

                delta = constrained_target - display_current
                calculated_real_target = real_current + delta

            real_target = self._apply_safety_clamp(
                calculated_real_target, reference_target=constrained_target
            )
            if real_target is None:
                _LOGGER.warning(
                    "Cannot set temperature for %s: safety clamp returned None",
                    self.entity_id,
                )
                return
            real_target = self._apply_target_constraints(real_target)
            if is_remote_controlling and real_target is not None:
                target_mode = kwargs.get(ATTR_HVAC_MODE) or self.hvac_mode
                if target_mode in (HVACMode.COOL, HVACMode.HEAT):
                    real_target = self._prevent_satisfied_rounding_crossover(
                        desired_real=real_target,
                        calculated_real=calculated_real_target,
                        real_current=real_current,
                        is_cooling=(target_mode == HVACMode.COOL),
                    )
            payload = {
                ATTR_ENTITY_ID: self._real_entity_id,
                ATTR_TEMPERATURE: real_target,
            }
            if ATTR_HVAC_MODE in kwargs and kwargs[ATTR_HVAC_MODE] is not None:
                payload[ATTR_HVAC_MODE] = kwargs[ATTR_HVAC_MODE]

            actor_name = await self._get_actor_name()
            await self._async_log_real_adjustment(
                desired_target=real_target,
                reason="proxy target set",
                virtual_target=constrained_target,
                sensor_temp=display_current,
                real_current=real_current,
                actor_name=actor_name,
            )
            self._record_real_target_request(real_target)
            try:
                # Optimistic update to prevent race conditions (echo events)
                previous_state = (
                    self._last_real_target_temp,
                    self._last_real_write_time,
                    self._last_commanded_real_target,
                    self._last_snapped_real_target,
                    self._last_commanded_real_target_low,
                    self._last_snapped_real_target_low,
                    self._last_commanded_real_target_high,
                    self._last_snapped_real_target_high,
                )

                self._reset_commanded_targets()

                self._last_commanded_real_target = real_target
                self._last_snapped_real_target = None
                self._last_real_target_temp = real_target
                self._last_real_write_time = time.monotonic()

                await self.hass.services.async_call(
                    CLIMATE_DOMAIN,
                    SERVICE_SET_TEMPERATURE,
                    payload,
                    blocking=True,
                )
            except Exception:
                # Rollback state on failure
                (
                    self._last_real_target_temp,
                    self._last_real_write_time,
                    self._last_commanded_real_target,
                    self._last_snapped_real_target,
                    self._last_commanded_real_target_low,
                    self._last_snapped_real_target_low,
                    self._last_commanded_real_target_high,
                    self._last_snapped_real_target_high,
                ) = previous_state
                self._remove_real_target_request(real_target)
                raise

            self._cancel_cooldown_timer()
            self._reset_fallback_recovery_state()
            self._virtual_target_temperature = constrained_target
            self.async_write_ha_state()

    async def async_set_humidity(self, humidity: int) -> None:
        """Set new target humidity."""
        try:
            requested = int(humidity)
        except (ValueError, TypeError):
            _LOGGER.warning(
                "Set humidity called with invalid value '%s' for %s",
                humidity,
                self.entity_id,
            )
            return

        clamped = max(self.min_humidity, min(self.max_humidity, requested))
        if requested != clamped:
            _LOGGER.info(
                "%s target humidity adjusted from %s%% to %s%% to honor limits",
                self.entity_id,
                requested,
                clamped,
            )

        previous_target = self._virtual_target_humidity
        self._virtual_target_humidity = clamped

        actor_name = await self._get_actor_name()
        await self._async_log_target_humidity(
            target_humidity=clamped,
            previous_target=previous_target,
            actor_name=actor_name,
        )

        sensor = self._sensor_lookup.get(self._selected_sensor_name)
        if (
            sensor
            and sensor.is_physical
            and self._real_state
            and (
                self._real_state.attributes.get("supported_features", 0)
                & ClimateEntityFeature.TARGET_HUMIDITY
            )
        ):
            try:
                await self.hass.services.async_call(
                    CLIMATE_DOMAIN,
                    SERVICE_SET_HUMIDITY,
                    {
                        ATTR_ENTITY_ID: self._real_entity_id,
                        ATTR_HUMIDITY: clamped,
                    },
                    context=self._context,
                    blocking=True,
                )
            except Exception:
                self._virtual_target_humidity = previous_target
                raise

        self._schedule_target_realign(trigger_source="humidity")
        self.async_write_ha_state()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        self._log_debug("async_set_hvac_mode called with mode: %s", hvac_mode)
        async with self._command_lock:
            # Reset overdrive state on mode change
            self._reset_overdrive_state()
            self._reset_commanded_targets()
            if hvac_mode == HVACMode.OFF:
                self._cancel_cooldown_timer()
                self._reset_fallback_recovery_state()

            await self.hass.services.async_call(
                CLIMATE_DOMAIN,
                SERVICE_SET_HVAC_MODE,
                {
                    ATTR_ENTITY_ID: self._real_entity_id,
                    ATTR_HVAC_MODE: hvac_mode,
                },
                blocking=True,
            )

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Set new target fan mode."""
        await self.hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_FAN_MODE,
            {
                ATTR_ENTITY_ID: self._real_entity_id,
                ATTR_FAN_MODE: fan_mode,
            },
            blocking=True,
        )

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        """Set the physical thermostat's vertical swing mode."""
        await self.hass.services.async_call(
            CLIMATE_DOMAIN,
            "set_swing_mode",
            {
                ATTR_ENTITY_ID: self._real_entity_id,
                "swing_mode": swing_mode,
            },
            blocking=True,
        )

    async def async_set_swing_horizontal_mode(self, swing_horizontal_mode: str) -> None:
        """Set the physical thermostat's horizontal swing mode."""
        await self.hass.services.async_call(
            CLIMATE_DOMAIN,
            "set_swing_horizontal_mode",
            {
                ATTR_ENTITY_ID: self._real_entity_id,
                "swing_horizontal_mode": swing_horizontal_mode,
            },
            blocking=True,
        )

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        self._log_debug("async_set_preset_mode called with preset: %s", preset_mode)
        if preset_mode not in self._sensor_lookup:
            raise ValueError(f"Unknown preset '{preset_mode}'")

        if (
            self.hvac_mode in UNSUPPORTED_REMOTE_MODES
            and preset_mode != self._physical_sensor_name
        ):
            raise ValueError(
                f"Cannot switch to '{preset_mode}' while in {self.hvac_mode} mode (remote sensors not supported in this mode)"
            )

        if preset_mode != self._physical_sensor_name:
            sensor = self._sensor_lookup.get(preset_mode)
            if sensor and not sensor.is_physical:
                state = self._sensor_states.get(sensor.entity_id)
                if (
                    not state
                    or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
                    or _coerce_temperature(state.state) is None
                ):
                    raise ValueError(
                        f"Cannot switch to '{preset_mode}' because the sensor is currently unavailable"
                    )

        async with self._command_lock:
            self._reset_overdrive_state()
            self._reset_commanded_targets()
            self._selected_sensor_name = preset_mode
            self._reset_fallback_recovery_state()
            self._cancel_fallback_timer()
            # Only rebuild the virtual target if we don't yet have a stored value (e.g. very first run).
            if self._virtual_target_temperature is None:
                real_target = self._last_real_target_temp
                if real_target is None:
                    real_target = self._get_real_target_temperature()
                if real_target is not None:
                    self._sync_virtual_target_from_real(real_target)

        await self._async_realign_real_target_from_sensor(trigger_source="preset")
        self.async_write_ha_state()

        sensor = self._sensor_lookup.get(preset_mode)
        sensor_entity = None
        if sensor:
            sensor_entity = (
                self._real_entity_id if sensor.is_physical else sensor.entity_id
            )
        unit = self.native_temperature_unit or ""
        sensor_temp = self._get_active_sensor_temperature()
        sensor_display = self._format_log_temperature(sensor_temp)
        segments = [f"sensor_name={preset_mode}"]
        segments.append(f"sensor_entity={sensor_entity or 'unknown'}")
        if sensor_display is not None:
            segments.append(f"sensor_temperature={sensor_display}{unit}")
        sensor_hum = self.current_humidity
        if sensor_hum is not None:
            segments.append(f"sensor_humidity={sensor_hum:.0f}%")

        actor_name = await self._get_actor_name()
        suffix = f" (by {actor_name})" if actor_name else ""

        await self._async_log_logbook(
            "Preset changed to '%s': %s%s" % (preset_mode, " | ".join(segments), suffix)
        )

    async def _async_log_virtual_target_sync(
        self,
        virtual_target: float,
        real_target: float,
        previous_real_target: float | None = None,
    ) -> None:
        """Record a logbook entry when we auto-sync to the real thermostat."""

        unit = self.native_temperature_unit or ""
        sensor_temp = self._get_active_sensor_temperature()
        real_current = self._get_real_current_temperature()

        sensor_display = self._format_log_temperature(sensor_temp)
        virtual_display = self._format_log_temperature(virtual_target)
        real_target_display = self._format_log_temperature(real_target)
        real_current_display = self._format_log_temperature(real_current)

        sensor_val = self._round_log_temperature_value(sensor_temp)
        real_target_val = self._round_log_temperature_value(real_target)
        real_current_val = self._round_log_temperature_value(real_current)
        virtual_val = self._round_log_temperature_value(virtual_target)

        segments: list[str] = []
        if (
            previous_real_target is not None
            and self._disable_auto_switch
            and self._selected_sensor_name != self._physical_sensor_name
        ):
            prev_display = self._format_log_temperature(previous_real_target)
            prev_val = self._round_log_temperature_value(previous_real_target)
            if real_target_display is not None:
                segments.append(f"real_target={real_target_display}{unit}")
            if prev_display is not None:
                segments.append(f"previous_real_target={prev_display}{unit}")
            if sensor_display is not None:
                segments.append(f"sensor_temperature={sensor_display}{unit}")
            if (
                virtual_display is not None
                and prev_val is not None
                and real_target_val is not None
                and virtual_val is not None
            ):
                delta = real_target_val - prev_val
                old_virtual = virtual_val - delta
                op = "+" if delta >= 0 else "-"
                abs_delta = abs(delta)
                virtual_math = f"{old_virtual:.1f}{unit} {op} {abs_delta:.1f}{unit} = {virtual_display}{unit}"
                segments.append(virtual_math)
            segments.append(f"virtual_target={virtual_display}{unit}")
        else:
            if real_target_display is not None:
                segments.append(f"real_target={real_target_display}{unit}")
            if real_current_display is not None:
                segments.append(
                    f"real_current_temperature={real_current_display}{unit}"
                )
                real_math = self._format_math_real_to_virtual(
                    real_target_val,
                    real_current_val,
                    unit,
                )
                if real_math:
                    segments.append(real_math)
            if sensor_display is not None:
                segments.append(f"sensor_temperature={sensor_display}{unit}")
            if virtual_display is not None:
                virtual_math = self._format_math_sensor_plus_delta(
                    sensor_val,
                    real_target_val,
                    real_current_val,
                    virtual_val,
                    unit,
                )
                if virtual_math:
                    segments.append(virtual_math)
                segments.append(f"virtual_target={virtual_display}{unit}")
        if not segments:
            segments.append("no context available")

        await self._async_log_logbook(
            "Virtual target auto-synced after %s reported a new target: %s"
            % (self._real_entity_id, " | ".join(segments))
        )

    async def _async_log_physical_override(
        self, real_target: float | None, switched: bool
    ) -> None:
        """Record when an external change forces us to the physical preset."""

        unit = self.native_temperature_unit or ""
        real_target_display = self._format_log_temperature(real_target)
        target_segment = None
        if real_target_display is not None:
            target_segment = f"real_target={real_target_display}{unit}"

        segments = [
            f"source_entity={self._real_entity_id}",
            f"preset={self._physical_sensor_name}",
        ]
        if target_segment:
            segments.append(target_segment)

        action = "switched" if switched else "kept"

        await self._async_log_logbook(
            "Detected external target change; %s preset to '%s': %s"
            % (action, self._physical_sensor_name, " | ".join(segments))
        )

    async def _async_log_target_humidity(
        self,
        target_humidity: int,
        previous_target: int | None = None,
        actor_name: str | None = None,
    ) -> None:
        """Record a logbook entry when target humidity is set."""
        sensor = self._sensor_lookup.get(self._selected_sensor_name)
        if sensor and not sensor.is_physical and sensor.humidity_entity_id:
            active_humidity_name = self._selected_sensor_name
            active_humidity_entity_id = sensor.humidity_entity_id
        else:
            active_humidity_name = self._physical_sensor_name
            active_humidity_entity_id = self._real_entity_id

        segments: list[str] = []
        if previous_target is not None and previous_target != target_humidity:
            segments.append(f"previous_target={previous_target}%")
        sensor_hum = self.current_humidity
        if sensor_hum is not None:
            segments.append(f"current_humidity={sensor_hum:.0f}%")
        segments.append(f"humidity_sensor={active_humidity_name}")
        segments.append(f"humidity_entity={active_humidity_entity_id}")

        suffix = f" (by {actor_name})" if actor_name else ""
        context_text = f": {' | '.join(segments)}" if segments else ""
        message = f"Target humidity set to {target_humidity}%{suffix}{context_text}"
        _LOGGER.info("%s %s", self.entity_id, message)
        await self._async_log_logbook(message)

    def _did_just_meet_target(self, sensor_temp: float) -> bool:
        """Check if active sensor just crossed/met any target temperature."""
        if self._last_acted_sensor_temp is None:
            return False

        # Single target check
        if self._virtual_target_temperature is not None:
            if self.hvac_mode == HVACMode.COOL:
                if (
                    sensor_temp <= self._virtual_target_temperature
                    and self._last_acted_sensor_temp > self._virtual_target_temperature
                ):
                    return True
            elif self.hvac_mode == HVACMode.HEAT and (
                sensor_temp >= self._virtual_target_temperature
                and self._last_acted_sensor_temp < self._virtual_target_temperature
            ):
                return True

        # Dual target check
        if self.is_range_mode:
            high = self._virtual_target_temperature_high
            low = self._virtual_target_temperature_low
            if (
                high is not None
                and sensor_temp <= high
                and self._last_acted_sensor_temp > high
            ):
                return True
            if (
                low is not None
                and sensor_temp >= low
                and self._last_acted_sensor_temp < low
            ):
                return True

        return False

    def _should_skip_sensor_realign(
        self, sensor_temp: float, trigger_source: str | None
    ) -> bool:
        """Return True if sensor realignment should be skipped due to threshold logic."""
        threshold = self._sensor_change_threshold
        if (
            trigger_source != "sensor"
            or self._last_acted_sensor_temp is None
            or threshold <= 0
        ):
            return False

        if self._did_just_meet_target(sensor_temp):
            return False

        if abs(sensor_temp - self._last_acted_sensor_temp) < threshold:
            self._log_debug(
                "Skipping realign: sensor change (%.2f -> %.2f = %.2f) below threshold (%.2f)",
                self._last_acted_sensor_temp,
                sensor_temp,
                abs(sensor_temp - self._last_acted_sensor_temp),
                threshold,
            )
            return True

        return False

    def _evaluate_single_target_overdrive(
        self, sensor_temp: float | None
    ) -> tuple[bool, float]:
        """Evaluate temperature and humidity overdrive for single-setpoint mode."""
        overdrive_active = False
        overdrive_adjust = 0.0

        if (
            self._is_remote_sensor_controlling()
            and sensor_temp is not None
            and self._real_state
            and self.hvac_mode in (HVACMode.HEAT, HVACMode.COOL)
        ):
            real_action = self._real_state.attributes.get(ATTR_HVAC_ACTION)
            tolerance = max(self.precision or DEFAULT_PRECISION, 0.1)
            deadband = max(tolerance, self._sensor_change_threshold)

            # Heat Mode Stall
            if self.hvac_mode == HVACMode.HEAT:
                # Hysteresis: start when exceeding deadband, maintain until target met
                if not self._active_overdrive_heat:
                    want_heat = self._virtual_target_temperature > (
                        sensor_temp + deadband
                    )
                else:
                    want_heat = self._virtual_target_temperature > (
                        sensor_temp + tolerance
                    )

                heating_is_idle = real_action in OVERDRIVE_IDLE_ACTIONS
                heating_is_active = real_action == HVACAction.HEATING
                if (
                    self._overdrive_offset > 0
                    and want_heat
                    and (
                        heating_is_idle
                        or (heating_is_active and self._active_overdrive_heat)
                    )
                ):
                    was_active = self._active_overdrive_heat
                    self._active_overdrive_heat = True
                    overdrive_active = True
                    # Push target up to force start
                    overdrive_adjust = self._overdrive_offset
                    if not was_active:
                        _LOGGER.info(
                            "Overdrive active: Heating required while thermostat action is '%s'. Applying +%s offset.",
                            real_action,
                            overdrive_adjust,
                        )
                else:
                    self._active_overdrive_heat = False

            # Cool Mode Stall
            elif self.hvac_mode == HVACMode.COOL:
                # Hysteresis: start when exceeding deadband, maintain until target met
                if not self._active_overdrive_cool:
                    want_cool = self._virtual_target_temperature < (
                        sensor_temp - deadband
                    )
                else:
                    want_cool = self._virtual_target_temperature < (
                        sensor_temp - tolerance
                    )

                cooling_is_idle = real_action in OVERDRIVE_IDLE_ACTIONS
                cooling_is_active = real_action == HVACAction.COOLING
                if (
                    self._overdrive_offset > 0
                    and want_cool
                    and (
                        cooling_is_idle
                        or (cooling_is_active and self._active_overdrive_cool)
                    )
                ):
                    was_active = self._active_overdrive_cool
                    self._active_overdrive_cool = True
                    overdrive_active = True
                    # Push target down to force start
                    overdrive_adjust = -self._overdrive_offset
                    if not was_active:
                        _LOGGER.info(
                            "Overdrive active: Cooling required while thermostat action is '%s'. Applying %s offset.",
                            real_action,
                            overdrive_adjust,
                        )
                else:
                    self._active_overdrive_cool = False

                # Humidity Overdrive: if temperature setpoint is satisfied, but humidity is still high
                if not want_cool:
                    humidity_adjust = self._evaluate_humidity_overdrive(
                        self._virtual_target_temperature,
                        sensor_temp,
                        real_action,
                    )
                    if humidity_adjust != 0.0:
                        overdrive_active = True
                        overdrive_adjust = humidity_adjust
                else:
                    self._active_overdrive_humidity = False
        else:
            self._reset_overdrive_state()

        return overdrive_active, overdrive_adjust

    async def _async_realign_real_target_from_sensor(
        self, retry: bool = False, trigger_source: str | None = None
    ) -> None:
        """Push a new target temperature to the real thermostat based on the active sensor."""

        if self.is_range_mode:
            self._initialize_missing_virtual_range_targets()
            if (
                self._virtual_target_temperature_low is None
                and self._virtual_target_temperature_high is None
            ):
                self._clear_awaiting_fallback_recovery_if_active()
                return
        elif self._virtual_target_temperature is None:
            self._virtual_target_temperature = self._apply_target_constraints(
                self._get_real_target_temperature()
            )
            if self._virtual_target_temperature is None:
                self._clear_awaiting_fallback_recovery_if_active()
                return

        if (
            self.hvac_mode in (HVACMode.OFF, None)
            or not self._real_state
            or self._real_state.state
            in (HVACMode.OFF, STATE_UNAVAILABLE, STATE_UNKNOWN)
        ):
            self._cancel_cooldown_timer()
            self._reset_fallback_recovery_state()
            self._log_debug(
                "Skipping target realignment because physical thermostat is off or unavailable (state=%s)",
                self._real_state.state if self._real_state else None,
            )
            return

        if trigger_source == "sensor":
            active_sensor_temp = self._get_active_sensor_temperature()
            if active_sensor_temp is not None and self._should_skip_sensor_realign(
                active_sensor_temp, trigger_source
            ):
                self._clear_awaiting_fallback_recovery_if_active()
                return

        now = time.monotonic()
        if self._cooldown_period > 0:
            time_since_last_write = now - self._last_real_write_time
            if time_since_last_write < self._cooldown_period:
                if self._cooldown_timer_unsub is None:
                    retry_delay = self._cooldown_period - time_since_last_write
                    _LOGGER.info(
                        "Update blocked by cooldown (%.1fs remaining). Scheduling retry in %.1fs",
                        self._cooldown_period - time_since_last_write,
                        retry_delay,
                    )
                    self._pending_cooldown_trigger_source = trigger_source
                    self._cooldown_timer_unsub = async_call_later(
                        self.hass, retry_delay, self._async_cooldown_retry
                    )
                else:
                    self._pending_cooldown_trigger_source = (
                        self._coalesce_trigger_source(
                            self._pending_cooldown_trigger_source, trigger_source
                        )
                    )
                return

        # If we proceed, clear any pending retry since we are acting now
        self._cancel_cooldown_timer()

        async with self._command_lock:
            started_in_fallback = self._is_in_sensor_fallback()
            try:
                await self._async_realign_real_target_locked(
                    retry=retry, trigger_source=trigger_source
                )
            finally:
                if not started_in_fallback:
                    self._clear_awaiting_fallback_recovery_if_active()

    async def _async_realign_real_target_locked(
        self, *, retry: bool = False, trigger_source: str | None = None
    ) -> None:
        """Compute and send target realignment while holding _command_lock."""
        sensor_temp = self._get_active_sensor_temperature()
        real_current = self._get_real_current_temperature()
        is_remote_controlling = self._is_remote_sensor_controlling()

        self._log_debug(
            "_async_realign_real_target_from_sensor: virtual_target=%s, sensor_temp=%s, real_current=%s",
            self._virtual_target_temperature,
            sensor_temp,
            real_current,
        )

        if is_remote_controlling and (sensor_temp is None or real_current is None):
            return

        if sensor_temp is not None:
            if self._should_skip_sensor_realign(sensor_temp, trigger_source):
                return
            self._last_acted_sensor_temp = sensor_temp

        if self.is_range_mode:
            await self._async_realign_dual_targets(
                sensor_temp, real_current, trigger_source=trigger_source
            )
            return

        if not is_remote_controlling:
            delta = 0.0
            calculated_real_target = self._virtual_target_temperature
        else:
            assert sensor_temp is not None and real_current is not None
            delta = self._virtual_target_temperature - sensor_temp
            calculated_real_target = real_current + delta
        self._log_debug(
            "Calculated real target: %s (delta: %s)",
            calculated_real_target,
            delta,
        )

        # Overdrive Logic: Check if we are stalled
        # Stalled = Target not met AND Real Thermostat is Idle
        overdrive_active, overdrive_adjust = self._evaluate_single_target_overdrive(
            sensor_temp
        )

        if overdrive_active:
            if self._active_overdrive_humidity and real_current is not None:
                # In humidity overdrive, temperature is satisfied (delta >= 0).
                # Clamp the positive temperature delta so it does not cancel out
                # the negative dehumidification overdrive adjustment.
                calculated_real_target = (
                    real_current + min(0.0, delta) + overdrive_adjust
                )
            else:
                calculated_real_target = calculated_real_target + overdrive_adjust

        desired_real_target = self._apply_safety_clamp(
            calculated_real_target,
            reference_target=self._virtual_target_temperature,
        )
        desired_real_target = self._apply_target_constraints(desired_real_target)
        if desired_real_target is None:
            return
        current_real_target = self._get_real_target_temperature()
        desired_real_target = self._apply_real_rounding_hysteresis(
            desired_real_target,
            calculated_real_target,
            current_real_target,
            trigger_source,
            overdrive_active,
            self._virtual_target_temperature,
        )
        if (
            is_remote_controlling
            and real_current is not None
            and self.hvac_mode
            in (
                HVACMode.COOL,
                HVACMode.HEAT,
            )
        ):
            desired_real_target = self._prevent_satisfied_rounding_crossover(
                desired_real_target,
                calculated_real_target,
                real_current,
                is_cooling=(self.hvac_mode == HVACMode.COOL),
            )

        if self.hvac_mode == HVACMode.HEAT and self._should_hold_active_heat_target(
            sensor_temp,
            self._virtual_target_temperature,
            desired_real_target,
            current_real_target,
            trigger_source,
            real_current,
        ):
            clamped_current = self._clamp_and_constrain_target(
                current_real_target,
                self._virtual_target_temperature,
            )
            if clamped_current is not None:
                desired_real_target = max(desired_real_target, clamped_current)
        elif self.hvac_mode == HVACMode.COOL and self._should_hold_active_cool_target(
            sensor_temp,
            self._virtual_target_temperature,
            desired_real_target,
            current_real_target,
            trigger_source,
            real_current,
            humidity_overdrive_active=self._active_overdrive_humidity,
        ):
            clamped_current = self._clamp_and_constrain_target(
                current_real_target,
                self._virtual_target_temperature,
            )
            if clamped_current is not None:
                desired_real_target = min(desired_real_target, clamped_current)

        # We must be strict here; if the step is 1.0, 66 vs 67 must be seen as different.
        # Using self.precision (1.0) as tolerance caused isclose(66, 67, abs_tol=1.0) -> True.
        target_tolerance = REALIGN_TARGET_TOLERANCE

        # If we are in overdrive, we might be pushing AWAY from the "correct" delta-based target
        # So we should generally update if there's a difference.
        # But the standard check is:
        if current_real_target is not None and math.isclose(
            current_real_target, desired_real_target, abs_tol=target_tolerance
        ):
            return

        if self._matches_snapped_target(
            current_real_target,
            desired_real_target,
            self._last_commanded_real_target,
            self._last_snapped_real_target,
            target_tolerance,
        ):
            self._log_debug(
                "Real thermostat already at snapped target %s for commanded target %s; skipping write",
                current_real_target,
                desired_real_target,
            )
            return

        pending_tolerance = self._pending_request_tolerance()
        if self._has_pending_real_target_request(
            desired_real_target, pending_tolerance
        ):
            return

        reason_overdrive = ""
        if overdrive_active:
            if self._active_overdrive_humidity:
                reason_overdrive = " (humidity overdrive)"
            else:
                reason_overdrive = " (overdrive)"
        reason = f"sensor realignment{reason_overdrive}"
        if retry:
            reason += " (cooldown expired)"

        await self._async_log_real_adjustment(
            desired_target=desired_real_target,
            reason=reason,
            virtual_target=self._virtual_target_temperature,
            sensor_temp=sensor_temp,
            real_current=real_current,
            actor_name=None,
            overdrive_adjust=overdrive_adjust if overdrive_active else None,
        )
        self._record_real_target_request(desired_real_target)
        try:
            # Optimistic update to prevent race conditions (echo events)
            previous_state = (
                self._last_real_target_temp,
                self._last_real_write_time,
                self._last_commanded_real_target,
                self._last_snapped_real_target,
            )

            loose_tolerance = self._loose_request_tolerance()
            self._last_commanded_real_target = desired_real_target
            self._last_snapped_real_target = (
                self._resolve_snapped_target(
                    current_real_target, desired_real_target, loose_tolerance
                )
                if current_real_target is not None
                else None
            )

            self._last_real_target_temp = desired_real_target
            self._last_real_write_time = time.monotonic()

            await self.hass.services.async_call(
                CLIMATE_DOMAIN,
                SERVICE_SET_TEMPERATURE,
                {
                    ATTR_ENTITY_ID: self._real_entity_id,
                    ATTR_TEMPERATURE: desired_real_target,
                },
                blocking=True,
            )
        except Exception as err:
            # Rollback state on failure to maintain consistency
            (
                self._last_real_target_temp,
                self._last_real_write_time,
                self._last_commanded_real_target,
                self._last_snapped_real_target,
            ) = previous_state
            self._remove_real_target_request(desired_real_target)

            if "502" in str(err) or "Bad Gateway" in str(err):
                _LOGGER.warning(
                    "Failed to set temperature on %s (502 Bad Gateway) - will retry on next sync",
                    self._real_entity_id,
                )
            else:
                _LOGGER.error(
                    "Error setting %s temperature to %s: %s",
                    self._real_entity_id,
                    desired_real_target,
                    err,
                )

    def _evaluate_dual_target_overdrive(
        self,
        sensor_temp: float | None,
        calculated_real_low: float | None,
        calculated_real_high: float | None,
    ) -> tuple[float, float]:
        """Evaluate overdrive adjustments for dual-setpoint mode."""
        overdrive_adjust_low = 0.0
        overdrive_adjust_high = 0.0

        if (
            self._is_remote_sensor_controlling()
            and sensor_temp is not None
            and self._overdrive_offset > 0
            and self._real_state
            and self.hvac_mode
            in (
                HVACMode.HEAT,
                HVACMode.COOL,
                HVACMode.HEAT_COOL,
                HVACMode.AUTO,
            )
        ):
            real_action = self._real_state.attributes.get(ATTR_HVAC_ACTION)
            tolerance = max(self.precision or DEFAULT_PRECISION, 0.1)
            deadband = max(tolerance, self._sensor_change_threshold)

            action_is_idle = real_action in OVERDRIVE_IDLE_ACTIONS
            heating_is_active = real_action == HVACAction.HEATING
            cooling_is_active = real_action == HVACAction.COOLING

            if (
                self._virtual_target_temperature_low is not None
                and calculated_real_low is not None
            ):
                if not self._active_overdrive_heat:
                    want_heat = sensor_temp < (
                        self._virtual_target_temperature_low - deadband
                    )
                else:
                    want_heat = sensor_temp < (
                        self._virtual_target_temperature_low - tolerance
                    )

                if want_heat and (
                    action_is_idle
                    or (heating_is_active and self._active_overdrive_heat)
                ):
                    was_active = self._active_overdrive_heat
                    self._active_overdrive_heat = True
                    overdrive_adjust_low = self._overdrive_offset
                    if not was_active:
                        _LOGGER.info(
                            "Overdrive active (dual low): Heating required while thermostat action is '%s'. Applying +%s offset.",
                            real_action,
                            overdrive_adjust_low,
                        )
                else:
                    self._active_overdrive_heat = False

            if (
                self._virtual_target_temperature_high is not None
                and calculated_real_high is not None
            ):
                if not self._active_overdrive_cool:
                    want_cool = sensor_temp > (
                        self._virtual_target_temperature_high + deadband
                    )
                else:
                    want_cool = sensor_temp > (
                        self._virtual_target_temperature_high + tolerance
                    )

                if want_cool and (
                    action_is_idle
                    or (cooling_is_active and self._active_overdrive_cool)
                ):
                    was_active = self._active_overdrive_cool
                    self._active_overdrive_cool = True
                    overdrive_adjust_high = -self._overdrive_offset
                    if not was_active:
                        _LOGGER.info(
                            "Overdrive active (dual high): Cooling required while thermostat action is '%s'. Applying %s offset.",
                            real_action,
                            overdrive_adjust_high,
                        )
                else:
                    self._active_overdrive_cool = False

                self._active_overdrive_humidity = False
        else:
            self._reset_overdrive_state()

        return overdrive_adjust_low, overdrive_adjust_high

    async def _async_realign_dual_targets(
        self,
        sensor_temp: float | None,
        real_current: float | None,
        trigger_source: str | None = None,
    ) -> None:
        """Handle realignment when physical thermostat is in dual setpoint mode."""
        is_remote_controlling = self._is_remote_sensor_controlling()
        if not is_remote_controlling:
            calculated_real_low = self._virtual_target_temperature_low
            calculated_real_high = self._virtual_target_temperature_high
        else:
            if sensor_temp is None or real_current is None:
                return
            delta_low = (
                self._virtual_target_temperature_low - sensor_temp
                if self._virtual_target_temperature_low is not None
                else None
            )
            delta_high = (
                self._virtual_target_temperature_high - sensor_temp
                if self._virtual_target_temperature_high is not None
                else None
            )

            calculated_real_low = (
                real_current + delta_low if delta_low is not None else None
            )
            calculated_real_high = (
                real_current + delta_high if delta_high is not None else None
            )

        overdrive_adjust_low, overdrive_adjust_high = (
            self._evaluate_dual_target_overdrive(
                sensor_temp, calculated_real_low, calculated_real_high
            )
        )

        if calculated_real_low is not None and overdrive_adjust_low != 0.0:
            calculated_real_low += overdrive_adjust_low
        if calculated_real_high is not None and overdrive_adjust_high != 0.0:
            calculated_real_high += overdrive_adjust_high

        prioritize_heat = (
            overdrive_adjust_low > 0.0
            or self._active_overdrive_heat
            or (
                sensor_temp is not None
                and self._virtual_target_temperature_low is not None
                and sensor_temp < self._virtual_target_temperature_low
            )
        )
        prioritize_cool = (
            overdrive_adjust_high < 0.0
            or self._active_overdrive_cool
            or (
                sensor_temp is not None
                and self._virtual_target_temperature_high is not None
                and sensor_temp > self._virtual_target_temperature_high
            )
        )

        if calculated_real_low is not None and calculated_real_high is not None:
            calculated_real_low, calculated_real_high = self._enforce_min_dual_spread(
                calculated_real_low,
                calculated_real_high,
                prioritize_heat=prioritize_heat,
                prioritize_cool=prioritize_cool,
            )

        desired_real_low = (
            self._clamp_and_constrain_target(
                calculated_real_low,
                self._virtual_target_temperature_low,
            )
            if calculated_real_low is not None
            else None
        )
        desired_real_high = (
            self._clamp_and_constrain_target(
                calculated_real_high,
                self._virtual_target_temperature_high,
            )
            if calculated_real_high is not None
            else None
        )

        current_real_low = self._get_real_target_temperature_low()
        current_real_high = self._get_real_target_temperature_high()

        if desired_real_low is not None and calculated_real_low is not None:
            desired_real_low = self._apply_real_rounding_hysteresis(
                desired_real_low,
                calculated_real_low,
                current_real_low,
                trigger_source,
                overdrive_adjust_low != 0.0,
                self._virtual_target_temperature_low,
            )
        if desired_real_high is not None and calculated_real_high is not None:
            desired_real_high = self._apply_real_rounding_hysteresis(
                desired_real_high,
                calculated_real_high,
                current_real_high,
                trigger_source,
                overdrive_adjust_high != 0.0,
                self._virtual_target_temperature_high,
            )

        if is_remote_controlling and real_current is not None:
            if desired_real_low is not None and calculated_real_low is not None:
                desired_real_low = self._prevent_satisfied_rounding_crossover(
                    desired_real_low,
                    calculated_real_low,
                    real_current,
                    is_cooling=False,
                )
            if desired_real_high is not None and calculated_real_high is not None:
                desired_real_high = self._prevent_satisfied_rounding_crossover(
                    desired_real_high,
                    calculated_real_high,
                    real_current,
                    is_cooling=True,
                )

        (
            desired_real_low,
            desired_real_high,
            prioritize_heat,
            prioritize_cool,
        ) = self._apply_dual_active_cycle_guard(
            sensor_temp,
            real_current,
            desired_real_low,
            desired_real_high,
            current_real_low,
            current_real_high,
            trigger_source,
            prioritize_heat,
            prioritize_cool,
        )

        if desired_real_low is not None and desired_real_high is not None:
            desired_real_low, desired_real_high = self._enforce_min_dual_spread(
                desired_real_low,
                desired_real_high,
                prioritize_heat=prioritize_heat,
                prioritize_cool=prioritize_cool,
            )

        target_tolerance = REALIGN_TARGET_TOLERANCE

        low_matches = desired_real_low is None or self._matches_snapped_target(
            current_real_low,
            desired_real_low,
            self._last_commanded_real_target_low,
            self._last_snapped_real_target_low,
            target_tolerance,
        )
        high_matches = desired_real_high is None or self._matches_snapped_target(
            current_real_high,
            desired_real_high,
            self._last_commanded_real_target_high,
            self._last_snapped_real_target_high,
            target_tolerance,
        )

        if low_matches and high_matches:
            return

        pending_tolerance = self._pending_request_tolerance()
        low_covered = low_matches or (
            desired_real_low is not None
            and self._has_pending_real_target_request(
                desired_real_low, pending_tolerance
            )
        )
        high_covered = high_matches or (
            desired_real_high is not None
            and self._has_pending_real_target_request(
                desired_real_high, pending_tolerance
            )
        )
        if low_covered and high_covered:
            return

        payload = {ATTR_ENTITY_ID: self._real_entity_id}
        parts = []
        if desired_real_low is not None:
            payload[ATTR_TARGET_TEMP_LOW] = desired_real_low
            parts.append(f"Low={desired_real_low}")
            self._record_real_target_request(desired_real_low)
        if desired_real_high is not None:
            payload[ATTR_TARGET_TEMP_HIGH] = desired_real_high
            parts.append(f"High={desired_real_high}")
            self._record_real_target_request(desired_real_high)

        overdrive_active = overdrive_adjust_low != 0.0 or overdrive_adjust_high != 0.0
        reason = "dual setpoint realignment"
        if overdrive_active:
            reason += " (overdrive)"

        unit = self.native_temperature_unit or ""
        message = (
            "Adjusted dual setpoints on %s to %s (%s): sensor=%s%s, real_current=%s%s"
            % (
                self._real_entity_id,
                ", ".join(parts),
                reason,
                sensor_temp,
                unit,
                real_current,
                unit,
            )
        )
        _LOGGER.info("%s %s", self.entity_id, message)
        await self._async_log_logbook(message)

        previous_state = (
            self._last_real_write_time,
            self._last_commanded_real_target_low,
            self._last_snapped_real_target_low,
            self._last_commanded_real_target_high,
            self._last_snapped_real_target_high,
        )

        loose_tolerance = self._loose_request_tolerance()

        if desired_real_low is not None:
            self._last_commanded_real_target_low = desired_real_low
            self._last_snapped_real_target_low = (
                self._resolve_snapped_target(
                    current_real_low, desired_real_low, loose_tolerance
                )
                if current_real_low is not None
                else None
            )

        if desired_real_high is not None:
            self._last_commanded_real_target_high = desired_real_high
            self._last_snapped_real_target_high = (
                self._resolve_snapped_target(
                    current_real_high, desired_real_high, loose_tolerance
                )
                if current_real_high is not None
                else None
            )

        self._last_real_write_time = time.monotonic()

        try:
            await self.hass.services.async_call(
                CLIMATE_DOMAIN,
                SERVICE_SET_TEMPERATURE,
                payload,
                blocking=True,
            )
        except Exception as err:
            (
                self._last_real_write_time,
                self._last_commanded_real_target_low,
                self._last_snapped_real_target_low,
                self._last_commanded_real_target_high,
                self._last_snapped_real_target_high,
            ) = previous_state
            if desired_real_low is not None:
                self._remove_real_target_request(desired_real_low)
            if desired_real_high is not None:
                self._remove_real_target_request(desired_real_high)

            if "502" in str(err) or "Bad Gateway" in str(err):
                _LOGGER.warning(
                    "Failed to set dual setpoints on %s (502 Bad Gateway) - will retry on next sync",
                    self._real_entity_id,
                )
            else:
                _LOGGER.error(
                    "Error setting %s dual setpoints to %s: %s",
                    self._real_entity_id,
                    ", ".join(parts),
                    err,
                )

    def _cancel_cooldown_timer(self) -> None:
        """Cancel any pending cooldown retry timer and clear its trigger source."""
        if self._cooldown_timer_unsub:
            self._cooldown_timer_unsub()
            self._cooldown_timer_unsub = None
        self._pending_cooldown_trigger_source = None

    @callback
    def _async_cooldown_retry(self, _now: datetime.datetime) -> None:
        """Retry the alignment after cooldown expires."""
        self._cooldown_timer_unsub = None
        pending_trigger = self._pending_cooldown_trigger_source
        self._pending_cooldown_trigger_source = None
        self._schedule_target_realign(retry=True, trigger_source=pending_trigger)

    @property
    def extra_restore_state_data(self) -> ThermostatProxyExtraStoredData:
        """Return entity-specific state data to persist across restarts and reloads."""
        return ThermostatProxyExtraStoredData(
            virtual_target_temperature=self._virtual_target_temperature,
            virtual_target_temperature_low=self._virtual_target_temperature_low,
            virtual_target_temperature_high=self._virtual_target_temperature_high,
            selected_sensor_name=self._selected_sensor_name,
            virtual_target_humidity=self._virtual_target_humidity,
            last_real_target_temp=self._last_real_target_temp,
            last_real_target_temp_low=self._last_real_target_temp_low,
            last_real_target_temp_high=self._last_real_target_temp_high,
        )

    def _apply_restored_target_constraints(self, value: float | None) -> float | None:
        """Constrain a restored target without losing precision when real limits are unknown."""
        if value is None:
            return None
        if self.available:
            return self._apply_target_constraints(value)
        result = value
        if self._user_min_temp is not None:
            result = max(result, self._user_min_temp)
        if self._user_max_temp is not None:
            result = min(result, self._user_max_temp)
        return result

    async def _async_restore_state(self) -> None:
        last_state = await self.async_get_last_state()
        last_extra_data = await self.async_get_last_extra_data()
        raw_extra = last_extra_data.as_dict() if last_extra_data is not None else None
        if not last_state and not isinstance(raw_extra, Mapping):
            return

        extra = ThermostatProxyExtraStoredData.from_dict(raw_extra)
        state_attrs = last_state.attributes if last_state else {}

        restored_sensor: str | None = None
        if (
            isinstance(extra.selected_sensor_name, str)
            and extra.selected_sensor_name in self._sensor_lookup
        ):
            restored_sensor = extra.selected_sensor_name
        else:
            attr_sensor = state_attrs.get(ATTR_ACTIVE_SENSOR)
            if isinstance(attr_sensor, str) and attr_sensor in self._sensor_lookup:
                restored_sensor = attr_sensor

        if self._use_last_active_sensor and restored_sensor is not None:
            self._selected_sensor_name = restored_sensor
        elif self._configured_default_sensor:
            self._selected_sensor_name = self._configured_default_sensor
        elif restored_sensor is not None:
            self._selected_sensor_name = restored_sensor

        restored_virtual = (
            extra.virtual_target_temperature
            if extra.virtual_target_temperature is not None
            else _coerce_temperature(state_attrs.get(ATTR_TEMPERATURE))
        )
        if restored_virtual is not None:
            self._virtual_target_temperature = self._apply_restored_target_constraints(
                restored_virtual
            )

        restored_virtual_low = (
            extra.virtual_target_temperature_low
            if extra.virtual_target_temperature_low is not None
            else _coerce_temperature(state_attrs.get(ATTR_TARGET_TEMP_LOW))
        )
        if restored_virtual_low is not None:
            self._virtual_target_temperature_low = (
                self._apply_restored_target_constraints(restored_virtual_low)
            )

        restored_virtual_high = (
            extra.virtual_target_temperature_high
            if extra.virtual_target_temperature_high is not None
            else _coerce_temperature(state_attrs.get(ATTR_TARGET_TEMP_HIGH))
        )
        if restored_virtual_high is not None:
            self._virtual_target_temperature_high = (
                self._apply_restored_target_constraints(restored_virtual_high)
            )

        restored_real = (
            extra.last_real_target_temp
            if extra.last_real_target_temp is not None
            else _coerce_temperature(state_attrs.get(ATTR_REAL_TARGET_TEMPERATURE))
        )
        if restored_real is not None:
            self._last_real_target_temp = restored_real
        if extra.last_real_target_temp_low is not None:
            self._last_real_target_temp_low = extra.last_real_target_temp_low
        if extra.last_real_target_temp_high is not None:
            self._last_real_target_temp_high = extra.last_real_target_temp_high

        restored_humidity: int | None = extra.virtual_target_humidity
        if restored_humidity is None:
            attr_humidity = state_attrs.get(ATTR_HUMIDITY)
            if attr_humidity is not None and not isinstance(attr_humidity, bool):
                with contextlib.suppress(ValueError, TypeError):
                    restored_humidity = int(attr_humidity)
        if restored_humidity is not None:
            self._virtual_target_humidity = max(
                self.min_humidity,
                min(self.max_humidity, restored_humidity),
            )
        elif self._virtual_target_humidity is None:
            self._virtual_target_humidity = self._default_target_humidity

    def _update_real_temperature_limits(self) -> None:
        if not self._real_state:
            self._min_temp = None
            self._max_temp = None
            self._target_temp_step = None
            self._precision_override = None
            self._mark_entity_health(self._real_entity_id, False)
            return

        is_available = self._real_state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
        self._mark_entity_health(self._real_entity_id, is_available)

        self._min_temp = _coerce_temperature(
            self._real_state.attributes.get(ATTR_MIN_TEMP)
        )
        self._max_temp = _coerce_temperature(
            self._real_state.attributes.get(ATTR_MAX_TEMP)
        )
        self._target_temp_step = _coerce_positive_float(
            self._real_state.attributes.get(ATTR_TARGET_TEMP_STEP)
        )
        real_precision = _coerce_positive_float(
            self._real_state.attributes.get("precision")
        )
        if real_precision is not None:
            self._precision_override = real_precision
        elif self._target_temp_step is not None:
            self._precision_override = self._target_temp_step
        else:
            self._precision_override = None

        # Check for fan mode support
        supported = self._real_state.attributes.get("supported_features", 0)
        # Combine base features with dynamically detected fan support

        base_features = (
            ClimateEntityFeature.TARGET_TEMPERATURE
            | ClimateEntityFeature.PRESET_MODE
            | ClimateEntityFeature.TARGET_HUMIDITY
        )

        if supported & ClimateEntityFeature.TARGET_TEMPERATURE_RANGE:
            base_features |= ClimateEntityFeature.TARGET_TEMPERATURE_RANGE

        if supported & ClimateEntityFeature.FAN_MODE:
            base_features |= ClimateEntityFeature.FAN_MODE
        if supported & ClimateEntityFeature.SWING_MODE:
            base_features |= ClimateEntityFeature.SWING_MODE
        if supported & ClimateEntityFeature.SWING_HORIZONTAL_MODE:
            base_features |= ClimateEntityFeature.SWING_HORIZONTAL_MODE
        self._attr_supported_features = base_features

    def _update_sensor_health_from_state(
        self, entity_id: str | None, state: State | None
    ) -> None:
        if not entity_id:
            return
        if not state or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            self._mark_entity_health(entity_id, False)
            return
        self._mark_entity_health(
            entity_id, _coerce_temperature(state.state) is not None
        )

    def _mark_entity_health(self, entity_id: str | None, is_available: bool) -> None:
        if not entity_id:
            return
        previous = self._entity_health.get(entity_id)
        if previous == is_available:
            return
        self._entity_health[entity_id] = is_available
        if not is_available:
            # Downgrade log level during startup to avoid noise
            if self.hass.state != CoreState.running:
                self._log_debug(
                    "Entity %s is not available yet during startup for %s",
                    entity_id,
                    self.entity_id,
                )
                return

            _LOGGER.warning(
                "Entity %s became unavailable for %s; using fallbacks where possible",
                entity_id,
                self.entity_id,
            )

            # Logbook event if this is the active remote sensor
            sensor = self._sensor_lookup.get(self._selected_sensor_name)
            if sensor and sensor.entity_id == entity_id and not sensor.is_physical:
                self._schedule_logbook(
                    f"Automatically reverted to '{self._physical_sensor_name}' because '{sensor.name}' became unavailable"
                )

        elif previous is not None:
            _LOGGER.info(
                "Entity %s recovered for %s",
                entity_id,
                self.entity_id,
            )

            # Logbook event if this is the active remote sensor
            sensor = self._sensor_lookup.get(self._selected_sensor_name)
            if sensor and sensor.entity_id == entity_id and not sensor.is_physical:
                self._schedule_logbook(
                    f"Automatically restored '{sensor.name}' as the active sensor"
                )

    def _calculate_dual_target_real_temperature(
        self,
        requested_temp: float,
        display_current: float | None,
        real_current: float | None,
        is_cooling: bool = False,
    ) -> tuple[float | None, float | None]:
        """Calculate constrained virtual setpoint and real setpoint for dual setpoints."""
        constrained = self._apply_target_constraints(requested_temp)
        if constrained is None:
            return None, None
        is_remote_controlling = self._is_remote_sensor_controlling()
        if not is_remote_controlling:
            calc_real = constrained
        elif display_current is not None and real_current is not None:
            delta = constrained - display_current
            calc_real = real_current + delta
        else:
            calc_real = constrained
        real_temp = self._apply_target_constraints(
            self._apply_safety_clamp(calc_real, reference_target=constrained)
        )
        if is_remote_controlling and real_temp is not None and real_current is not None:
            real_temp = self._prevent_satisfied_rounding_crossover(
                real_temp, calc_real, real_current, is_cooling=is_cooling
            )
        return constrained, real_temp

    def _clamp_and_constrain_target(
        self,
        value: float | None,
        reference_target: float | None,
        *,
        log_warning: bool = True,
    ) -> float | None:
        """Apply safety clamping and hardware target constraints to a candidate target."""
        return self._apply_target_constraints(
            self._apply_safety_clamp(
                value,
                reference_target=reference_target,
                log_warning=log_warning,
            )
        )

    def _apply_real_rounding_hysteresis(
        self,
        desired_real: float,
        calculated_real: float,
        current_real: float | None,
        trigger_source: str | None,
        overdrive_active: bool,
        reference_target: float | None,
    ) -> float:
        """Keep the current setpoint when real-only jitter slightly crosses a rounding midpoint."""
        if (
            trigger_source != "real"
            or overdrive_active
            or not self._is_remote_sensor_controlling()
            or current_real is None
            or math.isclose(
                desired_real, current_real, abs_tol=REALIGN_TARGET_TOLERANCE
            )
        ):
            return desired_real

        step = self._get_real_target_step()
        if step <= 0:
            return desired_real

        if (
            abs(calculated_real - current_real)
            < (0.5 + REAL_ROUNDING_HYSTERESIS_FRACTION) * step
        ):
            clamped_current = self._clamp_and_constrain_target(
                current_real,
                reference_target,
                log_warning=False,
            )
            if clamped_current is not None and math.isclose(
                clamped_current, current_real, abs_tol=REALIGN_TARGET_TOLERANCE
            ):
                return current_real

        return desired_real

    def _apply_dual_active_cycle_guard(
        self,
        sensor_temp: float | None,
        real_current: float | None,
        desired_real_low: float | None,
        desired_real_high: float | None,
        current_real_low: float | None,
        current_real_high: float | None,
        trigger_source: str | None,
        prioritize_heat: bool,
        prioritize_cool: bool,
    ) -> tuple[float | None, float | None, bool, bool]:
        """Hold active heating/cooling setpoints in dual mode without breaking spread."""
        if self._should_hold_active_heat_target(
            sensor_temp,
            self._virtual_target_temperature_low,
            desired_real_low,
            current_real_low,
            trigger_source,
            real_current,
        ):
            clamped_current_low = self._clamp_and_constrain_target(
                current_real_low,
                self._virtual_target_temperature_low,
            )
            if clamped_current_low is not None:
                desired_real_low = max(desired_real_low, clamped_current_low)
                prioritize_heat = True
            if desired_real_high is not None and current_real_high is not None:
                clamped_current_high = self._clamp_and_constrain_target(
                    current_real_high,
                    self._virtual_target_temperature_high,
                    log_warning=False,
                )
                if (
                    clamped_current_high is not None
                    and math.isclose(
                        clamped_current_high,
                        current_real_high,
                        abs_tol=REALIGN_TARGET_TOLERANCE,
                    )
                    and (current_real_high - desired_real_low)
                    >= (self._get_min_dual_temp_spread() - SPREAD_TOLERANCE)
                ):
                    desired_real_high = current_real_high
        elif self._should_hold_active_cool_target(
            sensor_temp,
            self._virtual_target_temperature_high,
            desired_real_high,
            current_real_high,
            trigger_source,
            real_current,
        ):
            clamped_current_high = self._clamp_and_constrain_target(
                current_real_high,
                self._virtual_target_temperature_high,
            )
            if clamped_current_high is not None:
                desired_real_high = min(desired_real_high, clamped_current_high)
                prioritize_cool = True
            if desired_real_low is not None and current_real_low is not None:
                clamped_current_low = self._clamp_and_constrain_target(
                    current_real_low,
                    self._virtual_target_temperature_low,
                    log_warning=False,
                )
                if (
                    clamped_current_low is not None
                    and math.isclose(
                        clamped_current_low,
                        current_real_low,
                        abs_tol=REALIGN_TARGET_TOLERANCE,
                    )
                    and (desired_real_high - current_real_low)
                    >= (self._get_min_dual_temp_spread() - SPREAD_TOLERANCE)
                ):
                    desired_real_low = current_real_low

        return desired_real_low, desired_real_high, prioritize_heat, prioritize_cool

    def _should_hold_active_heat_target(
        self,
        sensor_temp: float | None,
        virtual_heat_target: float | None,
        desired_heat: float | None,
        current_heat: float | None,
        trigger_source: str | None,
        real_current: float | None,
    ) -> bool:
        """Return True if lowering the physical heat target would risk short-cycling."""
        if (
            not self._is_remote_sensor_controlling()
            or trigger_source == "preset"
            or sensor_temp is None
            or real_current is None
            or self._real_state is None
            or self._real_state.attributes.get(ATTR_HVAC_ACTION) != HVACAction.HEATING
            or virtual_heat_target is None
            or desired_heat is None
            or current_heat is None
            or desired_heat >= current_heat - REALIGN_TARGET_TOLERANCE
        ):
            return False

        if trigger_source == "real":
            return sensor_temp <= virtual_heat_target
        return (
            sensor_temp < virtual_heat_target
            and desired_heat <= real_current + REALIGN_TARGET_TOLERANCE
        )

    def _should_hold_active_cool_target(
        self,
        sensor_temp: float | None,
        virtual_cool_target: float | None,
        desired_cool: float | None,
        current_cool: float | None,
        trigger_source: str | None,
        real_current: float | None,
        humidity_overdrive_active: bool = False,
    ) -> bool:
        """Return True if raising the physical cool target would risk short-cycling."""
        if (
            not self._is_remote_sensor_controlling()
            or trigger_source == "preset"
            or sensor_temp is None
            or real_current is None
            or self._real_state is None
            or self._real_state.attributes.get(ATTR_HVAC_ACTION) != HVACAction.COOLING
            or virtual_cool_target is None
            or desired_cool is None
            or current_cool is None
            or desired_cool <= current_cool + REALIGN_TARGET_TOLERANCE
        ):
            return False

        if trigger_source == "real":
            return humidity_overdrive_active or sensor_temp >= virtual_cool_target
        return (
            humidity_overdrive_active or sensor_temp > virtual_cool_target
        ) and desired_cool >= real_current - REALIGN_TARGET_TOLERANCE

    def _prevent_satisfied_rounding_crossover(
        self,
        desired_real: float,
        calculated_real: float,
        real_current: float,
        is_cooling: bool,
    ) -> float:
        """Prevent step-rounding from collapsing a satisfied positive/negative delta onto real_current.

        When the remote sensor is satisfied (e.g. cooler than virtual_target_high in cooling mode,
        so calculated_real > real_current), rounding down to <= real_current would cause the physical
        thermostat to kick on cooling even though the room is already cold enough.
        """
        step = self.target_temperature_step or PRECISION_WHOLE
        if is_cooling:
            if calculated_real > real_current and desired_real <= real_current:
                candidate = self._apply_target_constraints(real_current + step)
                if candidate is not None and candidate > real_current:
                    return candidate
        else:
            if calculated_real < real_current and desired_real >= real_current:
                candidate = self._apply_target_constraints(real_current - step)
                if candidate is not None and candidate < real_current:
                    return candidate
        return desired_real

    def _apply_target_constraints(self, value: float | None) -> float | None:
        if value is None:
            return None
        result = value
        min_temp = self.min_temp
        max_temp = self.max_temp
        if min_temp is not None:
            result = max(result, min_temp)
        if max_temp is not None:
            result = min(result, max_temp)
        step = self.target_temperature_step
        if step:
            try:
                if step > 0:
                    result = round(result / step) * step
            except TypeError:
                step = None
        if min_temp is not None:
            result = max(result, min_temp)
        if max_temp is not None:
            result = min(result, max_temp)
        return self._round_temperature(result)

    def _get_min_dual_temp_spread(self) -> float:
        """Return the minimum spread required between low and high targets."""
        if self._min_dual_temp_spread is not None and self._min_dual_temp_spread > 0:
            return self._min_dual_temp_spread
        if self.native_temperature_unit == UnitOfTemperature.CELSIUS:
            return DEFAULT_MIN_DUAL_TEMP_SPREAD_CELSIUS
        return DEFAULT_MIN_DUAL_TEMP_SPREAD_FAHRENHEIT

    def _enforce_min_dual_spread(
        self,
        low: float,
        high: float,
        prioritize_heat: bool = False,
        prioritize_cool: bool = False,
    ) -> tuple[float, float]:
        """Ensure the spread between low and high targets satisfies the minimum required spread."""
        min_spread = self._get_min_dual_temp_spread()
        if (high - low) >= (min_spread - SPREAD_TOLERANCE):
            return low, high

        if (
            self.min_temp is not None
            and self.max_temp is not None
            and (self.max_temp - self.min_temp) < min_spread
        ):
            return self.min_temp, self.max_temp

        shortfall = min_spread - (high - low)
        if prioritize_heat and not prioritize_cool:
            new_low = low
            new_high = low + min_spread
            if self.max_temp is not None and new_high > self.max_temp:
                new_high = self.max_temp
                new_low = new_high - min_spread
                if self.min_temp is not None and new_low < self.min_temp:
                    new_low = self.min_temp
        elif prioritize_cool and not prioritize_heat:
            new_high = high
            new_low = high - min_spread
            if self.min_temp is not None and new_low < self.min_temp:
                new_low = self.min_temp
                new_high = new_low + min_spread
                if self.max_temp is not None and new_high > self.max_temp:
                    new_high = self.max_temp
        else:
            half = shortfall / 2.0
            new_low = low - half
            new_high = high + half
            if self.min_temp is not None and new_low < self.min_temp:
                new_low = self.min_temp
                new_high = min(
                    self.max_temp if self.max_temp is not None else float("inf"),
                    new_low + min_spread,
                )
            elif self.max_temp is not None and new_high > self.max_temp:
                new_high = self.max_temp
                new_low = max(
                    self.min_temp if self.min_temp is not None else float("-inf"),
                    new_high - min_spread,
                )

        constrained_low = self._apply_target_constraints(new_low)
        constrained_high = self._apply_target_constraints(new_high)
        if constrained_low is not None and constrained_high is not None:
            new_low, new_high = constrained_low, constrained_high

        step = self._get_real_target_step()
        if (new_high - new_low) < (min_spread - SPREAD_TOLERANCE):
            if prioritize_heat and not prioritize_cool:
                candidate_high = self._apply_target_constraints(new_low + min_spread)
                if candidate_high is not None:
                    new_high = candidate_high
                if (new_high - new_low) < (min_spread - SPREAD_TOLERANCE):
                    candidate_high = self._apply_target_constraints(new_high + step)
                    if candidate_high is not None:
                        new_high = candidate_high
            elif prioritize_cool and not prioritize_heat:
                candidate_low = self._apply_target_constraints(new_high - min_spread)
                if candidate_low is not None:
                    new_low = candidate_low
                if (new_high - new_low) < (min_spread - SPREAD_TOLERANCE):
                    candidate_low = self._apply_target_constraints(new_low - step)
                    if candidate_low is not None:
                        new_low = candidate_low
            else:
                candidate_high = self._apply_target_constraints(new_low + min_spread)
                if candidate_high is not None:
                    new_high = candidate_high
                if (new_high - new_low) < (min_spread - SPREAD_TOLERANCE):
                    candidate_high = self._apply_target_constraints(new_high + step)
                    if candidate_high is not None:
                        new_high = candidate_high

        return new_low, new_high

    def _apply_safety_clamp(
        self,
        calculated_target: float | None,
        reference_target: float | None = None,
        log_warning: bool = True,
    ) -> float | None:
        """Apply user-configured safety limits, max_sync_offset, falling back to physical thermostat limits."""
        if calculated_target is None:
            return None

        original_target = calculated_target
        clamped = False
        clamp_reason = None
        limit_value = None

        ref_target = (
            reference_target
            if reference_target is not None
            else self._virtual_target_temperature
        )

        # 1. Enforce max_sync_offset relative to the reference target temperature
        if self._max_sync_offset and ref_target is not None:
            min_allowed_offset = ref_target - self._max_sync_offset
            max_allowed_offset = ref_target + self._max_sync_offset

            if calculated_target < min_allowed_offset:
                calculated_target = min_allowed_offset
                clamped = True
                clamp_reason = f"max_sync_offset min (±{self._max_sync_offset}° from target {ref_target}°)"
                limit_value = min_allowed_offset
            elif calculated_target > max_allowed_offset:
                calculated_target = max_allowed_offset
                clamped = True
                clamp_reason = f"max_sync_offset max (±{self._max_sync_offset}° from target {ref_target}°)"
                limit_value = max_allowed_offset

        # 2. Enforce user-configured and hardware min/max limits
        effective_min = (
            self._user_min_temp if self._user_min_temp is not None else self._min_temp
        )
        effective_max = (
            self._user_max_temp if self._user_max_temp is not None else self._max_temp
        )

        if (
            effective_min is not None
            and effective_max is not None
            and effective_min > effective_max
        ):
            _LOGGER.error(
                "Thermostat Proxy (%s): Invalid configuration - min_temp (%.1f) > max_temp (%.1f). "
                "Using max_temp as safety limit.",
                self.entity_id,
                effective_min,
                effective_max,
            )
            return effective_max

        if effective_min is not None and calculated_target < effective_min:
            calculated_target = effective_min
            clamped = True
            clamp_reason = "min"
            limit_value = effective_min
        elif effective_max is not None and calculated_target > effective_max:
            calculated_target = effective_max
            clamped = True
            clamp_reason = "max"
            limit_value = effective_max

        if clamped and log_warning:
            unit = self.native_temperature_unit or ""
            limit_source = (
                "max_sync_offset"
                if clamp_reason and clamp_reason.startswith("max_sync_offset")
                else (
                    "user-configured"
                    if (
                        (clamp_reason == "max" and self._user_max_temp is not None)
                        or (clamp_reason == "min" and self._user_min_temp is not None)
                    )
                    else "physical thermostat"
                )
            )

            _LOGGER.warning(
                "Thermostat Proxy (%s): Calculated target %.1f%s exceeded %s limit %.1f%s. Clamping to %.1f%s (source: %s)",
                self.entity_id,
                original_target,
                unit,
                clamp_reason,
                limit_value,
                unit,
                calculated_target,
                unit,
                limit_source,
            )

        return calculated_target

    def _round_temperature(self, value: float) -> float:
        precision = self.precision or DEFAULT_PRECISION
        if precision >= 1:
            return round(value)
        if math.isclose(precision, 0.5, abs_tol=0.01):
            return round(value * 2) / 2

        decimals = max(1, min(3, round(-math.log10(precision))))
        return round(value, decimals)

    def _add_physical_sensor(self, sensors: list[SensorConfig]) -> list[SensorConfig]:
        sensors_with_physical = list(sensors)
        if any(
            sensor.name == self._physical_sensor_name
            for sensor in sensors_with_physical
        ):
            _LOGGER.warning(
                "Sensor name '%s' is reserved for %s; skipping built-in physical sensor",
                self._physical_sensor_name,
                self.entity_id,
            )
            return sensors_with_physical

        sensors_with_physical.append(
            SensorConfig(
                name=self._physical_sensor_name,
                entity_id=PHYSICAL_SENSOR_SENTINEL,
                is_physical=True,
            )
        )
        return sensors_with_physical

    async def _async_log_real_adjustment(
        self,
        *,
        desired_target: float | None,
        reason: str,
        virtual_target: float | None,
        sensor_temp: float | None,
        real_current: float | None,
        actor_name: str | None = None,
        overdrive_adjust: float | None = None,
    ) -> None:
        if desired_target is None:
            return
        unit = self.native_temperature_unit or ""
        sensor_display = self._format_log_temperature(sensor_temp)
        virtual_display = self._format_log_temperature(virtual_target)
        real_display = self._format_log_temperature(real_current)
        sensor_val = self._round_log_temperature_value(sensor_temp)
        virtual_val = self._round_log_temperature_value(virtual_target)
        real_val = self._round_log_temperature_value(real_current)
        desired_val = self._round_log_temperature_value(desired_target)

        segments: list[str] = []
        if sensor_display is not None:
            segments.append(f"sensor_temperature={sensor_display}{unit}")
        if virtual_display is not None:
            segments.append(f"virtual_target={virtual_display}{unit}")
            sensor_math = self._format_math_sensor_virtual(
                sensor_val, virtual_val, unit
            )
            if sensor_math:
                segments.append(sensor_math)
        if real_display is not None:
            segments.append(f"real_current_temperature={real_display}{unit}")
            real_math = self._format_math_real_adjustment(
                real_val,
                sensor_val,
                virtual_val,
                desired_val,
                unit,
                overdrive_adjust,
            )
            if real_math:
                segments.append(real_math)
        if not segments:
            segments.append("no context available")

        suffix = f" (by {actor_name})" if actor_name else ""

        context_text = " | ".join(segments)
        message = "Adjusted target on %s to %s%s%s (%s): %s" % (
            self._real_entity_id,
            desired_target,
            unit,
            suffix,
            reason,
            context_text,
        )
        _LOGGER.info("%s %s", self.entity_id, message)
        await self._async_log_logbook(message)

    def _format_log_temperature(self, value: float | None) -> str | None:
        rounded = self._round_log_temperature_value(value)
        if rounded is None:
            return None
        return f"{rounded:.1f}"

    def _round_log_temperature_value(self, value: float | None) -> float | None:
        if value is None:
            return None
        step = self.precision or DEFAULT_PRECISION
        if step >= 1:
            return float(round(value))
        return round(value, 1)

    def _format_math_sensor_virtual(
        self,
        sensor_val: float | None,
        virtual_val: float | None,
        unit: str,
    ) -> str | None:
        if sensor_val is None or virtual_val is None:
            return None
        diff = sensor_val - virtual_val
        return f"{sensor_val:.1f}{unit} - {virtual_val:.1f}{unit} = {diff:.1f}{unit}"

    def _format_math_real_adjustment(
        self,
        real_val: float | None,
        sensor_val: float | None,
        virtual_val: float | None,
        desired_val: float | None,
        unit: str,
        overdrive_adjust: float | None = None,
    ) -> str | None:
        if real_val is None or sensor_val is None or virtual_val is None:
            return None
        diff = sensor_val - virtual_val
        if diff >= 0:
            op = "-"
            delta = diff
        else:
            op = "+"
            delta = abs(diff)
        result = desired_val if desired_val is not None else real_val - diff
        if overdrive_adjust:
            round_adjust = round(overdrive_adjust, 1)
            op_adj = "+" if round_adjust >= 0 else "-"
            return f"{real_val:.1f}{unit} {op} {delta:.1f}{unit} ({op_adj}{abs(round_adjust):.1f} overdrive) = {result:.1f}{unit}"
        return f"{real_val:.1f}{unit} {op} {delta:.1f}{unit} = {result:.1f}{unit}"

    def _format_math_real_to_virtual(
        self,
        real_target_val: float | None,
        real_current_val: float | None,
        unit: str,
    ) -> str | None:
        if real_target_val is None or real_current_val is None:
            return None
        diff = real_target_val - real_current_val
        return f"{real_target_val:.1f}{unit} - {real_current_val:.1f}{unit} = {diff:.1f}{unit}"

    def _format_math_sensor_plus_delta(
        self,
        sensor_val: float | None,
        real_target_val: float | None,
        real_current_val: float | None,
        virtual_val: float | None,
        unit: str,
    ) -> str | None:
        if sensor_val is None or real_target_val is None or real_current_val is None:
            return None
        diff = real_target_val - real_current_val
        if diff >= 0:
            op = "+"
            delta = diff
        else:
            op = "-"
            delta = abs(diff)
        result = virtual_val if virtual_val is not None else sensor_val + diff
        return f"{sensor_val:.1f}{unit} {op} {delta:.1f}{unit} = {result:.1f}{unit}"

    async def _get_actor_name(self) -> str | None:
        """Attempt to identify the user who triggered the current action."""
        if not self._context or not self._context.user_id:
            return None

        user = await self.hass.auth.async_get_user(self._context.user_id)
        return user.name if user else None

    @property
    def fan_mode(self) -> str | None:
        """Return the fan setting."""
        if self._real_state:
            return self._real_state.attributes.get("fan_mode")
        return None

    @property
    def fan_modes(self) -> list[str] | None:
        """Return the list of available fan modes."""
        if self._real_state:
            return self._real_state.attributes.get("fan_modes")
        return None

    @property
    def swing_mode(self) -> str | None:
        # Daikin Onecta labels reference:
        # https://github.com/jwillemsen/daikin_onecta
        """Return the physical thermostat's vertical swing setting."""
        if self._real_state:
            return self._real_state.attributes.get("swing_mode")
        return None

    @property
    def swing_modes(self) -> list[str] | None:
        """Return the physical thermostat's vertical swing modes."""
        if self._real_state:
            return self._real_state.attributes.get("swing_modes")
        return None

    @property
    def swing_horizontal_mode(self) -> str | None:
        """Return the physical thermostat's horizontal swing setting."""
        if self._real_state:
            return self._real_state.attributes.get("swing_horizontal_mode")
        return None

    @property
    def swing_horizontal_modes(self) -> list[str] | None:
        """Return the physical thermostat's horizontal swing modes."""
        if self._real_state:
            return self._real_state.attributes.get("swing_horizontal_modes")
        return None


def _coerce_temperature(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _coerce_positive_float(value: Any) -> float | None:
    result = _coerce_temperature(value)
    if result is None or result <= 0:
        return None
    return result
