"""Contract and failure-path tests; fixtures are synthetic, never research data."""
from __future__ import annotations

from dataclasses import asdict
import gzip
import json
from pathlib import Path
from types import SimpleNamespace
import socket
import sqlite3
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import reproduce_copy_trading as repro
from copy_trading_repro_numeric import follow_ledger


def bundle(tmp_path, *, blockers=None, components=None):
    root = tmp_path / "input"
    root.mkdir()
    facts = root / "facts.json"
    repro.write_json(facts, {"value": 2})
    manifest = {
        "schema_version": 1, "bundle_format": "copy-trading-normalized-facts-v1",
        "contract_sha256": repro.sha256(repro.CONTRACT_PATH),
        "files": [{"path": "facts.json", "bytes": facts.stat().st_size,
                   "sha256": repro.sha256(facts), "role": "accounting_endpoint_facts"}],
        "available_components": components or ["accounting"], "blocked_components": blockers or [],
    }
    repro.write_json(root / "input_manifest.json", manifest)
    return repro.Bundle(root)


def test_missing_manifest_is_explicit(tmp_path):
    with pytest.raises(repro.InputContractError, match="required input manifest missing"):
        repro.Bundle(tmp_path)


def test_corrupt_bytes_fail_before_output(tmp_path):
    source = bundle(tmp_path)
    (source.root / "facts.json").write_text("different", encoding="utf-8")
    output = tmp_path / "result"
    with pytest.raises(repro.InputContractError, match="input size differs"):
        repro.execute(source, output, make_figures=False)
    assert not output.exists()


def test_same_size_corruption_fails_hash(tmp_path):
    source = bundle(tmp_path)
    path = source.root / "facts.json"
    path.write_bytes(path.read_bytes().replace(b"2", b"3"))
    with pytest.raises(repro.InputContractError, match="SHA-256 differs"):
        source.validate(["accounting"])


def test_wrong_contract_is_not_accepted(tmp_path):
    source = bundle(tmp_path)
    manifest = source.manifest.copy()
    manifest["contract_sha256"] = "0" * 64
    repro.write_json(source.root / "input_manifest.json", manifest)
    with pytest.raises(repro.InputContractError, match="different reproduction contract"):
        repro.Bundle(source.root)


@pytest.mark.parametrize("name", ["../outside.json", "/absolute.json", "C:/outside.json", "a\\b.json"])
def test_manifest_paths_are_contained(tmp_path, name):
    source = bundle(tmp_path)
    source.manifest["files"][0]["path"] = name
    repro.write_json(source.root / "input_manifest.json", source.manifest)
    with pytest.raises(repro.InputContractError, match="path"):
        repro.Bundle(source.root)


def test_unhashed_child_input_is_forbidden(tmp_path):
    source = bundle(tmp_path)
    with pytest.raises(repro.InputContractError, match="unhashed/undeclared"):
        source.declared("extra.json")


def test_incomplete_default_refuses_no_success_shaped_output(tmp_path):
    source = bundle(tmp_path, blockers=[{"component": "missing", "reason": "not recovered"}])
    output = tmp_path / "result"
    with pytest.raises(repro.InputContractError, match="complete numerical reproduction is blocked"):
        repro.execute(source, output)
    assert not output.exists()


def test_existing_output_cannot_reuse_stale_metrics(tmp_path):
    source = bundle(tmp_path)
    output = tmp_path / "result"
    output.mkdir()
    with pytest.raises(repro.InputContractError, match="new directory"):
        repro.execute(source, output, make_figures=False)


def test_output_cannot_be_inside_bundle(tmp_path):
    source = bundle(tmp_path)
    with pytest.raises(repro.InputContractError, match="disjoint"):
        repro.execute(source, source.root / "result", make_figures=False)


def test_offline_guard_raises_fatal_contract_error():
    with repro.offline():
        with pytest.raises(repro.InputContractError, match="network access"):
            socket.create_connection(("example.invalid", 443))


