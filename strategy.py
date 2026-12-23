"""Strategist and risk gate. This is ordinary code with fixed rules, not AI, so the
limits can never be 'talked around' by a persuasive language model.
"""
import config


def consensus(forecasts):
    ps = [f["probability"] for f in forecasts]
    if len(ps) < 2:
        return None
    return {
        "p": sum(ps) / len(ps),
        "spread": max(ps) - min(ps),
        "n_confident": sum(1 for f in forecasts if f["confidence"] != "low"),
    }


def fee_per_share(m, price):
    """Estimated Polymarket US taker fee per contract: fee setting x price x (1 - price), highest near 50 cents.
    The formula comes from a third-party write-up, not an official Polymarket page, so it is an estimate.
    We use the market's own feeCoefficient (the highest app/web tier), which errs on the cautious side.
    Entry fees only: we hold to settlement, and I could not confirm whether settlement itself is charged."""
    theta = m.get("fee_coefficient")
    if not config.INCLUDE_FEES or not theta:
        return 0.0
    return theta * price * (1 - price)


def evaluate_market(m, forecasts):
    """Returns (candidate, None) if worth trading, else (None, reason)."""
    c = consensus(forecasts)
    if not c:
        return None, "too few researcher answers"
    if c["spread"] > config.MAX_DISAGREEMENT:
        return None, f"researchers disagreed ({c['spread']:.0%} apart)"
    if c["n_confident"] < 2:
        return None, "researchers had low confidence"
    p = c["p"]
    ask_yes, ask_no = m["yes_ask"], 1 - m["yes_bid"]
    fee_yes, fee_no = fee_per_share(m, ask_yes), fee_per_share(m, ask_no)
    entry_yes = min(ask_yes + config.SLIPPAGE + fee_yes, 0.99)
    entry_no = min(ask_no + config.SLIPPAGE + fee_no, 0.99)
    edge_yes = p - entry_yes
    edge_no = (1 - p) - entry_no
    if edge_yes >= edge_no:
        side, edge, entry, p_win, fee = "YES", edge_yes, entry_yes, p, fee_yes
    else:
        side, edge, entry, p_win, fee = "NO", edge_no, entry_no, 1 - p, fee_no
    if edge < config.MIN_EDGE:
        return None, f"edge only {edge:.1%} after costs"
    kelly = (p_win - entry) / (1 - entry)
    return {
        "market": m, "side": side, "entry": entry, "p_model": p, "p_win": p_win, "fee": fee,
        "edge": edge, "kelly": kelly, "spread": c["spread"], "forecasts": forecasts,
    }, None


def size_trades(candidates, ledger):
    """Apply the risk rules. Returns (trades, notes)."""
    equity = ledger.equity()
    notes = []
    if equity < ledger.starting_bankroll * (1 - config.MAX_DRAWDOWN):
        return [], [f"New trades halted: bankroll is down more than {config.MAX_DRAWDOWN:.0%} from the start."]
    cash = ledger.cash
    exposure = ledger.open_cost()
    max_exposure = equity * config.MAX_EXPOSURE_PCT
    trades = []
    for c in sorted(candidates, key=lambda x: -x["edge"]):
        name = c["market"]["question"][:70]
        if len(trades) >= config.MAX_NEW_TRADES_PER_DAY:
            notes.append(f"Skipped '{name}': daily trade limit reached.")
            continue
        stake = round(min(config.SIZING_BANKROLL * config.KELLY_FRACTION * c["kelly"], config.MAX_TRADE_DOLLARS), 2)
        if stake < config.MIN_TRADE:
            notes.append(f"Skipped '{name}': suggested size under ${config.MIN_TRADE:.0f}.")
            continue
        min_qty = c["market"].get("min_qty")
        if min_qty and stake / c["entry"] < min_qty:
            notes.append(f"Skipped '{name}': below the market's minimum order size ({min_qty:g} contracts).")
            continue
        if stake > cash:
            notes.append(f"Skipped '{name}': not enough cash.")
            continue
        if exposure + stake > max_exposure:
            notes.append(f"Skipped '{name}': would exceed {config.MAX_EXPOSURE_PCT:.0%} exposure limit.")
            continue
        c["stake"] = stake
        trades.append(c)
        cash -= stake
        exposure += stake
    return trades, notes
