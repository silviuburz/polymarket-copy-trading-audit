"""Render Figures 1-4 for the Finance Research Letters (FRL) article.

Figures 1, 3, and 4 plot the values of make_corrected_figures.py from the same
frozen artifacts, loaders, and integrity checks. Figure 2 plots the order-book
coverage and the returns on usable books of Tables E.1 and E.2, read from the
order-book summary of the Part 2 checks. Only the layout differs from the
long-form figures: the figures are drawn at the 6.5-inch text width with
legible type, carry no internal title (Elsevier puts the title in the
caption), and use one marker colour per price rule.

Usage (from the repository root):
    python docs/research/paper_copy_trading/submission/figures/scripts/make_frl_figures.py
    python .../make_frl_figures.py --only 2 --metrics-dir <Part 2 output>/analysis/metrics_v2
"""
from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.lines import Line2D

HERE = Path(__file__).resolve()
BASE_PATH = HERE.with_name("make_corrected_figures.py")
_spec = importlib.util.spec_from_file_location("make_corrected_figures", BASE_PATH)
base = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(base)

OUT = base.FIGURES / "frl"
WIDTH = 6.5
TAIL, INTERIOR, FLOOR, STUB, GOLD = "#9c2f24", "#176b87", "#222222", "#666666", "#d8a33f"
FLOOR_PRIMARY = "leader_price_floor_primary_20261119.json"
BOOK_SUMMARY = Path("frl_r1_book_check_20261202") / "frl_r1_book_check_summary.json"
BOOK_RULE = "R1@t_p"
BOOK_STATUSES = (
    ("not_captured", "not captured\nby the archive"),
    ("stale", "no snapshot\nwithin 30 minutes"),
    ("empty_ask_side", "no ask at any price"),
    ("thin", "less than \\$100 offered"),
    ("usable", "usable (\\$100 or\nmore offered)"),
)
BOOK_GROUPS = (("all", "All 15 leaders"), ("G1", "Two most active\nwallets"), ("G2", "Other 13 leaders"))
SCOPE = ("FRL layout of the plotted values in make_corrected_figures.py. Inputs are read through the same "
         "loaders and integrity checks; only layout, type size, titles, and legends differ.")

plt.rcParams.update({
    "font.size": 8.5,
    "axes.titlesize": 9,
    "axes.labelsize": 8.5,
    "xtick.labelsize": 8,
    "ytick.labelsize": 8,
    "legend.fontsize": 7.5,
})


def _relative(path: Path) -> str:
    resolved = path.resolve()
    return resolved.relative_to(base.ROOT).as_posix() if resolved.is_relative_to(base.ROOT) else path.name


def save(figure, name: str, scope: str = SCOPE) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for extension in ("pdf", "png"):
        output = OUT / f"{name}.{extension}"
        metadata = (
            {"CreationDate": None, "ModDate": None}
            if extension == "pdf"
            else {"Software": "prediction-market-research"}
        )
        figure.savefig(output, bbox_inches="tight", pad_inches=0.03, metadata=metadata)
        print(output)
    lineage = OUT / f"{name}.sources.json"
    lineage.write_text(json.dumps({
        "figure": name,
        "producer": {"path": _relative(HERE), "sha256": base.sha256_file(HERE)},
        "plotting_module": {"path": _relative(BASE_PATH), "sha256": base.sha256_file(BASE_PATH)},
        "scope": scope,
        "inputs": list(base.READ_INPUTS.values()),
        "outputs": [
            {"path": _relative(OUT / f"{name}.{extension}"),
             "sha256": base.sha256_file(OUT / f"{name}.{extension}")}
            for extension in ("pdf", "png")
        ],
    }, indent=2) + "\n", encoding="utf-8")
    print(lineage)
    plt.close(figure)


