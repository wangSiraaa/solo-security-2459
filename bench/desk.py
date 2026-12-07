"""Shared-source allocation desk for two independent teaching points.

One merged material *source* serves two teaching points that hold **separate
accounts**.  The desk answers the question the lab actually asks: if one point
runs through its own share, can it ever stall the other point?  The answer is
no, because the desk keeps three distinct quantities apart:

* **Guaranteed floor (private reservation).**  Bytes carved out for one
  account.  Nobody else's draws -- not even public-surplus draws -- can eat
  into another account's floor.  A draw only ever debits the *drawing*
  account's own counters.
* **Lendable public surplus.**  The un-carved remainder of the source.  Either
  account may draw it while it lasts; when it is gone, an account may still
  draw its own unused floor, and is otherwise restricted.
* **The queue.**  A new claim that cannot be funded from the account's floor
  or the current surplus is not silently dropped: it keeps its waiting
  position until room frees up.  Re-querying an already-served claim is
  idempotent and never occupies quota again.

This is the written contract's *Method A allocation policy* (partitioned
stock): the carve-outs are sub-warehouses of the same guaranteed batch.  The
underlying :class:`~bench.engine.IssuanceEngine` still owns the physical
provenance rules; this layer only owns the per-account reservation arithmetic.
Every byte the desk accounts for is backed by a real, accepted, unpaused
reserve, and the engine remains the final backstop against overdraw.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .content import ChassisDeclaration, DeclarationBook, Feed
from .engine import IssuanceEngine, Issued
from .reserve import ReserveBook

PoolKey = Tuple[str, int]


class AllocationError(Exception):
    """Raised on an account-local rejection (the reason names only that account)."""


@dataclass(frozen=True)
class SourceBoundary:
    """The cashable boundary of the source at one version.

    A boundary is a *snapshot*: it says how much of the merged source was
    physically present at that version, how much the original applications
    asked for, and how much the still-valid signed commitments already lock.
    The ``kind`` distinguishes the immutable original batch (``"original"``)
    from later on-demand actions (``"current"``).
    """

    version: str
    kind: str                       # "original" | "current"
    physical_bytes: int             # real capacity present at this version
    original_application_bytes: int  # what the original applications asked for
    committed_bytes: int            # locked by still-valid signed commitments
    floor_bytes: int                # carved as private guarantees (both accounts)
    surplus_bytes: int              # un-carved, re-allocatable public remainder

    @property
    def cashable_bytes(self) -> int:
        """Bytes still deliverable under this boundary: stock minus commitments."""
        return max(0, self.physical_bytes - self.committed_bytes)

    def as_dict(self) -> dict:
        out = {
            "version": self.version,
            "kind": self.kind,
            "physical_bytes": self.physical_bytes,
            "original_application_bytes": self.original_application_bytes,
            "committed_bytes": self.committed_bytes,
            "floor_bytes": self.floor_bytes,
            "surplus_bytes": self.surplus_bytes,
            "cashable_bytes": self.cashable_bytes,
        }
        return out


@dataclass(frozen=True)
class Account:
    """One teaching point: an independent ledger over the shared source."""

    account_id: str
    floor_bytes: int                # its private guaranteed reservation


@dataclass
class Commitment:
    """A signed commitment: the original batch's promise to an account."""

    commitment_id: str
    account_id: str
    length_bytes: int
    served: bool = False
    ticket_id: Optional[str] = None


@dataclass
class Ticket:
    """One claim against the desk (a re-claim reuses the same ticket id)."""

    ticket_id: str
    account_id: str
    length_bytes: int
    is_commitment: bool
    status: str                     # "served" | "queued" | "refused"
    queue_position: Optional[int] = None
    issued: Optional[Issued] = None
    refusal_reason: Optional[str] = None
    # Which bucket actually funded it, so the transcript shows how free room
    # was booked: a private floor draw or the public surplus.
    funded_from: Optional[str] = None  # "floor" | "surplus" | "commitment"


@dataclass
class RefusalReceipt:
    """Public rejection slip. It states only *this* account's reason."""

    ticket_id: str
    account_id: str
    status: str
    reason: str

    def as_dict(self) -> dict:
        return {
            "ticket_id": self.ticket_id,
            "account_id": self.account_id,
            "status": self.status,
            "reason": self.reason,
        }