def follow(**changes):
    row = {
        "trade_ts": 100, "entry_ts": 3700, "oracle_price_ts": 3701,
        "leader_wallet": "unit-a", "conditionId": "condition-a", "outcome_side": "Yes",
        "leader_price": .4, "follower_mid_price": .49, "price_source": "oracle_history",
        "outcome": 1., "resolution_ts": 10000,
    }
    return {**row, **changes}


def test_returns_recomputed_from_observations_not_summaries():
    rows, precise = follow_ledger({"schema_version": 1, "rows": [follow()]})
    assert rows[0]["follower_fill_price"] == .5
    assert rows[0]["follower_return_pct"] == 100.
    assert precise[0][3] == 100.
    other, _ = follow_ledger({"schema_version": 1, "rows": [follow(outcome=0.)]})
    assert other[0]["follower_return_pct"] == -100.


def test_expected_return_literal_cannot_be_supplied_as_input():
    with pytest.raises(repro.InputContractError, match="precomputed return/fill"):
        follow_ledger({"schema_version": 1, "rows": [follow(follower_return_pct=999.)]})


@pytest.mark.parametrize("extra", [{}, {"cumvol_at_T_shares": None}])
def test_missing_volume_is_not_a_zero_volume_observation(tmp_path, extra):
    from copy_trading_repro_numeric import primary
    facts = tmp_path / "follow-facts.json"
    repro.write_json(facts, {"schema_version": 1, "rows": [follow(**extra)]})
    source = SimpleNamespace(role=lambda role: facts)
    with pytest.raises(repro.InputContractError, match="cumvol_at_T_shares"):
        primary(source, tmp_path / "metrics", tmp_path / "out")


def test_duplicate_accepted_events_are_not_silently_counted():
    with pytest.raises(repro.InputContractError, match="duplicate"):
        follow_ledger({"schema_version": 1, "rows": [follow(), follow()]})


def test_rounding_uses_unrounded_quote_only_at_output_boundary():
    rows, precise = follow_ledger({
        "schema_version": 1,
        "rows": [follow(follower_mid_price=.490001, quote_mid_unrounded=.4900006)]})
    assert precise[0][1] == .4900006
    assert rows[0]["follower_fill_price"] == .500001


def test_persistence_variants_recompute_support_without_overwriting_old_snapshot(tmp_path):
    from copy_trading_repro_numeric import persistence
    files = {}
    for pool in ("leaderboard", "random"):
        path = tmp_path / (pool + ".jsonl.gz")
        with gzip.open(path, "wt", encoding="utf-8") as handle:
            for index in range(6):
                count = 20 if index < 5 else 10
                positions = (
                    [[1735689600, .2 + index * .01, 1]] * count
                    + [[1754006400, .3 + index * .01, 0]] * count
                )
                handle.write(json.dumps({"wallet": str(index), "positions": positions}) + "\n")
        files["persistence_" + pool] = path
    config = repro.read_json(repro.CONTRACT_PATH)
    config["parameters"]["bootstrap_persistence"] = 20
    source = SimpleNamespace(
        contract=config, role=lambda name: files[name], manifest_sha256="a" * 64)
    metrics = tmp_path / "metrics"
    metrics.mkdir()
    old = metrics / "wi210_persistence_style_audit.json"
    old.write_text('{"original_snapshot":true}', encoding="utf-8")
    persistence(source, metrics, tmp_path / "out")
    revised = metrics / "persistence_reanalysis_20261114"
    baseline = repro.read_json(revised / "wi210_persistence_style_audit.json")
    min10 = repro.read_json(revised / "wi210_persistence_style_audit_min10.json")
    october = repro.read_json(revised / "wi210_persistence_style_audit_split_2025-10-01_min10.json")
    assert baseline["pools"][0]["metrics"]["raw"]["split_half_spearman"]["n"] == 5
    assert min10["pools"][0]["metrics"]["raw"]["split_half_spearman"]["n"] == 6
    assert october["pools"][0]["metrics"]["raw"]["split_half_spearman"]["n"] == 0
    assert repro.read_json(old) == {"original_snapshot": True}


