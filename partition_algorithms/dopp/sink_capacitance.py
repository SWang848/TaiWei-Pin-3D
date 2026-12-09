"""Load pin, area and timing data from the shared 2D seed."""

from collections import defaultdict
import csv
from dataclasses import dataclass
import math
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from partition_algorithms.artifacts import REPO_ROOT, read_json, seed_make_command


SinkConnection = tuple[str, str, float]
TimedHyperedge = tuple[tuple[str, ...], float]


@dataclass(frozen=True)
class TimingPathWeights:
    path_count: int = 0
    total_weight: float = 0.0
    connection_weights: tuple[tuple[str, str, float], ...] = ()


@dataclass(frozen=True)
class SeedPinData:
    sink_connections: tuple[SinkConnection, ...]
    cell_pins_and_areas: dict[str, tuple[int, int]]
    timed_hyperedges: tuple[TimedHyperedge, ...] = ()
    timing_path_weights: TimingPathWeights = TimingPathWeights()


def _design_config(seed: Path) -> Path:
    info_path = seed / "seed_info.json"
    source = read_json(info_path).get("design_config")
    if not isinstance(source, str) or not source:
        raise ValueError(f"{info_path}: missing design_config for the seed timing libraries")

    config = Path(source)
    if config.is_file():
        return config.resolve()
    for parent in config.parents:
        if parent.name == "designs":
            relocated = REPO_ROOT / "designs" / config.relative_to(parent)
            if relocated.is_file():
                return relocated
    raise FileNotFoundError(f"{info_path}: design config not found: {config}")


def _read_sink_connections(path: Path, vertices: frozenset[str]) -> tuple[SinkConnection, ...]:
    connections = []
    with path.open(encoding="utf-8", newline="") as handle:
        rows = csv.reader(handle, delimiter="\t", quoting=csv.QUOTE_NONE)
        if next(rows, None) != ["driver", "sink", "capacitance_f"]:
            raise ValueError(f"{path}: expected driver, sink and capacitance_f columns")
        for row in rows:
            try:
                driver, sink, value = row
                capacitance = float(value)
                if driver not in vertices or sink not in vertices or not 0 <= capacitance < math.inf:
                    raise ValueError("unknown vertex or invalid capacitance")
            except ValueError as error:
                raise ValueError(f"{path}:{rows.line_num}: invalid sink pin row") from error
            connections.append((driver, sink, capacitance))
    return tuple(connections)


def _read_cell_pins(path: Path, vertices: frozenset[str]) -> dict[str, tuple[int, int]]:
    cell_data = {}
    with path.open(encoding="utf-8", newline="") as handle:
        rows = csv.reader(handle, delimiter="\t", quoting=csv.QUOTE_NONE)
        if next(rows, None) != ["vertex", "signal_pins", "area_dbu2"]:
            raise ValueError(f"{path}: expected vertex, signal_pins and area_dbu2 columns")
        for row in rows:
            try:
                vertex, pin_count, cell_area = row
                pins, area = int(pin_count), int(cell_area)
                if vertex not in vertices or vertex in cell_data or pins < 0 or area < 0:
                    raise ValueError("unknown or duplicate vertex, or negative pin count or area")
            except ValueError as error:
                raise ValueError(f"{path}:{rows.line_num}: invalid cell pin row") from error
            cell_data[vertex] = (pins, area)
    if len(cell_data) != len(vertices):
        raise ValueError(f"{path}: missing pin counts or areas for {len(vertices) - len(cell_data)} vertices")
    return cell_data


def timing_criticality(slack: float, clock_period: float) -> float:
    """Weight an original setup slack using its clock period and exponent 2."""
    if not math.isfinite(slack) or not 0 < clock_period < math.inf:
        raise ValueError("expected finite setup slack and a positive finite clock period")
    return max(0.0, 1.0 - slack / clock_period) ** 2


