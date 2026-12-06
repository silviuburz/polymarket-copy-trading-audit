from __future__ import annotations

import pytest

from analysis.studies.d1_rebuild.price_history_client import PriceHistoryClient


class _Response:
    def __init__(self, rows, status_code=200):
        self._rows = rows
        self.status_code = status_code
        self.text = ""

    def json(self):
        return self._rows


def test_offline_mode_rejects_cache_misses_without_network(tmp_path, monkeypatch):
    monkeypatch.setenv("POLYMARKET_OFFLINE", "1")
    client = PriceHistoryClient(
        cache_dir=str(tmp_path / "prices"),
        trades_cache_dir=str(tmp_path / "trades"),
        rate_limit_seconds=0,
    )
    monkeypatch.setattr(
        client._session,
        "get",
        lambda *args, **kwargs: pytest.fail("offline mode attempted network access"),
    )

    with pytest.raises(FileNotFoundError, match="offline price-history cache miss"):
        client._fetch_window("token", 0, 86400)
    with pytest.raises(FileNotFoundError, match="offline trades cache miss"):
        client._fetch_trades_for_market("condition")


def test_trades_fallback_cache_preserves_asset_id(tmp_path, monkeypatch):
    client = PriceHistoryClient(
        cache_dir=str(tmp_path / "prices"),
        trades_cache_dir=str(tmp_path / "trades"),
        rate_limit_seconds=0,
    )
    rows = [{
        "timestamp": 100,
        "price": 0.25,
        "side": "BUY",
        "outcome": "Yes",
        "asset": "target-token",
        "conditionId": "0x" + "1" * 64,
        "transactionHash": "0x" + "2" * 64,
    }]
    monkeypatch.setattr(client._session, "get", lambda *args, **kwargs: _Response(rows))

    normalized = client._fetch_trades_for_market("0x" + "1" * 64)

    assert normalized == [{
        "t": 100,
        "p": 0.25,
        "side": "BUY",
        "outcome": "Yes",
        "asset": "target-token",
        "conditionId": "0x" + "1" * 64,
        "transactionHash": "0x" + "2" * 64,
    }]


def test_trades_fallback_retries_408_then_caches_success(tmp_path, monkeypatch):
    client = PriceHistoryClient(
        cache_dir=str(tmp_path / "prices"),
        trades_cache_dir=str(tmp_path / "trades"),
        rate_limit_seconds=0,
        max_retries=2,
    )
    market = "0x" + "5" * 64
    responses = [
        _Response([], status_code=408),
        _Response([{"timestamp": 100, "price": 0.5, "asset": "token"}]),
    ]
    monkeypatch.setattr(client._session, "get", lambda *args, **kwargs: responses.pop(0))
    monkeypatch.setattr("analysis.studies.d1_rebuild.price_history_client.time.sleep", lambda _: None)

    rows = client._fetch_trades_for_market(market)

    assert rows == [{
        "t": 100,
        "p": 0.5,
        "side": "",
        "outcome": "",
        "asset": "token",
        "conditionId": None,
        "transactionHash": None,
    }]
    assert responses == []
    assert (tmp_path / "trades" / (client._trades_cache_path(market).split("\\")[-1] + ".gz")).exists()


def test_trades_fallback_does_not_cache_persistent_server_error(tmp_path, monkeypatch):
    client = PriceHistoryClient(
        cache_dir=str(tmp_path / "prices"),
        trades_cache_dir=str(tmp_path / "trades"),
        rate_limit_seconds=0,
        max_retries=2,
    )
    market = "0x" + "6" * 64
    monkeypatch.setattr(
        client._session,
        "get",
        lambda *args, **kwargs: _Response([], status_code=500),
    )
    monkeypatch.setattr("analysis.studies.d1_rebuild.price_history_client.time.sleep", lambda _: None)

    assert client._fetch_trades_for_market(market) == []
    assert not (tmp_path / "trades" / (client._trades_cache_path(market).split("\\")[-1] + ".gz")).exists()
    assert client.api_errors == 1


