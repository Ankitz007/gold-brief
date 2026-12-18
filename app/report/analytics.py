"""Deterministic price analytics. Pure functions over (date, Decimal) series."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

PERIODS = (7, 15, 30, 180, 365)
Series = list[tuple[date, Decimal]]


class StaleDataError(RuntimeError):
    pass


@dataclass(frozen=True)
class Current:
    on: date
    price: Decimal


@dataclass(frozen=True)
class PeriodChange:
    days: int
    current: Decimal
    reference_price: Decimal | None
    reference_date: date | None
    change: Decimal | None
    pct: Decimal | None
    stale: bool  # reference is further from the target date than tolerated
    target_date: date


def current_price(series: Series, today: date, max_age_days: int) -> Current:
    """Latest observation; fails loudly if missing or too old."""
    if not series:
        raise StaleDataError("no price observations available")
    on, price = series[-1]
    if (today - on).days > max_age_days:
        raise StaleDataError(f"latest observation is {on}, older than {max_age_days} day(s) before {today}")
    if on > today:
        raise StaleDataError(f"latest observation {on} is in the future")
    return Current(on, price)


def period_change(series: Series, cur: Current, days: int, max_gap_days: int) -> PeriodChange:
    target = cur.on - timedelta(days=days)
    ref = next(((d, p) for d, p in reversed(series) if d <= target), None)
    if ref is None:
        return PeriodChange(days, cur.price, None, None, None, None, True, target)
    ref_date, ref_price = ref
    change = cur.price - ref_price
    pct = (change / ref_price) * 100
    return PeriodChange(
        days, cur.price, ref_price, ref_date, change, pct,
        (target - ref_date).days > max_gap_days, target,
    )


def performance(series: Series, cur: Current, max_gap_days: int, periods=PERIODS) -> list[PeriodChange]:
    return [period_change(series, cur, d, max_gap_days) for d in periods]
