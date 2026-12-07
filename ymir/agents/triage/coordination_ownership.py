"""Identify pending requests in Jira and index them for recovery in Valkey."""

import os
from hashlib import sha256

from ymir.common.base_utils import redis_client

OWNERS_KEY = "ymir:temporal-triage:coordination-owners"
_WAIT_LABEL_PREFIX = "ymir_coordination_request_"


def coordination_wait_label(issue: str, request_id: str) -> str:
    digest = sha256(f"{issue.upper()}:{request_id}".encode()).hexdigest()
    return f"{_WAIT_LABEL_PREFIX}{digest}"


def is_coordination_wait_label(label: str) -> bool:
    return label.startswith(_WAIT_LABEL_PREFIX)


def _text(value: str | bytes) -> str:
    return value.decode() if isinstance(value, bytes) else value


async def write_coordination_owner(issue: str, request_id: str | None) -> None:
    """Record the live finding from the serialized per-issue publication path."""
    async with redis_client(os.environ["REDIS_URL"], socket_timeout=10) as redis:
        if request_id is None:
            await redis.hdel(OWNERS_KEY, issue)
        else:
            await redis.hset(OWNERS_KEY, issue, request_id)


async def list_coordination_owners() -> dict[str, str]:
    async with redis_client(os.environ["REDIS_URL"], socket_timeout=10) as redis:
        return {
            _text(issue): _text(request_id) for issue, request_id in (await redis.hgetall(OWNERS_KEY)).items()
        }


async def clear_coordination_owner(issue: str, request_id: str) -> None:
    """Drop the released request only when it still owns the entry."""
    async with redis_client(os.environ["REDIS_URL"], socket_timeout=10) as redis:
        await redis.eval(
            """
            if redis.call('HGET', KEYS[1], ARGV[1]) == ARGV[2] then
                return redis.call('HDEL', KEYS[1], ARGV[1])
            end
            return 0
            """,
            1,
            OWNERS_KEY,
            issue,
            request_id,
        )
