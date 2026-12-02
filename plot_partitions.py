#!/usr/bin/env python3
"""Plot candidate proxy costs and PPA metrics from one results directory."""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import sys


@dataclass(frozen=True)
class Metric:
    column: str
    label: str
    unit: str
    tick_format: str | None = "%.2f"
    cmap: str = "coolwarm_r"


METRICS = {
    "cost": Metric("cost", "PPA Cost", "", "%.3f", "coolwarm"),
    "wns": Metric("wns", "WNS", "ns"),
    "tns": Metric("tns", "TNS", "ns"),
    "rwl": Metric("after_routing_wirelength", "rWL", "µm", None, "coolwarm"),
    "power": Metric("power", "Power", "W", "%.3f", "coolwarm"),
}
MERGE_METRICS = ("wns", "tns", "rwl", "power")
DEFAULT_MAX_COST = 4.3
PLOT_STYLE = {
    "font.size": 13, "axes.labelsize": 17, "axes.labelweight": "bold",
    "pdf.fonttype": 42, "svg.fonttype": "none",
}


@dataclass(frozen=True)
class Solution:
    idx: int
    cut_size: float
    area_imbalance: float
    value: float | None
    cost: float | None


@dataclass(frozen=True)
class Baseline:
    cut_size: float
    area_imbalance: float
    value: float


# Preserve the original baseline type name for existing callers.
BalancedMinCut = Baseline


def finite_number(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"{label}: expected a finite number, got {value!r}")
    try:
        number = float(value)
    except (ValueError, OverflowError) as error:
        raise ValueError(f"{label}: expected a finite number, got {value!r}") from error
    if not math.isfinite(number):
        raise ValueError(f"{label}: expected a finite number, got {value!r}")
    return number


def optional_number(value: str | None, label: str) -> float | None:
    if value is None or value.strip().upper() in ("", "N/A"):
        return None
    return finite_number(value, label)


def read_metrics(csv_path: Path, metric: str = "cost") -> dict[int, tuple[float | None, float | None]]:
    spec = METRICS[metric]
    metrics = {}
    with csv_path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not {"idx", spec.column}.issubset(reader.fieldnames or []):
            raise ValueError(f"{csv_path}: expected idx and {spec.column} columns")
        for row in reader:
            label = f"{csv_path}:{reader.line_num}"
            match = re.fullmatch(r"s?(\d+)", (row.get("idx") or "").strip())
            if not match:
                raise ValueError(f"{label}: invalid partition index {row.get('idx')!r}")
            idx = int(match.group(1))
            if idx in metrics:
                raise ValueError(f"{label}: duplicate partition index {idx}")
            metrics[idx] = (
                optional_number(row.get(spec.column), f"{label} {spec.label}"),
                optional_number(row.get("cost"), f"{label} PPA cost"),
            )
    return metrics


def load_solutions(candidates_path: Path, csv_path: Path, metric: str = "cost") -> list[Solution]:
    payload = json.loads(candidates_path.read_text(encoding="utf-8-sig"))
    archive = payload.get("pareto_archive") if isinstance(payload, dict) else None
    records = archive.get("solutions") if isinstance(archive, dict) else None
    if not isinstance(records, dict) or not records:
        raise ValueError(f"{candidates_path}: expected a nonempty pareto_archive.solutions object")
    metrics = read_metrics(csv_path, metric)
    solutions = []
    # The exporter assigns sNNNN/source_index by JSON insertion order, not by key.
    for idx, (key, record) in enumerate(records.items()):
        label = f"{candidates_path}: candidate {key!r} (idx={idx})"
        geometry = record.get("cost") if isinstance(record, dict) else None
        if not isinstance(geometry, list) or len(geometry) != 2:
            raise ValueError(f"{label}: expected cost=[cut_size, area_imbalance]")
        cut_size = finite_number(geometry[0], f"{label} cut size")
        area_imbalance = finite_number(geometry[1], f"{label} area imbalance")
        if cut_size < 0 or area_imbalance < 0:
            raise ValueError(f"{label}: cut size and area imbalance must be nonnegative")
        # JSON cost is partition geometry; CSV cost is the normalized PPA score.
        value, cost = metrics.get(idx, (None, None))
        solutions.append(Solution(idx, cut_size, area_imbalance, value, cost))
    return solutions


