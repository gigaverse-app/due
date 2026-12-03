"""Entry samples database time and existing evidence under the same work lock."""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import patch

import pytest
from django.db import close_old_connections, connection, transaction
from django.test.utils import CaptureQueriesContext

from due.django.evidence.attempts import attempts_for, record_effect_attempt
from due.django.identities import attempt_key_field
from due.django.models import EffectAttempt, EffectAttemptOutcome
from due.django.runtime.coordination import WorkOwnershipLost, claim_work, database_now
from due.django.testing import make_due, use_database_clock
from due.errors import EffectOutcomeUnknownError
from tests.harness.primitive import isolated_primitive_fixture as isolated_primitive_fixture
from tests.harness.self_work import inline_chunk_environment as inline_chunk_environment

pytestmark = pytest.mark.django_db(transaction=True)


def prepare_claim(capability):
    work = capability.model.objects.create(universe="acme", bulk_keys=["a"])
    make_due(work)
    claim = claim_work(capability.model, work.pk, lease_duration=timedelta(minutes=1))
    assert claim is not None
    return claim


def test_entry_combines_clock_and_existing_evidence_without_an_extra_read(inline_chunk):
    claim = prepare_claim(inline_chunk)
    with CaptureQueriesContext(connection) as queries:
        attempt = record_effect_attempt(claim)
    # Two statements inside one transaction: acquire the work lock first, then
    # sample post-lock clock_timestamp(), check evidence on a fresh READ COMMITTED
    # snapshot, and insert the UNKNOWN attempt in one statement.
    statements = [query["sql"] for query in queries if query["sql"].startswith(("SELECT", "INSERT", "WITH", "UPDATE"))]
    assert len(statements) == 2, statements
    assert "FOR UPDATE" in statements[0]
    assert "clock_timestamp()" in statements[1]
    assert "INSERT INTO" in statements[1]
    assert attempt.outcome == EffectAttemptOutcome.UNKNOWN
    assert attempt.started_at < claim.work.lease_expires_at
    with pytest.raises(EffectOutcomeUnknownError):
        record_effect_attempt(claim)
    assert attempts_for(claim.work).count() == 1


@pytest.mark.parametrize("renew", [False, True])
def test_waiting_entry_sees_attempt_committed_by_lock_holder(inline_chunk, renew):
    """A session waiting on the work lock must see an UNKNOWN attempt committed by the lock holder."""
    claim = prepare_claim(inline_chunk)
    work = claim.work
    ready = Event()
    waiter_pid: list[int] = []

    def waiter() -> None:
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                row = cursor.fetchone()
                assert row is not None
                waiter_pid.append(row[0])
            ready.set()
            record_effect_attempt(claim, renew_for=timedelta(minutes=1) if renew else None)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                row = cursor.fetchone()
                assert row is not None
                holder_pid = row[0]
            type(work).objects.select_for_update().get(pk=work.pk)
            EffectAttempt.objects.create(
                work_model=type(work)._meta.label_lower,
                **{attempt_key_field(type(work)): work.pk},
                claim_token=claim.token,
                desired_revision=claim.desired_revision,
                started_at=database_now(),
                receipt={"members": ["a"], "result": []},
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
            assert blocked, "second session never blocked on the work lock holder"
        with pytest.raises(EffectOutcomeUnknownError):
            future.result(timeout=5)
    assert attempts_for(work).count() == 1


def test_entry_preserves_controlled_clock_and_refuses_expired_lease(inline_chunk):
    claim = prepare_claim(inline_chunk)
    boundary = claim.work.lease_expires_at
    with use_database_clock(lambda: boundary), pytest.raises(WorkOwnershipLost):
        record_effect_attempt(claim)
    assert not attempts_for(claim.work).exists()
    earlier = boundary - timedelta(seconds=1)
    with use_database_clock(lambda: earlier):
        attempt = record_effect_attempt(claim)
    assert attempt.started_at == earlier


def test_adopter_evidence_override_remains_authoritative(inline_chunk):
    claim = prepare_claim(inline_chunk)
    with patch.object(type(claim.work), "has_possible_effect", return_value=True) as custom:
        with pytest.raises(EffectOutcomeUnknownError):
            record_effect_attempt(claim)
    custom.assert_called_once()
    assert not attempts_for(claim.work).exists()
