"""Actions, buttons and entities in a loaded Home Assistant."""

from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.pykumo2.domain.enums import HvacMode

from .fake_cloud import HOUSE, SITE, FakeCloud, iso

Ids = dict[str, dict[str, str]]
HOLD = f"/v4/sites/{SITE}/hold"


async def _call(hass: HomeAssistant, action: str, *entities: str, **data: object) -> None:
    await hass.services.async_call(
        DOMAIN, action, {"entity_id": list(entities), **data}, blocking=True
    )
    await hass.async_block_till_done()


async def _press(hass: HomeAssistant, button: str) -> None:
    await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    await hass.async_block_till_done()


def _holds(cloud: FakeCloud) -> list[tuple[bool, object]]:
    return [
        (body["zones"][0]["enabled"], body.get("endTime"))
        for _method, path, body in cloud.writes
        if path == HOLD
    ]


def _state(hass: HomeAssistant, entity: str) -> str:
    state = hass.states.get(entity)
    assert state
    return state.state


def _attr(hass: HomeAssistant, entity: str, name: str) -> object:
    state = hass.states.get(entity)
    assert state
    return state.attributes.get(name)


async def test_setup_entities_and_unload(
    hass: HomeAssistant, entry: MockConfigEntry, cloud: FakeCloud, ids: Ids
) -> None:
    assert entry.state is ConfigEntryState.LOADED
    house, office = ids["house"], ids["office"]
    assert _state(hass, house["schedule"]) == "on"
    assert _state(hass, office["schedule"]) == "off"
    assert _attr(hass, house["schedule"], "schedule_owner") == "adapter"
    assert _state(hass, house["hold"]) == "off"
    assert _attr(hass, house["hold"], "hold_until") is None
    assert _state(hass, house["climate"]) == "heat"
    assert cloud.writes == []
    for action in ("resume_schedule", "set_hold", "reset_filter"):
        assert hass.services.has_service(DOMAIN, action)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_resume_with_no_hold_opens_a_short_one_then_ends_it(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids
) -> None:
    before = datetime.now(UTC).timestamp()
    await _call(hass, "resume_schedule", ids["house"]["climate"])
    (opened, end), (ended, no_end) = _holds(cloud)
    assert opened and not ended and no_end is None
    assert isinstance(end, int) and 290 <= end - before <= 310
    assert _state(hass, ids["house"]["hold"]) == "off"


async def test_resume_with_a_hold_only_ends_it(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids
) -> None:
    cloud.zones[HOUSE]["holdMode"].update(
        enabled=True, endTime=iso(datetime.now(UTC) + timedelta(hours=1))
    )
    await _press(hass, ids["house"]["resume"])
    assert _holds(cloud) == [(False, None)]


async def test_resume_with_only_an_adapter_end_time_opens_a_hold_first(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids
) -> None:
    # A wall control hold, or the lagging copy of a hold that has just ended.
    later = int(datetime.now(UTC).timestamp()) + 3600
    cloud.zones[HOUSE]["adapter"]["scheduleHoldEndTime"] = later
    await _call(hass, "resume_schedule", ids["house"]["climate"])
    assert [enabled for enabled, _ in _holds(cloud)] == [True, False]


@pytest.mark.parametrize(
    ("change", "key"),
    [
        ({"hasActiveSchedule": False}, "schedule_none"),
        ({"hasActiveSchedule": None}, "schedule_unknown"),
        ({"owner": "mhk2"}, "schedule_wall_control"),
        ({"away": True}, "away_mode"),
    ],
)
async def test_resume_refused_sends_nothing(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids, change: dict[str, object], key: str
) -> None:
    zone = cloud.zones[HOUSE]
    if "owner" in change:
        zone["adapter"]["scheduleOwner"] = change["owner"]
    elif "away" in change:
        zone["holdMode"].update(enabled=True, type="away", holdType=None)
    else:
        zone.update(change)
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "resume_schedule", ids["house"]["climate"])
    assert err.value.translation_key == key
    assert cloud.writes == []


@pytest.mark.parametrize("status", [400, 401, 429])
async def test_resume_first_step_failure(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids, status: int
) -> None:
    # A 401 is retried once with a new token, so fail both.
    cloud.fail("POST", "/hold", status, status)
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "resume_schedule", ids["house"]["climate"])
    assert err.value.translation_key == "resume_open_failed"
    assert "no temporary hold was made" in str(err.value)
    assert "zone-house" not in str(err.value) and SITE not in str(err.value)
    assert all(enabled for enabled, _ in _holds(cloud))


