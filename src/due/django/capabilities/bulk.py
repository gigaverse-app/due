"""Batches on Due's work-table lifecycle: one work row per fixed cohort, one provider call per round.

``DurableBulkExternalOperation`` is for calls that must not be repeated when
their outcome is uncertain: every crossing captures its exact members in a
receipt beside or inside EffectAttempt. ``DurableBulkEffect`` is for idempotent calls:
an uncertain round is simply resent for its pending members. Item progress is
bounded JSON, never one work row per item. Claims, fencing, retry budgets and
recovery remain core-owned. Verdict semantics and reducers live in ``due.bulk``.
"""

import dis
import json
import time
from abc import abstractmethod
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from functools import cache, cached_property, partial
from types import CodeType
from typing import Any, ClassVar, cast, final
from uuid import UUID

from django.contrib.postgres.fields import ArrayField
from django.db import DEFAULT_DB_ALIAS, DatabaseError, connection, models, transaction
from django.db.models import F, Func, OuterRef, Q, QuerySet, Subquery, Value
from pydantic import BaseModel, JsonValue, TypeAdapter

from due.bulk import (
    BulkOutcome,
    BulkOutcomeState,
    BulkResult,
    BulkRetryPolicy,
    BulkStep,
    RejectionResponse,
    RetryLimit,
    advance_progress,
    batch_state,
    merge_bulk_evidence,
    pending_members,
    run_bulk,
)
from due.django._overrides import inherits_unchanged
from due.django.capabilities.authoring import OwnedDurableWorkCapability
from due.django.capabilities.operations import (
    AppliedEffectEvidence,
    DurableExternalOperation,
    ExternalOperationWork,
)
from due.django.evidence.attempts import (
    attempts_for,
    locked_effect_attempt,
    observe_locked_effect_outcome,
    record_effect_attempt,
)
from due.django.evidence.effect_evidence import AppliedEffectEvidenceStore, StoredAppliedEffectEvidence
from due.django.identities import WorkId
from due.django.models import DurableWork, DurableWorkState, EffectAttempt, EffectAttemptOutcome, UniverseDurableWork
from due.django.runtime._sql import execute_fused_inline_bulk_completion, inline_receipt_update_sql, write_db_alias
from due.django.runtime.coordination import (
    ContinueAfter,
    WorkClaim,
    WorkExecutionContext,
    WorkFailureDisposition,
    WorkOwnershipLost,
    _ClaimAttemptSpec,
    _PreparedWorkUpdates,
    _resolve_statement_clock,
    database_now,
    finalize_under_fence,
    lock_work_owner,
    pin_work_beneficiary,
    renew_work,
    require_autocommit,
    require_fenced_settlement,
    retry_locked_work,
    settle_locked_work,
    unknown_locked_work,
)
from due.django.runtime.metrics import DurableWorkOperation, RecoveryPhase, record_work_operation
from due.django.runtime.recovery_pass import RecoveryStep, ends_the_tick
from due.django.runtime.settlement_batch import _SettlementBatch
from due.django.runtime.settlement_writes import can_combine_saves, finish_receipt
from due.errors import EffectNotAppliedError, EffectOutcomeUnknownError, EffectRejection

_EMPTY_BULK_RESULT: BulkResult[Any] = BulkResult.model_construct(_fields_set={"items"}, items=(), diagnostics=None)
_IMMUTABLE_SCALARS = (str, int, float, bool, bytes, type(None), UUID, datetime, date, timedelta, Decimal, Enum)


@cache
def _is_noop_code(code: CodeType) -> bool:
    instructions = [
        (inst.opname, inst.argval) for inst in dis.Bytecode(code) if inst.opname not in ("RESUME", "NOP", "CACHE")
    ]
    return instructions in (
        [("RETURN_CONST", None)],
        [("LOAD_CONST", None), ("RETURN_VALUE", None)],
    )


def _is_noop_callable(fn: object) -> bool:
    code = getattr(fn, "__code__", None)
    return isinstance(code, CodeType) and _is_noop_code(code)


@cache
def _bulk_result_adapter(result_type: type[Any]) -> TypeAdapter[Any]:
    return TypeAdapter(BulkResult[result_type])


@cache
def _allowed_progress_fields(model: type[models.Model], input_fields: tuple[str, ...]) -> frozenset[str]:
    protected = {field.name for field in DurableWork._meta.concrete_fields} | set(input_fields) | {"bulk_progress"}
    return frozenset(
        field.name
        for field in model._meta.concrete_fields
        if not field.primary_key and not field.is_relation and field.name not in protected
    )


def _clone_model[ModelT: BaseModel](model: ModelT) -> ModelT:
    """Fast copy for flat scalar Pydantic models; preserves model_copy semantics without re-running model_post_init."""
    if (
        not inherits_unchanged(type(model), BaseModel, "model_copy")
        or model.__pydantic_extra__
        or model.__pydantic_private__
    ):
        return model.model_copy(deep=True)
    for value in model.__dict__.values():
        if not isinstance(value, _IMMUTABLE_SCALARS):
            return model.model_copy(deep=True)
    return model.model_copy(deep=False)


def _clone_bulk_result[ResultT: BaseModel](result: BulkResult[ResultT]) -> BulkResult[ResultT]:
    items = tuple(
        BulkOutcome.model_construct(
            _fields_set=set(item.__pydantic_fields_set__),
            key=item.key,
            state=item.state,
            result=None if item.result is None else _clone_model(item.result),
        )
        for item in result.items
    )
    return BulkResult.model_construct(_fields_set={"items"}, items=items, diagnostics=None)


def _is_bulk_progress_complete(keys: Sequence[str], raw_progress: object) -> bool:
    """Pure-Python completeness check matching batch_state(keys, progress) == COMPLETE."""
    if not isinstance(raw_progress, list):
        return False
    if not raw_progress:
        return not keys
    complete_keys: set[str] = set()
    for item in raw_progress:
        if not isinstance(item, dict):
            return False
        state = item.get("state")
        if state == BulkOutcomeState.UNKNOWN.value:
            return False
        if state == BulkOutcomeState.COMPLETE.value:
            key = item.get("key")
            if isinstance(key, str):
                complete_keys.add(key)
    return all(key in complete_keys for key in keys)


class BulkWork(models.Model):
    """A fixed cohort of string member keys and its committed per-member progress."""

    bulk_keys = models.JSONField()
    bulk_progress = models.JSONField(default=list, blank=True)

    class Meta:
        abstract = True


class BulkEffectWork(BulkWork, UniverseDurableWork):
    """A cohort whose provider calls are idempotent; adopted by DurableBulkEffect."""

    class Meta:
        abstract = True


class BulkExternalOperationWork(BulkWork, ExternalOperationWork):
    """One fixed cohort; only definitively rejected members may enter again."""

    class Meta:
        abstract = True

    def _possible_effect_attempts(self) -> QuerySet[EffectAttempt]:
        # Unlike a scalar occurrence, a batch may make progress over several
        # calls. An APPLIED attempt stops blocking ONLY when its per-item
        # progress commits in the same transaction as repair_pending=False.
        # New crossings select only that progress's definitely unsent subset.
        return (
            attempts_for(self)
            .exclude(outcome=EffectAttemptOutcome.NOT_APPLIED)
            .exclude(outcome=EffectAttemptOutcome.APPLIED, repair_pending=False)
        )


class StoredBulkEffectEvidence(StoredAppliedEffectEvidence):
    """Exact pre-call membership plus monotonic, incrementally observed evidence."""

    members = models.JSONField()
    result = models.JSONField(default=list)
    settlement_pending = models.BooleanField(default=False)

    class Meta:
        abstract = True


def bulk_evidence_index(name: str) -> models.Index:
    """Concrete receipt models include this index for shared receipt recovery."""
    return models.Index(fields=["attempt"], condition=Q(settlement_pending=True), name=name)