def top_solutions(solutions: list[Solution], count: int = 5) -> list[Solution]:
    """Rank by selected metric closest to zero, breaking ties by partition index."""
    eligible = [solution for solution in solutions if solution.value is not None]
    return sorted(eligible, key=lambda solution: (abs(solution.value), solution.idx))[:count]


def pareto_front(solutions: list[Solution]) -> list[Solution]:
    """Minimize cut size and area imbalance, independently of PPA measurements."""
    front = []
    best_imbalance = math.inf
    for solution in sorted(solutions, key=lambda point: (point.cut_size, point.area_imbalance, point.idx)):
        if solution.area_imbalance < best_imbalance:
            front.append(solution)
            best_imbalance = solution.area_imbalance
        elif front and solution.area_imbalance == best_imbalance and solution.cut_size == front[-1].cut_size:
            # Equal proxy pairs do not strictly dominate one another.
            front.append(solution)
    return front


def within_max_cost(value: float, metric: str, max_cost: float | None) -> bool:
    """Apply timing limits to magnitudes and other limits to raw values."""
    if max_cost is None:
        return True
    if metric in ("wns", "tns"):
        return abs(value) <= abs(max_cost)
    return value <= max_cost


def plottable_solutions(solutions: list[Solution]) -> list[Solution]:
    """Keep every measured solution; color limits do not remove candidates."""
    return [solution for solution in solutions if solution.value is not None]


def parse_baseline(
    values: list[float] | tuple[float, float, float] | None, label: str,
) -> Baseline | None:
    """Read an external baseline as [cut_size, area_imbalance, metric_value]."""
    if values is None:
        return None
    if not isinstance(values, (list, tuple)) or len(values) != 3:
        raise ValueError(f"{label}: expected [cut_size, area_imbalance, metric_value]")
    cut_size = finite_number(values[0], f"{label} cut size")
    area_imbalance = finite_number(values[1], f"{label} area imbalance")
    value = finite_number(values[2], f"{label} metric value")
    if cut_size < 0 or area_imbalance < 0:
        raise ValueError(f"{label}: cut size and area imbalance must be nonnegative")
    return Baseline(cut_size, area_imbalance, value)


def parse_balanced_min_cut(values: list[float] | tuple[float, float, float] | None) -> Baseline | None:
    return parse_baseline(values, "balanced min-cut")


def parse_balanced_max_cut(values: list[float] | tuple[float, float, float] | None) -> Baseline | None:
    return parse_baseline(values, "balanced max-cut")


def parse_gnn_cut(values: list[float] | tuple[float, float, float] | None) -> Baseline | None:
    return parse_baseline(values, "GNN-cut")


def merge_baseline_inputs(values: list[float]) -> dict[str, list[float]]:
    """Map shared geometry and rWL/TNS/WNS/Power values to individual panels."""
    cut_size, area_imbalance, rwl, tns, wns, power = values
    return {
        metric: [cut_size, area_imbalance, value]
        for metric, value in (("wns", wns), ("tns", tns), ("rwl", rwl), ("power", power))
    }


