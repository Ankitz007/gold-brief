"""Read-only access to the committed SQLite DB (local file, or downloaded from GOLD_DB_URL)."""

from __future__ import annotations

import sqlite3
import tempfile
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from app.config import REPORT_TZ, Settings

IST = ZoneInfo(REPORT_TZ)


def resolve_db(settings: Settings, client: httpx.Client | None = None) -> Path:
    if settings.db_url:
        resp = (client or httpx).get(settings.db_url, timeout=60.0, follow_redirects=True)
        resp.raise_for_status()
        dest = Path(tempfile.mkdtemp(prefix="gold-db-")) / "gold_prices.db"
        dest.write_bytes(resp.content)
        return dest
    if not settings.db_path.is_file():
        raise FileNotFoundError(f"Database not found at {settings.db_path}; run `scrape` first")
    return settings.db_path


def load_series(db: Path, city: str, karat: int) -> list[tuple[date, Decimal]]:
    """Return (IST date, price per gram) ascending, one entry per date."""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT observed_at, price_per_gram FROM gold_prices "
            "WHERE city = ? AND karat = ? ORDER BY observed_at",
            (city, karat),
        ).fetchall()
    finally:
        conn.close()
    by_date: dict[date, Decimal] = {}
    for observed_at, price in rows:
        ts = datetime.fromisoformat(observed_at.replace("Z", "+00:00")).astimezone(IST)
        by_date[ts.date()] = Decimal(price)
    return sorted(by_date.items())
