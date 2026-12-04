import pytest
from pytest_quint_connect import quint_contract

pytestmark = pytest.mark.django_db(transaction=True)

test_claim_and_settlement = quint_contract(
    "quint-connect.json",
    driver="claim_settlement_driver",
)
