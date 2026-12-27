"""Actions on climate entities: schedule, hold and filter reminder."""

import voluptuous as vol
from homeassistant.components.climate.const import DOMAIN as CLIMATE_DOMAIN
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import service

from .const import DOMAIN

SERVICE_RESUME_SCHEDULE = "resume_schedule"
SERVICE_SET_HOLD = "set_hold"
SERVICE_RESET_FILTER = "reset_filter"


@callback
def async_register_actions(hass: HomeAssistant) -> None:
    set_hold_schema = cv.make_entity_service_schema(
        {
            vol.Optional("temperature"): vol.Coerce(float),
            vol.Optional("until"): cv.datetime,
            vol.Optional("duration"): cv.positive_time_period,
            vol.Optional("permanent"): cv.boolean,
        }
    )
    for name, schema in (
        (SERVICE_RESUME_SCHEDULE, cv.make_entity_service_schema({})),
        (SERVICE_SET_HOLD, set_hold_schema),
        (SERVICE_RESET_FILTER, cv.make_entity_service_schema({})),
    ):
        service.async_register_platform_entity_service(
            hass,
            DOMAIN,
            name,
            entity_domain=CLIMATE_DOMAIN,
            schema=schema,
            func=f"async_{name}",
        )
