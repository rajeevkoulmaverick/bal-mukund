"""Google Calendar event writer using OAuth refresh_token from .env.

Dedups events by exact (title, start-date) — the provider will keep delivering the
same statement email through the 7-day reminder window, so cron would otherwise
create the same event 12×/day.
"""
import json
import logging
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

log = logging.getLogger("balmukund.calendar")

CAL_ID = os.environ.get("CALENDAR_ID", "primary")

# ── Persistent cross-run dedup store ─────────────────────────────────────────
# main.py's in-memory _seen_cal only dedups within a single run, and Google
# Calendar's exact-title check fails because the LLM titles drift run-to-run
# ("Axis 12" vs "Axis 0012" vs "Axis XX12"). This file remembers, across ALL
# runs, every (sender, due_date, amount) we have already created an event for,
# so the same statement/subscription never spawns a duplicate again.
PROCESSED_FILE = Path(__file__).resolve().parent / "processed_events.json"


def _sender_domain(sender: str) -> str:
    s = (sender or "").lower().strip()
    return s.split("@")[-1] if "@" in s else s


def _norm_title(title: str) -> str:
    """Stable title fingerprint: lowercase, drop digits/punctuation/amounts.
    'Northwind Cloud Plan Renewal · ₹4,200' -> 'northwind cloud plan renewal'."""
    t = re.sub(r"[^a-z ]", " ", (title or "").lower())
    return re.sub(r"\s+", " ", t).strip()


def _dedup_key(sender: str, due_iso: str, amount, title: str) -> str:
    """Stable identity for an event, independent of title wording drift.
    Amount separates different cards from the same bank/day (Axis XX12 vs XX04).
    When there is NO amount (e.g. tax reminders, advisories), collapse on
    sender+date alone so the SAME reminder re-sent with a reworded subject
    (e.g. ICICI advance-tax 'Don't miss' vs 'is due by June 15') dedups to one."""
    amt_part = str(int(amount)) if amount else ""
    return f"{_sender_domain(sender)}|{due_iso}|{amt_part}"


def _load_processed() -> dict:
    if PROCESSED_FILE.exists():
        try:
            return json.loads(PROCESSED_FILE.read_text())
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def _save_processed(store: dict) -> None:
    # Prune entries whose due_date is more than 14 days in the past.
    cutoff = (date.today() - timedelta(days=14)).isoformat()
    pruned = {
        k: v for k, v in store.items()
        if (v.get("due_date") or "9999") >= cutoff
    }
    try:
        PROCESSED_FILE.write_text(json.dumps(pruned, indent=2, sort_keys=True))
    except OSError as e:
        log.warning("could not write processed_events.json: %s", e)


