"""SMTP sender for the Bal Mukund digest.

Sends an HTML body plus a plain-text fallback so any mail client renders it.

Credentials come from the project .env. If several bots on the same host should
share one mailbox credential, point SHARED_ENV at that file and it is loaded
first — a single source of truth means rotating the password updates every bot
at once.
"""
import logging
import os
import re
import smtplib
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

from dotenv import load_dotenv

log = logging.getLogger("balmukund.emailer")

SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "465"))

# Optional: a credential file shared with other bots on the same host.
SHARED_ENV = os.environ.get("SHARED_ENV", "")


def _load_gmail_creds() -> tuple[str, str]:
    """Return (sender_address, app_password) for the SMTP account."""
    if SHARED_ENV and Path(SHARED_ENV).exists():
        load_dotenv(Path(SHARED_ENV), override=False)
    sender = os.environ.get("SMTP_FROM")
    pw = os.environ.get("SMTP_APP_PASSWORD")
    if not sender or not pw:
        raise RuntimeError(
            "SMTP_FROM and/or SMTP_APP_PASSWORD are not set. Add them to .env "
            "(or to the file named by SHARED_ENV)."
        )
    return sender, pw


def _html_to_plain(html_body: str) -> str:
    """Cheap HTML strip for the plain-text fallback."""
    import html as _html
    txt = re.sub(r"<\s*br\s*/?\s*>|<\s*/\s*p\s*>", "\n", html_body, flags=re.I)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = _html.unescape(txt)
    txt = re.sub(r"[ \t]+", " ", txt)
    txt = re.sub(r"\n\s*\n+", "\n\n", txt)
    return txt.strip()


def send_digest(html_body: str, run_dt: datetime, stats: dict | None = None) -> bool:
    """Send the digest. Returns True on success.

    Recipient defaults to the sending account. Set DIGEST_TO in .env to
    deliver somewhere else.
    """
    sender, pw = _load_gmail_creds()
    recipient = os.environ.get("DIGEST_TO", sender)

    msg = MIMEMultipart("alternative")
    msg["Subject"] = _build_subject(run_dt, stats or {})
    msg["From"] = f"BOT-Bal Mukund JI <{sender}>"
    msg["To"] = recipient

    msg.attach(MIMEText(_html_to_plain(html_body), "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    try:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as srv:
            srv.login(sender, pw)
            srv.sendmail(sender, [recipient], msg.as_string())
        log.info("digest sent: %s -> %s", msg["Subject"], recipient)
        return True
    except smtplib.SMTPException as e:
        log.error("SMTP send failed: %s", e)
        return False
    except Exception as e:
        log.error("emailer crashed: %s", e)
        return False


def _build_subject(run_dt: datetime, stats: dict) -> str:
    """Subject: Bal Mukund · Inbox Digest · DD Mon YYYY · HH:MM"""
    base = f"Bal Mukund · Inbox Digest · {run_dt.strftime('%d %b %Y · %H:%M')}"
    crit = stats.get("critical_count", 0)
    spend = stats.get("spend_total", 0)
    badges = []
    if crit:
        badges.append(f"{crit} critical")
    if spend:
        badges.append(f"₹{spend:,.0f} spend")
    if badges:
        base += " · " + " · ".join(badges)
    return base


def send_token_expiry_alert(error_text: str) -> None:
    """Fallback alert when Google refresh_token expires (7-day Testing mode).

    Sends a one-paragraph email telling the owner to re-run oauth_setup.py.
    """
    sender, pw = _load_gmail_creds()
    recipient = os.environ.get("DIGEST_TO", sender)
    msg = MIMEMultipart("alternative")
    msg["Subject"] = "Bal Mukund · ACTION REQUIRED · Google refresh token expired"
    msg["From"] = f"BOT-Bal Mukund JI <{sender}>"
    msg["To"] = recipient

    plain = (
        "Hi " + os.environ.get("OWNER_NAME", "there") + ",\n\n"
        "Bal Mukund's Google Calendar credentials have expired (Testing-mode tokens last 7 days).\n"
        "Calendar events for this run could not be created. Please SSH into the VPS and run:\n\n"
        "    OAUTHLIB_INSECURE_TRANSPORT=1 $PROJECT_DIR/.venv/bin/python $PROJECT_DIR/oauth_setup.py\n\n"
        "Then click the URL it prints, click Allow, paste the redirected URL back. Takes 30 seconds.\n\n"
        "Detail (for debugging):\n"
        f"{error_text[:600]}\n"
    )
    msg.attach(MIMEText(plain, "plain", "utf-8"))
    try:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as srv:
            srv.login(sender, pw)
            srv.sendmail(sender, [recipient], msg.as_string())
        log.info("token expiry alert sent")
    except Exception as e:
        log.error("could not send token expiry alert: %s", e)
