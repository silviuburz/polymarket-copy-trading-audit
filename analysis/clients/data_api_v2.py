"""Strict, cursor-paginated public Data API v2 access with retained query filters."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import time
from collections.abc import Callable, Iterator

import requests

from .rate_limiter import RateLimiter

BASE_URL = "https://data-api.polymarket.com/v2"
POSITION_STATUSES = ("OPEN", "CLOSED", "REDEEMABLE", "REDEEMABLE_LOST", "MERGEABLE")
_limiter = RateLimiter(min_delay=0.12)
logger = logging.getLogger(__name__)


class APIContractError(ValueError):
    """A response cannot establish the requested complete, filtered population."""


def number(value, field: str) -> float:
    if isinstance(value, bool):
        raise APIContractError(f"{field} is Boolean, not numeric")
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError) as error:
        raise APIContractError(f"invalid numeric {field}") from error
    if not math.isfinite(result):
        raise APIContractError(f"nonfinite {field}")
    return result


def integer(value, field: str, *, sentinel: bool = False) -> int | None:
    if sentinel and (value is None or value == 999 or value == "999"):
        return None
    result = number(value, field)
    if result != int(result) or result < 0:
        raise APIContractError(f"{field} must be a nonnegative integer")
    return int(result)


def normalize_trade(row: dict) -> dict:
    return {
        "proxyWallet": str(row["proxy_wallet"]).lower(),
        "asset": str(row["token_id"]), "conditionId": str(row["condition_id"]).lower(),
        "side": str(row["side"]).upper(), "outcome": str(row.get("outcome", "")),
        "outcomeIndex": integer(row.get("outcome_index"), "outcome_index", sentinel=True),
        "timestamp": integer(row["timestamp"], "timestamp"),
        "price": number(row["price"], "price"), "size": number(row["size"], "size"),
        "transactionHash": str(row["transaction_hash"]).lower(),
    }


def normalize_position(row: dict) -> dict:
    average = number(row["avg_price"], "avg_price")
    shares = number(row["total_size"], "total_size")
    realized = number(row["realized_pnl"], "realized_pnl")
    unrealized = number(row["unrealized_pnl"], "unrealized_pnl")
    total = number(row["total_pnl"], "total_pnl")
    if not math.isclose(realized + unrealized, total, rel_tol=1e-8, abs_tol=0.001):
        raise APIContractError("total_pnl does not reconcile to realized and unrealized components")
    return {
        "proxyWallet": str(row["proxy_wallet"]).lower(),
        "asset": str(row["token_id"]), "conditionId": str(row["condition_id"]).lower(),
        "outcome": str(row.get("outcome", "")),
        "outcomeIndex": integer(row.get("outcome_index"), "outcome_index", sentinel=True),
        "avgPrice": average, "totalBought": shares, "realizedPnl": realized,
        "totalPnl": total, "unrealizedPnl": unrealized,
        "curPrice": number(row["current_price"], "current_price"),
        "size": number(row["current_size"], "current_size"),
        "remaining_cost_usdc": number(row["entry_cost_usdc"], "entry_cost_usdc"),
        "reported_total_cost_usdc": number(row["total_cost_usdc"], "total_cost_usdc"),
        "purchase_cost_proxy_usdc": shares * average if shares > 0 and average > 0 else None,
        "status": str(row["status"]).upper(),
        "last_event_at": row.get("last_event_at"), "first_entry_at": row.get("first_entry_at"),
    }


def trade_identity(row: dict) -> tuple:
    return tuple(row.get(key) for key in (
        "proxyWallet", "asset", "conditionId", "side", "timestamp",
        "price", "size", "transactionHash", "outcomeIndex",
    ))


class DataAPIv2:
    def __init__(self, session=None, *, delay: float | None = None,
                 retries: int = 4, timeout: int = 45,
                 response_sink: Callable[[dict, dict], None] | None = None):
        self.session = session or requests.Session()
        self.limiter = _limiter if delay is None else RateLimiter(min_delay=delay)
        self.retries = retries
        self.timeout = timeout
        self.response_sink = response_sink
        self.calls = 0

    def _get(self, endpoint: str, params: dict) -> dict:
        if endpoint not in {"trades", "positions", "leaderboard", "prices-history"}:
            raise ValueError(f"unsupported v2 endpoint: {endpoint}")
        for attempt in range(self.retries + 1):
            self.limiter.wait()
            started = time.monotonic()
            self.calls += 1
            try:
                response = self.session.get(f"{BASE_URL}/{endpoint}", params=params,
                                            timeout=(15, self.timeout))
                if response.status_code in {408, 425, 429} or response.status_code >= 500:
                    if attempt < self.retries:
                        logger.warning("v2 %s retry HTTP=%d attempt=%d", endpoint, response.status_code, attempt + 1)
                        time.sleep(min(2 ** attempt, 30))
                        continue
                response.raise_for_status()
                payload = response.json()
            except (requests.ConnectionError, requests.Timeout):
                if attempt == self.retries:
                    raise
                logger.warning("v2 %s transport retry attempt=%d", endpoint, attempt + 1)
                time.sleep(min(2 ** attempt, 30))
                continue
            if not isinstance(payload, dict):
                raise APIContractError(f"{endpoint} response is not an envelope")
            if self.response_sink:
                self.response_sink({
                    "endpoint": endpoint, "params": dict(params), "status": response.status_code,
                    "elapsed_seconds": time.monotonic() - started,
                }, payload)
            return payload
        raise RuntimeError("v2 retries exhausted without a response")

    def pages(self, endpoint: str, filters: dict, *, max_pages: int = 100000) -> Iterator[tuple[list[dict], dict]]:
        if "cursor" in filters or "offset" in filters:
            raise ValueError("cursor and offset are controlled by the paginator")
        base = dict(filters)
        cursor = None
        seen = set()
        for page_number in range(max_pages):
            params = dict(base)
            if cursor is not None:
                params["cursor"] = cursor
            payload = self._get(endpoint, params)
            rows, pagination = payload.get("data"), payload.get("pagination")
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise APIContractError(f"{endpoint} data must be a list of objects")
            if not isinstance(pagination, dict) or type(pagination.get("has_more")) is not bool:
                raise APIContractError(f"{endpoint} pagination is missing or invalid")
            next_cursor = pagination.get("next_cursor")
            if pagination["has_more"]:
                if not rows or not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen:
                    raise APIContractError(f"{endpoint} pagination made no safe progress")
            elif next_cursor is not None:
                raise APIContractError(f"{endpoint} terminal page has an unexpected cursor")
            metadata = {
                "page": page_number + 1, "rows": len(rows),
                "has_more": pagination["has_more"],
                "filters_sha256": hashlib.sha256(json.dumps(base, sort_keys=True).encode()).hexdigest(),
            }
            yield rows, metadata
            if not pagination["has_more"]:
                return
            seen.add(next_cursor)
            cursor = next_cursor
        raise APIContractError(f"{endpoint} exceeded page ceiling; completeness unverified")

    def trades(self, *, user: str | None, start: int, end: int, side: str | None = "BUY",
               taker_only: bool = True, condition: str | None = None) -> tuple[list[dict], dict]:
        if start < 0 or end < start or (user is None and condition is None):
            raise ValueError("a bounded user or condition trade query is required")
        filters = {"start": start, "end": end, "limit": 500,
                   "taker_only": str(taker_only).lower()}
        if user is not None:
            filters["user"] = user.lower()
        if side is not None:
            filters["side"] = side.upper()
        if condition is not None:
            filters["condition"] = condition.lower()
        rows, seen, pages, duplicate_rows, outside_window = [], set(), 0, 0, 0
        for batch, metadata in self.pages("trades", filters):
            pages += 1
            for raw in batch:
                row = normalize_trade(raw)
                if user is not None and row["proxyWallet"] != user.lower():
                    raise APIContractError("trade page broadened beyond the requested wallet")
                if condition is not None and row["conditionId"] != condition.lower():
                    raise APIContractError("trade page broadened beyond the requested condition")
                if side and row["side"] != side.upper():
                    raise APIContractError("trade page violated its fixed time/side filters")
                if not start <= row["timestamp"] <= end:
                    if user is not None:
                        raise APIContractError("trade page violated its fixed time/side filters")
                    outside_window += 1
                    continue
                identity = trade_identity(row)
                if identity in seen:
                    duplicate_rows += 1
                else:
                    seen.add(identity)
                    rows.append(row)
        rows.sort(key=lambda row: (row["timestamp"], row["transactionHash"], row["asset"],
                                   row["price"], row["size"]))
        if outside_window:
            logger.warning("Condition feed ignores server time bounds; excluded=%d rows after full pagination",
                           outside_window)
        return rows, {"complete": True, "pages": pages, "rows": len(rows),
                      "duplicate_rows": duplicate_rows, "filters": filters,
                      "server_time_bounds_honored": user is not None,
                      "out_of_window_condition_feed_rows": outside_window,
                      "condition_feed_retention": "fixed three years" if user is None else None}

    def positions(self, user: str) -> tuple[list[dict], dict]:
        positions = {}
        duplicates = conflicts = component_differences = 0
        ambiguous = set()
        statuses = {}
        for status in POSITION_STATUSES:
            count = pages = 0
            for batch, metadata in self.pages("positions", {"user": user.lower(), "status": status, "limit": 500}):
                pages += 1
                count += len(batch)
                for raw in batch:
                    row = normalize_position(raw)
                    if row["proxyWallet"] != user.lower():
                        raise APIContractError("position page broadened beyond the requested wallet")
                    key = row["conditionId"], row["asset"]
                    previous = positions.get(key)
                    if previous is not None:
                        duplicates += 1
                        comparable = ("avgPrice", "totalBought", "totalPnl", "curPrice", "outcomeIndex")
                        if any(previous[field] != row[field] for field in comparable):
                            conflicts += 1
                            ambiguous.add(key)
                            previous["position_identity_ambiguous"] = True
                            previous.setdefault("lifecycle_economic_variants", []).append({
                                "query_status": status,
                                "values": {field: row[field] for field in (
                                    *comparable, "realizedPnl", "unrealizedPnl", "status",
                                )},
                            })
                            logger.warning(
                                "Ambiguous lifecycle economics retained for exclusion: wallet_suffix=%s condition_suffix=%s",
                                user[-8:], row["conditionId"][-8:],
                            )
                        if previous["realizedPnl"] != row["realizedPnl"] and previous["totalPnl"] == row["totalPnl"]:
                            component_differences += 1
                            previous.setdefault("lifecycle_component_variants", []).append({
                                "query_status": status, "status": row["status"],
                                "realizedPnl": row["realizedPnl"], "unrealizedPnl": row["unrealizedPnl"],
                                "totalPnl": row["totalPnl"],
                            })
                    else:
                        positions[key] = row
            statuses[status] = {"pages": pages, "raw_rows": count}
        return sorted(positions.values(), key=lambda row: (row["conditionId"], row["asset"])), {
            "complete": True, "status_queries": statuses, "unique_positions": len(positions),
            "duplicate_lifecycle_rows": duplicates, "conflicting_duplicates": conflicts,
            "pnl_component_differences_with_equal_total": component_differences,
            "ambiguous_position_identities": len(ambiguous),
            "selection": "All queried lifecycle states; settlement eligibility determined separately from common condition clocks.",
        }

    def leaderboard(self, category: str, time_period: str, limit: int = 50) -> tuple[list[dict], dict]:
        rows = []
        for batch, metadata in self.pages("leaderboard", {
            "category": category.upper(), "time_period": time_period.upper(), "limit": min(limit, 500),
        }):
            rows.extend(batch)
            if len(rows) >= limit:
                return rows[:limit], {"complete_requested_prefix": True, "rows": min(len(rows), limit)}
        return rows, {"complete_requested_prefix": True, "rows": len(rows)}

    def price_history(self, token: str, start: int, end: int) -> tuple[list[dict], dict]:
        if start < 0 or end < start:
            raise ValueError("invalid bounded price-history window")
        filters = {"token_id": token, "start": start, "end": end, "limit": 500}
        points, pages = [], []
        for rows, metadata in self.pages("prices-history", filters):
            pages.append(metadata)
            for row in rows:
                timestamp = integer(row.get("timestamp", row.get("t")), "price timestamp")
                price = number(row.get("price", row.get("p")), "historical price")
                if not start <= timestamp <= end or not 0 <= price <= 1:
                    raise APIContractError("v2 price-history response violates the bounded query")
                points.append({"t": timestamp, "p": price})
        points.sort(key=lambda row: row["t"])
        return points, {"query": filters, "pages": pages}
