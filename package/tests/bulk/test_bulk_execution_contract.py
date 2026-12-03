"""Application-defined membership, projection and receipt hooks on actual inline deliveries."""

from dataclasses import replace
from datetime import timedelta
from functools import cached_property
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import DatabaseError, connection

from due.django.capabilities.bulk import BulkEvidenceStore, BulkRetryNeeded
from due.django.evidence.attempts import attempts_for
from due.django.runtime.coordination import claim_work
from due.errors import EffectOutcomeUnknownError
from tests.harness.bulk import ItemResult, result
from tests.harness.primitive import PrimitiveOwner
from tests.harness.primitive import isolated_primitive_fixture as isolated_primitive_fixture
from tests.harness.self_work import ComposedInlineSendChunk
from tests.harness.self_work import composed_inline_chunk_environment as composed_inline_chunk_environment

pytestmark = pytest.mark.django_db(transaction=True)
LEASE = timedelta(minutes=5)


def capability_for(parent, cls):
    return cls.for_work(work=parent.model, input_fields=parent.input_fields, policy=parent.policy)


def test_capture_respects_current_custom_members(composed_inline_chunk):
    class StatusSelectedChunk(ComposedInlineSendChunk):
        def pending_keys(self, work):
            return (work.product_status,)

    operation = capability_for(composed_inline_chunk, StatusSelectedChunk)
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"], product_status="a")
    claim = claim_work(operation.model, work.pk, lease_duration=LEASE)
    operation.model.objects.filter(pk=work.pk).update(product_status="b")
    assert claim is not None
    attempt, provider = operation._record_crossing(claim, renew_for=LEASE)
    provider(claim.work)
    assert (attempt.receipt["members"], operation.calls[-1][1]) == (["b"], ("b",))


def test_custom_store_authorizes_receipt(composed_inline_chunk):
    class RejectingStore(BulkEvidenceStore):
        def record_applied(self, *args, **kwargs):
            raise ValueError("rejected by application store")

    class CustomStoreChunk(ComposedInlineSendChunk):
        @cached_property
        def evidence_store(self):
            return RejectingStore(None, self.result_type)

    operation = capability_for(composed_inline_chunk, CustomStoreChunk)
    work = operation.model.objects.create(universe="acme", bulk_keys=["a"])
    claim = claim_work(operation.model, work.pk, lease_duration=LEASE)
    assert claim is not None
    attempt, _ = operation._record_crossing(claim, renew_for=LEASE)
    with pytest.raises(ValueError, match="rejected by application store"):
        operation.record_applied_effect_evidence(attempt, result("a"))


def test_settled_payload_matches_receipt(composed_inline_chunk):
    from due.bulk import BulkOutcome, BulkOutcomeState, BulkResult

    class Normalized(ItemResult):
        def model_post_init(self, __context):
            self.message = self.message + "!"

    response = BulkResult[Normalized](
        items=(BulkOutcome[Normalized](key="a", state=BulkOutcomeState.COMPLETE, result=Normalized(message="receipt")),)
    )

    operation = replace(
        composed_inline_chunk,
        result_type=Normalized,
    )
    work = operation.model.objects.create(universe="acme", bulk_keys=["a"])
    with patch.object(type(operation), "send_batch", return_value=response):
        assert operation.attempt_execution(work.pk)
    work.refresh_from_db()
    receipt = attempts_for(work).get().receipt
    assert receipt is not None
    assert work.bulk_progress == receipt["result"]


def test_domain_validation_can_lock_its_decision(composed_inline_chunk):
    owner = PrimitiveOwner.objects.create()

    class LockingValidatorChunk(ComposedInlineSendChunk):
        def validate_applied_effect_evidence(self, result):
            PrimitiveOwner.objects.select_for_update().get(pk=owner.pk)

    operation = capability_for(composed_inline_chunk, LockingValidatorChunk)
    work = operation.model.objects.create(universe="acme", bulk_keys=["a"])
    claim = claim_work(operation.model, work.pk, lease_duration=LEASE)
    assert claim is not None
    attempt, _ = operation._record_crossing(claim, renew_for=LEASE)
    operation.record_applied_effect_evidence(attempt, result("a"))
    attempt.refresh_from_db()
    assert attempt.outcome == "applied"


def test_elapsed_budget_before_provider_entry_creates_no_attempt(composed_inline_chunk, monkeypatch):
    operation = composed_inline_chunk
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"])
    clock = iter((0, 10_000_000))
    monkeypatch.setattr("due.bulk.time", SimpleNamespace(monotonic=lambda: next(clock)))
    with pytest.raises(BulkRetryNeeded):
        operation.attempt_execution(work.pk)
    assert operation.calls == []
    assert list(attempts_for(work).values_list("outcome", flat=True)) == []


def test_validation_error_is_final(composed_inline_chunk):
    calls = []

    class CheckOnce(ComposedInlineSendChunk):
        def validate_applied_effect_evidence(self, result):
            calls.append(result)
            if len(calls) == 1:
                raise ValueError("domain check failed")

    operation = capability_for(composed_inline_chunk, CheckOnce)
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"])
    with pytest.raises(EffectOutcomeUnknownError):
        operation.attempt_execution(work.pk)
    assert len(calls) == 1
    assert attempts_for(work).get().outcome == "unknown"


def test_suppressed_settlement_remains_repairable(composed_inline_chunk):
    operation = composed_inline_chunk
    work = operation.model.objects.create(universe="acme", bulk_keys=["a", "b"])
    table = connection.ops.quote_name(operation.model._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute("""
            CREATE FUNCTION pg_temp.skip_completion() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN IF NEW.state = 'succeeded' THEN RETURN NULL; END IF; RETURN NEW; END $$
        """)
        cursor.execute(
            f"CREATE TRIGGER skip_success BEFORE UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION pg_temp.skip_completion()"
        )
    try:
        try:
            operation.attempt_execution(work.pk)
        except (DatabaseError, RuntimeError) as error:
            assert "did not affect any rows" in str(error) or "completion disappeared" in str(error)
        work.refresh_from_db()
        assert work.state != "succeeded"
        attempt = attempts_for(work).get()
        assert (attempt.outcome, attempt.repair_pending, attempt.receipt_pending) == ("applied", True, True)
    finally:
        with connection.cursor() as cursor:
            cursor.execute(f"DROP TRIGGER skip_success ON {table}")
            cursor.execute("DROP FUNCTION pg_temp.skip_completion()")
    operation.recover()
    work.refresh_from_db()
    attempt.refresh_from_db()
    assert (work.state, work.delivered) == ("succeeded", ["a", "b"])
    assert not attempt.repair_pending and not attempt.receipt_pending
    assert operation.calls == [(work.pk, ("a", "b"))]
