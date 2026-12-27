"""Schedule and hold state of one unit, as Kumo Cloud reports it."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from ..util.coerce import as_bool, as_int, as_str

# Owners whose schedule the cloud runs; any other value is taken to be a wall control.
CLOUD_OWNERS = frozenset({"adapter", "cloud", "none"})
HOLD_TYPES = frozenset({"until_next_event", "until_specific_time", "permanent"})
# The cloud drops a lapsed hold seconds after its end time, and rounds end times to the minute.
# A hold still reported this long after its end is stale, so its state is unknown.
LAPSE_GRACE = timedelta(seconds=60)
# The cloud stores "permanent" as an end time about a hundred years ahead.
_PERMANENT_AFTER = timedelta(days=3650)


@dataclass(frozen=True, slots=True)
class ScheduleInfo:
    """None always means the cloud did not say."""

    active: bool | None = None
    owner: str | None = None
    has_mhk2: bool | None = None
    hold_enabled: bool | None = None
    hold_kind: str | None = None
    hold_type: str | None = None
    hold_end: datetime | None = None
    # A hold made on the wall control shows only in the adapter's scheduleHoldEndTime.
    wall_end: datetime | None = None
    wall_end_known: bool = False

    @property
    def wall_owned(self) -> bool:
        """The schedule is run by something the cloud cannot resume."""
        return self.owner is not None and self.owner.lower() not in CLOUD_OWNERS

    @property
    def away(self) -> bool:
        return self.hold_enabled is True and self.hold_kind == "away"

    def wall_hold(self, now: datetime) -> bool:
        return self.hold_enabled is not True and self.wall_end is not None and self.wall_end > now

    def hold_on(self, now: datetime) -> bool | None:
        if self.hold_enabled is True:
            if self.hold_end is not None and self.hold_end + LAPSE_GRACE < now:
                return None
            return True
        if self.wall_hold(now):
            return True
        if self.hold_enabled is False and (self.wall_end_known or self.has_mhk2 is False):
            return False
        return None

    def current_end(self, now: datetime) -> datetime | None:
        """End of the hold that is on; None when permanent, unknown or off."""
        if self.hold_on(now) is not True:
            return None
        return self.wall_end if self.wall_hold(now) else self.hold_end

    def current_type(self, now: datetime) -> str | None:
        if self.hold_on(now) is not True:
            return None
        return "until_specific_time" if self.wall_hold(now) else self.hold_type


def decode_zone_schedule(zone: Mapping[str, object], now: datetime) -> ScheduleInfo:
    """One /v3/sites/{id}/zones item; odd or missing fields stay None."""
    adapter = zone.get("adapter")
    if not isinstance(adapter, Mapping):
        adapter = {}
    wall = as_int(adapter.get("scheduleHoldEndTime"))
    wall_end = _from_epoch(wall)
    info = ScheduleInfo(
        active=as_bool(zone.get("hasActiveSchedule")),
        owner=as_str(adapter.get("scheduleOwner")),
        has_mhk2=as_bool(adapter.get("hasMhk2")),
        wall_end=wall_end,
        wall_end_known=wall == 0 or wall_end is not None,
    )
    hold = zone.get("holdMode")
    return _with_hold(info, hold if isinstance(hold, Mapping) else {}, now)


def apply_hold_update(
    info: ScheduleInfo, payload: Mapping[str, object], now: datetime
) -> ScheduleInfo:
    """A hold_update socket event; unchanged when it does not say on or off."""
    enabled = as_bool(payload.get("enabled"))
    if enabled is None:
        return info
    if not enabled:
        # Ending a hold also ends one made on the wall control.
        info = replace(info, wall_end=None, wall_end_known=True)
    return _with_hold(info, payload, now)


def _with_hold(info: ScheduleInfo, hold: Mapping[str, object], now: datetime) -> ScheduleInfo:
    enabled = as_bool(hold.get("enabled"))
    kind = hold_type = end = None
    if enabled:
        # A lapsed or ended hold keeps its old type and end time; only read them while on.
        kind = as_str(hold.get("type"))
        hold_type = as_str(hold.get("holdType"))
        hold_type = hold_type if hold_type in HOLD_TYPES else None
        end = _from_iso(hold.get("endTime"))
        if hold_type == "permanent" or (end is not None and end - now > _PERMANENT_AFTER):
            hold_type, end = "permanent", None
    return replace(info, hold_enabled=enabled, hold_kind=kind, hold_type=hold_type, hold_end=end)


def _from_epoch(seconds: int | None) -> datetime | None:
    if seconds is None or seconds <= 0:
        return None
    try:
        return datetime.fromtimestamp(seconds, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _from_iso(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
