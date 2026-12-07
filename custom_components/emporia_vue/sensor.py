"""Platform for sensor integration."""

from datetime import datetime, timedelta
import logging
from typing import Any

from pyemvue.device import VueDevice, VueDeviceChannel, ChargerDevice
from pyemvue.enums import Scale

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.typing import Undefined

from .const import (
    DOMAIN,
    ENABLE_1D,
    ENABLE_1M,
    ENABLE_1MON,
    MAINS_CHANNEL_NUMS,
    MAINS_COMBINED_CHANNEL_NUM,
    MAINS_SPLIT_CHANNELS,
)
from .energy_management import (
    ENERGY_MANAGEMENT_STATES,
    attributes,
    controller,
)

_LOGGER: logging.Logger = logging.getLogger(__name__)

# See docs/design.md for why sensors don't need PARALLEL_UPDATES limiting.
PARALLEL_UPDATES = 0

# See docs/protocol.md for why solar channels are excluded from Balance.
SOLAR_CHANNEL_TYPE_GID = 13

# Native Emporia channel labels; see docs/protocol.md for the derived
# fallback these take priority over.
NATIVE_MAINS_FROM_GRID = "MainsFromGrid"
NATIVE_MAINS_TO_GRID = "MainsToGrid"


def _device_is_true_mains_panel(device: VueDevice) -> bool:
    """Return True only if this device is a genuine Mains/panel device.

    Two independent exclusions apply before the channel-shape check:

    EV chargers and Smart Plugs/outlets (`device.ev_charger` /
    `device.outlet` set, per PyEmVue's VueDevice) always report their own
    usage on the generic combined "1,2,3" channel label too, since that's
    the same aggregate label Emporia uses for a real panel's Mains CTs.
    They are never a household panel or grid connection, so Balance/Grid
    Import-Export sensors (which assume "1,2,3" means "the grid tie") are
    meaningless for them - e.g. a "Grid Import Energy" reading derived from
    an EV charger's own consumption. See docs/protocol.md.

    Otherwise, a device qualifies if it has the combined "1,2,3" channel AND
    at least one other real channel alongside it. A device reporting only a
    bare "1,2,3" with nothing else is a single-CT monitor - e.g. a dedicated
    solar production meter reporting its lone clamp reading through the
    same generic aggregate label - not a household panel/grid connection,
    and should not get Balance/Grid Import-Export sensors synthesized
    for it.
    """
    if device.ev_charger is not None or device.outlet is not None:
        return False
    channel_nums = {ch.channel_num for ch in (device.channels or [])}
    if MAINS_COMBINED_CHANNEL_NUM not in channel_nums:
        return False
    other_channels = channel_nums - {MAINS_COMBINED_CHANNEL_NUM} - MAINS_SPLIT_CHANNELS
    return len(other_channels) > 0


def _stale_mains_synthesis_unique_ids(device_gid: int) -> set[str]:
    """Unique IDs of the Balance/Grid sensors this integration used to
    synthesize for every device, including EV chargers and outlets, before
    `_device_is_true_mains_panel` was applied to this loop. Used to clean up
    the orphaned entity-registry entries left behind on existing installs.
    """
    ids = set()
    for scale in ("1MIN", "1D", "1MON"):
        ids.add(f"vue_balance_{device_gid}_{scale}")
        ids.add(f"vue_mains_import_{device_gid}_{scale}")
        ids.add(f"vue_mains_export_{device_gid}_{scale}")
    return ids


def _coordinator_has_native_mains_split(coordinator, device_gid: int) -> bool:
    """Return True if this coordinator's current data includes Emporia's
    own native MainsFromGrid/MainsToGrid channels for this device.

    Checked per-coordinator (i.e. per scale) rather than once globally,
    since Emporia may only surface these channels at some scales (e.g.
    Day/Month) and not others (e.g. Minute) for a given account.
    """
    if not coordinator or not coordinator.data:
        return False
    found = {NATIVE_MAINS_FROM_GRID: False, NATIVE_MAINS_TO_GRID: False}
    for entry in coordinator.data.values():
        if entry.get("device_gid") != device_gid:
            continue
        channel_num = entry.get("channel_num")
        if channel_num in found:
            found[channel_num] = True
    return all(found.values())


