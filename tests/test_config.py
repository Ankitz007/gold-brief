import pytest

from app.config import Settings, parse_recipients, parse_sender


@pytest.mark.parametrize("raw,expected", [
    (None, []),
    ("", []),
    ("a@x.com", ["a@x.com"]),
    ("a@x.com,b@y.org", ["a@x.com", "b@y.org"]),
    (" a@x.com ; b@y.org\nc@z.io ", ["a@x.com", "b@y.org", "c@z.io"]),
    ("a@x.com,,b@y.org,", ["a@x.com", "b@y.org"]),
    ("A@X.com, a@x.com, b@y.org", ["A@X.com", "b@y.org"]),  # case-insensitive de-dupe, first spelling kept
    ('["a@x.com", "b@y.org"]', ["a@x.com", "b@y.org"]),
])
def test_parse_recipients_accepts_common_list_formats(raw, expected):
    assert parse_recipients(raw) == expected


@pytest.mark.parametrize("raw", ["a@x.com, not-an-email", "a@x", "Name <a@x.com>", "@x.com"])
def test_parse_recipients_rejects_invalid_entries_instead_of_dropping_them(raw):
    with pytest.raises(ValueError, match="invalid"):
        parse_recipients(raw)


@pytest.mark.parametrize("raw", ["[not json", "[1, 2]", '{"a": "b"}'])
def test_parse_recipients_rejects_bad_json(raw):
    with pytest.raises(ValueError):
        parse_recipients(raw)


def test_settings_recipients_property(monkeypatch):
    monkeypatch.setenv("EMAIL_TO", "a@x.com,b@y.org")
    assert Settings(_env_file=None).recipients == ["a@x.com", "b@y.org"]


@pytest.mark.parametrize("raw,expected", [
    ("Gold Brief <me@gmail.com>", ("Gold Brief", "me@gmail.com")),
    ("me@gmail.com", ("", "me@gmail.com")),
    ('"Gold, Brief" <me@gmail.com>', ("Gold, Brief", "me@gmail.com")),
])
def test_parse_sender(raw, expected):
    assert parse_sender(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "Gold Brief", "Gold Brief <nope>"])
def test_parse_sender_rejects_missing_or_invalid(raw):
    with pytest.raises(ValueError, match="EMAIL_FROM"):
        parse_sender(raw)


def test_settings_reads_mailjet_credentials(monkeypatch):
    monkeypatch.setenv("MAILJET_API_KEY", "pub")
    monkeypatch.setenv("MAILJET_API_SECRET", "priv")
    monkeypatch.setenv("EMAIL_FROM", "Gold Brief <me@gmail.com>")
    s = Settings(_env_file=None)
    assert (s.mailjet_api_key, s.mailjet_api_secret, s.sender) == ("pub", "priv", ("Gold Brief", "me@gmail.com"))
