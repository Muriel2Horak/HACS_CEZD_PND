"""Service get_intervals, event cez_pnd_intervals_updated and quarter-hour sensors."""
from __future__ import annotations

from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
)

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import entity_registry as er

from custom_components.cez_pnd.const import (
    DOMAIN,
    EVENT_INTERVALS_UPDATED,
    SERVICE_GET_INTERVALS,
)
from custom_components.cez_pnd.coordinator import CezPndCoordinator
from custom_components.cez_pnd.coverage import assess
from custom_components.cez_pnd.models import SyncResult

from .conftest import TEST_EAN, build_parsed, mock_pipeline

TODAY = "2026-12-12T10:00:00+01:00"
YESTERDAY = date(2026, 12, 11)


@pytest.fixture(autouse=True)
def _frozen_today(freezer) -> None:
    freezer.move_to(TODAY)


def _coordinator(entry: MockConfigEntry) -> CezPndCoordinator:
    return entry.runtime_data


async def _store_days(coordinator: CezPndCoordinator, days: list[date], **values) -> None:
    """Put downloaded days into the store as a finished sync would."""
    parsed = build_parsed(days, **values)
    assess(parsed, days, require_production=True)
    await coordinator.interval_store.async_load()
    coordinator.interval_store.merge(
        parsed.intervals, days, fetched_at=datetime.now(timezone.utc)
    )
    await coordinator.interval_store.async_save()


async def _call(hass: HomeAssistant, **data) -> dict:
    return await hass.services.async_call(
        DOMAIN, SERVICE_GET_INTERVALS, data, blocking=True, return_response=True
    )


