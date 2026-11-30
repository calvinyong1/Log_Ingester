import itertools
import json
import time
from datetime import UTC, datetime

import fakeredis
import httpx
import pytest
import redis
from sqlalchemy import select
from sqlalchemy.exc import DataError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.logging_config import request_id_var
from app.models import Alert, LogEvent
from app.sql import insert_events
from app.stream import DEAD_STREAM, Entry
from app.worker.batch import is_data_error, process_batch

_sequence = itertools.count()


def _payload(service: str = "svc", level: str = "INFO", message: str = "hi") -> dict:
    return {
        "service": service,
        "level": level,
        "message": message,
        "timestamp": datetime.now(UTC).isoformat(),
    }


def entry(payload: dict, id: str | None = None, deliveries: int = 1) -> Entry:
    id = id or f"{int(time.time() * 1000)}-{next(_sequence)}"
    return Entry(id, json.dumps(payload).encode(), deliveries)


@pytest.fixture
def redis_conn() -> fakeredis.FakeStrictRedis:
    return fakeredis.FakeStrictRedis()


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    calls: list[dict] = []
    monkeypatch.setattr("app.worker.batch.send_alert", lambda **kwargs: calls.append(kwargs))
    return calls


async def _rows(factory: async_sessionmaker[AsyncSession], model=LogEvent) -> list:
    async with factory() as session:
        return list((await session.execute(select(model))).scalars().all())


async def _one_at_a_time(factory, redis_conn, payloads: list[dict]) -> None:
    for p in payloads:
        await process_batch([entry(p)], session_factory=factory, redis_conn=redis_conn)


def _burst(n: int) -> list[dict]:
    return [_payload("checkout", "ERROR") for _ in range(n)]


async def test_batch_persists_to_db(session_factory, redis_conn) -> None:
    result = await process_batch(
        [entry(_payload("checkout")), entry(_payload("auth"))],
        session_factory=session_factory,
        redis_conn=redis_conn,
    )

    assert (result.inserted, result.duplicates, result.dead) == (2, 0, 0)
    assert sorted(r.service for r in await _rows(session_factory)) == ["auth", "checkout"]


async def test_low_volume_does_not_alert(session_factory, redis_conn, sent) -> None:
    await _one_at_a_time(session_factory, redis_conn, _burst(3))

    assert sent == []
    assert await _rows(session_factory, Alert) == []


async def test_alert_is_saved_and_sent_with_the_numbers_that_tripped_it(
    session_factory, redis_conn, sent
) -> None:
    levels = ["ERROR", "ERROR", "ERROR", "INFO", "INFO"]

    await _one_at_a_time(session_factory, redis_conn, [_payload("checkout", x) for x in levels])

    (alert,) = await _rows(session_factory, Alert)
    assert (alert.service, alert.total, alert.errors) == ("checkout", 5, 3)
    assert alert.error_rate == pytest.approx(0.6)
    assert alert.threshold == 0.5
    assert alert.window_seconds == 300
    (call,) = sent
    assert (call["service"], call["total"], call["errors"]) == ("checkout", 5, 3)
    assert call["alert_id"] == alert.id
    assert call["fired_at"].tzinfo is not None
    assert call["fired_at"] == alert.fired_at.replace(tzinfo=call["fired_at"].tzinfo)


async def test_alert_respects_cooldown(session_factory, redis_conn, sent) -> None:
    await _one_at_a_time(session_factory, redis_conn, _burst(10))

    assert len(sent) == 1
    assert len(await _rows(session_factory, Alert)) == 1


async def test_one_batch_fires_the_alert_at_the_event_that_crossed(
    session_factory, redis_conn, sent
) -> None:
    levels = ["ERROR"] * 5 + ["INFO"] * 20  # diluted below 50% by the end

    await process_batch(
        [entry(_payload("checkout", x)) for x in levels],
        session_factory=session_factory,
        redis_conn=redis_conn,
    )

    (alert,) = await _rows(session_factory, Alert)
    assert (alert.total, alert.errors) == (5, 5)


async def test_each_service_in_a_batch_can_alert_once(session_factory, redis_conn, sent) -> None:
    payloads = [_payload(s, "ERROR") for _ in range(8) for s in ("a", "b")]

    await process_batch(
        [entry(p) for p in payloads], session_factory=session_factory, redis_conn=redis_conn
    )

    assert sorted(call["service"] for call in sent) == ["a", "b"]


