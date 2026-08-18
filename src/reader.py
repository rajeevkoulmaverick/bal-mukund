"""IMAP reader for the Bal Mukund digest.

Reads INBOX + Sent folder for the last `hours` window (default 48h).
Uses stdlib imaplib + EXAMINE (readonly) — `imap-tools` breaks on the
very large INBOX because it enumerates all UIDs.

Some providers advertise a MESSAGELIMIT capability, so result size is capped per query;
fine because 48h fits well under that.
"""
import email
import email.message
import imaplib
import logging
import os
import re
import signal
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr, parsedate_to_datetime
from typing import Iterable

log = logging.getLogger("balmukund.reader")

IMAP_HOST = os.environ.get("IMAP_HOST", "imap.mail.yahoo.com")

# ── IMAP fetch timeout via SIGALRM ────────────────────────────────────────────

FETCH_TIMEOUT_SECS = 120  # max seconds to fetch all emails in a single folder


class _FetchTimeout(Exception):
    """Raised by SIGALRM when the IMAP fetch loop takes too long."""


def _alarm_handler(signum: int, frame) -> None:  # noqa: ANN001
    raise _FetchTimeout("IMAP fetch timed out")
IMAP_PORT = int(os.environ.get("IMAP_PORT", "993"))


def _decode_header(raw: str | None) -> str:
    """Decode RFC 2047 encoded-words (e.g. =?UTF-8?Q?…?=) to plain text."""
    if not raw:
        return ""
    parts = email.header.decode_header(raw)
    out = []
    for chunk, enc in parts:
        if isinstance(chunk, bytes):
            try:
                out.append(chunk.decode(enc or "utf-8", errors="replace"))
            except LookupError:
                out.append(chunk.decode("utf-8", errors="replace"))
        else:
            out.append(chunk)
    return "".join(out).strip()


def _get_body(msg: email.message.Message) -> tuple[str, str]:
    """Return (plain_text, html) for the message. Either may be empty."""
    plain_parts: list[str] = []
    html_parts: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = (part.get("Content-Disposition") or "").lower()
            if "attachment" in disp:
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
            except LookupError:
                text = payload.decode("utf-8", errors="replace")
            if ctype == "text/plain":
                plain_parts.append(text)
            elif ctype == "text/html":
                html_parts.append(text)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
            except LookupError:
                text = payload.decode("utf-8", errors="replace")
            if msg.get_content_type() == "text/html":
                html_parts.append(text)
            else:
                plain_parts.append(text)
    return "\n\n".join(plain_parts).strip(), "\n\n".join(html_parts).strip()


def _html_to_text(html_str: str) -> str:
    """Cheap HTML-to-text fallback when only HTML body is present."""
    import html as _html
    txt = re.sub(r"<\s*br\s*/?\s*>|<\s*/\s*p\s*>", "\n", html_str, flags=re.I)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = _html.unescape(txt)
    txt = re.sub(r"[ \t]+", " ", txt)
    txt = re.sub(r"\n\s*\n+", "\n\n", txt)
    return txt.strip()


def login() -> imaplib.IMAP4_SSL:
    import socket
    socket.setdefaulttimeout(30)  # stop a slow provider hanging on reads
    user = os.environ["IMAP_EMAIL"]
    pw = os.environ["IMAP_APP_PASSWORD"]
    imaplib._MAXLINE = 2_000_000  # some providers emit very long LIST lines
    M = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=30)
    M.login(user, pw)
    return M


def find_sent_folder(M: imaplib.IMAP4_SSL) -> str:
    """Return the IMAP folder name flagged \\Sent. Falls back to 'Sent'."""
    rc, lines = M.list()
    if rc != "OK":
        log.warning("LIST failed: %s", rc)
        return "Sent"
    for raw in lines or []:
        s = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
        if r"\Sent" in s:
            # Last quoted token is the folder name
            m = re.search(r'"([^"]+)"\s*$', s)
            if m:
                return m.group(1)
    return "Sent"