class EmporiaCloudLastUpdateSensor(CoordinatorEntity, SensorEntity):  # type: ignore
    """Timestamp of the minute coordinator's last successful Emporia fetch.

    Pairs with EmporiaCloudConnectivityBinarySensor in binary_sensor.py (same
    device); see docs/decisions.md for why the minute coordinator is used as
    the account-wide cloud-reachability signal.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "cloud_last_update"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator, entry_id: str) -> None:
        """Initialize the last-successful-update sensor."""
        super().__init__(coordinator)
        self._entry_id = entry_id

    @property
    def native_value(self) -> datetime | None:
        """Return the timestamp of the last successful fetch, if any."""
        return getattr(self.coordinator, "last_success", None)

    @property
    def available(self) -> bool:
        """Always available: this entity reports timing, not telemetry."""
        return True

    @property
    def unique_id(self) -> str:
        """Unique ID for the last-successful-update sensor."""
        return f"emporia_vue.cloud_last_update_{self._entry_id}"

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device information for the account-level cloud device."""
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self._entry_id}-cloud")},
            name="Emporia Cloud Connection",
            manufacturer="Emporia",
            entry_type=DeviceEntryType.SERVICE,
        )


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the sensor platform."""
    runtime = config_entry.runtime_data

    coordinator_1min = runtime.coordinator_1min
    coordinator_1mon = runtime.coordinator_1mon
    coordinator_day_sensor = runtime.coordinator_day_sensor
    coordinator_device_status = runtime.coordinator_device_status
    device_information: dict[int, VueDevice] = runtime.device_information

    enable_1m = config_entry.data.get(ENABLE_1M, True)
    enable_1d = config_entry.data.get(ENABLE_1D, True)
    enable_1mon = config_entry.data.get(ENABLE_1MON, True)
    solar_invert = config_entry.data.get("solar_invert", True)

    all_entities = []

    if coordinator_1min is not None:
        all_entities.append(
            EmporiaCloudLastUpdateSensor(coordinator_1min, config_entry.entry_id)
        )

    def add_scale_block(coordinator, scale_enabled: bool) -> None:
        """Create a CurrentVuePowerSensor for every real channel this coordinator has.

        Every channel is always created (so it can be manually enabled later
        without a reload), but only Mains channels are force-enabled in the
        entity registry. Every other channel's default-enabled state follows
        the user's ENABLE_1M/1D/1MON choice for this scale. Synthetic Mains
        Import/Export entries are skipped here — they're represented by
        VueMainsSplitSensor instead, added below.
        """
        if not coordinator or not coordinator.data:
            return
        for identifier in coordinator.data:
            entry = coordinator.data[identifier]
            channel_num = str(entry.get("channel_num"))
            if channel_num in MAINS_SPLIT_CHANNELS:
                continue

            is_mains = channel_num in MAINS_CHANNEL_NUMS
            all_entities.append(
                CurrentVuePowerSensor(
                    coordinator,
                    identifier,
                    force_enabled=is_mains or scale_enabled,
                    solar_invert=solar_invert,
                )
            )

    # Seed virtual channels before building entities; see docs/design.md.
    for gid, device in device_information.items():
        for coord, scale in [
            (coordinator_1min, "1MIN"),
            (coordinator_day_sensor, "1D"),
            (coordinator_1mon, "1MON")
        ]:
            if coord and coord.data is not None:
                for v_chan in ["TotalUsage", "Balance"]:
                    v_id = f"{gid}-{v_chan}-{scale}"
                    if v_id not in coord.data:
                        coord.data[v_id] = {
                            "device_gid": gid,
                            "channel_num": v_chan,
                            "scale": scale,
                            "info": device
                        }

    add_scale_block(coordinator_1min, enable_1m)
    add_scale_block(coordinator_day_sensor, enable_1d)
    add_scale_block(coordinator_1mon, enable_1mon)

    for gid, device in device_information.items():
        if not _device_is_true_mains_panel(device):
            continue
        for coordinator, scale in (
            (coordinator_1min, "1MIN"),
            (coordinator_day_sensor, "1D"),
            (coordinator_1mon, "1MON"),
        ):
            all_entities.append(VueBalanceSensor(coordinator, device, scale))
            if not _coordinator_has_native_mains_split(coordinator, gid):
                all_entities.append(
                    VueMainsSplitSensor(coordinator, device, scale, "Import")
                )
                all_entities.append(
                    VueMainsSplitSensor(coordinator, device, scale, "Export")
                )

    if coordinator_device_status and coordinator_device_status.data:
        soc_sensor = config_entry.options.get("vehicle_soc_sensor")

        for gid in coordinator_device_status.data:
            if int(gid) in device_information and device_information[int(gid)].ev_charger:
                device_obj = device_information[int(gid)]

                if soc_sensor and isinstance(soc_sensor, str) and soc_sensor.strip():
                    all_entities.append(
                        EmporiaEVChargeTimeNeededSensor(hass, config_entry, device_obj)
                    )

                all_entities.append(
                    EmporiaChargerStatusSensor(coordinator_device_status, device_obj)
                )
                all_entities.append(
                    EmporiaChargerEnergyManagementSensor(
                        coordinator_device_status, device_obj
                    )
                )

    async_add_entities(all_entities)

    active_identifiers: set[tuple[str, str]] = set()
    for entity in all_entities:
        info = entity.device_info
        if info is not None and info.identifiers is not Undefined:
            active_identifiers.update(info.identifiers)

    device_registry = dr.async_get(hass)

    for dev_entry in dr.async_entries_for_config_entry(device_registry, config_entry.entry_id):
        is_active = any(ident in active_identifiers for ident in dev_entry.identifiers)

        if is_active:
            if dev_entry.disabled_by == dr.DeviceEntryDisabler.INTEGRATION:
                device_registry.async_update_device(dev_entry.id, disabled_by=None)
        elif dev_entry.disabled_by is None:
            device_registry.async_update_device(
                dev_entry.id,
                disabled_by=dr.DeviceEntryDisabler.INTEGRATION,
            )

    # Clean up orphaned Balance/Grid entities left behind on existing
    # installs by earlier versions that synthesized them for every device,
    # including EV chargers and Smart Plugs/outlets. See
    # _device_is_true_mains_panel.
    entity_registry = er.async_get(hass)
    for gid, device in device_information.items():
        if device.ev_charger is None and device.outlet is None:
            continue
        for unique_id in _stale_mains_synthesis_unique_ids(gid):
            if entity_id := entity_registry.async_get_entity_id(
                "sensor", DOMAIN, unique_id
            ):
                entity_registry.async_remove(entity_id)


class CurrentVuePowerSensor(CoordinatorEntity, SensorEntity):  # type: ignore
    """Representation of a Vue Sensor's current power."""

    def __init__(self, coordinator, identifier, force_enabled: bool = True, solar_invert: bool = True) -> None:
        """Pass coordinator to CoordinatorEntity."""
        super().__init__(coordinator)
        self._solar_invert = solar_invert
        self._id = identifier
        self._scale: str = coordinator.data[identifier]["scale"]
        device_gid: int = coordinator.data[identifier]["device_gid"]
        channel_num: str = coordinator.data[identifier]["channel_num"]
        self._device: VueDevice = coordinator.data[identifier]["info"]

        self._attr_entity_registry_enabled_default = force_enabled

        final_channel: VueDeviceChannel | None = None
        if self._device is not None:
            for channel in self._device.channels:
                if channel.channel_num == channel_num:
                    final_channel = channel
                    break

        # Virtual channels have no real VueDeviceChannel; see docs/design.md.
        if final_channel is None and channel_num in ["TotalUsage", "Balance"]:
            final_channel = VueDeviceChannel()
            final_channel.device_gid = device_gid
            final_channel.channel_num = channel_num
            final_channel.channel_multiplier = 1.0
            final_channel.name = "Total Usage" if channel_num == "TotalUsage" else "API Balance"

        if final_channel is None:
            _LOGGER.warning(
                "No channel found for device_gid %s and channel_num %s",
                device_gid,
                channel_num,
            )
            raise RuntimeError(
                f"No channel found for device_gid {device_gid} and channel_num {channel_num}"
            )
            
        self._channel: VueDeviceChannel = final_channel
        self._iskwh = self.scale_is_energy()

        self._attr_has_entity_name = True

        if self._iskwh:
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_state_class = SensorStateClass.TOTAL
            self._attr_suggested_display_precision = 3
            self._attr_name = f"Energy {self.scale_readable()}"
        else:
            self._attr_native_unit_of_measurement = UnitOfPower.WATT
            self._attr_device_class = SensorDeviceClass.POWER
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_suggested_display_precision = 1
            self._attr_name = f"Power {self.scale_readable()}"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes of the sensor."""
        return {
            "channel_num": self._channel.channel_num,
            "channel_name": self._channel.name,
            "device_gid": self._device.device_gid,
            "scale": self._scale,
            "channel_multiplier": self._channel.channel_multiplier,
        }

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device info."""
        if self._channel.channel_num in MAINS_CHANNEL_NUMS:
            return DeviceInfo(
                identifiers={(DOMAIN, str(self._device.device_gid))},
                name=self._device.device_name or f"Emporia Vue {self._device.device_gid}",
                model=self._device.model,
                sw_version=self._device.firmware,
                manufacturer="Emporia",
            )
        device_name = self._channel.name
        if not device_name:
            if self._channel.channel_num.isdigit():
                device_name = (
                    f"{self._device.device_name} Circuit {self._channel.channel_num}"
                )
            else:
                device_name = self._device.device_name
        return DeviceInfo(
            identifiers={
                (DOMAIN, f"{self._device.device_gid}-{self._channel.channel_num}")
            },
            name=device_name,
            model=self._device.model,
            sw_version=self._device.firmware,
            manufacturer="Emporia",
        )

    @property
    def native_value(self) -> float | None:
        """Return the state of the sensor."""
        if self._id in self.coordinator.data:
            usage = self.coordinator.data[self._id].get("usage")
            if usage is not None:
                # IMPLEMENT MISSING SOLAR INVERT MATH FOR HA ENERGY DASHBOARD
                if self._solar_invert and getattr(self._channel, "channel_type_gid", None) == SOLAR_CHANNEL_TYPE_GID:
                    usage = -usage
                return self.scale_usage(usage)
        return None

    @property
    def unique_id(self) -> str:
        """Return the Unique ID for the sensor."""
        if self._scale == Scale.MINUTE.value:
            return (
                "sensor.emporia_vue.instant."
                f"{self._channel.device_gid}-{self._channel.channel_num}"
            )
        return (
            f"sensor.emporia_vue.{self._scale}."
            f"{self._channel.device_gid}-{self._channel.channel_num}"
        )

    @property
    def last_reset(self):
        """Return the time when the sensor was last reset, if any."""
        if self._iskwh and self.coordinator.data and self._id in self.coordinator.data:
            return self.coordinator.data[self._id].get("reset")
        return None

    def scale_usage(self, usage):
        """Scales the usage to the correct timescale and magnitude."""
        if self._scale == Scale.MINUTE.value:
            usage = 60 * 1000 * usage
        elif self._scale == Scale.SECOND.value:
            usage = 3600 * 1000 * usage
        elif self._scale == Scale.MINUTES_15.value:
            usage = 4 * 1000 * usage
        return usage

    def scale_is_energy(self):
        """Return True if the scale is an energy unit instead of power."""
        return self._scale not in (
            Scale.MINUTE.value,
            Scale.SECOND.value,
            Scale.MINUTES_15.value,
        )

    def scale_readable(self):
        """Return a human readable scale."""
        if self._scale == Scale.MINUTE.value:
            return "Minute Average"
        if self._scale == Scale.DAY.value:
            return "Today"
        if self._scale == Scale.MONTH.value:
            return "This Month"
        return self._scale