def figure_1() -> None:
    """Four-clock information order (schematic; no data input)."""
    figure, axis = plt.subplots(figsize=(WIDTH, 1.95))
    axis.set_xlim(-0.30, 6.05)
    axis.set_ylim(-0.95, 1.02)
    axis.axis("off")
    axis.annotate("", xy=(5.95, 0), xytext=(0, 0),
                  arrowprops={"arrowstyle": "->", "color": "black", "linewidth": 1.0})
    axis.axvspan(5.02, 5.88, color=TAIL, alpha=0.08)
    points = [
        (0.45, "Resolved history", "90-day score\nwindow ($< T_d$)", STUB),
        (1.50, "$T_d$", "rank daily\ntop 10", INTERIOR),
        (2.45, "$t$", "qualifying\nleader BUY", INTERIOR),
        (3.35, "$t+\\Delta$", "entry target\n($+1\\,\\mathrm{h}$)", GOLD),
        (4.20, "$t_p$", "first token\nobservation", INTERIOR),
        (5.02, "$t_r$", "common\nsettlement", TAIL),
    ]
    for x_value, heading, detail, color in points:
        axis.plot(x_value, 0, marker="o", color=color, markersize=5.5, zorder=3)
        axis.text(x_value, 0.20, heading, ha="center", va="bottom", fontsize=9, color=color)
        axis.text(x_value, -0.20, detail, ha="center", va="top", fontsize=8)
    axis.annotate("", xy=(4.97, 0.70), xytext=(3.35, 0.70),
                  arrowprops={"arrowstyle": "<->", "color": INTERIOR, "linewidth": 1.0})
    axis.text(4.16, 0.88, "$t+\\Delta \\leq t_p < t_r$", ha="center", va="center", fontsize=9)
    axis.text(5.45, 0.62, "invalid price\nregion ($t_p \\geq t_r$)", ha="center", va="center",
              fontsize=8, color=TAIL)
    figure.tight_layout(pad=0.3)
    save(figure, "Figure_1")


def book_check() -> tuple[dict, dict]:
    """Rule-R1 status counts and usable-book returns by leader group (the values of Tables E.1 and E.2)."""
    rule = base.load(base.METRICS / BOOK_SUMMARY)[BOOK_RULE]
    status = rule["status"]
    keys = [key for key, _ in BOOK_STATUSES]
    unshown = {group: {key: n for key, n in counts.items() if key not in keys and n}
               for group, counts in status.items()}
    if not set(keys) <= set(status["all"]) or any(unshown.values()):
        raise ValueError(f"order-book status classes outside the figure are not empty: {unshown}")
    for key in keys:
        if status["G1"][key] + status["G2"][key] != status["all"][key]:
            raise ValueError(f"the leader groups do not add up for the status {key}")
    returns = {}
    for group, _ in BOOK_GROUPS:
        cell = rule[f"usable_{group}"]
        if cell["n"] != status[group]["usable"]:
            raise ValueError(f"usable books of group {group} differ between the status and return tables")
        returns[group] = {"n": cell["n"], **{name: float(cell[f"returns_{name}"]["mean_pct"])
                                             for name in ("stub", "floor", "book")}}
    return status, returns


