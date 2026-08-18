"""Bal Mukund — email classifier using Google Gemini 2.5 Flash.

Acts as the owner's executive assistant:
- Critical emails → human_summary of what it means + action_required (one line)
- CC emails → transaction_type + human_summary + extracted fields
- Noise → dropped silently

transaction_type values (cc emails only):
  "spend"            — money successfully debited from card (any currency)
  "declined"         — transaction was declined / failed (no money moved)
  "statement_due"    — monthly statement generated, total due shown
  "payment_received" — credit card bill payment received
  "balance_update"   — savings/current account balance notification (not a card transaction)

Multi-currency: amount_raw always set (e.g. "USD 42.00"), amount_inr null for non-INR,
  amount_currency is ISO code ("INR", "USD", "EUR", etc.)

Financial state-change emails (AutoPay activated, card blocked, mandate rejected, etc.)
  are classified as CRITICAL (not cc) — they get human_summary + action_required.
"""
from __future__ import annotations

import json
import logging
import os
import re


def _strip_html(h: str) -> str:
    """Remove HTML tags and collapse whitespace."""
    text = re.sub(r'<[^>]+>', ' ', h or '')
    text = re.sub(r'&nbsp;', ' ', text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip()

log = logging.getLogger("balmukund.filter")

GEMINI_MODEL = "gemini-2.5-flash"
BATCH_SIZE = 10  # emails per API call (lowered from 15 when body window grew 3k→12k)

# ── Owner identity ────────────────────────────────────────────────────────────
# The assistant briefs one person. Their name is woven into the model prompt so
# the summaries read as a briefing rather than a description, and their own
# address is suppressed so the digest cannot re-ingest itself.
OWNER_NAME = os.environ.get("OWNER_NAME", "the owner")
OWNER_EMAIL = (os.environ.get("OWNER_EMAIL") or "").lower()

# Self-emails: always drop. The digest is delivered to the owner's mailbox, and
# if that mailbox forwards back into the source inbox the bot would classify its
# own output on the next run.
SELF_NOISE = tuple(x for x in (OWNER_EMAIL, "bal mukund", "inbox digest", "balmukund") if x)

# ── Security alerts: hardcoded — always top-priority, no LLM needed ─────────
SECURITY_SENDER_DOMAINS = (
    "yahoo.com",
    "account.google.com",
    "security-noreply@",
    "security@",
    "account-security@",
)

SECURITY_KEYWORDS = (
    "app password was used",
    "app password was generated",
    "app password",
    "sign in to your account",
    "new sign-in",
    "account security",
    "password was changed",
    "password changed",
    "unauthorized",
    "security alert",
    "suspicious activity",
    "verify your account",
    "confirm your identity",
)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _is_self(from_email: str, subject: str) -> bool:
    lower_from = (from_email or "").lower()
    lower_subj = (subject or "").lower()
    return any(s in lower_from or s in lower_subj for s in SELF_NOISE)


def _is_security_critical(from_email: str, subject: str, body: str) -> bool:
    lower_from = (from_email or "").lower()
    haystack = f"{subject} {body[:500]}".lower()
    from_ok = any(d in lower_from for d in SECURITY_SENDER_DOMAINS)
    kw_ok = any(kw in haystack for kw in SECURITY_KEYWORDS)
    return from_ok and kw_ok


def first_name_from(name: str, email_addr: str) -> str:
    n = (name or "").strip()
    if n and not n.isupper() and len(n) > 1:
        token = re.split(r"\s+", n)[0]
        token = re.sub(r"[^\w'\-]", "", token)
        if token and len(token) > 1:
            return token.title()
    if email_addr:
        local = email_addr.split("@")[0]
        local = re.split(r"[._\-+]", local)[0]
        if local and len(local) > 1:
            return local.title()
    return "there"


# ── Deterministic sender overrides ───────────────────────────────────────────
# A small number of senders never put the amount or the due date anywhere the
# model can read them. Two illustrative examples of the shape this takes
# against: one card issuer ships the statement as a password-protected PDF, so
# the body carries no figure at all; one billing portal buries the amount past
# any sane body window and states the due date only as house convention.
#
# For those, guessing is worse than knowing. The billing cycle is a fact about
# the sender, so it belongs in deterministic Python rather than in the prompt —
# the model cannot do date arithmetic on a cycle it has never been shown.
#
# Add your own senders to KNOWN_SENDER_CYCLES. Each entry declares how to match
# the sender and how to derive the due date from the email's own date.
_MONTH_ABBR = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
               "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
_INR_AMT_RE = re.compile(r"\u20b9\s*([\d,]+(?:\.\d{1,2})?)")


def _nth_of_next_month(d, day: int) -> str | None:
    """Statement generated this month -> payment due on `day` of the NEXT month."""
    if not d:
        return None
    y, mn = d.year, d.month
    if mn == 12:
        y, mn = y + 1, 1
    else:
        mn += 1
    return f"{y:04d}-{mn:02d}-{day:02d}"


def _nth_of_active_month(d, day: int) -> str | None:
    """Payable by `day` of the current month; roll forward if that day has passed."""
    if not d:
        return None
    import datetime as _dtm
    y, mn = d.year, d.month
    try:
        if d.date() > _dtm.date(y, mn, day):
            if mn == 12:
                y, mn = y + 1, 1
            else:
                mn += 1
    except Exception:
        pass
    return f"{y:04d}-{mn:02d}-{day:02d}"


def _largest_inr(body: str) -> float | None:
    vals = []
    for s in _INR_AMT_RE.findall(body or ""):
        try:
            vals.append(float(s.replace(",", "")))
        except Exception:
            pass
    return max(vals) if vals else None


def _fmt_due(due: str) -> str:
    return f"{int(due[8:10])} {_MONTH_ABBR[int(due[5:7]) - 1]} {due[:4]}"


# EXAMPLE ENTRIES — replace these with senders from your own mail.
#
#   match         substring tested against the lowercased From address
#   subject_all   optional: every substring must appear in the lowercased subject
#   kind          "statement_due" (a card statement) or "critical" (a bill you owe)
#   due           ("next_month", day) or ("this_month", day)
#   label         what to call it in the digest and on the calendar
#   amount        "body" reads the largest currency figure out of the body;
#                 None means the amount genuinely is not available in text
KNOWN_SENDER_CYCLES = [
    {
        "match": "estatements.cards@example-bank",
        "subject_all": ("statement",),
        "kind": "statement_due",
        "due": ("next_month", 3),
        "label": "Example Bank Credit Card",
        "bank": "Example Bank",
        "amount": None,
        "note": "Amount ships only inside a password-protected PDF.",
    },
    {
        "match": "billing@example-residences",
        "subject_all": ("dues", "reminder"),
        "kind": "critical",
        "due": ("this_month", 20),
        "label": "Maintenance dues",
        "bank": "",
        "amount": "body",
        "note": "Amount sits past any reasonable body window.",
    },
]


def _override_known_senders(m: dict, result: dict) -> None:
    """Mutate `result` in place for senders with a fixed, known billing cycle."""
    fe = (m.get("from_email") or "").lower()
    subj = (m.get("subject") or "").lower()
    edate = m.get("date")

    for rule in KNOWN_SENDER_CYCLES:
        if rule["match"] not in fe:
            continue
        if not all(s in subj for s in rule.get("subject_all", ())):
            continue

        mode, day = rule["due"]
        due = (_nth_of_next_month(edate, day) if mode == "next_month"
               else _nth_of_active_month(edate, day))
        if not due:
            return

        amt = _largest_inr(m.get("body_text") or "") if rule["amount"] == "body" else None

        if rule["kind"] == "statement_due":
            # A CREDIT-CARD statement is never demoted to an FYI account update,
            # even when the figure is unreadable. Only savings/current-account
            # statements are informational.
            result["category"] = "cc"
            result["transaction_type"] = "statement_due"
            result["bank"] = rule["bank"]
            result["card_last4"] = str(result.get("card_last4") or "----")
            result["due_date"] = due
            result["amount_inr"] = amt
            result["human_summary"] = (
                f"{rule['label']} statement is out - pay by {_fmt_due(due)}."
                + ("" if amt else f" {rule['note']}")
            )
        else:
            result["category"] = "critical"
            if amt:
                result["amount_raw"] = f"INR {amt:.2f}"
                result["amount_currency"] = "INR"
                result["human_summary"] = (
                    f"{rule['label']} of INR {amt:,.2f} - payable by {_fmt_due(due)}."
                )

        result["calendar_event"] = {
            "event_type": "payment",
            "title": f"{rule['label']} - due",
            "due_date": due,
            "amount": amt,
        }
        return


# ── LLM classification ────────────────────────────────────────────────────────

def _llm_classify_batch(emails: list[dict]) -> list[dict]:
    """Send a batch of emails to Gemini. Returns list of result dicts."""
    if not emails:
        return []

    try:
        from google import genai
    except ImportError:
        log.error("google-genai not installed — run: pip install google-genai")
        return [{"id": i, "category": "noise"} for i in range(len(emails))]

    api_key = os.environ.get("GOOGLE_GEMINI_API_KEY", "")
    if not api_key:
        log.error("GOOGLE_GEMINI_API_KEY not set in .env")
        return [{"id": i, "category": "noise"} for i in range(len(emails))]

    client = genai.Client(api_key=api_key)

    items = []
    for i, m in enumerate(emails):
        # Pass the email's own sent date so the LLM can resolve RELATIVE due
        # dates ("due today", "last day to pay") instead of inventing one.
        _dt = m.get("date")
        try:
            email_date = _dt.strftime("%Y-%m-%d") if _dt else ""
        except Exception:
            email_date = ""
        items.append({
            "id": i,
            "email_date": email_date,
            "from_name": (m.get("from_name") or "")[:80],
            "from_email": (m.get("from_email") or "")[:80],
            "subject": (m.get("subject") or "")[:150],
            # Body window raised 3000→12000: modern HTML billing emails
            # bury the real amount + due date past char 3000 behind preheader/CSS
            # boilerplate, so Gemini never saw them. 12000 covers ₹ at char ~8100.
            "body": (m.get("body_text") or _strip_html(m.get("body_html") or ""))[:12000],
        })

    prompt = (
        "You are Bal Mukund, the executive assistant briefing {OWNER} on their inbox. "
        "{OWNER} is a senior professional. Read each email, understand its real intent, "
        "and return ONLY a valid JSON array. No explanation, no markdown fences, just the raw JSON array.\n\n"

        "CATEGORIES:\n"
        "- \"critical\": Email requires {OWNER} to personally act — reply to a human, attend a meeting "
        "or interview, update bank nominee/KYC/mandate/ECS, approve something, sign a contract, "
        "respond to a job offer, pay an overdue invoice, answer a complaint or legal notice. "
        "ALSO: any security alert (app password generated, new device sign-in, suspicious activity) — "
        "these are always critical regardless of sender. "
        "ALSO: any email where a financial instrument, mandate, subscription, card, account, UPI ID, "
        "or service changes state — this includes activation, deactivation, suspension, blocking, "
        "cancellation, registration, failure, rejection, or any mutation of an active standing instruction "
        "or recurring payment. Examples that are ALWAYS critical: 'AutoPay ACTIVATED', 'ECS mandate "
        "registered', 'Standing instruction disabled', 'UPI deregistered', 'Card blocked', "
        "'Subscription cancelled', '2FA disabled', 'Mandate rejected by bank'. "
        "Trust natural language — the subject alone is often sufficient. "
        "ALSO: any data-loss / data-deletion / unusual-activity alert from a cloud storage or "
        "file service (OneDrive, Google Drive, Dropbox, iCloud) — e.g. 'files were deleted', "
        "'we deleted files', 'unusual deletion activity', 'items removed from your account' — "
        "these are ALWAYS critical (potential data loss), never noise. "
        "ALSO: any UPCOMING scheduled debit reminder — AutoPay/standing-instruction/ECS/EMI/SIP "
        "that says money WILL be debited on a future date (e.g. 'your AutoPay of INR X is due on DATE', "
        "'EMI of INR X will be debited on DATE') — classify as critical AND return a calendar_event "
        "(event_type 'payment') for that debit date. Do NOT treat these reminders as noise.\n"
        "DO NOT put these in cc; they go in critical.\n"
        "- \"cc\": Email from a bank or card issuer about a card transaction, monthly statement, "
        "or account/balance notification — but ONLY routine transactional notifications "
        "(spend alerts, declined alerts, statements, payments received, balance updates). "
        "If the email also signals a state change (mandate activated, card blocked, etc.), "
        "classify as critical, not cc.\n"
        "- \"noise\": Everything else — newsletters, LinkedIn/Naukri job alerts, order/shipping updates, "
        "marketing, OTPs alone, automated digests, Google Calendar notifications, promotional offers, "
        "Strava, e-commerce, travel booking confirmations, social media notifications "
        "(EXCEPT: social media group admin emails requiring approval — e.g. 'X's post needs approval', "
        "'pending post in group', 'member request needs approval' — these are CRITICAL not noise). "
        "ALSO EXCEPT: Any invoice, receipt, billing notification, payment confirmation, or subscription "
        "renewal from ANY SaaS, API, or cloud service — Anthropic, OpenAI, OpenRouter, AWS, GCP, Azure, "
        "Vercel, Railway, Supabase, DigitalOcean, Notion, Adobe, Zoom, Slack, GitHub, Cloudflare, "
        "or ANY similar tech/API provider — these are ALWAYS critical, never noise.\n\n"

        "--- CRITICAL emails — return these fields:\n"
        "  human_summary: 1-2 sentences as an EA verbal briefing. Tell {OWNER} what this email "
        "actually is and why it needs attention. Be direct and specific — mention the bank name, "
        "account details, deadline if visible. Example: 'HDFC Bank needs you to add a locker nominee "
        "for customer ID XX4417 — this is a compliance requirement, not marketing.' Or: 'The provider sent "
        "two security alerts — an app password was generated on 25 May. If you did not do this, "
        "your account may be compromised and you should revoke it immediately.'\n"
        "  action_required: One crisp action line. Example: 'Log in to HDFC NetBanking → Locker "
        "Services → Add Nominee.' Or: 'Go to your account's security settings → App Passwords and revoke "
        "any unrecognised entries.'\n"
        "  rule_label: 2-4 word kebab-case phrase (e.g. 'locker-nominee-pending', "
        "'security-app-password', 'interview-invite', 'invoice-overdue')\n"
        "  amount_raw: For financial critical emails only (invoices, receipts, SaaS/API billing, "
        "subscription renewals, AutoPay activations): the exact amount string from the email, "
        "e.g. 'USD 20.00', 'INR 2860', 'GBP 9.99'. null for non-financial critical emails "
        "(security alerts, HR/interview, compliance, etc.).\n"
        "  amount_currency: For financial critical emails only: 3-letter ISO currency code "
        "('INR', 'USD', 'EUR', 'GBP', etc.). null for non-financial critical emails.\n\n"

        "--- CC emails — return these fields:\n"
        "  transaction_type: EXACTLY one of:\n"
        "    'spend'            — money successfully debited from a credit/debit card "
        "(subject/body contains 'spent', 'debited', 'transaction of INR/USD/EUR X on card')\n"
        "    'declined'         — transaction was declined or failed "
        "(subject/body contains 'declined', 'failed', 'unsuccessful', 'could not be processed')\n"
        "    'statement_due'    — credit-card monthly statement that actually states BOTH a total "
        "amount due AND a payment due date. A bare 'your statement / eStatement is now available / "
        "ready to view' NOTICE with no amount and no due date is NOT statement_due → use balance_update.\n"
        "    'payment_received' — {OWNER} paid his credit card bill; payment was received/credited\n"
        "    'balance_update'   — savings or current account notification: balance alerts, "
        "'Account update', 'View your account', OR a SAVINGS/CURRENT ACCOUNT statement / e-statement "
        "(monthly account statement that is NOT a credit-card bill), OR a credit-card 'statement / "
        "eStatement is now available / ready to view' NOTICE that does NOT contain a total amount due "
        "AND a payment due date — these are informational, NOT a card transaction and NOT a payment due. "
        "(A CREDIT-CARD statement that DOES state a total amount due + due date is 'statement_due'.)\n"
        "  human_summary: 1 sentence EA summary. Be specific with amounts, currency, and card numbers. "
        "For non-INR amounts always include the currency symbol. Examples:\n"
        "    spend INR: '₹2,499 spent on Axis card ····4021.'\n"
        "    spend USD: 'USD 42.00 spent on Axis card ····4021 (Northwind Cloud).'\n"
        "    declined: 'A ₹2,499 charge on Axis ····4021 was declined — no money moved.'\n"
        "    statement_due: 'Axis card ····4021 statement generated — ₹1,850 total due, pay by 10 Jun.'\n"
        "    payment_received: 'Credit card payment of ₹4,200 received on Axis ····4021.'\n"
        "    balance_update: 'Example Bank account balance update — ₹1,00,000 in your account (not a card charge).'\n"
        "  amount_raw: string — the exact amount as written in the email e.g. 'INR 2860', 'USD 42.00', "
        "'EUR 49.00'. Copy verbatim. null only if truly no amount mentioned.\n"
        "  amount_inr: float — the INR amount ONLY if the currency is INR or Rs or ₹. "
        "If the currency is USD, EUR, GBP, or any non-INR currency, set amount_inr to null. "
        "NEVER convert foreign currency to INR — leave amount_inr null and put the raw value in amount_raw.\n"
        "  amount_currency: string — the 3-letter ISO currency code: 'INR', 'USD', 'EUR', 'GBP', etc. "
        "Default 'INR' if no currency symbol is visible. null for balance_update and payment_received.\n"
        "  card_last4: 4-digit string or '----'\n"
        "  bank: bank name string\n"
        "  merchant: merchant name for spend type, null for all others\n"
        "  due_date: 'YYYY-MM-DD' string — REQUIRED for statement_due. "
        "Search the ENTIRE body carefully. Banks put this in HTML tables: the column header is "
        "'Payment Due Date' (sometimes with '(DD-MM-YYYY)' suffix) and the actual date is in "
        "the row below it — look for a standalone date in DD/MM/YYYY or DD-MM-YYYY format near "
        "that header. Also check phrases like 'pay by', 'due on', 'due date'. "
        "Convert DD/MM/YYYY to YYYY-MM-DD (e.g. '14/06/2026' → '2026-06-14'). "
        "Convert '14 Jun 2026' or '14-Jun-2026' to '2026-06-14'. "
        "CRITICAL RULE: If you mention the due date in human_summary (e.g. 'pay by 14 Jun'), "
        "you MUST return that exact date in due_date as 'YYYY-MM-DD'. "
        "Never return null for due_date on a statement_due email if you can identify any date. "
        "null for all other transaction types.\n\n"

        "--- NOISE emails — return all category-specific fields as null.\n\n"

        "--- CALENDAR EVENT (return for ALL categories — critical, cc, AND noise) ---\n"
        "calendar_event: Think like an experienced Indian banking/finance professional. "
        "Return a JSON object ONLY for genuinely actionable future events. Return null otherwise.\n\n"
        "#1 LITMUS TEST — APPLY BEFORE ANYTHING ELSE: Is {OWNER} ALREADY obligated to pay or act on this "
        "(a bill he owes, a subscription he already pays, a statement on his own card/account, a loan EMI, "
        "an EMI/SIP he set up, a tax/compliance deadline that legally applies to him), OR is someone trying "
        "to SELL him something / get him to sign up? "
        "If it is a sales pitch, offer, promotion, discount, price-increase notice, 'early access', "
        "'limited time', 'last chance', course/program/webinar/certification/membership enrolment, event "
        "registration, or ANY unsolicited commercial invitation — return calendar_event = null, "
        "NO MATTER how urgent the wording is and EVEN IF it contains a price and a date or the words "
        "'deadline' / 'expires' / 'registration'. A countdown in a marketing email is NOT a financial "
        "obligation. Examples that MUST be null: 'Time's running out: ₹6,999/year for an online course subscription', "
        "'Course subscription price increase', 'Certification programme — register by', 'Last chance to "
        "enrol', 'Webinar seats filling fast', 'Upgrade now and save'. Only create an event when {OWNER} "
        "already holds the obligation.\n\n"
        "NEVER create calendar_event for:\n"
        "  • Google Calendar notifications / 'Daily Agenda' / event reminders (sender contains "
        "calendar-notification@google.com, or subject has 'Daily Agenda' / 'Agenda' / 'Reminder:') — "
        "these LIST your already-existing calendar events; re-creating them causes an infinite duplicate loop\n"
        "  • ANY unsolicited offer / discount / promotion / price-increase / enrolment / registration / "
        "webinar / course / membership pitch — even with a price, a date, or the word 'deadline' (see litmus above)\n"
        "  • Subscription/service CANCELLATION, DEACTIVATED, REVOKED — no future charge exists\n"
        "  • Payment RECEIVED / credited / success / refund — already completed\n"
        "  • AutoPay/mandate DEACTIVATED, cancelled, or revoked\n"
        "  • Account balance low alerts — informational only\n"
        "  • OTP, verification, welcome, onboarding emails\n"
        "  • Promotional, cashback, offer, marketing emails\n"
        "  • Loan DISBURSEMENT (money received, not owed)\n"
        "  • Portfolio updates, MF NAV alerts, stock notifications\n"
        "  • General account statements with no upcoming payment due\n"
        "  • 'Your service has been cancelled/deactivated' — even if they mention a date\n"
        "  • Payment FAILED / unsuccessful / could not be processed — even if a retry/restore date is mentioned\n"
        "  • Subscription PAUSED / suspended / access revoked due to payment failure\n"
        "  • FD / RD / TD maturity notifications — money COMING IN, not owed; user will act via bank app\n"
        "  • Job application / recruitment / shortlisting / interview invitation emails — no financial deadline\n"
        "  • Service DOWNTIME / scheduled MAINTENANCE / outage / 'system unavailable' notices "
        "(e.g. 'HDFC NetBanking will be down', 'planned maintenance window') — informational, NOT a payment\n"
        "  • Society / RWA / apartment / community ADVISORIES & notices (e.g. 'move your car from parking', "
        "'water supply notice', 'AGM announcement') — these are NOT bills or payments, return null\n"
        "  • General informational reminders where no specific amount is owed by {OWNER} to the sender\n\n"
        "event_type='payment' — money OUT, create event:\n"
        "  • Credit card statement due (any bank/card) — create EXACTLY ONE event per statement, "
        "using the TOTAL amount due (the full outstanding amount). NEVER use the minimum amount due, "
        "and NEVER create separate events for 'minimum due', 'total due', and 'statement generated' — "
        "they are the same statement and must produce ONE event with the total due on the payment due date\n"
        "  • Loan EMI / home / personal / car loan instalment\n"
        "  • Mobile / internet / broadband bills (Airtel, Jio, Vi, ACT, BSNL, etc.)\n"
        "  • Cloud / API invoices (AWS, GCP, Azure, Anthropic, OpenAI, DigitalOcean, etc.)\n"
        "  • SaaS / streaming subscriptions due (Netflix, Spotify, Adobe, Notion, Zoom, etc.)\n"
        "  • Utility bills (electricity, gas, water, LPG, maintenance)\n"
        "  • Insurance premium renewal (health, term, vehicle, property)\n"
        "  • Rent, SIP, PPF/NPS/SSY contribution\n"
        "  • AutoPay ACTIVATED / mandate REGISTERED — infer next charge date (see rule below)\n\n"
        "SPECIAL BANKING EVENTS — use a different event_type:\n"
        "  Bond / NCD / ELSS lock-in expiry → event_type='maturity'\n"
        "  Loan closure / NOC collection → event_type='action', due=7 days from email date\n"
        "  Standing instruction FAILED → event_type='action', due=3 days from email date\n"
        "  Insurance claim pending / document submission → event_type='action', due=7 days\n"
        "  KYC / compliance deadline → event_type='deadline'\n"
        "  ITR / tax filing deadline (no payment) → event_type='deadline'\n"
        "  (NOTE: do NOT create a 'deadline' for marketing offer/discount/enrolment expiry — that is a "
        "sales pitch, see the litmus test above and return null)\n\n"
        "AUTOPAY INFERENCE RULE — only for ACTIVATED/REGISTERED mandates (not cancelled):\n"
        "  monthly → email_date + 30 days | annual → email_date + 365 days | weekly → +7 days\n"
        "  Set title to include 'Estimated First Charge'. Example: email sent May 21, Anthropic "
        "USD 20.00 monthly → due_date='2026-06-21', title='Northwind Cloud AutoPay Estimated First Charge'.\n\n"
        "Fields inside calendar_event:\n"
        "  event_type: 'payment' | 'maturity' | 'action' | 'deadline'\n"
        "  title: 5-10 word specific title. Include provider name + identifier if visible.\n"
        "    Examples: 'Axis 4021 Credit Card Due', 'HDFC FD xx7788 Matures Reinvest or Withdraw',\n"
        "    'Airtel Mobile Bill Due', 'AWS Invoice Due', 'Northwind Cloud AutoPay Estimated First Charge'\n"
        "  due_date: 'YYYY-MM-DD' — MANDATORY. Convert any format to ISO. "
        "CRITICAL: if you mention a date in human_summary, it MUST match due_date here.\n"
        "  RELATIVE DATES: if the email gives the due date only in relative words — "
        "'due today', 'pay today', 'last day to pay', 'due now', 'expires today' — set "
        "due_date to the email's own date (the email_date field). 'due tomorrow' / "
        "'last day is tomorrow' → email_date + 1 day. 'in N days' → email_date + N days. "
        "NEVER invent or guess a calendar date that is not derivable from the email. "
        "If you cannot determine a real date, return calendar_event as null (do NOT make one up).\n"
        "  RANGE CHECK: due_date must be a real upcoming date within ~12 months of email_date. "
        "If your computed date is in the distant past or far future, you mis-read it — return null.\n"
        "  amount: float INR amount or null\n\n"

        "EMAILS:\n"
        + json.dumps(items, ensure_ascii=False)
        + "\n\nReturn a JSON array with one object per email:\n"
        "[{\"id\":0,\"category\":\"critical|cc|noise\","
        "\"human_summary\":null,\"action_required\":null,\"rule_label\":null,"
        "\"transaction_type\":null,\"bank\":null,"
        "\"amount_raw\":null,\"amount_inr\":null,\"amount_currency\":null,"
        "\"card_last4\":null,\"merchant\":null,\"due_date\":null,"
        "\"calendar_event\":{\"event_type\":\"payment\",\"title\":null,"
        "\"due_date\":null,\"amount\":null}},...]"
    ).replace("{OWNER}", OWNER_NAME)

    try:
        response = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt,
            config={"temperature": 0.0},
        )
        text = response.text.strip()
        # Strip markdown fences if Gemini wraps output
        if text.startswith("```"):
            text = re.sub(r"^```[a-z]*\n?", "", text)
            text = re.sub(r"\n?```$", "", text.rstrip())
        start = text.find("[")
        end = text.rfind("]") + 1
        if start >= 0 and end > start:
            results = json.loads(text[start:end])
            usage = getattr(response, "usage_metadata", None)
            in_tok = getattr(usage, "prompt_token_count", "?") if usage else "?"
            out_tok = getattr(usage, "candidates_token_count", "?") if usage else "?"
            log.info(
                "Gemini batch | emails=%d in_tokens=%s out_tokens=%s",
                len(emails), in_tok, out_tok,
            )
            return results
        log.error("Gemini response missing JSON array: %.300s", text)
    except json.JSONDecodeError as e:
        log.error("Gemini JSON parse error: %s", e)
    except Exception as e:
        log.error("Gemini API error: %s", e)

    return [{"id": i, "category": "noise"} for i in range(len(emails))]


