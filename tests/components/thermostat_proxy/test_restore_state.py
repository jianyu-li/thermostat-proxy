"""Tests for the Thermostat Proxy state restoration."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_restore_state_shutdown_restart,
    mock_restore_cache,
    mock_restore_cache_with_extra_data,
)

from custom_components.thermostat_proxy.climate import (
    CustomThermostatEntity,
    ThermostatProxyExtraStoredData,
)
from custom_components.thermostat_proxy.const import (
    ATTR_ACTIVE_SENSOR,
    ATTR_REAL_TARGET_TEMPERATURE,
    CONF_DEFAULT_SENSOR,
    CONF_MAX_TEMP,
    CONF_MIN_TEMP,
    CONF_PHYSICAL_SENSOR_NAME,
    CONF_SENSORS,
    CONF_THERMOSTAT,
    CONF_USE_LAST_ACTIVE_SENSOR,
    DEFAULT_TARGET_HUMIDITY,
    DOMAIN,
    MAX_TARGET_HUMIDITY,
    MIN_TARGET_HUMIDITY,
)
from homeassistant.components.climate import (
    DOMAIN as CLIMATE_DOMAIN,
    SERVICE_SET_TEMPERATURE,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, STATE_UNAVAILABLE, UnitOfTemperature
from homeassistant.core import HomeAssistant, State
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM


def _make_issue_86_entry(**option_overrides) -> MockConfigEntry:
    """Create a Fahrenheit proxy config entry matching issue #86."""
    options = {
        CONF_DEFAULT_SENSOR: "Master Bedroom",
        CONF_PHYSICAL_SENSOR_NAME: "Dining Room",
        CONF_USE_LAST_ACTIVE_SENSOR: True,
        CONF_MIN_TEMP: 65.0,
        CONF_MAX_TEMP: 85.0,
    }
    options.update(option_overrides)
    return MockConfigEntry(
        domain=DOMAIN,
        title="Thermostat Proxy",
        data={
            CONF_THERMOSTAT: "climate.dining_room",
            CONF_SENSORS: [
                {"name": "Master Bedroom", "entity_id": "sensor.master_bedroom"},
                {"name": "Middle Bedroom", "entity_id": "sensor.middle_bedroom"},
            ],
        },
        options=options,
        source="user",
        unique_id="issue-86-proxy",
    )


def _get_proxy_entity(hass: HomeAssistant, entity_id: str = "climate.thermostat_proxy"):
    """Retrieve the live CustomThermostatEntity instance from hass."""
    entity = hass.data["climate"].get_entity(entity_id)
    assert entity is not None
    return entity


def _set_temperature_calls(hass: HomeAssistant) -> list[dict]:
    """Return service data dicts for climate.set_temperature calls."""
    return [
        call.args[2]
        for call in hass.services.async_call.call_args_list
        if call.args[:2] == (CLIMATE_DOMAIN, SERVICE_SET_TEMPERATURE)
    ]


def _set_dining_room_state(
    hass: HomeAssistant,
    hvac_mode: HVACMode = HVACMode.HEAT,
    *,
    current_temperature: float = 70.0,
    temperature: float | None = 65.0,
    target_temp_low: float | None = None,
    target_temp_high: float | None = None,
    min_temp: float = 65.0,
    max_temp: float = 85.0,
    target_temp_step: float = 1.0,
    temperature_unit: str = UnitOfTemperature.FAHRENHEIT,
    hvac_action: str | None = None,
    include_range_feature: bool = False,
) -> None:
    """Set the mock physical thermostat state used across issue #86 tests."""
    supported = (
        ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.PRESET_MODE
    )
    if include_range_feature:
        supported |= ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
    attrs: dict = {
        "current_temperature": current_temperature,
        "min_temp": min_temp,
        "max_temp": max_temp,
        "target_temp_step": target_temp_step,
        "temperature_unit": temperature_unit,
        "supported_features": supported,
    }
    if temperature is not None:
        attrs["temperature"] = temperature
    if target_temp_low is not None:
        attrs["target_temp_low"] = target_temp_low
    if target_temp_high is not None:
        attrs["target_temp_high"] = target_temp_high
    if hvac_action is not None:
        attrs["hvac_action"] = hvac_action
    hass.states.async_set("climate.dining_room", hvac_mode, attrs)


