from __future__ import annotations

import gzip
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parent))

from sanitize_copy_paper_artifacts import (  # noqa: E402
    build_sanitized_tree,
    relink_summary_cross_checks,
)
from verify_artifact_manifest import verify_manifest  # noqa: E402


WALLET = "0x1234567890abcdef1234567890abcdef12345678"
DELETED_WALLET = "0xabcdefabcdefabcdefabcdefabcdefabcdefabcd"
WINDOWS_SOURCE_ROOT = "C:" + "\\Code\\private\\analysis\\data"
POSIX_SOURCE_ROOT = "/" + "home/research/project/analysis/data"


def test_source_summary_hash_uses_referenced_summary_value(tmp_path: Path) -> None:
    summary = tmp_path / "analysis" / "summary.json"
    summary.parent.mkdir(parents=True)
    summary.write_text(
        json.dumps({"source_summary_sha256": "a" * 64}),
        encoding="utf-8",
    )
    row = {
        "summary_path": "analysis/summary.json",
        "source_summary_sha256": "0" * 64,
    }

    changes = relink_summary_cross_checks(row, tmp_path)

    assert changes == 1
    assert row["source_summary_sha256"] == "a" * 64


def _event_store(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.executescript(
        """
        CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE source_wallets(
            wallet_id INTEGER PRIMARY KEY,
            wallet TEXT NOT NULL UNIQUE,
            artifact TEXT NOT NULL,
            complete INTEGER NOT NULL,
            n_trades INTEGER NOT NULL,
            n_closed_positions INTEGER NOT NULL,
            positions_seen INTEGER NOT NULL,
            positions_usable INTEGER NOT NULL,
            positions_missing_condition INTEGER NOT NULL,
            positions_missing_clock INTEGER NOT NULL,
            positions_missing_outcome INTEGER NOT NULL
        );
        CREATE TABLE follow_trades(
            run_id TEXT NOT NULL,
            sequence INTEGER NOT NULL,
            leader_wallet TEXT NOT NULL,
            row_json TEXT NOT NULL,
            PRIMARY KEY(run_id, sequence)
        );
        CREATE TABLE deleted_probe(value TEXT);
        """
    )
    connection.execute(
        "INSERT INTO metadata VALUES (?, ?)",
        ("source_summary", f"{POSIX_SOURCE_ROOT}/ledger.json.gz"),
    )
    connection.execute(
        "INSERT INTO metadata VALUES (?, ?)",
        ("source_summary_sha256", "0" * 64),
    )
    connection.execute(
        "INSERT INTO source_wallets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            1,
            WALLET,
            f"{WINDOWS_SOURCE_ROOT}\\wallets\\{WALLET}.json.gz",
            1,
            1,
            1,
            1,
            1,
            0,
            0,
            0,
        ),
    )
    connection.execute(
        "INSERT INTO follow_trades VALUES (?, ?, ?, ?)",
        ("complete", 1, WALLET, json.dumps({"leader_wallet": WALLET, "value": 1})),
    )
    connection.execute("INSERT INTO deleted_probe VALUES (?)", (DELETED_WALLET,))
    connection.execute("DELETE FROM deleted_probe")
    connection.commit()
    connection.close()


def _plan(path: Path) -> Path:
    path.write_text(
        json.dumps({
            "schema_version": 1,
            "artifacts": [
                {
                    "source": "analysis/data/ledger.json.gz",
                    "destination": "analysis/data/ledger.json.gz",
                    "kind": "json",
                },
                {
                    "source": "analysis/data/events.sqlite",
                    "destination": "analysis/data/events.sqlite",
                    "kind": "sqlite_event_store",
                },
                {
                    "source": "analysis/data/audit.json",
                    "destination": "analysis/data/audit.json",
                    "kind": "json",
                },
            ],
        }),
        encoding="utf-8",
    )
    return path


def _write_audit(path: Path) -> None:
    path.write_text(
        json.dumps({
            "source_ledger": f"{WINDOWS_SOURCE_ROOT}\\ledger.json.gz",
            "source_ledger_sha256": "0" * 64,
            "event_store": f"{POSIX_SOURCE_ROOT}/events.sqlite",
            "event_store_size_bytes": 0,
            "relative_path": "analysis\\data\\ledger.json.gz",
        }),
        encoding="utf-8",
    )


