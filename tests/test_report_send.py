import json
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.report.analytics import StaleDataError
from app.report.chart import render_chart
from app.report.renderer import _mjml_binary
from app.report.sender import MailjetSender, SendError, campaign_name, mask
from app.report.service import build_report
from app.scrape.parser import parse_history
from app.scrape.store import connect, upsert_prices

NOW = datetime(2026, 12, 15, 4, 0, tzinfo=UTC)  # 09:30 IST


def make_db(tmp_path: Path, days=400) -> Path:
    from datetime import timedelta
    rows = []
    for i in range(days):
        ist_midnight = datetime(2026, 12, 15, tzinfo=UTC) - timedelta(days=i, hours=5, minutes=30)
        x = int(ist_midnight.timestamp() * 1000)
        p24 = 12000 + (days - i)
        rows.append({"x": x, "24_c_1g": f"{p24:,}.00", "22_c_1g": f"{p24 - 1000:,}.00"})
    db = tmp_path / "g.db"
    conn = connect(db)
    upsert_prices(conn, "mumbai", parse_history(rows), NOW)
    conn.close()
    return db


def test_chart_is_png():
    from datetime import date, timedelta
    from decimal import Decimal
    s = [(date(2026, 12, 15) - timedelta(days=i), Decimal(12000 + i)) for i in range(60)][::-1]
    assert render_chart(s)[:8] == b"\x89PNG\r\n\x1a\n"


def has_mjml() -> bool:
    try:
        _mjml_binary()
        return True
    except Exception:
        return False


@pytest.mark.skipif(not has_mjml(), reason="mjml not installed")
def test_build_report_html_and_text(tmp_path):
    rep = build_report(Settings(_env_file=None), make_db(tmp_path), "morning", NOW)
    assert rep.subject == "Gold Brief | Mumbai | 15 Dec 2026 | Morning Report"
    assert "cid:gold-chart-24k" in rep.html and "Goodreturns.in" in rep.html
    assert "₹12,400.00" in rep.html and "₹11,400.00" in rep.html
    assert "24K: ₹12,400.00 per gram" in rep.text
    assert "per 10" not in rep.html.lower()
    assert "24K price performance" in rep.html and "22K %" not in rep.html
    assert "7 days  " in rep.text and "22K -" not in rep.text and "22K +" not in rep.text
    assert rep.ist_date == "2026-12-15"


@pytest.mark.skipif(not has_mjml(), reason="mjml not installed")
def test_stale_db_fails_instead_of_reporting(tmp_path):
    later = datetime(2026, 12, 25, 4, 0, tzinfo=UTC)
    with pytest.raises(StaleDataError):
        build_report(Settings(_env_file=None), make_db(tmp_path), "morning", later)


def sender(handler, attempts=3, sleeps=None):
    sleeps = sleeps if sleeps is not None else []
    return MailjetSender("pub", "priv", httpx.Client(transport=httpx.MockTransport(handler)),
                         attempts=attempts, sleep=sleeps.append, jitter=lambda: 0.0)


MSG = dict(from_email="me@gmail.com", from_name="Gold Brief", subject="s", html="<p>h</p>", text="t",
           chart_png=b"png", chart_cid="cid1", campaign="gold-brief-mumbai-2026-12-15-morning")


def send(s, to="a@x.com", **over):
    return s.send(to=to, **{**MSG, **over})


def ok(to="a@x.com", mid=111):
    return httpx.Response(200, json={"Messages": [{"Status": "success", "To": [
        {"Email": to, "MessageUUID": "u", "MessageID": mid, "MessageHref": "h"}]}]})


def err(status, code, message):
    return httpx.Response(status, json={"Messages": [{"Status": "error", "Errors": [
        {"ErrorCode": code, "ErrorMessage": message, "StatusCode": status}]}]})


# ---- request shape ----

