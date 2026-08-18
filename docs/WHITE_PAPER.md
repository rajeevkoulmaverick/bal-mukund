<div align="center">

*Autonomous agents · a practitioner's build*

# Bal Mukund
# बालमुकुंद

**An autonomous email-to-calendar executive assistant —
and a blueprint for agentic automation that runs while you sleep.**

</div>

---

## Abstract

Most "AI assistants" are chat windows that sit and wait for you. Bal Mukund does the opposite. It is a small, opinionated software agent that wakes itself on a schedule, reads my inbox, decides what actually matters, writes the commitments it finds into my calendar, and emails me a clean digest — then goes back to sleep. No app to open, no prompt to type.

This paper documents how it is built, the engineering decisions that make it dependable, and a blueprint anyone can copy.

---

## 01 · The inbox is a queue of other people's priorities

Email is where commitments are born — and where they quietly die. A request lands, you mean to act on it, and three messages later it is buried. The cost is rarely a dramatic miss; it is the steady tax of re-reading, re-deciding, and hand-copying details from a paragraph into a calendar.

The genuine friction was never reading email. I am fast at that. The friction is the **translation step**: turning "can we move Thursday to 4?", buried in the third paragraph of a long thread, into a calendar entry that will actually nudge me at the right time.

The current generation of inbox tools stops one step short. They summarise. They label. They draft replies. But they still hand the translation back to me — open the calendar, create the event, set the time, double-check the date. That last mile is exactly the part a machine should own.

I did not want a smarter chat window. I had several already, and every one of them required me to show up and ask. So I set a sharper goal: **the translation should already be done before I wake up.** When I open my laptop, the meetings, deadlines and follow-ups that arrived overnight should already be on the calendar, and a single calm digest should tell me what was handled and what needs a human decision.

That reframes the problem from *"help me process email"* to *"process it without me, and only interrupt me when judgement is genuinely required."* Everything in Bal Mukund's design follows from that one sentence.

This is not a chatbot wearing an assistant costume. It is a scheduled, unattended agent — closer in spirit to a piece of plumbing than to a conversation.

> **An assistant you have to open is just another tab competing for your attention.
> The best one is the one you forget exists.**

---

## 02 · Three principles, then the architecture

**01 — Autonomy over interactivity.**
The assistant runs on a schedule, unattended, with no human in the loop on the happy path. Interactivity is the exception reserved for genuine ambiguity, not the default mode of operation.

**02 — The model is a component, not the product.**
Bal Mukund is a deterministic pipeline; the language model is one swappable stage inside it. The orchestration, de-duplication and calendar logic are plain code I own and can reason about. If a better or cheaper model appears tomorrow, one stage changes and nothing else does.

**03 — Idempotency is a feature.**
Running the agent twice must never create duplicate events or double-send a digest. State lives in local JSON files, and every email and every event is fingerprinted, so a re-run is always safe. Reliability comes from boring guarantees, not clever ones.

<div align="center">
  <img src="assets/architecture.svg" alt="The Bal Mukund pipeline: a deterministic worker on a self-hosted VPS, with the mail provider, the swappable model, the calendar API and SMTP each tapping off the stage that uses it" width="800">
  <p><em><strong>Figure 1</strong> — the Bal Mukund pipeline. A deterministic worker on a self-hosted VPS;
  each external service taps off the stage that uses it.</em></p>
</div>

---

## 03 · How it works: one run, end to end, no human

Everything below happens in a single unattended pass. Figure 1 shows the full pipeline; the walk-through traces the main path from the scheduled tick to the delivered digest.

**1 · Cron wakes the agent.**
A single crontab line launches `main.py`. No queue, no daemon idling all day; the most boring, reliable scheduler in existence does exactly one job.

**2 · Fetch mail over IMAP.**
`reader.py` connects to the mailbox over IMAP and pulls messages from the relevant window, normalising threads into clean text the model can read. The connection is read-only — nothing is marked, moved or mutated.

**3 · Filter to the local window and de-duplicate.**
The orchestrator scopes mail to the correct window in the owner's timezone and checks each message against local JSON state, so nothing already processed is sent downstream twice.

