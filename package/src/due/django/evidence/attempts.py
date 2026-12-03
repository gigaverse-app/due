"""Durable external service-entry and outcome evidence.

See docs/architecture.md for Due's guarantees and integration boundaries.
"""

import json
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid7

from django.db import DEFAULT_DB_ALIAS, connection, transaction
from django.db.models import Count, Exists, OuterRef, Q, QuerySet
from pydantic import JsonValue

from due.django._overrides import inherits_unchanged
from due.django.identities import attempt_key_field
from due.django.models import (
    ACTIVE_WORK_STATES,
    DurableWork,
    DurableWorkState,
    EffectAttempt,
    EffectAttemptOutcome,
    RepairSettledBy,
)
from due.django.runtime import coordination
from due.django.runtime._sql import (
    EvidenceMode,
    hydrate_started_effect_attempt,
    insert_checked_attempt_sql,
    lock_attempt_work_sql,
    observe_outcome_sql,
    record_attempt_cte_sql,
    write_db_alias,
)
from due.django.runtime.coordination import (
    WorkClaim,
    WorkExecutionContext,
    WorkOwnershipLost,
    database_now,
    lock_work_owner,
    locked_row,
    require_autocommit,
)
from due.django.runtime.metrics import record_pending_effect_attempts
from due.django.runtime.settlement_writes import can_combine_saves
from due.errors import EffectNotAppliedError, EffectOutcomeUnknownError, EffectRejection

logger = logging.getLogger(__name__)


def locked_effect_attempt(attempt_id: UUID) -> EffectAttempt:
    """Read current evidence under its row lock without rebuilding a fixed ORM query.

    This is always a database read, never a cached row; see ``locked_row``.
    """
    attempt = locked_row(EffectAttempt.objects, {"pk": attempt_id}, subject="attempt")
    if attempt is None:
        raise EffectAttempt.DoesNotExist("the provider attempt no longer exists")
    return attempt


def attempts_for_model(model: type[DurableWork]) -> QuerySet[EffectAttempt]:
    """Typed model scope lets PostgreSQL use the matching sparse history/repair index.

    Model labels alone do not let the planner infer which key column is populated.
    Attempt creation enforces the model's native key; state and outcome remain caller policy.
    """
    return EffectAttempt.objects.filter(
        work_model=model._meta.label_lower, **{f"{attempt_key_field(model)}__isnull": False}
    )


def attempts_for(work: DurableWork) -> QuerySet[EffectAttempt]:
    """Library transition/test seam; application policy uses unsettled_work()."""
    return attempts_for_model(type(work)).filter(**{attempt_key_field(type(work)): work.pk})


