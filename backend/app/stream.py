"""The Redis Stream between the API and the ingest consumer."""

import asyncio
import json
from dataclasses import dataclass

import redis
import redis.asyncio
from redis.asyncio.retry import Retry
from redis.backoff import ExponentialBackoff, NoBackoff

from app.config import get_settings

STREAM = "logs:ingest"
GROUP = "writers"
DEAD_STREAM = "logs:dead"
# Dead letters are kept for inspection only, so unlike STREAM they may be trimmed.
DEAD_MAXLEN = 10_000
_FIELD = "data"

# The API's publishing client. A request is waiting on it, so every limit is short.
PUBLISH_MAX_CONNECTIONS = 40
PUBLISH_POOL_TIMEOUT_SECONDS = 1
PUBLISH_SOCKET_TIMEOUT_SECONDS = 1
PUBLISH_RETRIES = 2
# The waits above can add up across attempts; this is the most one publish may take.
PUBLISH_DEADLINE_SECONDS = 4

_redis_conn: redis.Redis | None = None
_async_redis: redis.asyncio.Redis | None = None


def get_redis_connection() -> redis.Redis:
    global _redis_conn
    if _redis_conn is None:
        _redis_conn = redis.from_url(get_settings().redis_url)
    return _redis_conn


@dataclass(frozen=True)
class Entry:
    id: str
    data: bytes
    deliveries: int = 1


class _PublishPool(redis.asyncio.BlockingConnectionPool):
    async def release(self, connection) -> None:
        # The publish deadline can cancel a release that is still waiting for the
        # pool's lock, and redis-py would then never get that connection back.
        try:
            await super().release(connection)
        except asyncio.CancelledError:
            if connection in self._in_use_connections:
                await super().release(connection)
            raise


def get_async_redis() -> redis.asyncio.Redis:
    global _async_redis
    if _async_redis is None:
        pool = _PublishPool.from_url(
            get_settings().redis_url,
            max_connections=PUBLISH_MAX_CONNECTIONS,
            timeout=PUBLISH_POOL_TIMEOUT_SECONDS,
            socket_timeout=PUBLISH_SOCKET_TIMEOUT_SECONDS,
            socket_connect_timeout=PUBLISH_SOCKET_TIMEOUT_SECONDS,
            # The client retries connecting inside retrying a command, which multiplies
            # the attempts, so it gets none and publish() retries as a whole.
            retry=Retry(NoBackoff(), 0),
        )
        _async_redis = redis.asyncio.Redis.from_pool(pool)
    return _async_redis


async def close_async_redis() -> None:
    # Connections belong to the event loop that opened them, so the client goes too.
    global _async_redis
    client, _async_redis = _async_redis, None
    if client is not None:
        await client.aclose()


def stream_fields(payload: dict) -> dict[str, str]:
    return {_FIELD: json.dumps(payload)}


async def _ignore(_: Exception) -> None:
    pass


class EventProducer:
    def __init__(self, client: redis.asyncio.Redis) -> None:
        self._redis = client
        # 0.1s, then 0.2s.
        self._retry = Retry(ExponentialBackoff(cap=0.2, base=0.05), PUBLISH_RETRIES)

    async def publish(self, payload: dict) -> None:
        # A retry can add an entry Redis already has. The event_id is the same, so the
        # consumer saves it once.
        fields = stream_fields(payload)
        try:
            async with asyncio.timeout(PUBLISH_DEADLINE_SECONDS):
                # No MAXLEN: trimming would silently drop events that aren't saved yet.
                await self._retry.call_with_retry(
                    lambda: self._redis.xadd(STREAM, fields), _ignore
                )
        except TimeoutError as exc:
            raise redis.exceptions.TimeoutError("Publish deadline exceeded") from exc


async def get_producer() -> EventProducer:
    # Async only so FastAPI skips the threadpool hop; getting the client does no I/O.
    return EventProducer(get_async_redis())


def ensure_group(redis_conn: redis.Redis) -> None:
    try:
        # From "0", not "$": events published before the group existed must be read.
        redis_conn.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
    except redis.exceptions.ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


def ack_and_delete(redis_conn: redis.Redis, ids: list[str]) -> None:
    """Deleting what was saved keeps XLEN equal to the number of unsaved events."""
    if not ids:
        return
    pipe = redis_conn.pipeline(transaction=True)
    pipe.xack(STREAM, GROUP, *ids)
    pipe.xdel(STREAM, *ids)
    pipe.execute()


def dead_letter(redis_conn: redis.Redis, entry: Entry, error: str) -> None:
    redis_conn.xadd(
        DEAD_STREAM,
        {_FIELD: entry.data, "error": error, "entry_id": entry.id},
        maxlen=DEAD_MAXLEN,
        approximate=True,
    )
