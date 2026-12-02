"""Save a batch of stream entries, update the error windows and fire alerts."""

import asyncio
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import redis
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings, get_settings
from app.logging_config import request_id_var
from app.metrics import record_queue_waits
from app.models import Alert
from app.sql import insert_events
from app.stream import Entry, dead_letter
from app.worker.alerts import send_alert
from app.worker.rate_limiter import ErrorRateTracker, WindowCounts

logger = logging.getLogger("app.worker.batch")

# Per service and batch: with the database failing, every later event over the
# threshold would otherwise try its own insert.
MAX_ALERT_ATTEMPTS = 3


@dataclass
class BatchResult:
    inserted: int
    duplicates: int
    dead: int


@dataclass
class _Event:
    entry: Entry
    row: dict
    request_id: str | None


def is_data_error(exc: BaseException) -> bool:
    """True when the row's own content is at fault, so retrying can't succeed.

    Everything else (connection, missing table, read-only, disk full) must count
    as temporary: setting such events aside would lose good data.
    """
    if isinstance(exc, DataError | IntegrityError):
        return True
    sqlstate = getattr(getattr(exc, "orig", None), "sqlstate", None)
    # Classes 22 (data exception) and 23 (integrity constraint violation).
    return isinstance(sqlstate, str) and sqlstate[:2] in ("22", "23")


def _parse(entry: Entry) -> _Event:
    payload = json.loads(entry.data)
    row = {key: payload[key] for key in ("service", "level", "message")}
    if not all(isinstance(value, str) for value in row.values()):
        raise ValueError("service, level and message must be strings")
    row["event_id"] = payload.get("event_id")
    row["timestamp"] = datetime.fromisoformat(payload["timestamp"])
    return _Event(entry, row, payload.get("request_id"))


async def _insert(session_factory: async_sessionmaker, rows: list[dict], timeout: float) -> int:
    async def run() -> int:
        async with session_factory() as session:
            statement = insert_events(session.get_bind().dialect.name, rows)
            inserted = len((await session.execute(statement)).all())
            await session.commit()
            return inserted

    return await asyncio.wait_for(run(), timeout)


async def _save(
    session_factory: async_sessionmaker, events: list[_Event], timeout: float
) -> tuple[int, list[_Event], list[tuple[_Event, str]]]:
    """Returns rows inserted, the events now stored, and those the database rejects."""
    if not events:
        return 0, [], []
    try:
        return await _insert(session_factory, [e.row for e in events], timeout), events, []
    except Exception as exc:
        if not is_data_error(exc):
            raise
    inserted, stored, rejected = 0, [], []
    for event in events:
        try:
            inserted += await _insert(session_factory, [event.row], timeout)
            stored.append(event)
        except Exception as exc:
            if not is_data_error(exc):
                raise
            rejected.append((event, f"{type(exc).__name__}: {exc.__cause__ or exc}"[:500]))
    return inserted, stored, rejected


async def process_batch(
    entries: list[Entry],
    *,
    session_factory: async_sessionmaker,
    redis_conn: redis.Redis,
    first_read: bool = True,
    notify: Callable[..., None] | None = None,
) -> BatchResult:
    """Raises on any error that isn't the data's fault; the caller retries and acks.

    Safe to repeat: stored rows are skipped by event_id and the windows ignore
    members they already hold.
    """
    settings = get_settings()
    events: list[_Event] = []
    bad: list[tuple[Entry, str, str | None]] = []
    for entry in entries:
        try:
            events.append(_parse(entry))
        except (ValueError, KeyError, TypeError) as exc:
            bad.append((entry, f"invalid payload: {type(exc).__name__}: {exc}"[:500], None))

    inserted, stored, rejected = await _save(
        session_factory, events, settings.batch_timeout_seconds
    )
    bad += [(event.entry, error, event.request_id) for event, error in rejected]
    # Written only once the inserts are through, so a retried batch doesn't
    # set the same entry aside twice.
    for entry, error, request_id in bad:
        dead_letter(redis_conn, entry, error)
        logger.error(
            "Set aside entry %s: %s",
            entry.id,
            error,
            extra={"request_id": request_id, "deliveries": entry.deliveries},
        )

    tracker = ErrorRateTracker(redis_conn, window_seconds=settings.error_rate_window_seconds)
    counts = tracker.record_many(
        [(e.row["service"], e.row["level"], e.row["event_id"]) for e in stored]
    )
    await _raise_alerts(
        stored,
        counts,
        tracker=tracker,
        session_factory=session_factory,
        settings=settings,
        notify=notify or send_alert,
    )

    if first_read:
        _record_waits(redis_conn, entries)
    if logger.isEnabledFor(logging.DEBUG):
        for event in stored:
            logger.debug(
                "Event saved",
                extra={"request_id": event.request_id, "service": event.row["service"]},
            )
    return BatchResult(inserted=inserted, duplicates=len(stored) - inserted, dead=len(bad))