@dataclass(frozen=True)
class BulkEvidenceStore[ResultT: BaseModel](AppliedEffectEvidenceStore[BulkResult[ResultT]]):
    model: type[StoredBulkEffectEvidence] | None
    result_type: type[ResultT]

    @cached_property
    def adapter(self) -> TypeAdapter[BulkResult[ResultT]]:
        return _bulk_result_adapter(self.result_type)

    def read(self, attempt: EffectAttempt) -> BulkResult[ResultT]:
        if self.model is None:
            return self._read_inline(EffectAttempt.objects.only("receipt").get(pk=attempt.pk))
        receipt = self.model.objects.get(attempt=attempt)
        recorded = _EMPTY_BULK_RESULT if not receipt.result else self.adapter.validate_python({"items": receipt.result})
        return merge_bulk_evidence(receipt.members, recorded, _EMPTY_BULK_RESULT)

    def _read_inline(self, attempt: EffectAttempt) -> BulkResult[ResultT]:
        if attempt.receipt is None:
            raise EffectAttempt.DoesNotExist("the crossing has no captured inline receipt")
        stored = attempt.receipt["result"]
        recorded = _EMPTY_BULK_RESULT if not stored else self.adapter.validate_python({"items": stored})
        return merge_bulk_evidence(attempt.receipt["members"], recorded, _EMPTY_BULK_RESULT)

    def read_locked(self, attempt: EffectAttempt) -> BulkResult[ResultT]:
        return self._read_inline(attempt) if self.model is None else self.read(attempt)

    def _merge_inline_receipt(
        self, current_receipt: dict[str, Any], result: BulkResult[ResultT]
    ) -> tuple[BulkResult[ResultT], dict[str, Any], bool, bool]:
        """Merge incoming verdicts and optional diagnostics into a copy of an inline receipt."""
        # Merge the stored fragment directly. Expanding missing members to
        # UNKNOWN first constructs verdicts the incoming fragment may replace.
        stored = current_receipt["result"]
        recorded: BulkResult[ResultT] = (
            _EMPTY_BULK_RESULT if not stored else self.adapter.validate_python({"items": stored})
        )
        retained = merge_bulk_evidence(current_receipt["members"], recorded, self.adapter.validate_python(result))
        encoded = self.adapter.dump_python(retained, mode="json")["items"]
        receipt = dict(current_receipt)
        result_changed = encoded != stored
        if result_changed:
            receipt["result"] = encoded
        diagnostics_changed = result.diagnostics is not None and result.diagnostics != receipt.get("diagnostics")
        if diagnostics_changed:
            # The attempt lock serializes diagnostic and late-evidence writers.
            # Metadata never changes replay permission or settlement debt.
            receipt["diagnostics"] = result.diagnostics
        return retained, receipt, result_changed, diagnostics_changed

    def _stage_inline(
        self, attempt: EffectAttempt, result: BulkResult[ResultT]
    ) -> tuple[BulkResult[ResultT], tuple[str, ...]]:
        if attempt.receipt is None:
            raise EffectAttempt.DoesNotExist("the crossing has no captured inline receipt")
        retained, receipt, result_changed, diagnostics_changed = self._merge_inline_receipt(attempt.receipt, result)
        fields: list[str] = []
        if result_changed:
            attempt.receipt_pending = True
            fields.extend(("receipt", "receipt_pending"))
        elif diagnostics_changed:
            fields.append("receipt")
        if fields:
            attempt.receipt = receipt
        return retained, tuple(fields)

    def _prepare_inline_fast(
        self, attempt: EffectAttempt, result: BulkResult[ResultT]
    ) -> tuple[BulkResult[ResultT], list[Any], dict[str, Any], str] | None:
        """Prepare a merged inline receipt payload; returns None if caller must use the locked path."""
        if (
            type(self) is not BulkEvidenceStore
            or self.model is not None
            or attempt.receipt is None
            or attempt.outcome != EffectAttemptOutcome.UNKNOWN
            or not can_combine_saves(EffectAttempt)
            or write_db_alias(EffectAttempt) != DEFAULT_DB_ALIAS
        ):
            return None
        retained, new_receipt, result_changed, _ = self._merge_inline_receipt(attempt.receipt, result)
        if not result_changed:
            # Duplicate or diagnostics-only writes retain the locked path so
            # receipt_pending semantics stay exact.
            return None
        return retained, new_receipt["result"], new_receipt, json.dumps(attempt.receipt)

    def _record_inline_fast(
        self,
        attempt: EffectAttempt,
        result: BulkResult[ResultT],
        *,
        complete: Callable[[BulkResult[ResultT]], bool] | None = None,
    ) -> BulkResult[ResultT] | None:
        """Single-statement conditional UPDATE for fresh inline bulk receipts; returns None to fall back."""
        use_now, observed_at = _resolve_statement_clock(database_now)
        if not use_now and observed_at is None:
            return None
        prepared = self._prepare_inline_fast(attempt, result)
        if prepared is None:
            return None
        retained, _encoded, new_receipt, old_receipt_json = prepared
        mark_applied = complete is None or complete(retained)

        key_field = "work_id" if attempt.work_id is not None else "work_uuid"
        work_identity = attempt.work_id if key_field == "work_id" else attempt.work_uuid
        sql = inline_receipt_update_sql(
            DEFAULT_DB_ALIAS,
            EffectAttempt._meta.db_table,
            key_field,
            mark_applied=mark_applied,
            use_now=use_now,
        )
        params: list[Any] = [json.dumps(new_receipt)]
        if mark_applied and not use_now:
            params.append(observed_at)
        params.extend(
            (
                attempt.pk,
                attempt.work_model,
                work_identity,
                attempt.desired_revision,
                attempt.claim_token,
                old_receipt_json,
            )
        )
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            updated = cursor.rowcount
        if updated != 1:
            return None
        return retained

    def record_applied(
        self,
        attempt: EffectAttempt,
        result: BulkResult[ResultT],
        *,
        complete: Callable[[BulkResult[ResultT]], bool] | None = None,
    ) -> BulkResult[ResultT] | None:
        if self.model is not None:
            if result.diagnostics is not None:
                raise ValueError(
                    "BulkResult diagnostics require inline receipts; use the custom receipt's metadata API"
                )
            return super().record_applied(attempt, result, complete=complete)
        retained, fields = self._stage_inline(attempt, result)
        if complete is None or complete(retained):
            observe_locked_effect_outcome(attempt, EffectAttemptOutcome.APPLIED, extra_fields=fields)
        elif fields:
            attempt.save(update_fields=fields)
        return retained

    def record(self, attempt: EffectAttempt, result: BulkResult[ResultT]) -> None:
        self.record_and_read(attempt, result)

    def record_and_read(self, attempt: EffectAttempt, result: BulkResult[ResultT]) -> BulkResult[ResultT]:
        # DurableExternalOperation holds the attempt lock for both owner and
        # late writers. Membership was committed BEFORE provider entry.
        if self.model is None:
            retained, fields = self._stage_inline(attempt, result)
            if fields:
                attempt.save(update_fields=fields)
            return retained
        receipt = self.model.objects.get(attempt=attempt)
        incoming = self.adapter.validate_python(result)
        first = _EMPTY_BULK_RESULT if not receipt.result else self.adapter.validate_python({"items": receipt.result})
        retained = merge_bulk_evidence(receipt.members, first, incoming)
        encoded = self.adapter.dump_python(retained, mode="json")["items"]
        if encoded != receipt.result:
            receipt.result = encoded
            receipt.settlement_pending = True
            receipt.save(update_fields=["result", "settlement_pending"])
        # The attempt lock serializes every writer. This merged value is the
        # canonical receipt just persisted, including earlier partial evidence.
        return retained

    def retains(self, stored: BulkResult[ResultT], received: BulkResult[ResultT]) -> bool:
        by_key = {item.key: item for item in stored.items}
        return all(item.state is BulkOutcomeState.UNKNOWN or by_key.get(item.key) == item for item in received.items)

    def member_expression(self) -> F | Subquery:
        if self.model is None:
            return F("receipt__members")
        return Subquery(self.model.objects.filter(attempt_id=OuterRef("pk")).values("members"))

    def members(self, attempt: EffectAttempt) -> tuple[str, ...]:
        if self.model is None:
            self._read_inline(attempt)  # Missing/corrupt receipt is not an empty membership.
            assert attempt.receipt is not None
            return tuple(attempt.receipt["members"])
        return tuple(self.model.objects.get(attempt=attempt).members)

    def pending_attempts(self, work_model: str) -> QuerySet[EffectAttempt]:
        attempts = EffectAttempt.objects.filter(work_model=work_model)
        if self.model is None:
            return attempts.filter(receipt_pending=True)
        return attempts.filter(pk__in=self.model.objects.filter(settlement_pending=True).values("attempt_id"))

    def consume(self, attempt: EffectAttempt, state: BulkOutcomeState) -> None:
        # The caller owns a freshly loaded attempt lock. Progress and these
        # replay/settlement markers commit in the same fenced transaction.
        fields = []
        repair_pending = state is not BulkOutcomeState.RETRYABLE
        if attempt.repair_pending != repair_pending:
            attempt.repair_pending = repair_pending
            fields.append("repair_pending")
        if self.model is None and state is not BulkOutcomeState.COMPLETE and attempt.receipt_pending:
            attempt.receipt_pending = False
            fields.append("receipt_pending")
        if fields:
            attempt.save(update_fields=fields)
        if self.model is not None and state is not BulkOutcomeState.COMPLETE:
            self.model.objects.filter(attempt=attempt).update(settlement_pending=False)

    def finish(self, attempt: EffectAttempt) -> None:
        # Core completion owns the work fence; never trust a pre-I/O snapshot
        # of the attempt's markers when completing its retained evidence.
        finish_receipt(attempt, self.model)


