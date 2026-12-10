"""Fit partition cost from backend evaluations and rank the remaining candidates."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence, Set
import csv
import json
import math
from pathlib import Path
import sys

import numpy as np

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from partition_algorithms.dopp.select_partitions import (
    PartitionSolution,
    extract_feature_matrix,
    load_solutions,
)


def read_selected_indices(path: Path) -> set[int]:
    """Read the JSON index list emitted by select_partitions.py."""
    indices = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(indices, list) or not indices or any(type(i) is not int or i < 0 for i in indices):
        raise ValueError(f"{path}: expected a nonempty JSON list of nonnegative integer indices")
    if len(set(indices)) != len(indices):
        raise ValueError(f"{path}: duplicate selected indices")
    return set(indices)


def read_selected_costs(path: Path, selected: set[int]) -> dict[int, float]:
    """Read the cost labels for the selected indices from the backend CSV."""
    return _read_costs(path, selected)


def _read_costs(path: Path, selected: set[int], held_out: Set[int] = frozenset()) -> dict[int, float]:
    costs = {}
    seen = set()
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fields = reader.fieldnames or []
        if not {"idx", "cost"}.issubset(fields) or len(set(fields)) != len(fields):
            raise ValueError(f"{path}: expected unique column names including idx and cost")
        for row in reader:
            try:
                index = int(row["idx"] or "")
            except ValueError as error:
                raise ValueError(f"{path}:{reader.line_num}: expected an integer idx") from error
            if index not in selected and index not in held_out:
                continue
            if index in seen:
                raise ValueError(f"{path}:{reader.line_num}: duplicate idx {index}")
            seen.add(index)
            value = (row["cost"] or "").strip()
            if not value and index not in selected:
                continue
            try:
                cost = float(value)
                if not math.isfinite(cost):
                    if index not in selected:
                        continue
                    raise ValueError("nonfinite cost")
            except ValueError as error:
                raise ValueError(f"{path}:{reader.line_num}: expected a finite cost for idx {index}") from error
            costs[index] = cost

    missing = selected - costs.keys()
    if missing:
        raise ValueError(f"{path}: missing cost labels for selected indices {sorted(missing)}")
    return costs


def _predict_costs(training_features: np.ndarray, targets: np.ndarray, test_features: np.ndarray) -> np.ndarray:
    varies = np.ptp(training_features, axis=0) > 0
    training_features = training_features[:, varies]
    center = training_features.mean(axis=0)
    scale = training_features.std(axis=0)
    intercept = targets.mean()
    coefficients, *_ = np.linalg.lstsq(
        (training_features - center) / scale, targets - intercept, rcond=None
    )
    predictions = intercept + ((test_features[:, varies] - center) / scale) @ coefficients
    if not np.isfinite(predictions).all():
        raise ValueError("regression produced nonfinite cost predictions")
    return predictions


def _print_accuracy(label: str, actual: np.ndarray, predicted: np.ndarray) -> None:
    errors = actual - predicted
    mae = np.mean(np.abs(errors))
    rmse = np.sqrt(np.mean(errors**2))
    total_variation = np.sum((actual - actual.mean())**2)
    r_squared = f"{1 - np.sum(errors**2) / total_variation:.6g}" if np.ptp(actual) > 0 else "n/a"
    print(f"{label} ({len(actual)} candidates)  MAE {mae:.6g}  RMSE {rmse:.6g}  R² {r_squared}", file=sys.stderr)


def _print_diagnosis(
    ranked: list[tuple[float, int]], held_out_costs: Mapping[int, float],
    training_features: np.ndarray, targets: np.ndarray,
) -> None:
    top_predicted = ranked[:10]
    print(f"Regression trained on {len(targets)} selected candidates", file=sys.stderr)
    print(f"Predicted top {len(top_predicted)} (index, predicted cost)", file=sys.stderr)
    for rank, (cost, index) in enumerate(top_predicted, start=1):
        print(f"  {rank:2}. {index:>4}  {cost:.6g}", file=sys.stderr)

    comparable = [(prediction, index) for prediction, index in ranked if index in held_out_costs]
    print(f"Held-out costs available for {len(comparable)} of {len(ranked)} candidates", file=sys.stderr)
    if comparable:
        actual = np.asarray([held_out_costs[index] for _, index in comparable])
        predictions = np.asarray([prediction for prediction, _ in comparable])
        _print_accuracy("Held-out accuracy", actual, predictions)

        top_measured = sorted((held_out_costs[index], index) for _, index in comparable)[:10]
        print(f"Measured top {len(top_measured)} (index, measured cost)", file=sys.stderr)
        for rank, (cost, index) in enumerate(top_measured, start=1):
            print(f"  {rank:2}. {index:>4}  {cost:.6g}", file=sys.stderr)
        predicted_indices = [index for _, index in comparable[:10]]
        measured_indices = {index for _, index in top_measured}
        if len(comparable) < len(ranked):
            print(f"Predicted top {len(predicted_indices)} among labeled held-out candidates {predicted_indices}",
                  file=sys.stderr)
        overlap = len(measured_indices.intersection(predicted_indices))
        print(f"Top-{len(top_measured)} overlap among labeled held-out candidates {overlap}/{len(top_measured)}",
              file=sys.stderr)
        return

    print("Measured top 10 unavailable because the CSV has no held-out costs.", file=sys.stderr)
    if len(targets) < 2:
        print("Leave-one-out accuracy requires at least two selected costs.", file=sys.stderr)
        return
    predictions = np.empty_like(targets)
    rows = np.arange(len(targets))
    for row in rows:
        training = rows != row
        predictions[row] = _predict_costs(training_features[training], targets[training],
                                          training_features[row:row + 1])[0]
    _print_accuracy("Leave-one-out accuracy on selected candidates", targets, predictions)


def predict_top_indices(
    solutions: Sequence[PartitionSolution], costs: Mapping[int, float],
    *, diagnostic_costs: Mapping[int, float] | None = None,
) -> list[int]:
    """Return up to ten unevaluated indices in ascending predicted cost order."""
    indices = [solution.index for solution in solutions]
    unknown = costs.keys() - set(indices)
    if unknown:
        raise ValueError(f"selected indices are absent from the experiment: {sorted(unknown)}")
    if not costs:
        raise ValueError("at least one selected cost label is required")
    if len(costs) == len(indices):
        if diagnostic_costs is not None:
            print("All candidates are selected. The predicted and measured held-out lists are empty.",
                  file=sys.stderr)
        return []

    features = extract_feature_matrix(solutions)
    training = np.asarray([index in costs for index in indices])
    training_features = features[training]
    targets = np.asarray([costs[index] for index in indices if index in costs], dtype=np.float64)
    remaining_indices = [index for index in indices if index not in costs]
    predicted_costs = _predict_costs(training_features, targets, features[~training])
    ranked = sorted(zip(predicted_costs, remaining_indices))
    if diagnostic_costs is not None:
        _print_diagnosis(ranked, diagnostic_costs, training_features, targets)
    return [index for _, index in ranked[:10]]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("experiment_dir", type=Path,
                        help="TritonPart method directory or its solutions/ directory")
    parser.add_argument("labels_csv", type=Path, help="CSV with idx and cost for each selected candidate")
    parser.add_argument("--selected-indices", type=Path, required=True,
                        help="JSON file produced by select_partitions.py")
    parser.add_argument("--diagnosis", action="store_true",
                        help="Print cost accuracy and predicted and measured rankings to stderr")
    args = parser.parse_args()

    try:
        selected = read_selected_indices(args.selected_indices)
        solutions = load_solutions(args.experiment_dir)
        if args.diagnosis:
            held_out = {solution.index for solution in solutions} - selected
            measurements = _read_costs(args.labels_csv, selected, held_out)
            costs = {index: measurements.pop(index) for index in selected}
            indices = predict_top_indices(solutions, costs, diagnostic_costs=measurements)
        else:
            costs = read_selected_costs(args.labels_csv, selected)
            indices = predict_top_indices(solutions, costs)
    except (OSError, ValueError, RuntimeError, csv.Error, np.linalg.LinAlgError) as error:
        parser.error(str(error))

    print(json.dumps(indices))


if __name__ == "__main__":
    main()