def figure_2() -> None:
    """Order-book coverage at the price observation and returns on the usable books (Tables E.1-E.2)."""
    status, returns = book_check()
    figure, (cover_axis, return_axis) = plt.subplots(
        1, 2, figsize=(WIDTH, 3.45), gridspec_kw={"width_ratios": [1.0, 1.1]})

    y = np.arange(len(BOOK_STATUSES))
    top_two = np.array([status["G1"][key] for key, _ in BOOK_STATUSES])
    others = np.array([status["G2"][key] for key, _ in BOOK_STATUSES])
    cover_axis.barh(y, top_two, color=INTERIOR, height=0.6, label="Two most active wallets")
    cover_axis.barh(y, others, left=top_two, color="#a9cbd9", height=0.6, label="Other 13 leaders")
    for row, total in zip(y, top_two + others):
        cover_axis.text(total + 12, row, f"{total:,}", va="center", fontsize=8)
    cover_axis.set_yticks(y)
    cover_axis.set_yticklabels([label for _, label in BOOK_STATUSES])
    cover_axis.invert_yaxis()
    cover_axis.set_xlim(0, 1.22 * max(top_two + others))
    cover_axis.set_xlabel(f"Copied trades ({sum(status['all'].values()):,} in Days 1-60)")
    cover_axis.set_title("A. Order-book coverage", loc="left")
    cover_axis.legend(frameon=False, loc="upper center", bbox_to_anchor=(0.5, -0.2), ncol=1,
                      handlelength=1.2)
    cover_axis.grid(axis="x", alpha=0.15)

    rules = (("stub", "Archived price ($m+c$)", "white", STUB),
             ("floor", "Leader-price floor", FLOOR, FLOOR),
             ("book", "Book price", GOLD, GOLD))
    height = 0.24
    groups = np.arange(len(BOOK_GROUPS))
    for offset, (name, label, face, edge) in zip((-height, 0.0, height), rules):
        values = np.array([returns[group][name] for group, _ in BOOK_GROUPS])
        return_axis.barh(groups + offset, values, height=height, color=face, edgecolor=edge,
                         linewidth=0.9, label=label)
        for row, value in zip(groups + offset, values):
            return_axis.text(value + (0.6 if value >= 0 else -0.6), row, f"{value:+.2f}%",
                             ha="left" if value >= 0 else "right", va="center", fontsize=7)
    return_axis.axvline(0, color="black", linewidth=0.8)
    return_axis.set_yticks(groups)
    return_axis.set_yticklabels([f"{label}\n({returns[group]['n']} books)" for group, label in BOOK_GROUPS])
    return_axis.invert_yaxis()
    return_axis.set_xlim(-28, 27)
    return_axis.set_xlabel("Mean return per \\$100 trade (%)")
    return_axis.set_title("B. Returns on the usable books", loc="left")
    # Two legend columns fill column by column; this order reads archived, floor, then book price.
    handles, labels = return_axis.get_legend_handles_labels()
    order = (0, 2, 1)
    return_axis.legend([handles[i] for i in order], [labels[i] for i in order], frameon=False,
                       loc="upper center", bbox_to_anchor=(0.45, -0.2), ncol=2,
                       handlelength=1.2, columnspacing=1.0)
    return_axis.grid(axis="x", alpha=0.15)
    figure.tight_layout(w_pad=1.0)
    save(figure, "Figure_2", scope=(
        "Order-book coverage at the price observation and returns on the usable books under rule R1, read from "
        "the order-book summary of the Part 2 checks; the same values are in Tables E.1 and E.2."))


