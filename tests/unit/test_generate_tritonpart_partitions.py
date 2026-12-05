import csv
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import generate_tritonpart_partitions as sweep


class TritonPartSweepTests(unittest.TestCase):
    def test_default_cli_sweeps_requested_profiles_and_grid(self):
        with patch.object(sweep, "generate", return_value=(Path("test-output"), {
            "run_count": 120, "retained_count": 120, "duplicate_count": 0, "infeasible_count": 0,
        })) as generate:
            sweep.main(["config2d.mk"])

        _, points = generate.call_args.args
        rows = [dict(zip(sweep.PLAN_FIELDS, point)) for point in points]
        self.assertEqual(len({row["configuration_id"] for row in rows}), 120)
        self.assertEqual(len({row["solution_id"] for row in rows}), 120)
        profiles = {
            "P0_mincut": ("false", None, None, None),
            "P1_default": ("true", 1.0, 1.0, 1.0),
            "P2_weak_timing": ("true", 0.25, 0.25, 0.25),
            "P3_net_oriented": ("true", 4.0, 1.0, 1.0),
            "P4_path_oriented": ("true", 1.0, 4.0, 1.0),
            "P5_snaking_oriented": ("true", 1.0, 1.0, 4.0),
        }
        self.assertEqual({(row["timing_profile"], row["balance_constraint"], row["seed"]) for row in rows}, {
            (profile, ub, seed) for profile in profiles for ub in (1, 2, 3, 4, 6) for seed in (1, 2, 3, 4)
        })
        for row in rows:
            self.assertEqual((row["num_parts"], row["base_balance_0"], row["base_balance_1"]), (2, 0.5, 0.5))
            self.assertEqual(tuple(row[key] for key in ("timing_aware", *sweep.TIMING_WEIGHT_FIELDS)),
                             profiles[row["timing_profile"]])

    def test_publish_keeps_first_feasible_bipartition_and_all_run_metrics(self):
        with tempfile.TemporaryDirectory() as temporary:
            stage = Path(temporary) / "sweep"
            assignments_dir = Path(temporary) / "assignments"
            stage.mkdir()
            assignments_dir.mkdir()
            (stage / "vertices.txt").write_text("port\na\nb\nc\n")
            points = sweep.sweep_points(("P0_mincut", "P1_default"), (1, 4), (1,))
            metric_fields = (
                "instances_0", "instances_1", "area_0_um2", "area_1_um2", "area_imbalance_um2",
                "area_ratio_0", "area_ratio_1", "balance_error", "cut_nets", "cut_pin_partition",
                "runtime_seconds",
            )
            raw = ("port 0\na 0\nb 1\nc 1\n", "port 0\na 0\nb 1\nc 1\n",
                   "port 0\na 1\nb 0\nc 1\n", "c 0\nb 0\na 1\nport 1\n")
            records = []
            for point, ratio0, cut_nets, partition_text in zip(points, (0.48, 0.48, 0.51, 0.52), (10, 20, 30, 5), raw):
                (assignments_dir / f"{point[0]}.txt").write_text(partition_text)
                records.append((*point, 1, 2, ratio0 * 100, (1 - ratio0) * 100, 4,
                                ratio0, 1 - ratio0, 0.04, cut_nets, 0, 0.2))
            (stage / "manifest.tsv").write_text(sweep.tsv_text([[*sweep.PLAN_FIELDS, *metric_fields], *records]))

            self.assertEqual(sweep.write_solution_metadata(stage, assignments_dir, points), {
                "run_count": 4, "retained_count": 2, "duplicate_count": 1, "infeasible_count": 1,
            })
            with (stage / "manifest.tsv").open() as handle:
                rows = list(csv.DictReader(handle, delimiter="\t"))
            self.assertEqual([row["retained"] for row in rows], ["False", "True", "True", "False"])
            self.assertEqual(rows[3]["duplicate_of"], points[1][0])
            self.assertEqual(rows[3]["assignment_sha256"], rows[1]["assignment_sha256"])
            self.assertEqual([row["cut_nets"] for row in rows], ["10", "20", "30", "5"])
            self.assertFalse((stage / "runs").exists())
            self.assertEqual({path.parent.name for path in (stage / "solutions").glob("*/partition.txt")},
                             {"s0001", "s0002"})
            for row, partition_text in zip(rows, raw):
                if row["retained"] == "True":
                    self.assertEqual((stage / row["candidate_file"]).read_text(), partition_text)
                    self.assertTrue((stage / row["metadata_file"]).is_file())
                else:
                    self.assertEqual((row["candidate_file"], row["metadata_file"]), ("", ""))
            candidate = json.loads((stage / "solutions/s0001/solution.json").read_text())
            self.assertEqual(candidate["candidate_file"], "solutions/s0001/partition.txt")
            self.assertEqual(candidate["metadata_file"], "solutions/s0001/solution.json")
            self.assertIsNone(candidate["net_timing_factor"])
            self.assertEqual(candidate["runtime_seconds"], 0.2)


if __name__ == "__main__":
    unittest.main()
