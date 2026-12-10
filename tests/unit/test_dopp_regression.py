import csv
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

from partition_algorithms.dopp.regression import (
    predict_top_indices,
    read_selected_costs,
    read_selected_indices,
)
from partition_algorithms.dopp.select_partitions import PartitionSolution


class DoppRegressionTests(unittest.TestCase):
    def test_ranking_uses_only_selected_costs_and_excludes_selected_indices(self):
        indices = [41, 2, 70, 11, 15, 29, 8, 9, 13, 100, 27, 34, 20]
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            selected = directory / "selected.json"
            selected.write_text("[20, 41]", encoding="utf-8")
            labels = directory / "labels.csv"
            with labels.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(["idx", "cost"])
                writer.writerows((index, index) for index in reversed(indices[1:-1]))
                writer.writerows([(20, 13), (41, 1)])
            costs = read_selected_costs(labels, read_selected_indices(selected))

        self.assertEqual(costs, {41: 1, 20: 13})
        solutions = [PartitionSolution(index, Path(f"s{index:04d}/partition.txt"), {}) for index in indices]
        features = np.column_stack((np.arange(len(solutions)), np.ones(len(solutions))))
        with patch("partition_algorithms.dopp.regression.extract_feature_matrix", return_value=features):
            self.assertEqual(predict_top_indices(solutions, costs), indices[1:11])

    def test_missing_selected_cost_fails_even_with_other_labels(self):
        with TemporaryDirectory() as temporary:
            labels = Path(temporary) / "labels.csv"
            labels.write_text("idx,cost\n5,1.2\n18,0.9\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, r"missing cost labels for selected indices \[7\]"):
                read_selected_costs(labels, {5, 7})

    def test_diagnosis_compares_predictions_using_only_matched_held_out_labels(self):
        indices = [2, 4, 7, 9, 10]
        solutions = [PartitionSolution(index, Path(f"s{index:04d}/partition.txt"), {}) for index in indices]
        features = np.arange(5).reshape(-1, 1)
        selected_costs = {2: 1, 10: 5}
        measured_costs = {4: 5, 9: 3}
        with patch("partition_algorithms.dopp.regression.extract_feature_matrix", return_value=features):
            with redirect_stderr(StringIO()) as diagnostics:
                predicted = predict_top_indices(solutions, selected_costs, diagnostic_costs=measured_costs)

        self.assertEqual(predicted, [4, 7, 9])
        self.assertIn("Held-out costs available for 2 of 3 candidates", diagnostics.getvalue())
        self.assertIn("Held-out accuracy (2 candidates)  MAE 2", diagnostics.getvalue())
        self.assertIn("Measured top 2 (index, measured cost)\n   1.    9", diagnostics.getvalue())
        self.assertIn("Predicted top 2 among labeled held-out candidates [4, 9]", diagnostics.getvalue())

    def test_diagnosis_with_selected_labels_only_uses_leave_one_out(self):
        solutions = [PartitionSolution(index, Path(), {}) for index in range(4)]
        features = np.arange(4).reshape(-1, 1)
        with patch("partition_algorithms.dopp.regression.extract_feature_matrix", return_value=features):
            with redirect_stderr(StringIO()) as diagnostics:
                predicted = predict_top_indices(solutions, {0: 1, 3: 4}, diagnostic_costs={})

        self.assertEqual(predicted, [1, 2])
        self.assertIn("Measured top 10 unavailable", diagnostics.getvalue())
        self.assertIn("Leave-one-out accuracy on selected candidates (2 candidates)  MAE 3", diagnostics.getvalue())


if __name__ == "__main__":
    unittest.main()
