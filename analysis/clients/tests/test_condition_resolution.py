from __future__ import annotations

import gzip
import json

from analysis.clients import gamma
from analysis.clients.polygon_resolution import (
    CONDITION_RESOLUTION_TOPIC,
    PolygonResolutionClient,
    decode_condition_resolution_log,
)
from analysis.collectors.condition_resolution_map import (
    build_condition_record,
    export_compact_map,
    inventory_conditions,
    merge_requested_conditions,
    merge_source_inventory,
    migrate_json_records,
    open_state_db,
    set_refresh_scope,
    set_unusable_refresh_scope,
    store_condition_records,
    summarize_state,
)
from analysis.studies.d1_rebuild.simulator_v2 import load_condition_resolution_map


CONDITION_ID = "0x" + "1" * 64
QUESTION_ID = "0x" + "2" * 64
ORACLE = "0x65070be91477460d8a7aeeb94ef92fe056c2f2a7"


class _Response:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def _word(value: int) -> str:
    return f"{value:064x}"


def _resolution_log() -> dict:
    return {
        "address": "0x4d97dcd97ec945f40cf65f87097ace5ea0476045",
        "topics": [
            CONDITION_RESOLUTION_TOPIC,
            CONDITION_ID,
            "0x" + "0" * 24 + ORACLE[2:],
            QUESTION_ID,
        ],
        "data": "0x" + "".join([
            _word(2),
            _word(64),
            _word(2),
            _word(0),
            _word(1),
        ]),
        "blockNumber": hex(1234),
        "blockHash": "0x" + "3" * 64,
        "transactionHash": "0x" + "4" * 64,
        "transactionIndex": "0x5",
        "logIndex": "0x6",
        "removed": False,
    }


def _gamma_market(closed_time="2026-05-04 06:19:06+00") -> dict:
    return {
        "id": "1706298",
        "question": "Example market?",
        "conditionId": CONDITION_ID,
        "questionID": QUESTION_ID,
        "closed": True,
        "closedTime": closed_time,
        "umaEndDate": "2026-05-04T06:19:06Z",
        "umaResolutionStatus": "resolved",
        "resolvedBy": ORACLE,
        "outcomes": '["Yes", "No"]',
        "outcomePrices": '["0", "1"]',
        "clobTokenIds": '["10", "11"]',
        "updatedAt": "2026-05-05T06:02:47Z",
    }


def test_gamma_condition_batch_uses_repeated_parameters(monkeypatch):
    captured = {}

    def fake_get(url, params=None, timeout=20):
        captured["params"] = params
        return _Response([])

    monkeypatch.setattr(gamma, "_get", fake_get)
    gamma.get_markets_by_condition_ids([CONDITION_ID, "0x" + "5" * 64])

    assert [value for key, value in captured["params"] if key == "condition_ids"] == [
        CONDITION_ID,
        "0x" + "5" * 64,
    ]
    assert ("closed", "true") in captured["params"]


def test_decodes_condition_resolution_payout_vector():
    decoded = decode_condition_resolution_log(_resolution_log())
    assert decoded["condition_id"] == CONDITION_ID
    assert decoded["question_id"] == QUESTION_ID
    assert decoded["oracle"] == ORACLE
    assert decoded["outcome_slot_count"] == 2
    assert decoded["payout_numerators"] == [0, 1]
    assert decoded["outcomes_by_index"] == [0.0, 1.0]
    assert decoded["block_number"] == 1234


def test_condition_record_prefers_chain_and_records_exact_gamma_agreement():
    chain = decode_condition_resolution_log(_resolution_log())
    chain["block_timestamp"] = 1777875546
    market = _gamma_market()

    record = build_condition_record(CONDITION_ID, market, chain, {})

    assert record["resolution_ts"] == 1777875546
    assert record["clock_source"] == "polygon_condition_resolution"
    assert record["outcome_source"] == "polygon_condition_resolution"
    assert record["outcomes"] == {"Yes": 0.0, "No": 1.0}
    assert record["clock_validation"]["status"] == "exact_match"
    assert record["clock_validation"]["difference_seconds"] == 0
    assert record["question_id_match"] is True
    assert record["usable_for_simulation"] is True


