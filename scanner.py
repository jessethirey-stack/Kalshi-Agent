"""Scanner: pulls markets and shortlists them.

By default (config.MARKET_SOURCE = "us") markets come from Polymarket US's public market-data gateway, so every
suggested trade is on a venue a US resident can actually use, priced with that venue's own quotes.
The global (international) Polymarket source is kept for two reasons only: to keep updating paper positions that
were opened on it before the switch on 2026-12-07, and as an emergency switch. Global markets are NOT tradable
from the US. No login or API key is needed for any of this.

The US side is written defensively: if a market's data looks odd (unexpected outcome names, price units, quotes
that don't match), that market is skipped and counted, never guessed at. The counts appear in the daily email.
"""
import json
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import date, datetime, timezone

import config

GAMMA = "https://gamma-api.polymarket.com"

# Filled in by fetch_candidates(): how many markets were fetched, usable, and why the rest were skipped.
SCAN_STATS = {}


# --------------------------------------------------------------------------- plumbing
def _fetch(url, params=None):
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(
        url, headers={"User-Agent": "polymarket-agents/0.2", "Accept": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def _get(path, params=None):
    """Global (international) Gamma API."""
    return _fetch(GAMMA + path, params)


def _loads(v):
    """Gamma returns some lists as JSON text, e.g. '["Yes","No"]'."""
    if isinstance(v, list):
        return v
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return []
    return []


def _num(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def parse_date(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def market_key(m):
    """Unique across venues, because a global id and a US id could be the same number."""
    return f"{m.get('venue', 'global')}:{m['id']}"


# --------------------------------------------------------------------------- global (international) source
def normalize(raw):
    """Turn Polymarket's raw record into a simple dict. Returns None for
    anything that isn't a plain Yes/No market (we only trade those for now)."""
    outcomes = [str(o).strip().lower() for o in _loads(raw.get("outcomes"))]
    prices = [_num(p, None) for p in _loads(raw.get("outcomePrices"))]
    if sorted(outcomes) != ["no", "yes"] or len(prices) != 2 or None in prices:
        return None
    yes_price = prices[outcomes.index("yes")]
    bid = _num(raw.get("bestBid"), 0)
    ask = _num(raw.get("bestAsk"), 0)
    if bid <= 0:
        bid = yes_price
    if ask <= 0:
        ask = yes_price
    end = parse_date(raw.get("endDate"))
    days_left = (end - datetime.now(timezone.utc)).total_seconds() / 86400 if end else None
    slug = raw.get("slug") or ""
    events = raw.get("events") or []
    event_slug = events[0].get("slug") if events and isinstance(events[0], dict) else None
    url = f"https://polymarket.com/event/{event_slug}" if event_slug else f"https://polymarket.com/market/{slug}"
    return {
        "id": str(raw.get("id")),
        "venue": "global",
        "question": raw.get("question") or "(no title)",
        "description": (raw.get("description") or "")[:1500],
        "url": url,
        "yes_price": yes_price,
        "yes_bid": bid,
        "yes_ask": ask,
        "volume_24h": _num(raw.get("volume24hr")),
        "liquidity": _num(raw.get("liquidityNum", raw.get("liquidity"))),
        "one_day_change": _num(raw.get("oneDayPriceChange")),
        "end_date": raw.get("endDate"),
        "days_left": days_left,
        "closed": bool(raw.get("closed")),
        "resolved_status": raw.get("umaResolutionStatus"),
    }


def fetch_candidates_global():
    """Most actively traded open markets on the international site (NOT tradable from the US)."""
    out = []
    for page in range(config.PAGES_TO_SCAN):
        rows = _get("/markets", {
            "active": "true", "closed": "false", "limit": 100,
            "offset": page * 100, "order": "volume24hr", "ascending": "false",
        })
        if not rows:
            break
        for raw in rows:
            m = normalize(raw)
            if m:
                out.append(m)
    SCAN_STATS.clear()
    SCAN_STATS.update(fetched=len(out), usable=len(out), skipped={}, source="global")
    return out


# --------------------------------------------------------------------------- Polymarket US source
def _amount(q):
    """Polymarket US quotes look like {"value": "0.43", "currency": "USD"}. Returns a number or None."""
    if isinstance(q, dict):
        if q.get("currency") not in (None, "", "USD"):
            return None
        q = q.get("value")
    return _num(q, None)


def _orient(yes_price, bid, ask):
    """The docs don't say which outcome bestBidQuote/bestAskQuote describe. Use whichever reading fits the
    YES price; if neither fits, return None so the market is skipped rather than guessed at."""
    def fits(b, a):
        return 0 <= b <= a <= 1 and (b - 0.15) <= yes_price <= (a + 0.15)
    if fits(bid, ask):
        return bid, ask
    if fits(1 - ask, 1 - bid):
        return 1 - ask, 1 - bid
    return None


def _us_question(raw):
    """Polymarket US often reuses one question for many markets ("Major League Soccer Champion" for every team),
    with the team or player held in other fields. Join the distinct pieces so the researchers can tell them apart."""
    subject = raw.get("subject")
    subject_name = None
    if isinstance(subject, dict):
        for key in ("name", "title", "displayName", "shortName", "label"):
            if subject.get(key):
                subject_name = str(subject[key])
                break
    parts, seen = [], set()
    for piece in (raw.get("question"), raw.get("title"), raw.get("subtitle"), subject_name):
        piece = str(piece).strip() if piece else ""
        if piece and piece.lower() not in seen:
            seen.add(piece.lower())
            parts.append(piece)
    return (" - ".join(parts) or "(no title)")[:220]


def _normalize_us(raw, tracking):
    status = str(raw.get("status") or "").upper()
    if not tracking:
        if raw.get("closed") or raw.get("active") is False or raw.get("hidden"):
            return None, "closed or inactive"
        if status and not status.endswith(("OPEN", "UNSPECIFIED")):
            return None, "status " + status.replace("MARKET_STATUS_", "").lower()

    sides = raw.get("marketSides") or []
    by_name = {str(s.get("description") or "").strip().lower(): s for s in sides}
    if len(sides) != 2 or set(by_name) != {"yes", "no"}:
        return None, "not a plain Yes/No market"
    if not tracking and any(s.get("tradable") is False for s in sides):
        return None, "side not tradable"

    yes = by_name["yes"]
    yes_price = _num(yes.get("price"), None)
    if yes_price is None:
        yes_price = _amount(yes.get("quote"))
    if yes_price is None:
        return None, "no price"

    bid = _amount(raw.get("bestBidQuote"))
    ask = _amount(raw.get("bestAskQuote"))
    if tracking:
        if not 0 <= yes_price <= 1:
            return None, "price units unexpected"
        if bid is None or ask is None or not (0 <= bid <= 1 and 0 <= ask <= 1):
            bid = ask = yes_price
        else:
            bid, ask = _orient(yes_price, bid, ask) or (yes_price, yes_price)
    else:
        if bid is None or ask is None:
            return None, "no live quotes"
        if not all(0 <= x <= 1 for x in (yes_price, bid, ask)):
            return None, "price units unexpected"   # e.g. cents instead of dollars: don't guess
        oriented = _orient(yes_price, bid, ask)
        if not oriented:
            return None, "quote does not match price"
        bid, ask = oriented

    end = parse_date(raw.get("endDate"))
    days_left = (end - datetime.now(timezone.utc)).total_seconds() / 86400 if end else None
    resolved = status.endswith("RESOLVED")
    unclear = resolved and 0.01 < yes_price < 0.99      # resolved, but the result can't be read from the price
    return {
        "id": str(raw.get("id")),
        "venue": "us",
        "question": _us_question(raw),
        "description": (f"(Polymarket US market reference: {raw.get('slug')})\n" if raw.get("slug") else "")
                       + (raw.get("description") or "")[:1500],
        "url": "",                                      # no verified public web address for US markets
        "ref": raw.get("slug") or "",
        "yes_price": yes_price,
        "yes_bid": bid,
        "yes_ask": ask,
        # contracts -> approx. dollars. Many US markets report no 24h volume at all: None means "unknown", not zero.
        "volume_24h": None if raw.get("volume24hr") is None else _num(raw.get("volume24hr"), 0.0) * yes_price,
        "volume_total": _num(raw.get("volume"), 0.0) * yes_price,
        "liquidity": None,                              # the US feed doesn't publish this
        "one_day_change": 0.0,
        "end_date": raw.get("endDate"),
        "days_left": days_left,
        "closed": resolved or bool(raw.get("closed")),
        "resolved_status": None,                        # settle only on a clear 0/1 price (see ledger.is_resolved)
        "resolved_unclear": unclear,
        "fee_coefficient": _num(raw.get("feeCoefficient"), None),
        "min_qty": _num(raw.get("minimumTradeQty"), None),
    }, None


def normalize_us(raw, tracking=False):
    """Returns (market, None) or (None, reason it was skipped). tracking=True is the lenient reading used to
    follow positions we already hold (closed/resolved markets are fine there)."""
    try:
        return _normalize_us(raw, tracking)
    except Exception as e:  # one odd record must never break the whole scan
        return None, f"unreadable record ({type(e).__name__})"


def fetch_us_page(offset, limit=100):
    params = {"active": "true", "closed": "false", "offset": offset}
    if limit:
        params["limit"] = limit
    try:
        data = _fetch(config.US_BASE + "/v1/markets", params)
    except urllib.error.HTTPError as e:
        if e.code in (400, 422) and limit:
            return fetch_us_page(offset, None)          # that page size may not be allowed: use the default
        raise
    return data.get("markets") or []


def fetch_candidates_us():
    out, seen, skipped, fetched, offset = [], set(), Counter(), 0, 0
    for _ in range(config.US_MAX_PAGES):
        rows = fetch_us_page(offset)
        if not rows:
            break
        new = 0
        for raw in rows:
            rid = str(raw.get("id"))
            if rid in seen:
                continue
            seen.add(rid)
            new += 1
            fetched += 1
            m, reason = normalize_us(raw)
            if m:
                out.append(m)
            else:
                skipped[reason] += 1
        if new == 0:        # the API ignored our offset and repeated itself
            break
        offset += len(rows)
    SCAN_STATS.clear()
    SCAN_STATS.update(fetched=fetched, usable=len(out), skipped=dict(skipped), source="us")
    if fetched == 0:
        raise RuntimeError("Polymarket US returned no markets (the API may have changed or be down)")
    return out


# --------------------------------------------------------------------------- shared
def fetch_candidates():
    if config.MARKET_SOURCE == "global":
        return fetch_candidates_global()
    if config.MARKET_SOURCE == "kalshi":
        import kalshi
        return kalshi.fetch_candidates_kalshi()
    return fetch_candidates_us()


def fetch_market(market_id, venue="global"):
    """Fresh data for one market (used to update open positions and settle). Positions opened before
    2026-12-07 carry no venue tag and are followed on the global site; new ones are followed on Polymarket US."""
    if venue == "kalshi":
        import kalshi
        return kalshi.fetch_market_kalshi(market_id)
    if venue == "us":
        data = _fetch(f"{config.US_BASE}/v1/market/id/{market_id}")
        m, _ = normalize_us(data.get("market") or {}, tracking=True)
        return m
    return normalize(_get(f"/markets/{market_id}"))


def passes_filters(m):
    if m["closed"]:
        return False
    if m["liquidity"] is not None and m["liquidity"] < config.MIN_LIQUIDITY:
        return False
    if m["volume_24h"] is not None and m["volume_24h"] < config.MIN_VOLUME_24H:
        return False       # an unknown volume (None) is not held against a market; the spread filter still applies
    d = m["days_left"]
    if d is None or d < config.MIN_DAYS_LEFT or d > config.MAX_DAYS_LEFT:
        return False
    if not (config.PRICE_MIN <= m["yes_price"] <= config.PRICE_MAX):
        return False
    if round(m["yes_ask"] - m["yes_bid"], 4) > config.MAX_SPREAD:   # rounded so a 6-cent gap isn't 6.0000001
        return False
    return True


def on_cooldown(m, last):
    """True if we researched this market recently and nothing has changed enough to look again.
    `last` is the most recent forecast record for the market (or None if never researched).

    A market is released from cooldown early in two cases:
      1. its YES price has moved by REVISIT_PRICE_MOVE or more since we last looked (probably news);
      2. it has just entered the final REVISIT_DAYS_LEFT days before resolving (we look once more as it
         enters that window, not every day while inside it).
    """
    if not last:
        return False
    looked_date = date.fromisoformat(last["date"])
    age_days = (datetime.now(timezone.utc).date() - looked_date).days
    if age_days >= config.COOLDOWN_DAYS:
        return False
    if abs(m["yes_price"] - last["p_market"]) >= config.REVISIT_PRICE_MOVE:
        return False
    end = parse_date(last.get("end_date"))
    if end and m["days_left"] is not None and m["days_left"] <= config.REVISIT_DAYS_LEFT:
        looked_dt = datetime(looked_date.year, looked_date.month, looked_date.day, tzinfo=timezone.utc)
        if (end - looked_dt).total_seconds() / 86400 > config.REVISIT_DAYS_LEFT:
            return False
    return True


def shortlist(markets, held_ids, last_looks=None):
    """Returns (markets to research today, how many passed the filters, how many of those were on cooldown).
    `held_ids` and `last_looks` are keyed by market_key() ("us:123")."""
    last_looks = last_looks or {}
    ok = [m for m in markets if passes_filters(m) and market_key(m) not in held_ids]
    fresh = [m for m in ok if not on_cooldown(m, last_looks.get(market_key(m)))]
    # Busiest first; markets with no volume figure are ranked by total volume, then by tightest spread.
    fresh.sort(key=lambda m: (-(m["volume_24h"] or m.get("volume_total") or 0), m["yes_ask"] - m["yes_bid"]))
    # Several markets in one event (e.g. a ladder of price levels) are really one bet: keep the busiest only.
    picked, events = [], set()
    for m in fresh:
        ev = m.get("event")
        if ev and ev in events:
            continue
        events.add(ev)
        picked.append(m)
    return picked[: config.SHORTLIST_SIZE], len(ok), len(ok) - len(fresh)
