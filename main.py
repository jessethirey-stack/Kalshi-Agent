"""Daily run: update past trades -> scan -> research -> pick trades -> email.

    python main.py             real run (needs keys; see SETUP.md)
    python main.py --mock      fake data, no cost, tests the email
    python main.py --no-email  real data, but writes the brief to out/brief.html instead
    python main.py --check-kalshi  free check of the Kalshi data feed
    python main.py --check-us  free check of the Polymarket US data feed (no AI, no trades); emails the findings
"""
import argparse
import json
import os
import sys
import traceback
from collections import Counter

import agents
import config
import emailer
import scanner
import strategy
from ledger import Ledger, today


def run(fetch_candidates, fetch_market, research_fn, ledger):
    errors, near_misses, candidates = [], [], []
    scanner.SCAN_STATS.clear()
    agents.reset_usage()

    # 1. Follow up on yesterday's positions and forecasts
    ledger.update_marks(fetch_market, errors)
    ledger.settle_forecasts(fetch_market, errors)

    # 2. Scan and shortlist
    markets = fetch_candidates()
    short, eligible, cooling = scanner.shortlist(markets, ledger.held_market_ids(), ledger.last_looks())

    # 3. Research each shortlisted market, then judge it with fixed rules
    if getattr(research_fn, "prefetch", None):
        research_fn.prefetch(short)  # one half-price batch for everything, if enabled
    for m in short:
        forecasts = research_fn(m)
        c = strategy.consensus(forecasts) if forecasts else None
        if c:
            ledger.record_forecast(m, c["p"])
        cand, why = strategy.evaluate_market(m, forecasts)
        if cand:
            cand["market_yes"] = m["yes_price"]
            candidates.append(cand)
        else:
            near_misses.append(f"{m['question'][:80]}: {why}")

    # 4. Risk gate and paper fills
    trades, gate_notes = strategy.size_trades(candidates, ledger)
    new_trades = []
    for t in trades:
        ledger.open_position(t)
        new_trades.append({
            "question": t["market"]["question"], "url": t["market"]["url"], "ref": t["market"].get("ref", ""),
            "side": t["side"], "stake": t["stake"], "entry": t["entry"], "p_model": t["p_model"],
            "edge": t["edge"], "market_yes": t["market_yes"], "forecasts": t["forecasts"],
            "fee_coefficient": t["market"].get("fee_coefficient"), "fee_per_share": t.get("fee", 0.0),
        })

    ledger.snapshot()
    return {
        "date": today(), "start": ledger.starting_bankroll, "stats": ledger.stats(),
        "new_trades": new_trades, "near_misses": near_misses, "gate_notes": gate_notes,
        "open_positions": ledger.open_positions(), "recent_settled": ledger.recently_settled(),
        "brier": ledger.brier(), "scanned": len(markets), "eligible": eligible,
        "deposits": ledger.d.get("deposits", []), "scan_stats": dict(scanner.SCAN_STATS), "usage": agents.usage_summary(),
        "researched": len(short), "cooling": cooling, "errors": errors,
    }


def deliver(report, send_email):
    if send_email and config.GMAIL_ADDRESS and config.GMAIL_APP_PASSWORD:
        emailer.send(report)
        print(f"Email sent to {config.EMAIL_TO}")
    else:
        os.makedirs("out", exist_ok=True)
        with open("out/brief.html", "w") as f:
            f.write(emailer.build_html(report))
        print("Email not sent (no Gmail details or --no-email). Brief saved to out/brief.html")


def _brief(raw):
    """A short, readable summary of one raw Polymarket US market record."""
    sides = [{"name": s.get("description"), "price": s.get("price"), "long": s.get("long"),
              "tradable": s.get("tradable"), "quote": s.get("quote")} for s in (raw.get("marketSides") or [])]
    return json.dumps({
        "id": raw.get("id"), "slug": raw.get("slug"), "question": str(raw.get("question"))[:90],
        "title": raw.get("title"), "titleShort": raw.get("titleShort"), "subtitle": raw.get("subtitle"),
        "subject": raw.get("subject"), "category": raw.get("category"),
        "sportsMarketType": raw.get("sportsMarketType"), "description": str(raw.get("description"))[:160],
        "status": raw.get("status"), "active": raw.get("active"), "closed": raw.get("closed"),
        "bestBidQuote": raw.get("bestBidQuote"), "bestAskQuote": raw.get("bestAskQuote"),
        "volume24hr": raw.get("volume24hr"), "volume": raw.get("volume"), "volume1wk": raw.get("volume1wk"),
        "endDate": raw.get("endDate"),
        "feeCoefficient": raw.get("feeCoefficient"), "minimumTradeQty": raw.get("minimumTradeQty"),
        "marketSides": sides,
    }, default=str)


