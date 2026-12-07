"""Tests for the two-account shared-source allocation desk.

The question under test is the lab's headline one: two teaching points share
one material source with independent accounts -- when one point runs through
its own share, can it ever stall the other?  These tests pin the reservation
isolation, the public-surplus arithmetic, the queue, the idempotent re-claim,
and the account-local refusal contract.
"""

import unittest

from bench.content import ChassisDeclaration, DeclarationBook, Feed
from bench.desk import (
    AllocationError,
    Commitment,
    build_shared_desk,
)
from bench.device import run_shared_source_scenario

L = 32


def build_desk():
    """Six L-slots merged source; each point guaranteed two; two surplus."""
    engine, ledger, desk = build_shared_desk(
        pools={("legacy-box", 1): 2 * L, ("afternoon-box", 1): 4 * L},
        floors={"point-A": 2 * L, "point-B": 2 * L},
    )
    c_a = Commitment("C-OLD-A", "point-A", L)
    c_b = Commitment("C-OLD-B", "point-B", L)
    ledger.register_version(
        "v1-legacy", "original",
        original_application_bytes=2 * L, floor_bytes=4 * L, surplus_bytes=0,
    )
    ledger.add_commitment("v1-legacy", c_a)
    ledger.add_commitment("v1-legacy", c_b)
    ledger.register_version(
        "v2-afternoon", "current",
        original_application_bytes=2 * L, floor_bytes=4 * L, surplus_bytes=2 * L,
    )
    return engine, ledger, desk, c_a, c_b


class TestSourceBoundary(unittest.TestCase):
    def test_two_versions_keep_original_and_current_apart(self):
        _, ledger, _, _, _ = build_desk()
        v1 = ledger.boundary("v1-legacy")
        v2 = ledger.boundary("v2-afternoon")
        self.assertEqual(v1.kind, "original")
        self.assertEqual(v2.kind, "current")
        # Both see the outstanding commitments before they are served.
        self.assertEqual(v1.committed_bytes, 2 * L)
        self.assertEqual(v2.committed_bytes, 2 * L)
        # The original application figure is preserved on both versions.
        self.assertEqual(v1.original_application_bytes, 2 * L)
        self.assertEqual(v2.original_application_bytes, 2 * L)

    def test_serving_commitments_releases_the_lock_on_each_boundary(self):
        _, ledger, desk, c_a, c_b = build_desk()
        desk.claim("point-A", L, ticket_id="TK-A", commitment=c_a)
        desk.claim("point-B", L, ticket_id="TK-B", commitment=c_b)
        # Both commitments now served -> no bytes remain committed anywhere.
        for b in ledger.boundaries():
            self.assertEqual(b.committed_bytes, 0)
            self.assertEqual(b.cashable_bytes, b.physical_bytes)


class TestReservationIsolation(unittest.TestCase):
    def test_point_a_exhausting_its_share_cannot_touch_point_b(self):
        engine, _, desk, c_a, c_b = build_desk()
        desk.claim("point-A", L, ticket_id="OLD-A", commitment=c_a)
        desk.claim("point-B", L, ticket_id="OLD-B", commitment=c_b)

        # Point A runs hard: one more from its own floor, then the two surplus
        # slots, then it is restricted (queued).
        desk.claim("point-A", L, ticket_id="A-1")   # last A floor byte
        desk.claim("point-A", L, ticket_id="A-2")   # surplus
        desk.claim("point-A", L, ticket_id="A-3")   # surplus (last)
        queued = desk.claim("point-A", L, ticket_id="A-4")
        self.assertEqual(queued.status, "queued")
        self.assertEqual(desk.queue_position("A-4"), 1)
        self.assertEqual(desk.floor_remaining("point-A"), 0)
        self.assertEqual(desk.surplus_remaining(), 0)

        # Point B's stored floor is intact: one of its own slots is still free.
        self.assertEqual(desk.floor_remaining("point-B"), L)
        b_claim = desk.claim("point-B", L, ticket_id="B-1")
        self.assertEqual(b_claim.status, "served")
        self.assertEqual(b_claim.funded_from, "floor")
        # Every draw debited only its own account's bucket; B never lent its
        # floor to A and A never lent its to B.
        self.assertEqual(desk.account_view("point-B")["floor_remaining"], 0)

    def test_draws_only_debit_the_drawing_account(self):
        _, _, desk, c_a, c_b = build_desk()
        desk.claim("point-A", L, ticket_id="OLD-A", commitment=c_a)
        desk.claim("point-B", L, ticket_id="OLD-B", commitment=c_b)
        b_floor_before = desk.floor_remaining("point-B")
        # A spends public surplus; B's private floor is unchanged.
        desk.claim("point-A", L, ticket_id="A-x")  # A floor
        desk.claim("point-A", L, ticket_id="A-y")  # surplus
        self.assertEqual(desk.floor_remaining("point-B"), b_floor_before)

    def test_same_declarations_point_a_used_up_still_protects_b(self):
        # The second isolation lens: identical source declarations, point A
        # uses only its own margin, point B reaches the same entry point and
        # must still receive material and keep its stored quota.
        _, _, desk, c_a, c_b = build_desk()
        desk.claim("point-A", L, ticket_id="OLD-A", commitment=c_a)
        desk.claim("point-B", L, ticket_id="OLD-B", commitment=c_b)
        # A uses up only its OWN remaining floor (one slot), touches no surplus.
        desk.claim("point-A", L, ticket_id="A-own")
        self.assertEqual(desk.floor_remaining("point-A"), 0)
        surplus_before = desk.surplus_remaining()

        # B arrives at the same entry point and is fully protected.
        b = desk.claim("point-B", L, ticket_id="B-own")
        self.assertEqual(b.status, "served")
        self.assertEqual(b.funded_from, "floor")
        self.assertEqual(desk.surplus_remaining(), surplus_before)
        self.assertEqual(len(b.issued.material_hex), 2 * L)