def _credentials() -> Credentials:
    return Credentials(
        None,
        refresh_token=os.environ["GOOGLE_REFRESH_TOKEN"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["GOOGLE_CLIENT_ID"],
        client_secret=os.environ["GOOGLE_CLIENT_SECRET"],
        scopes=["https://www.googleapis.com/auth/calendar.events"],
    )


def _service():
    return build("calendar", "v3", credentials=_credentials(), cache_discovery=False)


# ── Date parsing for human-readable due dates from email bodies ──────────────

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    "january": 1, "february": 2, "march": 3, "april": 4, "june": 6, "july": 7,
    "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}


def _sane(d: date | None) -> date | None:
    """Reject absurd dates so junk tokens never become calendar events.
    Kills the '1 Dec 1970' bug (regex grabbed a reference number) and any
    far-future garbage. A real bill/deadline is within ~2 years either side."""
    if d is None:
        return None
    today = date.today()
    if d.year < 2024 or d > today + timedelta(days=730):
        log.info("rejecting out-of-range due date: %s", d)
        return None
    return d


def parse_due_date(raw: str, ref_year: int | None = None) -> date | None:
    """Best-effort parse of '4 Jun 2026' / '04-06-2026' / '2026-06-14' / '4 Jun' to a date."""
    if not raw:
        return None
    s = raw.strip().lower()
    ref_year = ref_year or date.today().year
    # YYYY-MM-DD (ISO format from LLM)
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        try:
            return _sane(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            pass
    # DD-Mon-YYYY or DD Mon YYYY
    m = re.match(r"(\d{1,2})[-/\s]([a-z]+)[-/\s]?(\d{2,4})?", s)
    if m:
        try:
            day = int(m.group(1))
            mon = _MONTHS.get(m.group(2)[:3])
            yr = m.group(3)
            yr = int(yr) if yr else ref_year
            if yr < 100:
                yr += 2000
            if mon:
                return _sane(date(yr, mon, day))
        except (ValueError, TypeError):
            pass
    # DD-MM-YYYY or DD/MM/YYYY
    m = re.match(r"(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})", s)
    if m:
        try:
            day = int(m.group(1))
            mon = int(m.group(2))
            yr = int(m.group(3))
            if yr < 100:
                yr += 2000
            return _sane(date(yr, mon, day))
        except ValueError:
            pass
    return None


def _existing_event(svc, title: str, day: date) -> bool:
    """Check whether an event with this title on this date already exists."""
    time_min = datetime(day.year, day.month, day.day).isoformat() + "Z"
    time_max = (datetime(day.year, day.month, day.day) + timedelta(days=1)).isoformat() + "Z"
    try:
        resp = svc.events().list(
            calendarId=CAL_ID,
            timeMin=time_min,
            timeMax=time_max,
            q=title[:50],
            singleEvents=True,
            maxResults=10,
        ).execute()
    except HttpError as e:
        log.warning("event list failed: %s", e)
        return False
    for item in resp.get("items", []):
        if (item.get("summary") or "").strip() == title:
            return True
    return False


def create_event(svc, title: str, day: date, description: str = "") -> dict | None:
    """All-day event with 3-day-before reminder. Dedups by title+date."""
    if _existing_event(svc, title, day):
        log.info("event already exists, skipping: %s on %s", title, day)
        return None
    body = {
        "summary": title,
        "description": description[:1000],
        "start": {"date": day.isoformat()},
        "end": {"date": (day + timedelta(days=1)).isoformat()},
        "reminders": {
            "useDefault": False,
            "overrides": [{"method": "popup", "minutes": 3 * 24 * 60}],  # 3 days before
        },
    }
    try:
        ev = svc.events().insert(calendarId=CAL_ID, body=body).execute()
        log.info("created event: %s on %s (%s)", title, day, ev.get("htmlLink"))
        return ev
    except HttpError as e:
        log.error("insert failed: %s", e)
        return None


def write_events(cc_detections: list[dict]) -> list[dict]:
    """Take cc_parser.detect_calendar_event() output, create events. Returns created list."""
    if not cc_detections:
        return []
    try:
        svc = _service()
    except Exception as e:
        log.error("could not build calendar service: %s", e)
        return []
    processed = _load_processed()
    created: list[dict] = []
    for det in cc_detections:
        d = parse_due_date(det.get("due_date_raw", ""))
        if not d:
            continue
        # Use title_hint directly — LLM path already puts "Axis ····4021 Payment Due" etc.
        # Regex fallback gives "Statement due" / "Bill due" — we enrich with sender bank name
        title_hint = det.get("title_hint") or "CC Bill Due"
        if title_hint in ("Statement due", "Bill due"):
            sender = (det.get("sender") or "").lower()
            bank = "CC"
            if "hdfc" in sender:       bank = "HDFC"
            elif "icici" in sender:    bank = "ICICI"
            elif "axisbank" in sender or "axis.bank" in sender: bank = "Axis"
            elif "sbicard" in sender:  bank = "SBI"
            elif "aexp" in sender or "amex" in sender:          bank = "AmEx"
            elif "@sc.com" in sender:  bank = "StanChart"
            title_hint = f"{bank} {title_hint}"
        amt = det.get("amount_inr")
        amt_str = f" · ₹{amt:,.0f}" if amt else ""
        title = f"{title_hint}{amt_str}"
        desc = f"From: {det.get('sender', '?')}\nSubject: {det.get('subject', '?')}"

        # ── Persistent cross-run dedup ───────────────────────────────────────
        # Stable identity keyed by (sender, due_date, amount) — NOT the title,
        # which drifts between runs. If we created this event on ANY prior run,
        # do not create it again; still surface it in the digest.
        key = _dedup_key(det.get("sender", ""), d.isoformat(), amt, title)
        if key in processed:
            log.info("dedup: already processed in a prior run, skipping create: %s", key)
            created.append({
                "title": processed[key].get("title", title),
                "due_date": d.isoformat(),
                "html_link": processed[key].get("html_link"),
                "amount_inr": amt,
                "event_type": str(det.get("event_type") or "payment"),
                "sender": det.get("sender"),
            })
            continue

        ev = create_event(svc, title, d, desc)
        link = ev.get("htmlLink") if ev else None
        processed[key] = {"title": title, "due_date": d.isoformat(), "html_link": link}
        # Always include detected events in return list — even if the Google
        # Calendar event already exists, we still want it shown in the email digest.
        created.append({
            "title": title,
            "due_date": d.isoformat(),
            "html_link": link,
            "amount_inr": amt,
            "event_type": str(det.get("event_type") or "payment"),
            "sender": det.get("sender"),
        })
    _save_processed(processed)
    return created
