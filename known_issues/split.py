"""Exercise stock uses the same bytes whether collected together or in pieces."""
import unittest

from bench.device import standard_bench


class SplitStock(unittest.TestCase):
    def test_retry_returns_the_same_practice_material(self):
        engine, runner = standard_bench()
        original = runner.issue(8, "practice-retry")
        retry = engine.refetch("practice-retry", at_length=8)
        self.assertEqual(original.material_hex, retry.material_hex)
        self.assertEqual(original.receipt, retry.receipt)

    def test_two_collections_rejoin_the_original_exercise_sheet(self):
        _, one_visit = standard_bench()
        _, two_visits = standard_bench()
        full_sheet = one_visit.issue(8, "whole-sheet").material_hex
        left = two_visits.issue(4, "left-section").material_hex
        right = two_visits.issue(4, "right-section").material_hex
        self.assertEqual(
            left + right,
            full_sheet,
            "A split collection must preserve the same prefabricated sheet.",
        )


if __name__ == "__main__":
    unittest.main()
