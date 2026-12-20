"""Gmail SMTP delivery (smtp.gmail.com:587, STARTTLS, app password). Standard library only.

Gmail has no de-duplication, so the "at most two emails per recipient per day" cap is kept by
`DeliveryLog`: a recipient already marked `sent` for the slot is skipped. Sending is split in
two phases so ambiguity is explicit:

* phase 1 (connect, STARTTLS, login): nothing has been sent, so failures are retried;
* phase 2 (submit the message): a server rejection means "not sent", but a disconnect or
  timeout means Gmail MAY have accepted it. That is recorded as `uncertain` and never retried
  automatically, because a retry could duplicate the email.
"""

from __future__ import annotations

import logging
import random
import smtplib
import time
from collections.abc import Callable
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

from app.report.delivery_log import SENT, UNCERTAIN, DeliveryLog
from app.report.sender import BaseSender, SendError, SendResult, mask

log = logging.getLogger(__name__)
GMAIL_HOST, GMAIL_PORT = "smtp.gmail.com", 587

AUTH_HINT = ("Gmail rejected the login. Use an APP PASSWORD (not your normal password): turn on 2-Step "
             "Verification, then create one at https://myaccount.google.com/apppasswords")


class UncertainDelivery(SendError):
    """The message may or may not have been accepted by Gmail."""


def _default_smtp() -> smtplib.SMTP:
    return smtplib.SMTP(GMAIL_HOST, GMAIL_PORT, timeout=30)


class GmailSender(BaseSender):
    default_pause = 0.0

    def __init__(self, user: str, app_password: str, delivery_log: DeliveryLog, *,
                 resend_uncertain: bool = False, smtp_factory: Callable[[], smtplib.SMTP] = _default_smtp,
                 attempts: int = 3, sleep=time.sleep, jitter=random.random) -> None:
        self._user = user
        self._password = app_password.replace(" ", "")  # Google shows app passwords in 4 groups
        self._log = delivery_log
        self._resend_uncertain = resend_uncertain
        self._factory = smtp_factory
        self._attempts = attempts
        self._sleep = sleep
        self._jitter = jitter

    # -- connection (phase 1: safe to retry, nothing has been sent) -------------------------
    def _open(self) -> smtplib.SMTP:
        last, stage = "unknown", "connect"
        for attempt in range(1, self._attempts + 1):
            smtp = None
            stage = "connect"
            try:
                smtp = self._factory()
                smtp.ehlo()
                smtp.starttls()
                smtp.ehlo()
                stage = "login"
                smtp.login(self._user, self._password)
                return smtp
            except smtplib.SMTPAuthenticationError as exc:
                self._close(smtp)
                raise SendError(f"{AUTH_HINT} (server reply {exc.smtp_code})") from None
            except (smtplib.SMTPException, OSError) as exc:
                self._close(smtp)
                last = f"{type(exc).__name__}"
                log.warning("Gmail connection failed (%s), attempt %d/%d", last, attempt, self._attempts)
                if attempt < self._attempts:
                    self._sleep(2**attempt + self._jitter())
        if stage == "login":
            # Gmail drops the connection (instead of replying 535) for some bad logins, e.g. a
            # GMAIL_USER that is not a Gmail/Google Workspace address or a revoked app password.
            raise SendError(f"Gmail closed the connection during login ({last}). {AUTH_HINT}. "
                            "GMAIL_USER must be a Gmail or Google Workspace address")
        raise SendError(f"could not connect to Gmail after {self._attempts} attempts: {last}")

    @staticmethod
    def _close(smtp: smtplib.SMTP | None) -> None:
        if smtp is not None:
            try:
                smtp.quit()
            except Exception:  # noqa: BLE001  (best effort; connection may already be dead)
                try:
                    smtp.close()
                except Exception:  # noqa: BLE001
                    pass

    def check(self, **_ignored) -> None:
        """Log in and disconnect. Sends nothing."""
        self._close(self._open())

    # -- message ----------------------------------------------------------------------------
    def build_message(self, *, to: str, from_email: str, from_name: str, subject: str, html: str,
                      text: str, chart_png: bytes, chart_cid: str, campaign: str = "") -> EmailMessage:
        msg = EmailMessage()
        if campaign:
            msg["X-Gold-Brief"] = campaign  # lets mailbox cleanup recognise our emails (mailbox_cleanup.py)
        msg["From"] = formataddr((from_name, from_email))
        msg["To"] = to
        msg["Subject"] = subject
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain=from_email.split("@")[-1])
        msg.set_content(text)
        msg.add_alternative(html, subtype="html")
        # inline image: multipart/related inside the HTML alternative, referenced as cid:<chart_cid>
        msg.get_payload()[1].add_related(chart_png, "image", "png", cid=f"<{chart_cid}>",
                                         filename="chart.png", disposition="inline")
        return msg

    # -- one recipient ------------------------------------------------------------------------
    def _deliver_one(self, to: str, *, campaign: str, from_email: str, from_name: str, subject: str,
                     html: str, text: str, chart_png: bytes, chart_cid: str, **_ignored) -> SendResult:
        state = self._log.status(campaign, to)
        if state == SENT:
            return SendResult("already-sent")
        if state == UNCERTAIN and not self._resend_uncertain:
            raise SendError(
                "an earlier attempt for this slot ended in an unknown state (the email may have been "
                "delivered). Check the recipient's inbox or your Gmail Sent folder; if it did not arrive, "
                "rerun with --resend-uncertain")

        msg = self.build_message(to=to, from_email=from_email, from_name=from_name, subject=subject,
                                 html=html, text=text, chart_png=chart_png, chart_cid=chart_cid,
                                 campaign=campaign)
        smtp = self._open()
        try:
            try:
                smtp.send_message(msg)
            except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as exc:
                # Gmail answered and refused the message: definitively not sent, nothing recorded.
                raise SendError(f"Gmail refused the message: {type(exc).__name__} "
                                f"{getattr(exc, 'smtp_code', '')}".strip()) from None
            except (smtplib.SMTPException, OSError) as exc:
                self._log.record(campaign, to, UNCERTAIN)
                raise UncertainDelivery(
                    f"connection lost while sending ({type(exc).__name__}); the email to {mask(to)} may "
                    "or may not have been delivered. It was NOT retried to avoid a duplicate") from None
        finally:
            self._close(smtp)

        message_id = msg["Message-ID"]
        self._log.record(campaign, to, SENT, message_id)
        return SendResult("sent", message_id)
