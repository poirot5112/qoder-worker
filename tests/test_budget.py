"""Isolated tests for adaptive trial-budget early stopping. Synthetic data only."""

import unittest

from qoder_worker.budget import decide_trials


class DecideTrialsTests(unittest.TestCase):
    def test_empty_input(self):
        r = decide_trials([])
        self.assertEqual(
            r,
            {
                "completed_trials": 0,
                "stop": False,
                "reason": "no_data",
                "best_trial": None,
                "best_score": None,
            },
        )

    def test_best_so_far_not_last_min(self):
        r = decide_trials([5.0, 2.0, 9.0], direction="min")
        self.assertEqual(r["best_trial"], 2)
        self.assertEqual(r["best_score"], 2.0)
        self.assertEqual(r["completed_trials"], 3)

    def test_direction_max(self):
        r = decide_trials([1.0, 7.0, 3.0], direction="max")
        self.assertEqual(r["best_trial"], 2)
        self.assertEqual(r["best_score"], 7.0)

    def test_tie_keeps_first(self):
        r = decide_trials([2.0, 1.0, 1.0, 1.0])
        self.assertEqual(r["best_trial"], 2)

    def test_patience_stop(self):
        r = decide_trials([1.0, 2.0, 3.0, 4.0], patience=3)
        self.assertTrue(r["stop"])
        self.assertEqual(r["reason"], "patience")

    def test_min_trials_blocks_early_patience(self):
        r = decide_trials([1.0, 2.0, 3.0], min_trials=5, patience=2)
        self.assertFalse(r["stop"])
        self.assertEqual(r["reason"], "continue")
        r = decide_trials([1.0, 2.0, 3.0, 4.0, 5.0], min_trials=5, patience=2)
        self.assertTrue(r["stop"])
        self.assertEqual(r["reason"], "patience")

    def test_improvement_resets_patience(self):
        r = decide_trials([5.0, 6.0, 7.0, 1.0, 8.0, 9.0], patience=3)
        self.assertFalse(r["stop"])

    def test_cumulative_tiny_gains_reset_once(self):
        scores = [1.0, 0.9, 0.8, 0.75]
        r = decide_trials(scores, patience=3, min_delta=0.25)
        self.assertFalse(r["stop"])
        self.assertEqual(r["best_trial"], 4)

    def test_tiny_gains_below_delta_do_not_reset(self):
        r = decide_trials([1.0, 0.99, 0.98, 0.97, 0.96], patience=3, min_delta=0.1)
        self.assertTrue(r["stop"])
        self.assertEqual(r["reason"], "patience")
        self.assertEqual(r["best_score"], 0.96)

    def test_zero_delta_ties_do_not_reset(self):
        r = decide_trials([1.0, 1.0, 1.0, 1.0], patience=3, min_delta=0.0)
        self.assertTrue(r["stop"])

    def test_target_min_and_max(self):
        r = decide_trials([5.0, 2.0], target=2.0, min_trials=10)
        self.assertTrue(r["stop"])
        self.assertEqual(r["reason"], "target")
        r = decide_trials([1.0, 4.0], direction="max", target=3.0)
        self.assertEqual(r["reason"], "target")
        r = decide_trials([5.0, 3.0], target=2.0)
        self.assertFalse(r["stop"])

    def test_max_trials_stop(self):
        r = decide_trials([3.0, 2.0, 1.0], max_trials=3)
        self.assertTrue(r["stop"])
        self.assertEqual(r["reason"], "max_trials")

    def test_max_below_min_wins(self):
        r = decide_trials([3.0, 2.0], min_trials=5, max_trials=2)
        self.assertTrue(r["stop"])
        self.assertEqual(r["reason"], "max_trials")

    def test_max_reason_precedes_target(self):
        r = decide_trials([1.0, 0.5], max_trials=2, target=1.0)
        self.assertEqual(r["reason"], "max_trials")

    def test_no_arbitrary_default_max(self):
        r = decide_trials([float(-i) for i in range(500)])
        self.assertFalse(r["stop"])
        self.assertEqual(r["completed_trials"], 500)
        self.assertEqual(r["best_trial"], 500)

    def test_int_scores_accepted(self):
        r = decide_trials([3, 1, 2])
        self.assertEqual(r["best_score"], 1.0)

    def test_invalid_scores(self):
        for bad in ([True], ["1.0"], [None], [float("nan")], [float("inf")], [float("-inf")]):
            with self.assertRaises((TypeError, ValueError), msg=repr(bad)):
                decide_trials(bad)
        with self.assertRaises(TypeError):
            decide_trials((1.0, 2.0))

    def test_default_patience_is_five(self):
        self.assertFalse(decide_trials([1.0, 2.0, 3.0, 4.0, 5.0])["stop"])
        stopped = decide_trials([1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
        self.assertTrue(stopped["stop"])
        self.assertEqual(stopped["reason"], "patience")

    def test_baseline_anchoring_and_beats_flag(self):
        # Worse than baseline (142.41) counts toward staleness instead of looking like progress.
        r1 = decide_trials([144.92, 142.79], baseline=142.41, min_delta=0.4, patience=3, min_trials=2)
        self.assertFalse(r1["stop"])
        self.assertFalse(r1["beats_baseline"])
        r2 = decide_trials([144.92, 142.79, 142.50], baseline=142.41, min_delta=0.4, patience=3, min_trials=3)
        self.assertTrue(r2["stop"])
        self.assertEqual(r2["reason"], "patience")
        self.assertFalse(r2["beats_baseline"])
        # Beating baseline by >= min_delta resets patience and sets beats_baseline.
        r3 = decide_trials(
            [144.92, 142.79, 141.56, 142.02, 141.56, 144.43],
            baseline=142.41,
            min_delta=0.4,
            patience=5,
            min_trials=5,
        )
        self.assertFalse(r3["stop"])
        self.assertTrue(r3["beats_baseline"])
        self.assertEqual(r3["best_trial"], 3)
        # Max direction baseline.
        rmax = decide_trials([0.7, 0.8, 0.9], direction="max", baseline=0.85, min_delta=0.05)
        self.assertFalse(rmax["stop"])
        self.assertTrue(rmax["beats_baseline"])
        self.assertFalse(decide_trials([], baseline=10.0)["beats_baseline"])

    def test_invalid_options(self):
        cases = [
            {"direction": "up"},
            {"min_trials": 0},
            {"min_trials": True},
            {"min_trials": 2.5},
            {"patience": 0},
            {"max_trials": 0},
            {"max_trials": -1},
            {"min_delta": -0.1},
            {"min_delta": True},
            {"min_delta": float("nan")},
            {"target": float("inf")},
            {"target": "2.0"},
            {"baseline": True},
            {"baseline": float("nan")},
            {"baseline": "10.0"},
        ]
        for kwargs in cases:
            with self.assertRaises((TypeError, ValueError), msg=repr(kwargs)):
                decide_trials([1.0], **kwargs)


if __name__ == "__main__":
    unittest.main()