def _map_charger_state(
    status: str | None,
    message: str | None,
    fault_text: str | None,
    icon_name: str | None = None,
) -> tuple[str, str]:
    """Map Emporia charger status/message to a human-friendly state and IEC 61851 code.

    Car presence is derived primarily from the charger's own `icon_name`
    field (PyEmVue's `ChargerDevice.icon`, the JSON `icon` key: values seen
    are CarConnected / CarNotConnected / DeviceNotConnected), not from
    `status`/`message`. Those two conflate "car plugged in but charger
    momentarily paused" with "no car plugged in": both report status
    "Standby" and message "Please Wait" while the charger is transitioning
    (e.g. icon_label "Turning Off" or "Preparing"), which previously made a
    plugged-in car flicker to "Disconnected" every time the charger paused.
    icon_name distinguishes those two cases directly, so it takes priority.
    The message-based heuristic below is kept only as a fallback for
    payloads that don't include icon_name.
    """
    status_lower = (status or "").lower()
    message_lower = (message or "").lower()
    icon_lower = (icon_name or "").strip().lower()
    fault = (fault_text or "").strip()

    if fault or "error" in status_lower or "fault" in status_lower or "error" in message_lower or "fault" in message_lower:
        return "Error", "F"
    if status_lower == "charging":
        return "Charging", "C"

    if icon_lower == "carconnected":
        return "Connected", "B"
    if icon_lower == "carnotconnected":
        return "Disconnected", "A"
    if icon_lower in ("devicenotconnected", "offline"):
        # The charger can't report at all here, so there is no signal about
        # the car either way. Disconnected (rather than a fabricated
        # "Connected") matches the pre-fix behavior for this case and keeps
        # the sensor from claiming a car is present when the charger itself
        # is unreachable.
        return "Disconnected", "A"
    if icon_lower:
        _LOGGER.debug(
            "Unmapped charger icon_name: icon_name=%s, status=%s, message=%s",
            icon_name,
            status,
            message,
        )

    # Fallback: no icon_name in this payload, use the old message heuristic.
    if not status_lower:
        return "Disconnected", "A"
    if status_lower == "devicenotconnected":
        return "Disconnected", "A"
    if status_lower == "standby" and message_lower in ("ready", "off", "self test", "please wait"):
        return "Disconnected", "A"
    if status_lower != "standby":
        _LOGGER.debug(
            "Unmapped charger state: status=%s, message=%s", status, message
        )
    return "Connected", "B"


