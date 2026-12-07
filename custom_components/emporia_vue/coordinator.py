"""Data update coordinators for the Emporia Vue integration."""

import asyncio
import calendar
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
import logging
import ssl
from typing import Any

import botocore.exceptions
import dateutil.relativedelta
import dateutil.tz
from pyemvue import PyEmVue
from pyemvue.device import (
    ChargerDevice,
    OutletDevice,
    VueDevice,
    VueDeviceChannel,
    VueDeviceChannelUsage,
    VueUsageDevice,
)
from pyemvue.enums import Scale
import requests

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)

from .const import (
    MAINS_COMBINED_CHANNEL_NUM,
    MAINS_SPLIT_CHANNEL_EXPORT,
    MAINS_SPLIT_CHANNEL_IMPORT,
    MAINS_SPLIT_CHANNELS,
)

_LOGGER: logging.Logger = logging.getLogger(__name__)

# Bounded last-known-good (LKG) grace windows. See docs/decisions.md.
#
# The minute and device-status coordinators poll every cycle (1 minute), so
# 5 minutes tolerates up to 5 consecutive failed polls before entities go
# unavailable -- long enough to ride out a brief DNS/network blip like the
# one in the 2026-09-25 evidence, short enough that a real outage doesn't
# leave stale "Charging"/on state feeding automations for long.
#
# The day/month coordinators only call the API every 15/30 minutes
# respectively (the rest of each cycle just integrates local minute data),
# so their grace is expressed as roughly two missed API refreshes rather
# than five 1-minute polls: 30 minutes for day, 60 minutes for month.
MINUTE_LKG_GRACE = timedelta(minutes=5)
DEVICE_STATUS_LKG_GRACE = timedelta(minutes=5)
DAY_LKG_GRACE = timedelta(minutes=30)
MONTH_LKG_GRACE = timedelta(minutes=60)

# The Emporia API or Cognito could not be reached: no connection, a dropped
# connection, or no reply in time. pyemvue calls the API through requests
# and refreshes tokens through boto3, so both libraries' errors appear here.
# See docs/decisions.md.
_UNREACHABLE_ERRORS: tuple[type[BaseException], ...] = (
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
    requests.exceptions.ChunkedEncodingError,
    botocore.exceptions.ConnectionError,
    botocore.exceptions.ConnectionClosedError,
    botocore.exceptions.ReadTimeoutError,
    ConnectionError,
    TimeoutError,
)

# TLS failures, certificate verification included: the host answered, so
# these stay errors even though both libraries derive them from connection
# errors.
_TLS_ERRORS: tuple[type[BaseException], ...] = (
    requests.exceptions.SSLError,
    botocore.exceptions.SSLError,
    ssl.SSLError,
)


def is_unreachable_error(err: BaseException) -> bool:
    """Return True if err means the Emporia cloud could not be reached.

    An HTTP error status, an unparseable reply, an auth failure or a TLS
    failure means the service answered, so those return False. Only the
    direct cause is checked for TLS: requests raises its ConnectionError
    while handling the underlying error, without `from`.
    """
    cause = err.__cause__ if err.__cause__ is not None else err.__context__
    if isinstance(err, _TLS_ERRORS) or isinstance(cause, _TLS_ERRORS):
        return False
    return isinstance(err, _UNREACHABLE_ERRORS)


def wrap_update_error(err: BaseException) -> UpdateFailed:
    """Wrap an API error for the coordinator, unreachable or not."""
    failure = UpdateFailedUnreachable if is_unreachable_error(err) else UpdateFailed
    return failure(
        f"Error communicating with Emporia API: {err}",
        retry_after=retry_after_seconds(err),
    )


