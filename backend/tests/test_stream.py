import json

import fakeredis
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.stream import (
    DEAD_STREAM,
    GROUP,
    STREAM,
    Entry,
    EventProducer,
    ack_and_delete,
    dead_letter,
    ensure_group,
)


@pytest.fixture
def r() -> fakeredis.FakeStrictRedis:
    return fakeredis.FakeStrictRedis()


def _read(r) -> list:
    reply = r.xreadgroup(GROUP, "c", {STREAM: ">"}, count=10)
    return reply[0][1] if reply else []


def test_publish_writes_one_json_field(r) -> None:
    EventProducer(r).publish({"service": "a"})

    [(_, fields)] = r.xrange(STREAM)
    assert json.loads(fields[b"data"]) == {"service": "a"}


def test_group_created_after_events_still_reads_them(r) -> None:
    EventProducer(r).publish({"n": 1})

    ensure_group(r)
    ensure_group(r)  # an existing group is not an error

    assert len(_read(r)) == 1


def test_ack_and_delete_empties_the_stream_and_pending_list(r) -> None:
    for n in range(2):
        EventProducer(r).publish({"n": n})
    ensure_group(r)
    ids = [entry_id.decode() for entry_id, _ in _read(r)]

    ack_and_delete(r, ids)

    assert r.xlen(STREAM) == 0
    assert r.xpending(STREAM, GROUP)["pending"] == 0


def test_ack_and_delete_of_nothing_is_a_no_op(r) -> None:
    ack_and_delete(r, [])


def test_dead_letter_keeps_data_error_and_id(r) -> None:
    dead_letter(r, Entry("1-0", b"{bad", 1), "boom")

    [(_, f)] = r.xrange(DEAD_STREAM)
    assert (f[b"data"], f[b"error"], f[b"entry_id"]) == (b"{bad", b"boom", b"1-0")


@pytest.mark.parametrize("bad", ["0", "5001"])
def test_batch_size_is_bounded(monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    monkeypatch.setenv("INGEST_BATCH_SIZE", bad)

    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize(
    ("name", "bad"),
    [
        # BLOCK 0 waits forever, so a quiet consumer would ignore SIGTERM.
        ("INGEST_BLOCK_MS", "0"),
        # Entries would be taken from a live consumer, and its keeper would spin.
        ("INGEST_CLAIM_IDLE_MS", "999"),
        # Every recovered event would be dead-lettered without being tried.
        ("INGEST_MAX_DELIVERIES", "0"),
        ("BATCH_TIMEOUT_SECONDS", "0"),
    ],
)
def test_unsafe_ingest_settings_are_rejected(
    monkeypatch: pytest.MonkeyPatch, name: str, bad: str
) -> None:
    monkeypatch.setenv(name, bad)

    with pytest.raises(ValidationError):
        Settings()


def test_ingest_defaults() -> None:
    s = Settings()

    assert (s.ingest_batch_size, s.ingest_block_ms, s.ingest_claim_idle_ms) == (500, 1000, 90000)
    assert (s.ingest_max_deliveries, s.batch_timeout_seconds) == (5, 60)
