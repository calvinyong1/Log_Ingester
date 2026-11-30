import logging
import uuid
from datetime import UTC, datetime, timedelta

import redis
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.concurrency import run_in_threadpool
from rq import Queue, Retry
from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import require_api_key
from app.config import Settings, get_settings
from app.db import get_session
from app.logging_config import request_id_var
from app.metrics import INGESTED
from app.models import LogEvent
from app.pagination import decode_cursor, encode_cursor
from app.queue import get_queue
from app.schemas import (
    HistogramBucket,
    LogEventAccepted,
    LogEventCursorPage,
    LogEventIn,
    LogEventOut,
    LogHistogram,
    LogLevel,
)
from app.sql import bucket_index

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/logs", tags=["logs"])

# Seconds before each retry of a failed job; the last value repeats.
RETRY_INTERVALS = [5, 30, 120]

LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
MIN_HISTOGRAM_SPAN = timedelta(seconds=60)


def _as_utc(value: datetime) -> datetime:
    # SQLite hands back naive datetimes and clients may send them; Postgres
    # timestamptz values are already aware. Treat naive as UTC.
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _escape_like(text: str) -> str:
    # Without this, a search for "50%" or "a_b" would treat % and _ as wildcards.
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _event_filters(
    service: str | None, levels: list[LogLevel] | None, q: str | None
) -> list:
    """Conditions shared by the list and histogram endpoints (time bounds differ)."""
    filters = []
    if service is not None:
        filters.append(LogEvent.service == service)
    if levels:
        filters.append(LogEvent.level.in_(levels))
    if q is not None and q.strip():
        pattern = f"%{_escape_like(q.strip())}%"
        filters.append(LogEvent.message.ilike(pattern, escape="\\"))
    return filters


@router.post(
    "",
    response_model=LogEventAccepted,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_api_key)],
)
async def ingest_log(
    payload: LogEventIn,
    queue: Queue = Depends(get_queue),
    settings: Settings = Depends(get_settings),
) -> LogEventAccepted:
    timestamp = payload.timestamp or datetime.now(UTC)
    event_id = payload.event_id or uuid.uuid4().hex
    try:
        # enqueue is a blocking Redis call; keep it off the event loop.
        await run_in_threadpool(
            queue.enqueue,
            "app.worker.tasks.process_log_event",
            {
                "event_id": event_id,
                "request_id": request_id_var.get(),
                "service": payload.service,
                "level": payload.level,
                "message": payload.message,
                "timestamp": timestamp.isoformat(),
            },
            retry=Retry(max=settings.job_max_retries, interval=RETRY_INTERVALS),
            job_timeout=settings.job_timeout_seconds,
        )
    except redis.exceptions.RedisError as exc:
        logger.exception("Failed to enqueue log event")
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Ingest queue unavailable, retry shortly"
        ) from exc
    INGESTED.labels(level=payload.level).inc()
    return LogEventAccepted(
        event_id=event_id,
        service=payload.service,
        level=payload.level,
        message=payload.message,
        timestamp=timestamp,
    )


@router.get("/services", response_model=list[str])
async def list_services(session: AsyncSession = Depends(get_session)) -> list[str]:
    result = await session.execute(
        select(LogEvent.service).distinct().order_by(LogEvent.service)
    )
    return list(result.scalars().all())


@router.get("/histogram", response_model=LogHistogram)
async def log_histogram(
    service: str | None = None,
    level: list[LogLevel] | None = Query(None),
    q: str | None = Query(
        None, max_length=200, description="Case-insensitive substring of the message"
    ),
    start: datetime | None = Query(None, description="Inclusive lower bound on timestamp"),
    end: datetime | None = Query(None, description="Exclusive upper bound on timestamp"),
    buckets: int = Query(24, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
) -> LogHistogram:
    filters = _event_filters(service, level, q)

    end = _as_utc(end) if end is not None else datetime.now(UTC)
    if start is None:
        earliest = await session.scalar(
            select(func.min(LogEvent.timestamp)).where(*filters, LogEvent.timestamp < end)
        )
        start = _as_utc(earliest) if earliest else end - MIN_HISTOGRAM_SPAN
    else:
        start = _as_utc(start)

    # Avoids zero-width buckets when everything falls on one instant.
    span = max(end - start, MIN_HISTOGRAM_SPAN)
    end = start + span
    width = span.total_seconds() / buckets

    idx = bucket_index(LogEvent.timestamp, start.timestamp(), width)
    # Group via a subquery: Postgres won't match a GROUP BY expression to the
    # SELECT one when each copy carries its own bind parameters.
    binned = (
        select(idx.label("bucket"), LogEvent.level.label("level"))
        .where(*filters, LogEvent.timestamp >= start, LogEvent.timestamp < end)
        .subquery()
    )
    rows = await session.execute(
        select(binned.c.bucket, binned.c.level, func.count()).group_by(
            binned.c.bucket, binned.c.level
        )
    )

    counts = [dict.fromkeys(LEVELS, 0) for _ in range(buckets)]
    total = 0
    for bucket, row_level, n in rows:
        if row_level not in LEVELS:
            continue
        # Clamp guards float rounding right at the last boundary.
        counts[min(max(bucket, 0), buckets - 1)][row_level] += n
        total += n

    return LogHistogram(
        buckets=[
            HistogramBucket(
                start=start + timedelta(seconds=width * i),
                end=start + timedelta(seconds=width * (i + 1)),
                counts=counts[i],
            )
            for i in range(buckets)
        ],
        total=total,
    )


@router.get("", response_model=LogEventCursorPage)
async def list_logs(
    service: str | None = None,
    level: list[LogLevel] | None = Query(None),
    q: str | None = Query(
        None, max_length=200, description="Case-insensitive substring of the message"
    ),
    start: datetime | None = Query(None, description="Inclusive lower bound on timestamp"),
    end: datetime | None = Query(None, description="Exclusive upper bound on timestamp"),
    limit: int = Query(100, ge=1, le=1000),
    cursor: str | None = Query(
        None, max_length=200, description="next_cursor from the previous page"
    ),
    session: AsyncSession = Depends(get_session),
) -> LogEventCursorPage:
    filters = _event_filters(service, level, q)
    if start is not None:
        filters.append(LogEvent.timestamp >= start)
    if end is not None:
        filters.append(LogEvent.timestamp < end)
    if cursor is not None:
        try:
            cursor_timestamp, cursor_id = decode_cursor(cursor)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Invalid cursor") from exc
        filters.append(
            tuple_(LogEvent.timestamp, LogEvent.id) < tuple_(cursor_timestamp, cursor_id)
        )

    # id breaks ties between events with the same timestamp, which keyset paging
    # needs: without it a page boundary inside a tie would skip or repeat rows.
    # One extra row says whether an older page exists, so there is no COUNT(*).
    rows = (
        (
            await session.execute(
                select(LogEvent)
                .where(*filters)
                .order_by(LogEvent.timestamp.desc(), LogEvent.id.desc())
                .limit(limit + 1)
            )
        )
        .scalars()
        .all()
    )
    page = rows[:limit]
    next_cursor = (
        encode_cursor(page[-1].timestamp, page[-1].id) if len(rows) > limit else None
    )
    return LogEventCursorPage(
        items=[LogEventOut.model_validate(e) for e in page], next_cursor=next_cursor
    )