def _record_waits(redis_conn: redis.Redis, entries: list[Entry]) -> None:
    """A stream id starts with the millisecond it was added. Metrics must never
    fail a batch, so a Redis error here is logged and ignored."""
    now = time.time()
    waits = [now - int(entry.id.split("-")[0]) / 1000 for entry in entries]
    try:
        record_queue_waits(redis_conn, waits)
    except redis.exceptions.RedisError:
        logger.warning("Could not record queue wait", exc_info=True)


async def _raise_alerts(
    events: list[_Event],
    counts: list[WindowCounts],
    *,
    tracker: ErrorRateTracker,
    session_factory: async_sessionmaker,
    settings: Settings,
    notify: Callable[..., None],
) -> None:
    settled: set[str] = set()
    failures: dict[str, int] = {}
    for event, window in zip(events, counts, strict=True):
        service = event.row["service"]
        if (
            service in settled
            or window.total < settings.error_rate_min_events
            or window.error_rate < settings.error_rate_threshold
        ):
            continue
        token = request_id_var.set(event.request_id)
        try:
            cooling = not tracker.acquire_alert_cooldown(service, settings.alert_cooldown_seconds)
            if cooling or await _fire(
                service, window, tracker, session_factory, settings, notify
            ):
                settled.add(service)
            else:
                failures[service] = failures.get(service, 0) + 1
                if failures[service] >= MAX_ALERT_ATTEMPTS:
                    settled.add(service)
        finally:
            request_id_var.reset(token)


async def _fire(
    service: str,
    window: WindowCounts,
    tracker: ErrorRateTracker,
    session_factory: async_sessionmaker,
    settings: Settings,
    notify: Callable[..., None],
) -> bool:
    # The cooldown also serves as the lock that stops two consumers inserting the
    # same alert, so it is taken first. If the row can't be saved it is given
    # back: nothing was recorded or sent, and a later error event trips the
    # alert again.
    fired_at = datetime.now(UTC)

    async def save() -> int:
        async with session_factory() as session:
            alert = Alert(
                service=service,
                fired_at=fired_at,
                window_seconds=settings.error_rate_window_seconds,
                total=window.total,
                errors=window.errors,
                error_rate=window.error_rate,
                threshold=settings.error_rate_threshold,
            )
            session.add(alert)
            await session.flush()
            alert_id = alert.id
            await session.commit()
            return alert_id

    try:
        alert_id = await asyncio.wait_for(save(), settings.batch_timeout_seconds)
    except Exception:
        tracker.release_alert_cooldown(service)
        logger.exception("Failed to record alert for %s", service)
        return False

    notify(
        alert_id=alert_id,
        fired_at=fired_at,
        service=service,
        total=window.total,
        errors=window.errors,
        error_rate=window.error_rate,
        webhook_url=settings.alert_webhook_url,
        max_attempts=settings.webhook_max_attempts,
        timeout_seconds=settings.webhook_timeout_seconds,
    )
    return True