@dataclass
class VueRuntimeData:
    """Mutable, config-entry-scoped state for one Emporia Vue account.

    Held on ConfigEntry.runtime_data (never module-level globals or
    hass.data): module globals would leak/collide if this domain ever
    supported more than one config entry, and hass.data duplicates what
    runtime_data already exists for.
    """

    vue: PyEmVue
    device_gids: list[str] = field(default_factory=list)
    device_information: dict[int, VueDevice] = field(default_factory=dict)
    last_minute_data: dict[str, Any] = field(default_factory=dict)
    last_day_data: dict[str, Any] = field(default_factory=dict)
    last_day_update: datetime | None = None
    last_month_data: dict[str, Any] = field(default_factory=dict)
    last_month_update: datetime | None = None
    last_day_integrated_at: datetime | None = None
    last_month_integrated_at: datetime | None = None
    invert_solar: bool = True

    coordinator_1min: "VueMinuteCoordinator | None" = None
    coordinator_1mon: "VueMonthCoordinator | None" = None
    coordinator_day_sensor: "VueDayCoordinator | None" = None
    coordinator_device_status: "VueDeviceStatusCoordinator | None" = None

    async def update_sensors(self, scales: list[str]) -> dict:
        """Fetch data from API endpoint."""
        try:
            data: dict = {}
            loop: asyncio.AbstractEventLoop = asyncio.get_event_loop()
            for scale in scales:
                utcnow: datetime = datetime.now(UTC)
                usage_dict: dict[int, VueUsageDevice] = await loop.run_in_executor(
                    None, self.vue.get_device_list_usage, self.device_gids, utcnow, scale
                )
                if not usage_dict:
                    _LOGGER.warning(
                        "No channels found during update for scale %s. Retrying", scale
                    )
                    usage_dict = await loop.run_in_executor(
                        None,
                        self.vue.get_device_list_usage,
                        self.device_gids,
                        utcnow,
                        scale,
                    )
                if usage_dict:
                    flattened, data_time = flatten_usage_data(usage_dict, scale)
                    await self.parse_flattened_usage_data(
                        flattened,
                        scale,
                        data,
                        utcnow,
                        data_time,
                    )
                else:
                    raise UpdateFailed(f"No channels found during update for scale {scale}")

            return data
        except Exception as err:
            # Not logged at ERROR/WARNING here: the caller either serves
            # bounded last-known-good data (and logs once itself)
            # or lets this propagate, in which case DataUpdateCoordinator
            # logs it once on the success->failure transition. Logging here
            # too would repeat on every failed cycle. See docs/decisions.md.
            _LOGGER.debug("Error communicating with Emporia API: %s", err, exc_info=True)
            raise wrap_update_error(err) from err

    async def parse_flattened_usage_data(
        self,
        flattened_data: dict[str, VueDeviceChannelUsage],
        scale: str,
        data: dict[str, Any],
        requested_time: datetime,
        data_time: datetime,
    ) -> None:
        """Loop through the device list and find the corresponding update data."""
        unused_data: dict[str, VueDeviceChannelUsage] = flattened_data.copy()
        for gid, info in self.device_information.items():
            local_time: datetime = await change_time_to_local(data_time, info.time_zone)
            requested_time_local: datetime = await change_time_to_local(
                requested_time, info.time_zone
            )
            if abs((local_time - requested_time_local).total_seconds()) > 30:
                _LOGGER.warning(
                    "More than 30 seconds have passed between the requested datetime"
                    " and the returned datetime. Requested: %s Returned: %s",
                    requested_time,
                    data_time,
                )
            for info_channel in info.channels:
                identifier: str = make_channel_id(info_channel, scale)
                channel_num = info_channel.channel_num
                channel: VueDeviceChannelUsage | None = flattened_data.get(identifier)
                if not channel:
                    _LOGGER.info(
                        "Could not find usage info for device %s channel %s",
                        gid,
                        channel_num,
                    )
                unused_data.pop(identifier, None)
                reset_datetime: datetime | None = None

                if scale in [Scale.DAY.value, Scale.MONTH.value]:
                    reset_datetime = determine_reset_datetime(
                        local_time,
                        info.billing_cycle_start_day,
                        scale == Scale.MONTH.value,
                    )

                fixed_usage: float = channel.usage if channel else 0.0
                if fixed_usage is None:
                    fixed_usage = self.handle_none_usage(scale, identifier)
                    _LOGGER.info(
                        "Got None usage for device %s channel %s scale %s and timestamp %s. "
                        "Instead using a value of %s",
                        gid,
                        channel_num,
                        scale,
                        local_time.isoformat(),
                        fixed_usage,
                    )

                bidirectional = "bidirectional" in info_channel.type.lower()
                if not bidirectional:
                    bidirectional = merged_channel_is_bidirectional(
                        info_channel, info.channels
                    )
                is_solar = info_channel.channel_type_gid == 13
                fixed_usage = fix_usage_sign(
                    channel_num, fixed_usage, bidirectional, is_solar, self.invert_solar
                )

                data[identifier] = {
                    "device_gid": gid,
                    "channel_num": channel_num,
                    "usage": fixed_usage,
                    "scale": scale,
                    "info": info,
                    "reset": reset_datetime,
                    "timestamp": local_time,
                }
        if unused_data:
            _LOGGER.info(
                "Unused data found during update. Unused data: %s",
                str(unused_data),
            )
            channels_were_added = False
            for channel in unused_data.values():
                channels_were_added |= await self.handle_special_channels_for_device(channel)
            if channels_were_added:
                _LOGGER.info("Rerunning update due to added channels")
                await self.parse_flattened_usage_data(
                    flattened_data, scale, data, requested_time, data_time
                )

    async def handle_special_channels_for_device(self, channel: VueDeviceChannel) -> bool:
        """Handle the special channels for a device, if they exist."""
        if channel.device_gid in self.device_information:
            device_info: VueDevice = self.device_information[channel.device_gid]
            found = False
            channel_123: VueDeviceChannel | None = None
            for device_channel in device_info.channels:
                if device_channel.channel_num == channel.channel_num:
                    found = True
                    break
                if device_channel.channel_num == "1,2,3":
                    channel_123 = device_channel
            if not found:
                _LOGGER.info(
                    "Adding channel for channel %s-%s",
                    channel.device_gid,
                    channel.channel_num,
                )
                multiplier = 1.0
                type_gid = 1
                if channel_123:
                    multiplier = channel_123.channel_multiplier
                    type_gid = channel_123.channel_type_gid

                device_info.channels.append(
                    VueDeviceChannel(
                        gid=channel.device_gid,
                        name=channel.name,
                        channelNum=channel.channel_num,
                        channelMultiplier=multiplier,
                        channelTypeGid=type_gid,
                    )
                )

                return True
        return False

    def handle_none_usage(self, scale: str, identifier: str):
        """Handle the case of the usage being None by using the previous value or zero."""
        if (
            scale is Scale.MINUTE.value
            and identifier in self.last_minute_data
            and "usage" in self.last_minute_data[identifier]
        ):
            return self.last_minute_data[identifier]["usage"]
        if (
            scale is Scale.DAY.value
            and identifier in self.last_day_data
            and "usage" in self.last_day_data[identifier]
        ):
            return self.last_day_data[identifier]["usage"]
        return 0

    async def check_for_midnight(
        self, timestamp: datetime, device_gid: int, day_id: str, data_dict: dict[str, Any]
    ) -> None:
        """If midnight has recently passed, reset data_dict[day_id]'s usage to zero.

        data_dict is passed explicitly so this works for last_day_data as well
        as the derived Mains Import/Export accumulation.
        """
        if device_gid in self.device_information:
            device_info: VueDevice = self.device_information[device_gid]
            local_time: datetime = await change_time_to_local(
                timestamp, device_info.time_zone
            )
            local_midnight: datetime = local_time.replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            last_reset = data_dict[day_id]["reset"]
            if last_reset is None or local_midnight > last_reset:
                _LOGGER.info(
                    "Midnight happened recently for id %s! Timestamp is %s, midnight is %s, "
                    "previous reset was %s",
                    day_id,
                    local_time,
                    local_midnight,
                    last_reset,
                )
                data_dict[day_id]["usage"] = 0
                data_dict[day_id]["reset"] = local_midnight

    async def check_for_new_month(
        self, timestamp: datetime, device_gid: int, month_id: str, data_dict: dict[str, Any]
    ) -> None:
        """If a new billing cycle has started, reset data_dict[month_id]'s usage to zero."""
        if device_gid in self.device_information:
            device_info: VueDevice = self.device_information[device_gid]
            local_time: datetime = await change_time_to_local(
                timestamp, device_info.time_zone
            )
            current_reset: datetime = determine_reset_datetime(
                local_time,
                device_info.billing_cycle_start_day,
                True,
            )
            last_reset = data_dict[month_id]["reset"]
            if last_reset is None or current_reset > last_reset:
                _LOGGER.info(
                    "New billing cycle started for id %s! Timestamp is %s, "
                    "current reset is %s, previous reset was %s",
                    month_id,
                    local_time,
                    current_reset,
                    last_reset,
                )
                data_dict[month_id]["usage"] = 0
                data_dict[month_id]["reset"] = current_reset

    async def integrate_mains_split(
        self,
        device_gid: str,
        minute_entry: dict[str, Any],
        target: dict[str, Any],
        is_month: bool,
    ) -> None:
        """Accumulate one minute's combined-mains usage into Import/Export totals in `target`."""
        usage = minute_entry.get("usage")
        if usage is None:
            return

        scale = Scale.MONTH.value if is_month else Scale.DAY.value
        import_id = f"{device_gid}-{MAINS_SPLIT_CHANNEL_IMPORT}-{scale}"
        export_id = f"{device_gid}-{MAINS_SPLIT_CHANNEL_EXPORT}-{scale}"
        timestamp: datetime = minute_entry["timestamp"]

        for key, channel_num in (
            (import_id, MAINS_SPLIT_CHANNEL_IMPORT),
            (export_id, MAINS_SPLIT_CHANNEL_EXPORT),
        ):
            if key not in target or not target[key]:
                target[key] = {
                    "device_gid": int(device_gid),
                    "channel_num": channel_num,
                    "usage": 0.0,
                    "scale": scale,
                    "info": self.device_information.get(int(device_gid)),
                    "reset": None,
                    "timestamp": timestamp,
                }

        if is_month:
            await self.check_for_new_month(timestamp, int(device_gid), import_id, target)
            await self.check_for_new_month(timestamp, int(device_gid), export_id, target)
        else:
            await self.check_for_midnight(timestamp, int(device_gid), import_id, target)
            await self.check_for_midnight(timestamp, int(device_gid), export_id, target)

        target[import_id]["timestamp"] = timestamp
        target[export_id]["timestamp"] = timestamp

        if usage > 0:
            target[import_id]["usage"] += usage
        elif usage < 0:
            target[export_id]["usage"] += abs(usage)


