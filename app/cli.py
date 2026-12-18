from __future__ import annotations

import logging
import struct
import zlib
from datetime import datetime
from pathlib import Path
from typing import Annotated

import typer

from app.config import get_settings
from app.report import analytics as an
from app.report.db_reader import IST, load_series, resolve_db
from app.report.formatting import inr, pct
from app.report.sender import MailjetSender, SendError, campaign_name
from app.report.service import CHART_CID, SLOTS, build_report, default_slot
from app.scrape.parser import ParseError, parse_history
from app.scrape.provider import GoodreturnsClient, TokenError
from app.scrape.store import connect, upsert_prices

app = typer.Typer(add_completion=False, help="Gold price scraper and report.")
log = logging.getLogger("app")


@app.callback()
def _main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # request URLs carry the token


@app.command()
def scrape() -> None:
    """Fetch the full Goodreturns history and upsert it into the SQLite DB."""
    s = get_settings()
    client = GoodreturnsClient(s.city, s.city_page_url, s.graph_url)
    try:
        payload = client.fetch_history()
        points = parse_history(payload)
    except (TokenError, ParseError) as exc:
        log.error("Scrape failed: %s", exc)
        raise typer.Exit(1) from exc
    finally:
        client.close()
    conn = connect(s.db_path)
    result = upsert_prices(conn, s.city, points)
    conn.close()
    log.info("Parsed %d rows for %s: %d inserted, %d updated, %d unchanged",
             len(points), s.city, result.inserted, result.updated, result.unchanged)


@app.command()
def analytics() -> None:
    """Print current prices and period changes."""
    s = get_settings()
    db = resolve_db(s)
    today = datetime.now(IST).date()
    try:
        for karat in (24, 22):
            series = load_series(db, s.city, karat)
            cur = an.current_price(series, today, s.max_current_age_days)
            typer.echo(f"{karat}K  {inr(cur.price)}/g  (as of {cur.on})")
            for c in an.performance(series, cur, s.max_reference_gap_days):
                if c.change is None:
                    typer.echo(f"  {c.days:>3}d  n/a")
                else:
                    flag = "  [stale ref]" if c.stale else ""
                    typer.echo(f"  {c.days:>3}d  {inr(c.change, signed=True):>12}  {pct(c.pct):>8}  vs {c.reference_date}{flag}")
    except an.StaleDataError as exc:
        log.error("%s", exc)
        raise typer.Exit(1) from exc


@app.command()
def report(
    slot: Annotated[str | None, typer.Option(help="morning | evening (default: from IST time)")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Render only; do not send")] = False,
    out: Annotated[Path, typer.Option(help="Where --dry-run writes the preview")] = Path("out"),
) -> None:
    """Render the report and (unless --dry-run) send it via Mailjet."""
    s = get_settings()
    now = datetime.now(IST)
    slot = slot or default_slot(now)
    if slot not in SLOTS:
        raise typer.BadParameter(f"slot must be one of {SLOTS}")
    sender = None if dry_run else _mail_sender(s)  # fail fast on missing/invalid email config
    try:
        rep = build_report(s, resolve_db(s), slot, now)
    except (an.StaleDataError, FileNotFoundError) as exc:
        log.error("Report aborted, not sending misleading data: %s", exc)
        raise typer.Exit(1) from exc

    if dry_run:
        out.mkdir(parents=True, exist_ok=True)
        (out / "report.html").write_text(rep.html.replace(f"cid:{CHART_CID}", "chart.png"), encoding="utf-8")
        (out / "report.txt").write_text(rep.text, encoding="utf-8")
        (out / "chart.png").write_bytes(rep.chart_png)
        log.info("Dry run: wrote preview to %s/ (subject: %s)", out, rep.subject)
        return

    from_name, from_email = s.sender
    summary = sender.send_to_each(
        recipients=s.recipients, from_email=from_email, from_name=from_name,
        campaign=campaign_name(s.city, rep.ist_date, slot),
        subject=rep.subject, html=rep.html, text=rep.text,
        chart_png=rep.chart_png, chart_cid=CHART_CID,
    )
    sent = sum(r.status == "sent" for r in summary.results.values())
    already = len(summary.results) - sent
    log.info("Delivery: %d sent, %d already sent, %d failed (of %d recipients)",
             sent, already, len(summary.failures), len(s.recipients))
    if not summary.ok:
        raise typer.Exit(1)


@app.command()
def daily(
    slot: Annotated[str | None, typer.Option(help="morning | evening (default: from IST time)")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Render only; do not send")] = False,
    out: Annotated[Path, typer.Option(help="Where --dry-run writes the preview")] = Path("out"),
) -> None:
    """Scrape the latest prices, then report. Use this locally: `report` alone never fetches new data."""
    scrape()
    report(slot=slot, dry_run=dry_run, out=out)


def _mail_sender(s) -> MailjetSender:
    """Validate email configuration up front and build the sender (exits with a clear message)."""
    try:
        s.sender, s.recipients  # noqa: B018  (property access validates the values)
    except ValueError as exc:
        log.error("%s", exc)
        raise typer.Exit(1) from exc
    if not (s.mailjet_api_key and s.mailjet_api_secret and s.email_from and s.recipients):
        log.error("MAILJET_API_KEY, MAILJET_API_SECRET, EMAIL_FROM and EMAIL_TO are required to send")
        raise typer.Exit(1)
    return MailjetSender(s.mailjet_api_key, s.mailjet_api_secret)


def _tiny_png() -> bytes:
    """A valid 1x1 transparent PNG, used only by `mail-check`."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))
    header = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
    pixel = zlib.compress(b"\x00\x00\x00\x00\x00")
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixel) + chunk(b"IEND", b"")


@app.command("mail-check")
def mail_check() -> None:
    """Validate Mailjet credentials, the sender address and the recipient list WITHOUT sending.

    Uses Mailjet's SandboxMode: the full payload is validated but nothing is delivered.
    """
    s = get_settings()
    sender = _mail_sender(s)
    from_name, from_email = s.sender
    try:
        for address in s.recipients:
            sender.send(from_email=from_email, from_name=from_name, to=address, subject="mail-check",
                        html="<p>mail-check</p>", text="mail-check", chart_png=_tiny_png(),
                        chart_cid="check", campaign="gold-brief-mail-check", sandbox=True)
    except SendError as exc:
        log.error("Mailjet check failed: %s", exc)
        raise typer.Exit(1) from exc
    log.info("Mailjet check passed for %d recipient(s); nothing was sent", len(s.recipients))
