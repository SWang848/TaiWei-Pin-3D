"""Shared 2D seed preparation and partition artifact handling."""

from contextlib import contextmanager
import csv
import fcntl
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


REPO_ROOT = Path(__file__).resolve().parents[1]
CC_SEED_FILES = ("1_synth.sdc", "2_2_floorplan_io.def", "2_2_floorplan_io.v")
SEED_FILES = (*CC_SEED_FILES, "2_2_floorplan_io.odb")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        result[key] = value
    return result


def reject_constant(value):
    raise ValueError(f"Non-finite JSON number: {value}")


def read_json(path):
    return json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=unique_object,
        parse_constant=reject_constant,
    )


def normalize_name(name):
    name = name.strip()
    if name.startswith("\\"):
        name = name[1:]
    return re.sub(r"\\([/\[\]])", r"\1", name)


def folded_name(name):
    # Compare aliases against known instances; never replace '_' with '/'.
    return normalize_name(name).replace("/", "_").replace(".", "_")


def read_macro_inventory(path):
    """Read the complete macro catalog exported from a loaded OpenDB design."""
    masters = {}
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        if not {"instance_name", "master_name"}.issubset(reader.fieldnames or []):
            raise ValueError(f"{path}: expected instance_name and master_name columns")
        for row in reader:
            name = normalize_name(row.get("instance_name") or "")
            master = row.get("master_name")
            if not name or re.search(r"\s", name) or not master:
                raise ValueError(f"{path}:{reader.line_num}: invalid macro inventory row")
            if name in masters:
                raise ValueError(f"{path}:{reader.line_num}: duplicate loaded macro {name!r}")
            masters[name] = master
    if not masters:
        raise ValueError(f"No BLOCK macros found in the loaded 2D seed: {path}")
    return masters


def file_sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def seed_make_command(config, preparation_dir, variant):
    return [
        "make", "--no-print-directory", "-B", "-j1",
        f"DESIGN_CONFIG={config}", f"FLOW_HOME={REPO_ROOT}",
        f"DESIGN_HOME={REPO_ROOT / 'designs'}", f"PLATFORM_HOME={REPO_ROOT / 'platforms'}",
        f"OPENROAD_SCRIPTS_DIR={REPO_ROOT / 'scripts_openroad'}", f"UTILS_DIR={REPO_ROOT / 'util'}",
        f"WORK_HOME={preparation_dir}", f"FLOW_VARIANT={variant}", "USE_FLOW=openroad",
        "DESIGN_DIMENSION=2D", "MACRO_PARTITION_FILE=",
        f"RESULTS_DIR={preparation_dir / 'results'}", f"LOG_DIR={preparation_dir / 'logs'}",
        f"OBJECTS_DIR={preparation_dir / 'objects'}", f"REPORTS_DIR={preparation_dir / 'reports'}",
    ]


def prepare_macro_inventory(config, preparation_dir, rebuild_seed=False):
    """Bootstrap only the 2D front end, isolated from normal result variants."""
    preparation_dir.mkdir(parents=True, exist_ok=True)
    inventory = preparation_dir / "macro_names.tsv"
    state_path = preparation_dir / "seed_info.json"
    identity = {
        "design_config": str(config),
        "config_sha256": hashlib.sha256(config.read_bytes()).hexdigest(),
    }
    required = [preparation_dir / "results" / name for name in SEED_FILES]
    # Multiple generators may share one case's preparation directory.
    with (preparation_dir / ".prepare.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            state = read_json(state_path) if state_path.is_file() else {}
        except (OSError, ValueError):
            state = {}
        if (not rebuild_seed and isinstance(state, dict)
                and state.get("status") == "complete"
                and all(state.get(key) == value for key, value in identity.items())
                and inventory.is_file() and all(path.is_file() for path in required)
                and state.get("inventory_sha256") == file_sha256(inventory)
                and state.get("seed_sha256") == {path.name: file_sha256(path) for path in required}):
            print(f"[prepare] Reusing 2D seed: {preparation_dir}", flush=True)
            return read_macro_inventory(inventory)

        state = {**identity, "status": "preparing"}
        write_if_changed(state_path, json.dumps(state, indent=2) + "\n")
        command = [
            *seed_make_command(config, preparation_dir, "macro_seed"),
            f"MACRO_NAMES_FILE={inventory}",
            "ord-check-macro-tools", "ord-synth", "ord-preplace", "ord-export-macro-names",
        ]
        log_path = preparation_dir / "prepare.log"
        print(f"[prepare] Building 2D seed and exporting OpenDB macro names; log: {log_path}", flush=True)
        with log_path.open("w", encoding="utf-8") as log:
            log.write("Command: " + " ".join(command) + "\n")
            log.flush()
            result = subprocess.run(command, cwd=REPO_ROOT, stdout=log, stderr=subprocess.STDOUT, check=False)
        if result.returncode:
            tail = "\n".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-15:])
            raise RuntimeError(
                f"2D preparation failed (exit {result.returncode}). Check the Yosys/OpenROAD toolchain. "
                f"Log: {log_path}\n{tail}"
            )
        missing = [str(path) for path in [*required, inventory] if not path.is_file()]
        if missing:
            raise RuntimeError(f"2D preparation did not produce required files: {missing}. Log: {log_path}")
        masters = read_macro_inventory(inventory)
        state.update(
            status="complete", macro_count=len(masters),
            inventory_sha256=file_sha256(inventory),
            seed_sha256={path.name: file_sha256(path) for path in required},
        )
        write_if_changed(state_path, json.dumps(state, indent=2) + "\n")
        return masters


