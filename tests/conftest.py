"""Shared fixtures and builders for CEZ PND tests."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import date
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.cez_pnd.const import (
    CLIENT_MODE_HTTP,
    CONF_CLIENT_MODE,
    CONF_EAN,
    CONF_ELM,
    CONF_PASSWORD,
    CONF_USERNAME,
    DOMAIN,
)
from custom_components.cez_pnd.coordinator import CezPndCoordinator
from custom_components.cez_pnd.coverage import QUARTER, day_grid
from custom_components.cez_pnd.models import IntervalRecord, ParsedPndData, SyncResult

pytest_plugins = "pytest_homeassistant_custom_component"

# Fake identifiers and credentials; nothing here reaches a real portal.
TEST_EAN = "859182400000000001"
TEST_ELM = "00000001"

Value = float | Callable[[date, int], float | None] | None


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: Any) -> None:
    """Load integrations from custom_components in every test."""
    return


def _value(spec: Value, day: date, index: int) -> float | None:
    return spec(day, index) if callable(spec) else spec


def build_parsed(
    days: Iterable[date],
    *,
    consumption: Value = 0.25,
    production: Value = 0.1,
    has_production: bool = True,
) -> ParsedPndData:
    """Build parser output for full local days; None marks an invalid quarter.

    Without production the -A report is absent, as for a point with no supply.
    """
    intervals: list[IntervalRecord] = []
    slots: dict[str, list[tuple[Any, Any, str]]] = {"+A": [], "-A": []}
    for day in days:
        for index, start in enumerate(sorted(day_grid(day))):
            end = start + QUARTER
            cons = _value(consumption, day, index)
            prod = _value(production, day, index) if has_production else None
            intervals.append(
                IntervalRecord(
                    start_time=start,
                    end_time=end,
                    consumption_kwh=0.0 if cons is None else cons,
                    production_kwh=0.0 if prod is None else prod,
                    is_valid_consumption=cons is not None,
                    is_valid_production=prod is not None,
                )
            )
            slots["+A"].append((start, end, "valid" if cons is not None else "placeholder"))
            if has_production:
                slots["-A"].append((start, end, "valid" if prod is not None else "placeholder"))
    if not has_production:
        del slots["-A"]
    return ParsedPndData(intervals=intervals, raw_slots=slots, has_production=has_production)


def mock_pipeline(coordinator: CezPndCoordinator, parsed: ParsedPndData) -> None:
    """Replace portal, parser and Recorder import; keep the real coordinator flow."""
    scraper = MagicMock()
    scraper.download_yesterday_data.return_value = {}
    scraper.download_custom_range.return_value = {}
    scraper.app_version = "PND 2.0"
    scraper.last_debug_artifacts = []
    coordinator.scraper = scraper
    coordinator.parser = MagicMock()
    coordinator.parser.parse.return_value = parsed
    coordinator.stats_manager.async_import = AsyncMock(
        return_value={"consumption": {"submitted": 24}}
    )


@pytest.fixture
def config_entry() -> MockConfigEntry:
    """Config entry with fake credentials."""
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=TEST_EAN,
        data={
            CONF_USERNAME: "user@example.invalid",
            CONF_PASSWORD: "not-a-real-password",
            CONF_EAN: TEST_EAN,
            CONF_ELM: TEST_ELM,
            CONF_CLIENT_MODE: CLIENT_MODE_HTTP,
        },
        entry_id="test_entry",
    )


@pytest.fixture
async def setup_entry(hass, config_entry: MockConfigEntry) -> MockConfigEntry:
    """Set up the entry without contacting PND during the first refresh."""
    config_entry.add_to_hass(hass)
    with patch.object(
        CezPndCoordinator,
        "_async_update_data",
        AsyncMock(return_value=SyncResult(status="OK")),
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    yield config_entry
    await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