def flatten_usage_data(
    usage_devices: dict[int, VueUsageDevice],
    scale: str,
) -> tuple[dict[str, VueDeviceChannelUsage], datetime]:
    """Flattens the raw usage data into a dictionary of channel ids and usage info."""
    flattened: dict[str, VueDeviceChannelUsage] = {}
    data_time: datetime = datetime.now(UTC)
    for usage in usage_devices.values():
        data_time = usage.timestamp or data_time
        if usage.channels:
            for channel in usage.channels.values():
                identifier: str = make_channel_id(channel, scale)
                flattened[identifier] = channel
                if channel.nested_devices:
                    nested_flattened, _ = flatten_usage_data(
                        channel.nested_devices, scale
                    )
                    flattened.update(nested_flattened)
    return (flattened, data_time)


def make_channel_id(channel: VueDeviceChannel, scale: str) -> str:
    """Format the channel id for a channel and scale."""
    return f"{channel.device_gid}-{channel.channel_num}-{scale}"


def fix_usage_sign(
    channel_num: str,
    usage: float,
    bidirectional: bool,
    is_solar: bool,
    invert_solar: bool,
) -> float:
    """If the channel is not '1,2,3' or 'Balance' we need it to be positive.

    (see https://github.com/magico13/ha-emporia-vue/issues/57)
    """
    if is_solar:
        if usage and invert_solar:
            return -1 * usage
        return usage

    if usage and not bidirectional and channel_num not in ["1,2,3", "Balance"]:
        return abs(usage)
    return usage


