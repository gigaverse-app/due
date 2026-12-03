"""Fused Phase A (claim + attempt) and Phase B (receipt + completion) contracts."""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection, models, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from due.bulk import BulkOutcome, BulkOutcomeState, BulkResult
from due.django.capabilities.bulk import BulkRetryNeeded
from due.django.evidence.attempts import attempts_for
from due.django.identities import attempt_key_field
from due.django.models import DurableWorkState, EffectAttempt, EffectAttemptOutcome
from due.django.runtime.coordination import database_now
from due.django.testing import make_due
from due.errors import EffectOutcomeUnknownError
from tests.harness.bulk import result
from tests.harness.primitive import isolated_primitive_fixture as isolated_primitive_fixture
from tests.harness.self_work import SendChunk
from tests.harness.self_work import composed_inline_chunk_environment as composed_inline_chunk_environment

pytestmark = pytest.mark.django_db(transaction=True)


def test_fused_happy_path_runs_in_two_commits_for_claim_and_delivery(composed_inline_chunk):
    operation = composed_inline_chunk
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"])
    make_due(work)

    with CaptureQueriesContext(connection) as queries:
        assert operation.attempt_execution(work.pk)

    sqls = [q["sql"] for q in queries]
    statements = [sql for sql in sqls if not sql.startswith(("BEGIN", "COMMIT", "SAVEPOINT", "RELEASE"))]
    # Phase A: 2 statements in 1 transaction (claim/lock, then fresh-snapshot checked insert).
    # Phase B: 1 autocommit CTE (lock work + APPLIED receipt + SUCCEEDED settlement).
    assert len(statements) == 3, sqls
    assert sum(sql == "COMMIT" for sql in sqls) == 1, sqls
    work.refresh_from_db()
    attempt = attempts_for(work).get()
    assert work.state == DurableWorkState.SUCCEEDED
    assert work.delivered == ["a", "b"] and work.product_status == "a,b"
    assert attempt.outcome == EffectAttemptOutcome.APPLIED
    assert not attempt.repair_pending and not attempt.receipt_pending

    # Same 2-commit path when accepting a QUEUED delivery token with expected_revision.
    token = uuid4()
    queued = operation.model.objects.create(
        universe="acme",
        bulk_keys=["c", "d"],
        state=DurableWorkState.QUEUED,
        fencing_token=token,
        lease_expires_at=database_now() + timedelta(seconds=60),
    )
    with CaptureQueriesContext(connection) as delivery_queries:
        assert operation.attempt_execution(queued.pk, token, expected_revision=queued.desired_revision)

    delivery_sqls = [q["sql"] for q in delivery_queries]
    delivery_statements = [
        sql for sql in delivery_sqls if not sql.startswith(("BEGIN", "COMMIT", "SAVEPOINT", "RELEASE"))
    ]
    assert len(delivery_statements) == 3, delivery_sqls
    assert sum(sql == "COMMIT" for sql in delivery_sqls) == 1, delivery_sqls
    queued.refresh_from_db()
    queued_attempt = attempts_for(queued).get()
    assert queued.state == DurableWorkState.SUCCEEDED
    assert queued.delivered == ["c", "d"] and queued.product_status == "c,d"
    assert queued_attempt.outcome == EffectAttemptOutcome.APPLIED
    assert not queued_attempt.repair_pending and not queued_attempt.receipt_pending