class SourceLedger:
    """Maintains the merged source across versions and emits boundaries.

    It tracks, per version, the real physical capacity, the original
    applications, and the still-valid signed commitments, then derives the
    cashable boundary.  The original batch and later current actions are kept
    as separate boundary versions.
    """

    def __init__(self, engine: IssuanceEngine):
        self.engine = engine
        self._versions: List[SourceBoundary] = []
        self._applications: Dict[str, int] = {}     # version -> applied bytes
        self._commitments: Dict[str, List[Commitment]] = {}

    # -- registration ------------------------------------------------------

    def register_version(
        self,
        version: str,
        kind: str,
        original_application_bytes: int,
        floor_bytes: int,
        surplus_bytes: int,
    ) -> SourceBoundary:
        if kind not in ("original", "current"):
            raise ValueError("kind must be 'original' or 'current'")
        physical = self.engine.independent_bytes()
        committed = self._committed_bytes(version)
        boundary = SourceBoundary(
            version=version,
            kind=kind,
            physical_bytes=physical,
            original_application_bytes=original_application_bytes,
            committed_bytes=committed,
            floor_bytes=floor_bytes,
            surplus_bytes=surplus_bytes,
        )
        self._applications[version] = original_application_bytes
        self._versions.append(boundary)
        return boundary

    def add_commitment(self, version: str, commitment: Commitment) -> None:
        self._commitments.setdefault(version, []).append(commitment)
        # A still-valid signed commitment locks stock at this and every later
        # version, so re-derive every boundary from the outstanding total.
        self._refresh_boundaries()

    def _outstanding_commitment_bytes(self) -> int:
        """Bytes locked by signed commitments not yet served, across versions."""
        return sum(
            c.length_bytes
            for cs in self._commitments.values()
            for c in cs
            if not c.served
        )

    def _refresh_boundaries(self) -> None:
        committed = self._outstanding_commitment_bytes()
        self._versions = [
            SourceBoundary(
                version=b.version,
                kind=b.kind,
                physical_bytes=b.physical_bytes,
                original_application_bytes=b.original_application_bytes,
                committed_bytes=committed,
                floor_bytes=b.floor_bytes,
                surplus_bytes=b.surplus_bytes,
            )
            for b in self._versions
        ]

    def _committed_bytes(self, version: str) -> int:
        return self._outstanding_commitment_bytes()

    # -- queries -----------------------------------------------------------

    def boundary(self, version: str) -> SourceBoundary:
        for b in self._versions:
            if b.version == version:
                return b
        raise KeyError(f"unknown source version {version}")

    def boundaries(self) -> List[SourceBoundary]:
        return list(self._versions)

    def commitments(self, version: Optional[str] = None) -> List[Commitment]:
        if version is None:
            return [c for cs in self._commitments.values() for c in cs]
        return list(self._commitments.get(version, []))

    def mark_served(self) -> None:
        """Re-derive boundaries after commitments have been drawn down."""
        self._refresh_boundaries()


