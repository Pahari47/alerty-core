"""Send 2,000 success pings through the ingest process and print the rate.

Uses the alertify_test database and port 8011. Two hundred monitors each
receive ten pings, which stays inside the per-token burst of 10. Tokens are
not printed.

Run from backend-alertify:

    ./venv/bin/python scripts/load_pings.py
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

os.environ["DATABASE_URL"] = (
    "postgresql+asyncpg://alertify:alertify@localhost:5432/alertify_test"
)
os.environ.setdefault("AUTH_SECRET", "test-only-auth-secret-do-not-use-prod")

import httpx

from alertify.auth.service import signup
from alertify.db.models.identity import Workspace
from alertify.db.session import engine, session_factory
from alertify.monitors import create_monitor

_PORT = 8011
_MONITORS = 200
_PINGS_PER_MONITOR = 10
_WORKERS = 16
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}


async def _create_tokens() -> tuple[uuid.UUID, list[str]]:
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        context = await signup(
            session,
            "Load",
            f"load-{uuid.uuid4()}@example.com",
            "correct-horse",
        )
        tokens: list[str] = []
        for index in range(_MONITORS):
            monitor = await create_monitor(
                session,
                context.workspace.id,
                name=f"Load {index}",
                grace_period_seconds=60,
                project_id=None,
                tags=[],
                schedule=_INTERVAL,
                now=now,
            )
            tokens.append(monitor.ping_token)
        await session.commit()
        return context.workspace.id, tokens


async def _delete_workspace(workspace_id: uuid.UUID) -> None:
    async with session_factory() as session:
        workspace = await session.get(Workspace, workspace_id)
        if workspace is not None:
            await session.delete(workspace)
            await session.commit()


async def _wait_until_ready(base_url: str) -> None:
    async with httpx.AsyncClient(base_url=base_url, timeout=2.0) as client:
        for _ in range(50):
            try:
                response = await client.get("/health")
            except httpx.HTTPError:
                await asyncio.sleep(0.1)
                continue
            if response.status_code == 200:
                return
            await asyncio.sleep(0.1)
    raise RuntimeError("Ingest process did not become ready")


async def _run_load(base_url: str, tokens: list[str]) -> None:
    order = [tokens[index % len(tokens)] for index in range(_MONITORS * _PINGS_PER_MONITOR)]
    queue: asyncio.Queue[str | None] = asyncio.Queue()
    for token in order:
        queue.put_nowait(token)
    results: list[tuple[int, float]] = []

    async def worker(client: httpx.AsyncClient) -> None:
        while True:
            token = await queue.get()
            if token is None:
                queue.task_done()
                return
            started = time.perf_counter()
            try:
                response = await client.post(f"/ping/{token}")
                status = response.status_code
            except httpx.HTTPError:
                status = 0
            results.append((status, time.perf_counter() - started))
            queue.task_done()

    limits = httpx.Limits(max_connections=16, max_keepalive_connections=16)
    async with httpx.AsyncClient(base_url=base_url, timeout=30.0, limits=limits) as client:
        workers = [asyncio.create_task(worker(client)) for _ in range(_WORKERS)]
        started = time.perf_counter()
        await queue.join()
        elapsed = time.perf_counter() - started
        for _ in workers:
            queue.put_nowait(None)
        await asyncio.gather(*workers)

    ok = [duration for status, duration in results if status == 200]
    failed = len(results) - len(ok)
    if not ok:
        raise RuntimeError(f"No successful pings. Status counts: {_status_counts(results)}")
    durations = sorted(ok)
    rate = len(ok) / elapsed
    print(f"requests: {len(results)}")
    print(f"success: {len(ok)}")
    print(f"failed: {failed}")
    if failed:
        print(f"status counts: {_status_counts(results)}")
    print(f"elapsed_seconds: {elapsed:.3f}")
    print(f"pings_per_second: {rate:.1f}")
    print(f"p50_ms: {_percentile(durations, 0.50) * 1000:.1f}")
    print(f"p95_ms: {_percentile(durations, 0.95) * 1000:.1f}")
    print(f"p99_ms: {_percentile(durations, 0.99) * 1000:.1f}")
    print(f"max_ms: {durations[-1] * 1000:.1f}")


def _status_counts(results: list[tuple[int, float]]) -> dict[int, int]:
    counts: dict[int, int] = {}
    for status, _duration in results:
        counts[status] = counts.get(status, 0) + 1
    return counts


def _percentile(sorted_values: list[float], fraction: float) -> float:
    if not sorted_values:
        return 0.0
    index = min(len(sorted_values) - 1, round((len(sorted_values) - 1) * fraction))
    return sorted_values[index]


def _start_server() -> subprocess.Popen[bytes]:
    env = os.environ.copy()
    return subprocess.Popen(
        [
            str(ROOT / "venv" / "bin" / "uvicorn"),
            "services.ingest.main:app",
            "--port",
            str(_PORT),
            "--no-access-log",
            "--log-level",
            "warning",
        ],
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )


async def main() -> None:
    workspace_id, tokens = await _create_tokens()
    server = _start_server()
    base_url = f"http://127.0.0.1:{_PORT}"
    try:
        await _wait_until_ready(base_url)
        await _run_load(base_url, tokens)
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
        await _delete_workspace(workspace_id)
        await engine.dispose()
        if server.stderr is not None:
            error = server.stderr.read().decode()
            if error.strip():
                print(error)


if __name__ == "__main__":
    asyncio.run(main())
