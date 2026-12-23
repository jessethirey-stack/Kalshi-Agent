"""Polymarket US data handling, tested against records built from the documented schema.
Run with:  python -m unittest discover tests -v   (no internet needed)
"""
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
import emailer  # noqa: E402
import main  # noqa: E402
import scanner  # noqa: E402
import strategy  # noqa: E402
from ledger import Ledger, is_resolved  # noqa: E402


def soon(days=10):
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


def raw(id="101", q="Will it happen?", yes=0.40, bid=0.39, ask=0.41, status="MARKET_STATUS_OPEN",
        sides=("Yes", "No"), vol=20000, **kw):
    r = {
        "id": id, "slug": f"slug-{id}", "question": q, "description": "Rules text.", "status": status,
        "active": True, "closed": False, "endDate": soon(),
        "bestBidQuote": {"value": str(bid), "currency": "USD"},
        "bestAskQuote": {"value": str(ask), "currency": "USD"},
        "volume24hr": vol, "feeCoefficient": 0.05, "minimumTradeQty": 1,
        "marketSides": [
            {"id": "a", "description": sides[0], "price": str(yes), "long": True, "tradable": True},
            {"id": "b", "description": sides[1], "price": str(round(1 - yes, 4)), "long": False, "tradable": True},
        ],
    }
    r.update(kw)
    return r


class ParsingTests(unittest.TestCase):
    def test_plain_yes_no_market(self):
        m, why = scanner.normalize_us(raw())
        self.assertIsNone(why)
        self.assertEqual((m["venue"], m["id"], m["ref"], m["url"]), ("us", "101", "slug-101", ""))
        self.assertAlmostEqual(m["yes_price"], 0.40)
        self.assertAlmostEqual(m["yes_bid"], 0.39)
        self.assertAlmostEqual(m["yes_ask"], 0.41)
        self.assertAlmostEqual(m["volume_24h"], 20000 * 0.40)      # contracts converted to approx. dollars
        self.assertIsNone(m["liquidity"])
        self.assertAlmostEqual(m["fee_coefficient"], 0.05)
        self.assertTrue(scanner.passes_filters(m))                  # no liquidity figure must not block it

    def test_quotes_for_the_other_side_are_flipped(self):
        # bid/ask given for the NO side (0.59 / 0.61) while YES is priced 0.40
        m, _ = scanner.normalize_us(raw(bid=0.59, ask=0.61))
        self.assertAlmostEqual(m["yes_bid"], 0.39)
        self.assertAlmostEqual(m["yes_ask"], 0.41)

    def test_quotes_that_fit_neither_side_are_skipped(self):
        m, why = scanner.normalize_us(raw(yes=0.40, bid=0.80, ask=0.82))
        self.assertIsNone(m)
        self.assertEqual(why, "quote does not match price")

    def test_team_markets_are_skipped(self):
        m, why = scanner.normalize_us(raw(sides=("Lakers", "Celtics")))
        self.assertIsNone(m)
        self.assertEqual(why, "not a plain Yes/No market")

    def test_prices_in_cents_are_not_guessed_at(self):
        m, why = scanner.normalize_us(raw(yes=43, bid=42, ask=44))
        self.assertIsNone(m)
        self.assertEqual(why, "price units unexpected")

    def test_missing_quotes_are_skipped(self):
        r = raw()
        del r["bestBidQuote"]
        self.assertEqual(scanner.normalize_us(r)[1], "no live quotes")

    def test_non_usd_quotes_are_skipped(self):
        r = raw()
        r["bestAskQuote"]["currency"] = "EUR"
        self.assertEqual(scanner.normalize_us(r)[1], "no live quotes")

    def test_closed_and_halted_markets_are_skipped(self):
        self.assertIn("closed", scanner.normalize_us(raw(closed=True))[1])
        self.assertIn("halted", scanner.normalize_us(raw(status="MARKET_STATUS_HALTED"))[1])
        self.assertIn("resolved", scanner.normalize_us(raw(status="MARKET_STATUS_RESOLVED"))[1])

    def test_untradable_side_is_skipped(self):
        r = raw()
        r["marketSides"][1]["tradable"] = False
        self.assertEqual(scanner.normalize_us(r)[1], "side not tradable")

    def test_garbage_record_does_not_crash(self):
        self.assertIsNotNone(scanner.normalize_us({"id": 1, "marketSides": "oops"})[1])
        self.assertIsNotNone(scanner.normalize_us({})[1])


