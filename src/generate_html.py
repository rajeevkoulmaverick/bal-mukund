"""Render email-safe HTML digest — generate_html.py v5.

Layout: HTML <table> + inline CSS only.  No CSS Grid, Flexbox, or SVG.
Bar chart: <table valign=bottom> with 16px fixed-width bars.
Approved design: 2026-06-01.
"""
from __future__ import annotations
import html as _html
import re as _re
from datetime import datetime, date as _date

_USD_INR_RATE: float = 84.0
_RUN_DATE: "_date | None" = None  # set in render() so _days_until uses test date, not today


def _fetch_usd_inr() -> float:
    try:
        import requests
        r = requests.get("https://api.exchangerate-api.com/v4/latest/USD", timeout=5)
        return float(r.json()["rates"]["INR"])
    except Exception:
        pass
    try:
        import urllib.request, json
        with urllib.request.urlopen(
            "https://api.exchangerate-api.com/v4/latest/USD", timeout=5
        ) as resp:
            return float(json.loads(resp.read())["rates"]["INR"])
    except Exception:
        return 84.0


def esc(s) -> str:
    return _html.escape(str(s or ""), quote=True)


def _fmt_inr(n) -> str:
    if n is None:
        return "—"
    try:
        v = float(n)
        return f"₹{v:,.0f}"
    except (TypeError, ValueError):
        return "—"


def _fmt_inr_short(n) -> str:
    if n is None or n == 0:
        return "₹0"
    try:
        v = float(n)
        if v >= 100_000:
            return f"₹{v/100_000:.2f}L"
        if v >= 1_000:
            return f"₹{v/1_000:.1f}k"
        return f"₹{v:.0f}"
    except (TypeError, ValueError):
        return "—"


def _fmt_when(dt, today=None) -> str:
    if not dt:
        return ""
    try:
        today = today or datetime.now(dt.tzinfo)
        if dt.date() == today.date():
            return dt.strftime("%H:%M")
        return dt.strftime("%d %b · %H:%M")
    except Exception:
        return str(dt)[:16]


def _days_until(due_str: str) -> str:
    try:
        due = datetime.strptime(due_str[:10], "%Y-%m-%d").date()
        ref = _RUN_DATE if _RUN_DATE is not None else _date.today()
        delta = (due - ref).days
        if delta < 0:
            return "overdue"
        if delta == 0:
            return "today"
        return f"in {delta} days"
    except Exception:
        return ""


def _initials(name: str) -> str:
    parts = (name or "??").split()
    if len(parts) >= 2:
        return (parts[0][0] + parts[1][0]).upper()
    return (name or "??")[:2].upper()


def _date_obj(d):
    if isinstance(d, _date) and not isinstance(d, datetime):
        return d
    if isinstance(d, datetime):
        return d.date()
    if isinstance(d, str):
        try:
            return datetime.strptime(d[:10], "%Y-%m-%d").date()
        except Exception:
            pass
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Color helpers
# ─────────────────────────────────────────────────────────────────────────────

def _ac_colors(rule_label: str) -> tuple:
    """Return (top_bg, top_border, initials_bg) for an action card."""
    rl = (rule_label or "").lower()
    if any(k in rl for k in ("critical", "fraud", "block", "security", "suspend",
                              "reject", "cancel", "card-block")):
        return "#FFF5F5", "#FBBEBE", "#D63031"
    if any(k in rl for k in ("autopay", "mandate", "bill", "payment", "due",
                              "invoice", "saas", "api", "subscription", "renew")):
        return "#FFFBF2", "#FAE3B0", "#E67E22"
    return "#EBF5FB", "#AED6F1", "#2980B9"


# ─────────────────────────────────────────────────────────────────────────────
# Main render
# ─────────────────────────────────────────────────────────────────────────────