def create_proxy(hass, thermostat="climate.real", hvac_mode=HVACMode.HEAT):
    """Helper to create a configured CustomThermostatEntity."""
    proxy = CustomThermostatEntity(
        hass=hass,
        name="Test Proxy",
        real_thermostat=thermostat,
        sensors=[{"name": "Remote", "entity_id": "sensor.remote"}],
        default_sensor="Remote",
        unique_id="123",
        physical_sensor_name="Physical",
        use_last_active_sensor=False,
    )

    supported = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
        | ClimateEntityFeature.PRESET_MODE
    )

    hass.states.async_set(
        thermostat,
        hvac_mode,
        {
            "current_temperature": 22.0,
            "temperature": 22.0,
            "target_temp_low": 18.0,
            "target_temp_high": 24.0,
            "target_temp_step": 1.0,
            "supported_features": supported,
        },
    )
    proxy._real_state = hass.states.get(thermostat)
    proxy._update_real_temperature_limits()
    proxy._temperature_unit = "°C"
    return proxy


@pytest.mark.parametrize(
    "hvac_mode", [HVACMode.HEAT, HVACMode.COOL, HVACMode.HEAT_COOL, HVACMode.AUTO]
)
@pytest.mark.asyncio
async def test_state_restoration(hass, hvac_mode):
    """Test restoring state on startup across all modes."""
    proxy = create_proxy(hass, hvac_mode=hvac_mode)

    # Mock the restore state methods
    proxy.async_get_last_state = AsyncMock(
        return_value=State(
            "climate.proxy",
            hvac_mode,
            {
                "temperature": 24.0,
                "target_temp_low": 19.0,
                "target_temp_high": 25.0,
                "preset_mode": "Remote",
            },
        )
    )

    proxy.async_get_last_extra_data = AsyncMock(return_value=None)

    proxy._context = MagicMock()
    proxy._async_write_ha_state = MagicMock()
    proxy._schedule_target_realign = MagicMock()

    await proxy._async_restore_state()

    assert proxy._virtual_target_temperature == 24.0
    assert proxy._virtual_target_temperature_low == 19.0
    assert proxy._virtual_target_temperature_high == 25.0
    assert proxy._selected_sensor_name == "Remote"


