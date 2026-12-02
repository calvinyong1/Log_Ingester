# Log Monitor

Real-time log monitoring service: ingest application logs over HTTP, store them in
Postgres, detect anomalies with a Redis Streams consumer, and visualise the stream in a
React dashboard.

## Stack

- **Backend:** FastAPI, async SQLAlchemy 2.0, Postgres 16, Alembic
- **Queue:** Redis 7 Streams, read in batches by one consumer
- **Frontend:** Vite + React + TypeScript, Recharts
- **Infra:** Docker Compose, run locally

## Status

Backend, consumer, and dashboard all work end to end locally via Docker
Compose. Deployment is out of scope for now (see Future improvements).

- `POST /logs` — requires an `X-API-Key` header; adds a log event to a Redis Stream; returns `202` with an `event_id` (no database `id` — the consumer saves it asynchronously). Messages are capped at 8192 characters and timestamps must be within the last 30 days and no more than 5 minutes ahead (`422` otherwise). Delivery is at least once and a redelivered `event_id` is stored once. Callers may send their own `event_id` (up to 64 characters of letters, digits, `.`, `_`, `:` and `-`) so a resend after a timeout is safe. If Redis can't take the event (three attempts within 4 s) it returns `503`
- `GET /logs` — query with filters (`service`, `level` (repeat it for several), `q` (case-insensitive substring of the message), `start`, `end`, `limit`, `cursor`); open, so the browser dashboard needs no secret. It is cursor-paged: the response is `{items, next_cursor}` (newest first, ties by id), and passing `next_cursor` back as `cursor` returns the next, older page; `next_cursor` is null on the last page. There is no `total`, because counting every match on each poll is what this avoids; the dashboard's "Events in range" tile comes from `/logs/histogram`. `q` scans the rows the other filters leave, so it stays quick at this scale; for large tables the next step is a `pg_trgm` GIN index on `message`
- `GET /logs/services` — distinct service names, sorted; feeds the dashboard's service filter
- `GET /logs/histogram` — per-level event counts in fixed time buckets (`service`, `level`, `q`, `start`, `end`, `buckets`; same filters as `GET /logs`), computed in the database so the chart covers the whole range
- `GET /services/error-rates` — each service's current rolling error rate from the consumer's Redis window, plus the configured window, threshold and minimum event count
- `worker` service — reads the stream in batches, saves each batch to Postgres in one insert and acknowledges it only after the commit (see Ingest consumer), tracks a rolling per-service error rate, and alerts (stdout + optional webhook) when it crosses threshold. Each alert is saved to an `alerts` table first (if that insert fails, the cooldown is released so the next error retries it). The webhook gets a JSON body with a Discord-compatible `content` field plus `alert_id`, `fired_at`, `service`, `total`, `errors` and `error_rate`, and is tried up to 3 times on a transport error or non-2xx response. Mentions are disabled in the payload, so a service named `@everyone` can't ping a Discord server
- `GET /alerts` and `GET /alerts/{id}/events` — alert history and the events inside the window that tripped each alert; read-only and open. Only the consumer writes alerts, so the browser has no write path
- Dashboard — live filtered feed with pagination and Pause, a services rail showing each service's alert state, a stacked-by-severity chart and stat tiles that cover the whole range, and alert history
- SQLAlchemy schema + Alembic migrations for `log_events` and `alerts`
- `GET /metrics` — Prometheus text with the ingest count, queue depth, failed-event count and queue wait time; Prometheus and Grafana run in the dev compose file and the dashboard embeds the Grafana panels (see Metrics)
- Docker Compose for `api` + `worker` + `frontend` + `db` + `redis` + `prometheus` + `grafana`

## Quickstart

```bash
cp .env.example .env
# put a real key in .env:
python3 -c "import secrets; print(secrets.token_urlsafe(32))"

docker compose up --build
```

