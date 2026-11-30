"""Build a condition-level resolution clock and outcome map.

The empirical simulator must not treat a wallet's closed-position timestamp as
market outcome availability. This collector joins each observed condition ID
to two independent sources:

* Polygon ``ConditionalTokens.ConditionResolution`` events provide the primary
  block timestamp and payout vector.
* Gamma market metadata provides outcome labels and a ``closedTime`` fallback.

Every record preserves source agreement and remains in the artifact even when
it is unusable. The simulator consumes only records with a positive common
``resolution_ts`` and an unambiguous one-hot outcome map.

Examples:
    python -u analysis/collectors/condition_resolution_map.py \
      --condition-id 0xe6a8bdcd0a55507e718303dbc04373821a35433b4a71de55ee759f10ee6be798

    python -u analysis/collectors/condition_resolution_map.py \
      --traders-dir analysis/data/traders --resume
"""
from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import re
import sqlite3
import sys
import unicodedata
import zlib
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

import ijson


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from analysis.clients import gamma, json_gz  # noqa: E402
from analysis.clients.polygon_resolution import (  # noqa: E402
    CTF_ADDRESS,
    CONDITION_RESOLUTION_TOPIC,
    DEFAULT_RPC_URL,
    PolygonResolutionClient,
    normalize_bytes32,
)


DEFAULT_OUT = ROOT / "analysis" / "data" / "condition_resolution_map_v2.json.gz"
DEFAULT_SUMMARY = ROOT / "analysis" / "metrics_v2" / "condition_resolution_map_v2_summary.json"
DEFAULT_LOG = ROOT / "analysis" / "metrics_v2" / "condition_resolution_map_v2.log"
TERMINAL_TOLERANCE = 1e-6
NEG_RISK_ADAPTER = "0xd91e80cf2e7be2e162c6513ced06f1dd0da35296"
UMA_CTF_ADAPTERS = frozenset({
    "0xcb1822859cef82cd2eb4e6276c7916e692995130",
    "0x6a9d222616c90fca5754cd1333cfd9b7fb6a4f74",
    "0x157ce2d672854c848c9b79c49a8cc6cc89176a49",
})

logger = logging.getLogger("condition_resolution_map")


def setup_logging(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(path, mode="a", encoding="utf-8"),
        ],
        force=True,
    )


def parse_timestamp(value) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        timestamp = int(value)
        return timestamp if timestamp > 0 else None
    text = str(value).strip()
    if not text:
        return None
    try:
        timestamp = int(float(text))
        return timestamp if timestamp > 0 else None
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def parse_array(value) -> list:
    if isinstance(value, list):
        return value
    if not isinstance(value, str) or not value.strip():
        return []
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return []
    return parsed if isinstance(parsed, list) else []


def terminal_binary_vector(values: Iterable, tolerance: float = TERMINAL_TOLERANCE) -> list[float] | None:
    normalized: list[float] = []
    for value in values:
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            return None
        if abs(numeric) <= tolerance:
            normalized.append(0.0)
        elif abs(numeric - 1.0) <= tolerance:
            normalized.append(1.0)
        else:
            return None
    if len(normalized) < 2 or sum(normalized) != 1.0:
        return None
    return normalized


def labels_from_observed_indices(observed: dict, count: int) -> list[str] | None:
    labels_by_index = observed.get("labels_by_index") or {}
    labels: list[str] = []
    for index in range(count):
        candidates = labels_by_index.get(str(index), labels_by_index.get(index, []))
        unique = sorted({
            str(value).strip()
            for value in candidates
            if str(value).strip()
        })
        if len(unique) != 1:
            return None
        labels.append(unique[0])
    return labels if len(set(labels)) == count else None


