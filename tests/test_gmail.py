import smtplib

import pytest
from fake_smtp import FakeSMTP, new_world

from app.report.delivery_log import SENT, UNCERTAIN, DeliveryLog
from app.report.gmail import GmailSender, UncertainDelivery
from app.report.sender import SendError

C = "gold-brief-mumbai-2026-12-20-morning"
MSG = dict(from_email="me@gmail.com", from_name="Gold Brief", subject="Gold Brief | Mumbai", html="<p>₹12,764 <img src='cid:c1'></p>",
           text="plain ₹12,764", chart_png=b"\x89PNGdata", chart_cid="c1", campaign=C)


def make(tmp_path, *, connect_errors=(), send_errors=(), login_error=None, **kw):
    world = new_world(login_error=login_error, send_errors=send_errors)
    pending = list(connect_errors)

    def factory():
        if pending:
            raise pending.pop(0)
        return FakeSMTP(world)

    sleeps = []
    log = DeliveryLog(tmp_path / "d.jsonl")
    sender = GmailSender("me@gmail.com", kw.pop("password", "abcd efgh ijkl mnop"), log, smtp_factory=factory,
                         sleep=sleeps.append, jitter=lambda: 0.0, **kw)
    return sender, world, log, sleeps


# ---- message ----

def test_message_is_multipart_alternative_with_inline_cid_image(tmp_path):
    sender, *_ = make(tmp_path)
    m = sender.build_message(to="a@x.com", from_email="me@gmail.com", from_name="Gold Brief", subject="S",
                             html=MSG["html"], text=MSG["text"], chart_png=MSG["chart_png"], chart_cid="c1")
    assert m["From"] == "Gold Brief <me@gmail.com>" and m["To"] == "a@x.com" and m["Subject"] == "S"
    assert m["Message-ID"].endswith("@gmail.com>") and m["Date"]
    assert m.get_content_type() == "multipart/alternative"
    plain, html_related = m.get_payload()
    assert plain.get_content_type() == "text/plain" and "₹12,764" in plain.get_content()
    assert html_related.get_content_type() == "multipart/related"
    html_part, image = html_related.get_payload()
    assert html_part.get_content_type() == "text/html" and "₹12,764" in html_part.get_content()
    assert image["Content-ID"] == "<c1>" and image.get_content_type() == "image/png"
    assert image.get_content_disposition() == "inline" and image.get_payload(decode=True) == MSG["chart_png"]


def test_display_name_is_optional(tmp_path):
    sender, *_ = make(tmp_path)
    m = sender.build_message(to="a@x.com", from_email="me@gmail.com", from_name="", subject="S",
                             html="<p>h</p>", text="t", chart_png=b"p", chart_cid="c1")
    assert m["From"] == "me@gmail.com"


# ---- success path ----

def test_send_logs_in_with_spaces_stripped_sends_and_records(tmp_path):
    sender, world, log, _ = make(tmp_path)
    r = sender._deliver_one("a@x.com", **MSG)
    assert r.status == "sent" and r.message_id.endswith("@gmail.com>")
    assert world["logins"] == [("me@gmail.com", "abcdefghijklmnop")]
    assert [m["To"] for m in world["sent"]] == ["a@x.com"] and world["quits"] == 1
    assert log.status(C, "a@x.com") == SENT
    assert "a@x.com" not in (tmp_path / "d.jsonl").read_text()


def test_one_connection_per_message_and_no_pause_by_default(tmp_path):
    sender, world, _, sleeps = make(tmp_path)
    summary = sender.send_to_each(recipients=["a@x.com", "b@y.org", "c@z.io"], **MSG)
    assert summary.ok and len(world["sent"]) == 3 and sleeps == []
    assert [m["To"] for m in world["sent"]] == ["a@x.com", "b@y.org", "c@z.io"]  # nobody sees the others


# ---- phase 1: connect and login ----

def test_wrong_app_password_fails_fast_with_hint_and_does_not_leak_it(tmp_path):
    err = smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted")
    sender, world, log, sleeps = make(tmp_path, login_error=err, password="supersecretpassword")
    with pytest.raises(SendError) as exc:
        sender._deliver_one("a@x.com", **MSG)
    assert "APP PASSWORD" in str(exc.value) and "535" in str(exc.value)
    assert "supersecretpassword" not in str(exc.value)
    assert len(world["instances"]) == 1 and sleeps == []  # not retried
    assert log.status(C, "a@x.com") is None


def test_connection_errors_are_retried_with_backoff_then_succeed(tmp_path):
    sender, world, _, sleeps = make(tmp_path, connect_errors=[OSError("net down"), smtplib.SMTPConnectError(421, b"busy")])
    assert sender._deliver_one("a@x.com", **MSG).status == "sent"
    assert sleeps == [2.0, 4.0] and len(world["sent"]) == 1


def test_exhausted_connection_retries_record_nothing(tmp_path):
    sender, world, log, _ = make(tmp_path, connect_errors=[OSError()] * 3)
    with pytest.raises(SendError, match="could not connect to Gmail after 3 attempts"):
        sender._deliver_one("a@x.com", **MSG)
    assert world["sent"] == [] and log.status(C, "a@x.com") is None


