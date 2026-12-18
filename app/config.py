from __future__ import annotations

import json
import re
from email.utils import parseaddr
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

REPORT_TZ = "Asia/Kolkata"
_EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
_SPLIT_RE = re.compile(r"[,;\s]+")


def parse_recipients(raw: str | None) -> list[str]:
    """Parse EMAIL_TO into a de-duplicated, validated list of addresses.

    Accepts comma, semicolon, space or newline separated values, or a JSON array.
    Raises ValueError naming the offending entries (never silently drops one).
    """
    text = (raw or "").strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            items = json.loads(text)
        except ValueError as exc:
            raise ValueError("EMAIL_TO looks like a JSON array but is not valid JSON") from exc
        if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
            raise ValueError("EMAIL_TO JSON must be an array of strings")
    else:
        items = _SPLIT_RE.split(text)
    seen: dict[str, str] = {}
    invalid: list[str] = []
    for item in (i.strip() for i in items):
        if not item:
            continue
        if not _EMAIL_RE.match(item):
            invalid.append(item)
        else:
            seen.setdefault(item.lower(), item)
    if invalid:
        raise ValueError(f"EMAIL_TO contains invalid address(es): {', '.join(invalid)}")
    return list(seen.values())


def parse_sender(raw: str | None) -> tuple[str, str]:
    """Split EMAIL_FROM ("Name <addr@host>" or "addr@host") into (display name, address)."""
    name, address = parseaddr(raw or "")
    if not address or not _EMAIL_RE.match(address):
        raise ValueError("EMAIL_FROM must be an email address, optionally as 'Name <address>'")
    return name, address


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    # City (single place for all city-specific values)
    city: str = Field("mumbai", validation_alias="GOODRETURNS_CITY")
    city_name: str = Field("Mumbai", validation_alias="GOODRETURNS_CITY_NAME")
    city_page_url: str = Field(
        "https://www.goodreturns.in/gold-rates/mumbai.html",
        validation_alias="GOODRETURNS_CITY_PAGE_URL",
    )
    graph_url: str = Field(
        "https://www.goodreturns.in/gold-graph-data.html",
        validation_alias="GOODRETURNS_GRAPH_URL",
    )

    # Storage
    db_path: Path = Field(Path("gold_prices.db"), validation_alias="GOLD_DB_PATH")
    db_url: str | None = Field(None, validation_alias="GOLD_DB_URL")

    # Email
    mailjet_api_key: str | None = Field(None, validation_alias="MAILJET_API_KEY")
    mailjet_api_secret: str | None = Field(None, validation_alias="MAILJET_API_SECRET")
    email_from: str | None = Field(None, validation_alias="EMAIL_FROM")
    email_to: str | None = Field(None, validation_alias="EMAIL_TO")

    # Freshness tolerances (days)
    max_current_age_days: int = Field(1, validation_alias="MAX_CURRENT_AGE_DAYS")
    max_reference_gap_days: int = Field(3, validation_alias="MAX_REFERENCE_GAP_DAYS")

    @property
    def sender(self) -> tuple[str, str]:
        return parse_sender(self.email_from)

    @property
    def recipients(self) -> list[str]:
        return parse_recipients(self.email_to)


@lru_cache
def get_settings() -> Settings:
    return Settings()