def canonical_label(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", str(value)).casefold()
    normalized = normalized.replace("'", "").replace("’", "")
    return " ".join(re.findall(r"[a-z0-9]+", normalized))


def build_condition_record(
    condition_id: str,
    gamma_market: dict | None,
    chain_resolution: dict | None,
    observed: dict | None,
) -> dict:
    """Build one auditable simulator record from chain, Gamma, and local labels."""
    condition_id = normalize_bytes32(condition_id)
    gamma_market = gamma_market or {}
    chain_resolution = chain_resolution or {}
    observed = observed or {}

    gamma_condition_id = gamma_market.get("conditionId")
    if gamma_condition_id:
        try:
            gamma_condition_id = normalize_bytes32(gamma_condition_id)
        except ValueError:
            gamma_condition_id = str(gamma_condition_id).lower()

    gamma_ts = parse_timestamp(gamma_market.get("closedTime"))
    chain_ts = parse_timestamp(chain_resolution.get("block_timestamp"))
    if chain_ts is not None:
        resolution_ts = chain_ts
        clock_source = "polygon_condition_resolution"
    else:
        resolution_ts = gamma_ts
        clock_source = "gamma_closed_time" if gamma_ts is not None else None

    if chain_ts is not None and gamma_ts is not None:
        difference = chain_ts - gamma_ts
        clock_validation = {
            "status": "exact_match" if difference == 0 else "mismatch",
            "difference_seconds": difference,
        }
    elif chain_ts is not None:
        clock_validation = {"status": "chain_only", "difference_seconds": None}
    elif gamma_ts is not None:
        clock_validation = {"status": "gamma_only", "difference_seconds": None}
    else:
        clock_validation = {"status": "missing", "difference_seconds": None}

    gamma_labels = [str(value).strip() for value in parse_array(gamma_market.get("outcomes"))]
    if chain_resolution:
        outcome_vector = terminal_binary_vector(
            chain_resolution.get("outcomes_by_index") or []
        )
        outcome_source = "polygon_condition_resolution" if outcome_vector else None
    else:
        outcome_vector = terminal_binary_vector(
            parse_array(gamma_market.get("outcomePrices"))
        )
        outcome_source = "gamma_outcome_prices" if outcome_vector else None

    observed_labels = (
        labels_from_observed_indices(observed, len(outcome_vector))
        if outcome_vector
        else None
    )
    labels = None
    label_source = None
    if outcome_vector and len(gamma_labels) == len(outcome_vector) and len(set(gamma_labels)) == len(gamma_labels):
        labels = gamma_labels
        label_source = "gamma_outcomes"
    elif outcome_vector:
        labels = observed_labels
        if labels:
            label_source = "observed_outcome_index"

    if gamma_labels and observed_labels:
        exact_label_match = [value.casefold() for value in gamma_labels] == [
            value.casefold() for value in observed_labels
        ]
        normalized_label_match = [canonical_label(value) for value in gamma_labels] == [
            canonical_label(value) for value in observed_labels
        ]
        label_validation = {
            "status": (
                "exact_match"
                if exact_label_match
                else "normalized_match"
                if normalized_label_match
                else "mismatch"
            ),
            "gamma_labels": gamma_labels,
            "observed_labels": observed_labels,
        }
    elif gamma_labels:
        label_validation = {
            "status": "gamma_only",
            "gamma_labels": gamma_labels,
            "observed_labels": None,
        }
    elif observed_labels:
        label_validation = {
            "status": "observed_only",
            "gamma_labels": None,
            "observed_labels": observed_labels,
        }
    else:
        label_validation = {
            "status": "missing",
            "gamma_labels": gamma_labels or None,
            "observed_labels": None,
        }

    outcomes = (
        {label: value for label, value in zip(labels, outcome_vector)}
        if labels and outcome_vector
        else {}
    )

    chain_question = chain_resolution.get("question_id")
    gamma_question = gamma_market.get("questionID")
    if chain_question:
        try:
            chain_question = normalize_bytes32(chain_question)
        except ValueError:
            chain_question = str(chain_question).lower()
    if gamma_question:
        try:
            gamma_question = normalize_bytes32(gamma_question)
        except ValueError:
            gamma_question = str(gamma_question).lower()
    question_id_match = (
        chain_question == gamma_question
        if chain_question and gamma_question
        else None
    )

    chain_oracle = str(chain_resolution.get("oracle", "")).lower() or None
    gamma_resolver = str(gamma_market.get("resolvedBy", "")).lower() or None
    resolver_match = (
        chain_oracle == gamma_resolver
        if chain_oracle and gamma_resolver
        else None
    )
    if resolver_match is True:
        resolver_comparison = {
            "status": "direct_match",
            "ctf_oracle": chain_oracle,
            "gamma_resolved_by": gamma_resolver,
        }
    elif (
        chain_oracle == NEG_RISK_ADAPTER
        and gamma_market.get("negRisk") is True
        and gamma_resolver
    ):
        resolver_comparison = {
            "status": "expected_neg_risk_role_difference",
            "ctf_oracle": chain_oracle,
            "gamma_resolved_by": gamma_resolver,
        }
    elif chain_oracle in UMA_CTF_ADAPTERS and gamma_resolver in UMA_CTF_ADAPTERS:
        resolver_comparison = {
            "status": "expected_ctf_adapter_version_difference",
            "ctf_oracle": chain_oracle,
            "gamma_resolved_by": gamma_resolver,
        }
    elif chain_oracle and gamma_resolver:
        resolver_comparison = {
            "status": "unexplained_mismatch",
            "ctf_oracle": chain_oracle,
            "gamma_resolved_by": gamma_resolver,
        }
    else:
        resolver_comparison = {
            "status": "not_comparable",
            "ctf_oracle": chain_oracle,
            "gamma_resolved_by": gamma_resolver,
        }

    exclusion_reason = None
    if resolution_ts is None:
        exclusion_reason = "missing common condition-resolution timestamp"
    elif outcome_vector is None:
        exclusion_reason = "missing one-hot binary outcome vector"
    elif not labels:
        exclusion_reason = "missing unambiguous outcome labels by index"
    elif gamma_condition_id and gamma_condition_id != condition_id:
        exclusion_reason = "Gamma condition ID does not match requested condition"
    elif question_id_match is False:
        exclusion_reason = "Gamma and chain question IDs disagree"
    elif label_validation["status"] == "mismatch":
        exclusion_reason = "Gamma and observed outcome-index labels disagree"

    return {
        "condition_id": condition_id,
        "resolution_ts": resolution_ts,
        "resolution_time_utc": (
            datetime.fromtimestamp(resolution_ts, tz=timezone.utc).isoformat()
            if resolution_ts is not None
            else None
        ),
        "clock_source": clock_source,
        "outcome_source": outcome_source,
        "label_source": label_source,
        "outcomes": outcomes,
        "outcomes_by_index": outcome_vector or [],
        "question_id": chain_question or gamma_question,
        "question_id_match": question_id_match,
        "resolver_match": resolver_match,
        "resolver_comparison": resolver_comparison,
        "clock_validation": clock_validation,
        "label_validation": label_validation,
        "usable_for_simulation": exclusion_reason is None,
        "exclusion_reason": exclusion_reason,
        "polygon": {
            "ctf_address": CTF_ADDRESS.lower(),
            "event_topic": CONDITION_RESOLUTION_TOPIC,
            "block_number": chain_resolution.get("block_number"),
            "block_hash": chain_resolution.get("block_hash"),
            "transaction_hash": chain_resolution.get("transaction_hash"),
            "transaction_index": chain_resolution.get("transaction_index"),
            "log_index": chain_resolution.get("log_index"),
            "oracle": chain_oracle,
            "question_id": chain_question,
            "payout_numerators": chain_resolution.get("payout_numerators"),
            "payout_denominator": chain_resolution.get("payout_denominator"),
        } if chain_resolution else None,
        "gamma": {
            "market_id": gamma_market.get("id"),
            "condition_id": gamma_condition_id,
            "question_id": gamma_question,
            "question": gamma_market.get("question"),
            "closed": gamma_market.get("closed"),
            "closed_time": gamma_market.get("closedTime"),
            "uma_end_date": gamma_market.get("umaEndDate"),
            "uma_resolution_status": gamma_market.get("umaResolutionStatus"),
            "resolved_by": gamma_resolver,
            "neg_risk": gamma_market.get("negRisk"),
            "outcomes": gamma_labels,
            "outcome_prices": parse_array(gamma_market.get("outcomePrices")),
            "clob_token_ids": parse_array(gamma_market.get("clobTokenIds")),
            "updated_at": gamma_market.get("updatedAt"),
        } if gamma_market else None,
        "observed_label_inventory": observed,
    }


def source_paths(directory: Path, max_wallets: int | None = None) -> list[Path]:
    paths = sorted(list(directory.glob("*.json")) + list(directory.glob("*.json.gz")))
    gzip_stems = {
        path.name[:-len(".json.gz")]
        for path in paths
        if path.name.endswith(".json.gz")
    }
    paths = [
        path
        for path in paths
        if not (
            path.name.endswith(".json")
            and path.name[:-len(".json")] in gzip_stems
        )
    ]
    return paths[:max_wallets] if max_wallets is not None else paths


def iter_collection_rows(path: Path, collection_name: str):
    """Stream one top-level array without materializing the wallet file."""
    if path.name.endswith(".json.gz"):
        file_context = gzip.open(path, "rb")
    else:
        file_context = path.open("rb")
    with file_context as file:
        yield from ijson.items(file, f"{collection_name}.item")


def inventory_conditions(paths: Iterable[Path]) -> tuple[set[str], dict[str, dict], dict]:
    condition_ids: set[str] = set()
    indexed_labels: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    unindexed_labels: dict[str, set[str]] = defaultdict(set)
    counts = Counter()

    for file_index, path in enumerate(paths, 1):
        try:
            for collection_name in ("trades", "closed_positions"):
                for row in iter_collection_rows(path, collection_name):
                    raw_condition_id = row.get("conditionId")
                    if not raw_condition_id:
                        continue
                    try:
                        condition_id = normalize_bytes32(raw_condition_id)
                    except ValueError:
                        counts["invalid_condition_ids"] += 1
                        continue
                    condition_ids.add(condition_id)
                    counts[f"{collection_name}_rows"] += 1
                    label = row.get("outcome")
                    index = row.get("outcomeIndex")
                    if label is None or str(label) == "":
                        continue
                    if index is None:
                        unindexed_labels[condition_id].add(str(label))
                        continue
                    try:
                        normalized_index = str(int(index))
                    except (TypeError, ValueError):
                        unindexed_labels[condition_id].add(str(label))
                        continue
                    indexed_labels[condition_id][normalized_index].add(str(label))
            counts["files_loaded"] += 1
        except (OSError, ValueError, ijson.JSONError) as error:
            counts["files_failed"] += 1
            logger.warning("Could not inventory %s: %s", path, error)
        if file_index % 25 == 0:
            logger.info(
                "Inventoried %d files; unique conditions=%d",
                file_index,
                len(condition_ids),
            )

    observed = {
        condition_id: {
            "labels_by_index": {
                index: sorted(labels)
                for index, labels in indexed_labels.get(condition_id, {}).items()
            },
            "unindexed_labels": sorted(unindexed_labels.get(condition_id, set())),
        }
        for condition_id in condition_ids
    }
    return condition_ids, observed, dict(counts)


def summarize_records(requested: int, records: dict[str, dict]) -> dict:
    clock_sources = Counter()
    outcome_sources = Counter()
    validation_statuses = Counter()
    label_validation_statuses = Counter()
    question_id_matches = Counter()
    resolver_comparison_statuses = Counter()
    exclusion_reasons = Counter()
    usable = 0
    with_chain = 0
    with_gamma = 0
    for record in records.values():
        clock_sources[str(record.get("clock_source"))] += 1
        outcome_sources[str(record.get("outcome_source"))] += 1
        validation_statuses[str((record.get("clock_validation") or {}).get("status"))] += 1
        label_validation_statuses[str((record.get("label_validation") or {}).get("status"))] += 1
        question_id_matches[str(record.get("question_id_match"))] += 1
        resolver_comparison_statuses[str((record.get("resolver_comparison") or {}).get("status"))] += 1
        if record.get("polygon"):
            with_chain += 1
        if record.get("gamma"):
            with_gamma += 1
        if record.get("usable_for_simulation"):
            usable += 1
        elif record.get("exclusion_reason"):
            exclusion_reasons[str(record["exclusion_reason"])] += 1
    return {
        "requested_conditions": requested,
        "records": len(records),
        "usable_conditions": usable,
        "usable_coverage": round(usable / requested, 6) if requested else None,
        "with_polygon_resolution": with_chain,
        "with_gamma_market": with_gamma,
        "clock_sources": dict(clock_sources),
        "outcome_sources": dict(outcome_sources),
        "clock_validation_statuses": dict(validation_statuses),
        "label_validation_statuses": dict(label_validation_statuses),
        "question_id_matches": dict(question_id_matches),
        "resolver_comparison_statuses": dict(resolver_comparison_statuses),
        "exclusion_reasons": dict(exclusion_reasons),
    }


def save_artifact(path: Path, artifact: dict) -> Path:
    final_path = Path(json_gz.dump(artifact, str(path)))
    return final_path


def save_summary(path: Path, summary: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def state_db_path_for_output(path: Path) -> Path:
    name = path.name
    if name.endswith(".json.gz"):
        name = name[:-len(".json.gz")]
    elif name.endswith(".json"):
        name = name[:-len(".json")]
    return path.with_name(name + ".sqlite")


def merge_observed_json(existing_json: str, incoming_json: str) -> str:
    existing = json.loads(existing_json)
    incoming = json.loads(incoming_json)
    merged = {
        "labels_by_index": {
            str(index): list(values)
            for index, values in (existing.get("labels_by_index") or {}).items()
        },
        "unindexed_labels": list(existing.get("unindexed_labels") or []),
    }
    for index, values in (incoming.get("labels_by_index") or {}).items():
        merged["labels_by_index"][str(index)] = sorted(
            set(merged["labels_by_index"].get(str(index), [])) | set(values)
        )
    merged["unindexed_labels"] = sorted(
        set(merged["unindexed_labels"])
        | set(incoming.get("unindexed_labels") or [])
    )
    return json.dumps(merged, separators=(",", ":"), ensure_ascii=False)


def open_state_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.create_function(
        "merge_observed_json",
        2,
        merge_observed_json,
        deterministic=True,
    )
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA temp_store=MEMORY")
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS requested_conditions (
            condition_id TEXT PRIMARY KEY,
            observed_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS condition_records (
            condition_id TEXT PRIMARY KEY,
            usable INTEGER NOT NULL,
            resolution_ts INTEGER,
            clock_source TEXT,
            outcome_source TEXT,
            outcomes_json TEXT NOT NULL,
            outcomes_by_index_json TEXT NOT NULL,
            clock_validation_status TEXT,
            label_validation_status TEXT,
            question_id_match TEXT,
            resolver_comparison_status TEXT,
            exclusion_reason TEXT,
            with_polygon INTEGER NOT NULL,
            with_gamma INTEGER NOT NULL,
            record_zlib BLOB NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_condition_records_usable
            ON condition_records(usable);
        CREATE TABLE IF NOT EXISTS state_metadata (
            key TEXT PRIMARY KEY,
            value_json TEXT NOT NULL
        );
        """
    )
    return connection


def merge_requested_conditions(
    connection: sqlite3.Connection,
    ordered: list[str],
    observed: dict[str, dict],
) -> None:
    connection.executemany(
        """
        INSERT INTO requested_conditions(condition_id, observed_json)
        VALUES (?, ?)
        ON CONFLICT(condition_id) DO UPDATE SET
            observed_json=merge_observed_json(
                requested_conditions.observed_json,
                excluded.observed_json
            )
        """,
        (
            (
                condition_id,
                json.dumps(
                    observed.get(
                        condition_id,
                        {"labels_by_index": {}, "unindexed_labels": []},
                    ),
                    separators=(",", ":"),
                    ensure_ascii=False,
                ),
            )
            for condition_id in ordered
        ),
    )
    connection.commit()


def merge_source_inventory(
    connection: sqlite3.Connection,
    inventory: list[dict],
) -> list[dict]:
    row = connection.execute(
        "SELECT value_json FROM state_metadata WHERE key = 'source_inventory'"
    ).fetchone()
    existing = json.loads(row[0]) if row else []
    merged = list(existing)
    for item in inventory:
        if item not in merged:
            merged.append(item)
    connection.execute(
        """
        INSERT INTO state_metadata(key, value_json)
        VALUES ('source_inventory', ?)
        ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json
        """,
        (json.dumps(merged, separators=(",", ":"), ensure_ascii=False),),
    )
    connection.commit()
    return merged


def set_refresh_scope(
    connection: sqlite3.Connection,
    condition_ids: list[str],
) -> None:
    connection.execute(
        "CREATE TEMP TABLE IF NOT EXISTS refresh_scope (condition_id TEXT PRIMARY KEY)"
    )
    connection.execute("DELETE FROM refresh_scope")
    connection.executemany(
        "INSERT INTO refresh_scope(condition_id) VALUES (?)",
        ((condition_id,) for condition_id in condition_ids),
    )


def set_unusable_refresh_scope(
    connection: sqlite3.Connection,
    condition_ids: list[str],
) -> None:
    """Refresh selected missing/unusable records without re-querying usable ones."""
    set_refresh_scope(connection, condition_ids)
    connection.execute(
        """
        DELETE FROM refresh_scope
        WHERE condition_id IN (
            SELECT condition_id FROM condition_records WHERE usable = 1
        )
        """
    )


def store_condition_records(
    connection: sqlite3.Connection,
    records: dict[str, dict],
) -> None:
    updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows = []
    for condition_id, record in records.items():
        serialized = json.dumps(
            record,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        rows.append((
            condition_id,
            int(bool(record.get("usable_for_simulation"))),
            record.get("resolution_ts"),
            record.get("clock_source"),
            record.get("outcome_source"),
            json.dumps(record.get("outcomes", {}), separators=(",", ":"), ensure_ascii=False),
            json.dumps(record.get("outcomes_by_index", []), separators=(",", ":")),
            (record.get("clock_validation") or {}).get("status"),
            (record.get("label_validation") or {}).get("status"),
            str(record.get("question_id_match")),
            (record.get("resolver_comparison") or {}).get("status"),
            record.get("exclusion_reason"),
            int(bool(record.get("polygon"))),
            int(bool(record.get("gamma"))),
            sqlite3.Binary(zlib.compress(serialized, level=6)),
            updated_at,
        ))
    connection.executemany(
        """
        INSERT INTO condition_records (
            condition_id, usable, resolution_ts, clock_source, outcome_source,
            outcomes_json, outcomes_by_index_json, clock_validation_status,
            label_validation_status, question_id_match,
            resolver_comparison_status, exclusion_reason, with_polygon,
            with_gamma, record_zlib, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(condition_id) DO UPDATE SET
            usable=excluded.usable,
            resolution_ts=excluded.resolution_ts,
            clock_source=excluded.clock_source,
            outcome_source=excluded.outcome_source,
            outcomes_json=excluded.outcomes_json,
            outcomes_by_index_json=excluded.outcomes_by_index_json,
            clock_validation_status=excluded.clock_validation_status,
            label_validation_status=excluded.label_validation_status,
            question_id_match=excluded.question_id_match,
            resolver_comparison_status=excluded.resolver_comparison_status,
            exclusion_reason=excluded.exclusion_reason,
            with_polygon=excluded.with_polygon,
            with_gamma=excluded.with_gamma,
            record_zlib=excluded.record_zlib,
            updated_at=excluded.updated_at
        """,
        rows,
    )
    connection.commit()


def migrate_json_records(
    connection: sqlite3.Connection,
    path: Path,
    batch_size: int = 500,
) -> int:
    if not json_gz.exists(str(path)):
        return 0
    if batch_size < 1:
        raise ValueError("migration batch size must be positive")
    file_context = gzip.open(path, "rb") if path.name.endswith(".gz") else path.open("rb")
    migrated = 0
    records: dict[str, dict] = {}

    def flush() -> None:
        nonlocal migrated
        if not records:
            return
        observed = {
            condition_id: record.get(
                "observed_label_inventory",
                {"labels_by_index": {}, "unindexed_labels": []},
            )
            for condition_id, record in records.items()
        }
        merge_requested_conditions(connection, list(records), observed)
        placeholders = ",".join("?" for _ in records)
        existing_ids = {
            row[0]
            for row in connection.execute(
                f"SELECT condition_id FROM condition_records WHERE condition_id IN ({placeholders})",
                tuple(records),
            )
        }
        new_records = {
            condition_id: record
            for condition_id, record in records.items()
            if condition_id not in existing_ids
        }
        if new_records:
            store_condition_records(connection, new_records)
            migrated += len(new_records)
        records.clear()

    with file_context as file:
        for condition_id, record in ijson.kvitems(
            file,
            "conditions",
            use_float=True,
        ):
            if not isinstance(record, dict):
                continue
            records[normalize_bytes32(condition_id)] = record
            if len(records) >= batch_size:
                flush()
        flush()
    return migrated


def grouped_counts(
    connection: sqlite3.Connection,
    column: str,
    include_null: bool = True,
) -> dict[str, int]:
    where = "" if include_null else f"WHERE r.{column} IS NOT NULL"
    rows = connection.execute(
        f"""
        SELECT COALESCE(CAST(r.{column} AS TEXT), 'None'), COUNT(*)
        FROM condition_records r
        JOIN requested_conditions q USING(condition_id)
        {where}
        GROUP BY COALESCE(CAST(r.{column} AS TEXT), 'None')
        """
    ).fetchall()
    return {str(value): int(count) for value, count in rows}


def summarize_state(connection: sqlite3.Connection) -> dict:
    requested = connection.execute(
        "SELECT COUNT(*) FROM requested_conditions"
    ).fetchone()[0]
    records, usable, with_polygon, with_gamma = connection.execute(
        """
        SELECT COUNT(*), COALESCE(SUM(r.usable), 0),
               COALESCE(SUM(r.with_polygon), 0), COALESCE(SUM(r.with_gamma), 0)
        FROM condition_records r
        JOIN requested_conditions q USING(condition_id)
        """
    ).fetchone()
    return {
        "requested_conditions": int(requested),
        "records": int(records),
        "usable_conditions": int(usable),
        "record_coverage": round(records / requested, 6) if requested else None,
        "usable_coverage": round(usable / requested, 6) if requested else None,
        "with_polygon_resolution": int(with_polygon),
        "with_gamma_market": int(with_gamma),
        "clock_sources": grouped_counts(connection, "clock_source"),
        "outcome_sources": grouped_counts(connection, "outcome_source"),
        "clock_validation_statuses": grouped_counts(connection, "clock_validation_status"),
        "label_validation_statuses": grouped_counts(connection, "label_validation_status"),
        "question_id_matches": grouped_counts(connection, "question_id_match"),
        "resolver_comparison_statuses": grouped_counts(connection, "resolver_comparison_status"),
        "exclusion_reasons": grouped_counts(connection, "exclusion_reason", include_null=False),
    }


def methodology(rpc_url: str) -> dict:
    return {
        "primary_clock": "Polygon ConditionalTokens.ConditionResolution block timestamp",
        "fallback_clock": "Gamma market closedTime",
        "primary_outcome": "ConditionResolution payout vector",
        "fallback_outcome": "Gamma terminal outcomePrices",
        "terminal_tolerance": TERMINAL_TOLERANCE,
        "missing_data_policy": "retain record but mark unusable; do not impute from wallet activity",
        "ctf_address": CTF_ADDRESS.lower(),
        "condition_resolution_topic": CONDITION_RESOLUTION_TOPIC,
        "polygon_rpc": rpc_url,
        "gamma_endpoint": f"{gamma.GAMMA_API_BASE}/markets",
    }


def export_compact_map(
    path: Path,
    connection: sqlite3.Connection,
    source_inventory: list[dict],
    summary: dict,
    rpc_url: str,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    final_path = path if path.name.endswith(".gz") else Path(str(path) + ".gz")
    temporary = Path(str(final_path) + ".tmp")
    header = {
        "schema_version": 2,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "methodology": methodology(rpc_url),
        "source_inventory": source_inventory,
        "summary": summary,
    }
    with gzip.open(temporary, "wt", encoding="utf-8", compresslevel=6) as file:
        file.write("{")
        first_header = True
        for key, value in header.items():
            if not first_header:
                file.write(",")
            first_header = False
            file.write(json.dumps(key))
            file.write(":")
            file.write(json.dumps(value, separators=(",", ":"), ensure_ascii=False))
        file.write(',"conditions":{')
        first_record = True
        cursor = connection.execute(
            """
            SELECT r.condition_id, r.resolution_ts, r.clock_source,
                     r.outcome_source, r.outcomes_json,
                     r.outcomes_by_index_json, r.usable
            FROM condition_records r
            JOIN requested_conditions q USING(condition_id)
            ORDER BY r.condition_id
            """
        )
        for row in cursor:
            if not first_record:
                file.write(",")
            first_record = False
            condition_id = row[0]
            compact = {
                "resolution_ts": row[1],
                "clock_source": row[2],
                "outcome_source": row[3],
                "outcomes": json.loads(row[4]),
                "outcomes_by_index": json.loads(row[5]),
                "usable_for_simulation": bool(row[6]),
            }
            file.write(json.dumps(condition_id))
            file.write(":")
            file.write(json.dumps(compact, separators=(",", ":"), ensure_ascii=False))
        file.write("}}")
    os.replace(temporary, final_path)
    return final_path


def fetch_chain_resolutions_resilient(
    client: PolygonResolutionClient,
    condition_ids: list[str],
) -> dict[str, dict]:
    try:
        return client.get_resolutions(condition_ids)
    except (RuntimeError, ValueError) as error:
        if len(condition_ids) == 1:
            logger.warning(
                "Could not collect chain resolution for %s: %s",
                condition_ids[0],
                error,
            )
            return {}
        midpoint = len(condition_ids) // 2
        logger.warning(
            "Chain batch of %d failed; splitting: %s",
            len(condition_ids),
            error,
        )
        return {
            **fetch_chain_resolutions_resilient(client, condition_ids[:midpoint]),
            **fetch_chain_resolutions_resilient(client, condition_ids[midpoint:]),
        }


def fetch_gamma_markets_resilient(condition_ids: list[str]) -> list[dict]:
    try:
        return gamma.get_markets_by_condition_ids(condition_ids, closed=True)
    except Exception as error:
        if len(condition_ids) == 1:
            logger.warning(
                "Could not collect Gamma metadata for %s: %s",
                condition_ids[0],
                error,
            )
            return []
        midpoint = len(condition_ids) // 2
        logger.warning(
            "Gamma batch of %d failed; splitting: %s",
            len(condition_ids),
            error,
        )
        return [
            *fetch_gamma_markets_resilient(condition_ids[:midpoint]),
            *fetch_gamma_markets_resilient(condition_ids[midpoint:]),
        ]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--traders-dir",
        type=Path,
        action="append",
        help="Directory of trader JSON/JSON.GZ files; may be repeated",
    )
    parser.add_argument(
        "--condition-id",
        action="append",
        default=[],
        help="Specific bytes32 condition ID; may be repeated",
    )
    parser.add_argument("--max-wallets", type=int)
    parser.add_argument("--max-conditions", type=int)
    parser.add_argument(
        "--batch-size",
        type=int,
        default=500,
        help="Outer Polygon/state batch size",
    )
    parser.add_argument(
        "--gamma-batch-size",
        type=int,
        default=100,
        help="Gamma GET batch size; kept below URL-length limits",
    )
    parser.add_argument("--checkpoint-every", type=int, default=5)
    parser.add_argument("--rpc-url", default=DEFAULT_RPC_URL)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--state-db", type=Path)
    parser.add_argument(
        "--migrate-from",
        type=Path,
        help="Optional schema-v1 JSON checkpoint to import into an empty state DB",
    )
    parser.add_argument("--summary", type=Path, default=DEFAULT_SUMMARY)
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG)
    parser.add_argument("--resume", action="store_true")
    refresh_group = parser.add_mutually_exclusive_group()
    refresh_group.add_argument("--refresh", action="store_true")
    refresh_group.add_argument(
        "--refresh-unusable",
        action="store_true",
        help=(
            "Re-query only selected conditions that are missing or currently "
            "unusable; preserve existing usable records"
        ),
    )
    args = parser.parse_args()

    if args.batch_size < 1 or args.batch_size > 500:
        parser.error("--batch-size must be between 1 and 500")
    if args.gamma_batch_size < 1 or args.gamma_batch_size > 100:
        parser.error("--gamma-batch-size must be between 1 and 100")
    if args.checkpoint_every < 1:
        parser.error("--checkpoint-every must be positive")
    setup_logging(args.log)

    if args.traders_dir:
        directories = args.traders_dir
    elif args.condition_id:
        directories = []
    else:
        directories = [ROOT / "analysis" / "data" / "traders"]
    requested: set[str] = set()
    observed: dict[str, dict] = {}
    inventory = []
    for directory in directories:
        paths = source_paths(directory, args.max_wallets)
        logger.info("Inventorying %d files from %s", len(paths), directory)
        condition_ids, source_observed, counts = inventory_conditions(paths)
        requested.update(condition_ids)
        for condition_id, labels in source_observed.items():
            current = observed.setdefault(
                condition_id,
                {"labels_by_index": {}, "unindexed_labels": []},
            )
            for index, values in labels["labels_by_index"].items():
                merged = set(current["labels_by_index"].get(index, []))
                merged.update(values)
                current["labels_by_index"][index] = sorted(merged)
            current["unindexed_labels"] = sorted(
                set(current["unindexed_labels"]) | set(labels["unindexed_labels"])
            )
        inventory.append({
            "directory": str(directory.resolve()),
            "files_selected": len(paths),
            "unique_conditions": len(condition_ids),
            **counts,
        })

    for value in args.condition_id:
        condition_id = normalize_bytes32(value)
        requested.add(condition_id)
        observed.setdefault(
            condition_id,
            {"labels_by_index": {}, "unindexed_labels": []},
        )
    ordered = sorted(requested)
    del requested
    if args.max_conditions is not None:
        ordered = ordered[:args.max_conditions]
    if not ordered:
        raise RuntimeError("no condition IDs selected")
    state_db = args.state_db or state_db_path_for_output(args.out)
    connection = open_state_db(state_db)
    try:
        stored_before = connection.execute(
            "SELECT COUNT(*) FROM condition_records"
        ).fetchone()[0]
        refresh_selected = bool(args.refresh or args.refresh_unusable)
        if stored_before and not (
            args.resume or refresh_selected or args.migrate_from
        ):
            raise RuntimeError(
                f"state database already contains {stored_before} records; "
                "pass --resume or --refresh"
            )
        merge_requested_conditions(connection, ordered, observed)
        persisted_inventory = merge_source_inventory(connection, inventory)
        del observed
        if args.refresh:
            set_refresh_scope(connection, ordered)
        elif args.refresh_unusable:
            set_unusable_refresh_scope(connection, ordered)
        if args.migrate_from:
            migrated = migrate_json_records(connection, args.migrate_from)
            if migrated:
                logger.info(
                    "Migrated %d records from %s",
                    migrated,
                    args.migrate_from,
                )

        existing = connection.execute(
            """
            SELECT COUNT(*)
            FROM condition_records r
            JOIN requested_conditions q USING(condition_id)
            """
        ).fetchone()[0]
        if refresh_selected:
            pending_total = connection.execute(
                "SELECT COUNT(*) FROM refresh_scope"
            ).fetchone()[0]
        else:
            pending_total = connection.execute(
                """
                SELECT COUNT(*)
                FROM requested_conditions q
                LEFT JOIN condition_records r USING(condition_id)
                WHERE r.condition_id IS NULL
                """
            ).fetchone()[0]
        logger.info(
            "Condition map requested=%d existing=%d pending=%d state=%s",
            len(ordered),
            existing,
            pending_total,
            state_db,
        )

        chain_client = PolygonResolutionClient(rpc_url=args.rpc_url)
        batch_index = 0
        processed = 0
        last_condition_id = ""
        while True:
            if refresh_selected:
                query = """
                    SELECT q.condition_id, q.observed_json
                    FROM requested_conditions q
                    JOIN refresh_scope s USING(condition_id)
                    WHERE q.condition_id > ?
                    ORDER BY q.condition_id
                    LIMIT ?
                """
            else:
                query = """
                    SELECT q.condition_id, q.observed_json
                    FROM requested_conditions q
                    LEFT JOIN condition_records r USING(condition_id)
                    WHERE q.condition_id > ? AND r.condition_id IS NULL
                    ORDER BY q.condition_id
                    LIMIT ?
                """
            pending_rows = connection.execute(
                query,
                (last_condition_id, args.batch_size),
            ).fetchall()
            if not pending_rows:
                break
            batch_index += 1
            batch = [row[0] for row in pending_rows]
            observed_batch = {row[0]: json.loads(row[1]) for row in pending_rows}
            last_condition_id = batch[-1]
            logger.info(
                "Batch %d: collecting %d conditions (%d/%d)",
                batch_index,
                len(batch),
                min(processed + len(batch), pending_total),
                pending_total,
            )
            gamma_rows = []
            for gamma_start in range(0, len(batch), args.gamma_batch_size):
                gamma_rows.extend(fetch_gamma_markets_resilient(
                    batch[gamma_start:gamma_start + args.gamma_batch_size]
                ))
            gamma_by_condition = {
                normalize_bytes32(row["conditionId"]): row
                for row in gamma_rows
                if row.get("conditionId")
            }
            chain_by_condition = fetch_chain_resolutions_resilient(
                chain_client,
                batch,
            )
            records = {
                condition_id: build_condition_record(
                    condition_id,
                    gamma_by_condition.get(condition_id),
                    chain_by_condition.get(condition_id),
                    observed_batch.get(condition_id, {}),
                )
                for condition_id in batch
            }
            store_condition_records(connection, records)
            processed += len(batch)

            if (
                batch_index % args.checkpoint_every == 0
                or processed >= pending_total
            ):
                current_summary = summarize_state(connection)
                save_summary(args.summary, {
                    "artifact": str(args.out),
                    "state_db": str(state_db),
                    "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "source_inventory": persisted_inventory,
                    **current_summary,
                    "polygon_rpc_calls": chain_client.calls,
                })
                logger.info(
                    "Checkpoint: records=%d usable=%d state=%s",
                    current_summary["records"],
                    current_summary["usable_conditions"],
                    state_db,
                )

        final_summary = summarize_state(connection)
        final_path = export_compact_map(
            args.out,
            connection,
            persisted_inventory,
            final_summary,
            args.rpc_url,
        )
        save_summary(args.summary, {
            "artifact": str(final_path),
            "state_db": str(state_db),
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "source_inventory": persisted_inventory,
            **final_summary,
            "polygon_rpc_calls": chain_client.calls,
        })
        logger.info("Final summary: %s", final_summary)
        return 0 if final_summary.get("record_coverage") == 1.0 else 2
    finally:
        connection.close()


if __name__ == "__main__":
    raise SystemExit(main())