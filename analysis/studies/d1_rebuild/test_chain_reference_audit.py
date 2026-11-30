from __future__ import annotations

import pytest
import hashlib

from analysis.studies.d1_rebuild.chain_reference_audit import decode_wallet_leg, first_block_at_or_after
from analysis.studies.d1_rebuild import chain_reference_audit as chain


def event(words, topic="v2", owner="1" * 40):
    return {
        "address": "0xE111180000d2663C0091e4f400237545B87B996B",
        "topics": [topic, "0x" + "0" * 64, "0x" + "0" * 24 + owner, "0x" + "0" * 64],
        "data": "0x" + "".join(f"{word:064x}" for word in words),
    }


def test_v2_explicit_order_owner_is_not_inverted_to_taker_side():
    row = event([0, 123, 50, 100, 0, 0, 0])
    assert decode_wallet_leg(row, "0x" + "1" * 40, "123", "legacy", "v2") == [
        {"role": "order_owner", "side": "BUY", "price": 0.5},
    ]
    assert decode_wallet_leg(row, "0x" + "2" * 40, "123", "legacy", "v2") == []


def test_v2_wrong_token_or_unrecognized_emitter_is_not_accepted():
    row = event([1, 123, 100, 50, 0, 0, 0])
    assert decode_wallet_leg(row, "0x" + "1" * 40, "456", "legacy", "v2") == []
    row["address"] = "0x" + "9" * 40
    assert decode_wallet_leg(row, "0x" + "1" * 40, "123", "legacy", "v2") == []


def test_v2_invalid_side_is_explicit_error():
    with pytest.raises(ValueError, match="side"):
        decode_wallet_leg(event([2, 123, 100, 50, 0, 0, 0]),
                          "0x" + "1" * 40, "123", "legacy", "v2")


def test_block_search_selects_first_of_equal_timestamp_blocks():
    times = [10,11,11,12,13]
    assert first_block_at_or_after(11,0,4,times.__getitem__) == 1
    with pytest.raises(ValueError,match="outside"):
        first_block_at_or_after(14,0,4,times.__getitem__)


def test_contract_word_encoding_and_historical_block(monkeypatch,tmp_path):
    calls=[]
    def rpc(cache,method,arguments):
        calls.append((method,arguments))
        return "0x12345678"+"0"*56 if method=="web3_sha3" else "0x"+f"{42:064x}"
    monkeypatch.setattr(chain,"rpc",rpc)
    assert chain.read_contract(tmp_path,"0x"+"1"*40,"example(uint256,uint256)",
                               [0,2**255],"0x123")==42
    assert calls[-1][1][1]=="0x123"
    assert calls[-1][1][0]["data"]=="0x12345678"+f"{0:064x}{2**255:064x}"
    with pytest.raises(ValueError,match="uint256"):
        chain.read_contract(tmp_path,"address","example(uint256)",[-1],"latest")


def test_malformed_contract_return_is_not_a_token_reference(monkeypatch,tmp_path):
    monkeypatch.setattr(chain,"rpc",lambda cache,method,args:
                        "0x12345678"+"0"*56 if method=="web3_sha3" else "1"*66)
    with pytest.raises(ValueError,match="one ABI word"):
        chain.read_contract(tmp_path,"address","example()",[],"0x123")


def test_minimized_reference_resolves_public_wallet_without_private_histories():
    wallet="0x"+"1"*40
    receipt={"logs":[event([0,123,50,100,0,0,0])]}
    digest=hashlib.sha256(wallet.encode()).hexdigest()
    assert chain.wallet_for_reference(receipt,digest,"legacy","v2")==wallet
    with pytest.raises(ValueError,match="unique"):
        chain.wallet_for_reference(receipt,"0"*64,"legacy","v2")


def test_empty_chain_report_is_not_a_success():
    with pytest.raises(ValueError,match="nonempty"):
        chain.result_fields([])
