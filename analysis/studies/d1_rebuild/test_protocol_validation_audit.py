from __future__ import annotations

from dataclasses import replace

import pytest

from analysis.studies.d1_rebuild.protocol_validation_audit import (
    FollowRecord,
    benchmark,
    contract_failures,
    fixed_cases,
    timestamp_failures,
)


@pytest.mark.parametrize(("name", "record", "expected"), fixed_cases())
def test_fixed_contract_cases(name, record, expected):
    assert (not contract_failures(record)) == expected, name


def test_timestamp_validity_cannot_establish_token_identity():
    record = replace(FollowRecord(), quote_token="other-token")
    assert timestamp_failures(record) == []
    assert contract_failures(record) == ["wrong_quote_token"]


def test_fixed_benchmark_counts_actual_case_outcomes():
    result = benchmark()
    assert result["n_cases"] == 24
    assert result["valid_controls"] == 6
    assert result["invalid_cases"] == 18
    assert result["timestamp_only_invalid_accepted"] == 12
    assert result["contract_correct"] == 24