def _sensor_id(hass: HomeAssistant, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{TEST_EAN}_{key}")
    assert entity_id
    return entity_id


async def test_cached_day_is_served_without_download(hass, setup_entry) -> None:
    """A stored day comes from the store; PND is not contacted."""
    coordinator = _coordinator(setup_entry)
    await _store_days(coordinator, [YESTERDAY], consumption=0.3, production=0.05)

    with patch.object(coordinator, "async_fetch_range", AsyncMock()) as fetch:
        response = await _call(hass)

    fetch.assert_not_called()
    assert response["ean"] == TEST_EAN
    assert response["start_date"] == response["end_date"] == "2026-12-11"
    assert response["timezone"] == "Europe/Prague"
    assert response["interval_minutes"] == 15
    assert response["fetched"] is False
    assert response["fetch_error"] is None
    assert len(response["intervals"]) == 96
    assert response["intervals"][0] == {
        "start_utc": "2026-12-10T23:00:00+00:00",
        "start_local": "2026-12-11T00:00:00+01:00",
        "consumption_kwh": 0.3,
        "consumption_kw": 1.2,
        "production_kwh": 0.05,
        "production_kw": 0.2,
    }
    assert response["days"][0]["complete"] is True


async def test_missing_days_are_downloaded_once(hass, setup_entry) -> None:
    """Only past days never stored are downloaded, as one contiguous range."""
    coordinator = _coordinator(setup_entry)
    await _store_days(coordinator, [date(2026, 12, 9)])

    async def fake_fetch(date_range: str) -> None:
        await _store_days(coordinator, [date(2026, 12, 10), YESTERDAY])

    with patch.object(coordinator, "async_fetch_range", AsyncMock(side_effect=fake_fetch)) as fetch:
        response = await _call(
            hass, ean=TEST_EAN, start_date="2026-12-09", end_date="2026-12-12"
        )
        fetch.assert_awaited_once_with("10.12.2026 - 11.12.2026")

        # Everything up to yesterday is stored now; today is never downloaded.
        again = await _call(hass, date_range="09.12.2026 - 12.12.2026")
        assert fetch.await_count == 1

    assert response["fetched"] is True
    assert [day["date"] for day in response["days"]] == [
        "2026-12-09", "2026-12-10", "2026-12-11", "2026-12-12",
    ]
    assert [day["complete"] for day in response["days"]] == [True, True, True, False]
    assert response["days"][3]["fetched_at"] is None
    assert len(response["intervals"]) == 4 * 96
    assert again["fetched"] is False
    assert again["intervals"] == response["intervals"]


async def test_incomplete_stored_day_is_left_to_the_retry_schedule(hass, setup_entry) -> None:
    """A stored but incomplete day is not downloaded again without refresh."""
    coordinator = _coordinator(setup_entry)
    await _store_days(coordinator, [YESTERDAY], consumption=lambda d, i: None if i > 40 else 0.1)

    with patch.object(coordinator, "async_fetch_range", AsyncMock()) as fetch:
        response = await _call(hass)

    fetch.assert_not_called()
    assert response["days"][0]["consumption_count"] == 41
    assert response["days"][0]["complete"] is False


async def test_fetch_false_reads_only_the_store(hass, setup_entry) -> None:
    """fetch: false never contacts PND, even for days that were never stored."""
    coordinator = _coordinator(setup_entry)
    await _store_days(coordinator, [YESTERDAY])

    with patch.object(coordinator, "async_fetch_range", AsyncMock()) as fetch:
        response = await _call(
            hass, start_date="2026-11-01", end_date="2026-12-31", fetch=False
        )

    fetch.assert_not_called()
    assert response["fetched"] is False
    assert response["fetch_error"] is None
    assert len(response["days"]) == 61
    stored = [day["date"] for day in response["days"] if day["fetched_at"]]
    assert stored == ["2026-12-11"]


async def test_two_whole_months_are_served_and_downloaded_in_two_parts(hass, setup_entry) -> None:
    """62 days fit one call; downloads stay within the fetch_data limit."""
    coordinator = _coordinator(setup_entry)

    with patch.object(coordinator, "async_fetch_range", AsyncMock()) as fetch:
        response = await _call(hass, start_date="2026-07-01", end_date="2026-08-31")

    assert [call.args for call in fetch.await_args_list] == [
        ("01.07.2026 - 30.08.2026",),
        ("31.08.2026 - 31.08.2026",),
    ]
    assert response["fetched"] is True
    assert len(response["days"]) == 62
    assert len(response["intervals"]) == 62 * 96


async def test_point_without_supply_returns_null_production(hass, setup_entry) -> None:
    """Without a -A profile supply is unknown (null), never 0."""
    coordinator = _coordinator(setup_entry)
    mock_pipeline(coordinator, build_parsed([YESTERDAY], has_production=False))
    await coordinator.async_fetch_range("11.12.2026 - 11.12.2026")

    response = await _call(hass, fetch=False)

    assert response["has_production"] is False
    assert {item["production_kwh"] for item in response["intervals"]} == {None}
    assert {item["production_kw"] for item in response["intervals"]} == {None}
    assert response["days"][0]["production_count"] == 0
    assert response["days"][0]["complete"] is True


async def test_quarter_sums_match_the_hourly_statistic_input(hass, setup_entry) -> None:
    """The four stored quarters of an hour add up to what the importer sums."""
    coordinator = _coordinator(setup_entry)
    values = [0.0123, 0.4567, 0.0001, 1.2345]
    mock_pipeline(coordinator, build_parsed([YESTERDAY], consumption=lambda d, i: values[i % 4]))
    await coordinator.async_fetch_range("11.12.2026 - 11.12.2026")

    imported = coordinator.stats_manager.async_import.await_args.args[0].intervals
    response = await _call(hass, fetch=False)

    first_hour = [item["consumption_kwh"] for item in response["intervals"][:4]]
    assert first_hour == [record.consumption_kwh for record in imported[:4]]
    assert round(sum(first_hour), 4) == 1.7036


async def test_refresh_downloads_stored_days_again(hass, setup_entry) -> None:
    """refresh: true downloads the whole past part of the range."""
    coordinator = _coordinator(setup_entry)
    await _store_days(coordinator, [date(2026, 12, 10), YESTERDAY])

    with patch.object(coordinator, "async_fetch_range", AsyncMock()) as fetch:
        response = await _call(
            hass, date_range="10.12.2026 - 12.12.2026", refresh=True
        )

    fetch.assert_awaited_once_with("10.12.2026 - 11.12.2026")
    assert response["fetched"] is True


async def test_failed_download_returns_cache_with_error(hass, setup_entry) -> None:
    """Without refresh a failed download still answers from the store."""
    coordinator = _coordinator(setup_entry)
    error = HomeAssistantError("Synchronization is already in progress")

    with patch.object(coordinator, "async_fetch_range", AsyncMock(side_effect=error)):
        response = await _call(hass)

    assert response["fetched"] is False
    assert response["fetch_error"] == "Synchronization is already in progress"
    assert all(item["consumption_kwh"] is None for item in response["intervals"])
    assert response["days"][0]["fetched_at"] is None


async def test_failed_refresh_raises(hass, setup_entry) -> None:
    """An explicit refresh reports the download failure."""
    coordinator = _coordinator(setup_entry)
    error = HomeAssistantError("Fetch custom range failed")

    with (
        patch.object(coordinator, "async_fetch_range", AsyncMock(side_effect=error)),
        pytest.raises(HomeAssistantError, match="Fetch custom range failed"),
    ):
        await _call(hass, refresh=True)


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"date_range": "01.12.2026 - 02.12.2026", "start_date": "2026-12-01"}, "ne obojí"),
        ({"start_date": "2026-12-01"}, "datum od i datum do"),
        ({"date_range": "01.07.2026 - 01.09.2026"}, "61 dní"),
        ({"start_date": "2026-07-01", "end_date": "2026-09-01"}, "61 dní"),
        ({"fetch": False, "refresh": True}, "nelze použít"),
        ({"date_range": "02.12.2026 - 01.12.2026"}, "nesmí být po"),
        ({"date_range": "2026-12-01"}, "Neplatný formát"),
        ({"ean": "123"}, "18 číslic"),
    ],
)
async def test_invalid_parameters_are_rejected(hass, setup_entry, data, message) -> None:
    """The same validation as fetch_data applies."""
    with pytest.raises(ServiceValidationError, match=message):
        await _call(hass, **data)


