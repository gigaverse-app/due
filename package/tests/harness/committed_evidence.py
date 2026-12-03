"""Discard process-local evidence and prove registered recovery still settles it."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from unittest.mock import patch
from uuid import UUID

from pytest_obligation.contract import ExtraProof
from pytest_obligation.evidence.observation import assert_observation
from pytest_obligation.profiles.eventual_convergence import (
    ConvergentWrite,
    assert_convergent_write_contract,
    assert_unsettled_state_converges,
)
from pytest_obligation.regression_controls import RegressionControl
from pytest_obligation.worker_death import WorkerDied

from due.django.conformance.delivery import WorkTableDelivery
from due.django.conformance.regressions import _with_duplicate_effect, _without_recovery
from due.django.evidence.attempts import attempts_for
from due.django.models import DurableWorkState, EffectAttemptOutcome
from due.django.testing import make_due
from tests.harness.self_work import ComposedInlineSendChunk, SendChunk


@dataclass(frozen=True)
class ReceiptSnapshot:
    identity: UUID
    delivered: tuple[str, ...]
    accepted: tuple[str, ...]


@contextmanager
def lost_handoff(capability: SendChunk, *, before_entry_commit: bool = False) -> Iterator[ConvergentWrite]:
    with WorkTableDelivery(capability).session() as delivery:

        def observe(identity: UUID) -> ReceiptSnapshot:
            # OBSERVE independent product state and the provider's acceptance ledger.
            return ReceiptSnapshot(
                identity,
                tuple(capability.model.objects.get(pk=identity).delivered),
                tuple(SendChunk.accepted_by_work.get(identity, [])),
            )

        def make(*, crash: bool) -> ReceiptSnapshot:
            # ARRANGE real product intent. Production owns claims and receipt writes.
            work = capability.model.objects.create(universe="acme", bulk_keys=["a", "b"])
            make_due(work)
            boundary = "finalize_started" if before_entry_commit else "apply"
            original = getattr(SendChunk, boundary)

            def interrupt(instance, current, *args):
                outcome = original(instance, current, *args)
                if crash:
                    # FAULT: death inside entry rolls back the attempt. After apply, the receipt survives.
                    raise WorkerDied(f"worker stopped after {boundary}")
                return outcome

            # EXTERNAL SEAM: SendChunk records actual provider calls independently.
            with patch.object(SendChunk, boundary, interrupt):
                try:
                    capability.attempt_execution(work.pk)
                except WorkerDied:
                    pass
            snapshot = observe(work.pk)
            if crash and before_entry_commit:
                assert not snapshot.accepted and not snapshot.delivered
            return snapshot

        def recover(state: ReceiptSnapshot) -> ReceiptSnapshot:
            # REAL PRODUCTION: registered recovery, without the interrupted context.
            delivery.recover()
            return observe(state.identity)

        yield ConvergentWrite(
            name="uncommitted entry" if before_entry_commit else "lost committed evidence handoff",
            settled_state=partial(make, crash=False),
            unsettled_state=partial(make, crash=True),
            apply_evidence=recover,
            is_settled=lambda state: state.delivered == state.accepted == ("a", "b"),
        )


def prove_lost_handoff(capability: SendChunk, *, before_entry_commit: bool = False) -> None:
    # ARRANGE: fresh product rows in lost_handoff.
    # REAL PRODUCTION: attempt_execution and registered WorkTableDelivery recovery.
    # EXTERNAL SEAM: SendChunk records provider acceptance across the interrupted boundary.
    # OBSERVE: durable delivered members and exact external acceptance counts.
    with lost_handoff(capability, before_entry_commit=before_entry_commit) as binding:
        assert_convergent_write_contract(binding)


def committed_evidence_proofs(capability: SendChunk) -> tuple[ExtraProof, ...]:
    return (
        ExtraProof(
            name="uncommitted_entry_recovery",
            run=partial(prove_lost_handoff, capability, before_entry_commit=True),
            transactional=True,
        ),
        ExtraProof(name="lost_committed_evidence", run=partial(prove_lost_handoff, capability), transactional=True),
        *(
            ExtraProof(
                name=f"lost_handoff_detects_{name}",
                run=RegressionControl(
                    binding=partial(lost_handoff, capability),
                    proof=assert_unsettled_state_converges,
                    regression=partial(fault, capability),
                    match="did not settle",
                ),
                transactional=True,
            )
            for name, fault in (("lost_recovery", _without_recovery), ("duplicate_effect", _with_duplicate_effect))
        ),
    )


def prove_projected_finalization(capability: SendChunk, *, raise_in_predicate: bool) -> None:
    # ARRANGE a work row whose declared finalizer depends on application progress.
    # REAL PRODUCTION: attempt_execution performs the complete crossing.
    # EXTERNAL SEAM: SendChunk records each provider call independently.
    # OBSERVE the application callback, its visible evidence, and terminal state.
    events = []

    class FinalizingChunk(ComposedInlineSendChunk):
        fuse_progress_updates_reads = ()

        def finalize_batch_is_noop(self, work, result):
            if raise_in_predicate:
                raise ValueError("unavailable settlement hint")
            return not (work.bulk_progress and work.delivered)

        def finalize_batch(self, work, result):
            events.append((list(work.delivered), attempts_for(work).get().outcome))

    op = FinalizingChunk.for_work(work=capability.model, input_fields=capability.input_fields, policy=capability.policy)
    work = op.model.objects.create(universe="acme", bulk_keys=["a"])
    make_due(work)
    assert op.attempt_execution(work.pk)
    work.refresh_from_db()
    assert_observation(
        (work.state, events, [keys for pk, keys in SendChunk.calls if pk == work.pk]),
        (DurableWorkState.SUCCEEDED, [(["a"], EffectAttemptOutcome.APPLIED)], [("a",)]),
        because="terminal work has a finalized product and a definite receipt for exactly one send",
    )


def projected_finalization_proofs(capability: SendChunk) -> tuple[ExtraProof, ...]:
    return tuple(
        ExtraProof(
            name=f"projected_finalization_{case}",
            run=partial(prove_projected_finalization, capability, raise_in_predicate=raises),
            transactional=True,
        )
        for case, raises in (("after_progress", False), ("after_hint_failure", True))
    )