@dataclass(frozen=True)
class CapturedBatch:
    attempt_id: UUID
    keys: tuple[str, ...]


class BulkRetryNeeded(RuntimeError):
    """Definite remaining work exhausted its bounded inline rounds."""


@dataclass(frozen=True)
class _BatchProgress[WorkT: BulkEffectWork | BulkExternalOperationWork, ResultT: BaseModel]:
    """Declaration checks and progress reads shared by both bulk capabilities."""

    result_type: type[ResultT] = field(kw_only=True)
    bulk_policy: BulkRetryPolicy = field(default=BulkRetryPolicy(1, timedelta(seconds=60)), kw_only=True)
    recorded_failures: ClassVar[tuple[type[Exception], ...]] = (
        EffectOutcomeUnknownError,
        EffectNotAppliedError,
        BulkRetryNeeded,
    )

    @cached_property
    def progress_adapter(self) -> TypeAdapter[BulkResult[ResultT]]:
        return _bulk_result_adapter(self.result_type)

    def _progress(self, work: WorkT) -> BulkResult[ResultT]:
        if not work.bulk_progress:
            return _EMPTY_BULK_RESULT
        return self.progress_adapter.validate_python({"items": work.bulk_progress})

    def completed_items(self, work: WorkT) -> tuple[BulkOutcome[ResultT], ...]:
        return tuple(item for item in self._progress(work).items if item.state is BulkOutcomeState.COMPLETE)

    def pending_keys(self, work: WorkT) -> tuple[str, ...]:
        return pending_members(work.bulk_keys, self._progress(work))

    def progress_updates(self, work: WorkT, progress: BulkResult[ResultT]) -> Mapping[str, object]:
        """Project accumulated progress onto application fields on this work row.

        Return values only; do not save or perform I/O. Due persists them with
        bulk_progress under the same fence, before finalize_batch. Only concrete
        non-relation fields outside declared inputs and coordination are allowed.
        The default leaves existing adopters' finalizers unchanged.
        """
        return {}

    def _record_progress(
        self, work: WorkT, result: BulkResult[ResultT], *, input_fields: tuple[str, ...] | None
    ) -> BulkOutcomeState:
        """Commit one call's verdicts to the cohort; the caller holds the fenced transaction."""
        current, fields = self._prepare_progress(work, result, input_fields=input_fields)
        # Preserve the write barrier: finalizers can query the saved projection.
        work.save(update_fields=fields)
        return batch_state(work.bulk_keys, current)

    def _prepare_progress(
        self, work: WorkT, result: BulkResult[ResultT], *, input_fields: tuple[str, ...] | None
    ) -> tuple[BulkResult[ResultT], tuple[str, ...]]:
        """Validate and apply the transition in memory under the caller's fence."""
        require_fenced_settlement(work)
        current = advance_progress(work.bulk_keys, self._progress(work), result)
        work.bulk_progress = self.progress_adapter.dump_python(current, mode="json")["items"]
        updates = dict(self.progress_updates(work, current))
        if updates:
            assert input_fields is not None, "bulk input_fields are checked at capability construction"
            allowed = _allowed_progress_fields(type(work), input_fields)
            if invalid := updates.keys() - allowed:
                raise ValueError(f"progress_updates must name application progress fields: {sorted(invalid)}")
            for name, value in updates.items():
                setattr(work, name, value)
        return current, ("bulk_progress", "updated_at", *updates)

    @staticmethod
    def _check_declaration(
        *, input_fields: tuple[str, ...] | None, bulk_policy: BulkRetryPolicy, lease_duration: timedelta
    ) -> None:
        if input_fields is None or "bulk_keys" not in input_fields or "bulk_progress" in input_fields:
            raise ValueError("bulk input_fields must include bulk_keys and exclude evidence-owned bulk_progress")
        if bulk_policy.max_rounds < 1 or bulk_policy.wall_clock_budget <= timedelta(0):
            raise ValueError("bulk round and elapsed budgets must be positive")
        # Each round renews the lease before it sleeps and again before the
        # provider call, so one backoff sleep is the longest unrenewed interval.
        if bulk_policy.delay is not None and bulk_policy.delay.maximum >= lease_duration:
            raise ValueError("a bulk backoff sleep must be shorter than the work lease")

    @staticmethod
    def _check_new_batch(work: BulkWork) -> None:
        if not work.bulk_keys or any(not isinstance(key, str) or not key for key in work.bulk_keys):
            raise ValueError("a batch requires nonempty string member keys")
        if len(set(work.bulk_keys)) != len(work.bulk_keys):
            raise ValueError("batch member keys must be unique")
        if work.bulk_progress:
            raise ValueError("new batch progress is owned by evidence settlement")


