"""Persistent store of 15-minute PND intervals.

Recorder statistics only hold whole hours. This store keeps the measured
quarter-hours per local (Europe/Prague) day so that they survive restarts and
can be served by the ``get_intervals`` service and the quarter-hour sensors.

Unknown quarters (missing, invalid or placeholder values) are ``None`` and
never become zeroes. A later download replaces a stored value only with a
valid one; it never erases a value that was already measured.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import logging
import math
from typing import Any, Iterable, Optional

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN, INTERVAL_RETENTION_DAYS
from .coverage import UTC, ZONE, day_grid
from .models import IntervalRecord

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
QUARTERS_PER_HOUR = 4
STREAM_CONSUMPTION = "consumption"
STREAM_PRODUCTION = "production"
STREAMS = (STREAM_CONSUMPTION, STREAM_PRODUCTION)


def day_slots(day: date) -> list[datetime]:
    """Return sorted UTC quarter starts of one local day (92/96/100)."""
    return sorted(day_grid(day))


def average_kw(kwh: Optional[float]) -> Optional[float]:
    """Return average power of a quarter-hour in kW."""
    return None if kwh is None else round(kwh * QUARTERS_PER_HOUR, 4)


def _measured(value: Any) -> Optional[float]:
    """Return a finite float, or None for anything that is not a measurement."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _day_key(value: Any) -> Optional[date]:
    """Parse a stored day key; None when it is not an ISO date."""
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


