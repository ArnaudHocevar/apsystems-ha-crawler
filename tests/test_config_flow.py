"""Tests for changing the password (config_flow.py)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from custom_components.apsystems_cloud_crawler import config_flow
from custom_components.apsystems_cloud_crawler.api import (
    ApsystemsCloudCrawlerAuthError,
    ApsystemsCloudCrawlerConnectionError,
)

ENTRY = SimpleNamespace(data={"username": "someone", "password": "old"})


async def change_password(login_error: Exception | None) -> Mock:
    """Submit the form with a portal that answers with ``login_error``."""
    flow = Mock(spec=config_flow.ApsystemsCloudCrawlerConfigFlow, hass=None)
    with (
        patch.object(config_flow, "async_create_clientsession", return_value=AsyncMock()),
        patch.object(
            config_flow.ApsystemsCloudCrawlerClient, "async_login", side_effect=login_error
        ),
    ):
        await config_flow.ApsystemsCloudCrawlerConfigFlow._async_change_password(
            flow, "reconfigure", ENTRY, {"password": "new"}
        )
    return flow


async def test_accepted_password_is_saved() -> None:
    flow = await change_password(login_error=None)
    flow.async_update_reload_and_abort.assert_called_once_with(
        ENTRY, data_updates={"password": "new"}
    )


@pytest.mark.parametrize(
    ("login_error", "message"),
    [
        (ApsystemsCloudCrawlerAuthError("refused"), "invalid_auth"),
        (ApsystemsCloudCrawlerConnectionError("offline"), "cannot_connect"),
        (RuntimeError("bug"), "unknown"),
    ],
)
async def test_password_is_not_saved_if_the_login_fails(
    login_error: Exception, message: str
) -> None:
    flow = await change_password(login_error)
    flow.async_update_reload_and_abort.assert_not_called()
    assert flow.async_show_form.call_args.kwargs["errors"] == {"base": message}
