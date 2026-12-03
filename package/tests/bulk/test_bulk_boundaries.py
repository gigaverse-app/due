"""Explore which members may be sent and which application edits settlement must preserve."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import patch

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from due.django.capabilities.bulk import BulkRetryNeeded
from due.django.conformance.interleavings import connection_scope
from due.django.evidence.attempts import attempts_for
from due.django.testing import make_due
from tests.harness.primitive import isolated_primitive_fixture as isolated_primitive_fixture
from tests.harness.self_work import ChunkFields
from tests.harness.self_work import composed_chunk_environment as composed_chunk_environment
from tests.harness.self_work import composed_inline_chunk_environment as composed_inline_chunk_environment

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(params=("composed_chunk", "composed_inline_chunk"), ids=("separate", "inline"))
def chunk(request):
    return request.getfixturevalue(request.param)


@contextmanager
def admitted_chunk(capability, **fields):
    work = capability.model.objects.create(universe="acme", **fields)
    make_due(work)
    try:
        yield work
    finally:
        attempts = attempts_for(work)
        if capability.receipt_model is not None:
            capability.receipt_model.objects.filter(attempt__in=attempts).delete()
        attempts.delete()
        work.delete()


def test_selected_members_across_retries(chunk) -> None:
    capability = replace(chunk, policy=replace(chunk.policy, max_rearms=6))
    selector = type(capability).pending_keys

    @settings(max_examples=14, deadline=None)
    @given(
        keys=st.lists(st.sampled_from(("a", "z", "A", "å", "📨", "a,b")), unique=True, min_size=1, max_size=6),
        limits=st.lists(st.integers(1, 4), min_size=1, max_size=4),
        reverse=st.booleans(),
    )
    @example(keys=["a", "b"], limits=[1], reverse=False)
    @example(keys=["a", "z", "A"], limits=[1, 2], reverse=False)
    def exercise(keys: list[str], limits: list[int], reverse: bool) -> None:
        def select(instance, current):
            pending = selector(instance, current)
            completed = len(keys) - len(pending)
            return (pending[::-1] if reverse else pending)[: limits[completed % len(limits)]]

        ordered = keys[::-1] if reverse else keys
        expected_calls = []
        offset = 0
        while offset < len(keys):
            group = tuple(ordered[offset : offset + limits[offset % len(limits)]])
            expected_calls.append(group)
            offset += len(group)
        with admitted_chunk(capability, bulk_keys=keys) as work:
            with patch.object(type(capability), "pending_keys", select):
                for _ in expected_calls:
                    make_due(work)
                    try:
                        capability.attempt_execution(work.pk)
                    except BulkRetryNeeded:
                        pass
            observed = [members for pk, members in capability.calls if pk == work.pk]
            assert observed == expected_calls
            attempts = attempts_for(work).order_by("started_at", "pk")
            if capability.receipt_model is None:
                captured = list(attempts.values_list("receipt__members", flat=True))
            else:
                captured = [capability.receipt_model.objects.get(attempt=attempt).members for attempt in attempts]
            assert captured == [list(members) for members in expected_calls]
            work.refresh_from_db()
            assert work.state == "succeeded"
            assert sorted(work.delivered) == sorted(keys)
            assert not capability.attempt_execution(work.pk)
            assert [members for pk, members in capability.calls if pk == work.pk] == expected_calls

    exercise()


def test_in_flight_application_edits(chunk) -> None:
    capability = chunk
    send = type(capability).send_batch

    @settings(max_examples=10, deadline=None)
    @given(edits=st.lists(st.sampled_from(("held", "approved", "edited")), min_size=1, max_size=4))
    @example(edits=["edited"])
    def exercise(edits: list[str]) -> None:
        def update() -> None:
            with connection_scope():
                for status in edits:
                    capability.model.objects.filter(pk=work.pk).update(product_status=status)

        def in_flight(instance, current, batch, payload):
            with ThreadPoolExecutor(1) as writer:
                writer.submit(update).result(timeout=10)
            return send(instance, current, batch, payload)

        def project(instance, current: ChunkFields, progress):
            return {"product_status": current.product_status + "/done"}

        with admitted_chunk(capability, bulk_keys=["a"], product_status="initial") as work:
            with (
                patch.object(type(capability), "send_batch", in_flight),
                patch.object(type(capability), "progress_updates", project),
            ):
                assert capability.attempt_execution(work.pk)
            work.refresh_from_db()
            assert work.product_status == edits[-1] + "/done"
            assert [members for pk, members in capability.calls if pk == work.pk] == [("a",)]

    exercise()
