"""Builds the daily brief and sends it through Gmail."""
import html
import smtplib
import ssl
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import config

e = html.escape


def money(x):
    return f"${x:,.2f}"


def signed(x):
    return f"{'+' if x >= 0 else '-'}${abs(x):,.2f}"


def subject(r):
    n = len(r["new_trades"])
    if r.get("failed"):
        return f"{config.BRAND} brief {r['date']}: RUN FAILED"
    return f"{config.BRAND} brief {r['date']}: {n} suggested trade{'s' if n != 1 else ''} | paper P&L {signed(r['stats']['pnl'])}"


def _link(url, text):
    """Link only when we have a verified web address (Polymarket US markets don't have one yet)."""
    return f"<a href='{e(url)}'>{e(text)}</a>" if url else e(text)


def _where(item):
    ref = item.get("ref")
    if ref and not item.get("url"):
        return f" <span style='color:#777;font-size:12px'>({e(config.VENUE_NAME)}: {e(ref)})</span>"
    return ""


def _legacy(item):
    if item.get("venue", "global") == "global":
        return " <span style='color:#a40;font-size:12px'>[global site, not tradable from the US]</span>"
    return ""


def _fee_note(t):
    fc = t.get("fee_coefficient")
    fee = t.get("fee_per_share")
    if fee and fc and config.MARKET_SOURCE == "kalshi":
        return (f"<br><span style='font-size:12px;color:#777'>An estimated Kalshi fee of {fee * 100:.1f} cents per "
                f"contract is already built into the price above (Kalshi's published formula; the exact fee "
                f"depends on the market's series).</span>")
    if fee and fc:
        return (f"<br><span style='font-size:12px;color:#777'>An estimated Polymarket US fee of {fee * 100:.1f} cents "
                f"per contract is already built into the price above (fee setting {fc:g}; the formula is from a "
                f"third-party source and not yet confirmed with Polymarket).</span>")
    if not fc:
        return ""
    return (f"<br><span style='font-size:12px;color:#777'>Polymarket US fee setting for this market: {fc:g} "
            f"(fees are not included in the edge above).</span>")


def _scan_line(ss):
    if not ss:
        return ""
    where = {"us": "Polymarket US", "kalshi": "Kalshi"}.get(ss.get("source"), "the global site")
    skipped = ", ".join(f"{k}: {v}" for k, v in sorted(ss.get("skipped", {}).items(), key=lambda kv: -kv[1])[:6])
    line = f"Source: {where}. {ss.get('fetched', 0)} markets fetched, {ss.get('usable', 0)} usable"
    line += (f"; skipped: {skipped}" if skipped else "") + "."
    if ss.get("categories"):
        line += " Usable by category: " + ", ".join(
            f"{k} {v}" for k, v in sorted(ss["categories"].items(), key=lambda kv: -kv[1])[:8]) + "."
    if ss.get("mode") == "series":
        line += f" Scope: the busiest {ss.get('series_covered')} of {ss.get('series_total')} non-sports series."
    if ss.get("truncated"):
        line += " Note: part of the scan failed or was cut short, so some markets were not seen."
    return line


