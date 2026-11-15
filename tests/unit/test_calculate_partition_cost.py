"""Check partition text costs against hand-counted clique edges and tier areas."""

from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
import calculate_partition_cost as calculator


GRAPH = """# taiwei-sa-graph-v1
hierarchy\t/
node\t0\ttop/group/a\tRAM\t1\t10
node\t1\ttop/group/b\tRAM\t1\t20
node\t2\tlogic\tINV\t0\t4.125
net\t4\t0\t0\t1\t2
net\t2\t0\t1
net\t10\t0\t1
net\t9\t0\t1
"""

PLACEMOL_GRAPH = """# taiwei-placemol-graph-v1
node\t0\ttop/group/a\tRAM\tmacro\t10\t1
node\t1\ttop/group/b\tRAM\tmacro\t20\t1
node\t2\tlogic\tINV\tcell\t4.125\t1
""" + "".join(f"node\t{i}\t@io:{i}\t__IO__\tport\t0\t0\n" for i in range(3, 11)) + """net\t4\t0\t0\t1\t2
net\t2\t0\t1
net\t10\t0\t1\t3\t4\t5\t6\t7\t8\t9\t10
net\t9\t0\t1\t3\t4\t5\t6\t7\t8\t9
net\t2\t0\t3
"""


class CalculatePartitionCostTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.preparation = self.root / "preparation"
        self.results = self.preparation / "results"
        self.results.mkdir(parents=True)
        self.graph_path = self.results / "sa_graph.tsv"
        self.graph_path.write_text(GRAPH)
        self.partition = self.root / "macro_partition.txt"
        self.partition.write_text("top/group/a 0\ntop/group/b 1\n")

    def test_all_tier_assignments_include_fixed_standard_cell_area(self):
        # Repeated pins give parallel edges; exactly ten pins excludes a net.
        # All upper still cuts the three edges to the fixed bottom standard cell.
        expected = {(0, 1): (6, 14.125), (1, 0): (5, 5.875),
                    (1, 1): (0, 34.125), (0, 0): (3, 25.875)}
        for (tier_a, tier_b), cost in expected.items():
            with self.subTest(tier_a=tier_a, tier_b=tier_b):
                self.partition.write_text(f"top/group/a {tier_a}\ntop/group/b {tier_b}\n")
                self.assertEqual(calculator.calculate_cost(self.partition, self.graph_path), cost)

    def test_preparation_results_and_graph_file_inputs(self):
        for source in (self.preparation, self.results, self.graph_path):
            with self.subTest(source=source):
                self.assertEqual(calculator.calculate_cost(self.partition, source), (6, 14.125))

    def test_placemol_preparation_keeps_sa_costs_and_excludes_io_vertices(self):
        self.graph_path.unlink()
        snapshot = self.results / "placemol_graph.tsv"
        snapshot.write_text(PLACEMOL_GRAPH)
        for source in (self.preparation, self.results, snapshot):
            with self.subTest(source=source):
                self.assertEqual(calculator.calculate_cost(self.partition, source), (6, 14.125))
        for limit, expected_cut in ((9, 5), (10, 6), (11, 7)):
            with self.subTest(limit=limit):
                self.assertEqual(calculator.calculate_cost(
                    self.partition, self.preparation, net_pin_limit=limit,
                ), (expected_cut, 14.125))
        result = self.run_cli(self.partition, self.preparation)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "6 14.125\n")
        self.assertEqual(result.stderr, "")
        self.assertFalse(self.graph_path.exists())

    @unittest.skipUnless(shutil.which("tclsh"), "Tcl is needed to exercise OpenDB graph export")
    def test_odb_fallback_uses_the_existing_exporter_without_changing_preparation(self):
        self.graph_path.unlink()
        database = self.results / "2_2_floorplan_io.odb"
        database.write_text("fixture seed\n")
        self.partition.write_text("top/group/a 1\ntop/group/b 0\ntop/other/c 1\n")
        openroad = self.root / "openroad"
        openroad.write_text(
            f'#!/bin/sh\nexec "{shutil.which("tclsh")}" "{REPO / "tests/unit/fixtures/sa_opendb.tcl"}" "$@"\n'
        )
        openroad.chmod(0o755)
        with mock.patch.dict(os.environ, {"OPENROAD_EXE": str(openroad)}):
            for source in (self.preparation, self.results, database):
                with self.subTest(source=source):
                    result = self.run_cli(self.partition, source)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, "5 256.0\n")
                    self.assertEqual(result.stderr, "")
        self.assertFalse(self.graph_path.exists())

    def test_odb_export_failure_reports_an_error_without_numeric_output(self):
        database = self.results / "2_2_floorplan_io.odb"
        database.write_text("fixture seed\n")
        openroad = self.root / "openroad"
        openroad.write_text("#!/bin/sh\nexit 1\n")
        openroad.chmod(0o755)
        with mock.patch.dict(os.environ, {"OPENROAD_EXE": str(openroad)}):
            result = self.run_cli(self.partition, database)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("OpenDB graph export failed", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_comments_escaped_names_and_flattened_aliases(self):
        self.partition.write_text("\ufeff# Physical labels\n\n// comment\n"
                                  + r"\top\/group\/a 0" + "\ntop_group_b 1\n")
        self.assertEqual(calculator.calculate_cost(self.partition, self.graph_path), (6, 14.125))

    def test_ambiguous_aliases_are_rejected_and_exact_names_take_priority(self):
        self.graph_path.write_text(GRAPH.replace(
            "net\t4", "node\t3\ttop_group/a\tRAM\t1\t1\nnet\t4", 1,
        ))
        self.partition.write_text("top_group_a 0\ntop/group/b 1\ntop_group/a 1\n")
        with self.assertRaisesRegex(ValueError, "unknown or ambiguous macro"):
            calculator.calculate_cost(self.partition, self.graph_path)
        self.partition.write_text("top/group/a 0\ntop/group/b 1\ntop_group/a 1\n")
        self.assertEqual(calculator.calculate_cost(self.partition, self.graph_path), (6, 15.125))

    def test_invalid_assignments_fail_instead_of_producing_partial_costs(self):
        cases = (
            ("", "missing macros"),
            ("top/group/a 0\n", "missing macros"),
            ("top/group/a 0\ntop/group/a 1\n", "duplicate macro"),
            ("top/group/a 0\ntop_group_a 1\n", "duplicate macro"),
            ("unknown 0\n", "unknown or ambiguous macro"),
            ("logic 0\n", "unknown or ambiguous macro"),
            ("top/group/a 2\n", "expected MACRO_NAME TIER"),
            ("top/group/a\n", "expected MACRO_NAME TIER"),
            ("top/group/a 0 extra\n", "expected MACRO_NAME TIER"),
        )
        for text, message in cases:
            with self.subTest(text=text):
                self.partition.write_text(text)
                with self.assertRaisesRegex(ValueError, message):
                    calculator.calculate_cost(self.partition, self.graph_path)

    def test_net_pin_limit_matches_the_generator_setting(self):
        for limit, expected_cut in ((9, 5), (10, 6), (11, 7)):
            with self.subTest(limit=limit):
                self.assertEqual(calculator.calculate_cost(
                    self.partition, self.graph_path, net_pin_limit=limit,
                ), (expected_cut, 14.125))

    def run_cli(self, *arguments):
        return subprocess.run(
            [sys.executable, str(REPO / "calculate_partition_cost.py"), *map(str, arguments)],
            cwd=self.root, text=True, capture_output=True, check=False,
        )

    def test_cli_prints_only_the_two_cost_numbers(self):
        result = self.run_cli(self.partition, self.preparation)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "6 14.125\n")
        self.assertEqual(result.stderr, "")

    def test_cli_errors_have_no_numeric_output(self):
        for arguments in ((self.partition, self.root / "missing.tsv"),
                          (self.root / "missing.txt", self.graph_path),
                          (self.partition, self.graph_path, "--net-pin-limit", 1)):
            with self.subTest(arguments=arguments):
                result = self.run_cli(*arguments)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("error:", result.stderr)
                self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