def make_plot(
    solutions: list[Solution], top_n: int = 5, metric: str = "cost", *,
    ax=None, show_colorbar: bool = True, show_axis_titles: bool = True,
    max_cost: float | None = None,
    balanced_min_cut: list[float] | tuple[float, float, float] | None = None,
    balanced_max_cut: list[float] | tuple[float, float, float] | None = None,
    gnn_cut: list[float] | tuple[float, float, float] | None = None,
    pareto: bool = False,
):
    # Agg works on compute nodes and over SSH without a graphical display.
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.patheffects as path_effects
    from matplotlib.colors import Normalize
    from matplotlib.lines import Line2D
    from matplotlib.ticker import FormatStrFormatter, MaxNLocator, ScalarFormatter

    spec = METRICS[metric]
    if max_cost is None and metric == "cost":
        max_cost = DEFAULT_MAX_COST
    measured = plottable_solutions(solutions)
    front = pareto_front(solutions) if pareto else []
    front_indices = {solution.idx for solution in front}
    baselines = [
        (point, marker, label, size, legend_size)
        for point, marker, label, size, legend_size in (
            (parse_balanced_min_cut(balanced_min_cut), "*", "Balanced Min-Cut", 380, 15),
            (parse_balanced_max_cut(balanced_max_cut), "D", "Balanced Max-Cut", 180, 11),
            (parse_gnn_cut(gnn_cut), "s", "GNN-cut", 180, 11),
        )
        if point is not None
    ]
    values = [solution.value for solution in measured]
    values.extend(point.value for point, *_ in baselines)
    if not values:
        raise ValueError(f"no finite {spec.label} values matched the solution indices")
    ranked = top_solutions(measured, top_n)
    # Capped timing colors use magnitudes so either sign saturates toward red.
    magnitude_colors = max_cost is not None and metric in ("wns", "tns")
    color_values = [abs(value) for value in values] if magnitude_colors else values
    cmap = plt.get_cmap("coolwarm" if magnitude_colors else spec.cmap).copy()
    cmap.set_over("red")
    if max_cost is None:
        norm = Normalize(vmin=min(color_values), vmax=max(color_values))
    else:
        # Outliers keep their true values and use the colormap's overflow color.
        upper = abs(max_cost)
        norm = Normalize(vmin=min(min(color_values), upper), vmax=upper)
    if norm.vmin == norm.vmax:
        # Keep a supplied upper limit fixed even when every value exceeds it.
        padding = abs(norm.vmin) * 0.1 or 0.1
        norm = Normalize(vmin=norm.vmin - padding,
                         vmax=norm.vmax + padding if max_cost is None else norm.vmax)

    with plt.rc_context(PLOT_STYLE):
        if ax is None:
            fig, ax = plt.subplots(figsize=(10.5, 6.8), constrained_layout=True)
        else:
            fig = ax.figure
        ax.set_axisbelow(True)
        ax.grid(color="0.90", linewidth=0.8)
        dot_positions = [index for index, solution in enumerate(measured) if solution.idx not in front_indices]
        scatter = ax.scatter(
            [measured[index].cut_size for index in dot_positions],
            [measured[index].area_imbalance for index in dot_positions],
            c=[color_values[index] for index in dot_positions], cmap=cmap, norm=norm,
            s=88, edgecolors="0.25", linewidths=0.8, alpha=0.95, zorder=3,
        )
        if front:
            ax.plot(
                [solution.cut_size for solution in front],
                [solution.area_imbalance for solution in front],
                linestyle=":", color="0.3", linewidth=1.6, zorder=2,
            )
            front_positions = [index for index, solution in enumerate(measured) if solution.idx in front_indices]
            ax.scatter(
                [measured[index].cut_size for index in front_positions],
                [measured[index].area_imbalance for index in front_positions],
                c=[color_values[index] for index in front_positions], cmap=cmap, norm=norm,
                marker="^", s=125, edgecolors="0.25", linewidths=0.8, alpha=0.95, zorder=3,
            )
            missing_front = [solution for solution in front if solution.value is None]
            if missing_front:
                ax.scatter(
                    [solution.cut_size for solution in missing_front],
                    [solution.area_imbalance for solution in missing_front],
                    marker="^", s=125, facecolors="0.7", edgecolors="0.25",
                    linewidths=0.8, alpha=0.95, zorder=3,
                )
        if show_colorbar:
            extend = "max" if any(value > norm.vmax for value in color_values) else "neither"
            colorbar = fig.colorbar(scatter, ax=ax, pad=0.035, fraction=0.05, extend=extend)
            colorbar_label = f"|{spec.label}|" if magnitude_colors else spec.label
            colorbar_label += f" ({spec.unit})" if spec.unit else ""
            colorbar.set_label(colorbar_label, fontsize=16, fontweight="bold")
            if spec.tick_format is not None:
                colorbar.formatter = FormatStrFormatter(spec.tick_format)
            else:
                formatter = ScalarFormatter(useMathText=True)
                formatter.set_powerlimits((0, 0))
                colorbar.formatter = formatter
            colorbar.update_ticks()

        legend_handles = []
        for index, (point, marker, label, size, legend_size) in enumerate(baselines):
            ax.scatter(
                [point.cut_size], [point.area_imbalance],
                c=[color_values[len(measured) + index]], cmap=cmap, norm=norm, marker=marker,
                s=size, edgecolors="black", linewidths=1.2, alpha=0.95, zorder=5,
            )
            legend_handles.append(Line2D(
                [], [], linestyle="none", marker=marker, markersize=legend_size,
                markerfacecolor="0.7", markeredgecolor="black",
                label=label,
            ))
        if front:
            legend_handles.append(Line2D(
                [], [], linestyle=":", color="0.3", marker="^", markersize=10,
                markerfacecolor="0.7", markeredgecolor="0.25", label="Proxy Pareto Front",
            ))
        if ranked:
            rank_groups = (
                ("o", [solution for solution in ranked if solution.idx not in front_indices]),
                ("^", [solution for solution in ranked if solution.idx in front_indices]),
            )
            for marker, group in rank_groups:
                if group:
                    ax.scatter(
                        [solution.cut_size for solution in group],
                        [solution.area_imbalance for solution in group],
                        marker=marker, s=175 if marker == "^" else 148,
                        facecolors="none", edgecolors="black", linewidths=1.6, zorder=4,
                    )
            legend_handles.append(Line2D(
                [], [], linestyle="none", marker="o", markersize=10,
                markerfacecolor="none", markeredgecolor="black", markeredgewidth=1.6,
                label=f"Top {len(ranked)} by {spec.label}",
            ))
        if legend_handles:
            ax.legend(handles=legend_handles, loc="upper right", fontsize=14,
                      markerscale=1.15, framealpha=0.95, edgecolor="0.85")
        ax.set_xlabel("Cut Size" if show_axis_titles else "")
        ax.set_ylabel("Area Imbalance" if show_axis_titles else "")
        ax.xaxis.set_major_locator(MaxNLocator(nbins=7, integer=True))
        ax.ticklabel_format(axis="y", style="sci", scilimits=(0, 0), useMathText=True)
        ax.margins(x=0.06, y=0.10)
        ax.set_ylim(bottom=0)

        # Place only rank labels, keeping their rendered boxes from overlapping.
        fig.canvas.draw()
        renderer = fig.canvas.get_renderer()
        label_boxes = []
        offsets = ((0, 14), (16, 14), (-16, 14), (0, -22),
                   (22, 0), (-22, 0), (26, 28), (-26, 28), (0, 36))
        for rank, solution in enumerate(ranked, 1):
            annotation = ax.annotate(
                str(rank), (solution.cut_size, solution.area_imbalance),
                xytext=offsets[0], textcoords="offset points", ha="center", va="center",
                fontsize=14, fontweight="bold", color="black", zorder=5,
                path_effects=[path_effects.withStroke(linewidth=3, foreground="white")],
            )
            for offset in offsets:
                annotation.set_position(offset)
                box = annotation.get_window_extent(renderer).expanded(1.4, 1.3)
                if not any(box.overlaps(other) for other in label_boxes):
                    break
            label_boxes.append(box)
    return fig


