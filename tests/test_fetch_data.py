"""fetch_data keeps its behavior after the shared date-range helper was extracted."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.exceptions import ServiceValidationError

from custom_components.cez_pnd.const import DOMAIN, SERVICE_FETCH_DATA


async def _fetch(hass, **data) -> None:
    await hass.services.async_call(DOMAIN, SERVICE_FETCH_DATA, data, blocking=True)


async def test_dates_become_the_legacy_range(hass, setup_entry) -> None:
    coordinator = setup_entry.runtime_data
    with patch.object(coordinator, "async_fetch_range", AsyncMock()) as fetch:
        await _fetch(hass, start_date="2026-12-01", end_date="2026-12-03")
        await _fetch(hass, date_range="01.12.2026 - 03.12.2026")
    assert [call.args for call in fetch.await_args_list] == [
        ("01.12.2026 - 03.12.2026",),
        ("01.12.2026 - 03.12.2026",),
    ]


async def test_no_dates_refreshes_yesterday(hass, setup_entry) -> None:
    coordinator = setup_entry.runtime_data
    with (
        patch.object(coordinator, "async_fetch_range", AsyncMock()) as fetch,
        patch.object(coordinator, "async_request_refresh", AsyncMock()) as refresh,
    ):
        await _fetch(hass)
    fetch.assert_not_called()
    refresh.assert_awaited_once()


@pytest.mark.parametrize(
    "data",
    [
        {"date_range": "01.12.2026 - 02.12.2026", "end_date": "2026-12-02"},
        {"end_date": "2026-12-02"},
        {"date_range": "01.01.2026 - 01.12.2026"},
        # get_intervals reads two whole months; fetch_data keeps its 60-day limit.
        {"start_date": "2026-07-01", "end_date": "2026-08-31"},
    ],
)
async def test_invalid_ranges_are_rejected(hass, setup_entry, data) -> None:
    coordinator = setup_entry.runtime_data
    with (
        patch.object(coordinator, "async_fetch_range", AsyncMock()) as fetch,
        pytest.raises(ServiceValidationError),
    ):
        await _fetch(hass, **data)
    fetch.assert_not_called()