def check_us(send_email):
    """Free diagnostic: does the Polymarket US feed look the way the scanner expects? No AI, no trades."""
    lines = [f"POLYMARKET US DATA CHECK - {today()}",
             "(A technical health check, not a daily brief. No trades were made and nothing was saved.)", ""]
    try:
        rows = scanner.fetch_us_page(0)
    except Exception as ex:
        lines += ["RESULT: could not get the Polymarket US market list.", f"Error: {ex!r}", "",
                  "Please send this email to Claude."]
        return _finish_check(lines, send_email)

    usable, skipped = [], Counter()
    for raw in rows:
        m, why = scanner.normalize_us(raw)
        if m:
            usable.append((raw, m))
        else:
            skipped[why] += 1
    passing = [m for _, m in usable if scanner.passes_filters(m)]
    top = lambda counter, n: ", ".join(f"{k} ({v})" for k, v in counter.most_common(n)) or "none"

    lines += [
        "SUMMARY",
        f"  Markets checked (first page): {len(rows)}",
        f"  Usable by the program:        {len(usable)}",
        f"  Skipped:                      {top(skipped, 6)}",
        f"  Passing our filters today:    {len(passing)}",
        f"  Distinct question texts among the usable ones: {len({m['question'] for _, m in usable})} of {len(usable)}",
        "",
        "WHAT THE DATA CONTAINS",
        f"  Status values:  {top(Counter(str(r.get('status')) for r in rows), 5)}",
        f"  Outcome names:  {top(Counter(' / '.join(sorted(str(s.get('description')) for s in (r.get('marketSides') or []))) for r in rows), 8)}",
        f"  Categories:     {top(Counter(str(r.get('category')) for r in rows), 8)}",
        "  Volume figures filled in (usable markets): " + ", ".join(
            f"{k} {sum(1 for raw, _ in usable if raw.get(k) is not None)}/{len(usable)}"
            for k in ("volume24hr", "volume", "volume1wk")),
        "",
        "EXAMPLES THE PROGRAM CAN USE",
    ]
    for raw, m in usable[:6]:
        d = m["days_left"]
        lines.append(f"  - {m['question']}: YES {m['yes_price']:.2f} (bid {m['yes_bid']:.2f} / ask {m['yes_ask']:.2f})"
                     f", {'?' if d is None else round(d)} days left")
    if not usable:
        lines.append("  (none)")
    lines += ["", "EXAMPLES IT SKIPPED"]
    shown = 0
    for raw in rows:
        m, why = scanner.normalize_us(raw)
        if not m and shown < 4:
            lines.append(f"  - {why}: {str(raw.get('question'))[:70]} / {raw.get('title')}")
            shown += 1
    if not shown:
        lines.append("  (none)")

    lines += ["", "FOLLOW-UP LOOKUP TEST (how a held position would be tracked)"]
    if usable:
        try:
            tm = scanner.fetch_market(usable[0][1]["id"], "us")
            lines.append(f"  market {usable[0][1]['id']}: YES price {tm['yes_price']:.2f}, closed={tm['closed']}"
                         if tm else f"  market {usable[0][1]['id']}: lookup returned nothing")
        except Exception as ex:
            lines.append(f"  lookup FAILED: {ex!r}")
    else:
        lines.append("  skipped (no usable market to test with)")

    lines += ["", "TECHNICAL DETAILS FOR CLAUDE (safe to ignore)"]
    for raw, _ in usable[:2]:
        lines.append("  usable: " + _brief(raw))
    shown = 0
    for raw in rows:
        if not scanner.normalize_us(raw)[0] and shown < 2:
            lines.append("  skipped: " + _brief(raw))
            shown += 1
    return _finish_check(lines, send_email)