def protocol_source(tmp_path):
    config = repro.read_json(repro.CONTRACT_PATH)
    declarations = repro.read_json(repro.REFERENCE_METRICS / "policy_freeze_20260522.json")
    declarations["locked_universe"]["n_wallets"] = 3
    names = ["alpha", "beta", "gamma"]
    documents = {
        "study_protocol": declarations,
        "capture_metadata": {"extension_first_observed_at": "2026-11-12T00:00:00+00:00"},
        "entity_exclusions": {"excluded_wallets": {
            "beta": {"api_error": {"code": "invalid_request", "parameter": "user",
                                   "error": "user is a protocol contract address: beta"}}}},
        "follows_historical": {"wallets": [{"wallet": name} for name in names]},
        "follows_prospective": {
            "wallets": [{"wallet": name} for name in names],
            "window": {"start_ts": 1779494400, "end_ts": 1784678399},
        },
    }
    files = {}
    for role, value in documents.items():
        files[role] = tmp_path / (role + ".json")
        repro.write_json(files[role], value)
    for arm in ("historical", "prospective60", "prospective150"):
        role = "expansion_" + arm
        files[role] = tmp_path / (role + ".json")
        repro.write_json(files[role], {
            "normalization": {"entity_exclusions_sha256": repro.sha256(files["entity_exclusions"])},
            "wallets": [[1, "alpha"], [3, "gamma"]],
        })
    return SimpleNamespace(contract=config, role=lambda name: files[name]), files


def test_protocol_counts_come_from_checked_identities(tmp_path):
    from copy_trading_repro_numeric import protocol
    source, _ = protocol_source(tmp_path)
    metrics = tmp_path / "metrics"
    protocol(source, metrics, tmp_path / "out")
    assert repro.read_json(metrics / "policy_freeze_20260522.json")["locked_universe"]["n_wallets"] == 3
    assert repro.read_json(metrics / "study_input_metadata.json")["cohort"]["excluded_protocol_entities"] == 1


@pytest.mark.parametrize("defect", ["policy", "cohort"])
def test_protocol_declarations_cannot_replace_the_executed_policy_or_cohort(tmp_path, defect):
    from copy_trading_repro_numeric import protocol
    source, files = protocol_source(tmp_path)
    value = repro.read_json(files["study_protocol"])
    if defect == "policy":
        value["policy_parameters"]["k"] = 25
    else:
        value["locked_universe"]["n_wallets"] = 100
    repro.write_json(files["study_protocol"], value)
    with pytest.raises(repro.InputContractError, match="policy|cohort"):
        protocol(source, tmp_path / "metrics", tmp_path / "out")


def test_revised_bundle_does_not_write_through_old_lineage_hardlink(tmp_path, monkeypatch):
    import prepare_copy_trading_inputs as prep
    source = bundle(tmp_path)
    lineage = source.root / "source_lineage.json"
    repro.write_json(lineage, {"original": "preserve"})
    manifest = source.manifest.copy()
    manifest["files"] = [*manifest["files"], {
        "path": lineage.name, "bytes": lineage.stat().st_size, "sha256": repro.sha256(lineage)}]
    repro.write_json(source.root / "input_manifest.json", manifest)
    before = lineage.read_bytes()
    monkeypatch.setattr(prep.Prepare, "require_disk", lambda self: None)
    target = prep.Prepare(tmp_path / "custodian", tmp_path / "public", tmp_path / "revised")
    target.adopt_base(source.root, repro.CONTRACT_PATH)
    target.finish(["accounting"])
    assert lineage.read_bytes() == before
    assert repro.read_json(target.output / "source_lineage.json") != {"original": "preserve"}


def test_portable_output_reference(tmp_path):
    metrics = tmp_path / "unrelated" / "analysis/metrics_v2"
    metrics.mkdir(parents=True)
    path = metrics / "sub/facts.json"
    assert repro.metric_ref(path, metrics) == "analysis/metrics_v2/sub/facts.json"


