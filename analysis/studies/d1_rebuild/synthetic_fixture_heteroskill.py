"""
Synthetic Heterogeneous-Skill Fixture (Day 6 audit, May 8, 2026)
=================================================================

Generates a calibrated market where SOME traders have real predictive
skill and others do not. This is the ideal test for the look-ahead bias:

  - The OLD (buggy) simulator should rank leaders using future
    resolutions, allowing it to identify skilled traders even before
    enough no-look-ahead evidence has accumulated. → strong positive
    return.
  - The NEW (look-ahead-free) simulator can only rank using strictly-
    past resolutions, so it identifies skilled traders more slowly
    and follows them only after they've established a track record.
    → smaller but still positive return (real skill is still real).

Population
----------
30% of traders are "skilled":
    - For each market with true probability p_star, they receive a noisy
      private signal of the outcome and adjust their entry probability
      toward the truth.
    - Their effective edge = +0.05 (5 percentage points correct on
      average per pick).

70% of traders are "no-skill":
    - As in the calibrated fixture v2: probability-match the market and
      pay a price equal to side probability + small noise.

Markets
-------
Same calibrated framework as fixture_v2: p_star ~ Beta(0.5, 0.5),
outcome ~ Bernoulli(p_star), 1000 markets.

Output
------
data/traders_synthetic_heteroskill/{wallet_8}_{wallet_full}.json

Each file contains a hidden field `_is_skilled` so we can audit which
fraction of the leader pool the simulators identify.
"""

from __future__ import annotations

import argparse
import json
import os
import random
from datetime import datetime, timezone


SYNTHETIC_DIR_HS = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "traders_synthetic_heteroskill"
)


def generate_market_pool(rng: random.Random, n_markets: int, start_ts: int, end_ts: int) -> list:
    markets = []
    for i in range(n_markets):
        p_star = rng.betavariate(0.5, 0.5)
        p_star = max(0.05, min(0.95, p_star))
        outcome = 1 if rng.random() < p_star else 0
        resolution_ts = rng.randint(start_ts + 7 * 86400, end_ts)
        cid_hex = f"{i:064x}"
        markets.append({
            "conditionId": "0x" + cid_hex,
            "asset": str(10**76 + i),
            "title": f"HS market {i} (p*={p_star:.3f})",
            "slug": f"hs-market-{i}",
            "p_star": p_star,
            "true_outcome": outcome,
            "resolution_ts": resolution_ts,
        })
    return markets


