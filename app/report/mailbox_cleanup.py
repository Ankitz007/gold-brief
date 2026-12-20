"""Tidy the sender's Gmail *Sent* folder: move old Gold Brief emails to Trash.

Every report sent through Gmail SMTP leaves a copy in the account's Sent folder. This module
finds the copies we created and moves the old ones to Trash (recoverable for 30 days) over
IMAP, using the same app password as sending. It only touches the sender account's own copies;
recipients' copies are out of reach. It has no effect on the two-a-day cap, which is kept by
`DeliveryLog`, not by the mailbox.

Safety: the IMAP search is only a coarse pre-filter. The authoritative gate is a strict check
on each message's own headers (From, exact subject format or our X-Gold-Brief header, age).
Nothing is changed unless `apply=True`, and Trash (not permanent delete) is the only action.
"""

from __future__ import annotations

import email
import imaplib
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email import policy
from email.utils import parseaddr, parsedate_to_datetime

log = logging.getLogger(__name__)
IMAP_HOST, IMAP_PORT = "imap.gmail.com", 993
BATCH = 100
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
SUBJECT_PREFIX = "Gold Brief |"
# Exactly what service.build_report produces: "Gold Brief | Mumbai | 15 Dec 2026 | Morning Report"
SUBJECT_RE = re.compile(r"^Gold Brief \| .+ \| \d{1,2} [A-Z][a-z]{2} \d{4} \| (?:Morning|Evening) Report$")
_LIST_RE = re.compile(rb'^\((?P<flags>[^)]*)\)\s+(?:"[^"]*"|NIL)\s+(?P<name>.+)$')
FETCH_FIELDS = "SUBJECT FROM DATE X-GOLD-BRIEF"

AUTH_HINT = ("Gmail rejected the IMAP login. Use the same APP PASSWORD as for sending "
             "(2-Step Verification on): https://myaccount.google.com/apppasswords")


class CleanupError(RuntimeError):
    pass


@dataclass(frozen=True)
class Candidate:
    uid: str
    subject: str
    sent_at: datetime


@dataclass(frozen=True)
class CleanupResult:
    matched: list[Candidate]
    moved: int  # 0 on a dry run


def _default_imap() -> imaplib.IMAP4:
    return imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=30)


def _imap_date(d: datetime) -> str:
    return f"{d.day:02d}-{_MONTHS[d.month - 1]}-{d.year}"  # locale-independent


def _quote(name: str) -> str:
    """imaplib does not quote mailbox names; `[Gmail]/Sent Mail` contains a space."""
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _uidset(uids: list[str]) -> str:
    return ",".join(uids)


def qualifies(headers: email.message.Message, *, user: str, cutoff: datetime) -> Candidate | None:
    """The authoritative gate. Returns a Candidate only if this is our email and old enough."""
    subject = " ".join(str(headers.get("Subject", "")).split())
    ours = bool(SUBJECT_RE.match(subject)) or bool(str(headers.get("X-Gold-Brief", "")).strip())
    if not ours:
        return None
    if parseaddr(str(headers.get("From", "")))[1].lower() != user.lower():
        return None
    try:
        sent_at = parsedate_to_datetime(str(headers.get("Date", "")))
    except (TypeError, ValueError):
        return None  # cannot establish its age: leave it alone
    if sent_at.tzinfo is None:
        sent_at = sent_at.replace(tzinfo=UTC)
    if not sent_at < cutoff:
        return None
    return Candidate("", subject, sent_at)