class PndIntervalStore:
    """Quarter-hour values of one metering point, persisted in HA storage."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        *,
        retention_days: int = INTERVAL_RETENTION_DAYS,
    ) -> None:
        """Initialize the store for one config entry."""
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}_intervals_{entry_id}"
        )
        self.retention_days = retention_days
        self._days: dict[str, dict[str, Any]] = {}
        self._loaded = False
        self._writable = True

    @property
    def loaded(self) -> bool:
        """Return True once stored data were read."""
        return self._loaded

    async def async_load(self) -> None:
        """Load stored days once; a broken file is never overwritten."""
        if self._loaded:
            return
        try:
            data = await self._store.async_load()
        except Exception as err:
            # Keep the file for manual recovery and stop writing over it.
            _LOGGER.error(
                "Stored PND quarter-hour intervals could not be read (%s); "
                "the cache stays read-only until restart",
                type(err).__name__,
            )
            self._writable = False
            data = None
        stored_days = data.get("days") if isinstance(data, dict) else None
        self._days = {}
        if isinstance(stored_days, dict):
            for key, item in stored_days.items():
                entry = self._sanitize_day(key, item)
                if entry is not None:
                    self._days[key] = entry
        self._loaded = True

    @staticmethod
    def _sanitize_day(key: Any, item: Any) -> Optional[dict[str, Any]]:
        """Return a clean stored day or None when its shape does not fit the grid."""
        day = _day_key(key)
        if day is None or not isinstance(item, dict):
            return None
        size = len(day_grid(day))
        entry: dict[str, Any] = {"fetched_at": item.get("fetched_at")}
        for stream in STREAMS:
            values = item.get(stream)
            if not isinstance(values, list) or len(values) != size:
                return None
            entry[stream] = [_measured(value) for value in values]
        if not isinstance(entry["fetched_at"], str):
            entry["fetched_at"] = None
        return entry

    async def async_save(self) -> None:
        """Persist all kept days."""
        if not self._writable:
            return
        await self._store.async_save({"days": self._days})

    def has_day(self, day: date) -> bool:
        """Return True when the day was downloaded at least once."""
        entry = self._days.get(day.isoformat())
        return bool(entry and entry.get("fetched_at"))

    def has_any_production(self) -> bool:
        """Return True when any stored quarter has a measured supply value."""
        return any(
            value is not None
            for entry in self._days.values()
            for value in entry[STREAM_PRODUCTION]
        )

    def merge(
        self,
        intervals: Iterable[IntervalRecord],
        days: Iterable[date],
        *,
        fetched_at: datetime,
    ) -> dict[str, int]:
        """Merge validated UTC records of the downloaded days and return counts."""
        slots_by_day = {day.isoformat(): day_slots(day) for day in sorted(set(days))}
        position = {
            slot: (key, index)
            for key, slots in slots_by_day.items()
            for index, slot in enumerate(slots)
        }
        stamp = fetched_at.astimezone(UTC).isoformat()
        for key, slots in slots_by_day.items():
            entry = self._days.setdefault(
                key, {stream: [None] * len(slots) for stream in STREAMS}
            )
            entry["fetched_at"] = stamp

        seen: dict[str, set[datetime]] = {stream: set() for stream in STREAMS}
        for record in intervals:
            start = record.start_time
            if start.tzinfo is None:
                # coverage.assess() normalizes every accepted record to UTC.
                continue
            start = start.astimezone(UTC)
            found = position.get(start)
            if found is None:
                continue
            key, index = found
            values = (
                (STREAM_CONSUMPTION, record.is_valid_consumption, record.consumption_kwh),
                (STREAM_PRODUCTION, record.is_valid_production, record.production_kwh),
            )
            for stream, valid, raw in values:
                value = _measured(raw) if valid else None
                if value is not None:
                    self._days[key][stream][index] = value
                    seen[stream].add(start)

        self.prune()
        return {
            "interval_count": len(seen[STREAM_CONSUMPTION] | seen[STREAM_PRODUCTION]),
            "consumption_count": len(seen[STREAM_CONSUMPTION]),
            "production_count": len(seen[STREAM_PRODUCTION]),
        }

    def prune(self, today: Optional[date] = None) -> None:
        """Drop days older than the retention window."""
        today = today or datetime.now(ZONE).date()
        oldest = (today - timedelta(days=self.retention_days)).isoformat()
        for key in [key for key in self._days if key < oldest]:
            self._days.pop(key)

    def day_view(self, day: date, *, has_production: bool) -> dict[str, Any]:
        """Return the stored values of one day on its full quarter-hour grid."""
        slots = day_slots(day)
        entry = self._days.get(day.isoformat())
        consumption = list(entry[STREAM_CONSUMPTION]) if entry else [None] * len(slots)
        production = list(entry[STREAM_PRODUCTION]) if entry else [None] * len(slots)
        consumption_count = sum(value is not None for value in consumption)
        production_count = sum(value is not None for value in production)
        complete = bool(entry) and consumption_count == len(slots) and (
            not has_production or production_count == len(slots)
        )
        return {
            "date": day.isoformat(),
            "slots": slots,
            STREAM_CONSUMPTION: consumption,
            STREAM_PRODUCTION: production,
            "expected": len(slots),
            "consumption_count": consumption_count,
            "production_count": production_count,
            "complete": complete,
            "fetched_at": entry.get("fetched_at") if entry else None,
        }

    def day_complete(self, day: date, *, has_production: bool) -> bool:
        """Return True when every quarter of the day is measured."""
        return self.day_view(day, has_production=has_production)["complete"]

    def latest_day(self, stream: str) -> Optional[date]:
        """Return the newest stored day that has a measured value in the stream."""
        for key in sorted(self._days, reverse=True):
            if any(value is not None for value in self._days[key][stream]):
                return date.fromisoformat(key)
        return None

    def build_response(
        self, first: date, last: date, *, has_production: bool
    ) -> dict[str, Any]:
        """Return the service payload for an inclusive range of local days."""
        days_out: list[dict[str, Any]] = []
        intervals: list[dict[str, Any]] = []
        day = first
        while day <= last:
            view = self.day_view(day, has_production=has_production)
            days_out.append({
                key: view[key]
                for key in (
                    "date", "expected", "consumption_count",
                    "production_count", "complete", "fetched_at",
                )
            })
            for index, slot in enumerate(view["slots"]):
                consumption = view[STREAM_CONSUMPTION][index]
                production = view[STREAM_PRODUCTION][index]
                intervals.append({
                    "start_utc": slot.isoformat(),
                    "start_local": slot.astimezone(ZONE).isoformat(),
                    "consumption_kwh": consumption,
                    "consumption_kw": average_kw(consumption),
                    "production_kwh": production,
                    "production_kw": average_kw(production),
                })
            day += timedelta(days=1)
        return {
            "start_date": first.isoformat(),
            "end_date": last.isoformat(),
            "timezone": str(ZONE),
            "interval_minutes": 15,
            "has_production": has_production,
            "days": days_out,
            "intervals": intervals,
        }
