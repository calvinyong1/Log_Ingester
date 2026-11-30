import asyncio
import json
import threading
from datetime import UTC, datetime

import fakeredis
import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import get_settings
from app.db import Base
from app.logging_config import request_id_var
from app.models import LogEvent
from app.stream import DEAD_STREAM, GROUP, STREAM, EventProducer, ensure_group
from app.worker.alerts import Notifier
from app.worker.batch import process_batch
from app.worker.consumer import Consumer


@pytest_asyncio.fixture
async def test_engine(tmp_path):
    # A file, not :memory:. The in-memory pool is one shared connection, so a test
    # polling for rows would roll back the running consumer's uncommitted insert.
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/consumer.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture(autouse=True)
def fast_settings(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("INGEST_BLOCK_MS", "20")
    get_settings.cache_clear()
    yield
    monkeypatch.undo()
    get_settings.cache_clear()


def _claim_idle(monkeypatch: pytest.MonkeyPatch, ms: int) -> None:
    # Below what config accepts, so tests needn't wait for entries to go idle.
    monkeypatch.setattr(get_settings(), "ingest_claim_idle_ms", ms)


def _setting(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
    monkeypatch.setenv(name, value)
    get_settings.cache_clear()


@pytest.fixture
def r() -> fakeredis.FakeStrictRedis:
    conn = fakeredis.FakeStrictRedis()
    ensure_group(conn)
    return conn


@pytest.fixture
def consumer(session_factory, r) -> Consumer:
    return Consumer(
        session_factory=session_factory,
        redis_conn=r,
        name="me",
        backoff_initial=0.001,
        backoff_max=0.002,
    )


def _publish(r, n: int = 1) -> None:
    for _ in range(n):
        EventProducer(r).publish(
            {
                "service": "svc",
                "level": "INFO",
                "message": "hi",
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )


def _read_as(r, name: str, start: str = ">", count: int = 1):
    return r.xreadgroup(GROUP, name, {STREAM: start}, count=count)


async def _rows(session_factory) -> int:
    async with session_factory() as session:
        return await session.scalar(select(func.count()).select_from(LogEvent))


def _pending(r) -> int:
    return r.xpending(STREAM, GROUP)["pending"]


def _outage(monkeypatch: pytest.MonkeyPatch, times: int | None, seen: list | None = None):
    calls = {"n": 0}

    async def flaky(entries, **kwargs):
        calls["n"] += 1
        if seen is not None:
            seen.append(kwargs["first_read"])
        if times is None or calls["n"] <= times:
            raise OperationalError("insert", {}, ConnectionError("refused"))
        return await process_batch(entries, **kwargs)

    monkeypatch.setattr("app.worker.consumer.process_batch", flaky)
    return calls


async def test_run_once_saves_acks_and_empties_the_stream(consumer, r, session_factory) -> None:
    _publish(r, 3)

    assert await consumer.run_once() == 3

    assert r.xlen(STREAM) == 0 and _pending(r) == 0
    assert await _rows(session_factory) == 3


async def test_run_once_reads_at_most_one_batch(consumer, r, monkeypatch) -> None:
    _setting(monkeypatch, "INGEST_BATCH_SIZE", "2")
    _publish(r, 3)

    assert await consumer.run_once() == 2
    assert r.xlen(STREAM) == 1


async def test_run_once_on_an_empty_stream_does_nothing(consumer) -> None:
    assert await consumer.run_once() == 0


async def test_outage_retries_without_dead_lettering(
    consumer, r, session_factory, monkeypatch, caplog
) -> None:
    seen: list[bool] = []
    _outage(monkeypatch, times=8, seen=seen)  # more failures than max deliveries
    _publish(r)

    await consumer.run_once()

    assert await _rows(session_factory) == 1
    assert r.xlen(DEAD_STREAM) == 0 and r.xlen(STREAM) == 0
    assert seen == [True] * 9
    errors = [x.getMessage() for x in caplog.records if x.levelname == "ERROR"]
    assert len(errors) == 8 and "OperationalError" in errors[-1] and "8" in errors[-1]


async def test_stop_during_retry_leaves_entries_pending(consumer, r, monkeypatch) -> None:
    calls = _outage(monkeypatch, times=None)
    _publish(r)

    task = asyncio.create_task(consumer.run_once())
    while calls["n"] == 0:
        await asyncio.sleep(0.001)
    consumer.stop.set()
    await asyncio.wait_for(task, 2)

    assert _pending(r) == 1 and r.xlen(STREAM) == 1


async def test_held_entries_are_refreshed_without_raising_deliveries(
    consumer, r, monkeypatch
) -> None:
    _claim_idle(monkeypatch, 60)
    seen: list[dict] = []

    async def slow(entries, **kwargs):
        await asyncio.sleep(0.2)
        seen.extend(r.xpending_range(STREAM, GROUP, "-", "+", 10))
        return await process_batch(entries, **kwargs)

    monkeypatch.setattr("app.worker.consumer.process_batch", slow)
    _publish(r)

    await consumer.run_once()

    (info,) = seen
    assert info["times_delivered"] == 1
    assert info["time_since_delivered"] < 60


async def test_recover_processes_own_and_abandoned_entries(
    consumer, r, session_factory, monkeypatch
) -> None:
    _claim_idle(monkeypatch, 0)
    seen: list[bool] = []
    _outage(monkeypatch, times=0, seen=seen)
    _publish(r, 2)
    _read_as(r, "me")
    _read_as(r, "dead-consumer")

    await consumer.recover()

    assert await _rows(session_factory) == 2
    assert r.xlen(STREAM) == 0 and _pending(r) == 0
    assert seen == [False, False]


async def test_recover_leaves_another_consumers_fresh_entry_alone(consumer, r) -> None:
    _publish(r)
    _read_as(r, "busy-consumer")

    await consumer.recover()

    assert _pending(r) == 1


@pytest.mark.parametrize("owner", ["me", "dead-consumer"])
async def test_entry_over_the_delivery_cap_is_dead_lettered_unprocessed(
    consumer, r, session_factory, monkeypatch, owner: str
) -> None:
    _claim_idle(monkeypatch, 0)
    _publish(r)
    _read_as(r, owner)
    for _ in range(5):
        _read_as(r, owner, start="0")

    await consumer.recover()

    assert await _rows(session_factory) == 0
    assert r.xlen(DEAD_STREAM) == 1 and r.xlen(STREAM) == 0


async def test_recover_acks_a_pending_id_whose_data_is_gone(consumer, r) -> None:
    _publish(r)
    [[_, [(entry_id, _)]]] = _read_as(r, "me")
    r.xdel(STREAM, entry_id)

    await asyncio.wait_for(consumer.recover(), 2)

    assert _pending(r) == 0 and r.xlen(DEAD_STREAM) == 0


async def _until(condition, seconds: float = 2.0) -> None:
    async with asyncio.timeout(seconds):
        while not await condition():
            await asyncio.sleep(0.01)


async def test_consumer_recreates_the_group_after_a_redis_wipe(
    consumer, r, session_factory
) -> None:
    stop = asyncio.Event()
    task = asyncio.create_task(consumer.run(stop))
    await asyncio.sleep(0.05)

    r.flushall()
    _publish(r)

    async def saved() -> bool:
        return await _rows(session_factory) == 1

    await _until(saved)
    stop.set()
    await asyncio.wait_for(task, 2)


def test_notifier_runs_send_off_thread_with_request_id_and_close_waits(monkeypatch) -> None:
    seen: list = []
    monkeypatch.setattr(
        "app.worker.alerts.send_alert",
        lambda **kwargs: seen.append(
            (request_id_var.get(), threading.current_thread() is threading.main_thread(), kwargs)
        ),
    )
    notifier = Notifier()

    token = request_id_var.set("req-9")
    notifier.submit(alert_id=1)
    request_id_var.reset(token)
    notifier.close()

    assert seen == [("req-9", False, {"alert_id": 1})]


def test_notifier_logs_a_sender_that_raises(monkeypatch, caplog) -> None:
    def boom(**kwargs: object) -> None:
        raise RuntimeError("bad payload " + json.dumps(kwargs))

    monkeypatch.setattr("app.worker.alerts.send_alert", boom)
    notifier = Notifier()

    notifier.submit(alert_id=1)
    notifier.close()

    assert any(x.levelname == "ERROR" for x in caplog.records)


async def test_run_prunes_alongside_ingest(consumer, monkeypatch) -> None:
    ran = asyncio.Event()

    async def fake_loop(stop, **kwargs):
        ran.set()
        await asyncio.Event().wait()  # run() must cancel it on the way out

    monkeypatch.setattr("app.worker.consumer.prune_loop", fake_loop)
    stop = asyncio.Event()
    task = asyncio.create_task(consumer.run(stop))

    await asyncio.wait_for(ran.wait(), 2)
    stop.set()
    await asyncio.wait_for(task, 2)
