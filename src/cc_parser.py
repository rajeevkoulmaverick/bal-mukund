"""Credit-card transaction parser for Bal Mukund.

Primary path: read LLM-extracted fields (_llm_*) embedded by filter.py.
Fallback path: per-bank regex parsers (kept for robustness).

transaction_type values (from filter.py LLM):
  "spend"            — money debited (INR counts toward spend total; non-INR shown separately)
  "declined"         — transaction failed (shown separately, excluded from total)
  "statement_due"    — monthly statement / bill due (shown in Upcoming Bills)
  "payment_received" — credit card payment received (informational)
  "balance_update"   — savings/current account balance alert (skipped entirely)

Multi-currency: amount_inr is null for non-INR spend. amount_raw holds the verbatim amount
  string (e.g. "USD 42.00"). amount_currency is the ISO code. Non-INR spend records are
  kept in the pipeline and shown in digest under a foreign-currency section.
"""
from __future__ import annotations

import html
import re
from datetime import datetime

INR = r"(?:Rs\.?|INR|₹)\s*([\d,]+(?:\.\d{1,2})?)"


def _amount(s) -> float | None:
    try:
        return float(str(s).replace(",", ""))
    except (ValueError, AttributeError, TypeError):
        return None


def _date_from_msg(msg: dict) -> datetime | None:
    return msg.get("date")


def _body(msg: dict) -> str:
    raw = msg.get("body_text") or msg.get("body_html") or ""
    return html.unescape(raw)


# ── Primary: LLM-extracted path ───────────────────────────────────────────────

def _parse_llm(msg: dict) -> dict | None:
    """Read pre-extracted fields that filter.py embedded via Gemini."""
    txn_type = (msg.get("_llm_transaction_type") or "spend").lower().strip()

    # balance_update = savings/current account balance notification — skip entirely
    if txn_type == "balance_update":
        return None

    amount = msg.get("_llm_amount")
    amt_float = _amount(amount) if amount is not None else None
    amount_raw = msg.get("_llm_amount_raw")        # e.g. "USD 42.00", "INR 2860"
    amount_currency = (msg.get("_llm_amount_currency") or "INR").upper()

    # spend/declined must have EITHER an INR amount OR a non-INR raw amount string.
    # Previously we dropped non-INR spend (amount_inr=null) — that was the USD bug.
    if txn_type in ("spend", "declined"):
        has_inr_amount = bool(amt_float)
        has_foreign_amount = bool(amount_raw) and amount_currency != "INR"
        if not has_inr_amount and not has_foreign_amount:
            return None

    return {
        "bank": msg.get("_llm_bank") or "Unknown Bank",
        "card_last4": msg.get("_llm_card_last4") or "----",
        "amount_inr": amt_float,                   # null for non-INR spend
        "amount_raw": amount_raw,                  # verbatim e.g. "USD 42.00"
        "amount_currency": amount_currency,        # ISO code e.g. "USD", "INR"
        "merchant": msg.get("_llm_merchant") or (msg.get("subject") or "")[:60],
        "datetime": _date_from_msg(msg),
        "transaction_type": txn_type,
        "human_summary": msg.get("_llm_human_summary") or "",
        "raw_match": "llm-extracted",
    }


# ── Fallback: per-bank regex parsers ─────────────────────────────────────────

def parse_hdfc(msg: dict) -> dict | None:
    if "hdfcbank" not in (msg.get("from_email") or "").lower():
        return None
    body = _body(msg)
    m = re.search(
        INR + r"\s+(?:has been )?spent on (?:your\s+)?HDFC[^0-9]+(\d{4})\s+at\s+(.+?)\s+on\s+(\d{1,2}[-/]\d{1,2}[-/]\d{2,4})",
        body, re.IGNORECASE,
    )
    if m:
        return {
            "bank": "HDFC",
            "card_last4": m.group(2),
            "amount_inr": _amount(m.group(1)),
            "merchant": m.group(3).strip().rstrip(".,"),
            "datetime": _date_from_msg(msg),
            "transaction_type": "spend",
            "human_summary": "",
            "raw_match": m.group(0)[:200],
        }
    # Skip bare INR matches from HDFC — likely balance updates, not transactions
    return None


