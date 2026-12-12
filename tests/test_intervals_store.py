"""Persistent quarter-hour store: grid, merge rules, DST days and retention."""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from custom_components.cez_pnd.coverage import assess
from custom_components.cez_pnd.intervals import PndIntervalStore

from .conftest import build_parsed

FETCHED = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
SPRING_DST = date(2026, 3, 29)  # 92 quarter-hours
AUTUMN_DST = date(2026, 10, 25)  # 100 quarter-hours
NORMAL_DAY = date(2026, 12, 11)  # 96 quarter-hours


@pytest.fixture(autouse=True)
def _frozen_today(freezer) -> None:
    """Retention is relative to today; keep the test days inside it."""
    freezer.move_to("2026-12-12T10:00:00+01:00")


def _merged(store: PndIntervalStore, days: list[date], **values) -> dict[str, int]:
    parsed = build_parsed(days, **values)
    assess(parsed, days, require_production=True)
    return store.merge(parsed.intervals, days, fetched_at=FETCHED)


async def test_normal_day_grid_and_counts(hass) -> None:
    """A full day stores 96 quarters with kWh and average kW."""
    store = PndIntervalStore(hass, "entry")
    await store.async_load()

    counts = _merged(store, [NORMAL_DAY], consumption=0.25, production=0.1)

    assert counts == {"interval_count": 96, "consumption_count": 96, "production_count": 96}
    response = store.build_response(NORMAL_DAY, NORMAL_DAY, has_production=True)
    assert len(response["intervals"]) == 96
    first = response["intervals"][0]
    assert first == {
        "start_utc": "2026-12-10T23:00:00+00:00",
        "start_local": "2026-12-11T00:00:00+01:00",
        "consumption_kwh": 0.25,
        "consumption_kw": 1.0,
        "production_kwh": 0.1,
        "production_kw": 0.4,
    }
    assert response["days"] == [{
        "date": "2026-12-11",
        "expected": 96,
        "consumption_count": 96,
        "production_count": 96,
        "complete": True,
        "fetched_at": "2026-12-12T05:00:00+00:00",
    }]


async def test_spring_dst_day_has_92_quarters(hass) -> None:
    """The day clocks move forward has no 02:00-02:59 local quarters."""
    store = PndIntervalStore(hass, "entry")
    await store.async_load()

    counts = _merged(store, [SPRING_DST])

    assert counts["interval_count"] == 92
    response = store.build_response(SPRING_DST, SPRING_DST, has_production=True)
    local = [item["start_local"] for item in response["intervals"]]
    assert len(local) == 92
    assert response["days"][0]["expected"] == 92
    assert response["days"][0]["complete"] is True
    assert local[7] == "2026-03-29T01:45:00+01:00"
    assert local[8] == "2026-03-29T03:00:00+02:00"
    assert not any("T02:" in value for value in local)


async def test_autumn_dst_day_has_100_quarters(hass) -> None:
    """The day clocks move back has the 02:00 local hour twice, distinct in UTC."""
    store = PndIntervalStore(hass, "entry")
    await store.async_load()

    counts = _merged(store, [AUTUMN_DST], consumption=lambda day, index: index / 1000)

    assert counts["consumption_count"] == 100
    response = store.build_response(AUTUMN_DST, AUTUMN_DST, has_production=True)
    intervals = response["intervals"]
    assert len(intervals) == 100
    twice = [item for item in intervals if item["start_local"].startswith("2026-10-25T02:00")]
    assert [item["start_local"] for item in twice] == [
        "2026-10-25T02:00:00+02:00",
        "2026-10-25T02:00:00+01:00",
    ]
    assert [item["start_utc"] for item in twice] == [
        "2026-10-25T00:00:00+00:00",
        "2026-10-25T01:00:00+00:00",
    ]
    # Every quarter keeps its own value, the repeated hour is not merged.
    assert [item["consumption_kwh"] for item in intervals] == [i / 1000 for i in range(100)]


async def test_unknown_quarters_are_null_not_zero(hass) -> None:
    """Invalid or missing values stay unknown and the day is incomplete."""
    store = PndIntervalStore(hass, "entry")
    await store.async_load()

    counts = _merged(
        store, [NORMAL_DAY],
        consumption=lambda day, index: None if index == 5 else 0.2,
        production=lambda day, index: None if index >= 90 else 0.0,
    )

    assert counts == {"interval_count": 96, "consumption_count": 95, "production_count": 90}
    response = store.build_response(NORMAL_DAY, NORMAL_DAY, has_production=True)
    assert response["intervals"][5]["consumption_kwh"] is None
    assert response["intervals"][5]["consumption_kw"] is None
    assert response["intervals"][95]["production_kwh"] is None
    assert response["intervals"][0]["production_kwh"] == 0.0
    assert response["days"][0]["complete"] is False
    # Without a supply profile only consumption decides completeness.
    assert store.day_complete(NORMAL_DAY, has_production=False) is False