def merged_channel_is_bidirectional(
    channel: VueDeviceChannel, channels: Iterable[VueDeviceChannel]
) -> bool:
    """Return True for a 'Merged' parent whose direct children are all bidirectional.

    A Merged channel's own `type` never contains "bidirectional", even when
    every channel feeding it does (e.g. all direct children are
    `FiftyAmpBidirectional`), so without this check the combined value gets
    abs()'d in fix_usage_sign and any exported/generated power is discarded.

    Ported from upstream magico13/ha-emporia-vue PR #451, adapted to this
    fork's per-device `VueDevice.channels` list instead of a flat channel dict.
    """
    if channel.type.lower() != "merged":
        return False
    children = [
        candidate
        for candidate in channels
        if candidate.parent_channel_num == channel.channel_num
    ]
    return bool(children) and all(
        "bidirectional" in child.type.lower() for child in children
    )


def retry_after_seconds(err: BaseException) -> float | None:
    """Return a Retry-After-derived backoff (seconds) for a 429/5xx response.

    Returns the response's `Retry-After` header value when present (assumed
    to be a plain number of seconds; Emporia has never been observed to send
    an HTTP-date value, so that form isn't parsed). Falls back to a flat 30
    seconds for a 429/5xx with no header. Returns None for anything else
    (timeouts, connection errors, 4xx other than 429) so the coordinator's
    normal update_interval applies instead.
    """
    response = getattr(err, "response", None)
    status_code = getattr(response, "status_code", None)
    if status_code is None or (status_code != 429 and status_code < 500):
        return None
    headers = getattr(response, "headers", None) or {}
    retry_after_header = headers.get("Retry-After")
    if retry_after_header:
        try:
            return float(retry_after_header)
        except ValueError:
            pass
    return 30.0


