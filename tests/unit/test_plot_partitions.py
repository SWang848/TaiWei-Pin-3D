"""Verify candidate/CSV joins, metric rankings, and results-directory plotting."""

from contextlib import redirect_stderr, redirect_stdout
import csv
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
import plot_partitions as plotter


class PlotPartitionsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.candidates_path = self.root / "candidates.json"
        self.records = {}
        self.csv_path = self.root / "partition_ppa.csv"

    def write_candidate(self, key, cut_size, imbalance):
        self.records[str(key)] = {"cost": [cut_size, imbalance]}
        self.candidates_path.write_text(json.dumps({"pareto_archive": {"solutions": self.records}}))

    def write_csv(self, rows):
        with self.csv_path.open("w", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["idx", "wns", "cost"])
            writer.writerows(rows)

    def test_join_uses_candidate_order_not_keys_or_csv_order(self):
        self.write_candidate("(27, 33)", 1500, 250000)
        self.write_candidate("(2, 1):0", 1200, 500000)
        self.write_csv([(1, -0.55, 0.2), (0, -0.75, 0.4)])
        solutions = plotter.load_solutions(self.candidates_path, self.csv_path)
        self.assertEqual(solutions, [
            plotter.Solution(0, 1500, 250000, 0.4, 0.4),
            plotter.Solution(1, 1200, 500000, 0.2, 0.2),
        ])

    def test_rank_is_by_wns_closest_to_zero_and_labels_only_five(self):
        solutions = [plotter.Solution(idx, 100, 200, -0.1 * idx, float(10 - idx))
                     for idx in range(8)]
        ranked = plotter.top_solutions(solutions)
        self.assertEqual([solution.idx for solution in ranked], [0, 1, 2, 3, 4])
        self.assertEqual(plotter.top_solutions(solutions, 0), [])

    def test_rank_compares_distance_to_zero_for_both_signs(self):
        solutions = [plotter.Solution(idx, 100, 200, wns, None)
                     for idx, wns in enumerate((-0.3, 0.1, -0.05, 0.04))]
        self.assertEqual([point.idx for point in plotter.top_solutions(solutions)], [3, 2, 1, 0])

    def test_tied_wns_uses_original_index(self):
        solutions = [plotter.Solution(idx, 100, 200, -0.5, float(10 - idx))
                     for idx in (10, 2, 5)]
        self.assertEqual([point.idx for point in plotter.top_solutions(solutions)], [2, 5, 10])

    def test_pareto_front_uses_proxies_including_candidates_without_ppa(self):
        solutions = [
            plotter.Solution(3, 4, 1, 100, 100),
            plotter.Solution(4, 2, 4, 0, 0),
            plotter.Solution(2, 3, 2, 50, 50),
            plotter.Solution(0, 1, 4, 20, 20),
            plotter.Solution(1, 2, 3, None, None),
            plotter.Solution(5, 3, 3, 0, 0),
        ]
        self.assertEqual([point.idx for point in plotter.pareto_front(solutions)], [0, 1, 2, 3])
        self.assertEqual(plotter.pareto_front([]), [])

    def test_pareto_front_keeps_identical_pairs_and_rejects_dominated_axis_ties(self):
        solutions = [
            plotter.Solution(4, 2, 2, 10, 10),
            plotter.Solution(2, 1, 3, 0, 0),
            plotter.Solution(3, 3, 1, 0, 0),
            plotter.Solution(1, 1, 2, 20, 20),
            plotter.Solution(0, 1, 2, None, None),
        ]
        self.assertEqual([point.idx for point in plotter.pareto_front(solutions)], [0, 1, 3])

    def test_balanced_min_cut_reads_supplied_axes_and_metric_value(self):
        self.assertEqual(plotter.parse_balanced_min_cut([1471, 272491.6, -0.6]),
                         plotter.BalancedMinCut(1471, 272491.6, -0.6))
        self.assertEqual(plotter.parse_balanced_min_cut((0, 0, 0)),
                         plotter.BalancedMinCut(0, 0, 0))
        self.assertIsNone(plotter.parse_balanced_min_cut(None))

    def test_balanced_min_cut_rejects_malformed_and_nonfinite_input(self):
        for values in ([], [1, 2], [1, 2, 3, 4], "1,2,3", [True, 2, 3],
                       [float("nan"), 2, 3], [1, float("inf"), 3], [1, 2, float("nan")]):
            with self.subTest(values=values), self.assertRaisesRegex(ValueError, "balanced min-cut"):
                plotter.parse_balanced_min_cut(values)

    def test_balanced_min_cut_requires_nonnegative_geometry(self):
        for values in ([-1, 2, 3], [1, -2, 3]):
            with self.subTest(values=values), self.assertRaisesRegex(ValueError, "must be nonnegative"):
                plotter.parse_balanced_min_cut(values)

    def test_cli_rejects_invalid_baselines_before_rendering(self):
        self.write_candidate(0, 100, 1000)
        self.write_csv([(0, -0.5, 4)])
        cases = (
            (["--balanced-min-cut", "1", "2"], "expected 3 arguments"),
            (["--balanced-min-cut", "1", "2", "nan"], "expected a finite number"),
            (["--balanced-min-cut", "-1", "2", "3"], "must be nonnegative"),
            (["--metric", "merge", "--balanced-min-cut", "1", "2", "3"],
             "four times in WNS, TNS, rWL, Power order"),
            (["--balanced-min-cut", "1", "2", "3", "--balanced-min-cut", "4", "5", "6"],
             "must be supplied once"),
            (["--metric", "merge", "--baseline", "1", "2", "3", "4", "5"],
             "expected 6 arguments"),
            (["--baseline", "1", "2", "3", "-4", "-0.5", "0.1"],
             "--baseline requires --metric merge"),
            (["--metric", "merge", "--baseline", "1", "2", "3", "nan", "-0.5", "0.1"],
             "expected a finite number"),
            (["--metric", "merge", "--baseline", "-1", "2", "3", "-4", "-0.5", "0.1"],
             "must be nonnegative"),
            (["--metric", "merge", "--baseline", "1", "2", "3", "-4", "-0.5", "0.1",
              "--balanced-min-cut", "1", "2", "3"], "not allowed with argument"),
            (["--balanced-max-cut", "1", "2"], "requires one triple"),
            (["--balanced-max-cut", "1", "2", "nan"], "balanced max-cut metric value"),
            (["--balanced-max-cut", "-1", "2", "3"], "must be nonnegative"),
            (["--metric", "merge", "--balanced-max-cut", "1", "2", "3"],
             "requires six values"),
            (["--metric", "merge", "--balanced-max-cut", "1", "2", "3", "4", "inf", "6"],
             "expected a finite number"),
        )
        for arguments, message in cases:
            with self.subTest(arguments=arguments), redirect_stderr(io.StringIO()) as error:
                with self.assertRaises(SystemExit) as exit_status:
                    plotter.main([str(self.root), *arguments])
                self.assertEqual(exit_status.exception.code, 2)
                self.assertIn(message, error.getvalue())

    def test_cli_rejects_invalid_named_baselines_before_rendering(self):
        self.write_candidate(0, 100, 1000)
        self.write_csv([(0, -0.5, 4)])
        for option in ("--mincut", "--maxcut", "--gnncut"):
            cases = (
                ([option, "1", "2"], "requires one triple"),
                ([option, "1", "2", "nan"], "expected a finite number"),
                ([option, "-1", "2", "3"], "must be nonnegative"),
                (["--metric", "merge", option, "1", "2", "3"], "requires six values"),
                (["--metric", "merge", option, "1", "2", "3", "nan", "5", "6"],
                 "expected a finite number"),
                ([option, "1", "2", "3", option, "4", "5", "6"], "requires one triple"),
            )
            for arguments, message in cases:
                with self.subTest(arguments=arguments), redirect_stderr(io.StringIO()) as error:
                    with self.assertRaises(SystemExit) as exit_status:
                        plotter.main([str(self.root), *arguments])
                    self.assertEqual(exit_status.exception.code, 2)
                    self.assertIn(message, error.getvalue())
        for legacy in ("--baseline", "--balanced-min-cut"):
            values = ["1", "2", "3", "4", "5", "6"] if legacy == "--baseline" else ["1", "2", "3"]
            with self.subTest(legacy=legacy), redirect_stderr(io.StringIO()) as error:
                with self.assertRaises(SystemExit) as exit_status:
                    plotter.main([str(self.root), "--metric", "merge", "--mincut",
                                  "1", "2", "3", "4", "5", "6", legacy, *values])
                self.assertEqual(exit_status.exception.code, 2)
                self.assertIn("not allowed with argument", error.getvalue())

    def test_missing_csv_or_wns_keeps_geometry_but_cannot_rank(self):
        for idx in range(4):
            self.write_candidate(idx, idx, 1000 + idx)
        self.write_csv([(0, "", ""), (1, -0.5, ""), (2, 0, 0)])
        solutions = plotter.load_solutions(self.candidates_path, self.csv_path, metric="wns")
        self.assertEqual(len(solutions), 4)
        self.assertIsNone(solutions[0].value)
        self.assertIsNone(solutions[3].value)
        self.assertEqual([point.idx for point in plotter.top_solutions(solutions)], [2, 1])

    def test_cli_rejects_invalid_metric_limits_before_rendering(self):
        self.write_candidate(0, 100, 1000)
        self.write_csv([(0, -0.5, 4)])
        cases = (
            (["--metric", "merge", "--max-cost", "1", "2", "3"],
             "four values in rWL, TNS, WNS, Power order"),
            (["--max-cost", "1", "2", "3", "4"], "requires one value"),
            (["--max-cost", "nan"], "must be finite"),
            (["--max-cost", "0"], "must be positive"),
            (["--metric", "merge", "--max-cost", "100", "-2", "-1", "-0.1"],
             "must be positive"),
        )
        for arguments, message in cases:
            with self.subTest(arguments=arguments), redirect_stderr(io.StringIO()) as error:
                with self.assertRaises(SystemExit) as exit_status:
                    plotter.main([str(self.root), *arguments])
                self.assertEqual(exit_status.exception.code, 2)
                self.assertIn(message, error.getvalue())

    def test_numeric_and_s_prefixed_csv_indices_are_accepted(self):
        self.write_candidate("first", 1534, 579091.6)
        self.write_candidate("second", 1200, 500000)
        self.write_csv([("s0001", -0.55, 0.3), (0, -0.4, 0.2)])
        solutions = plotter.load_solutions(self.candidates_path, self.csv_path)
        self.assertEqual([point.idx for point in solutions], [0, 1])
        self.assertEqual([point.value for point in solutions], [0.2, 0.3])

    def test_tns_uses_tns_for_colors_ranks_and_missing_values(self):
        for idx in range(3):
            self.write_candidate(idx, 100 + idx, 1000 + idx)
        self.csv_path.write_text("idx,wns,tns,cost\n0,-0.1,-100,0.1\n1,-0.8,-1,0.2\n2,-0.01,,0.3\n")
        solutions = plotter.load_solutions(self.candidates_path, self.csv_path, metric="tns")
        self.assertEqual([point.value for point in solutions], [-100, -1, None])
        self.assertEqual([point.idx for point in plotter.top_solutions(solutions)], [1, 0])

    def test_tns_mode_does_not_require_wns_or_cost_columns(self):
        self.csv_path.write_text("idx,tns\n0,-2\n")
        self.assertEqual(plotter.read_metrics(self.csv_path, metric="tns"), {0: (-2, None)})

    def test_tns_mode_rejects_missing_tns_column(self):
        self.write_csv([(0, -0.5, 0.1)])
        with self.assertRaisesRegex(ValueError, "expected idx and tns"):
            plotter.read_metrics(self.csv_path, metric="tns")

    def test_rwl_and_power_read_their_columns_and_rank_lower_values_first(self):
        for idx in range(4):
            self.write_candidate(idx, 100 + idx, 1000 + idx)
        self.csv_path.write_text(
            "idx,wns,after_routing_wirelength,power\n"
            "0,-0.05,3000000,0.15\n1,-0.9,2000000,0.2\n"
            "2,-0.1,,0.1\n3,,0,\n"
        )
        cases = (
            ("rwl", [3000000, 2000000, None, 0], [3, 1, 0]),
            ("power", [0.15, 0.2, 0.1, None], [2, 0, 1]),
        )
        for metric, expected_values, expected_rank in cases:
            with self.subTest(metric=metric):
                solutions = plotter.load_solutions(self.candidates_path, self.csv_path, metric=metric)
                self.assertEqual([point.value for point in solutions], expected_values)
                self.assertEqual([point.idx for point in plotter.top_solutions(solutions)], expected_rank)

    def test_rwl_and_power_reject_missing_metric_columns(self):
        self.write_csv([(0, -0.5, 0.1)])
        for metric, column in (("rwl", "after_routing_wirelength"), ("power", "power")):
            with self.subTest(metric=metric), self.assertRaisesRegex(ValueError, f"expected idx and {column}"):
                plotter.read_metrics(self.csv_path, metric=metric)

    def test_duplicate_csv_indices_are_rejected(self):
        self.write_csv([(2, -0.5, 0.1), ("s0002", -0.6, 0.2)])
        with self.assertRaisesRegex(ValueError, "duplicate partition index 2"):
            plotter.read_metrics(self.csv_path)

    def test_cost_column_is_optional_for_wns_ranking(self):
        self.csv_path.write_text("idx,wns\n0,-0.5\n")
        self.assertEqual(plotter.read_metrics(self.csv_path, metric="wns"), {0: (-0.5, None)})

    def test_missing_wns_column_is_rejected(self):
        self.csv_path.write_text("idx,cost\n0,0.1\n")
        with self.assertRaisesRegex(ValueError, "expected idx and wns"):
            plotter.read_metrics(self.csv_path, metric="wns")

    def test_invalid_wns_cannot_be_used_as_a_color_value(self):
        for invalid in ("NaN", "inf", "broken"):
            with self.subTest(value=invalid):
                self.write_csv([(0, invalid, 0.1)])
                with self.assertRaisesRegex(ValueError, "expected a finite number"):
                    plotter.read_metrics(self.csv_path, metric="wns")

    def test_invalid_geometry_is_rejected(self):
        self.write_candidate(0, -1, 1000)
        self.write_csv([(0, -0.5, 0.1)])
        with self.assertRaisesRegex(ValueError, "must be nonnegative"):
            plotter.load_solutions(self.candidates_path, self.csv_path)

    def test_missing_or_malformed_candidate_archive_is_rejected(self):
        self.write_csv([(0, -0.5, 0.1)])
        for document in ([], {}, {"pareto_archive": []},
                         {"pareto_archive": {"solutions": []}},
                         {"pareto_archive": {"solutions": {}}}):
            with self.subTest(document=document):
                self.candidates_path.write_text(json.dumps(document))
                with self.assertRaisesRegex(ValueError, "expected a nonempty pareto_archive.solutions"):
                    plotter.load_solutions(self.candidates_path, self.csv_path)

    def test_missing_or_malformed_proxy_cost_is_rejected(self):
        self.write_csv([(0, -0.5, 0.1)])
        for record in (None, {}, {"cost": [1]}, {"cost": [1, 2, 3]}):
            with self.subTest(record=record):
                self.candidates_path.write_text(json.dumps({"pareto_archive": {"solutions": {"bad": record}}}))
                with self.assertRaisesRegex(ValueError, r"expected cost=\[cut_size, area_imbalance\]"):
                    plotter.load_solutions(self.candidates_path, self.csv_path)

    def test_nonfinite_and_boolean_proxy_costs_are_rejected(self):
        self.write_csv([(0, -0.5, 0.1)])
        for cut_size, imbalance in ((float("nan"), 1000), (1, float("inf")), (True, 1000)):
            with self.subTest(cut_size=cut_size, imbalance=imbalance):
                self.write_candidate("bad", cut_size, imbalance)
                with self.assertRaisesRegex(ValueError, "expected a finite number"):
                    plotter.load_solutions(self.candidates_path, self.csv_path)

    def test_cli_reports_missing_input_directory_and_files(self):
        cases = ((self.root / "missing", "input directory does not exist"),
                 (self.root, "candidates JSON does not exist"))
        for directory, message in cases:
            with self.subTest(directory=directory), redirect_stderr(io.StringIO()) as error:
                with self.assertRaises(SystemExit) as exit_status:
                    plotter.main([str(directory)])
                self.assertEqual(exit_status.exception.code, 2)
                self.assertIn(message, error.getvalue())
        self.write_candidate(0, 100, 1000)
        with redirect_stderr(io.StringIO()) as error:
            with self.assertRaises(SystemExit) as exit_status:
                plotter.main([str(self.root)])
            self.assertEqual(exit_status.exception.code, 2)
            self.assertIn("PPA CSV does not exist", error.getvalue())


