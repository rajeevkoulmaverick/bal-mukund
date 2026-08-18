"""Bal Mukund · Inbox Digest — orchestrator.

Pipeline per cron run:
    1. load .env (mailbox creds + Google)
    2. reader.fetch_inbox_and_sent(hours=48)
    3. filter.classify(inbox, sent)
    4. cc_parser.parse_all(cc_candidates)
    5. cc_parser.detect_calendar_event(*) → calendar_writer.write_events(...)
    6. generate_html.render(...)
    7. emailer.send_digest(html, run_dt, stats)

Run manually:
    $PROJECT_DIR/.venv/bin/python $PROJECT_DIR/main.py

Cron:
    0 */2 * * * root cd $PROJECT_DIR && .venv/bin/python main.py >> logs/cron.log 2>&1
"""
import argparse
import json
import logging
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

# IST offset — used for --date flag and post-filtering
IST = timezone(timedelta(hours=5, minutes=30))
from pathlib import Path

# Add project dir to path so we can import sibling modules
PROJECT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT))

from dotenv import load_dotenv

# Load .env BEFORE importing modules that need env vars at import time
load_dotenv(PROJECT / ".env")

import reader  # noqa: E402
import filter as filt  # noqa: E402  (avoid shadowing stdlib `filter`)
import cc_parser  # noqa: E402
import calendar_writer  # noqa: E402
import generate_html  # noqa: E402
import emailer  # noqa: E402


LOG_DIR = PROJECT / "logs"
LOG_DIR.mkdir(exist_ok=True)
HISTORY_FILE = PROJECT / "spend_history.json"  # last 7 days for the chart
REPLIED_INDEX = PROJECT / "replied_index.json"  # not used yet; future dedup
HOURS_WINDOW = 48


def _setup_logging() -> None:
    fmt = "%(asctime)s %(levelname)-5s %(name)s | %(message)s"
    logging.basicConfig(
        level=logging.INFO,
        format=fmt,
        handlers=[
            logging.FileHandler(LOG_DIR / "cron.log"),
            logging.StreamHandler(sys.stdout),
        ],
    )


log = logging.getLogger("balmukund.main")


def _run_index_for(now: datetime) -> int:
    """For 'run #N of the day' tagline. 0-11 since cron is every 2h."""
    return now.hour // 2


def _update_spend_history(today: date, today_spend: float) -> list[tuple[date, float]]:
    """Append/replace today's total in history.json, return last 7 days oldest-first."""
    raw = {}
    if HISTORY_FILE.exists():
        try:
            raw = json.loads(HISTORY_FILE.read_text())
        except json.JSONDecodeError:
            raw = {}
    raw[today.isoformat()] = round(today_spend, 2)
    # Keep only last 30 days in storage
    cutoff = (today - timedelta(days=30)).isoformat()
    raw = {k: v for k, v in raw.items() if k >= cutoff}
    HISTORY_FILE.write_text(json.dumps(raw, indent=2, sort_keys=True))
    # Return last 7 calendar days (fill missing with 0)
    out: list[tuple[date, float]] = []
    for i in range(6, -1, -1):
        d = today - timedelta(days=i)
        out.append((d, float(raw.get(d.isoformat(), 0))))
    return out


def _fetch_fx_to_inr(currency: str, date_str: str) -> float:
    """Return rate: 1 {currency} in INR on date_str (YYYY-MM-DD).
    Primary: frankfurter.app (ECB/historical). Fallback: exchangerate-api live."""
    if currency in ("INR", ""):
        return 1.0
    try:
        import requests as _req
        r = _req.get(
            f"https://api.frankfurter.app/{date_str}?from={currency}&to=INR",
            timeout=6,
        )
        data = r.json()
        return float(data["rates"]["INR"])
    except Exception:
        pass
    try:
        import requests as _req
        r = _req.get(
            f"https://api.exchangerate-api.com/v4/latest/{currency}",
            timeout=5,
        )
        return float(r.json()["rates"]["INR"])
    except Exception:
        pass
    # Hard fallback if both APIs fail
    return {"USD": 84.0, "GBP": 106.0, "EUR": 91.0, "AED": 22.9}.get(currency, 84.0)


