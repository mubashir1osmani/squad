"""Whole-flight synthetic benchmark: split integrity and held-out comparison."""
from __future__ import annotations

import filecmp
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np

from nn.data import WindowConfig, load_dataset
from nn.rate_benchmark import read_config, score_split
from nn.synthetic_rates import MANOEUVRES, SPLIT_FOR_INDEX, generate

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "rate-benchmark-v1"
CONFIG = ROOT / "configs" / "rate-benchmark-v1.json"


class FixtureTests(unittest.TestCase):
    def test_generator_matches_the_committed_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            copy = Path(directory) / "fixture"
            generate(copy)
            committed = sorted(path.name for path in FIXTURE.iterdir())
            self.assertEqual(committed, sorted(path.name for path in copy.iterdir()))
            for name in committed:
                self.assertTrue(
                    filecmp.cmp(FIXTURE / name, copy / name, shallow=False),
                    name,
                )

    def test_every_manoeuvre_is_split_by_whole_flight(self) -> None:
        manifest = json.loads((FIXTURE / "dataset.json").read_text())
        self.assertEqual(len(manifest["flights"]), len(MANOEUVRES) * len(SPLIT_FOR_INDEX))
        seen = set()
        for flight in manifest["flights"]:
            index = int(flight["id"].rsplit("_", 1)[1])
            self.assertEqual(flight["split"], SPLIT_FOR_INDEX[index])
            self.assertEqual(flight["group_id"], flight["id"])
            self.assertEqual(flight["manoeuvre"], flight["id"].rsplit("_", 1)[0])
            seen.add((flight["manoeuvre"], flight["split"]))
        self.assertEqual(seen, {(kind, split) for kind in MANOEUVRES for split in SPLIT_FOR_INDEX.values()})
        data, audit = load_dataset(FIXTURE / "dataset.json", WindowConfig(**json.loads(CONFIG.read_text())["window"]), include_splits=("train", "validation"))
        self.assertTrue(all(not flight["loaded"] for flight in audit["flights"] if flight["split"] == "test"))
        self.assertEqual(len(data["train"]["x"]), 16 * 388)
        self.assertEqual(len(data["validation"]["x"]), 8 * 388)
        self.assertNotIn("test", data)

    def test_reporting_rule_names_clear_wins_ties_and_losses(self) -> None:
        truth = np.zeros((8, 3))
        manoeuvres = np.array(["square", "chirp", "random", "gentle", "square", "chirp", "random", "gentle"])
        persistence = np.ones((8, 3))
        ridge = np.full((8, 3), 0.5)
        network = ridge.copy()
        network[manoeuvres == "square"] = 0.1
        network[manoeuvres == "gentle"] = 0.9
        report = score_split(
            truth,
            {"persistence": persistence, "ridge": ridge, "network": network},
            manoeuvres,
            0.02,
        )
        comparison = report["comparison"]["by_manoeuvre"]
        self.assertEqual(comparison["square"]["vs_ridge"], "clear_win")
        self.assertEqual(comparison["chirp"]["vs_ridge"], "tie")
        self.assertEqual(comparison["random"]["vs_ridge"], "tie")
        self.assertEqual(comparison["gentle"]["vs_ridge"], "clear_loss")
        self.assertEqual(report["comparison"]["pooled_vs_persistence"], "clear_win")
        _, window = read_config(CONFIG)
        self.assertEqual(window.horizon_us, 50_000)
        self.assertEqual(window.history_steps, 8)


class HeldOutTrainingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from nn.rate_benchmark import evaluate, train

        cls.temp = tempfile.TemporaryDirectory()
        root = Path(cls.temp.name)
        cls.summary = train(FIXTURE / "dataset.json", root / "model", CONFIG)
        cls.model = root / "model"
        cls.report = evaluate(
            FIXTURE / "dataset.json", cls.model, root / "test.json", acknowledge_test=True
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.temp.cleanup()

    def test_training_leaves_the_test_flights_unread(self) -> None:
        metadata = json.loads((self.model / "model.json").read_text())
        self.assertFalse(metadata["test_evaluated_during_training"])
        self.assertEqual(metadata["parameter_count"], 1990)
        self.assertEqual(self.summary["test_evaluated"], False)
        test_flights = [
            flight for flight in metadata["dataset_audit"]["flights"] if flight["split"] == "test"
        ]
        self.assertEqual(len(test_flights), 8)
        self.assertTrue(all(not flight["loaded"] for flight in test_flights))
        with self.assertRaisesRegex(ValueError, "acknowledge_test"):
            from nn.rate_benchmark import evaluate

            evaluate(FIXTURE / "dataset.json", self.model, Path(self.temp.name) / "again.json")

    def test_network_beats_both_baselines_on_the_held_out_flights(self) -> None:
        metrics = self.report["metrics"]
        comparison = metrics["comparison"]
        self.assertEqual(comparison["pooled_vs_persistence"], "clear_win")
        self.assertEqual(comparison["pooled_vs_ridge"], "clear_win")
        self.assertGreater(comparison["pooled_mae_improvement_vs_ridge"], 0.03)
        self.assertGreater(comparison["equal_manoeuvre_mae_improvement_vs_ridge"], 0.03)
        for kind in ("square", "chirp", "gentle"):
            self.assertEqual(comparison["by_manoeuvre"][kind]["vs_persistence"], "clear_win")
            self.assertEqual(comparison["by_manoeuvre"][kind]["vs_ridge"], "clear_win")
        # Random manoeuvres stay inside the predeclared tie band versus ridge.
        self.assertEqual(comparison["by_manoeuvre"]["random"]["vs_ridge"], "tie")
        self.assertEqual(comparison["by_manoeuvre"]["random"]["vs_persistence"], "clear_win")
        pooled = metrics["pooled"]
        self.assertLess(pooled["network"]["rmse"], pooled["ridge"]["rmse"])
        self.assertLess(pooled["network"]["mae"], pooled["persistence"]["mae"])


if __name__ == "__main__":
    unittest.main()