def parse_icici(msg: dict) -> dict | None:
    if "icicibank" not in (msg.get("from_email") or "").lower():
        return None
    body = _body(msg)
    m = re.search(
        INR + r"\s+spent on (?:your\s+)?ICICI[^X0-9]+(?:XX|xx)?(\d{4})[^a-z]+(\d{1,2}[-/][A-Za-z]+[-/]\d{2,4}).{0,20}at\s+([^\n.]{2,60})",
        body, re.IGNORECASE,
    )
    if not m:
        return None
    return {
        "bank": "ICICI",
        "card_last4": m.group(2),
        "amount_inr": _amount(m.group(1)),
        "merchant": m.group(4).strip().rstrip(".,"),
        "datetime": _date_from_msg(msg),
        "transaction_type": "spend",
        "human_summary": "",
        "raw_match": m.group(0)[:200],
    }


def parse_amex(msg: dict) -> dict | None:
    sender = (msg.get("from_email") or "").lower()
    if not ("aexp.com" in sender or "americanexpress" in sender):
        return None
    body = _body(msg)
    m = re.search(
        r"charge of\s+" + INR + r"[^0-9]+(\d{4}).{0,30}at\s+([^\n.]{2,60})",
        body, re.IGNORECASE,
    )
    if not m:
        return None
    return {
        "bank": "AmEx",
        "card_last4": m.group(2),
        "amount_inr": _amount(m.group(1)),
        "merchant": m.group(3).strip().rstrip(".,"),
        "datetime": _date_from_msg(msg),
        "transaction_type": "spend",
        "human_summary": "",
        "raw_match": m.group(0)[:200],
    }


def parse_axis(msg: dict) -> dict | None:
    sender = (msg.get("from_email") or "").lower()
    if not ("axisbank" in sender or "axis.bank" in sender):
        return None
    body = _body(msg)
    subject = (msg.get("subject") or "").lower()

    # Declined
    if "declined" in subject or "declined" in body[:300].lower():
        m = re.search(INR, body, re.IGNORECASE)
        card_m = re.search(r"(?:card no\.?\s*XX|ending\s+)(\d{4})", body, re.IGNORECASE)
        if m:
            return {
                "bank": "Axis",
                "card_last4": card_m.group(1) if card_m else "----",
                "amount_inr": _amount(m.group(1)),
                "merchant": (msg.get("subject") or "")[:60],
                "datetime": _date_from_msg(msg),
                "transaction_type": "declined",
                "human_summary": "",
                "raw_match": m.group(0)[:200],
            }

    # Spend
    m = re.search(
        INR + r"\s+(?:has been )?(?:spent|debited)[^0-9]+(?:Card no\.?\s*XX|ending\s+)(\d{4}).{0,30}at\s+([^\n.]{2,60})",
        body, re.IGNORECASE,
    )
    if m:
        return {
            "bank": "Axis",
            "card_last4": m.group(2),
            "amount_inr": _amount(m.group(1)),
            "merchant": m.group(3).strip().rstrip(".,"),
            "datetime": _date_from_msg(msg),
            "transaction_type": "spend",
            "human_summary": "",
            "raw_match": m.group(0)[:200],
        }

    # Statement due
    amt_m = re.search(
        r"(?:total amount due|amount due|total due)[^\d]+" + INR,
        body, re.IGNORECASE,
    )
    card_m = re.search(r"(?:card|ending|XX)[\s\-]*(\d{4})", body, re.IGNORECASE)
    if amt_m:
        return {
            "bank": "Axis",
            "card_last4": card_m.group(1) if card_m else "----",
            "amount_inr": _amount(amt_m.group(1)),
            "merchant": None,
            "datetime": _date_from_msg(msg),
            "transaction_type": "statement_due",
            "human_summary": "",
            "raw_match": amt_m.group(0)[:200],
        }
    return None