@pytest.mark.asyncio
async def test_issue_86_restart_while_unavailable_then_reconnect(
    hass: HomeAssistant, hass_storage
) -> None:
    """Issue #86: preserve virtual target across restart while unavailable and realign on reconnect."""
    hass.config.units = US_CUSTOMARY_SYSTEM

    _set_dining_room_state(hass, hvac_action="idle")
    hass.states.async_set(
        "sensor.master_bedroom",
        "71",
        {"unit_of_measurement": UnitOfTemperature.FAHRENHEIT},
    )
    hass.states.async_set(
        "sensor.middle_bedroom",
        "71",
        {"unit_of_measurement": UnitOfTemperature.FAHRENHEIT},
    )

    entry = _make_issue_86_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    proxy = _get_proxy_entity(hass)
    await proxy.async_set_preset_mode("Middle Bedroom")
    await proxy.async_set_temperature(temperature=73.0)
    await proxy.async_set_humidity(45)
    await hass.async_block_till_done()

    assert proxy._virtual_target_temperature == 73.0
    assert proxy._selected_sensor_name == "Middle Bedroom"
    assert proxy._virtual_target_humidity == 45

    # Physical thermostat drops unavailable -> HA strips state attributes from proxy.
    hass.states.async_set("climate.dining_room", STATE_UNAVAILABLE)
    await hass.async_block_till_done()

    unavailable_state = hass.states.get("climate.thermostat_proxy")
    assert unavailable_state is not None
    assert unavailable_state.state == STATE_UNAVAILABLE
    assert ATTR_TEMPERATURE not in unavailable_state.attributes

    # Simulate full HA shutdown/restart while physical thermostat stays unavailable.
    await async_mock_restore_state_shutdown_restart(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    restarted_proxy = _get_proxy_entity(hass)
    assert restarted_proxy._virtual_target_temperature == 73.0
    assert restarted_proxy._selected_sensor_name == "Middle Bedroom"
    assert restarted_proxy._virtual_target_humidity == 45

    # Physical thermostat reconnects sitting at its 65°F minimum.
    hass.services.async_call.reset_mock()
    _set_dining_room_state(hass, hvac_action="idle")
    await hass.async_block_till_done()

    assert restarted_proxy._virtual_target_temperature == 73.0
    assert restarted_proxy.target_temperature == 73.0
    assert restarted_proxy._selected_sensor_name == "Middle Bedroom"
    assert restarted_proxy._virtual_target_humidity == 45
    calls = _set_temperature_calls(hass)
    assert calls, "Expected proxy to realign physical thermostat on reconnect"
    assert calls[-1]["entity_id"] == "climate.dining_room"
    assert calls[-1][ATTR_TEMPERATURE] == 73.0


@pytest.mark.asyncio
async def test_restart_while_unavailable_physical_already_available_on_startup(
    hass: HomeAssistant,
) -> None:
    """Restore virtual target from extra data even when physical thermostat is already up at 65°F."""
    hass.config.units = US_CUSTOMARY_SYSTEM

    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State("climate.thermostat_proxy", STATE_UNAVAILABLE, {}),
                ThermostatProxyExtraStoredData(
                    virtual_target_temperature=73.0,
                    selected_sensor_name="Middle Bedroom",
                    virtual_target_humidity=46,
                    last_real_target_temp=72.0,
                ).as_dict(),
            )
        ],
    )

    _set_dining_room_state(hass, temperature=65.0)
    hass.states.async_set(
        "sensor.middle_bedroom",
        "71",
        {"unit_of_measurement": UnitOfTemperature.FAHRENHEIT},
    )

    entry = _make_issue_86_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    proxy = _get_proxy_entity(hass)
    assert proxy._virtual_target_temperature == 73.0
    assert proxy.target_temperature == 73.0
    assert proxy._selected_sensor_name == "Middle Bedroom"
    assert proxy._virtual_target_humidity == 46
    assert proxy._last_real_target_temp == 65.0
    assert proxy.extra_state_attributes[ATTR_REAL_TARGET_TEMPERATURE] == 65.0