class TrackingTests(unittest.TestCase):
    def test_resolved_yes_is_settled(self):
        m, _ = scanner.normalize_us(raw(yes=1.0, bid=0.99, ask=1.0, status="MARKET_STATUS_RESOLVED"), tracking=True)
        self.assertTrue(m["closed"])
        self.assertFalse(m["resolved_unclear"])
        self.assertTrue(is_resolved(m))

    def test_resolved_but_unreadable_is_left_open_and_flagged(self):
        m, _ = scanner.normalize_us(raw(yes=0.55, status="MARKET_STATUS_RESOLVED"), tracking=True)
        self.assertTrue(m["resolved_unclear"])
        self.assertFalse(is_resolved(m))

    def test_open_market_is_followed_without_quotes(self):
        r = raw(yes=0.62)
        del r["bestBidQuote"], r["bestAskQuote"]
        m, _ = scanner.normalize_us(r, tracking=True)
        self.assertAlmostEqual(m["yes_price"], 0.62)
        self.assertFalse(is_resolved(m))


class FetchTests(unittest.TestCase):
    def setUp(self):
        self._orig, self._orig_get = scanner._fetch, scanner._get

    def tearDown(self):
        scanner._fetch, scanner._get = self._orig, self._orig_get

    def test_pages_until_empty_and_counts(self):
        pages = {0: [raw("1"), raw("2", sides=("A", "B"))], 2: [raw("3", status="MARKET_STATUS_HALTED")], 3: []}
        scanner._fetch = lambda url, params=None: {"markets": pages.get(params["offset"], [])}
        out = scanner.fetch_candidates_us()
        self.assertEqual([m["id"] for m in out], ["1"])
        st = scanner.SCAN_STATS
        self.assertEqual((st["fetched"], st["usable"], st["source"]), (3, 1, "us"))
        self.assertEqual(st["skipped"], {"not a plain Yes/No market": 1, "status halted": 1})

    def test_api_that_repeats_a_page_does_not_loop_forever(self):
        scanner._fetch = lambda url, params=None: {"markets": [raw("1"), raw("2")]}
        self.assertEqual(len(scanner.fetch_candidates_us()), 2)

    def test_falls_back_when_page_size_is_rejected(self):
        calls = []

        def fake(url, params=None):
            calls.append(dict(params))
            if "limit" in params:
                raise urllib.error.HTTPError(url, 400, "bad limit", None, None)
            return {"markets": [raw("1")] if params["offset"] == 0 else []}
        scanner._fetch = fake
        self.assertEqual(len(scanner.fetch_candidates_us()), 1)
        self.assertTrue(any("limit" in c for c in calls) and any("limit" not in c for c in calls))

    def test_empty_feed_fails_loudly_instead_of_trading_on_nothing(self):
        scanner._fetch = lambda url, params=None: {"markets": []}
        with self.assertRaises(RuntimeError):
            scanner.fetch_candidates_us()

    def test_other_errors_fail_loudly(self):
        def boom(url, params=None):
            raise urllib.error.HTTPError(url, 500, "server", None, None)
        scanner._fetch = boom
        with self.assertRaises(urllib.error.HTTPError):
            scanner.fetch_candidates_us()

    def test_default_source_is_us_and_never_falls_back_to_global(self):
        self.assertEqual(config.MARKET_SOURCE, "us")
        scanner._fetch = lambda url, params=None: (_ for _ in ()).throw(urllib.error.URLError("down"))
        with self.assertRaises(urllib.error.URLError):
            scanner.fetch_candidates()

    def test_follow_up_lookup_uses_the_right_venue(self):
        seen = []
        scanner._fetch = lambda url, params=None: seen.append(url) or {"market": raw("55", yes=0.7)}
        scanner._get = lambda path, params=None: seen.append("GLOBAL" + path) or {}
        self.assertAlmostEqual(scanner.fetch_market("55", "us")["yes_price"], 0.7)
        self.assertEqual(seen, [config.US_BASE + "/v1/market/id/55"])


