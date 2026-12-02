#!/usr/bin/env python3
"""Load tests against an isolated compose project. Standard library only. See README.md.

run.py --backend {stream,rq} --src DIR {up,down,drain N,latency RATE SECONDS,capacity RATE...}
"""

import argparse
import asyncio
import json
import os
import random
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

PROJECT = "ladbench"
HOST, PORT, API_KEY = "127.0.0.1", 8000, "bench-throwaway-key"
RESULTS = Path(__file__).parent / "results"
SERVICES = [f"svc-{i}" for i in range(10)]
LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
WEIGHTS = [10, 70, 12, 7, 1]
WARMUP = 30

# (redis-cli command for the unsaved backlog, command for events that failed)
BACKENDS = {
    "stream": (("XLEN", "logs:ingest"), ("XLEN", "logs:dead")),
    "rq": (("LLEN", "rq:queue:ingest"), ("ZCARD", "rq:failed:ingest")),
}


class Stack:
    def __init__(self, src: Path, backend: str) -> None:
        self.src, self.backend = src.resolve(), backend
        self.queue_command, self.failed_command = BACKENDS[backend]

    def compose(self, *args: str) -> str:
        # The shell's own values would override the throwaway .env.
        env = {k: v for k, v in os.environ.items() if k not in ("ALERT_WEBHOOK_URL", "API_KEY")}
        command = ["docker", "compose", "-p", PROJECT, *args]
        done = subprocess.run(command, cwd=self.src, env=env, capture_output=True, text=True)
        if done.returncode:
            sys.exit(f"{' '.join(command)} failed:\n{done.stderr[-2000:]}")
        return done.stdout.strip()

    def sql(self, query: str) -> str:
        return self.compose(
            "exec", "-T", "db", "psql", "-U", "postgres", "-d", "logs", "-tAF", ",", "-c", query
        )

    def redis(self, *args: str) -> str:
        return self.compose("exec", "-T", "redis", "redis-cli", *args)

    def wait_ready(self) -> None:
        for _ in range(60):
            try:
                if asyncio.run(request_once("GET", "/ready")) == 200:
                    return
            except (OSError, asyncio.IncompleteReadError):
                pass
            time.sleep(2)
        sys.exit("API did not become ready")

    def refuse_webhook(self) -> None:
        url = self.compose("exec", "-T", "worker", "sh", "-c", 'echo "$ALERT_WEBHOOK_URL"')
        if url:
            sys.exit("Refusing to run: the benchmark worker has ALERT_WEBHOOK_URL set")

    def up(self) -> None:
        env_file = self.src / ".env"
        if env_file.exists() and "ALERT_WEBHOOK_URL" in env_file.read_text():
            sys.exit(f"Refusing to run: {env_file} sets ALERT_WEBHOOK_URL")
        env_file.write_text(f"API_KEY={API_KEY}\n")
        self.compose("up", "-d", "--build", "api", "worker")
        self.wait_ready()
        # Lets latency be measured to the commit, not just to the insert.
        self.sql("ALTER SYSTEM SET track_commit_timestamp = on")
        self.compose("restart", "db")
        self.wait_ready()
        self.refuse_webhook()

    def reset(self, start: bool = True) -> None:
        """Empty queue and tables, with exactly one worker."""
        self.compose("stop", "worker")
        self.redis("FLUSHALL")
        self.sql("TRUNCATE log_events, alerts RESTART IDENTITY")
        if start:
            self.start_worker()
            time.sleep(10)

    def start_worker(self) -> None:
        self.compose("up", "-d", "--no-deps", "--no-recreate", "worker")

    def rows(self) -> int:
        return int(self.sql("SELECT count(*) FROM log_events"))

    def failed(self) -> int:
        return int(self.redis(*self.failed_command))

    def wait_for_rows(self, expected: int, timeout: float = 1800) -> int:
        deadline, last, changed = time.time() + timeout, -1, time.time()
        while time.time() < deadline:
            count = self.rows()
            if count != last:
                last, changed = count, time.time()
            if count >= expected or time.time() - changed > 60:
                break
            time.sleep(2)
        return last