@pytest.mark.asyncio
async def test_dual_setpoint_and_dormant_targets_restored_across_unavailable_restart(
    hass: HomeAssistant, hass_storage
) -> None:
    """Persist active and dormant single/dual targets across unavailable restart."""
    hass.config.units = US_CUSTOMARY_SYSTEM

    _set_dining_room_state(hass, temperature=72.0, include_range_feature=True)
    hass.states.async_set(
        "sensor.master_bedroom",
        "70",
        {"unit_of_measurement": UnitOfTemperature.FAHRENHEIT},
    )

    entry = _make_issue_86_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    proxy = _get_proxy_entity(hass)
    # Single mode active, dual targets dormant.
    proxy._virtual_target_temperature = 73.0
    proxy._virtual_target_temperature_low = 68.0
    proxy._virtual_target_temperature_high = 76.0
    proxy._last_real_target_temp = 72.0
    proxy._last_real_target_temp_low = 67.0
    proxy._last_real_target_temp_high = 77.0

    hass.states.async_set("climate.dining_room", STATE_UNAVAILABLE)
    await hass.async_block_till_done()

    await async_mock_restore_state_shutdown_restart(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    restored = _get_proxy_entity(hass)
    assert restored._virtual_target_temperature == 73.0
    assert restored._virtual_target_temperature_low == 68.0
    assert restored._virtual_target_temperature_high == 76.0
    assert restored._last_real_target_temp == 72.0
    assert restored._last_real_target_temp_low == 67.0
    assert restored._last_real_target_temp_high == 77.0

    # Also verify dormant single target survives while in range mode.
    _set_dining_room_state(
        hass,
        HVACMode.HEAT_COOL,
        temperature=None,
        target_temp_low=67.0,
        target_temp_high=77.0,
        include_range_feature=True,
    )
    await hass.async_block_till_done()
    restored._virtual_target_temperature = 74.0
    restored._virtual_target_temperature_low = 69.0
    restored._virtual_target_temperature_high = 78.0

    hass.states.async_set("climate.dining_room", STATE_UNAVAILABLE)
    await hass.async_block_till_done()

    await async_mock_restore_state_shutdown_restart(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    restored_range = _get_proxy_entity(hass)
    assert restored_range._virtual_target_temperature == 74.0
    assert restored_range._virtual_target_temperature_low == 69.0
    assert restored_range._virtual_target_temperature_high == 78.0
    assert restored_range._last_real_target_temp_low == 67.0
    assert restored_range._last_real_target_temp_high == 77.0


@pytest.mark.asyncio
async def test_multiple_consecutive_restarts_while_unavailable(
    hass: HomeAssistant, hass_storage
) -> None:
    """Virtual target survives multiple consecutive restarts while physical thermostat is unavailable."""
    hass.config.units = US_CUSTOMARY_SYSTEM

    _set_dining_room_state(hass, temperature=65.0)
    hass.states.async_set(
        "sensor.master_bedroom",
        "70",
        {"unit_of_measurement": UnitOfTemperature.FAHRENHEIT},
    )

    entry = _make_issue_86_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    proxy = _get_proxy_entity(hass)
    await proxy.async_set_temperature(temperature=73.0)
    hass.states.async_set("climate.dining_room", STATE_UNAVAILABLE)
    await hass.async_block_till_done()

    for _ in range(2):
        await async_mock_restore_state_shutdown_restart(hass)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        restarted = _get_proxy_entity(hass)
        assert restarted._virtual_target_temperature == 73.0


@pytest.mark.asyncio
async def test_in_process_config_entry_reload_while_unavailable(
    hass: HomeAssistant,
) -> None:
    """In-process reload preserves extra data via as_dict() without JSON round-trip."""
    hass.config.units = US_CUSTOMARY_SYSTEM

    _set_dining_room_state(hass, temperature=65.0)
    hass.states.async_set(
        "sensor.middle_bedroom",
        "70",
        {"unit_of_measurement": UnitOfTemperature.FAHRENHEIT},
    )

    entry = _make_issue_86_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    proxy = _get_proxy_entity(hass)
    await proxy.async_set_preset_mode("Middle Bedroom")
    await proxy.async_set_temperature(temperature=73.0)
    await proxy.async_set_humidity(44)
    hass.states.async_set("climate.dining_room", STATE_UNAVAILABLE)
    await hass.async_block_till_done()

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    reloaded = _get_proxy_entity(hass)
    assert reloaded._virtual_target_temperature == 73.0
    assert reloaded._selected_sensor_name == "Middle Bedroom"
    assert reloaded._virtual_target_humidity == 44


@pytest.mark.asyncio
async def test_backward_compatible_restore_without_extra_data(
    hass: HomeAssistant,
) -> None:
    """Restore falls back to state attributes when no extra_data was saved (pre-fix upgrade)."""
    mock_restore_cache(
        hass,
        [
            State(
                "climate.thermostat_proxy",
                HVACMode.HEAT,
                {
                    ATTR_TEMPERATURE: 23.0,
                    ATTR_ACTIVE_SENSOR: "Middle Bedroom",
                    "humidity": 47,
                    "real_target_temperature": 22.0,
                },
            )
        ],
    )
    _set_dining_room_state(
        hass,
        current_temperature=21.0,
        temperature=19.0,
        min_temp=10.0,
        max_temp=30.0,
        target_temp_step=0.5,
        temperature_unit=UnitOfTemperature.CELSIUS,
    )
    hass.states.async_set(
        "sensor.middle_bedroom",
        "21.5",
        {"unit_of_measurement": UnitOfTemperature.CELSIUS},
    )

    entry = _make_issue_86_entry(
        **{
            CONF_MIN_TEMP: 10.0,
            CONF_MAX_TEMP: 30.0,
        }
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    proxy = _get_proxy_entity(hass)
    assert proxy._virtual_target_temperature == 23.0
    assert proxy._selected_sensor_name == "Middle Bedroom"
    assert proxy._virtual_target_humidity == 47
    assert proxy._last_real_target_temp == 19.0


@pytest.mark.asyncio
async def test_fractional_target_precision_preserved_on_restore(
    hass: HomeAssistant,
) -> None:
    """Fractional targets are preserved on restore both when physical is available and unavailable."""
    hass.config.units = US_CUSTOMARY_SYSTEM

    # Case 1: Physical thermostat is available with 0.5°F step.
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State("climate.thermostat_proxy", STATE_UNAVAILABLE, {}),
                ThermostatProxyExtraStoredData(
                    virtual_target_temperature=72.5,
                    selected_sensor_name="Master Bedroom",
                ).as_dict(),
            )
        ],
    )
    _set_dining_room_state(hass, temperature=70.0, target_temp_step=0.5)
    entry_avail = _make_issue_86_entry()
    entry_avail.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry_avail.entry_id)
    await hass.async_block_till_done()

    proxy_avail = _get_proxy_entity(hass)
    assert proxy_avail._virtual_target_temperature == 72.5

    assert await hass.config_entries.async_remove(entry_avail.entry_id)
    await hass.async_block_till_done()

    # Case 2: Physical thermostat is unavailable; preserve fractional value and clamp user bounds.
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State("climate.thermostat_proxy", STATE_UNAVAILABLE, {}),
                ThermostatProxyExtraStoredData(
                    virtual_target_temperature=72.5,
                    virtual_target_temperature_low=60.0,
                    virtual_target_temperature_high=90.0,
                    selected_sensor_name="Master Bedroom",
                ).as_dict(),
            )
        ],
    )
    hass.states.async_set("climate.dining_room", STATE_UNAVAILABLE)

    entry_unavail = _make_issue_86_entry()
    entry_unavail.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry_unavail.entry_id)
    await hass.async_block_till_done()

    proxy_unavail = _get_proxy_entity(hass)
    assert proxy_unavail._virtual_target_temperature == 72.5
    assert proxy_unavail._virtual_target_temperature_low == 65.0
    assert proxy_unavail._virtual_target_temperature_high == 85.0