def fetch_range(
    M: imaplib.IMAP4_SSL,
    folder: str,
    hours: int = 48,
    since_dt: datetime | None = None,
    until_dt: datetime | None = None,
) -> list[dict]:
    """Return parsed messages from `folder` in the specified window.

    Pass since_dt + until_dt for exact date range (e.g. one specific day).
    Pass hours for rolling window from now. since_dt takes priority.

    A SIGALRM watchdog caps the entire fetch loop at FETCH_TIMEOUT_SECS so
    Provider-side hangs (throttling / buffered-readline blocking) can't stall the
    process indefinitely.  Any emails already collected before the timeout are
    returned so the rest of the pipeline still runs.
    """
    rc, _ = M.select(folder, readonly=True)
    if rc != "OK":
        log.warning("EXAMINE %s failed: %s", folder, rc)
        return [], True
    if since_dt is not None:
        # Convert to UTC for IMAP date strings — IMAP internal dates are UTC.
        # If since_dt/until_dt carry a non-UTC timezone (e.g. IST), normalise here
        # so the IMAP query window covers the intended real-clock range.
        since_utc = since_dt.astimezone(timezone.utc) if since_dt.tzinfo else since_dt
        since_str = since_utc.strftime("%d-%b-%Y")
        if until_dt is not None:
            until_utc = until_dt.astimezone(timezone.utc) if until_dt.tzinfo else until_dt
            # Ceiling: if there's a sub-day time component in UTC, round up to the
            # next calendar day so that BEFORE captures the full intended window.
            # E.g. IST end-of-day 27 May 00:00 IST = 26 May 18:30 UTC → BEFORE "27-May-2026"
            if until_utc.hour or until_utc.minute or until_utc.second:
                before_date = (until_utc + timedelta(days=1)).date()
            else:
                before_date = until_utc.date()
            before_str = before_date.strftime("%d-%b-%Y")
            search_criteria = f'(SINCE "{since_str}" BEFORE "{before_str}")'
        else:
            search_criteria = f'(SINCE "{since_str}")'
    else:
        since_str = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%d-%b-%Y")
        search_criteria = f'(SINCE "{since_str}")'
    rc, data = M.search(None, search_criteria)
    log.info("folder=%s search=%s", folder, search_criteria)
    if rc != "OK":
        log.warning("SEARCH failed for %s: %s", folder, rc)
        return [], True
    uids = data[0].split() if data and data[0] else []
    log.info("folder=%s uids_found=%d", folder, len(uids))
    out: list[dict] = []
    session_valid = True  # False -> the fetch ended abnormally, connection is tainted

    prev_handler = signal.signal(signal.SIGALRM, _alarm_handler)
    signal.alarm(FETCH_TIMEOUT_SECS)
    try:
        # Newest-first: IMAP UIDs are assigned strictly ascending by arrival (RFC 3501),
        # so reversed(uids) fetches the most recent messages first. With the SIGALRM
        # budget, this captures the TARGET day's mail before the timeout instead of
        # spending the budget on the prior day's overflow. Correctness, not just speed.
        for uid in reversed(uids):
            rc, fdata = M.fetch(uid, "(BODY.PEEK[])")
            if rc != "OK" or not fdata or not fdata[0]:
                continue
            raw = fdata[0][1] if isinstance(fdata[0], tuple) else None
            if not raw:
                continue
            msg = email.message_from_bytes(raw)
            from_name, from_email = parseaddr(_decode_header(msg.get("From")))
            to_name, to_email = parseaddr(_decode_header(msg.get("To")))
            try:
                dt = parsedate_to_datetime(msg.get("Date"))
            except (TypeError, ValueError):
                dt = None
            plain, html_body = _get_body(msg)
            if not plain and html_body:
                plain = _html_to_text(html_body)
            out.append({
                "uid": uid.decode() if isinstance(uid, bytes) else uid,
                "folder": folder,
                "message_id": (msg.get("Message-ID") or "").strip(),
                "in_reply_to": (msg.get("In-Reply-To") or "").strip(),
                "references": (msg.get("References") or "").strip().split(),
                "from_email": from_email,
                "from_name": from_name,
                "to_email": to_email,
                "subject": _decode_header(msg.get("Subject")),
                "date": dt,
                "body_text": plain,
                "body_html": html_body,
            })
    except _FetchTimeout:
        session_valid = False
        log.warning(
            "folder=%s IMAP fetch timed out after %ds — collected %d/%d emails",
            folder, FETCH_TIMEOUT_SECS, len(out), len(uids),
        )
    except (imaplib.IMAP4.error, OSError) as e:
        # abort / socket.timeout / ssl.SSLError mid-fetch all leave unread bytes on the
        # socket -> the session is tainted and must not be reused. (socket.timeout &
        # ssl.SSLError subclass OSError; imaplib.IMAP4.abort subclasses imaplib.IMAP4.error.)
        session_valid = False
        log.warning(
            "folder=%s fetch failed (%s) — collected %d/%d emails; connection tainted",
            folder, type(e).__name__, len(out), len(uids),
        )
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, prev_handler)

    return out, session_valid


def _reconnect(M):
    """Discard a tainted IMAP session and return a fresh logged-in one.

    Called when a previous fetch ended abnormally (timeout / abort / socket / SSL):
    the socket may hold unread protocol bytes, so the session must never be reused.
    """
    log.warning("Connection marked tainted after abnormal FETCH — discarding IMAP session")
    try:
        M.logout()
    except Exception:
        pass
    M2 = login()
    log.info("Opened fresh IMAP session after taint — continuing")
    return M2


def fetch_inbox_and_sent(
    hours: int = 48,
    since_dt: datetime | None = None,
    until_dt: datetime | None = None,
) -> dict[str, list[dict]]:
    """High-level: log in, fetch INBOX + Sent for the window, return both.

    Pass since_dt + until_dt for exact date range; otherwise uses rolling hours.
    """
    M = login()
    try:
        sent_folder = find_sent_folder(M)
        log.info("sent_folder=%s", sent_folder)
        inbox, session_valid = fetch_range(M, "INBOX", hours, since_dt=since_dt, until_dt=until_dt)
        if not session_valid:
            M = _reconnect(M)
            sent_folder = find_sent_folder(M)
        sent, session_valid = fetch_range(M, sent_folder, hours, since_dt=since_dt, until_dt=until_dt)
        return {"inbox": inbox, "sent": sent, "sent_folder": sent_folder}
    finally:
        try:
            M.logout()
        except Exception:
            pass


if __name__ == "__main__":
    # Standalone smoke test
    import json
    from pathlib import Path
    from dotenv import load_dotenv
    logging.basicConfig(level=logging.INFO)
    load_dotenv(Path("$PROJECT_DIR/.env"))
    result = fetch_inbox_and_sent(hours=48)
    print(f"sent_folder = {result['sent_folder']}")
    print(f"INBOX count  = {len(result['inbox'])}")
    print(f"SENT count   = {len(result['sent'])}")
    if result["inbox"]:
        latest = result["inbox"][-1]
        print(f"latest INBOX: {latest['date']} | {latest['from_name'] or latest['from_email']} | {latest['subject'][:60]}")
