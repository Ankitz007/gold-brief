# Gold Brief

Scrapes gold prices from Goodreturns.in into a SQLite file committed to this repo (no database server), and emails a twice-daily report via Mailjet.

```mermaid
flowchart LR
    G[("Goodreturns.in")] --> S[scrape] --> D[("gold_prices.db<br/>SQLite in Git")] --> R[report] --> E[["Mailjet"]]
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
uv run python -m app mail-check           # validate Mailjet keys/sender/recipients, sends nothing
uv run python -m app report --slot morning   # send (needs MAILJET_* env vars)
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
2. **Secrets:** `MAILJET_API_KEY`, `MAILJET_API_SECRET`, `EMAIL_FROM` (the validated sender), `EMAIL_TO` (one or more addresses, separated by commas, semicolons, spaces or newlines, or a JSON array; each person gets their own email, so recipients never see each other).
3. **Optional variables** (to change city): `GOODRETURNS_CITY`, `GOODRETURNS_CITY_NAME`, `GOODRETURNS_CITY_PAGE_URL` (defaults to Mumbai). Use the slug from the city's Goodreturns URL.
4. `gold-report.yml` runs scrape → commit DB → report in one job. Test it with *Run workflow*: tick **check_mail** to validate the secrets without sending anything, or leave the default dry run to get the rendered preview as an artifact.

**Changing the times:** edit the two `cron` lines in `gold-report.yml` and the `github.event.schedule == '30 3 * * *'` check that picks the slot. Cron is UTC, so IST minus 5:30 gives 09:00 IST = `30 3`, and 21:00 IST = `30 15`. GitHub often delays scheduled runs, so these are target times, not guaranteed delivery times.

## Running on another server

Run the same image on any cron or systemd timer: `scrape` with a persistent `/data` volume, then `report --slot morning|evening`. Or, for a public repo, skip the local DB and set `GOLD_DB_URL=https://raw.githubusercontent.com/<owner>/<repo>/main/gold_prices.db` so `report` downloads it. Committing the DB back to Git is only done by the GitHub workflow.

## Two emails per day per recipient, no database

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
- Emails land in spam: see the deliverability caveat under *Mailjet setup*.
