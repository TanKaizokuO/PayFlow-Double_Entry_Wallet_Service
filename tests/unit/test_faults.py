"""The fault specification, its seeded randomness, and the crash action in a real process."""

import subprocess
import sys

import pytest

from payflow.core import faults
from payflow.core.config import Settings
from payflow.core.faults import Fault, FaultPlan, InjectedFault, fault_point, parse_faults


def _configure(monkeypatch: pytest.MonkeyPatch, spec: str) -> None:
    faults.reset_faults()
    monkeypatch.setattr(faults, "get_settings", lambda: Settings(faults=spec, fault_seed=7))


def test_parses_every_action() -> None:
    spec = "idem.after_begin=crash, ledger.after_lock=delay:250@0.5,ledger.before_commit=raise@0.1"
    assert parse_faults(spec) == {
        "idem.after_begin": Fault("crash"),
        "ledger.after_lock": Fault("delay", delay_ms=250, probability=0.5),
        "ledger.before_commit": Fault("raise", probability=0.1),
    }


def test_empty_spec_has_no_faults() -> None:
    assert parse_faults("") == {}


@pytest.mark.parametrize(
    "spec",
    [
        "ledger.after_lock",
        "ledger.after_lok=crash",
        "ledger.after_lock=explode",
        "ledger.after_lock=delay",
        "ledger.after_lock=delay:-1",
        "ledger.after_lock=crash:5",
        "ledger.after_lock=raise@1.5",
        "ledger.after_lock=raise@often",
        "ledger.after_lock=raise,ledger.after_lock=crash",
    ],
)
def test_rejects_what_it_does_not_understand(spec: str) -> None:
    with pytest.raises(ValueError):
        parse_faults(spec)


def test_same_seed_gives_the_same_sequence() -> None:
    def sequence(seed: int) -> list[bool]:
        plan = FaultPlan("ledger.after_lock=raise@0.5", seed)
        return [plan.draw("ledger.after_lock") is not None for _ in range(200)]

    assert sequence(1) == sequence(1)
    assert sequence(1) != sequence(2)
    assert {True, False} == set(sequence(1))


async def test_no_faults_configured_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, "")
    await fault_point(faults.LEDGER_AFTER_LOCK)


async def test_raise_only_at_the_named_point(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, "ledger.after_lock=raise")
    await fault_point(faults.LEDGER_BEFORE_COMMIT)
    with pytest.raises(InjectedFault) as caught:
        await fault_point(faults.LEDGER_AFTER_LOCK)
    assert caught.value.status == 500


async def test_an_unknown_point_in_the_code_is_an_error() -> None:
    with pytest.raises(ValueError):
        await fault_point("ledger.nowhere")


def test_crash_ends_the_process_without_cleanup() -> None:
    script = (
        "import asyncio\n"
        "from payflow.core.faults import fault_point\n"
        "try:\n"
        "    asyncio.run(fault_point('ledger.before_commit'))\n"
        "finally:\n"
        "    print('cleanup ran', flush=True)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={"PAYFLOW_FAULTS": "ledger.before_commit=crash"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == faults.CRASH_EXIT_CODE, result.stderr
    assert "cleanup ran" not in result.stdout
