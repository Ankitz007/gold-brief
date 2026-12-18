import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from app.scrape.parser import ParseError, parse_history
from app.scrape.store import connect, upsert_prices

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "graph_sample.json").read_text())
NOW = datetime(2026, 12, 15, tzinfo=UTC)


def row(x=1797273000000, p24="12,791.00", p22="11,725.00"):
    return {"x": x, "y": 1, "24_c_1g": p24, "22_c_1g": p22}


def test_parse_fixture_gives_both_karats_per_gram():
    pts = parse_history(FIXTURE)
    assert len(pts) == 6
    last24 = [p for p in pts if p.karat == 24][-1]
    assert last24.price_per_gram == Decimal("12791.00")
    assert last24.observed_at == "2026-12-14T18:30:00Z"  # IST midnight 15 Dec
    assert last24.original_unit == "INR/gram" and last24.original_price == "12,791.00"


def test_identical_duplicates_collapse():
    assert len(parse_history([row(), row()])) == 2


def test_conflicting_duplicates_rejected():
    with pytest.raises(ParseError):
        parse_history([row(), row(p24="13,000.00")])


@pytest.mark.parametrize("payload", [None, {}, [], "x"])
def test_non_list_or_empty_rejected(payload):
    with pytest.raises(ParseError):
        parse_history(payload)


def test_isolated_bad_row_skipped_but_widespread_corruption_rejected():
    good = [row(x=1797273000000 + i * 86400000) for i in range(300)]
    bad = row(x=1, p22="99,999.00")  # 22K above 24K
    assert len(parse_history([*good, bad])) == 600
    with pytest.raises(ParseError):
        parse_history([*good[:10], *[row(p24="abc") for _ in range(5)]])


def test_upsert_idempotent_and_corrections_update(tmp_path):
    conn = connect(tmp_path / "t.db")
    pts = parse_history(FIXTURE)
    r1 = upsert_prices(conn, "mumbai", pts, NOW)
    assert (r1.inserted, r1.updated, r1.unchanged) == (6, 0, 0)
    r2 = upsert_prices(conn, "mumbai", pts, NOW)
    assert (r2.inserted, r2.updated, r2.unchanged) == (0, 0, 6)

    corrected = json.loads(json.dumps(FIXTURE))
    corrected[0]["24_c_1g"] = "12,900.00"
    r3 = upsert_prices(conn, "mumbai", parse_history(corrected), NOW)
    assert (r3.inserted, r3.updated, r3.unchanged) == (0, 1, 5)
    price = conn.execute(
        "SELECT price_per_gram FROM gold_prices WHERE karat=24 ORDER BY observed_at LIMIT 1"
    ).fetchone()[0]
    assert price == "12900.00"
    assert conn.execute("SELECT COUNT(*) FROM gold_prices").fetchone()[0] == 6


def test_unchanged_rerun_leaves_file_identical(tmp_path):
    path = tmp_path / "t.db"
    conn = connect(path)
    pts = parse_history(FIXTURE)
    upsert_prices(conn, "mumbai", pts, NOW); conn.close()
    before = path.read_bytes()
    conn = connect(path)
    upsert_prices(conn, "mumbai", pts, datetime(2027, 1, 1, tzinfo=UTC)); conn.close()
    assert path.read_bytes() == before
