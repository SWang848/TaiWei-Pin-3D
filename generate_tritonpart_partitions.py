#!/usr/bin/env python3
"""Generate two-tier logic-on-logic partitions with TaiWei's TritonPart baseline."""

import argparse
from collections import deque
import csv
import hashlib
from itertools import product
import json
import os
from pathlib import Path
import subprocess
import tempfile

from partition_algorithms import artifacts
from partition_algorithms.artifacts import REPO_ROOT, seed_make_command, tsv_text


TIMING_PROFILES = {
    "P0_mincut": ("false", None, None, None),
    "P1_default": ("true", 1.0, 1.0, 1.0),
    "P2_weak_timing": ("true", 0.25, 0.25, 0.25),
    "P3_net_oriented": ("true", 4.0, 1.0, 1.0),
    "P4_path_oriented": ("true", 1.0, 4.0, 1.0),
    "P5_snaking_oriented": ("true", 1.0, 1.0, 4.0),
}
TIMING_WEIGHT_FIELDS = ("net_timing_factor", "path_timing_factor", "path_snaking_factor")
PLAN_FIELDS = (
    "configuration_id", "solution_id", "timing_profile", "num_parts", "balance_constraint",
    "base_balance_0", "base_balance_1", "seed", "timing_aware", *TIMING_WEIGHT_FIELDS,
)
AREA_RATIO_TOLERANCE = 1e-6  # Allow roundoff at a balance limit.


def sweep_points(profiles, balances, seeds):
    grid = product(dict.fromkeys(profiles), dict.fromkeys(balances), dict.fromkeys(seeds))
    points = []
    for index, (profile, balance, seed) in enumerate(grid):
        balance_tag = str(balance).removesuffix(".0").replace(".", "p")
        config_id = f"{profile}__ub{balance_tag}__seed{seed}"
        points.append((config_id, f"s{index:04d}", profile, 2, balance, 0.5, 0.5, seed, *TIMING_PROFILES[profile]))
    return points


def assignment_digest(path, expected_names):
    assignments = {}
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            fields = line.split()
            if not fields:
                continue
            if len(fields) != 2 or fields[1] not in ("0", "1") or fields[0] in assignments:
                raise ValueError(f"{path}:{line_number}: invalid or duplicate assignment row")
            assignments[fields[0]] = fields[1]
    if assignments.keys() != expected_names:
        missing = len(expected_names - assignments.keys())
        unexpected = len(assignments.keys() - expected_names)
        raise ValueError(f"{path}: expected full TritonPart assignment ({missing} missing, {unexpected} unexpected)")

    # Compare labels in the shared vertex order, invariant to exchanging 0 and 1.
    flip = assignments[min(expected_names)]
    labels = bytes(assignments[name] != flip for name in sorted(expected_names))
    return hashlib.sha256(labels).hexdigest()


