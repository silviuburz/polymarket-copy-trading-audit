from analysis.studies.d1_rebuild.wi211_closed_position_timestamp_audit import (
    parse_timestamp,
    summarize_traders,
)


def test_parse_timestamp_accepts_epoch_and_iso_utc():
    assert parse_timestamp(1704067200) == 1704067200
    assert parse_timestamp("2024-01-01T00:00:00Z") == 1704067200
    assert parse_timestamp("2024-01-01") == 1704067200
    assert parse_timestamp(0) is None
    assert parse_timestamp("not-a-date") is None


def test_shared_contract_with_different_wallet_timestamps_is_detected():
    condition_id = "0x" + "1" * 64
    traders = [
        {
            "wallet": "0x" + "a" * 40,
            "trades": [{
                "conditionId": condition_id,
                "outcome": "Yes",
                "timestamp": 1700000000,
            }],
            "closed_positions": [{
                "conditionId": condition_id,
                "outcome": "Yes",
                "timestamp": 1700000000,
                "endDate": "2024-01-01T00:00:00Z",
            }],
        },
        {
            "wallet": "0x" + "b" * 40,
            "trades": [{
                "conditionId": condition_id,
                "outcome": "Yes",
                "timestamp": 1700003600,
            }],
            "closed_positions": [{
                "conditionId": condition_id,
                "outcome": "Yes",
                "timestamp": 1700003600,
                "endDate": "2024-01-01T00:00:00Z",
            }],
        },
    ]

    result = summarize_traders(traders)

    assert result["counts"]["shared_market_side_groups"] == 1
    assert result["counts"]["shared_groups_different_timestamps"] == 1
    assert result["rates"]["shared_groups_with_identical_timestamp"] == 0
    assert result["rates"]["timestamp_equals_last_fill"] == 1
    assert result["distributions"]["shared_market_side_timestamp_range_hours"]["median"] == 1