class TestPublicSurplusAndQueue(unittest.TestCase):
    def test_surplus_is_shared_but_cannot_invade_a_floor(self):
        _, _, desk, c_a, c_b = build_desk()
        desk.claim("point-A", L, ticket_id="OLD-A", commitment=c_a)
        desk.claim("point-B", L, ticket_id="OLD-B", commitment=c_b)
        self.assertEqual(desk.surplus_remaining(), 2 * L)
        # Each account first spends its own remaining floor slot; only then do
        # further draws reach the shared public surplus.
        f1 = desk.claim("point-A", L, ticket_id="F-1")
        f2 = desk.claim("point-B", L, ticket_id="F-2")
        self.assertEqual(f1.funded_from, "floor")
        self.assertEqual(f2.funded_from, "floor")
        s1 = desk.claim("point-A", L, ticket_id="S-1")
        s2 = desk.claim("point-B", L, ticket_id="S-2")
        self.assertEqual(s1.funded_from, "surplus")
        self.assertEqual(s2.funded_from, "surplus")
        self.assertEqual(desk.surplus_remaining(), 0)
        # With surplus gone and both floors spent, an over-length claim cannot
        # be funded from anywhere and is queued, not served.
        big = desk.claim("point-A", 2 * L, ticket_id="BIG")
        self.assertEqual(big.status, "queued")
        self.assertEqual(desk.queue_position("BIG"), 1)

    def test_queue_positions_are_stable_and_queryable(self):
        _, _, desk, c_a, c_b = build_desk()
        desk.claim("point-A", L, ticket_id="OLD-A", commitment=c_a)
        desk.claim("point-B", L, ticket_id="OLD-B", commitment=c_b)
        for tid in ("Q-1", "Q-2", "Q-3", "Q-4"):
            desk.claim("point-A", L, ticket_id=tid)
        # After the commitment, A has one floor slot left, then two surplus
        # slots: Q-1 floor, Q-2/Q-3 surplus, Q-4 has nowhere to go and queues.
        self.assertEqual(desk.ticket("Q-1").funded_from, "floor")
        self.assertEqual(desk.ticket("Q-2").funded_from, "surplus")
        self.assertEqual(desk.ticket("Q-3").funded_from, "surplus")
        self.assertEqual(desk.ticket("Q-4").status, "queued")
        self.assertEqual(desk.queue_position("Q-4"), 1)
        self.assertEqual([t.ticket_id for t in desk.queued()], ["Q-4"])