def generate_trader(
    wallet_idx: int,
    is_skilled: bool,
    skill_edge: float,
    rng: random.Random,
    markets_per_trader: int,
    market_pool: list,
    start_ts: int,
) -> dict:
    base = f"{wallet_idx:040x}"
    wallet = "0x" + base
    username = f"{'skilled' if is_skilled else 'noskill'}_trader_{wallet_idx}"

    sampled_markets = rng.sample(market_pool, min(markets_per_trader, len(market_pool)))

    trades = []
    closed_positions = []

    for market in sampled_markets:
        cid = market["conditionId"]
        asset = market["asset"]
        resolution_ts = market["resolution_ts"]
        p_star = market["p_star"]
        true_outcome = market["true_outcome"]

        if is_skilled:
            # Skilled traders get a noisy signal of the truth and act on it.
            # Their effective YES probability shifts toward true_outcome by skill_edge.
            if true_outcome == 1:
                effective_p = min(0.99, p_star + skill_edge)
            else:
                effective_p = max(0.01, p_star - skill_edge)
            trader_picks_yes = rng.random() < effective_p
        else:
            # No-skill: probability-match
            trader_picks_yes = rng.random() < p_star

        trader_side = "Yes" if trader_picks_yes else "No"

        # Both skilled and no-skill traders pay roughly the market price (they're
        # not market makers; they accept the ask). For skilled traders, the
        # "edge" is in *which side* they pick (correlated with the truth), not
        # in *what price* they pay.
        side_price = p_star if trader_picks_yes else (1 - p_star)
        avg_price = max(0.02, min(0.98, side_price + rng.gauss(0, 0.02)))

        n_trades = rng.randint(1, 3)
        total_size = 0.0
        weighted_price_sum = 0.0
        for _ in range(n_trades):
            trade_ts = rng.randint(start_ts, max(resolution_ts - 60, start_ts + 1))
            trade_size = rng.uniform(10, 500)
            trade_price = max(0.02, min(0.98, avg_price + rng.gauss(0, 0.01)))
            trades.append({
                "proxyWallet": wallet,
                "side": "BUY",
                "asset": asset,
                "conditionId": cid,
                "size": round(trade_size, 4),
                "price": round(trade_price, 6),
                "timestamp": trade_ts,
                "title": market["title"],
                "slug": market["slug"],
                "icon": "",
                "eventSlug": market["slug"],
                "outcome": trader_side,
                "outcomeIndex": 0 if trader_side == "Yes" else 1,
                "name": username,
                "pseudonym": username,
                "bio": "",
                "profileImage": "",
                "profileImageOptimized": "",
                "transactionHash": f"0xHS_TX_{wallet_idx}_{cid[-8:]}_{trade_ts}",
            })
            total_size += trade_size
            weighted_price_sum += trade_size * trade_price

        realized_avg = weighted_price_sum / total_size if total_size > 0 else avg_price

        if trader_side == "Yes":
            cur_price = 1.0 if true_outcome == 1 else 0.0
        else:
            cur_price = 1.0 if true_outcome == 0 else 0.0

        total_bought = total_size * realized_avg
        if cur_price >= 0.95:
            realized_pnl = total_size * 1.0 - total_bought
        else:
            realized_pnl = -total_bought

        closed_positions.append({
            "proxyWallet": wallet,
            "asset": asset,
            "conditionId": cid,
            "avgPrice": round(realized_avg, 6),
            "totalBought": round(total_bought, 6),
            "realizedPnl": round(realized_pnl, 6),
            "curPrice": cur_price,
            "title": market["title"],
            "slug": market["slug"],
            "icon": "",
            "eventSlug": market["slug"],
            "outcome": trader_side,
            "outcomeIndex": 0 if trader_side == "Yes" else 1,
            "oppositeOutcome": "No" if trader_side == "Yes" else "Yes",
            "oppositeAsset": asset + "_OPP",
            "endDate": datetime.fromtimestamp(resolution_ts, tz=timezone.utc).isoformat(),
            "timestamp": resolution_ts,
        })

    return {
        "wallet": wallet,
        "username": username,
        "profile": {},
        "trades": trades,
        "trades_count": len(trades),
        "closed_positions": closed_positions,
        "closed_positions_count": len(closed_positions),
        "open_positions": [],
        "open_positions_count": 0,
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "_synthetic_heteroskill": True,
        "_is_skilled": is_skilled,
        "_skill_edge": skill_edge if is_skilled else 0.0,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--n_traders", type=int, default=200)
    parser.add_argument("--frac_skilled", type=float, default=0.30)
    parser.add_argument("--skill_edge", type=float, default=0.05,
                        help="Skill edge in probability units (default 0.05)")
    parser.add_argument("--n_markets", type=int, default=1000)
    parser.add_argument("--markets_per_trader", type=int, default=200)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    rng = random.Random(args.seed)

    start_ts = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp())
    end_ts = int(datetime(2025, 12, 31, tzinfo=timezone.utc).timestamp())

    print(f"Generating {args.n_markets} calibrated markets...")
    market_pool = generate_market_pool(rng, args.n_markets, start_ts, end_ts)
    realized_yes = sum(m["true_outcome"] for m in market_pool) / len(market_pool)
    mean_p_star = sum(m["p_star"] for m in market_pool) / len(market_pool)
    print(f"  mean p* = {mean_p_star:.4f}, realized YES rate = {realized_yes:.4f}")

    n_skilled = int(args.n_traders * args.frac_skilled)
    skilled_indices = set(rng.sample(range(args.n_traders), n_skilled))
    print(f"  {n_skilled} skilled / {args.n_traders - n_skilled} no-skill traders")
    print(f"  skill edge: ±{args.skill_edge}")

    os.makedirs(SYNTHETIC_DIR_HS, exist_ok=True)

    skilled_wins = 0
    skilled_total = 0
    noskill_wins = 0
    noskill_total = 0

    for w_idx in range(args.n_traders):
        is_skilled = w_idx in skilled_indices
        trader = generate_trader(
            wallet_idx=w_idx,
            is_skilled=is_skilled,
            skill_edge=args.skill_edge,
            rng=rng,
            markets_per_trader=args.markets_per_trader,
            market_pool=market_pool,
            start_ts=start_ts,
        )
        for cp in trader["closed_positions"]:
            won = cp["curPrice"] >= 0.95
            if is_skilled:
                skilled_total += 1
                if won:
                    skilled_wins += 1
            else:
                noskill_total += 1
                if won:
                    noskill_wins += 1

        wallet = trader["wallet"]
        out_path = os.path.join(SYNTHETIC_DIR_HS, f"{wallet[-8:]}_{wallet}.json")
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(trader, f, ensure_ascii=False)

    print(f"\nSkilled trader win rate:    {skilled_wins}/{skilled_total} = {skilled_wins/skilled_total:.4f}")
    print(f"No-skill trader win rate:   {noskill_wins}/{noskill_total} = {noskill_wins/noskill_total:.4f}")
    print(f"Skill differential:         {(skilled_wins/skilled_total - noskill_wins/noskill_total)*100:+.2f} pp")
    print(f"Output dir: {SYNTHETIC_DIR_HS}")


if __name__ == "__main__":
    main()
