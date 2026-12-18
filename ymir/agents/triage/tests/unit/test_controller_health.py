import asyncio
import os
import time
from types import SimpleNamespace

import pytest

from ymir.agents.triage import service
from ymir.agents.triage.health import MAX_HEARTBEAT_AGE_SECONDS, heartbeat_is_fresh


def test_health_requires_a_fresh_heartbeat(tmp_path):
    heartbeat = tmp_path / "controller"
    assert not heartbeat_is_fresh(heartbeat)

    heartbeat.touch()
    assert heartbeat_is_fresh(heartbeat)

    stale = time.time() - MAX_HEARTBEAT_AGE_SECONDS - 1
    os.utime(heartbeat, (stale, stale))
    assert not heartbeat_is_fresh(heartbeat)


@pytest.mark.asyncio
async def test_controller_refreshes_heartbeat_and_clears_it_on_shutdown(monkeypatch, tmp_path):
    heartbeat = tmp_path / "controller"
    stop = asyncio.Event()
    worker = SimpleNamespace(is_running=False, is_shutdown=False)
    monkeypatch.setattr(service, "HEARTBEAT_INTERVAL_SECONDS", 0.01)
    task = asyncio.create_task(service._heartbeat_until_stopped(worker, stop, heartbeat))
    try:
        await asyncio.sleep(0)
        assert not heartbeat.exists()
        worker.is_running = True
        async with asyncio.timeout(2):
            while not heartbeat.exists():
                await asyncio.sleep(0.01)
            stale = time.time() - MAX_HEARTBEAT_AGE_SECONDS - 1
            os.utime(heartbeat, (stale, stale))
            while not heartbeat_is_fresh(heartbeat):
                await asyncio.sleep(0.01)
    finally:
        stop.set()
        await task
    assert not heartbeat.exists()


@pytest.mark.asyncio
async def test_stopped_worker_clears_heartbeat(tmp_path):
    heartbeat = tmp_path / "controller"
    heartbeat.touch()
    with pytest.raises(RuntimeError, match="controller worker stopped"):
        await service._heartbeat_until_stopped(
            SimpleNamespace(is_running=False, is_shutdown=True), asyncio.Event(), heartbeat
        )
    assert not heartbeat.exists()