def should_serve_last_known_good(
    degraded_since: datetime | None, now: datetime, grace: timedelta
) -> bool:
    """Return True while a fetch failure should still be served from LKG data.

    `degraded_since` is None on the first failure (there's nothing to
    compare against yet), so the first failure is always tolerated.
    Subsequent failures are tolerated only while `grace`, measured from that
    first failure, hasn't elapsed yet.
    """
    if degraded_since is None:
        return True
    return (now - degraded_since) < grace


async def change_time_to_local(time: datetime, tz_string: str) -> datetime:
    """Change the datetime to the provided timezone, if not already."""
    loop: asyncio.AbstractEventLoop = asyncio.get_event_loop()
    tz_info: tzinfo | None = await loop.run_in_executor(
        None, dateutil.tz.gettz, tz_string
    )
    if not time.tzinfo or time.tzinfo.utcoffset(time) is None:
        time = time.replace(tzinfo=UTC)
    return time.astimezone(tz_info)


def determine_reset_datetime(
    local_time: datetime, monthly_cycle_start: int, is_month: bool
) -> datetime:
    """Determine the last reset datetime (aware) based on the passed time and cycle start date."""
    reset_datetime: datetime = local_time.replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    if is_month:
        last_day_this_month = calendar.monthrange(
            reset_datetime.year, reset_datetime.month
        )[1]
        target_day_this_month = min(monthly_cycle_start, last_day_this_month)
        candidate_this_month = reset_datetime.replace(day=target_day_this_month)

        if local_time >= candidate_this_month:
            reset_datetime = candidate_this_month
        else:
            previous_month = reset_datetime - dateutil.relativedelta.relativedelta(
                months=1
            )
            last_day_previous_month = calendar.monthrange(
                previous_month.year, previous_month.month
            )[1]
            target_day_previous_month = min(
                monthly_cycle_start, last_day_previous_month
            )
            reset_datetime = previous_month.replace(day=target_day_previous_month)
    return reset_datetime


def apply_api_update_debounce(
    updated_data: dict[str, Any],
    existing_data: dict[str, Any],
    scale_name: str,
) -> None:
    """Prevent API reset lag from inflating totals shortly after local reset time."""
    if not updated_data or not existing_data:
        return

    for identifier, updated in updated_data.items():
        if identifier not in existing_data or not updated:
            continue

        existing = existing_data[identifier]
        if not existing:
            continue

        updated_usage = updated.get("usage")
        existing_usage = existing.get("usage")
        reset_datetime = updated.get("reset")
        timestamp = updated.get("timestamp")

        if (
            updated_usage is None
            or existing_usage is None
            or reset_datetime is None
            or timestamp is None
        ):
            continue

        if is_in_reset_debounce_window(
            timestamp,
            reset_datetime,
            scale_name,
        ):
            bounded_usage = min(updated_usage, existing_usage)
            if bounded_usage != updated_usage:
                _LOGGER.info(
                    "Debouncing %s API reset lag for %s: keeping %.6f instead of %.6f",
                    scale_name,
                    identifier,
                    bounded_usage,
                    updated_usage,
                )
                updated["usage"] = bounded_usage


def is_in_reset_debounce_window(
    local_time: datetime,
    reset_datetime: datetime,
    scale_name: str,
    debounce_minutes: int = 30,
) -> bool:
    """Return true when local_time is in the reset debounce window for the scale."""
    if scale_name == "month" and local_time.date() != reset_datetime.date():
        return False

    elapsed = local_time - reset_datetime
    return timedelta(0) <= elapsed < timedelta(minutes=debounce_minutes)


# Derivation logic and the native-channel fallback are documented in
# docs/protocol.md.
def add_minute_mains_split(data: dict[str, Any]) -> None:
    """Add synthetic Import/Export power entries derived from the combined mains channel.

    Mutates `data` in place. Safe to call unconditionally; only affects
    devices that have a "1,2,3" combined mains channel entry.
    """
    for identifier in list(data.keys()):
        parts = identifier.split("-")
        if len(parts) != 3:
            continue
        device_gid, channel_num, scale = parts
        if channel_num != MAINS_COMBINED_CHANNEL_NUM:
            continue
        entry = data[identifier]
        usage = entry.get("usage")
        if usage is None:
            continue
        import_usage = usage if usage > 0 else 0.0
        export_usage = abs(usage) if usage < 0 else 0.0
        data[f"{device_gid}-{MAINS_SPLIT_CHANNEL_IMPORT}-{scale}"] = {
            **entry,
            "channel_num": MAINS_SPLIT_CHANNEL_IMPORT,
            "usage": import_usage,
        }
        data[f"{device_gid}-{MAINS_SPLIT_CHANNEL_EXPORT}-{scale}"] = {
            **entry,
            "channel_num": MAINS_SPLIT_CHANNEL_EXPORT,
            "usage": export_usage,
        }


