from __future__ import annotations

import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from wi208_rtl_component_isolation import score_leaders_at  # noqa: E402


def _index(rows_by_wallet):
    result = {}
    for wallet, rows in rows_by_wallet.items():
        rows = sorted(rows)
        timestamps = [timestamp for timestamp, _ in rows]
        briers = [brier for _, brier in rows]
        prefix = [0.0]
        for value in briers:
            prefix.append(prefix[-1] + value)
        result[wallet] = (timestamps, briers, prefix)
    return result


def test_score_cutoff_is_strict():
    index = _index({
        "a": [(99, 0.2), (100, 0.0)],
        "b": [(99, 0.1)],
    })
    leaders = score_leaders_at(index, cutoff_ts=100, lookback_days=1, min_resolved=1, k=1)
    assert leaders == {"b"}


def test_future_resolution_can_change_only_the_leader_score_clock():
    index = _index({
        "a": [(90, 0.4), (110, 0.0)],
        "b": [(90, 0.2), (110, 0.3)],
    })
    strict = score_leaders_at(index, cutoff_ts=100, lookback_days=1, min_resolved=1, k=1)
    leaked = score_leaders_at(index, cutoff_ts=120, lookback_days=1, min_resolved=1, k=1)
    assert strict == {"b"}
    assert leaked == {"a"}