class Connection:
    """Minimal keep-alive HTTP/1.1 client, so the generator isn't the bottleneck."""

    def __init__(self) -> None:
        self.reader = self.writer = None

    async def request(self, method: str, path: str, body: bytes = b"") -> int:
        if self.writer is None:
            self.reader, self.writer = await asyncio.open_connection(HOST, PORT)
        head = (
            f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nX-API-Key: {API_KEY}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
        )
        self.writer.write(head.encode() + body)
        await self.writer.drain()
        header = await self.reader.readuntil(b"\r\n\r\n")
        length = 0
        for line in header.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":")[1])
        await self.reader.readexactly(length)
        return int(header.split(b" ", 2)[1])

    def close(self) -> None:
        if self.writer:
            self.writer.close()
        self.reader = self.writer = None


async def request_once(method: str, path: str) -> int:
    connection = Connection()
    try:
        return await connection.request(method, path)
    finally:
        connection.close()


def event() -> bytes:
    return json.dumps(
        {
            "service": random.choice(SERVICES),
            "level": random.choices(LEVELS, WEIGHTS)[0],
            "message": f"request {random.randrange(10**9)} handled by upstream pool in "
            f"{random.randrange(1, 900)}ms",
        }
    ).encode()


def percentile(values: list[float], p: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(p / 100 * len(ordered)))]


def summary(latencies: list[float], statuses: Counter, elapsed: float) -> dict:
    ms = [v * 1000 for v in latencies]
    return {
        "requests": sum(statuses.values()),
        "req_per_s": round(sum(statuses.values()) / elapsed, 1),
        "statuses": {str(k): v for k, v in statuses.items()},
        **{f"p{p}_ms": round(percentile(ms, p), 2) for p in (50, 95, 99)},
    }


async def send(connection: Connection, latencies: list, statuses: Counter) -> bool:
    start = time.perf_counter()
    try:
        status = await asyncio.wait_for(connection.request("POST", "/logs", event()), 30)
        ok = True
    except Exception as exc:
        status, ok = type(exc).__name__, False
        connection.close()
    latencies.append(time.perf_counter() - start)
    statuses[status] += 1
    return ok


async def send_total(total: int, concurrency: int = 20) -> dict:
    latencies, statuses, todo = [], Counter(), iter(range(total))

    async def client() -> None:
        connection = Connection()
        for _ in todo:
            await send(connection, latencies, statuses)
        connection.close()

    start = time.perf_counter()
    await asyncio.gather(*(client() for _ in range(concurrency)))
    return summary(latencies, statuses, time.perf_counter() - start)


async def send_at_rate(rate: float, seconds: float) -> dict:
    """Fixed arrival rate, however fast the server answers."""
    latencies, statuses, idle, tasks = [], Counter(), [], []

    async def one() -> None:
        connection = None
        while idle and connection is None:
            since, candidate = idle.pop()
            # uvicorn closes keep-alive connections after 5s idle.
            if time.perf_counter() - since < 3:
                connection = candidate
            else:
                candidate.close()
        connection = connection or Connection()
        if await send(connection, latencies, statuses):
            idle.append((time.perf_counter(), connection))

    start = time.perf_counter()
    for i in range(int(rate * seconds)):
        delay = start + i / rate - time.perf_counter()
        if delay > 0:
            await asyncio.sleep(delay)
        tasks.append(asyncio.create_task(one()))
    sending = time.perf_counter() - start
    await asyncio.gather(*tasks)
    for _, connection in idle:
        connection.close()
    result = summary(latencies, statuses, time.perf_counter() - start)
    result["sent_per_s"] = round(len(tasks) / sending, 1)
    return result


def save(stack: Stack, name: str, data: dict) -> None:
    RESULTS.mkdir(exist_ok=True)
    data = {"backend": stack.backend, "load_average": os.getloadavg(), **data}
    path = RESULTS / f"{stack.backend}_{name}_{datetime.now():%H%M%S}.json"
    path.write_text(json.dumps(data, indent=2))
    print(json.dumps({k: v for k, v in data.items() if k != "queue_samples"}), flush=True)


def drain(stack: Stack, total: int) -> None:
    """Queue everything with the worker stopped, then time how fast it is saved."""
    stack.reset(start=False)
    sent = asyncio.run(send_total(total))
    queued = int(stack.redis(*stack.queue_command))
    stack.start_worker()
    rows = stack.wait_for_rows(sent["statuses"].get("202", 0))
    # From the first insert to the last commit, so worker start-up is excluded.
    span = float(
        stack.sql(
            "SELECT extract(epoch FROM max(pg_xact_commit_timestamp(xmin)) "
            "- min(received_at)) FROM log_events"
        )
    )
    save(
        stack,
        f"drain{total}",
        {
            "accepted": sent["statuses"].get("202", 0),
            "queued_before_start": queued,
            "rows": rows,
            "failed": stack.failed(),
            "seconds": round(span, 2),
            "rows_per_s": round(rows / span, 1),
        },
    )


