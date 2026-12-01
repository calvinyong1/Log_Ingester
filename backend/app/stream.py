"""The Redis Stream between the API and the ingest consumer."""

import json
from dataclasses import dataclass

import redis

from app.config import get_settings

STREAM = "logs:ingest"
GROUP = "writers"
DEAD_STREAM = "logs:dead"
# Dead letters are kept for inspection only, so unlike STREAM they may be trimmed.
DEAD_MAXLEN = 10_000
_FIELD = "data"

_redis_conn: redis.Redis | None = None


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


class EventProducer:
    def __init__(self, redis_conn: redis.Redis) -> None:
        self._redis = redis_conn

    def publish(self, payload: dict) -> None:
        # No MAXLEN: trimming would silently drop events that aren't saved yet.
        self._redis.xadd(STREAM, {_FIELD: json.dumps(payload)})


async def get_producer() -> EventProducer:
    # Async only so FastAPI skips the threadpool hop; creating the client does no I/O.
    return EventProducer(get_redis_connection())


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