def test_request_uses_basic_auth_campaign_dedup_and_inline_attachment():
    seen = {}

    def handler(req):
        seen["auth"] = req.headers["Authorization"]
        seen["url"] = str(req.url)
        seen["body"] = json.loads(req.content)
        return ok()

    r = send(sender(handler))
    assert r.status == "sent" and r.message_id == "111"
    assert seen["url"] == "https://api.mailjet.com/v3.1/send"
    assert seen["auth"].startswith("Basic ")
    m = seen["body"]["Messages"][0]
    assert m["From"] == {"Email": "me@gmail.com", "Name": "Gold Brief"}
    assert m["To"] == [{"Email": "a@x.com"}]
    assert m["CustomCampaign"] == "gold-brief-mumbai-2026-12-15-morning" and m["DeduplicateCampaign"] is True
    att = m["InlinedAttachments"][0]
    assert att["ContentID"] == "cid1" and att["ContentType"] == "image/png" and att["Base64Content"]
    assert m["TrackClicks"] == "disabled" and m["TrackOpens"] == "disabled"
    assert "SandboxMode" not in seen["body"]


def test_sender_name_is_optional():
    seen = {}

    def handler(req):
        seen["m"] = json.loads(req.content)["Messages"][0]
        return ok()

    send(sender(handler), from_name="")
    assert seen["m"]["From"] == {"Email": "me@gmail.com"}


def test_sandbox_mode_validates_without_delivering():
    seen = {}

    def handler(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"Messages": [{"Status": "success", "To": [{"Email": "a@x.com"}]}]})

    assert send(sender(handler), sandbox=True).status == "sandbox-ok"
    assert seen["body"]["SandboxMode"] is True


def test_campaign_name_is_per_city_day_and_slot():
    assert campaign_name("mumbai", "2026-12-15", "morning") == "gold-brief-mumbai-2026-12-15-morning"
    assert campaign_name("mumbai", "2026-12-15", "evening") != campaign_name("mumbai", "2026-12-15", "morning")


# ---- retries and uncertainty ----

def test_timeout_retries_with_same_campaign_so_dedup_protects_against_duplicates():
    campaigns = []

    def handler(req):
        campaigns.append(json.loads(req.content)["Messages"][0]["CustomCampaign"])
        if len(campaigns) == 1:
            raise httpx.ReadTimeout("slow")
        return ok()

    sleeps = []
    assert send(sender(handler, sleeps=sleeps)).status == "sent"
    assert campaigns == [MSG["campaign"]] * 2
    assert sleeps == [2.0]  # exponential backoff (2**1 + jitter 0)


def test_server_errors_and_rate_limits_are_retried_then_succeed():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(429 if len(calls) == 1 else 503) if len(calls) < 3 else ok()

    assert send(sender(handler)).status == "sent" and len(calls) == 3


def test_exhausted_retries_report_uncertain_state():
    def handler(req):
        raise httpx.ReadTimeout("slow")

    with pytest.raises(SendError, match="uncertain"):
        send(sender(handler))


@pytest.mark.parametrize("status", [400, 401, 403])
def test_client_errors_are_not_retried_and_explain_the_cause(status):
    calls = []

    def handler(req):
        calls.append(1)
        return err(status, "send-0008", "The sender email address is not authorized.")

    with pytest.raises(SendError, match="send-0008: The sender email address is not authorized"):
        send(sender(handler))
    assert len(calls) == 1


def test_global_error_body_is_described():
    s = sender(lambda req: httpx.Response(401, json={"ErrorCode": "mj-0015", "ErrorMessage": "Invalid credentials",
                                                      "StatusCode": 401}))
    with pytest.raises(SendError, match="mj-0015: Invalid credentials"):
        send(s)


def test_non_json_response_is_an_error_not_a_success():
    with pytest.raises(SendError, match="non-JSON"):
        send(sender(lambda req: httpx.Response(200, text="<html>oops</html>")))


def test_unexpected_json_shape_is_not_treated_as_success():
    with pytest.raises(SendError):
        send(sender(lambda req: httpx.Response(200, json={"hello": "world"})))


def test_credentials_never_appear_in_errors():
    s = sender(lambda req: err(403, "send-0008", "not authorized"))
    with pytest.raises(SendError) as exc:
        send(s)
    assert "priv" not in str(exc.value) and "pub" not in str(exc.value)


def test_accepted_but_nothing_queued_is_treated_as_already_sent():
    """Assumed shape of a campaign-deduplicated repeat (undocumented by Mailjet): see README."""
    s = sender(lambda req: httpx.Response(200, json={"Messages": [{"Status": "success", "To": []}]}))
    assert send(s).status == "already-sent"


# ---- multiple recipients ----

def deliver(s, recipients):
    return s.send_to_each(recipients=recipients, **MSG)


