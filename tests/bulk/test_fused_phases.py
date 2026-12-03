"""Fused Phase A (claim + attempt) and Phase B (receipt + completion) contracts."""

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection, connections, models, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from due.bulk import BulkOutcome, BulkOutcomeState, BulkResult, BulkRetryPolicy
from due.django.capabilities.bulk import BulkRetryNeeded, DurableBulkExternalOperation
from due.django.evidence.attempts import attempts_for
from due.django.identities import attempt_key_field
from due.django.models import DurableWorkState, EffectAttempt, EffectAttemptOutcome
from due.django.runtime.coordination import ContinueAfter, WorkOwnershipLost, database_now
from due.django.testing import make_due
from due.errors import EffectOutcomeUnknownError
from tests.harness.bulk import result
from tests.harness.primitive import isolated_primitive_fixture as isolated_primitive_fixture
from tests.harness.self_work import ComposedInlineSendChunk, SendChunk
from tests.harness.self_work import composed_inline_chunk_environment as composed_inline_chunk_environment

pytestmark = pytest.mark.django_db(transaction=True)


class FusedInlineSendChunk(ComposedInlineSendChunk):
    """Inline composed bulk operation using the default bulk_progress-only projection (Phase A + Phase B)."""

    progress_updates = DurableBulkExternalOperation.progress_updates  # pyrefly: ignore[bad-override]


def _fused_operation(parent: SendChunk, cls: type[SendChunk] = FusedInlineSendChunk) -> SendChunk:
    return cls.for_work(work=parent.model, input_fields=parent.input_fields, policy=parent.policy)


def test_fused_happy_path_runs_in_two_commits_for_claim_and_delivery(composed_inline_chunk):
    operation = _fused_operation(composed_inline_chunk)
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"])
    make_due(work)

    with CaptureQueriesContext(connection) as queries:
        assert operation.attempt_execution(work.pk)

    sqls = [q["sql"] for q in queries]
    statements = [sql for sql in sqls if not sql.startswith(("BEGIN", "COMMIT", "SAVEPOINT", "RELEASE"))]
    # Phase A: 2 statements in 1 transaction (claim/lock, then fresh-snapshot checked insert).
    # Phase B: 1 autocommit CTE (lock work + lock attempt + SUCCEEDED settlement + APPLIED receipt).
    assert len(statements) == 3, sqls
    assert sum(sql == "COMMIT" for sql in sqls) == 1, sqls
    work.refresh_from_db()
    attempt = attempts_for(work).get()
    assert work.state == DurableWorkState.SUCCEEDED
    assert [item["key"] for item in work.bulk_progress] == ["a", "b"]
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
    assert [item["key"] for item in queued.bulk_progress] == ["c", "d"]
    assert queued_attempt.outcome == EffectAttemptOutcome.APPLIED
    assert not queued_attempt.repair_pending and not queued_attempt.receipt_pending


def test_phase_a_waiting_claim_sees_attempt_committed_by_lock_holder(composed_inline_chunk):
    """A Phase A claim waiting on the work row lock must see an UNKNOWN attempt committed by the lock holder."""
    operation = _fused_operation(composed_inline_chunk)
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

    operation = _fused_operation(composed_inline_chunk)
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"])
    make_due(work)
    with override_settings(DATABASE_ROUTERS=[RejectReplicaRead()]):
        assert operation.attempt_execution(work.pk)
    work.refresh_from_db()
    assert work.state == DurableWorkState.SUCCEEDED
    assert [item["key"] for item in work.bulk_progress] == ["a", "b"]


def test_fused_phase_b_fence_loss_keeps_durable_receipt_for_recovery_without_resend(composed_inline_chunk, monkeypatch):
    operation = _fused_operation(composed_inline_chunk)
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
    assert work.bulk_progress == []
    assert attempt.outcome == EffectAttemptOutcome.APPLIED
    assert attempt.repair_pending and attempt.receipt_pending
    assert len(SendChunk.calls) == 1

    # Recovery settles the committed receipt without repeating the provider call.
    operation.recover()
    work.refresh_from_db()
    attempt.refresh_from_db()
    assert work.state == DurableWorkState.SUCCEEDED
    assert [item["key"] for item in work.bulk_progress] == ["a", "b"]
    assert not attempt.repair_pending and not attempt.receipt_pending
    assert len(SendChunk.calls) == 1


