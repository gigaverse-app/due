"""Claim, execution and settlement kernel for work-table effects.

See docs/architecture.md for Due's guarantees and integration boundaries, and
contracts/claim_and_settlement/ for the executable Quint behavioral contract.
"""

import json
import logging
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from functools import partial
from typing import TYPE_CHECKING, Any, TypeVar, cast
from uuid import UUID, uuid4, uuid7

from django.core.exceptions import EmptyResultSet
from django.db import DEFAULT_DB_ALIAS, connection, connections, models, transaction
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models import Count, F, Min, Q, QuerySet
from django.db.models.functions import Now
from django.db.models.sql.compiler import SQLCompiler

from due.django.declarations.eligibility import ExecutionEligibility
from due.django.declarations.external_services import execution_external_services
from due.django.identities import WorkId, attempt_key_field
from due.django.integration import current_universe_scope, pin_after_write
from due.django.models import (
    ATTENTION_WORK_STATES,
    TERMINAL_WORK_STATES,
    DurableWork,
    DurableWorkState,
    EffectAttempt,
)
from due.django.runtime._delivery import dispatch_recovery_page as _dispatch_recovery_page
from due.django.runtime._sql import (
    EvidenceMode,
    accept_delivery_eligible_sql,
    accept_delivery_sql,
    claim_work_eligible_sql,
    claim_work_sql,
    has_standard_model_loader,
    hydrate_row,
    hydrate_started_effect_attempt,
    insert_checked_attempt_sql,
    locked_row_sql,
    model_sql_meta,
    renew_work_sql,
    save_single_completion,
    write_db_alias,
)
from due.django.runtime.counters import saturating_increment
from due.django.runtime.metrics import (
    DurableWorkOperation,
    RecoveryPhase,
    record_execution_eligibility,
    record_outstanding,
    record_work_census,
    record_work_operation,
)
from due.django.runtime.recovery_pass import RecoveryPass, recovery_pass_for
from due.django.runtime.settlement_writes import can_combine_saves, is_combining_receipt_writes
from due.errors import WorkDeferredError, WorkFailureDisposition, provider_wait_delay

if TYPE_CHECKING:
    from django.db.models.sql.compiler import _AsSqlType

logger = logging.getLogger(__name__)

WorkT = TypeVar("WorkT", bound=DurableWork)
ResultT = TypeVar("ResultT")
NowFn = Callable[[], datetime]
Publisher = Callable[[int, UUID], object] | Callable[[UUID, UUID], object]


def publish_work(publish: Publisher, identity: WorkId, token: UUID) -> object:
    """Invoke the publisher bound to this model's selected primary-key type.

    Preserve integer-only callback annotations for existing integer adopters.
    The model determines which callback contract applies, not a text coercion.
    """
    return cast(Callable[[WorkId, UUID], object], publish)(identity, token)


CLAIMABLE_STATES = (
    DurableWorkState.READY,
    DurableWorkState.RETRYABLE,
)
ACTIVE_STATES = (
    DurableWorkState.READY,
    DurableWorkState.QUEUED,
    DurableWorkState.CLAIMED,
    DurableWorkState.RETRYABLE,
    DurableWorkState.UNKNOWN,
)


@dataclass(frozen=True, slots=True)
class ContinueAfter:
    """Wait without spending the failure budget; ``until=None`` explicitly keeps watching."""

    delay: timedelta
    until: datetime | None
    #: Recorded as the waiting row's ``last_error_code``; a claim clears it.
    reason: str = ""

    def __post_init__(self) -> None:
        if self.delay <= timedelta(0):
            raise ValueError("continuation delay must be positive")
        if self.until is not None and self.until.utcoffset() is None:
            raise ValueError("continuation deadline must be timezone-aware")
        if len(self.reason) > 64:
            raise ValueError("continuation reason must contain at most 64 characters")


@dataclass(frozen=True, slots=True)
class ReopenAfter:
    """Current inputs were applied, but retained evidence requires another repair."""

    delay: timedelta
    reason: str

    def __post_init__(self) -> None:
        if self.delay <= timedelta(0):
            raise ValueError("repair delay must be positive")
        if not self.reason or len(self.reason) > 64:
            raise ValueError("repair reason must contain 1 to 64 characters")


@dataclass(frozen=True, slots=True)
class _PreparedWorkUpdates:
    """Validated in-memory fields to include in this transaction's completion save.

    Internal preparation owns validation and hook compatibility. This value is
    scoped to one locked row and invocation; it never carries replay authority.
    """

    fields: tuple[str, ...]
    clear_inline_attempt_id: UUID | None = None


class ClaimFusion(StrEnum):
    """
    Whether a database-only transition may take its claim in its own transaction.

    A fused claim saves the claim's write and commit, but a process that dies
    inside the transition rolls the attempt count back with it. ``AUTO`` fuses
    only an attempt that starts within the effect's fusion window of the row's
    availability. A rollback never moves availability, so every death makes the
    next attempt later; once late, attempts take committed claims and count.
    """

    NEVER = "never"
    AUTO = "auto"
    ALWAYS = "always"


@dataclass(frozen=True, slots=True)
class _UncommittedClaim:
    """What a fused claim's row still stores, and the attempt count it will record."""

    state: str
    token: UUID
    attempt_count: int


@dataclass(frozen=True, slots=True)
class WorkClaim[ClaimedWorkT: DurableWork]:
    """
    Immutable ownership facts committed by one successful claim.

    The model instance is the typed input snapshot handed to the handler. The
    fence facts are copied separately so refreshing or otherwise mutating that
    instance cannot make a stalled worker adopt its successor's ownership.
    """

    work: ClaimedWorkT
    token: UUID
    claim_generation: int
    desired_revision: int
    #: A fused claim is not committed: the locked row still has this stored state and token.
    uncommitted: _UncommittedClaim | None = None
    #: PostgreSQL tuple xmin captured at claim/accept time for optimistic row-unchanged checks.
    work_xmin: str | None = field(default=None, repr=False, compare=False)

    @property
    def work_id(self) -> WorkId:
        assert isinstance(self.work.pk, (int, UUID)), "work rows use integer or UUID primary keys"
        return self.work.pk

    @property
    def model(self) -> type[ClaimedWorkT]:
        return type(self.work)

    def owned_work(self) -> QuerySet[ClaimedWorkT]:
        """Select this captured claim's authority; callers own locking and lease checks."""
        return self.model.objects.filter(**self._authority())

    def _authority(self) -> dict[str, object]:
        stored = self.uncommitted
        return {
            "pk": self.work_id,
            "state": DurableWorkState.CLAIMED if stored is None else stored.state,
            "fencing_token": self.token if stored is None else stored.token,
            "desired_revision": self.desired_revision,
        }

    def owns_locked(self, current: ClaimedWorkT) -> bool:
        """Check the same predicate on a freshly locked row, never a claim snapshot."""
        return type(current) is self.model and all(
            getattr(current, name) == value for name, value in self._authority().items()
        )

    def unrecorded_fields(self) -> dict[str, object]:
        """Claim bookkeeping a fused claim writes with its settlement; nothing once a claim is committed."""
        if self.uncommitted is None:
            return {}
        return {
            "fencing_token": self.token,
            "claim_generation": self.claim_generation,
            "attempt_count": self.uncommitted.attempt_count,
        }

    def locked_work(self, *, renew_for: timedelta | None = None) -> ClaimedWorkT | None:
        """Read current ownership without rebuilding a fixed ORM query.

        Custom managers and multi-table models keep their ordinary query path.
        No model data, authority decision or database clock is cached.
        """
        manager = self.model.objects
        if type(manager) is not models.Manager or self.model._meta.parents:
            if renew_for is not None:
                raise ValueError("combined renewal requires a plain work table")
            return self.owned_work().select_for_update().first()
        row = locked_row(manager, self._authority(), subject="work", renew_for=renew_for)
        if renew_for is not None:
            if row is None:
                _record_renewal(self.model, False)
            else:
                transaction.on_commit(partial(_record_renewal, self.model, True))
        return row


def locked_row[RowT: models.Model](
    manager: models.Manager[RowT], lookup: Mapping[str, object], *, subject: str, renew_for: timedelta | None = None
) -> RowT | None:
    """Lock and hydrate one row matching exact column equalities, optionally renewing its lease.

    This is always a database read, never a cached row. Direct hydration retains
    Django field conversion, from_db and model init signals while keeping the
    SQL static for prepared statement reuse. Locking uses the manager's write
    routing and requires the caller's transaction. Callers own the decision that
    the manager's plain table read is the authoritative visibility; custom
    managers and multi-table models must use the ORM.
    """
    model = manager.model
    alias = manager.select_for_update().db
    db = connections[alias]
    if not db.in_atomic_block:
        raise transaction.TransactionManagementError(f"{subject} locking requires a transaction")
    params: list[Any] = list(lookup.values())
    if renew_for is None:
        sql = locked_row_sql(model, alias, tuple(lookup))
    else:
        meta = model_sql_meta(model, alias)
        predicates = []
        for name in lookup:
            col = meta.quoted_columns_by_name.get(name)
            if col is None:
                field_obj = model._meta.get_field(name)
                assert isinstance(field_obj, models.Field)
                col = db.ops.quote_name(cast(str, field_obj.column))
            predicates.append(f"{col} = %s")
        predicate = " AND ".join(predicates)
        # The renewal UPDATE acquires the lock and returns the fresh inputs.
        # Both assignments use statement start, so lock wait consumes the lease.
        compiler = manager.all().query.get_compiler(using=alias)
        clock, clock_params = compiler.compile(_database_statement_clock())
        expiry = meta.quoted_columns_by_name["lease_expires_at"]
        updated = meta.quoted_columns_by_name["updated_at"]
        sql = (
            f"UPDATE {meta.table} SET {expiry} = {clock} + %s, {updated} = {clock} "
            f"WHERE {predicate} RETURNING {meta.columns_sql}"
        )
        params = [*clock_params, renew_for, *clock_params, *params]
    if not has_standard_model_loader(model):
        rows = list(manager.raw(sql, params, using=alias))
        return rows[0] if rows else None
    with db.cursor() as cursor:
        # Identifiers come from cached model metadata; every value is a bound
        # parameter, and FOR UPDATE / UPDATE retains serialization with late writers.
        cursor.execute(sql, params)
        row = cursor.fetchone()
    return None if row is None else hydrate_row(model, db, row, alias)