def test_condition_record_uses_qualified_gamma_fallback_when_chain_is_absent():
    market = _gamma_market("2021-10-01 18:42:07+00")
    market["outcomePrices"] = (
        '["0.00000001883191515923726367321829837574535", '
        '"0.9999999811680848407627363267817016"]'
    )

    record = build_condition_record(CONDITION_ID, market, None, {})

    assert record["resolution_ts"] == 1633113727
    assert record["clock_source"] == "gamma_closed_time"
    assert record["outcome_source"] == "gamma_outcome_prices"
    assert record["outcomes"] == {"Yes": 0.0, "No": 1.0}
    assert record["clock_validation"]["status"] == "gamma_only"
    assert record["usable_for_simulation"] is True


def test_condition_record_rejects_ambiguous_terminal_outcomes():
    market = _gamma_market()
    market["outcomePrices"] = '["0.4", "0.6"]'

    record = build_condition_record(CONDITION_ID, market, None, {})

    assert record["outcomes"] == {}
    assert record["usable_for_simulation"] is False
    assert "binary outcome" in record["exclusion_reason"]


def test_condition_record_can_label_chain_vector_from_observed_indices():
    chain = decode_condition_resolution_log(_resolution_log())
    chain["block_timestamp"] = 1777875546
    observed = {
        "labels_by_index": {"0": ["Up"], "1": ["Down"]},
        "unindexed_labels": [],
    }

    record = build_condition_record(CONDITION_ID, None, chain, observed)

    assert record["outcomes"] == {"Up": 0.0, "Down": 1.0}
    assert record["label_source"] == "observed_outcome_index"
    assert record["usable_for_simulation"] is True


def test_condition_record_rejects_gamma_observed_label_order_disagreement():
    chain = decode_condition_resolution_log(_resolution_log())
    chain["block_timestamp"] = 1777875546
    observed = {
        "labels_by_index": {"0": ["No"], "1": ["Yes"]},
        "unindexed_labels": [],
    }

    record = build_condition_record(
        CONDITION_ID,
        _gamma_market(),
        chain,
        observed,
    )

    assert record["label_validation"]["status"] == "mismatch"
    assert record["usable_for_simulation"] is False
    assert "outcome-index labels disagree" in record["exclusion_reason"]


def test_condition_record_accepts_punctuation_only_label_difference():
    chain = decode_condition_resolution_log(_resolution_log())
    chain["block_timestamp"] = 1777875546
    market = _gamma_market()
    market["outcomes"] = '["St. John\'s Red Storm", "Seton Hall Pirates"]'
    observed = {
        "labels_by_index": {
            "0": ["St. Johns Red Storm"],
            "1": ["Seton Hall Pirates"],
        },
        "unindexed_labels": [],
    }

    record = build_condition_record(CONDITION_ID, market, chain, observed)

    assert record["label_validation"]["status"] == "normalized_match"
    assert record["usable_for_simulation"] is True


def test_condition_record_identifies_negative_risk_resolver_role_difference():
    chain = decode_condition_resolution_log(_resolution_log())
    chain["block_timestamp"] = 1777875546
    chain["oracle"] = "0xd91e80cf2e7be2e162c6513ced06f1dd0da35296"
    market = _gamma_market()
    market["negRisk"] = True
    market["resolvedBy"] = "0x2f5e3684cb1f318ec51b00edba38d79ac2c0aa9d"

    record = build_condition_record(CONDITION_ID, market, chain, {})

    assert record["resolver_match"] is False
    assert record["resolver_comparison"]["status"] == (
        "expected_neg_risk_role_difference"
    )
    assert record["usable_for_simulation"] is True


def test_condition_record_identifies_known_ctf_adapter_version_difference():
    chain = decode_condition_resolution_log(_resolution_log())
    chain["block_timestamp"] = 1777875546
    chain["oracle"] = "0x157ce2d672854c848c9b79c49a8cc6cc89176a49"
    market = _gamma_market()
    market["resolvedBy"] = "0x6a9d222616c90fca5754cd1333cfd9b7fb6a4f74"

    record = build_condition_record(CONDITION_ID, market, chain, {})

    assert record["resolver_match"] is False
    assert record["resolver_comparison"]["status"] == (
        "expected_ctf_adapter_version_difference"
    )
    assert record["usable_for_simulation"] is True