def _car_accepting_charge(message: str | None) -> bool:
    """Return False when the car itself is declining the offered current.

    Emporia reports message "EV is not accepting charge" (icon_label
    "Offering Charge") when the charger is ready to deliver power but the
    car has stopped drawing it, typically because it hit its own
    charge-limit or timer setting. That's a normal, expected state, not a
    fault, so it is surfaced as an attribute rather than folded into the
    state machine.
    """
    return (message or "").strip().lower() != "ev is not accepting charge"


CHARGER_STATUS_OPTIONS = ["Disconnected", "Connected", "Charging", "Error"]

#: How long a charger that reports itself offline keeps its last present
#: state. The Emporia cloud intermittently flags the charger
#: DeviceNotConnected / "Offline" for 1-7 minutes at a time while it is still
#: delivering power, which flapped the status sensor Charging <-> Disconnected.
CHARGER_OFFLINE_GRACE = timedelta(minutes=10)


def _charger_reports_offline(status: str | None, icon_name: str | None) -> bool:
    """Return True when the charger itself, not the car, is unreachable."""
    return (status or "").strip().lower() == "devicenotconnected" or (
        (icon_name or "").strip().lower() in ("devicenotconnected", "offline")
    )


def _hold_through_offline(
    mapped: tuple[str, str],
    offline: bool,
    last_present: tuple[str, str] | None,
    last_present_at: datetime | None,
    now: datetime,
    grace: timedelta = CHARGER_OFFLINE_GRACE,
) -> tuple[str, str]:
    """Keep the last Charging/Connected state through a short offline blip."""
    if (
        offline
        and last_present is not None
        and last_present_at is not None
        and now - last_present_at < grace
    ):
        return last_present
    return mapped


