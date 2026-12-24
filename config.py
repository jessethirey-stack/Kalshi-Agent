"""All settings live here. Most can be overridden with environment variables
(on GitHub: Settings > Secrets and variables > Actions > Variables).
"""
import os


def _float(name, default):
    return float(os.environ.get(name) or default)   # blank counts as "not set"


def _int(name, default):
    return int(os.environ.get(name) or default)


# ---- Keys and email (set as GitHub "Secrets", never typed into the code) ----
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL") or "claude-sonnet-5-5"
USE_CACHE = (os.environ.get("USE_CACHE") or "0") == "1"  # prompt caching; 0 turns it off
USE_BATCH = (os.environ.get("USE_BATCH") or "0") == "1"  # 1 = half-price Batch API (same model, answers arrive later)
BATCH_WAIT_MINUTES = _int("BATCH_WAIT_MINUTES", 25)  # then falls back to normal live calls
USE_WEB_SEARCH = (os.environ.get("USE_WEB_SEARCH") or "1") == "1"  # 0 = cheaper, but agents can't read the news

GMAIL_ADDRESS = "".join(os.environ.get("GMAIL_ADDRESS", "").split())   # strips stray spaces/line breaks
GMAIL_APP_PASSWORD = "".join(os.environ.get("GMAIL_APP_PASSWORD", "").split())
EMAIL_TO = os.environ.get("EMAIL_TO") or GMAIL_ADDRESS

# ---- Paper-trading bankroll ----
STARTING_BANKROLL = _float("STARTING_BANKROLL", 1500)  # raised from 500 on 2026-12-07; an existing ledger is topped up automatically
LEDGER_PATH = os.environ.get("LEDGER_PATH", "data/ledger.json")

# ---- Where markets come from ----
# "us" = Polymarket US, the venue a US resident can use, with its own prices (default since 2026-12-07).
# "global" = the international site, which is NOT tradable from the US. Only for emergencies/comparison.
MARKET_SOURCE = (os.environ.get("MARKET_SOURCE") or "us").lower()
US_BASE = os.environ.get("US_BASE") or "https://gateway.polymarket.us"
KALSHI_BASE = os.environ.get("KALSHI_BASE") or "https://api.elections.kalshi.com/trade-api/v2"
KALSHI_MAX_PAGES = _int("KALSHI_MAX_PAGES", 30)    # pages per time slice, 1,000 markets per page
KALSHI_SCAN_MODE = (os.environ.get("KALSHI_SCAN_MODE") or "series").lower()   # "series" (busiest non-sports series) or "window"
KALSHI_TOP_SERIES = _int("KALSHI_TOP_SERIES", 400)   # how many of the busiest non-sports series to scan
KALSHI_CLOSE_WINDOW_DAYS = _int("KALSHI_CLOSE_WINDOW_DAYS", 120)  # only markets closing within this many days are fetched
# Market categories to leave out (lower-case, comma separated). Kalshi starts with sports excluded, because the
# point of the Kalshi test is non-sports markets. Set to "none" to include everything.
EXCLUDE_CATEGORIES = {c.strip().lower() for c in (os.environ.get("EXCLUDE_CATEGORIES") or "sports").split(",")} - {"none", ""}
VENUE_NAME = {"us": "Polymarket US", "kalshi": "Kalshi"}.get(MARKET_SOURCE, "Polymarket")
BRAND = "Kalshi" if MARKET_SOURCE == "kalshi" else "Polymarket"   # names the email
US_MAX_PAGES = _int("US_MAX_PAGES", 10)            # up to about 1,000 US markets scanned per day

# ---- Which markets are even worth looking at ----
MIN_LIQUIDITY = _float("MIN_LIQUIDITY", 5000)      # dollars resting in the market (global only; US doesn't publish it)
MIN_VOLUME_24H = _float("MIN_VOLUME_24H", 1000)    # dollars traded in last 24h
MIN_DAYS_LEFT = _float("MIN_DAYS_LEFT", 1)
MAX_DAYS_LEFT = _float("MAX_DAYS_LEFT", 60)        # money tied up too long = skip
PRICE_MIN = _float("PRICE_MIN", 0.05)              # ignore near-certain outcomes
PRICE_MAX = _float("PRICE_MAX", 0.95)
MAX_SPREAD = _float("MAX_SPREAD", 0.06)            # bid/ask gap; wide = expensive to trade
SHORTLIST_SIZE = _int("SHORTLIST_SIZE", 8)         # markets researched per day (drives AI cost)
PAGES_TO_SCAN = _int("PAGES_TO_SCAN", 4)           # 100 markets per page

# ---- Cooldown: don't re-research the same market day after day ----
COOLDOWN_DAYS = _int("COOLDOWN_DAYS", 7)                # skip a market for this long after researching it...
REVISIT_PRICE_MOVE = _float("REVISIT_PRICE_MOVE", 0.08)  # ...unless its price has moved this much (8 points) since
REVISIT_DAYS_LEFT = _float("REVISIT_DAYS_LEFT", 3)       # ...or it has just come within this many days of resolving

# ---- When to suggest a trade ----
MIN_EDGE = _float("MIN_EDGE", 0.07)                # our probability must beat the price by 7 points, after costs
MAX_DISAGREEMENT = _float("MAX_DISAGREEMENT", 0.15)  # researchers must agree within 15 points
SLIPPAGE = _float("SLIPPAGE", 0.01)                # assume we pay 1 cent worse than the quote
INCLUDE_FEES = (os.environ.get("INCLUDE_FEES") or "1") == "1"   # build the estimated Polymarket US fee into the price

# ---- Risk gate (plain rules, no AI involved) ----
SIZING_BANKROLL = _float("SIZING_BANKROLL", 500)   # bet sizes are worked out as if the bankroll were this much...
KELLY_FRACTION = _float("KELLY_FRACTION", 0.25)    # ...betting a quarter of the "optimal" size...
MAX_TRADE_DOLLARS = _float("MAX_TRADE_DOLLARS", 25)  # ...and never more than $25 on one trade, whatever the bankroll
MIN_TRADE = _float("MIN_TRADE", 5)                 # skip trades smaller than $5
MAX_NEW_TRADES_PER_DAY = _int("MAX_NEW_TRADES_PER_DAY", 4)
MAX_EXPOSURE_PCT = _float("MAX_EXPOSURE_PCT", 0.50)  # at most 50% of bankroll in open positions
MAX_DRAWDOWN = _float("MAX_DRAWDOWN", 0.25)        # stop new trades if bankroll falls 25% below start