After changing backend code, rebuild just those services with
`docker compose up -d --build api worker` (their code is baked into the images; the
frontend source is mounted and hot-reloads).

`.env` (next to `docker-compose.yml`) is gitignored. Compose substitutes
`API_KEY` from it into the `api` container. If it's missing or empty, every
`POST /logs` is rejected with `401`.

Then, with the same key exported in your shell (`export API_KEY=...`):

```bash
# Ingest (202 — the worker persists it asynchronously)
curl -X POST http://localhost:8000/logs \
  -H "X-API-Key: $API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"service":"auth-api","level":"ERROR","message":"boom","timestamp":"2026-04-25T12:00:00Z"}'

# Query (give the worker a moment to catch up)
curl 'http://localhost:8000/logs?service=auth-api&level=ERROR&limit=10'
# several levels and a message search:
curl 'http://localhost:8000/logs?level=ERROR&level=WARNING&q=timeout'
```

- API docs: http://localhost:8000/docs
- Dashboard: http://localhost:5173

## Demo

A full walkthrough that shows ingestion, the dashboard, auth, and an alert.
It runs against the local stack and takes about five minutes.

### 1. Start from a clean slate

```bash
docker compose down -v          # drops old data and alert cooldowns
docker compose up --build
```

Wait until `http://localhost:8000/ready` returns `{"status":"ready"}`, then
open the dashboard at http://localhost:5173 next to a terminal.

### 2. Seed baseline traffic

Healthy traffic across three services with a few errors, so the chart has
history and no alert fires yet:

```bash
export API_KEY=<the key from .env>

send() { curl -s -o /dev/null -X POST http://localhost:8000/logs \
  -H "X-API-Key: $API_KEY" -H 'Content-Type: application/json' \
  -d "{\"service\":\"$1\",\"level\":\"$2\",\"message\":\"$3\"}"; }

for i in $(seq 1 60); do
  send auth-api INFO "login ok"
  send checkout WARNING "slow upstream response"
  send search INFO "query served"
  [ $((i % 10)) -eq 0 ] && send search ERROR "timeout talking to index"
  sleep 0.5
done
```

Events are stamped with the current time when `timestamp` is omitted, so
they land inside the dashboard's recent time ranges.

### 3. Walk through the dashboard

Show the stat tiles, the events-over-time chart (stacked by severity), and
the live table. Filter by service and by level.

### 4. Ingest one event and show the async contract

```bash
curl -i -X POST http://localhost:8000/logs \
  -H "X-API-Key: $API_KEY" -H 'Content-Type: application/json' \
  -d '{"service":"auth-api","level":"INFO","message":"demo event"}'
```

The response is `202` with no `id`: the consumer saves the event
afterwards, so it appears in the table a moment later.

### 5. Show the API key check

```bash
curl -i -X POST http://localhost:8000/logs \
  -H 'Content-Type: application/json' \
  -d '{"service":"auth-api","level":"INFO","message":"no key"}'
```

Returns `401`. `GET /logs` stays open on purpose, since the browser
dashboard can't hold a secret.

### 6. Trigger an anomaly alert

Eight errors for one service push its error rate over the default 50%
threshold (with at least 5 events in the 5-minute window):

```bash
for i in 1 2 3 4 5 6 7 8; do send payments ERROR "card processor down $i"; done
docker compose logs worker | grep ALERT
```

You should see an `[ALERT] payments: error rate ...` line, and the alert appears under
"Alert history" in the dashboard; select it to see the events behind it. Repeating the
burst won't alert again for five minutes (the cooldown). To re-run the
alert straight away:

```bash
docker compose exec redis redis-cli DEL alert_cooldown:payments
```

To also see a webhook delivery, set `ALERT_WEBHOOK_URL` in the root `.env` (compose
passes it through to the worker) to a throwaway receiver such as
https://webhook.site, or to a Discord webhook URL, then run
`docker compose up -d worker` to restart the worker with it. Receivers can
de-duplicate a retried delivery on `alert_id`. Treat the URL as a secret: anyone
who has it can post to your channel.

