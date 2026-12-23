"""Run with:  python -m unittest discover tests -v   (no internet needed)"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
import emailer  # noqa: E402
import main  # noqa: E402
import mock  # noqa: E402
import strategy  # noqa: E402
from ledger import Ledger  # noqa: E402


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "ledger.json")
        mock.DAY = 1

    def day(self, n):
        mock.DAY = n
        led = Ledger(self.path)
        rep = main.run(mock.markets, mock.fetch_market, mock.research, led)
        led.save()
        return rep, led

    def test_day1_only_real_edges_are_traded(self):
        rep, led = self.day(1)
        got = {t["question"]: t for t in rep["new_trades"]}
        self.assertEqual(len(got), 2)
        self.assertEqual(got["Mock: Will the underpriced thing happen?"]["side"], "YES")
        self.assertEqual(got["Mock: Will the overpriced thing happen?"]["side"], "NO")
        for t in rep["new_trades"]:
            self.assertEqual(t["stake"], 25.0)  # capped at 5% of $500
        self.assertAlmostEqual(led.cash, config.STARTING_BANKROLL - 50.0)
        self.assertAlmostEqual(led.equity(), config.STARTING_BANKROLL)
        reasons = " ".join(rep["near_misses"])
        self.assertIn("disagreed", reasons)
        self.assertIn("low confidence", reasons)
        self.assertIn("edge only", reasons)

    def test_day2_settlement_math(self):
        self.day(1)
        rep, led = self.day(2)
        won = [p for p in led.d["positions"] if p["market_id"] == "m1"][0]
        self.assertEqual(won["status"], "settled")
        self.assertAlmostEqual(won["pnl"], 34.52, places=2)       # 25 / 0.42 shares, each pays $1
        self.assertAlmostEqual(led.cash, config.STARTING_BANKROLL + 9.52, places=2)
        still = [p for p in led.d["positions"] if p["market_id"] == "m2"][0]
        self.assertEqual(still["status"], "open")
        self.assertAlmostEqual(still["mark"], 0.40, places=3)     # NO side worth 1 - 0.60
        self.assertAlmostEqual(led.equity(), config.STARTING_BANKROLL + 40.77, places=2)
        st = rep["stats"]
        self.assertEqual((st["wins"], st["losses"]), (1, 0))
        self.assertEqual(st["open_count"], 1)

    def test_held_markets_not_researched_again(self):
        self.day(1)
        mock.DAY = 1
        led = Ledger(self.path)
        short, *_ = main.scanner.shortlist(mock.markets(), led.held_market_ids())
        self.assertNotIn("m1", [m["id"] for m in short])

    def test_forecast_scoring(self):
        led = Ledger(self.path)
        led.d["forecasts"].append({"market_id": "m1", "question": "q", "date": "2026-01-01", "p_model": 0.55,
                                   "p_market": 0.40, "end_date": "2020-01-01T00:00:00Z", "outcome": None})
        mock.DAY = 2
        led.settle_forecasts(mock.fetch_market, [])
        b = led.brier()
        self.assertEqual(b["n"], 1)
        self.assertAlmostEqual(b["model"], 0.2025, places=4)
        self.assertAlmostEqual(b["market"], 0.36, places=4)

    def test_drawdown_halts_new_trades(self):
        led = Ledger(self.path)
        led.d["cash"] = config.STARTING_BANKROLL * 0.6  # down 40%
        mock.DAY = 1
        m = mock.markets()[0]
        cand, _ = strategy.evaluate_market(m, mock.research(m))
        trades, notes = strategy.size_trades([cand], led)
        self.assertEqual(trades, [])
        self.assertIn("halted", notes[0])

    def test_email_renders(self):
        rep, _ = self.day(1)
        rep2, _ = self.day(2)
        for r in (rep, rep2):
            self.assertIn("PAPER TRADING", emailer.build_html(r))
            self.assertIn("POLYMARKET DAILY BRIEF", emailer.build_text(r))
            self.assertIn("Polymarket brief", emailer.subject(r))


class CooldownTests(unittest.TestCase):
    @staticmethod
    def last(days_ago=1, p_market=0.50, left_then=10.0):
        from datetime import datetime, timedelta, timezone
        looked = datetime.now(timezone.utc).date() - timedelta(days=days_ago)
        end = datetime(looked.year, looked.month, looked.day, tzinfo=timezone.utc) + timedelta(days=left_then)
        return {"market_id": "x", "date": looked.isoformat(), "p_market": p_market, "end_date": end.isoformat()}

    @staticmethod
    def mk(price=0.50, days_left=9.0):
        return {"id": "x", "yes_price": price, "days_left": days_left}

    def test_never_researched_is_not_on_cooldown(self):
        self.assertFalse(main.scanner.on_cooldown(self.mk(), None))

    def test_recent_and_unchanged_is_skipped(self):
        self.assertTrue(main.scanner.on_cooldown(self.mk(), self.last(days_ago=1)))
        self.assertTrue(main.scanner.on_cooldown(self.mk(), self.last(days_ago=6)))

    def test_cooldown_expires_after_seven_days(self):
        self.assertFalse(main.scanner.on_cooldown(self.mk(), self.last(days_ago=7)))

    def test_big_price_move_reopens_it(self):
        self.assertFalse(main.scanner.on_cooldown(self.mk(price=0.59), self.last(p_market=0.50)))  # 9 points
        self.assertTrue(main.scanner.on_cooldown(self.mk(price=0.57), self.last(p_market=0.50)))   # 7 points
        self.assertFalse(main.scanner.on_cooldown(self.mk(price=0.41), self.last(p_market=0.50)))  # moves down count too

    def test_entering_final_days_reopens_it_once(self):
        # looked 1 day ago when 4 days remained; now 2.5 days remain: entered the 3-day window, look again
        self.assertFalse(main.scanner.on_cooldown(self.mk(days_left=2.5), self.last(left_then=4.0)))
        # already inside the window when we looked: don't re-research every day
        self.assertTrue(main.scanner.on_cooldown(self.mk(days_left=2.0), self.last(left_then=2.9)))

    def test_shortlist_skips_cooling_markets_and_counts_them(self):
        m = mock._m(1, "Mock: cooldown test", 0.40, 0.39, 0.41)
        looks = {"us:m1": self.last(days_ago=1, p_market=0.40)}
        short, eligible, cooling = main.scanner.shortlist([m], set(), looks)
        self.assertEqual((short, eligible, cooling), ([], 1, 1))
        short, eligible, cooling = main.scanner.shortlist([m], set(), {})
        self.assertEqual(([x["id"] for x in short], eligible, cooling), (["m1"], 1, 0))

    def test_ledger_returns_latest_look_per_market(self):
        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.json"))
        led.d["forecasts"] = [
            {"market_id": "a", "date": "2026-01-01", "p_market": 0.3},
            {"market_id": "a", "date": "2026-01-09", "p_market": 0.4},
            {"market_id": "b", "date": "2026-01-05", "p_market": 0.6},
        ]
        looks = led.last_looks()
        self.assertEqual(looks["global:a"]["date"], "2026-01-09")   # records without a venue count as global
        self.assertEqual(looks["global:b"]["p_market"], 0.6)


class BankrollTests(unittest.TestCase):
    def fresh(self):
        return Ledger(os.path.join(tempfile.mkdtemp(), "l.json"))

    def test_defaults(self):
        self.assertEqual(config.STARTING_BANKROLL, 1500)
        self.assertEqual(config.SIZING_BANKROLL, 500)
        self.assertEqual(config.MAX_TRADE_DOLLARS, 25)

    def test_bets_are_sized_like_the_original_500_dollar_setup(self):
        m = mock._m(1, "Mock: sizing", 0.40, 0.39, 0.41)
        small = {"market": m, "edge": 0.07, "kelly": 0.07 / 0.59}   # 7-point edge at 41c
        big = {"market": m, "edge": 0.30, "kelly": 0.60}            # huge edge: hits the cap
        trades, _ = strategy.size_trades([small], self.fresh())
        self.assertAlmostEqual(trades[0]["stake"], 500 * 0.25 * (0.07 / 0.59), places=2)  # about $14.83
        trades, _ = strategy.size_trades([big], self.fresh())
        self.assertEqual(trades[0]["stake"], 25.0)

    def test_more_capital_lets_more_bets_run_at_once(self):
        m = mock._m(1, "Mock: capacity", 0.40, 0.39, 0.41)
        led = self.fresh()
        led.d["positions"] = [{"status": "open", "stake": 25.0, "shares": 50.0, "mark": 0.5, "market_id": f"p{i}"}
                              for i in range(12)]   # $300 already deployed
        led.d["cash"] = config.STARTING_BANKROLL - 300
        cand = {"market": m, "edge": 0.30, "kelly": 0.60}
        trades, notes = strategy.size_trades([cand], led)
        self.assertEqual(len(trades), 1, notes)   # under the old $500 bankroll this hit the 50% exposure cap

    def test_existing_500_ledger_is_topped_up_once(self):
        path = os.path.join(tempfile.mkdtemp(), "old.json")
        old = {"starting_bankroll": 500, "cash": 450.0, "forecasts": [], "history": [],
               "positions": [{"id": 1, "market_id": "m1", "question": "q", "status": "open",
                              "stake": 50.0, "shares": 100.0, "mark": 0.5}]}
        with open(path, "w") as f:
            json.dump(old, f)
        led = Ledger(path)
        added = config.STARTING_BANKROLL - 500
        self.assertEqual(led.starting_bankroll, config.STARTING_BANKROLL)
        self.assertAlmostEqual(led.cash, 450.0 + added)
        self.assertAlmostEqual(led.equity() - led.starting_bankroll, 0.0)   # profit and loss unchanged
        self.assertEqual(led.d["deposits"][0]["amount"], added)
        led.save()
        again = Ledger(path)   # loading again must not add the money a second time
        self.assertAlmostEqual(again.cash, led.cash)
        self.assertEqual(len(again.d["deposits"]), 1)

    def test_topup_note_appears_in_email(self):
        path = os.path.join(tempfile.mkdtemp(), "old.json")
        with open(path, "w") as f:
            json.dump({"starting_bankroll": 500, "cash": 500.0, "positions": [], "forecasts": [], "history": []}, f)
        mock.DAY = 1
        rep = main.run(mock.markets, mock.fetch_market, mock.research, Ledger(path))
        html = emailer.build_html(rep)
        self.assertIn("added", html)
        self.assertIn("not affected by the top-up", html)


if __name__ == "__main__":
    unittest.main()