def test_condition_inventory_streams_plain_and_gzip_wallets(tmp_path):
    second_condition = "0x" + "6" * 64
    payload = {
        "wallet": "0x" + "7" * 40,
        "trades": [
            {"conditionId": CONDITION_ID, "outcome": "Yes", "outcomeIndex": 0},
            {"conditionId": second_condition, "outcome": "Down"},
        ],
        "closed_positions": [
            {"conditionId": CONDITION_ID, "outcome": "No", "outcomeIndex": 1},
        ],
    }
    plain = tmp_path / "wallet.json"
    compressed = tmp_path / "wallet.json.gz"
    plain.write_text(json.dumps(payload), encoding="utf-8")
    with gzip.open(compressed, "wt", encoding="utf-8") as file:
        json.dump(payload, file)

    expected = None
    for path in (plain, compressed):
        condition_ids, observed, counts = inventory_conditions([path])
        result = (condition_ids, observed, counts)
        if expected is None:
            expected = result
        else:
            assert result == expected

    assert expected[0] == {CONDITION_ID, second_condition}
    assert expected[1][CONDITION_ID]["labels_by_index"] == {
        "0": ["Yes"],
        "1": ["No"],
    }
    assert expected[1][second_condition]["unindexed_labels"] == ["Down"]
    assert expected[2]["files_loaded"] == 1
    assert expected[2]["trades_rows"] == 2
    assert expected[2]["closed_positions_rows"] == 1


def test_block_timestamp_falls_back_from_missing_batch_item(monkeypatch):
    client = PolygonResolutionClient(fallback_rpc_urls=())
    calls = []

    def fake_post(payload, rpc_url=None):
        calls.append(payload)
        if isinstance(payload, list):
            return []
        return {"id": 1, "jsonrpc": "2.0", "result": {"timestamp": "0x64"}}

    monkeypatch.setattr(client, "_post", fake_post)

    assert client.get_block_timestamps([1234]) == {1234: 100}
    assert len(calls) == 2


def test_single_block_uses_fallback_provider(monkeypatch):
    client = PolygonResolutionClient(
        rpc_url="https://primary.example",
        fallback_rpc_urls=("https://fallback.example",),
    )

    def fake_post(payload, rpc_url=None):
        if rpc_url == "https://primary.example":
            return {"id": 1, "jsonrpc": "2.0", "result": None}
        return {"id": 1, "jsonrpc": "2.0", "result": {"timestamp": "0xc8"}}

    monkeypatch.setattr(client, "_post", fake_post)

    assert client._get_single_block_timestamp(5678) == 200


def test_sqlite_state_round_trips_to_compact_simulator_map(tmp_path):
    chain = decode_condition_resolution_log(_resolution_log())
    chain["block_timestamp"] = 1777875546
    record = build_condition_record(CONDITION_ID, _gamma_market(), chain, {})
    connection = open_state_db(tmp_path / "state.sqlite")
    try:
        merge_requested_conditions(connection, [CONDITION_ID], {})
        store_condition_records(connection, {CONDITION_ID: record})
        summary = summarize_state(connection)
        output = export_compact_map(
            tmp_path / "map.json.gz",
            connection,
            [],
            summary,
            "https://rpc.example",
        )
    finally:
        connection.close()

    payload = load_condition_resolution_map(str(output))
    compact = payload["conditions"][CONDITION_ID]
    assert payload["schema_version"] == 2
    assert summary["record_coverage"] == 1.0
    assert summary["usable_conditions"] == 1
    assert compact == {
        "resolution_ts": 1777875546,
        "clock_source": "polygon_condition_resolution",
        "outcome_source": "polygon_condition_resolution",
        "outcomes": {"Yes": 0.0, "No": 1.0},
        "outcomes_by_index": [0.0, 1.0],
        "usable_for_simulation": True,
    }