**4 · Hand a batch to the model.**
A batch of messages goes to the model at temperature 0 in a single call. It returns structured candidates — classification, transaction type, dates, amounts — not prose. Extraction, not improvisation.

**5 · Read and write JSON state.**
Each candidate is reconciled against the local state files. New, confident items are marked for action; anything seen before is dropped. This is what makes a re-run harmless.

**6 · Write events to the calendar.**
Confirmed commitments are created through an OAuth2 connection — the translation step, finally owned by the machine.

**7 · Compose and send the digest.**
A single formatted summary goes out over SMTP: what was added to the calendar, what was spent, which bills are due, and what is waiting on a human decision.

**8 · Delivered — then back to sleep.**
The digest lands in my inbox before I sit down. The agent exits. Nothing runs again until the next scheduled tick of the clock.

---

## The product · real output

Everything above is plumbing. **This is the only surface a human touches** — one email, in the inbox before the day starts.

> The screenshots below are produced by the production renderer driven by a fixture. Every sender, merchant, amount and card fragment in them is invented.

<div align="center">
  <img src="assets/digest-actions.png" alt="Digest header with a five-stat strip, followed by the action-required card grid" width="700">
</div>

**Header and action required.** A five-stat strip — actions, responded, bills, transactions, spend — then the items needing a human decision, each with a plain-language briefing and a one-line action: revoke an app password, confirm a meeting slot, review a mandate before its first debit.

<div align="center">
  <img src="assets/digest-money.png" alt="Money spent section with multi-currency rows, a seven-day trend chart, and declined transactions" width="700">
</div>

**Upcoming bills and calendar.** Detected due dates — a statement, an inferred first charge on a new mandate, a maturing deposit, a compliance deadline — each already written to the calendar and colour-coded by what kind of obligation it is.

**Money spent.** Every debit, with a seven-day trend. Foreign spend is shown in its own currency and converted at the live rate, then rolled into a single local-currency equivalent. Declined charges are listed separately and never counted as spend — money that did not move should not inflate a total, and a failed card is itself the thing worth seeing.

---

## 04 · The decisions that earned their place

A system is the sum of its trade-offs. These are the choices I would defend in a design review — and why each one beat the obvious alternative.

**A small, fast model at temperature 0.**
*Why not a larger, hotter model?* This stage extracts facts from text — dates, names, amounts. That is a deterministic task, so creativity is a liability. Temperature 0 makes output stable and testable. Reaching for a bigger model here would buy nothing and cost more.

**Batches of ten messages.**
*Why not one at a time, or all at once?* One call per email is slow and chatty; the whole inbox at once risks context bloat and weaker attention per message. Batching amortises latency while keeping each message in clear view. Ten was fifteen until the body window quadrupled — the batch shrank to hold per-call cost flat.

**JSON state files, not a database.**
*Why flat files?* For a single-user agent, a couple of small JSON files are exactly the right amount of machinery — zero servers to run, trivial to back up and inspect, and they deliver idempotency almost for free. A database, embedded or cloud, would add operational surface for no benefit at this scale.

**A daily digest, not live alerts.**
*Why not notify in real time?* Real-time pings recreate the exact interruption problem the agent exists to remove. One calm summary, delivered when I start my day, respects attention. The product surface *is* the digest — so it is designed to be read in thirty seconds.

**A plain VPS and cron, not serverless.**
*Why own the box?* Cron on a small Ubuntu VPS is predictable, debuggable and cheap. I can read logs and reason about exactly what ran and when. For a personal agent that values reliability over elastic scale, boring infrastructure is a feature.

> **The through-line.** Every decision pushes intelligence to the edges and keeps the spine deterministic. The model is allowed to be clever exactly once — when it reads language — and the rest of the system is built to be predictable, inspectable and safe to re-run.

The full argument, with what each choice cost, is in [`DESIGN_DECISIONS.md`](DESIGN_DECISIONS.md).

---

## 05 · From personal to enterprise

Although built as a personal tool, the architecture generalises along two axes. The inbox source, the runtime model, and the delivery channel are all interchangeable behind the orchestrator.

