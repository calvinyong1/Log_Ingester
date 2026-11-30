from rq import Queue

from app.stream import get_redis_connection

QUEUE_NAME = "ingest"

__all__ = ["QUEUE_NAME", "get_queue", "get_redis_connection"]


def get_queue() -> Queue:
    return Queue(QUEUE_NAME, connection=get_redis_connection())