def test_builds_consistent_aliased_json_and_sqlite_tree(tmp_path: Path):
    source = tmp_path / "source"
    data = source / "analysis" / "data"
    data.mkdir(parents=True)
    with gzip.open(data / "ledger.json.gz", "wt", encoding="utf-8") as handle:
        json.dump({
            "source": f"{WINDOWS_SOURCE_ROOT}\\ledger.json.gz",
            "trades": [{"leader_wallet": WALLET}],
            "by_wallet": {WALLET: {"count": 1}},
        }, handle)
    _event_store(data / "events.sqlite")
    _write_audit(data / "audit.json")
    plan = _plan(tmp_path / "plan.json")
    key = tmp_path / "wallet.key"
    key.write_bytes(b"a" * 32)
    destination = tmp_path / "release"

    report = build_sanitized_tree(plan, source, destination, key)

    with gzip.open(
        destination / "analysis" / "data" / "ledger.json.gz",
        "rt",
        encoding="utf-8",
    ) as handle:
        ledger = json.load(handle)
    alias = ledger["trades"][0]["leader_wallet"]
    assert alias.startswith("wallet-")
    assert list(ledger["by_wallet"]) == [alias]
    assert ledger["source"] == "analysis/data/ledger.json.gz"
    with gzip.open(
        destination / "analysis" / "data" / "ledger.json.gz",
        "rb",
    ) as handle:
        assert WALLET.encode() not in handle.read()

    connection = sqlite3.connect(destination / "analysis" / "data" / "events.sqlite")
    try:
        sqlite_wallet, artifact = connection.execute(
            "SELECT wallet, artifact FROM source_wallets"
        ).fetchone()
        direct_wallet, raw_json = connection.execute(
            "SELECT leader_wallet, row_json FROM follow_trades"
        ).fetchone()
        row_json = json.loads(raw_json)
        metadata = connection.execute(
            "SELECT value FROM metadata WHERE key='source_summary'"
        ).fetchone()[0]
        metadata_hash = connection.execute(
            "SELECT value FROM metadata WHERE key='source_summary_sha256'"
        ).fetchone()[0]
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        connection.close()
    assert sqlite_wallet == alias
    assert direct_wallet == alias
    assert row_json["leader_wallet"] == alias
    assert artifact == f"analysis/data/wallets/{alias}.json.gz"
    assert metadata == "analysis/data/ledger.json.gz"
    assert WALLET.encode() not in (
        destination / "analysis" / "data" / "events.sqlite"
    ).read_bytes()
    assert DELETED_WALLET.encode() not in (
        destination / "analysis" / "data" / "events.sqlite"
    ).read_bytes()
    assert report["unique_wallets_aliased"] == 1
    assert report["alias_key_released"] is False
    assert report["provenance_relinking"]["converged"] is True
    audit = json.loads(
        (destination / "analysis" / "data" / "audit.json").read_text(encoding="ascii")
    )
    ledger_path = destination / "analysis" / "data" / "ledger.json.gz"
    event_store_path = destination / "analysis" / "data" / "events.sqlite"
    assert audit["source_ledger"] == "analysis/data/ledger.json.gz"
    assert audit["source_ledger_sha256"] == hashlib.sha256(
        ledger_path.read_bytes()
    ).hexdigest()
    assert audit["event_store"] == "analysis/data/events.sqlite"
    assert audit["event_store_size_bytes"] == event_store_path.stat().st_size
    assert audit["relative_path"] == "analysis/data/ledger.json.gz"
    assert metadata_hash == hashlib.sha256(ledger_path.read_bytes()).hexdigest()
    assert "1234567890abcdef" not in (
        destination / "sanitization-report.json"
    ).read_text(encoding="ascii")
    verified = verify_manifest(
        destination / "release-artifacts.json",
        destination,
    )
    assert verified["verified_artifacts"] == 3


def test_rejects_key_inside_source_repository(tmp_path: Path):
    source = tmp_path / "source"
    data = source / "analysis" / "data"
    data.mkdir(parents=True)
    with gzip.open(data / "ledger.json.gz", "wt") as handle:
        json.dump({"wallet": WALLET}, handle)
    _event_store(data / "events.sqlite")
    _write_audit(data / "audit.json")
    key = source / "wallet.key"
    key.write_bytes(b"a" * 32)

    with pytest.raises(ValueError, match="key must remain outside"):
        build_sanitized_tree(
            _plan(tmp_path / "plan.json"),
            source,
            tmp_path / "release",
            key,
        )


def test_rejects_unknown_absolute_path_and_removes_temporary_tree(tmp_path: Path):
    source = tmp_path / "source"
    data = source / "analysis" / "data"
    data.mkdir(parents=True)
    with gzip.open(data / "ledger.json.gz", "wt") as handle:
        json.dump({"source": "/private/unmapped/file.json"}, handle)
    _event_store(data / "events.sqlite")
    _write_audit(data / "audit.json")
    key = tmp_path / "wallet.key"
    key.write_bytes(b"a" * 32)
    destination = tmp_path / "release"

    with pytest.raises(ValueError, match="cannot make absolute path portable"):
        build_sanitized_tree(
            _plan(tmp_path / "plan.json"),
            source,
            destination,
            key,
        )

    assert not destination.exists()
    assert not destination.with_name(destination.name + ".tmp").exists()


def test_rejects_short_alias_key(tmp_path: Path):
    source = tmp_path / "source"
    data = source / "analysis" / "data"
    data.mkdir(parents=True)
    with gzip.open(data / "ledger.json.gz", "wt") as handle:
        json.dump({"wallet": WALLET}, handle)
    _event_store(data / "events.sqlite")
    _write_audit(data / "audit.json")
    key = tmp_path / "wallet.key"
    key.write_bytes(b"short")

    with pytest.raises(ValueError, match="at least 32 bytes"):
        build_sanitized_tree(
            _plan(tmp_path / "plan.json"),
            source,
            tmp_path / "release",
            key,
        )