# Results

Measurements from live runs against a production mailbox. Monetary values are omitted deliberately — they are personal, and coverage and classification counts are the informative numbers anyway.

## Environment

| | |
|---|---|
| Mailbox size | 400,000+ messages, never pruned |
| Messages in a typical daily window | 55–150 |
| Host | one VPS, 2 GB RAM, 2 vCPU |
| Schedule | once daily |
| Runtime for a full day | ~2–3 minutes |
| Fetch budget | 120 s per folder |

## Coverage after the newest-first fix

Five consecutive days, each run end to end with delivery confirmed. Every one produced a substantive digest; none aborted.

| Day | Messages in window | Captured | Coverage | Items needing action |
|---|---:|---:|---:|---:|
| 1 | 89 | 80 | 90% | 5 |
| 2 | — | 71 | — | 10 |
| 3 | — | 68 | — | 5 |
| 4 | — | 66 | — | 8 |
| 5 | — | 55 | — | 8 |

Every run still hits the 120-second cap, so coverage is bounded by provider throughput rather than by correctness. What newest-first changed is *which* messages the budget buys: the most recent ones, which are the ones most likely to still need action.

## The regression baseline

**Day 1 coverage — 80 of 89 — is the number to watch.**

Before the fix, that same day produced an `IMAP4.abort` and, when it did complete, 17 of 89. If a future change to `reader.py` drops this day back toward 17, newest-first traversal has been broken. It is a single number that catches the whole class of regression, which is why it is written down rather than remembered.

## Before and after, on the reproducing day

| | Before | After |
|---|---|---|
| Outcome | `imaplib.IMAP4.abort` on folder select | completed |
| Coverage | 17 / 89 (19%) | 80 / 89 (90%) |
| Digest | empty or near-empty | 5 action items, 3 calendar events |
| Delivery | none | delivered |

Two one-line changes: return session validity and reconnect on a poisoned socket; iterate UIDs in reverse. The analysis that produced them is in [`ENGINEERING_LOG.md`](ENGINEERING_LOG.md).

## Header-first fetch — measured, then rolled back

Measured on one backfilled day:

| | Body-first | Header-first |
|---|---|---|
| Messages fetched | 43 of 141 | 74 of 149 |
| Surviving the local-day filter | 0 | 74 |
| Digest | empty | 10 action items, 2 calendar events |

The body-first loop spent its entire budget downloading the *previous* day, so every message it fetched was discarded by the window filter. Fetching `Date` headers for all candidates first — 145 headers in under 8 seconds — and downloading bodies only for in-window messages fixed it.

That change is **not** in the shipped code. Newest-first traversal landed shortly after and addressed the same failure far more simply, so the header-first pass was rolled back rather than kept alongside it. The numbers are recorded because the probe is what disproved the "slow provider" theory in the first place.

## Body-window fix

Four emails misclassified in one week, all with the same root cause. Character position of the amount in each:

| Email type | Amount at character | Before | After |
|---|---:|---|---|
| Software invoice | 5,758 | no amount, no event | correct |
| Maintenance demand | 8,107 | vague summary | correct, calendared |
| Subscription renewal | 4,005 | no amount | correct |
| Card statement | 3,205+ | filed as a note | statement due, calendared |

A control email with its amount at character 222 was unaffected, confirming the change was additive.

## Classification behaviour

Stable across the runs above:

- Roughly 5–10 items per day are surfaced as needing a human, out of 55–90 messages. Most mail is correctly nothing.
- Zero duplicate calendar events since persistent fingerprinting was introduced. Before it, one charge had produced six copies and one subscription twenty-seven.
- Zero `1 Dec 1970` events since the date sanity bound.
- Zero events created from calendar notification emails since the feedback-loop guard.

## Cost

Model calls are the only variable cost. At one run per day, batches of ten and a 12,000-character window, daily usage fits inside a free tier. Everything else is the fixed cost of a small VPS.

## What is not measured

Stated plainly, because a results page that only reports wins is not a results page.

- **No labelled ground truth.** Classification accuracy has not been scored against a hand-labelled sample. The evidence is live use plus targeted re-runs after each fix.
- **Precision and recall on calendar detection are unknown.** The absence of duplicates and of garbage dates is measured; the absence of *misses* is not.
- **Coverage is not 100%** on busy days, by design. Stopping when the target day is exhausted, rather than when the clock runs out, would close the gap and has not yet been needed.
- **Single mailbox, single provider.** Everything here is one account with one IMAP provider. Behaviour elsewhere is untested.