class LedgerVenueTests(unittest.TestCase):
    def fresh(self):
        return Ledger(os.path.join(tempfile.mkdtemp(), "l.json"))

    def test_us_trade_is_tagged_and_followed_on_us(self):
        m, _ = scanner.normalize_us(raw("7", yes=0.40))
        led = self.fresh()
        cand = {"market": m, "side": "YES", "entry": 0.42, "p_model": 0.55, "edge": 0.13, "stake": 25.0,
                "forecasts": [{"persona": "x", "reasoning": "r"}]}
        pos = led.open_position(cand)
        self.assertEqual((pos["venue"], pos["ref"]), ("us", "slug-7"))
        self.assertIn("us:7", led.held_market_ids())
        asked = []
        led.update_marks(lambda mid, venue: asked.append((mid, venue)) or None, [])
        self.assertEqual(asked, [("7", "us")])

    def test_old_positions_without_a_venue_are_followed_on_global(self):
        led = self.fresh()
        led.d["positions"].append({"id": 1, "market_id": "9", "question": "old", "status": "open",
                                   "stake": 25.0, "shares": 50.0, "mark": 0.5, "side": "YES"})
        asked = []
        led.update_marks(lambda mid, venue: asked.append((mid, venue)) or None, [])
        self.assertEqual(asked, [("9", "global")])
        self.assertIn("global:9", led.held_market_ids())

    def test_same_id_on_two_venues_does_not_collide(self):
        led = self.fresh()
        led.d["positions"].append({"id": 1, "market_id": "9", "status": "open", "stake": 1, "shares": 1, "mark": 0.5})
        m, _ = scanner.normalize_us(raw("9"))
        short, eligible, cooling = scanner.shortlist([m], led.held_market_ids())
        self.assertEqual((len(short), eligible, cooling), (1, 1, 0))   # global:9 is held, us:9 is a different market

    def test_unclear_resolution_is_reported_not_settled(self):
        led = self.fresh()
        m, _ = scanner.normalize_us(raw("7", yes=0.40))
        led.open_position({"market": m, "side": "YES", "entry": 0.42, "p_model": 0.55, "edge": 0.13,
                           "stake": 25.0, "forecasts": []})
        unclear, _ = scanner.normalize_us(raw("7", yes=0.55, status="MARKET_STATUS_RESOLVED"), tracking=True)
        errors = []
        led.update_marks(lambda mid, venue: unclear, errors)
        self.assertEqual(len(led.open_positions()), 1)
        self.assertIn("check it manually", errors[0])


class StrategyAndEmailTests(unittest.TestCase):
    def test_orders_below_the_minimum_size_are_skipped(self):
        m, _ = scanner.normalize_us(raw())
        m["min_qty"] = 1000
        cand = {"market": m, "side": "YES", "entry": 0.42, "edge": 0.3, "kelly": 0.6}
        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.json"))
        trades, notes = strategy.size_trades([cand], led)
        self.assertEqual(trades, [])
        self.assertIn("minimum order size", notes[0])

    def test_email_without_a_web_address_shows_the_market_reference(self):
        import mock
        path = os.path.join(tempfile.mkdtemp(), "l.json")
        mock.DAY = 1
        rep = main.run(mock.markets, mock.fetch_market, mock.research, Ledger(path))
        rep["new_trades"][0].update(url="", ref="slug-xyz", fee_coefficient=0.07)
        rep["open_positions"][0].update(url="", ref="slug-xyz")
        rep["scan_stats"] = {"source": "us", "fetched": 50, "usable": 20, "skipped": {"not a plain Yes/No market": 30}}
        page = emailer.build_html(rep)
        self.assertNotIn("href=''", page)
        self.assertIn("Polymarket US: slug-xyz", page)
        self.assertIn("fee setting for this market: 0.07", page)
        self.assertIn("50 markets fetched, 20 usable", page)
        self.assertIn("slug-xyz", emailer.build_text(rep))

    def test_legacy_global_positions_are_labelled(self):
        import mock
        path = os.path.join(tempfile.mkdtemp(), "l.json")
        mock.DAY = 1
        led = Ledger(path)
        rep = main.run(mock.markets, mock.fetch_market, mock.research, led)
        rep["open_positions"][0].pop("venue", None)
        self.assertIn("not tradable from the US", emailer.build_html(rep))


