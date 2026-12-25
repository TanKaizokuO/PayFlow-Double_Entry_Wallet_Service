"""Layer rules and the no-floating-point-money rule."""

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src" / "payflow"


def test_import_contracts_hold() -> None:
    lint_imports = Path(sys.executable).with_name("lint-imports")
    result = subprocess.run([lint_imports], cwd=ROOT, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


def test_money_code_never_converts_to_float() -> None:
    files = [
        *(SOURCE / "services").rglob("*.py"),
        *(SOURCE / "repositories").rglob("*.py"),
        SOURCE / "core" / "money.py",
    ]
    # Rate limiting is not money: its Redis script replies may be fractional.
    offenders = [
        str(path.relative_to(ROOT))
        for path in files
        if "ratelimit" not in path.name and re.search(r"\bfloat\(|\bDecimal\b", path.read_text())
    ]
    assert offenders == []
