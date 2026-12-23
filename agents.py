"""Researcher agents: three differently-minded Claude analysts each estimate the
probability that a market resolves YES. They only forecast; they never place trades.
"""
import json
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import config

API_URL = "https://api.anthropic.com/v1/messages"

COMMON = (
    "You are a forecasting analyst for prediction markets. Estimate the probability that the "
    "question resolves YES. Read the resolution rules carefully; many markets are decided by "
    "their exact wording. Be calibrated: avoid 0% and 100%, and say 'low' confidence when you "
    "lack good information. Your training data is out of date, so use web search for recent "
    "developments when it is available. "
    'Finish with ONLY a JSON object: {"probability": <0.01-0.99>, "confidence": "low|medium|high", '
    '"reasoning": "<under 60 words>"}'
)

# Running tally of what the day's AI calls used, so the email can show the real cost.
USAGE = {"calls": 0, "input": 0, "output": 0, "cache_write": 0, "cache_read": 0, "searches": 0,
         "token_dollars": 0.0, "batched": 0}
_lock = threading.Lock()
# $ per million tokens (Sonnet 5.5 list prices; cache write 1.25x, cache read 0.05x) and $ per search.
PRICE_IN, PRICE_OUT, PRICE_SEARCH = 2.0, 10.0, 0.01


def reset_usage():
    with _lock:
        for k in USAGE:
            USAGE[k] = 0


def _record(resp, factor=1.0):
    """factor 0.5 for Batch API results (half price)."""
    u = resp.get("usage") or {}
    with _lock:
        USAGE["token_dollars"] += factor * ((u.get("input_tokens") or 0) * PRICE_IN
                                            + (u.get("output_tokens") or 0) * PRICE_OUT
                                            + (u.get("cache_creation_input_tokens") or 0) * PRICE_IN * 1.25
                                            + (u.get("cache_read_input_tokens") or 0) * PRICE_IN * 0.05) / 1e6
        USAGE["batched"] += 1 if factor < 1 else 0
        USAGE["calls"] += 1
        USAGE["input"] += u.get("input_tokens") or 0
        USAGE["output"] += u.get("output_tokens") or 0
        USAGE["cache_write"] += u.get("cache_creation_input_tokens") or 0
        USAGE["cache_read"] += u.get("cache_read_input_tokens") or 0
        USAGE["searches"] += (u.get("server_tool_use") or {}).get("web_search_requests") or 0


def usage_summary():
    """Plain-English usage line with an estimated dollar cost (an estimate, not a bill)."""
    u = dict(USAGE)
    if not u["calls"]:
        return ""
    cost = u["token_dollars"] + u["searches"] * PRICE_SEARCH
    mode = f" ({u['batched']} via half-price Batch API)" if u["batched"] else ""
    return (f"AI usage today: {u['calls']} calls{mode}, {u['searches']} web searches (${u['searches'] * PRICE_SEARCH:.2f}), "
            f"{u['input']:,} input / {u['output']:,} output tokens, cache wrote {u['cache_write']:,} / "
            f"read {u['cache_read']:,}. Estimated cost ${cost:.2f} (Sonnet list prices; check your dashboard for the real bill).")


PERSONAS = {
    "news_analyst": {
        "system": COMMON + " Your angle: the latest news and developments, and what the evidence "
                           "currently says. You are NOT told the market price, so form your own view.",
        "sees_price": False,
    },
    "base_rate": {
        "system": COMMON + " Your angle: reference classes and historical base rates for similar "
                           "events, adjusted modestly for specifics. You are NOT told the market price.",
        "sees_price": False,
    },
    "skeptic": {
        "system": COMMON + " Your angle: assume the market price reflects real information and "
                           "ask what the crowd might know that you do not. Only move far from the "
                           "market price if you have concrete evidence.",
        "sees_price": True,
    },
}


def _post(payload):
    req = urllib.request.Request(
        API_URL,
        data=json.dumps(payload).encode(),
        headers={
            "content-type": "application/json",
            "x-api-key": config.ANTHROPIC_API_KEY,
            "anthropic-version": "2023-06-01",
        },
    )
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.load(r)


def _payload(system, user):
    payload = {
        "model": config.CLAUDE_MODEL,
        "max_tokens": 1200,
        "system": system,
        "messages": [{"role": "user", "content": user}],
    }
    if config.USE_CACHE:
        payload["cache_control"] = {"type": "ephemeral"}  # automatic prompt caching
    if config.USE_WEB_SEARCH:
        payload["tools"] = [{"type": "web_search_20250305", "name": "web_search", "max_uses": 3}]
    return payload


