import pytest

from analysis.studies.d1_rebuild.frl_r1_entry_timing import (
    TOO_EARLY, classify_open, classify_public, payout_code, price_code,
)


def word(value: int, signed: bool = False) -> str:
    return value.to_bytes(32, "big", signed=signed).hex()


def test_decode_propose_price_reads_fields_and_hashes_the_ancillary_data():
    keccak = pytest.importorskip("Crypto.Hash.keccak")
    from analysis.studies.d1_rebuild.frl_r1_entry_timing import decode_propose_price

    ancillary = b"q: title: Will it rain?,initializer:0000"
    data = (word(7) + word(1_780_000_000) + word(6 * 32) + word(10 ** 18) + word(1_780_007_200) + word(5)
            + word(len(ancillary)) + ancillary.hex().ljust(64 * ((len(ancillary) + 31) // 32), "0"))
    log = {"data": "0x" + data, "topics": ["0x0", "0x" + "0" * 24 + "ab" * 20, "0x" + "0" * 24 + "cd" * 20],
           "blockNumber": "0x10", "logIndex": "0x2", "blockTimestamp": "0x6a1b2c3d", "transactionHash": "0xfeed"}
    decoded = decode_propose_price(log)
    digest = keccak.new(digest_bits=256)
    digest.update(ancillary)
    assert decoded["request_id"] == "0x" + digest.hexdigest()
    assert decoded["requester"] == "0x" + "ab" * 20
    assert (decoded["request_timestamp"], decoded["proposed_price"], decoded["expiration_timestamp"]) == (
        1_780_000_000, 10 ** 18, 1_780_007_200)
    assert (decoded["block"], decoded["log_index"], decoded["block_ts"]) == (16, 2, 0x6a1b2c3d)


def test_price_and_payout_codes_follow_the_adapter_convention():
    assert [price_code(p) for p in (10 ** 18, 0, 5 * 10 ** 17, TOO_EARLY, 3)] == [
        "index0", "index1", "split", "too_early", "other"]
    assert [payout_code(n) for n in ([1, 0], [0, 1], [1, 1])] == ["index0", "index1", "split"]


@pytest.mark.parametrize("status, fills, expected", [
    ("usable", 0, "open"), ("thin", None, "open"), ("stale", 3, "open"),
    ("empty_ask_side", 0, "no_visible_ask_and_no_later_fill"),
    ("empty_ask_side", None, "cannot_verify"), ("stale", 0, "cannot_verify"), ("not_captured", None, "cannot_verify"),
])
def test_classify_open_needs_both_sources_to_call_a_market_not_open(status, fills, expected):
    assert classify_open(status, fills) == expected


def test_classify_public_compares_the_proposal_time_with_entry():
    assert classify_public(100, 100, True) == "proposal_before_entry"
    assert classify_public(101, 100, True) == "no_proposal_before_entry"
    assert classify_public(None, 100, True) == "no_proposal_before_entry"
    assert classify_public(50, 100, False) == "cannot_verify"


def test_reclassify_open_uses_the_other_rule_book_and_keeps_the_fill_evidence():
    from analysis.studies.d1_rebuild.frl_r1_entry_timing import reclassify_open

    def record(trade_ts, r1_status, fills, public="no_proposal_before_entry", group="G1"):
        return {"leader_wallet": "w", "conditionId": "c", "outcome_side": "Yes", "trade_ts": trade_ts,
                "group": group, "fill_rows_after_entry": fills, "public_status": public,
                "open_status": classify_open(r1_status, fills)}
    records = [record(1, "stale", 0), record(2, "not_captured", 0), record(3, "stale", 0, "proposal_before_entry"),
               record(4, "usable", 0, group="G2")]
    book = [{"leader_wallet": "w", "conditionId": "c", "outcome_side": "Yes", "trade_ts": ts,
             "results": {"R6@t_p": {"status": status}}}
            for ts, status in ((1, "empty_ask_side"), (2, "not_captured"), (3, "thin"), (4, "usable"))]
    result = reclassify_open(records, book, "R6@t_p")
    assert result["open_status"] == {"open": 2, "no_visible_ask_and_no_later_fill": 1, "cannot_verify": 1}
    assert result["moves_from_r1"] == {"cannot_verify->no_visible_ask_and_no_later_fill": 1, "cannot_verify->open": 1}
    assert result["cannot_verify_by_book_status"] == {"not_captured": 1}
    assert result["open_and_no_proposal_before_entry"] == 1
