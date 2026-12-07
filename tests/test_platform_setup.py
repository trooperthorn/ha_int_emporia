"""Set up the whole integration against a mocked Emporia account.

One EV charger with a vehicle SoC sensor configured, so every platform and
the calculated EV Charge Time Needed sensor are created. Covers what core
2026.12 changes for entities and devices:

- the device clean-up in sensor.py reads `DeviceInfo` attributes, not dict
  keys (dict-style access is deprecated from core 2026.12, removal 2027.12);
- the EV Charge Time Needed sensor, which subscribes in
  `async_added_to_hass`, opts in to in-place entity_id changes (core
  2026.11; the remove-and-add fallback goes in 2027.11).
"""

from datetime import datetime
from unittest.mock import MagicMock, patch

from pyemvue.device import VueDevice, VueUsageDevice
import pytest

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.emporia_vue.const import (
    CUSTOMER_GID,
    DOMAIN,
    ENABLE_1D,
    ENABLE_1M,
    ENABLE_1MON,
)
from custom_components.emporia_vue.sensor import EmporiaEVChargeTimeNeededSensor

CHARGER_GID = 1234
SOC_SENSOR = "sensor.car_battery"
STALE_IDENTIFIER = (DOMAIN, "9999-1,2,3")
DEVICE_INFO_DEPRECATION = "which is deprecated as device infos are dataclasses"


def _charger_json() -> dict:
    return {
        "deviceGid": CHARGER_GID,
        "loadGid": 99,
        "chargerOn": True,
        "message": "Charging",
        "status": "Charging",
        "icon": "CarConnected",
        "iconLabel": "On",
        "faultText": "",
        "chargingRate": 32,
        "maxChargingRate": 40,
    }


def _charger_device() -> VueDevice:
    return VueDevice().from_json_dictionary(
        {
            "deviceGid": CHARGER_GID,
            "model": "VVDN01",
            "firmware": "test",
            "locationProperties": {
                "deviceName": "Garage charger",
                "timeZone": "UTC",
                "billingCycleStartDay": 1,
            },
            "channels": [
                {
                    "deviceGid": CHARGER_GID,
                    "name": "Main",
                    "channelNum": "1,2,3",
                    "channelMultiplier": 1.0,
                    "channelTypeGid": 1,
                }
            ],
            "evCharger": _charger_json(),
        }
    )


def _usage(gid: int, timestamp: datetime) -> dict[int, VueUsageDevice]:
    return {
        gid: VueUsageDevice(timestamp=timestamp).from_json_dictionary(
            {
                "deviceGid": gid,
                "channelUsages": [
                    {
                        "name": "Main",
                        "deviceGid": gid,
                        "channelNum": "1,2,3",
                        "usage": 0.5,
                    }
                ],
            }
        )
    }


@pytest.fixture
def mock_vue():
    """Patch PyEmVue with one EV charger account that answers every call."""
    with patch("custom_components.emporia_vue.PyEmVue") as mock_cls:
        vue = mock_cls.return_value
        vue.login.return_value = True
        vue.auth = MagicMock(tokens=None)
        vue.get_devices.return_value = [_charger_device()]
        vue.get_device_list_usage.side_effect = (
            lambda gids, instant, scale: _usage(CHARGER_GID, instant)
        )
        status = MagicMock(text="{}")
        status.json.return_value = {"evChargers": [_charger_json()], "loads": []}
        vue.auth.request.return_value = status
        yield vue


@pytest.fixture
async def setup_entry(hass: HomeAssistant, mock_vue: MagicMock) -> MockConfigEntry:
    """Set up one entry, with a stale device registered before setup."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="42",
        data={
            CONF_EMAIL: "test@example.com",
            CONF_PASSWORD: "hunter2",
            CUSTOMER_GID: "42",
            ENABLE_1M: True,
            ENABLE_1D: True,
            ENABLE_1MON: True,
        },
        options={"vehicle_soc_sensor": SOC_SENSOR, "battery_capacity_kwh": 80.0},
    )
    entry.add_to_hass(hass)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={STALE_IDENTIFIER}
    )
    hass.states.async_set(SOC_SENSOR, "50")

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry


def _charge_time_entity_id(hass: HomeAssistant) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"emporia_vue_ev_charge_time_needed_{CHARGER_GID}"
    )
    assert entity_id is not None
    return entity_id


async def test_device_cleanup_reads_device_info_attributes(
    hass: HomeAssistant, setup_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """Active devices stay enabled, stale ones are disabled, with no deprecation."""
    device_registry = dr.async_get(hass)

    charger = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{CHARGER_GID}-1,2,3"), setup_entry.entry_id
    )
    assert charger is not None
    assert charger.disabled_by is None

    stale = device_registry.async_get_device_by_identifier(
        STALE_IDENTIFIER, setup_entry.entry_id
    )
    assert stale is not None
    assert stale.disabled_by is dr.DeviceEntryDisabler.INTEGRATION

    # Setup ran in the fixture, so its records belong to the "setup" phase.
    assert not [
        record
        for record in caplog.get_records("setup")
        if DEVICE_INFO_DEPRECATION in record.getMessage()
    ]


async def test_charge_time_sensor_renamed_in_place(
    hass: HomeAssistant, setup_entry: MockConfigEntry
) -> None:
    """Renaming the entity_id keeps the entity and its SoC listener in place."""
    old_entity_id = _charge_time_entity_id(hass)
    assert hass.states.get(old_entity_id).state == "4.58"

    with patch.object(
        EmporiaEVChargeTimeNeededSensor, "async_added_to_hass", autospec=True
    ) as added:
        er.async_get(hass).async_update_entity(
            old_entity_id, new_entity_id="sensor.ev_charge_time"
        )
        await hass.async_block_till_done()

    added.assert_not_called()
    assert hass.states.get(old_entity_id) is None
    assert hass.states.get("sensor.ev_charge_time").state == "4.58"

    # The listener added on the first add still drives the renamed entity.
    hass.states.async_set(SOC_SENSOR, "75")
    await hass.async_block_till_done()
    assert hass.states.get("sensor.ev_charge_time").state == "2.29"
