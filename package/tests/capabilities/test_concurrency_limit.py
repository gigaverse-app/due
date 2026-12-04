"""
A keyed concurrency limit pauses executions without a slot and hands a freed slot to a waiting row.

Design and proof boundaries: docs/capabilities.md, "Limiting concurrent executions per key".
"""

from collections import Counter
from collections.abc import Hashable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta

import pytest
from django.core.exceptions import FieldDoesNotExist
from django.db import connections

from due.django.public import (
    ConcurrencyLimit,
    ContinueAfter,
    DurableWorkState,
    ExecutionResource,
    database_now,
    postgres_slots,
)
from due.django.testing import make_due
from tests.harness.primitive import (
    PrimitiveEffect,
    PrimitiveWork,
    primitive,
    record,
)
from tests.harness.primitive import (
    isolated_primitive_fixture as isolated_primitive_fixture,
)

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("isolated_primitive")]


@dataclass(frozen=True)
class _Slot:
    number: int | None


@dataclass
class _Slots:
    """In-memory slots; ``taken_elsewhere`` stands for holders in other processes."""

    limit: int
    taken_elsewhere: Counter[Hashable] = field(default_factory=Counter)

    @contextmanager
    def _open(self, key: Hashable) -> Iterator[_Slot]:
        number = self.taken_elsewhere[key] if self.taken_elsewhere[key] < self.limit else None
        yield _Slot(number)

    def resource(self) -> ExecutionResource[Hashable, _Slot]:
        return ExecutionResource(self._open)


def _limited(slots: _Slots, retry_after: timedelta = timedelta(seconds=5)) -> PrimitiveEffect:
    return replace(
        primitive,
        concurrency=ConcurrencyLimit(field="payload", slots=slots.resource(), retry_after=retry_after),
    )


def _waiting_row(limited: PrimitiveEffect, slots: _Slots, key: str) -> PrimitiveWork:
    """A row released because every slot of its key was held by another process."""
    work = record(key)
    slots.taken_elsewhere[key] = slots.limit
    assert limited.attempt_execution(work.pk)
    slots.taken_elsewhere[key] = 0
    work.refresh_from_db()
    assert work.last_error_code == "concurrency_limit"
    return work


@pytest.mark.parametrize("taken_elsewhere", [1, 0], ids=["no-free-slot", "control-free-slot"])
def test_an_execution_without_a_free_slot_releases_its_row_without_running(taken_elsewhere):
    slots = _Slots(limit=1)
    limited = _limited(slots)
    work = record("campaign")
    slots.taken_elsewhere["campaign"] = taken_elsewhere

    assert limited.attempt_execution(work.pk)

    work.refresh_from_db()
    if taken_elsewhere:
        assert PrimitiveEffect.calls == []
        assert (work.state, work.last_error_code) == (DurableWorkState.READY, "concurrency_limit")
        assert database_now() < work.available_at <= database_now() + timedelta(seconds=5)
        # A wait for a slot is not a failure: no retry budget is spent.
        assert work.rearm_count == 0
    else:
        assert PrimitiveEffect.calls == ["campaign"]
        assert (work.state, work.last_error_code) == (DurableWorkState.SUCCEEDED, "")


def test_a_freed_slot_is_handed_to_the_row_that_waited_longest_for_that_key():
    slots = _Slots(limit=1)
    limited = _limited(slots)
    first_waiter = _waiting_row(limited, slots, "campaign")
    second_waiter = _waiting_row(limited, slots, "campaign")
    other_key = _waiting_row(limited, slots, "other")
    running = record("campaign")
    PrimitiveEffect.deliveries.clear()

    assert limited.attempt_execution(running.pk)

    # One slot was freed, so exactly one waiter of that key is delivered now.
    assert [work_id for work_id, _ in PrimitiveEffect.deliveries] == [first_waiter.pk]
    first_waiter.refresh_from_db()
    assert first_waiter.state == DurableWorkState.QUEUED
    for still_waiting in (second_waiter, other_key):
        still_waiting.refresh_from_db()
        assert still_waiting.state == DurableWorkState.READY
        assert still_waiting.available_at > database_now()


def test_a_contended_execution_frees_no_slot_and_so_admits_no_waiter():
    slots = _Slots(limit=1)
    limited = _limited(slots)
    waiter = _waiting_row(limited, slots, "campaign")
    PrimitiveEffect.deliveries.clear()

    _waiting_row(limited, slots, "campaign")

    assert PrimitiveEffect.deliveries == []
    waiter.refresh_from_db()
    assert waiter.available_at > database_now()


