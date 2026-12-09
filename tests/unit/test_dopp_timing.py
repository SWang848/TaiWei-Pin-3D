import csv
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from partition_algorithms.artifacts import REPO_ROOT
from partition_algorithms.dopp.partition_features import PartitionFeatures
from partition_algorithms.dopp.sink_capacitance import SeedPinData, _read_timing_paths, timing_criticality


@unittest.skipUnless(shutil.which("openroad"), "OpenROAD is required for the DOPP timing check")
class DoppTimingTests(unittest.TestCase):
    def test_two_clock_net_timing_and_actual_path_connections(self):
        with TemporaryDirectory() as temporary:
            fixture = Path(temporary)
            (fixture / "design.v").write_text(
                """
module test(input din, input other, output y_fast, output y_slow, output y_local, output y_untimed);
wire shared, fanout, fast_internal;
BUF_X1 launch (.A(din), .Z(shared));
BUF_X1 common (.A(shared), .Z(fanout));
BUF_X1 fast (.A(fanout), .Z(fast_internal));
BUF_X1 fast_tail (.A(fast_internal), .Z(y_fast));
BUF_X1 slow (.A(fanout), .Z(y_slow));
BUF_X1 local_buffer (.A(din), .Z(y_local));
BUF_X1 untimed (.A(other), .Z(y_untimed));
endmodule
""",
                encoding="utf-8",
            )
            (fixture / "1_synth.sdc").write_text(
                """
create_clock -name slow_clk -period 4.0
create_clock -name fast_clk -period 2.0
set_input_delay -clock slow_clk -max 0.0 [get_ports din]
set_output_delay -clock fast_clk -max 0.4 [get_ports y_fast]
set_output_delay -clock slow_clk -max 1.5 [get_ports y_slow]
set_output_delay -clock slow_clk -max 0.6 [get_ports y_local]
""",
                encoding="utf-8",
            )
            script = fixture / "export.tcl"
            script.write_text(
                """
set platform $::env(PLATFORM_DIR)
read_lef [file join $platform lef NangateOpenCellLibrary.tech.lef]
read_lef [file join $platform lef NangateOpenCellLibrary.macro.mod.lef]
read_liberty [file join $platform lib NangateOpenCellLibrary_typical.lib]
read_verilog [file join $::env(RESULTS_DIR) design.v]
link_design test
source scripts_openroad/export_dopp_timing.tcl
set block [ord::get_db_block]
set names [dict create]
foreach vertex [concat [$block getBTerms] [$block getInsts]] {
  dict set names $vertex [$vertex getName]
}
write_dopp_timing [file join $::env(RESULTS_DIR) timing.tsv] $block $names
write_dopp_timing_paths [file join $::env(RESULTS_DIR) timing_paths.tsv] $names
""",
                encoding="utf-8",
            )
            platform = REPO_ROOT / "platforms/nangate45"
            result = subprocess.run(
                ["openroad", "-no_init", "-exit", str(script)],
                cwd=REPO_ROOT,
                env={**os.environ, "RESULTS_DIR": str(fixture), "PLATFORM_DIR": str(platform),
                     "SET_RC_TCL": str(platform / "setRC.tcl")},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            with (fixture / "timing.tsv").open(encoding="utf-8", newline="") as handle:
                rows = csv.reader(handle, delimiter="\t")
                next(rows)
                timing = {net: (float(slack), float(period)) for net, slack, period, *_ in rows}

            paths = fixture / "timing_paths.tsv"
            with paths.open(encoding="utf-8", newline="") as handle:
                rows = csv.reader(handle, delimiter="\t")
                next(rows)
                path_rows = {endpoint: (slack, period, cells) for endpoint, _, slack, period, *cells in rows}
            assignments = {
                "launch": 0, "common": 1, "fast": 0, "fast_tail": 1, "slow": 1,
                "local_buffer": 0, "untimed": 0, "din": 1, "other": 1,
                "y_fast": 0, "y_slow": 0, "y_local": 1, "y_untimed": 1,
            }
            vertices = frozenset(assignments)
            path_weights = _read_timing_paths(paths, vertices)

        fast_slack, fast_period = timing["y_fast"]
        slow_slack, slow_period = timing["y_slow"]
        shared_slack, shared_period = timing["shared"]
        self.assertLess(fast_slack, slow_slack)
        self.assertLess(slow_slack / slow_period, fast_slack / fast_period)
        self.assertEqual(shared_period, slow_period)
        self.assertAlmostEqual(shared_slack, slow_slack, delta=1e-15)
        self.assertNotIn("y_untimed", timing)

        self.assertEqual(path_weights.path_count, 3)
        self.assertEqual(path_rows["y_fast"][2], ["launch", "common", "common", "fast", "fast", "fast_tail"])
        self.assertEqual(path_rows["y_slow"][2], ["launch", "common", "common", "slow"])
        self.assertEqual(path_rows["y_local"][2], [])
        weights = {
            endpoint: timing_criticality(float(slack), float(period))
            for endpoint, (slack, period, _) in path_rows.items()
        }
        expected = (3 * weights["y_fast"] + weights["y_slow"]) / sum(weights.values())
        extractor = PartitionFeatures(vertices, (), seed=fixture)
        with patch("partition_algorithms.dopp.partition_features.load_seed_pin_data",
                   return_value=SeedPinData((), {}, timing_path_weights=path_weights)):
            self.assertAlmostEqual(extractor.criticality_weighted_path_crossings(assignments), expected)
            flipped = {vertex: 1 - tier for vertex, tier in assignments.items()}
            self.assertAlmostEqual(extractor.criticality_weighted_path_crossings(flipped), expected)


if __name__ == "__main__":
    unittest.main()