def write_solution_metadata(stage, assignments_dir, points):
    with (stage / "manifest.tsv").open(encoding="utf-8", newline="") as manifest:
        reader = csv.DictReader(manifest, delimiter="\t")
        rows = list(reader)
        fields = reader.fieldnames
    if len(rows) != len(points):
        raise RuntimeError(f"TritonPart produced {len(rows)} solutions for {len(points)} sweep points")
    vertices = (stage / "vertices.txt").read_text(encoding="utf-8").splitlines()
    expected_names = set(vertices)
    if not expected_names or len(expected_names) != len(vertices):
        raise RuntimeError("OpenROAD did not report a unique, nonempty set of partition vertices")
    integer_fields = ("num_parts", "seed", "instances_0", "instances_1", "cut_nets", "cut_pin_partition")
    float_fields = (
        "balance_constraint", "base_balance_0", "base_balance_1", "area_0_um2", "area_1_um2",
        "area_imbalance_um2", "area_ratio_0", "area_ratio_1", "balance_error", "runtime_seconds",
    )
    retained_by_digest = {}
    solutions_dir = stage / "solutions"
    solutions_dir.mkdir()
    for point, row in zip(points, rows):
        expected_point = tuple("" if value is None else str(value) for value in point)
        if tuple(row[field] for field in PLAN_FIELDS) != expected_point:
            raise RuntimeError(f"TritonPart manifest differs from the plan at {point[0]}")
        partition = assignments_dir / f"{row['configuration_id']}.txt"
        digest = assignment_digest(partition, expected_names)
        metadata = dict(row)
        for key in integer_fields:
            metadata[key] = int(row[key])
        for key in float_fields:
            metadata[key] = float(row[key])
        for key in TIMING_WEIGHT_FIELDS:
            metadata[key] = float(row[key]) if row[key] else None
        metadata["timing_aware"] = row["timing_aware"] == "true"

        tolerance = metadata["balance_constraint"] / 100 + AREA_RATIO_TOLERANCE
        feasible = all(
            metadata[f"area_{tier}_um2"] > 0
            and abs(metadata[f"area_ratio_{tier}"] - metadata[f"base_balance_{tier}"]) <= tolerance
            for tier in (0, 1)
        )
        duplicate_of = retained_by_digest.get(digest) if feasible else None
        retained = feasible and duplicate_of is None
        solution_dir = f"solutions/{row['solution_id']}"
        candidate_file = f"{solution_dir}/partition.txt" if retained else ""
        metadata_file = f"{solution_dir}/solution.json" if retained else ""
        selection = {
            "feasible": feasible, "retained": retained, "duplicate_of": duplicate_of or "",
            "assignment_sha256": digest, "candidate_file": candidate_file, "metadata_file": metadata_file,
        }
        row.update(selection)
        if retained:
            retained_by_digest[digest] = row["configuration_id"]
            candidate = stage / candidate_file
            candidate.parent.mkdir()
            partition.rename(candidate)
            metadata.update(selection)
            (stage / metadata_file).write_text(
                json.dumps(metadata, indent=2, allow_nan=False) + "\n", encoding="utf-8",
            )

    added_fields = ("feasible", "retained", "duplicate_of", "assignment_sha256", "candidate_file", "metadata_file")
    with (stage / "manifest.tsv").open("w", encoding="utf-8", newline="") as manifest:
        writer = csv.DictWriter(manifest, fieldnames=(*fields, *added_fields), delimiter="\t", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    feasible_count = sum(row["feasible"] for row in rows)
    return {
        "run_count": len(rows),
        "retained_count": len(retained_by_digest),
        "duplicate_count": feasible_count - len(retained_by_digest),
        "infeasible_count": len(rows) - feasible_count,
    }


def generate(config, points, *, output_dir=None, preparation_dir=None, seed_results=None, fresh_seed=False):
    config = config.resolve()
    if not config.is_file():
        raise ValueError(f"2D design config not found: {config}")
    destination = output_dir.resolve() if output_dir is not None else artifacts.experiment_case(config) / "triton"
    if destination.exists():
        raise ValueError(f"Output directory already exists: {destination}. Choose a new path with --output-dir.")
    prepared = artifacts.prepare_shared_seed(config, store=preparation_dir, seed_results=seed_results, rebuild=fresh_seed)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".tritonpart-", dir=destination.parent) as temporary:
        stage = Path(temporary) / "sweep"
        assignments_dir = Path(temporary) / "assignments"
        stage.mkdir()
        assignments_dir.mkdir()
        command = seed_make_command(config, Path(temporary) / "openroad", "tritonpart_sweep",
                                    results_dir=prepared / "results")
        command.append("ord-tritonpart-sweep")
        (stage / "plan.tsv").write_text(tsv_text([PLAN_FIELDS, *points]), encoding="utf-8")
        log_path = stage / "sweep.log"
        print(f"Running {len(points)} TritonPart configurations. Log: {log_path}", flush=True)
        with log_path.open("w", encoding="utf-8") as log:
            result = subprocess.run(
                command, cwd=REPO_ROOT, env={
                    **os.environ, "TRITONPART_SWEEP_DIR": str(stage),
                    "TRITONPART_ASSIGNMENTS_DIR": str(assignments_dir),
                },
                stdout=log, stderr=subprocess.STDOUT, check=False,
            )
        if result.returncode or not (stage / "manifest.tsv").is_file():
            with log_path.open(encoding="utf-8", errors="replace") as log:
                tail = "".join(deque(log, maxlen=25)).rstrip()
            raise RuntimeError(f"TritonPart sweep failed (make exit {result.returncode}).\n{tail}")

        counts = write_solution_metadata(stage, assignments_dir, points)
        (stage / "sweep.json").write_text(json.dumps({
            "algorithm": "TritonPart",
            "design_config": str(config),
            **artifacts.seed_reference(prepared, destination),
            "tritonpart_cluster_count": 2,
            **counts,
        }, indent=2) + "\n", encoding="utf-8")
        stage.rename(destination)
    return destination, counts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("design_config", type=Path, help="TaiWei 2D design config (config2d.mk)")
    parser.add_argument("--balance-constraints", nargs="+", type=float, default=[1.0, 2.0, 3.0, 4.0, 6.0],
                        help="TritonPart balance tolerances in percentage points (default 1 2 3 4 6)")
    parser.add_argument("--seeds", nargs="+", type=int, default=[1, 2, 3, 4], help="TritonPart seeds (default 1 2 3 4)")
    timing = parser.add_mutually_exclusive_group()
    timing.add_argument("--timing-profiles", nargs="+", choices=TIMING_PROFILES, help="Timing profiles (default all six)")
    timing.add_argument("--timing-aware", nargs="+", choices=("true", "false"),
                        help="Shortcut for P1_default (true) or P0_mincut (false)")
    parser.add_argument("--output-dir", type=Path,
                        help="Destination for this sweep (default partition_experiments/<platform>/<case>/triton)")
    parser.add_argument("--preparation-dir", type=Path, help="Override the shared 2D preparation directory")
    seed = parser.add_mutually_exclusive_group()
    seed.add_argument("--seed-results", type=Path, help="Use the 2D seed in this results directory")
    seed.add_argument("--fresh-seed", action="store_true", help="Build a new shared seed from the design config")
    args = parser.parse_args(argv)
    if any(not 0 <= value <= 100 for value in args.balance_constraints):
        parser.error("--balance-constraints requires values between 0 and 100")
    if any(not 0 <= value <= 2**31 - 1 for value in args.seeds):
        parser.error("--seeds requires nonnegative 32-bit signed integers")

    profiles = args.timing_profiles or TIMING_PROFILES
    if args.timing_aware:
        profiles = ["P1_default" if value == "true" else "P0_mincut" for value in args.timing_aware]
    points = sweep_points(profiles, args.balance_constraints, args.seeds)
    try:
        output, counts = generate(args.design_config, points, output_dir=args.output_dir,
                                  preparation_dir=args.preparation_dir, seed_results=args.seed_results, fresh_seed=args.fresh_seed)
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"error: {error}\n")
    print(f"Recorded {counts['run_count']} runs in {output / 'manifest.tsv'}")
    print(f"Retained {counts['retained_count']} unique feasible partitions "
          f"({counts['duplicate_count']} duplicates and {counts['infeasible_count']} infeasible runs)")


if __name__ == "__main__":
    main()
