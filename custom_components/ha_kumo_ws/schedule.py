"""Schedules, holds and the filter reminder, which only Kumo Cloud can read and write."""

import asyncio
import contextlib
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import _command_error
from .pykumo2.domain.schedule import (
    LAPSE_GRACE,
    ScheduleInfo,
    apply_hold_update,
    decode_zone_schedule,
)
from .pykumo2.domain.state import StatePatch
from .pykumo2.errors import AuthenticationError, CloudError, KumoError, RateLimitedError
from .pykumo2.transport import TransportKind
from .pykumo2.util.coerce import as_str, dig

if TYPE_CHECKING:
    from .hub import KumoHub

_LOGGER = logging.getLogger(__name__)

# Resuming with no hold opens one only to end it. It is short so that if the end never
# arrives (cloud error, restart), it lapses by itself and the schedule takes over.
TEMP_HOLD = timedelta(minutes=5)
# Waits before each read-back. Holds made or ended over the API show at once, but the
# adapter's copy of the end time was seen to lag about 13 s; give up after about 22 s.
CONFIRM_DELAYS = (0.0, 3.0, 7.0, 12.0)
# The cloud rounds a hold's end time to the minute.
END_TOLERANCE = timedelta(seconds=90)


def _error(key: str, **placeholders: str) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN, translation_key=key, translation_placeholders=placeholders
    )


def _refused(key: str, **placeholders: str) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN, translation_key=key, translation_placeholders=placeholders
    )


def _reason(err: Exception) -> str:
    """Short cause without the request path, which holds site and zone ids."""
    if isinstance(err, RateLimitedError):
        return "Kumo Cloud rate limit reached"
    if isinstance(err, AuthenticationError):
        return "Kumo Cloud rejected the login"
    if isinstance(err, CloudError):
        if status := re.search(r"HTTP (\d{3})", str(err)):
            return f"Kumo Cloud answered HTTP {status[1]}"
        return "Kumo Cloud did not give a usable answer"
    return str(err)


def _cause(err: HomeAssistantError) -> str:
    """Why a queued command failed, in the same words as the other steps."""
    return _reason(err.__cause__) if isinstance(err.__cause__, KumoError) else str(err)


def _is_requested_hold(info: ScheduleInfo, end: datetime | None) -> bool:
    """The hold the cloud reports is the one asked for, not an older one."""
    if info.hold_enabled is not True:
        return False
    if info.hold_type == "permanent":
        return end is None or end - dt_util.utcnow() > timedelta(days=3650)
    return (
        end is not None and info.hold_end is not None and abs(info.hold_end - end) <= END_TOLERANCE
    )


def _clock_time(when: datetime) -> str:
    return dt_util.as_local(when).strftime("%I:%M %p").lstrip("0")


