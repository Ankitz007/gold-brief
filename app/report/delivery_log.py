"""Sent-record for providers with no de-duplication of their own (Gmail SMTP).

An append-only JSON Lines file, one entry per recipient per slot. It is committed to Git by
the workflow (or kept on a volume elsewhere). Recipients are stored only as a short hash so
a committed file holds no addresses. The latest entry for a key wins.

    {"campaign": "gold-brief-mumbai-2026-12-20-morning", "recipient": "3f1c9a0b7d42",
     "status": "sent", "at": "2026-12-20T03:31:02Z", "message_id": "<...>"}
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

log = logging.getLogger(__name__)
SENT, UNCERTAIN = "sent", "uncertain"


def recipient_hash(address: str) -> str:
    return hashlib.sha256(address.strip().lower().encode()).hexdigest()[:12]


class DeliveryLog:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._latest: dict[tuple[str, str], str] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        for n, line in enumerate(self.path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                e = json.loads(line)
                self._latest[(e["campaign"], e["recipient"])] = e["status"]
            except (ValueError, KeyError, TypeError):
                log.warning("Ignoring unreadable line %d in %s", n, self.path)

    def status(self, campaign: str, address: str) -> str | None:
        """`sent`, `uncertain`, or None if this recipient has no entry for the campaign."""
        return self._latest.get((campaign, recipient_hash(address)))

    def record(self, campaign: str, address: str, status: str, message_id: str | None = None,
               now: datetime | None = None) -> None:
        entry = {
            "campaign": campaign, "recipient": recipient_hash(address), "status": status,
            "at": (now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ"), "message_id": message_id,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        needs_newline = self.path.exists() and self.path.stat().st_size and not self._ends_with_newline()
        with self.path.open("a", encoding="utf-8") as f:
            if needs_newline:  # a previous write was cut off mid-line
                f.write("\n")
            f.write(json.dumps(entry, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())  # persist before moving on to the next recipient
        self._latest[(campaign, entry["recipient"])] = status

    def _ends_with_newline(self) -> bool:
        with self.path.open("rb") as f:
            f.seek(-1, os.SEEK_END)
            return f.read(1) == b"\n"