def tsv_text(rows):
    handle = io.StringIO(newline="")
    csv.writer(handle, delimiter="\t", lineterminator="\n").writerows(rows)
    return handle.getvalue()


def read_candidate_records(candidates):
    data = read_json(candidates)
    archive = data.get("pareto_archive") if isinstance(data, dict) else None
    records = archive.get("solutions") if isinstance(archive, dict) else None
    if not isinstance(records, dict) or not records:
        raise ValueError("Expected a nonempty pareto_archive.solutions object")
    for key, record in records.items():
        groups = record.get("solution") if isinstance(record, dict) else None
        cost = record.get("cost") if isinstance(record, dict) else None
        if not isinstance(groups, list) or len(groups) != 2 or not all(isinstance(group, list) for group in groups):
            raise ValueError(f"{key}: solution must contain exactly two lists")
        if not isinstance(cost, list) or len(cost) != 2 or not all(
            type(value) in (int, float) and math.isfinite(value) for value in cost
        ):
            raise ValueError(f"{key}: cost must contain exactly two finite numbers")
        if not all(isinstance(name, str) for group in groups for name in group):
            raise ValueError(f"{key}: macro names must be strings")
    return records


def prepare_files(candidates, aliases, masters):
    records = read_candidate_records(candidates)

    expected_names = set(masters)
    folded = {}
    for name in expected_names:
        folded.setdefault(folded_name(name), []).append(name)
    files = {}
    used_aliases = {}
    signatures = {}
    manifest = [[
        "solution_id", "source_index", "source_key", "cost_0", "cost_1",
        "upper_macros", "bottom_macros", "duplicate_of", "partition_file", "metadata_file",
    ]]
    for index, (key, record) in enumerate(records.items()):
        solution_id = f"s{index:04d}"
        groups = record.get("solution") if isinstance(record, dict) else None
        cost = record.get("cost") if isinstance(record, dict) else None
        assignments = {}
        for group_index, group in enumerate(groups):
            # Candidate array indices and Taiwei3D physical labels are opposite.
            tier = 1 - group_index
            for external in group:
                name = normalize_name(external)
                if name in expected_names:
                    actual = name
                elif external in aliases:
                    actual = aliases[external]
                else:
                    matches = folded.get(folded_name(external), [])
                    if len(matches) != 1:
                        raise ValueError(f"{key}: unknown or ambiguous macro {external!r}: {matches}")
                    actual = matches[0]
                if actual in assignments:
                    raise ValueError(f"{key}: macro assigned more than once: {actual}")
                assignments[actual] = tier
                used_aliases[external] = actual
        missing = expected_names - assignments.keys()
        if missing:
            raise ValueError(f"{key}: missing macros: {', '.join(sorted(missing))}")

        partition_path = f"solutions/{solution_id}/macro_partition.txt"
        metadata_path = f"solutions/{solution_id}/solution.json"
        source_label = key.replace("\r", "\\r").replace("\n", "\\n")
        lines = [
            f"# Source: {candidates.name} / pareto_archive.solutions / {source_label}",
            f"# Solution ID: {solution_id}",
            "# Candidate groups: solution[0] = bottom; solution[1] = upper.",
            "# Physical tier labels: 0 = upper, 1 = bottom.",
            "# Standard-cell tier is selected separately using STD_CELL_TIER.",
        ]
        lines.extend(f"{name} {tier}" for name, tier in assignments.items())
        files[partition_path] = "\n".join(lines) + "\n"
        metadata = {
            "solution_id": solution_id,
            "source_index": index,
            "source_key": key,
            "cost": cost,
        }
        files[metadata_path] = json.dumps(metadata, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        signature = tuple(sorted(assignments.items()))
        duplicate_of = signatures.setdefault(signature, solution_id)
        manifest.append([
            solution_id, index, key, *cost, len(groups[1]), len(groups[0]),
            "" if duplicate_of == solution_id else duplicate_of, partition_path, metadata_path,
        ])

    files["manifest.tsv"] = tsv_text(manifest)
    files["macro_name_map.tsv"] = tsv_text([
        ["external_name", "instance_name", "master_name"],
        *[[name, actual, masters[actual]] for name, actual in sorted(used_aliases.items())],
    ])
    return files, len(records)


def write_if_changed(path, text):
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(text)
        mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
        temporary.chmod(mode)
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


@contextmanager
def preparation_lifecycle_lock(preparation_dir):
    # Keep this lock outside the removable directory so a waiting generator
    # cannot acquire a lock on an inode that cleanup has already unlinked.
    preparation_dir.parent.mkdir(parents=True, exist_ok=True)
    lock_path = preparation_dir.parent / f".{preparation_dir.name}.lock"
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def export_cc_seed(preparation_dir, output_dir):
    """Publish the CC handoff even when the reusable cache is elsewhere."""
    destination = output_dir / "preparation" / "results"
    for name in CC_SEED_FILES:
        source = preparation_dir / "results" / name
        target = destination / name
        if source.resolve() == target.resolve():
            continue
        destination.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=destination, delete=False) as handle:
            temporary = Path(handle.name)
        try:
            shutil.copy2(source, temporary)
            os.replace(temporary, target)
        finally:
            if temporary.exists():
                temporary.unlink()
