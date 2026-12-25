"""The hash must cover every field, and must survive the round trip through the database."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from uuid import UUID

import pytest

from payflow.repositories.audit import AuditRow
from payflow.services.audit import GENESIS_HASH, compute_hash

ROW = AuditRow(
    seq=1,
    id=UUID(int=1),
    actor_id=UUID(int=2),
    action="transaction.posted",
    entity_type="transaction",
    entity_id="t-1",
    before={"balance_minor": 10},
    after={"balance_minor": 5, "currency": "INR"},
    request_id="r-1",
    created_at=datetime(2026, 1, 2, 3, 4, 5, 6, tzinfo=UTC),
    prev_hash=GENESIS_HASH,
    hash="",
)


@pytest.mark.parametrize(
    "change",
    [
        {"seq": 2},
        {"actor_id": None},
        {"action": "transaction.failed"},
        {"entity_type": "wallet"},
        {"entity_id": "t-2"},
        {"before": None},
        {"after": {"balance_minor": 6, "currency": "INR"}},
        {"request_id": None},
        {"created_at": ROW.created_at + timedelta(microseconds=1)},
        {"prev_hash": "1" * 64},
    ],
)
def test_changing_a_field_changes_the_hash(change: dict[str, Any]) -> None:
    assert compute_hash(replace(ROW, **change)) != compute_hash(ROW)


def test_json_key_order_and_utc_offset_do_not_matter() -> None:
    same = replace(
        ROW,
        after={"currency": "INR", "balance_minor": 5},
        created_at=ROW.created_at.astimezone(timezone(timedelta(hours=5, minutes=30))),
    )
    assert compute_hash(same) == compute_hash(ROW)