class ScheduleManager:
    """Per-unit schedule and hold state, and the actions that change it."""

    def __init__(self, hub: "KumoHub") -> None:
        self._hub = hub
        self._info: dict[str, ScheduleInfo] = {}
        self._listeners: dict[str, list[Callable[[], None]]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        # Bumped by pushes and actions so a slower background read cannot undo them.
        self._generation: dict[str, int] = {}
        self._lapse: dict[str, CALLBACK_TYPE] = {}
        self.sleep: Callable[[float], Awaitable[None]] = asyncio.sleep

    @property
    def enabled(self) -> bool:
        """This entry may use Kumo Cloud."""
        return self._hub.rest is not None and self._hub.policy.has_cloud

    def info(self, serial: str) -> ScheduleInfo | None:
        return self._info.get(serial)

    @callback
    def async_add_listener(self, serial: str, listener: Callable[[], None]) -> CALLBACK_TYPE:
        listeners = self._listeners.setdefault(serial, [])
        listeners.append(listener)
        return lambda: listeners.remove(listener)

    @callback
    def async_stop(self) -> None:
        while self._lapse:
            self._lapse.popitem()[1]()

    @callback
    def async_apply_zone(self, serial: str, zone: Mapping[str, object]) -> None:
        """A zone from an inventory read."""
        if not self._lock(serial).locked():
            self._store(serial, decode_zone_schedule(zone, dt_util.utcnow()))

    @callback
    def async_apply_push(self, serial: str, payload: Mapping[str, object]) -> None:
        """A hold_update socket event."""
        if (info := self._info.get(serial)) is None:
            return
        self._bump(serial)
        self._store(serial, apply_hold_update(info, payload, dt_util.utcnow()))

    async def async_refresh(self, site_id: str | None = None) -> None:
        """Read each site's zones once; a failed site's units become unknown."""
        rest = self._hub.rest
        if rest is None or not self.enabled:
            return
        sites: dict[str, list[str]] = {}
        for serial, device in self._hub.devices.items():
            if device.site_id and site_id in (None, device.site_id):
                sites.setdefault(device.site_id, []).append(serial)
        for site, serials in sites.items():
            before = {serial: self._generation.get(serial, 0) for serial in serials}
            zones: list[dict[str, object]] | None
            try:
                zones = await rest.get_zones(site)
            except RateLimitedError:
                continue
            except KumoError as err:
                _LOGGER.debug("Schedule refresh failed: %s", _reason(err))
                zones = None
            for serial in serials:
                if self._lock(serial).locked() or before[serial] != self._generation.get(serial, 0):
                    continue
                zone = None if zones is None else _find_zone(zones, serial)
                info = None if zone is None else decode_zone_schedule(zone, dt_util.utcnow())
                self._store(serial, info)

    async def async_resume(self, serial: str) -> None:
        """End any hold so the schedule's current event applies."""
        async with self._lock(serial):
            site, zone_id, info = await self._async_read(serial)
            if info.away:
                raise _refused("away_mode")
            if info.wall_owned:
                raise _refused("schedule_wall_control", owner=str(info.owner))
            if info.active is None:
                raise _refused("schedule_unknown")
            if not info.active:
                raise _refused("schedule_none")
            rest = self._hub.rest
            assert rest is not None
            expires: str | None = None
            if info.hold_on(dt_util.utcnow()) is not True:
                # A plain setpoint change opens no hold, and ending one that is not there
                # does not reapply the schedule.
                end = dt_util.utcnow() + TEMP_HOLD
                expires = _clock_time(end)
                try:
                    await rest.set_hold(site, zone_id, int(end.timestamp()))
                except KumoError as err:
                    raise _error("resume_open_failed", error=_reason(err), time=expires) from err
            try:
                try:
                    await rest.end_hold(site, zone_id)
                except KumoError:
                    await rest.end_hold(site, zone_id)
            except KumoError as err:
                # Show whatever hold was left behind.
                with contextlib.suppress(HomeAssistantError):
                    await self._async_read(serial)
                if expires is None:
                    raise _error("resume_end_failed", error=_reason(err)) from err
                raise _error(
                    "resume_end_failed_temporary", error=_reason(err), time=expires
                ) from err
            ended = await self._async_confirm(
                serial,
                lambda i: i.hold_enabled is False and not i.wall_hold(dt_util.utcnow()),
                "resume_not_confirmed",
            )
            if not ended:
                if expires is None:
                    raise _error("resume_not_applied")
                raise _error("resume_not_applied_temporary", time=expires)
        self._release_park(serial)
        await self._async_refresh_unit(serial)

    async def async_set_hold(
        self,
        serial: str,
        end: datetime | None,
        set_temperature: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Optionally set the temperature, then hold until end (None is permanent)."""
        async with self._lock(serial):
            site, zone_id, info = await self._async_read(serial)
            if info.away:
                raise _refused("away_mode")
            if info.wall_owned:
                raise _refused("hold_wall_control", owner=str(info.owner))
            if set_temperature is not None:
                try:
                    await set_temperature()
                except ServiceValidationError as err:
                    raise _refused("hold_temperature_failed", error=str(err)) from err
                except HomeAssistantError as err:
                    raise _error("hold_temperature_failed", error=_cause(err)) from err
            suffix = "" if set_temperature is None else "_after_temperature"
            rest = self._hub.rest
            assert rest is not None
            try:
                await rest.set_hold(site, zone_id, None if end is None else int(end.timestamp()))
            except KumoError as err:
                raise _error(f"hold_failed{suffix}", error=_reason(err)) from err
            made = await self._async_confirm(
                serial, lambda i: _is_requested_hold(i, end), f"hold_not_confirmed{suffix}"
            )
            if not made:
                raise _error(f"hold_not_recorded{suffix}")
        await self._async_refresh_unit(serial)

    async def async_reset_filter(self, serial: str) -> None:
        """Clear the filter reminder, then read the flag back."""
        async with self._lock(serial):
            _site, zone_id, _info = await self._async_read(serial)
            rest, codec = self._hub.rest, self._hub.codec
            assert rest is not None and codec is not None
            try:
                await rest.reset_filter(zone_id)
            except KumoError as err:
                raise _command_error(err) from err
        coordinator = self._hub.coordinators[serial]
        try:
            details = await rest.get_device(serial, essential=True)
        except KumoError as err:
            # The reset itself worked; the next update will bring the flag.
            _LOGGER.debug("Filter flag not read back: %s", _reason(err))
        else:
            flag = codec.decode_device(details).get("filter_dirty")
            if flag is not None:
                coordinator.async_handle_push(
                    StatePatch(TransportKind.CLOUD, {"filter_dirty": flag}, self._hub.clock.now())
                )
        await self._async_refresh_unit(serial)

    async def _async_read(self, serial: str) -> tuple[str, str, ScheduleInfo]:
        """Fresh (site id, zone id, state) for one unit; raises before anything is written."""
        rest = self._hub.rest
        if rest is None or not self.enabled:
            raise _refused("cloud_disabled")
        site = self._hub.devices[serial].site_id
        if not site:
            raise _error("zone_not_found")
        try:
            zones = await rest.get_zones(site, essential=True)
        except KumoError as err:
            raise _command_error(err) from err
        zone = _find_zone(zones, serial)
        zone_id = None if zone is None else as_str(zone.get("id"))
        if zone is None or zone_id is None:
            raise _error("zone_not_found")
        info = decode_zone_schedule(zone, dt_util.utcnow())
        self._bump(serial)
        self._store(serial, info)
        return site, zone_id, info

    async def _async_confirm(
        self, serial: str, done: Callable[[ScheduleInfo], bool], unreadable: str
    ) -> bool:
        """Read back until done; False when the cloud still disagrees."""
        failure: HomeAssistantError | None = None
        for delay in CONFIRM_DELAYS:
            if delay:
                await self.sleep(delay)
            try:
                _site, _zone_id, info = await self._async_read(serial)
            except HomeAssistantError as err:
                failure = err
                continue
            failure = None
            if done(info):
                return True
        if failure is not None:
            self._store(serial, None)
            raise _error(unreadable, error=str(failure)) from failure
        return False

    async def _async_refresh_unit(self, serial: str) -> None:
        """Ask for the unit's new setpoints in case no push brings them."""
        coordinator = self._hub.coordinators[serial]
        coordinator.link.request_backstop()
        await coordinator.async_request_refresh()

    @callback
    def _release_park(self, serial: str) -> None:
        """Auto off must not undo the schedule that was just resumed."""
        if (controller := self._hub.controllers.get(serial)) is not None:
            controller.async_cancel()
        elif self._hub.park_records.pop(serial) is not None:
            self._hub.coordinators[serial].async_update_listeners()

    def _lock(self, serial: str) -> asyncio.Lock:
        return self._locks.setdefault(serial, asyncio.Lock())

    def _bump(self, serial: str) -> None:
        self._generation[serial] = self._generation.get(serial, 0) + 1

    @callback
    def _store(self, serial: str, info: ScheduleInfo | None) -> None:
        if info is None:
            self._info.pop(serial, None)
        else:
            self._info[serial] = info
        self._schedule_lapse(serial, info)
        for listener in list(self._listeners.get(serial, ())):
            listener()

    @callback
    def _schedule_lapse(self, serial: str, info: ScheduleInfo | None) -> None:
        """One read just after a timed hold ends, so it does not show as on until the tick."""
        if cancel := self._lapse.pop(serial, None):
            cancel()
        now = dt_util.utcnow()
        end = None if info is None else info.current_end(now)
        if end is None or end <= now:
            return

        @callback
        def _lapsed(_now: datetime) -> None:
            self._lapse.pop(serial, None)
            if (device := self._hub.devices.get(serial)) is not None:
                self._hub.async_spawn(self.async_refresh(device.site_id), f"{serial} hold lapse")

        delay = (end - now + LAPSE_GRACE).total_seconds()
        self._lapse[serial] = async_call_later(self._hub.hass, delay, _lapsed)


def _find_zone(zones: list[dict[str, object]], serial: str) -> dict[str, object] | None:
    return next((z for z in zones if dig(z, "adapter", "deviceSerial") == serial), None)
