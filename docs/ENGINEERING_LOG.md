# Engineering log

> **Note.** The first investigation's two fixes were validated against the running deployment and are not in the `src/` snapshot in this repository. The analysis is published because the reasoning is the transferable part.

Three production failures worth writing down. Each one looked obvious in a different, wrong direction first, and each was settled by measurement rather than argument.

The pattern in all three: **the plausible cause was not the cause.** Two of the three would have been "fixed" by a retry loop that treated the symptom, and the third by a prompt tweak that could never have worked.

---

## 1 · The digest that arrived thin, then stopped arriving

**Symptom.** One morning the digest simply did not arrive. Cron had fired on time. The log ended on:

```
imaplib.IMAP4.abort: EXAMINE => <html/css fragment>
```

An IMAP server had answered a folder-select command with a chunk of HTML and CSS. Separately, and apparently unrelated, digests on other days had been arriving *thin* — a day with ninety messages would produce a digest built from seventeen.

### The obvious answer, and why it was wrong

The obvious answer was "the mail provider is flaky, wrap it in a retry." That is what got shipped first: three attempts with reconnect and backoff. It made the crash rarer without making it rarer *for a reason*, which is a bad place to stop.

The second obvious answer was "the provider is slow, and this mailbox has 400,000 messages in it." That one felt authoritative enough that it went unchallenged for a while. It deserved to be challenged, and when it was, it fell apart.

### What was ruled out, by measurement

| Suspect | Measurement | Verdict |
|---|---|---|
| VPS under load | 0% CPU, 58 MB/s general network | not the cause |
| Packet loss | 0% over a sustained run | not the cause |
| Network path | 132 ms to the mail host, clean | slower than the SMTP host, but clean |
| Traffic shaping | none detectable | not the cause |
| A system update | no OpenSSL / Python / glibc change near the failure date | not the cause |
| A patched `imaplib` | verified unmodified against the package manager | not the cause |

The mail provider *is* genuinely slower than the mail-send host for this mailbox — a folder select takes 7.7 s against 0.5 s. That is real, and it is not what broke anything.

### Root cause one — connection poisoning

A single 120-second alarm wrapped the entire inbox fetch loop. When the provider was slow, that alarm could fire **in the middle of a `fetch()`**, while the server was still streaming a message body down the socket.

The exception unwound cleanly. The socket did not. Unread body bytes were left sitting in the receive buffer.

The code then reused that same connection to select the Sent folder. The client sent `EXAMINE`, read the next thing off the socket, and got the tail of the previous message body — a fragment of an HTML email. Hence `EXAMINE => <html/css fragment>`.

It was never a server bug. It was a client reading a stream it had already abandoned.

**Proven by** a controlled A/B: force the timeout mid-fetch, then select another folder on the same connection versus a fresh one. The reused connection reproduced the abort every time. The fresh one never did.

**Fix.** `fetch_range()` now returns `(messages, session_valid)`. `session_valid` goes false on a fetch timeout *or* on any `imaplib.IMAP4.error` / `OSError` — which covers abort, socket timeout and TLS errors together. The caller checks it and reconnects before touching another folder:

```python
messages, session_valid = fetch_range(M, ...)
if not session_valid:
    M = _reconnect(M)          # discard the poisoned session, log in fresh
```

The retry loop shipped earlier was treating this symptom. Once the cause was named, the retry became a genuine backstop instead of the mechanism.

### Root cause two — the budget was spent on the wrong day

The thin digests were a separate bug that the first fix did not touch.

IMAP returns UIDs **oldest first** (RFC 3501). The fetch loop walked them in that order under a 120-second budget. So on a run covering a two-day window, the budget was spent working through *yesterday's* messages before reaching today's.

**Proven by arithmetic, not by inspection.** The window held 67 messages from the 25th, 89 from the 26th, and 8 from the 27th. The loop timed out at 84 messages. 84 = 67 + the first 17 of the 26th. The digest contained 17 in-window messages. Exact match — no other explanation survives that.

**Fix.** One word:

```python
for uid in reversed(uids):     # newest first
```

Now the budget is spent on the messages most likely to matter. A busy day can still exceed the budget, but what it drops is the *oldest* few rather than nearly all of them.

**Result on the reproducing date.** Before: abort, 17 of 89 covered. After: run completed, **80 of 89 (90%)**, 5 items needing action, 3 calendar events, delivered.

### What this cost, and what it bought

The wrong assumption — "IMAP is slow" — survived because it was true but irrelevant. It was displaced only when someone insisted on a header-only probe, which pulled 145 message dates in under 8 seconds. That single measurement killed the slowness theory outright and forced the search back to the code.

It also produced a third improvement: since headers are cheap and bodies are not, `fetch_range` now pulls **only the `Date` header first**, filters to the window, and downloads full bodies only for messages that survive. On a date-bounded backfill this took one day's coverage from 43-of-141 (all of them from the wrong day) to 74-of-149, all correct.

**The lesson.** A retry loop is what you write when you don't know why something failed. It is a fine backstop and a terrible explanation. If the only thing standing between the system and a bad day is a retry, the bug is still there.

---

## 2 · The amount was never in the prompt