def test_phase_a_waiting_claim_sees_attempt_committed_by_lock_holder(composed_inline_chunk):
    """A Phase A claim waiting on the work row lock must see an UNKNOWN attempt committed by the lock holder."""
    operation = composed_inline_chunk
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"])
    make_due(work)
    ready = Event()
    waiter_pid: list[int] = []

    def waiter() -> bool:
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                row = cursor.fetchone()
                assert row is not None
                waiter_pid.append(row[0])
            ready.set()
            return operation.attempt_execution(work.pk)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                row = cursor.fetchone()
                assert row is not None
                holder_pid = row[0]
            operation.model.objects.select_for_update().get(pk=work.pk)
            EffectAttempt.objects.create(
                work_model=operation.model._meta.label_lower,
                **{attempt_key_field(operation.model): work.pk},
                claim_token=uuid4(),
                desired_revision=work.desired_revision,
                started_at=database_now(),
                receipt={"members": ["a", "b"], "result": []},
            )
            future = pool.submit(waiter)
            assert ready.wait(5), "waiting session never started"
            deadline = time.monotonic() + 5.0
            blocked = False
            while time.monotonic() < deadline:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT %s = ANY(pg_blocking_pids(%s))", (holder_pid, waiter_pid[0]))
                    row = cursor.fetchone()
                    if row is not None and row[0]:
                        blocked = True
                        break
                time.sleep(0.01)
            assert blocked, "Phase A session never blocked on the work lock holder"
        with pytest.raises(EffectOutcomeUnknownError):
            future.result(timeout=5)
    assert attempts_for(work).count() == 1
    assert SendChunk.calls == []
    work.refresh_from_db()
    assert work.state == DurableWorkState.UNKNOWN


def test_fused_phases_use_primary_write_routing(composed_inline_chunk):
    """Fused Phase A and Phase B never consult db_for_read."""

    class RejectReplicaRead:
        def db_for_read(self, model, **hints):
            raise AssertionError("fused coordination writes must use write routing")

        def db_for_write(self, model, **hints):
            return "default"

    operation = composed_inline_chunk
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"])
    make_due(work)
    with override_settings(DATABASE_ROUTERS=[RejectReplicaRead()]):
        assert operation.attempt_execution(work.pk)
    work.refresh_from_db()
    assert work.state == DurableWorkState.SUCCEEDED
    assert work.delivered == ["a", "b"]


def test_fused_phase_b_fence_loss_keeps_durable_receipt_for_recovery_without_resend(composed_inline_chunk, monkeypatch):
    operation = composed_inline_chunk
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"])
    make_due(work)
    send = SendChunk.send_batch
    replacement_token = uuid4()

    def send_while_fence_lost(self, current, batch, payload):
        # Simulate another worker stealing the claim while the provider call is in flight.
        operation.model.objects.filter(pk=current.pk).update(fencing_token=replacement_token)
        return send(self, current, batch, payload)

    monkeypatch.setattr(SendChunk, "send_batch", send_while_fence_lost)
    assert not operation.attempt_execution(work.pk)

    work.refresh_from_db()
    attempt = attempts_for(work).get()
    assert work.state == DurableWorkState.CLAIMED
    assert work.fencing_token == replacement_token
    assert work.delivered == []
    assert attempt.outcome == EffectAttemptOutcome.APPLIED
    assert attempt.repair_pending and attempt.receipt_pending
    assert len(SendChunk.calls) == 1

    # Recovery settles the committed receipt without repeating the provider call.
    operation.recover()
    work.refresh_from_db()
    attempt.refresh_from_db()
    assert work.state == DurableWorkState.SUCCEEDED
    assert work.delivered == ["a", "b"] and work.product_status == "a,b"
    assert not attempt.repair_pending and not attempt.receipt_pending
    assert len(SendChunk.calls) == 1


def test_fused_phase_b_falls_back_cleanly_when_diagnostics_mutate_receipt_concurrently(
    composed_inline_chunk, monkeypatch
):
    operation = composed_inline_chunk
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"])
    make_due(work)
    send = SendChunk.send_batch

    def send_with_concurrent_diagnostics(self, current, batch, payload):
        operation.record_receipt_diagnostics(batch.attempt_id, {"trace": "sideband"})
        return send(self, current, batch, payload)

    monkeypatch.setattr(SendChunk, "send_batch", send_with_concurrent_diagnostics)
    assert operation.attempt_execution(work.pk)

    work.refresh_from_db()
    attempt = attempts_for(work).get()
    assert work.state == DurableWorkState.SUCCEEDED
    assert work.delivered == ["a", "b"]
    assert attempt.receipt is not None
    assert attempt.receipt["diagnostics"] == {"trace": "sideband"}
    assert not attempt.repair_pending and not attempt.receipt_pending
    assert len(SendChunk.calls) == 1


