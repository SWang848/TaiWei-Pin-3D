#!/usr/bin/env python3
"""Plot PPA cost against evaluation count for Random and partitioning methods.

Each named method takes EVALUATIONS COST. Repeat --random with
MIN MAX MEDIAN EVALUATIONS to add more min/max error bars.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import math
from pathlib import Path
import sys


# Label, color, and marker; order also determines the legend order.
METHODS = {
    "dopp": ("DOPP", "#f58518", "s"),
    "exhaustive": ("Exhaustive", "#e45756", "D"),
    "min-cut": ("Min-cut", "#54a24b", "^"),
    "max-cut": ("Max-cut", "#b279a2", "v"),
    "gnn-cut": ("GNN-cut", "#72b7b2", "P"),
}


@dataclass(frozen=True)
class Point:
    evaluations: int
    cost: float


@dataclass(frozen=True)
class RandomSummary:
    minimum: float
    maximum: float
    median: float
    evaluations: int


def finite_number(value: str) -> float:
    try:
        number = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"expected a number, got {value!r}") from error
    if not math.isfinite(number):
        raise argparse.ArgumentTypeError("values must be finite")
    return number


def evaluation_count(value: float, option: str) -> int:
    if value < 1 or not value.is_integer():
        raise ValueError(f"{option}: evaluations must be an integer of at least 1")
    return int(value)


def make_plot(
    points: dict[str, Point], random_samples: list[RandomSummary],
    title: str | None = None,
):
    import matplotlib
    matplotlib.use("Agg")  # Supports compute nodes and SSH without a display.
    import matplotlib.pyplot as plt
    from matplotlib.ticker import MaxNLocator

    style = {
        "font.size": 12,
        "axes.labelsize": 14,
        "axes.labelweight": "bold",
        "legend.fontsize": 11,
        "pdf.fonttype": 42,
        "svg.fonttype": "none",
    }
    with plt.rc_context(style):
        fig, ax = plt.subplots(figsize=(7.2, 4.7), constrained_layout=True)
        ax.set_axisbelow(True)
        ax.grid(color="0.9", linewidth=0.8, alpha=0.7)
        for spine in ax.spines.values():
            spine.set_color("0.4")

        if random_samples:
            samples = sorted(random_samples, key=lambda sample: sample.evaluations)
            ax.errorbar(
                [sample.evaluations for sample in samples],
                [sample.median for sample in samples],
                yerr=[
                    [sample.median - sample.minimum for sample in samples],
                    [sample.maximum - sample.median for sample in samples],
                ],
                fmt="o", linestyle="none", color="#4c78a8", markersize=6,
                capsize=4, capthick=1.5, elinewidth=1.6, label="Random",
                clip_on=False,
            )

        for method, (label, color, marker) in METHODS.items():
            if method in points:
                point = points[method]
                ax.plot(
                    [point.evaluations], [point.cost], marker=marker,
                    color=color, markersize=7, linestyle="none", label=label,
                    clip_on=False,
                )

        counts = [point.evaluations for point in points.values()]
        counts.extend(sample.evaluations for sample in random_samples)
        largest = max(counts)
        right = largest + max(1, (largest - 1) * 0.08)
        ax.set_xlim(1, right)
        locator = MaxNLocator(nbins=6, integer=True)
        ticks = [tick for tick in locator.tick_values(1, right) if 1 < tick <= right]
        ax.set_xticks([1, *ticks])
        ax.ticklabel_format(axis="both", style="plain", useOffset=False)
        ax.set_xlabel("Number of Evaluations")
        ax.set_ylabel("PPA Cost")
        if title:
            ax.set_title(title)
        handles, labels = ax.get_legend_handles_labels()
        order = sorted(range(len(labels)), key=lambda index: labels[index] != "Random")
        ax.legend(
            [handles[index] for index in order], [labels[index] for index in order],
            loc="best", framealpha=0.95, edgecolor="0.85",
        )
    return fig


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Plot PPA cost versus evaluation count; the x-axis starts at 1.",
        epilog="Include any subset of methods. Requires matplotlib. "
               "Example: python3 plot_ppa_evaluations.py --dopp 44 1.805 "
               "--random 1.878 2.012 1.907 12 --random 1.804 1.923 1.847 25",
        allow_abbrev=False,
    )
    for method, (label, _, _) in METHODS.items():
        parser.add_argument(
            f"--{method}", type=finite_number, nargs=2,
            metavar=("EVALUATIONS", "COST"), help=f"One {label} point",
        )
    parser.add_argument(
        "--random", type=finite_number, nargs=4, action="append", default=[],
        metavar=("MIN", "MAX", "MEDIAN", "EVALUATIONS"),
        help="Random summary; repeat this option for multiple evaluation counts",
    )
    parser.add_argument(
        "-o", "--output", type=Path, default=Path("ppa_evaluations.png"),
        help="PNG, PDF, or SVG output (default: ppa_evaluations.png)",
    )
    parser.add_argument("--title", help="Optional plot title")
    parser.add_argument("--dpi", type=int, default=300, help="PNG resolution (default: 300)")
    args = parser.parse_args(argv)
    if args.dpi < 1:
        parser.error("--dpi must be positive")
    if args.output.suffix.lower() not in (".png", ".pdf", ".svg"):
        parser.error("output filename must end in .png, .pdf, or .svg")

    points = {}
    random_samples = []
    try:
        for method in METHODS:
            values = getattr(args, method.replace("-", "_"))
            if values is not None:
                count, cost = values
                points[method] = Point(evaluation_count(count, f"--{method}"), cost)
        for minimum, maximum, median, count in args.random:
            if not minimum <= median <= maximum:
                raise ValueError("--random requires MIN <= MEDIAN <= MAX")
            random_samples.append(RandomSummary(
                minimum, maximum, median, evaluation_count(count, "--random"),
            ))
    except ValueError as error:
        parser.error(str(error))
    if not points and not random_samples:
        parser.error("supply at least one method or --random summary")

    try:
        fig = make_plot(points, random_samples, args.title)
    except ImportError:
        print("error: plotting requires matplotlib; install with: "
              "python3 -m pip install matplotlib", file=sys.stderr)
        return 1
    import matplotlib.pyplot as plt
    output = args.output.expanduser()
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(output, dpi=args.dpi)
    except (OSError, ValueError) as error:
        print(f"error: could not save plot: {error}", file=sys.stderr)
        return 1
    finally:
        plt.close(fig)
    print(f"Saved {output.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
