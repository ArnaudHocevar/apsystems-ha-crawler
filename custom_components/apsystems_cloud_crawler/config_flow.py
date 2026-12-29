"""Config flow for the APSystems Cloud Crawler integration."""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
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


async def _async_check_login(
    hass: HomeAssistant, username: str, password: str, base_url: str
) -> dict[str, str]:
    """Log in to the portal and return the form's errors, empty if it worked.

    Uses its own session, so that its cookies cannot log out a running entry.
    """
    session = async_create_clientsession(hass)
    try:
        client = ApsystemsCloudCrawlerClient(session, username, password, base_url=base_url)
        await client.async_login()
    except ApsystemsCloudCrawlerAuthError:
        return {"base": "invalid_auth"}
    except ApsystemsCloudCrawlerConnectionError:
        return {"base": "cannot_connect"}
    except Exception:  # pylint: disable=broad-except
        _LOGGER.exception("Unexpected error while checking the login")
        return {"base": "unknown"}
    finally:
        await session.close()
    return {}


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

            errors = await _async_check_login(self.hass, username, password, base_url)
            if not errors:
                return self.async_create_entry(
                    title=username, data={**user_input, CONF_BASE_URL: base_url}
                )

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_DATA_SCHEMA, errors=errors
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the password from the integration's menu."""
        return await self._async_change_password(
            "reconfigure", self._get_reconfigure_entry(), user_input
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Started by Home Assistant when the portal refuses the stored login."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the new password."""
        return await self._async_change_password(
            "reauth_confirm", self._get_reauth_entry(), user_input
        )

    async def _async_change_password(
        self, step_id: str, entry: ConfigEntry, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        """Show the password form, and save the password once the portal accepts it.

        The username cannot be changed: it identifies the entry, and another
        account would mix two plants in the same sensors and history.
        """
        username = entry.data[CONF_USERNAME]
        errors: dict[str, str] = {}
        if user_input is not None:
            password = user_input[CONF_PASSWORD]
            base_url = entry.data.get(CONF_BASE_URL, DEFAULT_BASE_URL)
            errors = await _async_check_login(self.hass, username, password, base_url)
            if not errors:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: password}
                )
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): str}),
            description_placeholders={"username": username},
            errors=errors,
        )

    @staticmethod
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> ApsystemsCloudCrawlerOptionsFlow:
        return ApsystemsCloudCrawlerOptionsFlow(config_entry)


class ApsystemsCloudCrawlerOptionsFlow(config_entries.OptionsFlowWithReload):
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