def render(data: dict) -> str:
    global _USD_INR_RATE, _RUN_DATE
    _USD_INR_RATE = _fetch_usd_inr()

    run_dt   = data["run_dt"]
    _RUN_DATE = run_dt.date() if isinstance(run_dt, datetime) else run_dt
    crit     = data.get("critical", [])
    resp     = data.get("responded", [])
    cal      = data.get("cal_events", [])
    bills    = data.get("bills_due", [])
    txns     = data.get("cc_txns", [])
    declined = data.get("declined_txns", [])
    fyi      = data.get("fyi_items", [])
    spend    = data.get("spend_total", 0.0)
    daily_sp = data.get("daily_spends", [])

    # Bills stat = calendar items shown in section 02 (statements are represented
    # as calendar cards now, so don't double-count bills_due separately).
    bills_cal = len(cal)
    date_str  = run_dt.strftime("%-d %b %Y").upper()
    time_str  = run_dt.strftime("%H:%M")
    title_str = run_dt.strftime("%d %b %Y · %H:%M IST")

    p: list[str] = []

    # ── DOCTYPE / HEAD ────────────────────────────────────────────────────────
    p.append(f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Bal Mukund · {esc(title_str)}</title>
</head>
<body style="margin:0;padding:0;background:#F2F6FB;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,Arial,sans-serif">

<!-- OUTER WRAPPER -->
<table width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#F2F6FB">
<tr><td align="center" style="padding:20px 10px">

<!-- MAIN CARD -->
<table width="660" cellpadding="0" cellspacing="0" border="0" style="max-width:660px;border:1px solid #C4D4E8;background:#F2F6FB">
""")

    # ── HEADER ────────────────────────────────────────────────────────────────
    p.append(f"""
<!-- HEADER -->
<tr>
  <td bgcolor="#0A2240" style="padding:28px 32px 24px">
    <table width="100%" cellpadding="0" cellspacing="0" border="0">
      <tr>
        <td valign="middle">
          <table cellpadding="0" cellspacing="0" border="0">
            <tr>
              <td valign="middle" style="padding-right:13px">
                <div style="width:42px;height:42px;background:#00D4AA;border-radius:9px;text-align:center;line-height:42px;font-size:15px;font-weight:900;color:#0A2240;display:inline-block">BM</div>
              </td>
              <td valign="middle">
                <div style="font-size:17px;font-weight:700;color:#FFFFFF;letter-spacing:-0.3px">Bal Mukund JI</div>
                <div style="font-size:11px;color:rgba(255,255,255,0.65);margin-top:3px;letter-spacing:0.2px">AI Executive Assistant</div>
              </td>
            </tr>
          </table>
        </td>
        <td valign="middle" align="right">
          <table cellpadding="0" cellspacing="0" border="0" align="right">
            <tr valign="baseline">
              <td style="font-size:14px;color:rgba(255,255,255,0.45);padding-right:8px;white-space:nowrap">{esc(date_str)}</td>
              <td style="font-size:38px;font-weight:800;color:#FFFFFF;letter-spacing:-2.5px;line-height:1">{esc(time_str)}</td>
              <td valign="middle" style="padding-left:8px">
                <span style="background:#00D4AA;color:#0A2240;font-size:10px;font-weight:800;border-radius:4px;padding:3px 9px;letter-spacing:0.8px;display:inline-block">IST</span>
              </td>
            </tr>
          </table>
        </td>
      </tr>
    </table>
  </td>
</tr>
""")

    # ── STATS STRIP ───────────────────────────────────────────────────────────
    def _stat_cell(val, label, color, last=False):
        border = "" if last else "border-right:1px solid rgba(255,255,255,0.07);"
        return (
            f'<td width="20%" align="center" style="padding:18px 4px 15px;{border}">'
            f'<div style="font-size:26px;font-weight:900;color:{color};line-height:1;margin-bottom:6px;letter-spacing:-1px">{esc(str(val))}</div>'
            f'<div style="width:28px;height:2px;background:{color};margin:0 auto 7px;border-radius:1px"></div>'
            f'<div style="font-size:9px;text-transform:uppercase;letter-spacing:1.3px;color:rgba(255,255,255,0.6);font-weight:600">{esc(label)}</div>'
            f'</td>'
        )

    p.append(
        '\n<!-- STATS STRIP -->\n'
        '<tr>\n'
        '  <td bgcolor="#0D2B4F" style="border-bottom:3px solid #00D4AA">\n'
        '    <table width="100%" cellpadding="0" cellspacing="0" border="0"><tr>\n'
        + _stat_cell(len(crit), "Actions", "#00D4AA")
        + _stat_cell(len(resp), "Responded", "#4ADE80")
        + _stat_cell(bills_cal, "Bills", "#FBBF24")
        + _stat_cell(len(txns), "Txns", "#FFFFFF")
        + _stat_cell(_fmt_inr_short(spend), "Spent", "#4ADE80", last=True)
        + '\n    </tr></table>\n  </td>\n</tr>\n'
    )

    # ── SECTION BAND helper ───────────────────────────────────────────────────
    def _section_band(num_str, title_raw, count_html, red=False):
        if red:
            bg         = "#FFF0F0"
            td_style   = "padding:11px 26px;border-top:1px solid #FBBEBE;border-bottom:1px solid #FBBEBE"
            num_bg     = "#D63031"
            num_inner  = "&#10005;"
            num_color  = "#fff"
            num_fsize  = "14px"
            title_col  = "#D63031"
            pill_style = ("font-size:9px;color:#D63031;font-weight:700;background:#FDDDD5;"
                          "border:1px solid #FEB2B2;border-radius:10px;padding:3px 10px;white-space:nowrap")
        else:
            bg         = "#0A2240"
            td_style   = "padding:11px 26px"
            num_bg     = "#00D4AA"
            num_inner  = esc(num_str)
            num_color  = "#0A2240"
            num_fsize  = "11px"
            title_col  = "#FFFFFF"
            pill_style = ("font-size:9px;color:#00D4AA;font-weight:700;background:rgba(0,212,170,0.12);"
                          "border:1px solid rgba(0,212,170,0.2);border-radius:10px;padding:3px 10px;white-space:nowrap")
        return (
            f'\n<!-- BAND {num_str} -->\n'
            f'<tr>\n'
            f'  <td bgcolor="{bg}" style="{td_style}">\n'
            f'    <table width="100%" cellpadding="0" cellspacing="0" border="0"><tr valign="middle">\n'
            f'      <td valign="middle" style="padding-right:11px;width:26px">\n'
            f'        <div style="width:26px;height:26px;background:{num_bg};border-radius:6px;text-align:center;'
            f'line-height:26px;font-size:{num_fsize};font-weight:900;color:{num_color};display:inline-block">{num_inner}</div>\n'
            f'      </td>\n'
            f'      <td valign="middle">\n'
            f'        <span style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:1.4px;color:{title_col}">'
            f'{esc(title_raw)}</span>\n'
            f'      </td>\n'
            f'      <td valign="middle" align="right">\n'
            f'        <span style="{pill_style}">{count_html}</span>\n'
            f'      </td>\n'
            f'    </tr></table>\n'
            f'  </td>\n'
            f'</tr>\n'
        )

    # Dynamic section numbering — only sections actually rendered get a number,
    # so there are never gaps (was showing 01,02,03,05 when declined was empty).
    _sec_ctr = {"n": 0}
    def _sn() -> str:
        _sec_ctr["n"] += 1
        return f"{_sec_ctr['n']:02d}"

    # ── ACTION REQUIRED ───────────────────────────────────────────────────────
    n_crit    = len(crit)
    crit_pill = f"{n_crit} item{'s' if n_crit != 1 else ''} &middot; review &amp; act"
    p.append(_section_band(_sn(), "Action Required", crit_pill))

    p.append('\n<!-- ACTION CARDS -->\n<tr>\n  <td bgcolor="#FFFFFF" style="padding:16px 24px">\n')
    if not crit:
        p.append('    <div style="font-size:12px;color:#A0AEC0;font-style:italic;padding:8px 0 4px;">No critical emails in this window.</div>\n')
    else:
        p.append(_action_grids(crit))
    p.append('  </td>\n</tr>\n')

    # ── RESPONDED (compact) ───────────────────────────────────────────────────
    if resp:
        p.append('\n<!-- RESPONDED -->\n<tr>\n  <td bgcolor="#FFFFFF" style="padding:8px 24px 12px">\n')
        p.append(f'    <div style="font-size:9px;font-weight:700;text-transform:uppercase;letter-spacing:1px;'
                 f'color:#A0AEC0;padding:4px 0 8px;">&#10003; Already Responded ({len(resp)})</div>\n')
        for r in resp:
            m      = r["msg"]
            sender = esc((m.get("from_name") or m.get("from_email", ""))[:30])
            subj   = esc((m.get("subject", ""))[:55])
            when   = esc(_fmt_when(r.get("sent_at")))
            p.append(
                f'    <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border-bottom:1px solid #F4F7FA;padding:7px 0">\n'
                f'      <tr><td style="font-size:11px;color:#4A5568;font-weight:600">{sender}'
                f'<span style="color:#A0AEC0;margin-left:6px">&middot; {subj}</span></td>\n'
                f'      <td align="right" style="font-size:11px;color:#A0AEC0;white-space:nowrap">{when}</td></tr>\n'
                f'    </table>\n'
            )
        p.append('  </td>\n</tr>\n')

    # ── BILLS & CALENDAR ──────────────────────────────────────────────────────
    # Statements are represented ONLY by their calendar event (correct due date).
    # The old separate "bill card" path used the email's received date → showed
    # "today" and duplicated the calendar card, so it is removed.
    cal_count  = len(cal)
    bills_pill = f"{cal_count} item{'s' if cal_count != 1 else ''}"
    p.append(_section_band(_sn(), "Upcoming — Bills, Calendars & Reminders", bills_pill))

    p.append('\n<!-- BILLS ZONE -->\n<tr>\n  <td bgcolor="#FFFFFF" style="padding:16px 24px">\n')
    if not cal:
        p.append('    <div style="font-size:12px;color:#A0AEC0;font-style:italic;padding:8px 0 4px;">No upcoming bills or calendar events detected.</div>\n')
    else:
        all_cards = [_cal_card(ev) for ev in cal]
        p.append(_bills_grid(all_cards))
    p.append('  </td>\n</tr>\n')

    # ── MONEY SPENT (chart always shown, even on ₹0 days) ──────────────────────
    n_txns     = len(txns)
    spend_pill = f"{n_txns} transaction{'s' if n_txns != 1 else ''}"
    p.append(_section_band(_sn(), "Money Spent", spend_pill))

    p.append('\n<!-- SPEND ZONE -->\n<tr>\n  <td bgcolor="#FFFFFF" style="padding:16px 24px">\n')
    p.append(_spend_section(txns, spend, daily_sp, run_dt))
    p.append('  </td>\n</tr>\n')

    # ── DECLINED ──────────────────────────────────────────────────────────────
    if declined:
        dec_count = len(declined)
        dec_pill  = f"{dec_count} failed &middot; no money moved"
        p.append(_section_band(_sn(), "Declined Transactions", dec_pill, red=True))

        p.append('\n<!-- DECLINED ZONE -->\n<tr>\n  <td bgcolor="#FFFFFF" style="padding:14px 24px 18px">\n')
        for t in declined:
            p.append(_declined_row(t))
        p.append('  </td>\n</tr>\n')

    # ── 05 ACCOUNT UPDATES (FYI) ──────────────────────────────────────────────
    # Savings/current-account updates & account statements — informational only,
    # never a calendar event. Surfaced so days aren't silently blank.
    if fyi:
        fyi_pill = f"{len(fyi)} update{'s' if len(fyi) != 1 else ''} &middot; no action"
        p.append(_section_band(_sn(), "Account Updates (FYI)", fyi_pill))
        p.append('\n<!-- FYI ZONE -->\n<tr>\n  <td bgcolor="#FFFFFF" style="padding:14px 24px 18px">\n')
        for f in fyi:
            _summary = esc((f.get("summary") or "")[:160])
            _bank = esc(f.get("bank") or "")
            p.append(
                '    <table width="100%" cellpadding="0" cellspacing="0" border="0" '
                'style="border:1px solid #E2E8F0;border-radius:8px;margin-bottom:8px">\n'
                '      <tr><td style="padding:10px 14px">\n'
                '        <div style="font-size:9px;font-weight:700;letter-spacing:0.5px;'
                'text-transform:uppercase;color:#64748B;margin-bottom:3px">' + (_bank or 'Account') + '</div>\n'
                '        <div style="font-size:12px;color:#334155;line-height:1.45">' + _summary + '</div>\n'
                '      </td></tr>\n'
                '    </table>\n'
            )
        p.append('  </td>\n</tr>\n')

    # ── FOOTER ────────────────────────────────────────────────────────────────
    p.append(
        '\n<!-- FOOTER -->\n'
        '<tr>\n'
        '  <td bgcolor="#0A2240" style="padding:13px 28px">\n'
        '    <table cellpadding="0" cellspacing="0" border="0"><tr valign="middle">\n'
        '      <td valign="middle" style="padding-right:8px">\n'
        '        <div style="width:22px;height:22px;background:#00D4AA;border-radius:4px;text-align:center;'
        'line-height:22px;font-size:8px;font-weight:900;color:#0A2240;display:inline-block">BM</div>\n'
        '      </td>\n'
        '      <td valign="middle"><span style="font-size:10px;color:rgba(255,255,255,0.45)">BOT-Bal Mukund JI</span></td>\n'
        '    </tr></table>\n'
        '  </td>\n'
        '</tr>\n'
    )

    p.append('\n</table><!-- END MAIN CARD -->\n\n</td></tr>\n</table><!-- END OUTER -->\n\n</body>\n</html>')
    return "".join(p)


# ─────────────────────────────────────────────────────────────────────────────
# Component helpers
# ─────────────────────────────────────────────────────────────────────────────

def _ac_card(c: dict) -> str:
    m           = c["msg"]
    summary     = c.get("human_summary") or ""
    action      = c.get("action_required") or ""
    rule_label  = c.get("rule_label") or ""
    sender_name = m.get("from_name") or m.get("from_email", "")
    subject     = m.get("subject") or ""
    when        = _fmt_when(m.get("date"))
    initials    = _initials(sender_name)
    top_bg, top_border, init_bg = _ac_colors(rule_label)

    cta_html = ""
    if action:
        cta_html = (
            f'      <table width="100%" cellpadding="0" cellspacing="0" border="0" '
            f'style="background:#E8FBF7;border:1px solid #9EEADA;border-radius:6px">\n'
            f'        <tr><td style="padding:7px 10px">\n'
            f'          <span style="color:#007A66;font-weight:900;font-size:12px;padding-right:6px">&#8594;</span>'
            f'<span style="font-size:11px;color:#005A4A;font-weight:600">{esc(action)}</span>\n'
            f'        </td></tr>\n'
            f'      </table>\n'
        )

    return (
        f'<table width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="border:1px solid #D8E6F4;border-radius:10px;overflow:hidden">\n'
        f'  <tr>\n'
        f'    <td bgcolor="{top_bg}" style="padding:9px 13px;border-bottom:1px solid {top_border}">\n'
        f'      <table width="100%" cellpadding="0" cellspacing="0" border="0"><tr valign="middle">\n'
        f'        <td valign="middle" width="24" style="padding-right:8px">\n'
        f'          <div style="width:24px;height:24px;background:{init_bg};border-radius:6px;text-align:center;'
        f'line-height:24px;font-size:9px;font-weight:900;color:#fff;display:inline-block">{esc(initials)}</div>\n'
        f'        </td>\n'
        f'        <td valign="middle"><span style="font-size:11px;font-weight:700;color:#1A2744">{esc(sender_name[:35])}</span></td>\n'
        f'        <td valign="middle" align="right"><span style="font-size:9px;color:#A0AEC0">{esc(when)}</span></td>\n'
        f'      </tr></table>\n'
        f'    </td>\n'
        f'  </tr>\n'
        f'  <tr>\n'
        f'    <td bgcolor="#FFFFFF" style="padding:11px 13px">\n'
        f'      <div style="display:inline-block;font-size:8px;font-family:monospace;color:#8896AE;background:#F4F7FA;'
        f'border:1px solid #D8E6F4;border-radius:3px;padding:2px 6px;margin-bottom:7px">{esc(rule_label)}</div>\n'
        f'      <div style="font-size:12px;font-weight:700;color:#0A2240;margin-bottom:5px;line-height:1.4">{esc(subject[:80])}</div>\n'
        f'      <div style="font-size:11px;color:#4A5568;line-height:1.6;margin-bottom:9px">{esc(summary)}</div>\n'
        f'{cta_html}'
        f'    </td>\n'
        f'  </tr>\n'
        f'</table>\n'
    )


def _action_grids(cards: list) -> str:
    """Render cards in 2-col table rows (all visible — no cap)."""
    if not cards:
        return ""
    rows = []
    for i in range(0, len(cards), 2):
        pair   = cards[i:i+2]
        mb     = ' style="margin-bottom:12px"' if i + 2 < len(cards) else ""
        c2_td  = (f'    <td width="50%" style="padding-left:6px">\n{_ac_card(pair[1])}    </td>\n'
                  if len(pair) == 2 else
                  '    <td width="50%">&nbsp;</td>\n')
        rows.append(
            f'<table width="100%" cellpadding="0" cellspacing="0" border="0"{mb}>\n'
            f'  <tr valign="top">\n'
            f'    <td width="50%" style="padding-right:6px">\n{_ac_card(pair[0])}    </td>\n'
            + c2_td
            + f'  </tr>\n</table>\n'
        )
    return "".join(rows)


def _bill_card(b: dict) -> str:
    dt        = b.get("datetime")
    day_num   = dt.strftime("%-d") if dt else "—"
    month_str = dt.strftime("%b %Y").upper() if dt else ""
    due_str   = dt.strftime("%Y-%m-%d") if dt else ""
    countdown = _days_until(due_str)
    bank      = b.get("bank", "")
    last4     = b.get("card_last4", "")
    summary   = b.get("human_summary") or "Statement due payment"
    amount    = _fmt_inr(b.get("amount_inr"))
    return (
        f'<table width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="border:1px solid #D8E6F4;border-radius:10px;overflow:hidden;text-align:center">\n'
        f'  <tr><td bgcolor="#0A2240" style="padding:13px 8px 10px">\n'
        f'    <div style="font-size:28px;font-weight:900;color:#fff;line-height:1;letter-spacing:-1.5px">{esc(day_num)}</div>\n'
        f'    <div style="font-size:9px;text-transform:uppercase;letter-spacing:1px;color:#00D4AA;margin-top:2px">{esc(month_str)}</div>\n'
        f'  </td></tr>\n'
        f'  <tr><td style="padding:10px 10px 12px">\n'
        f'    <div style="font-size:11px;font-weight:700;color:#0A2240;line-height:1.3;margin-bottom:3px">'
        f'{esc(bank)} &middot;&middot;&middot;&middot;{esc(last4)}</div>\n'
        f'    <div style="font-size:9px;color:#A0AEC0;margin-bottom:8px;line-height:1.4">{esc(summary[:60])}</div>\n'
        f'    <div style="font-size:17px;font-weight:900;color:#0A2240;letter-spacing:-0.5px;margin-bottom:3px">{esc(amount)}</div>\n'
        f'    <div style="font-size:9px;color:#8896AE;margin-bottom:7px">{esc(countdown)}</div>\n'
        f'    <span style="display:inline-block;font-size:8px;font-weight:700;color:#006B57;background:#E8FBF7;'
        f'border:1px solid #9EEADA;border-radius:3px;padding:2px 7px">Added to calendar</span>\n'
        f'  </td></tr>\n'
        f'</table>\n'
    )


def _cal_card(ev: dict) -> str:
    due_str    = ev.get("due_date", "")
    countdown  = _days_until(due_str)
    title      = ev.get("title", "")
    amt_val    = ev.get("amount_inr")
    # Subtitle + header colour reflect the event's real nature, instead of
    # always saying "Payment due" (which was wrong for deadlines/reminders).
    event_type = str(ev.get("event_type") or "payment").lower()
    subtitle = {
        "payment":  "Payment due",
        "deadline": "Deadline",
        "action":   "Action required",
        "maturity": "Matures — reinvest or withdraw",
        "reminder": "Reminder",
    }.get(event_type, "Payment due")
    header_color = {
        "payment":  "#0A2240",
        "deadline": "#8B4A00",
        "action":   "#1A4A7A",
        "maturity": "#1A6B3A",
        "reminder": "#1A4A7A",
    }.get(event_type, "#0A2240")
    day_num, month_str = "—", ""
    try:
        dobj      = datetime.strptime(due_str[:10], "%Y-%m-%d")
        day_num   = str(dobj.day)
        month_str = dobj.strftime("%b %Y").upper()
    except Exception:
        pass
    # Only render an amount line when there is a real amount — never show "—".
    amount_html = ""
    if amt_val:
        amount_html = (
            f'    <div style="font-size:17px;font-weight:900;color:#0A2240;'
            f'letter-spacing:-0.5px;margin-bottom:3px">{esc(_fmt_inr(amt_val))}</div>\n'
        )
    return (
        f'<table width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="border:1px solid #D8E6F4;border-radius:10px;overflow:hidden;text-align:center">\n'
        f'  <tr><td bgcolor="{header_color}" style="padding:13px 8px 10px">\n'
        f'    <div style="font-size:28px;font-weight:900;color:#fff;line-height:1;letter-spacing:-1.5px">{esc(day_num)}</div>\n'
        f'    <div style="font-size:9px;text-transform:uppercase;letter-spacing:1px;color:#00D4AA;margin-top:2px">{esc(month_str)}</div>\n'
        f'  </td></tr>\n'
        f'  <tr><td style="padding:10px 10px 12px">\n'
        f'    <div style="font-size:11px;font-weight:700;color:#0A2240;line-height:1.3;margin-bottom:3px">{esc(title)}</div>\n'
        f'    <div style="font-size:9px;color:#A0AEC0;margin-bottom:8px;line-height:1.4">{esc(subtitle)}</div>\n'
        f'{amount_html}'
        f'    <div style="font-size:9px;color:#8896AE;margin-bottom:7px">{esc(countdown)}</div>\n'
        f'    <span style="display:inline-block;font-size:8px;font-weight:700;color:#006B57;background:#E8FBF7;'
        f'border:1px solid #9EEADA;border-radius:3px;padding:2px 7px">Added to calendar</span>\n'
        f'  </td></tr>\n'
        f'</table>\n'
    )


def _bills_grid(cards: list) -> str:
    """Render bill/cal cards in 3-col table rows."""
    if not cards:
        return ""
    rows = []
    for i in range(0, len(cards), 3):
        group = cards[i:i+3]
        while len(group) < 3:
            group.append(None)
        pads  = ["padding-right:8px", "padding:0 4px", "padding-left:8px"]
        cells = []
        for j, card in enumerate(group):
            inner = card if card else "&nbsp;"
            cells.append(f'    <td width="33%" style="{pads[j]}">{inner}</td>\n')
        rows.append(
            f'<table width="100%" cellpadding="0" cellspacing="0" border="0"><tr valign="top">\n'
            + "".join(cells)
            + f'</tr></table>\n'
        )
    return "".join(rows)


def _spend_section(txns: list, spend: float, daily_sp: list, run_dt) -> str:
    rate     = _USD_INR_RATE or 84.0
    run_date = run_dt.strftime("%-d %b %Y")

    tx_rows     = []
    inr_total   = 0.0
    usd_present = False
    usd_inr_sum = 0.0

    for idx, t in enumerate(txns):
        dt       = t.get("datetime")
        when     = dt.strftime("%d %b · %H:%M") if dt else ""
        merchant = t.get("human_summary") or t.get("merchant") or ""
        bank     = t.get("bank", "")
        last4    = t.get("card_last4", "")
        currency = (t.get("amount_currency") or "INR").upper()
        amt_inr  = t.get("amount_inr")
        amt_raw  = t.get("amount_raw")
        initials = _initials(str(merchant)[:20])
        is_last  = (idx == len(txns) - 1)

        if amt_inr is not None:
            inr_total += float(amt_inr)
            amt_html = f'<div style="font-size:13px;font-weight:800;color:#27AE60">{esc(_fmt_inr(amt_inr))}</div>'
        elif amt_raw:
            usd_present = True
            try:
                raw_num = float(_re.sub(r"[^\d.]", "", str(amt_raw)))
                inr_eq  = raw_num * rate
                usd_inr_sum += inr_eq
                amt_str = str(amt_raw).replace(currency, "").strip()
                amt_html = (
                    f'<div style="font-size:11px;font-weight:700;color:#2980B9">{esc(currency)} {esc(amt_str)}</div>'
                    f'<div style="font-size:10px;color:#8896AE;margin-top:1px">&#8776; {esc(_fmt_inr(inr_eq))}</div>'
                )
            except Exception:
                amt_html = f'<div style="font-size:11px;font-weight:700;color:#2980B9">{esc(str(amt_raw))}</div>'
        else:
            amt_html = '<div style="font-size:13px;font-weight:800;color:#27AE60">—</div>'

        border = "" if is_last else "border-bottom:1px solid #F4F7FA"
        tx_rows.append(
            f'<table width="100%" cellpadding="0" cellspacing="0" border="0" style="{border}">\n'
            f'  <tr>\n'
            f'    <td valign="middle" width="32" style="padding-right:10px">\n'
            f'      <div style="width:32px;height:32px;background:#F4F7FA;border:1px solid #D8E6F4;border-radius:8px;'
            f'text-align:center;line-height:32px;font-size:10px;font-weight:800;color:#708098;font-family:monospace;'
            f'display:inline-block">{esc(initials)}</div>\n'
            f'    </td>\n'
            f'    <td valign="middle">\n'
            f'      <div style="font-size:12px;font-weight:700;color:#0A2240">{esc(str(merchant)[:60])}</div>\n'
            f'      <div style="font-size:10px;color:#A0AEC0;margin-top:1px">{esc(when)}&nbsp;'
            f'<span style="background:#F4F7FA;border:1px solid #D8E6F4;border-radius:3px;padding:1px 4px;'
            f'font-size:8px;font-family:monospace;color:#A0AEC0">'
            f'{esc(bank)} &middot;&middot;&middot;&middot;{esc(last4)}</span></div>\n'
            f'    </td>\n'
            f'    <td valign="middle" align="right">{amt_html}</td>\n'
            f'  </tr>\n'
            f'</table>\n'
            f'<div style="height:9px"></div>\n'
        )

    if not tx_rows:
        # Zero-spend day: still show the section (and the chart) with a note.
        tx_rows.append('<div style="font-size:12px;color:#A0AEC0;font-style:italic;padding:4px 0 2px">No card transactions in this window.</div>\n')

    grand_total = inr_total + usd_inr_sum
    rate_note   = ""
    rate_sub    = ""
    if usd_present:
        rate_note = (f'<div style="font-size:9px;color:#A0AEC0;padding:6px 0 0;font-style:italic">'
                     f'Rate: $1 = ₹{rate:.2f} &middot; {esc(run_date)}</div>\n')
        rate_sub  = (f'<div style="font-size:9px;color:rgba(255,255,255,0.35);margin-top:2px">'
                     f'INR spend + USD converted at ₹{rate:.2f}</div>')

    total_val  = _fmt_inr(grand_total or spend)
    total_html = (
        f'<table width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#0A2240" style="border-radius:8px;margin-top:10px">\n'
        f'  <tr><td style="padding:11px 14px">\n'
        f'    <table width="100%" cellpadding="0" cellspacing="0" border="0"><tr valign="middle">\n'
        f'      <td valign="middle">\n'
        f'        <div style="font-size:9px;text-transform:uppercase;letter-spacing:1px;color:rgba(255,255,255,0.45);font-weight:700">Total INR Equivalent</div>\n'
        f'        {rate_sub}\n'
        f'      </td>\n'
        f'      <td valign="middle" align="right">\n'
        f'        <div style="font-size:18px;font-weight:900;color:#00D4AA;letter-spacing:-0.5px">{esc(total_val)}</div>\n'
        f'      </td>\n'
        f'    </tr></table>\n'
        f'  </td></tr>\n'
        f'</table>\n'
    )

    chart_html = _bar_chart(daily_sp, run_dt, rate) if daily_sp else ""

    return (
        f'<table width="100%" cellpadding="0" cellspacing="0" border="0"><tr valign="top">\n'
        f'  <!-- LEFT: Transactions -->\n'
        f'  <td width="55%" style="padding-right:16px">\n'
        f'    <div style="font-size:9px;text-transform:uppercase;letter-spacing:1.2px;color:#A0AEC0;font-weight:700;margin-bottom:10px">Transactions</div>\n'
        + "".join(tx_rows)
        + rate_note
        + total_html
        + f'  </td>\n'
        f'  <!-- RIGHT: Bar chart -->\n'
        f'  <td width="45%" valign="top">\n'
        + (chart_html or "")
        + f'  </td>\n'
        f'</tr></table>\n'
    )


def _bar_chart(daily_sp: list, run_dt, rate: float) -> str:
    """Table-based bar chart. 16px fixed-width bars, vertical-align:bottom."""
    if not daily_sp:
        return ""

    today   = (run_dt.date() if isinstance(run_dt, datetime) else run_dt)
    amounts = [amt for _, amt in daily_sp]
    max_amt = max(amounts, default=1) or 1
    MAX_H   = 58
    n       = len(daily_sp)
    pct     = f"{int(100 / n)}%" if n > 0 else "14%"

    # Month range label
    months_seen: list[str] = []
    for d, _ in daily_sp:
        dobj = _date_obj(d)
        if dobj:
            m = dobj.strftime("%b %Y")
            if m not in months_seen:
                months_seen.append(m)
    month_label = " – ".join(months_seen)

    # Peak label
    peak_label = ""
    if amounts and max(amounts) > 0:
        peak_idx = amounts.index(max(amounts))
        peak_d   = _date_obj(daily_sp[peak_idx][0])
        peak_amt = amounts[peak_idx]
        if peak_d:
            peak_label = f"Peak spend: {peak_d.strftime('%-d %b')} · {_fmt_inr_short(peak_amt)}"

    cells = []
    for d, amt in daily_sp:
        dobj     = _date_obj(d)
        is_today = (dobj == today) if dobj else False
        day_num  = str(dobj.day) if dobj else "?"

        if amt <= 0:
            bar_h   = 2
            bar_col = "#D8E6F4"
            lbl_div = '<div style="font-size:7px;color:#A0AEC0;text-align:center;margin-bottom:2px">&nbsp;</div>'
        else:
            bar_h   = max(4, int(MAX_H * (amt / max_amt)))
            bar_col = "#27AE60" if is_today else "#0A2240"
            short   = f"₹{int(amt/1000)}k" if amt >= 1000 else f"₹{int(amt)}"
            lbl_col = "#27AE60" if is_today else "#A0AEC0"
            fw      = "font-weight:700;" if is_today else ""
            lbl_div = f'<div style="font-size:7px;color:{lbl_col};text-align:center;margin-bottom:2px;{fw}">{esc(short)}</div>'

        day_col = "#27AE60" if is_today else "#A0AEC0"
        day_fw  = "font-weight:700;" if is_today else ""

        cells.append(
            f'<td width="{pct}" valign="bottom" align="center" style="vertical-align:bottom;padding:0 2px">\n'
            f'  {lbl_div}\n'
            f'  <div style="background:{bar_col};width:16px;margin:0 auto;height:{bar_h}px;border-radius:2px 2px 0 0"></div>\n'
            f'  <div style="font-size:7.5px;color:{day_col};text-align:center;margin-top:3px;{day_fw}">{esc(day_num)}</div>\n'
            f'</td>'
        )

    html = (
        f'<div style="font-size:9px;text-transform:uppercase;letter-spacing:1.2px;color:#A0AEC0;font-weight:700;margin-bottom:10px">7-Day Spend Trend</div>\n'
        f'<table width="100%" cellpadding="0" cellspacing="0" border="0" style="height:80px">\n'
        f'  <tr valign="bottom">\n'
        + "\n".join(f"    {c}" for c in cells)
        + f'\n  </tr>\n</table>\n'
    )
    if month_label:
        html += f'<div style="font-size:7px;color:#A0AEC0;text-align:center;margin-top:4px">{esc(month_label)}</div>\n'
    if peak_label:
        html += (
            f'<div style="border-top:1px solid #EBF0F7;margin-top:8px;padding-top:6px">\n'
            f'  <div style="font-size:9px;color:#A0AEC0;text-align:center">{esc(peak_label)}</div>\n'
            f'</div>\n'
        )
    return html


def _declined_row(t: dict) -> str:
    dt     = t.get("datetime")
    when   = dt.strftime("%d %b · %H:%M") if dt else ""
    raw_s  = t.get("human_summary") or ""
    bank   = t.get("bank", "")
    last4  = t.get("card_last4", "")

    display, reason = raw_s, ""
    for sep in (" – ", " — ", " - ", " because of ", " due to ", ": "):
        if sep in raw_s:
            parts   = raw_s.split(sep, 1)
            display = parts[0]
            reason  = parts[1][:80]
            break
    if not display:
        display = f"Declined charge on {bank} ····{last4}"

    amt_inr = t.get("amount_inr")
    amt_raw = t.get("amount_raw")
    amt_str = _fmt_inr(amt_inr) if amt_inr is not None else str(amt_raw or "—")

    why_html = (
        f'<div style="display:inline-block;font-size:9px;font-weight:700;color:#D63031;'
        f'background:#FDDDD5;border:1px solid #FEB2B2;border-radius:4px;padding:2px 8px;margin-top:4px">'
        f'{esc(reason)}</div>'
    ) if reason else ""

    return (
        f'<table width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="border:1px solid #FEB2B2;border-radius:10px;overflow:hidden;margin-bottom:10px">\n'
        f'  <tr>\n'
        f'    <td bgcolor="#D63031" width="8" style="width:8px;background:#D63031">&nbsp;</td>\n'
        f'    <td style="padding:11px 10px">\n'
        f'      <div style="font-size:13px;font-weight:700;color:#1A2744">{esc(display[:150])}</div>\n'
        f'      <div style="font-size:11px;color:#A0AEC0;margin-top:2px">'
        f'{esc(bank)} &middot;&middot;&middot;&middot;{esc(last4)} &middot; {esc(when)}</div>\n'
        f'    </td>\n'
        f'    <td align="right" style="padding:11px 14px">\n'
        f'      <div style="font-size:14px;font-weight:700;color:#A0AEC0;text-decoration:line-through">{esc(amt_str)}</div>\n'
        f'      {why_html}\n'
        f'    </td>\n'
        f'  </tr>\n'
        f'</table>\n'
    )