class EmporiaChargerStatusSensor(CoordinatorEntity, SensorEntity):  # type: ignore
    """Representation of an Emporia Charger status sensor."""

    def __init__(self, coordinator, device: VueDevice) -> None:
        """Initialize the charger status sensor."""
        super().__init__(coordinator)
        self._device = device
        self._device_gid = str(device.device_gid)
        self._attr_has_entity_name = True
        self._attr_name = "Status"
        self._attr_translation_key = "charger_status"
        self._attr_device_class = SensorDeviceClass.ENUM
        self._attr_options = CHARGER_STATUS_OPTIONS
        self._attr_icon = "mdi:ev-station"
        self._last_present: tuple[str, str] | None = None
        self._last_present_at: datetime | None = None

    def _resolve(self, data: ChargerDevice) -> tuple[str, str]:
        """Map the payload to (state, iec), holding through brief offline blips."""
        mapped = _map_charger_state(
            data.status, data.message, data.fault_text, data.icon
        )
        now = datetime.now()
        if mapped[0] in ("Charging", "Connected"):
            self._last_present, self._last_present_at = mapped, now
        return _hold_through_offline(
            mapped,
            _charger_reports_offline(data.status, data.icon),
            self._last_present,
            self._last_present_at,
            now,
        )

    @property
    def native_value(self) -> str:
        """Return the human-friendly charger status."""
        data: ChargerDevice | None = self.coordinator.data.get(self._device_gid)
        if data:
            return self._resolve(data)[0]
        return "Unknown"

    @property
    def extra_state_attributes(self) -> dict[str, str | bool | None]:
        """Return IEC code and raw Emporia values as attributes."""
        data: ChargerDevice | None = self.coordinator.data.get(self._device_gid)
        if data:
            _, iec_code = self._resolve(data)
            return {
                "iec_status": iec_code,
                "charger_offline": _charger_reports_offline(data.status, data.icon),
                "raw_status": data.status,
                "raw_message": data.message,
                "fault_text": data.fault_text,
                "icon_name": data.icon,
                "icon_label": data.icon_label,
                "car_accepting_charge": _car_accepting_charge(data.message),
            }
        return {}

    @property
    def unique_id(self) -> str:
        """Unique ID for the charger status sensor."""
        return f"emporia_vue.charger_status_{self._device_gid}"

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device information."""
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self._device_gid}-1,2,3")},
            name=self._device.device_name,
            model=self._device.model,
            sw_version=self._device.firmware,
            manufacturer="Emporia",
        )


class EmporiaChargerEnergyManagementSensor(CoordinatorEntity, SensorEntity):  # type: ignore
    """Which Emporia cloud feature currently owns the charging rate.

    Reads the `loads[]` array that `GET /customers/devices/status` returns and
    PyEmVue discards. `overridden` takes precedence over the individual feature
    flags: while an override runs, no controller is applying its own rate even
    though it stays configured.

    The override's expiry is only ever stated in the `status_text` attribute's
    prose, so that text is exposed verbatim rather than parsed — see
    docs/api-reference.md.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "energy_management"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ENERGY_MANAGEMENT_STATES
    _attr_icon = "mdi:transmission-tower"

    def __init__(self, coordinator, device: VueDevice) -> None:
        """Initialize the energy-management sensor."""
        super().__init__(coordinator)
        self._device = device
        self._device_gid = str(device.device_gid)

    @property
    def _load(self) -> dict[str, Any] | None:
        return self.coordinator.load_for(self.coordinator.data.get(self._device_gid))

    @property
    def available(self) -> bool:
        """Unavailable when Emporia reports no load-management entry at all."""
        return super().available and self._load is not None

    @property
    def native_value(self) -> str | None:
        """Return the controller that owns the rate."""
        return controller(self._load)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the detail Emporia supplies alongside the flags."""
        return attributes(self._load)

    @property
    def unique_id(self) -> str:
        """Unique ID for the energy-management sensor."""
        return f"emporia_vue.charger_energy_management_{self._device_gid}"

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device information."""
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self._device_gid}-1,2,3")},
            name=self._device.device_name,
            model=self._device.model,
            sw_version=self._device.firmware,
            manufacturer="Emporia",
        )