@dataclass(frozen=True)
class DurableBulkExternalOperation[
    OwnerT: models.Model,
    WorkT: BulkExternalOperationWork,
    ResultT: BaseModel,
    PayloadT = None,
](_BatchProgress[WorkT, ResultT], DurableExternalOperation[OwnerT, WorkT, BulkResult[ResultT]]):
    """One provider call per round for a fixed cohort, with the round's request built before entry.

    Adopters implement ``prepare_batch`` (render the request; nothing reaches
    the provider) and ``send_batch`` (one provider call, a verdict per member).
    A whole-call definite rejection is ``EffectNotAppliedError`` from either
    hook, never a result with every member retryable: the attempt then records
    NOT_APPLIED and ``on_batch_rejected`` chooses inline retry, a pause or the
    core retry policy for its members.
    """

    receipt_model: ClassVar[type[StoredBulkEffectEvidence] | None]
    observation_key: ClassVar[str] = "bulk_observation"
    # Opt-in: applied hooks/dependents use the in-memory projection, without
    # querying or writing its fields before the completion save. Success hooks
    # still observe the persisted projection and SUCCEEDED state.
    combine_completed_progress: ClassVar[bool] = False
    # Opt-in for subclasses overriding ``progress_updates``: list the concrete
    # work-row fields (beyond ``bulk_keys`` and ``bulk_progress``) that
    # ``progress_updates`` reads. Phase B verifies each listed and updated
    # column with ``IS NOT DISTINCT FROM`` under the row lock, falling back
    # to independent receipt commit + locked completion on concurrent edits.
    fuse_progress_updates_reads: ClassVar[tuple[str, ...] | None] = None

    def attempt_many(
        self, work_ids: Iterable[WorkId], *, settlement_batch_size: int = 8, set_based: bool = False
    ) -> dict[WorkId, bool]:
        """Attempt independent self-owned rows, sharing bounded settlement commits.

        Experimental opt-in: successful receipts commit separately before local
        completion is buffered. Progress becomes visible at a batch boundary or
        when the iterable ends. The bound counts rows, not elapsed time.

        Existing model saves, signals and completion hooks still run per row.
        Hooks must be transaction-local/replay-safe and must not mutate another
        row in this batch. A failed group rolls back and retries settlement per
        row; failed rows keep their receipts for ordinary recovery, without a
        provider resend. Ordinary provider failures stop iteration after flushing
        earlier receipts. Process death leaves those receipts for recovery.

        No claim, provider call, evidence commit or retry policy is batched. The
        returned booleans have attempt_execution's meaning after all flushes.
        Existing single-row APIs keep their synchronous behavior.

        set_based additionally combines work updates and receipt-debt clearing.
        Opt in only for independent transaction-local hooks: preparation cannot
        rely on a peer's completion, and finalizers must not read receipt-debt
        markers or peer progress. Success timestamps share a statement instant.
        Custom model persistence, fields or save signals retain ordinary saves.
        This changes neither receipt durability nor permission to resend.
        """
        require_autocommit()
        if isinstance(settlement_batch_size, bool) or not isinstance(settlement_batch_size, int):
            raise TypeError("settlement_batch_size must be an integer")
        if not 1 <= settlement_batch_size <= 64:
            raise ValueError("settlement_batch_size must be between 1 and 64")
        if self.model.work_owner_field is not None or self.deadline_wakeup_horizon is not None:
            raise ValueError("bounded settlement requires self-owned work without deadline notifications")
        if self.wakes and settlement_batch_size > 1:
            # Waking takes each dependent row's lock last in its transaction. A group
            # would interleave several rows' dependent locks in arrival order, so two
            # groups sharing dependents could deadlock.
            raise ValueError("bounded settlement cannot group work that wakes dependents")
        if self.model.objects.select_for_update().db != DEFAULT_DB_ALIAS:
            raise ValueError("bounded settlement requires the default database")
        if not isinstance(set_based, bool):
            raise TypeError("set_based must be a boolean")
        batch = _SettlementBatch[WorkT](settlement_batch_size, set_based=set_based)
        outcomes: dict[WorkId, bool] = {}
        try:
            for identity in work_ids:
                outcomes[identity] = self._attempt_execution(identity, completion=batch.add)
                if batch.full:
                    batch.flush()
        except Exception as error:
            if ends_the_tick(error):
                raise
            try:
                batch.flush()
            except Exception as settlement_error:
                raise ExceptionGroup("execution and bounded settlement failed", [error, settlement_error]) from None
            raise
        batch.flush()
        outcomes.update(batch.outcomes)
        return outcomes

    def __post_init__(self) -> None:
        super().__post_init__()
        self._check_declaration(
            input_fields=self.input_fields, bulk_policy=self.bulk_policy, lease_duration=self.policy.lease_duration
        )
        if not issubclass(self.model, BulkExternalOperationWork):
            raise TypeError("bulk operations require BulkExternalOperationWork")
        if self.fuse_progress_updates_reads is not None:
            known = {f.name for f in self.model._meta.concrete_fields} | {
                f.attname for f in self.model._meta.concrete_fields
            }
            if unknown := [name for name in self.fuse_progress_updates_reads if name not in known]:
                raise ValueError(f"fuse_progress_updates_reads must name concrete model fields: {sorted(unknown)}")

    @cached_property
    def evidence_store(self) -> BulkEvidenceStore[ResultT]:
        return BulkEvidenceStore(self.receipt_model, self.result_type)

    def _desired_work(self, *, owner: OwnerT, work: WorkT) -> WorkT:
        self._check_new_batch(work)
        return super()._desired_work(owner=owner, work=work)

    def _claim_attempt_spec(self) -> _ClaimAttemptSpec | None:
        if (
            self.receipt_model is None
            and self.model.work_owner_field is None
            and self.eligibility is None
            and inherits_unchanged(self.model, DurableWork, "has_possible_effect")
            and self.model._possible_effect_attempts is BulkExternalOperationWork._possible_effect_attempts
            and inherits_unchanged(type(self), DurableExternalOperation, "finalize_started")
            and inherits_unchanged(
                type(self),
                DurableBulkExternalOperation,
                "apply",
                "execution_scope",
                "before_batch",
                "_before_attempt_commits",
                "_initial_effect_receipt",
                "_crossing_members",
                "_record_crossing",
                "pending_keys",
                "_progress",
            )
        ):
            return _ClaimAttemptSpec(
                evidence_mode="bulk",
                inline_bulk=True,
                wall_clock_budget=self.bulk_policy.wall_clock_budget,
                max_rounds=self.bulk_policy.max_rounds,
            )
        return None

    def _record_crossing(
        self, claim: WorkClaim[WorkT], *, renew_for: timedelta | None = None
    ) -> tuple[EffectAttempt, Callable[[WorkT], AppliedEffectEvidence[BulkResult[ResultT]] | BulkResult[ResultT]]]:
        if (
            self.receipt_model is None
            and inherits_unchanged(type(self), DurableExternalOperation, "finalize_started")
            and inherits_unchanged(
                type(self),
                DurableBulkExternalOperation,
                "_before_attempt_commits",
                "_initial_effect_receipt",
                "_crossing_members",
                "pending_keys",
                "_progress",
            )
        ):
            members = self._crossing_members(claim.work)
            receipt: JsonValue = {"members": list(members), "result": []}
            attempt = record_effect_attempt(
                claim,
                renew_for=renew_for,
                before_commit=None,
                initial_receipt=self._initial_effect_receipt,
                _precomputed_receipt=receipt,
                _expected_progress=claim.work.bulk_progress,
                _expected_keys=claim.work.bulk_keys,
                _check_progress=True,
            )
            if attempt.receipt is None:
                raise EffectAttempt.DoesNotExist("the crossing has no captured inline receipt")
            batch = CapturedBatch(attempt.pk, tuple(attempt.receipt["members"]))
            return attempt, lambda current: self._perform_batch(current, batch)
        return super()._record_crossing(claim, renew_for=renew_for)

    def _before_attempt_commits(self, work: WorkT, attempt: EffectAttempt) -> Callable[[WorkT], BulkResult[ResultT]]:
        if self.receipt_model is not None:
            receipt = self.receipt_model.objects.create(attempt=attempt, members=self._crossing_members(work))
            members = receipt.members
        else:
            if attempt.receipt is None:
                raise EffectAttempt.DoesNotExist("the crossing has no captured inline receipt")
            members = attempt.receipt["members"]
        batch = CapturedBatch(attempt.pk, tuple(members))
        super()._before_attempt_commits(work, attempt)
        return lambda current: self._perform_batch(current, batch)

    def _crossing_members(self, work: WorkT) -> list[str]:
        members = self.pending_keys(work)
        if not members:
            raise ValueError("a provider batch must contain pending members")
        return list(members)

    def _initial_effect_receipt(self, work: WorkT) -> JsonValue:
        if self.receipt_model is None:
            return {"members": [key for key in self._crossing_members(work)], "result": []}
        return None

    def current_batch(self, work: WorkT) -> CapturedBatch:
        """The exact captured membership and correlation ID of the open crossing."""
        # Select attempts first: an extra UNKNOWN attempt must remain ambiguous
        # even if its receipt is missing. An inner receipt join would hide it.
        attempt = (
            attempts_for(work)
            .annotate(captured_members=self.evidence_store.member_expression())
            .values("pk", "captured_members")
            .get(claim_token=work.fencing_token, outcome=EffectAttemptOutcome.UNKNOWN, repair_pending=True)
        )
        if attempt["captured_members"] is None:
            raise (self.receipt_model or EffectAttempt).DoesNotExist("the open crossing has no captured membership")
        return CapturedBatch(attempt["pk"], tuple(attempt["captured_members"]))

    def record_receipt_diagnostics(self, attempt_id: UUID, diagnostics: JsonValue) -> None:
        """Retain opaque diagnostics without changing semantic evidence or replay permission.

        Inline receipts keep this optional metadata beside membership and
        verdicts. A database expression preserves concurrent canonical writes;
        the attempt row serializes both writers. Custom receipt models retain
        their own diagnostic fields and APIs.
        """
        if self.receipt_model is not None:
            raise ValueError("inline diagnostics require receipt_model=None")
        updated = EffectAttempt.objects.filter(
            pk=attempt_id, work_model=self.model._meta.label_lower, receipt__isnull=False
        ).update(
            receipt=Func(
                F("receipt"),
                Value(["diagnostics"], output_field=ArrayField(models.TextField())),
                Value(diagnostics, output_field=models.JSONField()),
                function="jsonb_set",
                output_field=models.JSONField(),
            )
        )
        if updated != 1:
            raise EffectAttempt.DoesNotExist("no inline receipt belongs to this capability and attempt")

    @abstractmethod
    def prepare_batch(self, work: WorkT, batch: CapturedBatch) -> PayloadT:
        """Build this round's request before provider entry.

        Nothing here may reach the provider. Raise EffectNotAppliedError for a
        definite decision; any other exception is a retryable preparation
        failure, recorded as definite nonapplication of this crossing.
        """

    @abstractmethod
    def send_batch(self, work: WorkT, batch: CapturedBatch, payload: PayloadT) -> BulkResult[ResultT]:
        """Make exactly one provider call and return a verdict for every captured member."""

    @final
    def perform_effect(self, work: WorkT) -> BulkResult[ResultT]:
        return self._perform_batch(work, self.current_batch(work))

    def _perform_batch(self, work: WorkT, batch: CapturedBatch) -> BulkResult[ResultT]:
        try:
            payload = self.prepare_batch(work, batch)
        except EffectNotAppliedError:
            raise
        except Exception as error:
            # Preparation precedes provider entry, so it proves nonapplication.
            raise EffectNotAppliedError(
                EffectRejection(message=f"batch preparation failed: {type(error).__name__}")
            ) from error
        return self.send_batch(work, batch, payload)

    @abstractmethod
    def finalize_batch(self, work: WorkT, result: BulkResult[ResultT]) -> None:
        """Publish provider-specific member consequences under Due's current fence."""

    def finalize_rejection(self, work: WorkT, rejection: EffectRejection) -> None:
        """Publish a whole-call rejection's product consequence once, live or in recovery, under the fence."""

    def on_batch_rejected(self, work: WorkT, rejection: EffectRejection) -> RejectionResponse | ContinueAfter:
        """Choose the response to a live retryable whole-call rejection.

        ContinueAfter pauses without spending the failure budget, for example
        until a provider's rate-limit reset. Recovery of a rejection whose
        worker died always uses the core retry policy.
        """
        return RejectionResponse.RETRY_LATER

    def before_batch(self, work: WorkT) -> ContinueAfter | None:
        """Recheck product eligibility before every crossing; a pause spends no retry budget."""
        return None

    @contextmanager
    def execution_scope(self, work: WorkT) -> Iterator[ContinueAfter | None]:
        """Wrap one claim's batch rounds in a resource or concurrency scope.

        Yield ``None`` to proceed, or a ``ContinueAfter`` to pause without starting a
        crossing. Cleanup in ``finally`` runs after rounds finish and must not alter
        or suppress the batch outcome.
        """
        yield None

    def finalize_batch_is_noop(self, work: WorkT, result: BulkResult[ResultT]) -> bool:
        """Whether finalization is inert given this result and the projected concrete work fields.

        Overrides must be read-only. They may also inspect execution-local context
        that stays stable through settlement.
        """
        return _is_noop_callable(type(self).finalize_batch)

    def observe_batch(
        self, work: WorkT, attempt: EffectAttempt, members: tuple[str, ...]
    ) -> BulkResult[ResultT] | None:
        """Look up evidence for an uncertain crossing (receipts, a provider task). None means nothing new."""
        return None

    def finalize_applied(self, work: WorkT, result: BulkResult[ResultT]) -> None:
        self.finalize_batch(work, result)

    def record_applied_effect_evidence(
        self, attempt: EffectAttempt, result: BulkResult[ResultT]
    ) -> BulkResult[ResultT] | None:
        return self._record_effect_evidence(attempt, result, complete=lambda retained: retained.complete)

    def validate_rejection_evidence(self, attempt: EffectAttempt, rejection: EffectRejection) -> None:
        if any(item.state is BulkOutcomeState.COMPLETE for item in self.evidence_store.read(attempt).items):
            raise ValueError("whole-batch rejection contradicts a definite member result")

    def blocking_attempt_filter(self) -> Q:
        return ~Q(outcome=EffectAttemptOutcome.APPLIED, repair_pending=False)

    def _possible_effect_entries(self, work: WorkT) -> QuerySet[EffectAttempt]:
        """The batch's own possible effects: an APPLIED attempt stops counting once its progress is settled."""
        return work._possible_effect_attempts()

    def evidence_requiring_settlement(self) -> QuerySet[EffectAttempt]:
        return self.evidence_store.pending_attempts(self.model._meta.label_lower)

    def classify_error(self, error: Exception) -> WorkFailureDisposition:
        if isinstance(error, BulkRetryNeeded):
            return WorkFailureDisposition.RETRYABLE
        return super().classify_error(error)

    def _consume_evidence(
        self, work: WorkT, attempt: EffectAttempt, result: BulkResult[ResultT], *, completing: bool = False
    ) -> BulkOutcomeState:
        require_fenced_settlement(work)
        state = self._record_progress(work, result, input_fields=self.input_fields)
        self._finalize_applied(work, result)
        if completing:
            if state is not BulkOutcomeState.COMPLETE:
                raise ValueError("bulk work cannot complete with unfinished members")
            # Core completion clears both markers in this same transaction.
            # Publishing an intermediate owed marker cannot help recovery here;
            # rollback retains the independently committed receipt and debt.
            return state
        # INVARIANT: replay permission and member progress commit together.
        # An uncertain member retains the entire exact attempt for later receipts.
        # The last receipt still owes final work settlement. Keeping its repair
        # marker until finalize_success covers death after progress commits but
        # before the core completes the claim, without inventing another send.
        self.evidence_store.consume(attempt, state)
        return state

    def apply(self, work: WorkT, context: WorkExecutionContext[WorkT]) -> EffectAttempt | ContinueAfter:
        if inherits_unchanged(type(self), DurableBulkExternalOperation, "execution_scope"):
            return self._apply_rounds(work, context)
        with self.execution_scope(work) as scope_pause:
            if scope_pause is not None:
                return scope_pause
            return self._apply_rounds(work, context)

    def _apply_rounds(self, work: WorkT, context: WorkExecutionContext[WorkT]) -> EffectAttempt | ContinueAfter:
        last: EffectAttempt | None = None
        continuation: ContinueAfter | None = None

        def after_rejection(rejected: EffectNotAppliedError) -> BulkStep:
            nonlocal continuation
            # A provider floor uses the shared durable retry path and budget.
            # Inline rounds and product pauses cannot shorten that deadline.
            if self.provider_retry_after(rejected) > timedelta(0):
                raise rejected
            response = self.on_batch_rejected(work, rejected.rejection)
            if response is RejectionResponse.RETRY_LATER:
                raise rejected
            with transaction.atomic():
                lock_work_owner(work)
                current = context.claim.locked_work()
                if current is None:
                    # The NOT_APPLIED decision is committed; recovery settles it
                    # through the same rejection path, exactly once.
                    raise rejected
                finalize_under_fence(current, self._consume_rejections)
            work.refresh_from_db()
            continuation = response if isinstance(response, ContinueAfter) else self.before_batch(work)
            return BulkStep.STOP if continuation is not None else BulkStep.RETRY

        def step() -> BulkStep:
            nonlocal last, continuation
            pre_recorded = context._success.consume_pre_recorded_attempt()
            if pre_recorded is None:
                continuation = self.before_batch(work)
                if continuation is not None:
                    return BulkStep.STOP
            # Reuse the scalar crossing: current claim guard, pre-I/O committed
            # EffectAttempt, classified rejection and canonical receipt commit.
            try:
                crossing, recorded, settled_state = self._run_bulk_crossing(work, context, pre_recorded)
            except EffectNotAppliedError as rejected:
                if rejected.rejection.disposition is WorkFailureDisposition.TERMINAL:
                    raise
                return after_rejection(rejected)
            last = crossing
            if settled_state is BulkOutcomeState.COMPLETE:
                context._success.result = crossing
                context._success.completed = True
                return BulkStep.STOP
            if settled_state is BulkOutcomeState.RETRYABLE:
                continuation = self.before_batch(work)
                return BulkStep.STOP if continuation is not None else BulkStep.RETRY
            # The writer returns only after committing its canonical merge.
            # Unknown members can still gain late evidence and must be reloaded.
            retained = recorded
            if recorded is None:  # Legacy/custom writers need not return evidence.
                recorded = self.evidence_store.read(crossing)
            predicted = advance_progress(work.bulk_keys, self._progress(work), recorded)
            if batch_state(work.bulk_keys, predicted) is BulkOutcomeState.COMPLETE:
                if (
                    retained is not None
                    and retained.complete
                    and self.combine_completed_progress
                    and type(self.evidence_store) is BulkEvidenceStore
                    and inherits_unchanged(
                        type(self),
                        DurableBulkExternalOperation,
                        "record_applied_effect_evidence",
                        "_prepare_success",
                    )
                ):
                    # Definite outcomes for this exact membership cannot change:
                    # the store rejects contradictions. Keep an independent copy
                    # so provider-owned mutable models cannot alter committed facts.
                    # This replaces only preparation, never the fresh work fence.
                    context._success.result = crossing
                    context._success.prepare = partial(
                        self._prepare_committed_success,
                        result=_clone_bulk_result(retained),
                        attempt_id=crossing.pk,
                    )
                return BulkStep.STOP
            with transaction.atomic():
                lock_work_owner(work)
                current = context.claim.locked_work()
                if current is None:
                    # Match scalar execution: the core completion declines this
                    # stale claim; the committed receipt remains owed to recovery.
                    return BulkStep.STOP
                attempt = locked_effect_attempt(last.pk)
                result = self.evidence_store.read_locked(attempt)
                state = finalize_under_fence(current, lambda row: self._consume_evidence(row, attempt, result))
            # Finished batches return to core completion, which reacquires the
            # work lock and reads current progress. No next round needs this
            # transient snapshot. Retry and unknown paths keep their refresh.
            if state is BulkOutcomeState.COMPLETE:
                return BulkStep.STOP
            work.refresh_from_db()
            if state is BulkOutcomeState.UNKNOWN:
                raise EffectOutcomeUnknownError("bulk members remain unknown")
            continuation = self.before_batch(work)
            return BulkStep.STOP if continuation is not None else BulkStep.RETRY

        def exhausted(reason: RetryLimit) -> None:
            raise BulkRetryNeeded(reason.value)

        def resume() -> bool:
            renewed = renew_work(context.claim, lease_duration=context.lease_duration)
            if renewed:
                context._success.lease_renewed_monotonic = time.monotonic()
                # renew_work updated the work row, invalidating the claim-time xmin.
                context._success.work_xmin = None
            return renewed

        if context._success.first_round_budget_exhausted:
            if self.pending_keys(work):
                exhausted(RetryLimit.ELAPSED)
        else:
            run_bulk(
                step=step,
                ready=lambda: bool(self.pending_keys(work)),
                resume=resume,
                exhausted=exhausted,
                policy=self.bulk_policy,
                _started_monotonic=context._success.started_monotonic,
                _first_round_budget_checked=context._success.first_round_budget_checked,
            )
        if continuation is not None:
            return continuation
        if last is None:
            raise WorkOwnershipLost("bulk execution stopped without a settled crossing")
        return last

    def _run_bulk_crossing(
        self,
        work: WorkT,
        context: WorkExecutionContext[WorkT],
        pre_recorded: EffectAttempt | None,
    ) -> tuple[EffectAttempt, BulkResult[ResultT] | None, BulkOutcomeState | None]:
        """Run one bulk crossing, reusing a pre-recorded attempt and fusing post-I/O settlement when eligible."""
        fuse_completion = context._success.allow_fused_completion and self._can_fuse_inline_completion()
        if pre_recorded is None and not fuse_completion:
            crossing, recorded = super()._apply_with_evidence(work, context)
            return crossing, recorded, None

        if pre_recorded is not None:
            require_autocommit()
            if pre_recorded.receipt is None:
                raise EffectAttempt.DoesNotExist("the crossing has no captured inline receipt")
            batch = CapturedBatch(pre_recorded.pk, tuple(pre_recorded.receipt["members"]))
            crossing = pre_recorded
            raw_result = self._invoke_provider_crossing(
                crossing, lambda current: self._perform_batch(current, batch), work
            )
        else:
            with context._effect_entry() as renew_for:
                if renew_for is not None:
                    # Renewing the lease updates the work row, invalidating the claim-time xmin.
                    context._success.work_xmin = None
                crossing, perform = self._record_crossing(context.claim, renew_for=renew_for)
                raw_result = self._invoke_provider_crossing(crossing, perform, work)

        validated = False
        if fuse_completion:
            try:
                settled_state, recorded, validated, new_xmin = self._try_fused_inline_completion(
                    work, context.claim, crossing, raw_result, work_xmin=context._success.work_xmin
                )
            except Exception as error:
                raise EffectOutcomeUnknownError("provider receipt was not committed") from error
            if settled_state is not None:
                if settled_state is BulkOutcomeState.RETRYABLE:
                    context._success.work_xmin = new_xmin
                return crossing, recorded, settled_state
            if recorded is not None:
                return crossing, recorded, None
        try:
            if validated and inherits_unchanged(
                type(self), DurableBulkExternalOperation, "record_applied_effect_evidence"
            ):
                recorded = self._record_effect_evidence(
                    crossing, raw_result, complete=lambda retained: retained.complete, _validated=True
                )
            else:
                recorded = self.record_applied_effect_evidence(crossing, raw_result)
        except Exception as error:
            raise EffectOutcomeUnknownError("provider receipt was not committed") from error
        return crossing, recorded, None

    def _can_fuse_inline_completion(self) -> bool:
        progress_ok = (
            inherits_unchanged(type(self), DurableBulkExternalOperation, "progress_updates")
            or self.fuse_progress_updates_reads is not None
        )
        finalize_ok = _is_noop_callable(type(self).finalize_batch) or not inherits_unchanged(
            type(self), DurableBulkExternalOperation, "finalize_batch_is_noop"
        )
        validation_ok = (
            inherits_unchanged(type(self), DurableExternalOperation, "validate_applied_effect_evidence")
            or self.pure_evidence_validation
        )
        return (
            self.combine_completed_progress
            and self.on_applied is None
            and self.model.work_owner_field is None
            and self._can_clear_inline_attempt_with_completion()
            and can_combine_saves(self.model)
            and can_combine_saves(EffectAttempt)
            and write_db_alias(self.model) == DEFAULT_DB_ALIAS
            and write_db_alias(EffectAttempt) == DEFAULT_DB_ALIAS
            and progress_ok
            and finalize_ok
            and validation_ok
            and inherits_unchanged(
                type(self),
                DurableBulkExternalOperation,
                "apply",
                "_apply_rounds",
                "record_applied_effect_evidence",
                "_progress",
                "_prepare_progress",
                "_record_progress",
                "_prepare_success",
                "finalize_applied",
                "_finalize_applied",
            )
        )

    def _try_fused_inline_completion(
        self,
        work: WorkT,
        claim: WorkClaim[WorkT],
        attempt: EffectAttempt,
        result: BulkResult[ResultT],
        *,
        work_xmin: str | None = None,
    ) -> tuple[BulkOutcomeState | None, BulkResult[ResultT] | None, bool, str | None]:
        """Attempt Phase B: fuse APPLIED receipt, bulk_progress, optional projection, and settlement.

        Handles both complete batches (transitioning to ``SUCCEEDED``) and definite partial
        rounds (updating progress while keeping ``CLAIMED``).

        Returns ``(settled_state, recorded, validated, new_xmin)``:
        - ``(COMPLETE | RETRYABLE, retained, validated)``: both receipt and work row committed in one CTE.
        - ``(None, retained, validated)``: receipt committed (repairable) but work did not settle (stale fence,
          checked projection column mutated concurrently, or work update suppressed).
        - ``(None, None, validated)``: nothing committed; caller must fall back to ordinary receipt recording.
        """
        if (
            attempt.work_model != self.model._meta.label_lower
            or attempt.outcome != EffectAttemptOutcome.UNKNOWN
            or attempt.receipt is None
        ):
            return None, None, False, None
        use_now, _ = _resolve_statement_clock(database_now)
        if not use_now:
            return None, None, False, None
        prepared_inline = self.evidence_store._prepare_inline_fast(attempt, result)
        if prepared_inline is None:
            return None, None, False, None
        retained, encoded_items, new_receipt, old_receipt_json = prepared_inline
        if not retained.complete:
            return None, None, False, None

        old_progress = work.bulk_progress
        progress_from_receipt = False
        if not old_progress and attempt.receipt["members"] == work.bulk_keys:
            if len(retained.items) != len(work.bulk_keys):
                return None, None, False, None
            if all(item.state is BulkOutcomeState.COMPLETE for item in retained.items):
                target_state = BulkOutcomeState.COMPLETE
            elif any(item.state is BulkOutcomeState.UNKNOWN for item in retained.items):
                return None, None, False, None
            else:
                target_state = BulkOutcomeState.RETRYABLE
            predicted = retained
            encoded_progress = encoded_items
            progress_from_receipt = True
        else:
            predicted = advance_progress(work.bulk_keys, self._progress(work), retained)
            target_state = batch_state(work.bulk_keys, predicted)
            if target_state is BulkOutcomeState.UNKNOWN:
                return None, None, False, None
            encoded_progress = self.progress_adapter.dump_python(predicted, mode="json")["items"]

        validated = self._validate_pure_evidence(attempt, result)

        extra_updates: dict[str, object] | None = None
        check_fields: tuple[str, ...] = ()
        if not inherits_unchanged(type(self), DurableBulkExternalOperation, "progress_updates"):
            assert self.fuse_progress_updates_reads is not None
            try:
                work.bulk_progress = encoded_progress
                candidate_updates = dict(self.progress_updates(work, predicted))
            except Exception:
                return None, None, validated, None
            finally:
                work.bulk_progress = old_progress
            if candidate_updates:
                assert self.input_fields is not None
                if candidate_updates.keys() - _allowed_progress_fields(type(work), self.input_fields):
                    return None, None, validated, None
                extra_updates = candidate_updates
            check_fields = tuple(
                dict.fromkeys((*self.fuse_progress_updates_reads, *(extra_updates.keys() if extra_updates else ())))
            )

        # Finalizers see the post-projection row. A dynamic decision may read any
        # concrete field, so only trust it under a whole-row version check.
        if not inherits_unchanged(type(self), DurableBulkExternalOperation, "finalize_batch_is_noop"):
            if work_xmin is None:
                return None, None, validated, None
            previous = {}
            try:
                work.bulk_progress = encoded_progress
                for name, value in (extra_updates or {}).items():
                    previous[name] = getattr(work, name)
                    setattr(work, name, value)
                if not self.finalize_batch_is_noop(work, retained):
                    return None, None, validated, None
            except Exception:
                # A settlement hint must never prevent independent receipt recording.
                return None, None, validated, None
            finally:
                work.bulk_progress = old_progress
                for name, value in previous.items():
                    setattr(work, name, value)

        is_complete = target_state is BulkOutcomeState.COMPLETE
        key_field = "work_id" if attempt.work_id is not None else "work_uuid"
        work_identity = attempt.work_id if key_field == "work_id" else attempt.work_uuid
        try:
            completed_at, updated_at, recorded_id, new_xmin = execute_fused_inline_bulk_completion(
                work,
                claim_token=claim.token,
                desired_revision=claim.desired_revision,
                old_progress_json="" if work_xmin is not None else json.dumps(old_progress, separators=(",", ":")),
                new_progress_json="" if progress_from_receipt else json.dumps(encoded_progress, separators=(",", ":")),
                attempt_id=attempt.pk,
                attempt_table=EffectAttempt._meta.db_table,
                work_model_label=attempt.work_model,
                key_column=key_field,
                work_identity=work_identity,
                old_receipt_json=old_receipt_json,
                new_receipt_json=json.dumps(new_receipt, separators=(",", ":")),
                work_xmin=work_xmin,
                progress_from_receipt=progress_from_receipt,
                complete=is_complete,
                check_fields=check_fields,
                extra_updates=extra_updates,
            )
        except DatabaseError:
            # If a work-row column constraint or DB trigger rolled back the CTE, fall back
            # so the provider receipt still commits independently.
            return None, None, validated, None
        if recorded_id is None:
            return None, None, validated, None
        attempt.outcome = EffectAttemptOutcome.APPLIED
        attempt.receipt = new_receipt
        if updated_at is not None:
            attempt.repair_pending = False
            attempt.receipt_pending = False
            work.updated_at = cast(datetime, updated_at)
            work.bulk_progress = encoded_progress
            if extra_updates:
                for name, value in extra_updates.items():
                    setattr(work, name, value)
            if is_complete:
                work.state = DurableWorkState.SUCCEEDED
                work.applied_revision = claim.desired_revision
                work.lease_expires_at = None
                work.completed_at = cast(datetime, completed_at)
                work.last_error_code = ""
                pin_work_beneficiary(work)
                record_work_operation(self.model._meta.label_lower, DurableWorkOperation.SUCCEEDED)
            return target_state, retained, validated, new_xmin
        attempt.repair_pending = True
        attempt.receipt_pending = True
        return None, retained, validated, None

    def _can_clear_inline_attempt_with_completion(self) -> bool:
        return (
            self.receipt_model is None
            and not self.wakes
            and self.on_success is None
            and type(self.evidence_store) is BulkEvidenceStore
            and inherits_unchanged(type(self), DurableBulkExternalOperation, "finalize_success", "_finalize_success")
        )

    def _prepare_completed_progress(
        self, work: WorkT, result: BulkResult[ResultT], *, clear_inline_attempt_id: UUID | None = None
    ) -> _PreparedWorkUpdates:
        current, fields = self._prepare_progress(work, result, input_fields=self.input_fields)
        if batch_state(work.bulk_keys, current) is not BulkOutcomeState.COMPLETE:
            raise ValueError("bulk work cannot complete with unfinished members")
        self._finalize_applied(work, result)
        return _PreparedWorkUpdates(fields, clear_inline_attempt_id=clear_inline_attempt_id)

    def _prepare_success(self, work: WorkT, result: EffectAttempt) -> _PreparedWorkUpdates | None:
        require_fenced_settlement(work)
        if _is_bulk_progress_complete(work.bulk_keys, work.bulk_progress):
            return None
        attempt = locked_effect_attempt(result.pk)
        recorded = self.evidence_store.read_locked(attempt)
        if self.combine_completed_progress:
            clear_id = result.pk if self._can_clear_inline_attempt_with_completion() else None
            return self._prepare_completed_progress(work, recorded, clear_inline_attempt_id=clear_id)
        self._consume_evidence(work, attempt, recorded, completing=True)
        return None

    def _prepare_committed_success(
        self, work: WorkT, *, result: BulkResult[ResultT], attempt_id: UUID | None = None
    ) -> _PreparedWorkUpdates | None:
        require_fenced_settlement(work)
        if _is_bulk_progress_complete(work.bulk_keys, work.bulk_progress):
            return None
        clear_id = attempt_id if attempt_id is not None and self._can_clear_inline_attempt_with_completion() else None
        return self._prepare_completed_progress(work, result, clear_inline_attempt_id=clear_id)

    def finalize_success(self, work: WorkT, result: EffectAttempt, /) -> None:
        if (
            not _is_bulk_progress_complete(work.bulk_keys, work.bulk_progress)
            and batch_state(work.bulk_keys, self._progress(work)) is not BulkOutcomeState.COMPLETE
        ):
            raise ValueError("bulk work cannot complete with unfinished members")
        self.evidence_store.finish(result)
        self._wake_dependents(work)

    def _unconsumed_rejections(self, work: WorkT) -> list[EffectAttempt]:
        """This claim's NOT_APPLIED crossings whose members are not yet released for retry."""
        rejected = (
            attempts_for(work)
            .select_for_update()
            .filter(
                claim_token=work.fencing_token,
                desired_revision=work.desired_revision,
                outcome=EffectAttemptOutcome.NOT_APPLIED,
            )
        )
        return [attempt for attempt in rejected if not self.evidence_store.read(attempt).complete]

    def rejection_awaiting_settlement(self, work: WorkT) -> EffectAttempt | None:
        # Inline rounds may leave several settled rejections under one claim;
        # only one crossing can be open, so at most one still owes a decision.
        pending = [attempt for attempt in self._unconsumed_rejections(work) if attempt.rejection is not None]
        if len(pending) > 1:
            raise ValueError("a bulk claim has more than one unsettled rejection")
        return pending[0] if pending else None

    def _consume_rejections(self, work: WorkT) -> None:
        """Release a rejected crossing's unresolved members for retry and publish its consequence."""
        require_fenced_settlement(work)
        for attempt in self._unconsumed_rejections(work):
            recorded = self.evidence_store.read(attempt)
            resolved = BulkResult(
                items=tuple(
                    item.model_copy(update={"state": BulkOutcomeState.RETRYABLE})
                    if item.state is BulkOutcomeState.UNKNOWN
                    else item
                    for item in recorded.items
                )
            )
            self.evidence_store.record(attempt, resolved)
            self._consume_evidence(work, attempt, resolved)
            if attempt.rejection is not None:
                self.finalize_rejection(work, self.rejection_type.model_validate(attempt.rejection))

    def _finalize_retry(self, work: WorkT, error: Exception) -> None:
        if isinstance(error, EffectNotAppliedError):
            self._consume_rejections(work)
        super()._finalize_retry(work, error)

    def _finalize_terminal(self, work: WorkT, error: Exception) -> None:
        if isinstance(error, EffectNotAppliedError):
            self._consume_rejections(work)
        super()._finalize_terminal(work, error)

    def derivation_steps(self) -> tuple[RecoveryStep, ...]:
        steps = super().derivation_steps()
        if inherits_unchanged(type(self), DurableBulkExternalOperation, "observe_batch"):
            return steps
        observation = RecoveryStep.paged(
            RecoveryPhase.OBSERVATION,
            lambda: (
                self.model.objects.filter(state=DurableWorkState.UNKNOWN).order_by("pk").values_list("pk", flat=True)
            ),
            self.observe_uncertain_batch,
            size=self.policy.batch_size,
            key=self.observation_key,
        )
        return (observation, *steps)

    def observe_uncertain_batch(self, work_id: WorkId) -> int:
        """Record newly observed evidence; the evidence-settlement phase applies it."""
        work = self.model.objects.filter(pk=work_id, state=DurableWorkState.UNKNOWN).first()
        if work is None:
            return 0
        attempt = self.possible_effect_attempt(work)
        if attempt is None:
            return 0
        members = self.evidence_store.members(attempt)
        result = self.observe_batch(work, attempt, members)
        if result is None:
            return 0
        self.record_applied_effect_evidence(attempt, result)
        return 1

    def _settle_evidence_locked(self, work: WorkT, attempt: EffectAttempt, result: BulkResult[ResultT]) -> None:
        prepared = None
        if (
            self.combine_completed_progress
            and batch_state(work.bulk_keys, advance_progress(work.bulk_keys, self._progress(work), result))
            is BulkOutcomeState.COMPLETE
        ):
            prepared = finalize_under_fence(work, lambda row: self._prepare_completed_progress(row, result))
            state = BulkOutcomeState.COMPLETE
        else:
            state = finalize_under_fence(work, lambda row: self._consume_evidence(row, attempt, result))
        if state is BulkOutcomeState.UNKNOWN:
            unknown_locked_work(work, error_code="bulk_members_unknown", finalize=self._finalize_unknown)
        elif state is BulkOutcomeState.COMPLETE:
            settle_locked_work(
                work,
                revision=work.desired_revision,
                finalize=lambda row: self._finalize_success(row, attempt),
                prepared=prepared,
            )
        else:
            retry_locked_work(
                work,
                retry_at=database_now(),
                max_rearms=self.policy.max_rearms,
                retry_delay=self.retry_delay_for(work),
                error_code="bulk_members_rejected",
                finalize=lambda row: self._finalize_retry(row, BulkRetryNeeded("late definite rejection")),
            )


