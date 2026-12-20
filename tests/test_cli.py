import httpx
import pytest
from fake_smtp import FakeSMTP, new_world
from typer.testing import CliRunner

import app.cli as cli
from app.config import Settings
from app.report.gmail import GmailSender
from app.report.sender import MailjetSender
from app.report.service import Report

runner = CliRunner()
REPORT = Report("Subj", "<p>cid:gold-chart-24k</p>", "text", b"png", "2026-12-15", "morning")


def settings(**env):
    base = {"EMAIL_PROVIDER": "mailjet", "MAILJET_API_KEY": "pub", "MAILJET_API_SECRET": "priv",
            "EMAIL_FROM": "Gold Brief <me@gmail.com>", "EMAIL_TO": "a@x.com,b@y.org"}
    return Settings(_env_file=None, **{**base, **env})


@pytest.fixture
def wire(monkeypatch):
    """Patch settings, report building and the HTTP layer; returns the recorded Mailjet requests."""
    calls: list[dict] = []

    def install(s, handler=None):
        import json

        def default(req):
            body = json.loads(req.content)
            calls.append(body)
            to = body["Messages"][0]["To"][0]["Email"]
            return httpx.Response(200, json={"Messages": [{"Status": "success", "To": [
                {"Email": to, "MessageID": len(calls), "MessageUUID": "u"}]}]})

        h = handler or default
        monkeypatch.setattr(cli, "get_settings", lambda: s)
        monkeypatch.setattr(cli, "resolve_db", lambda _s: None)
        monkeypatch.setattr(cli, "build_report", lambda *a, **k: REPORT)
        monkeypatch.setattr(cli, "MailjetSender", lambda key, secret: MailjetSender(
            key, secret, httpx.Client(transport=httpx.MockTransport(h)), sleep=lambda _s: None, jitter=lambda: 0))
        return calls

    return install


def test_report_sends_one_email_per_recipient_with_campaign(wire):
    calls = wire(settings())
    result = runner.invoke(cli.app, ["report", "--slot", "morning"])
    assert result.exit_code == 0, result.output
    assert [c["Messages"][0]["To"][0]["Email"] for c in calls] == ["a@x.com", "b@y.org"]
    assert {c["Messages"][0]["CustomCampaign"] for c in calls} == {"gold-brief-mumbai-2026-12-15-morning"}
    assert calls[0]["Messages"][0]["From"] == {"Email": "me@gmail.com", "Name": "Gold Brief"}


def test_report_exits_nonzero_after_trying_everyone_when_one_recipient_fails(wire):
    import json
    seen = []

    def handler(req):
        to = json.loads(req.content)["Messages"][0]["To"][0]["Email"]
        seen.append(to)
        if to == "a@x.com":
            return httpx.Response(403, json={"Messages": [{"Status": "error", "Errors": [
                {"ErrorCode": "send-0008", "ErrorMessage": "not authorized"}]}]})
        return httpx.Response(200, json={"Messages": [{"Status": "success", "To": [{"Email": to, "MessageID": 1}]}]})

    wire(settings(), handler)
    result = runner.invoke(cli.app, ["report", "--slot", "morning"])
    assert result.exit_code == 1
    assert seen == ["a@x.com", "b@y.org"]  # the second recipient was still attempted


@pytest.mark.parametrize("env", [
    {"MAILJET_API_KEY": ""}, {"MAILJET_API_SECRET": ""}, {"EMAIL_FROM": ""}, {"EMAIL_TO": ""},
])
def test_report_fails_fast_when_email_config_is_missing(wire, env):
    calls = wire(settings(**env))
    result = runner.invoke(cli.app, ["report", "--slot", "morning"])
    assert result.exit_code == 1 and calls == []


@pytest.mark.parametrize("env", [{"EMAIL_TO": "a@x.com, oops"}, {"EMAIL_FROM": "not an address"}])
def test_report_rejects_invalid_addresses_before_sending(wire, env):
    calls = wire(settings(**env))
    assert runner.invoke(cli.app, ["report", "--slot", "morning"]).exit_code == 1
    assert calls == []


