import base64
import json
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from payflow.core.errors import AppError, ErrorCode
from payflow.core.pagination import decode_cursor, decode_int_cursor, encode_cursor

T = datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=UTC)


def _raw(value: Any) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode()


def test_round_trip_keeps_microseconds() -> None:
    cursor = decode_cursor(encode_cursor(T, "42"))
    assert (cursor.t, cursor.id) == (T, "42")
    assert decode_int_cursor(encode_cursor(T, "42")) == (T, 42)


def test_other_offset_is_the_same_instant() -> None:
    local = T.astimezone(timezone(timedelta(hours=5, minutes=30)))
    assert decode_cursor(encode_cursor(local, "1")).t == T


@pytest.mark.parametrize(
    "cursor",
    [
        "",
        "%%%",
        "é",
        "abc",
        _raw([]),
        _raw("text"),
        _raw({}),
        _raw({"t": T.isoformat()}),
        _raw({"t": 5, "id": "1"}),
        _raw({"t": "yesterday", "id": "1"}),
        _raw({"t": "2026-01-02T03:04:05", "id": "1"}),
        _raw({"t": "0001-01-01T00:00:00+14:00", "id": "1"}),
        _raw({"t": T.isoformat(), "id": 1}),
        base64.urlsafe_b64encode(b"\xff\xfe").decode(),
    ],
)
def test_malformed_cursor(cursor: str) -> None:
    with pytest.raises(AppError) as caught:
        decode_cursor(cursor)
    assert caught.value.code is ErrorCode.CURSOR_INVALID


@pytest.mark.parametrize("row_id", ["", "x", "-1", "1.5", "²", str(2**63), "9" * 30])
def test_int_cursor_needs_a_bigint(row_id: str) -> None:
    with pytest.raises(AppError) as caught:
        decode_int_cursor(encode_cursor(T, row_id))
    assert caught.value.code is ErrorCode.CURSOR_INVALID
