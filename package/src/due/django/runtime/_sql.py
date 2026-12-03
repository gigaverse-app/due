"""Cached static SQL templates and direct model hydration for hot coordination paths.

Every query template is built strictly from Django model metadata and bound
parameters, never from domain values. Keeping hot-path SQL static also lets
psycopg3 prepare and reuse server-side plans without re-parsing or re-planning.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from typing import Any, Literal, cast
from uuid import UUID

from django.db import connections, models, router
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models.functions import Now
from django.db.models.signals import post_init, pre_init

from due.django.models import DurableWorkState, EffectAttempt, EffectAttemptOutcome
from due.django.runtime.counters import CLAIM_COUNTER_CEILING

EvidenceMode = Literal["none", "scalar", "bulk"]
_MODEL_FROM_DB = getattr(models.Model.from_db, "__func__", None)
_MODEL_INIT = models.Model.__init__
_FETCH_ONE = getattr(models, "FETCH_ONE", None)


def write_db_alias(model: type[models.Model]) -> str:
    """Return Django's write-routed database alias without consulting db_for_read."""
    return router.db_for_write(model)


def has_standard_model_loader(model: type[models.Model]) -> bool:
    """True when model uses Django's default loader without custom hooks or init signals."""
    return (
        getattr(model.from_db, "__func__", None) is _MODEL_FROM_DB
        and model.__init__ is _MODEL_INIT
        and not pre_init.has_listeners(model)
        and not post_init.has_listeners(model)
    )


@dataclass(frozen=True, slots=True)
class ModelSqlMeta:
    """Cached SQL metadata and field converters for one concrete model on one DB alias."""

    table: str
    pk_column: str
    pk_field: models.Field[Any, Any]
    attnames: tuple[str, ...]
    columns: tuple[str, ...]
    columns_sql: str
    qualified_columns_sql: str
    converters: tuple[tuple[int, Any, tuple[Callable[..., Any], ...]], ...]
    fields_by_name: dict[str, models.Field[Any, Any]]
    quoted_columns_by_name: dict[str, str]
    db_types_by_name: dict[str, str]


@cache
def model_sql_meta(model: type[models.Model], alias: str) -> ModelSqlMeta:
    db = connections[alias]
    quote = db.ops.quote_name
    table = quote(model._meta.db_table)
    pk_field = model._meta.pk
    assert isinstance(pk_field, models.Field)
    pk_column = quote(cast(str, pk_field.column))

    concrete = tuple(model._meta.concrete_fields)
    attnames = tuple(field.attname for field in concrete)
    columns = tuple(quote(cast(str, field.column)) for field in concrete)
    columns_sql = ", ".join(columns)
    qualified_columns_sql = ", ".join(f"{table}.{col}" for col in columns)

    converters: list[tuple[int, Any, tuple[Callable[..., Any], ...]]] = []
    fields_by_name: dict[str, models.Field[Any, Any]] = {"pk": pk_field}
    quoted_columns_by_name: dict[str, str] = {"pk": pk_column}
    db_types_by_name: dict[str, str] = {}

    for idx, field in enumerate(concrete):
        col_expr = field.get_col(model._meta.db_table)
        field_convs = tuple(field.get_db_converters(db)) + tuple(db.ops.get_db_converters(col_expr))
        if field_convs:
            converters.append((idx, col_expr, field_convs))
        quoted_col = columns[idx]
        fields_by_name[field.name] = field
        quoted_columns_by_name[field.name] = quoted_col
        if field.attname != field.name:
            fields_by_name[field.attname] = field
            quoted_columns_by_name[field.attname] = quoted_col
        db_type = field.db_type(db)
        if db_type is not None:
            db_types_by_name[field.name] = db_type
            if field.attname != field.name:
                db_types_by_name[field.attname] = db_type

    return ModelSqlMeta(
        table=table,
        pk_column=pk_column,
        pk_field=pk_field,
        attnames=attnames,
        columns=columns,
        columns_sql=columns_sql,
        qualified_columns_sql=qualified_columns_sql,
        converters=tuple(converters),
        fields_by_name=fields_by_name,
        quoted_columns_by_name=quoted_columns_by_name,
        db_types_by_name=db_types_by_name,
    )


