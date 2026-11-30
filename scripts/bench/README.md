# Load tests

`run.py` measures ingest on a separate compose project, `ladbench`, with its own
database. It refuses to run if that project has `ALERT_WEBHOOK_URL` set. It empties
the benchmark queue and tables before every measurement.

Stop the normal stack first (`docker compose stop`), since the ports are the same,
and close other heavy programs.

```bash
rm -rf /tmp/ladbench && mkdir -p /tmp/ladbench
git archive HEAD backend docker-compose.yml monitoring | tar -x -C /tmp/ladbench

run() { python3 scripts/bench/run.py --src /tmp/ladbench "$@"; }
run up
run drain 50000          # queue 50,000 events, then time saving them
run latency 20 90        # accept-to-commit delay at 20 events/s for 90s
run capacity 300 600     # does the queue stay flat at each rate? 210s each
run down                 # removes the ladbench containers and database
```

To measure a revision from before the stream consumer, archive that revision and
pass `--backend rq` on every command.

Results are written to `scripts/bench/results/` (not committed).

- **drain** starts the worker on a full queue; the rate runs from the first insert
  to the last commit.
- **latency** runs from the timestamp the API assigns to Postgres's commit time.
- **capacity** calls a rate sustained when, after 30s, the queue has no upward trend
  (under 0.5 events/s) and never holds more than 2 seconds of arrivals. `offered`
  is false when the load generator or API could not keep up with the requested rate,
  and such a run says nothing about the consumer.

The generator runs on the same machine as the stack, so they compete for CPU.