def test_trades_fallback_does_not_cache_malformed_success(tmp_path, monkeypatch):
    client = PriceHistoryClient(
        cache_dir=str(tmp_path / "prices"),
        trades_cache_dir=str(tmp_path / "trades"),
        rate_limit_seconds=0,
    )
    market = "0x" + "7" * 64
    monkeypatch.setattr(
        client._session,
        "get",
        lambda *args, **kwargs: _Response({"error": "unexpected"}),
    )

    assert client._fetch_trades_for_market(market) == []
    assert not (tmp_path / "trades" / (client._trades_cache_path(market).split("\\")[-1] + ".gz")).exists()
    assert client.api_errors == 1


def test_history_cache_windows_are_aligned_and_requested_range_is_filtered(
    tmp_path,
    monkeypatch,
):
    client = PriceHistoryClient(
        cache_dir=str(tmp_path / "prices"),
        trades_cache_dir=str(tmp_path / "trades"),
        rate_limit_seconds=0,
    )
    day = 86400
    calls = []

    def fake_fetch(asset, start, end):
        calls.append((asset, start, end))
        return [
            {"t": start + 100, "p": 0.1},
            {"t": start + 50000, "p": 0.5},
            {"t": end - 100, "p": 0.9},
        ]

    monkeypatch.setattr(client, "_fetch_window", fake_fetch)

    points = client.get_history("token", day + 40000, day + 60000)

    assert calls == [("token", day, 2 * day)]
    assert points == [{"t": day + 50000, "p": 0.5}]


def test_intraday_targets_share_identical_cache_windows(tmp_path):
    client = PriceHistoryClient(
        cache_dir=str(tmp_path / "prices"),
        trades_cache_dir=str(tmp_path / "trades"),
        rate_limit_seconds=0,
    )
    day = 86400

    first = client._history_windows(day + 100, day + 2 * day)
    second = client._history_windows(day + 50000, day + 2 * day)

    assert first == second
    assert client._cache_path("token", *first[0]) == client._cache_path(
        "token", *second[0]
    )


def test_first_trade_filters_other_outcome_tokens(tmp_path, monkeypatch):
    client = PriceHistoryClient(
        cache_dir=str(tmp_path / "prices"),
        trades_cache_dir=str(tmp_path / "trades"),
        rate_limit_seconds=0,
    )
    condition_id = "0x" + "3" * 64

    def fake_fetch(market_id):
        if market_id == condition_id:
            return [
                {"t": 100, "p": 0.80, "asset": "other-token"},
                {"t": 101, "p": 0.20, "asset": "target-token"},
            ]
        raise AssertionError(f"unexpected fallback query: {market_id}")

    monkeypatch.setattr(client, "_fetch_trades_for_market", fake_fetch)

    result = client._first_trade_at_or_after(
        "target-token",
        target_ts=100,
        search_window_seconds=10,
        condition_id=condition_id,
    )

    assert result == {"t": 101, "p": 0.20, "asset": "target-token"}


def test_first_trade_does_not_use_unidentified_other_side(tmp_path, monkeypatch):
    client = PriceHistoryClient(
        cache_dir=str(tmp_path / "prices"),
        trades_cache_dir=str(tmp_path / "trades"),
        rate_limit_seconds=0,
    )
    condition_id = "0x" + "4" * 64

    def fake_fetch(market_id):
        if market_id == condition_id:
            return [{"t": 100, "p": 0.80, "asset": "other-token"}]
        if market_id == "target-token":
            return []
        raise AssertionError(market_id)

    monkeypatch.setattr(client, "_fetch_trades_for_market", fake_fetch)

    assert client._first_trade_at_or_after(
        "target-token",
        target_ts=100,
        search_window_seconds=10,
        condition_id=condition_id,
    ) is None