class WorkOwnershipLost(RuntimeError):
    """Raised before provider I/O when this worker no longer owns the claim."""


@dataclass(slots=True)
class _SettlementScope:
    work: DurableWork
    active: bool = True


_settlement: ContextVar[_SettlementScope | None] = ContextVar("durable_work_settlement", default=None)


def require_fenced_settlement(work: DurableWork) -> None:
    """Canonical product writers may run only in this work's current settlement."""
    scope = _settlement.get()
    if scope is None or not scope.active or scope.work is not work or not connection.in_atomic_block:
        raise RuntimeError("product publication requires this work's fenced settlement")


def finalize_under_fence[WorkT: DurableWork, ResultT](work: WorkT, finalize: Callable[[WorkT], ResultT]) -> ResultT:
    """Run local publication under caller-held authority, within its transaction."""
    if not connection.in_atomic_block:
        raise RuntimeError("fenced settlement requires a transaction and caller-held locks")
    scope = _SettlementScope(work)
    token = _settlement.set(scope)
    try:
        return finalize(work)
    finally:
        scope.active = False  # A copied context cannot keep the permission after return.
        _settlement.reset(token)


@dataclass(frozen=True, slots=True)
class _ClaimAttemptSpec:
    """Static parameters enabling a 2-statement single-tx claim/accept + initial attempt."""

    evidence_mode: EvidenceMode
    inline_bulk: bool
    wall_clock_budget: timedelta | None = None
    max_rounds: int = 1


@dataclass(frozen=True, slots=True)
class _PreRecordedClaim:
    """Phase A attempt and first-round budget admission state handed to the handler."""

    attempt: EffectAttempt | None = None
    started_monotonic: float | None = None
    first_round_budget_checked: bool = False
    first_round_budget_exhausted: bool = False


@dataclass(slots=True)
class _SuccessHandoff[WorkT: DurableWork]:
    """Invocation-local preparation; the ordinary completion still owns all locks.

    Bind to the exact returned object so a wrapping handler that substitutes its
    result cannot accidentally settle another crossing's retained evidence.
    """

    result: object = None
    prepare: Callable[[WorkT], _PreparedWorkUpdates | None] | None = None
    pre_recorded_attempt: EffectAttempt | None = None
    started_monotonic: float | None = None
    first_round_budget_checked: bool = False
    first_round_budget_exhausted: bool = False
    allow_fused_completion: bool = False
    completed: bool = False
    lease_renewed_monotonic: float | None = None
    work_xmin: str | None = None

    def for_result(self, result: object) -> Callable[[WorkT], _PreparedWorkUpdates | None] | None:
        return self.prepare if result is self.result else None

    def consume_pre_recorded_attempt(self) -> EffectAttempt | None:
        attempt = self.pre_recorded_attempt
        if attempt is not None:
            self.pre_recorded_attempt = None
        return attempt


@dataclass(frozen=True, slots=True)
class WorkExecutionContext[ClaimedWorkT: DurableWork]:
    """Lease-aware operations available while executing one immutable claim."""

    claim: WorkClaim[ClaimedWorkT]
    lease_duration: timedelta
    _success: _SuccessHandoff[ClaimedWorkT] = field(
        default_factory=_SuccessHandoff, init=False, repr=False, compare=False
    )

    @contextmanager
    def _effect_entry(self) -> Iterator[timedelta | None]:
        """Pass renewal to the attempt writer when it can acquire the first lock."""
        model = self.claim.model
        if (
            type(self) is WorkExecutionContext
            and model.work_owner_field is None
            and type(model.objects) is models.Manager
            and not model._meta.parents
            and write_db_alias(model) == DEFAULT_DB_ALIAS
        ):
            renewed_at = self._success.lease_renewed_monotonic
            fresh_window = min(1.0, self.lease_duration.total_seconds() * 0.05)
            if (
                _read_database_clock is _default_read_database_clock
                and renewed_at is not None
                and (time.monotonic() - renewed_at) < fresh_window
            ):
                yield None
            else:
                yield self.lease_duration
        else:
            # A separate owner lock may wait. Start the existing lease clock before
            # that wait, and preserve overridden entry guards and manager visibility.
            with self.external_call():
                yield None

    @contextmanager
    def external_call(self) -> Iterator[None]:
        """
        Check and renew before ordinary provider calls inside this block.

        This is an entry guard, not a lock held at the provider. Worker hard
        limits must remain shorter than the lease, including legacy routes.
        """

        require_autocommit()
        if not renew_work(self.claim, lease_duration=self.lease_duration):
            raise WorkOwnershipLost(
                f"lost {self.claim.model._meta.label_lower} claim {self.claim.work_id} before provider I/O"
            )
        yield


def require_autocommit() -> None:
    """A nested atomic block does not commit a claim before external I/O."""
    if connection.in_atomic_block or not connection.get_autocommit():
        raise RuntimeError("durable-work dispatch/execution requires autocommit")


def database_now() -> datetime:
    """Read the coordination clock from PostgreSQL, the lease authority."""
    return _read_database_clock()[0]


ClockReading = tuple[datetime, bool | None]
"""The live database instant, and whether the optional ``exists`` query matched (``None`` when not asked)."""


def _read_database_clock(exists: QuerySet | None = None) -> ClockReading:
    """Post-lock clock transport: the one seam ``use_database_clock`` replaces.

    ``clock_timestamp()`` is the live instant, so a sample taken after a row
    lock counts any lock wait. Given ``exists``, its predicate is answered in
    the same round trip; Django compiles it, so its semantics keep one owner.
    No predicate, evidence or timestamp is cached. The statement-stable
    ``_database_statement_clock`` is a different instant and stays separate.
    """
    if exists is not None and exists.db != DEFAULT_DB_ALIAS:
        # A custom evidence router keeps its existing cross-database behavior.
        return _read_database_clock()[0], exists.exists()
    sql, params = "SELECT clock_timestamp()", None
    if exists is not None:
        subquery, params = exists.query.exists().get_compiler(using=exists.db).as_sql()
        sql = f"SELECT clock_timestamp(), EXISTS ({subquery})"
    with connection.cursor() as cursor:
        # Static coordination SQL around a Django-generated subquery; no request
        # or domain data reaches the SQL text, and all values remain bound.
        # nosemgrep: python.django.security.audit.raw-query.raw-query
        cursor.execute(sql, params)
        row = cursor.fetchone()
    assert row is not None, "PostgreSQL must return its current timestamp"
    value = row[0]
    assert isinstance(value, datetime), "PostgreSQL timestamp must decode to datetime"
    if exists is None:
        return value, None
    matched = row[1]
    assert isinstance(matched, bool), "PostgreSQL EXISTS must decode to bool"
    return value, matched


_default_read_database_clock = _read_database_clock


def _database_statement_clock() -> models.Expression:
    """One statement-stable database time, replaceable by the public test clock."""
    return Now()


def _resolve_statement_clock(now: NowFn) -> tuple[bool, datetime | None]:
    """Sample the statement clock once: returns (use_pg_now, concrete_datetime_or_None)."""
    if now is not database_now:
        return False, now()
    expr = _database_statement_clock()
    if type(expr) is Now:
        return True, None
    if isinstance(expr, models.Value) and isinstance(expr.value, datetime):
        return False, expr.value
    return False, None


def statement_time(now: NowFn) -> datetime:
    """
    The time a write or filter uses, without a separate clock round trip.

    The default database clock is evaluated by the statement that uses it, so a
    lock wait still counts against that instant. Explicitly supplied clocks keep
    their callable contract. Django writes the expression and filters by it.
    """
    return cast(datetime, _database_statement_clock()) if now is database_now else now()


class DatabaseTime(Now):
    """
    The coordination clock as part of a query, for static predicates such as eligibility.

    ``Q(owner__expires_at__lte=DatabaseTime())`` lets an ``ExecutionEligibility``
    stay static, so a claim judges it with the time it selects the row at instead
    of a separate clock read. It compiles to the current coordination clock each
    time a query is compiled, so ``use_database_clock`` controls it like every
    other coordination read, even in a predicate built before the clock changed.
    """

    def as_postgresql(self, compiler: SQLCompiler, connection: BaseDatabaseWrapper, **extra_context: Any) -> _AsSqlType:
        return compiler.compile(_database_statement_clock())


def claim_work[WorkT: DurableWork](
    model: type[WorkT],
    work_id: WorkId,
    *,
    lease_duration: timedelta,
    now: NowFn = database_now,
    queued: bool = False,
    expected_revision: int | None = None,
    eligibility: ExecutionEligibility | None = None,
) -> WorkClaim[WorkT] | None:
    """
    Claim one due row and return the exact in-memory fenced instance.

    INVARIANT: the row lock and state re-read are the claim arbitration point.
    Returning this instance, rather than refetching after commit, prevents a
    stalled worker from adopting a successor's fencing token. Synchronous
    callers' expected revision is checked here before any claim mutation.
    """
    if can_combine_saves(model) and has_standard_model_loader(model):
        claimed = _claim_work_fast(
            model,
            work_id,
            lease_duration=lease_duration,
            now=now,
            queued=queued,
            expected_revision=expected_revision,
            eligibility=eligibility,
        )
        if claimed is not _USE_FALLBACK:
            return cast(WorkClaim[WorkT] | None, claimed)

    with transaction.atomic():
        work = _select_claimable(model, work_id, now=now, expected_revision=expected_revision, eligibility=eligibility)
        if work is None:
            record_work_operation(
                model._meta.label_lower,
                DurableWorkOperation.CLAIM_MISSED,
            )
            return None
        _take_claim(work, queued=queued, lease_duration=lease_duration)
        work.save(update_fields=[*_CLAIM_FIELDS, "updated_at"])
    record_work_operation(
        model._meta.label_lower,
        DurableWorkOperation.CLAIMED,
    )
    return WorkClaim(
        work=work,
        token=work.fencing_token,
        claim_generation=work.claim_generation,
        desired_revision=work.desired_revision,
    )


