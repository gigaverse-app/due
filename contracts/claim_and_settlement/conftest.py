"""PostgreSQL-backed driver and real production mutants for claim-and-settlement."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from django.db import transaction
from pytest_quint_connect import DriverFactory, HistoryContext

from due.django.models import DurableWorkState
from due.django.runtime import coordination
from due.django.runtime.coordination import WorkClaim
from due.django.testing import use_database_clock
from tests.harness.primitive import PrimitiveOwner, PrimitiveWork, primitive_tables

from .claim_and_settlement_driver import ClaimAndSettlementDriver, View

_EPOCH = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
_LEASE = timedelta(seconds=30)
_TICK = timedelta(seconds=60)
_MAX_REARMS = 2
_RETRY_DELAY = timedelta(0)


def _install_mutant(stack: ExitStack, mutant: str) -> None:
    """Patch real coordination code for one named fire-alarm mutant."""
    if mutant == "drop-fencing-token":
        original_authority = WorkClaim._authority

        def broken_authority(self: WorkClaim[Any]) -> dict[str, object]:
            lookup = dict(original_authority(self))
            lookup.pop("fencing_token", None)
            return lookup

        stack.enter_context(patch.object(WorkClaim, "_authority", broken_authority))
        return

    if mutant == "supersede-skips-revision-bump":

        def broken_supersede(
            model: type[Any],
            work_id: int | UUID,
            *,
            now: Callable[[], datetime] = coordination.database_now,
            reset_budget: bool = True,
        ) -> bool:
            superseded_at = now()
            updated = model.objects.filter(id=work_id).update(
                state=DurableWorkState.READY,
                **({"rearm_count": 0} if reset_budget else {}),
                lease_expires_at=None,
                available_at=superseded_at,
                completed_at=None,
                last_error_code="",
                updated_at=superseded_at,
            )
            if updated == 1:
                coordination.record_work_operation(
                    model._meta.label_lower, coordination.DurableWorkOperation.SUPERSEDED
                )
                return True
            return False

        stack.enter_context(patch.object(coordination, "supersede_work", broken_supersede))
        return

    if mutant == "reject-expired-unreaped":
        original_locked_work = WorkClaim.locked_work
        original_renew_work = coordination.renew_work

        def strict_locked_work(self: WorkClaim[Any], *, renew_for: timedelta | None = None) -> Any:
            row = original_locked_work(self, renew_for=renew_for)
            if (
                row is not None
                and row.lease_expires_at is not None
                and row.lease_expires_at < coordination.database_now()
            ):
                return None
            return row

        def strict_renew_work(
            claim: WorkClaim[Any],
            *,
            lease_duration: timedelta,
            now: Callable[[], datetime] = coordination.database_now,
        ) -> bool:
            with transaction.atomic():
                row = original_locked_work(claim)
                if row is None or (row.lease_expires_at is not None and row.lease_expires_at < now()):
                    return False
            return original_renew_work(claim, lease_duration=lease_duration, now=now)

        stack.enter_context(patch.object(WorkClaim, "locked_work", strict_locked_work))
        stack.enter_context(patch.object(coordination, "renew_work", strict_renew_work))
        return

    if mutant == "charge-queued-expiry":

        def charging_reap_one(
            model: type[Any],
            work_id: int | UUID,
            *,
            reaped_at: datetime,
            max_rearms: int | None,
            retry_delay: timedelta,
            finalize_unknown: Any,
            finalize_retry: Any,
            retry_delay_for: Any,
            settle_expired_claim: Any,
        ) -> int:
            with transaction.atomic():
                work = (
                    model.objects.select_for_update()
                    .filter(
                        id=work_id,
                        state__in=[DurableWorkState.QUEUED, DurableWorkState.CLAIMED],
                        lease_expires_at__lt=reaped_at,
                    )
                    .first()
                )
                if work is None:
                    return 0
                coordination.retry_locked_work(
                    work,
                    retry_at=reaped_at,
                    max_rearms=max_rearms,
                    retry_delay=retry_delay_for(work) if retry_delay_for is not None else retry_delay,
                    error_code="lease_expired",
                )
                return 1

        stack.enter_context(patch.object(coordination, "_reap_one", charging_reap_one))
        return

    raise ValueError(f"unknown mutant: {mutant!r}")


class PostgresClaimSettlementDriver(ClaimAndSettlementDriver):
    """Drives real due.django.runtime.coordination against PostgreSQL."""

    def __init__(self, *, mutant: str | None = None) -> None:
        self._stack = ExitStack()
        self._clock = _EPOCH
        self._stack.enter_context(use_database_clock(lambda: self._clock))
        if mutant is not None:
            _install_mutant(self._stack, mutant)
        self._owner_id: int | None = None
        self._work_id: int | None = None
        self._claims: dict[str, WorkClaim[PrimitiveWork]] = {}
        self._pending_token: UUID | None = None
        self._last_outcome = "noop"

    def close(self) -> None:
        try:
            PrimitiveWork.objects.all().delete()
            PrimitiveOwner.objects.all().delete()
        finally:
            self._stack.close()

    def _work_stub(self) -> PrimitiveWork:
        assert self._work_id is not None and self._owner_id is not None
        return PrimitiveWork(id=self._work_id, owner_id=self._owner_id, payload="contract")

    def _claim_for(self, worker: str) -> WorkClaim[PrimitiveWork]:
        claim = self._claims.get(worker)
        if claim is not None:
            return claim
        return WorkClaim(
            work=self._work_stub(),
            token=uuid4(),
            claim_generation=0,
            desired_revision=0,
        )

    def init(self) -> None:
        PrimitiveWork.objects.all().delete()
        PrimitiveOwner.objects.all().delete()
        self._clock = _EPOCH
        self._claims.clear()
        self._pending_token = None
        owner = PrimitiveOwner.objects.create(value="0")
        work = PrimitiveWork.objects.create(
            owner=owner,
            payload="contract",
            available_at=self._clock,
        )
        self._owner_id = owner.pk
        self._work_id = work.pk
        self._last_outcome = "noop"

    def claim(self, worker: str) -> None:
        assert self._work_id is not None
        claimed = coordination.claim_work(PrimitiveWork, self._work_id, lease_duration=_LEASE)
        if claimed is not None:
            self._claims[worker] = claimed
            self._last_outcome = "accepted"
        else:
            self._last_outcome = "rejected"

    def dispatch(self) -> None:
        published_tokens: list[UUID] = []

        def publish(_work_id: int | UUID, token: UUID) -> None:
            published_tokens.append(token)

        count = coordination.dispatch_due_work(
            PrimitiveWork,
            publish=publish,
            lease_duration=_LEASE,
        )
        if count > 0 and published_tokens:
            self._pending_token = published_tokens[-1]
            self._last_outcome = "accepted"
        else:
            self._last_outcome = "rejected"

    def accept_delivery(self, worker: str) -> None:
        assert self._work_id is not None
        token = self._pending_token if self._pending_token is not None else uuid4()
        claimed = coordination.accept_delivery(
            PrimitiveWork,
            self._work_id,
            token,
            lease_duration=_LEASE,
        )
        if claimed is not None:
            self._claims[worker] = claimed
            self._last_outcome = "accepted"
        else:
            self._last_outcome = "rejected"

    def advance_clock(self) -> None:
        self._clock += _TICK
        self._last_outcome = "noop"

    def reap_expired(self) -> None:
        reaped = coordination.reap_expired_work(
            PrimitiveWork,
            max_rearms=_MAX_REARMS,
            retry_delay=_RETRY_DELAY,
        )
        self._last_outcome = "accepted" if reaped > 0 else "rejected"

    def renew(self, worker: str) -> None:
        renewed = coordination.renew_work(self._claim_for(worker), lease_duration=_LEASE)
        self._last_outcome = "accepted" if renewed else "rejected"

    def complete(self, worker: str) -> None:
        def finalize(current: PrimitiveWork) -> None:
            assert current.owner_id is not None
            owner = PrimitiveOwner.objects.get(pk=current.owner_id)
            next_count = int(owner.value) + 1
            PrimitiveOwner.objects.filter(pk=current.owner_id).update(value=str(next_count))

        completed = coordination.complete_work(self._claim_for(worker), finalize=finalize)
        self._last_outcome = "accepted" if completed else "rejected"

    def supersede(self) -> None:
        assert self._work_id is not None
        superseded = coordination.supersede_work(
            PrimitiveWork,
            self._work_id,
            reset_budget=True,
        )
        self._last_outcome = "accepted" if superseded else "rejected"

    def inspect(self) -> None:
        return

    def observe(self) -> View:
        assert self._work_id is not None and self._owner_id is not None
        work = PrimitiveWork.objects.get(pk=self._work_id)
        owner = PrimitiveOwner.objects.get(pk=self._owner_id)
        return View(
            workStatus=str(work.state),
            claimGeneration=int(work.claim_generation),
            desiredRevision=int(work.desired_revision),
            rearmCount=int(work.rearm_count),
            finalizerRuns=int(owner.value),
            lastOutcome=self._last_outcome,
        )


@pytest.fixture(scope="session")
def _claim_settlement_tables(django_db_setup: object, django_db_blocker: Any) -> Iterator[None]:
    with django_db_blocker.unblock(), primitive_tables():
        yield


@pytest.fixture
def claim_settlement_driver(_claim_settlement_tables: None) -> DriverFactory:
    def make_driver(ctx: HistoryContext) -> PostgresClaimSettlementDriver:
        return PostgresClaimSettlementDriver(mutant=ctx.mutant)

    return make_driver
