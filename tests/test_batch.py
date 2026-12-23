import json, unittest
import agents, config


def mk(i):
    return {"id": f"m{i}", "venue": "us", "question": f"Q{i}", "end_date": "2027-01-01",
            "description": "d", "yes_price": 0.5}


def ok_row(cid, p):
    txt = json.dumps({"probability": p, "confidence": "high", "reasoning": "r"})
    return json.dumps({"custom_id": cid, "result": {"type": "succeeded", "message": {
        "content": [{"type": "text", "text": txt}],
        "usage": {"input_tokens": 1000, "output_tokens": 100, "server_tool_use": {"web_search_requests": 2}}}}})


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.api, self.one, self.cfg = agents._api, agents._one, (config.USE_BATCH, config.BATCH_WAIT_MINUTES)
        config.USE_BATCH = True
        agents.reset_usage(); agents._PREFETCHED.clear()

    def tearDown(self):
        agents._api, agents._one = self.api, self.one
        config.USE_BATCH, config.BATCH_WAIT_MINUTES = self.cfg
        agents._PREFETCHED.clear()

    def fake(self, rows_fn, status="ended"):
        calls = []
        def api(url, payload=None, raw=False):
            calls.append(url)
            if url.endswith("/batches"):
                self.sent = payload["requests"]
                return {"id": "b1", "processing_status": "in_progress"}
            if url.endswith("/cancel"):
                return {}
            if url.endswith("/b1"):
                return {"id": "b1", "processing_status": status, "results_url": "http://r"}
            return "\n".join(rows_fn(self.sent))
        agents._api = api
        return calls

    def test_batch_answers_used_without_live_calls(self):
        self.fake(lambda reqs: [ok_row(r["custom_id"], 0.7) for r in reqs])
        agents._one = lambda m, n: self.fail("live call made")
        import time; orig = time.sleep; time.sleep = lambda s: None
        try:
            agents.prefetch([mk(1), mk(2)])
        finally:
            time.sleep = orig
        f = agents.research(mk(1))
        self.assertEqual(len(f), 3)
        self.assertEqual({x["persona"] for x in f}, set(agents.PERSONAS))
        # half price: 1000 in + 100 out per call at 50%
        self.assertIn("Batch", agents.usage_summary())
        self.assertAlmostEqual(agents.USAGE["token_dollars"], 6 * 0.5 * (1000 * 2 + 100 * 10) / 1e6)

    def test_failed_rows_fall_back_to_live(self):
        self.fake(lambda reqs: [ok_row(r["custom_id"], 0.7) for r in reqs[:2]])
        agents._one = lambda m, n: {"probability": 0.4, "confidence": "high", "reasoning": "", "persona": n}
        import time; orig = time.sleep; time.sleep = lambda s: None
        try:
            agents.prefetch([mk(1)])
        finally:
            time.sleep = orig
        f = agents.research(mk(1))
        self.assertEqual(len(f), 3)
        self.assertEqual(sorted(x["probability"] for x in f), [0.4, 0.7, 0.7])

    def test_timeout_cancels_and_falls_back(self):
        calls = self.fake(lambda reqs: [], status="in_progress")
        config.BATCH_WAIT_MINUTES = 0
        agents._one = lambda m, n: {"probability": 0.4, "confidence": "high", "reasoning": "", "persona": n}
        agents.prefetch([mk(1)])
        self.assertTrue(any(c.endswith("/cancel") for c in calls))
        self.assertEqual(len(agents.research(mk(1))), 3)

    def test_api_error_does_not_stop_run(self):
        def boom(*a, **k): raise OSError("down")
        agents._api = boom
        agents._one = lambda m, n: {"probability": 0.4, "confidence": "high", "reasoning": "", "persona": n}
        agents.prefetch([mk(1)])
        self.assertEqual(len(agents.research(mk(1))), 3)

    def test_off_by_default_path(self):
        config.USE_BATCH = False
        agents._api = lambda *a, **k: self.fail("batch used while off")
        agents.prefetch([mk(1)])

if __name__ == "__main__":
    unittest.main()
