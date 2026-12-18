"""Goodreturns provider: token extraction + historical graph fetch.

All source-specific knowledge lives in this package. The token is short-lived,
is held in memory only, and is never logged or persisted.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

log = logging.getLogger(__name__)

TOKEN_TTL_SECONDS = 25 * 60
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
_TOKEN_RE = re.compile(r"""gr_api_token\s*=\s*(?P<q>['"])(?P<token>[^'"]+)(?P=q)""")


class TokenError(RuntimeError):
    pass


def extract_token(html: str) -> str:
    """Extract `gr_api_token` from the city page markup."""
    m = _TOKEN_RE.search(html)
    token = m.group("token").strip() if m else ""
    if not token:
        raise TokenError("gr_api_token not found in city page (page structure may have changed)")
    return token


def _retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500


_retry = retry(
    retry=retry_if_exception(_retryable),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=8),
    reraise=True,
)


class GoodreturnsClient:
    def __init__(
        self,
        city: str,
        city_page_url: str,
        graph_url: str,
        client: httpx.Client | None = None,
        clock=time.monotonic,
    ) -> None:
        self.city = city
        self.city_page_url = city_page_url
        self.graph_url = graph_url
        self._client = client or httpx.Client(
            timeout=httpx.Timeout(30.0, connect=10.0),
            headers={"User-Agent": USER_AGENT, "Accept-Language": "en-IN,en;q=0.9"},
            follow_redirects=True,
        )
        self._clock = clock
        self._token: str | None = None
        self._token_at = 0.0

    def close(self) -> None:
        self._client.close()

    # -- token ---------------------------------------------------------
    @_retry
    def _fetch_token(self) -> str:
        resp = self._client.get(self.city_page_url)
        resp.raise_for_status()
        return extract_token(resp.text)

    def get_token(self, *, force: bool = False) -> str:
        expired = self._clock() - self._token_at >= TOKEN_TTL_SECONDS
        if force or self._token is None or expired:
            log.info("Fetching a fresh Goodreturns token")
            self._token = self._fetch_token()
            self._token_at = self._clock()
        return self._token

    def invalidate_token(self) -> None:
        self._token = None

    # -- history -------------------------------------------------------
    @_retry
    def _get_graph(self, token: str) -> httpx.Response:
        resp = self._client.get(
            self.graph_url,
            params={"token": token, "city": self.city, "timeframe": "ALL"},
            headers={"Referer": self.city_page_url},
        )
        if resp.status_code in (401, 403):
            return resp  # handled by caller (refresh once)
        resp.raise_for_status()
        return resp

    def fetch_history(self) -> Any:
        """Return the decoded `timeframe=ALL` payload."""
        resp = self._get_graph(self.get_token())
        if resp.status_code in (401, 403):
            log.warning("Graph endpoint rejected token (HTTP %s); refreshing once", resp.status_code)
            self.invalidate_token()
            resp = self._get_graph(self.get_token(force=True))
            if resp.status_code in (401, 403):
                raise TokenError(f"Graph endpoint still returned HTTP {resp.status_code} with a fresh token")
        try:
            return resp.json()
        except ValueError as exc:
            raise TokenError("Graph endpoint returned non-JSON content") from exc