### 7. Show the API docs

Open http://localhost:8000/docs for the interactive OpenAPI UI.

## Tests

```bash
cd backend && uv run pytest -q             # backend (dev deps aren't in the image)
cd frontend && npm run test                 # frontend
```

## Logging

The API and worker log to stdout. `LOG_LEVEL` sets the verbosity and
`LOG_FORMAT` the format: `text` (readable, the dev compose default) or `json`
(one object per line, for log tools; the prod compose file uses it). Switch
locally with `LOG_FORMAT=json` in the root `.env`, then `docker compose up -d`.

Every API response carries an `X-Request-ID` header (a well-formed one you send
is kept, otherwise one is generated). The same id appears on the API access line
and on the consumer's alert and dead-letter lines for that event. The consumer
logs one line per batch, so to follow every event into it set `LOG_LEVEL=DEBUG`:

```bash
docker compose logs api worker | grep <request-id>
```

## Metrics

`GET /metrics` serves Prometheus text:

| Metric | Meaning |
|---|---|
| `log_events_ingested_total{level}` | events accepted by `POST /logs` (resets when the API restarts) |
| `ingest_queue_depth` | events accepted and not yet saved, including the batch in progress |
| `ingest_failed_jobs` | events set aside because they could not be saved (stops rising near 10,000) |
| `ingest_queue_wait_seconds` | histogram of the time from an event being queued until its batch is saved (first delivery only) |
| `rows_pruned_total{table}` | rows the retention prune has deleted from `log_events` and `alerts` |

Prometheus (`localhost:9090`) scrapes it every 15s and Grafana (`localhost:3000`,
anonymous viewing, admin password from `GRAFANA_ADMIN_PASSWORD`) charts it; the
dashboard in `monitoring/grafana/dashboards/` is loaded automatically and its
panels appear in a "Pipeline" section of the React app. Prometheus deletes samples
older than `METRICS_RETENTION` (default `15d`); it can't follow the database prune,
so keep it equal to `RETENTION_DAYS`.

Reading it: a rising `ingest_queue_depth` while the ingest rate is above zero
means events aren't being saved (consumer down, too slow, or retrying a database
error, which it logs); the wait histogram only records when a batch is saved, so a
stalled consumer shows up as queue depth,
not as a latency spike. `/metrics` is unauthenticated (counts only), so block it
at the proxy once deployed. The API keeps its counter in process memory, so run it
as a single uvicorn process (the Dockerfile does); more would need Prometheus
multiprocess mode.

## Ingest consumer

`python -m app.worker.consumer` reads up to `INGEST_BATCH_SIZE` (500) events at a
time from the `logs:ingest` stream. A read returns as soon as anything is waiting,
so batches grow only under load. A batch is acknowledged and removed from the stream
only after its insert commits.

- **Database or Redis outage:** the batch is kept and retried with backoff for as
  long as it takes; each retry is logged. The consumer drops nothing, and during a
  database outage queue depth rises. Events are lost only if Redis loses its data.
- **Bad data:** an event the database rejects, or one that can't be parsed, goes to
  the `logs:dead` stream and the rest of its batch is saved. Inspect with
  `docker compose exec redis redis-cli XRANGE logs:dead - +`. There is no replay
  tool, and a retried batch can list the same event twice.
- **Crash:** unacknowledged events are read again, one at a time, by the next start
  or another consumer. One delivered more than `INGEST_MAX_DELIVERIES` times is set
  aside.
- **Shutdown:** on `SIGTERM` the consumer finishes the batch in progress and sends
  waiting webhooks, within compose's 30 s grace period. A batch stuck retrying is
  left for the next start. A webhook cut off by the limit is not resent (its alert
  row is already saved).
- **Alerts** are judged event by event, but a batch is saved before they are, so an
  alert's event list can show a few more events than its recorded total.