def _classify_all_with_llm(emails: list[dict]) -> list[dict]:
    """Classify all emails using Gemini, in batches."""
    results: list[dict] = []
    for start in range(0, len(emails), BATCH_SIZE):
        batch = emails[start:start + BATCH_SIZE]
        batch_results = _llm_classify_batch(batch)
        id_map = {r.get("id", idx): r for idx, r in enumerate(batch_results)}
        for j in range(len(batch)):
            results.append(id_map.get(j, {"id": j, "category": "noise"}))
    return results


# ── Main classify function (interface unchanged for main.py) ──────────────────

def classify(inbox: list[dict], sent: list[dict]) -> dict:
    """Classify inbox into buckets. Returns dict compatible with main.py."""

    # Build replied-to index from sent messages
    replied_to: dict[str, dict] = {}
    for sm in sent:
        in_reply = sm.get("in_reply_to") or ""
        refs = sm.get("references") or []
        targets = {in_reply.strip()} | {r.strip() for r in refs if r.strip()}
        for t in targets:
            if t and t not in replied_to:
                replied_to[t] = sm

    security_critical: list[dict] = []
    responded: list[dict] = []
    to_llm: list[dict] = []

    for m in inbox:
        from_email = m.get("from_email", "")
        subject = m.get("subject", "")
        body = m.get("body_text") or ""
        msg_id = m.get("message_id", "")

        # 1. Self-emails (own digest auto-forwarded back from Gmail)
        if _is_self(from_email, subject):
            continue

        # 2. Security alerts — hardcoded, no LLM cost
        if _is_security_critical(from_email, subject, body):
            security_critical.append({
                "msg": m,
                "human_summary": (
                    "Security alert from the mail provider — an app password or new sign-in event was detected. "
                    "If you did not initiate this, your account may be compromised."
                ),
                "action_required": (
                    "Go to your account's security settings → App Passwords and revoke any unrecognised entries. "
                    "Also review recent sign-in activity."
                ),
                "rule_label": "security-alert",
            })
            continue

        # 3. Already replied
        if msg_id and msg_id in replied_to:
            responded.append({"msg": m, "sent_at": replied_to[msg_id].get("date")})
            continue

        # 4. Everything else → LLM
        to_llm.append(m)

    critical: list[dict] = []
    cc_candidates: list[dict] = []
    noise: list[dict] = []

    if to_llm:
        llm_results = _classify_all_with_llm(to_llm)
        for j, result in enumerate(llm_results):
            m = to_llm[j]
            # Apply {OWNER}'s locked billing-cycle rules for known senders before routing
            _override_known_senders(m, result)
            category = (result.get("category") or "noise").strip().lower()

            # Embed calendar_event for ALL categories so main.py can pick it up
            # regardless of whether the email is critical, cc, or noise.
            cal_ev = result.get("calendar_event")
            if cal_ev and isinstance(cal_ev, dict) and cal_ev.get("due_date"):
                m["_llm_calendar_event"] = cal_ev

            # Embed amount fields for ALL categories — needed for FX conversion
            # in _cal_from_llm() (e.g. Anthropic USD receipts are critical, not cc).
            m["_llm_amount_raw"] = result.get("amount_raw")
            m["_llm_amount_currency"] = result.get("amount_currency") or "INR"

            if category == "critical":
                critical.append({
                    "msg": m,
                    "human_summary": result.get("human_summary") or (
                        "This email needs your attention — review and act."
                    ),
                    "action_required": result.get("action_required") or "",
                    "rule_label": result.get("rule_label") or "llm-critical",
                })

            elif category == "cc":
                # Embed extracted CC fields in msg dict for cc_parser.py to read
                m["_llm_bank"] = result.get("bank")
                m["_llm_amount"] = result.get("amount_inr")
                m["_llm_amount_raw"] = result.get("amount_raw")          # e.g. "USD 42.00"
                m["_llm_amount_currency"] = result.get("amount_currency") or "INR"
                m["_llm_card_last4"] = str(result.get("card_last4") or "----")
                m["_llm_merchant"] = result.get("merchant")
                m["_llm_due_date"] = result.get("due_date")      # "YYYY-MM-DD" or None
                m["_llm_transaction_type"] = result.get("transaction_type") or "spend"
                m["_llm_human_summary"] = result.get("human_summary") or ""
                # Safety net (2026-06-18): a readable statement_due (LLM found a due
                # date) must ALWAYS reach the calendar, even if the LLM forgot to fill
                # the calendar_event field. A bare "statement available" with no due
                # date stays balance_update → FYI (message only) and never trips this.
                if (result.get("transaction_type") == "statement_due"
                        and result.get("due_date")
                        and not m.get("_llm_calendar_event")):
                    m["_llm_calendar_event"] = {
                        "event_type": "payment",
                        "title": f"{result.get('bank') or 'Card'} Credit Card — Payment Due",
                        "due_date": result.get("due_date"),
                        "amount": result.get("amount_inr"),
                    }
                cc_candidates.append(m)

            else:
                noise.append(m)

    # Dedup security alerts: providers can send 2-4 emails for the same event
    # (e.g. "app password generated" × 2 + "app password used" × 2).
    # Collapse to 1 card per unique (sender_domain, subject_prefix) pair per run.
    seen_sec_keys: set = set()
    deduped_security: list[dict] = []
    for item in security_critical:
        m = item["msg"]
        from_e = (m.get("from_email") or "").lower()
        subj   = (m.get("subject") or "").lower().strip()
        domain = from_e.split("@")[-1] if "@" in from_e else from_e
        # Use first 60 chars of subject as the type key
        key = (domain, subj[:60])
        if key not in seen_sec_keys:
            seen_sec_keys.add(key)
            deduped_security.append(item)
    log.info(
        "security_critical dedup | before=%d after=%d",
        len(security_critical), len(deduped_security),
    )
    security_critical = deduped_security

    all_critical = security_critical + critical

    return {
        "critical": all_critical[:10],
        "critical_overflow": max(0, len(all_critical) - 10),
        "responded": responded,
        "cc_candidates": cc_candidates,
        "noise": noise,
    }


# ── Kept for backward-compat used by cc_parser fallback ──────────────────────
def is_cc_alert(from_email: str) -> bool:
    lower = (from_email or "").lower()
    bank_patterns = (
        "hdfcbank", "icicibank", "axisbank", "axis.bank",
        "aexp.com", "americanexpress", "sbicard", "kotak", "@sc.com",
    )
    return any(p in lower for p in bank_patterns)
