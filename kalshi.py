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
import urllib.error
from scanner import _fetch as _plain_fetch, _num, parse_date

BASE_FEE = 0.07   # Kalshi's published taker fee: 0.07 x contracts x price x (1 - price), times the series multiplier


def _fetch(url, params=None, tries=6):
    """Like scanner._fetch, but waits and retries when Kalshi says "too many requests" (429) or has a hiccup."""
    for n in range(tries):
        try:
            return _plain_fetch(url, params)
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or n == tries - 1:
                raise
            wait = e.headers.get("Retry-After") if e.headers else None
            time.sleep(min(float(wait), 60) if wait and str(wait).replace(".", "").isdigit() else min(2 ** n * 2, 60))
        except urllib.error.URLError:
            if n == tries - 1:
                raise
            time.sleep(2 ** n)


def _price(v):
    """Kalshi dollar text -> float between 0 and 1, or None."""
    x = _num(v, None)
    return x if x is not None and 0 <= x <= 1 else None


def load_series():
    """ticker -> {category, fee_multiplier}. Needed to leave sports out, so a failure stops the run."""
    rows = _fetch(f"{config.KALSHI_BASE}/series", {"include_volume": "true"}).get("series") or []
    if not rows:
        raise RuntimeError("Kalshi returned no series list, so sports can't be told apart; stopping rather than guessing")
    return {s.get("ticker"): {"category": s.get("category"), "fee_multiplier": _num(s.get("fee_multiplier"), 1.0),
                              "fee_type": s.get("fee_type"), "volume": _num(s.get("volume_fp"), 0.0)} for s in rows if s.get("ticker")}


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


def series_of(event_ticker):
    """Kalshi event tickers are the series ticker plus a suffix: KXELONMARS-99 -> KXELONMARS."""
    return str(event_ticker or "").rsplit("-", 1)[0]


def windows():
    """Look-ahead split into slices (in days), nearest first, so the markets we care about most are never the
    ones squeezed out when a scan has to stop early."""
    lo, hi = config.MIN_DAYS_LEFT, max(config.KALSHI_CLOSE_WINDOW_DAYS, config.MIN_DAYS_LEFT + 1)
    cuts = sorted({lo, hi} | {d for d in (14, 30, 60) if lo < d < hi})
    return list(zip(cuts[:-1], cuts[1:]))


def fetch_markets_page(cursor=None, window=None):
    """One page (up to 1,000) of markets closing inside a slice of our look-ahead window, combos left out.
    Asking Kalshi for the window directly matters: its full list is mostly markets that resolve years away."""
    now = int(time.time())
    lo, hi = window or (config.MIN_DAYS_LEFT, config.KALSHI_CLOSE_WINDOW_DAYS)
    params = {"limit": 1000, "mve_filter": "exclude",
              "min_close_ts": now + int(lo * 86400), "max_close_ts": now + int(hi * 86400)}
    if cursor:
        params["cursor"] = cursor
    data = _fetch(f"{config.KALSHI_BASE}/markets", params)
    return data.get("markets") or [], data.get("cursor") or ""


def fetch_events_by_ticker(tickers):
    """event_ticker -> event (title etc.), fetched in small groups. Failure just leaves titles blank."""
    out, tickers = {}, sorted(set(tickers))
    for k in range(0, len(tickers), 20):
        try:
            data = _fetch(f"{config.KALSHI_BASE}/events", {"tickers": ",".join(tickers[k:k + 20])})
        except Exception:
            continue
        for ev in data.get("events") or []:
            out[ev.get("event_ticker")] = ev
        time.sleep(0.1)
    return out


def _iter_window(state):
    """Fallback scan: everything closing inside the look-ahead window, in time slices. Sports crowd it out."""
    for win in windows():
        cursor = ""
        for _ in range(config.KALSHI_MAX_PAGES):
            try:
                markets, cursor = fetch_markets_page(cursor, win)
            except Exception:
                state["truncated"] = True
                cursor = ""
                break
            yield from markets
            if not cursor:
                break
            time.sleep(0.6)   # be polite to the public API (Kalshi rate-limits)
        if cursor:
            state["truncated"] = True


def _iter_series(series, state):
    """Main scan: the busiest non-sports series (by all-time contracts traded), fetched one series at a time.
    Sports make up over half of Kalshi, so scanning everything and filtering afterwards never finishes."""
    ranked = sorted((t for t, s in series.items()
                     if s.get("volume", 0) > 0 and str(s.get("category") or "").lower() not in config.EXCLUDE_CATEGORIES),
                    key=lambda t: -series[t]["volume"])
    state["series_total"] = len(ranked)
    ranked = ranked[:config.KALSHI_TOP_SERIES]
    state["series_covered"] = len(ranked)
    errors = 0
    for t in ranked:
        cursor = ""
        for _ in range(5):
            params = {"series_ticker": t, "status": "open", "mve_filter": "exclude", "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            try:
                data = _fetch(f"{config.KALSHI_BASE}/markets", params)
            except Exception:
                errors += 1
                break
            yield from data.get("markets") or []
            cursor = data.get("cursor") or ""
            time.sleep(0.3)
            if not cursor:
                break
    state["series_errors"] = errors
    if ranked and errors > len(ranked) / 4:
        state["truncated"] = True   # too many series failed to load: results are patchy


def fetch_candidates_kalshi(keep=None):
    """`keep`, if given, collects (raw market, reason) pairs for the diagnostic report."""
    series = load_series()
    rows, skipped, fetched, seen = [], Counter(), 0, set()
    state = {"truncated": False}
    use_series = config.KALSHI_SCAN_MODE == "series" and any(s.get("volume", 0) > 0 for s in series.values())
    state["mode"] = "series" if use_series else "window"
    for raw in (_iter_series(series, state) if use_series else _iter_window(state)):
        if raw.get("ticker") in seen:
            continue
        seen.add(raw.get("ticker"))
        fetched += 1
        et = raw.get("event_ticker") or ""
        stub = {"event_ticker": et, "series_ticker": series_of(et)}
        m, why = normalize_kalshi(raw, stub, series.get(stub["series_ticker"], {}))
        if keep is not None:
            keep.append((raw, why))
        if m:
            rows.append((raw, stub, m))
        else:
            skipped[why] += 1
    truncated = state["truncated"]
    if fetched == 0:
        raise RuntimeError("Kalshi returned no markets (the API may have changed or be down)")

    # Only the markets that pass our filters need a proper event title for the researchers.
    keepers = [r for r in rows if scanner.passes_filters(r[2])]
    titles = fetch_events_by_ticker([r[1]["event_ticker"] for r in keepers])
    kept_ids = {id(r) for r in keepers}
    final = [r[2] for r in rows if id(r) not in kept_ids]
    for raw, stub, m in keepers:
        ev = dict(titles.get(stub["event_ticker"]) or {}, **{k: v for k, v in stub.items() if v})
        better, _ = normalize_kalshi(raw, ev, series.get(stub["series_ticker"], {}))
        final.append(better or m)

    cats = Counter(m["category"] or "unknown" for m in final)
    scanner.SCAN_STATS.clear()
    scanner.SCAN_STATS.update(fetched=fetched, usable=len(final), skipped=dict(skipped), source="kalshi",
                              categories=dict(cats), truncated=truncated,
                              **{k: v for k, v in state.items() if k.startswith(("series_", "mode"))})
    return final


def fetch_market_kalshi(ticker):
    data = _fetch(f"{config.KALSHI_BASE}/markets/{ticker}")
    return normalize_kalshi(data.get("market") or {}, tracking=True)[0]
