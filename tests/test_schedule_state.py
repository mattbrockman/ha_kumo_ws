"""Decoding schedule and hold state: missing and odd fields stay unknown."""

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.ha_kumo_ws.pykumo2.domain.schedule import (
    apply_hold_update,
    decode_zone_schedule,
)

from .fake_cloud import iso

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
LATER = NOW + timedelta(hours=2)


def _zone(hold: object = None, **adapter: object) -> dict[str, object]:
    return {"holdMode": hold, "adapter": adapter}


@pytest.mark.parametrize(
    "zone",
    [
        {},
        {"hasActiveSchedule": "yes", "holdMode": "x", "adapter": []},
        _zone({"enabled": "false"}, scheduleOwner=7, scheduleHoldEndTime="soon"),
    ],
)
def test_missing_or_odd_is_unknown(zone: dict[str, object]) -> None:
    info = decode_zone_schedule(zone, NOW)
    assert (info.active, info.owner, info.hold_on(NOW)) == (None, None, None)
    assert info.current_type(NOW) is None and info.current_end(NOW) is None


def test_off_hides_the_old_type_and_end() -> None:
    hold = {"enabled": False, "holdType": "permanent", "endTime": iso(NOW)}
    info = decode_zone_schedule(_zone(hold, scheduleHoldEndTime=0, hasMhk2=True), NOW)
    assert info.hold_on(NOW) is False
    assert (info.current_type(NOW), info.current_end(NOW)) == (None, None)


def test_off_is_unknown_when_a_wall_hold_could_be_hidden() -> None:
    assert decode_zone_schedule(_zone({"enabled": False}, hasMhk2=True), NOW).hold_on(NOW) is None
    assert decode_zone_schedule(_zone({"enabled": False}, hasMhk2=False), NOW).hold_on(NOW) is False


def test_wall_control_hold_uses_epoch_seconds() -> None:
    zone = _zone({"enabled": False}, scheduleHoldEndTime=int(LATER.timestamp()))
    info = decode_zone_schedule(zone, NOW)
    assert info.hold_on(NOW) is True and info.wall_hold(NOW)
    assert info.current_end(NOW) == LATER
    assert info.current_type(NOW) == "until_specific_time"


def test_times_with_an_offset_and_permanent() -> None:
    hold = {"enabled": True, "holdType": "until_next_event", "endTime": "2026-12-01T09:00:00-05:00"}
    assert decode_zone_schedule(_zone(hold), NOW).current_end(NOW) == LATER
    far = {"enabled": True, "type": "away", "holdType": None, "endTime": "2126-01-01T00:00:00Z"}
    info = decode_zone_schedule(_zone(far), NOW)
    assert (info.away, info.current_type(NOW), info.current_end(NOW)) == (True, "permanent", None)


def test_lapsed_hold_is_unknown() -> None:
    hold = {"enabled": True, "endTime": iso(NOW - timedelta(minutes=5))}
    assert decode_zone_schedule(_zone(hold), NOW).hold_on(NOW) is None


def test_hold_update_event() -> None:
    info = decode_zone_schedule(
        _zone({"enabled": False}, scheduleHoldEndTime=int(LATER.timestamp())), NOW
    )
    assert apply_hold_update(info, {}, NOW) == info
    assert apply_hold_update(info, {"enabled": False}, NOW).hold_on(NOW) is False
    on = apply_hold_update(info, {"enabled": True, "holdType": "permanent"}, NOW)
    assert (on.hold_on(NOW), on.current_type(NOW)) == (True, "permanent")


@pytest.mark.parametrize(("owner", "wall"), [("adapter", False), (None, False), ("mhk2", True)])
def test_owner(owner: str | None, wall: bool) -> None:
    assert decode_zone_schedule(_zone(scheduleOwner=owner), NOW).wall_owned is wall
