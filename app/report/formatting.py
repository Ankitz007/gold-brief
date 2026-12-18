from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal


def _group_indian(integer_part: str) -> str:
    if len(integer_part) <= 3:
        return integer_part
    head, tail = integer_part[:-3], integer_part[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join([*groups, tail])


def inr(value: Decimal, *, places: int = 2, signed: bool = False) -> str:
    """Format as ₹1,23,456.50 (Indian digit grouping)."""
    q = value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    sign = "-" if q < 0 else ("+" if signed and q > 0 else "")
    text = f"{abs(q):.{places}f}"
    whole, _, frac = text.partition(".")
    out = _group_indian(whole) + (f".{frac}" if frac else "")
    return f"{sign}₹{out}"


def pct(value: Decimal, *, places: int = 2) -> str:
    q = value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    sign = "+" if q > 0 else ("-" if q < 0 else "")
    return f"{sign}{abs(q):.{places}f}%"
