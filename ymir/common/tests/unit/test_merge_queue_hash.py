"""Bucket routing for the MR consolidation hash."""

import pytest

from ymir.common.constants import RedisQueues
from ymir.common.merge_queue import SubmitResult, pick_next_job, submit_merge_job


class _RecordingRedis:
    """Record which hash consolidation operations target."""

    def __init__(self, result=None) -> None:
        self.hashes: list[str] = []
        self.result = result

    async def eval(self, script: str, num_keys: int, *args):
        self.hashes.append(args[0])
        return self.result


@pytest.fixture(autouse=True)
def _clear_sustaining(monkeypatch):
    monkeypatch.delenv("SUSTAINING", raising=False)


@pytest.mark.asyncio
async def test_submit_uses_main_hash_by_default():
    conn = _RecordingRedis(result=1)

    assert await submit_merge_job(conn, "bash", "c10s") is SubmitResult.SUBMITTED

    assert conn.hashes == [RedisQueues.MERGE_CONSOLIDATION_QUEUE.value]


@pytest.mark.asyncio
async def test_submit_uses_sustaining_hash_in_sustaining_deployment(monkeypatch):
    monkeypatch.setenv("SUSTAINING", "true")
    conn = _RecordingRedis(result=1)

    assert await submit_merge_job(conn, "bash", "rhel-9.6.0") is SubmitResult.SUBMITTED

    assert conn.hashes == [RedisQueues.MERGE_CONSOLIDATION_QUEUE_SUSTAINING.value]


@pytest.mark.asyncio
async def test_pick_uses_sustaining_hash(monkeypatch):
    """The sustaining worker must only scan its own hash."""
    monkeypatch.setenv("SUSTAINING", "true")
    conn = _RecordingRedis()

    assert await pick_next_job(conn) is None

    assert conn.hashes == [RedisQueues.MERGE_CONSOLIDATION_QUEUE_SUSTAINING.value]


@pytest.mark.asyncio
async def test_pick_uses_main_hash_by_default():
    conn = _RecordingRedis()

    assert await pick_next_job(conn) is None

    assert conn.hashes == [RedisQueues.MERGE_CONSOLIDATION_QUEUE.value]
