"""A scripted stand-in for imaplib.IMAP4 emulating the Gmail behaviours the cleanup relies on.

It is deliberately strict about the things real imaplib/Gmail are strict about: mailbox names
must be quoted, writes need a read-write select, and BODY.PEEK is required to avoid setting flags.
"""

import imaplib
import re
from dataclasses import dataclass, field


@dataclass
class Msg:
    uid: int
    subject: str
    sender: str
    date: str  # RFC 2822
    extra: dict = field(default_factory=dict)

    def header_bytes(self) -> bytes:
        lines = [f"Subject: {self.subject}", f"From: {self.sender}", f"Date: {self.date}"]
        lines += [f"{k}: {v}" for k, v in self.extra.items()]
        return ("\r\n".join(lines) + "\r\n\r\n").encode()


def new_world(sent_msgs=(), *, sent="[Gmail]/Sent Mail", trash="[Gmail]/Trash", login_error=False,
              store_leaves_messages=False):
    return {"folders": {"INBOX": [], sent: list(sent_msgs), trash: []}, "sent": sent, "trash": trash,
            "login_error": login_error, "store_leaves_messages": store_leaves_messages,
            "selected": None, "readonly": None, "selects": [], "stores": [], "fetches": [], "logged_out": False}


class FakeIMAP:
    def __init__(self, world):
        self.w = world

    def login(self, user, password):
        if self.w["login_error"]:
            raise imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials (Failure)")
        self.w["login"] = (user, password)
        return "OK", [b"logged in"]

    def logout(self):
        self.w["logged_out"] = True
        return "BYE", [b""]

    def list(self):
        w = self.w
        return "OK", [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren \\Sent) "/" "' + w["sent"].encode() + b'"',
            b'(\\HasNoChildren \\Trash) "/" "' + w["trash"].encode() + b'"',
            b'(\\HasNoChildren \\Junk) "/" "[Gmail]/Spam"',
        ]

    def select(self, mailbox, readonly=False):
        assert mailbox.startswith('"') and mailbox.endswith('"'), f"mailbox name must be quoted, got {mailbox!r}"
        name = mailbox[1:-1]
        if name not in self.w["folders"]:
            return "NO", [b"no such folder"]
        self.w.update(selected=name, readonly=readonly)
        self.w["selects"].append((name, readonly))
        return "OK", [str(len(self.w["folders"][name])).encode()]

    def _msgs(self):
        return self.w["folders"][self.w["selected"]]

    def uid(self, command, *args):
        command = command.upper()
        if command == "SEARCH":
            return self._search(args[1])
        if command == "FETCH":
            return self._fetch(args[0], args[1])
        if command == "STORE":
            return self._store(*args)
        raise AssertionError(f"unexpected UID command {command}")

    def _search(self, criteria):
        m = re.fullmatch(r"UID ([\d,]+)", criteria)
        if m:
            wanted = {int(x) for x in m.group(1).split(",")}
            return "OK", [" ".join(str(x.uid) for x in self._msgs() if x.uid in wanted).encode()]
        m = re.fullmatch(r'\(OR HEADER Subject "(.+)" HEADER X-Gold-Brief "" BEFORE (\d{2}-\w{3}-\d{4})\)', criteria)
        assert m, f"unexpected SEARCH criteria {criteria!r}"
        needle = m.group(1).lower()
        # the fake treats BEFORE as "everything": the strict client-side filter is what is under test
        hits = [x for x in self._msgs() if needle in x.subject.lower() or "X-Gold-Brief" in x.extra]
        return "OK", [" ".join(str(x.uid) for x in hits).encode()]

    def _fetch(self, uidset, items):
        assert "BODY.PEEK" in items, "must use BODY.PEEK so reading does not mark messages as seen"
        wanted = {int(x) for x in uidset.split(",")}
        self.w["fetches"].append(sorted(wanted))
        rows = []
        for msg in self._msgs():
            if msg.uid in wanted:
                raw = msg.header_bytes()
                rows.append((f"1 (UID {msg.uid} BODY[HEADER.FIELDS (SUBJECT FROM DATE X-GOLD-BRIEF)] "
                             f"{{{len(raw)}}}".encode(), raw))
                rows.append(b")")
        return "OK", rows

    def _store(self, uidset, op, value):
        assert op == "+X-GM-LABELS" and value == "(\\Trash)", (op, value)
        if self.w["readonly"]:
            raise imaplib.IMAP4.readonly("mailbox is read-only")
        wanted = {int(x) for x in uidset.split(",")}
        self.w["stores"].append((self.w["selected"], sorted(wanted)))
        if not self.w["store_leaves_messages"]:  # Gmail: a trashed message leaves the Sent folder
            sent = self.w["folders"][self.w["selected"]]
            moved = [x for x in sent if x.uid in wanted]
            self.w["folders"][self.w["selected"]] = [x for x in sent if x.uid not in wanted]
            self.w["folders"][self.w["trash"]].extend(moved)
        return "OK", [b"done"]
