import json, os, tempfile, unittest
from datetime import datetime, timedelta, timezone
import config, kalshi, scanner, strategy
from ledger import Ledger


def mkt(**kw):
    d = {"ticker": "KXFOO-1", "event_ticker": "KXFOO", "status": "active", "market_type": "binary",
         "yes_bid_dollars": "0.4000", "yes_ask_dollars": "0.4400", "last_price_dollars": "0.4200",
         "volume_24h_fp": "5000.00", "volume_fp": "20000.00", "yes_sub_title": "Above 3%",
         "close_time": (datetime.now(timezone.utc) + timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ"), "rules_primary": "Resolves yes if X."}
    d.update(kw)
    return d

EV = {"event_ticker": "KXFOO", "series_ticker": "KXFOO", "title": "Will inflation be high?"}


class KalshiTests(unittest.TestCase):
    def test_normal_market(self):
        m, why = kalshi.normalize_kalshi(mkt(), EV, {"category": "Economics", "fee_multiplier": 1.0})
        self.assertIsNone(why)
        self.assertEqual(m["venue"], "kalshi")
        self.assertAlmostEqual(m["yes_price"], 0.42)
        self.assertAlmostEqual(m["yes_ask"], 0.44)
        self.assertAlmostEqual(m["volume_24h"], 5000 * 0.42)
        self.assertEqual(m["fee_coefficient"], 0.07)
        self.assertIn("Above 3%", m["question"])
        self.assertIn("Resolves yes", m["description"])
        self.assertFalse(m["closed"])

    def test_skips(self):
        for raw, expect in [(mkt(mve_collection_ticker="X"), "combo"), (mkt(market_type="scalar"), "Yes/No"),
                            (mkt(status="closed"), "status"), (mkt(yes_bid_dollars="0.0000", yes_ask_dollars="1.0000"), "quotes"),
                            (mkt(yes_ask_dollars=None), "quotes")]:
            m, why = kalshi.normalize_kalshi(raw, EV, {})
            self.assertIsNone(m)
            self.assertIn(expect, why)

    def test_sports_excluded_but_still_trackable(self):
        m, why = kalshi.normalize_kalshi(mkt(), EV, {"category": "Sports"})
        self.assertIsNone(m); self.assertIn("sports", why)
        m, _ = kalshi.normalize_kalshi(mkt(), EV, {"category": "Sports"}, tracking=True)
        self.assertIsNotNone(m)

    def test_settlement(self):
        for res, price in (("yes", 1.0), ("no", 0.0)):
            m, _ = kalshi.normalize_kalshi(mkt(status="finalized", result=res, last_price_dollars="0.5"), EV, {}, tracking=True)
            self.assertEqual(m["yes_price"], price)
            from ledger import is_resolved
            self.assertTrue(is_resolved(m))
        m, _ = kalshi.normalize_kalshi(mkt(status="determined", result="scalar"), EV, {}, tracking=True)
        self.assertTrue(m["resolved_unclear"])
        m, _ = kalshi.normalize_kalshi(mkt(status="closed", last_price_dollars="0.99"), EV, {}, tracking=True)
        from ledger import is_resolved
        self.assertFalse(is_resolved(m))   # closed but not yet determined: wait for the result

    def test_fee_multiplier(self):
        m, _ = kalshi.normalize_kalshi(mkt(), EV, {"fee_multiplier": 0.5})
        self.assertAlmostEqual(m["fee_coefficient"], 0.035)
        self.assertAlmostEqual(strategy.fee_per_share(m, 0.5), 0.035 * 0.25, places=4)

    def test_shortlist_one_per_event(self):
        ms = []
        for i, vol in enumerate(("9000", "8000", "7000")):
            m, _ = kalshi.normalize_kalshi(mkt(ticker=f"KXFOO-{i}", volume_24h_fp=vol), EV, {})
            ms.append(m)
        other = dict(EV, event_ticker="KXBAR")
        m, _ = kalshi.normalize_kalshi(mkt(ticker="KXBAR-1", event_ticker="KXBAR", volume_24h_fp="100000"), other, {})
        ms.append(m)
        short, _, _ = scanner.shortlist(ms, set(), {})
        self.assertEqual(sorted(x["event"] for x in short), ["KXBAR", "KXFOO"])
        self.assertEqual([x["id"] for x in short if x["event"] == "KXFOO"], ["KXFOO-0"])

    def test_fetch_candidates_and_dispatch(self):
        old = kalshi._fetch, config.MARKET_SOURCE
        calls = []
        pages = {None: ([mkt(), mkt(ticker="S-1", event_ticker="KXSP-1"), mkt(ticker="KXFOO-2")], "c2"),
                 "c2": ([mkt(ticker="KXFOO-3")], "")}
        def fake(url, params=None):
            calls.append((url, params))
            if url.endswith("/series"):
                return {"series": [{"ticker": "KXFOO", "category": "Economics", "fee_multiplier": 1},
                                   {"ticker": "KXSP", "category": "Sports"}]}
            if url.endswith("/markets"):
                self.assertEqual(params["mve_filter"], "exclude")
                self.assertGreater(params["max_close_ts"], params["min_close_ts"])
                ev, cur = pages[params.get("cursor")]
                return {"markets": ev, "cursor": cur}
            if url.endswith("/events"):
                return {"events": [dict(EV, event_ticker="KXFOO")]}
            if "/markets/" in url:
                return {"market": mkt(status="finalized", result="yes")}
        kalshi._fetch = fake
        config.MARKET_SOURCE = "kalshi"
        orig_sleep = kalshi.time.sleep; kalshi.time.sleep = lambda s: None
        try:
            out = scanner.fetch_candidates()
            self.assertEqual(len(out), 3)               # the Sports series market was excluded
            self.assertEqual(scanner.SCAN_STATS["source"], "kalshi")
            self.assertEqual(scanner.SCAN_STATS["fetched"], 4)
            self.assertEqual(scanner.SCAN_STATS["skipped"], {"excluded category: sports": 1})
            # the event title was fetched for markets that passed the filters
            self.assertTrue(all(m["question"].startswith("Will inflation be high?") for m in out))
            self.assertTrue(scanner.fetch_market("KXFOO-1", "kalshi")["closed"])
        finally:
            kalshi._fetch, config.MARKET_SOURCE = old
            kalshi.time.sleep = orig_sleep

    def test_retries_on_429(self):
        import urllib.error
        n = {"c": 0}
        def flaky(url, params=None):
            n["c"] += 1
            if n["c"] < 3:
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
            return {"ok": 1}
        old, osl = kalshi._plain_fetch, kalshi.time.sleep
        kalshi._plain_fetch, kalshi.time.sleep = flaky, lambda s: None
        try:
            self.assertEqual(kalshi._fetch("http://x"), {"ok": 1})
            self.assertEqual(n["c"], 3)
        finally:
            kalshi._plain_fetch, kalshi.time.sleep = old, osl

    def test_series_mode_scans_busiest_non_sports_series(self):
        old, osl = kalshi._fetch, kalshi.time.sleep
        asked = []
        def fake(url, params=None):
            if url.endswith("/series"):
                self.assertEqual(params.get("include_volume"), "true")
                return {"series": [{"ticker": "KXBIG", "category": "Economics", "volume_fp": "900"},
                                   {"ticker": "KXSMALL", "category": "Economics", "volume_fp": "5"},
                                   {"ticker": "KXGAME", "category": "Sports", "volume_fp": "99999"},
                                   {"ticker": "KXDEAD", "category": "Economics", "volume_fp": "0"}]}
            if url.endswith("/markets"):
                asked.append(params["series_ticker"])
                self.assertEqual(params["status"], "open")
                t = params["series_ticker"]
                return {"markets": [mkt(ticker=f"{t}-1", event_ticker=f"{t}-A"), mkt(ticker=f"{t}-2", event_ticker=f"{t}-B")], "cursor": ""}
            if url.endswith("/events"):
                return {"events": []}
        kalshi._fetch, kalshi.time.sleep = fake, lambda s: None
        top = config.KALSHI_TOP_SERIES
        try:
            config.KALSHI_TOP_SERIES = 1
            out = kalshi.fetch_candidates_kalshi()
            self.assertEqual(asked, ["KXBIG"])           # busiest non-sports only; sports and zero-volume ignored
            self.assertEqual(len(out), 2)
            ss = scanner.SCAN_STATS
            self.assertEqual((ss["mode"], ss["series_covered"], ss["series_total"]), ("series", 1, 2))
            self.assertFalse(ss["truncated"])
        finally:
            kalshi._fetch, kalshi.time.sleep, config.KALSHI_TOP_SERIES = old, osl, top

    def test_series_of(self):
        self.assertEqual(kalshi.series_of("KXELONMARS-99"), "KXELONMARS")
        self.assertEqual(kalshi.series_of("KXA-B-C"), "KXA-B")


if __name__ == "__main__":
    unittest.main()