def check_kalshi(send_email):
    """Free diagnostic for the Kalshi feed: no AI, no trades, nothing saved."""
    import kalshi
    lines = [f"KALSHI DATA CHECK - {today()}",
             "(A technical health check, not a daily brief. No trades were made and nothing was saved.)", ""]
    try:
        series = kalshi.load_series()
        events, cursor = kalshi.fetch_events_page()
    except Exception as ex:
        lines += ["RESULT: could not get the Kalshi market list.", f"Error: {ex!r}", "", "Please send this email to Claude."]
        return _finish_check(lines, send_email, "Kalshi")

    usable, skipped, cats, raw_cats = [], Counter(), Counter(), Counter()
    total = 0
    for ev in events:
        s = series.get(ev.get("series_ticker"), {})
        raw_cats[str(s.get("category") or ev.get("category"))] += 1
        for raw in ev.get("markets") or []:
            total += 1
            m, why = kalshi.normalize_kalshi(raw, ev, s)
            if m:
                usable.append((raw, m))
                cats[m["category"] or "unknown"] += 1
            else:
                skipped[why] += 1
    passing = [m for _, m in usable if scanner.passes_filters(m)]
    short, eligible, _ = scanner.shortlist([m for _, m in usable], set(), {})
    top = lambda counter, n: ", ".join(f"{k} ({v})" for k, v in counter.most_common(n)) or "none"
    lines += [
        "SUMMARY (first page of events only)",
        f"  Series with categories loaded: {len(series)}",
        f"  Events: {len(events)}   Markets: {total}   More pages available: {'yes' if cursor else 'no'}",
        f"  Usable by the program:        {len(usable)}",
        f"  Skipped:                      {top(skipped, 8)}",
        f"  Passing our filters:          {len(passing)}   (shortlist would be {len(short)})",
        f"  Categories of the events:     {top(raw_cats, 10)}",
        f"  Categories of usable markets: {top(cats, 10)}",
        f"  Sports excluded setting:      {sorted(config.EXCLUDE_CATEGORIES) or 'none'}",
        "",
        "EXAMPLES THE PROGRAM CAN USE",
    ]
    for _, m in usable[:6]:
        d = m["days_left"]
        lines.append(f"  - [{m['category']}] {m['question'][:90]}: YES {m['yes_price']:.2f} (bid {m['yes_bid']:.2f} / "
                     f"ask {m['yes_ask']:.2f}), {'?' if d is None else round(d)} days left")
    if not usable:
        lines.append("  (none)")
    lines += ["", "EXAMPLES THAT WOULD MAKE THE SHORTLIST"]
    for m in short[:5]:
        lines.append(f"  - {m['question'][:90]}  ({m['ref']})")
    if not short:
        lines.append("  (none)")
    lines += ["", "FOLLOW-UP LOOKUP TEST (how a held position would be tracked)"]
    if usable:
        try:
            tm = kalshi.fetch_market_kalshi(usable[0][1]["id"])
            lines.append(f"  market {usable[0][1]['id']}: YES price {tm['yes_price']:.2f}, closed={tm['closed']}"
                         if tm else f"  market {usable[0][1]['id']}: lookup returned nothing")
        except Exception as ex:
            lines.append(f"  lookup FAILED: {ex!r}")
    else:
        lines.append("  skipped (no usable market to test with)")
    lines += ["", "TECHNICAL DETAILS FOR CLAUDE (safe to ignore)"]
    for raw, _ in usable[:2]:
        lines.append("  usable: " + json.dumps({k: raw.get(k) for k in (
            "ticker", "event_ticker", "status", "result", "yes_sub_title", "yes_bid_dollars", "yes_ask_dollars",
            "last_price_dollars", "volume_24h_fp", "volume_fp", "close_time", "expected_expiration_time",
            "market_type", "mve_collection_ticker")}, default=str))
    shown = 0
    for ev in events:
        for raw in ev.get("markets") or []:
            if shown < 2 and not kalshi.normalize_kalshi(raw, ev, series.get(ev.get("series_ticker"), {}))[0]:
                lines.append("  skipped: " + json.dumps({k: raw.get(k) for k in (
                    "ticker", "status", "yes_bid_dollars", "yes_ask_dollars", "market_type",
                    "mve_collection_ticker")}, default=str))
                shown += 1
    return _finish_check(lines, send_email, "Kalshi")


def _finish_check(lines, send_email, name="Polymarket US"):
    body = "\n".join(lines)
    print(body)
    if send_email and config.GMAIL_ADDRESS and config.GMAIL_APP_PASSWORD:
        emailer.send_text(f"{name} data check {today()}", body)
        print(f"Email sent to {config.EMAIL_TO}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mock", action="store_true", help="use fake data")
    ap.add_argument("--no-email", action="store_true", help="save brief to out/brief.html instead of emailing")
    ap.add_argument("--check-kalshi", action="store_true", help="check the Kalshi data feed (free, no trades)")
    ap.add_argument("--check-us", action="store_true", help="check the Polymarket US data feed (free, no trades)")
    args = ap.parse_args()

    if args.check_kalshi:
        check_kalshi(not args.no_email)
        return

    if args.check_us:
        check_us(not args.no_email)
        return

    if args.mock:
        import mock
        ledger = Ledger("out/mock_ledger.json")
        if os.path.exists(ledger.path):
            os.remove(ledger.path)
            ledger = Ledger(ledger.path)
        fns = (mock.markets, mock.fetch_market, mock.research)
    else:
        if not config.ANTHROPIC_API_KEY:
            sys.exit("ANTHROPIC_API_KEY is missing. See SETUP.md step 1.")
        import agents
        ledger = Ledger()
        fns = (scanner.fetch_candidates, scanner.fetch_market, agents.research)

    try:
        report = run(*fns, ledger)
        ledger.save()
    except Exception:
        err = traceback.format_exc()
        print(err, file=sys.stderr)
        report = {
            "date": today(), "start": ledger.starting_bankroll, "stats": ledger.stats(), "new_trades": [],
            "near_misses": [], "gate_notes": [], "open_positions": ledger.open_positions(),
            "recent_settled": ledger.recently_settled(), "brier": ledger.brier(), "scanned": 0,
            "eligible": 0, "researched": 0, "errors": [], "failed": err.strip().splitlines()[-1],
        }
        deliver(report, not args.no_email)
        sys.exit(1)

    deliver(report, not args.no_email)


if __name__ == "__main__":
    main()
