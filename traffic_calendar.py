"""Shared Bengaluru workday calendar for the traffic reports and demo."""

from functools import cache

from holidays import India

import config

# Karnataka's general holidays in DPAR 16 HHL 2025, including the weekend dates in Note 1.
_KARNATAKA_2026 = frozenset({
    "2026-01-15", "2026-01-26", "2026-02-15", "2026-03-19", "2026-03-21",
    "2026-03-31", "2026-04-03", "2026-04-14", "2026-04-20", "2026-05-01",
    "2026-05-28", "2026-06-26", "2026-08-15", "2026-08-26", "2026-09-14",
    "2026-10-02", "2026-10-10", "2026-10-20", "2026-10-21", "2026-10-25",
    "2026-11-01", "2026-11-08", "2026-11-10", "2026-11-27", "2026-12-25",
})


@cache
def _holiday_dates(year):
    if year == 2026:
        return _KARNATAKA_2026
    return frozenset(day.isoformat() for day in India(subdiv="KA", years=year))


def is_holiday(day):
    iso = day.isoformat()
    if iso in config.WORKDAY_OVERRIDES:
        return not config.WORKDAY_OVERRIDES[iso]
    return iso in _holiday_dates(day.year)


def is_workday(day):
    iso = day.isoformat()
    if iso in config.WORKDAY_OVERRIDES:
        return config.WORKDAY_OVERRIDES[iso]
    return day.weekday() < 5 and not is_holiday(day)


def holiday_summary(days):
    closures = ", ".join(day.isoformat() for day in sorted(set(days)) if is_holiday(day))
    return f"Holidays and local closures in the data: {closures or 'none'}."