def test_fused_phase_b_falls_back_cleanly_when_diagnostics_mutate_receipt_concurrently(
    composed_inline_chunk, monkeypatch
):
    operation = _fused_operation(composed_inline_chunk)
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
    assert [item["key"] for item in work.bulk_progress] == ["a", "b"]
    assert attempt.receipt is not None
    assert attempt.receipt["diagnostics"] == {"trace": "sideband"}
    assert not attempt.repair_pending and not attempt.receipt_pending
    assert len(SendChunk.calls) == 1


def test_custom_progress_updates_commits_receipt_before_executing_projection(composed_inline_chunk):
    """Application-supplied progress_updates runs only after the receipt commits independently."""
    observed_from_other_session: list[tuple[str, bool, bool, int]] = []

    class ObserveCommittedReceipt(ComposedInlineSendChunk):
        def progress_updates(self, work, progress):
            def inspect_receipt():
                try:
                    attempt = attempts_for(work).get()
                    assert attempt.receipt is not None
                    observed_from_other_session.append(
                        (
                            attempt.outcome,
                            attempt.repair_pending,
                            attempt.receipt_pending,
                            len(attempt.receipt["result"]),
                        )
                    )
                finally:
                    connections.close_all()

            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(inspect_receipt).result(timeout=5)
            raise RuntimeError("projection boom")

    operation = _fused_operation(composed_inline_chunk, ObserveCommittedReceipt)
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"])
    make_due(work)

    with pytest.raises(RuntimeError, match="projection boom"):
        operation.attempt_execution(work.pk)

    # Another session saw the committed APPLIED receipt BEFORE progress_updates raised or exited.
    assert observed_from_other_session == [(EffectAttemptOutcome.APPLIED, True, True, 2)]
    attempt = attempts_for(work).get()
    assert attempt.outcome == EffectAttemptOutcome.APPLIED
    assert attempt.repair_pending and attempt.receipt_pending
    assert len(SendChunk.calls) == 1

    composed_inline_chunk.recover()
    work.refresh_from_db()
    attempt.refresh_from_db()
    assert work.state == DurableWorkState.SUCCEEDED
    assert work.delivered == ["a", "b"]
    assert not attempt.repair_pending and not attempt.receipt_pending
    assert len(SendChunk.calls) == 1


def test_custom_progress_updates_reads_current_fields_under_lock(composed_inline_chunk):
    """Concurrent application updates made during provider I/O are visible to progress_updates."""

    class UpdateStatus(ComposedInlineSendChunk):
        def send_batch(self, work, batch, payload):
            def update():
                try:
                    self.model.objects.filter(pk=work.pk).update(product_status="edited")
                finally:
                    connections.close_all()

            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(update).result(timeout=5)
            return super().send_batch(work, batch, payload)

        def progress_updates(self, work, progress) -> dict[str, object]:
            return {"product_status": f"{work.product_status}/done"}

    operation = _fused_operation(composed_inline_chunk, UpdateStatus)
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"], product_status="initial")
    assert operation.attempt_execution(work.pk)
    work.refresh_from_db()
    assert work.product_status == "edited/done"


def test_fused_phase_b_db_error_still_commits_receipt_independently(composed_inline_chunk):
    operation = _fused_operation(composed_inline_chunk)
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
    assert [item["key"] for item in work.bulk_progress] == ["a", "b"]
    assert not attempt.repair_pending and not attempt.receipt_pending
    assert len(SendChunk.calls) == 1


