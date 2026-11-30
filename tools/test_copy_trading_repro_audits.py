"""Focused source-audit contract tests; run with the custodian VM interpreter."""
from __future__ import annotations

import contextlib
from copy import deepcopy
import gzip
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from reproduce_copy_trading import InputContractError, canonical, read_json, sha256, write_json
import copy_trading_repro_audits as audit


class Facts:
    def __init__(self, root):
        self.root, self.roles = root, {}

    def declared(self, name):
        path = self.root / name
        if not path.is_file():
            raise InputContractError("missing test primitive")
        return path

    def role(self, name):
        if name not in self.roles:
            raise InputContractError("missing test role")
        return self.declared(self.roles[name])

    def json(self, name, value, role=None):
        write_json(self.root / name, value)
        if role:
            self.roles[role] = name
        return name

    def lines(self, name, rows):
        with gzip.GzipFile(filename=str(self.root / name), mode="wb", mtime=0) as handle:
            for row in rows:
                handle.write((canonical(row) + "\n").encode())
        return name


def condition(cid="a", stamp=10, vector=None, labels=None, reason=None):
    return {
        "condition_id": cid, "resolution_ts": stamp,
        "outcomes": {"No": 1., "Yes": 0.} if labels is None else labels,
        "outcomes_by_index": [1., 0.] if vector is None else vector,
        "stored_exclusion_reason": reason, "clock_source": "gamma_closed_time",
    }


def panel():
    return {"schema_version": 1, "seed": 20261024, "rows": [{
        "panel_event": 1,
        "ledger": {"trade_ts": 100, "entry_ts": 3700, "oracle_price_ts": 3750,
                   "conditionId": "c", "outcome_side": "No", "outcome": 1.,
                   "resolution_ts": 4000, "follower_mid_price": .5},
        "raw_trades": [{"timestamp": 100, "conditionId": "c", "outcome": "No",
                        "asset": "123", "side": "BUY", "outcomeIndex": 0}],
        "closed_positions": [{"conditionId": "c", "outcome": "No", "timestamp": 4100}],
        "reference": {"conditionId": "c", "resolution_ts": 4000, "outcomes_by_index": [1., 0.]},
        "quote": {"asset": "123", "conditionId": "c", "target_ts": 3700,
                  "p": .5, "t": 3750, "source": "history"},
    }]}


class ConditionTests(unittest.TestCase):
    def test_derives_usable_without_stored_boolean(self):
        reason = "missing common condition-resolution timestamp"
        result, clocks = audit.condition_accounting([
            condition("a"), condition("b", stamp=None, reason=reason),
            condition("c", vector=[], labels={}),
            condition("d", labels={}),
        ])
        self.assertEqual((result["records"], result["usable_records"], result["unusable_records"]), (4, 1, 3))
        self.assertEqual(result["legacy_null_reason_records"], 2)
        self.assertTrue(result["accounting_complete"])
        self.assertEqual(clocks["clock_sources"]["gamma_closed_time"], 4)

    def test_precomputed_verdict_rejected(self):
        row = condition()
        row["usable"] = True
        with self.assertRaises(InputContractError):
            audit.condition_accounting([row])

    def test_missing_field_rejected(self):
        row = condition()
        del row["outcomes_by_index"]
        with self.assertRaises(InputContractError):
            audit.condition_accounting([row])

    def test_unrecognized_vector_rejected(self):
        with self.assertRaises(InputContractError):
            audit.condition_accounting([condition(vector=[.5, .5])])

    def test_wrong_stored_reason_not_used_as_measurement(self):
        with self.assertRaises(InputContractError):
            audit.condition_accounting([condition(reason="missing one-hot binary outcome vector")])

    def test_duplicate_or_unordered_conditions_rejected(self):
        with self.assertRaises(InputContractError):
            audit.condition_accounting([condition("b"), condition("a")])