def accept_to_commit(stack: Stack) -> dict:
    # `timestamp` is set by the API on accept; the generator sends none.
    raw = stack.sql(
        "SELECT percentile_cont(ARRAY[0.5,0.95,0.99,1.0]) WITHIN GROUP (ORDER BY "
        "extract(epoch FROM pg_xact_commit_timestamp(xmin) - timestamp) * 1000) "
        "FROM log_events"
    )
    values = [round(float(v), 1) for v in raw.strip('"{}').split(",")]
    return dict(zip(("p50", "p95", "p99", "max"), values, strict=True))


def latency(stack: Stack, rate: float, seconds: float) -> None:
    stack.reset()
    api = asyncio.run(send_at_rate(rate, seconds))
    rows = stack.wait_for_rows(api["statuses"].get("202", 0))
    save(
        stack,
        f"latency{rate:g}",
        {
            "rate": rate,
            "api": api,
            "rows": rows,
            "failed": stack.failed(),
            "accept_to_commit_ms": accept_to_commit(stack),
        },
    )


async def load_and_watch(stack: Stack, rate: float, seconds: float) -> tuple[dict, list]:
    reader, writer = await asyncio.open_connection(HOST, 6379)
    command = (" ".join(stack.queue_command) + "\r\n").encode()
    load = asyncio.create_task(send_at_rate(rate, seconds))
    start, samples = time.perf_counter(), []
    while time.perf_counter() - start < seconds:
        writer.write(command)
        await writer.drain()
        samples.append((round(time.perf_counter() - start, 1), int((await reader.readline())[1:])))
        await asyncio.sleep(2)
    writer.close()
    return await load, samples


def slope(points: list[tuple[float, int]]) -> float:
    mx = sum(x for x, _ in points) / len(points)
    my = sum(y for _, y in points) / len(points)
    return sum((x - mx) * (y - my) for x, y in points) / sum((x - mx) ** 2 for x, _ in points)


def capacity(stack: Stack, rate: float, seconds: float) -> None:
    """Sustained: after warm-up the queue has no upward trend and never holds more
    than two seconds of arrivals."""
    stack.reset()
    api, samples = asyncio.run(load_and_watch(stack, rate, seconds))
    steady = [p for p in samples if p[0] >= WARMUP]
    growth, peak = slope(steady), max(q for _, q in steady)
    rows = stack.wait_for_rows(api["statuses"].get("202", 0))
    save(
        stack,
        f"capacity{rate:g}",
        {
            "rate": rate,
            "seconds": seconds,
            "api": api,
            # If the generator or API fell short, the rate wasn't really offered.
            "offered": api["sent_per_s"] >= 0.97 * rate and api["req_per_s"] >= 0.95 * rate,
            "queue_growth_per_s": round(growth, 2),
            "queue_max": peak,
            "queue_at_end": steady[-1][1],
            "sustained": growth < 0.5 and peak <= 2 * rate,
            "rows": rows,
            "failed": stack.failed(),
            "queue_samples": samples,
        },
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=BACKENDS, default="stream")
    parser.add_argument("--src", type=Path, required=True, help="a copy of the code to test")
    parser.add_argument("--seconds", type=float, default=210, help="length of a capacity run")
    parser.add_argument("mode", choices=["up", "down", "drain", "latency", "capacity"])
    parser.add_argument("values", type=float, nargs="*")
    args = parser.parse_args()

    repo = Path(__file__).resolve().parents[2]
    if args.src.resolve() == repo:
        sys.exit("--src must be a copy of the code, not your working checkout (see README.md)")
    stack = Stack(args.src, args.backend)
    if args.mode == "up":
        stack.up()
        return
    if args.mode == "down":
        stack.compose("down", "-v")
        return
    stack.refuse_webhook()
    if args.mode == "drain":
        drain(stack, int(args.values[0]))
    elif args.mode == "latency":
        latency(stack, *args.values)
    else:
        for rate in args.values:
            capacity(stack, rate, args.seconds)


if __name__ == "__main__":
    main()
