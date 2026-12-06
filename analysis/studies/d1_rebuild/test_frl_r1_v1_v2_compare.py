from analysis.studies.d1_rebuild.frl_r1_v1_v2_compare import V1_START, compare_positions, compare_trades, jaccard


def trade(ts, tx="0xA", size=10.0, price=0.5, side="BUY", asset="7"):
    return {"timestamp": ts, "transactionHash": tx, "size": size, "price": price, "side": side, "asset": asset}


def test_compare_trades_counts_keys_on_the_v1_dates_and_near_matches():
    t = V1_START + 100
    v1 = [trade(t), trade(t, tx="0xb"), trade(t, tx="0xc", size=5.0), trade(V1_START - 1, tx="0xd")]
    v2 = [trade(t, tx="0XA"), trade(t, tx="0xc", size=5.5), trade(t, tx="0xe"), trade(t, tx="0xf", side="SELL")]
    counts = compare_trades(v1, v2)
    assert (counts["v1"], counts["v2"], counts["both"], counts["v1_only"], counts["v2_only"]) == (3, 3, 1, 2, 2)
    assert counts["v1_only_near_match_in_v2"] == 1 and counts["v2_only_near_match_in_v1"] == 1


def test_compare_positions_reports_field_differences_and_scoring_scope():
    v1 = [{"conditionId": "0xC1", "asset": "1", "avgPrice": 0.5, "totalBought": 10, "realizedPnl": 5, "outcome": "Yes"},
          {"conditionId": "0xc2", "asset": "2", "avgPrice": 0.9, "totalBought": 10, "realizedPnl": 1, "outcome": "No"},
          {"conditionId": "0xc3", "asset": "3", "avgPrice": 0.2, "totalBought": 1, "realizedPnl": 0, "outcome": "No"}]
    v2 = [{"conditionId": "0xc1", "asset": "1", "avgPrice": 0.5, "totalBought": 10, "realizedPnl": 5, "outcome": "Yes"},
          {"conditionId": "0xc2", "asset": "2", "avgPrice": 0.91, "totalBought": 10, "realizedPnl": 1, "outcome": "No"},
          {"conditionId": "0xc4", "asset": "4", "avgPrice": 0.3, "totalBought": 1, "realizedPnl": 0, "outcome": "Yes"}]
    counts = compare_positions(v1, v2)
    assert (counts["both"], counts["v1_only"], counts["v2_only"]) == (2, 1, 1)
    assert counts["differs_avgPrice"] == 1 and counts["all_fields_equal"] == 1 and counts["brier_inputs_equal"] == 1
    scoped = compare_positions(v1, v2, {"0xc1", "0xc3"})
    assert (scoped["both"], scoped["v1_only"], scoped["v2_only"]) == (1, 1, 0)
    assert jaccard({"a", "b"}, {"b", "c"}) == 1 / 3 and jaccard(set(), set()) == 1.0


def test_difference_bands_separate_four_decimal_rounding_from_larger_differences():
    from analysis.studies.d1_rebuild.frl_r1_v1_v2_compare import difference_bands

    def position(condition, price, bought):
        return {"conditionId": condition, "asset": "1", "avgPrice": price, "totalBought": bought, "realizedPnl": 0,
                "outcome": "Yes"}
    v1 = [position("0xc1", 0.008688, 100), position("0xc2", 0.5, 100), position("0xc3", 0.42, 100),
          position("0xc4", 0.3, 100)]
    v2 = [position("0xc1", 0.0087, 100), position("0xc2", 0.5, 100.05), position("0xc3", 0.45, 150),
          position("0xc5", 0.3, 100)]
    bands = difference_bands(v1, v2)
    assert bands["both"] == 3
    assert (bands["avgPrice_equal_1e-6"], bands["avgPrice_within_0.01_cent"], bands["avgPrice_larger"]) == (1, 1, 1)
    assert bands["avgPrice_v2_equals_v1_rounded_4dp"] == 2 and bands["avgPrice_v2_equals_v1_truncated_4dp"] == 1
    assert (bands["totalBought_equal_1e-6"], bands["totalBought_within_0.1_pct"], bands["totalBought_larger"]) == (1, 1, 1)


def test_only_position_profile_counts_payouts_status_and_brier_terms():
    from analysis.studies.d1_rebuild.frl_r1_v1_v2_compare import only_position_profile

    rows = [{"conditionId": "a", "avgPrice": 0.9, "status": "CLOSED"},
            {"conditionId": "b", "avgPrice": 0.2, "status": "REDEEMABLE"},
            {"conditionId": "c", "avgPrice": 0.5}]
    payouts = {"a": 1.0, "b": 0.0, "c": None}
    profile = only_position_profile(rows, lambda r: payouts[r["conditionId"]])
    assert (profile["n"], profile["won"], profile["lost"], profile["payout_unknown_or_split"]) == (3, 1, 1, 1)
    assert (profile["status_CLOSED"], profile["status_REDEEMABLE"], profile["status_none"]) == (1, 1, 1)
    assert abs(profile["sum_avgPrice"] - 1.6) < 1e-12 and abs(profile["sum_brier"] - (0.01 + 0.04)) < 1e-12


def test_leader_overlap_counts_the_published_top_two_in_a_rerun():
    from analysis.studies.d1_rebuild.frl_r1_v1_v2_compare import leader_overlap

    published = ["a"] * 5 + ["b"] * 4 + ["c"] * 2 + ["d"]
    result = leader_overlap(published, ["a"] * 3 + ["b"] + ["e"] * 2)
    assert result == {"accepted": 6, "top_two_published_trades": 9, "top_two_accepted": 4, "top_two_selected": 2,
                      "leaders": 3, "leaders_also_published": 2}
