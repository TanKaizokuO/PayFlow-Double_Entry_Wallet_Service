"""/metrics: domain counters, route templates and the drift gauge."""

from typing import Any
from uuid import UUID, uuid4

from payflow.core.authz import Role
from payflow.core.deps import Actor
from payflow.core.metrics import REGISTRY
from payflow.core.money import Money
from payflow.services import ledger, reconciliation
from tests.support.factories import create_user, create_wallet

POSTED = {"status": "posted"}


async def test_transfer_is_counted(client: Any, clean_db: Any) -> None:
    alice = await create_user(client)
    bob = await create_user(client)
    source = await create_wallet(client, alice, funded=1_000)
    target = await create_wallet(client, bob)
    before = REGISTRY.get_sample_value("transfers_total", POSTED) or 0.0

    actor = Actor(user_id=UUID(str(alice.id)), role=Role.CUSTOMER)
    await ledger.transfer(actor, UUID(source), UUID(target), Money(100, "INR"), None)

    assert REGISTRY.get_sample_value("transfers_total", POSTED) == before + 1
    body = (await client.get("/metrics")).text
    assert 'transfers_total{status="posted"}' in body


async def test_route_label_is_the_template(client: Any, clean_db: Any) -> None:
    user = await create_user(client)
    wallet_id = str(uuid4())
    await client.get(f"/v1/wallets/{wallet_id}", headers=user.headers)
    body = (await client.get("/metrics")).text
    assert wallet_id not in body
    assert 'route="/v1/wallets/{' in body
    assert 'code="RESOURCE_NOT_FOUND"' in body


async def test_unknown_path_is_one_label(client: Any) -> None:
    path = f"/nope/{uuid4()}"
    await client.get(path)
    body = (await client.get("/metrics")).text
    assert 'route="<unmatched>"' in body
    assert path not in body


async def test_drift_is_zero_after_reconcile(client: Any, clean_db: Any) -> None:
    user = await create_user(client)
    await create_wallet(client, user, funded=500)
    report = await reconciliation.run()
    assert report.ok
    assert REGISTRY.get_sample_value("ledger_drift_minor") == 0.0
