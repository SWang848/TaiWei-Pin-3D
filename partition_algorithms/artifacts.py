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
EXPERIMENT_ROOT = REPO_ROOT / "partition_experiments"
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


def read_macro_inventory(path, *, allow_empty=False):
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
    if not masters and not allow_empty:
        raise ValueError(f"No BLOCK macros found in the loaded 2D seed: {path}")
    return masters


def file_sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def bipartition_sha256(assignments, vertex_order):
    """Hash labels in the shared vertex order, invariant to exchanging the tiers."""
    first_tier = assignments[vertex_order[0]]
    labels = bytes(assignments[vertex] != first_tier for vertex in vertex_order)
    return hashlib.sha256(labels).hexdigest()


def seed_make_command(config, preparation_dir, variant, *, results_dir=None):
    if results_dir is None:
        results_dir = preparation_dir / "results"
    return [
        "make", "--no-print-directory", "-B", "-j1",
        f"DESIGN_CONFIG={config}", f"FLOW_HOME={REPO_ROOT}",
        f"DESIGN_HOME={REPO_ROOT / 'designs'}", f"PLATFORM_HOME={REPO_ROOT / 'platforms'}",
        f"OPENROAD_SCRIPTS_DIR={REPO_ROOT / 'scripts_openroad'}", f"UTILS_DIR={REPO_ROOT / 'util'}",
        f"WORK_HOME={preparation_dir}", f"FLOW_VARIANT={variant}", "USE_FLOW=openroad",
        "DESIGN_DIMENSION=2D", "MACRO_PARTITION_FILE=",
        f"RESULTS_DIR={results_dir}", f"LOG_DIR={preparation_dir / 'logs'}",
        f"OBJECTS_DIR={preparation_dir / 'objects'}", f"REPORTS_DIR={preparation_dir / 'reports'}",
    ]