def main() -> int:
    _setup_logging()

    # Parse optional --date YYYY-MM-DD for date-range testing
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--date", default=None,
                        help="Test mode: fetch only emails from this date (YYYY-MM-DD)")
    args, _ = parser.parse_known_args()

    since_dt = None
    until_dt = None
    target_ist_date = None   # used for IST post-filter in both modes
    if args.date:
        try:
            test_date = datetime.strptime(args.date, "%Y-%m-%d")
            # Use local midnight so IMAP bounds align with the local day
            since_dt = datetime(test_date.year, test_date.month, test_date.day,
                                0, 0, 0, tzinfo=IST)
            until_dt = since_dt + timedelta(days=1)
            target_ist_date = since_dt.date()
            log.info(
                "TEST MODE: fetching IST date %s "
                "(IMAP SINCE ~%s BEFORE ~%s UTC)",
                args.date,
                since_dt.astimezone(timezone.utc).strftime("%d-%b-%Y"),
                until_dt.astimezone(timezone.utc).strftime("%d-%b-%Y"),
            )
        except ValueError:
            log.error("Invalid --date format, use YYYY-MM-DD")
            return 1
    else:
        # Live cron: IST-day-bounded — fetch from today's IST midnight to now.
        # IMAP is wide (UTC dates via reader.py ceiling logic); IST post-filter
        # below trims the result to only today's IST emails.
        now_ist = datetime.now(IST)
        since_dt = datetime(now_ist.year, now_ist.month, now_ist.day,
                            0, 0, 0, tzinfo=IST)
        until_dt = None          # fetch up to now
        target_ist_date = since_dt.date()
        log.info(
            "LIVE MODE: IST-day-bounded | date=%s (IMAP SINCE ~%s UTC)",
            target_ist_date.isoformat(),
            since_dt.astimezone(timezone.utc).strftime("%d-%b-%Y"),
        )

    # In --date (test) mode use the target date; live mode uses now.
    run_dt = since_dt if args.date else datetime.now(timezone.utc).astimezone(IST)
    log.info("=" * 60)
    log.info("Bal Mukund run start | run_dt=%s", run_dt.isoformat())

    # 1. Fetch
    try:
        fetched = reader.fetch_inbox_and_sent(
            hours=HOURS_WINDOW,
            since_dt=since_dt,
            until_dt=until_dt,
        )
    except Exception as e:
        log.exception("reader failed: %s", e)
        return 2
    inbox = fetched["inbox"]
    sent = fetched["sent"]
    log.info("fetched | inbox=%d sent=%d sent_folder=%s",
             len(inbox), len(sent), fetched["sent_folder"])

    # Post-filter: in --date mode, keep only emails whose Date header is on
    # the target IST date (IMAP SINCE/BEFORE is date-granular in server UTC,
    # so we may overfetch by up to ±5h30m on each boundary).
    if target_ist_date is not None:
        def _ist_date_match(m: dict) -> bool:
            dt = m.get("date")
            if not dt:
                return True   # no Date header → keep rather than lose
            try:
                return dt.astimezone(IST).date() == target_ist_date
            except Exception:
                return True
        before_inbox = len(inbox)
        before_sent  = len(sent)
        inbox = [m for m in inbox if _ist_date_match(m)]
        sent  = [m for m in sent  if _ist_date_match(m)]
        log.info(
            "IST post-filter | inbox %d→%d  sent %d→%d",
            before_inbox, len(inbox), before_sent, len(sent),
        )

    # 2. Classify
    buckets = filt.classify(inbox, sent)
    log.info(
        "classified | critical=%d (+%d overflow) responded=%d cc_candidates=%d noise=%d",
        len(buckets["critical"]),
        buckets["critical_overflow"],
        len(buckets["responded"]),
        len(buckets["cc_candidates"]),
        len(buckets["noise"]),
    )

    # 3. CC transactions — split by type
    cc_txns = cc_parser.parse_all(buckets["cc_candidates"])
    spend_txns   = [t for t in cc_txns if t.get("transaction_type") == "spend"]
    bills_due    = [t for t in cc_txns if t.get("transaction_type") == "statement_due"]
    declined_txns = [t for t in cc_txns if t.get("transaction_type") == "declined"]

    # FYI: savings/current-account updates & account statements. These are NOT
    # card transactions and NEVER get a calendar event — but instead of dropping
    # them silently (which made days look "blank"), surface them as informational.
    fyi_items = []
    for _m in buckets["cc_candidates"]:
        if (_m.get("_llm_transaction_type") or "").lower() == "balance_update":
            fyi_items.append({
                "summary": _m.get("_llm_human_summary") or (_m.get("subject") or "")[:120],
                "bank": _m.get("_llm_bank") or "",
                "subject": _m.get("subject") or "",
                "from_email": _m.get("from_email") or "",
            })
    # Log every account email we are surfacing as FYI / not actioning, so we can
    # confirm nothing real (e.g. a genuine card statement) is being lost.
    for _f in fyi_items:
        log.info("FYI account email (no calendar) | %s | %s", _f["from_email"], _f["subject"][:90])
    # payment_received and balance_update are logged but not shown as spend
    # Include INR equivalent of foreign-currency (USD/GBP/etc) CC transactions.
    import re as _re_spend
    spend_total = 0.0
    for _t in spend_txns:
        _amt_inr = _t.get("amount_inr")
        if _amt_inr is not None:
            spend_total += float(_amt_inr)
        else:
            _cur = (_t.get("amount_currency") or "INR").upper()
            _raw = _t.get("amount_raw") or ""
            if _cur not in ("INR", "") and _raw:
                _mn = _re_spend.search(r"[\d.]+", _raw)
                if _mn:
                    try:
                        _date_s = (
                            run_dt.strftime("%Y-%m-%d")
                            if hasattr(run_dt, "strftime")
                            else str(run_dt)[:10]
                        )
                        spend_total += round(float(_mn.group()) * _fetch_fx_to_inr(_cur, _date_s))
                    except Exception:
                        pass
    log.info(
        "cc_txns parsed | total=%d spend=%d bills_due=%d declined=%d spend_48h=₹%.2f",
        len(cc_txns), len(spend_txns), len(bills_due), len(declined_txns), spend_total,
    )

    # 4. Calendar events
    # Primary path: LLM calendar_event field (works for ANY bill type — CC, mobile,
    # API invoices, subscriptions, utilities — from critical OR cc emails).
    # Fallback: cc_parser regex for CC emails where Gemini missed the date.
    cal_detections: list[dict] = []
    _seen_cal: set = set()

    def _add_cal(entry: dict) -> None:
        key = (str(entry.get("title_hint", ""))[:50], str(entry.get("due_date_raw", "")))
        if key not in _seen_cal:
            _seen_cal.add(key)
            cal_detections.append(entry)

    def _cal_from_llm(m: dict) -> dict | None:
        # Hard guard: never create calendar events from Google Calendar's own
        # daily-agenda / notification emails — they list EXISTING events and
        # re-creating them caused a duplicate feedback loop (e.g. SC the same charge repeatedly).
        _snd = (m.get("from_email") or "").lower()
        _sbj = (m.get("subject") or "").lower()
        if "calendar-notification@google.com" in _snd or "daily agenda" in _sbj:
            return None
        cal = m.get("_llm_calendar_event")
        if cal and isinstance(cal, dict) and cal.get("due_date"):
            # Hard block: never calendar FD/RD/TD maturity regardless of LLM
            if cal.get("event_type") == "maturity":
                return None
            amt_inr = cal.get("amount")
            if amt_inr is None:
                # Foreign-currency subscription (e.g. Anthropic USD, Netflix USD):
                # convert to INR using the FX rate on the run date.
                currency = (m.get("_llm_amount_currency") or "INR").upper()
                raw_str  = m.get("_llm_amount_raw") or ""
                if currency not in ("INR", "") and raw_str:
                    import re as _re2
                    mn = _re2.search(r"[\d.]+", raw_str)
                    if mn:
                        try:
                            amt_foreign = float(mn.group())
                            date_str = (
                                run_dt.strftime("%Y-%m-%d")
                                if hasattr(run_dt, "strftime")
                                else str(run_dt)[:10]
                            )
                            rate    = _fetch_fx_to_inr(currency, date_str)
                            amt_inr = round(amt_foreign * rate)
                        except Exception:
                            pass
            return {
                "title_hint": str(cal.get("title") or "Payment Due"),
                "due_date_raw": cal["due_date"],
                "amount_inr": amt_inr,
                "event_type": str(cal.get("event_type") or "payment"),
                "sender": m.get("from_email"),
                "subject": m.get("subject"),
            }
        return None

    # Critical emails first (mobile bills, API invoices, subscriptions land here)
    for item in buckets["critical"]:
        det = _cal_from_llm(item["msg"])
        if det:
            _add_cal(det)

    # CC emails: LLM primary, regex fallback if Gemini missed the date
    for m in buckets["cc_candidates"]:
        det = _cal_from_llm(m)
        if det:
            _add_cal(det)
        else:
            # cc_parser fallback: regex + summary-parsing (handles Gemini misses)
            det = cc_parser.detect_calendar_event(m)
            if det:
                _add_cal(det)

    log.info(
        "cal_detections=%d (llm_primary covers CC/mobile/API/subscriptions; regex=fallback)",
        len(cal_detections),
    )

    cal_events = []
    if cal_detections:
        try:
            cal_events = calendar_writer.write_events(cal_detections)
        except Exception as e:
            err = str(e)
            log.error("calendar_writer failed: %s", err)
            if "invalid_grant" in err.lower() or "token has been expired" in err.lower():
                log.warning("Google refresh_token likely expired — sending alert email")
                try:
                    emailer.send_token_expiry_alert(err)
                except Exception:
                    log.exception("token expiry alert also failed")

    # 5. Spend chart history
    daily_spends = _update_spend_history(run_dt.date(), spend_total)

    # 6. Render HTML
    digest_data = {
        "run_dt": run_dt,
        "run_index": _run_index_for(run_dt),
        "critical": buckets["critical"],
        "critical_overflow": buckets["critical_overflow"],
        "responded": buckets["responded"],
        "cal_events": cal_events,
        "cc_txns": spend_txns,
        "bills_due": bills_due,
        "declined_txns": declined_txns,
        "spend_total": spend_total,
        "daily_spends": daily_spends,
        "fyi_items": fyi_items,
    }
    try:
        html_body = generate_html.render(digest_data)
    except Exception as e:
        log.exception("generate_html failed: %s", e)
        return 3
    log.info("html rendered | bytes=%d", len(html_body))

    # 7. Email
    stats = {
        "critical_count": len(buckets["critical"]),
        "spend_total": spend_total,
        "bills_count": len(bills_due),
    }
    ok = emailer.send_digest(html_body, run_dt, stats)
    log.info("digest send result | ok=%s", ok)
    log.info("run complete\n")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