def hydrate_row[RowT: models.Model](
    model: type[RowT], db: BaseDatabaseWrapper, row: tuple[Any, ...], alias: str
) -> RowT:
    """Construct a model instance from a DB row, running Django field converters and from_db."""
    meta = model_sql_meta(model, alias)
    values: Sequence[Any]
    if not meta.converters:
        values = row
    else:
        converted = list(row)
        for idx, col_expr, convs in meta.converters:
            value = converted[idx]
            for converter in convs:
                value = converter(value, col_expr, db)
            converted[idx] = value
        values = converted
    if _FETCH_ONE is not None:
        return cast(RowT, cast(Any, model.from_db)(alias, meta.attnames, values, fetch_mode=_FETCH_ONE))
    return model.from_db(alias, meta.attnames, values)


def hydrate_started_effect_attempt(
    *,
    attempt_id: UUID,
    work_model: str,
    key_field: str,
    work_identity: object,
    claim_token: UUID,
    desired_revision: int,
    receipt: Any,
    started_at: datetime,
    alias: str,
) -> EffectAttempt:
    """Hydrate an in-memory UNKNOWN EffectAttempt just inserted by static SQL."""
    attempt = EffectAttempt(
        id=attempt_id,
        work_model=work_model,
        work_id=work_identity if key_field == "work_id" else None,
        work_uuid=work_identity if key_field == "work_uuid" else None,
        claim_token=claim_token,
        desired_revision=desired_revision,
        outcome=EffectAttemptOutcome.UNKNOWN,
        rejection=None,
        receipt=receipt,
        receipt_pending=False,
        started_at=started_at,
        observed_at=None,
        repair_pending=True,
        repair_settled_by="",
    )
    attempt._state.adding = False
    attempt._state.db = alias
    return attempt


@cache
def locked_row_sql(model: type[models.Model], alias: str, field_names: tuple[str, ...]) -> str:
    meta = model_sql_meta(model, alias)
    predicates = " AND ".join(f"{meta.quoted_columns_by_name[name]} = %s" for name in field_names)
    return f"SELECT {meta.columns_sql} FROM {meta.table} WHERE {predicates} FOR UPDATE"


@cache
def claim_work_sql(model: type[models.Model], alias: str, has_expected_revision: bool, use_now: bool) -> str:
    meta = model_sql_meta(model, alias)
    c = meta.quoted_columns_by_name
    lease_expr = "STATEMENT_TIMESTAMP() + %s::interval" if use_now else "%s"
    updated_expr = "STATEMENT_TIMESTAMP()" if use_now else "%s"
    avail_expr = "STATEMENT_TIMESTAMP()" if use_now else "%s"
    rev_pred = f" AND {c['desired_revision']} = %s" if has_expected_revision else ""
    ceiling = CLAIM_COUNTER_CEILING
    return (
        f"UPDATE {meta.table} SET "
        f"{c['state']} = %s, "
        f"{c['fencing_token']} = %s, "
        f"{c['claim_generation']} = CASE WHEN {c['claim_generation']} < {ceiling} "
        f"THEN {c['claim_generation']} + 1 ELSE {ceiling} END, "
        f"{c['attempt_count']} = CASE WHEN {c['attempt_count']} < {ceiling} "
        f"THEN {c['attempt_count']} + 1 ELSE {ceiling} END, "
        f"{c['lease_expires_at']} = {lease_expr}, "
        f"{c['last_error_code']} = '', "
        f"{c['updated_at']} = {updated_expr} "
        f"WHERE {meta.pk_column} = %s "
        f"AND {c['state']} IN ('{DurableWorkState.READY.value}', '{DurableWorkState.RETRYABLE.value}') "
        f"AND {c['available_at']} <= {avail_expr}"
        f"{rev_pred} "
        f"RETURNING {meta.columns_sql}"
    )