@pytest.mark.parametrize("cls", [FusedInlineSendChunk, ComposedInlineSendChunk])
def test_suppressed_settlement_remains_repairable(composed_inline_chunk, cls):
    """A BEFORE UPDATE trigger returning NULL leaves the receipt APPLIED and repairable."""
    operation = _fused_operation(composed_inline_chunk, cls)
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"])
    table = connection.ops.quote_name(operation.model._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(
            """
            CREATE FUNCTION pg_temp.skip_completion() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN IF NEW.state = 'succeeded' THEN RETURN NULL; END IF; RETURN NEW; END $$
            """
        )
        cursor.execute(
            f"CREATE TRIGGER skip_success BEFORE UPDATE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION pg_temp.skip_completion()"
        )
    try:
        with pytest.raises(RuntimeError, match="completion disappeared"):
            operation.attempt_execution(work.pk)
        work.refresh_from_db()
        assert work.state != DurableWorkState.SUCCEEDED
        attempt = attempts_for(work).get()
        assert (attempt.outcome, attempt.repair_pending, attempt.receipt_pending) == (
            EffectAttemptOutcome.APPLIED,
            True,
            True,
        )
    finally:
        with connection.cursor() as cursor:
            cursor.execute(f"DROP TRIGGER skip_success ON {table}")
            cursor.execute("DROP FUNCTION pg_temp.skip_completion()")


def test_phase_a_respects_custom_pending_keys(composed_inline_chunk):
    class OnePerCall(FusedInlineSendChunk):
        def pending_keys(self, work):
            return super().pending_keys(work)[:1]

    operation = _fused_operation(composed_inline_chunk, OnePerCall)
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"])
    with pytest.raises(BulkRetryNeeded):
        operation.attempt_execution(work.pk)
    assert SendChunk.calls == [(work.pk, ("a",))]
    attempt = attempts_for(work).get()
    assert attempt.receipt is not None
    assert attempt.receipt["members"] == ["a"]


def test_phase_a_exhausted_budget_leaves_zero_attempts(composed_inline_chunk, monkeypatch):
    operation = _fused_operation(composed_inline_chunk)
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"])
    clock = iter((0.0, 10_000_000.0))
    monkeypatch.setattr("due.bulk.time", SimpleNamespace(monotonic=lambda: next(clock)))
    with pytest.raises(BulkRetryNeeded):
        operation.attempt_execution(work.pk)
    assert SendChunk.calls == []
    assert list(attempts_for(work).values_list("outcome", flat=True)) == []


def test_validation_error_is_final_and_not_retried(composed_inline_chunk):
    calls: list[object] = []

    class CheckOnce(FusedInlineSendChunk):
        def validate_applied_effect_evidence(self, result):
            calls.append(result)
            if len(calls) == 1:
                raise ValueError("domain check failed")

    operation = _fused_operation(composed_inline_chunk, CheckOnce)
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"])
    with pytest.raises(EffectOutcomeUnknownError) as exc_info:
        operation.attempt_execution(work.pk)
    assert isinstance(exc_info.value.__cause__, ValueError)
    assert len(calls) == 1
    assert attempts_for(work).get().outcome == EffectAttemptOutcome.UNKNOWN


def test_fused_phase_b_skips_when_items_are_retryable_and_completes_on_retry(composed_inline_chunk):
    operation = _fused_operation(composed_inline_chunk)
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
    assert [item["key"] for item in work.bulk_progress if item["state"] == "complete"] == ["a"]
    assert SendChunk.calls == [(work.pk, ("a", "b"))]

    # Round 2 sends only "b" (non-empty bulk_progress skips Phase A inline shortcut) and finishes cleanly.
    make_due(work)
    assert operation.attempt_execution(work.pk)
    work.refresh_from_db()
    assert work.state == DurableWorkState.SUCCEEDED
    assert [item["key"] for item in work.bulk_progress] == ["a", "b"]
    assert SendChunk.calls == [(work.pk, ("a", "b")), (work.pk, ("b",))]


def test_non_noop_finalize_batch_opts_out_of_phase_b_and_runs_under_fence(composed_inline_chunk, monkeypatch):
    operation = _fused_operation(composed_inline_chunk)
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


def _non_txn_statements(queries: CaptureQueriesContext) -> tuple[list[str], int]:
    sqls = [q["sql"] for q in queries]
    stmts = [sql for sql in sqls if not sql.startswith(("BEGIN", "COMMIT", "SAVEPOINT", "RELEASE"))]
    return stmts, sum(sql == "COMMIT" for sql in sqls)


def _run_in_other_session(fn):
    def wrapped():
        try:
            fn()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(wrapped).result(timeout=5)


def test_fused_custom_projection_scope_and_pure_validation(composed_inline_chunk):
    """Custom progress_updates + pure_evidence_validation + execution_scope + finalize_batch_is_noop."""
    events: list[str] = []
    defer_in_scope = False
    noop_finalize = True
    reject_evidence = False

    class ProjectedBulk(ComposedInlineSendChunk):
        pure_evidence_validation = True
        fuse_progress_updates_reads = ("product_status",)

        @contextmanager
        def execution_scope(self, work):
            events.append("scope_enter")
            try:
                if defer_in_scope:
                    yield ContinueAfter(timedelta(seconds=30), until=None)
                    return
                yield None
            finally:
                events.append("scope_exit")

        def validate_applied_effect_evidence(self, result):
            events.append("validate")
            if reject_evidence:
                raise ValueError("invalid provider verdict")

        def progress_updates(self, work, progress) -> dict[str, object]:
            return {"product_status": f"{work.product_status}/done({len(progress.items)})"}

        def finalize_batch_is_noop(self, work, result) -> bool:
            return noop_finalize

        def finalize_batch(self, work, result) -> None:
            events.append("finalize")

    operation = _fused_operation(composed_inline_chunk, ProjectedBulk)

    # 1. execution_scope ContinueAfter short-circuits cleanly without sending.
    defer_in_scope = True
    deferred = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"], product_status="init")
    make_due(deferred)
    assert operation.attempt_execution(deferred.pk)
    deferred.refresh_from_db()
    assert deferred.state == DurableWorkState.READY
    assert SendChunk.calls == []
    assert events == ["scope_enter", "scope_exit"]

    # 2. Happy path fuses receipt + bulk_progress (from receipt) + product_status + SUCCEEDED in 1 CTE.
    defer_in_scope = False
    events.clear()
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"], product_status="init")
    make_due(work)
    with CaptureQueriesContext(connection) as queries:
        assert operation.attempt_execution(work.pk)
    stmts, commits = _non_txn_statements(queries)
    # Overriding execution_scope runs claim -> (SELECT FOR UPDATE + INSERT attempt) -> Phase B CTE (4 stmts, 1 COMMIT).
    assert len(stmts) == 4, stmts
    assert commits == 1
    assert "payload AS MATERIALIZED" in stmts[-1]
    assert "xmin =" in stmts[-1]
    work.refresh_from_db()
    assert work.state == DurableWorkState.SUCCEEDED
    assert work.product_status == "init/done(2)"
    assert events == ["scope_enter", "validate", "scope_exit"]

    # 3. Non-noop finalize_batch_is_noop opts out of Phase B and runs finalize_batch under fence.
    noop_finalize = False
    events.clear()
    work2 = operation.model.objects.create(universe="acme", bulk_keys=["c"], product_status="init")
    make_due(work2)
    assert operation.attempt_execution(work2.pk)
    work2.refresh_from_db()
    assert work2.state == DurableWorkState.SUCCEEDED
    assert work2.product_status == "init/done(1)"
    assert events == ["scope_enter", "validate", "scope_exit", "finalize"]

    # 4. Pure validation failure runs once and preserves NOT_APPLIED contradiction precedence.
    noop_finalize = True
    reject_evidence = True
    events.clear()
    bad = operation.model.objects.create(universe="acme", bulk_keys=["d"], product_status="init")
    make_due(bad)
    with pytest.raises(EffectOutcomeUnknownError) as exc_info:
        operation.attempt_execution(bad.pk)
    assert isinstance(exc_info.value.__cause__, ValueError)
    assert events == ["scope_enter", "validate", "scope_exit"]
    assert attempts_for(bad).get().outcome == EffectAttemptOutcome.UNKNOWN

    # If the attempt was concurrently marked NOT_APPLIED, contradiction error wins over validation error.
    events.clear()
    contra = operation.model.objects.create(universe="acme", bulk_keys=["e"], product_status="init")
    make_due(contra)

    def mark_not_applied(self, current, batch, payload):
        EffectAttempt.objects.filter(pk=batch.attempt_id).update(
            outcome=EffectAttemptOutcome.NOT_APPLIED,
            observed_at=database_now(),
            repair_pending=False,
            receipt_pending=False,
        )
        return super(ProjectedBulk, self).send_batch(current, batch, payload)

    ProjectedBulk.send_batch = mark_not_applied  # type: ignore[method-assign]
    with pytest.raises(EffectOutcomeUnknownError) as contra_exc:
        operation.attempt_execution(contra.pk)
    assert "contradicts definite non-application" in str(contra_exc.value.__cause__)


@pytest.mark.parametrize("clear_xmin", [False, True], ids=["via-xmin", "via-check-fields"])
def test_fused_projection_detects_concurrent_edit_with_and_without_xmin(composed_inline_chunk, clear_xmin, monkeypatch):
    """Concurrent writes during provider I/O fail the Phase B guard (both xmin and check_fields) and fall back."""

    class ConcurrentEdit(ComposedInlineSendChunk):
        fuse_progress_updates_reads = ("product_status",)

        def send_batch(self, work, batch, payload):
            _run_in_other_session(lambda: self.model.objects.filter(pk=work.pk).update(product_status="edited"))
            return super().send_batch(work, batch, payload)

        def progress_updates(self, work, progress) -> dict[str, object]:
            return {"product_status": f"{work.product_status}/done"}

    operation = _fused_operation(composed_inline_chunk, ConcurrentEdit)
    if clear_xmin:
        orig_try = ConcurrentEdit._try_fused_inline_completion

        def try_without_xmin(self, work, claim, attempt, batch_result, *, work_xmin=None):
            return orig_try(self, work, claim, attempt, batch_result, work_xmin=None)

        monkeypatch.setattr(ConcurrentEdit, "_try_fused_inline_completion", try_without_xmin)

    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"], product_status="initial")
    make_due(work)
    with CaptureQueriesContext(connection) as queries:
        assert operation.attempt_execution(work.pk)
    stmts, _ = _non_txn_statements(queries)
    cte_sql = next(sql for sql in stmts if "locked_work AS MATERIALIZED" in sql)
    assert ("xmin =" in cte_sql) is (not clear_xmin)
    assert ("IS NOT DISTINCT FROM" in cte_sql) is clear_xmin

    work.refresh_from_db()
    attempt = attempts_for(work).get()
    assert work.state == DurableWorkState.SUCCEEDED
    assert work.product_status == "edited/done"
    assert attempt.outcome == EffectAttemptOutcome.APPLIED
    assert not attempt.repair_pending and not attempt.receipt_pending
    assert len(SendChunk.calls) == 1


def test_fused_projection_safety_guards(composed_inline_chunk):
    """Invalid fuse_progress_updates_reads raises at init; projection errors or disallowed fields fall back safely."""

    class BadReadField(ComposedInlineSendChunk):
        fuse_progress_updates_reads = ("nonexistent_column",)

    with pytest.raises(ValueError, match="fuse_progress_updates_reads"):
        _fused_operation(composed_inline_chunk, BadReadField)

    # Disallowed field returned by progress_updates falls back without losing receipt durability.
    class DisallowedUpdate(ComposedInlineSendChunk):
        fuse_progress_updates_reads = ("product_status",)

        def progress_updates(self, work, progress) -> dict[str, object]:
            return {"state": DurableWorkState.SUCCEEDED}

    bad_update_op = _fused_operation(composed_inline_chunk, DisallowedUpdate)
    work_bad = bad_update_op.model.objects.create(universe="acme", bulk_keys=["a"])
    make_due(work_bad)
    with pytest.raises(ValueError, match="progress_updates"):
        bad_update_op.attempt_execution(work_bad.pk)
    attempt = attempts_for(work_bad).get()
    assert attempt.outcome == EffectAttemptOutcome.APPLIED and attempt.repair_pending

    # Exception inside progress_updates falls back so the APPLIED receipt commits independently.
    class ExplodingProjection(ComposedInlineSendChunk):
        fuse_progress_updates_reads = ("product_status",)

        def progress_updates(self, work, progress) -> dict[str, object]:
            raise RuntimeError("projection error")

    boom_op = _fused_operation(composed_inline_chunk, ExplodingProjection)
    work_boom = boom_op.model.objects.create(universe="acme", bulk_keys=["b"])
    make_due(work_boom)
    with pytest.raises(RuntimeError, match="projection error"):
        boom_op.attempt_execution(work_boom.pk)
    attempt_boom = attempts_for(work_boom).get()
    assert attempt_boom.outcome == EffectAttemptOutcome.APPLIED and attempt_boom.repair_pending
    composed_inline_chunk.recover()
    work_boom.refresh_from_db()
    assert work_boom.state == DurableWorkState.SUCCEEDED
    assert len(SendChunk.calls) == 2


def test_fused_partial_round_retains_xmin_and_fresh_claim_skips_redundant_update(composed_inline_chunk):
    """Partial rounds fuse progress + return new_xmin for round 2; fresh claim _effect_entry avoids work UPDATE."""

    class MultiRoundProjected(ComposedInlineSendChunk):
        fuse_progress_updates_reads = ("product_status",)

        def before_batch(self, work):
            return None

        def progress_updates(self, work, progress) -> dict[str, object]:
            done = sum(1 for item in progress.items if item.state is BulkOutcomeState.COMPLETE)
            return {"product_status": f"done={done}"}

    operation = replace(
        _fused_operation(composed_inline_chunk, MultiRoundProjected),
        bulk_policy=BulkRetryPolicy(max_rounds=2, wall_clock_budget=timedelta(seconds=30), delay=None),
    )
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
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"], product_status="init")
    make_due(work)

    with CaptureQueriesContext(connection) as queries:
        assert operation.attempt_execution(work.pk)

    stmts, _ = _non_txn_statements(queries)
    work_table = connection.ops.quote_name(operation.model._meta.db_table)
    # Between claim UPDATE and round-1 attempt INSERT, fresh-claim _effect_entry uses SELECT FOR UPDATE (no UPDATE).
    first_insert_idx = next(i for i, sql in enumerate(stmts) if "INSERT INTO" in sql and "due_effectattempt" in sql)
    work_updates_before_attempt = [sql for sql in stmts[1:first_insert_idx] if f"UPDATE {work_table}" in sql]
    assert work_updates_before_attempt == [], stmts[: first_insert_idx + 1]

    # Round 1 uses fused Phase B with xmin =; after resume() renews the lease, round 2 falls back to check_fields.
    fused_ctes = [sql for sql in stmts if "locked_work AS MATERIALIZED" in sql]
    assert len(fused_ctes) == 2, stmts
    assert "xmin =" in fused_ctes[0], fused_ctes[0]
    assert "IS NOT DISTINCT FROM" in fused_ctes[1], fused_ctes[1]

    work.refresh_from_db()
    assert work.state == DurableWorkState.SUCCEEDED
    assert work.product_status == "done=2"
    assert [item["key"] for item in work.bulk_progress] == ["a", "b"]
    assert SendChunk.calls == [(work.pk, ("a", "b")), (work.pk, ("b",))]

    # Stolen fence before _effect_entry is still rejected even inside the fresh-claim window.
    stolen = operation.model.objects.create(universe="acme", bulk_keys=["c"], product_status="init")
    make_due(stolen)

    class StealInBeforeBatch(MultiRoundProjected):
        def before_batch(self, work):
            self.model.objects.filter(pk=work.pk).update(fencing_token=uuid4())
            return None

    stolen_op = _fused_operation(composed_inline_chunk, StealInBeforeBatch)
    with pytest.raises(WorkOwnershipLost):
        stolen_op.attempt_execution(stolen.pk)
    assert attempts_for(stolen).count() == 0