def test_missing_quote_is_not_converted_to_recorded_failure(tmp_path):
    from copy_trading_repro_expansion import FrozenQuotes
    facts = object.__new__(FrozenQuotes)
    facts.db = sqlite3.connect(":memory:")
    facts.db.execute("""CREATE TABLE quotes(asset,condition_id,target,secondary,status,observation)""")
    facts.failures, facts.active_case, facts.current_context = set(), "case", None
    with pytest.raises(repro.InputContractError, match="lookup absent"):
        facts.get_price_at("token", 100, condition_id="condition")
    facts.failures.add(("case", "token", "condition", 100, None))
    with pytest.raises(OSError, match="frozen recorded request failure"):
        facts.get_price_at("token", 100, condition_id="condition")
    facts.db.close()


def small_context():
    from analysis.studies.d1_rebuild.methods_expansion_simulator import Selection

    class Context:
        arm = "historical"
        source_digest = economic_digest = clock_overlay_digest = entity_digest = "0" * 64
        wallets = {1: "wallet"}

        def select(self, config):
            slot = {"day": 0, "unit": 1, "rank_ts": 50, "score_count": 10,
                    "buy_count": 5, "trailing_buys": 10, "spell": 1, "spell_start": 50}
            return "selection", {
                "config": asdict(config), "days": [0], "eligible_counts": [1],
                "slots": [slot], "left_truncated_lookback_days": 1, "trade_history_start_ts": 0}

        def candidates(self, identity, start, end):
            for identity, stamp in ((1, 100), (2, 200)):
                yield {
                    "event_id": identity, "unit": 1, "action_ts": stamp, "day": 0,
                    "asset": f"token-{identity}", "conditionId": f"condition-{identity}", "label": "Yes",
                    "side": "BUY", "leader_price": .4, "leader_size": 1.,
                    "resolution_status": 3, "resolution_ts": 10000, "payout": 1.,
                    "clock_source": "polygon_condition_resolution", "rank_ts": 50,
                    "spell": 1, "spell_start": 50,
                }

    return Context()


def test_fallback_fill_consumes_first_m_even_when_excluded_from_primary(tmp_path, monkeypatch):
    from analysis.studies.d1_rebuild import methods_expansion_simulator as engine
    monkeypatch.setattr(engine, "require_disk", lambda *args, **kwargs: None)
    result = engine.simulate(
        small_context(), engine.Selection(), engine.Execution(delay=60, cap_scope="lifetime", first_m=1),
        lambda asset, target, **kwargs: {"t": target, "p": .49,
                                       "source": "trades" if asset == "token-1" else "history"},
        0, 1000, evidence_dir=tmp_path)
    assert result["raw_accepted"] == 1
    assert result["full_support"]["n"] == 0
    assert result["first_exit"]["lifetime_first_m_exhausted"] == 1
    assert result["price_sources"] == {"trades": 1}


def test_recorded_failure_propagates_unknown_horizon_state(tmp_path, monkeypatch):
    from analysis.studies.d1_rebuild import methods_expansion_simulator as engine
    monkeypatch.setattr(engine, "require_disk", lambda *args, **kwargs: None)

    def quote(asset, target, **kwargs):
        if asset == "token-1":
            raise OSError("recorded request failure")
        return {"t": target, "p": .49, "source": "history"}

    result = engine.simulate(
        small_context(), engine.Selection(), engine.Execution(delay=60, cap_scope="lifetime", first_m=1),
        quote, 0, 1000, evidence_dir=tmp_path)
    assert result["raw_accepted"] == 0
    assert result["first_exit"]["quote_request_unavailable"] == 1
    assert result["first_exit"]["unknown_prior_horizon_state"] == 1
    assert result["policy_coverage_complete"] is False


