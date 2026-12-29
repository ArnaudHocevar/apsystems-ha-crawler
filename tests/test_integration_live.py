"""Manual, real-site end-to-end validation for the APSystems Cloud Crawler integration.

This test is NOT run as part of normal CI/test runs - it is marked
``@pytest.mark.integration`` and additionally skipped unless the
``RUN_APSYSTEMS_INTEGRATION_TEST`` environment variable is set, because it
makes real network calls to the APsystems EMA portal with real credentials.

Run it manually with:

    RUN_APSYSTEMS_INTEGRATION_TEST=1 pytest tests/test_integration_live.py -v -s

The login is read from ``tests/live_credentials.json``, which git ignores.
To create it, copy ``tests/live_credentials.sample.json`` and fill it in.
Never write a real login in a file that git tracks.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path

import aiohttp
import pytest

from custom_components.apsystems_cloud_crawler.api import ApsystemsCloudCrawlerClient
from custom_components.apsystems_cloud_crawler.statistics import _hour_start

CREDENTIALS_FILE = Path(__file__).parent / "live_credentials.json"

pytestmark = pytest.mark.integration

requires_live_env = pytest.mark.skipif(
    not os.environ.get("RUN_APSYSTEMS_INTEGRATION_TEST"),
    reason=(
        "Set RUN_APSYSTEMS_INTEGRATION_TEST=1 to run this manual, "
        "real-network integration test."
    ),
)


@requires_live_env
async def test_live_login_and_endpoints() -> None:
    if not CREDENTIALS_FILE.exists():
        pytest.fail(f"{CREDENTIALS_FILE} is missing, see the top of this test file")
    login: dict[str, str] = json.loads(CREDENTIALS_FILE.read_text(encoding="utf-8"))

    async with aiohttp.ClientSession() as session:
        client = ApsystemsCloudCrawlerClient(session, login["username"], login["password"])

        await client.async_login()

        control_info = await client.async_get_control_info()
        assert "lastReportTime" in control_info
        print("control_info:", control_info)

        storage_summary = await client.async_get_storage_summary()
        assert "DE0" in storage_summary
        print("storage_summary:", storage_summary)

        dashboard_summary = await client.async_get_dashboard_summary()
        assert "pvLifetimeEnergy" in dashboard_summary
        print("dashboard_summary:", dashboard_summary)

        strategy_info = await client.async_get_strategy_info()
        print("strategy_info:", strategy_info)

        system_strategy = await client.async_get_system_strategy()
        print("system_strategy:", system_strategy)

        abd = json.loads(control_info.get("ABD") or "[]")
        if abd:
            ecu_dev_id = abd[0]["ABID"]
            generator_data = await client.async_get_generator_data(ecu_dev_id)
            print("generator_data:", generator_data)
            generator_realtime = await client.async_get_generator_realtime(ecu_dev_id)
            print("generator_realtime:", generator_realtime)

        # Raises ValueError if the portal does not encode local time as UTC+8.
        yesterday = datetime.now().astimezone().date() - timedelta(days=1)
        batch = await client.async_get_power_on_current_day_batch(f"{yesterday:%Y%m%d}")
        assert batch is not None
        hours = [_hour_start(ts_millis, yesterday) for ts_millis in batch["time"]]
        print("yesterday's portal data covers", hours[0], "to", hours[-1])