def make_merged_plot(
    solutions_by_metric: dict[str, list[Solution]], top_n: int = 5, *,
    balanced_min_cut_by_metric: dict[str, list[float]] | None = None,
    balanced_max_cut_by_metric: dict[str, list[float]] | None = None,
    gnn_cut_by_metric: dict[str, list[float]] | None = None,
    max_cost_by_metric: dict[str, float | None] | None = None,
    pareto: bool = False,
):
    """Draw WNS/TNS above rWL/Power, with shared outer titles and no colorbars."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    with plt.rc_context(PLOT_STYLE):
        fig, axes = plt.subplots(
            2, 2, figsize=(14, 9.5), sharex=True, sharey=True, layout="none",
            gridspec_kw={"wspace": 0, "hspace": 0},
        )
        fig.subplots_adjust(left=0.075, right=0.99, bottom=0.085, top=0.97,
                            wspace=0, hspace=0)
        fig.supxlabel("Cut Size", y=0.015, fontsize=20, fontweight="bold")
        fig.supylabel("Area Imbalance", x=0.012, fontsize=20, fontweight="bold")
        try:
            for ax, metric in zip(axes.flat, MERGE_METRICS):
                make_plot(
                    solutions_by_metric[metric], top_n, metric, ax=ax,
                    show_colorbar=False, show_axis_titles=False,
                    balanced_min_cut=(balanced_min_cut_by_metric or {}).get(metric),
                    balanced_max_cut=(balanced_max_cut_by_metric or {}).get(metric),
                    gnn_cut=(gnn_cut_by_metric or {}).get(metric),
                    max_cost=(max_cost_by_metric or {}).get(metric),
                    pareto=pareto,
                )
                ax.label_outer()
                # One shared scientific multiplier avoids text along the panel seam.
                ax.yaxis.get_offset_text().set_visible(ax is axes[0, 0])
        except Exception:
            plt.close(fig)
            raise
    return fig


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Plot partition cut size vs. area imbalance, or merge all four PPA plots into a 2x2 figure.",
        epilog="Numbers rank the selected metric closest to zero (1 = best); lower cost is better. Missing values are excluded from rankings. Requires matplotlib.",
    )
    parser.add_argument("input_dir", type=Path,
                        help="Directory containing candidates.json and partition_ppa.csv")
    parser.add_argument("--metric", type=str.lower, choices=(*METRICS, "merge"), default="cost",
                        help="Metric for colors and ranks, or merge for a 2x2 figure (default: cost)")
    parser.add_argument("-o", "--output", type=Path,
                        help="PNG, PDF, or SVG output (default: beside CSV, partition_METRIC.png)")
    parser.add_argument("--top-n", type=int, default=5, help="Number of ranks to label (default: 5)")
    parser.add_argument("--pareto", action="store_true",
                        help="Mark the proxy Pareto front with triangles and a dotted line, "
                             "minimizing cut size and area imbalance; excludes supplied baselines.")
    parser.add_argument(
        "--max-cost", type=float, nargs="+", metavar="LIMIT",
        help="Cap the color scale; values above the limit stay visible in saturated red. "
             "Supply one limit for a single plot, or four in rWL, TNS, WNS, Power order for merge. "
             "WNS/TNS use absolute magnitudes. "
             f"Default: {DEFAULT_MAX_COST:g} for cost; no limit for other metrics.",
    )
    baseline_options = parser.add_mutually_exclusive_group()
    baseline_options.add_argument(
        "--mincut", "--min-cut", type=float, nargs="+", action="append", metavar="VALUE",
        help="External Balanced Min-Cut star; can be combined with --maxcut and --gnncut. "
             "Single plot: CUT_SIZE AREA_IMBALANCE VALUE. "
             "Merge: CUT_SIZE AREA_IMBALANCE RWL TNS WNS POWER, "
             "or repeat four triples in WNS, TNS, rWL, Power order.",
    )
    baseline_options.add_argument(
        "--baseline", type=float, nargs=6,
        metavar=("CUT_SIZE", "AREA_IMBALANCE", "RWL", "TNS", "WNS", "POWER"),
        help="Legacy merge-mode min-cut baseline; same six values as --mincut.",
    )
    baseline_options.add_argument(
        "--balanced-min-cut", type=float, nargs=3, action="append",
        metavar=("CUT_SIZE", "AREA_IMBALANCE", "VALUE"),
        help="External baseline star as three numbers; omit to hide it. "
             "For merge, repeat four times in WNS, TNS, rWL, Power order.",
    )
    parser.add_argument(
        "--maxcut", "--max-cut", "--balanced-max-cut", dest="balanced_max_cut",
        type=float, nargs="+", action="append", metavar="VALUE",
        help="External Balanced Max-Cut diamond; can be combined with the min-cut baseline. "
             "Single plot: CUT_SIZE AREA_IMBALANCE VALUE. "
             "Merge: CUT_SIZE AREA_IMBALANCE RWL TNS WNS POWER, "
             "or repeat four triples in WNS, TNS, rWL, Power order.",
    )
    parser.add_argument(
        "--gnncut", "--gnn-cut", dest="gnn_cut",
        type=float, nargs="+", action="append", metavar="VALUE",
        help="External GNN-cut square; can be combined with the min-cut and max-cut baselines. "
             "Single plot: CUT_SIZE AREA_IMBALANCE VALUE. "
             "Merge: CUT_SIZE AREA_IMBALANCE RWL TNS WNS POWER, "
             "or repeat four triples in WNS, TNS, rWL, Power order.",
    )
    args = parser.parse_args(argv)
    input_dir = args.input_dir.expanduser().resolve()
    candidates_path = input_dir / "candidates.json"
    csv_path = input_dir / "partition_ppa.csv"
    output = args.output.expanduser() if args.output else csv_path.with_name(f"partition_{args.metric}.png")
    if not input_dir.is_dir():
        parser.error(f"input directory does not exist: {input_dir}")
    if not candidates_path.is_file():
        parser.error(f"candidates JSON does not exist: {candidates_path}")
    if not csv_path.is_file():
        parser.error(f"PPA CSV does not exist: {csv_path}")
    if output.suffix.lower() not in (".png", ".pdf", ".svg"):
        parser.error("output filename must end in .png, .pdf, or .svg")
    if args.top_n < 0:
        parser.error("--top-n must be nonnegative")
    if args.baseline is not None and args.metric != "merge":
        parser.error("--baseline requires --metric merge")
    metrics = MERGE_METRICS if args.metric == "merge" else (args.metric,)
    max_cost_by_metric: dict[str, float | None] = {metric: None for metric in metrics}
    if args.metric == "cost":
        max_cost_by_metric["cost"] = DEFAULT_MAX_COST
    if args.max_cost is not None:
        if len(args.max_cost) != len(metrics):
            requirement = "four values in rWL, TNS, WNS, Power order" if args.metric == "merge" else "one value"
            parser.error(f"--max-cost requires {requirement}")
        limit_metrics = ("rwl", "tns", "wns", "power") if args.metric == "merge" else metrics
        for metric, limit in zip(limit_metrics, args.max_cost):
            if not math.isfinite(limit) or (metric not in ("wns", "tns") and limit <= 0):
                parser.error("--max-cost limits must be finite; cost, rWL, and power limits must be positive")
            max_cost_by_metric[metric] = limit
    if args.balanced_min_cut and len(args.balanced_min_cut) != len(metrics):
        requirement = "four times in WNS, TNS, rWL, Power order" if args.metric == "merge" else "once"
        parser.error(f"--balanced-min-cut must be supplied {requirement}")
    external_inputs = {}
    for option, inputs in (("--mincut", args.mincut), ("--maxcut", args.balanced_max_cut),
                           ("--gnncut", args.gnn_cut)):
        external_inputs[option] = {}
        if inputs:
            if args.metric == "merge" and len(inputs) == 1 and len(inputs[0]) == 6:
                external_inputs[option] = merge_baseline_inputs(inputs[0])
            else:
                if len(inputs) != len(metrics) or any(len(values) != 3 for values in inputs):
                    requirement = (
                        "six values (CUT_SIZE AREA_IMBALANCE RWL TNS WNS POWER) or four triples in WNS, TNS, rWL, Power order"
                        if args.metric == "merge" else "one triple (CUT_SIZE AREA_IMBALANCE VALUE)"
                    )
                    parser.error(f"{option} requires {requirement}")
                external_inputs[option] = dict(zip(metrics, inputs))
    balanced_inputs = external_inputs["--mincut"]
    if args.balanced_min_cut:
        balanced_inputs = dict(zip(metrics, args.balanced_min_cut))
    if args.baseline is not None:
        balanced_inputs = merge_baseline_inputs(args.baseline)
    max_cut_inputs = external_inputs["--maxcut"]
    gnn_cut_inputs = external_inputs["--gnncut"]
    try:
        balanced_points = {
            metric: parse_balanced_min_cut(values) for metric, values in balanced_inputs.items()
        }
        max_cut_points = {
            metric: parse_balanced_max_cut(values) for metric, values in max_cut_inputs.items()
        }
        gnn_cut_points = {
            metric: parse_gnn_cut(values) for metric, values in gnn_cut_inputs.items()
        }
        solutions_by_metric = {
            metric: load_solutions(candidates_path, csv_path, metric) for metric in metrics
        }
        if args.metric == "merge":
            fig = make_merged_plot(solutions_by_metric, args.top_n,
                                   balanced_min_cut_by_metric=balanced_inputs,
                                   balanced_max_cut_by_metric=max_cut_inputs,
                                   gnn_cut_by_metric=gnn_cut_inputs,
                                   max_cost_by_metric=max_cost_by_metric,
                                   pareto=args.pareto)
        else:
            fig = make_plot(solutions_by_metric[args.metric], args.top_n, args.metric,
                            max_cost=max_cost_by_metric[args.metric],
                            balanced_min_cut=balanced_inputs.get(args.metric),
                            balanced_max_cut=max_cut_inputs.get(args.metric),
                            gnn_cut=gnn_cut_inputs.get(args.metric),
                            pareto=args.pareto)
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
            fig.savefig(output, dpi=300)
        finally:
            import matplotlib.pyplot as plt
            plt.close(fig)
    except ModuleNotFoundError as error:
        parser.error(f"missing dependency {error.name}; install matplotlib with: python3 -m pip install matplotlib")
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if args.metric == "merge":
        print(f"Saved {output.resolve()} (2x2: WNS, TNS, rWL, Power)")
    for metric, solutions in solutions_by_metric.items():
        spec = METRICS[metric]
        max_cost = max_cost_by_metric[metric]
        measured = plottable_solutions(solutions)
        missing = sum(solution.value is None for solution in solutions)
        gray_front = sum(solution.value is None for solution in pareto_front(solutions)) if args.pareto else 0
        saturated = sum(not within_max_cost(solution.value, metric, max_cost) for solution in measured)
        omissions = f"{missing - gray_front} without {spec.label} omitted"
        if gray_front:
            omissions += f", {gray_front} Pareto points without {spec.label} shown in gray"
        limit_name = "cost" if metric == "cost" else spec.label
        if metric in ("wns", "tns"):
            limit_name += " magnitude"
        if saturated and max_cost is not None:
            omissions += f", {saturated} above {limit_name} {abs(max_cost):g} shown in red"
        prefix = spec.label if args.metric == "merge" else f"Saved {output.resolve()}"
        print(f"{prefix} ({len(measured) + gray_front} plotted, {omissions})")
        for label, points in (("Balanced Min-Cut", balanced_points), ("Balanced Max-Cut", max_cut_points),
                              ("GNN-cut", gnn_cut_points)):
            point = points.get(metric)
            if point is not None:
                visibility = ""
                if max_cost is not None and not within_max_cost(point.value, metric, max_cost):
                    visibility = f" (shown in red: {limit_name} above {abs(max_cost):g})"
                unit = f" {spec.unit}" if spec.unit else ""
                print(f"{label}: cut_size={point.cut_size:g}, "
                      f"area_imbalance={point.area_imbalance:.2f}, "
                      f"{spec.label}={point.value:g}{unit}{visibility}")
        for rank, solution in enumerate(top_solutions(measured, args.top_n), 1):
            unit = f" {spec.unit}" if spec.unit else ""
            print(f"Rank {rank}: idx={solution.idx}, {spec.label}={solution.value:g}{unit}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