_USE_FALLBACK = object()


def _compile_eligible_candidate_sql(candidates: QuerySet[Any], alias: str) -> tuple[str, list[Any]] | None:
    """Compile a 1-row eligible-pk subquery; returns None when the filter is statically empty."""
    try:
        sql, params = candidates.values_list("pk", flat=True)[:1].query.get_compiler(using=alias).as_sql()
    except EmptyResultSet:
        return None
    return sql, list(params)


def _claim_from_row[WorkT: DurableWork](
    model: type[WorkT],
    db: Any,
    row: tuple[Any, ...],
    alias: str,
    *,
    token: UUID | None = None,
) -> WorkClaim[WorkT]:
    work = hydrate_row(model, db, row[:-1], alias)
    work_xmin = str(row[-1]) if row[-1] is not None else None
    claim_token = token if token is not None else work.fencing_token
    assert claim_token is not None
    return WorkClaim(
        work=work,
        token=claim_token,
        claim_generation=work.claim_generation,
        desired_revision=work.desired_revision,
        work_xmin=work_xmin,
    )


def _claim_work_fast[WorkT: DurableWork](
    model: type[WorkT],
    work_id: WorkId,
    *,
    lease_duration: timedelta,
    now: NowFn,
    queued: bool,
    expected_revision: int | None,
    eligibility: ExecutionEligibility | None,
) -> WorkClaim[WorkT] | None | object:
    """Single-statement atomic claim via UPDATE ... RETURNING (or WITH candidate CTE)."""
    needs_time = eligibility is not None and eligibility.requires_time
    if needs_time:
        use_now, claimed_at = False, now()
    else:
        use_now, claimed_at = _resolve_statement_clock(now)
        if not use_now and claimed_at is None:
            return _USE_FALLBACK

    alias = write_db_alias(model)
    db = connections[alias]
    target_state = DurableWorkState.QUEUED.value if queued else DurableWorkState.CLAIMED.value
    token = uuid4()

    if eligibility is None:
        sql = claim_work_sql(model, alias, expected_revision is not None, use_now)
        params: list[Any]
        if use_now:
            params = [target_state, token, lease_duration, work_id]
        else:
            assert claimed_at is not None
            params = [target_state, token, claimed_at + lease_duration, claimed_at, work_id, claimed_at]
        if expected_revision is not None:
            params.append(expected_revision)
    else:
        selection_time: models.Expression = Now() if use_now else models.Value(claimed_at)
        candidates = model.objects.filter(pk=work_id, state__in=CLAIMABLE_STATES, available_at__lte=selection_time)
        if expected_revision is not None:
            candidates = candidates.filter(desired_revision=expected_revision)
        candidates = eligibility.filter(candidates, now=claimed_at)
        compiled = _compile_eligible_candidate_sql(candidates, alias)
        if compiled is None:
            record_work_operation(model._meta.label_lower, DurableWorkOperation.CLAIM_MISSED)
            return None
        candidate_sql, candidate_params = compiled
        sql = claim_work_eligible_sql(model, alias, candidate_sql, use_now)
        params = [*candidate_params, target_state, token]
        if use_now:
            params.append(lease_duration)
        else:
            assert claimed_at is not None
            params.extend((claimed_at + lease_duration, claimed_at))

    with db.cursor() as cursor:
        cursor.execute(sql, params)
        row = cursor.fetchone()
    if row is None:
        record_work_operation(model._meta.label_lower, DurableWorkOperation.CLAIM_MISSED)
        return None
    claim = _claim_from_row(model, db, row, alias)
    record_work_operation(model._meta.label_lower, DurableWorkOperation.CLAIMED)
    return claim


#: The fields a claim writes, in the order an ordinary claim saves them.
_CLAIM_FIELDS = ("state", "fencing_token", "claim_generation", "attempt_count", "lease_expires_at", "last_error_code")


def _select_claimable[WorkT: DurableWork](
    model: type[WorkT],
    work_id: WorkId,
    *,
    now: NowFn,
    expected_revision: int | None,
    eligibility: ExecutionEligibility | None,
    available_within: timedelta | None = None,
) -> WorkT | None:
    """
    Lock this row if it may be claimed now, annotated with the time that judged it.

    INVARIANT: the row lock and state re-read are the claim arbitration point.
    ``available_within`` additionally requires the row to have become available
    no longer ago than that, which is how a fused claim recognizes an on-time
    attempt.
    """
    # Eligibility callbacks and explicit clocks require a concrete datetime.
    # Ordinary claims obtain one statement-stable time with the row itself;
    # the same value authorizes availability and anchors the lease.
    needs_time = eligibility is not None and eligibility.requires_time
    claimed_at = now() if needs_time or now is not database_now else None
    selection_time = models.Value(claimed_at) if claimed_at is not None else _database_statement_clock()
    candidates = (
        model.objects.select_for_update(of=("self",))
        .annotate(_due_claimed_at=selection_time)
        .filter(id=work_id, state__in=CLAIMABLE_STATES, available_at__lte=selection_time)
    )
    if available_within is not None:
        candidates = candidates.filter(available_at__gte=selection_time - available_within)
    if eligibility is not None:
        candidates = eligibility.filter(candidates, now=claimed_at)
    work = candidates.first()
    if work is None or (expected_revision is not None and work.desired_revision != expected_revision):
        return None
    return work


def _take_claim(work: DurableWork, *, queued: bool, lease_duration: timedelta) -> None:
    """Claim a selected, locked row in memory; the caller persists ``_CLAIM_FIELDS``."""
    work.state = DurableWorkState.QUEUED if queued else DurableWorkState.CLAIMED
    work.fencing_token = uuid4()
    # Both counters saturate: neither fences anything (the token does).
    work.claim_generation = saturating_increment(work.claim_generation)
    work.attempt_count = saturating_increment(work.attempt_count)
    # Statement time precedes the row lock, so any lock wait still consumes
    # the lease. Provider-entry validation separately reads a fresh clock.
    selected_at = cast(datetime, vars(work).pop("_due_claimed_at"))
    work.lease_expires_at = selected_at + lease_duration
    work.last_error_code = ""


def renew_work[WorkT: DurableWork](
    claim: WorkClaim[WorkT],
    *,
    lease_duration: timedelta,
    now: NowFn = database_now,
) -> bool:
    # PostgreSQL's statement timestamp is sampled before an UPDATE waits for
    # the row lock. Keep that wait inside the lease, and use the same instant
    # for both fields, without a separate clock round trip. Explicit clocks
    # retain their callable contract; use_database_clock controls both paths.
    if can_combine_saves(claim.model):
        use_now, renewed_at = _resolve_statement_clock(now)
        if use_now or renewed_at is not None:
            alias = write_db_alias(claim.model)
            db = connections[alias]
            sql = renew_work_sql(claim.model, alias, use_now)
            stored = claim.uncommitted
            state = DurableWorkState.CLAIMED.value if stored is None else stored.state
            token = claim.token if stored is None else stored.token
            params: list[Any]
            if use_now:
                params = [lease_duration, claim.work_id, state, token, claim.desired_revision]
            else:
                assert renewed_at is not None
                params = [renewed_at + lease_duration, renewed_at, claim.work_id, state, token, claim.desired_revision]
            with db.cursor() as cursor:
                cursor.execute(sql, params)
                renewed = cursor.rowcount == 1
            _record_renewal(claim.model, renewed)
            return renewed
    renewed_at_expr = statement_time(now)
    updated = claim.owned_work().update(
        lease_expires_at=renewed_at_expr + lease_duration,
        updated_at=renewed_at_expr,
    )
    renewed = updated == 1
    _record_renewal(claim.model, renewed)
    return renewed


def _record_renewal(model: type[DurableWork], renewed: bool) -> None:
    record_work_operation(
        model._meta.label_lower,
        DurableWorkOperation.RENEWED if renewed else DurableWorkOperation.OWNERSHIP_LOST,
    )


def reopen_locked_work[WorkT: DurableWork](current: WorkT, *, available_at: datetime, reason: str) -> None:
    """
    Repair the same settled revision; caller holds its row lock in a transaction.

    This never grants a fresh retry budget or revives exhausted work. No product
    callback runs here, so owner locking belongs to the calling settlement.
    """
    if not connection.in_atomic_block:
        raise RuntimeError("reopening locked work requires a transaction")
    if current.state != DurableWorkState.SUCCEEDED:
        raise WorkOwnershipLost("only settled work may be reopened for same-revision repair")
    current.state = DurableWorkState.READY
    current.available_at = available_at
    current.completed_at = None
    current.lease_expires_at = None
    current.last_error_code = reason[:64]
    current.save(
        update_fields=["state", "available_at", "completed_at", "lease_expires_at", "last_error_code", "updated_at"]
    )
    record_work_operation(current._meta.label_lower, DurableWorkOperation.CONTINUED)


def settle_locked_work[WorkT: DurableWork](
    current: WorkT,
    *,
    revision: int,
    finalize: Callable[[WorkT], ReopenAfter | None] | None = None,
    now: NowFn = database_now,
    prepared: _PreparedWorkUpdates | None = None,
) -> None:
    """
    Settle admitted evidence under caller-held locks, then publish local state.

    The caller must hold the work lock and establish authority for this exact
    revision. Callers with a product finalizer also lock the owner first. This
    helper does not infer permission from a receipt, cancellation or claim.
    """
    fields = prepare_locked_completion(current, revision=revision, now=now, prepared=prepared)
    current.save(update_fields=fields)
    finalize_locked_completion(current, finalize=finalize)