def test_schema_v1_checkpoint_migrates_in_streaming_batches(tmp_path):
    chain = decode_condition_resolution_log(_resolution_log())
    chain["block_timestamp"] = 1777875546
    record = build_condition_record(CONDITION_ID, _gamma_market(), chain, {})
    checkpoint = tmp_path / "legacy.json.gz"
    with gzip.open(checkpoint, "wt", encoding="utf-8") as file:
        json.dump({
            "schema_version": 1,
            "requested_condition_ids": [CONDITION_ID] * 100,
            "conditions": {CONDITION_ID: record},
        }, file)

    connection = open_state_db(tmp_path / "state.sqlite")
    try:
        migrated = migrate_json_records(connection, checkpoint, batch_size=1)
        migrated_again = migrate_json_records(connection, checkpoint, batch_size=1)
        stored = connection.execute(
            "SELECT COUNT(*) FROM condition_records"
        ).fetchone()[0]
        requested = connection.execute(
            "SELECT COUNT(*) FROM requested_conditions"
        ).fetchone()[0]
    finally:
        connection.close()

    assert migrated == 1
    assert migrated_again == 0
    assert stored == 1
    assert requested == 1


def test_state_inventories_merge_across_resumptions(tmp_path):
    second_condition = "0x" + "6" * 64
    connection = open_state_db(tmp_path / "state.sqlite")
    try:
        merge_requested_conditions(connection, [CONDITION_ID], {
            CONDITION_ID: {
                "labels_by_index": {"0": ["Yes"]},
                "unindexed_labels": [],
            },
        })
        merge_requested_conditions(connection, [CONDITION_ID], {
            CONDITION_ID: {
                "labels_by_index": {"1": ["No"]},
                "unindexed_labels": ["Unknown"],
            },
        })
        merge_requested_conditions(connection, [second_condition], {})
        set_refresh_scope(connection, [second_condition])
        first_inventory = {"directory": "historical", "files_selected": 10}
        second_inventory = {"directory": "oos", "files_selected": 2}
        merge_source_inventory(connection, [first_inventory])
        merged_inventory = merge_source_inventory(
            connection,
            [first_inventory, second_inventory],
        )
        requested = connection.execute(
            "SELECT condition_id FROM requested_conditions ORDER BY condition_id"
        ).fetchall()
        observed_json = connection.execute(
            "SELECT observed_json FROM requested_conditions WHERE condition_id = ?",
            (CONDITION_ID,),
        ).fetchone()[0]
        refresh_scope = connection.execute(
            "SELECT condition_id FROM refresh_scope"
        ).fetchall()
    finally:
        connection.close()

    assert requested == [(CONDITION_ID,), (second_condition,)]
    assert json.loads(observed_json) == {
        "labels_by_index": {"0": ["Yes"], "1": ["No"]},
        "unindexed_labels": ["Unknown"],
    }
    assert refresh_scope == [(second_condition,)]
    assert merged_inventory == [first_inventory, second_inventory]


def test_unusable_refresh_scope_preserves_usable_records(tmp_path):
    usable_condition = "0x" + "7" * 64
    unusable_condition = "0x" + "8" * 64
    missing_condition = "0x" + "9" * 64
    connection = open_state_db(tmp_path / "state.sqlite")
    try:
        selected = [usable_condition, unusable_condition, missing_condition]
        merge_requested_conditions(connection, selected, {})
        store_condition_records(connection, {
            usable_condition: {
                "usable_for_simulation": True,
                "resolution_ts": 100,
                "outcomes": {"Yes": 1.0, "No": 0.0},
                "outcomes_by_index": [1.0, 0.0],
            },
            unusable_condition: {
                "usable_for_simulation": False,
                "resolution_ts": None,
                "outcomes": {},
                "outcomes_by_index": [],
                "exclusion_reason": "missing_resolution_clock",
            },
        })

        set_unusable_refresh_scope(connection, selected)

        refresh_scope = connection.execute(
            "SELECT condition_id FROM refresh_scope ORDER BY condition_id"
        ).fetchall()
    finally:
        connection.close()

    assert refresh_scope == [
        (unusable_condition,),
        (missing_condition,),
    ]