async def test_unknown_ean_is_rejected(hass, setup_entry) -> None:
    """An EAN of no configured point is an error, not another point's data."""
    with pytest.raises(HomeAssistantError, match="No CEZ PND integration found"):
        await _call(hass, ean="859182400000000002")


async def test_service_is_admin_only(hass, setup_entry, hass_read_only_user) -> None:
    """Like fetch_data, the service can download and is limited to admins."""
    from homeassistant.core import Context

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, SERVICE_GET_INTERVALS, {}, blocking=True, return_response=True,
            context=Context(user_id=hass_read_only_user.id),
        )


async def test_dst_days_return_92_and_100_quarters(hass, setup_entry) -> None:
    """Change-of-time days keep their true number of quarter-hours."""
    coordinator = _coordinator(setup_entry)
    spring, autumn = date(2026, 3, 29), date(2026, 10, 25)
    await _store_days(coordinator, [spring, autumn])

    with patch.object(coordinator, "async_fetch_range", AsyncMock()) as fetch:
        spring_response = await _call(hass, date_range="29.03.2026 - 29.03.2026")
        autumn_response = await _call(hass, start_date="2026-10-25", end_date="2026-10-25")

    fetch.assert_not_called()
    assert len(spring_response["intervals"]) == 92
    assert spring_response["days"][0]["expected"] == 92
    assert len(autumn_response["intervals"]) == 100
    assert autumn_response["days"][0]["expected"] == 100
    starts = [item["start_utc"] for item in autumn_response["intervals"]]
    assert len(set(starts)) == 100


async def test_range_download_stores_quarters_and_fires_event(hass, setup_entry) -> None:
    """fetch_data's pipeline persists quarters, fires the event and feeds sensors."""
    coordinator = _coordinator(setup_entry)
    days = [date(2026, 12, 10), YESTERDAY]
    mock_pipeline(
        coordinator,
        build_parsed(days, consumption=0.25, production=lambda d, i: None if d == YESTERDAY and i > 80 else 0.1),
    )
    events = async_capture_events(hass, EVENT_INTERVALS_UPDATED)

    await coordinator.async_fetch_range("10.12.2026 - 11.12.2026")
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data == {
        "entry_id": setup_entry.entry_id,
        "ean": TEST_EAN,
        "start_date": "2026-12-10",
        "end_date": "2026-12-11",
        "interval_count": 192,
        "consumption_count": 192,
        "production_count": 96 + 81,
        "complete_dates": ["2026-12-10"],
        "status": "PARTIAL",
    }
    response = await _call(hass, date_range="10.12.2026 - 11.12.2026")
    assert response["fetched"] is False
    assert response["intervals"][96 + 81]["production_kwh"] is None

    consumption = hass.states.get(_sensor_id(hass, "quarter_hour_consumption"))
    assert consumption.state == "24.0"
    assert consumption.attributes["date"] == "2026-12-11"
    assert consumption.attributes["complete"] is True
    assert len(consumption.attributes["intervals"]) == 96
    assert consumption.attributes["intervals"][0] == {
        "start": "2026-12-11T00:00:00+01:00", "kwh": 0.25, "kw": 1.0,
    }
    production = hass.states.get(_sensor_id(hass, "quarter_hour_production"))
    assert production.attributes["complete"] is False
    assert production.attributes["valid_count"] == 81
    assert production.attributes["intervals"][95] == {
        "start": "2026-12-11T23:45:00+01:00", "kwh": None, "kw": None,
    }
    assert "intervals" in consumption.state_info["unrecorded_attributes"]