def prepare_locked_completion[WorkT: DurableWork](
    current: WorkT, *, revision: int, now: NowFn, prepared: _PreparedWorkUpdates | None
) -> list[str]:
    """The shared success transition; persistence is owned by its locked caller."""
    if not connection.in_atomic_block:
        raise RuntimeError("settling locked work requires a transaction")
    if current.desired_revision != revision:
        raise WorkOwnershipLost("settlement revision was superseded")
    current.state = DurableWorkState.SUCCEEDED
    current.applied_revision = revision
    current.lease_expires_at = None
    # Django 6 returns the persisted expression value before the finalizer.
    # An explicitly supplied clock retains its existing sampling behavior.
    current.completed_at = statement_time(now)
    current.last_error_code = ""
    fields = ["state", "applied_revision", "lease_expires_at", "completed_at", "last_error_code", "updated_at"]
    if prepared is not None:
        fields.extend(prepared.fields)
    return fields


def finalize_locked_completion[WorkT: DurableWork](
    current: WorkT, *, finalize: Callable[[WorkT], ReopenAfter | None] | None
) -> None:
    """Publish after the success write, with the ordinary fence and follow-up policy."""
    completed_at = current.completed_at
    assert isinstance(completed_at, datetime), "completion must return its persisted timestamp"
    followup = finalize_under_fence(current, finalize) if finalize is not None else None
    pin_work_beneficiary(current)
    if followup is not None:
        reopen_locked_work(current, available_at=completed_at + followup.delay, reason=followup.reason)
    else:
        record_work_operation(current._meta.label_lower, DurableWorkOperation.SUCCEEDED)


@dataclass(frozen=True, slots=True)
class _WorkCompletion[WorkT: DurableWork]:
    """One captured completion; authority is always rechecked under a fresh lock."""

    claim: WorkClaim[WorkT]
    prepare: Callable[[WorkT], _PreparedWorkUpdates | None] | None = None
    finalize: Callable[[WorkT], ReopenAfter | None] | None = None
    now: NowFn = database_now

    def settle(self, current: WorkT) -> None:
        fields, clear_attempt_id = self._prepare_with_receipt_hint(current)
        cleared_in_save = False
        model: type[DurableWork] = type(current)
        if can_combine_saves(model) and write_db_alias(model) == DEFAULT_DB_ALIAS:
            attempt_id = (
                clear_attempt_id
                if clear_attempt_id is not None
                and not is_combining_receipt_writes()
                and can_combine_saves(EffectAttempt)
                and write_db_alias(EffectAttempt) == DEFAULT_DB_ALIAS
                else None
            )
            if save_single_completion(
                current,
                fields,
                clear_attempt_id=attempt_id,
                attempt_table=EffectAttempt._meta.db_table if attempt_id is not None else None,
            ):
                cleared_in_save = attempt_id is not None
            else:
                current.save(update_fields=fields)
        else:
            current.save(update_fields=fields)
        finalize_locked_completion(current, finalize=None if cleared_in_save else self.finalize)

    def _prepare_with_receipt_hint(self, current: WorkT) -> tuple[list[str], UUID | None]:
        prepared = finalize_under_fence(current, self.prepare) if self.prepare is not None else None
        prepared_updates = prepared if isinstance(prepared, _PreparedWorkUpdates) else None
        fields = prepare_locked_completion(
            current,
            revision=self.claim.desired_revision,
            now=self.now,
            prepared=prepared_updates,
        )
        # A fused claim records its bookkeeping in this same save.
        for name, value in self.claim.unrecorded_fields().items():
            setattr(current, name, value)
            fields.append(name)
        clear_attempt_id = prepared_updates.clear_inline_attempt_id if prepared_updates is not None else None
        return fields, clear_attempt_id

    def prepare_changes(self, current: WorkT) -> list[str]:
        fields, _ = self._prepare_with_receipt_hint(current)
        return fields

    def complete(self) -> bool:
        return complete_work(self.claim, prepare=self.prepare, finalize=self.finalize, now=self.now)


def complete_work[WorkT: DurableWork](
    claim: WorkClaim[WorkT],
    *,
    prepare: Callable[[WorkT], _PreparedWorkUpdates | None] | None = None,
    finalize: Callable[[WorkT], ReopenAfter | None] | None = None,
    now: NowFn = database_now,
) -> bool:
    """
    Accept a fenced settlement, optionally scheduling a same-revision repair.

    True means the claim's settlement was accepted, not that no future repair
    is owed. Stale claims cannot run the finalizer or change the current row.
    Optional preparation runs under the same fence before the success state is
    written; preparation, success and finalization share the transaction.
    """
    with transaction.atomic():
        lock_work_owner(claim.work)
        current = claim.locked_work()
        if current is not None:
            _WorkCompletion(claim, prepare, finalize, now).settle(current)
    if current is None:
        record_work_operation(claim.model._meta.label_lower, DurableWorkOperation.OWNERSHIP_LOST)
    return current is not None


def retry_locked_work[WorkT: DurableWork](
    current: WorkT,
    *,
    retry_at: datetime,
    max_rearms: int | None,
    consumes_budget: bool = True,
    retry_delay: timedelta,
    error_code: str,
    finalize: Callable[[WorkT], None] | None = None,
) -> None:
    """Shared retry/exhaustion transition; caller already owns this work row."""
    if consumes_budget and max_rearms is not None and current.rearm_count >= max_rearms:
        current.state = DurableWorkState.EXHAUSTED
        current.completed_at = retry_at
    else:
        current.state = DurableWorkState.RETRYABLE
        # With no budget nothing retires the row first: a corrupt maximum must not fail every retry.
        if consumes_budget:
            current.rearm_count = saturating_increment(current.rearm_count)
        current.available_at = retry_at + retry_delay
    current.lease_expires_at = None
    current.last_error_code = error_code[:64]
    current.save(
        update_fields=[
            "state",
            "rearm_count",
            "available_at",
            "lease_expires_at",
            "last_error_code",
            "completed_at",
            "updated_at",
        ]
    )
    if finalize is not None:
        finalize_under_fence(current, finalize)


def retry_work[WorkT: DurableWork](
    claim: WorkClaim[WorkT],
    *,
    error_code: str,
    max_rearms: int | None,
    consumes_budget: bool = True,
    retry_delay: timedelta,
    finalize: Callable[[WorkT], None] | None = None,
    now: NowFn = database_now,
) -> bool:
    """Fenced retry/exhaustion transition for a definite replay-safe failure."""

    with transaction.atomic():
        if finalize is not None:
            lock_work_owner(claim.work)
        retry_at = now()
        current = claim.locked_work()
        if current is None:
            record_work_operation(
                claim.model._meta.label_lower,
                DurableWorkOperation.OWNERSHIP_LOST,
            )
            return False
        if current.requires_effect_evidence and current.has_possible_effect():
            raise ValueError("retry cannot bypass a possible provider attempt")
        retry_locked_work(
            current,
            retry_at=retry_at,
            max_rearms=max_rearms,
            consumes_budget=consumes_budget,
            retry_delay=retry_delay,
            error_code=error_code,
            finalize=finalize,
        )
    record_work_operation(
        claim.model._meta.label_lower,
        (
            DurableWorkOperation.EXHAUSTED
            if current.state == DurableWorkState.EXHAUSTED
            else DurableWorkOperation.RETRYABLE
        ),
    )
    return True


def terminal_locked_work[WorkT: DurableWork](
    current: WorkT,
    *,
    failed_at: datetime,
    error_code: str,
    finalize: Callable[[WorkT], None] | None = None,
) -> None:
    """Shared terminal transition; caller holds current owner/work authority."""
    current.state = DurableWorkState.TERMINAL_FAILED
    current.lease_expires_at = None
    current.completed_at = failed_at
    current.last_error_code = error_code[:64]
    current.save(update_fields=["state", "lease_expires_at", "completed_at", "last_error_code", "updated_at"])
    if finalize is not None:
        finalize_under_fence(current, finalize)


def terminal_work[WorkT: DurableWork](
    claim: WorkClaim[WorkT],
    *,
    error_code: str,
    finalize: Callable[[WorkT], None] | None = None,
    now: NowFn = database_now,
) -> bool:
    """Record a definite permanent failure under the exact claim fence."""

    failed_at = now()
    with transaction.atomic():
        lock_work_owner(claim.work)
        current = claim.locked_work()
        if current is not None:
            terminal_locked_work(current, failed_at=failed_at, error_code=error_code, finalize=finalize)
            pin_work_beneficiary(current)
    terminal = current is not None
    record_work_operation(
        claim.model._meta.label_lower,
        (DurableWorkOperation.TERMINAL_FAILED if terminal else DurableWorkOperation.OWNERSHIP_LOST),
    )
    return terminal


def unknown_locked_work[WorkT: DurableWork](
    current: WorkT,
    *,
    error_code: str,
    finalize: Callable[[WorkT], None] | None = None,
) -> None:
    """Retain uncertain debt under caller-held owner/work locks."""
    if not connection.in_atomic_block:
        raise RuntimeError("unknown settlement requires a transaction")
    current.state = DurableWorkState.UNKNOWN
    current.lease_expires_at = None
    current.completed_at = None
    current.last_error_code = error_code[:64]
    current.save(update_fields=["state", "lease_expires_at", "completed_at", "last_error_code", "updated_at"])
    if finalize is not None:
        finalize_under_fence(current, finalize)
    pin_work_beneficiary(current)


def unknown_work[WorkT: DurableWork](
    claim: WorkClaim[WorkT],
    *,
    error_code: str,
    finalize: Callable[[WorkT], None] | None = None,
) -> bool:
    """Release local ownership while retaining unresolved, non-dispatchable debt."""
    with transaction.atomic():
        lock_work_owner(claim.work)
        current = claim.locked_work()
        updated = current is not None
        if current is not None:
            unknown_locked_work(current, error_code=error_code, finalize=finalize)
    record_work_operation(
        claim.model._meta.label_lower,
        DurableWorkOperation.UNKNOWN if updated else DurableWorkOperation.OWNERSHIP_LOST,
    )
    return bool(updated)


def _owner_relation(model: type[DurableWork]) -> models.OneToOneField[Any, Any] | None:
    if model.work_owner_field is None:
        return None
    field = model._meta.get_field(model.work_owner_field)
    if not isinstance(field, models.OneToOneField):
        raise TypeError("work_owner_field must name a OneToOneField")
    return field


