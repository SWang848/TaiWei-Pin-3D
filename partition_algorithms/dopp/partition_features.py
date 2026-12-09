"""Compute DOPP features for full TritonPart assignments."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
import csv
from dataclasses import dataclass
from functools import cached_property
import math
from pathlib import Path
import re

from partition_algorithms.artifacts import bipartition_sha256, method_seed


_NETS_HEADER = re.compile(r"\s*NETS\s+(\d+)\s*;\s*")
_CONNECTION = r"\(\s+(\S+)\s+(\S+)(?:\s+\+\s+SYNTHESIZED)?\s+\)"
_NET_CONNECTIONS = re.compile(rf"\s*-\s+\S+((?:\s+{_CONNECTION})*)(?=\s+[+;])")
_SUPPLY_USE = re.compile(r"\+\s+USE\s+(?:POWER|GROUND)(?=\s|;)")


def _read_hyperedges(path: Path, vertices: frozenset[str]) -> Iterator[tuple[str, ...]]:
    """Read signal-net connectivity from the shared OpenROAD seed DEF."""
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            header = _NETS_HEADER.fullmatch(line)
            if header:
                break
        else:
            raise ValueError(f"{path}: missing DEF NETS section")

        expected_count = int(header[1])
        net_count = 0
        record = []
        for line in handle:
            if line.strip() == "END NETS":
                if record or net_count != expected_count:
                    raise ValueError(f"{path}: expected {expected_count} complete nets, read {net_count}")
                return
            if not line.strip():
                continue
            record.append(line)
            if not line.rstrip().endswith(";"):
                continue

            net = "".join(record)
            record.clear()
            net_count += 1
            connections = _NET_CONNECTIONS.match(net)
            if connections is None:
                raise ValueError(f"{path}: invalid DEF connectivity on net {net_count}")
            if _SUPPLY_USE.search(net, connections.end()):
                continue

            endpoints = {pin if inst == "PIN" else inst for inst, pin in re.findall(_CONNECTION, connections[1])}
            endpoints.intersection_update(vertices)
            if len(endpoints) > 1:
                yield tuple(endpoints)

    raise ValueError(f"{path}: missing DEF END NETS marker")


def _read_tier_areas(path: Path) -> dict[str, tuple[float, float]]:
    """Read OpenDB tier area totals keyed by the retained assignment hash."""
    tier_areas = {}
    with path.open(encoding="utf-8", newline="") as handle:
        rows = csv.DictReader(handle, delimiter="\t")
        required_fields = {"retained", "assignment_sha256", "area_0_um2", "area_1_um2"}
        if not required_fields.issubset(rows.fieldnames or ()):
            raise ValueError(f"{path}: missing TritonPart assignment or tier area columns")
        for row in rows:
            if row["retained"] != "True":
                continue
            digest = row["assignment_sha256"]
            try:
                area_0 = float(row["area_0_um2"])
                area_1 = float(row["area_1_um2"])
            except (TypeError, ValueError) as error:
                raise ValueError(f"{path}:{rows.line_num}: invalid tier areas") from error
            if min(area_0, area_1) < 0 or not 0 < area_0 + area_1 < math.inf:
                raise ValueError(f"{path}:{rows.line_num}: expected nonnegative tier areas with a finite positive total")
            if not digest or digest in tier_areas:
                raise ValueError(f"{path}:{rows.line_num}: missing or duplicate retained assignment hash")
            tier_areas[digest] = (area_0, area_1)
    return tier_areas


@dataclass(frozen=True)
class PartitionFeatures:
    vertices: frozenset[str]
    hyperedges: tuple[tuple[str, ...], ...]
    area_manifest: Path | None = None

    @classmethod
    def from_experiment(cls, experiment_dir: Path) -> PartitionFeatures:
        """Load the shared graph once for a TritonPart method directory."""
        vertices_path = experiment_dir / "vertices.txt"
        names = vertices_path.read_text(encoding="utf-8-sig").splitlines()
        vertices = frozenset(names)
        if not vertices or "" in vertices or len(vertices) != len(names):
            raise ValueError(f"{vertices_path}: expected unique, nonempty vertex names")

        seed_def = method_seed(experiment_dir) / "results/2_2_floorplan_io.def"
        return cls(vertices, tuple(_read_hyperedges(seed_def, vertices)), experiment_dir / "manifest.tsv")

    @cached_property
    def _vertex_order(self) -> tuple[str, ...]:
        return tuple(sorted(self.vertices))

    @cached_property
    def _tier_areas(self) -> dict[str, tuple[float, float]]:
        if self.area_manifest is None:
            raise ValueError("a TritonPart manifest is required to compute area imbalance")
        return _read_tier_areas(self.area_manifest)

    def _validate_assignments(self, assignments: Mapping[str, int]) -> None:
        if assignments.keys() != self.vertices:
            missing = len(self.vertices - assignments.keys())
            unexpected = len(assignments.keys() - self.vertices)
            raise ValueError(f"expected full TritonPart assignment ({missing} missing, {unexpected} unexpected)")

    def normalized_cutsize(self, assignments: Mapping[str, int]) -> float:
        """Return the fraction of hyperedges with vertices in different tiers."""
        self._validate_assignments(assignments)
        if not self.hyperedges:
            return 0.0

        cut_count = 0
        for edge in self.hyperedges:
            tier = assignments[edge[0]]
            if any(assignments[vertex] != tier for vertex in edge[1:]):
                cut_count += 1
        return cut_count / len(self.hyperedges)

    def normalized_area_imbalance(self, assignments: Mapping[str, int]) -> float:
        """Return the absolute difference in tier cell areas divided by their sum."""
        self._validate_assignments(assignments)
        digest = bipartition_sha256(assignments, self._vertex_order)
        areas = self._tier_areas.get(digest)
        if areas is None:
            raise ValueError(f"{self.area_manifest}: no tier area totals for this assignment")
        area_0, area_1 = areas
        return abs(area_0 - area_1) / (area_0 + area_1)

    def extract(self, assignments: Mapping[str, int]) -> tuple[float, float]:
        """Return normalized cutsize followed by normalized area imbalance."""
        return self.normalized_cutsize(assignments), self.normalized_area_imbalance(assignments)