class GmailCleaner:
    def __init__(self, user: str, app_password: str, *, imap_factory: Callable[[], imaplib.IMAP4] = _default_imap,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._user = user
        self._password = app_password.replace(" ", "")
        self._factory = imap_factory
        self._now = now

    # -- public ------------------------------------------------------------------------------
    def run(self, *, older_than_days: int, apply: bool, max_messages: int = 200) -> CleanupResult:
        cutoff = self._now() - timedelta(days=older_than_days)
        imap = self._connect()
        try:
            sent, _trash = self._special_folders(imap)
            matched = self._find(imap, sent, cutoff)
            if len(matched) > max_messages:
                raise CleanupError(
                    f"{len(matched)} emails match, more than --max {max_messages}. Review the dry run, "
                    "then rerun with a higher --max if that is what you expect")
            if not apply or not matched:
                return CleanupResult(matched, 0)
            self._move_to_trash(imap, sent, matched)
            return CleanupResult(matched, len(matched))
        finally:
            self._logout(imap)

    # -- connection ------------------------------------------------------------------------------
    def _connect(self) -> imaplib.IMAP4:
        try:
            imap = self._factory()
        except (OSError, imaplib.IMAP4.error) as exc:
            raise CleanupError(f"could not reach Gmail IMAP ({type(exc).__name__})") from None
        try:
            imap.login(self._user, self._password)
        except imaplib.IMAP4.error:
            self._logout(imap)
            raise CleanupError(AUTH_HINT) from None
        except OSError as exc:
            self._logout(imap)
            raise CleanupError(f"connection to Gmail IMAP failed during login ({type(exc).__name__})") from None
        return imap

    @staticmethod
    def _logout(imap: imaplib.IMAP4) -> None:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001  (best effort)
            pass

    # -- folders -----------------------------------------------------------------------------------
    @staticmethod
    def _special_folders(imap: imaplib.IMAP4) -> tuple[str, str]:
        """Find Sent and Trash by their special-use attributes (names can be localized)."""
        typ, data = imap.list()
        if typ != "OK":
            raise CleanupError("could not list Gmail folders")
        found: dict[str, str] = {}
        for line in data:
            if not isinstance(line, bytes):
                continue
            m = _LIST_RE.match(line.strip())
            if not m:
                continue
            flags = m.group("flags").decode().lower().split()
            name = m.group("name").decode().strip()
            if name.startswith('"') and name.endswith('"'):
                name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            for attr in ("\\sent", "\\trash"):
                if attr in flags:
                    found[attr] = name
        if "\\sent" not in found or "\\trash" not in found:
            raise CleanupError("could not find the Sent and Trash folders (no \\Sent / \\Trash attributes)")
        return found["\\sent"], found["\\trash"]

    @staticmethod
    def _select(imap: imaplib.IMAP4, folder: str, *, readonly: bool) -> None:
        typ, _ = imap.select(_quote(folder), readonly=readonly)
        if typ != "OK":
            raise CleanupError(f"could not open folder {folder!r}")

    # -- find ----------------------------------------------------------------------------------------
    def _find(self, imap: imaplib.IMAP4, sent: str, cutoff: datetime) -> list[Candidate]:
        self._select(imap, sent, readonly=True)  # read-only: discovery can never change anything
        # Coarse prefilter. BEFORE has day granularity (and uses the server's date), so include
        # one extra day; the strict per-message Date check below is what decides.
        before = _imap_date(cutoff + timedelta(days=1))
        # Either identity: our subject prefix, or our header (an empty HEADER string matches any
        # message that has the field, RFC 3501). The strict check below decides what qualifies.
        typ, data = imap.uid("SEARCH", None,
                             f'(OR HEADER Subject "{SUBJECT_PREFIX}" HEADER X-Gold-Brief "" BEFORE {before})')
        if typ != "OK":
            raise CleanupError("Gmail search failed")
        uids = data[0].split() if data and data[0] else []
        uids = [u.decode() for u in uids]

        found: list[Candidate] = []
        for i in range(0, len(uids), BATCH):
            chunk = uids[i:i + BATCH]
            typ, rows = imap.uid("FETCH", _uidset(chunk), f"(BODY.PEEK[HEADER.FIELDS ({FETCH_FIELDS})])")
            if typ != "OK":
                raise CleanupError("Gmail fetch failed")
            for uid, raw in self._parse_fetch(rows):
                cand = qualifies(email.message_from_bytes(raw, policy=policy.default), user=self._user, cutoff=cutoff)
                if cand:
                    found.append(Candidate(uid, cand.subject, cand.sent_at))
        found.sort(key=lambda c: c.sent_at)
        return found

    @staticmethod
    def _parse_fetch(rows: list) -> list[tuple[str, bytes]]:
        out: list[tuple[str, bytes]] = []
        for i, item in enumerate(rows):
            if not isinstance(item, tuple):
                continue
            meta, raw = item[0], item[1]
            m = re.search(rb"UID (\d+)", meta)
            if not m and i + 1 < len(rows) and isinstance(rows[i + 1], bytes):
                m = re.search(rb"UID (\d+)", rows[i + 1])  # Gmail sometimes puts UID after the literal
            if m:
                out.append((m.group(1).decode(), raw))
        return out

    # -- act ------------------------------------------------------------------------------------------
    def _move_to_trash(self, imap: imaplib.IMAP4, sent: str, matched: list[Candidate]) -> None:
        self._select(imap, sent, readonly=False)
        uids = [c.uid for c in matched]
        for i in range(0, len(uids), BATCH):
            typ, _ = imap.uid("STORE", _uidset(uids[i:i + BATCH]), "+X-GM-LABELS", "(\\Trash)")
            if typ != "OK":
                raise CleanupError("Gmail refused to move messages to Trash")
        # Post-check: never report success unless they have really left Sent.
        self._select(imap, sent, readonly=True)
        typ, data = imap.uid("SEARCH", None, f"UID {_uidset(uids)}")
        still = data[0].split() if typ == "OK" and data and data[0] else []
        if still:
            raise CleanupError(
                f"{len(still)} email(s) are still in Sent after moving to Trash; stopped. "
                "Nothing was permanently deleted (they may now carry the Trash label)")
