import json
from datetime import UTC, datetime

from app.report.delivery_log import SENT, UNCERTAIN, DeliveryLog, recipient_hash

C = "gold-brief-mumbai-2026-12-20-morning"
NOW = datetime(2026, 12, 20, 3, 31, tzinfo=UTC)


def test_unknown_recipient_has_no_status(tmp_path):
    assert DeliveryLog(tmp_path / "d.jsonl").status(C, "a@x.com") is None


def test_record_then_lookup_and_persistence_across_instances(tmp_path):
    path = tmp_path / "d.jsonl"
    DeliveryLog(path).record(C, "a@x.com", SENT, "<id@gmail.com>", NOW)
    again = DeliveryLog(path)
    assert again.status(C, "a@x.com") == SENT
    assert again.status(C, "b@x.com") is None
    assert again.status(C.replace("morning", "evening"), "a@x.com") is None  # per slot


def test_latest_entry_wins(tmp_path):
    log = DeliveryLog(tmp_path / "d.jsonl")
    log.record(C, "a@x.com", UNCERTAIN)
    assert log.status(C, "a@x.com") == UNCERTAIN
    log.record(C, "a@x.com", SENT)
    assert DeliveryLog(tmp_path / "d.jsonl").status(C, "a@x.com") == SENT


def test_addresses_are_hashed_and_case_insensitive(tmp_path):
    path = tmp_path / "d.jsonl"
    log = DeliveryLog(path)
    log.record(C, "Alice@Example.com", SENT, now=NOW)
    text = path.read_text()
    assert "alice" not in text.lower() and "example.com" not in text
    entry = json.loads(text)
    assert entry["recipient"] == recipient_hash("alice@example.com") and entry["at"] == "2026-12-20T03:31:00Z"
    assert log.status(C, " alice@EXAMPLE.com ") == SENT


def test_creates_parent_directory(tmp_path):
    DeliveryLog(tmp_path / "nested" / "dir" / "d.jsonl").record(C, "a@x.com", SENT)
    assert (tmp_path / "nested" / "dir" / "d.jsonl").exists()


def test_truncated_and_garbage_lines_are_ignored_and_next_write_starts_a_new_line(tmp_path):
    path = tmp_path / "d.jsonl"
    good = json.dumps({"campaign": C, "recipient": recipient_hash("a@x.com"), "status": SENT})
    path.write_text(good + "\nnot json at all\n" + '{"campaign": "cut off', encoding="utf-8")
    log = DeliveryLog(path)
    assert log.status(C, "a@x.com") == SENT  # the good line survives
    log.record(C, "b@x.com", SENT)  # must not be glued onto the truncated line
    assert DeliveryLog(path).status(C, "b@x.com") == SENT
