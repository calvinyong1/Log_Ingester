from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://postgres:postgres@db:5432/logs"
    redis_url: str = "redis://redis:6379/0"
    env: str = "development"
    log_level: str = "INFO"
    # "json" for log tools, "text" for reading the output yourself.
    log_format: Literal["json", "text"] = "json"
    api_key: str | None = None

    # Comma-separated list of origins allowed to hit the API from a browser,
    # e.g. "http://localhost:5173,http://localhost:3000"
    cors_origins: str = "http://localhost:5173"

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    # Rolling per-service error-rate window used by the worker
    error_rate_window_seconds: int = 300
    error_rate_threshold: float = 0.5
    error_rate_min_events: int = 5
    alert_cooldown_seconds: int = 300
    alert_webhook_url: str | None = None
    # Webhook delivery: attempts include the first try, with 1s then 2s backoff.
    webhook_max_attempts: int = 3
    webhook_timeout_seconds: float = 5.0

    # Ingest: how often a failed worker job is retried and how long one may run.
    job_max_retries: int = 3
    job_timeout_seconds: int = 60
    # Consumer: events saved per batch, and how long an idle read blocks.
    ingest_batch_size: int = Field(500, ge=1, le=5000)
    ingest_block_ms: int = 1000
    # Unacknowledged entries idle this long are taken over from a dead consumer;
    # one delivered more than ingest_max_deliveries times is set aside.
    ingest_claim_idle_ms: int = 90000
    ingest_max_deliveries: int = 5
    batch_timeout_seconds: int = 60
    # Producer-supplied timestamps outside this range are rejected: they would
    # land far from where the dashboard and rolling window look.
    timestamp_max_future_seconds: int = 300
    timestamp_max_age_days: int = 30

    # Rows older than this are deleted from both log_events and alerts. One period
    # for both keeps an alert's drill-down whole in the normal case; events a producer
    # backfilled with old timestamps are pruned by that timestamp, so they can go first.
    # 0 turns pruning off. Keep METRICS_RETENTION (Prometheus) in step with it.
    retention_days: int = 15
    prune_interval_seconds: int = 3600
    # Rows per DELETE; each batch commits on its own so ingest is never blocked
    # behind one huge delete.
    prune_batch_size: int = 5000


@lru_cache
def get_settings() -> Settings:
    return Settings()