def claim_work_eligible_sql(model: type[models.Model], alias: str, candidate_sql: str, use_now: bool) -> str:
    meta = model_sql_meta(model, alias)
    c = meta.quoted_columns_by_name
    t = meta.table
    lease_expr = "STATEMENT_TIMESTAMP() + %s::interval" if use_now else "%s"
    updated_expr = "STATEMENT_TIMESTAMP()" if use_now else "%s"
    ceiling = CLAIM_COUNTER_CEILING
    return (
        f"WITH candidate (pk) AS ({candidate_sql} FOR UPDATE OF {t}) "
        f"UPDATE {t} SET "
        f"{c['state']} = %s, "
        f"{c['fencing_token']} = %s, "
        f"{c['claim_generation']} = CASE WHEN {t}.{c['claim_generation']} < {ceiling} "
        f"THEN {t}.{c['claim_generation']} + 1 ELSE {ceiling} END, "
        f"{c['attempt_count']} = CASE WHEN {t}.{c['attempt_count']} < {ceiling} "
        f"THEN {t}.{c['attempt_count']} + 1 ELSE {ceiling} END, "
        f"{c['lease_expires_at']} = {lease_expr}, "
        f"{c['last_error_code']} = '', "
        f"{c['updated_at']} = {updated_expr} "
        f"FROM candidate "
        f"WHERE {t}.{meta.pk_column} = candidate.pk "
        f"RETURNING {meta.qualified_columns_sql}"
    )


@cache
def accept_delivery_sql(model: type[models.Model], alias: str, has_expected_revision: bool, use_now: bool) -> str:
    meta = model_sql_meta(model, alias)
    c = meta.quoted_columns_by_name
    lease_expr = "STATEMENT_TIMESTAMP() + %s::interval" if use_now else "%s"
    updated_expr = "STATEMENT_TIMESTAMP()" if use_now else "%s"
    rev_pred = f" AND {c['desired_revision']} = %s" if has_expected_revision else ""
    return (
        f"UPDATE {meta.table} SET "
        f"{c['state']} = '{DurableWorkState.CLAIMED.value}', "
        f"{c['lease_expires_at']} = {lease_expr}, "
        f"{c['updated_at']} = {updated_expr} "
        f"WHERE {meta.pk_column} = %s "
        f"AND {c['state']} = '{DurableWorkState.QUEUED.value}' "
        f"AND {c['fencing_token']} = %s"
        f"{rev_pred} "
        f"RETURNING {meta.columns_sql}"
    )


def accept_delivery_eligible_sql(model: type[models.Model], alias: str, candidate_sql: str, use_now: bool) -> str:
    meta = model_sql_meta(model, alias)
    c = meta.quoted_columns_by_name
    t = meta.table
    lease_expr = "STATEMENT_TIMESTAMP() + %s::interval" if use_now else "%s"
    updated_expr = "STATEMENT_TIMESTAMP()" if use_now else "%s"
    return (
        f"WITH candidate (pk) AS ({candidate_sql} FOR UPDATE OF {t}) "
        f"UPDATE {t} SET "
        f"{c['state']} = '{DurableWorkState.CLAIMED.value}', "
        f"{c['lease_expires_at']} = {lease_expr}, "
        f"{c['updated_at']} = {updated_expr} "
        f"FROM candidate "
        f"WHERE {t}.{meta.pk_column} = candidate.pk "
        f"RETURNING {meta.qualified_columns_sql}"
    )


@cache
def renew_work_sql(model: type[models.Model], alias: str, use_now: bool) -> str:
    meta = model_sql_meta(model, alias)
    c = meta.quoted_columns_by_name
    lease_expr = "STATEMENT_TIMESTAMP() + %s::interval" if use_now else "%s"
    updated_expr = "STATEMENT_TIMESTAMP()" if use_now else "%s"
    return (
        f"UPDATE {meta.table} SET "
        f"{c['lease_expires_at']} = {lease_expr}, "
        f"{c['updated_at']} = {updated_expr} "
        f"WHERE {meta.pk_column} = %s "
        f"AND {c['state']} = %s "
        f"AND {c['fencing_token']} = %s "
        f"AND {c['desired_revision']} = %s"
    )