class TestRefusalAndReclaim(unittest.TestCase):
    def test_public_refusal_names_only_its_own_account(self):
        _, _, desk, c_a, c_b = build_desk()
        desk.claim("point-A", L, ticket_id="OLD-A", commitment=c_a)
        desk.claim("point-B", L, ticket_id="OLD-B", commitment=c_b)
        # Drain both floors and the whole surplus.
        for tid in ("A-1", "A-2", "A-3"):
            desk.claim("point-A", L, ticket_id=tid)
        desk.claim("point-B", L, ticket_id="B-1")
        _, refusal = desk.try_claim("point-B", L, ticket_id="B-NO")
        self.assertIsNotNone(refusal)
        self.assertEqual(refusal.account_id, "point-B")
        self.assertIn("point-B", refusal.reason)
        # The other point must never be named on B's public slip.
        self.assertNotIn("point-A", refusal.reason)

    def test_legal_reclaim_completes_and_occupies_no_new_quota(self):
        engine, _, desk, c_a, c_b = build_desk()
        desk.claim("point-A", L, ticket_id="OLD-A", commitment=c_a)
        desk.claim("point-B", L, ticket_id="OLD-B", commitment=c_b)
        served = desk.claim("point-B", L, ticket_id="B-1")
        floor_before = desk.floor_remaining("point-B")
        surplus_before = desk.surplus_remaining()
        live_before = engine.independent_bytes()

        reclaimed = desk.refetch("B-1")
        self.assertEqual(reclaimed.issued.receipt, served.issued.receipt)
        self.assertEqual(reclaimed.issued.material_hex, served.issued.material_hex)
        # Re-fetch is a read: no bucket moves and no stock is re-spent.
        self.assertEqual(desk.floor_remaining("point-B"), floor_before)
        self.assertEqual(desk.surplus_remaining(), surplus_before)
        self.assertEqual(engine.independent_bytes(), live_before)

    def test_resubmitting_a_ticket_id_is_idempotent(self):
        _, _, desk, c_a, c_b = build_desk()
        desk.claim("point-A", L, ticket_id="OLD-A", commitment=c_a)
        desk.claim("point-B", L, ticket_id="OLD-B", commitment=c_b)
        first = desk.claim("point-B", L, ticket_id="DUP")
        again = desk.claim("point-B", L, ticket_id="DUP")
        self.assertIs(first, again)
        self.assertEqual(again.issued.receipt, first.issued.receipt)

    def test_refetch_of_queued_ticket_is_refused(self):
        _, _, desk, c_a, c_b = build_desk()
        desk.claim("point-A", L, ticket_id="OLD-A", commitment=c_a)
        desk.claim("point-B", L, ticket_id="OLD-B", commitment=c_b)
        for tid in ("A-1", "A-2", "A-3", "A-4"):
            desk.claim("point-A", L, ticket_id=tid)
        self.assertEqual(desk.ticket("A-4").status, "queued")
        with self.assertRaises(AllocationError):
            desk.refetch("A-4")


class TestDeclarationOnlyChange(unittest.TestCase):
    def test_relabeling_the_common_source_leaves_accounts_untouched(self):
        engine, _, desk, c_a, c_b = build_desk()
        desk.claim("point-A", L, ticket_id="OLD-A", commitment=c_a)
        desk.claim("point-B", L, ticket_id="OLD-B", commitment=c_b)
        desk.claim("point-A", L, ticket_id="A-1")
        view_before = desk.account_view("point-B")
        stock_before = engine.reserves.clone()

        # Only the literal upstream names change; pool keys are identical.
        renamed = DeclarationBook()
        for cid, feed in engine.declarations.all_feeds():
            renamed.set(
                ChassisDeclaration(
                    chassis_id=cid,
                    feeds=(
                        Feed(
                            source_name=feed.source_name + "-relabel",
                            pool_id=feed.pool_id,
                            epoch=feed.epoch,
                            synthetic=feed.synthetic,
                        ),
                    ),
                )
            )
        engine.replace_declarations(renamed)

        self.assertEqual(desk.account_view("point-B"), view_before)
        for key in engine.reserves.keys():
            self.assertEqual(
                engine.reserves.get(key).live(), stock_before.get(key).live()
            )


class TestScenarioIntegration(unittest.TestCase):
    def test_shared_source_scenario_runs_and_shows_both_outcomes(self):
        steps = {b["step"]: b for b in run_shared_source_scenario(L)}
        # Both points get a success and a restricted case.
        heavy = steps["shared_point_A_heavy_run"]
        self.assertEqual(heavy["claims"][-1]["status"], "queued")
        self.assertEqual(heavy["waiting_position_of_restricted"], 1)
        protected = steps["shared_point_B_protected"]
        self.assertEqual(protected["successful_claim"]["status"], "served")
        self.assertEqual(protected["restricted_claim"]["status"], "refused")
        self.assertTrue(protected["refusal_names_only_own_account"])
        self.assertTrue(protected["legal_reclaim"]["same_receipt"])
        self.assertTrue(protected["legal_reclaim"]["no_new_quota_occupied"])
        # Waiting position, original receipts, and free-room booking all queryable.
        queue = steps["shared_queue_state"]
        self.assertEqual(queue["queue"][0]["position"], 1)
        self.assertIn("point-A", queue["original_receipts_still_valid"])
        self.assertTrue(steps["shared_declaration_only_change"]["point_B_quota_unchanged"])


if __name__ == "__main__":
    unittest.main()
