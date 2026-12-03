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
import shutil
import subprocess
import tempfile

from partition_algorithms.artifacts import REPO_ROOT, SEED_FILES, file_sha256, seed_make_command, tsv_text


OUTPUT_ROOT = REPO_ROOT / "partition_experiments_triton"
SA_OUTPUT_ROOT = REPO_ROOT / "partition_experiments_sa"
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


def missing_seed_files(seed_dir):
    paths = (seed_dir / name for name in SEED_FILES)
    return [path.name for path in paths if not path.is_file() or path.stat().st_size == 0]


def find_sa_seed(config):
    platform, case = config.parent.parent.name, config.parent.name
    if config != REPO_ROOT / "designs" / platform / case / "config2d.mk":
        return None
    preparation = SA_OUTPUT_ROOT / platform / case / "preparation"
    try:
        state = json.loads((preparation / "seed_info.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    results = preparation / "results"
    if (isinstance(state, dict) and state.get("status") == "complete"
            and state.get("config_sha256") == file_sha256(config) and not missing_seed_files(results)):
        hashes = state.get("seed_sha256")
        if isinstance(hashes, dict) and all(name in hashes for name in SEED_FILES):
            return results, {name: hashes[name] for name in SEED_FILES}
    return None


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


def write_solution_metadata(stage, points):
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
        partition = stage / row["partition_file"]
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
        candidate_file = f"solutions/{row['solution_id']}/partition.txt" if retained else ""
        selection = {
            "feasible": feasible, "retained": retained, "duplicate_of": duplicate_of or "",
            "assignment_sha256": digest, "candidate_file": candidate_file,
        }
        row.update(selection)
        metadata.update(selection)
        metadata_path = stage / row["metadata_file"]
        metadata_path.write_text(json.dumps(metadata, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        if retained:
            retained_by_digest[digest] = row["configuration_id"]
            candidate = stage / candidate_file
            candidate.parent.mkdir()
            os.link(partition, candidate)
            os.link(metadata_path, candidate.with_name("solution.json"))

    added_fields = ("feasible", "retained", "duplicate_of", "assignment_sha256", "candidate_file")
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


def generate(config, points, *, output_dir=None, seed_results=None, fresh_seed=False):
    config = config.resolve()
    if not config.is_file():
        raise ValueError(f"2D design config not found: {config}")
    seed_source = seed_results.resolve() if seed_results is not None else None
    cached_seed = find_sa_seed(config) if seed_source is None and not fresh_seed else None
    expected_seed_hashes = None
    if cached_seed is not None:
        seed_source, expected_seed_hashes = cached_seed
    if seed_source is not None:
        missing = missing_seed_files(seed_source)
        if missing:
            raise ValueError(f"Incomplete 2D seed at {seed_source}. Missing or empty files: {', '.join(missing)}")

    platform, case = config.parent.parent.name, config.parent.name
    destination = output_dir.resolve() if output_dir is not None else OUTPUT_ROOT / platform / case
    if destination.exists():
        raise ValueError(f"Output directory already exists: {destination}. Choose a new path with --output-dir.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".tritonpart-", dir=destination.parent) as temporary:
        stage = Path(temporary) / "sweep"
        stage.mkdir()
        preparation = stage / "preparation"
        results = preparation / "results"
        command = seed_make_command(config, preparation, "tritonpart_sweep")
        if seed_source is None:
            print("Preparing a fresh 2D seed", flush=True)
            command.extend(("ord-check-macro-tools", "ord-synth", "ord-preplace"))
        else:
            print(f"Reusing 2D seed from {seed_source}", flush=True)
            results.mkdir(parents=True)
            for name in SEED_FILES:
                shutil.copy2(seed_source / name, results / name)
            if expected_seed_hashes is not None:
                copied_hashes = {name: file_sha256(results / name) for name in SEED_FILES}
                if copied_hashes != expected_seed_hashes:
                    raise RuntimeError(f"Prepared SA seed differs from its recorded hashes at {seed_source}")
        command.append("ord-tritonpart-sweep")
        (stage / "plan.tsv").write_text(tsv_text([PLAN_FIELDS, *points]), encoding="utf-8")
        log_path = stage / "sweep.log"
        print(f"Running {len(points)} TritonPart configurations. Log: {log_path}", flush=True)
        with log_path.open("w", encoding="utf-8") as log:
            result = subprocess.run(
                command, cwd=REPO_ROOT, env={**os.environ, "TRITONPART_SWEEP_DIR": str(stage)},
                stdout=log, stderr=subprocess.STDOUT, check=False,
            )
        if result.returncode or not (stage / "manifest.tsv").is_file():
            with log_path.open(encoding="utf-8", errors="replace") as log:
                tail = "".join(deque(log, maxlen=25)).rstrip()
            raise RuntimeError(f"TritonPart sweep failed (make exit {result.returncode}).\n{tail}")

        missing = missing_seed_files(results)
        if missing:
            raise RuntimeError(f"TritonPart preparation did not produce: {', '.join(missing)}")
        counts = write_solution_metadata(stage, points)
        (stage / "sweep.json").write_text(json.dumps({
            "algorithm": "TritonPart",
            "design_config": str(config),
            "seed_source": str(seed_source) if seed_source is not None else None,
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
                        help="Destination for this sweep (default partition_experiments_triton/<platform>/<case>)")
    seed = parser.add_mutually_exclusive_group()
    seed.add_argument("--seed-results", type=Path, help="Use the 2D seed in this results directory")
    seed.add_argument("--fresh-seed", action="store_true", help="Build a seed even if one is available from SA")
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
                                  seed_results=args.seed_results, fresh_seed=args.fresh_seed)
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"error: {error}\n")
    print(f"Saved {counts['run_count']} runs to {output}")
    print(f"Retained {counts['retained_count']} unique feasible partitions "
          f"({counts['duplicate_count']} duplicates and {counts['infeasible_count']} infeasible runs)")


if __name__ == "__main__":
    main()