def _possible_evidence_sql(evidence_mode: EvidenceMode, ea_table: str, ea_key: str, work_expr: str) -> str:
    not_applied = EffectAttemptOutcome.NOT_APPLIED.value
    applied = EffectAttemptOutcome.APPLIED.value
    if evidence_mode == "none":
        return "FALSE"
    if evidence_mode == "scalar":
        return (
            f"EXISTS (SELECT 1 FROM {ea_table} ea "
            f'WHERE ea."work_model" = %s AND ea.{ea_key} = {work_expr} '
            f"AND ea.{ea_key} IS NOT NULL AND ea.\"outcome\" <> '{not_applied}')"
        )
    return (
        f"EXISTS (SELECT 1 FROM {ea_table} ea "
        f'WHERE ea."work_model" = %s AND ea.{ea_key} = {work_expr} '
        f"AND ea.{ea_key} IS NOT NULL AND ea.\"outcome\" <> '{not_applied}' "
        f'AND (ea."outcome" <> \'{applied}\' OR ea."repair_pending"))'
    )


@cache
def record_attempt_cte_sql(
    model: type[models.Model],
    alias: str,
    attempt_table: str,
    key_column: str,
    check_progress: bool,
    renew: bool = False,
) -> str:
    """Single-statement CTE for work without existing-evidence checks (evidence_mode='none')."""
    meta = model_sql_meta(model, alias)
    db = connections[alias]
    quote = db.ops.quote_name
    c = meta.quoted_columns_by_name
    ea_table = quote(attempt_table)

    locked_cols = f"{meta.pk_column}, {c['lease_expires_at']}"
    progress_expr = "TRUE"
    if check_progress:
        progress_col = c["bulk_progress"]
        keys_col = c["bulk_keys"]
        locked_cols = f"{locked_cols}, {progress_col}, {keys_col}"
        progress_expr = f"(locked.{progress_col} = %s::jsonb AND locked.{keys_col} = %s::jsonb)"

    if renew:
        lock_cte = (
            f"UPDATE {meta.table} SET "
            f"{c['lease_expires_at']} = STATEMENT_TIMESTAMP() + %s::interval, "
            f"{c['updated_at']} = STATEMENT_TIMESTAMP() "
            f"WHERE {meta.pk_column} = %s AND {c['state']} = %s "
            f"AND {c['fencing_token']} = %s AND {c['desired_revision']} = %s "
            f"RETURNING {locked_cols}"
        )
    else:
        lock_cte = (
            f"SELECT {locked_cols} FROM {meta.table} "
            f"WHERE {meta.pk_column} = %s AND {c['state']} = %s "
            f"AND {c['fencing_token']} = %s AND {c['desired_revision']} = %s "
            f"FOR UPDATE"
        )

    unknown = EffectAttemptOutcome.UNKNOWN.value
    return (
        f"WITH locked AS MATERIALIZED ({lock_cte}), "
        f"checked AS MATERIALIZED ("
        f"SELECT (locked.{c['lease_expires_at']} IS NOT NULL AND locked.{c['lease_expires_at']} > clk.started_at) AS lease_ok, "
        f"clk.started_at, "
        f"{progress_expr} AS progress_ok "
        f"FROM locked CROSS JOIN LATERAL (SELECT clock_timestamp() AS started_at) AS clk), "
        f"inserted AS ("
        f'INSERT INTO {ea_table} ("id", "work_model", "work_id", "work_uuid", '
        f'"claim_token", "desired_revision", "outcome", "rejection", "receipt", '
        f'"receipt_pending", "started_at", "observed_at", "repair_pending", "repair_settled_by") '
        f"SELECT %s, %s, %s, %s, %s, %s, '{unknown}', NULL, %s::jsonb, false, "
        f"checked.started_at, NULL, true, '' "
        f"FROM checked WHERE checked.lease_ok AND checked.progress_ok "
        f'RETURNING "id", "started_at") '
        f"SELECT "
        f"(SELECT COUNT(*) FROM checked), "
        f"(SELECT lease_ok FROM checked LIMIT 1), "
        f"(SELECT progress_ok FROM checked LIMIT 1), "
        f'(SELECT "id" FROM inserted LIMIT 1), '
        f'(SELECT "started_at" FROM inserted LIMIT 1)'
    )