- Redis has no persistent volume in the dev compose file, so recreating that
  container loses events not yet saved.

Settings (root `.env` for compose; a value out of range stops the worker starting):

| Variable | Default | Meaning |
|---|---|---|
| `INGEST_BATCH_SIZE` | 500 | most events per batch (1 to 5000) |
| `INGEST_BLOCK_MS` | 1000 | how long an idle read waits (at least 1) |
| `INGEST_CLAIM_IDLE_MS` | 90000 | idle time before another consumer takes over unacknowledged events (at least 1000) |
| `INGEST_MAX_DELIVERIES` | 5 | deliveries before an event is set aside (at least 1) |
| `BATCH_TIMEOUT_SECONDS` | 60 | limit on each database step (above 0) |


### Measured throughput

One consumer against the previous single RQ worker (`main` at `d68e263`), two runs
of each, measured with [`scripts/bench/`](scripts/bench/README.md).

| Measure | RQ worker | Stream consumer |
|---|---|---|
| Draining a full queue, events/s | 40.7, 40.3 | 8,173, 8,323 |
| Highest sustained rate, events/s | 30 (35 in one run of two) | at least 900, the highest offered |
| Accept to commit at 20/s, median ms | 20.9, 20.9 | 5.7, 6.0 |
| Accept to commit at 20/s, p95 ms | 37.9, 38.9 | 8.1, 7.6 |
| Accept to commit at 20/s, p99 ms | 102.9, 124.0 | 14.6, 13.7 |
| `POST /logs` at 20/s, median ms | 2.0, 2.0 | 5.5, 5.8 |

- **Setup:** Apple M2 with 8 GB, Docker given 8 CPUs and 3.8 GiB, load generator on
  the same machine. The machine was busy: load average 2 to 5.5 and 6.5 to 7.5 GB of
  swap in use.
- **Drain** is 5,000 queued events for RQ and 50,000 for the consumer, with no API
  load.
- **Sustained** means that over a 210 s run, after 30 s, the queue had no upward
  trend and never held more than two seconds of arrivals. No limit was found for the
  consumer. RQ held 40/s in neither run.
- **`POST /logs` at 20/s** looks slower but follows how idle the machine is: in a 30 s
  check with the worker stopped, `main` took 7.0 ms and this version 5.8 to 5.9 ms.
  The likely cause (an inference) is that RQ's forking kept the CPU awake. From 300
  to 900/s the median was 0.8 to 1.0 ms.

### Publishing on the event loop

`POST /logs` adds the event to the stream with `redis.asyncio` on the event loop, so
the request no longer hands a blocking call to a worker thread. The limits are
constants in `app/stream.py`: 40 connections, a 1 s wait for a free one, a 1 s connect
and reply timeout, three attempts (0.1 s then 0.2 s apart) and 4 s in total, then `503`.
A retry sends the same event with the same `event_id`, so the consumer saves it once.

Before and after, same machine and session, 120 s per run with the load generator
inside the compose network:

| Measure | Sync client in a thread | Async client |
|---|---|---|
| API CPU per request at 600/s, ms (two runs) | 0.43, 0.48 | 0.32, 0.32 |
| API CPU at 1,650/s (100% is one core) | 84% | 49% |
| Server p95 at 1,650/s, ms | 88.5 | 1.7 |
| 1,950/s | failed (one run) | passed (two of two) |

On the async version alone, 2,400/s passed in two of two runs and 2,700/s in about half
of eight. 2,850/s and above failed. Treat about 2,400/s as the highest rate that held on
this machine.

- **The limit is one API process.** At 2,700/s it used about 80% of one core while the
  consumer, Redis and Postgres stayed far below theirs. Past that, a stall leaves a
  backlog the process can't clear: CPU reaches 100%, requests wait for a Redis
  connection, and the `503`s and client timeouts follow.
