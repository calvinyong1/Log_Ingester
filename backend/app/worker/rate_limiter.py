import time
import uuid
from dataclasses import dataclass

ERROR_LEVELS = {"ERROR", "CRITICAL"}


@dataclass
class WindowCounts:
    total: int
    errors: int

    @property
    def error_rate(self) -> float:
        return self.errors / self.total if self.total else 0.0


class ErrorRateTracker:
    """Rolling per-service event/error counts backed by Redis sorted sets.

    Two ZSETs per service (`events:{service}`, `errors:{service}`) hold one
    member per processed event, scored by processing time — not the event's
    self-reported timestamp, since the window tracks recent arrival rate.
    Each `record()` call trims entries older than `window_seconds` first.
    """

    def __init__(self, redis_conn, window_seconds: int):
        self._redis = redis_conn
        self._window_seconds = window_seconds

    def record(
        self,
        service: str,
        level: str,
        now: float | None = None,
        event_id: str | None = None,
    ) -> WindowCounts:
        return self.record_many([(service, level, event_id)], now=now)[0]

    def record_many(
        self, events: list[tuple[str, str, str | None]], now: float | None = None
    ) -> list[WindowCounts]:
        """Add (service, level, event_id) events in one round trip.

        Returns each service's counts as of that event, so a burst inside a batch
        is seen even when later events dilute it.
        """
        if not events:
            return []
        now = time.time() if now is None else now
        cutoff = now - self._window_seconds

        pipe = self._redis.pipeline()
        count_positions = []
        for service, level, event_id in events:
            events_key = f"events:{service}"
            errors_key = f"errors:{service}"
            # With an event_id the member is stable, so a redelivered event is counted
            # once (ZADD NX leaves the existing entry and its score alone).
            member = f"id:{event_id}" if event_id else f"{now}:{uuid.uuid4().hex}"
            pipe.zadd(events_key, {member: now}, nx=True)
            pipe.zremrangebyscore(events_key, 0, cutoff)
            pipe.expire(events_key, self._window_seconds * 2)
            if level in ERROR_LEVELS:
                pipe.zadd(errors_key, {member: now}, nx=True)
            pipe.zremrangebyscore(errors_key, 0, cutoff)
            pipe.expire(errors_key, self._window_seconds * 2)
            pipe.zcard(events_key)
            pipe.zcard(errors_key)
            count_positions.append(len(pipe) - 2)
        results = pipe.execute()

        return [WindowCounts(total=results[i], errors=results[i + 1]) for i in count_positions]

    def acquire_alert_cooldown(self, service: str, cooldown_seconds: int) -> bool:
        """True if an alert should fire now; False if one already fired recently."""
        key = f"alert_cooldown:{service}"
        return bool(self._redis.set(key, "1", nx=True, ex=cooldown_seconds))

    def release_alert_cooldown(self, service: str) -> None:
        """Give the cooldown back when the alert it guarded was never recorded."""
        self._redis.delete(f"alert_cooldown:{service}")