def _fail_alert_inserts(monkeypatch: pytest.MonkeyPatch, times: int) -> dict:
    calls = {"n": 0}

    def flaky(**kwargs: object) -> Alert:
        calls["n"] += 1
        if calls["n"] <= times:
            raise RuntimeError("db down")
        return Alert(**kwargs)

    monkeypatch.setattr("app.worker.batch.Alert", flaky)
    return calls


async def test_failed_alert_insert_releases_cooldown_and_sends_nothing(
    session_factory, redis_conn, sent, monkeypatch
) -> None:
    _fail_alert_inserts(monkeypatch, times=1)

    await _one_at_a_time(session_factory, redis_conn, _burst(5))

    assert sent == []
    assert await _rows(session_factory, Alert) == []
    assert redis_conn.exists("alert_cooldown:checkout") == 0


@pytest.mark.parametrize("batched", [False, True])
async def test_alert_is_sent_once_the_insert_works_again(
    session_factory, redis_conn, sent, monkeypatch, batched: bool
) -> None:
    _fail_alert_inserts(monkeypatch, times=1)
    payloads = _burst(6)

    if batched:
        await process_batch(
            [entry(p) for p in payloads], session_factory=session_factory, redis_conn=redis_conn
        )
    else:
        await _one_at_a_time(session_factory, redis_conn, payloads)

    assert len(sent) == 1
    assert len(await _rows(session_factory, Alert)) == 1


async def test_alert_inserts_are_attempted_at_most_three_times_per_batch(
    session_factory, redis_conn, sent, monkeypatch
) -> None:
    calls = _fail_alert_inserts(monkeypatch, times=100)

    await process_batch(
        [entry(p) for p in _burst(20)], session_factory=session_factory, redis_conn=redis_conn
    )

    assert calls["n"] == 3


@pytest.fixture
def webhook_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ALERT_WEBHOOK_URL", "https://example.com/hook")
    get_settings.cache_clear()
    yield
    monkeypatch.undo()
    get_settings.cache_clear()