def test_dry_run_needs_no_email_config_and_sends_nothing(wire, tmp_path):
    calls = wire(settings(MAILJET_API_KEY="", MAILJET_API_SECRET="", EMAIL_FROM="", EMAIL_TO=""))
    result = runner.invoke(cli.app, ["report", "--slot", "morning", "--dry-run", "--out", str(tmp_path)])
    assert result.exit_code == 0 and calls == []
    assert (tmp_path / "report.html").read_text() == "<p>chart.png</p>"  # cid rewritten for local preview


def test_mail_check_uses_sandbox_and_sends_nothing(wire):
    calls = wire(settings())
    result = runner.invoke(cli.app, ["mail-check"])
    assert result.exit_code == 0, result.output
    assert len(calls) == 2 and all(c["SandboxMode"] is True for c in calls)


def test_mail_check_reports_rejected_sender(wire):
    def handler(req):
        return httpx.Response(403, json={"Messages": [{"Status": "error", "Errors": [
            {"ErrorCode": "send-0008", "ErrorMessage": "sender not authorized"}]}]})

    wire(settings(), handler)
    assert runner.invoke(cli.app, ["mail-check"]).exit_code == 1


def test_daily_scrapes_before_reporting_and_stops_if_scrape_fails(monkeypatch):
    order = []
    monkeypatch.setattr(cli, "scrape", lambda: order.append("scrape"))
    monkeypatch.setattr(cli, "report", lambda **kw: order.append("report"))
    assert runner.invoke(cli.app, ["daily", "--dry-run"]).exit_code == 0
    assert order == ["scrape", "report"]

    import typer

    def failing():
        order.append("scrape-failed")
        raise typer.Exit(1)

    order.clear()
    monkeypatch.setattr(cli, "scrape", failing)
    assert runner.invoke(cli.app, ["daily", "--dry-run"]).exit_code == 1
    assert order == ["scrape-failed"]  # never reports on stale data after a failed scrape


# ---- Gmail provider ----

def gmail_settings(tmp_path, **env):
    base = {"EMAIL_PROVIDER": "gmail", "GMAIL_USER": "me@gmail.com", "GMAIL_APP_PASSWORD": "abcd efgh ijkl mnop",
            "EMAIL_FROM": "", "EMAIL_TO": "a@x.com,b@y.org", "DELIVERY_LOG_PATH": str(tmp_path / "deliveries.jsonl")}
    return Settings(_env_file=None, **{**base, **env})


@pytest.fixture
def gmail_wire(monkeypatch):
    """Patch settings/report building and route GmailSender to a fake SMTP server."""
    def install(s, world=None):
        world = world or new_world()
        monkeypatch.setattr(cli, "get_settings", lambda: s)
        monkeypatch.setattr(cli, "resolve_db", lambda _s: None)
        monkeypatch.setattr(cli, "build_report", lambda *a, **k: REPORT)
        monkeypatch.setattr(cli, "GmailSender", lambda user, pw, log, resend_uncertain=False: GmailSender(
            user, pw, log, resend_uncertain=resend_uncertain, smtp_factory=lambda: FakeSMTP(world),
            sleep=lambda _s: None, jitter=lambda: 0))
        return world
    return install


def test_gmail_report_sends_one_private_email_per_recipient_and_records_them(gmail_wire, tmp_path):
    world = gmail_wire(gmail_settings(tmp_path))
    result = runner.invoke(cli.app, ["report", "--slot", "morning"])
    assert result.exit_code == 0, result.output
    assert [m["To"] for m in world["sent"]] == ["a@x.com", "b@y.org"]
    assert all(m["From"] == "me@gmail.com" for m in world["sent"])
    log_text = (tmp_path / "deliveries.jsonl").read_text()
    assert log_text.count("\n") == 2 and "x.com" not in log_text and "y.org" not in log_text


def test_gmail_rerun_of_the_same_slot_sends_nothing_more(gmail_wire, tmp_path, caplog):
    world = gmail_wire(gmail_settings(tmp_path))
    assert runner.invoke(cli.app, ["report", "--slot", "morning"]).exit_code == 0
    assert runner.invoke(cli.app, ["report", "--slot", "morning"]).exit_code == 0
    assert len(world["sent"]) == 2  # the daily cap held without any provider-side de-duplication
    caplog.clear()
    with caplog.at_level("INFO"):
        runner.invoke(cli.app, ["report", "--slot", "morning"])
    assert "already-sent" in caplog.text and "0 sent, 2 already sent" in caplog.text