@cache
def lock_attempt_work_sql(model: type[models.Model], alias: str, check_progress: bool, renew: bool = False) -> str:
    """Lock the fenced work row (optionally renewing its lease) and return lease_expires_at and optional bulk state."""
    meta = model_sql_meta(model, alias)
    c = meta.quoted_columns_by_name
    if check_progress:
        return_cols = f"{c['lease_expires_at']}, {c['bulk_progress']}, {c['bulk_keys']}"
    else:
        return_cols = f"{c['lease_expires_at']}"
    if renew:
        return (
            f"UPDATE {meta.table} SET "
            f"{c['lease_expires_at']} = STATEMENT_TIMESTAMP() + %s::interval, "
            f"{c['updated_at']} = STATEMENT_TIMESTAMP() "
            f"WHERE {meta.pk_column} = %s AND {c['state']} = %s "
            f"AND {c['fencing_token']} = %s AND {c['desired_revision']} = %s "
            f"RETURNING {return_cols}"
        )
    return (
        f"SELECT {return_cols} FROM {meta.table} "
        f"WHERE {meta.pk_column} = %s AND {c['state']} = %s "
        f"AND {c['fencing_token']} = %s AND {c['desired_revision']} = %s "
        f"FOR UPDATE"
    )


@cache
def insert_checked_attempt_sql(
    alias: str,
    attempt_table: str,
    key_column: str,
    evidence_mode: EvidenceMode,
) -> str:
    """Post-lock fresh-snapshot check for blocking evidence and insert of UNKNOWN EffectAttempt."""
    quote = connections[alias].ops.quote_name
    ea_table = quote(attempt_table)
    ea_key = quote(key_column)
    possible_expr = _possible_evidence_sql(evidence_mode, ea_table, ea_key, "%s")
    unknown = EffectAttemptOutcome.UNKNOWN.value
    return (
        f"WITH checked AS MATERIALIZED ("
        f"SELECT clock_timestamp() AS started_at, {possible_expr} AS has_possible"
        f"), inserted AS ("
        f'INSERT INTO {ea_table} ("id", "work_model", "work_id", "work_uuid", '
        f'"claim_token", "desired_revision", "outcome", "rejection", "receipt", '
        f'"receipt_pending", "started_at", "observed_at", "repair_pending", "repair_settled_by") '
        f"SELECT %s, %s, %s, %s, %s, %s, '{unknown}', NULL, %s::jsonb, false, "
        f"checked.started_at, NULL, true, '' "
        f"FROM checked WHERE %s > checked.started_at AND NOT checked.has_possible "
        f'RETURNING "id", "started_at") '
        f'SELECT checked.has_possible, (SELECT "id" FROM inserted LIMIT 1), (SELECT "started_at" FROM inserted LIMIT 1) '
        f"FROM checked"
    )


@cache
def observe_outcome_sql(alias: str, attempt_table: str, use_now: bool) -> str:
    quote = connections[alias].ops.quote_name
    ea_table = quote(attempt_table)
    obs_expr = "STATEMENT_TIMESTAMP()" if use_now else "%s"
    return (
        f"UPDATE {ea_table} SET "
        f'"outcome" = %s, "observed_at" = {obs_expr}, '
        f'"repair_pending" = %s, "repair_settled_by" = %s '
        f'WHERE "id" = %s AND "outcome" = \'{EffectAttemptOutcome.UNKNOWN.value}\''
    )


@cache
def inline_receipt_update_sql(
    alias: str, attempt_table: str, key_column: str, mark_applied: bool, use_now: bool
) -> str:
    quote = connections[alias].ops.quote_name
    ea_table = quote(attempt_table)
    ea_key = quote(key_column)
    obs_expr = "STATEMENT_TIMESTAMP()" if use_now else "%s"
    if mark_applied:
        set_clause = (
            f'"receipt" = %s::jsonb, "receipt_pending" = true, '
            f"\"outcome\" = '{EffectAttemptOutcome.APPLIED.value}', "
            f'"observed_at" = {obs_expr}, "repair_pending" = true, "repair_settled_by" = \'\''
        )
    else:
        set_clause = '"receipt" = %s::jsonb, "receipt_pending" = true'
    return (
        f"UPDATE {ea_table} SET {set_clause} "
        f'WHERE "id" = %s AND "work_model" = %s AND {ea_key} = %s '
        f'AND "desired_revision" = %s AND "claim_token" = %s '
        f"AND \"outcome\" = '{EffectAttemptOutcome.UNKNOWN.value}' "
        f'AND "receipt" = %s::jsonb'
    )