- **What the stalls are.** Python's garbage collector pauses the process for about 30 ms
  once a second (a full pass over about 109,000 long-lived objects). Seconds with more
  full collections had longer event-loop lag. Moving those objects out of the
  collector's reach cut the typical event-loop lag from about 35 ms to about 8 ms in a
  benchmark copy; it isn't in this code. It did not remove every collapse, and what starts a collapse is
  not known.
- **A Redis outage now fails sooner.** At 200/s, a 2 s pause caused no `503`s in either
  version. A 10 s pause caused 65 with the old code, which let requests wait, and 1,360
  with this one, which gives up after about 4 s. Nothing accepted was lost in either.
  Some events that got a `503` had already been added, so a caller that resends
  without an `event_id` can store one twice.
- **One uvicorn process only.** A second process was not clearly faster at 2,700/s, and
  each would keep its own ingest counter, so `/metrics` would show about half the count.
- **Setup:** Apple M2 with 8 GB, Docker given 8 CPUs, load generator on the same
  machine, which was swapping. Results vary from run to run (2,100/s failed once and
  passed once on the same code), and each run is two minutes.

## Retention and backups

The consumer deletes `log_events` (by event `timestamp`) and `alerts` (by `fired_at`)
older than `RETENTION_DAYS` (default 15; `0` turns it off). One period covers both
tables so an alert's event drill-down stays whole in the normal case (events with
old producer timestamps are pruned by that timestamp, so a backfill can lose its
drill-down early). The prune re-runs every `PRUNE_INTERVAL_SECONDS` (default
hourly) in batches of `PRUNE_BATCH_SIZE` rows, each its own transaction. It runs
alongside ingest, so one pass does at most 20 batches per table and, if that wasn't
enough, comes back after 10 seconds. It reports `rows_pruned_total` on `/metrics`.

A Redis lock holds the schedule, so only one consumer prunes per interval, and a new
`PRUNE_INTERVAL_SECONDS` takes effect once the current lock expires.

Ingest accepts producer timestamps up to `TIMESTAMP_MAX_AGE_DAYS` (30) old, so with
the default retention an event stamped 20 days ago is accepted and then pruned on
the next pass.

`scripts/backup.sh` and `scripts/restore.sh` wrap `pg_dump` and `pg_restore`;
see [docs/backup-restore.md](docs/backup-restore.md).

## Layout

```
backend/    FastAPI app, worker, models, migrations, tests
frontend/   Vite + React dashboard
scripts/    pg_dump backup and restore; load tests in bench/
docker-compose.yml
```

## Future improvements

- **Move the event store to Elasticsearch at larger scale.** Postgres is enough
  for this workload and keeps ingest transactional (the unique `event_id` makes
  redelivery safe). If volume, retention or message search outgrows it (full-text
  search, very high sustained ingest, fast aggregations over huge ranges, months of
  retention), the plan is to index events in Elasticsearch or OpenSearch (with
  `event_id` as the document id, and index lifecycle management replacing the
  retention prune) and keep Postgres for alert history. The rolling error-rate
  alert already runs on Redis, so it wouldn't change. Postgres partitioning plus a
  `pg_trgm` index is the cheaper step before that, and ClickHouse or Loki are worth
  comparing if storage cost matters more than search.
- **Push updates.** The dashboard polls every 3 seconds, which is simple and
  stateless but costs a few requests per open tab, so many viewers would add load.
  If that matters, server-sent events that nudge the dashboard to refetch (plus a
  short shared cache on the read endpoints) are cheaper than websockets.
- **Deployment.** The project runs locally only. `docker-compose.prod.yml` and
  the `Caddyfile` (HTTPS, one origin, path routing) sketch a single-VM setup,
  but they have never been run against a real server and domain, so treat them
  as unverified. A real deployment would also need managed Postgres and Redis,
  somewhere to run the API and worker, a static host for the dashboard, and
  secrets kept out of a `.env` file.
