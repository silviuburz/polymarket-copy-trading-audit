from __future__ import annotations

import pytest

from analysis.clients.data_api_v2 import APIContractError, DataAPIv2, normalize_position, normalize_trade


def trade(**changes):
    row = {"proxy_wallet": "0xabc", "token_id": "123", "condition_id": "condition",
           "side": "BUY", "timestamp": 100, "price": .5, "size": 20,
           "transaction_hash": "0xtx", "outcome": "Yes", "outcome_index": 0}
    row.update(changes)
    return row


class Stub(DataAPIv2):
    def __init__(self, payloads):
        super().__init__(delay=0)
        self.payloads, self.queries = iter(payloads), []

    def _get(self, endpoint, params):
        self.queries.append((endpoint, dict(params)))
        return next(self.payloads)


def page(rows, cursor=None):
    return {"data": rows, "pagination": {"has_more": cursor is not None, "next_cursor": cursor}}


def test_cursor_keeps_all_trade_filters_on_every_page():
    client = Stub([page([trade()], "next"), page([trade(timestamp=101, transaction_hash="0xother")])])
    rows, meta = client.trades(user="0xABC", start=90, end=110)
    assert len(rows) == 2 and meta["complete"]
    first, second = client.queries[0][1], client.queries[1][1]
    assert second == {**first, "cursor": "next"}
    assert first["taker_only"] == "true"


def test_broadened_cursor_response_is_an_error_not_filtered_silently():
    client = Stub([page([trade()], "next"), page([trade(proxy_wallet="0xother")])])
    with pytest.raises(APIContractError, match="broadened"):
        client.trades(user="0xabc", start=90, end=110)


def test_repeated_or_inconsistent_cursor_does_not_claim_completeness():
    client = Stub([page([trade()], "same"), page([trade()], "same")])
    with pytest.raises(APIContractError, match="progress"):
        list(client.pages("trades", {"user": "0xabc"}))


def test_unlabeled_sentinel_is_never_an_outcome_vector_index():
    assert normalize_trade(trade(outcome_index=999))["outcomeIndex"] is None


def test_position_cost_is_not_remaining_zero_cost():
    row = {
        "proxy_wallet": "0xabc", "token_id": "123", "condition_id": "condition",
        "avg_price": .4, "total_size": 100, "realized_pnl": -40,
        "unrealized_pnl": 0, "total_pnl": -40, "current_price": 0, "current_size": 0,
        "entry_cost_usdc": 0, "total_cost_usdc": 0, "status": "CLOSED", "outcome_index": 999,
    }
    value = normalize_position(row)
    assert value["purchase_cost_proxy_usdc"] == 40
    assert value["remaining_cost_usdc"] == 0
    assert value["outcomeIndex"] is None


def test_terminal_pagination_cannot_have_a_seeking_cursor():
    client = Stub([{"data": [], "pagination": {"has_more": False, "next_cursor": "bad"}}])
    with pytest.raises(APIContractError, match="terminal"):
        list(client.pages("positions", {"user": "0xabc", "status": "CLOSED"}))


def test_equal_terminal_pnl_survives_lifecycle_component_reclassification():
    base = {
        "proxy_wallet": "0xabc", "token_id": "123", "condition_id": "condition",
        "avg_price": .4, "total_size": 100, "realized_pnl": 10, "unrealized_pnl": 50,
        "total_pnl": 60, "current_price": 1, "current_size": 100,
        "entry_cost_usdc": 40, "total_cost_usdc": 40, "status": "REDEEMABLE", "outcome_index": 0,
    }
    other = {**base, "realized_pnl": 60, "unrealized_pnl": 0, "status": "CLOSED"}
    client = Stub([page([base]), page([other]), page([]), page([]), page([])])
    rows, meta = client.positions("0xabc")
    assert len(rows) == 1 and rows[0]["totalPnl"] == 60
    assert meta["pnl_component_differences_with_equal_total"] == 1
    assert rows[0]["lifecycle_component_variants"][0]["realizedPnl"] == 60


def test_different_lifecycle_economics_are_retained_but_never_guessed():
    base = {
        "proxy_wallet": "0xabc", "token_id": "123", "condition_id": "condition",
        "avg_price": .4, "total_size": 100, "realized_pnl": 10, "unrealized_pnl": 50,
        "total_pnl": 60, "current_price": 1, "current_size": 100,
        "entry_cost_usdc": 40, "total_cost_usdc": 40, "status": "OPEN", "outcome_index": 0,
    }
    other = {**base, "avg_price": .5, "realized_pnl": 50, "unrealized_pnl": 0, "total_pnl": 50, "status": "CLOSED"}
    client = Stub([page([base]), page([other]), page([]), page([]), page([])])
    rows, meta = client.positions("0xabc")
    assert rows[0]["position_identity_ambiguous"]
    assert rows[0]["lifecycle_economic_variants"][0]["values"]["avgPrice"] == .5
    assert meta["ambiguous_position_identities"] == 1
    assert meta["pnl_component_differences_with_equal_total"] == 0


def test_price_history_follows_cursors_with_fixed_token_and_time_filters():
    client = Stub([
        page([{"timestamp": 100, "price": .2}], "more"),
        page([{"timestamp": 101, "price": .3}]),
    ])
    rows, metadata = client.price_history("123", 90, 110)
    assert rows == [{"t": 100, "p": .2}, {"t": 101, "p": .3}]
    assert len(metadata["pages"]) == 2
    assert client.queries[1] == ("prices-history", {**client.queries[0][1], "cursor": "more"})


def test_documented_condition_feed_is_bounded_only_after_complete_pagination():
    client = Stub([page([trade(timestamp=200)], "older"), page([trade(timestamp=100)])])
    rows, metadata = client.trades(user=None, condition="condition", start=90, end=110)
    assert [row["timestamp"] for row in rows] == [100]
    assert len(client.queries) == 2
    assert metadata["out_of_window_condition_feed_rows"] == 1
    assert not metadata["server_time_bounds_honored"]
