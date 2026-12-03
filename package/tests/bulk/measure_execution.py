"""Measure direct bulk execution on a dedicated PostgreSQL cluster (PostgreSQL 15+).

From package/, run ../.venv/bin/python -m pytest -qs tests/bulk/measure_execution.py.
Set DUE_DATABASE_URL to use a latency proxy. The SELECT 1 probe measures that path.
Set DUE_BENCH_FUSED_PROJECTION=1 to measure the opt-in projected completion path.
WAL is cluster-wide. Keep other writers idle throughout the sample.
"""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from statistics import median, quantiles
from threading import Barrier
from time import perf_counter, thread_time

import pytest
from django.db import connection

from tests.harness.primitive import isolated_primitive_fixture as isolated_primitive_fixture
from tests.harness.self_work import ComposedInlineSendChunk, SendChunk
from tests.harness.self_work import composed_inline_chunk_environment as composed_inline_chunk_environment


class ProjectedChunk(ComposedInlineSendChunk):
    fuse_progress_updates_reads = ()

    def finalize_batch_is_noop(self, work, result):
        return bool(work.bulk_keys)


def server_counters() -> tuple[int, int]:
    # Read from the maintenance database so observing commits adds none to the test database.
    with connection._nodb_cursor() as cursor:
        cursor.execute(
            "SELECT xact_commit, pg_wal_lsn_diff(pg_current_wal_insert_lsn(), '0/0') "
            "FROM pg_stat_database WHERE datname = %s",
            [connection.settings_dict["NAME"]],
        )
        commits, wal = cursor.fetchone()
        return commits, int(wal)


@pytest.mark.parametrize("workers", [1, 8])
@pytest.mark.django_db(transaction=True)
def test_measure_completed_chunks(composed_inline_chunk: SendChunk, workers: int) -> None:
    operation = composed_inline_chunk
    if os.environ.get("DUE_BENCH_FUSED_PROJECTION") == "1":
        operation = ProjectedChunk.for_work(
            work=operation.model, input_fields=operation.input_fields, policy=operation.policy
        )
    members = [str(i) for i in range(10)]
    count = 96
    rows = operation.model.objects.bulk_create(
        [operation.model(universe="bench", bulk_keys=members) for _ in range(count + workers)]
    )
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_stat_force_next_flush()")

    initial = []
    ready = Barrier(workers, action=lambda: initial.append(server_counters()), timeout=30)

    def run(worker: int):
        try:
            assert operation.attempt_execution(rows[count + worker].pk)
            with connection.cursor() as cursor:
                probes = []
                for _ in range(9):
                    start = perf_counter()
                    cursor.execute("SELECT 1")
                    cursor.fetchone()
                    probes.append(perf_counter() - start)
                cursor.execute("SELECT pg_stat_force_next_flush()")
            ready.wait()
            elapsed = []
            start = perf_counter()
            cpu = thread_time()
            for row in rows[worker:count:workers]:
                before = perf_counter()
                assert operation.attempt_execution(row.pk)
                elapsed.append(perf_counter() - before)
            return start, perf_counter(), thread_time() - cpu, elapsed, probes
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        samples = list(pool.map(run, range(workers)))
    commits, wal = server_counters()
    assert len(SendChunk.calls) == len(rows)
    assert all(SendChunk.accepted_by_work[row.pk] == members for row in rows)
    assert operation.model.objects.filter(delivered=members, state="succeeded").count() == len(rows)
    durations = [value * 1000 for sample in samples for value in sample[3]]
    seconds = max(s[1] for s in samples) - min(s[0] for s in samples)
    print(
        json.dumps(
            dict(
                workers=workers,
                jobs=count,
                members=len(members),
                select1_ms=1000 * median(t for s in samples for t in s[4]),
                jobs_per_second=count / seconds,
                p50_ms=median(durations),
                p95_ms=quantiles(durations, n=100, method="inclusive")[94],
                worker_cpu_us_per_member=1e6 * sum(s[2] for s in samples) / (count * len(members)),
                commits_per_job=(commits - initial[0][0]) / count,
                wal_bytes_per_job=(wal - initial[0][1]) / count,
            )
        )
    )