class AllocationDesk:
    """The serving interface: per-account floors plus a public surplus.

    New claims are judged against the current :class:`SourceBoundary`.  A draw
    debits only the requesting account's own floor usage (or the shared
    surplus, which belongs to nobody).  Re-fetching a served ticket returns
    its original receipt/material and never re-occupies quota.
    """

    def __init__(
        self,
        engine: IssuanceEngine,
        accounts: List[Account],
        source_ledger: SourceLedger,
        current_version: str,
        *,
        surplus_bytes: Optional[int] = None,
    ):
        self.engine = engine
        self.accounts: Dict[str, Account] = {a.account_id: a for a in accounts}
        self.source = source_ledger
        self.current_version = current_version
        # Bytes of each private floor already drawn, per account.
        self._floor_used: Dict[str, int] = {a.account_id: 0 for a in accounts}
        total_floor = sum(a.floor_bytes for a in accounts)
        # Public surplus already booked (shared across both accounts).  It is
        # the un-carved remainder of the current physical source unless the
        # boundary of the registered version says otherwise.
        self._surplus_capacity = (
            engine.independent_bytes() - total_floor
            if surplus_bytes is None
            else surplus_bytes
        )
        self._surplus_used = 0
        self._tickets: Dict[str, Ticket] = {}
        self._queue: List[str] = []          # ticket ids in arrival order
        self._seq = 0

    # ------------------------------------------------------------------
    # Accounting views
    # ------------------------------------------------------------------

    def boundary(self) -> SourceBoundary:
        return self.source.boundary(self.current_version)

    def floor_remaining(self, account_id: str) -> int:
        self._require_account(account_id)
        return self.accounts[account_id].floor_bytes - self._floor_used[account_id]

    def surplus_remaining(self) -> int:
        return max(0, self._surplus_capacity - self._surplus_used)

    def _require_account(self, account_id: str) -> Account:
        acct = self.accounts.get(account_id)
        if acct is None:
            raise AllocationError(
                f"account {account_id}: unknown account on this source"
            )
        return acct

    def account_view(self, account_id: str) -> dict:
        """What this account can still see: its own floor + the public room."""
        self._require_account(account_id)
        try:
            # The boundary's cashable room, minus what the desk has already
            # booked against it across both accounts.
            cashable = self.boundary().cashable_bytes - self._total_booked()
        except KeyError:
            # No boundary registered for the current version yet; report the
            # raw physical room instead.
            cashable = self._free_physical()
        return {
            "account_id": account_id,
            "floor_bytes": self.accounts[account_id].floor_bytes,
            "floor_remaining": self.floor_remaining(account_id),
            "surplus_remaining": self.surplus_remaining(),
            "cashable_bytes": max(0, cashable),
            "queued_tickets": [
                self._tickets[tid].queue_position
                for tid in self._queue
                if self._tickets[tid].account_id == account_id
            ],
        }

    def _free_physical(self) -> int:
        return max(0, self.engine.independent_bytes() - self._total_booked())

    def _total_booked(self) -> int:
        return sum(self._floor_used.values()) + self._surplus_used

    # ------------------------------------------------------------------
    # Claims
    # ------------------------------------------------------------------

    def _new_ticket_id(self, account_id: str) -> str:
        self._seq += 1
        return f"TK-{account_id}-{self._seq:03d}"

    def claim(
        self,
        account_id: str,
        length_bytes: int,
        *,
        ticket_id: Optional[str] = None,
        commitment: Optional[Commitment] = None,
    ) -> Ticket:
        """Submit a new claim, or re-submit an existing ticket idempotently.

        A claim that cannot be funded right now is queued and keeps its
        position.  Re-submitting a served ticket id returns the same
        receipt/material with no new debit (the lost-reply re-claim).
        """
        acct = self._require_account(account_id)
        if length_bytes <= 0:
            raise AllocationError(f"account {account_id}: length must be positive")

        # Idempotent re-claim: same ticket -> same outcome, never re-spends.
        if ticket_id is not None and ticket_id in self._tickets:
            return self._tickets[ticket_id]

        tid = ticket_id or self._new_ticket_id(account_id)
        is_commitment = commitment is not None

        # Decide funding against the CURRENT boundary.  Commitments are the
        # original batch's promises and are served first from the floor.
        bucket = self._fundable_bucket(acct, length_bytes, is_commitment)
        if bucket is None:
            ticket = Ticket(
                ticket_id=tid,
                account_id=account_id,
                length_bytes=length_bytes,
                is_commitment=is_commitment,
                status="queued",
                queue_position=len(self._queue) + 1,
            )
            self._tickets[tid] = ticket
            self._queue.append(tid)
            return ticket

        # Fund it.  The engine is the physical backstop: if the accounting
        # ever disagreed with the real stock, the engine raises rather than
        # overdraws.
        issued = self.engine.issue(length_bytes, order_id=tid)
        if bucket in ("floor", "commitment"):
            self._floor_used[account_id] += length_bytes
        else:
            self._surplus_used += length_bytes
        if commitment is not None:
            commitment.served = True
            commitment.ticket_id = tid
            self.source.mark_served()

        ticket = Ticket(
            ticket_id=tid,
            account_id=account_id,
            length_bytes=length_bytes,
            is_commitment=is_commitment,
            status="served",
            issued=issued,
            funded_from=bucket,
        )
        self._tickets[tid] = ticket
        return ticket

    def _fundable_bucket(
        self, acct: Account, length_bytes: int, is_commitment: bool
    ) -> Optional[str]:
        # 1) The account's own guaranteed floor always backs its claims, and
        #    backs its original-batch commitments first.
        if self.floor_remaining(acct.account_id) >= length_bytes:
            return "commitment" if is_commitment else "floor"
        # 2) Otherwise, lendable public surplus while it lasts.  A surplus draw
        #    never touches any other account's floor.
        if self.surplus_remaining() >= length_bytes:
            return "surplus"
        return None

    def try_claim(
        self,
        account_id: str,
        length_bytes: int,
        *,
        ticket_id: Optional[str] = None,
        commitment: Optional[Commitment] = None,
    ) -> Tuple[Optional[Ticket], Optional[RefusalReceipt]]:
        """Like :meth:`claim`, but a fundable miss returns a public refusal
        receipt instead of queueing.  The reason names only this account."""
        acct = self._require_account(account_id)
        tid = ticket_id or self._new_ticket_id(account_id)
        if tid in self._tickets:
            return self._tickets[tid], None
        is_commitment = commitment is not None
        if self._fundable_bucket(acct, length_bytes, is_commitment) is None:
            reason = (
                f"account {acct.account_id}: its own floor has "
                f"{self.floor_remaining(acct.account_id)} bytes free and the "
                f"public surplus has {self.surplus_remaining()} bytes free; "
                f"neither covers {length_bytes}"
            )
            receipt = RefusalReceipt(
                ticket_id=tid, account_id=acct.account_id, status="refused", reason=reason
            )
            self._tickets[tid] = Ticket(
                ticket_id=tid,
                account_id=acct.account_id,
                length_bytes=length_bytes,
                is_commitment=is_commitment,
                status="refused",
                refusal_reason=reason,
            )
            return None, receipt
        return self.claim(
            account_id,
            length_bytes,
            ticket_id=tid,
            commitment=commitment,
        ), None

    # ------------------------------------------------------------------
    # Re-claim / queue
    # ------------------------------------------------------------------

    def refetch(self, ticket_id: str) -> Ticket:
        """Recover a served ticket's receipt/material; never re-occupies quota."""
        ticket = self._tickets.get(ticket_id)
        if ticket is None:
            raise AllocationError(f"unknown ticket {ticket_id}")
        if ticket.status != "served":
            raise AllocationError(
                f"ticket {ticket_id} is {ticket.status}, has no issued material"
            )
        # Re-fetch through the engine (idempotent) so the reported remaining
        # balance is the true live one, while nothing is re-spent.
        ticket.issued = self.engine.refetch(ticket_id)
        return ticket

    def queue_position(self, ticket_id: str) -> Optional[int]:
        ticket = self._tickets.get(ticket_id)
        if ticket is None or ticket.status != "queued":
            return None
        return self._queue.index(ticket_id) + 1

    def queued(self) -> List[Ticket]:
        return [self._tickets[tid] for tid in self._queue]

    def ticket(self, ticket_id: str) -> Ticket:
        return self._tickets[ticket_id]


