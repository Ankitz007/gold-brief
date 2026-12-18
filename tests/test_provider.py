import httpx
import pytest

from app.scrape.provider import GoodreturnsClient, TokenError, extract_token

PAGE = "<script>\n\t\tvar gr_api_token = '{tok}';\n\t\tvar gr_api_token_expiry = 1800;\n</script>"


@pytest.mark.parametrize("snippet", [
    "var gr_api_token = 'abc.DEF-123';",
    'var gr_api_token="abc.DEF-123";',
    "var  gr_api_token\t=  'abc.DEF-123' ;",
])
def test_extract_token_variations(snippet):
    assert extract_token(f"<script>{snippet}</script>") == "abc.DEF-123"


@pytest.mark.parametrize("html", ["<html></html>", "var gr_api_token = '';", "var gr_api_token_expiry = 1800;"])
def test_extract_token_missing_or_empty(html):
    with pytest.raises(TokenError):
        extract_token(html)


def make_client(handler, clock=None):
    c = httpx.Client(transport=httpx.MockTransport(handler))
    kwargs = {"clock": clock} if clock else {}
    return GoodreturnsClient("mumbai", "https://x/city", "https://x/graph", client=c, **kwargs)


def test_fetch_uses_token_and_all_timeframe():
    seen = []

    def handler(req):
        if req.url.path == "/city":
            return httpx.Response(200, text=PAGE.format(tok="tok1"))
        seen.append(dict(req.url.params))
        return httpx.Response(200, json=[{"x": 1}])

    assert make_client(handler).fetch_history() == [{"x": 1}]
    assert seen == [{"token": "tok1", "city": "mumbai", "timeframe": "ALL"}]


def test_auth_error_refreshes_token_once_and_retries():
    tokens = iter(["old", "new"])
    graph_tokens = []

    def handler(req):
        if req.url.path == "/city":
            return httpx.Response(200, text=PAGE.format(tok=next(tokens)))
        graph_tokens.append(req.url.params["token"])
        return httpx.Response(401) if req.url.params["token"] == "old" else httpx.Response(200, json=[{"x": 1}])

    assert make_client(handler).fetch_history() == [{"x": 1}]
    assert graph_tokens == ["old", "new"]


def test_persistent_auth_error_does_not_loop():
    calls = {"graph": 0}

    def handler(req):
        if req.url.path == "/city":
            return httpx.Response(200, text=PAGE.format(tok="t"))
        calls["graph"] += 1
        return httpx.Response(403)

    with pytest.raises(TokenError):
        make_client(handler).fetch_history()
    assert calls["graph"] == 2


def test_token_cached_then_refreshed_after_ttl():
    now = [0.0]
    pages = []

    def handler(req):
        pages.append(1)
        return httpx.Response(200, text=PAGE.format(tok="t"))

    c = make_client(handler, clock=lambda: now[0])
    c.get_token(); c.get_token()
    assert len(pages) == 1
    now[0] = 25 * 60 + 1
    c.get_token()
    assert len(pages) == 2


def test_non_json_graph_response_fails():
    def handler(req):
        if req.url.path == "/city":
            return httpx.Response(200, text=PAGE.format(tok="t"))
        return httpx.Response(200, text="<html>nope</html>")

    with pytest.raises(TokenError):
        make_client(handler).fetch_history()
