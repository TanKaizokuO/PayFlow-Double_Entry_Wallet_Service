"""The recorded history: what each client asked for and what it was told.

As in Jepsen, every operation is an `invoke` event followed by one completion of the same process:
`ok` (it happened), `fail` (it definitely did not) or `info` (nobody knows).
"""

import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

OpType = Literal["invoke", "ok", "fail", "info"]
OpName = Literal["transfer", "read"]


@dataclass(frozen=True, slots=True)
class Op:
    """One event.

    `value` of a transfer: `from`, `to`, `amount_minor`, and `transaction_id` once it is ok.
    `value` of a read: `wallet`, and `balance_minor` once it is ok.
    """

    process: int
    type: OpType
    f: OpName
    value: dict[str, Any] = field(default_factory=dict)
    idem_key: str | None = None
    time_ns: int = 0
    error_code: str | None = None


def write_jsonl(path: Path, history: Iterable[Op]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as file:
        for op in history:
            file.write(json.dumps(asdict(op), sort_keys=True) + "\n")


def read_jsonl(path: Path) -> list[Op]:
    with path.open(encoding="utf-8") as file:
        return [Op(**json.loads(line)) for line in file if line.strip()]