class RealDataShapeTests(unittest.TestCase):
    """Shapes seen in the first live check (2026-12-07): null 24h volume, reused question text, one-sided books."""

    @staticmethod
    def mls(team, yes, bid, ask, **kw):
        r = raw(id=team, q="Major League Soccer Champion", yes=yes, bid=bid, ask=ask, vol=None, **kw)
        r["volume24hr"] = None
        return r

    def test_null_volume_is_unknown_not_zero(self):
        m, _ = scanner.normalize_us(self.mls("vwh", 0.539, 0.538, 0.539))
        self.assertIsNone(m["volume_24h"])
        self.assertTrue(scanner.passes_filters(m))      # previously rejected everything for "zero volume"

    def test_known_low_volume_is_still_rejected(self):
        m, _ = scanner.normalize_us(raw(vol=10))          # 10 contracts is about $4 of 24h volume
        self.assertFalse(scanner.passes_filters(m))

    def test_one_sided_books_are_skipped(self):
        r = self.mls("x", 0.01, 0.0, 0.01)
        r["bestBidQuote"] = None
        r["marketSides"][1].update(price=None, quote=None)
        self.assertEqual(scanner.normalize_us(r)[1], "no live quotes")

    def test_reused_question_text_is_made_unique(self):
        a = self.mls("vwh", 0.54, 0.53, 0.55, title="Vancouver Whitecaps", subtitle="to win MLS Cup")
        b = self.mls("clt", 0.16, 0.15, 0.17, title="Charlotte FC", subtitle="to win MLS Cup")
        qa, qb = scanner.normalize_us(a)[0]["question"], scanner.normalize_us(b)[0]["question"]
        self.assertNotEqual(qa, qb)
        self.assertIn("Vancouver Whitecaps", qa)
        self.assertEqual(qa, "Major League Soccer Champion - Vancouver Whitecaps - to win MLS Cup")

    def test_subject_name_is_used_when_present(self):
        a = self.mls("vwh", 0.54, 0.53, 0.55, subject={"name": "Vancouver Whitecaps"})
        self.assertIn("Vancouver Whitecaps", scanner.normalize_us(a)[0]["question"])

    def test_market_reference_reaches_the_researchers(self):
        m, _ = scanner.normalize_us(self.mls("vwh", 0.54, 0.53, 0.55))
        self.assertIn("slug-vwh", m["description"])

    def test_shortlist_with_unknown_volumes_prefers_tight_spreads(self):
        wide, _ = scanner.normalize_us(self.mls("wide", 0.50, 0.47, 0.53))      # 6-cent spread
        tight, _ = scanner.normalize_us(self.mls("tight", 0.50, 0.495, 0.505))  # 1-cent spread
        short, eligible, _ = scanner.shortlist([wide, tight], set())
        self.assertEqual([m["id"] for m in short], ["tight", "wide"])

    def test_check_report_is_readable_and_survives_real_shapes(self):
        rows = [self.mls("vwh", 0.539, 0.538, 0.539), self.mls("clt", 0.161, 0.151, 0.161)]
        one = self.mls("uf", 0.01, 0.0, 0.01)
        one["bestBidQuote"] = None
        rows.append(one)
        orig = scanner._fetch
        scanner._fetch = lambda url, params=None: ({"markets": rows} if url.endswith("/v1/markets")
                                                    else {"market": rows[0]})
        try:
            import io
            from contextlib import redirect_stdout
            buf = io.StringIO()
            with redirect_stdout(buf):
                main.check_us(False)
            text = buf.getvalue()
        finally:
            scanner._fetch = orig
        self.assertIn("SUMMARY", text)
        self.assertIn("Usable by the program:        2", text)
        self.assertIn("no live quotes (1)", text)
        self.assertIn("Major League Soccer Champion: YES 0.54", text)
        self.assertIn("TECHNICAL DETAILS FOR CLAUDE", text)
        self.assertNotIn('\n "id"', text)             # no multi-line raw data dumps


class FeeTests(unittest.TestCase):
    def forecasts(self, p):
        return [{"probability": p, "confidence": "high", "reasoning": "r", "persona": n}
                for n in ("a", "b", "c")]

    def test_fee_is_built_into_the_entry_price(self):
        m, _ = scanner.normalize_us(raw(yes=0.40, bid=0.39, ask=0.41))
        cand, why = strategy.evaluate_market(m, self.forecasts(0.55))
        fee = 0.05 * 0.41 * 0.59                        # fee setting x price x (1 - price)
        self.assertAlmostEqual(cand["fee"], fee, places=6)
        self.assertAlmostEqual(cand["entry"], 0.41 + config.SLIPPAGE + fee, places=6)
        self.assertAlmostEqual(cand["edge"], 0.55 - cand["entry"], places=6)

    def test_fee_can_turn_a_marginal_trade_into_a_pass(self):
        m, _ = scanner.normalize_us(raw(yes=0.50, bid=0.49, ask=0.51, feeCoefficient=0.11))
        # 7.5-point raw edge after the 1-cent slippage, but the 11% fee setting takes about 2.75 points back
        cand, why = strategy.evaluate_market(m, self.forecasts(0.585))
        self.assertIsNone(cand)
        self.assertIn("edge only", why)

    def test_no_fee_without_a_fee_setting_or_when_switched_off(self):
        m, _ = scanner.normalize_us(raw())
        m["fee_coefficient"] = None
        self.assertEqual(strategy.fee_per_share(m, 0.5), 0.0)
        m["fee_coefficient"] = 0.11
        config.INCLUDE_FEES = False
        try:
            self.assertEqual(strategy.fee_per_share(m, 0.5), 0.0)
        finally:
            config.INCLUDE_FEES = True

    def test_fee_note_in_email(self):
        t = {"fee_per_share": 0.0275, "fee_coefficient": 0.11}
        self.assertIn("2.8 cents", emailer._fee_note(t))
        self.assertIn("third-party", emailer._fee_note(t))


if __name__ == "__main__":
    unittest.main()
