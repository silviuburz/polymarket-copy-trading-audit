from __future__ import annotations

from dataclasses import replace

from analysis.studies.d1_rebuild.protocol_validation_audit import FollowRecord
from analysis.studies.d1_rebuild.schema_baseline_audit import evaluate, schema_failures


def test_local_schema_checks_catch_simple_errors_without_external_references():
    assert schema_failures(FollowRecord()) == []
    assert "not_a_buy" in schema_failures(replace(FollowRecord(), side="SELL"))
    assert schema_failures(replace(FollowRecord(), quote_token="wrong")) == []


def test_intermediate_baseline_reports_reference_limits_honestly():
    result = evaluate()
    assert result["groups"]["valid"]["schema_accept"] == 6
    assert result["groups"]["other_invalid"]["schema_accept"] == 5
    assert result["all_contract_verdicts_correct"]