def build_text(r):
    s = r["stats"]
    out = [f"{config.BRAND.upper()} DAILY BRIEF {r['date']}", "PAPER TRADING - no real money has been traded.", ""]
    if r.get("failed"):
        out += ["Today's run hit a problem:", r["failed"], ""]
    out += [
        f"Paper bankroll: {money(s['equity'])} (started {money(r['start'])}, {signed(s['pnl'])}, {s['roi']:+.1%})",
        f"Cash {money(s['cash'])} | open positions {s['open_count']} | settled record {s['wins']}W-{s['losses']}L | "
        f"realized {signed(s['realized'])} | unrealized {signed(s['unrealized'])}",
        "", f"TODAY'S PREFERRED TRADES ({len(r['new_trades'])})",
    ]
    for t in r["new_trades"]:
        out += [
            f"- BUY {t['side']} {t['question']}",
            f"  stake {money(t['stake'])} at {t['entry']:.2f} | our estimate {t['p_model']:.0%} | edge {t['edge']:.1%}",
            f"  {t['url'] or config.VENUE_NAME + ': ' + str(t.get('ref', ''))}",
        ]
    if not r["new_trades"]:
        out.append("- None cleared the bar today.")
    out += ["", "OPEN POSITIONS"]
    for p in r["open_positions"]:
        tag = " [global site, not tradable from the US]" if p.get("venue", "global") == "global" else ""
        out.append(f"- {p['side']} {p['question']}{tag}: entry {p['entry_price']:.2f}, now {p['mark']:.2f}, "
                   f"{signed(p['shares'] * p['mark'] - p['stake'])}")
    out += ["", "RECENTLY SETTLED"]
    for p in r["recent_settled"]:
        out.append(f"- {'WIN' if p['pnl'] > 0 else 'LOSS'} {signed(p['pnl'])}: {p['question']}")
    if r.get("scan_stats"):
        out += ["", _scan_line(r["scan_stats"])]
    if r.get("usage"):
        out += ["", r["usage"]]
    if r["errors"]:
        out += ["", "WARNINGS"] + [f"- {x}" for x in r["errors"]]
    out += ["", "Not financial advice. Paper results do not guarantee real-money results."]
    return "\n".join(out)


def _row(cells, head=False):
    tag = "th" if head else "td"
    style = "padding:6px 8px;border-bottom:1px solid #ddd;text-align:left;font-size:13px;vertical-align:top"
    return "<tr>" + "".join(f"<{tag} style='{style}'>{c}</{tag}>" for c in cells) + "</tr>"


def _table(head, rows):
    if not rows:
        return "<p style='color:#666'>None.</p>"
    return ("<table style='border-collapse:collapse;width:100%'>" + _row(head, True)
            + "".join(_row(x) for x in rows) + "</table>")


