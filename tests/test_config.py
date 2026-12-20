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
    monkeypatch.setenv("EMAIL_PROVIDER", "mailjet")
    monkeypatch.setenv("MAILJET_API_KEY", "pub")
    monkeypatch.setenv("MAILJET_API_SECRET", "priv")
    monkeypatch.setenv("EMAIL_FROM", "Gold Brief <me@gmail.com>")
    s = Settings(_env_file=None)
    assert (s.mailjet_api_key, s.mailjet_api_secret, s.sender) == ("pub", "priv", ("Gold Brief", "me@gmail.com"))


# ---- provider selection (Mailjet or Gmail, never both) ----

def test_provider_defaults_to_gmail_and_is_case_insensitive():
    assert Settings(_env_file=None).provider == "gmail"
    assert Settings(_env_file=None, EMAIL_PROVIDER=" MailJet ").provider == "mailjet"
    assert Settings(_env_file=None, EMAIL_PROVIDER=" GMail ").provider == "gmail"


@pytest.mark.parametrize("bad", ["sendgrid", "", "mailjet,gmail"])
def test_unknown_provider_is_rejected(bad):
    with pytest.raises(ValueError, match="EMAIL_PROVIDER"):
        Settings(_env_file=None, EMAIL_PROVIDER=bad).provider  # noqa: B018


def gmail(**kw):
    return Settings(_env_file=None, EMAIL_PROVIDER="gmail", GMAIL_USER="me@gmail.com", **kw)


def test_gmail_from_defaults_to_the_gmail_user():
    assert gmail().sender == ("", "me@gmail.com")


def test_gmail_from_can_add_a_display_name():
    assert gmail(EMAIL_FROM="Gold Brief <ME@gmail.com>").sender == ("Gold Brief", "me@gmail.com")


def test_gmail_from_must_match_the_gmail_user():
    with pytest.raises(ValueError, match="must equal GMAIL_USER"):
        gmail(EMAIL_FROM="Someone <other@gmail.com>").sender  # noqa: B018


@pytest.mark.parametrize("user", [None, "", "not-an-address"])
def test_gmail_user_must_be_an_address(user):
    s = Settings(_env_file=None, EMAIL_PROVIDER="gmail", GMAIL_USER=user or "")
    with pytest.raises(ValueError, match="GMAIL_USER"):
        s.sender  # noqa: B018


def test_mailjet_sender_is_unaffected_by_gmail_settings():
    s = Settings(_env_file=None, EMAIL_PROVIDER="mailjet", EMAIL_FROM="Gold <a@b.co>", GMAIL_USER="me@gmail.com")
    assert s.sender == ("Gold", "a@b.co")


def test_delivery_log_defaults_next_to_the_database_and_can_be_overridden(tmp_path):
    assert Settings(_env_file=None, GOLD_DB_PATH="/data/gold_prices.db").delivery_log.as_posix() == "/data/deliveries.jsonl"
    assert Settings(_env_file=None, DELIVERY_LOG_PATH=str(tmp_path / "x.jsonl")).delivery_log == tmp_path / "x.jsonl"
