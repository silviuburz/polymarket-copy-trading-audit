"""Extract PMXT v2 order-book rows for the FRL revision book check.

Pre-specification: docs/research/paper_copy_trading/FRL_R1_PRESPECIFICATION_2026-12-02.md,
Sections 2.1-2.3 (frozen at commit 18755d8, 2026-12-02).

For every UTC hour that overlaps [min(t_p, t+Delta) - 30 min, max(t_p, t+Delta) + 15 min]
of any of the 1,470 Days 1-60 direct follows, the script downloads the PMXT v2 hour from
the Pendulum Flow mirror (PMXT data, CC BY 4.0, mirrored unmodified), checks its SHA-256
against the published list, keeps every row whose market is a target condition of that
hour (both tokens, every event type), writes those rows to a small Parquet file, and
deletes the hour. Hours already in the manifest are skipped, so an interrupted run can
continue. Every step is logged with a UTC timestamp.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import random
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from analysis.studies.d1_rebuild.l2_entry_book_audit import load_follows

logger = logging.getLogger("frl_r1_book_extract")

PRESPEC_COMMIT = "18755d8"
LEDGER_SHA256 = "3c7d95a4669819797056d629d336de311f29e6b5ab7743c3b43e9ba9b33a3843"
EVIDENCE_SHA256 = "fe933d4ef3129352220cc5bffec8199c6544b6cf56d152b43d7b46dc17704556"
SUMS_SHA256 = "2aacd5b378f0f115ad3377374787ba61444d3b31edcef0750165b8b09f60e035"
URL = "https://dl.pendulumflow.com/pmxt/v2/{name}"
LOOKBACK_S = 30 * 60
AFTER_S = 15 * 60
MIN_REQUEST_GAP_S = 1.0
SEED = 20261202
CASE_CHECK_HOURS = 10


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def hour_key(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H")


def file_name(hour: str) -> str:
    return f"polymarket_orderbook_{hour}.parquet"


def hours_for_follow(entry_ts: int, observation_ts: int, lookback_s: int = LOOKBACK_S) -> list[str]:
    """UTC hours that overlap [min - lookback (30 min by default), max + 15 min] of the two target times."""
    start = min(entry_ts, observation_ts) - lookback_s
    end = max(entry_ts, observation_ts) + AFTER_S
    return [hour_key(h * 3600) for h in range(start // 3600, end // 3600 + 1)]


def hour_targets(follows: list[dict], lookback_s: int = LOOKBACK_S) -> dict[str, set[str]]:
    targets: dict[str, set[str]] = defaultdict(set)
    for follow in follows:
        for hour in hours_for_follow(follow["entry_ts"], follow["observation_ts"], lookback_s):
            targets[hour].add(follow["conditionId"].lower())
    return dict(targets)


def load_sums(path: Path) -> dict[str, str]:
    sums = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            digest, name = line.split(maxsplit=1)
            sums[name.strip().lstrip("*").rsplit("/", 1)[-1]] = digest.lower()
    return sums


def require_hash(path: Path, expected: str) -> None:
    actual = sha256_file(path)
    if actual != expected:
        raise SystemExit(f"input hash mismatch for {path}: {actual} != {expected}")


def download(session, url: str, dest: Path, retries: int = 5) -> tuple[int, str, int]:
    """Stream url to dest. Returns (HTTP status, sha256, bytes); waits on 429 and 503."""
    for attempt in range(1, retries + 1):
        try:
            with session.get(url, stream=True, timeout=(20, 300)) as response:
                if response.status_code == 404:
                    return 404, "", 0
                if response.status_code in (429, 503):
                    wait = int(response.headers.get("Retry-After", "60") or 60)
                    logger.warning("HTTP %s for %s; waiting %s s (attempt %s)", response.status_code, url, wait, attempt)
                    time.sleep(max(wait, 30))
                    continue
                response.raise_for_status()
                digest, size = hashlib.sha256(), 0
                with open(dest, "wb") as handle:
                    for block in response.iter_content(1 << 20):
                        handle.write(block)
                        digest.update(block)
                        size += len(block)
                return response.status_code, digest.hexdigest(), size
        except Exception as exc:  # network errors: retry with backoff
            logger.warning("download error for %s (attempt %s): %s", url, attempt, exc)
            time.sleep(min(30 * attempt, 120))
    raise RuntimeError(f"download failed after {retries} attempts: {url}")


def extract(con, source: Path, markets: set[str], dest: Path) -> dict:
    """Keep every row of the target markets; record per-market counts by event type.

    The filter compares the raw BLOB column with lowercase condition ids, so DuckDB can skip
    row groups by their min/max statistics (the files are sorted by market). Seeded hours also
    get a full case-insensitive check (``uppercase_market_rows``) in ``run``.
    """
    market_list = ", ".join(f"'{m}'::BLOB" for m in sorted(markets))
    tmp = dest.with_suffix(".tmp.parquet")
    con.execute(f"""
        COPY (
            SELECT lower(decode(market)) AS market_id, *
            FROM read_parquet('{source}', file_row_number = true)
            WHERE market IN ({market_list})
        ) TO '{tmp}' (FORMAT PARQUET, COMPRESSION ZSTD)""")
    counts = con.execute(f"""
        SELECT market_id, event_type, count(*) FROM read_parquet('{tmp}') GROUP BY 1, 2""").fetchall()
    tmp.replace(dest)
    per_market: dict[str, dict[str, int]] = defaultdict(dict)
    for market, event_type, n in counts:
        per_market[market][event_type] = n
    return {"rows_kept": sum(n for _, _, n in counts), "markets_found": len(per_market),
            "per_market": per_market}


def run(args) -> int:
    import duckdb
    import requests

    out = args.out
    (out / "rows").mkdir(parents=True, exist_ok=True)
    scratch = out / "scratch"
    scratch.mkdir(exist_ok=True)
    require_hash(args.ledger, LEDGER_SHA256)
    require_hash(args.evidence, EVIDENCE_SHA256)
    require_hash(args.sums, SUMS_SHA256)
    follows = load_follows(args.ledger, args.evidence)
    targets = hour_targets(follows, args.lookback_minutes * 60)
    sums = load_sums(args.sums)
    hours = sorted(targets)
    if args.only_hours:
        hours = [h for h in hours if h in set(args.only_hours.split(","))]
    logger.info("pre-specification commit %s; lookback %d min; follows %d; hours %d; target markets %d; hours "
                "absent from the checksum list %d", PRESPEC_COMMIT, args.lookback_minutes, len(follows), len(hours),
                len({m for h in hours for m in targets[h]}), sum(file_name(h) not in sums for h in hours))
    if args.dry_run:
        return 0

    manifest_path = out / "manifest.jsonl"
    done = set()
    if manifest_path.exists():
        for line in manifest_path.read_text(encoding="utf-8").splitlines():
            record = json.loads(line)
            if record["status"] in ("ok", "missing_hour"):
                done.add(record["hour"])
    todo = [h for h in hours if h not in done]
    logger.info("already done %d; to do %d", len(hours) - len(todo), len(todo))

    con = duckdb.connect()
    con.execute(f"SET threads = {args.threads}")
    case_check = set(random.Random(SEED).sample(hours, k=min(CASE_CHECK_HOURS, len(hours))))
    session = requests.Session()
    started, last_request = time.time(), 0.0
    for index, hour in enumerate(todo, 1):
        name, t0 = file_name(hour), time.time()
        record = {"hour": hour, "url": URL.format(name=name), "markets_requested": len(targets[hour]),
                  "sha256_published": sums.get(name)}
        source = scratch / name
        try:
            time.sleep(max(0.0, MIN_REQUEST_GAP_S - (time.time() - last_request)))
            last_request = time.time()
            status, digest, size = download(session, record["url"], source)
            record.update(http_status=status, bytes=size, sha256_computed=digest or None)
            if status == 404:
                record["status"] = "missing_hour"
            elif record["sha256_published"] is None:
                record["status"] = "not_in_checksum_list"
            elif digest != record["sha256_published"]:
                record["status"] = "checksum_mismatch"
            else:
                record.update(extract(con, source, targets[hour], out / "rows" / f"{hour}.parquet"))
                if hour in case_check:
                    record["uppercase_market_rows"] = con.execute(
                        f"SELECT count(*) FROM read_parquet('{source}') "
                        "WHERE decode(market) <> lower(decode(market))").fetchone()[0]
                record["status"] = "ok"
        except Exception as exc:
            record.update(status="error", error=repr(exc))
            logger.exception("hour %s failed", hour)
        finally:
            source.unlink(missing_ok=True)
        record["seconds"] = round(time.time() - t0, 1)
        with open(manifest_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
        elapsed = time.time() - started
        eta_min = elapsed / index * (len(todo) - index) / 60
        logger.info("[%d/%d] %s %s rows=%s markets=%s/%s %.1fs; elapsed %.1f min; ETA %.1f min",
                    index, len(todo), hour, record["status"], record.get("rows_kept"),
                    record.get("markets_found"), record["markets_requested"], record["seconds"],
                    elapsed / 60, eta_min)
    logger.info("DONE")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--sums", type=Path, required=True, help="pmxt/v2 SHA256SUMS.txt as downloaded")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--only-hours", help="comma-separated hours (YYYY-MM-DDTHH) for a test run")
    parser.add_argument("--lookback-minutes", type=int, default=LOOKBACK_S // 60,
                        help="minutes before min(t_p, t+Delta); 30 is pre-specified, 360 is amendment A7")
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--dry-run", action="store_true", help="report the hour selection and stop")
    args = parser.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(args.out / "extract.log"), logging.StreamHandler(sys.stdout)])
    logging.Formatter.converter = time.gmtime
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
