"""Binary sensor platform: unit flags, compressor, connectivity, schedule and hold."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import CN105_ENTITY_CODES
from .coordinator import KumoDeviceCoordinator
from .entity import KumoEntity, async_setup_units
from .hub import KumoConfigEntry
from .pykumo2.domain.schedule import ScheduleInfo

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class KumoBinarySensorDescription(BinarySensorEntityDescription):
    """Unit flag, optionally limited by setup method or CN105."""

    is_on_fn: Callable[[KumoDeviceCoordinator], bool | None]
    local_only: bool = False
    cloud_only: bool = False
    always_available: bool = False


BINARY_SENSORS: tuple[KumoBinarySensorDescription, ...] = (
    KumoBinarySensorDescription(
        key="filter_dirty",
        translation_key="filter_dirty",
        device_class=BinarySensorDeviceClass.PROBLEM,
        is_on_fn=lambda c: c.data.filter_dirty,
    ),
    KumoBinarySensorDescription(
        key="compressor_running",
        translation_key="compressor_running",
        device_class=BinarySensorDeviceClass.RUNNING,
        is_on_fn=lambda c: None if c.data.cn105 is None else c.data.cn105.operating,
        local_only=True,
    ),
    KumoBinarySensorDescription(
        key="local_reachable",
        translation_key="local_reachable",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on_fn=lambda c: c.link_is_local,
        local_only=True,
        always_available=True,
    ),
    KumoBinarySensorDescription(
        key="cloud_connected",
        translation_key="cloud_connected",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on_fn=lambda c: c.data.connected,
        cloud_only=True,
        always_available=True,
    ),
)


@dataclass(frozen=True, kw_only=True)
class KumoScheduleDescription(BinarySensorEntityDescription):
    """Flag from the cloud's schedule state; unknown until the cloud says."""

    is_on_fn: Callable[[ScheduleInfo, datetime], bool | None]
    attributes_fn: Callable[[ScheduleInfo, datetime], dict[str, str | None]]


def _hold_attributes(info: ScheduleInfo, now: datetime) -> dict[str, str | None]:
    end = info.current_end(now)
    made_by = None
    if info.hold_on(now):
        made_by = "wall_control" if info.wall_hold(now) else info.hold_kind
    return {
        "hold_type": info.current_type(now),
        "hold_until": None if end is None else dt_util.as_local(end).isoformat(),
        "hold_source": made_by,
    }


SCHEDULE_SENSORS: tuple[KumoScheduleDescription, ...] = (
    KumoScheduleDescription(
        key="schedule_active",
        translation_key="schedule_active",
        is_on_fn=lambda info, now: info.active,
        attributes_fn=lambda info, now: {"schedule_owner": info.owner},
    ),
    KumoScheduleDescription(
        key="schedule_hold",
        translation_key="schedule_hold",
        is_on_fn=lambda info, now: info.hold_on(now),
        attributes_fn=_hold_attributes,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KumoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the binary sensors that fit this setup method."""
    hub = entry.runtime_data
    descriptions = [
        d
        for d in BINARY_SENSORS
        if (hub.local_capable or not d.local_only)
        and (hub.has_cloud or not d.cloud_only)
        and (d.key not in CN105_ENTITY_CODES or hub.cn105_provides(d.key))
    ]
    async_setup_units(
        hass,
        entry,
        async_add_entities,
        lambda c: [KumoBinarySensor(c, d) for d in descriptions],
    )
    if hub.schedules.enabled:
        async_setup_units(
            hass,
            entry,
            async_add_entities,
            lambda c: [KumoScheduleSensor(c, d) for d in SCHEDULE_SENSORS],
        )


class KumoBinarySensor(KumoEntity, BinarySensorEntity):
    """Flag read from the unit's state or link."""

    entity_description: KumoBinarySensorDescription

    def __init__(
        self, coordinator: KumoDeviceCoordinator, description: KumoBinarySensorDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        return self.entity_description.always_available or super().available

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.is_on_fn(self.coordinator)


class KumoScheduleSensor(KumoEntity, BinarySensorEntity):
    """Schedule or hold state; independent of how the unit itself is reached."""

    entity_description: KumoScheduleDescription

    def __init__(
        self, coordinator: KumoDeviceCoordinator, description: KumoScheduleDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.hub.schedules.async_add_listener(
                self.coordinator.serial, self.async_write_ha_state
            )
        )

    @property
    def available(self) -> bool:
        return True

    @property
    def is_on(self) -> bool | None:
        info = self.coordinator.hub.schedules.info(self.coordinator.serial)
        return None if info is None else self.entity_description.is_on_fn(info, dt_util.utcnow())

    @property
    def extra_state_attributes(self) -> dict[str, str | None] | None:
        info = self.coordinator.hub.schedules.info(self.coordinator.serial)
        if info is None:
            return None
        return self.entity_description.attributes_fn(info, dt_util.utcnow())
