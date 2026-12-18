"""Assemble a report: analytics + chart + rendering. No I/O beyond reading the DB."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from app.config import Settings
from app.report import analytics as an
from app.report.chart import render_chart
from app.report.db_reader import IST, load_series
from app.report.formatting import inr, pct
from app.report.renderer import render_html, render_text

CHART_CID = "gold-chart-24k"
SLOTS = ("morning", "evening")
GREEN, RED, NEUTRAL = "#1E7B4B", "#B3261E", "#6B6B6B"


@dataclass(frozen=True)
class Report:
    subject: str
    html: str
    text: str
    chart_png: bytes
    ist_date: str
    slot: str


def default_slot(now: datetime) -> str:
    return "morning" if now.astimezone(IST).hour < 15 else "evening"


def _cell(c: an.PeriodChange) -> dict:
    if c.change is None:
        return {"change": "n/a", "pct": "n/a", "color": NEUTRAL}
    color = GREEN if c.change > 0 else RED if c.change < 0 else NEUTRAL
    return {"change": inr(c.change, signed=True), "pct": pct(c.pct), "color": color}


def build_report(settings: Settings, db: Path, slot: str, now: datetime) -> Report:
    now = now.astimezone(IST)
    today: date = now.date()
    s24 = load_series(db, settings.city, 24)
    s22 = load_series(db, settings.city, 22)
    cur24 = an.current_price(s24, today, settings.max_current_age_days)
    cur22 = an.current_price(s22, today, settings.max_current_age_days)
    if cur24.on != cur22.on:
        raise an.StaleDataError(f"22K ({cur22.on}) and 24K ({cur24.on}) latest dates differ")

    perf24 = an.performance(s24, cur24, settings.max_reference_gap_days)

    notes: list[str] = []
    for c in perf24:
        if c.reference_date is None:
            notes.append(f"{c.days}-day change unavailable: not enough price history.")
        elif c.stale:
            notes.append(
                f"{c.days}-day change uses the closest earlier observation "
                f"({c.reference_date:%d %b %Y}); no data nearer the target date."
            )
    stale_notice = None
    if cur24.on != today:
        stale_notice = (f"Latest available prices are from {cur24.on:%d %b %Y}, "
                        f"not today ({today:%d %b %Y}). Goodreturns has not published newer rates yet.")
    perf = [{"label": f"{c.days} days", **_cell(c)} for c in perf24]

    slot_label = slot.capitalize()
    report_date = f"{today:%d %b %Y}"
    subject = f"Gold Brief | {settings.city_name} | {report_date} | {slot_label} Report"
    ctx = {
        "subject": subject, "slot_label": slot_label, "city_name": settings.city_name,
        "city_page_url": settings.city_page_url, "report_date": report_date,
        "generated_at": f"{now:%d %b %Y, %H:%M}", "chart_cid": CHART_CID,
        "cur24": inr(cur24.price), "cur22": inr(cur22.price),
        "as_of24": f"{cur24.on:%d %b %Y}", "as_of22": f"{cur22.on:%d %b %Y}",
        "perf": perf, "notes": notes, "stale_notice": stale_notice,
    }
    return Report(subject, render_html(ctx), render_text(ctx), render_chart(s24), today.isoformat(), slot)