@cache
def _single_completion_sql(
    model: type[models.Model],
    alias: str,
    field_names: tuple[str, ...],
    now_mask: tuple[bool, ...],
    clear_attempt_table: str | None,
) -> str:
    meta = model_sql_meta(model, alias)
    c = meta.quoted_columns_by_name
    assignments = ", ".join(
        f"{c[name]} = {'STATEMENT_TIMESTAMP()' if is_now else '%s'}"
        for name, is_now in zip(field_names, now_mask, strict=True)
    )
    prefix = ""
    if clear_attempt_table is not None:
        ea_table = connections[alias].ops.quote_name(clear_attempt_table)
        prefix = (
            f'WITH attempt_cleared AS (UPDATE {ea_table} SET "repair_pending" = false, "receipt_pending" = false '
            f'WHERE "id" = %s) '
        )
    return (
        f"{prefix}UPDATE {meta.table} SET {assignments} "
        f"WHERE {meta.pk_column} = %s "
        f"RETURNING {c['completed_at']}, {c['updated_at']}"
    )


def save_single_completion(
    row: models.Model,
    field_names: Sequence[str],
    *,
    clear_attempt_id: object | None = None,
    attempt_table: str | None = None,
) -> bool:
    """Fast static-SQL save for one already-locked completion row; returns False if non-Now expressions exist."""
    model = type(row)
    alias = write_db_alias(model)
    db = connections[alias]
    meta = model_sql_meta(model, alias)
    deduped = tuple(dict.fromkeys(field_names))
    now_mask: list[bool] = []
    params: list[Any] = []
    if clear_attempt_id is not None:
        params.append(clear_attempt_id)

    for name in deduped:
        col_field = meta.fields_by_name[name]
        value = col_field.pre_save(row, add=False)
        if type(value) is Now:
            now_mask.append(True)
            continue
        if hasattr(value, "resolve_expression"):
            # Controlled clock Value(dt) or custom expression: check Value first.
            if isinstance(value, models.Value):
                value = value.value
            else:
                return False
        now_mask.append(False)
        params.append(col_field.get_db_prep_save(value, db))

    params.append(meta.pk_field.get_db_prep_save(row.pk, db))
    sql = _single_completion_sql(
        model,
        alias,
        deduped,
        tuple(now_mask),
        attempt_table if clear_attempt_id is not None else None,
    )
    with db.cursor() as cursor:
        cursor.execute(sql, params)
        persisted = cursor.fetchone()
    if persisted is None:
        raise RuntimeError("a prepared completion disappeared while its work lock was held")
    work_row = cast(Any, row)
    work_row.completed_at = persisted[0]
    work_row.updated_at = persisted[1]
    return True