def parse_sbi(msg: dict) -> dict | None:
    if "sbicard" not in (msg.get("from_email") or "").lower():
        return None
    body = _body(msg)
    m = re.search(
        INR + r"\s+(?:spent|debited).{0,30}SBI[^0-9]+(\d{4}).{0,30}at\s+([^\n.]{2,60})",
        body, re.IGNORECASE,
    )
    if not m:
        return None
    return {
        "bank": "SBI",
        "card_last4": m.group(2),
        "amount_inr": _amount(m.group(1)),
        "merchant": m.group(3).strip().rstrip(".,"),
        "datetime": _date_from_msg(msg),
        "transaction_type": "spend",
        "human_summary": "",
        "raw_match": m.group(0)[:200],
    }


def parse_sc(msg: dict) -> dict | None:
    sender = (msg.get("from_email") or "").lower()
    if "@sc.com" not in sender:
        return None
    body = _body(msg)
    subject = (msg.get("subject") or "")

    # Payment received
    m = re.search(
        r"[Pp]ayment of\s+" + INR + r".{0,60}(?:received|credited).{0,60}(?:ending|XX|card no\.?)[\s\-]*(\d{4})",
        body, re.IGNORECASE,
    )
    if m:
        return {
            "bank": "Standard Chartered",
            "card_last4": m.group(2),
            "amount_inr": _amount(m.group(1)),
            "merchant": None,
            "datetime": _date_from_msg(msg),
            "transaction_type": "payment_received",
            "human_summary": "",
            "raw_match": m.group(0)[:200],
        }

    # Spend
    m2 = re.search(
        INR + r".{0,40}(?:spent|debited|charged).{0,40}(?:at|@)\s+([^\n,]{2,50}).{0,60}(?:ending|card)[\s\-]*(\d{4})",
        body, re.IGNORECASE,
    )
    if m2:
        return {
            "bank": "Standard Chartered",
            "card_last4": m2.group(3),
            "amount_inr": _amount(m2.group(1)),
            "merchant": m2.group(2).strip().rstrip(".,"),
            "datetime": _date_from_msg(msg),
            "transaction_type": "spend",
            "human_summary": "",
            "raw_match": m2.group(0)[:200],
        }

    # Statement due
    amt_m = re.search(
        r"(?:total amount due|minimum amount due|amount due|total due)[^\d]+" + INR,
        body, re.IGNORECASE,
    )
    card_m = re.search(r"(?:ending|XX|card no\.?)[\s\-]*(\d{4})", body, re.IGNORECASE)
    if amt_m:
        return {
            "bank": "Standard Chartered",
            "card_last4": card_m.group(1) if card_m else "----",
            "amount_inr": _amount(amt_m.group(1)),
            "merchant": None,
            "datetime": _date_from_msg(msg),
            "transaction_type": "statement_due",
            "human_summary": "",
            "raw_match": amt_m.group(0)[:200],
        }
    return None


REGEX_PARSERS = (parse_hdfc, parse_icici, parse_amex, parse_axis, parse_sbi, parse_sc)


def parse(msg: dict) -> dict | None:
    # 1. LLM-extracted path (accurate, bank-agnostic)
    result = _parse_llm(msg)
    if result:
        return result
    # 2. Regex fallback (for emails that missed LLM classification)
    for fn in REGEX_PARSERS:
        try:
            result = fn(msg)
        except Exception:
            continue
        if result:
            return result
    return None


def parse_all(cc_candidates: list[dict]) -> list[dict]:
    out = []
    for m in cc_candidates:
        rec = parse(m)
        if rec:
            out.append(rec)
    out.sort(key=lambda r: r.get("datetime") or datetime.min, reverse=True)
    return out


# ── Calendar event detection ──────────────────────────────────────────────────

DUE_DATE_RE = re.compile(
    r"(?:due (?:on|by|date)|payment due|pay by|payment due date)[^0-9]{0,120}?(\d{1,2}[-/\s][A-Za-z]+[-/\s]\d{2,4}|\d{1,2}[-/]\d{1,2}[-/]\d{2,4})",
    re.IGNORECASE | re.DOTALL,
)
# Loose: any DD/MM/YYYY within a window after any due/amount/statement keyword (table format)
_DUE_CONTEXT_RE = re.compile(
    r"(?:due|payment|statement|amount)[^\n]{0,400}?\b(\d{2}[/-]\d{2}[/-]\d{4})\b",
    re.IGNORECASE | re.DOTALL,
)
# Last-resort: any standalone DD/MM/YYYY or DD-MM-YYYY date in the whole body
_BARE_DATE_RE = re.compile(r"\b(\d{2}[/-]\d{2}[/-]\d{4})\b")


