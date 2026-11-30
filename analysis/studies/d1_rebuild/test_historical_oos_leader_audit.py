from analysis.studies.d1_rebuild.historical_oos_leader_audit import (
    rank_correlation,
    summarize_by_leader,
)


def trade(wallet, value, outcome=1.0, fill=0.5, timestamp=100):
    return {
        "leader_wallet": wallet,
        "follower_return_pct": value,
        "outcome": outcome,
        "follower_fill_price": fill,
        "entry_ts": timestamp,
    }


def test_summarize_and_rank_common_leaders():
    historical = summarize_by_leader([
        trade("0xa", 1.0),
        trade("0xa", 3.0, timestamp=200),
        trade("0xb", -2.0),
        trade("0xc", 0.0),
    ])
    oos = summarize_by_leader([
        trade("0xa", 4.0),
        trade("0xb", -1.0),
        trade("0xc", 2.0),
    ])
    joined = [
        {"historical": historical[wallet], "oos": oos[wallet]}
        for wallet in ("0xa", "0xb", "0xc")
    ]

    assert historical["0xa"]["mean_return_pct"] == 2.0
    assert historical["0xa"]["event_share"] == 0.5
    assert oos["0xa"]["event_share"] == round(1 / 3, 6)
    assert rank_correlation(joined, min_events=1)["n"] == 3