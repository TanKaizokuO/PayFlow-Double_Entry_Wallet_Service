"""One key moves money at most once: over HTTP, in the service, and in the database itself."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from payflow.core import faults
from payflow.core.authz import Role
from payflow.core.clock import utcnow
from payflow.core.config import get_settings
from payflow.core.db import sqlstate, transaction
from payflow.core.deps import Actor
from payflow.core.errors import AppError, ErrorCode
from payflow.core.money import Money
from payflow.services import ledger
from payflow.services.idempotency import (
    IdemContext,
    IdempotencyClaimLost,
    StoredResponse,
    begin,
    complete,
    mark_failed,
    purge_expired,
    run_idempotent,
    store_failure,
    sweep_stale,
)
from tests.support.factories import TestUser, create_user, create_wallet
from tests.support.invariants import assert_all_invariants

TRANSFER = "/v1/transactions/transfer"
FUNDED = 10_000


@dataclass(frozen=True, slots=True)
class Pair:
    sender: TestUser
    source: str
    target: str


@pytest.fixture
def new_pair(client: httpx.AsyncClient, clean_db: None) -> Callable[[], Awaitable[Pair]]:
    async def create() -> Pair:
        sender = await create_user(client)
        receiver = await create_user(client)
        return Pair(
            sender,
            await create_wallet(client, sender, funded=FUNDED),
            await create_wallet(client, receiver),
        )

    return create


async def _send(
    client: httpx.AsyncClient, pair: Pair, key: str | None, amount: int = 100
) -> httpx.Response:
    headers = dict(pair.sender.headers)
    if key is not None:
        headers["Idempotency-Key"] = key
    return await client.post(
        TRANSFER,
        json={
            "from_wallet_id": pair.source,
            "to_wallet_id": pair.target,
            "amount_minor": amount,
            "currency": "INR",
        },
        headers=headers,
    )


async def _scalar(sql: str, **params: Any) -> Any:
    async with transaction(read_only=True) as conn:
        return (await conn.execute(text(sql), params)).scalar_one()


async def _transfer_count() -> int:
    return int(await _scalar("SELECT count(*) FROM transactions WHERE kind = 'transfer'"))


async def _balance(wallet_id: str) -> int:
    return int(
        await _scalar(
            "SELECT balance_minor FROM wallets WHERE id = CAST(:id AS uuid)", id=UUID(wallet_id)
        )
    )


async def _key_status(key: str) -> str:
    return str(await _scalar("SELECT status::text FROM idempotency_keys WHERE key = :key", key=key))


async def _check_invariants() -> None:
    async with transaction() as conn:
        await assert_all_invariants(conn)


def _after_stale_limit() -> datetime:
    return utcnow() + timedelta(seconds=get_settings().idempotency_stale_after_s + 1)


def _set_faults(monkeypatch: pytest.MonkeyPatch, spec: str) -> None:
    faults.reset_faults()
    settings = get_settings().model_copy(update={"faults": spec})
    monkeypatch.setattr(faults, "get_settings", lambda: settings)


# Over HTTP


async def test_same_request_is_replayed(
    client: httpx.AsyncClient, new_pair: Callable[[], Awaitable[Pair]]
) -> None:
    pair = await new_pair()
    first = await _send(client, pair, "k-1")
    assert first.status_code == 201, first.text
    assert "Idempotent-Replay" not in first.headers
    entries = await _scalar("SELECT count(*) FROM ledger_entries")

    second = await _send(client, pair, "k-1")
    assert second.status_code == 201
    assert second.headers["Idempotent-Replay"] == "true"
    assert second.json() == first.json()
    assert await _scalar("SELECT count(*) FROM ledger_entries") == entries
    assert await _balance(pair.source) == FUNDED - 100
    await _check_invariants()


async def test_same_key_for_another_request_is_refused(
    client: httpx.AsyncClient, new_pair: Callable[[], Awaitable[Pair]]
) -> None:
    pair = await new_pair()
    assert (await _send(client, pair, "k-1")).status_code == 201
    other = await _send(client, pair, "k-1", amount=101)
    assert other.status_code == 422
    assert other.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert await _transfer_count() == 1


async def test_same_key_and_amount_for_another_wallet_is_refused(
    client: httpx.AsyncClient, clean_db: None
) -> None:
    """The wallet is only in the path. A replay here would report a top-up that never happened."""
    user = await create_user(client)
    rupees = await create_wallet(client, user, "INR")
    dollars = await create_wallet(client, user, "USD")
    headers = {**user.headers, "Idempotency-Key": "k-1"}
    body = {"amount_minor": 500, "currency": "INR"}
    first = await client.post(f"/v1/wallets/{rupees}/topup", json=body, headers=headers)
    assert first.status_code == 201, first.text
    second = await client.post(f"/v1/wallets/{dollars}/topup", json=body, headers=headers)
    assert second.status_code == 422
    assert second.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_concurrent_requests_with_one_key_move_money_once(
    client: httpx.AsyncClient, new_pair: Callable[[], Awaitable[Pair]]
) -> None:
    pair = await new_pair()
    responses = await asyncio.gather(*(_send(client, pair, "k-1") for _ in range(20)))

    fresh = [r for r in responses if r.status_code == 201 and "Idempotent-Replay" not in r.headers]
    assert len(fresh) == 1
    for response in responses:
        if response.status_code == 409:
            assert response.json()["code"] == "IDEMPOTENCY_IN_PROGRESS"
            assert response.headers["Retry-After"] == "1"
        else:
            assert response.status_code == 201, response.text
            assert response.json() == fresh[0].json()
    assert await _transfer_count() == 1
    assert await _balance(pair.source) == FUNDED - 100
    await _check_invariants()


async def test_missing_key_is_refused(
    client: httpx.AsyncClient, new_pair: Callable[[], Awaitable[Pair]]
) -> None:
    pair = await new_pair()
    response = await _send(client, pair, None)
    assert response.status_code == 400
    assert response.json()["code"] == "IDEMPOTENCY_KEY_MISSING"
    assert await _transfer_count() == 0


async def test_keys_belong_to_one_user(
    client: httpx.AsyncClient, new_pair: Callable[[], Awaitable[Pair]]
) -> None:
    one, two = await new_pair(), await new_pair()
    for pair in (one, two):
        response = await _send(client, pair, "shared-key")
        assert response.status_code == 201, response.text
        assert "Idempotent-Replay" not in response.headers
    assert await _transfer_count() == 2


async def test_a_refusal_is_replayed_even_when_it_would_succeed_now(
    client: httpx.AsyncClient, new_pair: Callable[[], Awaitable[Pair]]
) -> None:
    pair = await new_pair()
    first = await _send(client, pair, "k-1", amount=FUNDED + 1)
    assert first.status_code == 422
    assert first.json()["code"] == "WALLET_INSUFFICIENT_FUNDS"

    topup = await client.post(
        f"/v1/wallets/{pair.source}/topup",
        json={"amount_minor": 5_000, "currency": "INR"},
        headers={**pair.sender.headers, "Idempotency-Key": "more-money"},
    )
    assert topup.status_code == 201, topup.text

    second = await _send(client, pair, "k-1", amount=FUNDED + 1)
    assert second.status_code == 422
    assert second.headers["Idempotent-Replay"] == "true"
    assert second.json() == first.json()
    assert await _balance(pair.target) == 0


@pytest.mark.parametrize("point", ["idem.after_begin", "ledger.after_lock", "ledger.before_commit"])
async def test_an_unexpected_error_frees_the_key(
    point: str,
    client: httpx.AsyncClient,
    new_pair: Callable[[], Awaitable[Pair]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pair = await new_pair()
    _set_faults(monkeypatch, f"{point}=raise")
    assert (await _send(client, pair, "k-1")).status_code == 500
    assert await _key_status("k-1") == "failed"
    assert await _balance(pair.source) == FUNDED

    _set_faults(monkeypatch, "")
    retry = await _send(client, pair, "k-1")
    assert retry.status_code == 201, retry.text
    assert "Idempotent-Replay" not in retry.headers
    assert await _balance(pair.source) == FUNDED - 100
    await _check_invariants()


async def test_an_error_after_the_commit_does_not_free_the_key(
    client: httpx.AsyncClient,
    new_pair: Callable[[], Awaitable[Pair]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pair = await new_pair()
    _set_faults(monkeypatch, "ledger.after_commit=raise")
    assert (await _send(client, pair, "k-1")).status_code == 500
    assert await _key_status("k-1") == "completed"

    _set_faults(monkeypatch, "")
    retry = await _send(client, pair, "k-1")
    assert retry.status_code == 201
    assert retry.headers["Idempotent-Replay"] == "true"
    assert await _balance(pair.source) == FUNDED - 100
    assert await _transfer_count() == 1


# In the service


@pytest.fixture
async def user_id(client: httpx.AsyncClient, clean_db: None) -> UUID:
    return UUID(str((await create_user(client)).id))


async def _claim(user_id: UUID, key: str = "k-1", amount: int = 1) -> IdemContext:
    claim = await begin(user_id, key, "POST", "/test", {"amount": amount})
    assert isinstance(claim, IdemContext)
    return claim


async def test_a_swept_request_cannot_complete_and_rolls_back(
    new_pair: Callable[[], Awaitable[Pair]],
) -> None:
    """A slow request is swept and retried while it still runs. Only the retry may post."""
    pair = await new_pair()
    sender = UUID(str(pair.sender.id))
    actor = Actor(user_id=sender, role=Role.CUSTOMER)
    slow = await _claim(sender)
    assert await sweep_stale(_after_stale_limit()) == 1
    retry = await _claim(sender)
    assert (retry.id, retry.attempt) == (slow.id, slow.attempt + 1)

    async def transfer(idem: IdemContext) -> StoredResponse:
        return await ledger.transfer(
            actor, UUID(pair.source), UUID(pair.target), Money(100, "INR"), idem
        )

    with pytest.raises(IdempotencyClaimLost):
        await transfer(slow)
    assert await _balance(pair.source) == FUNDED
    assert await _transfer_count() == 0

    # The loser must not disturb the claim of the winner either.
    await mark_failed(slow)
    await store_failure(slow, AppError(ErrorCode.CURRENCY_MISMATCH, "late"), "/test")
    assert await _key_status("k-1") == "in_progress"

    assert (await transfer(retry)).status_code == 201
    assert await _balance(pair.source) == FUNDED - 100
    assert await _transfer_count() == 1
    await _check_invariants()


async def test_a_swept_request_does_not_report_a_final_refusal(user_id: UUID) -> None:
    """Another attempt holds the key and may still succeed, so a 422 here would be a lie."""

    async def work(idem: IdemContext) -> StoredResponse:
        assert await sweep_stale(_after_stale_limit()) == 1
        raise AppError(ErrorCode.WALLET_INSUFFICIENT_FUNDS, "too late")

    with pytest.raises(IdempotencyClaimLost):
        await run_idempotent(
            user_id=user_id,
            key="k-1",
            method="POST",
            route_template="/test",
            body={},
            instance="/test",
            work=work,
        )
    assert await _key_status("k-1") == "failed"


async def test_only_one_retry_can_take_over_a_failed_key(user_id: UUID) -> None:
    await mark_failed(await _claim(user_id))
    results = await asyncio.gather(*(_claim(user_id) for _ in range(10)), return_exceptions=True)
    winners = [r for r in results if isinstance(r, IdemContext)]
    assert [w.attempt for w in winners] == [2]
    for result in results:
        if not isinstance(result, IdemContext):
            assert isinstance(result, AppError)
            assert result.code == ErrorCode.IDEMPOTENCY_IN_PROGRESS


async def test_a_failed_key_is_still_bound_to_its_request(user_id: UUID) -> None:
    await mark_failed(await _claim(user_id, amount=1))
    with pytest.raises(AppError) as caught:
        await _claim(user_id, amount=2)
    assert caught.value.code == ErrorCode.IDEMPOTENCY_KEY_REUSED


async def test_completion_rolls_back_with_the_business_transaction(user_id: UUID) -> None:
    async def work(idem: IdemContext) -> StoredResponse:
        async with transaction() as conn:
            await complete(conn, idem, 201, {"ok": True}, None)
            raise RuntimeError("the business write failed")

    with pytest.raises(RuntimeError):
        await run_idempotent(
            user_id=user_id,
            key="k-1",
            method="POST",
            route_template="/test",
            body={},
            instance="/test",
            work=work,
        )
    assert await _key_status("k-1") == "failed"


async def test_sweep_leaves_fresh_and_finished_keys_alone(user_id: UUID) -> None:
    await _claim(user_id, "fresh")
    assert await sweep_stale(utcnow()) == 0
    assert await _key_status("fresh") == "in_progress"

    done = await _claim(user_id, "done")
    async with transaction() as conn:
        await complete(conn, done, 201, {}, None)
    assert await sweep_stale(_after_stale_limit()) == 1
    assert await _key_status("fresh") == "failed"
    assert await _key_status("done") == "completed"


async def test_purge_deletes_only_expired_finished_keys(
    client: httpx.AsyncClient, new_pair: Callable[[], Awaitable[Pair]]
) -> None:
    pair = await new_pair()
    assert (await _send(client, pair, "finished")).status_code == 201
    await _claim(UUID(str(pair.sender.id)), "running")
    assert await purge_expired(utcnow()) == 0

    later = utcnow() + timedelta(seconds=get_settings().idempotency_ttl_s + 60)
    assert await purge_expired(later) >= 1
    assert await _scalar("SELECT count(*) FROM idempotency_keys WHERE key = 'finished'") == 0
    assert await _key_status("running") == "in_progress"
    # The transfer itself stays. Only its link to the key is gone.
    assert await _transfer_count() == 1
    await _check_invariants()


async def test_a_retry_restarts_the_lifetime_of_the_key(user_id: UUID) -> None:
    await mark_failed(await _claim(user_id))
    async with transaction() as conn:
        await conn.execute(
            text("UPDATE idempotency_keys SET expires_at = :soon"),
            {"soon": utcnow() + timedelta(seconds=5)},
        )
    retry = await _claim(user_id)
    async with transaction() as conn:
        await complete(conn, retry, 201, {}, None)
    assert await purge_expired(utcnow() + timedelta(seconds=60)) == 0


# In the database


async def test_the_database_refuses_a_second_posting_for_one_key(
    client: httpx.AsyncClient, new_pair: Callable[[], Awaitable[Pair]]
) -> None:
    """The backstop: even with the service logic bypassed, one key posts one transaction."""
    pair = await new_pair()
    assert (await _send(client, pair, "k-1")).status_code == 201
    async with transaction() as conn:
        # Pretend that a bug had freed a key whose transfer is already posted.
        await conn.execute(
            text("UPDATE idempotency_keys SET status = 'in_progress' WHERE key = 'k-1'")
        )
        key_id = (
            await conn.execute(text("SELECT id FROM idempotency_keys WHERE key = 'k-1'"))
        ).scalar_one()

    sender = UUID(str(pair.sender.id))
    with pytest.raises(IntegrityError) as caught:
        await ledger.transfer(
            Actor(user_id=sender, role=Role.CUSTOMER),
            UUID(pair.source),
            UUID(pair.target),
            Money(100, "INR"),
            IdemContext(id=key_id, user_id=sender, key="k-1"),
        )
    assert sqlstate(caught.value) == "23505"
    assert await _balance(pair.source) == FUNDED - 100

    # The sweeper finds the posted transfer and completes the key instead of freeing it.
    assert await sweep_stale(_after_stale_limit()) == 1
    assert await _key_status("k-1") == "completed"
    assert await _transfer_count() == 1


async def test_a_completed_key_needs_a_response(user_id: UUID) -> None:
    claim = await _claim(user_id)
    with pytest.raises(IntegrityError) as caught:
        async with transaction() as conn:
            await conn.execute(
                text("UPDATE idempotency_keys SET status = 'completed' WHERE id = :id"),
                {"id": claim.id},
            )
    assert sqlstate(caught.value) == "23514"


async def test_a_new_key_is_claimed_before_any_work(user_id: UUID) -> None:
    """`begin` commits on its own, so a second connection sees the claim at once."""
    key = f"k-{uuid4()}"
    await _claim(user_id, key)
    with pytest.raises(AppError) as caught:
        await _claim(user_id, key)
    assert caught.value.code == ErrorCode.IDEMPOTENCY_IN_PROGRESS