async def test_resume_second_step_retries(hass: HomeAssistant, cloud: FakeCloud, ids: Ids) -> None:
    cloud.fail("POST", "/hold", 0, 500)
    await _call(hass, "resume_schedule", ids["house"]["climate"])
    assert [enabled for enabled, _ in _holds(cloud)] == [True, False, False]
    assert _state(hass, ids["house"]["hold"]) == "off"


async def test_resume_second_step_failure_names_the_hold_left(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids
) -> None:
    cloud.fail("POST", "/hold", 0, 500, 500)
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "resume_schedule", ids["house"]["climate"])
    assert err.value.translation_key == "resume_end_failed_temporary"
    assert "temporary hold is still on" in str(err.value)
    assert _state(hass, ids["house"]["hold"]) == "on"


async def test_resume_that_does_not_take(hass: HomeAssistant, cloud: FakeCloud, ids: Ids) -> None:
    cloud.ignore.add("end")
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "resume_schedule", ids["house"]["climate"])
    assert err.value.translation_key == "resume_not_applied_temporary"
    assert _state(hass, ids["house"]["hold"]) == "on"


async def test_resume_that_cannot_be_read_back(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids
) -> None:
    cloud.fail("GET", "/zones", 0, "*", 500)
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "resume_schedule", ids["house"]["climate"])
    assert err.value.translation_key == "resume_not_confirmed"
    assert _state(hass, ids["house"]["hold"]) == "unknown"


async def test_one_unit_failing_leaves_the_other(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids
) -> None:
    with pytest.raises(ServiceValidationError):
        await _call(hass, "resume_schedule", ids["office"]["climate"], ids["house"]["climate"])
    assert [body["zones"][0]["id"] for _m, p, body in cloud.writes if p == HOLD] == [
        "zone-house",
        "zone-house",
    ]


async def test_hold_until_a_local_time(hass: HomeAssistant, cloud: FakeCloud, ids: Ids) -> None:
    until = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=3)
    local = until.astimezone(ZoneInfo("America/New_York"))
    naive = local.replace(tzinfo=None).isoformat()
    await _call(hass, "set_hold", ids["office"]["climate"], until=naive)
    assert _holds(cloud) == [(True, int(until.timestamp()))]
    assert cloud.commands == []
    hold = ids["office"]["hold"]
    assert _state(hass, hold) == "on"
    assert _attr(hass, hold, "hold_type") == "until_specific_time"
    assert datetime.fromisoformat(str(_attr(hass, hold, "hold_until"))) == until
    assert _attr(hass, hold, "hold_source") == "hold"


async def test_hold_with_offset_time_duration_and_permanent(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids
) -> None:
    climate = ids["house"]["climate"]
    soon = (datetime.now(UTC) + timedelta(days=2)).replace(microsecond=0)
    offset = soon.astimezone(timezone(timedelta(hours=2))).isoformat()
    await _call(hass, "set_hold", climate, until=offset)
    before = datetime.now(UTC).timestamp()
    await _call(hass, "set_hold", climate, duration={"hours": 2})
    await _call(hass, "set_hold", climate, permanent=True)
    (_, fixed), (_, timed), (_, forever) = _holds(cloud)
    assert fixed == int(soon.timestamp())
    assert isinstance(timed, int) and 7190 <= timed - before <= 7210
    assert forever is None
    assert _attr(hass, ids["house"]["hold"], "hold_type") == "permanent"


@pytest.mark.parametrize(
    ("data", "key"),
    [
        ({}, "hold_end_required"),
        ({"permanent": False}, "hold_end_required"),
        ({"permanent": True, "duration": {"hours": 1}}, "hold_end_required"),
        ({"until": "2001-01-01T00:00:00"}, "hold_end_past"),
        ({"permanent": True, "temperature": 90}, "temperature_out_of_range"),
    ],
)
async def test_hold_bad_input(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids, data: dict[str, object], key: str
) -> None:
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "set_hold", ids["house"]["climate"], **data)
    assert err.value.translation_key == key
    assert cloud.writes == []


async def test_hold_temperature_in_fahrenheit(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids
) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    await _call(hass, "set_hold", ids["house"]["climate"], temperature=67, permanent=True)
    assert cloud.commands[-1]["commands"]["spHeat"] == 19.5
    assert [path.rsplit("/", 1)[1] for _m, path, _b in cloud.writes] == ["send-command", "hold"]


