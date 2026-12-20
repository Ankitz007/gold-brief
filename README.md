# Gold Brief

Scrapes gold prices from Goodreturns.in into a SQLite file committed to this repo (no database server), and emails a twice-daily report via **Gmail SMTP** (default) or Mailjet.

```mermaid
flowchart LR
    G[("Goodreturns.in")] --> S[scrape] --> D[("gold_prices.db<br/>SQLite in Git")] --> R[report] --> E[["Mailjet or Gmail SMTP"]]
```

- **Source:** Goodreturns `gold-graph-data` endpoint (`timeframe=ALL`). It returns 22K and 24K prices per gram, one point per IST day. The latest point matches the city page's current price. A fresh short-lived token is extracted from the city page on every run and is never logged or stored.
- **Storage:** `gold_prices.db`, same pattern as [sbi-forex-util](https://github.com/Ankitz007/sbi-forex-util). Prices are stored as decimal strings. Reruns write nothing when data is unchanged, so Git only gets a commit when prices change. Browser apps can read the raw file with `sql.js-httpvfs`.
- **Email:** MJML + Jinja2, current 24K/22K per-gram cards, a 24K 30-day matplotlib chart, and a 7/15/30/180/365-day performance table for 24K.

## Commands

```bash
uv sync && npm ci                         # local setup (Python + pinned MJML)
uv run python -m app scrape               # fetch history, upsert into the DB
uv run python -m app daily --dry-run      # scrape THEN render (use this locally)
uv run python -m app analytics            # print current prices and changes
uv run python -m app report --dry-run     # writes out/report.html, report.txt, chart.png
uv run python -m app mail-check           # validate the selected provider's login/sender, sends nothing
uv run python -m app report --slot morning   # send (needs the selected provider's env vars)
uv run python -m app report --slot morning --resend-uncertain   # Gmail only, see below
uv run pytest
```

Docker (one image for local use, GitHub Actions, or any other server):

```bash
docker build -t gold-brief .
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/data" gold-brief scrape
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/data" -w /data gold-brief report --dry-run
docker run --rm -v "$PWD:/data" --env-file .env gold-brief report --slot evening
```

`docker compose run --rm scrape` / `report` do the same with `.env` loaded.

## Choosing an email provider

Set `EMAIL_PROVIDER` to **`gmail`** (the default) or **`mailjet`**. Exactly one is used; only that provider's variables are needed.

| | Gmail SMTP (default) | Mailjet |
| --- | --- | --- |
| Needs a domain | No | No (validate one sender address) |
| Spam risk with a `@gmail.com` sender | Low (sent by Google as your account) | Higher (no SPF/DKIM alignment) |
| Duplicate protection | A sent-record file (`deliveries.jsonl`) | Mailjet's campaign de-duplication |
| Setup | Gmail address + app password | API key + secret, validate sender |
| Limits | Gmail account sending limits (a daily cap applies; far above two emails a day) | Free-tier limits (check Mailjet) |

## Gmail setup (once)

1. Turn on **2-Step Verification** for the Google account.
2. Create an **app password** at <https://myaccount.google.com/apppasswords> (16 characters; spaces are fine). Your normal password will not work.
3. In `.env`: `EMAIL_PROVIDER=gmail`, `GMAIL_USER=you@gmail.com`, `GMAIL_APP_PASSWORD=...`, `EMAIL_TO=...`. `EMAIL_FROM` is optional; if set, its address must be exactly `GMAIL_USER` (Gmail rewrites any other From address). `Gold Brief <you@gmail.com>` just adds a display name.
4. `uv run python -m app mail-check` logs in and disconnects. It **sends nothing**.
5. `uv run python -m app report --slot morning` twice: the second run must log `already-sent` and deliver nothing. Sent copies also appear in your Gmail *Sent* folder.

**How the two-a-day cap works with Gmail.** Gmail SMTP has no duplicate protection, so every successful send is written to `deliveries.jsonl` (one line per recipient per slot; recipients are stored only as a short hash, never as addresses). A recipient already marked `sent` for the slot is skipped. On GitHub the workflow commits this file back after each run (even if the run failed part-way). On another server keep it on the same volume as the database.

**If the connection drops while sending**, Gmail may or may not have delivered the email. The app never retries that automatically (it could duplicate). The recipient is marked `uncertain`, the run exits non-zero, and later runs refuse to resend until you decide: check the recipient's inbox or your Gmail *Sent* folder, and if it did not arrive, run `report --slot <slot> --resend-uncertain`. That flag overrides `uncertain` entries only, never confirmed sends.

If you use a **public** repository, `deliveries.jsonl` is public too. Addresses are hashed, but hashes of guessable addresses are weak protection; use a private repo if that matters.

## Cleaning up Sent emails (Gmail only)

Every report leaves a copy in the sender account's *Sent* folder. `cleanup-sent` moves old Gold Brief copies to **Trash** (recoverable for 30 days, never a permanent delete), using the same app password over IMAP.

```bash
uv run python -m app cleanup-sent                       # preview: lists date + subject, changes nothing
uv run python -m app cleanup-sent --apply               # move matches older than 7 days to Trash
uv run python -m app cleanup-sent --older-than-days 14 --apply --max 200
```

- Only messages that look exactly like our reports (our subject format or `X-Gold-Brief` header, sent from `GMAIL_USER`) older than the cutoff are touched. Everything else in *Sent* is left alone.
- It removes **only your account's copies**. Recipients keep theirs.
- It does **not** affect the two-a-day cap, which uses `deliveries.jsonl`, not the mailbox.
- If more than `--max` messages match, it refuses and changes nothing.
- **Weekly job:** `.github/workflows/cleanup-sent.yml` runs Sundays 05:00 UTC and applies. *Run workflow* by hand previews unless you tick **apply**. It needs the same `GMAIL_USER` and `GMAIL_APP_PASSWORD` secrets.
- **Restore:** open Gmail → Trash → move the message back.
- **First use:** run the preview locally, check the list, then run the workflow manually with `apply` off, then on. Confirm old emails appear in Trash and recent ones stay in *Sent*.

## Mailjet setup (once)

You do **not** need a domain. Mailjet lets you validate a single sender address.

1. Create a [Mailjet](https://www.mailjet.com/) account.
2. **API keys:** Account settings → REST API → copy the **API key** (public) and **Secret key** (private).
3. **Sender:** Account settings → Senders & domains → add the address you want to send from (for example your own Gmail). Mailjet emails an activation link to that address; click it and log in. `EMAIL_FROM` must be exactly this address.
4. Copy `.env.example` to `.env`, fill in `MAILJET_API_KEY`, `MAILJET_API_SECRET`, `EMAIL_FROM`, `EMAIL_TO`.
5. Run `uv run python -m app mail-check`. It validates the keys, the sender and every recipient using Mailjet's sandbox mode, and **sends nothing**.
6. Send for real once (`report --slot morning`), check the inbox *and spam folder*, then run the same command again. The second run must not deliver a second email (see below).

**Deliverability caveat:** without your own domain there is no SPF/DKIM alignment for the sender. Mail from a free-mail address such as `@gmail.com` sent through a third party may be marked spam or rejected by the receiving provider. Test with every recipient's provider. If it lands in spam, the fix is a verified domain (Mailjet or any other provider), not a code change.

## GitHub Actions setup

1. Push this repo to GitHub and give workflows write access (Settings → Actions → General → Workflow permissions).
2. **Variable:** `EMAIL_PROVIDER` (`gmail` or `mailjet`; defaults to `gmail`, so you can leave it unset). **Secrets** for Gmail (default): `GMAIL_USER`, `GMAIL_APP_PASSWORD` (`EMAIL_FROM` optional). **Secrets** for Mailjet: `MAILJET_API_KEY`, `MAILJET_API_SECRET`, `EMAIL_FROM` (the validated sender). **Both:** `EMAIL_TO` (one or more addresses, separated by commas, semicolons, spaces or newlines, or a JSON array; each person gets their own email, so recipients never see each other).
3. **Optional variables** (to change city): `GOODRETURNS_CITY`, `GOODRETURNS_CITY_NAME`, `GOODRETURNS_CITY_PAGE_URL` (defaults to Mumbai). Use the slug from the city's Goodreturns URL.
4. `gold-report.yml` runs scrape → commit DB → report in one job. Test it with *Run workflow*: tick **check_mail** to validate the selected provider's secrets without sending anything, or leave the default dry run to get the rendered preview as an artifact.

**Changing the times:** edit the two `cron` lines in `gold-report.yml` and the `github.event.schedule == '30 3 * * *'` check that picks the slot. Cron is UTC, so IST minus 5:30 gives 09:00 IST = `30 3`, and 21:00 IST = `30 15`. GitHub often delays scheduled runs, so these are target times, not guaranteed delivery times.

## Running on another server

Run the same image on any cron or systemd timer: `scrape` with a persistent `/data` volume, then `report --slot morning|evening`. Or, for a public repo, skip the local DB and set `GOLD_DB_URL=https://raw.githubusercontent.com/<owner>/<repo>/main/gold_prices.db` so `report` downloads it. Committing the DB back to Git is only done by the GitHub workflow.

## Two emails per day per recipient, no database

*(Mailjet. For Gmail see the sent-record under **Gmail setup**.)*

Each recipient gets a separate email. Every message carries Mailjet's `CustomCampaign = gold-brief-{city}-{IST date}-{slot}` and `DeduplicateCampaign = true`, which makes Mailjet itself refuse to email the same contact twice within that campaign. So a repeat or manual run of the same slot cannot send that person a second email, and a retry after a network timeout cannot duplicate. One recipient failing never blocks the others: the job still tries everyone, then exits non-zero. Rerunning the same slot is then safe, because recipients who already got the email are skipped. The workflow's `concurrency` group stops overlapping runs. Worst case: one email per recipient per slot, two per recipient per day.

**Verify this once on your account.** Mailjet's documentation describes `DeduplicateCampaign` but does not say what the API returns for a blocked repeat, or how long it remembers. The code treats "accepted, but nothing queued for the recipient" as *already sent*. Run `report --slot morning` twice in a row and confirm you receive one email and the second run logs `already-sent`. If the second run instead errors or sends again, tell me the log line and I'll adjust.

## Data safety

The report aborts, and sends nothing, if the latest observation is older than `MAX_CURRENT_AGE_DAYS` (default 1, so today's or yesterday's price; `0` means it must be today's) or if 22K and 24K dates disagree. If the prices are from yesterday, the email is still sent but carries a visible notice that they are not from today. A comparison uses the closest observation on or before the target date. If it is more than `MAX_REFERENCE_GAP_DAYS` (default 3) from the target, the email says so. If there is no earlier observation, it shows `n/a`. Missing values are never invented. The scraper rejects malformed rows (about 8 corrupt 2015 rows are skipped, where 22K is above 24K), and refuses to ingest if more than 1% are bad or if duplicate timestamps conflict.

## Troubleshooting

- **The email shows old prices (e.g. last week's date under today's subject):** `report` only reads `gold_prices.db`; it never fetches. Locally, run `scrape` first or use `daily`. The GitHub workflow always scrapes first. Check `max(observed_at)` with `sqlite3 gold_prices.db "select max(observed_at) from gold_prices"`.

- `gr_api_token not found`: Goodreturns changed its page markup. Update `_TOKEN_RE` in `app/scrape/provider.py`.
- `refusing to ingest`: the graph schema changed. Compare against `tests/fixtures/graph_sample.json`.
- `latest observation is ... older than`: the scrape didn't land new data. Check the scrape step's logs.
- `mjml CLI not found`: run `npm ci`, or use Docker.
- `send-0008` / "sender email address is not authorized": `EMAIL_FROM` isn't a validated sender on this Mailjet account. Validate it (Mailjet setup, step 3) and make sure it matches exactly.
- `mj-0015` or `mj-0001` (HTTP 401): wrong API key or secret, or the key is suspended. Check `MAILJET_API_KEY` and `MAILJET_API_SECRET`.
- `mj-0013`: an address in `EMAIL_TO` is not a valid email.
- `delivery state uncertain`: Mailjet could not be reached or kept failing. Rerunning the same slot is safe.
- Emails land in spam: see the deliverability caveat under *Mailjet setup*, or switch to Gmail.
- Gmail: `Gmail rejected the login` / `closed the connection during login`: you need an **app password** (2-Step Verification on) and `GMAIL_USER` must be a Gmail or Google Workspace address.
- Gmail: `EMAIL_FROM address (...) must equal GMAIL_USER`: remove `EMAIL_FROM`, or make its address the same as `GMAIL_USER`.
- Gmail: `an earlier attempt for this slot ended in an unknown state`: the connection dropped mid-send. Check the inbox / Sent folder, then rerun with `--resend-uncertain` only if the email did not arrive.
- Gmail sends the same slot again after a fresh clone: `deliveries.jsonl` was not pulled or committed. It must travel with the repo (GitHub) or the data volume (other servers).