def carry_forward_mains_split(old_data: dict[str, Any], new_data: dict[str, Any]) -> None:
    """Copy derived Mains Import/Export entries from old_data into new_data.

    Called after a full API refresh, since the API response never contains
    these synthetic entries and would otherwise wipe out the running totals.
    """
    if not old_data:
        return
    for key, value in old_data.items():
        parts = key.split("-")
        if len(parts) != 3:
            continue
        if parts[1] in MAINS_SPLIT_CHANNELS and key not in new_data:
            new_data[key] = value


def get_sample_timestamp(data: dict[str, Any]) -> datetime | None:
    """Return the timestamp shared by a batch of channel usage entries."""
    for entry in data.values():
        if entry and entry.get("timestamp"):
            return entry["timestamp"]
    return None


def is_newer_sample(candidate: datetime | None, previous: datetime | None) -> bool:
    """Return True if candidate is a genuinely newer sample than previous.

    Used to skip re-integrating a minute-data batch that hasn't advanced,
    which would otherwise double-count usage when a transient update
    failure causes the same last-known-good sample to be seen again.
    """
    if candidate is None:
        return False
    if previous is None:
        return True
    return candidate > previous


class BoundedLastKnownGoodMixin:
    """Time-bounded last-known-good (LKG) fallback for a DataUpdateCoordinator.

    On a fetch failure, serves the previous successful `self.data` instead of
    raising -- but only for `lkg_grace` from the *first* failure in a run.
    Once that grace window elapses, the triggering `UpdateFailed` is
    (re)raised so entities go unavailable rather than silently showing
    indefinitely stale values (e.g. a "Charging" switch state hours after the
    cloud connection dropped). See docs/decisions.md.

    This preserves the bd361f6 behaviour of tolerating brief blips (and the
    `is_newer_sample` double-count guard in the day/month coordinators is
    untouched by this mixin), while bounding how long "brief" is allowed to
    mean "indefinitely".

    Only the initial transition into the degraded window is logged: at INFO
    when the Emporia cloud could not be reached (`UpdateFailedUnreachable`),
    at WARNING otherwise. DataUpdateCoordinator itself already logs once when
    an eventual raised UpdateFailed flips `last_update_success` to False (at
    INFO for `UpdateFailedUnreachable`, at ERROR otherwise), and once more
    (at INFO) on recovery -- see
    homeassistant.helpers.update_coordinator._async_refresh -- so no
    additional per-cycle logging is added here.
    """

    lkg_grace: timedelta

    def _init_lkg_state(self) -> None:
        """Reset LKG bookkeeping; call once from __init__."""
        self._degraded_since: datetime | None = None
        self.last_success: datetime | None = None

    def _mark_lkg_success(self) -> None:
        """Record a successful fetch, clearing any degraded-window state."""
        self._degraded_since = None
        self.last_success = datetime.now(UTC)

    def _serve_lkg_or_raise(self, err: UpdateFailed) -> dict[str, Any]:
        """Serve `self.data` while within grace, else (re)raise `err`."""
        now = datetime.now(UTC)
        if self.data and should_serve_last_known_good(
            self._degraded_since, now, self.lkg_grace
        ):
            if self._degraded_since is None:
                self._degraded_since = now
                _LOGGER.log(
                    logging.INFO
                    if isinstance(err, UpdateFailedUnreachable)
                    else logging.WARNING,
                    "%s update failed; serving last-known-good data for up to"
                    " %s: %s",
                    self.name,
                    self.lkg_grace,
                    err,
                )
            return self.data
        raise err


