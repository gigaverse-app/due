"""Claim arbitration, routing and hydration must preserve ownership and retry budgets."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import models

from due.django.declarations.eligibility import ExecutionEligibility
from due.django.runtime.coordination import accept_delivery, claim_work
from tests.harness.primitive import PrimitiveWork, record
from tests.harness.primitive import isolated_primitive_fixture as isolated_primitive_fixture

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("isolated_primitive")]
LEASE = timedelta(minutes=5)


@pytest.mark.parametrize("queued", [False, True])
def test_empty_eligibility(queued):
    work = record()
    gate = ExecutionEligibility(models.Q(pk__in=[]))
    if queued:
        claim = claim_work(PrimitiveWork, work.pk, queued=True, lease_duration=LEASE)
        assert claim is not None
        assert accept_delivery(PrimitiveWork, work.pk, claim.token, lease_duration=LEASE, eligibility=gate) is None
    else:
        assert claim_work(PrimitiveWork, work.pk, lease_duration=LEASE, eligibility=gate) is None
    work.refresh_from_db()
    assert work.state == "ready"


def test_failed_hydration_does_not_spend_claim():
    work = record()

    def reject_row(cls, alias, field_names, values, **kwargs):
        raise ValueError("bad persisted payload")

    with patch.object(PrimitiveWork, "from_db", classmethod(reject_row)):
        with pytest.raises(ValueError, match="bad persisted payload"):
            claim_work(PrimitiveWork, work.pk, lease_duration=LEASE)
    work.refresh_from_db()
    assert (work.state, work.attempt_count) == ("ready", 0)


def test_django61_supplies_fetch_mode_to_its_model_hook(monkeypatch):
    from django import VERSION

    if VERSION < (6, 1):
        pytest.skip("fetch_mode was introduced in Django 6.1")
    work = record()
    original = PrimitiveWork.from_db

    def load(cls, alias, field_names, values, *, fetch_mode):
        return original(alias, field_names, values, fetch_mode=fetch_mode)

    monkeypatch.setattr(PrimitiveWork, "from_db", classmethod(load))
    assert claim_work(PrimitiveWork, work.pk, lease_duration=LEASE)
