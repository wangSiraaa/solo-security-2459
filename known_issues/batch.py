"""Replaying the original order list starts before its first collection."""
import unittest

from bench.device import run_narrative, standard_bench


def transcript():
    engine, runner = standard_bench()
    return {stage["step"]: stage for stage in run_narrative(engine, runner)}


class OriginalBatch(unittest.TestCase):
    def test_remaining_capacity_is_still_based_on_the_current_stock(self):
        same_source = transcript()["2_same_source_rewalk"]
        self.assertEqual(same_source["issuable_now"], 1)

    def test_source_change_replays_the_original_batch_without_prior_debits(self):
        same_source = transcript()["2_same_source_rewalk"]
        original_source = same_source["three_order_batch_original_decls"]
        collapsed_source = same_source["three_order_batch_same_source"]
        self.assertEqual(original_source["orders_served"], 3)
        self.assertEqual(
            collapsed_source["orders_served"],
            2,
            "A fresh 64-byte shared reserve can fill two of the original 32-byte orders.",
        )


if __name__ == "__main__":
    unittest.main()