class VueMinuteCoordinator(BoundedLastKnownGoodMixin, DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator for 1-minute power data."""

    lkg_grace = MINUTE_LKG_GRACE

    def __init__(self, hass: HomeAssistant, runtime: VueRuntimeData) -> None:
        """Initialize the minute coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name="sensor",
            update_interval=timedelta(minutes=1),
        )
        self.runtime = runtime
        self._init_lkg_state()

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from API endpoint at a 1 minute interval.

        This is the place to pre-process the data to lookup tables so
        entities can quickly look up their data.
        """
        try:
            data: dict = await self.runtime.update_sensors([Scale.MINUTE.value])
        except UpdateFailed as err:
            return self._serve_lkg_or_raise(err)
        self._mark_lkg_success()
        if data:
            add_minute_mains_split(data)
            self.runtime.last_minute_data = data
        return data


class VueDayCoordinator(BoundedLastKnownGoodMixin, DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator for daily energy data."""

    lkg_grace = DAY_LKG_GRACE

    def __init__(self, hass: HomeAssistant, runtime: VueRuntimeData) -> None:
        """Initialize the day coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name="sensor",
            update_interval=timedelta(minutes=1),
        )
        self.runtime = runtime
        self._init_lkg_state()

    async def _async_update_data(self) -> dict[str, Any]:
        """Refresh day totals from the API every 15 minutes, integrating minute data between."""
        runtime = self.runtime
        now: datetime = datetime.now(UTC)
        if not runtime.last_day_update or (now - runtime.last_day_update) > timedelta(
            minutes=15
        ):
            _LOGGER.info("Updating day sensors")
            runtime.last_day_update = now
            try:
                updated_day_data = await runtime.update_sensors([Scale.DAY.value])
            except UpdateFailed as err:
                return self._serve_lkg_or_raise(err)
            self._mark_lkg_success()
            apply_api_update_debounce(updated_day_data, runtime.last_day_data, "day")
            # Preserve locally-accumulated Import/Export totals across the
            # API refresh; Emporia's API doesn't provide these directly.
            carry_forward_mains_split(runtime.last_day_data, updated_day_data)
            runtime.last_day_data = updated_day_data
        elif runtime.last_minute_data and is_newer_sample(
            get_sample_timestamp(runtime.last_minute_data), runtime.last_day_integrated_at
        ):
            _LOGGER.info("Integrating minute data into day sensors")
            for identifier, data in runtime.last_minute_data.items():
                device_gid, channel_gid, _ = identifier.split("-")
                if channel_gid in MAINS_SPLIT_CHANNELS:
                    # Handled below via integrate_mains_split, sourced
                    # from the combined mains channel directly.
                    continue
                day_id: str = f"{device_gid}-{channel_gid}-{Scale.DAY.value}"
                if (
                    data
                    and runtime.last_day_data
                    and day_id in runtime.last_day_data
                    and runtime.last_day_data[day_id]
                    and "usage" in runtime.last_day_data[day_id]
                    and runtime.last_day_data[day_id]["usage"] is not None
                ):
                    timestamp: datetime | None = data.get("timestamp")
                    if timestamp is None:
                        _LOGGER.warning(
                            "Skipping minute data for %s: missing timestamp"
                            " (device may have returned an empty API response)",
                            day_id,
                        )
                    else:
                        await runtime.check_for_midnight(
                            timestamp, int(device_gid), day_id, runtime.last_day_data
                        )
                        runtime.last_day_data[day_id]["usage"] += data["usage"]

                if channel_gid == MAINS_COMBINED_CHANNEL_NUM:
                    await runtime.integrate_mains_split(
                        device_gid, data, runtime.last_day_data, is_month=False
                    )
            runtime.last_day_integrated_at = get_sample_timestamp(runtime.last_minute_data)
        else:
            _LOGGER.debug(
                "Skipping day integration: no newer minute sample since %s",
                runtime.last_day_integrated_at,
            )
        return runtime.last_day_data


class VueMonthCoordinator(BoundedLastKnownGoodMixin, DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator for monthly (billing cycle) energy data."""

    lkg_grace = MONTH_LKG_GRACE

    def __init__(self, hass: HomeAssistant, runtime: VueRuntimeData) -> None:
        """Initialize the month coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name="sensor",
            update_interval=timedelta(minutes=1),
        )
        self.runtime = runtime
        self._init_lkg_state()

    async def _async_update_data(self) -> dict[str, Any]:
        """Refresh month totals from the API every 30 minutes, integrating minute data between."""
        runtime = self.runtime
        now: datetime = datetime.now(UTC)
        if not runtime.last_month_update or (
            now - runtime.last_month_update
        ) > timedelta(minutes=30):
            _LOGGER.info("Updating month sensors")
            runtime.last_month_update = now
            try:
                updated_month_data = await runtime.update_sensors([Scale.MONTH.value])
            except UpdateFailed as err:
                return self._serve_lkg_or_raise(err)
            self._mark_lkg_success()
            apply_api_update_debounce(
                updated_month_data,
                runtime.last_month_data,
                "month",
            )
            carry_forward_mains_split(runtime.last_month_data, updated_month_data)
            runtime.last_month_data = updated_month_data
        elif runtime.last_minute_data and is_newer_sample(
            get_sample_timestamp(runtime.last_minute_data), runtime.last_month_integrated_at
        ):
            _LOGGER.info("Integrating minute data into month sensors")
            for identifier, data in runtime.last_minute_data.items():
                device_gid, channel_gid, _ = identifier.split("-")
                if channel_gid in MAINS_SPLIT_CHANNELS:
                    continue
                month_id: str = f"{device_gid}-{channel_gid}-{Scale.MONTH.value}"
                if (
                    data
                    and runtime.last_month_data
                    and month_id in runtime.last_month_data
                    and runtime.last_month_data[month_id]
                    and "usage" in runtime.last_month_data[month_id]
                    and runtime.last_month_data[month_id]["usage"] is not None
                ):
                    timestamp: datetime | None = data.get("timestamp")
                    if timestamp is None:
                        _LOGGER.warning(
                            "Skipping minute data for %s: missing timestamp"
                            " (device may have returned an empty API response)",
                            month_id,
                        )
                    else:
                        await runtime.check_for_new_month(
                            timestamp, int(device_gid), month_id, runtime.last_month_data
                        )
                        runtime.last_month_data[month_id]["usage"] += data["usage"]

                if channel_gid == MAINS_COMBINED_CHANNEL_NUM:
                    await runtime.integrate_mains_split(
                        device_gid, data, runtime.last_month_data, is_month=True
                    )
            runtime.last_month_integrated_at = get_sample_timestamp(runtime.last_minute_data)
        else:
            _LOGGER.debug(
                "Skipping month integration: no newer minute sample since %s",
                runtime.last_month_integrated_at,
            )
        return runtime.last_month_data


class VueDeviceStatusCoordinator(
    BoundedLastKnownGoodMixin, DataUpdateCoordinator[dict[str, Any]]
):
    """Coordinator for outlet/EV charger device status.

    Issues the raw request rather than calling `PyEmVue.get_devices_status()`,
    because that helper parses `outlets`, `evChargers` and `devicesConnected`
    out of the response and discards the `loads` array. `loads` is the only
    place Emporia reports which energy-management feature currently owns a
    load's charging rate, and whether a manual override is suppressing it.
    See docs/api-reference.md.

    The request count is unchanged: this is the same single endpoint the
    helper would have called.
    """

    #: Latest `loads[]` entries, keyed by loadGid. Replaced only on a
    #: successful fetch, so it survives the last-known-good path below.
    loads: dict[int, dict[str, Any]]

    lkg_grace = DEVICE_STATUS_LKG_GRACE

    def __init__(self, hass: HomeAssistant, vue: PyEmVue) -> None:
        """Initialize the device status coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name="device_status",
            update_interval=timedelta(minutes=1),
        )
        self.vue = vue
        self.loads = {}
        self._init_lkg_state()

    def _fetch_status(self) -> dict[str, Any]:
        """Blocking: GET the device-status endpoint and return the raw body."""
        response = self.vue.auth.request("get", "customers/devices/status")
        response.raise_for_status()
        return response.json() if response.text else {}

    def load_for(self, charger: ChargerDevice | None) -> dict[str, Any] | None:
        """Return the `loads[]` entry belonging to a charger, if reported."""
        load_gid = getattr(charger, "load_gid", None)
        if not load_gid:
            return None
        return self.loads.get(int(load_gid))

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch device status (outlets, chargers and load management)."""
        try:
            data: dict[str, Any] = {}

            raw = await self.hass.async_add_executor_job(self._fetch_status)

            for raw_outlet in raw.get("outlets") or []:
                outlet = OutletDevice().from_json_dictionary(raw_outlet)
                data[str(outlet.device_gid)] = outlet
            for raw_charger in raw.get("evChargers") or []:
                charger = ChargerDevice().from_json_dictionary(raw_charger)
                data[str(charger.device_gid)] = charger

            self.loads = {
                int(entry["loadGid"]): entry
                for entry in raw.get("loads") or []
                if entry.get("loadGid") is not None
            }
        except Exception as err:
            # See the comment in VueRuntimeData.update_sensors: not logged
            # here to avoid repeating on every failed cycle.
            _LOGGER.debug("Error communicating with Emporia API: %s", err, exc_info=True)
            wrapped = err if isinstance(err, UpdateFailed) else wrap_update_error(err)
            wrapped.__cause__ = err
            return self._serve_lkg_or_raise(wrapped)
        self._mark_lkg_success()
        return data