def test_gmail_uncertain_blocks_and_fails_until_resend_uncertain(gmail_wire, tmp_path):
    import smtplib
    world = new_world(send_errors=[smtplib.SMTPServerDisconnected("gone")])
    gmail_wire(gmail_settings(tmp_path, EMAIL_TO="a@x.com"), world)
    assert runner.invoke(cli.app, ["report", "--slot", "morning"]).exit_code == 1  # ends uncertain
    blocked = runner.invoke(cli.app, ["report", "--slot", "morning"])
    assert blocked.exit_code == 1 and world["sent"] == []  # not auto-resent, a human must decide
    forced = runner.invoke(cli.app, ["report", "--slot", "morning", "--resend-uncertain"])
    assert forced.exit_code == 0 and [m["To"] for m in world["sent"]] == ["a@x.com"]


def test_gmail_needs_only_gmail_settings_not_mailjet_ones(gmail_wire, tmp_path):
    world = gmail_wire(gmail_settings(tmp_path, MAILJET_API_KEY="", MAILJET_API_SECRET=""))
    assert runner.invoke(cli.app, ["report", "--slot", "morning"]).exit_code == 0 and len(world["sent"]) == 2


@pytest.mark.parametrize("env", [{"GMAIL_USER": ""}, {"GMAIL_APP_PASSWORD": ""}, {"EMAIL_TO": ""}])
def test_gmail_fails_fast_when_its_settings_are_missing(gmail_wire, tmp_path, env):
    world = gmail_wire(gmail_settings(tmp_path, **env))
    assert runner.invoke(cli.app, ["report", "--slot", "morning"]).exit_code == 1
    assert world["instances"] == []


def test_gmail_from_address_must_match_the_gmail_user(gmail_wire, tmp_path):
    world = gmail_wire(gmail_settings(tmp_path, EMAIL_FROM="Gold <someone-else@gmail.com>"))
    assert runner.invoke(cli.app, ["report", "--slot", "morning"]).exit_code == 1
    assert world["instances"] == []


def test_invalid_provider_name_fails_fast(wire):
    calls = wire(settings(EMAIL_PROVIDER="sendgrid"))
    assert runner.invoke(cli.app, ["report", "--slot", "morning"]).exit_code == 1 and calls == []


def test_gmail_dry_run_needs_no_credentials(gmail_wire, tmp_path):
    world = gmail_wire(gmail_settings(tmp_path, GMAIL_USER="", GMAIL_APP_PASSWORD="", EMAIL_TO=""))
    result = runner.invoke(cli.app, ["report", "--slot", "morning", "--dry-run", "--out", str(tmp_path)])
    assert result.exit_code == 0 and world["instances"] == []


def test_gmail_mail_check_logs_in_and_sends_nothing(gmail_wire, tmp_path):
    world = gmail_wire(gmail_settings(tmp_path))
    result = runner.invoke(cli.app, ["mail-check"])
    assert result.exit_code == 0, result.output
    assert len(world["logins"]) == 1 and world["sent"] == []
    assert not (tmp_path / "deliveries.jsonl").exists()


def test_gmail_mail_check_reports_login_failure(gmail_wire, tmp_path):
    import smtplib
    gmail_wire(gmail_settings(tmp_path), new_world(login_error=smtplib.SMTPAuthenticationError(535, b"bad")))
    assert runner.invoke(cli.app, ["mail-check"]).exit_code == 1


def test_daily_passes_resend_uncertain_through(monkeypatch):
    seen = {}
    monkeypatch.setattr(cli, "scrape", lambda: None)
    monkeypatch.setattr(cli, "report", lambda **kw: seen.update(kw))
    runner.invoke(cli.app, ["daily", "--resend-uncertain", "--dry-run"])
    assert seen["resend_uncertain"] is True


def test_resend_uncertain_is_ignored_with_a_warning_for_mailjet(wire):
    calls = wire(settings())
    result = runner.invoke(cli.app, ["report", "--slot", "morning", "--resend-uncertain"])
    assert result.exit_code == 0 and len(calls) == 2


