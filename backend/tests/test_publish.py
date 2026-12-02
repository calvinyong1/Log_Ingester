"""The API's async publish: what it stores, and what it does when Redis misbehaves."""

import asyncio
import json
import time
from collections.abc import AsyncIterator

import fakeredis
import pytest
import pytest_asyncio
import redis

from app.config import get_settings
from app.main import app
from app.stream import STREAM, EventProducer, close_async_redis, get_async_redis, get_producer


class StubRedis:
    """A TCP server that speaks just enough RESP to leave commands unanswered on purpose."""

    def __init__(self) -> None:
        self.xadds: list[list[bytes]] = []
        self.unanswered_xadds = 0  # how many XADDs to swallow before replying
        self.silent = False  # answer nothing at all, the connection handshake included
        self.reply_delay = 0.0  # seconds to hold back the XADD reply

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while header := await reader.readline():
                command = []
                for _ in range(int(header[1:])):
                    length = int((await reader.readline())[1:])
                    command.append((await reader.readexactly(length + 2))[:-2])
                if self.silent:
                    continue
                if command[0] == b"XADD":
                    self.xadds.append(command)
                    if self.unanswered_xadds > 0:
                        self.unanswered_xadds -= 1
                        continue
                    await asyncio.sleep(self.reply_delay)
                    entry_id = f"{len(self.xadds)}-0".encode()
                    writer.write(b"$%d\r\n%s\r\n" % (len(entry_id), entry_id))
                elif command[0] == b"HELLO":
                    writer.write(b"%1\r\n$5\r\nproto\r\n:3\r\n")
                else:
                    writer.write(b"+OK\r\n")
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()


@pytest_asyncio.fixture
async def point_api_at(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator:
    def point(port: int) -> None:
        monkeypatch.setenv("REDIS_URL", f"redis://127.0.0.1:{port}/0")
        get_settings.cache_clear()

    await close_async_redis()
    yield point
    await close_async_redis()
    get_settings.cache_clear()


@pytest_asyncio.fixture
async def stub(point_api_at) -> AsyncIterator[StubRedis]:
    server_state = StubRedis()
    server = await asyncio.start_server(server_state.handle, "127.0.0.1", 0)
    point_api_at(server.sockets[0].getsockname()[1])
    yield server_state
    await close_async_redis()
    server.close()


async def _publish_and_time() -> tuple[Exception | None, float]:
    producer = await get_producer()
    started = time.perf_counter()
    try:
        await producer.publish({"event_id": "e1"})
    except redis.exceptions.RedisError as exc:
        return exc, time.perf_counter() - started
    return None, time.perf_counter() - started


async def test_publish_writes_one_json_field() -> None:
    client = fakeredis.FakeAsyncRedis()

    await EventProducer(client).publish({"service": "a"})

    [(_, fields)] = await client.xrange(STREAM)
    assert json.loads(fields[b"data"]) == {"service": "a"}


async def test_unanswered_publish_is_tried_three_times_then_times_out(stub: StubRedis) -> None:
    stub.unanswered_xadds = 99

    error, elapsed = await _publish_and_time()

    assert isinstance(error, redis.exceptions.TimeoutError)
    assert len(stub.xadds) == 3
    assert 3.0 <= elapsed < 4.2


async def test_retries_resend_the_same_event_without_trimming_the_stream(
    stub: StubRedis,
) -> None:
    stub.unanswered_xadds = 1

    error, elapsed = await _publish_and_time()

    assert error is None
    first, second = stub.xadds
    assert first == second
    assert b"MAXLEN" not in first
    assert 1.0 <= elapsed < 2.0


async def test_server_that_never_answers_is_given_up_within_the_deadline(
    stub: StubRedis,
) -> None:
    stub.silent = True

    error, elapsed = await _publish_and_time()

    assert error is not None
    assert elapsed < 4.5


async def test_client_still_works_after_a_publish_failed(stub: StubRedis) -> None:
    stub.silent = True
    await _publish_and_time()
    stub.silent = False

    error, _ = await _publish_and_time()

    assert error is None


async def test_deadline_cuts_off_a_publish_and_leaves_the_pool_usable(
    stub: StubRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.stream.PUBLISH_DEADLINE_SECONDS", 0.3)
    stub.reply_delay = 0.6

    error, elapsed = await _publish_and_time()

    assert isinstance(error, redis.exceptions.TimeoutError)
    assert str(error) == "Publish deadline exceeded"
    assert elapsed < 0.55
    assert not get_async_redis().connection_pool._in_use_connections
    stub.reply_delay = 0.0
    assert (await _publish_and_time())[0] is None


async def test_deadline_during_release_does_not_lose_the_connection(
    stub: StubRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.stream.PUBLISH_DEADLINE_SECONDS", 0.3)
    pool = get_async_redis().connection_pool
    stub.reply_delay = 0.1
    publish = asyncio.create_task(_publish_and_time())
    await asyncio.sleep(0.05)  # the connection is taken, the reply not yet sent

    async with pool._condition:  # release() has to wait for this, past the deadline
        await asyncio.sleep(0.4)
    await publish

    assert not pool._in_use_connections


async def test_refused_connection_fails_fast(point_api_at) -> None:
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()
    point_api_at(port)

    error, elapsed = await _publish_and_time()

    assert isinstance(error, redis.exceptions.ConnectionError)
    assert elapsed < 1.5


async def test_waiting_on_redis_leaves_the_event_loop_free(stub: StubRedis) -> None:
    stub.unanswered_xadds = 99
    ticks = 0

    async def tick() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.1)
            ticks += 1

    ticker = asyncio.create_task(tick())
    await _publish_and_time()
    ticker.cancel()

    assert ticks >= 25


async def test_pool_is_bounded() -> None:
    pool = get_async_redis().connection_pool

    assert pool.max_connections == 40
    assert pool.timeout == 1

    await close_async_redis()


async def test_api_shutdown_discards_the_client() -> None:
    async with app.router.lifespan_context(app):
        before = get_async_redis()

    assert get_async_redis() is not before

    await close_async_redis()
