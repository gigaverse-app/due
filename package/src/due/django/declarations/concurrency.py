"""Keyed execution limits: at most N executions at once among work sharing a key."""

import hashlib
from collections.abc import Hashable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

from django.db import Error, connection

from due.django.declarations.execution_resources import ExecutionResource

#: ``last_error_code`` of a row released only because its key had no free slot.
CONCURRENCY_WAIT = "concurrency_limit"


class ConcurrencySlot(Protocol):
    """What a slot resource yields: ``number`` is None when every slot of the key is taken."""

    @property
    def number(self) -> int | None: ...


class ConcurrencySlotLost(RuntimeError):
    """The database session that held a slot was replaced, so the slot is no longer held."""


@dataclass(frozen=True, slots=True)
class _PostgresSlot:
    number: int | None
    session: object


def _lock_id(name: str, key: Hashable, number: int) -> int:
    digest = hashlib.sha256(f"due:concurrency:{name}:{key!r}:{number}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def postgres_slots(name: str, limit: int) -> ExecutionResource[Hashable, ConcurrencySlot]:
    """
    ``limit`` slots per key, held as PostgreSQL session advisory locks.

    A slot is taken without waiting and belongs to the database session, so it
    is shared by every process and released when its holder's session ends.
    ``name`` separates this limit's keys from any other limit's.
    """
    if not name:
        raise ValueError("a slot namespace is required")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("a concurrency limit must be a positive integer")

    @contextmanager
    def open_slot(key: Hashable) -> Iterator[ConcurrencySlot]:
        held: int | None = None
        with connection.cursor() as cursor:
            for number in range(limit):
                cursor.execute("SELECT pg_try_advisory_lock(%s)", [_lock_id(name, key, number)])
                if cursor.fetchone()[0]:
                    held = number
                    break
        slot = _PostgresSlot(held, connection.connection)
        try:
            yield slot
        finally:
            if held is not None and connection.connection is slot.session:
                _unlock(_lock_id(name, key, held))

    def validate(slot: ConcurrencySlot) -> None:
        assert isinstance(slot, _PostgresSlot)
        if connection.connection is not slot.session:
            raise ConcurrencySlotLost(f"{name}: the session holding this slot was replaced")

    return ExecutionResource(open_slot, validate)


def _unlock(lock_id: int) -> None:
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [lock_id])
    except Error:
        if connection.in_atomic_block:
            raise
        # The session cannot run the unlock; ending it releases the slot.
        connection.close()


@dataclass(frozen=True, slots=True)
class ConcurrencyLimit[KeyT: Hashable, SlotT: ConcurrencySlot]:
    """
    Run at most a fixed number of executions at once among work rows sharing ``field``'s value.

    ``slots`` hands out the key's slots; ``postgres_slots`` is the stock
    implementation. An execution that finds none free releases its row for
    ``retry_after`` without spending failure budget. When a holder lets go of
    its slot, the longest-waiting row of that key is made due and delivered,
    so a waiting row does not sit out the rest of ``retry_after``. Rows whose
    ``field`` is null are not limited.
    """

    field: str
    slots: ExecutionResource[KeyT, SlotT]
    retry_after: timedelta = timedelta(seconds=5)

    def __post_init__(self) -> None:
        if not self.field:
            raise ValueError("a concurrency limit names the work field that groups rows")
        if self.retry_after <= timedelta(0):
            raise ValueError("retry_after must be positive")