def figure_3() -> None:
    """Price-range contributions and Days 1-60 leader concentration."""
    payload = base.verified_reviewer_audit()
    floor_payload = base.load(base.METRICS / FLOOR_PRIMARY)
    boundary = payload["boundary_price_contribution"]
    arms = floor_payload["arms"]
    rows = [
        ("Historical, floor", arms["historical"]["boundary_price_contribution"]["leader_fill_floor"]),
        ("Historical, archived", boundary["historical"]),
        ("Days 1-60, floor", arms["prospective_days_1_60"]["boundary_price_contribution"]["leader_fill_floor"]),
        ("Days 1-60, archived", boundary["prospective"]),
    ]
    leaders = payload["prospective_concentration"]["anonymous_leader_panel"]
    floor_leaders = arms["prospective_days_1_60"]["prospective_concentration_floor"]["anonymous_leader_panel"]

    figure = plt.figure(figsize=(WIDTH, 6.1))
    grid = figure.add_gridspec(2, 2, height_ratios=[1.0, 1.6], width_ratios=[0.8, 1.3],
                               hspace=0.45, wspace=0.07)
    boundary_axis = figure.add_subplot(grid[0, :])
    share_axis = figure.add_subplot(grid[1, 0])
    return_axis = figure.add_subplot(grid[1, 1], sharey=share_axis)

    for index, (_, spec) in enumerate(rows):
        tail = float(spec["below_0_01"]["contribution_to_full_mean_pp"])
        interior = float(spec["inside_0_01_0_99"]["contribution_to_full_mean_pp"])
        total = float(spec["overall"]["mean_pct"])
        boundary_axis.barh(index, tail, color=TAIL, height=0.5,
                           label="Observed price < \\$0.01" if index == 0 else None)
        boundary_axis.barh(index, interior, left=tail if tail * interior > 0 else 0, color=INTERIOR,
                           height=0.5, label="Observed price \\$0.01 to \\$0.99" if index == 0 else None)
        boundary_axis.plot(total, index, marker="D", color="black", markersize=4.5, linestyle="none",
                           zorder=4, label="Net mean" if index == 0 else None)
        extent = min(0.0, tail, tail + interior) if total < 0 else max(0.0, tail, interior, tail + interior)
        boundary_axis.text(extent + (-0.8 if total < 0 else 0.8), index, f"{total:+.2f}%",
                           ha="right" if total < 0 else "left", va="center", fontsize=8)
    boundary_axis.axvline(0, color="black", linewidth=0.8)
    boundary_axis.set_xlim(-21, 31)
    boundary_axis.set_ylim(-0.6, 3.6)
    boundary_axis.set_yticks(np.arange(len(rows)))
    boundary_axis.set_yticklabels([label for label, _ in rows])
    boundary_axis.invert_yaxis()
    boundary_axis.set_xlabel("Contribution to mean return (pp)")
    boundary_axis.set_title("A. Contributions by observed price range", loc="left")
    boundary_axis.legend(frameon=False, loc="upper right")
    boundary_axis.grid(axis="x", alpha=0.15)

    ranks = np.array([int(row["rank"]) for row in leaders])
    shares = np.array([100 * float(row["event_share"]) for row in leaders])
    stub_returns = np.array([float(row["mean_pct"]) for row in leaders])
    floor_returns = np.array([float(row["mean_pct"]) for row in floor_leaders])
    counts = np.array([int(row["n"]) for row in leaders])
    y = np.arange(len(leaders))
    share_axis.barh(y, shares, color=INTERIOR, height=0.62)
    share_axis.axvline(0, color="black", linewidth=0.7)
    share_axis.set_yticks(y)
    share_axis.set_yticklabels([f"L{rank}" for rank in ranks])
    share_axis.invert_yaxis()
    share_axis.set_xlabel("Share of follows (%)")
    share_axis.set_title("B. Share of follows, Days 1-60", loc="left")
    share_axis.grid(axis="x", alpha=0.15)

    sizes = 14.0 + 2.2 * shares
    return_axis.scatter(stub_returns, y, facecolors="none", edgecolors=STUB, linewidths=1.0, s=sizes, zorder=3)
    return_axis.scatter(floor_returns, y, color=FLOOR, s=sizes, alpha=0.85, zorder=4)
    for idx in (0, 1, 9):
        right = idx != 9
        anchor = max(stub_returns[idx], floor_returns[idx]) if right else min(stub_returns[idx], floor_returns[idx])
        return_axis.annotate(f"n={counts[idx]}", xy=(anchor, y[idx]), xytext=(7 if right else -6, 0),
                             textcoords="offset points", ha="left" if right else "right", va="center",
                             fontsize=7.5, color="#333333")
    return_axis.axvline(0, color="black", linewidth=0.8)
    return_axis.set_xlabel("Within-leader mean return (%)")
    return_axis.set_title("C. Mean return by leader, Days 1-60", loc="left")
    return_axis.legend(handles=[
        Line2D([], [], marker="o", linestyle="none", markerfacecolor=FLOOR, markeredgecolor=FLOOR,
               label="Leader-price floor"),
        Line2D([], [], marker="o", linestyle="none", markerfacecolor="none", markeredgecolor=STUB,
               label="Archived price ($m+c$)"),
    ], frameon=False, loc="lower right")
    return_axis.tick_params(axis="y", left=False, labelleft=False)
    return_axis.grid(axis="x", alpha=0.15)
    save(figure, "Figure_3")