def lock_work_owner(work: DurableWork) -> models.Model | None:
    """Use the same owner-before-work order as requirement creation."""
    field = _owner_relation(type(work))
    if field is not None:
        # Immutable work outlives owner deletion (SET_NULL). The original
        # snapshot may still carry the deleted id; absence needs no owner lock.
        owner_manager = getattr(field.remote_field.model, work.work_owner_manager_name)
        return owner_manager.select_for_update().filter(pk=getattr(work, field.attname)).first()
    return None


def lock_owner_of_work(model: type[DurableWork], work_id: WorkId) -> models.Model | None:
    """
    Lock the owner a stored work row names, before the caller locks that row: one statement.

    The owner-before-work order of ``lock_work_owner`` without first reading
    the row to learn its owner. The sub-select that names the owner takes no
    lock, so the work row is still locked only after its owner. An owner
    deleted earlier (SET_NULL) or a vanished row locks nothing; the caller's
    locked read of the work row decides whether there is anything to do.
    """
    field = _owner_relation(model)
    if field is not None:
        owner_ids = model.objects.filter(pk=work_id).values(field.attname)
        owner_manager = getattr(field.remote_field.model, model.work_owner_manager_name)
        return owner_manager.select_for_update().filter(pk__in=owner_ids).first()
    return None


def rearm_stopped_work[WorkT: DurableWork](current: WorkT, *, now: NowFn = database_now) -> None:
    """Retry identical input under its row lock, retaining revision and effect evidence."""
    if not connection.in_atomic_block:
        raise RuntimeError("rearming stopped work requires its admission transaction")
    if current.requires_effect_evidence:
        raise ValueError("provider occurrences require evidence reconciliation")
    _rearm_stopped_work(current, now=now)


def _rearm_stopped_work[WorkT: DurableWork](current: WorkT, *, now: NowFn) -> None:
    """Shared mutation after the calling policy has proved rearm permission."""
    if current.state not in (DurableWorkState.EXHAUSTED, DurableWorkState.TERMINAL_FAILED):
        raise WorkOwnershipLost("only stopped failures can receive a fresh retry budget")
    current.state = DurableWorkState.READY
    # The input is unchanged, so old UNKNOWN writes cannot overwrite a different
    # revision yet. Keep their evidence for future input changes; fence old claims
    # with a new token instead of making that uncertainty spuriously stale.
    current.fencing_token = uuid4()
    current.rearm_count = 0
    current.lease_expires_at = None
    current.available_at = now()
    current.completed_at = None
    current.last_error_code = ""
    current.save(
        update_fields=[
            "state",
            "fencing_token",
            "rearm_count",
            "lease_expires_at",
            "available_at",
            "completed_at",
            "last_error_code",
            "updated_at",
        ]
    )
    record_work_operation(current._meta.label_lower, DurableWorkOperation.CONTINUED)


def resume_unapplied_work[WorkT: DurableWork](
    model: type[WorkT], work_id: WorkId, *, reset_budget: bool = False
) -> bool:
    """Resume a paused or exhausted occurrence only with no unresolved effect.

    An operator may refresh the failure budget, never erase evidence or replace
    the occurrence's revision. Active owners, UNKNOWN and success stay intact.
    """
    if not model.requires_effect_evidence:
        raise ValueError("use wake_work for replay-safe work")
    with transaction.atomic():
        lock_owner_of_work(model, work_id)
        current = model.objects.select_for_update().filter(pk=work_id).first()
        if current is None:
            return False
        if current.state not in CLAIMABLE_STATES and not (reset_budget and current.state == DurableWorkState.EXHAUSTED):
            return False
        # INVARIANT: the authoritative evidence guard runs under the same row
        # lock as replay permission. Partial batch success remains in progress;
        # any uncertain crossing still forbids operator re-entry.
        if current.has_possible_effect():
            return False
        if current.state == DurableWorkState.EXHAUSTED:
            _rearm_stopped_work(current, now=database_now)
        else:
            # Resume can shorten a pause, never postpone already-due work.
            resumed_at = database_now()
            if current.available_at > resumed_at:
                current.available_at = resumed_at
                current.save(update_fields=["available_at", "updated_at"])
        return True


def supersede_work[WorkT: DurableWork](
    model: type[WorkT],
    work_id: WorkId,
    *,
    now: NowFn = database_now,
    reset_budget: bool = True,
) -> bool:
    """
    Make a newer desired revision claimable and invalidate old claim snapshots.

    ``reset_budget=False`` keeps ``rearm_count``: a fenced pass was interrupted
    by new facts, not failed, so it earns no fresh retry budget.
    """

    if model.requires_effect_evidence:
        raise ValueError("provider operations preserve their occurrence; evidence cannot be bypassed by supersession")
    superseded_at = now()
    updated = model.objects.filter(id=work_id).update(
        state=DurableWorkState.READY,
        desired_revision=F("desired_revision") + 1,
        **({"rearm_count": 0} if reset_budget else {}),
        lease_expires_at=None,
        available_at=superseded_at,
        completed_at=None,
        last_error_code="",
        updated_at=superseded_at,
    )
    superseded = updated == 1
    if superseded:
        record_work_operation(
            model._meta.label_lower,
            DurableWorkOperation.SUPERSEDED,
        )
    return superseded


class WakeAction(StrEnum):
    """What waking a dependent did to its row; every value but QUEUED owes a notification."""

    DUE = "due"
    """READY/RETRYABLE: due now, revision and backoff budget kept."""
    QUEUED = "queued"
    """A reserved delivery claims after this commit and reads the new facts."""
    FENCED = "fenced"
    """CLAIMED: a pass that may have read the old facts gets a new revision; budget kept."""
    REOPENED = "reopened"
    """SUCCEEDED: nothing runs to fence, so the same revision reopens; budget kept."""
    REARMED = "rearmed"
    """EXHAUSTED/TERMINAL_FAILED: new facts earn a new revision and a fresh budget."""


def wake_work[WorkT: DurableWork](model: type[WorkT], work_id: WorkId, *, now: NowFn = database_now) -> WakeAction:
    """
    Make an existing dependent read facts committing in this transaction.

    Locks only the dependent's work row, never its owner: a deliberate
    exception to owner-before-work. It writes coordination columns alone, and
    claims lock the same row without the owner, so a claim either finishes
    before this wake (and is fenced) or waits for its commit (and reads the new
    facts). Callers take every upstream lock first; the dependent row is the
    transaction's last lock, so no dependent path may wait on an upstream row.
    """
    if model.requires_effect_evidence:
        raise ValueError("an occurrence cannot be superseded; wake only replay-safe dependents")
    with transaction.atomic():
        work = model.objects.select_for_update(of=("self",)).get(pk=work_id)
        woken_at = now()
        if work.state == DurableWorkState.QUEUED:
            return WakeAction.QUEUED
        if work.state in CLAIMABLE_STATES:
            # Backoff waited for new facts; they have arrived. Revision and budget stand.
            model.objects.filter(pk=work.pk, available_at__gt=woken_at).update(
                available_at=woken_at, updated_at=woken_at
            )
            return WakeAction.DUE
        if work.state == DurableWorkState.CLAIMED:
            assert supersede_work(model, work.pk, now=now, reset_budget=False)
            return WakeAction.FENCED
        if work.state == DurableWorkState.SUCCEEDED:
            # Progress fields and checkpoints keyed to this revision stay valid.
            reopen_locked_work(work, available_at=woken_at, reason="woken")
            return WakeAction.REOPENED
        if work.state in TERMINAL_WORK_STATES:
            assert supersede_work(model, work.pk, now=now)
            return WakeAction.REARMED
        raise ValueError(f"cannot wake {model._meta.label_lower}:{work.pk} in state {work.state}")


def reap_expired_work[WorkT: DurableWork](
    model: type[WorkT],
    *,
    max_rearms: int | None,
    retry_delay: timedelta,
    batch_size: int = 500,
    now: NowFn = database_now,
    finalize_unknown: Callable[[WorkT], None] | None = None,
    finalize_retry: Callable[[WorkT, Exception], None] | None = None,
    retry_delay_for: Callable[[WorkT], timedelta] | None = None,
    settle_expired_claim: Callable[[WorkT], bool] | None = None,
    recovery: RecoveryPass | None = None,
) -> int:
    """
    Recover expired claims without holding locks across the batch.

    An expired QUEUED reservation becomes due again with its budget intact; an
    expired CLAIMED execution is a failed attempt and is retried or exhausted.
    Each claim is reaped in its own transaction and isolated: a finalizer that
    raises rolls back only that claim, which stays expired and owed.
    """

    reaped_at = now()
    with recovery_pass_for(model._meta.label_lower, recovery) as tick:
        # A claim whose reap raised is held out with backoff: it stays expired
        # and owed, and no longer leads every batch ahead of healthy claims.
        reaped = tick.run_page(
            RecoveryPhase.REAP,
            model.objects.filter(
                state__in=[DurableWorkState.QUEUED, DurableWorkState.CLAIMED],
                lease_expires_at__lt=reaped_at,
            )
            .order_by("lease_expires_at", "id")
            .values_list("id", flat=True),
            batch_size,
            partial(
                _reap_one,
                model,
                reaped_at=reaped_at,
                max_rearms=max_rearms,
                retry_delay=retry_delay,
                finalize_unknown=finalize_unknown,
                finalize_retry=finalize_retry,
                retry_delay_for=retry_delay_for,
                settle_expired_claim=settle_expired_claim,
            ),
        )
        # Counted before the tick raises what it isolated.
        if reaped:
            record_work_operation(
                model._meta.label_lower,
                DurableWorkOperation.REAPED,
                count=reaped,
            )
    return reaped