def test_fused_phase_b_commits_receipt_before_propagating_progress_updates_error(composed_inline_chunk, monkeypatch):
    operation = composed_inline_chunk
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"])
    make_due(work)

    def broken_projection(self, current, progress):
        raise RuntimeError("projection boom")

    with monkeypatch.context() as fault:
        fault.setattr(type(operation), "progress_updates", broken_projection)
        with pytest.raises(RuntimeError, match="projection boom"):
            operation.attempt_execution(work.pk)

    attempt = attempts_for(work).get()
    assert attempt.outcome == EffectAttemptOutcome.APPLIED
    assert attempt.repair_pending and attempt.receipt_pending
    assert len(SendChunk.calls) == 1

    operation.recover()
    work.refresh_from_db()
    attempt.refresh_from_db()
    assert work.state == DurableWorkState.SUCCEEDED
    assert work.delivered == ["a", "b"]
    assert not attempt.repair_pending and not attempt.receipt_pending
    assert len(SendChunk.calls) == 1


def test_fused_phase_b_db_error_still_commits_receipt_independently(composed_inline_chunk):
    operation = composed_inline_chunk
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"])
    make_due(work)
    constraint = models.CheckConstraint(
        name="test_fused_refuse_succeeded_state",
        condition=~models.Q(state=DurableWorkState.SUCCEEDED),
    )
    with connection.schema_editor() as editor:
        editor.add_constraint(operation.model, constraint)
    try:
        with pytest.raises(Exception, match="test_fused_refuse_succeeded_state"):
            operation.attempt_execution(work.pk)
        attempt = attempts_for(work).get()
        assert attempt.outcome == EffectAttemptOutcome.APPLIED
        assert attempt.repair_pending and attempt.receipt_pending
        assert len(SendChunk.calls) == 1
    finally:
        with connection.schema_editor() as editor:
            editor.remove_constraint(operation.model, constraint)

    operation.recover()
    work.refresh_from_db()
    attempt = attempts_for(work).get()
    assert work.state == DurableWorkState.SUCCEEDED
    assert work.delivered == ["a", "b"]
    assert not attempt.repair_pending and not attempt.receipt_pending
    assert len(SendChunk.calls) == 1


def test_fused_phase_b_skips_when_items_are_retryable_and_completes_on_retry(composed_inline_chunk):
    operation = composed_inline_chunk
    SendChunk.script.extend(
        [
            BulkResult(
                items=(
                    result("a").items[0],
                    BulkOutcome(key="b", state=BulkOutcomeState.RETRYABLE, reason="throttle"),
                )
            ),
            result("b"),
        ]
    )
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"])
    make_due(work)

    # Round 1 only completes "a"; max_rounds=1 leaves "b" retryable without falsely marking SUCCEEDED.
    with pytest.raises(BulkRetryNeeded):
        operation.attempt_execution(work.pk)
    work.refresh_from_db()
    assert work.state == DurableWorkState.RETRYABLE
    assert work.delivered == ["a"]
    assert SendChunk.calls == [(work.pk, ("a", "b"))]

    # Round 2 sends only "b" (non-empty bulk_progress skips Phase A inline shortcut) and finishes cleanly.
    make_due(work)
    assert operation.attempt_execution(work.pk)
    work.refresh_from_db()
    assert work.state == DurableWorkState.SUCCEEDED
    assert work.delivered == ["a", "b"] and work.product_status == "a,b"
    assert SendChunk.calls == [(work.pk, ("a", "b")), (work.pk, ("b",))]


def test_non_noop_finalize_batch_opts_out_of_phase_b_and_runs_under_fence(composed_inline_chunk, monkeypatch):
    operation = composed_inline_chunk
    observed: list[tuple[object, list[str]]] = []

    def real_finalize_batch(self, current, batch_result):
        observed.append((current.pk, [item.key for item in batch_result.items]))

    monkeypatch.setattr(type(operation), "finalize_batch", real_finalize_batch)
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"])
    make_due(work)

    assert operation.attempt_execution(work.pk)
    work.refresh_from_db()
    assert work.state == DurableWorkState.SUCCEEDED
    assert observed == [(work.pk, ["a", "b"])]