def detect_calendar_event(msg: dict) -> dict | None:
    """Return a calendar event dict if a payment due date is found.

    Primary: _llm_due_date embedded by filter.py (YYYY-MM-DD).
    Triggered automatically for statement_due transaction type.
    Fallback: regex on body for any CC sender email.
    """
    txn_type = (msg.get("_llm_transaction_type") or "").lower()

    # 1. LLM-extracted due date (most reliable — handles Axis/SC table formats)
    llm_due = msg.get("_llm_due_date")
    if llm_due:
        amt = msg.get("_llm_amount")
        bank = msg.get("_llm_bank") or "CC"
        card = msg.get("_llm_card_last4") or "----"
        return {
            "title_hint": f"{bank} ····{card} Payment Due",
            "due_date_raw": llm_due,
            "amount_inr": _amount(amt) if amt is not None else None,
            "sender": msg.get("from_email"),
            "subject": msg.get("subject"),
        }

    # 1.5 Summary fallback: Gemini sometimes writes the date in human_summary
    #     ("pay by 14 Jun") but forgets to populate due_date. Parse it out.
    if txn_type == "statement_due":
        summary = (msg.get("_llm_human_summary") or "")
        _MONTH_MAP = {
            "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
            "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
        }
        # Match "14 Jun 2026", "14 Jun", "Jun 14 2026", "14-Jun-2026"
        _SUMMARY_DATE_RE = re.compile(
            r"\b(\d{1,2})[- ]?(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[- ]?(\d{4})?\b",
            re.IGNORECASE,
        )
        sm = _SUMMARY_DATE_RE.search(summary)
        if sm:
            try:
                day   = int(sm.group(1))
                month = _MONTH_MAP[sm.group(2).lower()]
                year  = int(sm.group(3)) if sm.group(3) else datetime.now().year
                due_iso = datetime(year, month, day).strftime("%Y-%m-%d")
                amt  = msg.get("_llm_amount")
                bank = msg.get("_llm_bank") or "CC"
                card = msg.get("_llm_card_last4") or "----"
                return {
                    "title_hint": f"{bank} ····{card} Payment Due",
                    "due_date_raw": due_iso,
                    "amount_inr": _amount(amt) if amt is not None else None,
                    "sender": msg.get("from_email"),
                    "subject": msg.get("subject"),
                }
            except (ValueError, KeyError):
                pass  # fall through to regex

    # 2. Regex fallback — runs on any CC candidate the LLM missed
    subject = (msg.get("subject") or "").lower()
    body_raw = msg.get("body_text") or msg.get("body_html") or ""
    body = html.unescape(body_raw).lower()

    is_statement = (
        txn_type == "statement_due"
        or "statement" in subject
        or "statement" in body[:300]
    )
    is_bill = any(k in subject for k in (
        "bill due", "your bill", "pay your bill", "payment due", "payment alert",
    ))
    is_cc_sender = any(
        p in (msg.get("from_email") or "").lower()
        for p in ("hdfcbank", "icicibank", "axisbank", "axis.bank",
                  "aexp", "americanexpress", "sbicard", "kotak", "@sc.com")
    )

    if not (is_statement or is_bill or is_cc_sender):
        return None

    # Try progressively looser patterns
    due = (DUE_DATE_RE.search(body)
           or DUE_DATE_RE.search(subject)
           or _DUE_CONTEXT_RE.search(body)
           or _BARE_DATE_RE.search(body) if (is_statement or is_bill) else None)
    if not due:
        return None

    amt_m = re.search(INR, body, re.IGNORECASE)
    return {
        "title_hint": "Statement due" if is_statement else "Bill due",
        "due_date_raw": due.group(1),
        "amount_inr": _amount(amt_m.group(1)) if amt_m else None,
        "sender": msg.get("from_email"),
        "subject": msg.get("subject"),
    }
