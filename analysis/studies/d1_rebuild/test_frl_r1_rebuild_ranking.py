import pytest

from analysis.studies.d1_rebuild.frl_r1_rebuild_ranking import position_vwaps


def buy(ts, price, size, condition="0xC", asset="1", side="BUY"):
    return {"timestamp": ts, "price": price, "size": size, "conditionId": condition, "asset": asset, "side": side,
            "outcome": "Yes", "outcomeIndex": 0}


def test_position_vwaps_weight_buys_before_settlement_by_size():
    rows = [buy(10, 0.40, 100), buy(20, 0.60, 300), buy(30, 0.90, 50), buy(15, 0.5, 10, side="SELL"),
            buy(12, 0.2, 0), buy(5, 0.7, 10, condition="0xD", asset="2")]
    vwaps, counts = position_vwaps(rows, {"0xc": 30})
    assert vwaps[("0xc", "1")]["vwap"] == pytest.approx((40 + 180) / 400)
    assert vwaps[("0xc", "1")]["shares"] == 400 and vwaps[("0xd", "2")]["vwap"] == pytest.approx(0.7)
    assert counts == {"buys_used": 3, "buys_at_or_after_settlement": 1}
