# Design decisions

Each entry is a choice that beat a reasonable alternative, with what it cost. Anything that only ever had one sensible answer is not here.

---

### 1 · Unattended, not interactive

**Chose:** a scheduled agent with no human in the loop on the happy path.
**Over:** a chat assistant, or an inbox tool that summarises on demand.

An assistant you have to open is another tab competing for attention. The translation from *"buried in an email"* to *"on my calendar"* should already be done before the day starts.

**Cost:** no clarifying questions. Every ambiguity must resolve to a default, and defaults have to be conservative — the system never asks, so it must be safe when unsure.

---

### 2 · The model is a component, not the foundation

**Chose:** one swappable stage inside a deterministic pipeline.
**Over:** an agent framework with tool-calling and a planning loop.

Model choice should be a config change, not a rewrite. Everything around the model — fetching, state, dedup, rendering, delivery — is ordinary code that can be read, tested and reasoned about, and it stays valuable when a better or cheaper model appears.

**Cost:** no dynamic tool use. The pipeline is fixed, so a genuinely novel email type needs a code change rather than an emergent one.

---

### 3 · Temperature 0

**Chose:** deterministic output.
**Over:** default sampling.

This stage extracts facts — dates, names, amounts, categories. Creativity is a defect here. Temperature 0 makes output stable and testable: the same email classifies the same way every run, so a regression is visible instead of ambiguous.

**Cost:** summaries are workmanlike rather than lively. Correct is the right trade for a briefing.

---

### 4 · Batches of ten

**Chose:** ten messages per call.
**Over:** one at a time, or the whole day at once.

One-at-a-time is latency-bound and wastes the system prompt on every message. All-at-once risks attention dilution across a long context and turns one bad response into a lost run.

Ten was fifteen until the body window quadrupled; the batch dropped to hold per-call token cost roughly flat.

**Cost:** one malformed response costs ten classifications rather than one.

---

### 5 · A 12,000-character body window

**Chose:** 12,000.
**Over:** 3,000, which is what shipped first.

Modern HTML email spends its opening thousands of characters on preheader text, inline CSS and layout tables. At 3,000 characters the model reliably received boilerplate and reliably missed the figure. Four verified misses had their amounts at characters 3,205 / 4,005 / 5,758 / 8,107.

**Cost:** roughly 4× the tokens per message, offset by the smaller batch.

**Do not lower this.** It reads like a cost optimisation and behaves like silent data loss — the failure mode is a confident summary with the number missing, which looks like a model problem for as long as nobody prints the payload.

---

### 6 · Flat JSON files, not a database

**Chose:** four small JSON files.
**Over:** SQLite or a hosted database.

For a single-user agent these are the right size: trivial to back up, trivial to inspect, trivial to reason about. They deliver idempotency almost for free, and every key is a natural business key rather than a row ID, so a human can read the file and understand it.

**Cost:** no concurrent writers, no query language, no history. All three are irrelevant at one run per day, and a database would add operational surface for no benefit at this scale.

---

### 7 · Fingerprint events on facts, never on titles

**Chose:** `sender_domain | due_date | amount`.
**Over:** matching event titles against the calendar.

Titles are model-generated and drift between runs, so title matching fails precisely when duplicates appear. Every component of the chosen key is a fact neither the model nor a copywriter controls.

**Cost:** two genuinely different obligations from the same sender, on the same date, for the same amount collapse into one. That collision has not been observed and would be nearly invisible if it happened — an acceptable trade against the alternative, which was twenty-seven copies of one subscription.

---

### 8 · A litmus test before every other calendar rule

**Chose:** "Is the owner already obligated?" asked first.
**Over:** classifying by textual signals — a price, a date, the word *deadline*.

A course enrolment email genuinely contains a price and a deadline and is structurally identical to a bill. The distinguishing fact is not in the text; it is whether a relationship already exists. Asking a question about the world rather than about the language is what makes it answerable at all.

**Cost:** a genuine first-time obligation with no prior relationship — a one-off statutory notice — may be missed. It surfaces in the action section regardless, so it is not lost, only not calendared.

---

### 9 · Newest-first under a soft budget  ·  *deployed, not in this snapshot*

**Chose:** traverse newest first; accept partial coverage on busy days.
**Over:** guaranteeing complete coverage with an unbounded fetch.

An unbounded fetch against a slow provider is an unbounded runtime. Newest-first means whatever the budget buys is the most recent — and therefore the most likely to still need action.

**Cost:** the oldest few messages of a very busy day can be missed. Measured coverage runs 55–80 messages per day, around 90% on the reproducing date. Raising the budget or stopping when the target day is exhausted would close the gap; neither has been necessary.

---

### 10 · Read-only at the source

**Chose:** never mark read, never move, never draft, never send on the owner's behalf.
**Over:** auto-drafting replies or filing mail.

Two reasons. The mailbox stays exactly as the owner left it, so the agent can never destroy state. And a suggested action a human executes is reversible in a way an automatically-sent reply is not.

**Cost:** the last step is manual. That is the correct place for the human to be.

---

### 11 · A plain VPS and cron

**Chose:** one small server with a crontab.
**Over:** serverless functions, or a managed scheduler.

Cron is predictable, debuggable and cheap. Logs are local files. Nothing cold-starts, no execution ceiling applies, and there is no cloud console to reason about at 2 a.m. For a personal agent that values reliability over elastic scale, boring infrastructure is a feature.

**Cost:** the box has to be maintained. That is about ten minutes a month.

---

### 12 · Email as the only interface

**Chose:** one HTML digest.
**Over:** a web dashboard or a mobile app.

The digest arrives where attention already is. A dashboard is one more thing to remember to open, which is the exact problem the system exists to remove.

**Cost:** no interactivity, and rendering must satisfy email clients — inline styles, tables, no JavaScript, no CSS pseudo-elements.

---

### 13 · A rule label on every card

**Chose:** show *why* something was classified, in the card.
**Over:** keeping classification internal.

It makes the rules improvable from the inbox instead of from the logs. Seeing `saas-receipt` under a summary that missed the point tells you immediately which rule to change. This is a debugging affordance wearing a UI costume, and it is worth the pixels.

**Cost:** a little visual noise. Worth it.

---

### 14 · An expiring credential must announce itself

**Chose:** the agent emails the owner when the calendar credential expires.
**Over:** letting calendar writes fail quietly while the digest still arrives.

Partial silent failure is the worst outcome available. The digest looks normal, so nothing prompts a check, and the missing half is invisible for as long as nobody goes looking.

A companion run-failure alert was built and then rolled back: an agent that fails to start cannot email about it, so the alert covered only the cases that were already visible while adding a code path that had to work when things were broken. **An external dead-man's switch is the right shape for that job** — it alerts on silence, which is precisely the signal the agent cannot send.

**Cost:** monitoring for total failure is now a dependency outside the repository.