def test_completed_arm_retains_numbers_and_hashes_without_dangling_trace_paths(tmp_path):
    from copy_trading_repro_expansion import compact_completed_arm
    directory = tmp_path / "arm/evidence"
    directory.mkdir(parents=True)
    trace = directory / "case.json.gz"
    trace.write_bytes(b"generated candidate trace")
    result = {
        "case_id": "case", "candidate_count": 2, "first_exit": {"accepted": 1, "rejected": 1},
        "full_support": {"n": 1, "mean_pct": -100.0},
        "evidence_file": trace.name, "evidence_sha256": repro.sha256(trace),
    }
    repro.write_json(directory / "case.summary.json", result)
    root = {"cases": [result]}
    compact_completed_arm([root], directory, tmp_path)
    stored = repro.read_json(directory / "case.summary.json")
    assert stored["candidate_count"] == 2
    assert stored["full_support"] == {"n": 1, "mean_pct": -100.0}
    assert root["cases"][0]["candidate_trace"] == stored["candidate_trace"]
    assert "evidence_file" not in stored
    assert (tmp_path / stored["case_summary"]).is_file()
    assert not trace.exists()


def test_completed_arm_does_not_discard_a_changed_trace(tmp_path):
    from copy_trading_repro_expansion import compact_completed_arm
    directory = tmp_path / "evidence"
    directory.mkdir()
    trace = directory / "case.json.gz"
    trace.write_bytes(b"changed")
    repro.write_json(directory / "case.summary.json", {
        "evidence_file": trace.name, "evidence_sha256": "0" * 64})
    with pytest.raises(repro.InputContractError, match="changed"):
        compact_completed_arm([], directory, tmp_path)
    assert trace.is_file()


def test_missing_input_error_escapes_engine_quote_failure_handler(tmp_path, monkeypatch):
    from analysis.studies.d1_rebuild import methods_expansion_simulator as engine
    monkeypatch.setattr(engine, "require_disk", lambda *args, **kwargs: None)

    def missing(*args, **kwargs):
        raise repro.InputContractError("missing bundle input")

    with pytest.raises(repro.InputContractError, match="missing bundle input"):
        engine.simulate(small_context(), engine.Selection(), engine.Execution(delay=60),
                        missing, 0, 1000, evidence_dir=tmp_path)


def test_figure_subprocess_runs_after_numerics_and_failure_propagates(tmp_path, monkeypatch):
    import copy_trading_repro_numeric
    source = bundle(tmp_path)
    output = tmp_path / "result"
    events = []
    reference = tmp_path / "reference"
    repro.write_json(reference / "wi213_leaderboard_transfer_audit_60d.json", {"computed": 2})
    monkeypatch.setattr(repro, "REFERENCE_METRICS", reference)

    def numeric(*args):
        events.append("numerics")
        repro.write_json(args[1] / "wi213_leaderboard_transfer_audit_60d.json", {"computed": 2})

    def figures(command, **kwargs):
        assert events == ["numerics"]
        assert kwargs["check"] is True
        assert command[0] == sys.executable
        assert command[-4:] == [
            "--metrics-dir", str(output / "analysis/metrics_v2"), "--out-dir", str(output / "figures")]
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setitem(copy_trading_repro_numeric.RUNNERS, "accounting", numeric)
    monkeypatch.setattr(repro.subprocess, "run", figures)
    with pytest.raises(subprocess.CalledProcessError):
        repro.execute(source, output, minimum_free_gib=0, allow_partial=True)
    report = repro.read_json(output / "reproduction_report.json")
    assert report["status"] == "failed"
    assert report["complete_reproduction"] is False


def test_partial_run_stays_explicit_and_checks_input_immutability(tmp_path, monkeypatch):
    import copy_trading_repro_numeric
    source = bundle(tmp_path, blockers=[{"component": "not-recovered", "reason": "missing facts"}])
    output = tmp_path / "result"
    before = repro.sha256(source.root / "facts.json")
    reference = tmp_path / "reference"
    repro.write_json(reference / "wi213_leaderboard_transfer_audit_60d.json", {"computed": 2})
    monkeypatch.setattr(repro, "REFERENCE_METRICS", reference)
    monkeypatch.setitem(copy_trading_repro_numeric.RUNNERS, "accounting",
                        lambda b, m, o: repro.write_json(m / "wi213_leaderboard_transfer_audit_60d.json", {"computed": 2}))
    report = repro.execute(source, output, allow_partial=True, make_figures=False, minimum_free_gib=0)
    assert report["status"] == "partial"
    assert report["inputs_unchanged"]
    assert repro.sha256(source.root / "facts.json") == before
    assert report["complete_reproduction"] is False


