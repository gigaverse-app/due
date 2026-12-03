"""Provider receipts, projected application state and row locks at fused completion."""

import time
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event

import pytest
from django.db import connection, connections, transaction

from due.django.evidence.attempts import attempts_for
from due.django.models import DurableWorkState, EffectAttempt, EffectAttemptOutcome
from due.django.testing import make_due
from due.errors import EffectOutcomeUnknownError
from tests.harness.primitive import isolated_primitive_fixture as isolated_primitive_fixture
from tests.harness.self_work import SendChunk
from tests.harness.self_work import composed_inline_chunk_environment as composed_inline_chunk_environment

pytestmark = pytest.mark.django_db(transaction=True)


def test_suppressed_receipt_never_commits_terminal_work(composed_inline_chunk, monkeypatch):
    op = composed_inline_chunk
    monkeypatch.setattr(type(op), "fuse_progress_updates_reads", ())
    work = op.model.objects.create(universe="acme", bulk_keys=["a"])
    make_due(work)
    table = connection.ops.quote_name(EffectAttempt._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(
            "CREATE FUNCTION pg_temp.skip_receipt() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$"
        )
        cursor.execute(
            f"CREATE TRIGGER skip_receipt BEFORE UPDATE ON {table} FOR EACH ROW "
            "WHEN (NEW.outcome = 'applied') EXECUTE FUNCTION pg_temp.skip_receipt()"
        )
    try:
        with pytest.raises(EffectOutcomeUnknownError):
            op.attempt_execution(work.pk)
        work.refresh_from_db()
        assert work.state == DurableWorkState.UNKNOWN
        assert work.bulk_progress == []
        assert attempts_for(work).get().outcome == EffectAttemptOutcome.UNKNOWN
        assert SendChunk.calls == [(work.pk, ("a",))]
    finally:
        with connection.cursor() as cursor:
            cursor.execute(f"DROP TRIGGER skip_receipt ON {table}")
            cursor.execute("DROP FUNCTION pg_temp.skip_receipt()")


def test_completion_waits_for_work_before_locking_attempt(composed_inline_chunk, monkeypatch):
    op = composed_inline_chunk
    monkeypatch.setattr(type(op), "fuse_progress_updates_reads", ())
    work = op.model.objects.create(universe="acme", bulk_keys=["a"])
    make_due(work)
    pids = Queue()
    finishing = Event()
    send = type(op).send_batch

    def send_then_wait(instance, current, batch, payload):
        result = send(instance, current, batch, payload)
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            pids.put(cursor.fetchone()[0])
        assert finishing.wait(10)
        return result

    def worker():
        try:
            return op.attempt_execution(work.pk)
        finally:
            connections.close_all()

    monkeypatch.setattr(type(op), "send_batch", send_then_wait)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(worker)
        waiter = pids.get(timeout=10)
        with transaction.atomic(), connection.cursor() as cursor:
            op.model.objects.select_for_update().get(pk=work.pk)
            finishing.set()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [waiter])
                if cursor.fetchone()[0]:
                    break
                time.sleep(0.01)
            else:
                pytest.fail("completion never waited for the held work row")
            assert attempts_for(work).select_for_update(nowait=True).get().outcome == EffectAttemptOutcome.UNKNOWN
        assert future.result(timeout=5)
    assert SendChunk.calls == [(work.pk, ("a",))]