def initial_import_work[WorkT: DurableWork](model: type[WorkT], work: WorkT) -> WorkT:
    """Lock a newly admitted occurrence for a one-time legacy history import."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("import uncertainty inside the owner/work recording transaction")
    if not isinstance(work, model):
        raise ValueError("work belongs to another capability")
    lock_work_owner(work)
    current = model.objects.select_for_update().get(pk=work.pk)
    if current.state != DurableWorkState.READY or current.attempt_count or attempts_for(current).exists():
        raise ValueError("legacy uncertainty can only initialize an unexecuted occurrence")
    if current.desired_revision < 1:
        raise ValueError("legacy import requires an admitted revision")
    return current


def import_unknown_effect_attempt[WorkT: DurableWork](
    model: type[WorkT], work: WorkT, *, prior_revision: bool = False
) -> WorkT:
    """Initialize legacy uncertainty, never rewrite a primitive-owned history."""
    current = initial_import_work(model, work)
    EffectAttempt.objects.create(
        work_model=model._meta.label_lower,
        **{attempt_key_field(model): current.pk},
        claim_token=current.fencing_token,
        # Revision zero precedes the first admitted document: an unknown old
        # payload is NOT an identical write of that document. Existing repair
        # selection must keep considering it after the current write succeeds.
        desired_revision=current.desired_revision - 1 if prior_revision else current.desired_revision,
        started_at=database_now(),
    )
    return current


def unsettled_work[WorkT: DurableWork](work: QuerySet[WorkT], *, strict: bool = False) -> QuerySet[WorkT]:
    """
    Select work that can still execute or has unresolved provider repair debt.

    Preserve the caller's owner/resource/universe scope. Evidence from ALL
    revisions counts: an old projection may still overwrite current state.
    UNKNOWN is an observation, not a settlement verdict; success of a later
    attempt does not prove that an earlier timed-out request finished.

    This is a database observation, not a lock or remote cancellation guarantee.
    A reuse gate must hold its application identity lock against new producers.
    Terminal failures without pending evidence are excluded; applications may
    independently require successful completion for their own product policy.
    """
    unresolved = Q(repair_pending=True)
    if strict:
        unresolved |= Q(outcome=EffectAttemptOutcome.UNKNOWN)
    pending = EffectAttempt.objects.filter(
        unresolved, work_model=work.model._meta.label_lower, **{attempt_key_field(work.model): OuterRef("pk")}
    )
    return work.filter(Q(state__in=ACTIVE_WORK_STATES) | Q(Exists(pending)))


def attempt_by_id(model: type[DurableWork], attempt_id: UUID) -> EffectAttempt:
    """
    Fetch one exact receipt identity, scoped to the capability's work model.

    Applications must also authorize the associated product owner before
    importing evidence. This lookup grants neither ownership nor replay.
    """
    return attempts_for_model(model).get(pk=attempt_id)


@contextmanager
def applied_effect_call[WorkT: DurableWork](context: WorkExecutionContext[WorkT]) -> Iterator[EffectAttempt]:
    """
    Record entry before I/O whose normal return proves application.

    Only EffectNotAppliedError proves rejection; every other interruption leaves
    UNKNOWN. Operations requiring a validated result receipt must instead use
    DurableExternalOperation's atomic receipt storage.
    """
    with context._effect_entry() as renew_for:
        attempt = record_effect_attempt(context.claim, renew_for=renew_for)
        try:
            yield attempt
        except EffectNotAppliedError:
            observe_effect_outcome(attempt, EffectAttemptOutcome.NOT_APPLIED)
            raise
        observe_effect_outcome(attempt, EffectAttemptOutcome.APPLIED)


def _cte_evidence_mode(model: type[DurableWork]) -> EvidenceMode | None:
    if not model.requires_effect_evidence:
        return "none"
    if not inherits_unchanged(model, DurableWork, "has_possible_effect"):
        return None
    method = model._possible_effect_attempts
    if method is DurableWork._possible_effect_attempts:
        return "scalar"
    if getattr(method, "__qualname__", None) == "BulkExternalOperationWork._possible_effect_attempts":
        return "bulk"
    return None


def _record_effect_attempt_cte[WorkT: DurableWork](
    claim: WorkClaim[WorkT],
    *,
    renew_for: timedelta | None,
    receipt_obj: JsonValue,
    expected_progress: object | None,
    expected_keys: object | None,
    check_progress: bool,
) -> EffectAttempt | None:
    """Fast static-SQL pre-call attempt recording; returns None to fall back.

    Work requiring existing-evidence checks runs the lock and evidence-checked
    insert as two statements inside one transaction so PostgreSQL READ COMMITTED
    acquires a fresh post-lock snapshot after any lock wait.
    """
    model = claim.model
    alias = write_db_alias(model)
    if (
        coordination._read_database_clock is not coordination._default_read_database_clock
        or not can_combine_saves(model)
        or not can_combine_saves(EffectAttempt)
        or alias != DEFAULT_DB_ALIAS
        or write_db_alias(EffectAttempt) != DEFAULT_DB_ALIAS
    ):
        return None
    evidence_mode = _cte_evidence_mode(model)
    if evidence_mode is None:
        return None

    renew = renew_for is not None
    key_field = attempt_key_field(model)
    stored = claim.uncommitted
    state = DurableWorkState.CLAIMED.value if stored is None else stored.state
    token = claim.token if stored is None else stored.token
    work_model_label = model._meta.label_lower
    attempt_id = uuid7()
    work_id_val = claim.work_id if key_field == "work_id" else None
    work_uuid_val = claim.work_id if key_field == "work_uuid" else None
    receipt_json = None if receipt_obj is None else json.dumps(receipt_obj)

    if evidence_mode == "none":
        sql = record_attempt_cte_sql(model, alias, EffectAttempt._meta.db_table, key_field, check_progress, renew=renew)
        params: list[Any] = [renew_for] if renew else []
        params.extend((claim.work_id, state, token, claim.desired_revision))
        if check_progress:
            params.append(json.dumps(expected_progress))
            params.append(json.dumps(expected_keys))
        params.extend(
            (
                attempt_id,
                work_model_label,
                work_id_val,
                work_uuid_val,
                claim.token,
                claim.desired_revision,
                receipt_json,
            )
        )
        with transaction.atomic() if renew else nullcontext():
            with connection.cursor() as cursor:
                cursor.execute(sql, params)
                row = cursor.fetchone()
            assert row is not None
            locked_cnt, lease_ok, progress_ok, inserted_id, started_at = row
            if not locked_cnt or not lease_ok:
                raise WorkOwnershipLost("provider attempt requires the captured current claim")
            if not progress_ok:
                if renew:
                    transaction.set_rollback(True)
                return None
        assert inserted_id is not None and isinstance(started_at, datetime)
        return hydrate_started_effect_attempt(
            attempt_id=inserted_id,
            work_model=work_model_label,
            key_field=key_field,
            work_identity=claim.work_id,
            claim_token=claim.token,
            desired_revision=claim.desired_revision,
            receipt=receipt_obj,
            started_at=started_at,
            alias=alias,
        )

    lock_sql = lock_attempt_work_sql(model, alias, check_progress, renew=renew)
    lock_params: list[Any]
    if renew:
        lock_params = [renew_for, claim.work_id, state, token, claim.desired_revision]
        if check_progress:
            lock_params.append(json.dumps(expected_progress))
            lock_params.append(json.dumps(expected_keys))
    else:
        lock_params = []
        if check_progress:
            lock_params.append(json.dumps(expected_progress))
            lock_params.append(json.dumps(expected_keys))
        lock_params.extend((claim.work_id, state, token, claim.desired_revision))

    insert_sql = insert_checked_attempt_sql(alias, EffectAttempt._meta.db_table, key_field, evidence_mode)
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(lock_sql, lock_params)
            locked = cursor.fetchone()
            if locked is None:
                raise WorkOwnershipLost("provider attempt requires the captured current claim")
            lease_expires_at, progress_ok = locked
            if not progress_ok:
                transaction.set_rollback(True)
                return None
            if lease_expires_at is None:
                raise WorkOwnershipLost("provider attempt requires the captured current claim")
            cursor.execute(
                insert_sql,
                (
                    work_model_label,
                    claim.work_id,
                    attempt_id,
                    work_model_label,
                    work_id_val,
                    work_uuid_val,
                    claim.token,
                    claim.desired_revision,
                    receipt_json,
                    lease_expires_at,
                ),
            )
            inserted = cursor.fetchone()
        assert inserted is not None
        has_possible, inserted_id, started_at = inserted
        if has_possible:
            raise EffectOutcomeUnknownError("this occurrence already has a possible or applied provider attempt")
        if inserted_id is None:
            raise WorkOwnershipLost("provider attempt requires the captured current claim")
    assert isinstance(started_at, datetime)
    return hydrate_started_effect_attempt(
        attempt_id=inserted_id,
        work_model=work_model_label,
        key_field=key_field,
        work_identity=claim.work_id,
        claim_token=claim.token,
        desired_revision=claim.desired_revision,
        receipt=receipt_obj,
        started_at=started_at,
        alias=alias,
    )


def record_effect_attempt[WorkT: DurableWork](
    claim: WorkClaim[WorkT],
    *,
    renew_for: timedelta | None = None,
    before_commit: Callable[[WorkT, EffectAttempt], None] | None = None,
    initial_receipt: Callable[[WorkT], JsonValue] | None = None,
    _precomputed_receipt: JsonValue = None,
    _expected_progress: object | None = None,
    _expected_keys: object | None = None,
    _check_progress: bool = False,
) -> EffectAttempt:
    """Commit an UNKNOWN attempt under the current fence, before external I/O."""
    require_autocommit()
    if before_commit is None and (initial_receipt is None or _check_progress):
        fast = _record_effect_attempt_cte(
            claim,
            renew_for=renew_for,
            receipt_obj=_precomputed_receipt,
            expected_progress=_expected_progress,
            expected_keys=_expected_keys,
            check_progress=_check_progress,
        )
        if fast is not None:
            return fast

    with transaction.atomic():
        if before_commit is not None:
            lock_work_owner(claim.work)
        current = claim.locked_work(renew_for=renew_for)
        # The lease can expire while SELECT FOR UPDATE waits. Sample the
        # authoritative clock only after acquiring the row, and use that same
        # instant for this attempt's start inside the protected transaction.
        # Built-in scalar and bulk policies share their existing query with
        # this clock read. Adopter overrides retain their method and call order.
        evidence = None
        if (
            current is not None
            and current.requires_effect_evidence
            and inherits_unchanged(type(current), DurableWork, "has_possible_effect")
        ):
            evidence = current._possible_effect_attempts()
        started_at, possible = coordination._read_database_clock(evidence)
        if current is None or current.lease_expires_at is None or current.lease_expires_at <= started_at:
            raise WorkOwnershipLost("provider attempt requires the captured current claim")
        if current.requires_effect_evidence and (current.has_possible_effect() if possible is None else possible):
            raise EffectOutcomeUnknownError("this occurrence already has a possible or applied provider attempt")
        attempt = EffectAttempt.objects.create(
            work_model=claim.model._meta.label_lower,
            **{attempt_key_field(claim.model): claim.work_id},
            claim_token=claim.token,
            desired_revision=claim.desired_revision,
            started_at=started_at,
            receipt=initial_receipt(current) if initial_receipt is not None else None,
        )
        if before_commit is not None:
            before_commit(current, attempt)
        return attempt


def observe_effect_outcome(attempt: EffectAttempt, outcome: EffectAttemptOutcome) -> None:
    """
    Accept a definite receipt for this exact attempt, even after fence loss.

    No product state is published here. Contradictory definite receipts fail
    closed; recording the same observation twice is harmless.
    """
    if outcome is EffectAttemptOutcome.UNKNOWN:
        raise ValueError("an observation must provide definite evidence")
    alias = write_db_alias(EffectAttempt)
    if can_combine_saves(EffectAttempt) and not connection.in_atomic_block and alias == DEFAULT_DB_ALIAS:
        use_now, observed_at = coordination._resolve_statement_clock(database_now)
        if use_now or observed_at is not None:
            repair_pending = outcome is EffectAttemptOutcome.APPLIED
            settled_by = RepairSettledBy.RECEIPT.value if not repair_pending else ""
            sql = observe_outcome_sql(alias, EffectAttempt._meta.db_table, use_now)
            params: list[Any]
            if use_now:
                params = [outcome.value, repair_pending, settled_by, attempt.pk]
            else:
                params = [outcome.value, observed_at, repair_pending, settled_by, attempt.pk]
            with connection.cursor() as cursor:
                cursor.execute(sql, params)
                if cursor.rowcount == 1:
                    return
    with transaction.atomic():
        current = locked_effect_attempt(attempt.pk)
        observe_locked_effect_outcome(current, outcome)


def observe_locked_effect_outcome(
    current: EffectAttempt,
    outcome: EffectAttemptOutcome,
    *,
    rejection: EffectRejection | None = None,
    extra_fields: tuple[str, ...] = (),
) -> None:
    """Internal transition for a freshly SELECT FOR UPDATE locked attempt.

    The caller owns the transaction and lock, and must not pass a snapshot from
    an earlier transaction. Keep acceptance in that transaction so the receipt,
    rejection policy, and outcome either all commit or all roll back. A typed
    rejection shares the outcome write; identical observations need no write.
    extra_fields lets the locked inline store include changed receipt fields
    in this same save, after the ordinary contradiction checks.
    """
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("evidence acceptance requires the attempt lock transaction")
    if outcome is EffectAttemptOutcome.UNKNOWN:
        raise ValueError("an observation must provide definite evidence")
    if current.outcome not in (EffectAttemptOutcome.UNKNOWN, outcome):
        raise ValueError("provider evidence contradicts a previous definite outcome")
    fields: list[str] = list(extra_fields)
    if rejection is not None:
        if outcome is not EffectAttemptOutcome.NOT_APPLIED:
            raise ValueError("a rejection requires definite nonapplication")
        payload = rejection.model_dump(mode="json")
        if current.rejection is not None and current.rejection != payload:
            raise ValueError("rejection contradicts earlier evidence for this attempt")
        if current.rejection != payload:
            current.rejection = payload
            fields.append("rejection")
    if current.outcome != outcome:
        current.outcome = outcome
        # Django 6 returns expression values from PostgreSQL's UPDATE. Keep
        # this timestamp in the outcome write, with no preceding clock read.
        current.observed_at = cast(datetime, coordination._database_statement_clock())
        current.repair_pending = outcome is EffectAttemptOutcome.APPLIED
        current.repair_settled_by = RepairSettledBy.RECEIPT if not current.repair_pending else ""
        fields.extend(["outcome", "observed_at", "repair_pending", "repair_settled_by"])
    if fields:
        # Persist policy and replay permission in the same locked-row UPDATE.
        # Enriching legacy NOT_APPLIED evidence preserves its observation time.
        current.save(update_fields=fields)


def resolve_confirmed_attempts(model: type[DurableWork], *, batch_size: int) -> int:
    """
    Settle late APPLIED receipts for an already-applied identical revision.

    Scheduled actions and projections need no further I/O for these receipts.
    UNKNOWN and older revisions remain unresolved; success of another attempt
    does not prove those requests finished. See the guide's provider evidence
    and composition section for the distinction from pruning.
    """
    identical = model.objects.filter(
        pk=OuterRef(attempt_key_field(model)),
        state=DurableWorkState.SUCCEEDED,
        desired_revision=OuterRef("desired_revision"),
        applied_revision=OuterRef("desired_revision"),
    )
    resolved = list(
        attempts_for_model(model)
        .filter(
            outcome=EffectAttemptOutcome.APPLIED,
            repair_pending=True,
        )
        .filter(Exists(identical))
        .order_by("observed_at", "pk")
        .values_list("pk", flat=True)[:batch_size]
    )
    EffectAttempt.objects.filter(pk__in=resolved).update(
        repair_pending=False, repair_settled_by=RepairSettledBy.RECEIPT
    )
    return len(resolved)


def prune_resolved_attempts(
    model: type[DurableWork], *, before: datetime, batch_size: int, keep_started_evidence: bool = False
) -> int:
    """
    Remove old resolved receipts; unsettled evidence always survives.

    Scheduled actions keep one admission witness per revision, because their
    cancellation/replacement contract must still answer ALREADY_STARTED after
    compaction. Covered UNKNOWN has no observed_at; a later definite APPLIED
    receipt supplies its conservative retention clock without inventing one.
    Provider operations must not call this: their receipts authorize settlement
    and their admission history prevents a duplicate irreversible occurrence.
    """
    later = EffectAttempt.objects.filter(
        work_model=model._meta.label_lower,
        **{attempt_key_field(model): OuterRef(attempt_key_field(model))},
        desired_revision=OuterRef("desired_revision"),
    ).filter(Q(started_at__gt=OuterRef("started_at")) | Q(started_at=OuterRef("started_at"), pk__gt=OuterRef("pk")))
    covered_before = later.filter(outcome=EffectAttemptOutcome.APPLIED, repair_pending=False, observed_at__lt=before)
    candidates = (
        attempts_for_model(model)
        # Inline provider receipts are retained even if a caller accidentally
        # invokes generic attempt compaction for an evidence-required operation.
        .filter(repair_pending=False, receipt__isnull=True)
        # Policy-settled UNKNOWN stays as operator evidence, never a receipt.
        .exclude(repair_settled_by__in=(RepairSettledBy.POLICY_WINDOW, RepairSettledBy.TARGET_RETIRED))
        .filter(Q(observed_at__lt=before) | (Q(outcome=EffectAttemptOutcome.UNKNOWN) & Q(Exists(covered_before))))
    )
    if keep_started_evidence:
        candidates = candidates.filter(
            Q(outcome=EffectAttemptOutcome.NOT_APPLIED)
            | Q(Exists(later.exclude(outcome=EffectAttemptOutcome.NOT_APPLIED)))
        )
    page = list(candidates.order_by("observed_at", "pk").values_list("pk", flat=True)[:batch_size])
    count, _ = EffectAttempt.objects.filter(pk__in=page, repair_pending=False, receipt__isnull=True).delete()
    return count


def expire_repair_window(model: type[DurableWork], *, window: timedelta | None, batch_size: int) -> int:
    """Stop bounded repair by policy; preserve UNKNOWN as evidence, never as a receipt."""
    if window is None:
        return 0
    if model.requires_effect_evidence:
        raise ValueError("non-repeatable operation evidence must never expire")
    from due.django.runtime.metrics import record_repair_expired

    with transaction.atomic():
        page = list(
            attempts_for_model(model)
            .select_for_update(skip_locked=True)
            .filter(
                outcome=EffectAttemptOutcome.UNKNOWN,
                repair_pending=True,
                started_at__lt=database_now() - window,
            )
            .order_by("started_at", "pk")[:batch_size]
        )
        EffectAttempt.objects.filter(pk__in=[attempt.pk for attempt in page]).update(
            repair_pending=False, repair_settled_by=RepairSettledBy.POLICY_WINDOW
        )
    for attempt in page:
        record_repair_expired(model._meta.label_lower)
        logger.warning(
            "Durable repair window expired: effect=%s work_id=%s attempt_id=%s revision=%s",
            model._meta.label_lower,
            attempt.work_identity,
            attempt.pk,
            attempt.desired_revision,
        )
    return len(page)


def retire_repair_for_gone_target(work: DurableWork) -> int:
    """
    Settle this work's older-revision repair debt: its provider target is gone.

    Only for repeatable projections, and only on definitive provider evidence that
    the captured target no longer exists. An escaped older write cannot change a
    target that is gone, so nothing remains to repair. UNKNOWN stays UNKNOWN as
    evidence; a later definite receipt restores ordinary receipt-based repair.
    """
    if type(work).requires_effect_evidence:
        raise ValueError("non-repeatable operation evidence must never be retired")
    from due.django.runtime.metrics import record_repair_retired

    label = type(work)._meta.label_lower
    retired = (
        attempts_for(work)
        .filter(repair_pending=True, desired_revision__lt=work.desired_revision)
        .update(repair_pending=False, repair_settled_by=RepairSettledBy.TARGET_RETIRED)
    )
    if retired:
        record_repair_retired(label, retired)
        logger.warning(
            "Durable repair retired, provider target gone: effect=%s work_id=%s attempts=%s revision=%s",
            label,
            work.pk,
            retired,
            work.desired_revision,
        )
    return retired


def unknown_effect_attempts(model: type[DurableWork]) -> QuerySet[EffectAttempt]:
    """Operator inspection, including policy-expired evidence; never permission to replay."""
    return attempts_for_model(model).filter(outcome=EffectAttemptOutcome.UNKNOWN)


def publish_pending_attempt_census(model: type[DurableWork]) -> None:
    """Count this capability's unsettled evidence, excluding retained history."""
    counts = {
        row["outcome"]: row["count"]
        for row in attempts_for_model(model).filter(repair_pending=True).values("outcome").annotate(count=Count("pk"))
    }
    for outcome in EffectAttemptOutcome:
        record_pending_effect_attempts(model._meta.label_lower, outcome, counts.get(outcome, 0))
