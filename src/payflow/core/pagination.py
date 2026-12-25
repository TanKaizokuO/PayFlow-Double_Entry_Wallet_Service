"""Opaque keyset cursors: base64url of `{"t": <ISO time>, "id": <row id>}`."""

import base64
import binascii
import json
from dataclasses import dataclass
from datetime import UTC, datetime

from payflow.core.errors import AppError, ErrorCode

DEFAULT_LIMIT = 50
MAX_LIMIT = 100


@dataclass(frozen=True, slots=True)
class Cursor:
    t: datetime
    id: str


def encode_cursor(t: datetime, id: str) -> str:
    """Build the cursor that continues after the row `(t, id)`."""
    raw = json.dumps({"t": t.isoformat(), "id": id}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(s: str) -> Cursor:
    """Parse a cursor. Anything this service did not produce gives 422 `CURSOR_INVALID`."""
    try:
        padded = s + "=" * (-len(s) % 4)
        data = json.loads(base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True))
        t = datetime.fromisoformat(data["t"])
        if t.tzinfo is None:  # a naive time cannot be compared with timestamptz
            raise _invalid()
        t = t.astimezone(UTC)
        row_id = data["id"]
    except (
        binascii.Error,
        ValueError,
        KeyError,
        TypeError,
        OverflowError,
        RecursionError,
    ) as exc:
        raise _invalid() from exc
    if not isinstance(row_id, str):
        raise _invalid()
    return Cursor(t=t, id=row_id)


def decode_int_cursor(s: str) -> tuple[datetime, int]:
    """Parse a cursor whose id is a bigint."""
    cursor = decode_cursor(s)
    if not (cursor.id.isascii() and cursor.id.isdigit()) or len(cursor.id) > 19:
        raise _invalid()
    row_id = int(cursor.id)
    if row_id >= 2**63:
        raise _invalid()
    return cursor.t, row_id


def _invalid() -> AppError:
    return AppError(ErrorCode.CURSOR_INVALID, "The cursor is not valid")
