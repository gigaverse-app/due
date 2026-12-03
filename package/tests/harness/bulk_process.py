"""Kill a worker inside a product projection and observe receipt recovery from another connection."""

import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID

from pytest_obligation.process_histories import ProcessHistory, die_here


def worker(key: UUID) -> None:
    import django

    django.setup()
    from tests.harness.primitive import PrimitiveOwner
    from tests.harness.self_work import composed_inline_chunk_delivery as capability
    from tests.harness.self_work import registered_chunk

    operation = type(capability)
    send = operation.send_batch
    project = operation.progress_updates

    def provider(instance, work, batch, payload):
        # Provider-side acknowledgements survive worker death independently of Due.
        for member in batch.keys:
            PrimitiveOwner.objects.create(value=f"{key}:{member}")
        return send(instance, work, batch, payload)

    def project_in_child(instance, work, progress):
        die_here("inside_progress_updates")
        return project(instance, work, progress)

    with (
        registered_chunk(capability),
        patch.object(operation, "send_batch", provider),
        patch.object(operation, "progress_updates", project_in_child),
    ):
        assert capability.attempt_execution(key)


def projection_history() -> ProcessHistory:
    from due.django.evidence.attempts import attempts_for
    from due.django.testing import make_due
    from tests.harness.primitive import PrimitiveOwner
    from tests.harness.processes import run_child
    from tests.harness.self_work import composed_inline_chunk_delivery as capability

    def run(point: str | None):
        work = capability.model.objects.create(universe="acme", bulk_keys=["a", "b"])
        make_due(work)
        with TemporaryDirectory() as directory:
            status = run_child(
                "tests.harness.bulk_process",
                str(work.pk),
                point,
                Path(directory) / "died",
                settings="tests.settings",
                cwd=Path(__file__).resolve().parents[2],
            )
        if point:
            attempt = attempts_for(work).get()
            assert (attempt.outcome, attempt.repair_pending, attempt.receipt_pending) == ("applied", True, True)
            assert attempt.receipt is not None
            assert attempt.receipt["members"] == ["a", "b"]
            assert [item["key"] for item in attempt.receipt["result"]] == ["a", "b"]
        return work.pk, status

    def observe(key):
        work = capability.model.objects.get(pk=key)
        accepted = PrimitiveOwner.objects.filter(value__startswith=f"{key}:").order_by("pk")
        return (
            work.state,
            tuple(work.delivered),
            tuple(value.removeprefix(f"{key}:") for value in accepted.values_list("value", flat=True)),
            tuple(attempts_for(work).values_list("outcome", "repair_pending", "receipt_pending")),
            tuple(members for pk, members in capability.calls if pk == key),
        )

    def recover(key):
        capability.recover()

    return ProcessHistory(
        name="bulk_projection",
        run=run,
        recover=recover,
        observe=observe,
        initial=("ready", (), (), (), ()),
        expected=("succeeded", ("a", "b"), ("a", "b"), (("applied", False, False),), ()),
        death_points=("inside_progress_updates",),
    )


if __name__ == "__main__":
    worker(UUID(sys.argv[1]))