class PanelTests(unittest.TestCase):
    def test_all_comparisons_recomputed(self):
        result = audit.reference_panel(panel())
        self.assertEqual(result["sample_size"], 1)
        self.assertTrue(result["all_reference_checks_match"])
        self.assertEqual(result["matches"]["indexed_payoff_matches"], 1)

    def test_wrong_quote_fields_do_not_pass(self):
        for field, value in (("asset", "456"), ("conditionId", "other"), ("target_ts", 3701),
                             ("t", 3751), ("p", .6), ("source", "trades")):
            with self.subTest(field=field):
                facts = panel()
                facts["rows"][0]["quote"][field] = value
                result = audit.reference_panel(facts)
                self.assertFalse(result["all_reference_checks_match"])
                self.assertEqual(result["matches"]["exact_token_quote_matches"], 0)

    def test_wrong_reference_join_is_fatal(self):
        facts = panel()
        facts["rows"][0]["reference"]["conditionId"] = "other"
        with self.assertRaises(InputContractError):
            audit.reference_panel(facts)

    def test_wrong_raw_join_is_fatal(self):
        facts = panel()
        facts["rows"][0]["raw_trades"][0]["timestamp"] += 1
        with self.assertRaises(InputContractError):
            audit.reference_panel(facts)

    def test_wrong_index_is_not_stored_agreement(self):
        facts = panel()
        facts["rows"][0]["raw_trades"][0]["outcomeIndex"] = 1
        self.assertEqual(audit.reference_panel(facts)["matches"]["indexed_payoff_matches"], 0)

    def test_ambiguous_raw_identity_fails_closed(self):
        facts = panel()
        other = dict(facts["rows"][0]["raw_trades"][0], asset="456")
        facts["rows"][0]["raw_trades"].append(other)
        with self.assertRaises(InputContractError):
            audit.reference_panel(facts)

    def test_missing_primitive_or_stored_verdict_rejected(self):
        for mutation in ("remove", "verdict"):
            facts = panel()
            if mutation == "remove":
                del facts["rows"][0]["quote"]["p"]
            else:
                facts["rows"][0]["exact_token_quote_matches"] = True
            with self.assertRaises(InputContractError):
                audit.reference_panel(facts)

    def test_absent_unique_wallet_clock_is_not_a_zero_timestamp(self):
        facts = panel()
        facts["rows"][0]["closed_positions"] = []
        result = audit.reference_panel(facts)
        self.assertEqual(result["wallet_clock_unique"], 0)
        self.assertIsNone(result["checks"][0]["wallet_clock_admissible"])


class RPCTests(unittest.TestCase):
    def test_missing_rpc_is_fatal_not_an_empty_response(self):
        rpc = audit.FrozenRPC([{"method": "eth_blockNumber", "params": [], "result": "0x1"}])
        self.assertEqual(rpc("eth_blockNumber", []), "0x1")
        with self.assertRaises(InputContractError):
            rpc("eth_getLogs", [{}])

    def test_null_or_missing_result_rejected(self):
        for row in ({"method": "m", "params": [], "result": None}, {"method": "m", "params": []}):
            with self.assertRaises(InputContractError):
                audit.FrozenRPC([row])

    def test_duplicate_response_rejected(self):
        row = {"method": "m", "params": [], "result": []}
        with self.assertRaises(InputContractError):
            audit.FrozenRPC([row, row])

    def test_candidate_checker_cannot_swallow_missing_input(self):
        from analysis.studies.d1_rebuild import candidate_clock_chain_audit as chain
        rpc = audit.FrozenRPC([{"method": "eth_blockNumber", "params": [], "result": "0x1"}])
        with self.assertRaises(InputContractError):
            chain.check_reference({"resolution_ts": 10, "reference_payouts": [1., 0.],
                                   "sequence": 1, "conditionId": "c"}, rpc, 20)

    def test_receipt_wrong_request_join_rejected(self):
        with self.assertRaises(InputContractError):
            audit.FrozenRPC([{"method": "eth_getTransactionReceipt", "params": ["0xaa"],
                              "result": {"transactionHash": "0xbb", "logs": [],
                                         "blockNumber": "0x1", "status": "0x1"}}])

    def test_log_wrong_condition_topic_rejected(self):
        with self.assertRaises(InputContractError):
            audit.FrozenRPC([{
                "method": "eth_getLogs",
                "params": [{"address": "0xa", "fromBlock": "0x1", "toBlock": "0x3", "topics": ["0xb", "0xc"]}],
                "result": [{"address": "0xa", "blockNumber": "0x2", "topics": ["0xb", "0xd"], "data": "0x"}],
            }])


class CandidateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.facts = Facts(self.root)

    def tearDown(self):
        self.temp.cleanup()

    def index(self, trades=None):
        trade_rows = trades if trades is not None else [
            [1, 1, 100000, "1", "c", "No", "BUY", .5, 10., [300000, 1., "chain"]]]
        tape = self.facts.lines("trades.gz", trade_rows)
        scores = self.facts.lines("scores.gz", [[i, 1, i, .2, 1., .1] for i in range(1, 11)])
        return self.facts.json("index.json", {
            "schema_version": 1, "arm": "historical",
            "window": {"start_ts": 90000, "end_ts": 400000, "score_since_ts": 1},
            "wallets": [[1, "wallet", 1, 5, 10, 10, 10, 0, 0, 0]],
            "trades": tape, "scores": scores,
        })

    def test_memory_projection_derives_reference_status(self):
        path = self.index([
            [1, 1, 100000, "1", "a", "No", "BUY", .5, 10., None],
            [2, 1, 100001, "1", "b", "No", "BUY", .5, 10., [None, None, "chain"]],
            [3, 1, 100002, "1", "c", "No", "BUY", .5, 10., [300000, None, "chain"]],
            [4, 1, 100003, "1", "d", "No", "BUY", .5, 10., [300000, 1., "chain"]],
        ])
        db, counts = audit.project_event_store(self.facts, self.root / path)
        try:
            self.assertEqual(counts, {"trade_rows": 4, "score_rows": 10})
            self.assertEqual(db.execute("SELECT resolution_status FROM trade_events ORDER BY event_id").fetchall(),
                             [(0,), (1,), (2,), (3,)])
        finally:
            db.close()
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["index.json", "scores.gz", "trades.gz"])

    def test_event_id_order_is_not_replaced_by_timestamp_order(self):
        path = self.index([
            [2, 1, 100000, "1", "c", "No", "BUY", .5, 10., [300000, 1., "chain"]],
            [1, 1, 100001, "1", "c", "No", "BUY", .5, 10., [300000, 1., "chain"]],
        ])
        with self.assertRaises(InputContractError):
            audit.project_event_store(self.facts, self.root / path)

    def test_malformed_reference_and_missing_tape_rejected(self):
        path = self.index([[1, 1, 100000, "1", "c", "No", "BUY", .5, 10., True]])
        with self.assertRaises(InputContractError):
            audit.project_event_store(self.facts, self.root / path)
        (self.root / "trades.gz").unlink()
        with self.assertRaises(InputContractError):
            audit.project_event_store(self.facts, self.root / path)

    def test_public_engine_first_exit_and_cap_order(self):
        from analysis.studies.d1_rebuild import oos_sqlite_study as sql
        rows = [
            [1, 1, 100000, "1", "c", "No", "BUY", .5, 10., [300000, 1., "chain"]],
            [2, 1, 100001, "1", "c", "No", "BUY", .5, 10., [300000, 1., "chain"]],
            [3, 1, 200000, "1", "c", "No", "BUY", .5, 10., [300000, 1., "chain"]],
            [4, 1, 200001, "1", "d", "No", "BUY", .5, 10., [200002, 1., "chain"]],
            [5, 1, 200003, "1", "e", "No", "BUY", .5, 10., [300000, 1., "chain"]],
        ]
        path = self.index(rows)
        db, _ = audit.project_event_store(self.facts, self.root / path)
        accepted = [{"trade_ts": 100000, "leader_wallet": "wallet", "conditionId": "c",
                     "outcome_side": "No", "follower_mid_price": .5, "oracle_price_ts": 103600,
                     "price_source": "oracle_history"}]
        with patch.object(sql, "open_event_db", return_value=db):
            result = sql.run_disk_simulator(
                self.root / "never-created", self.root / "output",
                price_oracle=audit.CompleteAcceptedPriceStore(accepted), prefetch=False)
        diag = result["input_diagnostics"]
        self.assertEqual(diag["selected_buy_candidates"], 5)
        self.assertEqual(diag["follow_events_accepted"], 1)
        self.assertEqual(diag["follow_events_suppressed_by_same_day_follow_cap"], 1)
        self.assertEqual(diag["follow_events_suppressed_by_prior_follow_cap"], 1)
        self.assertEqual(diag["follow_events_entry_not_before_resolution"], 1)
        self.assertEqual(diag["follow_events_price_missing"], 1)
        self.assertTrue(result["candidate_accounting"]["selected_candidates_reconciled"])
        self.assertFalse((self.root / "never-created").exists())

    def test_complete_store_absence_has_only_explicit_conditional_meaning(self):
        rows = [{"trade_ts": 100, "leader_wallet": "wallet", "conditionId": "c", "outcome_side": "No",
                 "follower_mid_price": .5, "oracle_price_ts": 3700, "price_source": "oracle_history"}]
        oracle = audit.CompleteAcceptedPriceStore(rows)
        self.assertIsNone(oracle({"trade_ts": 101, "wallet": "wallet", "conditionId": "c", "outcome_side": "No"}, 3701))
        with self.assertRaises(InputContractError):
            oracle({"trade_ts": 100, "wallet": "wallet", "conditionId": "c", "outcome_side": "No"}, 3710)


class DelayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.facts = Facts(self.root)
        self.metrics = self.root / "analysis/metrics_v2"
        arms = {}
        self.expected_keys = []
        for arm, folder in audit.FOLDERS.items():
            # Original identity order deliberately differs from chronological
            # event-key order and from serialized observation order.
            events = [{
                "source_event_id": identity, "trade_ts": stamp, "leader_wallet": wallet,
                "conditionId": "c", "outcome_side": "No", "resolution_ts": 1000000, "outcome": 1.,
            } for identity, stamp, wallet in ((1, 2000, "b"), (2, 1000, "a"))]
            keys = [(row["trade_ts"], row["leader_wallet"], "c", "no") for row in events]
            self.expected_keys = keys
            observations = [{"event": list(key), "delay_seconds": seconds, "t": key[0] + seconds, "p": .5}
                            for seconds in audit.PARAMETERS["delays_seconds"] for key in reversed(keys)]
            arms[arm] = {"events": events, "observations": observations}
            trades = [{**{key: value for key, value in row.items() if key != "source_event_id"},
                       "price_source": "oracle_history", "entry_ts": row["trade_ts"] + 3600}
                      for row in events]
            write_json(self.metrics / folder / "complete_wallets_ledger.json.gz", {"trades": trades})
        self.delay = {"schema_version": 1, "parameters": audit.PARAMETERS, "arms": arms}
        self.extra = {"schema_version": 1, "delay_seconds": 60, "arms": {arm: [] for arm in audit.FOLDERS}}
        self.flush()

    def tearDown(self):
        self.temp.cleanup()

    def flush(self):
        self.facts.json("delay.json.gz", self.delay, "audit_delay_observations")
        self.facts.json("extra.json.gz", self.extra, "audit_delay_one_minute_lookups")

    def run_minimal(self):
        from analysis.studies.d1_rebuild import wi212_latency_decay_audit as method
        orders = []

        def inference(rows, events, draws, seed):
            pairs = list(rows)
            orders.append([key for key, row in pairs])
            return {"n": len(pairs)}

        with patch.object(method, "inference_summary", side_effect=inference), patch.object(
                method, "paired_difference_summary", return_value={}):
            result = audit.delay_checks(self.facts, self.metrics)
        return result, orders

    def test_original_order_controls_available_cluster_insertion(self):
        _, orders = self.run_minimal()
        self.assertEqual(orders[0], self.expected_keys)
        self.assertEqual(orders[1], sorted(self.expected_keys))
        _, repeated = self.run_minimal()
        self.assertEqual(orders, repeated)

    def test_nonmonotone_original_identity_is_fatal(self):
        self.delay["arms"]["historical"]["events"].reverse()
        self.flush()
        with self.assertRaises(InputContractError):
            self.run_minimal()

    def test_stored_returns_or_common_support_flags_rejected(self):
        for key in ("return_pct", "on_all_delay_common_support"):
            self.delay["arms"]["historical"]["observations"][0][key] = True
            self.flush()
            with self.assertRaises(InputContractError):
                self.run_minimal()
            del self.delay["arms"]["historical"]["observations"][0][key]

    def test_bad_delay_quote_is_not_silently_excluded(self):
        self.delay["arms"]["historical"]["observations"][0]["p"] = 1.
        self.flush()
        with self.assertRaises(InputContractError):
            self.run_minimal()

    def test_omitted_rejected_lookup_is_not_silently_empty(self):
        self.delay["arms"]["historical"]["observations"] = [
            row for row in self.delay["arms"]["historical"]["observations"]
            if not (row["delay_seconds"] == 60 and row["event"][1] == "a")]
        self.flush()
        with self.assertRaises(InputContractError):
            self.run_minimal()

    def test_explicit_unrecovered_lookup_leaves_cause_unreported(self):
        arm = self.delay["arms"]["historical"]
        removed = next(row for row in arm["observations"] if row["delay_seconds"] == 60)
        arm["observations"].remove(removed)
        self.extra["arms"]["historical"] = [{
            "event": removed["event"], "status": "unrecovered", "quote": None, "source_response_sha256": [],
        }]
        self.flush()
        result, _ = self.run_minimal()
        self.assertEqual(result["residual_claim_fields"][0]["unrecovered_lookups"], 1)
        actual = read_json(self.metrics / "wi212_latency_decay_audit_60d.json")
        self.assertNotIn("excluded", actual["historical"]["delays"][0]["coverage"])

    def test_infeasible_fill_is_measured_from_recovered_quote(self):
        arm = self.delay["arms"]["historical"]
        removed = next(row for row in arm["observations"] if row["delay_seconds"] == 60)
        arm["observations"].remove(removed)
        self.extra["arms"]["historical"] = [{
            "event": removed["event"], "status": "observed",
            "quote": {"p": 1., "t": removed["t"], "source": "oracle_history"},
            "source_response_sha256": ["a" * 64],
        }]
        self.flush()
        self.run_minimal()
        actual = read_json(self.metrics / "wi212_latency_decay_audit_60d.json")
        self.assertEqual(actual["historical"]["delays"][0]["coverage"]["excluded"]["infeasible_fill"], 1)


