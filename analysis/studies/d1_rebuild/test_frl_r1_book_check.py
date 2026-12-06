import pytest

from analysis.studies.d1_rebuild.frl_r1_book_check import (
    assess, book_at, buy_100, consistency, parse_levels, rebuild_book, summarize, world_cup_cross_check,
)


def test_parse_levels_keeps_open_unit_interval_and_positive_sizes():
    assert parse_levels('[["0.999","10"],["1","5"],["0","3"],["0.5","0"]]') == {0.999: 10.0}


def test_rebuild_applies_sell_to_asks_buy_to_bids_and_zero_removes():
    snapshot = {"asks": '[["0.99","100"]]', "bids": '[["0.95","50"]]'}
    updates = [{"side": "SELL", "price": 0.98, "size": 20}, {"side": "SELL", "price": 0.99, "size": 0},
               {"side": "BUY", "price": 0.96, "size": 10}]
    bids, asks, applied = rebuild_book(snapshot, updates, apply_updates=True)
    assert (asks, bids, applied) == ({0.98: 20.0}, {0.95: 50.0, 0.96: 10.0}, 3)
    assert rebuild_book(snapshot, updates, apply_updates=False)[1] == {0.99: 100.0}


def test_buy_100_walks_asks_from_lowest_price():
    fill = buy_100({0.6: 1000.0, 0.5: 100.0})  # $50 buys 100 shares, then $50 buys 83.33 shares
    assert fill["fill"] == "ok" and fill["best_ask"] == 0.5
    assert fill["p_book"] == pytest.approx(100 / (100 + 50 / 0.6))
    assert buy_100({0.5: 10.0})["fill"] == "thin"
    assert buy_100({})["fill"] == "empty"


def rows():
    return [
        {"event_type": "book", "t_ms": 1000, "asks": '[["0.9","1000"]]', "bids": "[]"},
        {"event_type": "price_change", "t_ms": 1000, "side": "SELL", "price": 0.8, "size": 1000},
        {"event_type": "price_change", "t_ms": 2000, "side": "SELL", "price": 0.85, "size": 1000},
        {"event_type": "price_change", "t_ms": 4000, "side": "SELL", "price": 0.7, "size": 1000},
    ]


def test_book_at_uses_updates_after_the_snapshot_millisecond_up_to_target():
    book = book_at(rows(), tau_ms=3000, apply_updates=True, max_age_s=60)
    assert book["asks"] == {0.9: 1000.0, 0.85: 1000.0} and book["snapshot_age_s"] == 2.0
    assert book_at(rows(), tau_ms=3000, apply_updates=True, max_age_s=1)["status"] == "stale"
    assert book_at(rows(), tau_ms=500, apply_updates=True, max_age_s=60)["status"] == "stale"


def test_assess_status_order_and_returns():
    follow = {"token": "1", "mid": 0.84, "leader_price": 0.95, "payout": 1.0}
    hour_ok = {"1970-01-01T00"}
    assert assess(follow, {"1": rows()}, set(), True, 1800, 3)["status"] == "missing_hour"
    assert assess(follow, {"2": rows()}, hour_ok, True, 1800, 3)["status"] == "not_captured"
    assert assess(follow, {"2": rows(), "3": rows()}, hour_ok, True, 1800, 3)["status"] == "identity_conflict"
    result = assess(follow, {"1": rows()}, hour_ok, True, 1800, 3)
    assert result["status"] == "usable" and result["best_ask"] == 0.85
    assert result["book_return_pct"] == pytest.approx(100 * (1 / 0.85 - 1))
    assert result["floor_return_pct"] == pytest.approx(100 * (1 / 0.95 - 1))
    assert result["stub_return_pct"] == pytest.approx(100 * (1 / 0.85 - 1))


def test_summarize_full_fill_share_needs_the_whole_stake_at_or_below_m_plus_c():
    def record(wallet, notional_le_stub, p_book):
        result = {"status": "usable", "p_book": p_book, "best_ask": 0.50, "notional_le_stub": notional_le_stub,
                  "book_return_pct": 1.0, "stub_return_pct": 2.0, "floor_return_pct": 0.5}
        return {"group": "G2", "period": "other", "holding_band": "under 1h", "mid": 0.55, "leader_price": 0.60,
                "leader_wallet": wallet, "results": {"R1@t_p": result}}

    # m + c = 0.56. Book a: only $50 of asks at 0.50, the rest at 0.60, so the $100 average (0.5455) is
    # at or below m + c but the whole buy is not. Book b: $150 of asks at 0.50.
    cell = summarize({"records": [record("a", 50.0, 0.5455), record("b", 150.0, 0.50)]})["R1@t_p"]["usable_all"]
    assert cell["share_p_book_le_stub"] == 1.0
    assert cell["share_full_100_le_stub"] == 0.5


def test_world_cup_cross_check_compares_best_asks_on_trades_both_checks_observe():
    def ours(ts, status, best_ask=None):
        result = {"status": status} if best_ask is None else {"status": status, "best_ask": best_ask}
        return {"leader_wallet": "w", "conditionId": "c", "outcome_side": "Yes", "trade_ts": ts,
                "results": {"R1@t_p": result}}

    def theirs(ts, best_ask, target="observation_t_p", rule="both_clocks", lag=60):
        return {"leader_wallet": "w", "conditionId": "c", "outcome_side": "Yes", "trade_ts": ts,
                "target": target, "rule": rule, "lag_s": lag, "best_ask": best_ask}

    records = [ours(1, "empty_ask_side"), ours(2, "usable", 0.95), ours(3, "thin", 0.97), ours(4, "stale"),
               ours(5, "usable", 0.9), ours(6, "usable", 0.9)]
    wc = [theirs(1, None), theirs(2, 0.95), theirs(3, 0.99), theirs(4, 0.9), theirs(5, None),
          theirs(6, 0.9, lag=300)]
    result = world_cup_cross_check(records, wc)
    assert result["counts"] == {"world_cup_aligned": 5, "both_observed": 4, "this_check_stale": 1, "both_no_ask": 1,
                                "both_ask": 2, "best_ask_equal": 1, "ask_in_one_only": 1}
    assert result["median_best_ask_gap_cents"] == pytest.approx(-1.0)


def test_consistency_allows_only_not_captured_to_stale_moves_and_requires_equal_book_outcomes():
    def rec(ts, status, **extra):
        return {"leader_wallet": "w", "conditionId": "c", "outcome_side": "Yes", "trade_ts": ts,
                "results": {"R1@t_p": {"status": status, **extra}}}

    first = [rec(1, "not_captured"), rec(2, "usable", p_book=0.95, best_ask=0.95), rec(3, "stale")]
    same = [rec(1, "stale"), rec(2, "usable", p_book=0.95, best_ask=0.95), rec(3, "stale")]
    assert consistency(first, same, ["R1@t_p"])["R1@t_p"] == {
        "label_moves": {"not_captured->stale": 1}, "book_outcome_mismatches": 0, "passed": True}
    changed = [rec(1, "usable", p_book=0.9), rec(2, "usable", p_book=0.96, best_ask=0.95), rec(3, "stale")]
    result = consistency(first, changed, ["R1@t_p"])["R1@t_p"]
    assert result["book_outcome_mismatches"] == 2 and not result["passed"]