@unittest.skipUnless(importlib.util.find_spec("matplotlib"), "Matplotlib is needed for rendering checks")
class PlotRenderingTests(unittest.TestCase):
    def setUp(self):
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        self.plt = plt
        self.addCleanup(plt.close, "all")

    def sample_data(self, constant=False):
        values = {"wns": (-1.0, -0.5), "tns": (-100.0, -1.0),
                  "rwl": (3000000.0, 2000000.0), "power": (0.2, 0.1)}
        return {
            metric: [plotter.Solution(0, 100, 300, pair[0], None),
                     plotter.Solution(1, 200, 100, pair[0] if constant else pair[1], None),
                     plotter.Solution(2, 300, 200, None, None)]
            for metric, pair in values.items()
        }

    def cost_data(self):
        return [
            plotter.Solution(0, 100, 300, 3.8, 3.8),
            plotter.Solution(1, 200, 100, 4.0, 4.0),
            plotter.Solution(2, 300, 200, 5.0, 5.0),
            plotter.Solution(3, 10000, 10000, 50.0, 50.0),
        ]

    def test_cost_outlier_stays_visible_and_saturates_red(self):
        solutions = self.cost_data()
        fig = plotter.make_plot(solutions, max_cost=5)
        ax = fig.axes[0]
        scatter = ax.collections[0]
        self.assertEqual(scatter.norm.vmin, 3.8)
        self.assertEqual(scatter.norm.vmax, 5.0)
        self.assertEqual(scatter.get_array().tolist(), [3.8, 4.0, 5.0, 50.0])
        self.assertEqual(scatter.get_facecolors()[-1].tolist(), [1, 0, 0, 0.95])
        self.assertEqual([text.get_text() for text in ax.texts], ["1", "2", "3", "4"])
        self.assertEqual([text.get_text() for text in ax.get_legend().get_texts()],
                         ["Top 4 by PPA Cost"])
        self.assertGreater(ax.get_xlim()[1], 10000)
        self.assertEqual(solutions[-1].value, 50.0)

    def test_pareto_triangles_use_proxy_front_and_exclude_dominating_baseline(self):
        from matplotlib.markers import MarkerStyle

        solutions = [
            plotter.Solution(0, 100, 300, 5, 5),
            plotter.Solution(1, 200, 200, 6, 6),
            plotter.Solution(2, 300, 100, 7, 7),
            plotter.Solution(3, 250, 250, 0.1, 0.1),
            plotter.Solution(4, 150, 250, None, None),
        ]
        fig = plotter.make_plot(solutions, pareto=True, max_cost=6,
                                balanced_min_cut=[0, 0, 4])
        ax = fig.axes[0]
        dots, triangles, missing, baseline = ax.collections[:4]
        self.assertEqual(dots.get_offsets().tolist(), [[250, 250]])
        self.assertEqual(triangles.get_offsets().tolist(), [[100, 300], [200, 200], [300, 100]])
        self.assertEqual(triangles.get_array().tolist(), [5, 6, 7])
        self.assertEqual(triangles.get_facecolors()[-1].tolist(), [1, 0, 0, 0.95])
        self.assertIs(triangles.norm, dots.norm)
        marker = MarkerStyle("^")
        expected_path = marker.get_path().transformed(marker.get_transform())
        self.assertEqual(triangles.get_paths()[0].vertices.tolist(), expected_path.vertices.tolist())
        self.assertEqual(missing.get_offsets().tolist(), [[150, 250]])
        self.assertEqual(baseline.get_offsets().tolist(), [[0, 0]])
        self.assertEqual(len(ax.lines), 1)
        self.assertEqual(ax.lines[0].get_linestyle(), ":")
        self.assertEqual(ax.lines[0].get_xydata().tolist(),
                         [[100, 300], [150, 250], [200, 200], [300, 100]])
        self.assertEqual([text.xy for text in ax.texts], [(250, 250), (100, 300), (200, 200), (300, 100)])
        self.assertEqual([text.get_text() for text in ax.get_legend().get_texts()],
                         ["Balanced Min-Cut", "Proxy Pareto Front", "Top 4 by PPA Cost"])

    def test_merge_pareto_front_is_consistent_when_metric_availability_differs(self):
        data = self.sample_data()
        data["tns"][0] = plotter.Solution(0, 100, 300, None, None)
        baselines = {metric: [0, 0, points[1].value] for metric, points in data.items()}
        max_baselines = {metric: [1, 0, points[1].value * 3] for metric, points in data.items()}
        fig = plotter.make_merged_plot(data, pareto=True, balanced_min_cut_by_metric=baselines,
                                       balanced_max_cut_by_metric=max_baselines)
        for ax, metric in zip(fig.axes, plotter.MERGE_METRICS):
            self.assertEqual(ax.lines[0].get_xydata().tolist(), [[100, 300], [200, 100]])
            self.assertIn("Proxy Pareto Front", [text.get_text() for text in ax.get_legend().get_texts()])
            self.assertIn("Balanced Max-Cut", [text.get_text() for text in ax.get_legend().get_texts()])
            diamond = next(collection for collection in ax.collections
                           if collection.get_offsets().tolist() == [[1, 0]])
            self.assertEqual(diamond.get_array().tolist(), [max_baselines[metric][2]])
            self.assertIs(diamond.norm, ax.collections[0].norm)

    def test_min_and_max_cut_markers_share_colors_and_stay_outside_pareto_and_ranks(self):
        from matplotlib.markers import MarkerStyle

        solutions = [plotter.Solution(0, 100, 300, 3, 3), plotter.Solution(1, 200, 100, 4, 4)]
        fig = plotter.make_plot(solutions, pareto=True, max_cost=5,
                                balanced_min_cut=[0, 0, 2], balanced_max_cut=[300, 0, 50])
        ax = fig.axes[0]
        scatter, triangles, star, diamond = ax.collections[:4]
        self.assertEqual(star.get_offsets().tolist(), [[0, 0]])
        self.assertEqual(star.get_array().tolist(), [2])
        self.assertEqual(diamond.get_offsets().tolist(), [[300, 0]])
        self.assertEqual(diamond.get_array().tolist(), [50])
        self.assertEqual(diamond.get_facecolors()[0].tolist(), [1, 0, 0, 0.95])
        self.assertIs(diamond.norm, scatter.norm)
        self.assertIs(star.norm, scatter.norm)
        self.assertEqual((scatter.norm.vmin, scatter.norm.vmax), (2, 5))
        for collection, symbol in ((star, "*"), (diamond, "D")):
            marker = MarkerStyle(symbol)
            expected_path = marker.get_path().transformed(marker.get_transform())
            self.assertEqual(collection.get_paths()[0].vertices.tolist(), expected_path.vertices.tolist())
        self.assertEqual(ax.lines[0].get_xydata().tolist(), [[100, 300], [200, 100]])
        self.assertEqual([text.xy for text in ax.texts], [(100, 300), (200, 100)])
        self.assertEqual([text.get_text() for text in ax.get_legend().get_texts()],
                         ["Balanced Min-Cut", "Balanced Max-Cut", "Proxy Pareto Front", "Top 2 by PPA Cost"])

    def test_external_baseline_uses_supplied_position_value_and_color_scale(self):
        solutions = self.cost_data()
        for position in ([400, 50], [200, 100]):
            with self.subTest(position=position):
                fig = plotter.make_plot(solutions, max_cost=5,
                                        balanced_min_cut=[*position, 2])
                ax = fig.axes[0]
                scatter, star = ax.collections[:2]
                self.assertEqual(scatter.get_array().tolist(), [3.8, 4.0, 5.0, 50.0])
                self.assertEqual(star.get_offsets().tolist(), [position])
                self.assertEqual(star.get_array().tolist(), [2])
                self.assertIs(scatter.norm, star.norm)
                self.assertEqual(scatter.norm.vmin, 2)
                self.assertEqual(scatter.norm.vmax, 5)
                self.assertEqual([text.xy for text in ax.texts], [(100, 300), (200, 100), (300, 200), (10000, 10000)])
                self.assertEqual([text.get_text() for text in ax.get_legend().get_texts()],
                                 ["Balanced Min-Cut", "Top 4 by PPA Cost"])

    def test_external_baseline_can_be_plotted_without_candidate_measurements(self):
        for option, label in (("balanced_min_cut", "Balanced Min-Cut"), ("balanced_max_cut", "Balanced Max-Cut")):
            with self.subTest(option=option):
                fig = plotter.make_plot([plotter.Solution(0, 100, 1000, None, None)],
                                        **{option: [400, 50, 4]})
                ax = fig.axes[0]
                self.assertEqual(ax.collections[1].get_offsets().tolist(), [[400, 50]])
                self.assertEqual(len(ax.texts), 0)
                self.assertEqual([text.get_text() for text in ax.get_legend().get_texts()], [label])

    def test_balanced_cost_outlier_stays_visible_in_red(self):
        solutions = self.cost_data()
        fig = plotter.make_plot(solutions, max_cost=5, balanced_min_cut=[10000, 0, 50])
        ax = fig.axes[0]
        self.assertEqual(ax.collections[0].get_array().tolist(), [3.8, 4.0, 5.0, 50.0])
        self.assertEqual(ax.collections[1].get_offsets().tolist(), [[10000, 0]])
        self.assertEqual(ax.collections[1].get_array().tolist(), [50.0])
        self.assertEqual(ax.collections[1].get_facecolors()[0].tolist(), [1, 0, 0, 0.95])
        self.assertEqual([text.get_text() for text in ax.get_legend().get_texts()],
                         ["Balanced Min-Cut", "Top 4 by PPA Cost"])
        self.assertEqual(ax.collections[0].norm.vmax, 5)
        self.assertGreater(ax.get_xlim()[1], 10000)

    def test_color_limit_handles_all_values_above_it_and_preserves_rankings(self):
        solutions = self.cost_data()
        for options, upper in (({"max_cost": 60}, 60), ({"metric": "power"}, 50)):
            with self.subTest(options=options):
                fig = plotter.make_plot(solutions, **options)
                self.assertEqual(fig.axes[0].collections[0].norm.vmax, upper)
                self.assertEqual(len(fig.axes[0].texts), 4)
        fig = plotter.make_plot(solutions, max_cost=3)
        self.assertEqual(fig.axes[0].collections[0].norm.vmax, 3)
        self.assertEqual(fig.axes[0].collections[0].get_facecolors().tolist(), [[1, 0, 0, 0.95]] * 4)
        self.assertEqual(len(fig.axes[0].texts), 4)
        with self.assertRaisesRegex(ValueError, "no finite PPA Cost values matched"):
            plotter.make_plot([plotter.Solution(0, 100, 1000, None, None)], max_cost=3)

    def test_cost_cli_reports_outliers_and_preserves_input_csv(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            candidates = root / "candidates.json"
            candidate_contents = json.dumps({"pareto_archive": {"solutions": {
                f"candidate-{point.idx}": {"cost": [point.cut_size, point.area_imbalance]}
                for point in self.cost_data()
            }}})
            candidates.write_text(candidate_contents)
            csv_path = root / "partition_ppa.csv"
            contents = "idx,cost\n0,3.8\n1,4\n2,5\n3,50\n"
            csv_path.write_text(contents)
            for threshold, saturated in (("5", 1), ("60", 0)):
                with self.subTest(threshold=threshold), redirect_stdout(io.StringIO()) as output:
                    result = plotter.main([str(root), "--max-cost", threshold,
                                           "--balanced-min-cut", "400", "50", "4",
                                           "--balanced-max-cut", "600", "60", "50"])
                    self.assertEqual(result, 0)
                    self.assertIn("4 plotted", output.getvalue())
                    self.assertEqual(output.getvalue().count("Rank "), 4)
                    self.assertEqual("1 above cost 5 shown in red" in output.getvalue(), bool(saturated))
                    self.assertIn("Balanced Min-Cut: cut_size=400, area_imbalance=50.00, PPA Cost=4",
                                  output.getvalue())
                    self.assertIn("Balanced Max-Cut: cut_size=600, area_imbalance=60.00, PPA Cost=50",
                                  output.getvalue())
                    self.assertNotIn("Balanced Min-Cut: idx=", output.getvalue())
            self.assertEqual(csv_path.read_text(), contents)
            self.assertEqual(candidates.read_text(), candidate_contents)
            self.assertTrue((root / "partition_cost.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))

    def test_pareto_cli_counts_front_candidates_without_ppa_as_visible(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "candidates.json").write_text(json.dumps({"pareto_archive": {"solutions": {
                "missing-front": {"cost": [100, 300]},
                "measured-front": {"cost": [200, 100]},
                "missing-dominated": {"cost": [300, 200]},
            }}}))
            (root / "partition_ppa.csv").write_text("idx,cost\n0,\n1,4\n2,\n")
            with redirect_stdout(io.StringIO()) as output:
                result = plotter.main([str(root), "--pareto"])
            self.assertEqual(result, 0)
            self.assertIn("2 plotted, 1 without PPA Cost omitted", output.getvalue())
            self.assertIn("1 Pareto points without PPA Cost shown in gray", output.getvalue())
            self.assertEqual(output.getvalue().count("Rank "), 1)

    def test_merge_has_four_panels_outer_titles_and_no_colorbars(self):
        baselines = dict(zip(plotter.MERGE_METRICS,
                             ([400, 50, -0.25], [400, 50, -0.5],
                              [400, 50, 1000000], [400, 50, 0.05])))
        fig = plotter.make_merged_plot(self.sample_data(), top_n=2,
                                       balanced_min_cut_by_metric=baselines)
        fig.canvas.draw()
        self.assertEqual(len(fig.axes), 4)
        self.assertEqual({text.get_text() for text in fig.texts}, {"Cut Size", "Area Imbalance"})
        for ax, metric in zip(fig.axes, plotter.MERGE_METRICS):
            self.assertEqual(ax.get_xlabel(), "")
            self.assertEqual(ax.get_ylabel(), "")
            labels = [text.get_text() for text in ax.get_legend().get_texts()]
            self.assertEqual(labels, ["Balanced Min-Cut", f"Top 2 by {plotter.METRICS[metric].label}"])
            self.assertEqual(ax.collections[1].get_offsets().tolist(), [[400, 50]])
            self.assertEqual(ax.collections[1].get_array().tolist(), [baselines[metric][2]])
        self.assertTrue(fig.axes[0].get_shared_x_axes().joined(fig.axes[0], fig.axes[3]))
        self.assertTrue(fig.axes[0].get_shared_y_axes().joined(fig.axes[0], fig.axes[3]))
        self.assertFalse(any(text.get_visible() for text in fig.axes[0].get_xticklabels()))
        self.assertFalse(any(text.get_visible() for text in fig.axes[1].get_yticklabels()))

    def test_merge_preserves_individual_plot_colors_including_constant_metrics(self):
        for constant in (False, True):
            data = self.sample_data(constant)
            merged = plotter.make_merged_plot(data, top_n=2)
            merged.canvas.draw()
            for merged_ax, metric in zip(merged.axes, plotter.MERGE_METRICS):
                with self.subTest(metric=metric, constant=constant):
                    single = plotter.make_plot(data[metric], top_n=2, metric=metric)
                    single.canvas.draw()
                    single_colors = [collection.get_facecolors().tolist()
                                     for collection in single.axes[0].collections]
                    merged_colors = [collection.get_facecolors().tolist()
                                     for collection in merged_ax.collections]
                    self.assertEqual(single_colors, merged_colors)
                    self.plt.close(single)
            self.plt.close(merged)

    def test_merge_limits_saturate_each_metric_and_baseline_without_dropping_points(self):
        data = self.sample_data()
        baselines = {"wns": [400, 50, -0.25], "tns": [400, 50, -2],
                     "rwl": [400, 50, 1000000], "power": [400, 50, 0.2]}
        for sign in (1, -1):
            limits = {"wns": sign * 0.5, "tns": sign * 1,
                      "rwl": 2000000, "power": 0.1}
            fig = plotter.make_merged_plot(data, balanced_min_cut_by_metric=baselines,
                                           max_cost_by_metric=limits)
            for ax, metric in zip(fig.axes, plotter.MERGE_METRICS):
                with self.subTest(metric=metric, sign=sign):
                    scatter = ax.collections[0]
                    values = [point.value for point in data[metric] if point.value is not None]
                    if metric in ("wns", "tns"):
                        values = [abs(value) for value in values]
                    self.assertEqual(scatter.get_array().tolist(), values)
                    self.assertEqual(scatter.get_offsets().tolist(), [[100, 300], [200, 100]])
                    self.assertEqual(scatter.norm.vmax, abs(limits[metric]))
                    self.assertEqual(scatter.get_facecolors()[0].tolist(), [1, 0, 0, 0.95])
                    self.assertNotEqual(scatter.get_facecolors()[1].tolist(), [1, 0, 0, 0.95])
                    self.assertEqual([text.xy for text in ax.texts], [(200, 100), (100, 300)])
                    self.assertEqual([text.get_text() for text in ax.texts], ["1", "2"])
                    labels = [text.get_text() for text in ax.get_legend().get_texts()]
                    self.assertEqual(labels, ["Balanced Min-Cut", f"Top 2 by {plotter.METRICS[metric].label}"])
                    self.assertEqual(ax.collections[1].get_offsets().tolist(), [[400, 50]])
                    if metric in ("tns", "power"):
                        self.assertEqual(ax.collections[1].get_facecolors()[0].tolist(), [1, 0, 0, 0.95])
                    else:
                        self.assertNotEqual(ax.collections[1].get_facecolors()[0].tolist(), [1, 0, 0, 0.95])
            self.plt.close(fig)
        self.assertEqual(data, self.sample_data())

    def test_merge_cli_writes_one_default_png(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "candidates.json").write_text(json.dumps({"pareto_archive": {"solutions": {
                f"candidate-{idx}": {"cost": [100 + idx, 300 - idx]} for idx in range(2)
            }}}))
            csv_path = root / "partition_ppa.csv"
            csv_path.write_text("idx,wns,tns,after_routing_wirelength,power\n"
                                "0,-1,-100,3000000,0.2\n1,-0.5,-1,2000000,0.1\n")
            baselines = ("-0.25", "-0.5", "1000000", "0.05")
            arguments = [str(root), "--metric", "merge"]
            for value in baselines:
                arguments.extend(["--balanced-min-cut", "400", "50", value])
            compact_arguments = [str(root), "--metric", "merge", "--baseline",
                                 "400", "50", "1000000", "-0.5", "-0.25", "0.05"]
            capped_arguments = [*compact_arguments, "--max-cost", "2000000", "-1", "-0.5", "0.1"]
            pareto_arguments = [*capped_arguments, "--pareto"]
            max_values = ("-2", "-200", "4000000", "0.3")
            max_compact_arguments = [*pareto_arguments, "--balanced-max-cut",
                                     "600", "60", "4000000", "-200", "-2", "0.3"]
            max_repeated_arguments = list(pareto_arguments)
            for value in max_values:
                max_repeated_arguments.extend(["--balanced-max-cut", "600", "60", value])
            for baseline_arguments in (arguments, compact_arguments, capped_arguments, pareto_arguments,
                                       max_compact_arguments, max_repeated_arguments):
                with self.subTest(arguments=baseline_arguments), redirect_stdout(io.StringIO()) as output:
                    result = plotter.main(baseline_arguments)
                    self.assertEqual(output.getvalue().count("Balanced Min-Cut:"), 4)
                    self.assertEqual(output.getvalue().count("cut_size=400, area_imbalance=50.00"), 4)
                    for metric, value in zip(plotter.MERGE_METRICS, baselines):
                        self.assertIn(f"{plotter.METRICS[metric].label}={float(value):g}", output.getvalue())
                    if "--balanced-max-cut" in baseline_arguments:
                        self.assertEqual(output.getvalue().count("Balanced Max-Cut:"), 4)
                        self.assertEqual(output.getvalue().count("cut_size=600, area_imbalance=60.00"), 4)
                        for metric, value in zip(plotter.MERGE_METRICS, max_values):
                            self.assertIn(f"{plotter.METRICS[metric].label}={float(value):g}", output.getvalue())
                    if "--max-cost" in baseline_arguments:
                        self.assertEqual(output.getvalue().count("2 plotted"), 4)
                        self.assertEqual(output.getvalue().count("Rank "), 8)
                        self.assertIn("1 above WNS magnitude 0.5 shown in red", output.getvalue())
                        self.assertIn("1 above TNS magnitude 1 shown in red", output.getvalue())
                        self.assertIn("1 above rWL 2e+06 shown in red", output.getvalue())
                        self.assertIn("1 above Power 0.1 shown in red", output.getvalue())
                    self.assertEqual(result, 0)
                    self.assertEqual([path.name for path in root.glob("*.png")], ["partition_merge.png"])
                    self.assertTrue((root / "partition_merge.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))

    def test_named_baselines_cli_plots_each_method_with_its_own_values(self):
        from matplotlib.figure import Figure
        from matplotlib.markers import MarkerStyle

        baseline_data = (
            ("--mincut", "Balanced Min-Cut", "*", [400, 50, 1000000, -0.5, -0.25, 0.05]),
            ("--maxcut", "Balanced Max-Cut", "D", [600, 60, 4000000, -200, -2, 0.3]),
            ("--gnncut", "GNN-cut", "s", [500, 70, 1500000, -1.5, -0.75, 0.15]),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "candidates.json").write_text(json.dumps({"pareto_archive": {"solutions": {
                "candidate": {"cost": [100, 300]},
            }}}))
            (root / "partition_ppa.csv").write_text(
                "idx,wns,tns,after_routing_wirelength,power\n0,-0.5,-1,2000000,0.1\n"
            )
            for metric in ("merge", "wns"):
                groups = [(baseline,) for baseline in baseline_data] + [baseline_data]
                for group in groups:
                    arguments = [str(root), "--metric", metric, "--top-n", "0", "--max-cost"]
                    arguments.extend(["2000000", "1", "0.5", "0.1"] if metric == "merge" else ["0.5"])
                    for option, label, marker, values in group:
                        arguments.extend([option, *map(str, values if metric == "merge" else [*values[:2], values[4]])])
                    with self.subTest(metric=metric, methods=[item[0] for item in group]), \
                            patch.object(Figure, "savefig", autospec=True) as save, \
                            redirect_stdout(io.StringIO()) as output:
                        self.assertEqual(plotter.main(arguments), 0)
                        save.assert_called_once()
                        fig = save.call_args.args[0]
                        metrics = plotter.MERGE_METRICS if metric == "merge" else (metric,)
                        for ax, panel_metric in zip(fig.axes, metrics):
                            labels = [text.get_text() for text in ax.get_legend().get_texts()]
                            self.assertEqual(labels, [baseline[1] for baseline in group])
                            value_index = {"wns": 4, "tns": 3, "rwl": 2, "power": 5}[panel_metric]
                            for collection, (_, label, marker, values) in zip(ax.collections[1:], group):
                                self.assertEqual(collection.get_offsets().tolist(), [values[:2]])
                                value = abs(values[value_index]) if panel_metric in ("wns", "tns") else values[value_index]
                                self.assertEqual(collection.get_array().tolist(), [value])
                                self.assertIs(collection.norm, ax.collections[0].norm)
                                expected = MarkerStyle(marker)
                                expected_path = expected.get_path().transformed(expected.get_transform())
                                self.assertEqual(collection.get_paths()[0].vertices.tolist(), expected_path.vertices.tolist())
                                if label == "Balanced Max-Cut":
                                    self.assertEqual(collection.get_facecolors()[0].tolist(), [1, 0, 0, 0.95])
                        for _, label, _, values in group:
                            self.assertEqual(output.getvalue().count(f"{label}:"), len(metrics))
                            for panel_metric in metrics:
                                value = values[{"wns": 4, "tns": 3, "rwl": 2, "power": 5}[panel_metric]]
                                self.assertIn(f"{plotter.METRICS[panel_metric].label}={value:g}", output.getvalue())


if __name__ == "__main__":
    unittest.main()