def test_disconnect_during_login_gives_credentials_hint(tmp_path):
    """Gmail drops the connection for some bad logins instead of replying 535 (seen live)."""
    sender, *_ = make(tmp_path, login_error=smtplib.SMTPServerDisconnected("Connection unexpectedly closed"))
    with pytest.raises(SendError, match="closed the connection during login.*APP PASSWORD"):
        sender._deliver_one("a@x.com", **MSG)


def test_check_logs_in_and_sends_nothing(tmp_path):
    sender, world, log, _ = make(tmp_path)
    sender.check(recipients=["a@x.com"], from_email="me@gmail.com", from_name="", chart_png=b"")
    assert len(world["logins"]) == 1 and world["sent"] == [] and world["quits"] == 1
    assert not (tmp_path / "d.jsonl").exists()


# ---- phase 2: submitting the message ----

def test_gmail_refusing_the_message_is_a_definite_failure_and_a_rerun_retries(tmp_path):
    sender, world, log, _ = make(tmp_path, send_errors=[smtplib.SMTPRecipientsRefused({"a@x.com": (550, b"no")})])
    with pytest.raises(SendError, match="refused"):
        sender._deliver_one("a@x.com", **MSG)
    assert log.status(C, "a@x.com") is None  # not recorded, so the next run tries again
    assert sender._deliver_one("a@x.com", **MSG).status == "sent"


def test_connection_lost_mid_send_is_uncertain_recorded_and_never_retried(tmp_path):
    sender, world, log, sleeps = make(tmp_path, send_errors=[smtplib.SMTPServerDisconnected("gone")])
    with pytest.raises(UncertainDelivery, match="NOT retried"):
        sender._deliver_one("a@x.com", **MSG)
    assert len(world["instances"]) == 1 and world["sent"] == [] and sleeps == []
    assert log.status(C, "a@x.com") == UNCERTAIN


def test_timeout_mid_send_is_also_uncertain(tmp_path):
    sender, _, log, _ = make(tmp_path, send_errors=[TimeoutError("timed out")])
    with pytest.raises(UncertainDelivery):
        sender._deliver_one("a@x.com", **MSG)
    assert log.status(C, "a@x.com") == UNCERTAIN


# ---- the daily cap (sent-record) ----

def test_already_sent_recipient_is_skipped_without_even_connecting(tmp_path):
    sender, world, log, _ = make(tmp_path)
    log.record(C, "a@x.com", SENT)
    assert sender._deliver_one("a@x.com", **MSG).status == "already-sent"
    assert world["instances"] == []


def test_slot_is_part_of_the_key_so_evening_still_sends(tmp_path):
    sender, world, log, _ = make(tmp_path)
    log.record(C, "a@x.com", SENT)
    evening = {**MSG, "campaign": C.replace("morning", "evening")}
    assert sender._deliver_one("a@x.com", **evening).status == "sent"


def test_uncertain_entry_blocks_until_explicitly_overridden(tmp_path):
    sender, world, log, _ = make(tmp_path)
    log.record(C, "a@x.com", UNCERTAIN)
    with pytest.raises(SendError, match="--resend-uncertain"):
        sender._deliver_one("a@x.com", **MSG)
    assert world["instances"] == []

    forced, world2, log2, _ = make(tmp_path, resend_uncertain=True)
    assert forced._deliver_one("a@x.com", **MSG).status == "sent"
    assert log2.status(C, "a@x.com") == SENT


def test_resend_uncertain_never_overrides_a_confirmed_send(tmp_path):
    sender, world, log, _ = make(tmp_path, resend_uncertain=True)
    log.record(C, "a@x.com", SENT)
    assert sender._deliver_one("a@x.com", **MSG).status == "already-sent"
    assert world["instances"] == []


def test_partial_failure_then_rerun_sends_only_to_the_missing_recipient(tmp_path):
    refused = smtplib.SMTPRecipientsRefused({"b@y.org": (550, b"no")})
    sender, world, log, _ = make(tmp_path, send_errors=[None, refused])
    first = sender.send_to_each(recipients=["a@x.com", "b@y.org", "c@z.io"], **MSG)
    assert list(first.failures) == ["b@y.org"] and set(first.results) == {"a@x.com", "c@z.io"}

    second = sender.send_to_each(recipients=["a@x.com", "b@y.org", "c@z.io"], **MSG)
    assert second.ok
    assert {a: r.status for a, r in second.results.items()} == {
        "a@x.com": "already-sent", "b@y.org": "sent", "c@z.io": "already-sent"}
    assert sorted(m["To"] for m in world["sent"]) == ["a@x.com", "b@y.org", "c@z.io"]  # one each, overall


def test_records_survive_a_crash_after_some_recipients(tmp_path):
    """Each record is written immediately, so a later failure cannot lose earlier sends."""
    sender, _, log, _ = make(tmp_path, send_errors=[None, smtplib.SMTPServerDisconnected("gone")])
    summary = sender.send_to_each(recipients=["a@x.com", "b@y.org"], **MSG)
    assert not summary.ok
    reloaded = DeliveryLog(tmp_path / "d.jsonl")
    assert reloaded.status(C, "a@x.com") == SENT and reloaded.status(C, "b@y.org") == UNCERTAIN


def test_message_carries_the_x_gold_brief_header_so_cleanup_can_recognise_it(tmp_path):
    sender, world, *_ = make(tmp_path)
    sender._deliver_one("a@x.com", **MSG)
    assert world["sent"][0]["X-Gold-Brief"] == C
