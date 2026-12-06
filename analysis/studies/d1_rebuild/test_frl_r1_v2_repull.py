import gzip
import json

import pytest

from analysis.clients.data_api_v2 import APIContractError
from analysis.studies.d1_rebuild.frl_r1_v2_repull import stream_trades

WALLET = "0xabc"


def raw(ts, tx="0x1", wallet=WALLET, side="BUY", price=0.5):
    return {"proxy_wallet": wallet, "token_id": "7", "condition_id": "0xC", "side": side, "outcome": "Yes",
            "outcome_index": 0, "timestamp": ts, "price": price, "size": 10, "transaction_hash": tx}


class FakeAPI:
    def __init__(self, batches):
        self.batches = batches
        self.filters = None

    def pages(self, endpoint, filters):
        self.filters = filters
        for batch in self.batches:
            yield batch, {}


def test_stream_trades_writes_unique_rows_and_keeps_the_v1_filter(tmp_path):
    api = FakeAPI([[raw(100), raw(100)], [raw(150, tx="0x2"), raw(200, tx="0x3")]])
    meta = stream_trades(api, WALLET, 100, 200, True, tmp_path / "t.jsonl.gz")
    with gzip.open(tmp_path / "t.jsonl.gz", "rt") as handle:
        rows = [json.loads(line) for line in handle]
    assert [r["timestamp"] for r in rows] == [100, 150, 200]
    assert meta["rows"] == 3 and meta["duplicate_rows"] == 1 and meta["pages"] == 2
    assert (meta["first_timestamp"], meta["last_timestamp"]) == (100, 200)
    assert api.filters["taker_only"] == "true" and api.filters["side"] == "BUY"


@pytest.mark.parametrize("bad", [raw(99), raw(150, wallet="0xother"), raw(150, side="SELL")])
def test_stream_trades_rejects_rows_outside_the_requested_population(tmp_path, bad):
    with pytest.raises(APIContractError):
        stream_trades(FakeAPI([[raw(150), bad]]), WALLET, 100, 200, False, tmp_path / "t.jsonl.gz")
    assert not (tmp_path / "t.jsonl.gz").exists()