class VueBalanceSensor(CoordinatorEntity, SensorEntity):
    """Representation of a dynamically calculated Unmonitored Balance sensor."""

    def __init__(self, coordinator, device, scale: str) -> None:
        """Initialize the balance sensor."""
        super().__init__(coordinator)
        self._device = device
        self._scale = scale
        self._device_gid = device.device_gid

        self._solar_channel_nums = {
            ch.channel_num
            for ch in (device.channels or [])
            if ch.channel_type_gid == SOLAR_CHANNEL_TYPE_GID
        }

        self._attr_has_entity_name = True
        self._attr_unique_id = f"vue_balance_{self._device_gid}_{scale}"

        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, str(self._device_gid))},
            name=self._device.device_name or f"Emporia Vue {self._device_gid}",
            manufacturer="Emporia",
            model=self._device.model,
        )

        self._iskwh = scale not in ["1S", "1MIN"]

        if self._iskwh:
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_state_class = SensorStateClass.TOTAL
            self._attr_suggested_display_precision = 3
            self._attr_name = f"Balance Energy ({scale})"
        else:
            self._attr_native_unit_of_measurement = UnitOfPower.WATT
            self._attr_device_class = SensorDeviceClass.POWER
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_suggested_display_precision = 1
            self._attr_name = f"Balance Power ({scale})"

    @property
    def native_value(self) -> float | None:
        """Calculate the balance dynamically from the coordinator data."""
        if not self.coordinator.data:
            return None

        mains_usage = 0.0
        branch_usage = 0.0
        solar_usage = 0.0

        for identifier, data in self.coordinator.data.items():
            if data.get("device_gid") != self._device_gid or data.get("scale") != self._scale:
                continue
            channel_num = str(data.get("channel_num"))
            if channel_num in MAINS_SPLIT_CHANNELS:
                continue

            usage = data.get("usage")
            if usage is None:
                continue

            if channel_num in ("1", "2", "3", "1,2,3"):
                mains_usage += usage
            elif channel_num in self._solar_channel_nums:
                solar_usage += usage
            elif channel_num.isdigit() and int(channel_num) >= 4:
                branch_usage += usage

        balance = (mains_usage + solar_usage) - branch_usage
        return max(balance, 0.0)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes."""
        return {
            "device_gid": self._device_gid,
            "scale": self._scale,
            "description": (
                "Calculated: (Total Mains + Solar Production) minus "
                "Sum of other Monitored Branch Circuits"
            ),
        }

    @property
    def last_reset(self):
        """Return the time when the sensor was last reset, if any."""
        if not self._iskwh or not self.coordinator.data:
            return None

        for identifier, data in self.coordinator.data.items():
            if data.get("device_gid") == self._device_gid and data.get("scale") == self._scale:
                channel_num = str(data.get("channel_num"))
                if channel_num in ("1", "2", "3", "1,2,3"):
                    return data.get("reset")
        return None


class VueMainsSplitSensor(CoordinatorEntity, SensorEntity):
    """Representation of the derived Grid Import or Export sensor."""

    def __init__(self, coordinator, device: VueDevice, scale: str, direction: str) -> None:
        """Initialize the split mains sensor."""
        super().__init__(coordinator)
        self._device = device
        self._scale = scale
        self._device_gid = device.device_gid
        self._direction = direction

        channel_num = "MainsImport" if direction == "Import" else "MainsExport"
        self._id = f"{self._device_gid}-{channel_num}-{scale}"

        self._attr_has_entity_name = True
        self._attr_unique_id = f"vue_mains_{self._direction.lower()}_{self._device_gid}_{scale}"

        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, str(self._device_gid))},
            name=self._device.device_name or f"Emporia Vue {self._device_gid}",
            manufacturer="Emporia",
            model=self._device.model,
        )

        self._iskwh = scale not in ["1S", "1MIN"]

        if self._iskwh:
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_state_class = SensorStateClass.TOTAL
            self._attr_suggested_display_precision = 3
            self._attr_name = f"Grid {self._direction} Energy ({scale})"
        else:
            self._attr_native_unit_of_measurement = UnitOfPower.WATT
            self._attr_device_class = SensorDeviceClass.POWER
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_suggested_display_precision = 1
            self._attr_name = f"Grid {self._direction} Power ({scale})"

    @property
    def native_value(self) -> float | None:
        """Return the pre-computed Import/Export value for this scale."""
        entry = self.coordinator.data.get(self._id) if self.coordinator.data else None
        if not entry:
            return 0.0 if self._iskwh else None
        return entry.get("usage")

    @property
    def last_reset(self):
        """Return the time when this total was last reset, if any."""
        if not self._iskwh or not self.coordinator.data:
            return None
        entry = self.coordinator.data.get(self._id)
        return entry.get("reset") if entry else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "device_gid": self._device_gid,
            "scale": self._scale,
            "description": f"Accumulated {self._direction} from the combined Mains channel",
        }


class EmporiaEVChargeTimeNeededSensor(SensorEntity):
    """Representation of calculated EV Charge Time Needed."""

    _attr_native_unit_of_measurement = "h"
    _attr_icon = "mdi:timer-sand"
    _attr_name = "EV Charge Time Needed"
    _attr_has_entity_name = True

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry, charger_device: VueDevice) -> None:
        """Initialize the charge time sensor."""
        self.hass = hass
        self._config_entry = config_entry
        self._charger_device = charger_device
        self._device_gid = charger_device.device_gid

        self._attr_unique_id = f"emporia_vue_ev_charge_time_needed_{self._device_gid}"

        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{self._device_gid}-1,2,3")},
            name=self._charger_device.device_name or f"Emporia Vue {self._device_gid}",
            manufacturer="Emporia",
            model=self._charger_device.model,
        )

    async def async_added_to_hass(self) -> None:
        """Subscribe to vehicle battery sensor state changes."""
        await super().async_added_to_hass()

        vehicle_soc_sensor = self._config_entry.options.get("vehicle_soc_sensor")
        if vehicle_soc_sensor:
            self.async_on_remove(
                async_track_state_change_event(
                    self.hass, [vehicle_soc_sensor], self._async_on_soc_update
                )
            )

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Keep the entity in place when its entity_id is renamed.

        The only listener tracks the vehicle SoC sensor's entity_id, not this
        entity's own, so nothing needs re-keying.
        """
        super().async_entity_id_changed(old_entity_id)

    async def _async_on_soc_update(self, event) -> None:
        """Handle vehicle SoC updates."""
        self.async_write_ha_state()

    @property
    def native_value(self) -> float | None:
        """Calculate charge time needed in hours."""
        vehicle_soc_sensor = self._config_entry.options.get("vehicle_soc_sensor")
        battery_capacity = float(self._config_entry.options.get("battery_capacity_kwh", 80.0))

        if not vehicle_soc_sensor:
            return None

        soc_state = self.hass.states.get(vehicle_soc_sensor)
        if not soc_state or soc_state.state in ["unknown", "unavailable"]:
            return None

        try:
            current_soc = float(soc_state.state)
        except ValueError:
            return None

        target_soc = 100.0
        percent_needed = max(target_soc - current_soc, 0.0)
        kwh_needed = (percent_needed / 100.0) * battery_capacity

        amps_entity = f"number.emporia_vue_charger_current_{self._device_gid}"
        amps_state = self.hass.states.get(amps_entity)
        amps = float(amps_state.state) if amps_state and amps_state.state.replace('.', '', 1).isdigit() else 40.0

        charge_rate_kw = (amps * 240.0) / 1000.0

        if charge_rate_kw <= 0:
            return 0.0

        hours_needed = (kwh_needed / charge_rate_kw) * 1.1
        return round(hours_needed, 2)
