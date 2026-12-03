"""Generate figures for the copy-trading manuscript."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np


HERE = Path(__file__).resolve()
ROOT = HERE
while ROOT.name and not (ROOT / "analysis").exists():
    ROOT = ROOT.parent
FIGURES = HERE.parent.parent
METRICS = ROOT / "analysis" / "metrics_v2"
PERSISTENCE_SOURCE = Path("persistence_reanalysis_20261114") / "wi210_persistence_style_audit.json"
READ_INPUTS = {}
DEFAULT_FIGURES = (
    "policy_timeline", "methods_demonstration", "protocol_diagnostics",
    "persistence_attenuation", "breakeven_grid",
)

plt.rcParams.update({
    "font.family": "serif",
    "font.size": 10,
    "axes.spines.top": False,
    "axes.spines.right": False,
    "figure.dpi": 150,
    "savefig.dpi": 300,
    "pdf.fonttype": 42,
    "ps.fonttype": 42,
})


def input_name(path: Path) -> str:
    resolved = path.resolve()
    if resolved.is_relative_to(METRICS.resolve()):
        return "analysis/metrics_v2/" + resolved.relative_to(METRICS.resolve()).as_posix()
    if resolved.is_relative_to(ROOT):
        return resolved.relative_to(ROOT).as_posix()
    raise ValueError(f"figure input is outside the declared results tree: {path}")


def record_input(path: Path) -> str:
    name = input_name(path)
    digest = sha256_file(path)
    READ_INPUTS[name] = {"path": name, "sha256": digest}
    return digest


def load(path: Path) -> dict:
    record_input(path)
    return json.loads(path.read_text(encoding="utf-8"))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def save(figure, name: str) -> None:
    def output_name(path):
        resolved = path.resolve()
        return resolved.relative_to(ROOT).as_posix() if resolved.is_relative_to(ROOT) else path.name

    for extension in ("pdf", "png"):
        output = FIGURES / f"{name}.{extension}"
        metadata = (
            {"CreationDate": None, "ModDate": None}
            if extension == "pdf"
            else {"Software": "prediction-market-research"}
        )
        figure.savefig(output, bbox_inches="tight", metadata=metadata)
        print(output)
    lineage=FIGURES/f"{name}.sources.json"
    lineage.write_text(json.dumps({
        "figure":name,
        "producer":{"path":HERE.relative_to(ROOT).as_posix(),"sha256":sha256_file(HERE)},
        "scope":"Plotted numerical data derive from these immediate artifacts and the supplied function. Axis ticks, layout, and policy annotations are declared in the producer.",
        "inputs":list(READ_INPUTS.values()),
        "outputs":[{"path":output_name(FIGURES/f"{name}.{extension}"),
                    "sha256":sha256_file(FIGURES/f"{name}.{extension}")}
                   for extension in ("pdf","png")],
    },indent=2)+"\n",encoding="utf-8")
    print(lineage)
    plt.close(figure)


def leader_cell(summary: dict, name: str) -> tuple[float, float, float, int]:
    cell = summary["cells"][name]
    lower, upper = cell["leader_clustered"]["ci95"]
    return float(cell["mean_pct"]), float(lower), float(upper), int(cell["n"])


def inclusive_window_days(summary: dict) -> int:
    window = summary["window"]
    seconds = int(window["end_ts"]) - int(window["start_ts"]) + 1
    if seconds <= 0:
        raise ValueError("artifact window must have positive duration")
    return (seconds + 86400 - 1) // 86400


def allowed_source_hashes(expected: str) -> set[str]:
    hashes = {expected}
    sanitization = (
        ROOT
        / "docs"
        / "research"
        / "paper_copy_trading"
        / "release"
        / "REVIEW_SANITIZATION.json"
    )
    if sanitization.is_file():
        report = json.loads(sanitization.read_text(encoding="utf-8"))
        for row in report.get("artifacts", ()):
            if row.get("destination_sha256") == expected and row.get("source_sha256"):
                hashes.add(row["source_sha256"])
    return hashes


def verified_concentration(path: Path) -> dict:
    payload = load(path)
    ledger_path = resolve_audit_source(str(payload["source_ledger"]), path.parent)
    if record_input(ledger_path) not in allowed_source_hashes(str(payload.get("source_sha256"))):
        raise RuntimeError(f"Concentration audit is stale: {path}")
    return payload


def resolve_audit_source(value: str, parent: Path | None = None) -> Path:
    normalized = value.replace("\\", "/")
    marker = "analysis/metrics_v2/"
    if marker in normalized:
        candidate = METRICS / normalized.split(marker, 1)[1]
    else:
        path = Path(normalized)
        candidate = path if path.is_absolute() else (parent or METRICS) / path
    if not candidate.resolve().is_relative_to(METRICS.resolve()):
        raise ValueError(f"source reference escapes the declared metric inputs: {value}")
    if not candidate.is_file():
        raise FileNotFoundError(candidate)
    return candidate


def verified_reviewer_audit() -> dict:
    payload = load(METRICS / "reviewer_revision_audit_20260726.json")
    for path_key, hash_key in (
        ("historical_ledger", "historical_ledger_sha256"),
        ("oos_ledger", "oos_ledger_sha256"),
        ("transfer_audit", "transfer_audit_sha256"),
    ):
        source = resolve_audit_source(payload["sources"][path_key])
        if record_input(source) not in allowed_source_hashes(str(payload["sources"][hash_key])):
            raise RuntimeError(f"Reviewer audit source is stale: {source}")
    return payload


def policy_timeline() -> None:
    figure, axis = plt.subplots(figsize=(9.5, 2.45))
    axis.set_xlim(-0.20, 5.85)
    axis.set_ylim(-0.65, 1.05)
    axis.axis("off")

    axis.annotate(
        "",
        xy=(5.72, 0),
        xytext=(0, 0),
        arrowprops={"arrowstyle": "->", "color": "black", "linewidth": 1.0},
    )
    axis.axvspan(4.85, 5.65, color="#9c2f24", alpha=0.08)

    points = [
        (0.42, "Resolved history", "90-day score window ($< T_d$)", "#666666"),
        (1.48, "$T_d$", "rank daily top 10", "#176b87"),
        (2.40, "$t$", "qualifying leader BUY", "#176b87"),
        (3.25, "$t+\\Delta$", "entry target ($+1\\,\\mathrm{h}$)", "#d8a33f"),
        (4.02, "$t_p$", "first token observation", "#176b87"),
        (4.85, "$t_r$", "common settlement", "#9c2f24"),
    ]
    for x_value, heading, detail, color in points:
        axis.plot(x_value, 0, marker="o", color=color, markersize=6, zorder=3)
        axis.text(
            x_value,
            0.22,
            heading,
            ha="center",
            va="bottom",
            fontsize=9,
            color=color,
        )
        axis.text(
            x_value,
            -0.24,
            detail,
            ha="center",
            va="top",
            fontsize=7.6,
        )

    axis.annotate(
        "",
        xy=(4.80, 0.63),
        xytext=(3.25, 0.63),
        arrowprops={"arrowstyle": "<->", "color": "#176b87", "linewidth": 1.0},
    )
    axis.text(
        4.02,
        0.82,
        "$t+\\Delta \\leq t_p < t_r$",
        ha="center",
        va="center",
        fontsize=9,
    )
    axis.text(
        5.25,
        0.63,
        "invalid price\nregion ($t_p \\geq t_r$)",
        ha="center",
        va="center",
        fontsize=7.5,
        color="#9c2f24",
    )
    figure.tight_layout(pad=0.4)
    save(figure, "fig_policy_timeline")


def empirical_estimates() -> None:
    historical = load(
        METRICS
        / "historical_condition_map_sqlite"
        / "complete_wallets_summary.json"
    )
    oos = load(
        METRICS
        / "oos_condition_map_sqlite_60d"
        / "complete_wallets_summary.json"
    )
    historical_concentration = verified_concentration(
        METRICS
        / "historical_condition_map_sqlite"
        / "concentration_temporal_audit.json"
    )
    oos_concentration = verified_concentration(
        METRICS
        / "oos_condition_map_sqlite_60d"
        / "concentration_temporal_audit.json"
    )
    cells = [
        ("A_oracle_history", "Broad A"),
        ("A_symmetric_mid_0.01_0.99", "[0.01, 0.99]"),
        ("A_symmetric_mid_0.02_0.98", "[0.02, 0.98]"),
        ("A_symmetric_mid_0.03_0.97", "[0.03, 0.97]"),
        ("A_symmetric_mid_0.05_0.95", "[0.05, 0.95]"),
        ("A_symmetric_mid_0.1_0.9", "[0.10, 0.90]"),
    ]
    x = np.arange(len(cells))
    figure, (axis, concentration_axis) = plt.subplots(
        1,
        2,
        figsize=(10.4, 4.7),
        gridspec_kw={"width_ratios": [1.35, 1.0]},
    )
    for offset, label, payload, color, marker in (
        (-0.10, "Historical, 2023-01-01 to 2026-05-02", historical, "#9c2f24", "o"),
        (
            0.10,
            f"Prospective OOS, {inclusive_window_days(oos)} days",
            oos,
            "#176b87",
            "s",
        ),
    ):
        values = [leader_cell(payload, name) for name, _ in cells]
        means = np.array([row[0] for row in values])
        lower = means - np.array([row[1] for row in values])
        upper = np.array([row[2] for row in values]) - means
        axis.errorbar(
            x + offset,
            means,
            yerr=np.vstack([lower, upper]),
            fmt=marker,
            color=color,
            capsize=3,
            linewidth=1.2,
            markersize=5,
            label=label,
        )
    axis.axhline(0, color="black", linewidth=0.8, alpha=0.7)
    axis.set_xticks(x)
    axis.set_xticklabels([label for _, label in cells], rotation=20, ha="right")
    axis.set_ylabel("Mean follower return (%)")
    axis.set_xlabel("Approximate price-history sample")
    axis.set_title("A. Return by period and price support")
    axis.legend(frameon=False, fontsize=8)

    for label, payload, color in (
        ("Historical", historical_concentration, "#9c2f24"),
        (
            f"Prospective ({inclusive_window_days(oos)} days)",
            oos_concentration,
            "#176b87",
        ),
    ):
        shares = sorted(
            (float(row["share"]) for row in payload["leaders"]),
            reverse=True,
        )
        cumulative = np.cumsum(shares)
        ranks = np.arange(1, len(shares) + 1)
        concentration_axis.plot(
            ranks,
            cumulative,
            color=color,
            linewidth=1.6,
            label=label,
        )
        top_two = float(payload["concentration"]["top_2_share"])
        concentration_axis.plot(2, top_two, marker="o", color=color, markersize=4)
        concentration_axis.annotate(
            f"top 2: {100 * top_two:.1f}%",
            xy=(2, top_two),
            xytext=(7, 0),
            textcoords="offset points",
            fontsize=7,
            color=color,
            va="center",
        )
    concentration_axis.axhline(1.0, color="black", linewidth=0.6, alpha=0.5)
    concentration_axis.set_xlim(1, historical_concentration["concentration"]["n_leaders"])
    concentration_axis.set_ylim(0, 1.04)
    concentration_axis.set_xlabel("Leaders ordered by follow count")
    concentration_axis.set_ylabel("Cumulative share of follow events")
    concentration_axis.set_title("B. Leader concentration")
    concentration_axis.legend(frameon=False, fontsize=8, loc="lower right")
    concentration_axis.grid(axis="y", alpha=0.15)
    figure.tight_layout()
    save(figure, "fig_corrected_empirical_estimates")


def methods_demonstration() -> None:
    payload = verified_reviewer_audit()
    floor_payload = load(METRICS / "leader_price_floor_primary_20261119.json")
    boundary = payload["boundary_price_contribution"]
    hist_floor_boundary = (
        floor_payload["arms"]["historical"]["boundary_price_contribution"]["leader_fill_floor"]
    )
    prosp_floor_boundary = (
        floor_payload["arms"]["prospective_days_1_60"]["boundary_price_contribution"]["leader_fill_floor"]
    )
    leaders = payload["prospective_concentration"]["anonymous_leader_panel"]
    floor_leaders = (
        floor_payload["arms"]["prospective_days_1_60"]["prospective_concentration_floor"]
        ["anonymous_leader_panel"]
    )

    figure = plt.figure(figsize=(11.4, 5.4))
    grid = figure.add_gridspec(1, 3, width_ratios=[1.30, 0.95, 1.30], wspace=0.38)
    boundary_axis = figure.add_subplot(grid[0, 0])
    share_axis = figure.add_subplot(grid[0, 1])
    return_axis = figure.add_subplot(grid[0, 2], sharey=share_axis)

    rows = [
        ("Historical\n(floor)", hist_floor_boundary),
        ("Historical\n(archived)", boundary["historical"]),
        ("Prospective\n(floor)", prosp_floor_boundary),
        ("Prospective\n(archived)", boundary["prospective"]),
    ]
    colors = {"boundary": "#9c2f24", "interior": "#176b87"}
    y_values = np.arange(len(rows))
    for index, (_, spec) in enumerate(rows):
        tail = float(spec["below_0_01"]["contribution_to_full_mean_pp"])
        interior = float(spec["inside_0_01_0_99"]["contribution_to_full_mean_pp"])
        boundary_axis.barh(
            index,
            tail,
            color=colors["boundary"],
            height=0.44,
            label="Observed price < \\$0.01" if index == 0 else None,
        )
        boundary_axis.barh(
            index,
            interior,
            left=tail if tail * interior > 0 else 0,
            color=colors["interior"],
            height=0.44,
            label="Observed price \\$0.01-\\$0.99" if index == 0 else None,
        )
        total = float(spec["overall"]["mean_pct"])
        boundary_axis.plot(
            total,
            index,
            marker="D",
            color="black",
            markersize=5.0,
            linestyle="none",
            zorder=4,
            label="Net full-support mean" if index == 0 else None,
        )
        boundary_axis.text(
            total,
            index - 0.30,
            f"Net: {total:+.2f}%",
            va="bottom",
            ha="center" if -12.0 < total < 15.0 else ("left" if total <= -12.0 else "right"),
            fontsize=7.2,
            color="black",
            fontweight="bold",
        )
    boundary_axis.axvline(0, color="black", linewidth=0.8)
    boundary_axis.set_xlim(-19.5, 26.5)
    boundary_axis.set_ylim(-0.65, 3.65)
    boundary_axis.set_yticks(y_values)
    boundary_axis.set_yticklabels([label for label, _ in rows], fontsize=8)
    boundary_axis.invert_yaxis()
    boundary_axis.set_xlabel("Contribution to mean return (pp)")
    boundary_axis.set_title("A. Boundary-price contribution")
    boundary_axis.legend(frameon=False, fontsize=7, loc="upper right")
    boundary_axis.grid(axis="x", alpha=0.15)

    ranks = np.array([int(row["rank"]) for row in leaders])
    shares = np.array([100 * float(row["event_share"]) for row in leaders])
    stub_returns = np.array([float(row["mean_pct"]) for row in leaders])
    floor_returns = np.array([float(row["mean_pct"]) for row in floor_leaders])
    counts = np.array([int(row["n"]) for row in leaders])
    y = np.arange(len(leaders))
    share_axis.barh(y, shares, color="#176b87", height=0.62)
    share_axis.axvline(0, color="black", linewidth=0.7)
    share_axis.set_yticks(y)
    share_axis.set_yticklabels([f"L{rank}" for rank in ranks], fontsize=7)
    share_axis.invert_yaxis()
    share_axis.set_xlabel("Event share (%)")
    share_axis.set_title("B. Prospective leader activity")
    share_axis.grid(axis="x", alpha=0.15)

    sizes = 18.0 + 2.6 * shares
    return_axis.scatter(
        stub_returns,
        y,
        facecolors="none",
        edgecolors="#666666",
        linewidths=1.0,
        s=sizes,
        zorder=3,
        label="Archived price ($m+c$)",
    )
    floor_signs = np.where(floor_returns >= 0, "#176b87", "#9c2f24")
    return_axis.scatter(
        floor_returns,
        y,
        color=floor_signs,
        s=sizes,
        alpha=0.88,
        zorder=4,
        label="Leader-price floor",
    )
    for idx in (0, 1, 9):
        anchor_x = max(stub_returns[idx], floor_returns[idx]) if idx != 9 else min(stub_returns[idx], floor_returns[idx])
        return_axis.annotate(
            f"n={counts[idx]}",
            xy=(anchor_x, y[idx]),
            xytext=(8 if idx != 9 else -6, 0),
            textcoords="offset points",
            ha="left" if idx != 9 else "right",
            va="center",
            fontsize=6.8,
            color="#333333",
        )
    return_axis.axvline(0, color="black", linewidth=0.8)
    return_axis.set_xlabel("Within-leader mean return (%)")
    return_axis.set_title("C. Prospective leader returns")
    return_axis.legend(frameon=False, fontsize=7, loc="lower right")
    return_axis.tick_params(axis="y", left=False, labelleft=False)
    return_axis.grid(axis="x", alpha=0.15)

    figure.suptitle(
        "Simulated outputs depend on fill-price rule, price support, and leader activity",
        fontsize=11,
    )
    figure.subplots_adjust(top=0.84, bottom=0.16, left=0.08, right=0.98)
    save(figure, "fig_methods_demonstration")


def breakeven_grid() -> None:
    grid_path = METRICS / "wi207_breakeven_prevalence_grid.json"
    audit_path = METRICS / "wi207_breakeven_prevalence_grid_audit.json"
    payload = load(grid_path)
    audit_payload = load(audit_path)
    if audit_payload.get("source_sha256") != sha256_file(grid_path):
        raise RuntimeError("WI-207 audit does not match the current grid artifact")
    audits = {
        float(row["prevalence"]): row
        for row in audit_payload["prevalence_audits"]
    }
    rows = sorted(payload["summary"], key=lambda row: float(row["prevalence"]))
    figure, axes = plt.subplots(2, 2, figsize=(9.2, 7.0), sharex=True, sharey=True)
    for index, (axis, row) in enumerate(zip(axes.flat, rows)):
        audit = audits[float(row["prevalence"])]
        cells = row["cells"]
        edges = np.array([float(cell["conditional_edge_pp"]) for cell in cells])
        means = np.array([float(cell["returns"]["mean"]) for cell in cells])
        lower = np.array([float(cell["returns"]["ci95"][0]) for cell in cells])
        upper = np.array([float(cell["returns"]["ci95"][1]) for cell in cells])
        axis.fill_between(edges, lower, upper, color="#176b87", alpha=0.16)
        axis.plot(edges, means, color="#176b87", marker="o", linewidth=1.4)
        axis.axhline(0, color="black", linewidth=0.7)
        paired_interval = audit["paired_seed_bootstrap"]["first_crossing_ci95_pp"]
        if all(value is not None for value in paired_interval):
            axis.axvspan(
                float(paired_interval[0]),
                float(paired_interval[1]),
                color="#d8a33f",
                alpha=0.14,
                label="Paired-seed crossing interval" if index == 0 else None,
            )
        observed = audit["mean_curve_crossings_pp"]
        if observed:
            axis.axvline(
                float(observed[0]),
                color="#176b87",
                linestyle="-.",
                linewidth=1.0,
                label="Observed first crossing" if index == 0 else None,
            )
        selected_benchmark = audit.get("selected_count_share_benchmark_crossing_pp")
        if selected_benchmark is not None:
            axis.axvline(
                float(selected_benchmark),
                color="#9c2f24",
                linestyle="--",
                linewidth=1.0,
                label="Selected-count benchmark" if index == 0 else None,
            )
        random_benchmark = audit.get("random_selection_benchmark_crossing_pp")
        if random_benchmark is not None:
            axis.axvline(
                float(random_benchmark),
                color="#666666",
                linestyle=":",
                linewidth=1.0,
                label="Random-selection benchmark" if index == 0 else None,
            )
        axis.set_title(f"Skilled prevalence: {float(row['prevalence_pct']):.0f}%")
        axis.grid(axis="y", alpha=0.15)
    for axis in axes[-1, :]:
        axis.set_xlabel("Conditional choice edge (pp)")
    for axis in axes[:, 0]:
        axis.set_ylabel("Mean follower return (%)")
    axes[0, 0].legend(frameon=False, fontsize=7)
    figure.suptitle("Synthetic breakeven grid: prevalence and conditional edge")
    figure.tight_layout()
    save(figure, "fig_corrected_breakeven_grid")


def protocol_diagnostics() -> None:
    complete = load(METRICS / "condition_map_matched_pool_contrast_complete_random.json")
    all_wallet = load(METRICS / "condition_map_matched_pool_contrast_all_random.json")
    floor_payload = load(METRICS / "leader_price_floor_primary_20261119.json")
    persistence = load(METRICS / PERSISTENCE_SOURCE)

    figure, (pool_axis, persistence_axis) = plt.subplots(1, 2, figsize=(10.6, 4.5))
    x = np.arange(3)

    def stub_series(payload: dict) -> tuple[np.ndarray, tuple]:
        raw = payload["raw_unclamped"]
        exact = payload["exact_market_side"]["paired_difference_leader_minus_random_pp"]
        vals = np.array([
            float(raw["difference_leader_minus_random_pp"]),
            float(exact["mean"]),
            float(payload["month_price_standardized"]["standardized_difference_leader_minus_random_pp"]),
        ])
        cis = (
            raw["independent_wallet_cluster_bootstrap"]["percentile_ci95_pp"],
            exact["ci95"],
        )
        return vals, cis

    def floor_series(pool_key: str) -> tuple[np.ndarray, tuple]:
        entry = floor_payload["matched_pool_contrast"][pool_key]["leader_fill_floor"]
        vals = np.array([
            float(entry["raw_difference_pp"]),
            float(entry["exact_market_side_difference_pp"]),
            float(entry["standardized_difference_pp"]),
        ])
        cis = (
            entry["wallet_cluster_bootstrap"]["percentile_ci95_pp"],
            entry["exact_market_side_ci95_pp"],
        )
        return vals, cis

    series = (
        (-0.18, "Complete (floor)", *floor_series("complete_wallets"), "#176b87", "o", True),
        (-0.06, "Complete (archived)", *stub_series(complete), "#176b87", "o", False),
        (0.06, "All wallets (floor)", *floor_series("all_wallets"), "#9c2f24", "s", True),
        (0.18, "All wallets (archived)", *stub_series(all_wallet), "#9c2f24", "s", False),
    )
    for offset, label, values, intervals, color, marker, filled in series:
        pool_axis.plot(
            x + offset,
            values,
            color=color,
            marker=marker,
            markerfacecolor=color if filled else "white",
            markeredgecolor=color,
            markeredgewidth=1.1,
            linestyle="none",
            markersize=5.2,
            label=label,
            zorder=4 if filled else 3,
        )
        for index, interval in enumerate(intervals):
            pool_axis.errorbar(
                x[index] + offset,
                values[index],
                yerr=np.array([[
                    values[index] - float(interval[0])
                ], [
                    float(interval[1]) - values[index]
                ]]),
                fmt="none",
                ecolor=color,
                alpha=0.95 if filled else 0.55,
                capsize=2.6,
                linewidth=1.0,
            )
    pool_axis.axhline(0, color="black", linewidth=0.8)
    pool_axis.set_ylim(-38, 41)
    pool_axis.set_xticks(x)
    pool_axis.set_xticklabels([
        "Raw\n(95% CI)",
        "Exact match\n(95% CI)",
        "Month-price\nstandardized (point)",
    ])
    pool_axis.set_ylabel("Leader minus random return (pp)")
    pool_axis.set_title("A. Random-pool contrast is frame-sensitive")
    pool_axis.legend(frameon=False, fontsize=7.2, ncol=2, loc="upper right")
    pool_axis.grid(axis="y", alpha=0.15)

    leaderboard = next(
        pool for pool in persistence["pools"] if pool["pool"] == "leaderboard"
    )
    metric_order = ["raw", "midrange", "price_time_residual"]
    estimates = [
        leaderboard["metrics"][metric]["split_half_spearman"]
        for metric in metric_order
    ]
    means = np.array([float(row["rho"]) for row in estimates])
    lower = means - np.array([float(row["bootstrap_ci95"][0]) for row in estimates])
    upper = np.array([float(row["bootstrap_ci95"][1]) for row in estimates]) - means
    persistence_axis.errorbar(
        x,
        means,
        yerr=np.vstack([lower, upper]),
        fmt="o",
        color="#176b87",
        capsize=3,
        linewidth=1.2,
        markersize=5.5,
    )
    persistence_axis.axhline(0, color="black", linewidth=0.8)
    persistence_axis.set_xticks(x)
    persistence_axis.set_xticklabels(["Raw Brier", "Midrange", "Month-price\nresidual"])
    persistence_axis.set_ylabel("Split-half Spearman rho")
    persistence_axis.set_title("B. Rank persistence attenuates")
    persistence_axis.grid(axis="y", alpha=0.15)
    figure.suptitle("Support adjustment changes adjacent-sample diagnostics", fontsize=11)
    figure.tight_layout()
    save(figure, "fig_protocol_diagnostics")


def persistence_attenuation() -> None:
    payload = load(METRICS / PERSISTENCE_SOURCE)
    metric_order = ["raw", "midrange", "price_time_residual"]
    metric_labels = ["Raw Brier", "Midrange", "Month-price residual"]
    x = np.arange(len(metric_order))
    figure, axis = plt.subplots(figsize=(7.4, 4.5))
    styles = {
        "leaderboard": (-0.09, "Leaderboard", "#176b87", "o"),
        "random": (0.09, "Random", "#9c2f24", "s"),
    }
    for pool in payload["pools"]:
        offset, label, color, marker = styles[pool["pool"]]
        estimates = [
            pool["metrics"][metric]["split_half_spearman"]
            for metric in metric_order
        ]
        means = np.array([float(row["rho"]) for row in estimates])
        lower = means - np.array([float(row["bootstrap_ci95"][0]) for row in estimates])
        upper = np.array([float(row["bootstrap_ci95"][1]) for row in estimates]) - means
        axis.errorbar(
            x + offset,
            means,
            yerr=np.vstack([lower, upper]),
            fmt=marker,
            color=color,
            capsize=3,
            linewidth=1.2,
            markersize=5,
            label=label,
        )
        for index, row in enumerate(estimates):
            axis.text(
                x[index] + offset,
                means[index] + upper[index] + 0.035,
                f"n={int(row['n'])}",
                ha="center",
                va="bottom",
                fontsize=7,
                color=color,
            )
    axis.axhline(0, color="black", linewidth=0.7)
    axis.set_xticks(x)
    axis.set_xticklabels(metric_labels)
    axis.set_ylabel("Split-half Spearman rho")
    axis.set_title("Persistence attenuates after price/style adjustment")
    axis.legend(frameon=False, fontsize=8)
    figure.tight_layout()
    save(figure, "fig_corrected_persistence")


if __name__ == "__main__":
    functions = {
        "policy_timeline": policy_timeline,
        "empirical_estimates": empirical_estimates,
        "methods_demonstration": methods_demonstration,
        "breakeven_grid": breakeven_grid,
        "protocol_diagnostics": protocol_diagnostics,
        "persistence_attenuation": persistence_attenuation,
    }
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", choices=functions)
    parser.add_argument("--metrics-dir", type=Path, default=METRICS)
    parser.add_argument("--out-dir", type=Path, default=FIGURES)
    arguments = parser.parse_args()
    METRICS = arguments.metrics_dir.resolve()
    FIGURES = arguments.out_dir.resolve()
    if not METRICS.is_dir():
        parser.error(f"metric input directory does not exist: {METRICS}")
    FIGURES.mkdir(parents=True, exist_ok=True)
    print(f"Writing paper figures to {FIGURES}")
    selected = [arguments.only] if arguments.only else DEFAULT_FIGURES
    for name in selected:
        READ_INPUTS.clear()
        functions[name]()
