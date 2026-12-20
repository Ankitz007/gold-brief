"""Email delivery: the shared per-recipient fan-out and the Mailjet provider.

Exactly one provider is used per deployment (EMAIL_PROVIDER). The Gmail provider lives in
gmail.py; both share `BaseSender.send_to_each`.

Mailjet's "at most two emails per recipient per day" guarantee has no database behind it.
Each message carries `CustomCampaign = gold-brief-{city}-{IST date}-{slot}` and
`DeduplicateCampaign = true`, so Mailjet itself refuses to email the same contact twice
within that campaign. That also makes retries after an ambiguous timeout safe.
"""

from __future__ import annotations

import base64
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

log = logging.getLogger(__name__)
MAILJET_URL = "https://api.mailjet.com/v3.1/send"


class SendError(RuntimeError):
    pass


@dataclass(frozen=True)
class SendResult:
    status: str  # "sent" | "already-sent" | "sandbox-ok"
    message_id: str | None = None


@dataclass(frozen=True)
class DeliverySummary:
    results: dict[str, SendResult] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.failures


def campaign_name(city: str, ist_date: str, slot: str) -> str:
    """One campaign per city, IST day and slot. Mailjet de-duplicates per contact within it."""
    return f"gold-brief-{city}-{ist_date}-{slot}"


def mask(address: str) -> str:
    local, _, domain = address.partition("@")
    return f"{local[:1]}***@{domain}"


class BaseSender:
    """Provider-independent fan-out. Subclasses implement `_deliver_one` and `check`."""

    default_pause = 0.6  # seconds between recipients
    _sleep = staticmethod(time.sleep)

    def send_to_each(self, *, recipients: list[str], pause: float | None = None, **message) -> DeliverySummary:
        """One email per recipient: nobody sees the others, and one failure never blocks the rest.

        Rerunning the same slot is safe: the provider-specific mechanism (Mailjet's campaign
        de-duplication, or the Gmail sent-record) skips recipients who already got it.
        """
        pause = self.default_pause if pause is None else pause
        results: dict[str, SendResult] = {}
        failures: dict[str, str] = {}
        for i, address in enumerate(recipients):
            if i and pause:
                self._sleep(pause)
            try:
                results[address] = self._deliver_one(address, **message)
                log.info("Recipient %s: %s", mask(address), results[address].status)
            except SendError as exc:
                failures[address] = str(exc)
                log.error("Recipient %s failed: %s", mask(address), exc)
        return DeliverySummary(results, failures)

    def _deliver_one(self, to: str, **message) -> SendResult:
        raise NotImplementedError

    def check(self, **kwargs) -> None:
        """Validate credentials/sender WITHOUT sending anything; raise SendError on failure."""
        raise NotImplementedError


class MailjetSender(BaseSender):
    def __init__(self, api_key: str, api_secret: str, client: httpx.Client | None = None,
                 attempts: int = 3, sleep=time.sleep, jitter=random.random) -> None:
        self._auth = (api_key, api_secret)
        self._client = client or httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0))
        self._attempts = attempts
        self._sleep = sleep
        self._jitter = jitter

    def _deliver_one(self, to: str, **message) -> SendResult:
        return self.send(to=to, **message)

    def check(self, *, recipients: list[str], from_email: str, from_name: str, chart_png: bytes) -> None:
        """Mailjet SandboxMode: the whole payload is validated, nothing is delivered."""
        for address in recipients:
            self.send(from_email=from_email, from_name=from_name, to=address, subject="mail-check",
                      html="<p>mail-check</p>", text="mail-check", chart_png=chart_png,
                      chart_cid="check", campaign="gold-brief-mail-check", sandbox=True)

    # -- single message --------------------------------------------------
    def send(self, *, from_email: str, from_name: str, to: str, subject: str, html: str, text: str,
             chart_png: bytes, chart_cid: str, campaign: str, sandbox: bool = False) -> SendResult:
        payload: dict[str, Any] = {
            "Messages": [{
                "From": {"Email": from_email, **({"Name": from_name} if from_name else {})},
                "To": [{"Email": to}],
                "Subject": subject,
                "TextPart": text,
                "HTMLPart": html,
                "InlinedAttachments": [{
                    "ContentType": "image/png",
                    "Filename": "chart.png",
                    "Base64Content": base64.b64encode(chart_png).decode(),
                    "ContentID": chart_cid,
                }],
                "CustomCampaign": campaign,
                "DeduplicateCampaign": True,
                # Keep the Goodreturns link un-rewritten and avoid tracking pixels.
                "TrackOpens": "disabled",
                "TrackClicks": "disabled",
            }],
        }
        if sandbox:
            payload["SandboxMode"] = True

        last: str = "unknown"
        for attempt in range(1, self._attempts + 1):
            try:
                resp = self._client.post(MAILJET_URL, json=payload, auth=self._auth)
            except httpx.TransportError as exc:
                # Outcome unknown. Retrying is safe only because DeduplicateCampaign
                # stops Mailjet emailing this contact twice in the same campaign.
                last = f"network error ({type(exc).__name__})"
                log.warning("Mailjet %s (attempt %d/%d)", last, attempt, self._attempts)
                self._backoff(attempt)
                continue

            if resp.status_code == 429 or resp.status_code >= 500:
                last = f"HTTP {resp.status_code}"
                log.warning("Mailjet %s (attempt %d/%d)", last, attempt, self._attempts)
                self._backoff(attempt)
                continue
            return self._interpret(resp, sandbox)
        raise SendError(f"delivery state uncertain after {self._attempts} attempts: {last}")

    def _backoff(self, attempt: int) -> None:
        self._sleep(2**attempt + self._jitter())

    @staticmethod
    def _interpret(resp: httpx.Response, sandbox: bool) -> SendResult:
        try:
            data = resp.json()
        except ValueError:
            raise SendError(f"Mailjet returned HTTP {resp.status_code} with a non-JSON body") from None
        messages = data.get("Messages") if isinstance(data, dict) else None
        first = messages[0] if isinstance(messages, list) and messages and isinstance(messages[0], dict) else None

        if resp.status_code == 200 and first and first.get("Status") == "success":
            if sandbox:
                return SendResult("sandbox-ok")
            targets = first.get("To") or []
            ids = [str(t.get("MessageID") or t.get("MessageUUID")) for t in targets
                   if isinstance(t, dict) and (t.get("MessageID") or t.get("MessageUUID"))]
            if ids:
                return SendResult("sent", ids[0])
            # Accepted but nothing queued for the recipient: what a campaign-deduplicated
            # repeat is expected to look like (Mailjet doesn't document this response).
            log.warning("Mailjet accepted the request but queued no message; treating as already sent "
                        "(campaign de-duplication)")
            return SendResult("already-sent")

        raise SendError(f"Mailjet rejected the email: HTTP {resp.status_code} {_describe_errors(data, first)}")


def _describe_errors(data: Any, first: dict | None) -> str:
    """Mailjet's error codes and messages (descriptive text only, never credentials)."""
    parts: list[str] = []
    errors = (first or {}).get("Errors") if first else None
    if isinstance(errors, list):
        for e in errors[:3]:
            if isinstance(e, dict):
                parts.append(f"{e.get('ErrorCode', '')}: {e.get('ErrorMessage', '')}".strip(": "))
    elif isinstance(data, dict):
        parts.append(f"{data.get('ErrorCode', '')}: {data.get('ErrorMessage', '')}".strip(": "))
    return "; ".join(p for p in parts if p)[:400]