def test_each_recipient_gets_a_separate_private_email():
    seen = []

    def handler(req):
        m = json.loads(req.content)["Messages"][0]
        seen.append(m["To"])
        return ok(m["To"][0]["Email"], mid=len(seen))

    summary = deliver(sender(handler), ["a@x.com", "b@y.org", "c@z.io"])
    assert summary.ok and len(summary.results) == 3
    assert seen == [[{"Email": "a@x.com"}], [{"Email": "b@y.org"}], [{"Email": "c@z.io"}]]


def test_one_failing_recipient_does_not_block_the_others():
    def handler(req):
        to = json.loads(req.content)["Messages"][0]["To"][0]["Email"]
        return err(400, "mj-0013", "invalid email") if to == "bad@x.com" else ok(to)

    summary = deliver(sender(handler), ["a@x.com", "bad@x.com", "c@x.com"])
    assert not summary.ok
    assert set(summary.results) == {"a@x.com", "c@x.com"}
    assert list(summary.failures) == ["bad@x.com"]
    assert "mj-0013" in summary.failures["bad@x.com"]


def test_rerun_after_partial_failure_only_sends_to_the_missing_recipient():
    """Models Mailjet's campaign de-duplication: a repeat to the same contact queues nothing."""
    delivered: set[str] = set()
    fail_c = [True]

    def handler(req):
        m = json.loads(req.content)["Messages"][0]
        to = m["To"][0]["Email"]
        if to == "c@x.com" and fail_c[0]:
            return httpx.Response(500)
        if (to, m["CustomCampaign"]) in delivered:
            return httpx.Response(200, json={"Messages": [{"Status": "success", "To": []}]})
        delivered.add((to, m["CustomCampaign"]))
        return ok(to)

    s = sender(handler, attempts=1)
    first = deliver(s, ["a@x.com", "b@x.com", "c@x.com"])
    assert list(first.failures) == ["c@x.com"]
    fail_c[0] = False
    second = deliver(s, ["a@x.com", "b@x.com", "c@x.com"])
    assert second.ok
    assert {a: r.status for a, r in second.results.items()} == {
        "a@x.com": "already-sent", "b@x.com": "already-sent", "c@x.com": "sent"}
    assert len(delivered) == 3  # exactly one email per recipient overall


def test_pacing_pauses_between_recipients_only():
    pauses = []
    s = MailjetSender("k", "s", httpx.Client(transport=httpx.MockTransport(lambda r: ok())), sleep=pauses.append)
    deliver(s, ["a@x.com", "b@x.com", "c@x.com"])
    assert pauses == [0.6, 0.6]


def test_mask_hides_most_of_the_address():
    assert mask("alice@example.com") == "a***@example.com"


def test_real_mailjet_401_body_shape_without_error_code():
    """Shape captured from the live API with invalid credentials (no ErrorCode field)."""
    body = {"ErrorIdentifier": "a577bd0f", "StatusCode": 401,
            "ErrorMessage": "API key authentication/authorization failure."}
    with pytest.raises(SendError, match="HTTP 401 API key authentication/authorization failure"):
        send(sender(lambda req: httpx.Response(401, json=body)))


# ---- data freshness (the "email shows old prices" bug) ----

@pytest.mark.skipif(not has_mjml(), reason="mjml not installed")
def test_two_day_old_prices_are_refused_by_default(tmp_path):
    two_days_later = datetime(2026, 12, 17, 4, 0, tzinfo=UTC)  # DB newest point is 15 Dec
    with pytest.raises(StaleDataError):
        build_report(Settings(_env_file=None), make_db(tmp_path), "evening", two_days_later)


@pytest.mark.skipif(not has_mjml(), reason="mjml not installed")
def test_prices_from_yesterday_are_sent_but_visibly_flagged(tmp_path):
    next_day = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
    rep = build_report(Settings(_env_file=None), make_db(tmp_path), "evening", next_day)
    assert "Latest available prices are from 15 Dec 2026, not today (16 Dec 2026)" in rep.html
    assert "NOTE: Latest available prices are from 15 Dec 2026" in rep.text


@pytest.mark.skipif(not has_mjml(), reason="mjml not installed")
def test_no_notice_when_prices_are_from_today(tmp_path):
    rep = build_report(Settings(_env_file=None), make_db(tmp_path), "morning", NOW)
    assert "Latest available prices" not in rep.html and "NOTE:" not in rep.text
