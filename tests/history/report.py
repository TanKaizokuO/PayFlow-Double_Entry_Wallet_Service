"""Turn the verdict files into `docs/proof/history-verdicts.md`.

Usage: `python -m tests.history.report 1 2 3`. Exits 1 if a verdict is missing or not ok.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TARGET = ROOT / "docs" / "proof" / "history-verdicts.md"

HEADER = """# History checker verdicts

Written by `make verify`. Each seed runs concurrent clients against a real server with injected
delays, errors and crashes (`tests/history/runner.py`). The recorded history is then checked
against the ledger (`tests/history/checker.py`). The counts are events, retries included. "Unknown"
means a timeout, a broken connection, a 5xx or a key still in progress.

| Seed | Ops | Transfers ok | Refused | Unknown | Reads ok | Crashes | Violations | Verdict |
|---:|---:|---:|---:|---:|---:|---:|---:|---|
"""


def row(seed: str) -> tuple[str, bool]:
    path = ROOT / "logs" / f"history-{seed}.verdict.json"
    if not path.exists():
        return f"| {seed} | | | | | | | | no verdict |", False
    verdict = json.loads(path.read_text(encoding="utf-8"))
    transfers, reads = verdict["counts"]["transfer"], verdict["counts"]["read"]
    ok = bool(verdict["ok"])
    cells = (
        seed,
        transfers["invoke"] + reads["invoke"],
        transfers["ok"],
        transfers["fail"],
        transfers["info"],
        reads["ok"],
        verdict["crashes"],
        len(verdict["violations"]),
        "ok" if ok else "FAILED",
    )
    return "| " + " | ".join(str(cell) for cell in cells) + " |", ok


def main(seeds: list[str]) -> int:
    rows = [row(seed) for seed in seeds]
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(HEADER + "".join(line + "\n" for line, _ in rows), encoding="utf-8")
    return 0 if rows and all(ok for _, ok in rows) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