def _reap_one[WorkT: DurableWork](
    model: type[WorkT],
    work_id: WorkId,
    *,
    reaped_at: datetime,
    max_rearms: int | None,
    retry_delay: timedelta,
    finalize_unknown: Callable[[WorkT], None] | None,
    finalize_retry: Callable[[WorkT, Exception], None] | None,
    retry_delay_for: Callable[[WorkT], timedelta] | None,
    settle_expired_claim: Callable[[WorkT], bool] | None,
) -> int:
    with transaction.atomic():
        if (
            model.requires_effect_evidence
            or finalize_retry is not None
            or finalize_unknown is not None
            or settle_expired_claim is not None
        ):
            # These callbacks may write the owner's product state: owner first.
            lock_owner_of_work(model, work_id)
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
        uncertain = work.requires_effect_evidence and work.has_possible_effect()
        if uncertain:
            unknown_locked_work(work, error_code="lease_expired_after_attempt", finalize=finalize_unknown)
        elif work.state == DurableWorkState.QUEUED:
            # Acceptance is an atomic QUEUED -> CLAIMED transition. An
            # expired reservation therefore proves this delivery never
            # entered execution; transport loss cannot spend its budget.
            work.state = DurableWorkState.RETRYABLE
            work.available_at = reaped_at
            work.lease_expires_at = None
            work.last_error_code = "delivery_expired"
            work.save(update_fields=["state", "available_at", "lease_expires_at", "last_error_code", "updated_at"])
        elif settle_expired_claim is not None and settle_expired_claim(work):
            # A durable rejection owns its retry/terminal decision. Generic
            # lease expiry must not erase it or spend its retry budget twice.
            pass
        else:
            retry_locked_work(
                work,
                retry_at=reaped_at,
                max_rearms=max_rearms,
                retry_delay=retry_delay_for(work) if retry_delay_for is not None else retry_delay,
                error_code="lease_expired",
                finalize=(
                    lambda current: finalize_retry(current, RuntimeError("Claim expired before a possible effect"))
                )
                if finalize_retry is not None
                else None,
            )
        if finalize_unknown is not None or finalize_retry is not None:
            pin_work_beneficiary(work)
        return 1


def dispatch_due_work[WorkT: DurableWork](
    model: type[WorkT],
    *,
    publish: Publisher,
    lease_duration: timedelta,
    batch_size: int = 500,
    now: NowFn = database_now,
    eligibility: ExecutionEligibility | None = None,
    recovery: RecoveryPass | None = None,
) -> int:
    """Reserve before publication; only that delivery can start execution."""

    require_autocommit()

    def reserve_and_publish(work_id: WorkId) -> bool:
        claim = claim_work(model, work_id, lease_duration=lease_duration, now=now, queued=True, eligibility=eligibility)
        if claim is None:
            return False
        # Ambiguous sends retain their reservation until the lease expires.
        publish_work(publish, work_id, claim.token)
        return True

    with recovery_pass_for(model._meta.label_lower, recovery) as tick:
        published = _dispatch_recovery_page(
            due_work(model, now=now, eligibility=eligibility),
            dispatch=reserve_and_publish,
            batch_size=batch_size,
            recovery=tick,
        )
        # Counted before the tick raises what it isolated.
        if published:
            record_work_operation(
                model._meta.label_lower,
                DurableWorkOperation.DISPATCHED,
                count=published,
            )
    return published


def outstanding_work[WorkT: DurableWork](model: type[WorkT]) -> QuerySet[WorkT]:
    """Canonical active obligations, including delayed retries and reservations."""
    return model.objects.filter(state__in=ACTIVE_STATES).order_by("id")


def due_work[WorkT: DurableWork](
    model: type[WorkT],
    *,
    now: NowFn = database_now,
    eligibility: ExecutionEligibility | None = None,
) -> QuerySet[WorkT]:
    """Return the unbounded production selection for conformance proofs."""

    due_at = now()
    candidates = (
        outstanding_work(model)
        .filter(
            Q(
                state=DurableWorkState.READY,
                available_at__lte=due_at,
            )
            | Q(
                state=DurableWorkState.RETRYABLE,
                available_at__lte=due_at,
            )
        )
        .order_by("available_at", "id")
    )

    return candidates if eligibility is None else eligibility.filter(candidates, now=due_at)


def publish_work_census[WorkT: DurableWork](
    model: type[WorkT],
    *,
    now: NowFn = database_now,
    undiscovered: int = 0,
    eligibility: ExecutionEligibility | None = None,
) -> None:
    """Count active and failed obligations without reading retained successes."""

    observed_at = now()
    rows = {
        DurableWorkState(row["state"]): (row["count"], row["oldest"])
        for row in model.objects.filter(state__in=ATTENTION_WORK_STATES)
        .values("state")
        .annotate(count=Count("id"), oldest=Min("created_at"))
    }
    record_outstanding(
        model._meta.label_lower, undiscovered + sum(rows.get(state, (0, None))[0] for state in ACTIVE_STATES)
    )
    for value in ATTENTION_WORK_STATES:
        state = DurableWorkState(value)
        count, oldest = rows.get(state, (0, None))
        oldest_age_seconds = 0.0 if oldest is None else max(0.0, (observed_at - oldest).total_seconds())
        record_work_census(
            model._meta.label_lower,
            state,
            count=count,
            oldest_age_seconds=oldest_age_seconds,
        )

    if eligibility is not None:
        # Waiting remains part of total outstanding. Expose why time-due rows
        # are quiet without per-row inspection or queries for ungated adopters.
        candidates = due_work(model, now=lambda: observed_at)
        # Count on this scan directly. An IN(eligible IDs) subquery reads due
        # work a second time on every tick, even when all of it stays parked.
        counts = candidates.aggregate(
            total=Count("pk"), eligible=Count("pk", filter=eligibility.predicate(now=observed_at))
        )
        record_execution_eligibility(
            model._meta.label_lower, eligible=counts["eligible"], waiting=counts["total"] - counts["eligible"]
        )


def prune_completed_work[WorkT: DurableWork](
    model: type[WorkT],
    *,
    completed_before: datetime,
    batch_size: int = 500,
) -> int:
    """Delete a bounded batch of terminal coordination rows after retention."""

    terminal_ids = list(
        model.objects.filter(
            state=DurableWorkState.SUCCEEDED,
            completed_at__lt=completed_before,
        )
        .order_by("completed_at", "id")
        .values_list("id", flat=True)[:batch_size]
    )
    if not terminal_ids:
        return 0
    # Re-check terminal eligibility in the DELETE itself: a succeeded
    # projection may be superseded between the candidate scan and this write.
    _deleted, details = model.objects.filter(
        id__in=terminal_ids,
        state=DurableWorkState.SUCCEEDED,
        completed_at__lt=completed_before,
    ).delete()
    pruned = details.get(model._meta.label, 0)
    if pruned:
        record_work_operation(
            model._meta.label_lower,
            DurableWorkOperation.PRUNED,
            count=pruned,
        )
    return pruned


def accept_delivery[WorkT: DurableWork](
    model: type[WorkT],
    work_id: WorkId,
    token: UUID,
    *,
    lease_duration: timedelta,
    expected_revision: int | None = None,
    eligibility: ExecutionEligibility | None = None,
) -> WorkClaim[WorkT] | None:
    """A duplicated broker message cannot start a second executor."""
    if can_combine_saves(model) and has_standard_model_loader(model):
        accepted = _accept_delivery_fast(
            model,
            work_id,
            token,
            lease_duration=lease_duration,
            expected_revision=expected_revision,
            eligibility=eligibility,
        )
        if accepted is not _USE_FALLBACK:
            return cast(WorkClaim[WorkT] | None, accepted)

    with transaction.atomic():
        work = (
            model.objects.select_for_update()
            .filter(
                pk=work_id,
                state=DurableWorkState.QUEUED,
                fencing_token=token,
            )
            .first()
        )
        if work is None or (expected_revision is not None and work.desired_revision != expected_revision):
            return None
        accepted_at = database_now()
        if (
            eligibility is not None
            and not eligibility.filter(model.objects.filter(pk=work.pk), now=accepted_at).exists()
        ):
            # A queued message is only a hint. Revoke this exact reservation if
            # its prerequisite disappeared; preserve intent, revision and budget.
            work.state = DurableWorkState.READY
            work.fencing_token = uuid4()
            work.lease_expires_at = None
            work.save(update_fields=["state", "fencing_token", "lease_expires_at", "updated_at"])
            record_work_operation(model._meta.label_lower, DurableWorkOperation.INELIGIBLE_DELIVERY)
            return None
        work.state = DurableWorkState.CLAIMED
        work.lease_expires_at = accepted_at + lease_duration
        work.save(update_fields=["state", "lease_expires_at", "updated_at"])
    return WorkClaim(work, token, work.claim_generation, work.desired_revision)


def _accept_delivery_fast[WorkT: DurableWork](
    model: type[WorkT],
    work_id: WorkId,
    token: UUID,
    *,
    lease_duration: timedelta,
    expected_revision: int | None,
    eligibility: ExecutionEligibility | None,
) -> WorkClaim[WorkT] | None | object:
    """Single-statement QUEUED -> CLAIMED acceptance; falls back to revoke ineligible reservations."""
    needs_time = eligibility is not None and eligibility.requires_time
    if needs_time:
        use_now, accepted_at = False, database_now()
    else:
        use_now, accepted_at = _resolve_statement_clock(database_now)
        if not use_now and accepted_at is None:
            return _USE_FALLBACK

    alias = write_db_alias(model)
    db = connections[alias]
    if eligibility is None:
        sql = accept_delivery_sql(model, alias, expected_revision is not None, use_now)
        params: list[Any]
        if use_now:
            params = [lease_duration, work_id, token]
        else:
            assert accepted_at is not None
            params = [accepted_at + lease_duration, accepted_at, work_id, token]
        if expected_revision is not None:
            params.append(expected_revision)
    else:
        candidates = model.objects.filter(pk=work_id, state=DurableWorkState.QUEUED, fencing_token=token)
        if expected_revision is not None:
            candidates = candidates.filter(desired_revision=expected_revision)
        candidates = eligibility.filter(candidates, now=accepted_at)
        compiled = _compile_eligible_candidate_sql(candidates, alias)
        if compiled is None:
            return _USE_FALLBACK
        candidate_sql, candidate_params = compiled
        sql = accept_delivery_eligible_sql(model, alias, candidate_sql, use_now)
        params = [*candidate_params]
        if use_now:
            params.append(lease_duration)
        else:
            assert accepted_at is not None
            params.extend((accepted_at + lease_duration, accepted_at))

    with db.cursor() as cursor:
        cursor.execute(sql, params)
        row = cursor.fetchone()
    if row is None:
        # With an eligibility gate, a miss may be an ineligible QUEUED row that
        # must be revoked back to READY under the locked fallback path.
        return _USE_FALLBACK if eligibility is not None else None
    return _claim_from_row(model, db, row, alias, token=token)