async def test_hold_temperature_fails(hass: HomeAssistant, cloud: FakeCloud, ids: Ids) -> None:
    cloud.fail("POST", "send-command", 500)
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "set_hold", ids["house"]["climate"], temperature=21, permanent=True)
    assert err.value.translation_key == "hold_temperature_failed"
    assert _holds(cloud) == []


@pytest.mark.parametrize("status", [400, 401, 429])
async def test_hold_fails_after_temperature(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids, status: int
) -> None:
    cloud.fail("POST", "/hold", status, status)
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "set_hold", ids["house"]["climate"], temperature=21, permanent=True)
    assert err.value.translation_key == "hold_failed_after_temperature"
    assert cloud.commands[-1]["commands"]["spHeat"] == 21


async def test_hold_not_recorded(hass: HomeAssistant, cloud: FakeCloud, ids: Ids) -> None:
    cloud.ignore.add("hold")
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "set_hold", ids["office"]["climate"], permanent=True)
    assert err.value.translation_key == "hold_not_recorded"


async def test_hold_refused_under_a_wall_control_schedule(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids
) -> None:
    cloud.zones[HOUSE]["adapter"]["scheduleOwner"] = "mhk2"
    with pytest.raises(ServiceValidationError):
        await _call(hass, "set_hold", ids["house"]["climate"], permanent=True)
    assert cloud.writes == []


async def test_reset_filter_updates_the_sensor(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids
) -> None:
    house = ids["house"]
    await _press(hass, house["reset"])
    assert cloud.writes == [("PATCH", "/v3/zones/zone-house/reset-filter", {})]
    assert _state(hass, house["filter"]) == "off"
    await _call(hass, "reset_filter", ids["office"]["climate"])
    assert cloud.writes[-1][1] == "/v3/zones/zone-office/reset-filter"


@pytest.mark.parametrize("status", [400, 401, 429, 500])
async def test_reset_filter_failure(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids, status: int
) -> None:
    cloud.fail("PATCH", "reset-filter", status, status)
    with pytest.raises(HomeAssistantError):
        await _press(hass, ids["house"]["reset"])
    assert cloud.filter[HOUSE]


async def test_push_and_periodic_refresh(
    hass: HomeAssistant, entry: MockConfigEntry, cloud: FakeCloud, ids: Ids
) -> None:
    hold = ids["house"]["hold"]
    await cloud.sockets[-1].push(
        "hold_update",
        {"deviceSerial": HOUSE, "enabled": True, "type": "hold", "holdType": "permanent"},
    )
    await hass.async_block_till_done()
    assert _state(hass, hold) == "on"

    reads = cloud.zone_reads
    cloud.zones[HOUSE]["hasActiveSchedule"] = False
    await entry.runtime_data.schedules.async_refresh()
    await hass.async_block_till_done()
    assert cloud.zone_reads == reads + 1
    assert _state(hass, ids["house"]["schedule"]) == "off"

    cloud.fail("GET", "/zones", 500)
    await entry.runtime_data.schedules.async_refresh()
    await hass.async_block_till_done()
    assert _state(hass, hold) == "unknown"
    assert _state(hass, ids["house"]["climate"]) == "heat"


async def test_refresh_runs_on_the_timer(hass: HomeAssistant, cloud: FakeCloud, ids: Ids) -> None:
    cloud.zones[HOUSE]["hasActiveSchedule"] = False
    async_fire_time_changed(hass, datetime.now(UTC) + timedelta(seconds=901))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _state(hass, ids["house"]["schedule"]) == "off"


async def test_odd_zone_keeps_the_climate_entity(
    hass: HomeAssistant, entry: MockConfigEntry, cloud: FakeCloud, ids: Ids
) -> None:
    zone = cloud.zones[HOUSE]
    del zone["hasActiveSchedule"], zone["holdMode"], zone["adapter"]["scheduleOwner"]
    await entry.runtime_data.schedules.async_refresh()
    await hass.async_block_till_done()
    assert _state(hass, ids["house"]["schedule"]) == "unknown"
    assert _state(hass, ids["house"]["hold"]) == "unknown"
    assert _state(hass, ids["house"]["climate"]) == "heat"


async def test_errors_read_as_plain_english(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids
) -> None:
    cloud.fail("POST", "send-command", 500)
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "set_hold", ids["house"]["climate"], temperature=21, permanent=True)
    assert str(err.value) == (
        "The temperature was not set, and no hold was made: Kumo Cloud answered HTTP 500"
    )


