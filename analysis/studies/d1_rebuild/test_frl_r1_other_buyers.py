import pytest

from analysis.studies.d1_rebuild.frl_r1_other_buyers import (
    CTF, TRANSFER_BATCH, TRANSFER_SINGLE, buyer_legs, check_receipt, leg_summary,
)


def leg(ts, price, size, side="BUY", asset="1", wallet="0xother"):
    return {"timestamp": ts, "price": price, "size": size, "side": side, "asset": asset, "proxyWallet": wallet}


def test_buyer_legs_keep_other_wallets_buying_the_token_inside_the_window():
    rows = [leg(100, 0.9, 10), leg(100, 0.9, 10, wallet="0xleader"), leg(100, 0.9, 10, side="SELL"),
            leg(100, 0.9, 10, asset="2"), leg(99, 0.9, 10), leg(400, 0.9, 10), leg(401, 0.9, 10),
            leg(200, 1.0, 10), leg(200, 0.9, 0)]
    kept = buyer_legs(rows, token="1", exclude_wallet="0xleader", start=100, end=400)
    assert [r["timestamp"] for r in kept] == [100, 400]


def test_leg_summary_volume_weights_prices_and_flags_the_stub():
    summary = leg_summary([leg(1, 0.90, 100), leg(2, 0.99, 300)], stub=0.95, payout=1.0)
    assert summary["vwap"] == pytest.approx((90 + 297) / 400)
    assert summary["min_price"] == 0.90 and summary["min_le_stub"] and not summary["vwap_le_stub"]
    assert summary["vwap_return_pct"] == pytest.approx(100 * (400 / 387 - 1))
    assert leg_summary([], stub=0.95, payout=1.0) == {"legs": 0}


def test_check_receipt_reads_single_and_batch_token_transfers_to_the_buyer():
    pytest.importorskip("Crypto.Hash.keccak")
    from analysis.studies.d1_rebuild.frl_r1_entry_timing import topic

    pad = lambda address: "0x" + "0" * 24 + address[2:]
    word = lambda value: value.to_bytes(32, "big").hex()
    buyer, exchange = "0x" + "b" * 40, "0x" + "e" * 40
    single = {"address": CTF, "topics": [topic(TRANSFER_SINGLE), pad(exchange), pad(exchange), pad(buyer)],
              "data": "0x" + word(7) + word(4_000_000)}
    batch = {"address": CTF.upper(), "topics": [topic(TRANSFER_BATCH), pad(exchange), pad(exchange), pad(buyer)],
             "data": "0x" + word(64) + word(160) + word(2) + word(7) + word(8) + word(2) + word(6_000_000) + word(1)}
    other = {**single, "address": "0x" + "1" * 40}
    receipt = {"status": "0x1", "logs": [single, batch, other]}
    leg = {"asset": "7", "proxyWallet": buyer, "timestamp": 100, "size": 10.0}
    result = check_receipt(leg, receipt, 100, topic)
    assert result == {"status_ok": True, "block_time_equals_feed": True, "buyer_received_token": True,
                      "received_at_least_feed_size": True, "received_equals_feed_size": True}
    assert not check_receipt({**leg, "size": 10.5}, {**receipt, "status": "0x0"}, 101, topic)["received_at_least_feed_size"]