**Symptom.** Four emails in one week were mishandled in the same way. A card statement was filed as a note rather than a bill. An invoice, a subscription renewal and a maintenance demand all produced vague summaries with no amount and no calendar entry.

The model, asked directly, said the amount was not visible in the email.

### The obvious answer, and why it was wrong

The obvious reading is a reasoning failure — the model is not extracting well enough, so improve the prompt, add examples, raise the temperature, use a bigger model.

Every one of those would have failed, because the model was telling the exact truth.

### Root cause

`filter.py` clipped each body to **3,000 characters** before sending it. In all four emails the real figure sat past that cut:

| Email | Amount at character… |
|---|---|
| Software invoice | 5,758 |
| Maintenance demand | 8,107 |
| Subscription renewal | 4,005 |
| Card statement | 3,205 and beyond |

Modern HTML email spends its first few thousand characters on preheader text, inline CSS, tracking markup and layout tables. The content a human reads starts *after* all of that. A 3,000-character window reliably captures the boilerplate and reliably misses the substance.

The model was not failing to extract. It was never shown the text.

**Fix.** The window went to **12,000 characters**, and the batch size dropped from 15 to 10 so the per-call token cost stayed flat. Re-running the four failures produced four correct extractions, and a control case whose amount sat at character 222 was unaffected.

### The lesson

**Before blaming the model's reasoning, confirm what the model was actually given.** The truncation was invisible from every angle that mattered: the source email had the figure, the log showed the model was called, and the model's answer was a coherent sentence. Only printing the exact prompt payload revealed that a 3,000-character window ended mid-CSS.

There is a second lesson underneath. Truncating an input to control cost is a reasonable instinct — but a fixed character count is the wrong control for a format whose leading content is *systematically* not the content. The token saving was real. It was just buying silence.

---

## 3 · The calendar that filled itself up

**Symptom.** Live use turned up a calendar that had quietly become unusable: one charge duplicated six times, an API subscription twenty-seven times, events dated `1 Dec 1970`, and — most confusingly — reminders for things nobody owed. A course enrolment offer. A certification with a "registration deadline". A marketing email with a price and a date in it.

Thirty-seven events had to be deleted by hand.

### Four distinct causes wearing one costume

**(a) Dedup only lived inside a run.** An in-memory set stopped a message being processed twice in one pass, and nothing stopped the *next* run from writing the same event again. A bill re-sent for seven days became seven events.

The near-miss fix was to dedup by matching event titles against the calendar. That fails precisely when it matters: the titles are model-generated and drift between runs, so `"Payment due · card ····4021"` and `"Card ····4021 — payment due"` read as two different events. Matching on generated text is matching on the one field guaranteed to be unstable.

**Fix.** A persistent `processed_events.json`, keyed on `sender_domain | due_date | int(amount)` — three facts about the obligation, none of them written by a model.

**(b) A greedy date regex.** A reference number in a footer matched a date pattern and parsed to the epoch, producing `1 Dec 1970`.

**Fix.** A sanity bound in `parse_due_date()` — reject any year before 2024 or more than roughly two years out. A due date outside that range is not a due date.

**(c) A feedback loop through the calendar itself.** The calendar's own daily-agenda email *lists* the events on it. That email arrives in the inbox, gets classified, and its listed events get created again. Every run amplified the previous run's output.

Worse, these dodged the dedup fingerprint: the sender domain was the calendar provider's, not the bank's, so the same underlying obligation fingerprinted differently every time.

**Fix.** A guard in two places — in the prompt, and as a hard sender/subject check in `main.py`. Belt and braces, because this one compounds.

**(d) The model could not tell an obligation from an advertisement.** This was the interesting one. A course enrolment email genuinely contains a price and genuinely contains a deadline. Structurally it is indistinguishable from a bill. The difference is not in the text — it is in whether a relationship already exists.

**Fix.** A litmus test placed *before* every other calendar rule in the prompt:

> Is the owner **already** obligated to pay or act on this — a bill they owe, a subscription they already pay for, a statement on their own account, a deadline that legally applies to them?
>
> If the answer is no, there is no event. Not even if the email contains a price. Not even if it contains the word "deadline". Not even if it expires tomorrow.

Everything a salesperson writes to manufacture urgency — *limited time, last chance, registration closes, seats filling* — is a signal that the answer is **no**.

### The lesson

The dedup key is the whole design. Fingerprint on facts the model did not write — sender, date, amount — and the same obligation collapses to one event no matter how the wording drifts. Fingerprint on generated text and you have built something that looks like dedup and silently isn't.

And when a category boundary is genuinely hard, state the boundary as a question about the *world* rather than a pattern in the *text*. "Does this obligation already exist?" is answerable. "Does this look like a bill?" is not.

---

## The through-line

All three failures share a shape. In each, a plausible cause was available immediately, was cheap to act on, and was wrong:

- *the provider is flaky* — it was the client reusing a poisoned socket
- *the model reasons poorly* — it had never been shown the text
- *the model over-triggers* — it was being asked a question with no answer

Each was settled the same way: by measuring the thing everyone assumed. A header-only probe. A printed prompt payload. An arithmetic check against the message count. None of these are sophisticated. They are just the step that gets skipped when a story already fits.