| | |
|---|---|
| **Personal deployment** | Serves a single executive's inbox and calendar. Runs unattended on a low-cost VPS. Delivers a daily digest summarising what requires action, what was spent, which bills are due, and which transactions were declined. |
| **Small-team extension** | The same pipeline extends to small teams without structural change. Multiple inboxes can be unified behind one digest. Shared calendar writes keep the whole team aligned on payment and maturity dates. |
| **Enterprise deployment** | A privately hosted runtime model satisfies data-residency and compliance requirements while reusing the entire surrounding pipeline. Role-based access control and auditable calendar-write logs are natural extensions. |

The recurring intelligence cost is held near zero by design while the assistant absorbs a repetitive, error-prone task. The deterministic guardrails are precisely the properties an organisation would demand before trusting automation with financial dates.

---

## 06 · What reliability looks like — and what's next

| | | |
|:---:|:---:|:---:|
| **1×/day** | **~$/mo** | **Safe** |
| unattended runs, zero clicks | total run cost — a few dollars | re-runs never duplicate |

The point of Bal Mukund is not a benchmark; it is a change in default. The translation from *"buried in an email"* to *"on my calendar"* now happens without me, and the only thing competing for my attention each morning is a single digest I chose to receive.

When a run fails partway — a network blip, an auth hiccup — the agent stops cleanly and the next run reconciles state and catches up. Nothing silently breaks; nothing silently duplicates.

Measured coverage, the before-and-after on each fix, and an explicit list of what is *not* measured are in [`RESULTS.md`](RESULTS.md).

### What I'd measure next

- **Extraction quality** — precision and recall of detected events against a hand-labelled sample of real mail.
- **Time-to-calendar** — how quickly a commitment in an email becomes a reliable calendar nudge.
- **Missed-commitment rate** — the metric that actually matters: how often something important slips through.

### Lessons worth keeping

- **Keep the model swappable.** Treat it as a replaceable part, never the foundation.
- **Make the boring parts deterministic.** Reliability is built from guarantees, not cleverness.
- **Design for unattended failure.** An agent no one is watching must fail loudly and recover quietly.
- **The digest is the product.** The surface a human touches deserves more design care than the plumbing behind it.
- **Measure the thing everyone assumed.** Three separate production failures each had an obvious, plausible, wrong explanation available immediately. Each was settled by one cheap measurement nobody had bothered to take — see [`ENGINEERING_LOG.md`](ENGINEERING_LOG.md).

### Roadmap

Confidence scoring with a lightweight human-in-the-loop for low-certainty events; multi-account support; and natural-language rules ("never schedule before 9 AM"). The longer arc is to generalise the pattern — an inbox-to-action agent that a non-technical professional can stand up in an afternoon, offered as a managed service rather than a script.

---

## 07 · About the author

**Rajeev Koul** — AI Transformation Advisor

Rajeev Koul is an AI Transformation Advisor and program leader with 20+ years of experience delivering complex business and technology transformations across large organisations.

A PMP, Certified ScrumMaster and Six Sigma professional, he combines enterprise-scale delivery expertise with applied AI to build intelligent systems, autonomous agents, and workflow automations that drive measurable business outcomes.

His work also extends into evidence-based health and performance research, spanning cardiology, sports medicine, athlete performance, nutrition, metabolic health and longevity. By integrating clinical evidence, wearable analytics and AI-driven insights, he develops practical solutions that support better decisions in both business and human performance.

Bal Mukund is one of several production-grade AI systems he has built, combining applied AI, structured knowledge and automation to turn information into actionable intelligence.

> **The most useful AI in my life isn't the one I talk to. It's the one that quietly did the work before I asked.**

---

This paper is written to be copied. The architecture is intentionally modest: a small server, a scheduler, a swappable model, local JSON state, and a couple of integrations. The hard part was never the technology — it was deciding what the assistant should be allowed to do without asking, and building the guarantees that make that trust reasonable.

If you take one idea from it, take this: **build the agent you can forget about.**

### Reproduce or collaborate

If you are building autonomous, unattended agents — or want this pattern adapted for your team's inbox-to-action workflows — I'm glad to compare notes. The whole system is in this repository under an MIT licence: [`rajeevkoulmaverick/bal-mukund`](https://github.com/rajeevkoulmaverick/bal-mukund).
