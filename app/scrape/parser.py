"""Parse the Goodreturns `gold-graph-data` payload.

Observed schema (verified against the live endpoint):
    [{"x": <epoch ms, IST midnight>, "y": <22K per gram int>,
      "24_c_1g": "12,791.00", "22_c_1g": "11,725.00", "18_c_1g": "9,593.00"}, ...]
All values are INR per 1 gram, so normalization is the identity.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

log = logging.getLogger(__name__)

SOURCE = "goodreturns"
ORIGINAL_UNIT = "INR/gram"
KARAT_FIELDS = {24: "24_c_1g", 22: "22_c_1g"}
MAX_BAD_ROW_RATIO = 0.01
_PRICE_RE = re.compile(r"^\d{1,3}(,\d{2,3})*(\.\d+)?$|^\d+(\.\d+)?$")


class ParseError(ValueError):
    pass


@dataclass(frozen=True)
class PricePoint:
    karat: int
    price_per_gram: Decimal
    original_price: str
    original_unit: str
    observed_at: str  # ISO 8601 UTC


def _parse_price(raw: Any) -> Decimal:
    if not isinstance(raw, str | int) or not _PRICE_RE.match(str(raw).strip()):
        raise ValueError(f"bad price {raw!r}")
    try:
        value = Decimal(str(raw).replace(",", ""))
    except InvalidOperation as exc:
        raise ValueError(f"bad price {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"non-positive price {raw!r}")
    return value


def _parse_row(row: Any) -> tuple[str, dict[int, tuple[Decimal, str]]]:
    if not isinstance(row, dict):
        raise ValueError("row is not an object")
    x = row.get("x")
    if isinstance(x, bool) or not isinstance(x, int | float) or x <= 0:
        raise ValueError(f"bad timestamp {x!r}")
    observed = datetime.fromtimestamp(x / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    prices = {k: (_parse_price(row.get(f)), str(row[f])) for k, f in KARAT_FIELDS.items() if f in row}
    if set(prices) != set(KARAT_FIELDS):
        raise ValueError("missing 22K/24K field")
    if prices[22][0] >= prices[24][0]:
        raise ValueError("22K price is not below 24K price")
    return observed, prices


def parse_history(payload: Any) -> list[PricePoint]:
    """Strictly parse the payload; raises ParseError rather than guessing."""
    if not isinstance(payload, list) or not payload:
        raise ParseError("payload is not a non-empty list")

    seen: dict[str, dict[int, tuple[Decimal, str]]] = {}
    conflicts: set[str] = set()
    bad = 0
    for row in payload:
        try:
            observed, prices = _parse_row(row)
        except (ValueError, OverflowError, OSError) as exc:
            bad += 1
            log.debug("Skipping malformed row: %s", exc)
            continue
        if observed in seen and seen[observed] != prices:
            conflicts.add(observed)
        seen[observed] = prices

    if bad:
        log.warning("Skipped %d/%d malformed source rows", bad, len(payload))
    if bad / len(payload) > MAX_BAD_ROW_RATIO:
        raise ParseError(f"{bad}/{len(payload)} rows malformed; refusing to ingest (schema change?)")
    if conflicts:
        raise ParseError(f"conflicting duplicate timestamps: {sorted(conflicts)[:3]}")
    if not seen:
        raise ParseError("no valid rows")

    points = [
        PricePoint(karat, price, original, ORIGINAL_UNIT, observed)
        for observed in sorted(seen)
        for karat, (price, original) in sorted(seen[observed].items())
    ]
    return points