class ImmutableRecoveryTests(unittest.TestCase):
    def test_explicit_cache_roots_agree_or_fail_closed(self):
        from prepare_copy_trading_audits import quote_reader
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ("price_history", "market_trades"):
                (root / "analysis/data" / name).mkdir(parents=True)

            class Prep:
                source = root

                @staticmethod
                def source_file(value, role):
                    return value

            other = root / "other"
            path = Path("analysis/data/price_history/example.json.gz")
            write_json(root / path, [{"t": 1, "p": .5}])
            write_json(other / path, [{"t": 1, "p": .5}])
            client = quote_reader(Prep(), [root, other])
            try:
                self.assertEqual(client.capture("price_history", "example.json"), [{"t": 1, "p": .5}])
                self.assertEqual(len(client.response_paths), 2)
                with self.assertRaises(FileNotFoundError):
                    client.capture("price_history", "missing.json")
            finally:
                client._session.close()
            write_json(other / path, [{"t": 1, "p": .6}])
            client = quote_reader(Prep(), [root, other])
            try:
                with self.assertRaises(InputContractError):
                    client.capture("price_history", "example.json")
            finally:
                client._session.close()

    def test_original_delay_db_is_readonly_and_ordered(self):
        from prepare_copy_trading_audits import recover_delay_events
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "analysis/data/historical_event_store_v2.sqlite"
            path.parent.mkdir(parents=True)
            with contextlib.closing(sqlite3.connect(path)) as db:
                with db:
                    db.executescript("""
                        CREATE TABLE source_wallets(wallet_id INTEGER,wallet TEXT);
                        CREATE TABLE trade_events(event_id INTEGER,wallet_id INTEGER,ts INTEGER,asset TEXT,
                            condition_id TEXT,outcome_side TEXT,resolution_ts INTEGER,outcome REAL);
                        INSERT INTO source_wallets VALUES (1,'a');
                        INSERT INTO trade_events VALUES (2,1,1000,'1','c','No',10000,1.);
                        INSERT INTO trade_events VALUES (1,1,2000,'2','d','No',10000,0.);
                    """)
            before = sha256(path)

            class Prep:
                source = root

                @staticmethod
                def source_file(value, role):
                    return value

            controlling = {(1000, "a", "c", "no"): {"resolution_ts": 10000, "outcome": 1.},
                           (2000, "a", "d", "no"): {"resolution_ts": 10000, "outcome": 0.}}
            rows, _ = recover_delay_events(Prep(), "historical", controlling)
            self.assertEqual([row["source_event_id"] for row in rows.values()], [1, 2])
            self.assertEqual(before, sha256(path))
            self.assertFalse(Path(str(path) + "-wal").exists())
            self.assertFalse(Path(str(path) + "-shm").exists())


if __name__ == "__main__":
    unittest.main()
