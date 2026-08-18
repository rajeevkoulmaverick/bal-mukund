# Architecture

## The shape of the thing

Bal Mukund is a **batch pipeline that runs once and exits.** It is not a service, not a daemon, not an event loop. Cron starts a process, the process walks seven stages in order, sends one email, and terminates. Between runs, nothing of Bal Mukund is running at all.

That choice drives everything else. A process that exists for two minutes a day cannot leak memory, cannot drift, and cannot hold a stale connection. Its entire failure surface is one run, and one run either completes or it doesn't.

![Architecture](assets/architecture.svg)

## The seven stages

```
cron
  └─ main.py                   orchestrator · timezone window · state · dedup
       ├─ reader.py            IMAP fetch                    ⟷ mail provider
       ├─ filter.py            classification                ⟷ LLM
       ├─ cc_parser.py         transaction extraction        ⟷ LLM (fallback: regex)
       ├─ calendar_writer.py   event writes                  →  Calendar API
       ├─ generate_html.py     digest rendering
       └─ emailer.py           delivery                      →  SMTP
```

Every external service taps off **exactly one stage**. The mail provider is only ever reachable from `reader.py`; the calendar only from `calendar_writer.py`; the model only from `filter.py` and `cc_parser.py`. Nothing reaches around a stage to talk to a service it does not own.

This is why the diagram is a straight line with side-taps rather than a mesh. It is also why a stage can be replaced without touching the ones around it — swapping the mail provider is a `reader.py` change and nothing else.

## Data flow

The pipeline passes plain dictionaries. There is no ORM, no message class hierarchy, no schema library.

```
reader.py    →  [ {from_name, from_email, subject, date, body_text, body_html,
                    message_id, in_reply_to}, … ]

filter.py    →  same dicts, enriched in place with _llm_* keys, bucketed into
                { critical: [...], cc: [...], responded: [...], noise: dropped }

cc_parser.py →  [ {bank, card_last4, merchant, datetime, amount_raw,
                    amount_currency, amount_inr, transaction_type}, … ]

main.py      →  cal_detections  →  calendar_writer.write_events()
             →  digest_data     →  generate_html.render()  →  emailer.send_digest()
```

A message keeps its identity — the same dict travels from IMAP to the rendered card. Nothing is re-parsed downstream, so a field is extracted exactly once and every later stage sees the same value.

## Trust boundaries

There are three, and they are treated differently.

**The mail provider** is slow, occasionally hostile, and outside anyone's control. `reader.py` assumes the connection can die mid-response and that a fetch loop can be cut off by its own deadline. It returns whatever it collected plus an explicit signal about whether the session survived — see the connection-poisoning failure in [`ENGINEERING_LOG.md`](ENGINEERING_LOG.md).

**The model** is capable but non-authoritative. It is asked for judgement, never for arithmetic, and its output is validated before use: dates are bounds-checked, amounts are type-checked, and a small set of hard guards in `main.py` can override a classification outright. The model gets a vote, not a veto.

**The calendar** is the only place the system writes to the outside world, and calendar writes are the one action a user genuinely cannot undo in bulk. So it is guarded hardest: persistent dedup, date sanity bounds, and a feedback-loop guard so the calendar's own notification emails can never spawn events.

## State

Four JSON files. No database, and the reasoning for that is in [`DESIGN_DECISIONS.md`](DESIGN_DECISIONS.md).

| File | Holds | Why |
|---|---|---|
| `processed_events.json` | fingerprints of events already written | the same bill, reworded and re-sent, never becomes a second event |
| `spend_history.json` | one INR total per date | the seven-day chart survives process death |
| `replied_index.json` | *reserved* — message-IDs already covered by a digest | the path is defined; per-message dedup is not yet wired in |

They are keyed by natural business keys rather than by row IDs, which is what makes them safe to hand-inspect and safe to delete. Deleting either live file degrades behaviour — a duplicate event, a flat chart — but never corrupts a run.

## Idempotency

A re-run of the same day must be safe. Not "usually harmless" — safe, because the operator's first instinct when a digest looks wrong is to run it again.

Two mechanisms hold that guarantee:

1. **Event fingerprinting.** `processed_events.json` is keyed on `sender_domain | due_date | amount`, deliberately *not* on the event title — the model's titles drift between runs, so title matching fails exactly when you need it.
2. **No mutation at the source.** Bal Mukund never marks a message read, never moves it, never drafts a reply. The inbox is read-only. If the whole system is deleted mid-run, the mailbox is exactly as it was.

## Timezone handling

This is the least glamorous part of the system and it caused the most bugs, so it gets its own section.

IMAP search dates are UTC and have day granularity. The user's day is a local day. Those two facts do not compose cleanly.

- The window is defined in the **owner's local timezone** — local midnight to local midnight.
- Converting to the UTC `SINCE`/`BEFORE` bounds needs a **ceiling on the upper bound**: if the local end-of-day lands at a non-zero UTC time, `BEFORE` must advance one day or the last hours of the local day are silently excluded.
- IMAP day-granularity means the fetch **over-collects on both edges**. So after fetching, every message's `Date` header is converted to local time and filtered again.

Fetch wide, filter narrow. Never trust the server's idea of a day.

## What is intentionally absent

- **No web interface.** The interface is the email. Adding a dashboard would add a surface nobody opens.
- **No queue or worker pool.** One run is a few hundred messages. Concurrency would add failure modes to buy back seconds.
- **No retry daemon.** If a run fails, the next scheduled run covers the same window. Time is the retry mechanism.
- **No vector store or memory.** Every run starts from the mailbox. There is no accumulated state to drift or corrupt.

Each absence is a decision, not an omission. [`DESIGN_DECISIONS.md`](DESIGN_DECISIONS.md) argues them individually.