async def test_webhook_failure_keeps_cooldown_and_does_not_raise(
    session_factory, redis_conn, monkeypatch, webhook_env
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise httpx.ConnectError("down")

    monkeypatch.setattr("app.worker.alerts.httpx.post", refuse)
    monkeypatch.setattr("app.worker.alerts.time.sleep", lambda _: None)

    await _one_at_a_time(session_factory, redis_conn, _burst(5))

    assert len(await _rows(session_factory, Alert)) == 1
    assert redis_conn.exists("alert_cooldown:checkout") == 1


async def test_notify_replaces_the_default_sender(session_factory, redis_conn, sent) -> None:
    calls: list[dict] = []

    await process_batch(
        [entry(p) for p in _burst(5)],
        session_factory=session_factory,
        redis_conn=redis_conn,
        notify=lambda **kwargs: calls.append(kwargs),
    )

    assert len(calls) == 1 and sent == []


async def test_redelivered_event_is_stored_once_but_still_counted(
    session_factory, redis_conn
) -> None:
    payload = {**_payload("checkout"), "event_id": "evt-1"}

    await _one_at_a_time(session_factory, redis_conn, [payload])
    redis_conn.flushall()  # simulate the Redis write that never happened
    await _one_at_a_time(session_factory, redis_conn, [payload])

    assert len(await _rows(session_factory)) == 1
    assert redis_conn.zcard("events:checkout") == 1


async def test_redelivered_event_that_redis_already_has_is_not_counted_twice(
    session_factory, redis_conn
) -> None:
    payload = {**_payload("checkout", "ERROR"), "event_id": "evt-2"}

    await _one_at_a_time(session_factory, redis_conn, [payload, payload])

    assert redis_conn.zcard("events:checkout") == 1
    assert redis_conn.zcard("errors:checkout") == 1


async def test_duplicate_event_ids_in_one_batch_store_one_row(session_factory, redis_conn) -> None:
    p = {**_payload(), "event_id": "evt-1"}

    result = await process_batch(
        [entry(p), entry(p)], session_factory=session_factory, redis_conn=redis_conn
    )

    assert (result.inserted, result.duplicates) == (1, 1)
    assert len(await _rows(session_factory)) == 1


async def test_alert_runs_with_the_request_id_of_its_event_and_resets_it(
    session_factory, redis_conn
) -> None:
    seen: list[str | None] = []
    payloads = [{**p, "request_id": f"req-{i}"} for i, p in enumerate(_burst(7))]

    await process_batch(
        [entry(p) for p in payloads],
        session_factory=session_factory,
        redis_conn=redis_conn,
        notify=lambda **kwargs: seen.append(request_id_var.get()),
    )

    assert seen == ["req-4"]  # the fifth event crossed the threshold
    assert request_id_var.get() is None


async def test_each_event_gets_a_debug_line_with_its_request_id(
    session_factory, redis_conn, caplog
) -> None:
    caplog.set_level("DEBUG", logger="app.worker.batch")

    await _one_at_a_time(session_factory, redis_conn, [{**_payload(), "request_id": "req-9"}])

    assert any(getattr(r, "request_id", None) == "req-9" for r in caplog.records)


@pytest.mark.parametrize(
    "data",
    [
        b"{bad",
        b"[1]",
        json.dumps({"service": "s", "level": "INFO", "message": "m"}).encode(),
        json.dumps({**_payload(), "timestamp": "yesterday"}).encode(),
    ],
)
async def test_unparseable_entry_is_dead_lettered_and_the_rest_saved(
    session_factory, redis_conn, data: bytes
) -> None:
    result = await process_batch(
        [Entry("1-0", data), entry(_payload())],
        session_factory=session_factory,
        redis_conn=redis_conn,
    )

    assert (result.inserted, result.dead) == (1, 1)
    assert redis_conn.xlen(DEAD_STREAM) == 1


async def test_row_rejected_by_the_database_is_isolated(
    session_factory, redis_conn, monkeypatch
) -> None:
    def picky(dialect: str, rows: list[dict]):
        if any(row["message"] == "poison" for row in rows):
            raise DataError("insert", {}, Exception("invalid byte sequence"))
        return insert_events(dialect, rows)

    monkeypatch.setattr("app.worker.batch.insert_events", picky)

    result = await process_batch(
        [entry(_payload(message=m)) for m in ("a", "poison", "b")],
        session_factory=session_factory,
        redis_conn=redis_conn,
    )

    assert (result.inserted, result.dead) == (2, 1)
    assert redis_conn.xlen(DEAD_STREAM) == 1
    assert redis_conn.zcard("events:svc") == 2


async def test_connection_error_raises_and_dead_letters_nothing(
    session_factory, redis_conn, monkeypatch
) -> None:
    def down(dialect: str, rows: list[dict]):
        raise OperationalError("insert", {}, ConnectionError("refused"))

    monkeypatch.setattr("app.worker.batch.insert_events", down)

    with pytest.raises(OperationalError):
        await process_batch(
            [entry(_payload())], session_factory=session_factory, redis_conn=redis_conn
        )

    assert redis_conn.xlen(DEAD_STREAM) == 0
    assert redis_conn.exists("events:svc") == 0


class _Orig(Exception):
    def __init__(self, sqlstate: str | None) -> None:
        self.sqlstate = sqlstate


@pytest.mark.parametrize(
    ("sqlstate", "expected"),
    [("22021", True), ("23502", True), ("42P01", False), ("25006", False), (None, False)],
)
def test_data_errors_are_recognised_by_sqlstate(sqlstate: str | None, expected: bool) -> None:
    from sqlalchemy.exc import DBAPIError

    assert is_data_error(DBAPIError("q", {}, _Orig(sqlstate))) is expected


async def test_first_read_records_wait_from_the_entry_id(session_factory, redis_conn) -> None:
    published = f"{int((time.time() - 2) * 1000)}-0"

    await process_batch(
        [entry(_payload(), id=published)], session_factory=session_factory, redis_conn=redis_conn
    )

    assert int(redis_conn.hget("metrics:queue_wait", "count")) == 1
    assert float(redis_conn.hget("metrics:queue_wait", "sum")) == pytest.approx(2.0, abs=0.5)


async def test_a_reread_records_no_wait(session_factory, redis_conn) -> None:
    await process_batch(
        [entry(_payload())],
        session_factory=session_factory,
        redis_conn=redis_conn,
        first_read=False,
    )

    assert redis_conn.exists("metrics:queue_wait") == 0


async def test_a_redis_error_while_recording_the_wait_does_not_fail_the_batch(
    session_factory, redis_conn, monkeypatch, caplog
) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise redis.exceptions.RedisError("down")

    monkeypatch.setattr("app.worker.batch.record_queue_waits", boom)

    await _one_at_a_time(session_factory, redis_conn, [_payload()])

    assert len(await _rows(session_factory)) == 1
    assert any(r.levelname == "WARNING" for r in caplog.records)
