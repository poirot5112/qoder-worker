"""Tests for the paired candidate comparison utility."""

import json
import math
import unittest

from qoder_worker.comparison import (
    MAX_CANDIDATES,
    MAX_NAME_LEN,
    MAX_SCENARIOS,
    compare_candidates,
)


def make_scores():
    return {
        "base": {"s1": 10.0, "s2": 20.0, "s3": 30.0, "s4": 40.0},
        "cand": {"s1": 9.0, "s2": 20.0, "s3": 25.0, "s4": 50.0},
    }


class CompareCandidatesTests(unittest.TestCase):
    def test_min_direction_stats(self):
        result = compare_candidates("base", make_scores())
        cand = result["candidates"]["cand"]
        self.assertEqual(cand["count"], 4)
        self.assertEqual(cand["mean"], 26.0)
        self.assertEqual(cand["p95"], 50.0)
        self.assertEqual(cand["worst"], 50.0)
        self.assertEqual((cand["wins"], cand["ties"], cand["losses"]), (2, 1, 1))
        self.assertEqual(cand["mean_improvement"], -1.0)
        self.assertEqual(result["best_by_mean"], "base")

    def test_max_direction_stats(self):
        scores = {"base": {"a": 1.0, "b": 2.0}, "cand": {"a": 2.0, "b": 2.0}}
        result = compare_candidates("base", scores, direction="max")
        cand = result["candidates"]["cand"]
        self.assertEqual((cand["wins"], cand["ties"], cand["losses"]), (1, 1, 0))
        self.assertEqual(cand["mean_improvement"], 0.5)
        self.assertEqual(cand["worst"], 2.0)
        self.assertEqual(cand["p95"], 2.0)
        self.assertEqual(result["best_by_mean"], "cand")

    def test_baseline_self_comparison(self):
        result = compare_candidates("base", make_scores())
        base = result["candidates"]["base"]
        self.assertEqual((base["wins"], base["ties"], base["losses"]), (0, 4, 0))
        self.assertEqual(base["mean_improvement"], 0.0)
        self.assertEqual(base["improvement_ci95"], {"low": 0.0, "high": 0.0})

    def test_interval_brackets_mean_and_is_json_safe(self):
        result = compare_candidates("base", make_scores())
        for stats in result["candidates"].values():
            ci = stats["improvement_ci95"]
            self.assertLessEqual(ci["low"], stats["mean_improvement"])
            self.assertGreaterEqual(ci["high"], stats["mean_improvement"])
        self.assertEqual(json.loads(json.dumps(result)), result)

    def test_single_scenario_has_no_interval(self):
        scores = {"base": {"a": 1.0}, "cand": {"a": 2.0}}
        result = compare_candidates("base", scores)
        self.assertIsNone(result["candidates"]["cand"]["improvement_ci95"])

    def test_development_caution_and_holdout(self):
        dev = compare_candidates("base", make_scores(), split="development")
        self.assertTrue(any("Development-split" in c for c in dev["cautions"]))
        hold = compare_candidates("base", make_scores(), split="holdout")
        self.assertFalse(any("Development-split" in c for c in hold["cautions"]))
        self.assertTrue(hold["limitations"])

    def test_regression_and_tail_cautions(self):
        result = compare_candidates("base", make_scores())
        joined = " ".join(result["cautions"])
        self.assertIn("regresses on 1 of 4", joined)
        self.assertIn("worse tail", joined)

    def test_no_significance_claim_or_auto_approval(self):
        result = compare_candidates("base", make_scores())
        self.assertIn("not a significance test", " ".join(result["limitations"]))
        self.assertNotEqual(result.get("approved"), True)
        self.assertNotIn("significant", " ".join(result["cautions"]))

    def test_invalid_inputs_raise_value_error(self):
        cases = [
            ("missing-base", make_scores(), "min", "development"),
            ("base", make_scores(), "lower", "development"),
            ("base", make_scores(), "min", "train"),
            ("base", make_scores(), None, "development"),
            ("base", make_scores(), "min", None),
            ("", make_scores(), "min", "development"),
            (None, make_scores(), "min", "development"),
            ("base", None, "min", "development"),
            ("base", [], "min", "development"),
            ("base", {"base": {"a": 1.0}}, "min", "development"),
            ("base", {"base": {}, "cand": {}}, "min", "development"),
            ("base", {"base": {"a": 1.0}, "cand": {"b": 1.0}}, "min", "development"),
            ("base", {"base": {"a": 1.0}, "cand": {"a": 1.0, "b": 2.0}}, "min", "development"),
            ("base", {"base": {"a": 1.0}, "cand": {"a": True}}, "min", "development"),
            ("base", {"base": {"a": 1.0}, "cand": {"a": float("nan")}}, "min", "development"),
            ("base", {"base": {"a": 1.0}, "cand": {"a": float("inf")}}, "min", "development"),
            ("base", {"base": {"a": 1.0}, "cand": {"a": "1.0"}}, "min", "development"),
            ("base", {"base": {"a": 1.0}, "cand": None}, "min", "development"),
            ("base", {"base": {"a": 1.0}, "x" * (MAX_NAME_LEN + 1): {"a": 1.0}}, "min", "development"),
            ("base", {"base": {"": 1.0}, "cand": {"": 1.0}}, "min", "development"),
        ]
        for args in cases:
            with self.subTest(args=args), self.assertRaises(ValueError):
                compare_candidates(*args)

    def test_size_bounds(self):
        many = {f"c{i}": {"a": 1.0} for i in range(MAX_CANDIDATES + 1)}
        many["base"] = {"a": 1.0}
        with self.assertRaises(ValueError):
            compare_candidates("base", many)
        big = {sid: 1.0 for sid in (f"s{i}" for i in range(MAX_SCENARIOS + 1))}
        with self.assertRaises(ValueError):
            compare_candidates("base", {"base": big, "cand": dict(big)})
        wide = {f"s{i}": 1.0 for i in range(MAX_SCENARIOS)}
        total = {f"c{i}": dict(wide) for i in range(11)}
        total["base"] = dict(wide)
        with self.assertRaises(ValueError):
            compare_candidates("base", total)

    def test_integer_scores_and_tie_break(self):
        scores = {"base": {"a": 1, "b": 2}, "zeta": {"a": 1, "b": 2}, "alpha": {"a": 1, "b": 2}}
        result = compare_candidates("base", scores)
        self.assertEqual(result["best_by_mean"], "base")
        self.assertTrue(all(math.isfinite(s["mean"]) for s in result["candidates"].values()))
        better = {"base": {"a": 2, "b": 2}, "zeta": {"a": 1, "b": 2}, "alpha": {"a": 1, "b": 2}}
        self.assertEqual(compare_candidates("base", better)["best_by_mean"], "alpha")


if __name__ == "__main__":
    unittest.main()
