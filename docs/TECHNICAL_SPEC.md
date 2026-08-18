# Technical specification

> **About this snapshot.** `src/` is the reference implementation of the pipeline as
> published. Three later hardening changes described below — header-first fetching,
> newest-first UID traversal, and explicit session-validity handling — were developed and
> validated against the running deployment and are **not** in this snapshot. They are
> documented here because the reasoning is the point; where a section describes one, it says so.

- [1. Overview](#1-overview)
- [2. Ingestion — `reader.py`](#2-ingestion--readerpy)
- [3. Classification — `filter.py`](#3-classification--filterpy)
- [4. Transaction extraction — `cc_parser.py`](#4-transaction-extraction--cc_parserpy)
- [5. Calendar engine — `calendar_writer.py`](#5-calendar-engine--calendar_writerpy)
- [6. Rendering — `generate_html.py`](#6-rendering--generate_htmlpy)
- [7. Delivery — `emailer.py`](#7-delivery--emailerpy)
- [8. Orchestration — `main.py`](#8-orchestration--mainpy)
- [9. Operational envelope](#9-operational-envelope)
- [10. Deterministic vs reasoned](#10-deterministic-vs-reasoned)

---

## 1. Overview

Seven modules, about 3,000 lines, run in sequence by cron and then exit.

| Module | Lines | Responsibility |
|---|---:|---|
| `main.py` | 401 | Orchestration, timezone window, state, dedup, hard guards |
| `reader.py` | 265 | IMAP fetch under a time budget |
| `filter.py` | 700 | Classification, briefing generation, calendar-event proposal |
| `cc_parser.py` | 429 | Transaction extraction, regex fallback ladder |
| `calendar_writer.py` | 265 | Calendar writes, persistent dedup, date sanity |
| `generate_html.py` | 805 | Digest rendering, inline SVG chart |
| `emailer.py` | 129 | SMTP delivery, failure alerts |

External dependencies: an IMAP mailbox, a chat-completions-style model endpoint, a calendar API, and an SMTP host. Each is reachable from exactly one module.

---

## 2. Ingestion — `reader.py`

### Library choice

The obvious high-level IMAP libraries fail on a large mailbox. On a 400,000-message inbox, a common one raises `SERVERBUG SELECT` because it enumerates every UID in the folder on select. The stdlib `imaplib` with `EXAMINE` (read-only) plus a dated `SEARCH` works without complaint.

The lesson generalises: convenience wrappers optimise for the median mailbox, and a mailbox that has never been pruned is not the median.

`EXAMINE` rather than `SELECT` is deliberate — read-only means the fetch can never mark a message seen. The mailbox is treated as an immutable source.

### Search and the timezone ceiling

```python
M.search(None, '(SINCE "12-Mar-2026" BEFORE "13-Mar-2026")')
```

IMAP search dates are **UTC with day granularity**. The window the user cares about is a **local** day. Bridging them needs care in one specific place:

- Local midnight → UTC gives a moment mid-day.
- For the upper bound, if the UTC conversion has a non-zero time component, `BEFORE` must be **advanced one day** — otherwise the tail of the local day is excluded.

Because the bounds are day-granular, the fetch deliberately over-collects at both edges. Every message is filtered again after fetch by converting its `Date` header to local time. **Fetch wide, filter narrow.**

### Header-first fetch  ·  *deployed, not in this snapshot*

Bodies are expensive; headers are nearly free. The loop runs in two passes:

1. `BODY.PEEK[HEADER.FIELDS (DATE)]` for every candidate UID — cheap, and 145 of these complete in under 8 seconds.
2. Full `BODY.PEEK[]` only for UIDs whose date falls inside the window.

`PEEK` throughout, so no flag is ever set.

The snapshot here fetches full bodies for every UID and lets the window filter run afterwards. On a date-bounded backfill that spent the entire time budget downloading the previous day. Details in [`ENGINEERING_LOG.md`](ENGINEERING_LOG.md#1--the-digest-that-arrived-thin-then-stopped-arriving).

### Newest-first traversal  ·  *deployed, not in this snapshot*

```python
for uid in reversed(uids):
```

IMAP returns UIDs oldest first. Under a fixed time budget, oldest-first spends the budget on the least relevant messages. One reversal converted a 17-of-89 day into an 80-of-89 day.

### The time budget

A `SIGALRM` alarm caps each folder's fetch at 120 seconds. Individual `fetch()` calls against a slow provider can block far longer than any socket timeout suggests, and a wall-clock cap is the only reliable ceiling.

The budget is a **soft** limit on completeness and a **hard** limit on runtime. It is acceptable to miss the oldest few messages of a very busy day; it is not acceptable for a run to hang past its window.

### Session validity  ·  *deployed, not in this snapshot*

The single most important interface this module grew:

```python
messages, session_valid = fetch_range(M, since_dt, until_dt)
if not session_valid:
    M = _reconnect(M)
```

`session_valid` is false when the alarm fired mid-fetch, or on any `imaplib.IMAP4.error` / `OSError`. All of those leave unread bytes on the socket, and reusing the connection means the *next* command reads the *previous* response. Full analysis in the engineering log.

### Folder discovery

The Sent folder is found by the `\Sent` flag in the `LIST` response, never by name. Providers disagree on naming — `Sent`, `Sent Items`, `Sent Mail`, and localised variants — and one account observed here had 42 folders including several decoys differing only in capitalisation. The flag is authoritative; the name is not.

---

## 3. Classification — `filter.py`

### Contract

Each message is assigned exactly one of three categories.

| Category | Meaning | Produces |
|---|---|---|
| `critical` | A human must personally act | `human_summary`, `action_required`, `rule_label` |
| `cc` | Money moved, is owed, or is reported | `transaction_type`, amounts, `bank`, `card_last4`, `merchant`, `due_date` |
| `noise` | Neither | dropped silently |

Any category may additionally emit a `calendar_event`.

### Pre-LLM stages

Three things happen before any API call.

**Self-suppression.** Messages matching `SELF_NOISE` — the owner's own address and the bot's own naming — are dropped. If the digest lands in a mailbox that forwards back into the source inbox, the bot would otherwise classify its own output on the next run.

**Security-alert collapse.** Sign-in alerts and app-password notices are recognised by sender domain and keyword, marked critical, and **deduplicated on `(domain, subject[:60])`**. A provider that sends six near-identical alerts should produce one card, and doing this before the API call means the model never sees five redundant copies.

**Known billing cycles.** `KNOWN_SENDER_CYCLES` handles senders whose amount or due date is genuinely absent from extractable text — a statement shipped as a password-protected PDF, or an amount buried past any sane body window. The billing cycle is a fact about the sender, so it is Python:

```python
{
    "match": "estatements.cards@example-bank",
    "subject_all": ("statement",),
    "kind": "statement_due",
    "due": ("next_month", 3),      # statement on the 13th → due 3rd of next month
    "amount": None,                # genuinely unavailable in text
}
```

The rule that governs this: **never ask the model to do date arithmetic on a cycle it has not been shown.** It will produce a confident, plausible, wrong date.

A credit-card statement is never demoted to an informational update even when the amount is unreadable. Only savings and current-account statements are informational.

### The call

| Parameter | Value | Why |
|---|---|---|
| Temperature | `0.0` | Extraction has correct answers. Sampling variance is a defect, not creativity. |
| Batch size | `10` | Amortises latency across messages while keeping each one in clear view. |
| Body window | `12,000` chars | See below. |
| Output | strict JSON array | Parsed, not read. |

**The body window is the single highest-leverage constant in the codebase.** At 3,000 characters it silently truncated the real content of every modern HTML email — preheader, inline CSS and layout tables consume the opening thousands of characters, and the figure a human reads sits after them. Four verified misses had their amounts at characters 3,205 / 4,005 / 5,758 / 8,107. See [`ENGINEERING_LOG.md`](ENGINEERING_LOG.md#2--the-amount-was-never-in-the-prompt).

Batch size dropped 15 → 10 when the window quadrupled, holding per-call token cost roughly flat.

The email's own sent date is passed as `email_date` so relative language resolves correctly: *due today* means the email's date, *tomorrow* is +1, *in five days* is +5. Without it the model anchors on its own notion of now and is wrong by however long the message sat in the queue.

### Principle-based rules, not keyword lists

Some rules are stated as principles because the space of surface forms is unbounded:

> Any email where a financial instrument, mandate, subscription, card or account **changes state** — activated, deactivated, suspended, blocked, cancelled, registered, rejected, failed — is always critical.

A keyword list for that is a losing game; every provider words it differently. Stating the principle lets the model recognise instances nobody enumerated.

The same shape covers infrastructure and SaaS billing: any invoice or billing notice from a service the owner runs on is always critical, never noise, because a missed payment there takes production down.

### The solicitation litmus test

This is rule #1 in the calendar section of the prompt, placed before every other calendar rule.

> Is the owner **already** obligated to pay or act on this — a bill they owe, a subscription they already pay for, a statement on their own account, an instalment they set up, a deadline that legally applies to them?
>
> If no: **no event.** Not if it contains a price. Not if it says "deadline". Not if it expires tomorrow.

An enrolment offer contains a price and a deadline and is structurally identical to a bill. The distinguishing fact is not in the text — it is whether a relationship already exists. Phrasing the test as a question about the world rather than a pattern in the language is what makes it answerable.

### Output schema

```jsonc
{
  "category": "critical" | "cc" | "noise",
  "human_summary": "1–2 sentences, as a briefing",
  "action_required": "one imperative line",
  "rule_label": "short slug, shown in the card",
  "transaction_type": "spend|declined|statement_due|payment_received|balance_update",
  "amount_raw": "USD 42.00",
  "amount_currency": "USD",
  "amount_inr": null,
  "card_last4": "4021",
  "bank": "…",
  "merchant": "…",
  "due_date": "YYYY-MM-DD",
  "calendar_event": {
    "event_type": "payment|maturity|action|deadline",
    "title": "…",
    "due_date": "YYYY-MM-DD",
    "amount": 18940.0
  }
}
```

`rule_label` is surfaced in the rendered card. It is a debugging affordance disguised as a UI element: seeing *why* something was classified a certain way is what makes the rules improvable from the inbox rather than from the logs.

### Multi-currency

Three fields rather than one, because a converted number and an original number are different facts:

- `amount_raw` — verbatim, e.g. `"USD 42.00"`
- `amount_currency` — ISO code
- `amount_inr` — populated **only** for INR; `null` otherwise

The first version dropped anything non-INR because a downstream guard rejected a null `amount_inr`. Foreign spend vanished silently. Now foreign transactions pass through with `amount_inr` null, render in their own currency, and are converted only at display time at a rate captured at render.

The totals line is labelled as INR spend so a converted figure is never mistaken for a settled one.

---

## 4. Transaction extraction — `cc_parser.py`

### Types

| Type | Counts toward spend | Rendering |
|---|:---:|---|
| `spend` | yes | transaction row |
| `declined` | no | separate section, struck through, with reason |
| `statement_due` | no | calendar card with total due |
| `payment_received` | no | informational |
| `balance_update` | no | FYI section |

Separating `declined` from `spend` matters more than it looks. A declined charge is money that did *not* move; counting it inflates the total and, worse, hides the thing the user actually needs to see — that a card failed.

### LLM-primary, regex-fallback

The model extracts first. Per-issuer regex parsers exist as a fallback for known formats, tried in order until one matches.

The regexes were **not written from imagination**. The first version was, and it missed nearly every real email. The working method is to log real message bodies from each sender, then write the pattern against observed text.

Always `html.unescape()` before matching. A currency symbol arriving as `&#8377;` will defeat an otherwise correct pattern, and the failure is invisible in rendered output.

### The due-date ladder

`detect_calendar_event()` tries five strategies in descending confidence:

1. The model's `due_date` field.
2. A date parsed out of the model's own `human_summary`.
3. A due-phrase and a date within ~120 characters, DOTALL.
4. Any due/payment/statement keyword within 400 characters of a `DD/MM/YYYY`.
5. A bare `DD/MM/YYYY` anywhere — **only** when the message is already known to be a statement.

Level 5 is deliberately gated. Ungated, it matches reference numbers, promotional dates and footer boilerplate. The gate is what keeps a desperate heuristic from becoming a liability.

---

## 5. Calendar engine — `calendar_writer.py`

### Auth

OAuth2 with a stored refresh token; no interactive step at runtime.

```python
creds = Credentials(
    None,                                   # access token, refreshed on demand
    refresh_token=os.environ["GOOGLE_REFRESH_TOKEN"],
    token_uri="https://oauth2.googleapis.com/token",
    client_id=os.environ["GOOGLE_CLIENT_ID"],
    client_secret=os.environ["GOOGLE_CLIENT_SECRET"],
)
```

An app left in testing mode expires refresh tokens on a short cycle, which turns into a silent weekly outage of one feature. Two responses: publish the app so tokens persist, and — regardless — detect `invalid_grant` and email the owner with the re-consent command ready to paste. **A credential that expires must announce itself.** Silent partial failure is worse than loud total failure.

### Event taxonomy

| `event_type` | Fires on | Card colour | Subtitle |
|---|---|---|---|
| `payment` | statement due, renewal, instalment, utility bill | navy | Payment due |
| `maturity` | deposit or investment matures | green | Matures — reinvest or withdraw |
| `action` | loan closure window, KYC update, lapse risk | blue | Action required |
| `deadline` | regulatory or compliance date | brown | Deadline |

The taxonomy exists because "payment due" is the wrong verb for most of these. A maturing deposit is money arriving, and a reminder that says *payment due* is not merely inelegant — it is misinformation on a glanceable surface.

### Dedup

```python
key = f"{sender_domain}|{due_date}|{int(amount) if amount else ''}"
```

Persisted to `processed_events.json`, so it holds across runs — the in-memory set that came first only stopped double-processing *within* one pass, and the same bill re-sent daily became a new event each day.

**The key deliberately excludes the title.** Model-generated titles drift between runs, so title matching fails exactly when duplicates appear. Every component of this key is a fact neither the model nor the sender's copywriter controls.

### Date sanity

`parse_due_date()` rejects any year before 2024 or more than roughly two years ahead. A greedy pattern that grabs a reference number will happily parse to the epoch, and `1 Dec 1970` on a calendar is both useless and alarming.

### Feedback-loop guard

Calendar notification emails *list* existing events. Classify one and its listed events get created again; each run amplifies the last. These also evade the dedup key, because the sender domain is the calendar provider's rather than the bank's.

Guarded in two places — in the prompt, and as a hard sender/subject check in `main.py`. Two guards, because a compounding bug deserves more than one.

---

## 6. Rendering — `generate_html.py`

### Email-client constraints

The output must survive email clients, which is a harsher target than any browser:

- **Table layout, inline styles.** No external stylesheet, no `<style>` block relied upon.
- **No JavaScript.** Anything interactive must degrade to visible content rather than to nothing.
- **No CSS pseudo-elements.** `::before` / `::after` render as broken-image glyphs in some clients. A decorative cross drawn that way became a broken image on every declined row.
- **The chart is a table.** Bars are fixed-width table cells with inline background colours — no image host to depend on, no request a privacy-blocking client will refuse, and no SVG for an older client to mishandle.

### Structure

A dark header with a five-stat strip, then numbered sections:

1. **Action required** — a card grid; each card carries sender, timestamp, rule label, subject, briefing, and one imperative action line.
2. **Bills and calendar** — date tile, description, amount, countdown, colour-coded by `event_type`.
3. **Money spent** — transaction rows on the left, seven-day bar chart on the right, totals footer.
4. **Declined** — only when non-empty.
5. **Account updates (FYI)** — only when non-empty.

### Invariants

These are load-bearing and were each a bug first.

- **Section numbers are computed by a running counter, never hardcoded.** Sections 4 and 5 are conditional; hardcoding produced `01, 02, 03, 05`.
- **The chart always renders,** including on zero-spend days. It reads `spend_history.json`, so it must sit outside any "are there transactions" branch — a chart that vanishes on a quiet day looks like a broken chart.
- **A statement is one card, not two.** An earlier bill renderer used the email's *received* date, so every statement displayed as due today *and* duplicated the calendar card.
- **The bills stat counts calendar items only.** Adding a separate bills list double-counted statements.

---

## 7. Delivery — `emailer.py`

SMTP over implicit TLS. Every message is `multipart/alternative` with a plain-text part generated from the HTML, so text-only clients get something readable rather than markup.

Credentials come from the environment. `SHARED_ENV` optionally points at a credential file shared with other bots on the same host — one file to rotate rather than several to forget.

One alert path beyond the digest itself:

- **Token expiry** — fired on `invalid_grant`, with the re-consent command inline.

A second path — a run-failure alert from a top-level wrapper — was built and then rolled back after it
proved noisier than the failure it reported. The external dead-man's switch described in
[`OPERATIONS.md`](OPERATIONS.md#monitoring) is the better shape for that job, because an agent that never
starts cannot alert on its own absence.

---

## 8. Orchestration — `main.py`

Sequence: resolve window → fetch → classify → extract → detect events → write events → update history → render → send.

### The window

Live mode runs from local midnight to now. `--date YYYY-MM-DD` bounds an exact local day, which is how any past day gets reproduced:

```bash
python src/main.py --date 2026-03-12
```

Both paths apply the same post-fetch local-time filter. There is no separate code path for backfill, so testing a fix on a past date tests the real thing.

### Hard guards

`main.py` can override the model:

- `_cal_from_llm()` refuses events whose sender or subject marks them as calendar notifications — the feedback loop.
- Maturity events are blocked from the payment path so a maturing deposit is never rendered as money owed.

The model gets a vote. The orchestrator keeps the veto.

### Failure behaviour

A stage that fails logs and returns a non-zero code; the wrapper emails an alert. There is no retry daemon — **the next scheduled run covers the same window,** so time is the retry mechanism. Every state file is fingerprinted rather than counted, so covering the same window twice produces no duplicates.

---

## 9. Operational envelope

| | |
|---|---|
| Schedule | once daily; any cron expression works |
| Runtime | roughly 2–3 minutes for a full day |
| Fetch budget | 120 s per folder |
| Process guard | `timeout --kill-after=30 600` |
| Cost | model calls only; a day fits comfortably in a free tier |
| Host | one small VPS — 2 GB RAM, 2 vCPU |
| Concurrency | one run at a time — enforced in the cron line with `flock` |

`flock` lives in the crontab rather than in the code, so it also covers a manual run started while a scheduled one is still going. Two overlapping runs would each read the same window and each send a digest.

---

## 10. Deterministic vs reasoned

The organising principle of the codebase.

| Deterministic Python | Left to the model |
|---|---|
| Timezone conversion, `BEFORE` ceiling, local post-filter | Category: needs a human / is money / is noise |
| Connection validity and reconnection | What the email means, in one or two lines |
| Newest-first traversal under a budget | The single next action, as an imperative |
| Security-alert collapse | Transaction type, amount, currency, card, merchant |
| Event fingerprinting and persistence | Obligation vs solicitation |
| Date sanity bounds | Obligation kind — payment, maturity, action, deadline |
| Known billing cycles | Inferring a first charge date from an activation notice |
| Currency pass-through | Relative date resolution against the email's own date |
| Feedback-loop guards | |
| Section numbering, chart persistence | |

**Anything with a correct answer is code. Anything requiring judgement is the model.**

Timezone arithmetic has a correct answer, so no model touches it. Whether a course advertisement is an obligation does not, so no regex attempts it. Keeping that line sharp is what makes the model a component rather than a foundation — and therefore what makes it replaceable.
