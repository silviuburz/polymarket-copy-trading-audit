from __future__ import annotations

import json
import gzip
from pathlib import Path

import pytest
import requests

from analysis.clients.price_history_v2 import ExpansionPriceClient


def test_frozen_exact_token_history_is_reused_without_live_calls(tmp_path, monkeypatch):
    root = tmp_path / "frozen"
    client = ExpansionPriceClient(tmp_path / "new", [root], live=False)
    target, asset = 1779494400 + 60, "123"
    for index, (start, end) in enumerate(client._history_windows(target, target + 7 * 86400)):
        name = Path(client._cache_path(asset, start, end)).name
        path = root / "analysis/data/price_history" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps([{"t": target + 10, "p": .5}] if index == 0 else []), encoding="utf-8")
    monkeypatch.setattr(client._session, "get", lambda *args, **kwargs: pytest.fail("no live quote call"))
    assert client.get_price_at(asset, target, condition_id="condition") == {
        "t": target + 10, "p": .5, "source": "history",
    }
    assert len(client.used_files) == 2
    assert client.get_price_at(asset, target, condition_id="condition")["p"] == .5
    client.close()
    assert (tmp_path / "new/QUOTE_RESPONSE_INPUTS.json").exists()


def test_http400_is_not_cached_as_a_successful_empty_history(tmp_path, monkeypatch):
    client = ExpansionPriceClient(tmp_path / "new", [], live=True)
    response = requests.Response()
    response.status_code = 400
    response._content = b'{"error":"invalid request"}'
    monkeypatch.setattr(client._session, "get", lambda *args, **kwargs: response)
    with pytest.raises(requests.HTTPError):
        client._fetch_window("123", 100, 200)
    assert not list((tmp_path / "new/price_history").glob("*.gz"))
    client.close()


def test_secondary_aggregate_uses_interval_end_and_excludes_synthetic_payout(tmp_path, monkeypatch):
    client = ExpansionPriceClient(tmp_path / "new", [], live=True)
    target = 1779494400
    monkeypatch.setattr(client, "get_history", lambda *args: [])
    monkeypatch.setattr(client, "_fetch_trades_for_market", lambda *args: [])
    monkeypatch.setattr(client.v2, "pages", lambda *args: iter([([
        {"timestamp": target + 1, "price": 1.0, "resolution_seconds": 0},
        {"timestamp": target + 2, "price": .25, "resolution_seconds": 300},
    ], {"page": 1, "has_more": False})]))
    assert client.get_price_at("123", target, condition_id="condition") is None
    result = client.get_price_at("123", target, condition_id="condition", allow_secondary=True)
    assert result["source"] == "v2_history"
    assert result["t"] == target + 302
    assert result["observation_interval_start"] == target + 2
    assert result["possible_synthetic_settlement_points_excluded"] == 1
    client.close()


def condition_trade(timestamp, asset="123", price=.5, transaction="0x1", condition="condition"):
    return {
        "proxy_wallet": "wallet", "token_id": asset, "condition_id": condition,
        "side": "BUY", "timestamp": timestamp, "price": price, "size": 1,
        "transaction_hash": transaction,
    }


def test_complete_condition_feed_is_streamed_indexed_and_reused_offline(tmp_path, monkeypatch):
    client = ExpansionPriceClient(tmp_path / "new", [], live=True)
    target = 1779494400

    def pages(endpoint, filters):
        assert endpoint == "trades" and filters["condition"] == "condition"
        yield [
            condition_trade(target + 20, price=.8),
            condition_trade(target + 1, asset="other"),
        ], {"page": 1, "has_more": True}
        yield [
            condition_trade(target + 10, price=.6, transaction="0x2"),
            condition_trade(target + 10, price=.4, transaction="0x1"),
        ], {"page": 2, "has_more": False}

    monkeypatch.setattr(client.v2, "pages", pages)
    assert client._condition_price_at("condition", "123", target, target + 30) == {
        "t": target + 10, "p": .4, "source": "trades",
    }
    assert client.query_db.execute("SELECT COUNT(*) FROM condition_trades").fetchone()[0] == 4
    with gzip.open(next((tmp_path / "new/market_trades").glob("*.gz")), "rt") as handle:
        assert len(json.load(handle)["trades"]) == 4
    client.close()
    offline = ExpansionPriceClient(tmp_path / "new", [], live=False)
    monkeypatch.setattr(offline.v2, "pages", lambda *args: pytest.fail("captured feed must be reused"))
    assert offline._condition_price_at("condition", "123", target + 11, target + 30)["p"] == .8
    assert offline._condition_price_at("condition", "123", target + 21, target + 30) is None
    with pytest.raises(FileNotFoundError, match="retention floor"):
        offline._condition_price_at("condition", "123", 0, target)
    offline.close()


def test_incomplete_condition_feed_is_never_published_or_indexed(tmp_path, monkeypatch):
    client = ExpansionPriceClient(tmp_path / "new", [], live=True)
    target = 1779494400

    def pages(*args):
        yield [condition_trade(target)], {"page": 1, "has_more": True}
        raise ValueError("incomplete pagination")

    monkeypatch.setattr(client.v2, "pages", pages)
    with pytest.raises(ValueError, match="incomplete pagination"):
        client._condition_price_at("condition", "123", target, target + 30)
    assert not list((tmp_path / "new/market_trades").glob("v2_full_condition_*"))
    assert client.query_db.execute("SELECT COUNT(*) FROM condition_feeds").fetchone()[0] == 0
    client.close()