def test_the_next_claim_clears_the_wait_marker():
    slots = _Slots(limit=1)
    limited = _limited(slots)
    work = _waiting_row(limited, slots, "campaign")
    make_due(work)

    assert limited.attempt_execution(work.pk)

    work.refresh_from_db()
    assert (work.state, work.last_error_code) == (DurableWorkState.SUCCEEDED, "")


def test_drain_runs_a_keys_unfinished_rows_in_order_including_rows_waiting_for_a_slot(monkeypatch):
    slots = _Slots(limit=1)
    limited = _limited(slots)
    ran: list[int] = []
    monkeypatch.setattr(PrimitiveEffect, "perform_effect", lambda self, work: ran.append(work.pk) or "done")
    first = record("campaign")
    waiting = _waiting_row(limited, slots, "campaign")
    last = record("campaign")
    other_key = record("other")

    assert limited.drain("campaign", order_by=("-pk",)) == 3

    assert ran == [last.pk, waiting.pk, first.pk]
    other_key.refresh_from_db()
    assert other_key.state == DurableWorkState.READY


def test_drain_does_nothing_when_the_key_has_no_free_slot():
    slots = _Slots(limit=1)
    limited = _limited(slots)
    work = record("campaign")
    slots.taken_elsewhere["campaign"] = 1

    assert limited.drain("campaign") == 0

    work.refresh_from_db()
    assert (work.state, PrimitiveEffect.calls) == (DurableWorkState.READY, [])


@pytest.mark.parametrize(
    ("returns_in", "expected_runs"),
    [(timedelta(seconds=3), 1), (timedelta(minutes=1), 0)],
    ids=["returns-within-linger", "control-left-to-recovery"],
)
def test_drain_waits_for_a_row_that_returns_within_its_linger(returns_in, expected_runs):
    slots = _Slots(limit=1)
    limited = _limited(slots)
    work = record("campaign")
    PrimitiveWork.objects.filter(pk=work.pk).update(available_at=database_now() + returns_in)
    waits: list[float] = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        make_due(work)

    assert limited.drain("campaign", linger=timedelta(seconds=10), sleep=sleep) == expected_runs

    if expected_runs:
        assert len(waits) == 1 and 0 < waits[0] <= 3
    else:
        assert waits == []


def test_drain_gives_up_on_a_row_that_looks_takeable_but_never_is(monkeypatch):
    slots = _Slots(limit=1)
    limited = _limited(slots)
    record("campaign")
    monkeypatch.setattr(PrimitiveEffect, "attempt_execution", lambda self, work_id: False)
    waited = 0.0

    def sleep(seconds: float) -> None:
        nonlocal waited
        waited += seconds

    assert limited.drain("campaign", linger=timedelta(seconds=1), sleep=sleep) == 0

    # Bounded by twice the linger, however long the row stays untaken.
    assert 0 < waited <= 2.2


def test_drain_stops_when_asked():
    slots = _Slots(limit=1)
    limited = _limited(slots)
    for _ in range(3):
        record("campaign")

    assert limited.drain("campaign", stop=lambda: bool(PrimitiveEffect.calls)) == 1

    assert PrimitiveEffect.calls == ["campaign"]


def test_drain_requires_a_declared_limit():
    with pytest.raises(TypeError, match="declares no concurrency limit"):
        primitive.drain("campaign")


def test_postgres_slots_are_shared_by_every_session_and_freed_on_release():
    slots = postgres_slots("tests-concurrency", limit=2)

    def from_another_session(key: str) -> int | None:
        try:
            with slots.acquire(key) as slot:
                return slot.number
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as other:
        with slots.acquire("campaign") as mine:
            assert mine.number == 0
            assert other.submit(from_another_session, "campaign").result() == 1
            # Another key has its own slots.
            assert other.submit(from_another_session, "other").result() == 0
        assert other.submit(from_another_session, "campaign").result() == 0


def test_a_postgres_slot_is_refused_while_other_sessions_hold_every_slot():
    slots = postgres_slots("tests-concurrency-full", limit=1)

    def from_another_session() -> int | None:
        try:
            with slots.acquire("campaign") as slot:
                return slot.number
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as other, slots.acquire("campaign") as mine:
        assert mine.number == 0
        assert other.submit(from_another_session).result() is None


def test_declarations_reject_what_cannot_be_enforced():
    with pytest.raises(FieldDoesNotExist):
        replace(primitive, concurrency=ConcurrencyLimit(field="missing", slots=_Slots(1).resource()))
    with pytest.raises(ValueError, match="positive integer"):
        postgres_slots("tests", limit=0)
    with pytest.raises(ValueError, match="retry_after must be positive"):
        ConcurrencyLimit(field="payload", slots=_Slots(1).resource(), retry_after=timedelta(0))
    with pytest.raises(ValueError, match="at most 64 characters"):
        ContinueAfter(timedelta(seconds=1), until=None, reason="x" * 65)
