"""Fault injection for crash and recovery tests.

Inert unless `PAYFLOW_FAULTS` is set. The format is a comma-separated list of
`name=action[:arg][@probability]`, for example
`ledger.before_commit=crash,ledger.after_lock=delay:200@0.5`.

Unknown names are rejected: a typo would otherwise turn a crash test into a test of nothing.
"""

import asyncio
import os
import random
from dataclasses import dataclass
from functools import lru_cache
from typing import Final, Literal, cast

from payflow.core.config import get_settings
from payflow.core.errors import AppError, ErrorCode

IDEM_AFTER_BEGIN: Final = "idem.after_begin"
IDEM_BEFORE_STORE_ERROR: Final = "idem.before_store_error"
LEDGER_AFTER_LOCK: Final = "ledger.after_lock"
LEDGER_BEFORE_COMMIT: Final = "ledger.before_commit"
LEDGER_AFTER_COMMIT: Final = "ledger.after_commit"
AUDIT_BEFORE_INSERT: Final = "audit.before_insert"
OUTBOX_AFTER_CLAIM: Final = "outbox.after_claim"

KNOWN_POINTS: Final = frozenset(
    {
        IDEM_AFTER_BEGIN,
        IDEM_BEFORE_STORE_ERROR,
        LEDGER_AFTER_LOCK,
        LEDGER_BEFORE_COMMIT,
        LEDGER_AFTER_COMMIT,
        AUDIT_BEFORE_INSERT,
        OUTBOX_AFTER_CLAIM,
    }
)

CRASH_EXIT_CODE: Final = 137

Action = Literal["crash", "raise", "delay"]


class InjectedFault(AppError):
    """Raised by the `raise` action. It is a 500, so the client may retry."""

    def __init__(self, point: str) -> None:
        super().__init__(ErrorCode.INTERNAL_ERROR, f"Injected fault at {point}.")
        self.point = point


@dataclass(frozen=True, slots=True)
class Fault:
    action: Action
    delay_ms: int = 0
    probability: float = 1.0


def parse_faults(spec: str) -> dict[str, Fault]:
    """Parse a `PAYFLOW_FAULTS` value. Raises `ValueError` on anything it does not understand."""
    faults: dict[str, Fault] = {}
    for raw in spec.split(","):
        item = raw.strip()
        if not item:
            continue
        name, separator, rest = item.partition("=")
        if not separator:
            raise ValueError(f"fault {item!r} has no action")
        if name not in KNOWN_POINTS:
            raise ValueError(f"unknown fault point {name!r}")
        if name in faults:
            raise ValueError(f"fault point {name!r} is given twice")

        action_part, at, probability_part = rest.partition("@")
        probability = float(probability_part) if at else 1.0
        if not 0.0 <= probability <= 1.0:
            raise ValueError(f"probability of {name!r} must be between 0 and 1")

        action, colon, argument = action_part.partition(":")
        if action not in ("crash", "raise", "delay"):
            raise ValueError(f"unknown fault action {action!r}")
        if (action == "delay") != bool(colon):
            raise ValueError(f"only 'delay' takes an argument, and it needs one: {item!r}")
        delay_ms = int(argument) if colon else 0
        if delay_ms < 0:
            raise ValueError(f"delay of {name!r} must not be negative")
        faults[name] = Fault(cast(Action, action), delay_ms, probability)
    return faults


class FaultPlan:
    """The parsed faults plus the seeded random source that decides the probabilistic ones."""

    def __init__(self, spec: str, seed: int) -> None:
        self._faults = parse_faults(spec)
        self._random = random.Random(seed)

    def draw(self, point: str) -> Fault | None:
        fault = self._faults.get(point)
        if fault is None:
            return None
        if fault.probability < 1.0 and self._random.random() >= fault.probability:
            return None
        return fault


@lru_cache(maxsize=1)
def _plan(spec: str, seed: int) -> FaultPlan:
    # Cached so that the random sequence continues from one fault point to the next.
    return FaultPlan(spec, seed)


def reset_faults() -> None:
    """Forget the cached plan, so that the next fault point starts the seed again."""
    _plan.cache_clear()


async def fault_point(name: str) -> None:
    """Crash, raise or wait here if the configuration asks for it. Otherwise do nothing."""
    if name not in KNOWN_POINTS:
        raise ValueError(f"unknown fault point {name!r}")
    settings = get_settings()
    if not settings.faults:
        return
    fault = _plan(settings.faults, settings.fault_seed).draw(name)
    if fault is None:
        return
    if fault.action == "crash":
        # No cleanup, no rollback, no flush: as close to a power cut as a process can get.
        os._exit(CRASH_EXIT_CODE)
    if fault.action == "raise":
        raise InjectedFault(name)
    await asyncio.sleep(fault.delay_ms / 1000)