def _call(system, user):
    payload = _payload(system, user)
    last_err = None
    for attempt in range(3):
        try:
            resp = _post(payload)
            _record(resp)
            return [b["text"] for b in resp.get("content", []) if b.get("type") == "text"]
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")[:300]
            last_err = f"HTTP {e.code}: {body}"
            if e.code == 400 and "cache_control" in payload and "cache" in body.lower():
                payload.pop("cache_control")  # caching not accepted: carry on without it
                continue
            if e.code == 400 and "tools" in payload:
                payload.pop("tools")  # web search not available on this account: carry on without it
                continue
            if e.code in (429, 500, 502, 503, 529):
                time.sleep(5 * (attempt + 1))
                continue
            break
        except urllib.error.URLError as e:
            last_err = str(e)
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"Anthropic API call failed: {last_err}")


def _parse(texts):
    for t in reversed(texts):
        a, b = t.find("{"), t.rfind("}")
        if a != -1 and b > a:
            try:
                d = json.loads(t[a: b + 1])
                p = float(d["probability"])
                conf = str(d.get("confidence", "low")).lower()
                return {
                    "probability": min(max(p, 0.01), 0.99),
                    "confidence": conf if conf in ("low", "medium", "high") else "low",
                    "reasoning": str(d.get("reasoning", ""))[:400],
                }
            except (ValueError, KeyError, TypeError):
                continue
    return None


def _prompt(m, sees_price):
    lines = [
        f"Today's date: {date.today().isoformat()}",
        f"Question: {m['question']}",
        f"Resolves by: {m['end_date']}",
        f"Resolution rules / description:\n{m['description']}",
    ]
    if sees_price:
        lines.append(f"Current market price of YES: {m['yes_price']:.2f} (i.e. the crowd says {m['yes_price']:.0%})")
    return "\n".join(lines)


def _one(m, name):
    cfg = PERSONAS[name]
    try:
        out = _parse(_call(cfg["system"], _prompt(m, cfg["sees_price"])))
    except RuntimeError:
        return None
    if out:
        out["persona"] = name
    return out


BATCH_URL = "https://api.anthropic.com/v1/messages/batches"
_PREFETCHED = {}   # (market key, persona) -> forecast, filled by the batch


def _api(url, payload=None, raw=False):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode() if payload is not None else None,
        headers={"content-type": "application/json", "x-api-key": config.ANTHROPIC_API_KEY,
                 "anthropic-version": "2023-06-01"})
    with urllib.request.urlopen(req, timeout=180) as r:
        body = r.read().decode()
    return body if raw else json.loads(body)


def _mkey(m):
    return f"{m.get('venue', 'global')}:{m['id']}"


def _run_batch(markets, poll=20):
    """Send every (market, persona) question as ONE half-price batch and wait for it.
    Anything that fails or times out is simply left out; research() then asks live instead."""
    reqs, index = [], {}
    for i, m in enumerate(markets):
        for name, cfg in PERSONAS.items():
            cid = f"r{i}_{name}"
            index[cid] = (_mkey(m), name)
            reqs.append({"custom_id": cid, "params": _payload(cfg["system"], _prompt(m, cfg["sees_price"]))})
    batch = _api(BATCH_URL, {"requests": reqs})
    bid, deadline = batch["id"], time.time() + config.BATCH_WAIT_MINUTES * 60
    print(f"Batch {bid} submitted ({len(reqs)} requests); waiting up to {config.BATCH_WAIT_MINUTES} min")
    while batch.get("processing_status") != "ended" and time.time() < deadline:
        time.sleep(poll)
        batch = _api(f"{BATCH_URL}/{bid}")
    if batch.get("processing_status") != "ended":
        try:
            _api(f"{BATCH_URL}/{bid}/cancel", {})
        except Exception:
            pass
        print("Batch not finished in time; falling back to live calls")
        return 0
    got = 0
    for line in _api(batch["results_url"], raw=True).splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        res = row.get("result") or {}
        if res.get("type") != "succeeded" or row.get("custom_id") not in index:
            continue
        msg = res["message"]
        _record(msg, factor=0.5)
        out = _parse([b["text"] for b in msg.get("content", []) if b.get("type") == "text"])
        if out:
            key, name = index[row["custom_id"]]
            out["persona"] = name
            _PREFETCHED[(key, name)] = out
            got += 1
    print(f"Batch finished: {got}/{len(reqs)} usable answers")
    return got


def prefetch(markets):
    """Called once before the research loop. Never lets a batch problem stop the run."""
    _PREFETCHED.clear()
    if not (config.USE_BATCH and markets):
        return
    try:
        _run_batch(markets)
    except Exception as e:  # network trouble, API change...: carry on with live calls
        print(f"Batch failed ({e}); falling back to live calls")


def research(m):
    """Run all three researchers on one market. Returns a list of forecasts.
    Uses the batch answers when there are some, otherwise asks live."""
    def get(name):
        return _PREFETCHED.get((_mkey(m), name)) or _one(m, name)
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(get, PERSONAS))
    return [r for r in results if r]


research.prefetch = prefetch
