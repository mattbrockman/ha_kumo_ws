"""A real Home Assistant with the integration loaded against the fake cloud."""

from collections.abc import AsyncGenerator
from functools import partial
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.pykumo2.cloud.socket import CloudSocketSession

from .fake_cloud import HOUSE, OFFICE, FakeCloud, FakeSocket


@pytest.fixture(autouse=True)
def _custom_integrations(recorder_mock: object, enable_custom_integrations: None) -> None:
    return None


@pytest.fixture
def cloud() -> FakeCloud:
    return FakeCloud()


async def _no_sleep(_delay: float) -> None:
    return None


@pytest.fixture
async def entry(hass: HomeAssistant, cloud: FakeCloud) -> AsyncGenerator[MockConfigEntry]:
    await hass.config.async_set_time_zone("America/New_York")
    config = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        title="Kumo",
        unique_id="account",
        data={"setup_method": "cloud_ws", "username": "u", "password": "p", "site_ids": []},
        options={"connection_mode": "cloud_only"},
    )
    config.add_to_hass(hass)
    with (
        patch(
            "custom_components.ha_kumo_ws.hub.get_async_client",
            lambda *_a, **_k: cloud.client(),
        ),
        patch(
            "custom_components.ha_kumo_ws.hub.CloudSocketSession",
            partial(CloudSocketSession, client_factory=partial(FakeSocket, cloud)),
        ),
    ):
        assert await hass.config_entries.async_setup(config.entry_id)
        await hass.async_block_till_done()
        config.runtime_data.schedules.sleep = _no_sleep
        yield config
        await hass.config_entries.async_unload(config.entry_id)
        await hass.async_block_till_done()


def entity_id(hass: HomeAssistant, platform: str, serial: str, key: str | None = None) -> str:
    unique = f"mitsubishi_comfort_{serial}" + ("" if key is None else f"_{key}")
    found = er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique)
    assert found, unique
    return found


@pytest.fixture
def ids(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, dict[str, str]]:
    return {
        name: {
            "climate": entity_id(hass, "climate", serial),
            "schedule": entity_id(hass, "binary_sensor", serial, "schedule_active"),
            "hold": entity_id(hass, "binary_sensor", serial, "schedule_hold"),
            "filter": entity_id(hass, "binary_sensor", serial, "filter_dirty"),
            "resume": entity_id(hass, "button", serial, "resume_schedule"),
            "reset": entity_id(hass, "button", serial, "reset_filter"),
        }
        for name, serial in (("house", HOUSE), ("office", OFFICE))
    }