def _claim_with_attempt[WorkT: DurableWork](
    model: type[WorkT],
    work_id: WorkId,
    spec: _ClaimAttemptSpec,
    *,
    delivery_token: UUID | None,
    lease_duration: timedelta,
    expected_revision: int | None,
    eligibility: ExecutionEligibility | None,
) -> tuple[WorkClaim[WorkT] | None, _PreRecordedClaim] | object:
    alias = write_db_alias(model)
    use_now, _ = _resolve_statement_clock(database_now)
    if (
        not use_now
        or _read_database_clock is not _default_read_database_clock
        or eligibility is not None
        or model.work_owner_field is not None
        or spec.max_rounds <= 0
        or not can_combine_saves(model)
        or not has_standard_model_loader(model)
        or not can_combine_saves(EffectAttempt)
        or alias != DEFAULT_DB_ALIAS
        or write_db_alias(EffectAttempt) != DEFAULT_DB_ALIAS
    ):
        return _USE_FALLBACK
    db = connections[alias]
    key_field = attempt_key_field(model)
    accept = delivery_token is not None
    work_model_label = model._meta.label_lower
    if accept:
        claim_sql = accept_delivery_sql(model, alias, expected_revision is not None, use_now=True)
        claim_params: list[Any] = [lease_duration, work_id, delivery_token]
    else:
        claim_sql = claim_work_sql(model, alias, expected_revision is not None, use_now=True)
        claim_params = [DurableWorkState.CLAIMED.value, uuid4(), lease_duration, work_id]
    if expected_revision is not None:
        claim_params.append(expected_revision)

    insert_sql = insert_checked_attempt_sql(alias, EffectAttempt._meta.db_table, key_field, spec.evidence_mode)
    attempt: EffectAttempt | None = None
    started_monotonic: float | None = None
    first_round_budget_checked = False
    first_round_budget_exhausted = False
    with transaction.atomic(using=alias):
        with db.cursor() as cursor:
            # Statement 1 acquires the work row lock and claims/accepts the row.
            cursor.execute(claim_sql, claim_params)
            row = cursor.fetchone()
            if row is None:
                if not accept:
                    record_work_operation(work_model_label, DurableWorkOperation.CLAIM_MISSED)
                return None, _PreRecordedClaim()
            claim = _claim_from_row(model, db, row, alias)
            work = claim.work

            receipt: dict[str, object] | None = None
            can_insert = work.lease_expires_at is not None
            if can_insert and spec.inline_bulk:
                raw_progress = cast(Any, work).bulk_progress
                raw_keys = cast(Any, work).bulk_keys
                can_insert = (
                    isinstance(raw_progress, list)
                    and not raw_progress
                    and isinstance(raw_keys, list)
                    and bool(raw_keys)
                )
                if can_insert:
                    receipt = {"members": list(raw_keys), "result": []}

            if can_insert and spec.wall_clock_budget is not None:
                # Complete first-round wall-clock admission BEFORE inserting provider-entry
                # evidence so an already-exhausted budget never creates a phantom UNKNOWN attempt.
                from due import bulk as due_bulk

                started_monotonic = due_bulk.time.monotonic()
                if timedelta(seconds=due_bulk.time.monotonic() - started_monotonic) > spec.wall_clock_budget:
                    first_round_budget_exhausted = True
                    can_insert = False
                else:
                    first_round_budget_checked = True

            if can_insert:
                # Statement 2 runs after Statement 1 holds the work lock, so PostgreSQL
                # READ COMMITTED acquires a fresh snapshot after any lock wait before
                # checking existing EffectAttempt evidence and inserting UNKNOWN.
                attempt_id = uuid7()
                work_id_val = work.pk if key_field == "work_id" else None
                work_uuid_val = work.pk if key_field == "work_uuid" else None
                receipt_json = None if receipt is None else json.dumps(receipt)
                insert_params: list[Any] = []
                if spec.evidence_mode != "none":
                    insert_params.extend((work_model_label, work.pk))
                insert_params.extend(
                    (
                        attempt_id,
                        work_model_label,
                        work_id_val,
                        work_uuid_val,
                        claim.token,
                        claim.desired_revision,
                        receipt_json,
                        work.lease_expires_at,
                    )
                )
                cursor.execute(insert_sql, insert_params)
                inserted = cursor.fetchone()
                assert inserted is not None
                has_possible, inserted_id, started_at = inserted
                if not has_possible and inserted_id is not None:
                    assert isinstance(started_at, datetime)
                    attempt = hydrate_started_effect_attempt(
                        attempt_id=inserted_id,
                        work_model=work_model_label,
                        key_field=key_field,
                        work_identity=work.pk,
                        claim_token=claim.token,
                        desired_revision=claim.desired_revision,
                        receipt=receipt,
                        started_at=started_at,
                        alias=alias,
                    )
    if not accept:
        record_work_operation(work_model_label, DurableWorkOperation.CLAIMED)
    return claim, _PreRecordedClaim(
        attempt=attempt,
        started_monotonic=started_monotonic,
        first_round_budget_checked=first_round_budget_checked,
        first_round_budget_exhausted=first_round_budget_exhausted,
    )


def run_work[WorkT: DurableWork, ResultT](
    model: type[WorkT],
    work_id: WorkId,
    *,
    handler: Callable[[WorkT, WorkExecutionContext[WorkT]], ResultT | ContinueAfter],
    classify_error: Callable[[Exception], WorkFailureDisposition],
    lease_duration: timedelta,
    max_rearms: int | None,
    retry_delay: timedelta,
    delivery_token: UUID | None = None,
    expected_revision: int | None = None,
    eligibility: ExecutionEligibility | None = None,
    prepare_success: Callable[[WorkT, ResultT], _PreparedWorkUpdates | None] | None = None,
    finalize_success: Callable[[WorkT, ResultT], ReopenAfter | None] | None = None,
    finalize_terminal: Callable[[WorkT, Exception], None] | None = None,
    finalize_unknown: Callable[[WorkT], None] | None = None,
    finalize_retry: Callable[[WorkT, Exception], None] | None = None,
    retry_delay_for: Callable[[WorkT], timedelta] | None = None,
    provider_retry_after: Callable[[Exception], timedelta] | None = None,
    database_only: bool = False,
    _completion: Callable[[_WorkCompletion[WorkT]], bool] | None = None,
    _claim_attempt: _ClaimAttemptSpec | None = None,
    fusion: ClaimFusion = ClaimFusion.NEVER,
    fusion_window: timedelta = timedelta(seconds=1),
) -> bool:
    """Claim, run outside transactions in-domain, and fenced-finalize."""

    require_autocommit()
    options: dict[str, Any] = {
        "handler": handler,
        "lease_duration": lease_duration,
        "prepare_success": prepare_success,
        "finalize_success": finalize_success,
        "failure": _FailurePolicy(
            classify_error=classify_error,
            max_rearms=max_rearms,
            retry_delay=retry_delay,
            finalize_terminal=finalize_terminal,
            finalize_unknown=finalize_unknown,
            finalize_retry=finalize_retry,
            retry_delay_for=retry_delay_for,
            provider_retry_after=provider_retry_after,
        ),
        "database_only": database_only,
        "completion": _completion,
    }
    if fusion is not ClaimFusion.NEVER and database_only and delivery_token is None:
        fused = _run_fused(
            model,
            work_id,
            options,
            expected_revision=expected_revision,
            eligibility=eligibility,
            available_within=fusion_window if fusion is ClaimFusion.AUTO else None,
        )
        if fused is not None:
            return fused
    pre_recorded: _PreRecordedClaim | None = None
    claim: WorkClaim[WorkT] | None
    if _claim_attempt is not None and not database_only:
        fast = _claim_with_attempt(
            model,
            work_id,
            _claim_attempt,
            delivery_token=delivery_token,
            lease_duration=lease_duration,
            expected_revision=expected_revision,
            eligibility=eligibility,
        )
        if isinstance(fast, tuple):
            claim, pre_recorded = fast
        else:
            claim = (
                claim_work(
                    model,
                    work_id,
                    lease_duration=lease_duration,
                    expected_revision=expected_revision,
                    eligibility=eligibility,
                )
                if delivery_token is None
                else accept_delivery(
                    model,
                    work_id,
                    delivery_token,
                    lease_duration=lease_duration,
                    expected_revision=expected_revision,
                    eligibility=eligibility,
                )
            )
    else:
        claim = (
            claim_work(
                model,
                work_id,
                lease_duration=lease_duration,
                expected_revision=expected_revision,
                eligibility=eligibility,
            )
            if delivery_token is None
            else accept_delivery(
                model,
                work_id,
                delivery_token,
                lease_duration=lease_duration,
                expected_revision=expected_revision,
                eligibility=eligibility,
            )
        )
    if claim is None:
        return False
    with current_universe_scope(claim.work.work_universe()), execution_external_services():
        return _execute_claim(claim, pre_recorded=pre_recorded, **options)


class _NotFused(Exception):
    """The row was not claimable for a fused attempt; roll back its owner lock."""


