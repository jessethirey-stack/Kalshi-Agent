"""Paper-trading ledger: a JSON file that remembers every position, every forecast,
and how they turned out. This record is how we decide whether the system works.
"""
import json
import os
from datetime import datetime, timedelta, timezone

import config
from scanner import parse_date


def today():
    return datetime.now(timezone.utc).date().isoformat()


def is_resolved(m):
    return bool(m["closed"]) and (
        m["yes_price"] <= 0.01 or m["yes_price"] >= 0.99 or m.get("resolved_status") == "resolved"
    )


def side_price(side, yes_price):
    return yes_price if side == "YES" else 1 - yes_price


class Ledger:
    def __init__(self, path=None):
        self.path = path or config.LEDGER_PATH
        if os.path.exists(self.path):
            with open(self.path) as f:
                self.d = json.load(f)
        else:
            self.d = {
                "starting_bankroll": config.STARTING_BANKROLL,
                "cash": config.STARTING_BANKROLL,
                "positions": [], "forecasts": [], "history": [],
            }
        self._apply_topup()

    def _apply_topup(self):
        """If the configured bankroll is larger than the ledger's, add the difference as a recorded deposit.
        Profit and loss stay correct: cash and the starting amount both rise by the same figure."""
        target = config.STARTING_BANKROLL
        current = self.d["starting_bankroll"]
        if target > current + 0.005:
            added = round(target - current, 2)
            self.d["cash"] = round(self.d["cash"] + added, 2)
            self.d["starting_bankroll"] = target
            self.d.setdefault("deposits", []).append({"date": today(), "amount": added})

    # ---- basic numbers ----
    @property
    def cash(self):
        return self.d["cash"]

    @property
    def starting_bankroll(self):
        return self.d["starting_bankroll"]

    def open_positions(self):
        return [p for p in self.d["positions"] if p["status"] == "open"]

    def open_cost(self):
        return sum(p["stake"] for p in self.open_positions())

    def held_market_ids(self):
        """Keyed like scanner.market_key(): "us:123". Older records have no venue and count as global."""
        return {f"{p.get('venue', 'global')}:{p['market_id']}" for p in self.open_positions()}

    def equity(self):
        return self.cash + sum(p["shares"] * p["mark"] for p in self.open_positions())

    # ---- trading ----
    def open_position(self, trade):
        m = trade["market"]
        stake = trade["stake"]
        pos = {
            "id": len(self.d["positions"]) + 1,
            "market_id": m["id"], "venue": m.get("venue", "global"), "ref": m.get("ref", ""),
            "question": m["question"], "url": m["url"],
            "side": trade["side"], "entry_price": round(trade["entry"], 4),
            "stake": stake, "shares": stake / trade["entry"],
            "p_model": round(trade["p_model"], 4), "edge": round(trade["edge"], 4),
            "reasoning": " | ".join(f"{f['persona']}: {f['reasoning']}" for f in trade["forecasts"])[:900],
            "opened": today(), "end_date": m["end_date"],
            "status": "open", "mark": round(trade["entry"], 4),
            "payout": None, "pnl": None, "settled": None,
        }
        self.d["cash"] = round(self.d["cash"] - stake, 2)
        self.d["positions"].append(pos)
        return pos

    def update_marks(self, fetch, errors):
        """Refresh prices on open positions; settle any that have resolved."""
        for p in self.open_positions():
            try:
                m = fetch(p["market_id"], p.get("venue", "global"))
            except Exception as e:  # network hiccup: try again tomorrow
                errors.append(f"Could not update '{p['question'][:50]}': {e}")
                continue
            if not m:
                continue
            if m.get("resolved_unclear"):
                errors.append(f"'{p['question'][:50]}' shows as resolved but the result can't be read from the "
                              f"data. Left open; please check it manually.")
                continue
            p["mark"] = round(side_price(p["side"], m["yes_price"]), 4)
            if is_resolved(m):
                payout = round(p["shares"] * p["mark"], 2)
                p.update(status="settled", payout=payout, pnl=round(payout - p["stake"], 2), settled=today())
                self.d["cash"] = round(self.d["cash"] + payout, 2)

    # ---- forecast scorekeeping (traded or not) ----
    def record_forecast(self, m, p_model):
        venue = m.get("venue", "global")
        key = (venue, m["id"], today())
        if any((f.get("venue", "global"), f["market_id"], f["date"]) == key for f in self.d["forecasts"]):
            return
        self.d["forecasts"].append({
            "market_id": m["id"], "venue": venue, "question": m["question"], "date": today(),
            "p_model": round(p_model, 4), "p_market": round(m["yes_price"], 4),
            "end_date": m["end_date"], "outcome": None,
        })

    def settle_forecasts(self, fetch, errors, limit=200):
        cutoff = datetime.now(timezone.utc) + timedelta(days=1)
        checked = 0
        for f in self.d["forecasts"]:
            if f["outcome"] is not None or checked >= limit:
                continue
            end = parse_date(f.get("end_date"))
            if end and end > cutoff:
                continue
            checked += 1
            try:
                m = fetch(f["market_id"], f.get("venue", "global"))
            except Exception as e:
                errors.append(f"Could not check forecast '{f['question'][:50]}': {e}")
                continue
            if m and is_resolved(m):
                f["outcome"] = 1 if m["yes_price"] >= 0.99 else (0 if m["yes_price"] <= 0.01 else "void")

    def last_looks(self):
        """Most recent forecast for each market we have researched (used for the cooldown)."""
        out = {}
        for f in self.d["forecasts"]:  # stored oldest to newest, so later ones overwrite earlier ones
            out[f"{f.get('venue', 'global')}:{f['market_id']}"] = f
        return out

    def brier(self):
        rows = [f for f in self.d["forecasts"] if f["outcome"] in (0, 1)]
        if not rows:
            return None
        n = len(rows)
        return {
            "n": n,
            "model": sum((f["p_model"] - f["outcome"]) ** 2 for f in rows) / n,
            "market": sum((f["p_market"] - f["outcome"]) ** 2 for f in rows) / n,
        }

    # ---- reporting ----
    def stats(self):
        settled = [p for p in self.d["positions"] if p["status"] == "settled"]
        openp = self.open_positions()
        eq = self.equity()
        return {
            "equity": eq,
            "pnl": eq - self.starting_bankroll,
            "roi": (eq - self.starting_bankroll) / self.starting_bankroll,
            "cash": self.cash,
            "open_count": len(openp),
            "wins": sum(1 for p in settled if p["pnl"] > 0),
            "losses": sum(1 for p in settled if p["pnl"] <= 0),
            "realized": sum(p["pnl"] for p in settled),
            "unrealized": sum(p["shares"] * p["mark"] - p["stake"] for p in openp),
        }

    def recently_settled(self, days=14):
        cut = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
        return [p for p in self.d["positions"] if p["status"] == "settled" and p["settled"] >= cut]

    def snapshot(self):
        hist = [h for h in self.d["history"] if h["date"] != today()]
        hist.append({"date": today(), "equity": round(self.equity(), 2)})
        self.d["history"] = hist

    def save(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.path, "w") as f:
            json.dump(self.d, f, indent=2)
