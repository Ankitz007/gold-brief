from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.report.analytics import StaleDataError, current_price, period_change, performance
from app.report.formatting import inr, pct

TODAY = date(2026, 12, 15)


def series(prices: dict[int, str], today=TODAY):
    return sorted((today - timedelta(days=d), Decimal(p)) for d, p in prices.items())


def test_exact_comparison_and_formulas():
    s = series({0: "110", 7: "100"})
    cur = current_price(s, TODAY, 2)
    c = period_change(s, cur, 7, 3)
    assert (c.change, c.pct, c.reference_date, c.stale) == (Decimal(10), Decimal(10), TODAY - timedelta(days=7), False)


def test_uses_closest_observation_on_or_before_target_never_future():
    s = series({0: "110", 5: "999", 9: "100"})  # 7d target = day 7; day 5 is *after* target
    c = period_change(s, current_price(s, TODAY, 2), 7, 3)
    assert c.reference_price == Decimal(100) and c.reference_date == TODAY - timedelta(days=9)
    assert c.stale is False  # gap 2 <= 3


def test_stale_flag_when_gap_exceeds_tolerance():
    s = series({0: "110", 20: "100"})
    c = period_change(s, current_price(s, TODAY, 2), 7, 3)
    assert c.stale and c.reference_date == TODAY - timedelta(days=20)


def test_insufficient_history_is_unavailable_not_invented():
    s = series({0: "110", 10: "100"})
    c = period_change(s, current_price(s, TODAY, 2), 30, 3)
    assert c.change is None and c.pct is None and c.reference_date is None


def test_negative_change():
    s = series({0: "90", 7: "100"})
    c = period_change(s, current_price(s, TODAY, 2), 7, 3)
    assert c.change == Decimal(-10) and c.pct == Decimal(-10)


def test_current_price_fails_when_stale_or_empty():
    with pytest.raises(StaleDataError):
        current_price([], TODAY, 2)
    with pytest.raises(StaleDataError):
        current_price(series({5: "100"}), TODAY, 2)


def test_performance_returns_all_five_periods():
    s = series({0: "100", 400: "50"})
    assert [p.days for p in performance(s, current_price(s, TODAY, 2), 3)] == [7, 15, 30, 180, 365]


@pytest.mark.parametrize("value,expected", [
    (Decimal("12791"), "₹12,791.00"),
    (Decimal("1234567.5"), "₹12,34,567.50"),
    (Decimal("999.999"), "₹1,000.00"),
    (Decimal("-311"), "-₹311.00"),
])
def test_inr_indian_grouping(value, expected):
    assert inr(value) == expected


def test_signed_formats():
    assert inr(Decimal("87"), signed=True) == "+₹87.00"
    assert pct(Decimal("-2.3677")) == "-2.37%"
    assert pct(Decimal("0")) == "0.00%"
