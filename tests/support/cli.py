"""Runs the CLI as its own process, like an operator or the CI does."""

import asyncio
import os
import sys


async def run_cli(*args: str) -> tuple[int, str]:
    """Return the exit code and stdout. The environment already points at the test database."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "payflow.cli",
        *args,
        env=dict(os.environ),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    code = process.returncode
    assert code is not None
    # argparse and Python itself use other codes for usage errors and 1 for a traceback.
    assert b"Traceback" not in stderr, stderr.decode()
    return code, stdout.decode()
