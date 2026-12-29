"""Config flow for the APSystems Cloud Crawler integration."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import (
    ApsystemsCloudCrawlerAuthError,
    ApsystemsCloudCrawlerClient,
    ApsystemsCloudCrawlerConnectionError,
)
from .const import (
    CONF_ACTIVATION_DATE,
    CONF_BASE_URL,
    CONF_ENABLE_GENERATOR_SENSORS,
    CONF_SCAN_INTERVAL,
    DEFAULT_BASE_URL,
    DEFAULT_ENABLE_GENERATOR_SENSORS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MIN_SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
        vol.Optional(CONF_BASE_URL, default=DEFAULT_BASE_URL): str,
    }
)


async def _async_validate_login(
    hass: HomeAssistant, username: str, password: str, base_url: str
) -> None:
    """Perform a real login to validate credentials, raising on failure.

    Uses a short-lived, dedicated aiohttp session (not the shared HA session)
    so the validation's cookie jar can never leak into / collide with another
    config entry's authenticated session.
    """
    session = async_create_clientsession(hass)
    try:
        client = ApsystemsCloudCrawlerClient(session, username, password, base_url=base_url)
        await client.async_login()
    finally:
        await session.close()


class ApsystemsCloudCrawlerConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for APSystems Cloud Crawler."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            username = user_input[CONF_USERNAME]
            password = user_input[CONF_PASSWORD]
            base_url = user_input.get(CONF_BASE_URL) or DEFAULT_BASE_URL

            await self.async_set_unique_id(username)
            self._abort_if_unique_id_configured()

            try:
                await _async_validate_login(self.hass, username, password, base_url)
            except ApsystemsCloudCrawlerAuthError:
                errors["base"] = "invalid_auth"
            except ApsystemsCloudCrawlerConnectionError:
                errors["base"] = "cannot_connect"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected error validating APSystems Cloud Crawler credentials")
                errors["base"] = "unknown"
            else:
                return self.async_create_entry(
                    title=username, data={**user_input, CONF_BASE_URL: base_url}
                )

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_DATA_SCHEMA, errors=errors
        )

    @staticmethod
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> ApsystemsCloudCrawlerOptionsFlow:
        return ApsystemsCloudCrawlerOptionsFlow(config_entry)


class ApsystemsCloudCrawlerOptionsFlow(config_entries.OptionsFlow):
    """Options flow allowing the user to tune the polling interval, limit the
    backfill to the plant's activation date, and toggle the (experimental,
    field-semantics-unconfirmed) generator sensors."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._config_entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            scan_interval = user_input[CONF_SCAN_INTERVAL]
            if scan_interval < MIN_SCAN_INTERVAL:
                errors[CONF_SCAN_INTERVAL] = "scan_interval_too_low"
            else:
                return self.async_create_entry(title="", data=user_input)

        current = self._config_entry.options.get(
            CONF_SCAN_INTERVAL,
            self._config_entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        )
        current_generator = self._config_entry.options.get(
            CONF_ENABLE_GENERATOR_SENSORS, DEFAULT_ENABLE_GENERATOR_SENSORS
        )
        schema = vol.Schema(
            {
                vol.Required(CONF_SCAN_INTERVAL, default=current): vol.All(
                    vol.Coerce(int), vol.Range(min=MIN_SCAN_INTERVAL)
                ),
                vol.Required(
                    CONF_ENABLE_GENERATOR_SENSORS, default=current_generator
                ): bool,
                # A suggested value, unlike a default, can be cleared again.
                vol.Optional(
                    CONF_ACTIVATION_DATE,
                    description={
                        "suggested_value": self._config_entry.options.get(CONF_ACTIVATION_DATE)
                    },
                ): selector.DateSelector(),
            }
        )
        return self.async_show_form(
            step_id="init", data_schema=schema, errors=errors
        )
