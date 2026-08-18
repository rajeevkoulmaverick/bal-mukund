<div align="center">

# Bal Mukund

**An autonomous email-to-calendar executive assistant.**
It wakes on a schedule, reads the inbox, decides what actually needs a human,
writes the commitments it finds into a calendar, and sends one briefing — then goes back to sleep.

No app to open. No prompt to type.

</div>

---

Most "AI assistants" are chat windows that sit and wait for you. Bal Mukund does the opposite. It runs unattended on a small VPS, and the only surface a human ever touches is a single email that arrives before the day starts.

It has been running in production against a mailbox with more than 400,000 messages.

<div align="center">
  <img src="docs/assets/architecture.svg" alt="Bal Mukund architecture — a vertical pipeline of seven Python modules inside a self-hosted VPS, with external services tapping off each stage" width="820">
</div>

---

## What one run does

| # | Stage | Module |
|---|-------|--------|
| 1 | Cron fires. No daemon idles all day. | — |
| 2 | Fetch the window's mail over IMAP — newest first, under a time budget | `reader.py` |
| 3 | Classify each message: needs a human / is money / is noise | `filter.py` |
| 4 | Extract transactions — amount, currency, card, merchant, type | `cc_parser.py` |
| 5 | Write real obligations to the calendar, idempotently | `calendar_writer.py` |
| 6 | Render one inline-CSS HTML digest with a spend chart | `generate_html.py` |
| 7 | Deliver over SMTP, then exit | `emailer.py` |

`main.py` orchestrates, holds the timezone window, and owns the JSON state that makes a re-run safe.

**~3,000 lines of Python. No framework, no queue, no database.**

---

## The output

The whole system exists to produce one email. Everything below is rendered by `generate_html.py` — this is the real renderer driven by fabricated data, not a mockup.

<div align="center">
  <img src="docs/assets/digest-actions.png" alt="Digest header, five-stat strip, and the Action Required card grid" width="700">
</div>

Five stats, then the things that need a decision — each with a one-line action, a plain-language briefing, and the rule that classified it. Below that, the commitments already written to the calendar, colour-coded by what kind of obligation they are.

<div align="center">
  <img src="docs/assets/digest-money.png" alt="Money spent section with multi-currency transactions, a seven-day SVG trend chart, and declined transactions" width="700">
</div>

Money moved, reconciled across currencies, with a seven-day trend. Declined charges are shown separately and never counted as spend.

▶ **[Open the full sample digest](samples/digest_sample.html)**

---

## The idea worth stealing

The interesting decision in this system is not the model. It is **where the intelligence is allowed to live.**

<table>
<tr><th align="left">Deterministic Python</th><th align="left">Left to the model</th></tr>
<tr valign="top"><td width="50%">

Timezone windowing and the IMAP `BEFORE` ceiling
Connection recovery after an interrupted fetch
Newest-first traversal under a wall-clock budget
Security-alert collapse before any API call
Persistent event dedup across runs
Date sanity bounds
Known billing cycles the model cannot see
Currency pass-through when there is no rate

</td><td width="50%">

Is this for a human, is it money, or is it noise
What this email actually means, in one or two lines
The single next action, stated as an imperative
Transaction type, amount, currency, card, merchant
Whether a date is a real obligation or a sales deadline
What kind of obligation it is — payment, maturity, action, deadline
Inferring a first charge date from an activation notice

</td></tr>
</table>

The rule is simple: **anything with a correct answer is code; anything requiring judgement is the model.** Timezone arithmetic has a correct answer, so no model touches it. "Is this a bill I owe or a course someone wants to sell me" does not, so no regex tries.

That boundary is why the model is swappable. It is one stage in a pipeline, not the foundation — [`DESIGN_DECISIONS.md`](docs/DESIGN_DECISIONS.md) has the argument in full.

---

## Documentation

| | |
|---|---|
| [**White paper**](docs/WHITE_PAPER.md) | The argument in essay form — why an unattended agent, and what it changes |
| [**Architecture**](docs/ARCHITECTURE.md) | The pipeline, the trust boundaries, and what state exists |
| [**Technical spec**](docs/TECHNICAL_SPEC.md) | Every module in depth — the IMAP layer, the classification contract, the calendar engine, the renderer |
| [**Engineering log**](docs/ENGINEERING_LOG.md) | Three production failures, each root-caused by measurement rather than guessed |
| [**Design decisions**](docs/DESIGN_DECISIONS.md) | The choices that earned their place, and what each one cost |
| [**Results**](docs/RESULTS.md) | Verified runs, coverage numbers, and the regression baseline |
| [**Operations**](docs/OPERATIONS.md) | Install, configure, schedule, and what to do when it breaks |

---

## Running it

```bash
git clone https://github.com/rajeevkoulmaverick/bal-mukund.git
cd bal-mukund
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

cp .env.example .env       # fill in — nothing is committed
$EDITOR .env

.venv/bin/python src/oauth_setup.py       # one-time calendar consent
.venv/bin/python src/main.py --date 2026-03-12   # a single dated dry run
```

Then schedule it:

```cron
0 20 * * * cd /path/to/bal-mukund && .venv/bin/python src/main.py >> logs/run.log 2>&1
```

Full setup, including the mail-provider and OAuth specifics, is in [`OPERATIONS.md`](docs/OPERATIONS.md).

> **Note on `oauth_setup.py`:** the one-time consent helper is not committed — it is thirty lines of `google-auth-oauthlib` boilerplate, and `OPERATIONS.md` reproduces it in full so you can paste it in and run it once.

---

## Nothing sensitive is in this repository

No credential is hardcoded anywhere in `src/` — every secret is read from the environment, and `.env` is git-ignored.

The sample digest and every screenshot are produced by the production renderer driven by a fixture: the senders, merchants, amounts and card fragments in them are invented. The entries in `KNOWN_SENDER_CYCLES`, and the examples inside the classifier prompt, are likewise illustrative rather than drawn from a real mailbox.

---

## Author

**Rajeev Koul** — AI Transformation Advisor
[rajeevkoul@gmail.com](mailto:rajeevkoul@gmail.com)

Built and hardened across fourteen working sessions against a live mailbox. If you are building unattended agents, or want this pattern adapted to a team's inbox-to-action workflow, I am glad to compare notes.

## Licence

MIT — see [LICENSE](LICENSE).