async def test_later_download_fills_gaps_but_never_erases(hass) -> None:
    """A valid value replaces the stored one; an unknown value keeps it."""
    store = PndIntervalStore(hass, "entry")
    await store.async_load()
    _merged(store, [NORMAL_DAY], consumption=lambda day, index: None if index == 3 else 0.2)

    _merged(
        store, [NORMAL_DAY],
        consumption=lambda day, index: 0.3 if index in (3, 4) else None,
    )

    values = [item["consumption_kwh"] for item in
              store.build_response(NORMAL_DAY, NORMAL_DAY, has_production=False)["intervals"]]
    assert values[3] == 0.3  # gap filled
    assert values[4] == 0.3  # corrected
    assert values[0] == 0.2  # kept although the new download had no value
    assert store.day_complete(NORMAL_DAY, has_production=False) is True


async def test_downloaded_day_without_data_is_marked_fetched(hass) -> None:
    """A day PND returned nothing for is remembered as downloaded, all unknown."""
    store = PndIntervalStore(hass, "entry")
    await store.async_load()

    counts = store.merge([], [NORMAL_DAY], fetched_at=FETCHED)

    assert counts["interval_count"] == 0
    assert store.has_day(NORMAL_DAY)
    assert not store.has_day(date(2026, 12, 10))
    day = store.build_response(NORMAL_DAY, NORMAL_DAY, has_production=True)["days"][0]
    assert day["consumption_count"] == 0
    assert day["complete"] is False


async def test_store_survives_restart(hass, hass_storage) -> None:
    """Saved quarters are read back by a new store instance."""
    store = PndIntervalStore(hass, "entry")
    await store.async_load()
    _merged(store, [SPRING_DST, NORMAL_DAY])
    await store.async_save()

    saved = hass_storage["cez_pnd_intervals_entry"]["data"]["days"]
    assert len(saved["2026-03-29"]["consumption"]) == 92
    assert len(saved["2026-12-11"]["production"]) == 96

    reloaded = PndIntervalStore(hass, "entry")
    await reloaded.async_load()
    assert reloaded.build_response(SPRING_DST, NORMAL_DAY, has_production=True) == \
        store.build_response(SPRING_DST, NORMAL_DAY, has_production=True)


async def test_malformed_stored_days_are_ignored(hass, hass_storage) -> None:
    """Days that do not fit their grid are dropped; others load cleaned."""
    hass_storage["cez_pnd_intervals_entry"] = {
        "version": 1,
        "key": "cez_pnd_intervals_entry",
        "data": {"days": {
            "2026-12-11": {"consumption": [0.1] * 95, "production": [0.0] * 96},
            "not-a-date": {"consumption": [], "production": []},
            "2026-12-10": {
                "consumption": ["x", True, float("nan")] + [0.1] * 93,
                "production": [None] * 96,
                "fetched_at": "2026-12-11T05:00:00+00:00",
            },
        }},
    }
    store = PndIntervalStore(hass, "entry")
    await store.async_load()

    assert not store.has_day(date(2026, 12, 11))
    day = store.day_view(date(2026, 12, 10), has_production=False)
    assert day["consumption"][:4] == [None, None, None, 0.1]
    assert day["consumption_count"] == 93


async def test_retention_drops_old_days(hass) -> None:
    """Only the retention window is kept when new data are merged."""
    store = PndIntervalStore(hass, "entry", retention_days=400)
    await store.async_load()
    old, kept = date(2025, 11, 1), date(2025, 11, 9)
    store.merge([], [old, kept], fetched_at=FETCHED)

    store.prune(today=date(2026, 12, 12))

    assert not store.has_day(old)
    assert store.has_day(kept)


async def test_latest_day_per_stream(hass) -> None:
    """Sensors pick the newest day that has a value in their own stream."""
    store = PndIntervalStore(hass, "entry")
    await store.async_load()
    _merged(store, [date(2026, 12, 10)], production=0.1)
    _merged(store, [NORMAL_DAY], production=None)

    assert store.latest_day("consumption") == NORMAL_DAY
    assert store.latest_day("production") == date(2026, 12, 10)
