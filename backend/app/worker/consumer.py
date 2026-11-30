"""The long-running ingest process: `python -m app.worker.consumer`."""

import asyncio
import logging
import random
import signal
import socket
import time
from collections.abc import Callable

import redis
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import get_settings
from app.db import SessionLocal, engine
from app.logging_config import configure_logging
from app.stream import (
    GROUP,
    STREAM,
    Entry,
    ack_and_delete,
    dead_letter,
    ensure_group,
    get_redis_connection,
)
from app.worker.alerts import Notifier
from app.worker.batch import process_batch
from app.worker.prune import prune_loop

logger = logging.getLogger("app.worker.consumer")


def _entry(entry_id: bytes, fields: dict, deliveries: int = 1) -> Entry:
    return Entry(entry_id.decode(), fields.get(b"data", b""), deliveries)


class Consumer:
    """One process, one event loop, one connection pool.

    The Redis client is synchronous: only the blocking read is moved to a thread,
    the other calls are single short round trips.
    """

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker,
        redis_conn: redis.Redis,
        name: str,
        notify: Callable[..., None] | None = None,
        backoff_initial: float = 1.0,
        backoff_max: float = 30.0,
    ) -> None:
        self._session_factory = session_factory
        self._redis = redis_conn
        self._name = name
        self._notify = notify
        self._backoff_initial = backoff_initial
        self._backoff_max = backoff_max
        self.stop = asyncio.Event()

    async def run_once(self) -> int:
        settings = get_settings()
        reply = await asyncio.to_thread(
            self._redis.xreadgroup,
            GROUP,
            self._name,
            {STREAM: ">"},
            count=settings.ingest_batch_size,
            block=settings.ingest_block_ms,
        )
        if not reply:
            return 0
        entries = [_entry(entry_id, fields) for entry_id, fields in reply[0][1]]
        await self._handle(entries, first_read=True)
        return len(entries)

    async def recover(self) -> None:
        """Take over what an earlier run, or a dead consumer, left unacknowledged.

        One entry at a time, so an entry that crashes the process raises only its
        own delivery count until it is set aside.
        """
        while not self.stop.is_set():
            reply = self._redis.xreadgroup(GROUP, self._name, {STREAM: "0"}, count=1)
            if not reply or not reply[0][1]:
                break
            await self._recovered(*reply[0][1][0])
        cursor = "0-0"
        idle = get_settings().ingest_claim_idle_ms
        while not self.stop.is_set():
            cursor, messages, *_ = self._redis.xautoclaim(
                STREAM, GROUP, self._name, min_idle_time=idle, start_id=cursor, count=1
            )
            for entry_id, fields in messages:
                await self._recovered(entry_id, fields)
            if cursor in (b"0-0", "0-0"):
                break

    async def run(self, stop: asyncio.Event) -> None:
        self.stop = stop
        delay = self._backoff_initial
        group_ready = False
        next_recovery = 0.0
        pruning = asyncio.create_task(
            prune_loop(stop, session_factory=self._session_factory, redis_conn=self._redis)
        )
        try:
            while not stop.is_set():
                try:
                    if not group_ready:
                        ensure_group(self._redis)
                        group_ready = True
                    if time.monotonic() >= next_recovery:
                        await self.recover()
                        next_recovery = (
                            time.monotonic() + get_settings().ingest_claim_idle_ms / 1000
                        )
                    await self.run_once()
                    delay = self._backoff_initial
                except redis.exceptions.RedisError as exc:
                    logger.error("Redis unavailable, retrying: %s: %s", type(exc).__name__, exc)
                    # A restarted Redis has lost the stream and its group.
                    if "NOGROUP" in str(exc):
                        group_ready = False
                    await self._pause(delay)
                    delay = min(delay * 2, self._backoff_max)
        finally:
            pruning.cancel()
            await asyncio.gather(pruning, return_exceptions=True)

    async def _recovered(self, entry_id: bytes, fields: dict | None) -> None:
        if not fields:  # still listed as pending, but already deleted
            ack_and_delete(self._redis, [entry_id.decode()])
            return
        pending = self._redis.xpending_range(STREAM, GROUP, min=entry_id, max=entry_id, count=1)
        entry = _entry(entry_id, fields, pending[0]["times_delivered"] if pending else 1)
        extra = {"deliveries": entry.deliveries}
        if entry.deliveries > get_settings().ingest_max_deliveries:
            dead_letter(self._redis, entry, "exceeded max deliveries")
            ack_and_delete(self._redis, [entry.id])
            logger.error("Set aside entry %s: exceeded max deliveries", entry.id, extra=extra)
            return
        logger.warning("Recovering entry %s", entry.id, extra=extra)
        await self._handle([entry], first_read=False)

    async def _handle(self, entries: list[Entry], *, first_read: bool) -> None:
        ids = [entry.id for entry in entries]
        started = time.perf_counter()
        keeper = asyncio.create_task(self._keep_ownership(ids))
        try:
            result = None
            attempt, delay = 0, self._backoff_initial
            while True:
                try:
                    if result is None:
                        result = await process_batch(
                            entries,
                            session_factory=self._session_factory,
                            redis_conn=self._redis,
                            first_read=first_read,
                            notify=self._notify,
                        )
                    ack_and_delete(self._redis, ids)
                    break
                except Exception as exc:
                    # Never given up on: anything that isn't the data's fault is
                    # expected to clear, and dropping events would be worse.
                    attempt += 1
                    logger.error(
                        "Batch of %d failed (attempt %d), retrying: %s: %s",
                        len(entries),
                        attempt,
                        type(exc).__name__,
                        exc,
                        exc_info=attempt == 1,
                    )
                    if await self._pause(delay * random.uniform(0.8, 1.0)):
                        return  # shutting down: left pending for the next start
                    delay = min(delay * 2, self._backoff_max)
        finally:
            keeper.cancel()
        logger.info(
            "Batch saved",
            extra={
                "events": len(entries),
                "duplicates": result.duplicates,
                "dead": result.dead,
                "ms": round((time.perf_counter() - started) * 1000, 1),
            },
        )

    async def _keep_ownership(self, ids: list[str]) -> None:
        """Resets the idle time of held entries so no consumer claims them midway.
        JUSTID leaves their delivery counts alone."""
        while True:
            await asyncio.sleep(get_settings().ingest_claim_idle_ms / 3000)
            try:
                self._redis.xclaim(STREAM, GROUP, self._name, 0, ids, justid=True)
            except redis.exceptions.RedisError:
                logger.warning("Could not refresh ownership of held entries", exc_info=True)

    async def _pause(self, seconds: float) -> bool:
        """Sleep unless asked to stop; True means stop."""
        try:
            await asyncio.wait_for(self.stop.wait(), seconds)
        except TimeoutError:
            return False
        return True


async def _serve() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    notifier = Notifier()
    consumer = Consumer(
        session_factory=SessionLocal,
        redis_conn=get_redis_connection(),
        name=socket.gethostname(),
        notify=notifier.submit,
    )
    logger.info("Consumer %s started", socket.gethostname())
    try:
        await consumer.run(stop)
    finally:
        await asyncio.to_thread(notifier.close)
        await engine.dispose()
        logger.info("Consumer stopped")


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