@dataclass(frozen=True)
class DurableBulkEffect[
    OwnerT: models.Model,
    WorkT: BulkEffectWork,
    ResultT: BaseModel,
    PayloadT = None,
](_BatchProgress[WorkT, ResultT], OwnedDurableWorkCapability[OwnerT, WorkT, BulkResult[ResultT]]):
    """One idempotent provider call per round for a fixed cohort, with no attempt or receipt rows.

    Use this only when resending a member the provider may already have applied
    is harmless, for example adding chat members or upserting users. A call
    whose outcome is uncertain raises any exception: the core retry policy then
    resends every member without a definite verdict. ``send_batch`` returns
    COMPLETE or RETRYABLE for each member it sent; a whole-call definite
    rejection is ``EffectNotAppliedError``, answered by ``on_batch_rejected``.
    """

    def __post_init__(self) -> None:
        super().__post_init__()
        self._check_declaration(
            input_fields=self.input_fields, bulk_policy=self.bulk_policy, lease_duration=self.policy.lease_duration
        )
        if not issubclass(self.model, BulkEffectWork) or self.model.requires_effect_evidence:
            raise TypeError("replay-safe bulk effects require BulkEffectWork without effect evidence")

    def _desired_work(self, *, owner: OwnerT, work: WorkT) -> WorkT:
        self._check_new_batch(work)
        return super()._desired_work(owner=owner, work=work)

    @abstractmethod
    def prepare_batch(self, work: WorkT, keys: tuple[str, ...]) -> PayloadT:
        """Build this round's request for the pending members, without provider I/O."""

    @abstractmethod
    def send_batch(self, work: WorkT, keys: tuple[str, ...], payload: PayloadT) -> BulkResult[ResultT]:
        """Make exactly one idempotent provider call; return COMPLETE or RETRYABLE for every key."""

    @abstractmethod
    def finalize_batch(self, work: WorkT, result: BulkResult[ResultT]) -> None:
        """Publish one call's member verdicts under Due's current fence."""

    def before_batch(self, work: WorkT) -> ContinueAfter | None:
        """Recheck product eligibility before every call; a pause spends no retry budget."""
        return None

    def on_batch_rejected(self, work: WorkT, rejection: EffectRejection) -> RejectionResponse | ContinueAfter:
        """Choose the response to a retryable whole-call rejection, e.g. pause until a rate-limit reset."""
        return RejectionResponse.RETRY_LATER

    def classify_error(self, error: Exception) -> WorkFailureDisposition:
        if isinstance(error, EffectNotAppliedError):
            return error.rejection.disposition
        return WorkFailureDisposition.RETRYABLE

    def apply(self, work: WorkT, context: WorkExecutionContext[WorkT]) -> BulkResult[ResultT] | ContinueAfter:
        continuation: ContinueAfter | None = None

        def step() -> BulkStep:
            nonlocal continuation
            continuation = self.before_batch(work)
            if continuation is not None:
                return BulkStep.STOP
            keys = self.pending_keys(work)
            payload = self.prepare_batch(work, keys)
            try:
                with context.external_call():
                    result = self.send_batch(work, keys, payload)
            except EffectNotAppliedError as rejected:
                if rejected.rejection.disposition is WorkFailureDisposition.TERMINAL:
                    raise
                if self.provider_retry_after(rejected) > timedelta(0):
                    raise
                response = self.on_batch_rejected(work, rejected.rejection)
                if response is RejectionResponse.RETRY_LATER:
                    raise
                continuation = response if isinstance(response, ContinueAfter) else self.before_batch(work)
                return BulkStep.STOP if continuation is not None else BulkStep.RETRY
            if {item.key for item in result.items} != set(keys) or len(result.items) != len(keys):
                raise ValueError("a replay-safe batch result must give exactly one verdict per sent member")
            if not result.complete:
                raise ValueError("replay-safe batches raise for uncertainty instead of returning UNKNOWN")
            with transaction.atomic():
                lock_work_owner(work)
                current = context.claim.locked_work()
                if current is None:
                    raise WorkOwnershipLost("bulk progress lost its claim; recovery resends pending members")
                state = finalize_under_fence(current, lambda row: self._commit_round(row, result))
            work.refresh_from_db()
            if state is BulkOutcomeState.COMPLETE:
                return BulkStep.STOP
            continuation = self.before_batch(work)
            return BulkStep.STOP if continuation is not None else BulkStep.RETRY

        def exhausted(reason: RetryLimit) -> None:
            raise BulkRetryNeeded(reason.value)

        run_bulk(
            step=step,
            ready=lambda: bool(self.pending_keys(work)),
            resume=lambda: renew_work(context.claim, lease_duration=context.lease_duration),
            exhausted=exhausted,
            policy=self.bulk_policy,
        )
        if continuation is not None:
            return continuation
        return self._progress(work)

    def _commit_round(self, work: WorkT, result: BulkResult[ResultT]) -> BulkOutcomeState:
        state = self._record_progress(work, result, input_fields=self.input_fields)
        self.finalize_batch(work, result)
        return state
