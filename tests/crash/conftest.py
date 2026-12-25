"""Runs the real API as its own process, so that a crash is a crash."""

import asyncio
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

STARTUP_TIMEOUT_S = 30
EXIT_TIMEOUT_S = 20


@dataclass(frozen=True, slots=True)
class Server:
    process: subprocess.Popen[bytes]
    port: int
    log_path: Path

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def log(self) -> str:
        return self.log_path.read_text(errors="replace")

    async def wait_for_exit(self) -> int:
        """The exit code of a process that is expected to die by itself."""
        return await asyncio.to_thread(self.process.wait, EXIT_TIMEOUT_S)

    async def stop(self) -> None:
        """Kill the whole process group, whatever state it is in."""
        if self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGKILL)
        await self.wait_for_exit()


StartServer = Callable[..., Awaitable[Server]]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


def _port_is_closed(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", port)) != 0


async def _wait_until_ready(server: Server) -> None:
    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    async with httpx.AsyncClient(base_url=server.base_url, timeout=5) as client:
        while time.monotonic() < deadline:
            if server.process.poll() is not None:
                raise RuntimeError(f"the server died during startup:\n{server.log()}")
            try:
                if (await client.get("/ready")).status_code == 200:
                    return
            except httpx.TransportError:
                pass
            await asyncio.sleep(0.1)
    raise RuntimeError(f"the server was not ready in {STARTUP_TIMEOUT_S} s:\n{server.log()}")


@pytest_asyncio.fixture
async def start_server(tmp_path: Path) -> AsyncIterator[StartServer]:
    """Start `payflow.main:create_app` against the test database with the given faults."""
    servers: list[Server] = []

    async def start(faults: str = "") -> Server:
        port = _free_port()
        log_path = tmp_path / f"server-{len(servers)}.log"
        with log_path.open("wb") as log_file:
            process = subprocess.Popen(  # noqa: ASYNC220 - returns at once; the tests kill it
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "payflow.main:create_app",
                    "--factory",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                ],
                # The parent's environment already points at the test database and Redis db.
                env={**os.environ, "PAYFLOW_FAULTS": faults},
                stdout=log_file,
                stderr=subprocess.STDOUT,
                # Its own process group, so that the cleanup can kill all of it.
                start_new_session=True,
            )
        server = Server(process, port, log_path)
        servers.append(server)
        await _wait_until_ready(server)
        return server

    yield start

    for server in servers:
        await server.stop()
    leaked = [server.port for server in servers if not _port_is_closed(server.port)]
    if leaked:
        pytest.fail(f"server processes still listen on {leaked}")