def _run_fused[WorkT: DurableWork](
    model: type[WorkT],
    work_id: WorkId,
    options: dict[str, Any],
    *,
    expected_revision: int | None,
    eligibility: ExecutionEligibility | None,
    available_within: timedelta | None,
) -> bool | None:
    """
    Claim, transition and settle a database-only row in one transaction.

    Returns None when the row is not claimable this way (late under AUTO, not
    due, or superseded); the caller then takes the ordinary committed claim,
    which decides and counts the miss. The claim's write is folded into the
    release or settlement UPDATE. A failure rolls everything back and is then
    recorded through an ordinary committed claim, without running the
    transition again, so retry and attempt accounting match ordinary
    execution. Only a process death inside the transaction goes uncounted.
    """
    lease_duration: timedelta = options["lease_duration"]
    try:
        with transaction.atomic():
            # Owner before work, as everywhere else; the claim's own row lock is the fence.
            owner = lock_owner_of_work(model, work_id)
            work = _select_claimable(
                model,
                work_id,
                now=database_now,
                expected_revision=expected_revision,
                eligibility=eligibility,
                available_within=available_within,
            )
            if work is None:
                raise _NotFused
            stored_state, stored_token = work.state, work.fencing_token
            _take_claim(work, queued=False, lease_duration=lease_duration)
            claim = WorkClaim(
                work=work,
                token=work.fencing_token,
                claim_generation=work.claim_generation,
                desired_revision=work.desired_revision,
                uncommitted=_UncommittedClaim(stored_state, stored_token, work.attempt_count),
            )
            field = _owner_relation(model)
            if field is not None and owner is not None:
                setattr(work, field.name, owner)
            with current_universe_scope(work.work_universe()), execution_external_services():
                completed = _execute_claim(claim, **options)
    except _NotFused:
        return None
    except Exception as error:
        # Nothing of the attempt survived the rollback. Count it with a committed
        # claim, then record the same failure an ordinary attempt would have,
        # including an orderly stop, which ordinary execution also records first.
        committed = claim_work(
            model, work_id, lease_duration=lease_duration, expected_revision=expected_revision, eligibility=eligibility
        )
        if committed is None:
            # Another attempt owns the row now. A deferral has nothing to report.
            if isinstance(error, WorkDeferredError):
                return False
            raise
        with current_universe_scope(committed.work.work_universe()):
            return _record_failure(committed, error, options["failure"])
    record_work_operation(model._meta.label_lower, DurableWorkOperation.CLAIMED)
    return completed


@dataclass(frozen=True, slots=True)
class _FailurePolicy[WorkT: DurableWork]:
    """How one execution classifies and records a failed attempt."""

    classify_error: Callable[[Exception], WorkFailureDisposition]
    max_rearms: int | None
    retry_delay: timedelta
    finalize_terminal: Callable[[WorkT, Exception], None] | None
    finalize_unknown: Callable[[WorkT], None] | None
    finalize_retry: Callable[[WorkT, Exception], None] | None
    retry_delay_for: Callable[[WorkT], timedelta] | None
    provider_retry_after: Callable[[Exception], timedelta] | None


def _execute_claim[WorkT: DurableWork, ResultT](
    claim: WorkClaim[WorkT],
    *,
    handler: Callable[[WorkT, WorkExecutionContext[WorkT]], ResultT | ContinueAfter],
    lease_duration: timedelta,
    prepare_success: Callable[[WorkT, ResultT], _PreparedWorkUpdates | None] | None,
    finalize_success: Callable[[WorkT, ResultT], ReopenAfter | None] | None,
    failure: _FailurePolicy[WorkT],
    database_only: bool,
    completion: Callable[[_WorkCompletion[WorkT]], bool] | None = None,
    pre_recorded: _PreRecordedClaim | None = None,
) -> bool:
    model = claim.model
    context = WorkExecutionContext(claim=claim, lease_duration=lease_duration)
    fused = claim.uncommitted is not None
    if pre_recorded is not None:
        context._success.pre_recorded_attempt = pre_recorded.attempt
        context._success.started_monotonic = pre_recorded.started_monotonic
        context._success.first_round_budget_checked = pre_recorded.first_round_budget_checked
        context._success.first_round_budget_exhausted = pre_recorded.first_round_budget_exhausted
    elif claim.uncommitted is None:
        context._success.lease_renewed_monotonic = time.monotonic()
    if claim.uncommitted is None:
        context._success.work_xmin = claim.work_xmin
    context._success.allow_fused_completion = completion is None and not database_only and not fused
    try:
        # Database callbacks and their settlement share one commit. Acquire the
        # producer's owner-before-work locks and revalidate authority before any
        # application write; external handlers retain their autocommit boundary.
        # A fused claim already holds both locks inside its caller's transaction.
        with transaction.atomic() if database_only and not fused else nullcontext():
            current = claim.work
            if database_only and not fused:
                owner = lock_work_owner(current)
                current = claim.locked_work()
                if current is None:
                    return False
                field = _owner_relation(type(current))
                if field is not None:
                    setattr(current, field.name, owner)
            with current_universe_scope(current.work_universe()):
                result = (
                    finalize_under_fence(current, lambda work: handler(work, context))
                    if database_only
                    else handler(current, context)
                )
            if isinstance(result, ContinueAfter):
                completed = continue_work(
                    claim,
                    result,
                    finalize_expired=_bind_finalizer(
                        failure.finalize_retry, TimeoutError("continuation deadline reached")
                    ),
                )
            elif context._success.completed and result is context._success.result:
                completed = True
            else:
                pending = _WorkCompletion(
                    claim,
                    prepare=context._success.for_result(result) or _bind_finalizer(prepare_success, result),
                    finalize=_bind_finalizer(finalize_success, result),
                )
                completed = pending.complete() if completion is None else completion(pending)
            if database_only and not completed:
                raise WorkOwnershipLost("database transition changed its own settlement fence")
    except Exception as error:
        if fused:
            # The caller's transaction rolls back first; it records this failure.
            raise
        return _record_failure(claim, error, failure)
    if not completed:
        logger.warning(
            "Durable effect completion lost its fence",
            extra={
                "effect": model._meta.label_lower,
                "work_id": claim.work_id,
                "claim_generation": claim.claim_generation,
            },
        )
    return completed


def _record_failure[WorkT: DurableWork](
    claim: WorkClaim[WorkT], error: Exception, policy: _FailurePolicy[WorkT]
) -> bool:
    """Classify and record a failed attempt under its committed claim; re-raise unless it was a deferral."""
    model = claim.model
    possible_attempt = model.requires_effect_evidence and claim.work.has_possible_effect()
    disposition = (
        WorkFailureDisposition.UNKNOWN
        if possible_attempt
        else WorkFailureDisposition.RETRYABLE
        if isinstance(error, WorkDeferredError)
        else policy.classify_error(error)
    )
    if disposition is WorkFailureDisposition.UNKNOWN:
        transitioned = unknown_work(claim, error_code=type(error).__name__, finalize=policy.finalize_unknown)
    elif disposition is WorkFailureDisposition.RETRYABLE:
        delay = policy.retry_delay_for(claim.work) if policy.retry_delay_for is not None else policy.retry_delay
        wait = provider_wait_delay(
            error,
            fallback=delay,
            provider_delay=(
                policy.provider_retry_after(error) if policy.provider_retry_after is not None else timedelta(0)
            ),
        )
        transitioned = retry_work(
            claim,
            error_code=type(error).__name__,
            max_rearms=policy.max_rearms,
            # The provider's wait is a floor: a retry inside it is refused again.
            retry_delay=wait if wait is not None else delay,
            consumes_budget=wait is None,
            finalize=_bind_finalizer(policy.finalize_retry, error),
        )
    else:
        transitioned = terminal_work(
            claim,
            error_code=type(error).__name__,
            finalize=_bind_finalizer(policy.finalize_terminal, error),
        )
    if not transitioned:
        logger.warning(
            "Durable effect failure lost its fence",
            extra={
                "effect": model._meta.label_lower,
                "work_id": claim.work_id,
                "claim_generation": claim.claim_generation,
                "disposition": disposition,
            },
        )
    if isinstance(error, WorkDeferredError) and disposition is WorkFailureDisposition.RETRYABLE:
        return transitioned
    raise error


def continue_work[WorkT: DurableWork](
    claim: WorkClaim[WorkT],
    continuation: ContinueAfter,
    *,
    finalize_expired: Callable[[WorkT], None] | None = None,
) -> bool:
    """Release this claim for a later check, preserving revisions and failure history."""
    if continuation.until is None:
        # Nothing to judge in Python: the release statement samples its own time.
        now = statement_time(database_now)
        expired = False
        available_at = now + continuation.delay
    else:
        now = database_now()
        expired = now >= continuation.until
        available_at = min(now + continuation.delay, continuation.until)
    # A release is one UPDATE; only an expiry adds owner locks and a finalizer.
    with transaction.atomic() if expired else nullcontext():
        if expired:
            lock_work_owner(claim.work)
        updated = claim.owned_work().update(
            **claim.unrecorded_fields(),
            state=DurableWorkState.EXHAUSTED if expired else DurableWorkState.READY,
            lease_expires_at=None,
            available_at=available_at,
            completed_at=now if expired else None,
            last_error_code="continuation_deadline" if expired else continuation.reason,
            updated_at=now,
        )
        if updated and expired:
            current = claim.model.objects.get(pk=claim.work_id)
            if finalize_expired is not None:
                finalize_under_fence(current, finalize_expired)
            pin_work_beneficiary(current)
    record_work_operation(
        claim.model._meta.label_lower,
        (
            DurableWorkOperation.OWNERSHIP_LOST
            if not updated
            else DurableWorkOperation.EXHAUSTED
            if expired
            else DurableWorkOperation.CONTINUED
        ),
    )
    return bool(updated)


def pin_work_beneficiary(work: DurableWork) -> None:
    """Publish read-after-write affinity for the work's declared product beneficiary."""
    beneficiary = work.work_beneficiary_user_id()
    if beneficiary is not None:
        pin_after_write(beneficiary)


def _bind_finalizer[WorkT: DurableWork, ValueT, FinalizedT](
    callback: Callable[[WorkT, ValueT], FinalizedT] | None, value: ValueT
) -> Callable[[WorkT], FinalizedT] | None:
    """Capture this execution's outcome for the later, fenced work-row callback."""
    if callback is None:
        return None
    return lambda current: callback(current, value)
