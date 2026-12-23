"""Fake markets and fake researchers, for testing the pipeline and the email without
any internet, API key, or cost. Run with:  python main.py --mock
"""
DAY = 1  # tests flip this to 2 to simulate the next day


def _m(i, q, yes, bid, ask, closed=False, days=10):
    return {
        "id": f"m{i}", "venue": "us", "question": q, "description": "Resolves YES if the stated event happens.",
        "url": f"https://polymarket.com/market/mock-{i}", "yes_price": yes, "yes_bid": bid, "yes_ask": ask,
        "volume_24h": 50000 - i * 1000, "liquidity": 40000, "one_day_change": 0.0,
        "end_date": "2099-01-01T00:00:00Z", "days_left": days, "closed": closed, "resolved_status": None,
    }


def markets():
    if DAY == 1:
        return [
            _m(1, "Mock: Will the underpriced thing happen?", 0.40, 0.39, 0.41),
            _m(2, "Mock: Will the overpriced thing happen?", 0.70, 0.69, 0.71),
            _m(3, "Mock: Fairly priced coin flip?", 0.50, 0.49, 0.51),
            _m(4, "Mock: Researchers disagree here?", 0.50, 0.49, 0.51),
            _m(5, "Mock: Low-confidence market?", 0.30, 0.29, 0.31),
            _m(6, "Mock: Tiny edge only?", 0.55, 0.54, 0.56),
        ]
    return [_m(7, "Mock: A new day-2 market", 0.25, 0.24, 0.26)]


def fetch_market(market_id, venue="us"):
    if DAY == 1:
        return {x["id"]: x for x in markets()}.get(market_id)
    if market_id == "m1":      # resolves YES: our YES bet wins
        x = _m(1, "Mock: Will the underpriced thing happen?", 1.0, 0.99, 1.0, closed=True)
        return x
    if market_id == "m2":      # still open, moved in our favour
        return _m(2, "Mock: Will the overpriced thing happen?", 0.60, 0.59, 0.61)
    return None


_VIEWS = {
    "m1": [(0.55, "high"), (0.55, "medium"), (0.55, "medium")],
    "m2": [(0.50, "high"), (0.50, "medium"), (0.50, "medium")],
    "m3": [(0.52, "medium"), (0.52, "medium"), (0.52, "medium")],
    "m4": [(0.20, "high"), (0.60, "high"), (0.50, "medium")],
    "m5": [(0.60, "low"), (0.60, "low"), (0.60, "medium")],
    "m6": [(0.58, "medium"), (0.58, "medium"), (0.58, "medium")],
    "m7": [(0.25, "medium"), (0.25, "medium"), (0.25, "medium")],
}
_NAMES = ["news_analyst", "base_rate", "skeptic"]


def research(m):
    return [
        {"persona": n, "probability": p, "confidence": c, "reasoning": f"Mock reasoning from {n}."}
        for n, (p, c) in zip(_NAMES, _VIEWS[m["id"]])
    ]
