# Operations

## Requirements

- Python 3.11+
- An IMAP mailbox with an app password
- An API key for a model endpoint
- A Google Cloud project with the Calendar API enabled
- An SMTP account for delivery
- Any host that can run cron — 2 GB RAM is ample

## Install

```bash
git clone https://github.com/rajeevkoulmaverick/bal-mukund.git
cd bal-mukund
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
mkdir -p logs
cp .env.example .env
chmod 600 .env
```

Fill in `.env`. Every key is documented there. Nothing in `src/` reads a credential from anywhere else.

## Mail provider setup

Generate an **app password** — not the account password. Most providers require this when two-factor authentication is on, and it is revocable independently.

Two things worth knowing before pointing this at a large mailbox:

- Some high-level IMAP libraries enumerate every UID on folder select and fail outright on a very large inbox. This code uses stdlib `imaplib` with `EXAMINE`, which does not.
- Providers cap how much of a large mailbox is exposed over IMAP. Irrelevant here — the window is a single day — but it will confuse you if you go looking for old mail.

The Sent folder is discovered by its `\Sent` flag, so no configuration is needed regardless of what the provider calls it.

## Calendar OAuth

1. Create a Google Cloud project and enable the **Calendar API**.
2. Configure the OAuth consent screen and create a **Desktop** OAuth client.
3. Add yourself as a test user.
4. Run the one-time consent helper below and paste the `client_id`, `client_secret` and resulting `refresh_token` into `.env`.

**Publish the app rather than leaving it in testing.** Testing-mode refresh tokens expire on a short cycle, which turns into a silent weekly outage of calendar writes. If you keep it in testing, the `invalid_grant` alert (below) is your safety net.

### `oauth_setup.py`

Not committed — it runs once and then has no reason to exist in a repository. Save this as `src/oauth_setup.py`, run it, copy the token into `.env`, delete it.

```python
import os
os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"   # must precede the import below

from google_auth_oauthlib.flow import InstalledAppFlow

CLIENT_ID = input("client_id: ").strip()
CLIENT_SECRET = input("client_secret: ").strip()

flow = InstalledAppFlow.from_client_config(
    {
        "installed": {
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": ["http://localhost"],
        }
    },
    scopes=["https://www.googleapis.com/auth/calendar.events"],
)
creds = flow.run_local_server(port=0)
print("\nGOOGLE_REFRESH_TOKEN=" + creds.refresh_token)
```

`OAUTHLIB_INSECURE_TRANSPORT` must be set **before** the import, because the installed-app flow redirects to `http://localhost` rather than HTTPS. This is also why the file cannot begin with `from __future__ import annotations` — Python requires that to be the first statement, and the environment variable has to come first.

## First run

Run one specific day rather than going straight to live mode:

```bash
.venv/bin/python src/main.py --date 2026-03-12 2>&1 | tail -60
```

Check, in order:

1. The log reports messages fetched and a non-zero count surviving the local-day filter.
2. The digest arrives.
3. Calendar events were created — and are the *right* ones.

If the digest arrives empty, the local-day filter is the first suspect. Confirm the fetch count and the post-filter count separately; a large fetch and a zero filter means the timezone window is wrong.

## Schedule

```cron
0 20 * * * cd /path/to/bal-mukund && \
  PYTHONUNBUFFERED=1 timeout --kill-after=30 600 \
  flock -n .run.lock .venv/bin/python src/main.py >> logs/run.log 2>&1
```

Three guards, each earning its place:

- **`timeout --kill-after=30 600`** — a process-level ceiling above the in-process fetch budget, so a hang in an unexpected place still terminates.
- **`flock -n`** — one run at a time. Without it, a catch-up mechanism plus a slow run means two processes reading the same window and two digests sent.
- **`PYTHONUNBUFFERED=1`** — otherwise the log is empty until the process exits, which is exactly when you want to watch it.

> **Check your host's timezone before writing the cron line.** `cron` evaluates in the system timezone. A host set to UTC and a host set to local time interpret the same line as different clock times — a real migration here silently moved a run by five and a half hours because the crontab was copied unchanged. Run `timedatectl` and confirm.

## Monitoring

Three signals:

- **`logs/run.log`** — one block per run, ending in a send result.
- **The digest itself** — its arrival is the strongest signal that the whole pipeline worked.
- **Alert email on token expiry** — sent when the calendar credential stops working, so calendar writes cannot fail silently while the digest keeps arriving.

**Add a dead-man's switch.** This is the one piece the agent genuinely cannot provide for itself: alerts are sent *by* the agent, so an agent that never starts sends nothing. Ping an external checker on success and let it alert on silence.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `IMAP4.abort` on folder select | connection reused after an interrupted fetch | reconnect before touching another folder — see the [engineering log](ENGINEERING_LOG.md) |
| Digest arrives thin | budget spent before reaching the target day | traverse UIDs newest-first, and fetch headers before bodies |
| Digest arrives empty, fetch count high | local-day filter excluding everything | check the `BEFORE` ceiling and the host timezone |
| Amount missing from a summary | body window truncating before the figure | print the exact payload sent to the model; do not lower the window |
| Duplicate calendar events | fingerprint not persisting | check `processed_events.json` is writable and keyed on sender/date/amount |
| Events dated 1970 | greedy date match on a reference number | date sanity bound in `parse_due_date()` |
| Events for marketing emails | solicitation litmus not applied first | it must be rule #1 in the calendar section of the prompt |
| Calendar events multiplying weekly | feedback loop from calendar notification emails | confirm the guard in both the prompt and `main.py` |
| `invalid_grant` | refresh token expired | re-run `oauth_setup.py`; publish the OAuth app |
| Two digests in one day | overlapping runs | add `flock -n` to the cron line |

## Reproducing a past day

```bash
.venv/bin/python src/main.py --date 2026-03-12
```

Same code path as live mode, only the window bounds differ. This is safe to repeat: message and event fingerprints mean a re-run sends the same digest rather than a second set of calendar entries. It is the intended way to test a change — against a real day whose correct output you already know.

## Backups

Back up `.env` somewhere you can restore it from, and the JSON state files if you care about continuity. Losing them is survivable: a lost `spend_history.json` flattens the chart until it refills, and a lost `processed_events.json` risks re-creating recent events once. Neither corrupts a run.
