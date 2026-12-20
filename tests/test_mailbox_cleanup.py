from datetime import UTC, datetime

import pytest
from fake_imap import FakeIMAP, Msg, new_world

from app.report.mailbox_cleanup import CleanupError, GmailCleaner, qualifies, _quote  # noqa: F401

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
ME = "me@gmail.com"


def subj(day, slot="Morning", city="Mumbai", mon="Dec"):
    return f"Gold Brief | {city} | {day} {mon} 2026 | {slot} Report"


def rfc(day, hour=9, mon="Dec"):
    return f"{day:02d} {mon} 2026 {hour:02d}:00:00 +0000"


def ours(uid, day, *, sender=ME, hour=9, slot="Morning"):
    return Msg(uid, subj(day, slot), sender, rfc(day, hour))


def cleaner(world, **kw):
    return GmailCleaner(ME, "abcd efgh ijkl mnop", imap_factory=lambda: FakeIMAP(world), now=lambda: NOW, **kw)


def run(world, *, apply=False, days=7, **kw):
    return cleaner(world).run(older_than_days=days, apply=apply, **kw)


# ---- what qualifies ----

def test_old_gold_brief_emails_from_me_match_and_recent_ones_do_not():
    w = new_world([ours(1, 5), ours(2, 10), ours(3, 14), ours(4, 19)])
    assert [c.uid for c in run(w).matched] == ["1", "2"]  # older than 7 days; 14, 19 Dec are recent


def test_retention_boundary_exactly_seven_days_is_kept():
    w = new_world([ours(1, 13, hour=12), ours(2, 13, hour=11)])  # cutoff = 13 Dec 12:00 UTC
    assert [c.uid for c in run(w).matched] == ["2"]


@pytest.mark.parametrize("msg", [
    Msg(1, "Lunch tomorrow?", ME, rfc(1)),                                   # someone's normal mail
    Msg(2, "Gold Brief | notes for the team", ME, rfc(1)),                    # look-alike prefix
    Msg(3, "Fwd: Gold Brief | Mumbai | 01 Dec 2026 | Morning Report", ME, rfc(1)),
    Msg(4, "Gold Brief | Mumbai | 01 Dec 2026 | Morning Report", "other@gmail.com", rfc(1)),  # not from me
    Msg(5, "Gold Brief | Mumbai | 01 Dec 2026 | Midday Report", ME, rfc(1)),  # wrong slot word
    Msg(6, "Gold Brief | Mumbai | 01 Dec 2026 | Morning Report", ME, "not a date"),  # age unknown
])
def test_anything_that_is_not_exactly_ours_is_never_touched(msg):
    w = new_world([msg])
    assert run(w, apply=True).matched == [] and w["stores"] == []


def test_the_x_gold_brief_header_also_identifies_our_email():
    w = new_world([Msg(1, "Totally different subject", ME, rfc(1), {"X-Gold-Brief": "gold-brief-mumbai-2026-12-01-morning"})])
    assert [c.uid for c in run(w).matched] == ["1"]


def test_x_gold_brief_header_does_not_override_the_from_check():
    w = new_world([Msg(1, "x", "other@gmail.com", rfc(1), {"X-Gold-Brief": "c"})])
    assert run(w).matched == []


def test_qualifies_handles_display_name_in_from():
    import email
    raw = f"Subject: {subj(1)}\r\nFrom: Gold Brief <ME@gmail.com>\r\nDate: {rfc(1)}\r\n\r\n".encode()
    assert qualifies(email.message_from_bytes(raw), user=ME, cutoff=NOW) is not None


# ---- preview vs apply ----

def test_dry_run_is_read_only_and_changes_nothing():
    w = new_world([ours(1, 5), ours(2, 10)])
    result = run(w, apply=False)
    assert len(result.matched) == 2 and result.moved == 0
    assert w["stores"] == [] and len(w["folders"][w["sent"]]) == 2
    assert all(readonly for _, readonly in w["selects"])  # never opened read-write


def test_apply_moves_only_the_matching_messages_to_trash_and_keeps_the_rest():
    keep = [ours(3, 19), Msg(9, "Lunch tomorrow?", ME, rfc(1))]
    w = new_world([ours(1, 5), ours(2, 10), *keep])
    result = run(w, apply=True)
    assert result.moved == 2
    assert w["stores"] == [(w["sent"], [1, 2])]
    assert sorted(m.uid for m in w["folders"][w["sent"]]) == [3, 9]
    assert sorted(m.uid for m in w["folders"][w["trash"]]) == [1, 2]  # recoverable, not deleted


def test_nothing_to_do_is_not_an_error():
    w = new_world([ours(1, 19)])
    result = run(w, apply=True)
    assert result.matched == [] and result.moved == 0 and w["stores"] == []


def test_post_check_fails_loudly_if_messages_are_still_in_sent():
    w = new_world([ours(1, 5)], store_leaves_messages=True)
    with pytest.raises(CleanupError, match="still in Sent"):
        run(w, apply=True)


def test_cap_refuses_to_touch_more_than_max():
    w = new_world([ours(i, 1) for i in range(1, 6)])
    with pytest.raises(CleanupError, match="more than --max 3"):
        run(w, apply=True, max_messages=3)
    assert w["stores"] == []


def test_large_batches_are_chunked():
    w = new_world([ours(i, 1) for i in range(1, 251)])
    result = run(w, apply=True, max_messages=500)
    assert result.moved == 250 and [len(u) for _, u in w["stores"]] == [100, 100, 50]


# ---- folders and connection ----

def test_folders_are_found_by_special_use_attribute_even_when_localized_and_are_quoted():
    w = new_world([ours(1, 5)], sent="[Gmail]/Gesendet", trash="[Gmail]/Papierkorb")
    assert run(w, apply=True).moved == 1
    assert [m.uid for m in w["folders"]["[Gmail]/Papierkorb"]] == [1]


def test_login_uses_the_app_password_without_spaces_and_always_logs_out():
    w = new_world([])
    run(w)
    assert w["login"] == (ME, "abcdefghijklmnop") and w["logged_out"]


def test_wrong_password_gives_the_app_password_hint_and_does_not_leak_it():
    w = new_world([], login_error=True)
    with pytest.raises(CleanupError, match="APP PASSWORD") as exc:
        run(w)
    assert "abcd" not in str(exc.value)


def test_unreachable_server_is_a_clear_error():
    def boom():
        raise OSError("down")
    with pytest.raises(CleanupError, match="could not reach Gmail IMAP"):
        GmailCleaner(ME, "x", imap_factory=boom, now=lambda: NOW).run(older_than_days=7, apply=False)


def test_messages_are_read_with_peek_so_they_are_not_marked_as_seen():
    run(new_world([ours(1, 5)]))  # FakeIMAP asserts BODY.PEEK on every fetch


def test_results_are_sorted_oldest_first():
    w = new_world([ours(1, 10), ours(2, 3), ours(3, 6)])
    assert [c.uid for c in run(w).matched] == ["2", "3", "1"]