def test_fresh_conformance_record_fingerprints_executing_public_sources():
    from analysis.studies.d1_rebuild import protocol_validation_audit, schema_baseline_audit
    result = schema_baseline_audit.evaluate()
    assert result["producer_sha256"] == repro.sha256(Path(schema_baseline_audit.__file__))
    assert result["case_source_sha256"] == repro.sha256(Path(protocol_validation_audit.__file__))
    assert result["all_contract_verdicts_correct"]


def test_missing_required_role_is_not_optional(tmp_path):
    source = bundle(tmp_path)
    source.roles.clear()
    with pytest.raises(repro.InputContractError, match="required input role missing"):
        source.validate(["accounting"])


def test_manifest_cannot_erase_required_components(tmp_path):
    source = bundle(tmp_path)
    assert not source.manifest["blocked_components"]
    with pytest.raises(repro.InputContractError, match="Required component"):
        repro.execute(source, tmp_path / "out", make_figures=False)


def test_persistence_recovery_requires_an_explicit_frozen_map(tmp_path):
    import prepare_copy_trading_inputs
    with pytest.raises(SystemExit) as result:
        prepare_copy_trading_inputs.main([
            "--author-root", str(tmp_path), "--public-root", str(tmp_path),
            "--out", str(tmp_path / "new"), "--components", "persistence"])
    assert result.value.code == 2
    assert not (tmp_path / "new").exists()


def test_request_failure_is_candidate_specific_not_global_to_a_quote_key():
    from copy_trading_repro_expansion import FrozenQuotes
    from types import SimpleNamespace
    facts = object.__new__(FrozenQuotes)
    facts.db = sqlite3.connect(":memory:")
    facts.db.execute("CREATE TABLE quotes(asset,condition_id,target,secondary,status,observation)")
    facts.db.execute("INSERT INTO quotes VALUES (?,?,?,?,?,?)",
                     ("token", "condition", 100, 0, "available",
                      repro.canonical({"t": 100, "p": .5, "source": "history"})))
    facts.active_case = "case"
    facts.current_context = SimpleNamespace(current_event_id=1)
    facts.failures = {("case", "token", "condition", 100, 1)}
    with pytest.raises(OSError):
        facts.get_price_at("token", 100, condition_id="condition")
    facts.current_context.current_event_id = 2
    assert facts.get_price_at("token", 100, condition_id="condition")["p"] == .5
    facts.db.close()


def test_frozen_numeric_mismatch_aborts_before_figures(tmp_path, monkeypatch):
    import copy_trading_repro_numeric
    source = bundle(tmp_path)
    reference = tmp_path / "reference"
    repro.write_json(reference / "wi213_leaderboard_transfer_audit_60d.json", {"computed": 2})
    monkeypatch.setattr(repro, "REFERENCE_METRICS", reference)
    monkeypatch.setitem(copy_trading_repro_numeric.RUNNERS, "accounting",
                        lambda b, m, o: repro.write_json(m / "wi213_leaderboard_transfer_audit_60d.json",
                                                       {"computed": 3}))
    monkeypatch.setattr(repro.subprocess, "run",
                        lambda *args, **kwargs: pytest.fail("figures must not run after numeric mismatch"))
    output = tmp_path / "result"
    with pytest.raises(repro.InputContractError, match="frozen numerical reference mismatch"):
        repro.execute(source, output, allow_partial=True, minimum_free_gib=0)
    assert repro.read_json(output / "reproduction_report.json")["status"] == "failed"
    proof = repro.read_json(output / "verification/accounting_frozen_reference.json")
    assert proof["n_failures"] == 1
