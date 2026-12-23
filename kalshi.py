"""Kalshi market data (public, no login or API key needed for reading).

Turns Kalshi's records into the same market dictionaries the rest of the program already uses,
so the researchers, the edge rules, the risk gate and the ledger work unchanged.

Kalshi facts this relies on (from Kalshi's API documentation):
  * Prices are text dollar amounts such as "0.5600" (yes_bid_dollars, yes_ask_dollars, ...).
  * Volumes are text counts (volume_24h_fp, volume_fp).
  * An event holds one or more markets; a "series" holds events and carries the category and fee settings.
  * A market is settled when its status is "determined" or "finalized" and `result` is "yes" or "no".
Anything missing or odd is skipped rather than guessed at.
"""
import time
from collections import Counter
from datetime import datetime, timezone

import config
import scanner
from scanner import _fetch, _num, parse_date

BASE_FEE = 0.07   # Kalshi's published taker fee: 0.07 x contracts x price x (1 - price), times the series multiplier


def _price(v):
    """Kalshi dollar text -> float between 0 and 1, or None."""
    x = _num(v, None)
    return x if x is not None and 0 <= x <= 1 else None


def load_series():
    """ticker -> {category, fee_multiplier}. Failure is not fatal: we fall back to the event's own category."""
    try:
        rows = _fetch(f"{config.KALSHI_BASE}/series").get("series") or []
    except Exception:
        return {}
    return {s.get("ticker"): {"category": s.get("category"), "fee_multiplier": _num(s.get("fee_multiplier"), 1.0),
                              "fee_type": s.get("fee_type")} for s in rows if s.get("ticker")}


def normalize_kalshi(raw, event=None, series=None, tracking=False):
    """Returns (market, reason). `tracking=True` is for following a market we already hold."""
    event, series = event or {}, series or {}
    status = str(raw.get("status") or "").lower()
    result = str(raw.get("result") or "").lower()

    if raw.get("mve_collection_ticker"):
        return None, "combo market"
    if str(raw.get("market_type") or "binary").lower() != "binary":
        return None, "not a plain Yes/No market"

    settled = status in ("determined", "finalized")
    if not tracking and status not in ("active", "open"):
        return None, "status " + (status or "unknown")

    bid, ask = _price(raw.get("yes_bid_dollars")), _price(raw.get("yes_ask_dollars"))
    last = _price(raw.get("last_price_dollars"))
    if settled:
        # The result decides, not the last traded price.
        if result in ("yes", "no"):
            yes_price = 1.0 if result == "yes" else 0.0
            bid = ask = yes_price
        else:
            yes_price, bid, ask = last if last is not None else 0.5, last or 0.5, last or 0.5
    elif bid is not None and ask is not None and ask > 0 and ask >= bid and not (bid == 0 and ask == 1):
        yes_price = round((bid + ask) / 2, 4)
    elif tracking and last is not None:
        yes_price = bid = ask = last
    else:
        return None, "no live quotes"

    cat = str(series.get("category") or event.get("category") or "").strip()
    if not tracking and cat.lower() in config.EXCLUDE_CATEGORIES:
        return None, f"excluded category: {cat.lower()}"

    # Resolution date: the earlier of the close time and the expected settlement time.
    dates = [d for d in (parse_date(raw.get("close_time")), parse_date(raw.get("expected_expiration_time"))) if d]
    end = min(dates) if dates else None
    days_left = (end - datetime.now(timezone.utc)).total_seconds() / 86400 if end else None

    ticker = str(raw.get("ticker"))
    title, sub = (event.get("title") or raw.get("title") or ticker), (raw.get("yes_sub_title") or raw.get("subtitle") or "")
    question = title if not sub or sub.lower() in title.lower() else f"{title}: {sub}"
    rules = (raw.get("rules_primary") or "")[:1200]
    if raw.get("rules_secondary"):
        rules += "\n" + str(raw["rules_secondary"])[:500]
    mult = series.get("fee_multiplier") or 1.0
    unclear = settled and result not in ("yes", "no")
    sticker = event.get("series_ticker") or ""

    return {
        "id": ticker,
        "venue": "kalshi",
        "question": question,
        "description": f"(Kalshi market {ticker}; event: {event.get('title') or ''})\n{rules}",
        "url": f"https://kalshi.com/markets/{sticker.lower()}" if sticker else "",
        "ref": ticker,
        "event": raw.get("event_ticker") or event.get("event_ticker") or ticker,
        "category": cat,
        "yes_price": yes_price, "yes_bid": bid, "yes_ask": ask,
        # contracts -> approx. dollars (a contract pays $1, so dollars traded ~ contracts x price)
        "volume_24h": None if raw.get("volume_24h_fp") is None else _num(raw.get("volume_24h_fp"), 0.0) * yes_price,
        "volume_total": _num(raw.get("volume_fp"), 0.0) * yes_price,
        "liquidity": None,
        "one_day_change": 0.0,
        "end_date": end.isoformat() if end else None,
        "days_left": days_left,
        "closed": settled,
        "resolved_status": "resolved" if settled and not unclear else None,
        "resolved_unclear": unclear,
        "fee_coefficient": round(BASE_FEE * mult, 5),
        "min_qty": 1.0,
    }, None


def fetch_events_page(cursor=None):
    params = {"status": "open", "with_nested_markets": "true", "limit": 200}
    if cursor:
        params["cursor"] = cursor
    data = _fetch(f"{config.KALSHI_BASE}/events", params)
    return data.get("events") or [], data.get("cursor") or ""


def fetch_candidates_kalshi():
    series = load_series()
    out, skipped, cats, events_n, fetched, cursor = [], Counter(), Counter(), 0, 0, ""
    for _ in range(config.KALSHI_MAX_PAGES):
        events, cursor = fetch_events_page(cursor)
        for ev in events:
            events_n += 1
            s = series.get(ev.get("series_ticker"), {})
            for raw in ev.get("markets") or []:
                fetched += 1
                m, why = normalize_kalshi(raw, ev, s)
                if m:
                    out.append(m)
                    cats[m["category"] or "unknown"] += 1
                else:
                    skipped[why] += 1
        if not cursor:
            break
        time.sleep(0.2)   # be polite to the public API
    scanner.SCAN_STATS.clear()
    scanner.SCAN_STATS.update(fetched=fetched, usable=len(out), skipped=dict(skipped), source="kalshi",
                              events=events_n, categories=dict(cats))
    if fetched == 0:
        raise RuntimeError("Kalshi returned no markets (the API may have changed or be down)")
    return out


def fetch_market_kalshi(ticker):
    data = _fetch(f"{config.KALSHI_BASE}/markets/{ticker}")
    return normalize_kalshi(data.get("market") or {}, tracking=True)[0]