def _read_timed_hyperedges(path: Path, vertices: frozenset[str]) -> tuple[TimedHyperedge, ...]:
    hyperedges = []
    nets = set()
    with path.open(encoding="utf-8", newline="") as handle:
        rows = csv.reader(handle, delimiter="\t", quoting=csv.QUOTE_NONE)
        if next(rows, None) != ["net", "setup_slack_s", "clock_period_s", "vertices"]:
            raise ValueError(f"{path}: expected net, setup slack, clock period and vertices")
        for row in rows:
            try:
                net, slack, period, *endpoints = row
                if (not net or net in nets or len(endpoints) < 2
                        or len(set(endpoints)) != len(endpoints) or not vertices.issuperset(endpoints)):
                    raise ValueError("duplicate net or invalid hyperedge vertices")
                weight = timing_criticality(float(slack), float(period))
            except (OverflowError, ValueError) as error:
                raise ValueError(f"{path}:{rows.line_num}: invalid timed hyperedge") from error
            nets.add(net)
            hyperedges.append((tuple(endpoints), weight))
    return tuple(hyperedges)


def _read_timing_paths(path: Path, vertices: frozenset[str]) -> TimingPathWeights:
    path_weights = {}
    connection_weights = defaultdict(float)
    with path.open(encoding="utf-8", newline="") as handle:
        rows = csv.reader(handle, delimiter="\t", quoting=csv.QUOTE_NONE)
        header = ["endpoint", "capture_clock", "setup_slack_s", "clock_period_s", "cell_connections"]
        if next(rows, None) != header:
            raise ValueError(f"{path}: expected endpoint, capture clock, setup slack, period and cell connections")
        for row in rows:
            try:
                endpoint, clock, slack, period, *cells = row
                key = (endpoint, clock)
                if not endpoint or not clock or key in path_weights or not vertices.issuperset(cells):
                    raise ValueError("duplicate or invalid endpoint, clock or cell names")
                weight = timing_criticality(float(slack), float(period))
                path_weights[key] = weight
                # Each connection occurrence adds its path's weight. The
                # denominator counts the path once, including paths without hops.
                for driver, sink in zip(cells[::2], cells[1::2], strict=True):
                    if driver == sink:
                        raise ValueError("expected a connection between distinct cells")
                    connection_weights[driver, sink] += weight
            except (OverflowError, ValueError) as error:
                raise ValueError(f"{path}:{rows.line_num}: invalid timing path") from error
    return TimingPathWeights(
        len(path_weights),
        math.fsum(path_weights.values()),
        tuple((driver, sink, weight) for (driver, sink), weight in connection_weights.items()),
    )


def load_seed_pin_data(seed: Path, vertices: frozenset[str]) -> SeedPinData:
    """Run OpenROAD once for the seed's pin, area and setup timing data."""
    config = _design_config(seed)
    with TemporaryDirectory(prefix="taiwei-dopp-sink-") as temporary:
        directory = Path(temporary)
        vertex_path = directory / "vertices.txt"
        sink_path = directory / "sink_capacitance.tsv"
        cell_path = directory / "cell_pins.tsv"
        timing_path = directory / "timing.tsv"
        timing_paths_path = directory / "timing_paths.tsv"
        vertex_path.write_text("\n".join(sorted(vertices)) + "\n", encoding="utf-8")
        command = seed_make_command(config, directory, "dopp_sink_capacitance", results_dir=seed / "results")
        command.extend(["NUM_CORES=1", "ord-export-dopp-sink-capacitance"])
        environment = {
            **os.environ,
            "DOPP_VERTICES_FILE": str(vertex_path),
            "DOPP_SINK_CAPACITANCE_FILE": str(sink_path),
            "DOPP_CELL_PINS_FILE": str(cell_path),
            "DOPP_TIMING_FILE": str(timing_path),
            "DOPP_TIMING_PATHS_FILE": str(timing_paths_path),
        }
        result = subprocess.run(command, cwd=REPO_ROOT, env=environment, check=False,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
        outputs = (sink_path, cell_path, timing_path, timing_paths_path)
        if result.returncode or not all(path.is_file() for path in outputs):
            tail = "\n".join(result.stdout.splitlines()[-15:])
            raise RuntimeError(f"Could not export DOPP data from {seed} (make exit {result.returncode}).\n{tail}")
        return SeedPinData(
            _read_sink_connections(sink_path, vertices),
            _read_cell_pins(cell_path, vertices),
            _read_timed_hyperedges(timing_path, vertices),
            _read_timing_paths(timing_paths_path, vertices),
        )