async def test_hold_that_leaves_the_old_hold_in_place(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids
) -> None:
    climate = ids["office"]["climate"]
    await _call(hass, "set_hold", climate, permanent=True)
    cloud.ignore.add("hold")
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "set_hold", climate, duration={"hours": 1})
    assert err.value.translation_key == "hold_not_recorded"


async def test_resume_open_reply_lost_but_hold_landed(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids
) -> None:
    cloud.lose_reply.append("hold")
    await _call(hass, "resume_schedule", ids["house"]["climate"])
    assert [enabled for enabled, _ in _holds(cloud)] == [True, False]


@pytest.mark.parametrize("how", ["server_error", "ignored"])
async def test_resume_unconfirmed_open_still_sends_the_end(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids, how: str
) -> None:
    if how == "ignored":
        cloud.ignore.add("hold")
    else:
        cloud.fail("POST", "/hold", 500)
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "resume_schedule", ids["house"]["climate"])
    assert err.value.translation_key == "resume_open_unconfirmed"
    assert [enabled for enabled, _ in _holds(cloud)] == [True, False]


async def test_resume_end_reply_lost_but_hold_ended(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids
) -> None:
    cloud.lose_reply += ["end", "end"]
    await _call(hass, "resume_schedule", ids["house"]["climate"])
    assert _state(hass, ids["house"]["hold"]) == "off"


async def test_resume_end_unclear_and_unreadable(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids
) -> None:
    cloud.fail("POST", "/hold", 0, 500, 500)
    # The first read and the open confirmation work, then nothing does.
    cloud.fail("GET", "/zones", 0, 0, "*", 500)
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "resume_schedule", ids["house"]["climate"])
    assert err.value.translation_key == "resume_hold_unknown"
    assert "may or may not be on" in str(err.value)


async def test_resume_end_refused(hass: HomeAssistant, cloud: FakeCloud, ids: Ids) -> None:
    cloud.fail("POST", "/hold", 0, 400, 400)
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "resume_schedule", ids["house"]["climate"])
    assert err.value.translation_key == "resume_end_failed_temporary"


async def test_hold_reply_lost_but_hold_landed(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids
) -> None:
    cloud.lose_reply.append("hold")
    await _call(hass, "set_hold", ids["office"]["climate"], permanent=True)
    assert _state(hass, ids["office"]["hold"]) == "on"


async def test_hold_unclear_is_never_reported_as_not_made(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids
) -> None:
    cloud.fail("POST", "/hold", 500)
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "set_hold", ids["office"]["climate"], permanent=True)
    assert err.value.translation_key == "hold_uncertain"
    assert "may or may not be on" in str(err.value)
    assert "not made" not in str(err.value)


async def test_hold_unclear_with_another_hold_on(
    hass: HomeAssistant, cloud: FakeCloud, ids: Ids
) -> None:
    climate = ids["office"]["climate"]
    await _call(hass, "set_hold", climate, permanent=True)
    cloud.fail("POST", "/hold", 500)
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "set_hold", climate, duration={"hours": 1})
    assert err.value.translation_key == "hold_other_on"


@pytest.mark.parametrize(("power", "kept"), [(0, True), (1, False)])
async def test_park_record_kept_until_the_unit_runs(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    cloud: FakeCloud,
    ids: Ids,
    power: int,
    kept: bool,
) -> None:
    records = entry.runtime_data.park_records
    await records.async_set(HOUSE, HvacMode.HEAT, 0.0)
    cloud.zones[HOUSE]["adapter"]["power"] = power
    await _call(hass, "resume_schedule", ids["house"]["climate"])
    assert (records.get(HOUSE) is not None) is kept


async def test_park_record_kept_when_resume_fails(
    hass: HomeAssistant, entry: MockConfigEntry, cloud: FakeCloud, ids: Ids
) -> None:
    records = entry.runtime_data.park_records
    await records.async_set(HOUSE, HvacMode.HEAT, 0.0)
    cloud.ignore.add("end")
    with pytest.raises(HomeAssistantError):
        await _call(hass, "resume_schedule", ids["house"]["climate"])
    assert records.get(HOUSE) is not None


async def test_resume_reads_past_the_zone_cache(
    hass: HomeAssistant, entry: MockConfigEntry, cloud: FakeCloud, ids: Ids
) -> None:
    coordinator = entry.runtime_data.coordinators[HOUSE]
    coordinator.link.request_backstop()
    await coordinator.async_refresh()
    cloud.zones[HOUSE]["adapter"]["spHeat"] = 17
    await _call(hass, "resume_schedule", ids["house"]["climate"])
    assert _attr(hass, ids["house"]["climate"], "temperature") == 17