async def test_daily_refresh_stores_quarters_and_fires_event(hass, setup_entry) -> None:
    """The scheduled sync of yesterday stores and announces its quarters too."""
    coordinator = _coordinator(setup_entry)
    mock_pipeline(coordinator, build_parsed([YESTERDAY]))
    events = async_capture_events(hass, EVENT_INTERVALS_UPDATED)

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert [event.data["start_date"] for event in events] == ["2026-12-11"]
    assert events[0].data["complete_dates"] == ["2026-12-11"]
    assert coordinator.interval_store.has_day(YESTERDAY)


async def test_store_failure_does_not_fail_the_sync(hass, setup_entry) -> None:
    """Statistics import keeps working when the quarter store cannot be written."""
    coordinator = _coordinator(setup_entry)
    mock_pipeline(coordinator, build_parsed([YESTERDAY]))
    events = async_capture_events(hass, EVENT_INTERVALS_UPDATED)

    with patch.object(
        coordinator.interval_store, "async_save", AsyncMock(side_effect=OSError("disk full"))
    ):
        result = await coordinator.async_fetch_range("11.12.2026 - 11.12.2026")
    await hass.async_block_till_done()

    assert result.status == "OK"
    coordinator.stats_manager.async_import.assert_awaited_once()
    assert events == []


async def test_failed_download_fires_no_event(hass, setup_entry) -> None:
    """Only successful downloads are announced."""
    coordinator = _coordinator(setup_entry)
    mock_pipeline(coordinator, build_parsed([YESTERDAY]))
    coordinator.scraper.download_custom_range.side_effect = TimeoutError
    events = async_capture_events(hass, EVENT_INTERVALS_UPDATED)

    with pytest.raises(HomeAssistantError):
        await coordinator.async_fetch_range("11.12.2026 - 11.12.2026")
    await hass.async_block_till_done()

    assert events == []
    assert not coordinator.interval_store.has_day(YESTERDAY)


async def test_sensors_restore_from_storage_after_restart(
    hass, hass_storage, config_entry
) -> None:
    """Quarter-hour sensors show stored data before any new download."""
    values = [0.5] * 92
    values[0] = None
    hass_storage["cez_pnd_intervals_test_entry"] = {
        "version": 1,
        "key": "cez_pnd_intervals_test_entry",
        "data": {"days": {"2026-03-29": {
            "consumption": values,
            "production": [0.0] * 92,
            "fetched_at": "2026-03-30T05:00:00+00:00",
        }}},
    }
    config_entry.add_to_hass(hass)
    with patch.object(
        CezPndCoordinator, "_async_update_data", AsyncMock(return_value=SyncResult(status="OK"))
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    state = hass.states.get(_sensor_id(hass, "quarter_hour_consumption"))
    assert state.state == "45.5"
    assert state.attributes["date"] == "2026-03-29"
    assert state.attributes["expected"] == 92
    assert state.attributes["valid_count"] == 91
    assert state.attributes["complete"] is False
    assert state.attributes["fetched_at"] == "2026-03-30T05:00:00+00:00"
    assert len(state.attributes["intervals"]) == 92
    assert hass.states.get(_sensor_id(hass, "quarter_hour_production")).state == "0.0"


async def test_service_is_removed_with_the_other_services(hass, setup_entry) -> None:
    """get_intervals is unregistered together with fetch_data."""
    from custom_components.cez_pnd.const import SERVICE_FETCH_DATA
    from custom_components.cez_pnd.services import async_unload_services

    assert hass.services.has_service(DOMAIN, SERVICE_GET_INTERVALS)
    await hass.config_entries.async_unload(setup_entry.entry_id)
    await hass.async_block_till_done()
    # Entry unload leaves services to this helper once no entry is active.
    await async_unload_services(hass)

    assert not hass.services.has_service(DOMAIN, SERVICE_FETCH_DATA)
    assert not hass.services.has_service(DOMAIN, SERVICE_GET_INTERVALS)