def prepare_macro_inventory(config, preparation_dir, rebuild_seed=False, *, allow_empty=False):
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
            return read_macro_inventory(inventory, allow_empty=allow_empty)

        state = {**identity, "status": "preparing"}
        write_if_changed(state_path, json.dumps(state, indent=2) + "\n")
        command = [
            *seed_make_command(config, preparation_dir, "macro_seed"),
            f"MACRO_NAMES_FILE={inventory}",
            *(["ALLOW_EMPTY_MACRO_NAMES=1"] if allow_empty else []),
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
        masters = read_macro_inventory(inventory, allow_empty=allow_empty)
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


def experiment_case(config):
    return EXPERIMENT_ROOT / config.parent.parent.name / config.parent.name


def seed_fingerprints(results):
    paths = [results / name for name in SEED_FILES]
    missing = [str(path) for path in paths if not path.is_file() or not path.stat().st_size]
    if missing:
        raise ValueError(f"Incomplete 2D seed results: {missing}")
    return {path.name: file_sha256(path) for path in paths}


def seed_id_for(hashes):
    return "seed-" + hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()[:20]


def publish_seed(store, stage, config, hashes, source=None):
    """Publish a complete snapshot and select it for future runs of this design."""
    seed_id = seed_id_for(hashes)
    destination = store / seed_id
    config_hash = file_sha256(config)
    if destination.exists():
        if seed_fingerprints(destination / "results") != hashes:
            raise ValueError(f"Shared seed files differ from their recorded identity: {destination}")
        if stage is not None:
            shutil.rmtree(stage)
    else:
        state_path = stage / "seed_info.json"
        state = read_json(state_path) if state_path.is_file() else {}
        state.update(seed_id=seed_id, status="complete", design_config=str(config),
                     config_sha256=config_hash, seed_sha256=hashes,
                     seed_source=str(source) if source is not None else None)
        write_if_changed(state_path, json.dumps(state, indent=2) + "\n")
        stage.rename(destination)
    write_if_changed(store / "current.json", json.dumps({
        "seed_id": seed_id, "config_sha256": config_hash,
    }, indent=2) + "\n")
    return destination


def prepare_shared_seed(config, *, store=None, seed_results=None, rebuild=False):
    """Resolve, import or build a shared seed without overwriting older versions."""
    store = Path(store).resolve() if store is not None else experiment_case(config) / "preparation"
    source = Path(seed_results).resolve() if seed_results is not None else None
    with preparation_lifecycle_lock(store):
        store.mkdir(parents=True, exist_ok=True)
        if source is None and not rebuild:
            current_path = store / "current.json"
            if current_path.is_file():
                current = read_json(current_path)
                if current["config_sha256"] == file_sha256(config):
                    seed_id = current["seed_id"]
                    if not re.fullmatch(r"seed-[0-9a-f]{20}", seed_id):
                        raise ValueError(f"Invalid shared seed ID in {current_path}: {seed_id}")
                    seed = store / seed_id
                    hashes = seed_fingerprints(seed / "results")
                    if seed_id != seed_id_for(hashes) or read_json(seed / "seed_info.json").get("seed_sha256") != hashes:
                        raise ValueError(f"Shared seed files differ from their recorded hashes: {seed}")
                    print(f"[prepare] Reusing 2D seed: {seed}", flush=True)
                    return seed
            # A directly supplied preparation directory can contain a legacy seed.
            elif (store / "results").is_dir():
                source = store / "results"

        if source is not None:
            hashes = seed_fingerprints(source)
            if (store / seed_id_for(hashes)).is_dir():
                return publish_seed(store, None, config, hashes, source)
            with tempfile.TemporaryDirectory(prefix=".import-", dir=store) as temporary:
                stage = Path(temporary) / "seed"
                results = stage / "results"
                results.mkdir(parents=True)
                for name in SEED_FILES:
                    shutil.copy2(source / name, results / name)
                if seed_fingerprints(results) != hashes:
                    raise ValueError(f"2D seed changed during import: {source}")
                return publish_seed(store, stage, config, hashes, source)

        # Keep the tool logs and scratch files when preparation fails.
        build = Path(tempfile.mkdtemp(prefix=".build-", dir=store))
        prepare_macro_inventory(config, build, rebuild_seed=True, allow_empty=True)
        hashes = seed_fingerprints(build / "results")
        stage = build / "snapshot"
        (stage / "results").mkdir(parents=True)
        for name in SEED_FILES:
            (build / "results" / name).rename(stage / "results" / name)
        for name in ("seed_info.json", "macro_names.tsv", "logs", "prepare.log"):
            if (build / name).exists():
                (build / name).rename(stage / name)
        seed = publish_seed(store, stage, config, hashes)
        shutil.rmtree(build)
        return seed


def record_seed_macros(seed, masters):
    """Check the shared inventory, or record it after the first graph export."""
    with preparation_lifecycle_lock(seed.parent):
        inventory = seed / "macro_names.tsv"
        if inventory.is_file():
            if read_macro_inventory(inventory, allow_empty=True) != masters:
                raise ValueError(f"Partition graph macro inventory differs from shared seed {seed}")
        else:
            write_if_changed(inventory, tsv_text([["instance_name", "master_name"], *sorted(masters.items())]))


def seed_reference(seed, method_dir):
    return {"seed_id": seed.name, "seed_directory": os.path.relpath(seed, method_dir)}


def method_seed(method_dir):
    """Resolve a generated method's seed, including a legacy private preparation."""
    sweep = method_dir / "sweep.json"
    archive = method_dir / "candidates.json"
    if sweep.is_file():
        metadata = read_json(sweep)
    elif archive.is_file():
        metadata = read_json(archive).get("run", {})
    else:
        metadata = {}
    if "seed_id" not in metadata and "seed_directory" not in metadata:
        return method_dir / "preparation"
    if not isinstance(metadata.get("seed_id"), str) or not isinstance(metadata.get("seed_directory"), str):
        raise ValueError(f"Incomplete seed reference for {method_dir}")
    seed = (method_dir / metadata["seed_directory"]).resolve()
    if seed.name != metadata["seed_id"] or read_json(seed / "seed_info.json").get("seed_id") != seed.name:
        raise ValueError(f"Seed reference does not match the prepared snapshot for {method_dir}")
    return seed