@cache
def fused_inline_bulk_complete_sql(
    model: type[models.Model],
    alias: str,
    attempt_table: str,
    key_column: str,
    extra_fields: tuple[str, ...],
) -> str:
    """Single-statement CTE: lock work, record APPLIED inline receipt, and settle work if fence holds.

    Acquires locks in Due's standard ``work -> attempt`` order to remain deadlock-free with
    recovery and concurrent late-receipt writers. If the fence was lost in flight, ``locked_work``
    is empty so ``recorded`` still commits the APPLIED receipt with ``repair_pending=true`` and
    ``receipt_pending=true`` while ``settled`` touches zero rows. If a concurrent writer already
    mutated the attempt receipt, ``recorded`` matches zero rows and ``settled`` touches zero rows
    so the caller falls back to the locked merge path without losing concurrent evidence.
    """
    meta = model_sql_meta(model, alias)
    db = connections[alias]
    quote = db.ops.quote_name
    c = meta.quoted_columns_by_name
    ea_table = quote(attempt_table)
    ea_key = quote(key_column)
    extra_set = "".join(f", {c[name]} = %s" for name in extra_fields)
    return (
        f"WITH locked_work AS MATERIALIZED ("
        f"SELECT {meta.pk_column} FROM {meta.table} "
        f"WHERE {meta.pk_column} = %s "
        f"AND {c['state']} = '{DurableWorkState.CLAIMED.value}' "
        f"AND {c['fencing_token']} = %s "
        f"AND {c['desired_revision']} = %s "
        f"AND {c['bulk_progress']} = %s::jsonb "
        f"FOR UPDATE), "
        f"recorded AS MATERIALIZED ("
        f"UPDATE {ea_table} SET "
        f'"receipt" = %s::jsonb, '
        f'"receipt_pending" = NOT EXISTS (SELECT 1 FROM locked_work), '
        f"\"outcome\" = '{EffectAttemptOutcome.APPLIED.value}', "
        f'"observed_at" = STATEMENT_TIMESTAMP(), '
        f'"repair_pending" = NOT EXISTS (SELECT 1 FROM locked_work), '
        f"\"repair_settled_by\" = '' "
        f'WHERE "id" = %s AND "work_model" = %s AND {ea_key} = %s '
        f'AND "desired_revision" = %s AND "claim_token" = %s '
        f"AND \"outcome\" = '{EffectAttemptOutcome.UNKNOWN.value}' "
        f'AND "receipt" = %s::jsonb '
        f'RETURNING "id"), '
        f"settled AS ("
        f"UPDATE {meta.table} SET "
        f"{c['state']} = '{DurableWorkState.SUCCEEDED.value}', "
        f"{c['applied_revision']} = %s, "
        f"{c['lease_expires_at']} = NULL, "
        f"{c['completed_at']} = STATEMENT_TIMESTAMP(), "
        f"{c['last_error_code']} = '', "
        f"{c['updated_at']} = STATEMENT_TIMESTAMP(), "
        f"{c['bulk_progress']} = %s::jsonb{extra_set} "
        f"WHERE {meta.pk_column} IN (SELECT {meta.pk_column} FROM locked_work) "
        f"AND EXISTS (SELECT 1 FROM recorded) "
        f"RETURNING {c['completed_at']}, {c['updated_at']}) "
        f"SELECT "
        f"(SELECT {c['completed_at']} FROM settled LIMIT 1), "
        f"(SELECT {c['updated_at']} FROM settled LIMIT 1), "
        f'(SELECT "id" FROM recorded LIMIT 1)'
    )


def execute_fused_inline_bulk_completion(
    work: models.Model,
    *,
    claim_token: object,
    desired_revision: int,
    old_progress_json: str,
    new_progress_json: str,
    extra_updates: dict[str, object],
    attempt_id: object,
    attempt_table: str,
    work_model_label: str,
    key_column: str,
    work_identity: object,
    old_receipt_json: str,
    new_receipt_json: str,
) -> tuple[object | None, object | None, object | None] | None:
    """Execute the fused post-I/O CTE; returns None if extra values contain unsupported DB expressions."""
    model = type(work)
    alias = write_db_alias(model)
    db = connections[alias]
    meta = model_sql_meta(model, alias)
    extra_fields = tuple(extra_updates)
    extra_params: list[Any] = []
    for name in extra_fields:
        col_field = meta.fields_by_name[name]
        value = extra_updates[name]
        if hasattr(value, "resolve_expression"):
            return None
        extra_params.append(col_field.get_db_prep_save(value, db))

    sql = fused_inline_bulk_complete_sql(model, alias, attempt_table, key_column, extra_fields)
    params: list[Any] = [
        meta.pk_field.get_db_prep_save(work.pk, db),
        claim_token,
        desired_revision,
        old_progress_json,
        new_receipt_json,
        attempt_id,
        work_model_label,
        work_identity,
        desired_revision,
        claim_token,
        old_receipt_json,
        desired_revision,
        new_progress_json,
        *extra_params,
    ]
    with db.cursor() as cursor:
        cursor.execute(sql, params)
        row = cursor.fetchone()
    assert row is not None
    return row[0], row[1], row[2]
