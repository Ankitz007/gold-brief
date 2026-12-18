"""SQLite storage. Kept deliberately simple and httpvfs-friendly (default page size)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from app.scrape.parser import SOURCE, PricePoint

SCHEMA = """
CREATE TABLE IF NOT EXISTS gold_prices (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    city           TEXT NOT NULL,
    karat          INTEGER NOT NULL,
    price_per_gram TEXT NOT NULL,
    original_price TEXT NOT NULL,
    original_unit  TEXT NOT NULL,
    observed_at    TEXT NOT NULL,
    fetched_at     TEXT NOT NULL,
    source         TEXT NOT NULL DEFAULT 'goodreturns',
    UNIQUE(city, karat, observed_at, source)
);
"""

# Only touch a row when the price actually changed, so unchanged runs leave the
# DB file byte-identical (nothing to commit) and `fetched_at` stays meaningful.
UPSERT = """
INSERT INTO gold_prices
    (city, karat, price_per_gram, original_price, original_unit, observed_at, fetched_at, source)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(city, karat, observed_at, source) DO UPDATE SET
    price_per_gram = excluded.price_per_gram,
    original_price = excluded.original_price,
    original_unit  = excluded.original_unit,
    fetched_at     = excluded.fetched_at
WHERE price_per_gram != excluded.price_per_gram
"""


@dataclass(frozen=True)
class UpsertResult:
    inserted: int
    updated: int
    unchanged: int


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(SCHEMA)
    return conn


def upsert_prices(
    conn: sqlite3.Connection, city: str, points: list[PricePoint], now: datetime | None = None
) -> UpsertResult:
    """Insert new rows and update corrected ones. Writes nothing if nothing changed.

    Any SQLite write transaction bumps the file header's change counter, which
    would make the committed DB differ on every run, so unchanged runs must not write.
    """
    fetched_at = (now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")
    existing = {
        (k, o): p
        for k, o, p in conn.execute(
            "SELECT karat, observed_at, price_per_gram FROM gold_prices WHERE city = ? AND source = ?",
            (city, SOURCE),
        )
    }
    inserted = updated = 0
    todo = []
    for p in points:
        old = existing.get((p.karat, p.observed_at))
        if old is None:
            inserted += 1
        elif old != str(p.price_per_gram):
            updated += 1
        else:
            continue
        todo.append(p)
    if todo:
        with conn:
            conn.executemany(
                UPSERT,
                [
                    (city, p.karat, str(p.price_per_gram), p.original_price, p.original_unit,
                     p.observed_at, fetched_at, SOURCE)
                    for p in todo
                ],
            )
    return UpsertResult(inserted, updated, len(points) - len(todo))
