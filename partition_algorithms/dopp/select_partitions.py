"""Select TaiWei partition indices for backend evaluation using DOPP."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from partition_algorithms.dopp.partition_features import PartitionFeatures

if TYPE_CHECKING:
    from numpy import ndarray


@dataclass(frozen=True)
class PartitionSolution:
    index: int
    path: Path
    assignments: dict[str, int]


def read_partition(path: Path) -> dict[str, int]:
    """Read the name and partition label on each row."""
    assignments = {}
    with path.open(encoding="utf-8-sig") as handle:
        for line_number, line in enumerate(handle, start=1):
            line = line.strip()
            if not line or line.startswith(("#", "//")):
                continue
            fields = line.split()
            if len(fields) != 2 or fields[1] not in {"0", "1"}:
                raise ValueError(f"{path}:{line_number}: expected NAME followed by 0 or 1")
            name, label = fields
            if name in assignments:
                raise ValueError(f"{path}:{line_number}: duplicate assignment for {name!r}")
            assignments[name] = int(label)
    if not assignments:
        raise ValueError(f"{path}: no partition assignments")
    return assignments


def load_solutions(experiment_dir: Path) -> list[PartitionSolution]:
    """Load numbered solutions from the method directory or its solutions directory."""
    solutions_dir = experiment_dir if experiment_dir.name == "solutions" else experiment_dir / "solutions"
    solutions = {}
    for folder in sorted(solutions_dir.iterdir()):
        match = re.fullmatch(r"s([0-9]+)", folder.name)
        if match is None or not folder.is_dir():
            continue
        index = int(match[1])
        if index in solutions:
            raise ValueError(f"{folder}: duplicate numeric solution index {index}")

        path = folder / "partition.txt"
        if not path.is_file():
            path = folder / "macro_partition.txt"
        if not path.is_file():
            raise FileNotFoundError(f"{folder}: expected partition.txt or macro_partition.txt")
        solutions[index] = PartitionSolution(index, path, read_partition(path))

    if not solutions:
        raise ValueError(f"{solutions_dir}: no numbered solution directories found")
    return [solutions[index] for index in sorted(solutions)]


def qr_rank_cleanup(features: ndarray) -> ndarray:
    """Keep an independent set of feature columns using pivoted QR."""
    import numpy as np
    from scipy.linalg import qr

    _, triangular, pivots = qr(features, mode="economic", pivoting=True)
    rank = int(np.count_nonzero(np.abs(np.diag(triangular)) > 1e-10))
    independent_columns = np.sort(pivots[:rank])
    return features[:, independent_columns]


def silvey_titterington_torsney_d_optimal(
    design: ndarray, *, tol: float, max_iter: int
) -> ndarray:
    """Use multiplicative updates to compute D-optimal design weights."""
    import numpy as np

    if max_iter < 1:
        raise ValueError("max_iter must be positive")

    candidate_count, feature_count = design.shape
    weights = np.full(candidate_count, 1.0 / candidate_count)
    for _ in range(max_iter):
        information = design.T @ (weights[:, None] * design)
        sign, _ = np.linalg.slogdet(information)
        if sign <= 0:
            raise ValueError("D-optimal information matrix is not positive definite")

        solved = np.linalg.solve(information, design.T)
        sensitivity = np.sum(design * solved.T, axis=1)
        max_sensitivity = float(np.max(sensitivity))
        if abs(max_sensitivity - feature_count) <= tol:
            return weights

        weights *= sensitivity / feature_count
        total_weight = float(weights.sum())
        if total_weight <= 0.0 or not np.isfinite(total_weight):
            raise RuntimeError("D-optimal design produced an invalid weight sum")
        weights /= total_weight

    raise RuntimeError(
        f"D-optimal design reached {max_iter} iterations before convergence "
        f"(maximum sensitivity {max_sensitivity:.6g}, target {feature_count}, tolerance {tol})"
    )


def extract_feature_matrix(
    solutions: Sequence[PartitionSolution], *, feature_extractor: PartitionFeatures | None = None
) -> ndarray:
    """Return the partition features in the supplied solution order."""
    import numpy as np

    if not solutions:
        raise ValueError("at least one solution is required to extract partition features")
    if feature_extractor is None:
        feature_extractor = PartitionFeatures.from_experiment(solutions[0].path.parents[2])
    feature_rows = []
    for solution in solutions:
        try:
            feature_rows.append(feature_extractor.extract(solution.assignments))
        except ValueError as error:
            raise ValueError(f"{solution.path}: {error}") from error
    feature_widths = {len(row) for row in feature_rows}
    if len(feature_widths) != 1:
        raise ValueError("every solution must have the same number of features")

    features = np.asarray(feature_rows, dtype=np.float64)
    if features.ndim != 2 or not np.isfinite(features).all():
        raise ValueError("each feature vector must contain only finite numbers")
    return features


def select_solution_indices(
    solutions: Sequence[PartitionSolution],
    budget: int | None = None,
    *,
    threshold: float | None = None,
    feature_extractor: PartitionFeatures | None = None,
) -> list[int]:
    """Return solution indices by descending D-optimal weight."""
    import numpy as np

    if (budget is None) == (threshold is None):
        raise ValueError("provide exactly one of budget and threshold")
    if budget is not None and not 1 <= budget <= len(solutions):
        raise ValueError(f"budget must be between 1 and {len(solutions)}, got {budget}")
    if threshold is not None and not 0 <= threshold <= 1:
        raise ValueError(f"threshold must be between 0 and 1, got {threshold}")

    features = extract_feature_matrix(solutions, feature_extractor=feature_extractor)
    # Rescale columns before removing dependencies so the rank check is unit-independent.
    column_scale = np.max(np.abs(features), axis=0)
    column_scale[column_scale == 0] = 1
    features = qr_rank_cleanup(features / column_scale)
    if features.shape[1] == 0:
        weights = np.full(len(solutions), 1.0 / len(solutions))
    else:
        basis, _ = np.linalg.qr(features)
        design = basis * np.sqrt(len(solutions))
        weights = silvey_titterington_torsney_d_optimal(design, tol=1e-2, max_iter=10_000)

    ranked_rows = np.argsort(-weights, kind="stable")
    selected_rows = ranked_rows[:budget] if threshold is None else ranked_rows[weights[ranked_rows] >= threshold]
    return [solutions[row].index for row in selected_rows]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("experiment_dir", type=Path,
                        help="TritonPart method directory or its solutions/ directory")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--budget", type=int, help="Number of solutions to select")
    mode.add_argument("--threshold", type=float,
                      help="Select solutions with a D-optimal weight at or above this cutoff (0 to 1)")
    args = parser.parse_args()

    try:
        solutions = load_solutions(args.experiment_dir)
        indices = select_solution_indices(solutions, args.budget, threshold=args.threshold)
    except (OSError, ValueError, RuntimeError) as error:
        parser.error(str(error))

    print(json.dumps(indices))


if __name__ == "__main__":
    main()