def build_html(r):
    s = r["stats"]
    color = "#1a7f37" if s["pnl"] >= 0 else "#cf222e"
    h = [
        "<div style='font-family:Arial,Helvetica,sans-serif;max-width:720px;margin:auto;color:#222'>",
        f"<h2 style='margin-bottom:4px'>{e(config.BRAND)} Daily Brief</h2><div style='color:#666'>{e(r['date'])}</div>",
        "<div style='background:#fff8c5;border:1px solid #d4a72c;padding:8px 12px;margin:12px 0;border-radius:6px'>"
        "<b>PAPER TRADING</b> &mdash; simulated trades only. No real money has been used.</div>",
    ]
    if r.get("failed"):
        h.append(f"<div style='background:#ffebe9;border:1px solid #cf222e;padding:8px 12px;border-radius:6px'>"
                 f"<b>Today's run hit a problem:</b><br>{e(r['failed'])}</div>")
    h.append(
        f"<h3>Scoreboard</h3><p style='font-size:15px'>Paper bankroll <b>{money(s['equity'])}</b> "
        f"(started {money(r['start'])}) &middot; <span style='color:{color}'><b>{signed(s['pnl'])} ({s['roi']:+.1%})</b></span><br>"
        f"Cash {money(s['cash'])} &middot; {s['open_count']} open &middot; settled record <b>{s['wins']}W-{s['losses']}L</b> "
        f"&middot; realized {signed(s['realized'])} &middot; unrealized {signed(s['unrealized'])}</p>"
    )

    if r.get("deposits"):
        h.append("<p style='font-size:12px;color:#777'>The paper bankroll includes "
                 + ", ".join(f"{money(d['amount'])} added {e(d['date'])}" for d in r["deposits"])
                 + ". Profit and loss are not affected by the top-up.</p>")

    h.append(f"<h3>Today's preferred trades ({len(r['new_trades'])})</h3>")
    if r["new_trades"]:
        for t in r["new_trades"]:
            views = "".join(
                f"<li><i>{e(f['persona'].replace('_', ' '))}</i> &ndash; {f['probability']:.0%} "
                f"({e(f['confidence'])}): {e(f['reasoning'])}</li>" for f in t["forecasts"])
            h.append(
                "<div style='border:1px solid #ddd;border-radius:6px;padding:10px 12px;margin:10px 0'>"
                f"<b>BUY {e(t['side'])}</b> &ndash; {_link(t['url'], t['question'])}{_where(t)}<br>"
                f"Stake <b>{money(t['stake'])}</b> at {t['entry']:.2f} per share &middot; market says "
                f"{t['market_yes']:.0%} YES &middot; our estimate {t['p_model']:.0%} YES &middot; edge {t['edge']:.1%} after costs"
                f"{_fee_note(t)}"
                f"<ul style='margin:6px 0 0 18px;font-size:13px;color:#444'>{views}</ul></div>")
    else:
        h.append("<p>Nothing cleared the bar today. That is normal &mdash; most days there is no real edge, "
                 "and sitting out is a valid result.</p>")
    if r["near_misses"]:
        h.append("<p style='font-size:13px;color:#555'><b>Looked at but passed:</b></p><ul style='font-size:13px;color:#555'>"
                 + "".join(f"<li>{e(x)}</li>" for x in r["near_misses"][:8]) + "</ul>")
    if r["gate_notes"]:
        h.append("<ul style='font-size:13px;color:#555'>" + "".join(f"<li>{e(x)}</li>" for x in r["gate_notes"]) + "</ul>")

    h.append("<h3>Follow-up: open positions</h3>")
    h.append(_table(["Market", "Side", "Entry", "Now", "P&amp;L", "Opened"], [
        [_link(p["url"], p["question"]) + _where(p) + _legacy(p), p["side"], f"{p['entry_price']:.2f}",
         f"{p['mark']:.2f}", signed(p["shares"] * p["mark"] - p["stake"]), p["opened"]]
        for p in r["open_positions"]]))

    h.append("<h3>Follow-up: recently settled (14 days)</h3>")
    h.append(_table(["Market", "Side", "Result", "P&amp;L"], [
        [e(p["question"]), p["side"], "WIN" if p["pnl"] > 0 else "LOSS", signed(p["pnl"])] for p in r["recent_settled"]]))

    h.append("<h3>Is the AI actually any good?</h3>")
    b = r["brier"]
    if b:
        better = "better" if b["model"] < b["market"] else "worse"
        h.append(f"<p>Across {b['n']} resolved forecasts, the agents' error score (Brier, lower is better) was "
                 f"<b>{b['model']:.3f}</b> vs the market's <b>{b['market']:.3f}</b> &mdash; {better} than the crowd. "
                 + ("Too few results to trust yet (want 50+)." if b["n"] < 50 else "") + "</p>")
    else:
        h.append("<p>No forecasts have resolved yet. The scorecard appears once markets we've researched close.</p>")

    h.append(f"<p style='font-size:12px;color:#777'>Scanned {r['scanned']} markets, {r['eligible']} passed filters "
             f"({r.get('cooling', 0)} on cooldown after a recent look), {r['researched']} researched.<br>"
             f"{e(_scan_line(r.get('scan_stats')))}</p>")
    if r.get("usage"):
        h.append(f"<p style='font-size:12px;color:#777'>{e(r['usage'])}</p>")
    if r["errors"]:
        h.append("<p style='font-size:12px;color:#a40'><b>Warnings:</b><br>" + "<br>".join(e(x) for x in r["errors"]) + "</p>")
    h.append("<p style='font-size:11px;color:#999'>Not financial advice. Paper results do not guarantee real-money results.</p></div>")
    return "".join(h)


def _deliver(msg):
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context()) as s:
        s.login(config.GMAIL_ADDRESS, config.GMAIL_APP_PASSWORD)
        s.sendmail(config.GMAIL_ADDRESS, [config.EMAIL_TO], msg.as_string())


def send(r):
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject(r)
    msg["From"] = config.GMAIL_ADDRESS
    msg["To"] = config.EMAIL_TO
    msg.attach(MIMEText(build_text(r), "plain"))
    msg.attach(MIMEText(build_html(r), "html"))
    _deliver(msg)


def send_text(subject_line, body):
    """Plain-text email, used for the Polymarket US data check."""
    msg = MIMEText(body, "plain")
    msg["Subject"] = subject_line
    msg["From"] = config.GMAIL_ADDRESS
    msg["To"] = config.EMAIL_TO
    _deliver(msg)
