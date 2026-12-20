# Architecture

This document explains how Gold Brief works, why it is built this way, and which system-design ideas each part uses. For setup and commands, see [README.md](README.md).

## Contents

1. [What the system does](#1-what-the-system-does)
2. [The big picture](#2-the-big-picture)
3. [Design goals and constraints](#3-design-goals-and-constraints)
4. [Repository map](#4-repository-map)
5. [Component deep dive: scrape side](#5-component-deep-dive-scrape-side)
6. [Component deep dive: storage](#6-component-deep-dive-storage)
7. [Component deep dive: report side](#7-component-deep-dive-report-side)
8. [Delivery and the two-emails-a-day guarantee](#8-delivery-and-the-two-emails-a-day-guarantee)
9. [Orchestration: CLI, container, GitHub Actions](#9-orchestration-cli-container-github-actions)
10. [Cross-cutting concerns](#10-cross-cutting-concerns)
11. [System design concepts at a glance](#11-system-design-concepts-at-a-glance)
12. [Failure modes: what happens when X breaks](#12-failure-modes-what-happens-when-x-breaks)
13. [Known limitations and trade-offs](#13-known-limitations-and-trade-offs)
14. [Extending the system](#14-extending-the-system)

---

## 1. What the system does

Twice a day it emails a short financial brief about gold in one Indian city (Mumbai by default). The brief has:

- the current **24K** and **22K** price per gram,
- a 30-day chart for **24K**,
- the 24K change over 7, 15, 30, 180 and 365 days.

Underneath, it also keeps a full price history (about 4,000 days) in a file inside the Git repository. There is no database server, no web service, and no queue. Everything runs as short-lived jobs.

## 2. The big picture

```mermaid
flowchart LR
    GR[("Goodreturns.in<br/>city page + graph endpoint")]
    subgraph job ["One job: GitHub Actions, or any cron host"]
        direction LR
        subgraph scrape ["SCRAPE"]
            direction LR
            P[provider] --> PA[parser] --> ST[store]
        end
        DB[("gold_prices.db<br/>SQLite, committed to Git")]
        subgraph report ["REPORT"]
            direction LR
            R[db_reader] --> AN[analytics]
            AN --> CH[chart] --> RE[renderer] --> SE[sender]
            AN --> RE
        end
        ST -->|"upsert, only if changed"| DB
        DB -->|"read-only"| R
    end
    GR -->|"token, then history"| P
    SE -->|"EMAIL_PROVIDER=mailjet<br/>campaign + dedup flag"| RS[["Mailjet API"]]
    SE -->|"EMAIL_PROVIDER=gmail (default)<br/>SMTP + app password"| GM[["Gmail SMTP"]]
    SE <-.->|"gmail only: sent-record"| DL[("deliveries.jsonl")]
    DB -.->|"raw file URL"| WEB["Browsers via sql.js-httpvfs"]
```

Two independent halves communicate **only through the SQLite file**:

| Half | Command | Reads | Writes |
| --- | --- | --- | --- |
| Scrape | `python -m app scrape` | Goodreturns (network) | `gold_prices.db` |
| Report | `python -m app report` | `gold_prices.db` | one email per recipient via Mailjet **or** Gmail SMTP, whichever `EMAIL_PROVIDER` selects (or `out/` for `--dry-run`) |

That file is the contract between them. Neither half imports code from the other (`app/scrape/` and `app/report/` have no cross-imports except the report tests reusing the scrape store to build fixtures).

## 3. Design goals and constraints

| Goal | How it shows up |
| --- | --- |
| **Correct money data** | `Decimal` everywhere, prices stored as text, strict parsing, fail-closed reports. |
| **No infrastructure to run** | SQLite file in Git instead of Postgres; GitHub Actions cron instead of a server. |
| **Safe to rerun** | Upsert, "write only when changed", Mailjet campaign de-duplication or the Gmail sent-record. |
| **Portable** | One Docker image that works on GHA, a laptop, or a VPS. |
| **Cheap** | No always-on compute, no hosted DB; Mailjet's free tier is enough for 2 mails a day (check current limits on their pricing page). |
| **Maintainable** | Source-specific code isolated in one module; pure analytics; small functions with injectable dependencies. |

Explicit non-goals: real-time prices, per-recipient preferences (a plain list of addresses is supported; every recipient gets the same report), a web UI, high write throughput. The design would change if any of those arrived (see [section 14](#14-extending-the-system)).

## 4. Repository map

```text
app/
  __main__.py          python -m app entry point
  cli.py               Typer commands: scrape, analytics, report
  config.py            Settings from environment variables (pydantic-settings)
  scrape/
    provider.py        Goodreturns HTTP client: token extraction, caching, retry
    parser.py          Strict validation of the graph payload → PricePoint objects
    store.py           SQLite schema and change-only upsert
  report/
    db_reader.py       Locate the DB (file or URL) and read series read-only
    analytics.py       Pure functions: current price, period changes, freshness
    formatting.py      Indian-grouped ₹ amounts, signed percentages
    chart.py           24K 30-day PNG via matplotlib
    renderer.py        Jinja2 fills MJML template → MJML CLI → HTML; plain-text body
    sender.py          BaseSender (per-recipient fan-out) + MailjetSender (campaign de-duplication)
    gmail.py           GmailSender: smtplib, STARTTLS, app password, two-phase send
    delivery_log.py    Gmail sent-record: append-only JSON Lines, hashed recipients
    mailbox_cleanup.py Gmail IMAP cleanup: old report copies from Sent to Trash
    service.py         build_report(): glues analytics + chart + rendering
  templates/
    daily.mjml.j2      The email layout (MJML + Jinja2)
tests/                 179 tests, fixtures in tests/fixtures/
Dockerfile             Multi-stage image (Node/MJML + Python deps + runtime)
docker-compose.yml     Local convenience wrapper
.github/workflows/     gold-report.yml (scheduled pipeline), ci.yml (tests + image build)
gold_prices.db         The data (committed by the workflow)
```

---

## 5. Component deep dive: scrape side

### 5.1 The data source, as actually observed

I inspected the live site before writing any parsing code. Findings that shape the design:

- The city page embeds `var gr_api_token = '<token>'; var gr_api_token_expiry = 1800;`. The token lives 1,800 seconds (30 minutes).
- The graph endpoint `gold-graph-data.html?token=…&city=mumbai&timeframe=ALL` returns a JSON array. Each element looks like:

  ```json
  {"x": 1797273000000, "y": 11725, "24_c_1g": "12,791.00", "22_c_1g": "11,725.00", "18_c_1g": "9,593.00"}
  ```

  - `x` is epoch milliseconds, always **midnight IST** (the code checks this is true for all 4,048 rows).
  - Prices are strings with Indian-style thousands commas, in INR **per 1 gram** (the `_1g` suffix).
  - The latest row matches the current price on the city page, so the page does not need to be scraped for prices.
- About 8 rows from 2015 are corrupt (22K above 24K).

**Concept: verify the contract, do not assume it.** The parser is written against the observed schema, and a saved fixture (`tests/fixtures/graph_sample.json`) pins it.

### 5.2 `provider.py`: the only code that knows Goodreturns

This module is an **anti-corruption layer** (a boundary that keeps one external system's quirks from leaking into the rest of the code). If the site changes, this is the file to edit. Nothing else mentions Goodreturns URLs, token names or its HTTP behaviour.

**Token extraction.** `extract_token(html)` applies a regular expression that tolerates different quotes and whitespace around `gr_api_token = '...'`. It requires a non-empty value and raises `TokenError` otherwise. It is a standalone pure function, so it is trivially unit-tested with HTML snippets.

**Token cache with TTL.** `GoodreturnsClient` keeps the token in memory with a timestamp. It reuses it for 25 minutes (5 minutes inside the source's 30 to avoid using a token about to die). The clock is injected (`clock=time.monotonic`), so tests can advance time without sleeping. Because GitHub runners are ephemeral, the cache only matters within one process; the token is never written to disk, the DB, logs, or artifacts.

**Authentication retry, exactly once.** If the graph endpoint answers 401 or 403:

1. discard the cached token,
2. fetch a fresh one,
3. retry once.

If it fails again, `TokenError` is raised. There is no loop. A bounded retry avoids hammering a site that is rejecting us.

```mermaid
sequenceDiagram
    participant C as GoodreturnsClient
    participant S as Goodreturns
    C->>S: GET city page
    S-->>C: HTML with gr_api_token
    C->>S: GET graph?token=T1&timeframe=ALL
    alt token accepted
        S-->>C: 200 JSON
    else 401 or 403
        S-->>C: rejected
        Note over C: discard T1, refresh once
        C->>S: GET city page
        S-->>C: HTML with new token T2
        C->>S: GET graph?token=T2&timeframe=ALL
        S-->>C: 200 JSON, or fail with TokenError
    end
```

**Transient failure retry.** Network errors and HTTP 5xx are retried up to 3 attempts using **exponential backoff** (waits grow 1s → 2s → 4s, capped at 8s) via Tenacity. 4xx responses other than auth are not retried because repeating a bad request will not fix it. Auth errors are returned to the caller rather than raised inside the retry wrapper so the two retry mechanisms do not multiply (3 × 2 attempts is the worst case).

**Politeness.** Requests are sequential, have connect and read timeouts, send a realistic User-Agent and a Referer, and happen at most a few times a day.

### 5.3 `parser.py`: defensive validation

The parser turns untrusted JSON into typed `PricePoint` objects (karat, `Decimal` price, original string, unit, UTC timestamp). It is deliberately strict because a quietly wrong number in a financial email is worse than no email.

Per-row rules (a row failing any rule is rejected):

- it is an object with a positive numeric `x` (booleans are excluded),
- both `24_c_1g` and `22_c_1g` exist and match a price regex (digits, optional Indian commas, optional decimals),
- both prices are positive,
- 22K is strictly below 24K (a cheap sanity invariant that catches the corrupt 2015 rows).

Whole-payload rules:

- must be a non-empty list,
- **error budget:** if more than **1%** of rows are rejected, the whole ingest is refused. A handful of old bad rows is tolerated; a schema change that breaks most rows is not,
- **conflicting duplicates** (same timestamp, different prices) raise `ParseError`. Identical duplicates collapse silently.

**Normalization.** Because the source already reports per gram, normalization is the identity. The code still records `original_price` (the source's string) and `original_unit` (`INR/gram`) next to the normalized value, so a future unit change (say per 10 g) could be handled without losing provenance. The code never derives one karat from the other by purity ratio; both come from the source.

**Timestamps.** `x` becomes a UTC ISO string (`2026-12-14T18:30:00Z` for IST midnight of 15 Dec). Storing UTC and converting only for display is a standard rule that avoids daylight-saving and timezone bugs.

---

## 6. Component deep dive: storage

### 6.1 Why a SQLite file in Git

| Option | Why not |
| --- | --- |
| Hosted Postgres | Another service to provision, secure, pay for and keep alive for ~8,000 rows. |
| Local file on the runner | Runners are wiped after each job; nothing would persist. |
| Object storage (S3 etc.) | Works, but adds credentials and another account. |
| **SQLite committed to the repo** | Free, versioned, needs no credentials beyond the workflow's own token, and anyone can read it. |

The same pattern powers `sbi-forex-util`. Extra benefits:

- **Free audit log and rollback.** Every data change is a Git commit; `git log -p` or `git checkout <sha> -- gold_prices.db` restores history.
- **"Static file as API."** The raw file at `raw.githubusercontent.com/.../gold_prices.db` can be read by anything. Browsers can use `sql.js-httpvfs`, which runs SQLite compiled to WebAssembly and fetches only the pages a query needs via HTTP Range requests. That is why the default 4 KB page size is left untouched. The Python reporter, which has no need for WASM, just downloads the file (about 1 MB) or reads it directly.

### 6.2 Schema

```sql
CREATE TABLE gold_prices (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    city           TEXT NOT NULL,
    karat          INTEGER NOT NULL,       -- 22 or 24
    price_per_gram TEXT NOT NULL,          -- decimal string, e.g. "12791.00"
    original_price TEXT NOT NULL,          -- source string, e.g. "12,791.00"
    original_unit  TEXT NOT NULL,          -- "INR/gram"
    observed_at    TEXT NOT NULL,          -- UTC ISO-8601
    fetched_at     TEXT NOT NULL,          -- UTC ISO-8601
    source         TEXT NOT NULL DEFAULT 'goodreturns',
    UNIQUE(city, karat, observed_at, source)
);
```

Design notes:

- **Tall (long) format**: one row per city × karat × day, not one column per karat. Adding 18K or another city needs no schema change.
- **Prices as text, not `REAL`.** SQLite's `REAL` is a binary float; `0.1 + 0.2 != 0.3` is a bad property for money. Storing the decimal string and loading it as Python `Decimal` keeps arithmetic exact.
- **Natural unique key** `(city, karat, observed_at, source)` is what makes upserts possible and prevents duplicates by construction, not by hope.
- No ORM or migration tool: one table, stdlib `sqlite3`, `CREATE TABLE IF NOT EXISTS`. If the schema grows, a `schema_version` pragma and numbered migration scripts would be the next step.

### 6.3 Change-only upsert (`store.py`)

Goal: the file must change **only when data changes**, so Git only gets a commit when there is news.

A first version used `INSERT ... ON CONFLICT DO UPDATE ... WHERE price != excluded.price`. A test showed this was not enough: any SQLite write transaction increments a counter in the file header, so the file differed after every run even when no row changed, which would have created a pointless commit twice a day.

The final algorithm:

1. Read existing `(karat, observed_at) → price` for the city into a dict.
2. Compare each incoming point: new key → *insert*; different price → *update* (a source correction); same price → *skip*.
3. If nothing to write, **do not open a write transaction at all**.
4. Otherwise run the upsert statement for just the changed rows in one transaction.

The `ON CONFLICT` clause remains as a safety net if two writers ever race. The function returns `UpsertResult(inserted, updated, unchanged)`, which is logged. A test asserts the file is byte-for-byte identical after an unchanged rerun, and a live run confirmed the same.

**Concepts:** idempotent writes, upsert, optimistic comparison instead of locking, and "make the no-op truly a no-op".

---

## 7. Component deep dive: report side

### 7.1 `db_reader.py`: reading the data

`resolve_db(settings)` returns a local path:

- if `GOLD_DB_URL` is set, download the file (public repos only) to a temp directory,
- otherwise use `GOLD_DB_PATH` and fail clearly if it does not exist.

`load_series(db, city, karat)` opens the database **read-only** (`file:...?mode=ro`), so the report can never modify data by accident. It converts each UTC timestamp to an **IST calendar date** and returns `[(date, Decimal)]` sorted ascending. Converting here means all downstream logic thinks in "reporting days", the unit a reader cares about.

### 7.2 `analytics.py`: pure, deterministic logic

All functions take plain data (a list of `(date, Decimal)`) and return dataclasses. They do no I/O, read no clock (today's date is passed in), and use no randomness, so they are trivially testable and reproducible. There is **no LLM** in the numeric path.

**Current price** (`current_price`): the latest observation. It raises `StaleDataError` if:

- the series is empty,
- the latest date is more than `MAX_CURRENT_AGE_DAYS` (default 1) behind today,
- the latest date is in the future.

**Period change** (`period_change(series, current, days, max_gap)`):

```text
target_date = current.date − days
reference   = latest observation with date ≤ target_date     (never a future point)
change      = current − reference
pct         = change / reference × 100
stale       = (target_date − reference.date) > MAX_REFERENCE_GAP_DAYS
```

If no observation exists on or before the target, every field is `None`, which the email shows as `n/a`. The system never fills a gap with a guess. If the reference is older than the tolerance, the numbers are still shown but flagged `stale`, and the email prints a note with the actual reference date.

`performance()` runs this for 7, 15, 30, 180 and 365 days. The email's table shows 24K only; 22K appears as the current-price card.

**Concept: fail closed.** When an input looks wrong (too old, missing, disagreeing), the correct output is "no email and a clear error", not "an email with plausible-looking wrong numbers". See [section 10.2](#102-fail-closed-data-validation-in-layers).

### 7.3 `formatting.py`

- `inr(value)` formats Indian grouping (`₹12,34,567.50`: last three digits, then pairs) with half-up rounding via `Decimal.quantize`, avoiding float rounding surprises. It also supports a leading `+` for changes.
- `pct(value)` formats signed percentages with two decimals.

### 7.4 `chart.py`: 24K 30-day PNG

Uses matplotlib with the non-interactive `Agg` backend, which draws straight to a bitmap with no display or browser. This replaced an earlier plan (Plotly + Kaleido) because that stack needs a headless Chromium in the image, which is large and fragile for one simple line.

Details: takes the last 30 calendar days ending at the latest observation, draws a gold line with a light fill, labels the latest value, formats the Y axis in `₹` Indian style, uses a subtle grid and ~5-day date ticks, and renders at 200 DPI so it stays sharp on high-density mobile screens. It returns PNG bytes; nothing is written to disk.

Email clients cannot run JavaScript, so an interactive chart is not an option. A static image is the portable choice.

### 7.5 `renderer.py` and the template: HTML email

Email HTML is hostile territory: Outlook renders with Word's engine, Gmail strips many tags, and layouts rely on nested tables. Hand-writing that is painful, so the pipeline is:

```mermaid
flowchart LR
    C["context dict"] --> J["Jinja2 fills<br/>daily.mjml.j2"] --> M["MJML CLI compiles"] --> H["table-based,<br/>responsive HTML"]
```

- **Jinja2** handles data: loops over performance rows, conditionals for notes. `StrictUndefined` makes a missing variable a hard error rather than a silent blank, and autoescape is on.
- **MJML** handles layout: it compiles a clean component language into the tangled HTML email clients need, including mobile stacking. It is invoked as a subprocess with strict validation. The pinned version (4.15.3) lives in `package.json`/`package-lock.json`, and `-i` reads from stdin. The binary is found from `MJML_BIN`, then `node_modules/.bin/mjml`, then `PATH`.
- A **plain-text** body is generated from the same context (`render_text`), for clients and spam filters that prefer a text alternative.
- The chart is referenced as `<img src="cid:gold-chart-24k">` and attached **inline** with a matching `content_id`. The image travels inside the email, so it shows even when remote images are blocked. For `--dry-run` previews, the CID reference is rewritten to a relative `chart.png` so you can open the HTML locally.

The visible content is real HTML text and tables, never a screenshot, so it stays accessible, searchable and copy-pasteable. The footer contains the required source attribution and the disclaimer that displayed prices are indicative.

### 7.6 `service.py`: the composition root of the report

`build_report(settings, db, slot, now)` is the single place that wires the report together:

1. Load both karat series.
2. Compute current prices (can raise `StaleDataError`).
3. Require that 22K and 24K are **as of the same date**, otherwise fail.
4. Compute 24K performance (22K contributes only its current price).
5. Build user-facing notes about stale or missing comparisons.
6. Assemble the template context (formatted strings, colors: green positive, red negative, grey neutral).
7. Render chart, HTML and text, and return an immutable `Report`.

It does no sending. `cli.py` decides whether to write a preview or send.

---

## 8. Delivery and the two-emails-a-day guarantee

### 8.1 The problem

"At most two emails per recipient per day" must hold despite: GitHub re-running or delaying jobs, humans clicking *Run workflow*, and network timeouts where we do not know whether the send succeeded. A normal design would use a database table of sent emails with a unique constraint. We have no database server, so the guarantee is delegated to the email provider.

### 8.2 Choosing a provider: Mailjet or Gmail SMTP

`EMAIL_PROVIDER` selects **exactly one** provider (`gmail`, the default, or `mailjet`). Only the selected provider's variables are required; the other's are ignored. An unknown value is a configuration error. Both providers subclass `BaseSender` (`sender.py`), which owns the provider-independent part: one email per recipient, failure isolation, pacing and logging. Each subclass supplies only `_deliver_one` (send to one address) and `check` (validate configuration without sending). This is the **template method** pattern: the algorithm is fixed in the base class and the variable step is overridden.

The project originally used Resend, which only lets you send to arbitrary recipients from a domain you have verified with DNS records. This deployment has no domain, so two domain-free options are supported:

| | Mailjet | Gmail SMTP (default) |
| --- | --- | --- |
| Domain needed | No: validate one sender address by clicking an activation link | No |
| Sender | Any validated address | Your Gmail address only (Gmail rewrites other From addresses) |
| Spam risk with a `@gmail.com` sender | Higher: no SPF/DKIM alignment for that address | Low: Google sends it as your own account |
| Duplicate protection | Provider-side: `DeduplicateCampaign` (see 8.4) | Our own sent-record, `deliveries.jsonl` (see 8.10) |
| Ambiguous timeout | Retry with the same campaign; Mailjet de-duplicates | Cannot be retried safely: recorded as `uncertain`, a human decides |
| Extra dependency | `httpx` (already used) | None (standard library `smtplib`) |

Configuration (all environment variables or GitHub secrets):

| Variable | Provider | Meaning |
| --- | --- | --- |
| `EMAIL_PROVIDER` | both | `gmail` or `mailjet`. Default `gmail`. |
| `MAILJET_API_KEY`, `MAILJET_API_SECRET` | Mailjet | REST API key pair, sent as HTTP Basic auth. Never logged and never in error messages. |
| `EMAIL_FROM` | Mailjet: required. Gmail: optional | Mailjet: the validated sender, `Name <address>` or `address`, parsed by `parse_sender()`. Gmail: may add a display name, but its address must equal `GMAIL_USER`. |
| `GMAIL_USER`, `GMAIL_APP_PASSWORD` | Gmail | Your Gmail address and an app password (requires 2-Step Verification). Spaces in the password are ignored. |
| `DELIVERY_LOG_PATH` | Gmail | Sent-record location. Default: `deliveries.jsonl` next to the database. |
| `EMAIL_TO` | both | The recipient list (below). |

### 8.3 Recipients

`EMAIL_TO` accepts a list. `parse_recipients()` in `config.py` takes comma, semicolon, space or newline separated addresses, or a JSON array. It validates every entry, de-duplicates case-insensitively (keeping the first spelling), and raises an error naming any invalid address. It never silently drops an entry, so a typo cannot quietly remove someone from the list.

**One email per recipient**, not one email with everyone on `To:`. This was a deliberate choice:

| | One email, many `To:` | One email per recipient (chosen) |
| --- | --- | --- |
| Privacy | everyone sees everyone's address | none exposed |
| Failure isolation | one bad address can reject the whole send | only that recipient fails |
| De-duplication | all-or-nothing | per contact, so retries and reruns are exact |
| API calls | 1 | N (paced 0.6s apart, because Mailjet does not publish its rate limits) |

### 8.4 Campaign de-duplication (the daily cap)

Mailjet's Send API v3.1 has two message properties that do the work:

- `CustomCampaign`: a campaign name. We use `gold-brief-{city}-{IST date}-{slot}`, for example `gold-brief-mumbai-2026-12-15-morning`.
- `DeduplicateCampaign: true`: "stop contacts from being emailed several times in the same campaign" (Mailjet docs).

So within one campaign, a contact is emailed at most once. For one recipient the campaign space for a city-day is exactly two values (`morning`, `evening`), so **the maximum is two per recipient per city per IST day by construction**. Manual runs choose the slot, so they share the same campaigns and cannot exceed the cap.

```mermaid
flowchart TD
    L["EMAIL_TO list"] --> P["parse and validate<br/>de-duplicate"]
    P --> N{"each recipient"}
    N --> S["POST /v3.1/send<br/>To: one address<br/>campaign + DeduplicateCampaign"]
    S -->|"success with a message id"| OK["sent"]
    S -->|"success, nothing queued"| AS["already sent"]
    S -->|"error after retries"| F["record failure, continue"]
    OK --> N
    AS --> N
    F --> N
    N -->|"all attempted"| X{"any failures?"}
    X -->|no| D((exit 0))
    X -->|yes| E((exit 1, rerun is safe))
```

**What is documented and what is assumed.** Mailjet documents the dedup flag, but not the response for a blocked repeat, nor how long it remembers. The sender treats an HTTP 200 whose message has `Status: success` but **no `MessageID`/`MessageUUID` for the recipient** as "already sent", and logs a warning. That is an inference. The README tells the operator to verify it once on their account (send, then run the same slot again). If real behaviour differs, `MailjetSender._interpret` in `sender.py` is the single place to adjust, and the test `test_accepted_but_nothing_queued_is_treated_as_already_sent` documents the assumption.

### 8.5 Handling uncertainty (the hard part of delivery)

Distributed-systems fact: if a request times out, the sender cannot tell whether the server processed it. Blindly retrying risks a duplicate; giving up risks no email at all. Campaign de-duplication resolves this: **retrying is safe because Mailjet will not email the same contact twice in the same campaign.**

`MailjetSender.send` (one recipient) behaves as follows:

| Outcome | Action |
| --- | --- |
| HTTP 200, `Status: success`, message id present | Success; record the id. |
| HTTP 200, `Status: success`, nothing queued | Treated as **already sent** (see 8.4). |
| Timeout / connection error | Retry (up to 3 attempts, backoff `2^attempt` seconds plus jitter) with the **same campaign**. |
| HTTP 429 or 5xx | Retry the same way. Mailjet recommends backoff with jitter on 429. |
| HTTP 400 / 401 / 403, or `Status: error` | Fail immediately; retrying cannot help. The error includes Mailjet's `ErrorCode` and `ErrorMessage` (for example `send-0008` "sender not authorized", `mj-0015` "invalid credentials", `mj-0013` "invalid email"). |
| Non-JSON or unexpected JSON body | Fail; never guess success. |
| Retries exhausted | Raise `SendError("delivery state uncertain...")` for that recipient. `send_to_each` records it and carries on with the remaining recipients, then the job exits non-zero so a human sees it. Rerunning that slot is safe for the same reason: recipients who already received the email are skipped by de-duplication, and only the missing ones are sent. |

```mermaid
sequenceDiagram
    participant J as report job
    participant M as Mailjet
    J->>M: POST /v3.1/send, campaign C, DeduplicateCampaign
    M--xJ: timeout, outcome unknown
    Note over J: wait about 2s, retry with the SAME campaign
    J->>M: POST /v3.1/send, campaign C, DeduplicateCampaign
    alt first request had been processed
        M-->>J: 200, nothing queued, so no second email
    else it had not
        M-->>J: 200 with a message id, email sent once
    end
```

**Concepts:** at-least-once delivery plus a de-duplicating receiver gives effectively-once semantics; retries with a stable identity (the campaign); explicit "uncertain" state rather than pretending.

### 8.6 Verifying configuration without sending: `mail-check`

`python -m app mail-check` (or the *check_mail* workflow input) validates the selected provider without sending anything. **Mailjet:** every recipient gets a message in Mailjet's **SandboxMode**; Mailjet validates the whole payload, including credentials and the sender, and delivers nothing. It is how an operator confirms keys, the validated sender and the recipient list before the first real send. **Gmail:** connects, starts TLS, logs in with the app password and disconnects; no message is sent and no sent-record entry is written.

### 8.7 Fail fast

*(Applies per provider; the text below describes Mailjet. For Gmail, the default provider, `GMAIL_USER`, `GMAIL_APP_PASSWORD` and `EMAIL_TO` are required, `EMAIL_FROM` must match `GMAIL_USER` if present, and `EMAIL_PROVIDER` must be valid.)*

`report` (without `--dry-run`) checks email configuration **before** building the report: all four variables must be present and `EMAIL_FROM` and `EMAIL_TO` must parse. A typo therefore fails in milliseconds with a clear message, not after rendering. `--dry-run` needs no email configuration at all.

### 8.8 Slots and schedule

Two cron entries in `gold-report.yml` (UTC, since GitHub cron is always UTC):

| Slot | IST | UTC cron |
| --- | --- | --- |
| morning | 09:00 | `30 3 * * *` |
| evening | 21:00 | `30 15 * * *` |

The workflow derives the slot from `github.event.schedule`; manual runs choose it from an input. For local use, `default_slot()` picks `morning` before 15:00 IST, else `evening`. Scheduled GitHub runs are queued on a best-effort basis and are often delayed. The cron times are therefore targets, not promises.

### 8.9 Layered protection against duplicates

1. Workflow `concurrency` group: runs execute one at a time and are not cancelled.
2. The provider-side or record-side guarantee: Mailjet's campaign de-duplication, or the Gmail sent-record (8.10).
3. Fixed two-value slot vocabulary: even a bug cannot invent a third slot.

### 8.10 The Gmail provider and its sent-record

Gmail SMTP accepts whatever it is given: it has no campaign de-duplication and no idempotency key. The two-a-day cap therefore needs state of our own, and there is no database, so the state is a small file.

**The record (`delivery_log.py`).** An append-only JSON Lines file, one entry per recipient per slot:

```text
{"campaign":"gold-brief-mumbai-2026-12-20-morning","recipient":"3f1c9a0b7d42","status":"sent","at":"2026-12-20T03:31:02Z","message_id":"<...@gmail.com>"}
```

- The key is the campaign name (`gold-brief-{city}-{IST date}-{slot}`, the same string Mailjet uses) plus a hash of the recipient. The latest entry for a key wins.
- Recipients are stored as the first 12 hex characters of a SHA-256 of the lower-cased address, so the committed file holds no addresses.
- Each entry is flushed and `fsync`ed **before the next recipient is attempted**, so a crash part-way cannot lose earlier sends. This is a small **write-ahead log**: durable, append-only, replayed on start. A truncated or garbage line is skipped with a warning, and the next write starts on a fresh line.
- Statuses: `sent` (Gmail accepted the message) and `uncertain` (see below). A definitive failure writes **nothing**, so the next run simply tries again.

**Sending in two phases (`gmail.py`).** The split exists to make ambiguity explicit:

```mermaid
flowchart TD
    S["recipient, slot"] --> L{"sent-record says?"}
    L -->|"sent"| AS["already-sent: skip, no connection made"]
    L -->|"uncertain"| U{"--resend-uncertain?"}
    U -->|"no"| UF["fail with an explanation:<br/>check inbox or Sent folder"]
    U -->|"yes"| P1
    L -->|"nothing"| P1["Phase 1: connect, STARTTLS, login"]
    P1 -->|"network error"| RT["retry up to 3 times, backoff<br/>(nothing has been sent)"]
    RT --> P1
    P1 -->|"auth rejected or dropped at login"| AF["fail fast with app-password hint"]
    P1 -->|"ok"| P2["Phase 2: submit the message"]
    P2 -->|"Gmail refuses it"| DF["definite failure: not sent,<br/>nothing recorded, next run retries"]
    P2 -->|"accepted"| OK["record sent, done"]
    P2 -->|"connection lost or timeout"| UN["record uncertain, fail,<br/>NEVER auto-retry"]
```

- **Phase 1 is safe to retry** because nothing has left the machine. Gmail replies `535` to a wrong app password (clear hint, no retry). I also observed on the live service that for a `GMAIL_USER` that is not a Gmail account, Gmail **drops the connection at login instead of replying 535**; the sender remembers which step failed and, after the retries, gives the credentials hint instead of a vague "could not connect".
- **Phase 2 is not safe to retry** if the connection dies: Gmail may have accepted the message just before. Retrying could send a duplicate, and nothing (unlike Mailjet) would stop it. So the sender records `uncertain`, the run exits non-zero, and later runs **refuse to resend** until a human looks at the inbox or the Gmail *Sent* folder and, if needed, runs with `--resend-uncertain`. That flag overrides `uncertain` entries only, never `sent` ones.
- This is a deliberate **at-most-once** choice for the ambiguous case (the opposite of Mailjet's retry-with-de-duplication, which is effectively-once). For a twice-daily email, a rare manual decision beats a rare duplicate.

**Where the record lives.** On GitHub, the workflow's *Commit sent-record (Gmail)* step commits `deliveries.jsonl` after the report step, with `if: always()` so sends made before a failure are still saved. Elsewhere it sits next to the database on the persistent volume. In both cases it must be present on the next run, or a rerun could resend.

**Other Gmail details.** The From address must be the authenticated account, so `EMAIL_FROM` is optional and validated to equal `GMAIL_USER`. The message is `multipart/alternative` (plain text and HTML), with the chart as an inline `multipart/related` image referenced by the same `cid:` the template already uses. One SMTP connection is made per message, which is simple and robust for a handful of recipients. Pacing between recipients is 0 (Gmail needs none), while Mailjet keeps 0.6 s.

### 8.11 Cleaning up the Sent folder (`mailbox_cleanup.py`)

Each Gmail send leaves a copy in the sender's *Sent* folder (2 per recipient per day). `cleanup-sent` moves old copies to Trash over IMAP (`imap.gmail.com:993`), which accepts the same app password as SMTP. It does not touch the two-a-day cap: that state is `deliveries.jsonl`, not the mailbox.

```mermaid
flowchart TD
    A["login (IMAP, app password)"] --> B["LIST: find folders by \\Sent and \\Trash attributes"]
    B --> C["select Sent READ-ONLY"]
    C --> D["coarse SEARCH: subject contains 'Gold Brief |'<br/>OR header X-Gold-Brief, BEFORE cutoff+1 day"]
    D --> E["fetch headers with BODY.PEEK<br/>(Subject, From, Date, X-Gold-Brief)"]
    E --> F{"strict client-side filter<br/>From == GMAIL_USER<br/>subject format OR X-Gold-Brief<br/>Date older than cutoff"}
    F -->|"fails"| X["never touched"]
    F -->|"passes"| G{"count over --max?"}
    G -->|"yes"| H["abort, change nothing"]
    G -->|"no"| I{"--apply?"}
    I -->|"no"| J["dry run: print date + subject"]
    I -->|"yes"| K["UID STORE +X-GM-LABELS (\\Trash)"]
    K --> L["post-check: still in Sent? then error"]
```

**Design points**

- **Server search is only a hint.** IMAP `SEARCH HEADER` is a substring match, so the client-side filter is the real gate. A message needs the right sender, our exact subject format (or the `X-Gold-Brief` header added to new emails), and an old enough `Date`. An unparseable date means skipped.
- **Folders by attribute, not name.** `\Sent` and `\Trash` special-use flags work on localized accounts. Mailbox names are quoted manually because `imaplib` does not.
- **Move to Trash via `X-GM-LABELS`.** This Gmail extension always means "move to Trash", unlike `\Deleted` + `EXPUNGE`, whose effect depends on the account's IMAP settings and could become permanent.
- **Safety rails:** dry run by default, `--max` cap (200), read-only select and `BODY.PEEK` while discovering (no flag changes), a post-check that fails loudly if messages remain in *Sent*, and no addresses in output.
- **Schedule:** `cleanup-sent.yml`, weekly, `contents: read`, Gmail provider only; scheduled runs apply, manual runs preview unless `apply` is ticked.

**Limitations.** The `X-GM-LABELS` and `HEADER X-Gold-Brief ""` behaviour is written from Gmail's documentation and is covered by a fake server in tests, not a real account, so the first run should be a preview. Only the sender's copies are removed. The app password already grants full IMAP access, so this adds no new credential exposure; Trash keeps mistakes recoverable for 30 days.

---

## 9. Orchestration: CLI, container, GitHub Actions

### 9.1 CLI (`cli.py`, Typer)

| Command | Purpose | Exit codes |
| --- | --- | --- |
| `scrape` | fetch, validate, upsert, log counts | `1` on token or parse errors |
| `analytics` | print current prices and period changes | `1` if data is stale |
| `daily [--slot S] [--dry-run] [--resend-uncertain]` | `scrape`, then `report` (stops if the scrape fails). The right command for local use, because `report` alone never fetches new data | as `scrape` or `report` |
| `mail-check` | validate the selected provider without sending (Mailjet: SandboxMode; Gmail: SMTP login only) | `1` if any check fails |
| `cleanup-sent [--older-than-days N] [--apply] [--max M]` | Gmail only: move old report copies from Sent to Trash (preview unless `--apply`, see 8.11) | `1` on login failure, cap exceeded, or failed post-check |
| `report --slot S [--dry-run] [--resend-uncertain]` | build and send (or write preview to `out/`) | `1` on stale data, missing config, an invalid `EMAIL_TO`, or any recipient's delivery failing (after all recipients were attempted) |

Commands exit non-zero on failure so schedulers and GitHub mark the run red. Logging is configured once; the `httpx` logger is lowered to WARNING because it would otherwise log request URLs, and the graph URL contains the token. This is a deliberate secret-hygiene step.

### 9.2 Configuration (`config.py`)

Settings come from environment variables (and an optional `.env` file for local use) through `pydantic-settings`, which validates types at startup. This follows the [twelve-factor](https://12factor.net/config) rule: configuration lives in the environment, so the same image runs everywhere without edits. All city-specific values are centralized there (`GOODRETURNS_CITY`, `..._CITY_NAME`, `..._CITY_PAGE_URL`, `..._GRAPH_URL`), so switching city is a config change, not a code change. Secrets (`MAILJET_API_KEY`, `MAILJET_API_SECRET`, `EMAIL_FROM`, `EMAIL_TO`) are never in code or the image. Log lines identify recipients only in masked form (`a***@example.com`).

### 9.3 Docker image

A **multi-stage build** keeps the final image lean and reproducible:

1. `node:22-slim` stage: `npm ci` installs the exact pinned MJML from the lockfile.
2. `python:3.12-slim` stage: `uv sync --frozen --no-dev` installs the exact locked Python dependencies into a virtualenv.
3. Runtime stage: copies only the `node` binary, `node_modules`, the venv and `app/` into a clean `python:3.12-slim`.

Properties: runs as a **non-root user** (uid 10001), has no browser (about 480 MB, dominated by numpy/matplotlib), contains no secrets, and uses `ENTRYPOINT ["python","-m","app"]` so the container is a **one-shot job**: it starts, does the task, exits. State lives outside the container, in the mounted `/data` volume that holds `gold_prices.db`. The container's own filesystem is disposable.

### 9.4 GitHub Actions

`gold-report.yml` (the production pipeline), in one job:

```mermaid
flowchart LR
    A[checkout] --> B[build image] --> C["scrape<br/>(container)"] --> D{"DB changed?"}
    D -->|yes| E[commit and push]
    D -->|no| F[skip commit]
    E --> G["report<br/>(container)"]
    F --> G
    G --> H{"dry run?"}
    H -->|yes| I[upload preview artifact]
    H -->|no| J((done))
    I --> J
```

- Putting scrape and report in one job guarantees the report sees the data fetched in that very run. If they were separate scheduled jobs, the report could run before the scrape committed.
- The commit step runs `git add gold_prices.db` and commits only if `git diff --cached --quiet` says something changed, so there are no empty commits (thanks to the change-only upsert).
- `permissions: contents: write` is the least privilege needed to push the DB.
- `timeout-minutes: 15` prevents a hung job running for six hours.
- Containers run with `--user "$(id -u):$(id -g)"` and a bind mount so files created in `/data` have the runner's ownership and Git can commit them.
- Secrets are injected only into the steps that need them. With `EMAIL_PROVIDER=gmail` a further step commits `deliveries.jsonl` after the report (8.10).

`ci.yml` runs tests and builds the image on pull requests and pushes.

### 9.5 Portability off GitHub

Nothing in the app depends on GitHub except the commit step. On another host, run the same image from cron or a systemd timer: `scrape` with a persistent volume, then `report --slot ...`. Alternatively, for a public repo, set `GOLD_DB_URL` and run only `report`.

---

## 10. Cross-cutting concerns

### 10.1 Time and timezones

- **Store UTC** (`observed_at`, `fetched_at`), **report in Asia/Kolkata**.
- The reporting day (which defines "today", the campaign-name date, and the freshness check) is computed from the IST calendar.
- Goodreturns timestamps are IST midnight, so converting to IST dates gives clean one-point-per-day series.

### 10.2 Fail-closed data validation, in layers

| Layer | Check | On failure |
| --- | --- | --- |
| Token | non-empty, found by regex | scrape fails |
| Response | valid JSON, non-empty list | scrape fails |
| Row | types, positive prices, 22K < 24K | row skipped, counted |
| Batch | ≤ 1% bad rows, no conflicting duplicates | whole ingest refused |
| Freshness | latest data at most 1 day old (default), not future | report aborted |
| As-of date vs today | latest data is not from today | sent, with a visible notice in the email and the text version |
| Consistency | 22K and 24K same as-of date | report aborted |
| Comparison | reference older than tolerance | shown, but flagged in the email |
| Missing history | no earlier observation | shown as `n/a`, never invented |

The principle: *a missing email is recoverable; a confidently wrong financial email is not.*

### 10.3 Secrets and privacy

- The Goodreturns token is held in memory only and never logged (including by `httpx`), stored or uploaded.
- Email credentials (Mailjet keys, `GMAIL_APP_PASSWORD`) come from environment secrets only, are not logged, and are absent from the image. A test asserts the Gmail app password never appears in an error message.
- Mailjet error text is reduced to its `ErrorCode` and `ErrorMessage` (at most three per message) and capped in length, and never includes the API key or secret (a test asserts this).

### 10.4 Money correctness

- `Decimal` is used for parsing, storage (as text), arithmetic and formatting. Floats appear only inside the chart, where pixel-level precision is irrelevant.
- Percentages are computed from exact decimals and rounded only for display, using half-up rounding.

### 10.5 Testing strategy

179 tests, all offline and deterministic:

| Area | What is covered |
| --- | --- |
| Token | extraction variants, missing/empty tokens, TTL expiry, refresh on 401/403, retry exactly once, non-JSON response |
| Parser | fixture parsing, duplicate handling, error budget, malformed payloads, IST→UTC conversion |
| Store | insert/update/unchanged counts, source corrections, and byte-identical file on unchanged reruns |
| Analytics | exact formulas, on-or-before selection, never uses future data, stale flag, `n/a` on short history, all five periods |
| Formatting | Indian grouping, rounding, signs |
| Report | full render (when MJML is installed), staleness blocks the report, chart is a valid PNG |
| Mailjet sender | Basic auth, campaign and dedup flag in the payload, inline attachment, sandbox mode, retry with the same campaign after timeout/429/5xx, no retry on 400/401/403, Mailjet error codes surfaced, credentials never in errors, non-JSON and unexpected bodies rejected, assumed already-sent response; multiple recipients: separate private emails, failure isolation, partial-failure rerun, pacing |
| Gmail sender | message structure (multipart/alternative, inline CID image, headers, display name), app password spaces stripped, wrong password fails fast without leaking it, connect errors retried with backoff, disconnect during login gives the credentials hint, refused message is a definite failure and retried next run, connection lost or timeout mid-send is `uncertain` and never retried, `check` sends nothing |
| Sent-record | append and lookup, latest entry wins, persistence across instances, addresses hashed and case-insensitive, truncated or garbage lines tolerated, writes survive a mid-run failure |
| Daily cap (Gmail) | already-sent skipped without connecting, evening still sends after morning, `uncertain` blocks until `--resend-uncertain`, that flag never overrides `sent`, partial failure then rerun sends only the missing recipient |
| CLI | per-recipient sends with the campaign name, non-zero exit after attempting everyone, fail-fast on missing or invalid email config, dry run needs no email config, `mail-check` uses sandbox; provider selection (invalid name, per-provider required variables, the other provider's variables ignored), Gmail end-to-end through a fake SMTP server including rerun and `--resend-uncertain`, Gmail `mail-check` logs in only |
| Sent cleanup | folder discovery by `\Sent`/`\Trash` (localized names, quoted), strict filter (look-alike subjects, other senders, bad dates never touched), retention boundary, header-only match, dry run changes nothing, `--apply` trashes the right UIDs, `--max` refusal, failed post-check raises, login hint, read-only discovery; CLI wiring |
| Config | `EMAIL_TO` parsing: separators, JSON array, de-duplication, rejection of invalid addresses and bad JSON; `EMAIL_FROM` parsing (with and without a display name); Mailjet settings; provider selection; Gmail `From` must equal `GMAIL_USER`; sent-record path default and override |

Techniques: **dependency injection** (HTTP clients, clocks and sleep functions are parameters), `httpx.MockTransport` for Mailjet and a scripted fake `smtplib.SMTP` (`tests/fake_smtp.py`) for Gmail instead of a mocking library, and fixtures from real, sanitized responses. Not covered by automated tests: a real send through Mailjet (including what a de-duplicated repeat returns) or Gmail, inbox-versus-spam placement, and the visual appearance across email clients. Those need a manual check, and `mail-check` covers credential and sender validation.

### 10.6 Observability

Structured, leveled log lines at each step (token fetch, rows parsed/inserted/updated/unchanged, skipped rows, send result). The workflow's non-zero exits mark failed runs visibly in GitHub. There is no metrics or alerting stack; GitHub's built-in failed-workflow notification is the alert channel, which is proportionate for a two-job-a-day system.

---

## 11. System design concepts at a glance

| Concept | Where it is used | Why it matters here |
| --- | --- | --- |
| **Strategy / template method** | `BaseSender` fan-out with `MailjetSender` and `GmailSender` overriding one step | Adding or switching a provider never touches the rest of the system; one provider active at a time. |
| **Write-ahead, append-only log** | `delivery_log.py` (Gmail) | Durable per-recipient record, written before the next attempt, replayable and diff-able in Git. |
| **At-most-once for ambiguous outcomes** | Gmail phase 2 failure → `uncertain`, no auto-retry | Prefers a rare human decision to a rare duplicate when nothing can de-duplicate. |
| **Explicit state, two-phase operation** | Gmail connect/login (retry-safe) vs submit (not retry-safe) | Retries are allowed only where they cannot duplicate. |
| **Idempotency** | Upsert in `store.py`; campaign de-duplication in `sender.py` | Reruns, retries and manual triggers become harmless. |
| **Effectively-once delivery** (at-least-once + de-duplicating receiver) | Sender retries with the same campaign | Solves the timeout "did it send?" ambiguity. |
| **Upsert / natural keys** | `UNIQUE(city, karat, observed_at, source)` | Duplicates are impossible, corrections overwrite. |
| **Retry with exponential backoff** | provider, sender | Rides out transient failures without hammering. |
| **Bounded retries** | one token refresh; 3 attempts | No infinite loops; failures surface. |
| **Caching with TTL** | token cache | Fewer requests; expires before the source does. |
| **Fail closed / defensive parsing** | parser, freshness checks | Correctness over availability for financial data. |
| **Error budget** | 1% bad-row limit | Distinguishes noise from a schema change. |
| **Anti-corruption layer** | `provider.py` + `parser.py` | Isolates an unofficial, changeable source. |
| **Separation of concerns / pure core** | `analytics.py` has no I/O | Deterministic, testable logic. |
| **Dependency injection** | clients, clocks, sleeps as parameters | Tests need no network or real time. |
| **Contract via a shared artifact** | SQLite file between scrape and report | The halves evolve and deploy independently. |
| **Static file as API / serverless data** | raw GitHub URL, `sql.js-httpvfs` | A read API with no server. |
| **Git as database / audit log** | committed `.db` | Free versioning and rollback. |
| **Change-only writes** | `store.py` | Avoids noisy commits; saves repo growth. |
| **Twelve-factor config** | env vars, `pydantic-settings` | Same artifact in every environment. |
| **Immutable, reproducible builds** | lockfiles, pinned MJML, multi-stage Docker | Same behaviour locally and in CI. |
| **One-shot / ephemeral compute** | container exits when done, GHA cron | No servers to run; stateless jobs. |
| **Concurrency control** | workflow `concurrency` group | Serializes runs that share the repo. |
| **Least privilege** | `contents: write` only, non-root container, secrets scoped to one step | Smaller blast radius. |
| **Money as decimal, time as UTC** | everywhere | Eliminates two classic bug classes. |
| **Graceful degradation (partial data)** | `n/a` and stale notes in the table | Honest output when history is short. |

---

## 12. Failure modes: what happens when X breaks

| Failure | Behaviour | Recovery |
| --- | --- | --- |
| Goodreturns is down or slow | Retried (3×, backoff); scrape fails; no commit; report step is skipped because the job stops | Next scheduled run. If the newest price is more than 1 day old, reports abort anyway. |
| Token regex stops matching | `TokenError`, scrape fails with a clear message | Update `_TOKEN_RE`. |
| Source changes JSON shape | `ParseError`, nothing is written | Update the parser, compare to fixture. |
| Source corrects an old price | Detected as `updated`, row overwritten, one commit | None needed. |
| Scrape succeeds but report data is stale (e.g. site not updated over a long weekend) | Report aborts rather than sending old prices as current (default tolerance: 1 day; yesterday's prices are sent with a visible notice) | Raise `MAX_CURRENT_AGE_DAYS` if you prefer sending anyway. |
| GitHub runs the same slot twice | Second send blocked by Mailjet's campaign de-duplication; logged as already sent | None. |
| Mailjet times out | Retried with the same campaign; no duplicates | If still failing, job fails; rerun is safe. |
| One recipient's address is rejected or their send fails | The other recipients are still sent to; the job exits non-zero and logs the masked address | Fix the address, rerun the same slot: only the missing recipient is sent. |
| Mailjet rejects the sender (`send-0008`) or credentials (`mj-0015`) | HTTP 4xx → immediate failure naming the code and message | Validate the sender address in Mailjet, or fix the keys. Use `mail-check` to confirm. |
| Gmail rejects the login (535) or drops the connection at login | Fails fast with an app-password hint; the connection-drop case is retried 3 times first, then reported as a login problem | Use an app password, 2-Step Verification on, and a real Gmail `GMAIL_USER`. Use `mail-check`. |
| Gmail connection lost while sending | Recipient recorded `uncertain`; no automatic retry; run exits non-zero; later runs refuse to resend | Check the inbox or Gmail Sent folder; if the email did not arrive, rerun with `--resend-uncertain`. |
| `deliveries.jsonl` is not committed or not on the volume (Gmail) | The next run does not know about earlier sends and can resend | The workflow commits it with `always()`; elsewhere keep it on the persistent volume. |
| Mail is delivered to spam | Not detectable by the app | Without your own domain there is no SPF/DKIM alignment; see limitation 2. |
| `git push` fails (conflict, permissions) | Commit step fails; job is red; the report does not run | Fix permissions or rerun. |
| Chart or MJML rendering fails | `RenderError` / exception; nothing sent | Fix the template; run `report --dry-run`. |
| Two runs overlap | Serialized by `concurrency`; even if not, keys prevent duplicates | None. |

---

## 13. Known limitations and trade-offs

Being honest about the weak spots:

1. **Repository growth.** Each data change commits a new version of a ~1 MB binary. Git stores deltas, but SQLite changes can touch several pages, so the `.git` directory will grow over time. I haven't measured the rate, so check `.git` size after a few weeks of real commits. Mitigations if it matters: periodically squash history, move the DB to a release asset or a separate `data` branch, or switch to a compact export format.
2. **No own domain means weak sender authentication (Mailjet).** Without a domain there is no SPF/DKIM alignment for `EMAIL_FROM`. Mail from a free-mail address such as `@gmail.com` sent through a third party can be filtered to spam or rejected by the receiving provider. This is not fixable in code; a verified domain is the fix. Test with each recipient's provider.
3. **De-duplication behaviour is partly undocumented.** Mailjet documents `DeduplicateCampaign` but not what a blocked repeat returns, how long it remembers, or how it treats a request that timed out. The code assumes a blocked repeat is an HTTP 200 with nothing queued (see 8.4) and the README asks the operator to verify this once. A rerun after prices changed will not send updated prices for that slot; the cap beats freshness. Campaign names include the IST date, so a run delayed past midnight IST lands in the next day's campaign: a very late evening run could produce a message the next day in addition to that day's own slots (rare, needs a multi-hour GitHub delay).
4. **Best-effort scheduling.** GitHub cron may start minutes to hours late and can skip runs under load. Emails are timely on average, not on the dot.
5. **Single city per deployment.** The schema supports many cities, but the report and workflow are configured for one. Multi-city needs a loop in the CLI and per-city recipients (the recipient list itself is already a list).
6. **Unofficial source.** Goodreturns can change markup, rate-limit, or block automated access at any time. The anti-corruption layer limits the blast radius but cannot remove the dependency. Terms of use should be respected, and traffic is kept to a few requests a day.
7. **GitHub-hosted reader requires a public repo** for `GOLD_DB_URL`; private repos need the file mounted or a token.
8. **No visual regression testing** of the email in real clients (Outlook, Gmail, Apple Mail). Check a real send in each.
9. **Historical data quality.** Early (2015) rows contain obviously corrupt values that are skipped; other old data is taken as the source reports it.

Gmail-specific:

10. **The cap rests on a file, not a service.** With Gmail, "two a day" holds only if `deliveries.jsonl` is present on the next run. If the workflow's commit step fails after emails were sent, a rerun can resend to those recipients. Mailjet's provider-side de-duplication does not have this gap (it has its own, see 3). Using the sent-record for Mailjet too was considered and left out to keep Mailjet unchanged.
11. **Ambiguity needs a human.** A connection lost mid-send leaves a recipient `uncertain` and the run red until someone checks the inbox and, if needed, passes `--resend-uncertain`. This is deliberate (no duplicate), but it is manual.
12. **No cross-process locking on the file.** Within GitHub the `concurrency` group serializes runs. On another server, two simultaneous runs could both read "nothing recorded" before either writes. Run one schedule per deployment.
13. **A public repo exposes the hashes.** Addresses are not stored, but a short hash of a guessable address can be brute-forced. Use a private repository if recipient privacy matters.
14. **Gmail account limits and policy.** A Gmail account has a daily sending cap (far above this use) and Google can require re-authentication or disable an app password; the symptom is the login error above. Sent messages also appear in the account's Sent folder.


## 14. Extending the system

| Want | Approach |
| --- | --- |
| Another city | Run the pipeline with different `GOODRETURNS_*` values. The schema already keys by city. For several in one run, loop over cities in `cli.py` and add the city to subjects and keys (the key already includes it). |
| Another metal (silver) | New provider and parser module that emits the same `PricePoint` shape; add a `metal` column or a separate table; extend analytics (it is generic over a series). |
| 18K | The payload already includes `18_c_1g`; add it to `KARAT_FIELDS` and the template. |
| Larger history or heavier queries | Move to Postgres or DuckDB; keep `store.py`'s interface and swap the implementation. This is the point where "static file as API" stops being the right fit. |
| Per-recipient preferences (different cities, slots, opt-out) | A recipients table with those fields. Per-recipient de-duplication already exists in the provider; the store for preferences is where a real database becomes justified. |
| Very large recipient lists (hundreds+) | Switch the per-recipient loop to Mailjet's bulk sending (several messages in one `Messages` array, each processed separately) or a queue; the current loop is sequential and paced, which is fine for a handful of addresses. |
| Another email provider | Subclass `BaseSender` (`_deliver_one`, `check`), add it to `PROVIDERS` in `config.py` and to the factory in `cli._mail_sender`. Decide where its duplicate protection lives: provider-side, or reuse `DeliveryLog`. |
| One duplicate-protection mechanism for all providers | Route Mailjet through `DeliveryLog` as well (check before send, record after). This removes the reliance on Mailjet's undocumented dedup response; it was left out so Mailjet behaviour stays unchanged. |
| Alerts on big moves | Add a threshold check in `analytics.py` and a separate trigger and key namespace. |
| Stronger delivery tracking | A small `deliveries` table (or committed JSON log) keyed by `(city, date, slot, recipient)` with status, so outcomes are visible without Mailjet's dashboard, and the cap no longer depends on provider behaviour. |
