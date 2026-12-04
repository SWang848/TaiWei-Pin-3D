"""Verify partition artifact handling shared by the active generators."""

import csv
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from partition_algorithms import artifacts as generator


REPO = Path(__file__).resolve().parents[2]


class MacroArtifactTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.candidates = Path(temporary.name) / "candidates.json"
        self.records = {
            "(37, 21)": {"cost": [1232, 1501102.2609214783], "solution": [["top_a"], ["top_b"]]},
            "(9, 1)": {"cost": [900, 123.5], "solution": [["top_b"], ["top_a"]]},
        }
        self.masters = {"top/a": "RAM", "top/b": "RAM"}
        self.write_candidates()

    def write_candidates(self):
        self.candidates.write_text(json.dumps({"pareto_archive": {"solutions": self.records}}))

    def test_exported_metadata_and_tier_labels(self):
        source = self.candidates.read_bytes()
        files, count = generator.prepare_files(self.candidates, {}, self.masters)
        self.assertEqual(count, 2)
        self.assertEqual(self.candidates.read_bytes(), source)
        with_manifest = list(csv.DictReader(files["manifest.tsv"].splitlines(), delimiter="\t"))
        self.assertEqual([row["source_key"] for row in with_manifest], list(self.records))
        for index, (key, record) in enumerate(self.records.items()):
            solution_id = f"s{index:04d}"
            row = with_manifest[index]
            self.assertEqual(json.loads(files[row["metadata_file"]]), {
                "solution_id": solution_id, "source_index": index, "source_key": key, "cost": record["cost"],
            })
            assignments = dict(line.split() for line in files[row["partition_file"]].splitlines()
                               if not line.startswith("#"))
            self.assertEqual(assignments, {
                name.replace("_", "/"): str(1 - group)
                for group, names in enumerate(record["solution"]) for name in names
            })

    def test_missing_or_duplicate_macro_is_rejected(self):
        for groups, message in (([["top_a"], []], "missing macros"),
                                ([["top_a"], ["top_a", "top_b"]], "assigned more than once")):
            with self.subTest(groups=groups):
                self.records["(9, 1)"]["solution"] = groups
                self.write_candidates()
                with self.assertRaisesRegex(ValueError, message):
                    generator.prepare_files(self.candidates, {}, self.masters)

    def test_ambiguous_flattened_names_are_rejected(self):
        self.records["(37, 21)"]["solution"] = [["top_a_b"], ["top_a/b"]]
        self.write_candidates()
        masters = {"top/a_b": "RAM", "top_a/b": "RAM"}
        with self.assertRaisesRegex(ValueError, "unknown or ambiguous macro"):
            generator.prepare_files(self.candidates, {}, masters)

    def test_nonfinite_and_boolean_costs_are_rejected(self):
        for value in (float("inf"), float("nan"), True):
            with self.subTest(value=value):
                self.records["(37, 21)"]["cost"] = [1232, value]
                self.write_candidates()
                with self.assertRaises(ValueError):
                    generator.read_candidate_records(self.candidates)

    def test_duplicate_archive_keys_are_rejected(self):
        self.candidates.write_text('{"pareto_archive": {"solutions": {}, "solutions": {}}}')
        with self.assertRaisesRegex(ValueError, "Duplicate JSON key"):
            generator.read_candidate_records(self.candidates)


class FreshDesignPreparationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name) / "repo"
        self.case = self.repo / "partition_experiments_sa/new_platform/new_case"
        self.case.mkdir(parents=True)
        self.preparation = self.case / "preparation"
        self.config = self.repo / "designs/new_platform/new_case/config2d.mk"
        self.config.parent.mkdir(parents=True)
        self.config.write_text("export DESIGN_NAME = new_case\nexport PLATFORM = test2d\n")
        root_patch = mock.patch.object(generator, "REPO_ROOT", self.repo)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        self.commands = []

    def successful_make(self, command, **kwargs):
        self.commands.append(command)
        self.assertEqual(command[-3:], ["ord-synth", "ord-preplace", "ord-export-macro-names"])
        self.assertIn("ord-check-macro-tools", command)
        self.assertNotIn("ord-tier-partition", command)
        self.assertNotIn("ord-3d-flow-2dpart", command)
        values = dict(arg.split("=", 1) for arg in command if "=" in arg)
        preparation = Path(values["WORK_HOME"])
        for variable, directory in (("RESULTS_DIR", "results"), ("LOG_DIR", "logs"),
                                    ("OBJECTS_DIR", "objects"), ("REPORTS_DIR", "reports")):
            self.assertEqual(Path(values[variable]), preparation / directory)
            Path(values[variable]).mkdir(parents=True, exist_ok=True)
        self.assertEqual(values["MACRO_PARTITION_FILE"], "")
        for name in ("1_synth.sdc", "2_2_floorplan_io.odb", "2_2_floorplan_io.def", "2_2_floorplan_io.v"):
            (Path(values["RESULTS_DIR"]) / name).write_text("mock 2D tool output\n")
        Path(values["MACRO_NAMES_FILE"]).write_text(
            "instance_name\tmaster_name\ntop/a\tNEW_SRAM_A\ntop/b\tNEW_SRAM_B\n"
        )
        kwargs["stdout"].write("mock synthesis, floorplan, IO and OpenDB export complete\n")
        return subprocess.CompletedProcess(command, 0)

    def test_fresh_seed_is_cached_and_rebuild_flag_runs_preparation_again(self):
        with mock.patch.object(generator.subprocess, "run", side_effect=self.successful_make):
            masters = generator.prepare_macro_inventory(self.config, self.preparation)
            self.assertEqual(masters, {"top/a": "NEW_SRAM_A", "top/b": "NEW_SRAM_B"})
            self.assertEqual(generator.prepare_macro_inventory(self.config, self.preparation), masters)
            self.assertEqual(len(self.commands), 1)
            generator.prepare_macro_inventory(self.config, self.preparation, rebuild_seed=True)
        self.assertEqual(len(self.commands), 2)
        self.assertFalse((self.repo / "results").exists())

    def test_config_or_inventory_change_invalidates_the_cache(self):
        with mock.patch.object(generator.subprocess, "run", side_effect=self.successful_make):
            generator.prepare_macro_inventory(self.config, self.preparation)
            self.config.write_text("export DESIGN_NAME = changed\n")
            generator.prepare_macro_inventory(self.config, self.preparation)
            (self.preparation / "macro_names.tsv").write_text("stale inventory")
            generator.prepare_macro_inventory(self.config, self.preparation)
        self.assertEqual(len(self.commands), 3)

    def test_failed_preparation_keeps_log_and_retries(self):
        def failed_make(command, **kwargs):
            kwargs["stdout"].write("tool failed\n")
            return subprocess.CompletedProcess(command, 1)

        with mock.patch.object(generator.subprocess, "run", side_effect=failed_make):
            with self.assertRaisesRegex(RuntimeError, "tool failed"):
                generator.prepare_macro_inventory(self.config, self.preparation)
        self.assertIn("tool failed", (self.preparation / "prepare.log").read_text())
        with mock.patch.object(generator.subprocess, "run", side_effect=self.successful_make):
            generator.prepare_macro_inventory(self.config, self.preparation)
        self.assertEqual(len(self.commands), 1)

    def test_shared_preparation_preserves_previously_pinned_seed(self):
        with mock.patch.object(generator.subprocess, "run", side_effect=self.successful_make):
            generator.prepare_macro_inventory(self.config, self.preparation)
        store = self.case / "shared"
        source = self.preparation / "results"
        first = generator.prepare_shared_seed(self.config, store=store, seed_results=source)
        output = self.case / "triton"
        output.mkdir()
        (output / "sweep.json").write_text(json.dumps(generator.seed_reference(first, output)))
        original = (first / "results/1_synth.sdc").read_bytes()
        (source / "1_synth.sdc").write_text("updated\n")
        second = generator.prepare_shared_seed(self.config, store=store, seed_results=source)
        self.assertNotEqual(first, second)
        self.assertEqual(generator.prepare_shared_seed(self.config, store=store), second)
        self.assertEqual(generator.method_seed(output), first)
        self.assertEqual((first / "results/1_synth.sdc").read_bytes(), original)

    def test_lifecycle_lock_remains_effective_after_preparation_is_deleted(self):
        preparation = self.case / "preparation"
        preparation.mkdir()
        lock_path = self.case / ".preparation.lock"
        child = (
            "import fcntl, sys\n"
            "with open(sys.argv[1], 'a') as lock:\n"
            "    try:\n"
            "        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "    except BlockingIOError:\n"
            "        sys.exit(3)\n"
        )
        with generator.preparation_lifecycle_lock(preparation):
            preparation.rmdir()
            result = subprocess.run([sys.executable, "-c", child, str(lock_path)], check=False)
            self.assertEqual(result.returncode, 3)
        result = subprocess.run([sys.executable, "-c", child, str(lock_path)], check=False)
        self.assertEqual(result.returncode, 0)



class LoadedMacroExporterTests(unittest.TestCase):
    def test_tcl_exporter_uses_loaded_instance_names_and_filters_standard_cells(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "2_2_floorplan_io.odb").write_text("mock database")
            output = root / "inventory.tsv"
            script = """
proc read_db {path} {if {![file isfile $path]} {error "missing database"}}
namespace eval ord {}
proc ord::get_db_block {} {return block}
proc block {method} {return {ram logic}}
proc ram {method} {
    if {$method eq "getName"} {return {hier/mem_bank[7]/u_sram}}
    return memory_master
}
proc logic {method} {return core_master}
proc memory_master {method} {
    if {$method eq "getType"} {return BLOCK}
    return CUSTOM_SRAM
}
proc core_master {method} {return CORE}
"""
            script += f"set ::env(RESULTS_DIR) {{{root}}}\n"
            script += f"set ::env(MACRO_NAMES_FILE) {{{output}}}\n"
            script += f"if {{[catch {{source {{{REPO / 'scripts_openroad/export_macro_names.tcl'}}}}} err]}} {{puts stderr $err; exit 1}}\n"
            result = subprocess.run(["tclsh"], input=script, text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(generator.read_macro_inventory(output), {"hier/mem_bank[7]/u_sram": "CUSTOM_SRAM"})



if __name__ == "__main__":
    unittest.main()