# ---------------------------------------------------------------------------
# Fixture builder: one merged source, two accounts, an original + current
# boundary version.
# ---------------------------------------------------------------------------


def build_shared_desk(
    *,
    pools: Dict[PoolKey, int],
    floors: Dict[str, int],
    current_version: str = "v2-afternoon",
) -> Tuple[IssuanceEngine, SourceLedger, AllocationDesk]:
    """Build a desk over a merged source with two independent accounts.

    ``pools`` maps each accepted pool key to its byte capacity; their sum is
    the merged physical source.  ``floors`` maps the two account ids to their
    private guaranteed carve-outs.  Everything left after the two floors is
    the lendable public surplus.
    """
    reserves = ReserveBook()
    decls = DeclarationBook()
    for (pool_id, epoch), nbytes in pools.items():
        reserves.add(pool_id, epoch, nbytes)
        # One accepted (non-synthetic) feed per pool so the source can back
        # independence promises.
        decls.set(
            ChassisDeclaration(
                chassis_id=f"rack-{pool_id}",
                feeds=(Feed(source_name=f"up-{pool_id}", pool_id=pool_id, epoch=epoch),),
            )
        )
    engine = IssuanceEngine(reserves, decls, method="partition")

    accounts = [Account(account_id=aid, floor_bytes=fb) for aid, fb in floors.items()]
    total_floor = sum(a.floor_bytes for a in accounts)
    physical = engine.independent_bytes()
    surplus = physical - total_floor
    if surplus < 0:
        raise ValueError("private floors exceed the merged source capacity")

    ledger = SourceLedger(engine)
    desk = AllocationDesk(engine, accounts, ledger, current_version)
    return engine, ledger, desk
