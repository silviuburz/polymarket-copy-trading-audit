"""Create a path-portable, wallet-aliased Tier-2 artifact tree."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import hmac
import io
import json
import logging
import os
import re
import shutil
import sqlite3
from pathlib import Path, PurePosixPath
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
WALLET_RE = re.compile(r"(?i)(?<![0-9a-f])0x[0-9a-f]{40}(?![0-9a-f])")
WALLET_BYTES_RE = re.compile(rb"(?i)(?<![0-9a-f])0x[0-9a-f]{40}(?![0-9a-f])")
WINDOWS_ABSOLUTE_RE = re.compile(r"(?i)^[A-Z]:[\\/]")
WINDOWS_PATH_SCAN_RE = re.compile(r"(?i)(?<![A-Za-z0-9_])[A-Z]:[\\/]+")
WINDOWS_PRIVATE_ROOT_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])[A-Z]:[\\/]+(?:Code|Users)[\\/]"
)
WINDOWS_PRIVATE_ROOT_BYTES_RE = re.compile(
    rb"(?i)(?<![A-Za-z0-9_])[A-Z]:[\\/]+(?:Code|Users)[\\/]"
)
PORTABLE_ROOTS = ("analysis/", "docs/", "tools/", "environment/")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def configure_logger(path: Path) -> logging.Logger:
    logger = logging.getLogger("copy_paper_artifact_sanitizer")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in logger.handlers:
        handler.close()
    logger.handlers.clear()
    formatter = logging.Formatter("%(asctime)sZ %(levelname)s %(message)s")
    formatter.converter = __import__("time").gmtime
    for handler in (
        logging.StreamHandler(),
        logging.FileHandler(path, encoding="utf-8"),
    ):
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    return logger


def close_logger(logger: logging.Logger) -> None:
    for handler in logger.handlers:
        handler.close()
    logger.handlers.clear()


def normalized_relative_path(value: object, label: str) -> PurePosixPath:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonempty string: {value!r}")
    path = PurePosixPath(value.replace("\\", "/"))
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"{label} must stay below its root: {value!r}")
    return path


class WalletAliaser:
    def __init__(self, key: bytes):
        if len(key) < 32:
            raise ValueError("wallet-alias key must contain at least 32 bytes")
        self._key = key
        self._aliases: dict[str, str] = {}
        self._owners: dict[str, str] = {}
        self.replacements = 0

    def alias(self, wallet: str) -> str:
        normalized = wallet.lower()
        existing = self._aliases.get(normalized)
        if existing:
            return existing
        digest = hmac.new(
            self._key,
            normalized.encode("ascii"),
            hashlib.sha256,
        ).hexdigest()[:24]
        alias = f"wallet-{digest}"
        owner = self._owners.get(alias)
        if owner is not None and owner != normalized:
            raise RuntimeError("wallet alias collision")
        self._aliases[normalized] = alias
        self._owners[alias] = normalized
        return alias

    def replace_wallets(self, value: str) -> str:
        def replace(match: re.Match[str]) -> str:
            self.replacements += 1
            return self.alias(match.group(0))

        return WALLET_RE.sub(replace, value)

    @property
    def unique_wallets(self) -> int:
        return len(self._aliases)


class Sanitizer:
    def __init__(self, aliaser: WalletAliaser):
        self.aliaser = aliaser
        self.path_replacements = 0

    def portable_path(self, value: str) -> str:
        normalized = value.replace("\\", "/")
        is_absolute = bool(WINDOWS_ABSOLUTE_RE.match(value)) or normalized.startswith("/")
        if not is_absolute:
            if "\\" in value and normalized.startswith(PORTABLE_ROOTS):
                self.path_replacements += 1
                return normalized
            return value
        for root in PORTABLE_ROOTS:
            marker = f"/{root}"
            index = normalized.find(marker)
            if index >= 0:
                self.path_replacements += 1
                return normalized[index + 1 :]
        raise ValueError(f"cannot make absolute path portable: {value!r}")

    def string(self, value: str) -> str:
        portable = self.portable_path(value)
        return self.aliaser.replace_wallets(portable)

    def value(self, value: Any) -> Any:
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                sanitized_key = self.string(key) if isinstance(key, str) else key
                if sanitized_key in result:
                    raise ValueError(f"sanitized JSON key collision: {sanitized_key!r}")
                result[sanitized_key] = self.value(item)
            return result
        if isinstance(value, list):
            return [self.value(item) for item in value]
        if isinstance(value, str):
            return self.string(value)
        return value


def read_json(path: Path) -> Any:
    if path.name.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return json.load(handle)
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.name.endswith(".gz"):
        with path.open("wb") as raw:
            with gzip.GzipFile(
                filename="",
                mode="wb",
                fileobj=raw,
                compresslevel=9,
                mtime=0,
            ) as compressed:
                with io.TextIOWrapper(compressed, encoding="utf-8") as text:
                    json.dump(
                        payload,
                        text,
                        ensure_ascii=True,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
    else:
        path.write_text(
            json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n",
            encoding="ascii",
        )


def sanitize_json(source: Path, destination: Path, sanitizer: Sanitizer) -> dict:
    before_wallets = sanitizer.aliaser.replacements
    before_paths = sanitizer.path_replacements
    payload = read_json(source)
    sanitized = sanitizer.value(payload)
    write_json(destination, sanitized)
    return {
        "wallet_replacements": sanitizer.aliaser.replacements - before_wallets,
        "path_replacements": sanitizer.path_replacements - before_paths,
    }


def sanitize_sqlite(source: Path, destination: Path, sanitizer: Sanitizer) -> dict:
    destination.parent.mkdir(parents=True, exist_ok=True)
    source_connection = sqlite3.connect(
        f"file:{source.resolve()}?mode=ro",
        uri=True,
    )
    destination_connection = sqlite3.connect(destination)
    try:
        if source_connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError(f"source SQLite integrity check failed: {source}")
        source_connection.backup(destination_connection)
    finally:
        source_connection.close()
        destination_connection.close()

    before_wallets = sanitizer.aliaser.replacements
    before_paths = sanitizer.path_replacements
    clean_destination = Path(str(destination) + ".vacuum.tmp")
    clean_destination.unlink(missing_ok=True)
    connection = sqlite3.connect(destination)
    try:
        connection.execute("PRAGMA secure_delete=ON")
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        required = {"metadata", "source_wallets", "follow_trades"}
        missing = required - tables
        if missing:
            raise ValueError(f"event store is missing required tables: {sorted(missing)}")

        metadata_rows = connection.execute("SELECT key, value FROM metadata").fetchall()
        for key, value in metadata_rows:
            sanitized_value = sanitizer.string(str(value))
            if sanitized_value != value:
                connection.execute(
                    "UPDATE metadata SET value=? WHERE key=?",
                    (sanitized_value, key),
                )

        wallet_rows = connection.execute(
            "SELECT wallet_id, wallet, artifact FROM source_wallets"
        ).fetchall()
        for wallet_id, wallet, artifact in wallet_rows:
            sanitized_wallet = sanitizer.string(str(wallet))
            sanitized_artifact = sanitizer.string(str(artifact))
            connection.execute(
                "UPDATE source_wallets SET wallet=?, artifact=? WHERE wallet_id=?",
                (sanitized_wallet, sanitized_artifact, wallet_id),
            )

        follow_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(follow_trades)")
        }
        has_leader_wallet = "leader_wallet" in follow_columns
        select_columns = (
            "run_id, sequence, leader_wallet, row_json"
            if has_leader_wallet
            else "run_id, sequence, row_json"
        )
        follow_rows = connection.execute(
            f"SELECT {select_columns} FROM follow_trades"
        ).fetchall()
        for values in follow_rows:
            if has_leader_wallet:
                run_id, sequence, leader_wallet, row_json = values
                sanitized_leader = sanitizer.string(str(leader_wallet))
            else:
                run_id, sequence, row_json = values
                sanitized_leader = None
            payload = json.loads(row_json)
            sanitized_payload = sanitizer.value(payload)
            serialized = json.dumps(
                sanitized_payload,
                sort_keys=True,
                separators=(",", ":"),
            )
            if has_leader_wallet:
                connection.execute(
                    "UPDATE follow_trades SET leader_wallet=?, row_json=? "
                    "WHERE run_id=? AND sequence=?",
                    (sanitized_leader, serialized, run_id, sequence),
                )
            else:
                connection.execute(
                    "UPDATE follow_trades SET row_json=? "
                    "WHERE run_id=? AND sequence=?",
                    (serialized, run_id, sequence),
                )
        connection.commit()
        if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError(f"sanitized SQLite integrity check failed: {destination}")
        escaped = str(clean_destination.resolve()).replace("'", "''")
        connection.execute(f"VACUUM INTO '{escaped}'")
    finally:
        connection.close()
    destination.unlink()
    Path(str(destination) + "-wal").unlink(missing_ok=True)
    Path(str(destination) + "-shm").unlink(missing_ok=True)
    os.replace(clean_destination, destination)
    clean_connection = sqlite3.connect(
        f"file:{destination.resolve()}?mode=ro",
        uri=True,
    )
    try:
        if clean_connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError(f"vacuumed SQLite integrity check failed: {destination}")
    finally:
        clean_connection.close()
    return {
        "wallet_replacements": sanitizer.aliaser.replacements - before_wallets,
        "path_replacements": sanitizer.path_replacements - before_paths,
    }


def _reference_key(row: dict, checksum_key: str) -> str | None:
    if checksum_key == "sha256":
        candidates = ("path",)
    elif checksum_key.endswith("_sha256"):
        prefix = checksum_key[: -len("_sha256")]
        candidates = (prefix, f"{prefix}_path")
        if prefix == "source":
            candidates = ("source", "source_ledger")
    else:
        return None
    for candidate in candidates:
        value = row.get(candidate)
        if isinstance(value, str):
            return value.replace("\\", "/")
    return None


def _size_reference_key(row: dict, size_key: str) -> str | None:
    if size_key == "bytes":
        candidate = "path"
    elif size_key.endswith("_size_bytes"):
        candidate = size_key[: -len("_size_bytes")]
    else:
        return None
    value = row.get(candidate)
    return value.replace("\\", "/") if isinstance(value, str) else None


def relink_payload(
    value: Any,
    hashes: dict[str, str],
    sizes: dict[str, int],
) -> int:
    changes = 0
    if isinstance(value, dict):
        for item in value.values():
            changes += relink_payload(item, hashes, sizes)
        for key in list(value):
            reference = _reference_key(value, key)
            if reference and reference in hashes and value[key] != hashes[reference]:
                value[key] = hashes[reference]
                changes += 1
                continue
            size_reference = _size_reference_key(value, key)
            if (
                size_reference
                and size_reference in sizes
                and value[key] != sizes[size_reference]
            ):
                value[key] = sizes[size_reference]
                changes += 1
    elif isinstance(value, list):
        for item in value:
            changes += relink_payload(item, hashes, sizes)
    return changes


def relink_summary_cross_checks(value: Any, root: Path) -> int:
    changes = 0
    if isinstance(value, dict):
        summary_path = value.get("summary_path")
        if isinstance(summary_path, str) and "source_summary_sha256" in value:
            relative = normalized_relative_path(summary_path, "summary_path")
            referenced = root.joinpath(*relative.parts)
            if referenced.is_file():
                summary = read_json(referenced)
                expected = (
                    summary.get("source_summary_sha256")
                    if isinstance(summary, dict)
                    else None
                )
                if (
                    isinstance(expected, str)
                    and value["source_summary_sha256"] != expected
                ):
                    value["source_summary_sha256"] = expected
                    changes += 1
        for item in value.values():
            changes += relink_summary_cross_checks(item, root)
    elif isinstance(value, list):
        for item in value:
            changes += relink_summary_cross_checks(item, root)
    return changes


def relink_sqlite_metadata(
    path: Path,
    hashes: dict[str, str],
    sizes: dict[str, int],
) -> int:
    connection = sqlite3.connect(path)
    changes = 0
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "metadata" not in tables:
            return 0
        metadata = dict(connection.execute("SELECT key, value FROM metadata"))
        for key, value in metadata.items():
            replacement: str | None = None
            if key.endswith("_sha256"):
                reference = metadata.get(key[: -len("_sha256")])
                if isinstance(reference, str):
                    replacement = hashes.get(reference.replace("\\", "/"))
            elif key.endswith("_size_bytes"):
                reference = metadata.get(key[: -len("_size_bytes")])
                if isinstance(reference, str):
                    size = sizes.get(reference.replace("\\", "/"))
                    replacement = str(size) if size is not None else None
            if replacement is not None and str(value) != replacement:
                connection.execute(
                    "UPDATE metadata SET value=? WHERE key=?",
                    (replacement, key),
                )
                changes += 1
        if changes:
            connection.commit()
            connection.execute("VACUUM")
        if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError(f"SQLite relinking integrity check failed: {path}")
        return changes
    finally:
        connection.close()


def relink_artifacts(
    root: Path,
    transforms: list[dict],
    max_passes: int = 20,
) -> dict:
    json_rows = [row for row in transforms if row["kind"] == "json"]
    sqlite_rows = [
        row for row in transforms if row["kind"] == "sqlite_event_store"
    ]
    total_changes = 0
    for pass_number in range(1, max_passes + 1):
        hashes = {}
        sizes = {}
        for row in transforms:
            output = root / row["destination"]
            for key in (row["source"], row["destination"]):
                hashes[key] = sha256_file(output)
                sizes[key] = output.stat().st_size
        pass_changes = 0
        for row in sqlite_rows:
            pass_changes += relink_sqlite_metadata(
                root / row["destination"],
                hashes,
                sizes,
            )
        for row in json_rows:
            path = root / row["destination"]
            payload = read_json(path)
            changes = relink_payload(payload, hashes, sizes)
            changes += relink_summary_cross_checks(payload, root)
            if changes:
                write_json(path, payload)
                pass_changes += changes
        total_changes += pass_changes
        if pass_changes == 0:
            return {
                "passes": pass_number,
                "changes": total_changes,
                "converged": True,
            }
    raise RuntimeError(f"artifact hash relinking did not converge in {max_passes} passes")


def audit_sanitized_file(path: Path) -> None:
    if path.suffix.lower() in {".sqlite", ".db"}:
        connection = sqlite3.connect(
            f"file:{path.resolve()}?mode=ro",
            uri=True,
        )
        try:
            tables = [
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            ]
            for table in tables:
                quoted_table = table.replace('"', '""')
                columns = [
                    row[1]
                    for row in connection.execute(
                        f'PRAGMA table_info("{quoted_table}")'
                    )
                    if any(
                        marker in str(row[2]).upper()
                        for marker in ("TEXT", "CHAR", "CLOB")
                    )
                ]
                for column in columns:
                    quoted_column = column.replace('"', '""')
                    hit = connection.execute(
                        f'SELECT 1 FROM "{quoted_table}" WHERE '
                        f'instr(CAST("{quoted_column}" AS TEXT), "/home/") > 0 '
                        f'OR instr(CAST("{quoted_column}" AS TEXT), "/Users/") > 0 '
                        f'OR instr(CAST("{quoted_column}" AS TEXT), ":\\") > 0 '
                        f'OR instr(CAST("{quoted_column}" AS TEXT), ":/") > 0 '
                        "LIMIT 1"
                    ).fetchone()
                    if hit:
                        raise ValueError(
                            f"absolute path remains in {table}.{column}"
                        )
        finally:
            connection.close()
        overlap = b""
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
                data = overlap + chunk
                if WALLET_BYTES_RE.search(data):
                    raise ValueError(
                        f"wallet identifier remains in SQLite bytes: {path}"
                    )
                if (
                    WINDOWS_PRIVATE_ROOT_BYTES_RE.search(data)
                    or b"/home/" in data
                    or b"/Users/" in data
                ):
                    raise ValueError(f"private path remains in SQLite bytes: {path}")
                overlap = data[-128:]
        return
    if path.name.endswith(".gz"):
        with gzip.open(path, "rb") as handle:
            data = handle.read()
    else:
        data = path.read_bytes()
    decoded = data.decode("latin-1", errors="ignore")
    if WALLET_RE.search(decoded):
        raise ValueError(f"wallet identifier remains after sanitization: {path}")
    if WINDOWS_PATH_SCAN_RE.search(decoded) or "/home/" in decoded or "/Users/" in decoded:
        raise ValueError(f"absolute machine path remains after sanitization: {path}")


def load_plan(path: Path, source_root: Path) -> list[dict]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("schema_version") != 1:
        raise ValueError("sanitization plan schema_version must equal 1")
    rows = payload.get("artifacts")
    if not isinstance(rows, list) or not rows:
        raise ValueError("sanitization plan artifacts must be a nonempty list")
    normalized = []
    destinations: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("every sanitization artifact must be an object")
        source_relative = normalized_relative_path(row.get("source"), "source")
        destination_relative = normalized_relative_path(
            row.get("destination"), "destination"
        )
        kind = row.get("kind")
        if kind not in {"json", "sqlite_event_store"}:
            raise ValueError(f"unsupported sanitization kind: {kind!r}")
        source = source_root.joinpath(*source_relative.parts)
        if not source.is_file():
            raise FileNotFoundError(f"missing sanitization source: {source_relative}")
        key = destination_relative.as_posix().lower()
        if key in destinations:
            raise ValueError(f"duplicate sanitization destination: {destination_relative}")
        destinations.add(key)
        normalized.append({
            "source": source,
            "source_relative": source_relative,
            "destination_relative": destination_relative,
            "kind": kind,
        })
    return normalized


def build_sanitized_tree(
    plan_path: Path,
    source_root: Path,
    destination: Path,
    key_path: Path,
) -> dict:
    source_root = source_root.resolve()
    destination = destination.resolve()
    key_path = key_path.resolve()
    if destination == source_root or source_root in destination.parents:
        raise ValueError("destination must be outside the private source repository")
    if key_path == source_root or source_root in key_path.parents:
        raise ValueError("wallet-alias key must remain outside the source repository")
    if destination.exists():
        raise FileExistsError(f"destination already exists: {destination}")
    temporary = destination.with_name(destination.name + ".tmp")
    if temporary.exists():
        raise FileExistsError(f"temporary destination already exists: {temporary}")
    key = key_path.read_bytes()
    rows = load_plan(plan_path.resolve(), source_root)
    aliaser = WalletAliaser(key)
    sanitizer = Sanitizer(aliaser)
    temporary.mkdir(parents=True)
    log_path = temporary / "sanitization.log"
    logger = configure_logger(log_path)
    transforms = []
    try:
        for index, row in enumerate(rows, 1):
            output = temporary.joinpath(*row["destination_relative"].parts)
            logger.info(
                "Sanitizing %d/%d %s",
                index,
                len(rows),
                row["source_relative"].as_posix(),
            )
            if row["kind"] == "json":
                counts = sanitize_json(row["source"], output, sanitizer)
            else:
                counts = sanitize_sqlite(row["source"], output, sanitizer)
            audit_sanitized_file(output)
            transforms.append({
                "source": row["source_relative"].as_posix(),
                "source_bytes": row["source"].stat().st_size,
                "source_sha256": sha256_file(row["source"]),
                "destination": row["destination_relative"].as_posix(),
                "destination_bytes": output.stat().st_size,
                "destination_sha256": sha256_file(output),
                "kind": row["kind"],
                **counts,
            })
        relinking = relink_artifacts(temporary, transforms)
        for row in transforms:
            output = temporary / row["destination"]
            audit_sanitized_file(output)
            row["destination_bytes"] = output.stat().st_size
            row["destination_sha256"] = sha256_file(output)
        artifacts = [
            {
                "path": row["destination"],
                "bytes": row["destination_bytes"],
                "sha256": row["destination_sha256"],
            }
            for row in transforms
        ]
        (temporary / "release-artifacts.json").write_text(
            json.dumps(
                {"schema_version": 1, "artifacts": artifacts},
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="ascii",
        )
        report = {
            "schema_version": 1,
            "alias_method": "HMAC-SHA256 truncated to a 96-bit wallet alias",
            "alias_key_released": False,
            "unique_wallets_aliased": aliaser.unique_wallets,
            "wallet_replacements": aliaser.replacements,
            "path_replacements": sanitizer.path_replacements,
            "provenance_relinking": relinking,
            "artifacts": transforms,
        }
        (temporary / "sanitization-report.json").write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n",
            encoding="ascii",
        )
        close_logger(logger)
        os.replace(temporary, destination)
        return report
    except Exception:
        close_logger(logger)
        shutil.rmtree(temporary, ignore_errors=True)
        raise


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--source-root", type=Path, default=ROOT)
    parser.add_argument("--key-file", type=Path, required=True)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    result = build_sanitized_tree(
        args.plan,
        args.source_root,
        args.destination,
        args.key_file,
    )
    print(json.dumps({
        "artifacts": len(result["artifacts"]),
        "unique_wallets_aliased": result["unique_wallets_aliased"],
        "wallet_replacements": result["wallet_replacements"],
        "path_replacements": result["path_replacements"],
    }, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()