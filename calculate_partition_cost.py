#!/usr/bin/env python3
"""Print cut_size and area_imbalance for a TaiWei macro partition text file.

    python3 calculate_partition_cost.py macro_partition.txt partition_experiments/<platform>/<case>/sa/

The second input may also be a prepared seed or results directory, an OpenDB
(.odb) file, or an existing SA/Place-MoL graph TSV. OpenDB input requires
OpenROAD on PATH or OPENROAD_EXE.
Physical labels are 0 = upper and 1 = bottom; standard cells stay on bottom.
Uses the SA generator's raw clique-edge cut and absolute area difference (µm²).
"""

import argparse
import csv
from pathlib import Path
import tempfile

import generate_sa_macro_partitions as sa
from partition_algorithms import artifacts as exporter
from partition_algorithms.placemol.opendb_adapter import read_snapshot


def read_partition(partition_file: Path, graph: sa.Graph) -> list[list[int]]:
    by_name = {graph.nodes[node_id].name: node_id for node_id in graph.macro_ids}
    folded = {}
    for name, node_id in by_name.items():
        folded.setdefault(exporter.folded_name(name), []).append(node_id)
    solution = [[], []]
    assigned = set()
    with partition_file.open(encoding="utf-8-sig") as handle:
        for line_no, line in enumerate(handle, 1):
            line = line.strip()
            if not line or line.startswith(("#", "//")):
                continue
            label = f"{partition_file}:{line_no}"
            fields = line.split()
            if len(fields) != 2 or fields[1] not in ("0", "1"):
                raise ValueError(f"{label}: expected MACRO_NAME TIER (0 = upper, 1 = bottom)")
            name = exporter.normalize_name(fields[0])
            if name in by_name:
                node_id = by_name[name]
            else:
                matches = folded.get(exporter.folded_name(name), [])
                if len(matches) != 1:
                    raise ValueError(f"{label}: unknown or ambiguous macro {fields[0]!r}")
                node_id = matches[0]
            if node_id in assigned:
                raise ValueError(f"{label}: duplicate macro {graph.nodes[node_id].name!r}")
            assigned.add(node_id)
            group = sa.UPPER_DIE if fields[1] == "0" else sa.BOTTOM_DIE
            solution[group].append(node_id)
    missing = set(graph.macro_ids) - assigned
    if missing:
        names = ", ".join(sorted(graph.nodes[node_id].name for node_id in missing))
        raise ValueError(f"{partition_file}: missing macros: {names}")
    return solution


def load_graph(source: Path, net_pin_limit: int) -> sa.Graph:
    if net_pin_limit < 2:
        raise ValueError("net_pin_limit must be at least 2")
    if source.is_dir():
        archive = source / "candidates.json"
        metadata = sa.read_cache_metadata(archive).get("run", {})
        if isinstance(metadata, dict) and metadata.get("seed_id"):
            seed_db = exporter.method_seed(source) / "results/2_2_floorplan_io.odb"
            for name in ("sa_graph.tsv", "placemol_graph.tsv"):
                cache = source / "cache" / name
                if (cache.is_file() and metadata.get("graph_sha256") == exporter.file_sha256(cache)
                        and metadata.get("seed_odb_sha256") == exporter.file_sha256(seed_db)):
                    return load_graph(cache, net_pin_limit)
            return load_graph(seed_db, net_pin_limit)
        results = source / "results" if (source / "results").is_dir() else source
        for name in ("sa_graph.tsv", "placemol_graph.tsv", "2_2_floorplan_io.odb"):
            if (results / name).is_file():
                source = results / name
                break
        else:
            raise FileNotFoundError(f"{results}: expected sa_graph.tsv, placemol_graph.tsv, "
                                    "or 2_2_floorplan_io.odb")
    if source.suffix.lower() == ".odb":
        if not source.is_file():
            raise FileNotFoundError(f"Prepared OpenDB database does not exist: {source}")
        # Keep the preparation untouched and capture OpenROAD output in a temporary log.
        with tempfile.TemporaryDirectory(prefix="taiwei-partition-cost-") as temporary:
            directory = Path(temporary)
            return sa.export_graph(source.resolve(), directory / "sa_graph.tsv",
                                   directory / "openroad.log", net_pin_limit=net_pin_limit)
    with source.open(encoding="utf-8") as handle:
        is_placemol = handle.readline().rstrip("\r\n") == "# taiwei-placemol-graph-v1"
    if not is_placemol:
        return sa.graph_construction(source, net_pin_limit=net_pin_limit)
    instances, nets = read_snapshot(source)
    with tempfile.TemporaryDirectory(prefix="taiwei-partition-cost-") as temporary:
        graph_path = Path(temporary) / "sa_graph.tsv"
        with graph_path.open("w", encoding="utf-8", newline="") as handle:
            handle.write("# taiwei-sa-graph-v1\nhierarchy\t/\n")
            writer = csv.writer(handle, delimiter="\t", quoting=csv.QUOTE_NONE, lineterminator="\n")
            for node_id, node in enumerate(instances):
                if node.kind != "port":
                    writer.writerow(("node", node_id, node.name, node.master,
                                     int(node.kind == "macro"), node.width * node.height))
            for pins in nets:
                # IOs count toward the fanout limit, but cannot be SA graph vertices.
                writer.writerow(("net", len(pins),
                                 *(node_id for node_id in pins if instances[node_id].kind != "port")))
        return sa.graph_construction(graph_path, net_pin_limit=net_pin_limit)


def calculate_cost(partition_file: Path, preparation: Path, *, net_pin_limit: int = 10) -> tuple[int, float]:
    graph = load_graph(preparation, net_pin_limit)
    cut_size, area_imbalance, _ = graph.metrics(read_partition(partition_file, graph))
    return cut_size, area_imbalance


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("partition_file", type=Path,
                        help="Text file with one MACRO_NAME TIER row per macro (0 = upper, 1 = bottom)")
    parser.add_argument("preparation", type=Path,
                        help="SA/Place-MoL method directory, prepared seed or results directory, "
                             "OpenDB (.odb), or graph TSV. "
                             "OpenDB input requires OpenROAD.")
    parser.add_argument("--net-pin-limit", type=int, default=10,
                        help="Include nets with fewer than this many pins; match the SA setting (default: 10)")
    args = parser.parse_args(argv)
    try:
        cut_size, area_imbalance = calculate_cost(
            args.partition_file.expanduser(), args.preparation.expanduser(),
            net_pin_limit=args.net_pin_limit,
        )
    except (OSError, ValueError, RuntimeError) as error:
        parser.error(str(error))
    print(cut_size, area_imbalance)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
