import httpx
import pytest
from typer.testing import CliRunner

import app.cli as cli
from app.config import Settings
from app.report.sender import MailjetSender
from app.report.service import Report

runner = CliRunner()
REPORT = Report("Subj", "<p>cid:gold-chart-24k</p>", "text", b"png", "2026-12-15", "morning")


def settings(**env):
    base = {"MAILJET_API_KEY": "pub", "MAILJET_API_SECRET": "priv",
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