def test_gmail_is_the_default_provider_when_none_is_configured(gmail_wire, tmp_path):
    """No EMAIL_PROVIDER and no Mailjet variables: Gmail is used."""
    s = Settings(_env_file=None, GMAIL_USER="me@gmail.com", GMAIL_APP_PASSWORD="abcd efgh ijkl mnop",
                 EMAIL_TO="a@x.com", DELIVERY_LOG_PATH=str(tmp_path / "d.jsonl"))
    assert s.provider == "gmail"
    world = gmail_wire(s)
    assert runner.invoke(cli.app, ["report", "--slot", "morning"]).exit_code == 0
    assert [m["To"] for m in world["sent"]] == ["a@x.com"]


# ---- cleanup-sent ----

class FakeCleaner:
    instances: list = []

    def __init__(self, user, password):
        self.user, self.password, self.calls = user, password, []
        FakeCleaner.instances.append(self)

    def run(self, **kw):
        from datetime import UTC, datetime

        from app.report.mailbox_cleanup import Candidate, CleanupResult
        self.calls.append(kw)
        found = [Candidate("1", "Gold Brief | Mumbai | 01 Dec 2026 | Morning Report", datetime(2026, 12, 1, 3, 30, tzinfo=UTC))]
        return CleanupResult(found, len(found) if kw["apply"] else 0)


@pytest.fixture
def cleanup(monkeypatch):
    FakeCleaner.instances = []
    monkeypatch.setattr(cli, "GmailCleaner", FakeCleaner)

    def install(s):
        monkeypatch.setattr(cli, "get_settings", lambda: s)
        return FakeCleaner.instances
    return install


def test_cleanup_sent_previews_by_default(cleanup, tmp_path):
    inst = cleanup(gmail_settings(tmp_path))
    result = runner.invoke(cli.app, ["cleanup-sent"])
    assert result.exit_code == 0, result.output
    assert "Gold Brief | Mumbai | 01 Dec 2026 | Morning Report" in result.output
    assert inst[0].calls == [{"older_than_days": 7, "apply": False, "max_messages": 200}]


def test_cleanup_sent_apply_and_options_are_passed_through(cleanup, tmp_path):
    inst = cleanup(gmail_settings(tmp_path))
    assert runner.invoke(cli.app, ["cleanup-sent", "--apply", "--older-than-days", "14", "--max", "50"]).exit_code == 0
    assert inst[0].calls == [{"older_than_days": 14, "apply": True, "max_messages": 50}]
    assert (inst[0].user, inst[0].password) == ("me@gmail.com", "abcd efgh ijkl mnop")


def test_cleanup_sent_does_not_show_recipient_addresses_only_subject_and_time(cleanup, tmp_path):
    cleanup(gmail_settings(tmp_path))
    out = runner.invoke(cli.app, ["cleanup-sent"]).output
    assert "@" not in out and "2026-12-01 09:00" in out  # IST timestamp


def test_cleanup_sent_refuses_for_mailjet(cleanup, tmp_path):
    inst = cleanup(gmail_settings(tmp_path, EMAIL_PROVIDER="mailjet"))
    assert runner.invoke(cli.app, ["cleanup-sent", "--apply"]).exit_code == 1 and inst == []


@pytest.mark.parametrize("env", [{"GMAIL_USER": ""}, {"GMAIL_APP_PASSWORD": ""}])
def test_cleanup_sent_needs_gmail_credentials(cleanup, tmp_path, env):
    inst = cleanup(gmail_settings(tmp_path, **env))
    assert runner.invoke(cli.app, ["cleanup-sent"]).exit_code == 1 and inst == []


def test_cleanup_sent_rejects_a_zero_or_negative_retention(cleanup, tmp_path):
    cleanup(gmail_settings(tmp_path))
    assert runner.invoke(cli.app, ["cleanup-sent", "--older-than-days", "0"]).exit_code != 0


def test_cleanup_sent_failure_exits_nonzero(monkeypatch, tmp_path):
    from app.report.mailbox_cleanup import CleanupError

    class Boom:
        def __init__(self, *a): ...
        def run(self, **kw): raise CleanupError("Gmail rejected the IMAP login")

    monkeypatch.setattr(cli, "GmailCleaner", Boom)
    monkeypatch.setattr(cli, "get_settings", lambda: gmail_settings(tmp_path))
    assert runner.invoke(cli.app, ["cleanup-sent", "--apply"]).exit_code == 1