def figure_4() -> None:
    """Comparison-pool contrasts and split-half rank persistence."""
    complete = base.load(base.METRICS / "condition_map_matched_pool_contrast_complete_random.json")
    all_wallet = base.load(base.METRICS / "condition_map_matched_pool_contrast_all_random.json")
    floor_payload = base.load(base.METRICS / FLOOR_PRIMARY)
    persistence = base.load(base.METRICS / base.PERSISTENCE_SOURCE)

    def stub_series(payload: dict) -> tuple[np.ndarray, tuple]:
        raw = payload["raw_unclamped"]
        exact = payload["exact_market_side"]["paired_difference_leader_minus_random_pp"]
        values = np.array([
            float(raw["difference_leader_minus_random_pp"]),
            float(exact["mean"]),
            float(payload["month_price_standardized"]["standardized_difference_leader_minus_random_pp"]),
        ])
        return values, (raw["independent_wallet_cluster_bootstrap"]["percentile_ci95_pp"], exact["ci95"])

    def floor_series(pool_key: str) -> tuple[np.ndarray, tuple]:
        entry = floor_payload["matched_pool_contrast"][pool_key]["leader_fill_floor"]
        values = np.array([
            float(entry["raw_difference_pp"]),
            float(entry["exact_market_side_difference_pp"]),
            float(entry["standardized_difference_pp"]),
        ])
        return values, (entry["wallet_cluster_bootstrap"]["percentile_ci95_pp"], entry["exact_market_side_ci95_pp"])

    figure, (pool_axis, persistence_axis) = plt.subplots(
        1, 2, figsize=(WIDTH, 3.35), gridspec_kw={"width_ratios": [1.45, 1.0]})
    x = np.arange(3)
    series = (
        (-0.18, "Complete histories, floor", *floor_series("complete_wallets"), INTERIOR, "o", True),
        (-0.06, "Complete histories, archived", *stub_series(complete), INTERIOR, "o", False),
        (0.06, "All wallets, floor", *floor_series("all_wallets"), TAIL, "s", True),
        (0.18, "All wallets, archived", *stub_series(all_wallet), TAIL, "s", False),
    )
    for offset, label, values, intervals, color, marker, filled in series:
        pool_axis.plot(x + offset, values, color=color, marker=marker,
                       markerfacecolor=color if filled else "white", markeredgecolor=color,
                       markeredgewidth=1.1, linestyle="none", markersize=4.8, label=label,
                       zorder=4 if filled else 3)
        for index, interval in enumerate(intervals):
            pool_axis.errorbar(
                x[index] + offset, values[index],
                yerr=np.array([[values[index] - float(interval[0])], [float(interval[1]) - values[index]]]),
                fmt="none", ecolor=color, alpha=0.95 if filled else 0.55, capsize=2.4, linewidth=1.0)
    pool_axis.axhline(0, color="black", linewidth=0.8)
    pool_axis.set_ylim(-38, 41)
    pool_axis.set_xticks(x)
    pool_axis.set_xticklabels(["Raw\n(95% CI)", "Exact match\n(95% CI)", "Month-price\nstandardized"])
    pool_axis.set_ylabel("Leader minus random (pp)")
    pool_axis.set_title("A. Leader minus random return", loc="left")
    pool_axis.legend(frameon=False, ncol=2, loc="upper center", bbox_to_anchor=(0.5, -0.24),
                     columnspacing=1.0, handletextpad=0.3)
    pool_axis.grid(axis="y", alpha=0.15)

    leaderboard = next(pool for pool in persistence["pools"] if pool["pool"] == "leaderboard")
    estimates = [leaderboard["metrics"][metric]["split_half_spearman"]
                 for metric in ("raw", "midrange", "price_time_residual")]
    means = np.array([float(row["rho"]) for row in estimates])
    lower = means - np.array([float(row["bootstrap_ci95"][0]) for row in estimates])
    upper = np.array([float(row["bootstrap_ci95"][1]) for row in estimates]) - means
    persistence_axis.errorbar(x, means, yerr=np.vstack([lower, upper]), fmt="o", color=INTERIOR,
                              capsize=3, linewidth=1.2, markersize=5)
    persistence_axis.axhline(0, color="black", linewidth=0.8)
    persistence_axis.set_ylim(0, 0.78)
    persistence_axis.set_xticks(x)
    persistence_axis.set_xticklabels(["Raw\nBrier", "Midrange", "Month-price\nresidual"])
    persistence_axis.set_ylabel("Split-half Spearman rho")
    persistence_axis.set_title("B. Rank persistence", loc="left")
    persistence_axis.grid(axis="y", alpha=0.15)
    figure.tight_layout(w_pad=1.6)
    save(figure, "Figure_4")


FIGURES = {"1": figure_1, "2": figure_2, "3": figure_3, "4": figure_4}


def main() -> None:
    global OUT
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", nargs="+", choices=sorted(FIGURES),
                        help="draw only these figures (Figure 2 reads the Part 2 order-book summary)")
    parser.add_argument("--metrics-dir", type=Path, default=base.METRICS)
    parser.add_argument("--out-dir", type=Path, default=OUT)
    arguments = parser.parse_args()
    base.METRICS = arguments.metrics_dir.resolve()
    OUT = arguments.out_dir.resolve()
    if not base.METRICS.is_dir():
        parser.error(f"metric input directory does not exist: {base.METRICS}")
    print(f"Writing FRL figures to {OUT}")
    for key in arguments.only or sorted(FIGURES):
        base.READ_INPUTS.clear()
        FIGURES[key]()


if __name__ == "__main__":
    main()