@pytest.mark.asyncio
async def test_restore_handles_malformed_extra_data_and_clamps_humidity(
    hass: HomeAssistant,
) -> None:
    """Malformed extra data is ignored safely and restored humidity is clamped."""
    hass.config.units = US_CUSTOMARY_SYSTEM

    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(
                    "climate.thermostat_proxy",
                    HVACMode.HEAT,
                    {
                        ATTR_TEMPERATURE: 74.0,
                        ATTR_ACTIVE_SENSOR: "Middle Bedroom",
                    },
                ),
                {
                    "selected_sensor_name": ["unhashable"],
                    "virtual_target_temperature": True,
                    "virtual_target_temperature_low": float("inf"),
                    "virtual_target_temperature_high": float("-inf"),
                    "virtual_target_humidity": 150,
                },
            )
        ],
    )
    hass.states.async_set("climate.dining_room", STATE_UNAVAILABLE)

    entry = _make_issue_86_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    proxy = _get_proxy_entity(hass)
    assert proxy._selected_sensor_name == "Middle Bedroom"
    assert proxy._virtual_target_temperature == 74.0
    assert proxy._virtual_target_temperature_low is None
    assert proxy._virtual_target_temperature_high is None
    assert proxy._virtual_target_humidity == MAX_TARGET_HUMIDITY

    # Low-bound clamp check.
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State("climate.thermostat_proxy", STATE_UNAVAILABLE, {}),
                {"virtual_target_humidity": 5},
            )
        ],
    )
    entry_low = _make_issue_86_entry()
    entry_low.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry_low.entry_id)
    await hass.async_block_till_done()

    proxy_low = _get_proxy_entity(hass)
    assert proxy_low._virtual_target_humidity == MIN_TARGET_HUMIDITY

    # Boolean humidity is ignored and falls back to default.
    assert await hass.config_entries.async_remove(entry_low.entry_id)
    await hass.async_block_till_done()

    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State("climate.thermostat_proxy", STATE_UNAVAILABLE, {}),
                {"virtual_target_humidity": True},
            )
        ],
    )
    entry_bool = _make_issue_86_entry()
    entry_bool.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry_bool.entry_id)
    await hass.async_block_till_done()

    proxy_bool = _get_proxy_entity(hass)
    assert proxy_bool._virtual_target_humidity == DEFAULT_TARGET_HUMIDITY
