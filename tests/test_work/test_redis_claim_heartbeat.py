"""Claim heartbeat and visibility-timeout tests for RedisConnection & QueueWorker.

Covers issue #493: a job whose ``handle()`` outlives ``visibility_timeout``
must have its in-flight claim extended while running, stop extending once
acked, failed, or cancelled by its own timeout, and still be reclaimed by
another worker if the first worker crashes.
"""

from __future__ import annotations

import asyncio
import json

import pytest

fakeredis = pytest.importorskip(
    "fakeredis", reason="fakeredis provides the in-process Redis these tests need"
)
import fakeredis.aioredis

from sillo.work.queue.connection import (
    ConnectionManager,
    RedisConnection,
    SyncConnection,
)
from sillo.work.queue.failed import MemoryFailedRepository, RedisFailedRepository
from sillo.work.queue.job import Job
from sillo.work.queue.payloads import PayloadSerializer
from sillo.work.queue.workers import QueueWorker, WorkerOptions

EVENTS: list[str] = []
GATES: dict[str, asyncio.Event] = {}


class GatedSuccessJob(Job):
    timeout = 5.0
    tries = 1

    def __init__(self, tag: str, gate: str | None = None):
        super().__init__()
        self.tag = tag
        self.gate = gate

    async def handle(self):
        EVENTS.append(f"start:{self.tag}")
        if self.gate is not None:
            await GATES[self.gate].wait()
        EVENTS.append(f"done:{self.tag}")


class GatedFailingJob(Job):
    timeout = 5.0
    tries = 1

    def __init__(self, tag: str, gate: str):
        super().__init__()
        self.tag = tag
        self.gate = gate

    async def handle(self):
        EVENTS.append(f"start:{self.tag}")
        await GATES[self.gate].wait()
        raise RuntimeError(f"boom:{self.tag}")

    async def failed(self, exception: Exception) -> None:
        EVENTS.append(f"failed:{self.tag}:{exception}")


class TimedOutJob(Job):
    timeout = 0.25
    tries = 1

    def __init__(self, tag: str):
        super().__init__()
        self.tag = tag

    async def handle(self):
        EVENTS.append(f"start:{self.tag}")
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            EVENTS.append(f"cancelled:{self.tag}")
            raise

    async def failed(self, exception: Exception) -> None:
        EVENTS.append(f"failed:{self.tag}:{type(exception).__name__}")


class CancellableJob(Job):
    timeout = 5.0
    tries = 1

    def __init__(self, tag: str, gate: str | None = None):
        super().__init__()
        self.tag = tag
        self.gate = gate

    async def handle(self):
        EVENTS.append(f"start:{self.tag}")
        try:
            if self.gate is not None:
                await GATES[self.gate].wait()
        except asyncio.CancelledError:
            EVENTS.append(f"cancelled:{self.tag}")
            raise
        EVENTS.append(f"done:{self.tag}")

    async def failed(self, exception: Exception) -> None:
        EVENTS.append(f"failed:{self.tag}:{type(exception).__name__}")


class RaisesOnCancelJob(Job):
    timeout = 5.0
    tries = 1

    def __init__(self, tag: str):
        super().__init__()
        self.tag = tag

    async def handle(self):
        EVENTS.append(f"start:{self.tag}")
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError as exc:
            raise RuntimeError("cleanup error after lost claim") from exc

    async def failed(self, exception: Exception) -> None:
        EVENTS.append(f"failed:{self.tag}")


def _make_redis_conn(
    fake_server=None,
    *,
    visibility_timeout: float = 0.12,
    yield_on_empty_blmove: bool = False,
) -> RedisConnection:
    srv = fake_server or fakeredis.FakeServer()
    raw_client = fakeredis.aioredis.FakeRedis(server=srv, decode_responses=True)

    class _YieldingClient:
        def __getattr__(self, name: str):
            return getattr(raw_client, name)

        async def blmove(self, *args, **kwargs):
            res = await raw_client.blmove(*args, **kwargs)
            if res is None:
                await asyncio.sleep(0.01)
            return res

    client = _YieldingClient() if yield_on_empty_blmove else raw_client

    class _FakeConn(RedisConnection):
        async def _r(self):
            return client

    conn = _FakeConn(visibility_timeout=visibility_timeout)
    conn._server = raw_client  # type: ignore[attr-defined]
    conn._fake_server = srv  # type: ignore[attr-defined]
    return conn


def _payload(cls: type[Job], *args, **kwargs) -> str:
    return json.dumps(
        {"job": cls.job_reference(), "args": list(args), "kwargs": kwargs}
    )


async def _stop_worker(worker: QueueWorker, task: asyncio.Task) -> None:
    worker.stop()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


@pytest.mark.parametrize(
    "bad_timeout",
    [0, -1, -0.1, float("inf"), float("-inf"), float("nan"), True, False],
)
def test_invalid_visibility_timeout_raises(bad_timeout):
    with pytest.raises(ValueError, match="visibility_timeout"):
        RedisConnection(visibility_timeout=bad_timeout)


async def test_heartbeat_interval_defaults_clamps_and_guards():
    sync_conn = SyncConnection()
    assert sync_conn.heartbeat_interval() is None
    assert await sync_conn.extend_claim("default", "any-id") is True

    redis_conn = _make_redis_conn(visibility_timeout=9.0)
    assert redis_conn.heartbeat_interval() == pytest.approx(3.0)

    tiny_conn = _make_redis_conn(visibility_timeout=1e-9)
    assert tiny_conn.heartbeat_interval() == pytest.approx(0.001)

    redis_conn.visibility_timeout = 0
    with pytest.raises(ValueError, match="visibility_timeout"):
        redis_conn.heartbeat_interval()


async def test_extend_claim_advances_live_claim_and_never_shrinks(monkeypatch):
    conn = _make_redis_conn(visibility_timeout=10.0)
    now = 1000.0
    monkeypatch.setattr("sillo.work.queue.connection.time.time", lambda: now)

    job_id = await conn.push("emails", '{"job":"A"}')
    popped = await conn.pop("emails")
    assert popped == (job_id, '{"job":"A"}')

    _, _, _, claims = conn._keys("emails")
    raw = f'{job_id}:{{"job":"A"}}'
    assert await conn._server.zscore(claims, raw) == pytest.approx(1010.0)  # type: ignore[attr-defined]

    # Forward time: claim extends monotonically.
    now = 1004.0
    assert await conn.extend_claim("emails", job_id) is True
    assert await conn._server.zscore(claims, raw) == pytest.approx(1014.0)  # type: ignore[attr-defined]

    # Backward clock step: live claim stays valid and deadline never shrinks.
    now = 1001.0
    assert await conn.extend_claim("emails", job_id) is True
    assert await conn._server.zscore(claims, raw) == pytest.approx(1014.0)  # type: ignore[attr-defined]


async def test_extend_claim_rejects_unknown_acked_released_expired_and_reaped(
    monkeypatch,
):
    conn = _make_redis_conn(visibility_timeout=10.0)
    now = 2000.0
    monkeypatch.setattr("sillo.work.queue.connection.time.time", lambda: now)

    # Unknown id returns False without creating a ghost claim.
    assert await conn.extend_claim("emails", "missing") is False
    _, _, processing, claims = conn._keys("emails")
    assert await conn._server.zcard(claims) == 0  # type: ignore[attr-defined]

    # Stray live score in claims with no matching processing entry returns False.
    await conn._server.zadd(claims, {"stray:{}": 2050.0})  # type: ignore[attr-defined]
    assert await conn.extend_claim("emails", "stray") is False
    await conn._server.zrem(claims, "stray:{}")  # type: ignore[attr-defined]

    # Acked job cannot be extended or resurrected.
    jid1 = await conn.push("emails", '{"job":"A"}')
    await conn.pop("emails")
    await conn.ack("emails", jid1)
    assert await conn.extend_claim("emails", jid1) is False
    assert await conn._server.zcard(claims) == 0  # type: ignore[attr-defined]

    # Released job cannot be extended under its old id.
    jid2 = await conn.push("emails", '{"job":"B"}')
    await conn.pop("emails")
    assert await conn.release("emails", jid2, '{"job":"B","attempts":1}', delay=60)
    assert await conn.extend_claim("emails", jid2) is False
    assert await conn._server.zcard(claims) == 0  # type: ignore[attr-defined]

    # Expired claim (even before reaping) returns False instead of reviving.
    jid3 = await conn.push("emails", '{"job":"C"}')
    await conn.pop("emails")
    now = 2010.0  # exactly at deadline
    assert await conn.extend_claim("emails", jid3) is False

    # Reaped job (back in ready, removed from processing) returns False.
    now = 2011.0
    assert await conn._reap_expired(await conn._r(), "emails") == 1
    assert await conn.extend_claim("emails", jid3) is False
    assert await conn._server.zcard(claims) == 0  # type: ignore[attr-defined]

    # Entry sitting in processing without a claims score returns False.
    await conn._server.lpush(processing, "orphan:{}")  # type: ignore[attr-defined]
    assert await conn.extend_claim("emails", "orphan") is False


async def test_blocking_pop_anchors_deadline_after_delivery(monkeypatch):
    """Waiting inside BLMOVE must not eat into the new job's visibility window."""
    conn = _make_redis_conn(visibility_timeout=10.0)
    now = 3000.0
    monkeypatch.setattr("sillo.work.queue.connection.time.time", lambda: now)

    job_id = await conn.push("emails", '{"job":"SlowWait"}')
    real_blmove = conn._server.blmove  # type: ignore[attr-defined]

    async def slow_blmove(*args, **kwargs):
        nonlocal now
        now += 9.0
        return await real_blmove(*args, **kwargs)

    monkeypatch.setattr(conn._server, "blmove", slow_blmove)  # type: ignore[attr-defined]

    popped = await conn.pop("emails", timeout=15.0)
    assert popped == (job_id, '{"job":"SlowWait"}')

    # Deadline must be anchored to delivery time (3009 + 10 = 3019), not 3010.
    _, _, _, claims = conn._keys("emails")
    raw = f'{job_id}:{{"job":"SlowWait"}}'
    deadline = await conn._server.zscore(claims, raw)  # type: ignore[attr-defined]
    assert deadline == pytest.approx(3019.0)
    assert await conn._reap_expired(await conn._r(), "emails") == 0


async def test_long_running_job_is_not_reaped_or_executed_twice():
    """Issue #493: a job outliving visibility_timeout runs once across two workers."""
    EVENTS.clear()
    GATES.clear()
    GATES["csv"] = asyncio.Event()
    extended_twice = asyncio.Event()

    fake_server = fakeredis.FakeServer()
    conn1 = _make_redis_conn(
        fake_server, visibility_timeout=0.18, yield_on_empty_blmove=True
    )
    conn2 = _make_redis_conn(
        fake_server, visibility_timeout=0.18, yield_on_empty_blmove=True
    )

    extend_calls = 0
    real_extend = conn1.extend_claim

    async def counting_extend(queue_name: str, job_id: str) -> bool:
        nonlocal extend_calls
        result = await real_extend(queue_name, job_id)
        extend_calls += 1
        if extend_calls >= 2:
            extended_twice.set()
        return result

    conn1.extend_claim = counting_extend  # type: ignore[method-assign]

    await conn1.push("default", _payload(GatedSuccessJob, "csv", gate="csv"))

    mgr1 = ConnectionManager().add("default", conn1)
    mgr2 = ConnectionManager().add("default", conn2)
    w1 = QueueWorker(
        mgr1,
        PayloadSerializer(),
        RedisFailedRepository(connection=conn1),
        options=WorkerOptions(concurrency=1, sleep=0.02, queues=["default"]),
    )
    w2 = QueueWorker(
        mgr2,
        PayloadSerializer(),
        RedisFailedRepository(connection=conn2),
        options=WorkerOptions(concurrency=1, sleep=0.02, queues=["default"]),
    )

    t1 = asyncio.create_task(w1.run())
    t2 = asyncio.create_task(w2.run())
    try:
        # Wait deterministically until >= 2 heartbeats have landed AND the
        # original visibility_timeout (0.18s) has elapsed while w2 is polling.
        await asyncio.wait_for(extended_twice.wait(), timeout=2.0)
        await asyncio.sleep(0.20)
        assert await conn2.pop("default") is None
        assert EVENTS == ["start:csv"]

        # Release the job and wait for completion + ack.
        GATES["csv"].set()
        for _ in range(100):
            if "done:csv" in EVENTS and await conn1.in_flight("default") == 0:
                break
            await asyncio.sleep(0.01)

        assert EVENTS == ["start:csv", "done:csv"]
        assert extend_calls >= 2
        assert await conn1.in_flight("default") == 0
        assert await conn2.pop("default") is None

        # Heartbeat stops immediately after ack.
        calls_at_ack = extend_calls
        await asyncio.sleep(0.08)
        assert extend_calls == calls_at_ack
    finally:
        GATES["csv"].set()
        await _stop_worker(w1, t1)
        await _stop_worker(w2, t2)


async def test_heartbeat_stops_after_job_failure():
    EVENTS.clear()
    GATES.clear()
    GATES["bad"] = asyncio.Event()

    conn = _make_redis_conn(visibility_timeout=0.06)
    repo = RedisFailedRepository(connection=conn)
    extend_calls = 0
    real_extend = conn.extend_claim

    async def counting_extend(queue_name: str, job_id: str) -> bool:
        nonlocal extend_calls
        result = await real_extend(queue_name, job_id)
        extend_calls += 1
        GATES["bad"].set()
        return result

    conn.extend_claim = counting_extend  # type: ignore[method-assign]

    job_id = await conn.push("default", _payload(GatedFailingJob, "bad", gate="bad"))
    _, raw_payload = await conn.pop("default")  # type: ignore[misc]
    worker = QueueWorker(None, PayloadSerializer(), repo)  # type: ignore[arg-type]
    await asyncio.wait_for(
        worker._process_job(
            conn, "default", {**json.loads(raw_payload), "_job_id": job_id}, worker_id=0
        ),
        timeout=2.0,
    )

    assert extend_calls >= 1
    assert await conn.in_flight("default") == 0
    assert await repo.find(job_id) is not None
    assert "failed:bad:boom:bad" in EVENTS

    calls_after_fail = extend_calls
    await asyncio.sleep(0.06)
    assert extend_calls == calls_after_fail


async def test_heartbeat_stops_when_job_own_timeout_cancels_handle():
    EVENTS.clear()
    conn = _make_redis_conn(visibility_timeout=0.06)
    repo = RedisFailedRepository(connection=conn)
    extend_calls = 0
    real_extend = conn.extend_claim

    async def counting_extend(queue_name: str, job_id: str) -> bool:
        nonlocal extend_calls
        extend_calls += 1
        return await real_extend(queue_name, job_id)

    conn.extend_claim = counting_extend  # type: ignore[method-assign]

    job_id = await conn.push("default", _payload(TimedOutJob, "slow"))
    _, raw_payload = await conn.pop("default")  # type: ignore[misc]
    worker = QueueWorker(None, PayloadSerializer(), repo)  # type: ignore[arg-type]
    await asyncio.wait_for(
        worker._process_job(
            conn, "default", {**json.loads(raw_payload), "_job_id": job_id}, worker_id=0
        ),
        timeout=2.0,
    )

    assert extend_calls >= 1
    assert "cancelled:slow" in EVENTS
    assert "failed:slow:TimeoutError" in EVENTS
    assert await conn.in_flight("default") == 0
    assert await repo.find(job_id) is not None

    calls_after_timeout = extend_calls
    await asyncio.sleep(0.06)
    assert extend_calls == calls_after_timeout


async def test_crashed_worker_cancels_job_and_returns_it_after_visibility_timeout():
    EVENTS.clear()
    GATES.clear()
    GATES["crash"] = asyncio.Event()

    fake_server = fakeredis.FakeServer()
    conn1 = _make_redis_conn(fake_server, visibility_timeout=0.10)
    conn2 = _make_redis_conn(fake_server, visibility_timeout=0.10)

    await conn1.push("default", _payload(CancellableJob, "crash", gate=None))
    job_id, raw_payload = await conn1.pop("default")  # type: ignore[misc]

    worker1 = QueueWorker(None, PayloadSerializer(), MemoryFailedRepository())  # type: ignore[arg-type]
    crashed_task = asyncio.create_task(
        worker1._process_job(
            conn1,
            "default",
            {
                "job": CancellableJob.job_reference(),
                "args": ["crash"],
                "kwargs": {"gate": "crash"},
                "_job_id": job_id,
            },
            worker_id=0,
        )
    )
    for _ in range(50):
        if "start:crash" in EVENTS:
            break
        await asyncio.sleep(0.01)
    assert "start:crash" in EVENTS

    crashed_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await crashed_task

    # Cancelling the worker also cancelled and awaited the inner job task (no orphan).
    assert "cancelled:crash" in EVENTS
    assert await conn1.in_flight("default") == 1
    await asyncio.sleep(0.14)

    popped = await conn2.pop("default")
    assert popped is not None
    redelivered_id, redelivered_payload = popped
    assert redelivered_id == job_id
    assert redelivered_payload == raw_payload

    worker2 = QueueWorker(None, PayloadSerializer(), MemoryFailedRepository())  # type: ignore[arg-type]
    await worker2._process_job(
        conn2,
        "default",
        {**json.loads(redelivered_payload), "_job_id": redelivered_id},
        worker_id=1,
    )
    assert "done:crash" in EVENTS
    assert await conn2.in_flight("default") == 0


async def test_transient_extend_error_retries_and_completes_job(caplog):
    EVENTS.clear()
    GATES.clear()
    GATES["blip"] = asyncio.Event()

    conn = _make_redis_conn(visibility_timeout=0.09)
    real_extend = conn.extend_claim
    attempts = 0

    async def flaky_extend(queue_name: str, job_id: str) -> bool:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionError("redis blip")
        result = await real_extend(queue_name, job_id)
        GATES["blip"].set()
        return result

    conn.extend_claim = flaky_extend  # type: ignore[method-assign]

    job_id = await conn.push("default", _payload(GatedSuccessJob, "blip", gate="blip"))
    _, raw_payload = await conn.pop("default")  # type: ignore[misc]
    worker = QueueWorker(None, PayloadSerializer(), MemoryFailedRepository())  # type: ignore[arg-type]
    await asyncio.wait_for(
        worker._process_job(
            conn, "default", {**json.loads(raw_payload), "_job_id": job_id}, worker_id=0
        ),
        timeout=2.0,
    )

    assert attempts >= 2
    assert EVENTS == ["start:blip", "done:blip"]
    assert await conn.in_flight("default") == 0
    assert "failed to extend claim" in caplog.text


async def test_lost_claim_cancels_job_without_acking_or_killing_worker(caplog):
    EVENTS.clear()
    GATES.clear()
    GATES["lost"] = asyncio.Event()

    conn = _make_redis_conn(visibility_timeout=0.06, yield_on_empty_blmove=True)
    repo = RedisFailedRepository(connection=conn)
    mgr = ConnectionManager().add("default", conn)
    worker = QueueWorker(
        mgr,
        PayloadSerializer(),
        repo,
        options=WorkerOptions(concurrency=1, sleep=0.02, queues=["default"]),
    )

    ack_calls: list[str] = []
    real_ack = conn.ack

    async def spy_ack(queue_name: str, job_id: str) -> None:
        ack_calls.append(job_id)
        await real_ack(queue_name, job_id)

    extend_results: list[bool] = []
    real_extend = conn.extend_claim

    async def spy_extend(queue_name: str, job_id: str) -> bool:
        result = await real_extend(queue_name, job_id)
        extend_results.append(result)
        return result

    conn.ack = spy_ack  # type: ignore[method-assign]
    conn.extend_claim = spy_extend  # type: ignore[method-assign]

    lost_id = await conn.push("default", _payload(CancellableJob, "lost", gate="lost"))
    task = asyncio.create_task(worker.run())
    try:
        for _ in range(50):
            if "start:lost" in EVENTS:
                break
            await asyncio.sleep(0.01)
        assert "start:lost" in EVENTS

        # Simulate the claim disappearing before the next heartbeat.
        await conn.clear("default")

        for _ in range(100):
            if "cancelled:lost" in EVENTS:
                break
            await asyncio.sleep(0.01)

        assert False in extend_results
        assert "cancelled:lost" in EVENTS
        assert lost_id not in ack_calls
        assert await repo.all() == []
        assert worker._jobs_processed == 0
        assert "lost claim" in caplog.text

        # Worker loop stayed alive and still processes subsequent jobs.
        next_id = await conn.push(
            "default", _payload(GatedSuccessJob, "after", gate=None)
        )
        for _ in range(100):
            if "done:after" in EVENTS and next_id in ack_calls:
                break
            await asyncio.sleep(0.01)
        assert "done:after" in EVENTS
        assert next_id in ack_calls
        assert worker._jobs_processed == 1
    finally:
        GATES["lost"].set()
        await _stop_worker(worker, task)


async def test_lost_claim_with_exception_on_cancel_logs_and_skips_failure_recording(
    caplog,
):
    EVENTS.clear()
    conn = _make_redis_conn(visibility_timeout=0.06)
    repo = RedisFailedRepository(connection=conn)
    job_id = await conn.push("default", _payload(RaisesOnCancelJob, "race"))
    _, raw_payload = await conn.pop("default")  # type: ignore[misc]
    await conn.clear("default")
    worker = QueueWorker(None, PayloadSerializer(), repo)  # type: ignore[arg-type]
    await asyncio.wait_for(
        worker._process_job(
            conn, "default", {**json.loads(raw_payload), "_job_id": job_id}, worker_id=0
        ),
        timeout=2.0,
    )
    assert EVENTS == ["start:race"]
    assert await repo.all() == []
    assert worker._jobs_processed == 0
    assert "ignoring error" in caplog.text


async def test_outer_cancel_propagates_even_when_claim_is_lost():
    """Cancelling the worker task must propagate CancelledError, not return False."""
    EVENTS.clear()
    GATES.clear()
    GATES["both"] = asyncio.Event()
    extend_entered = asyncio.Event()

    conn = _make_redis_conn(visibility_timeout=0.06)

    async def slow_lost_extend(queue_name: str, job_id: str) -> bool:
        extend_entered.set()
        await asyncio.sleep(0.05)
        return False

    conn.extend_claim = slow_lost_extend  # type: ignore[method-assign]
    job_id = await conn.push("default", _payload(CancellableJob, "both", gate="both"))
    _, raw_payload = await conn.pop("default")  # type: ignore[misc]
    worker = QueueWorker(None, PayloadSerializer(), MemoryFailedRepository())  # type: ignore[arg-type]
    task = asyncio.create_task(
        worker._process_job(
            conn, "default", {**json.loads(raw_payload), "_job_id": job_id}, worker_id=0
        )
    )
    await asyncio.wait_for(extend_entered.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "cancelled:both" in EVENTS



def test_mutated_invalid_visibility_timeout_raises_in_heartbeat_interval():
    conn = _make_redis_conn(visibility_timeout=30.0)
    for bad in (0.0, -5.0, float("nan"), float("inf"), True):
        conn.visibility_timeout = bad  # type: ignore[assignment]
        with pytest.raises(ValueError, match="visibility_timeout"):
            conn.heartbeat_interval()


async def test_transient_extend_error_retries_faster_than_full_interval(monkeypatch):
    sleeps: list[float] = []
    calls = 0

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    conn = _make_redis_conn(visibility_timeout=9.0)

    async def flaky_extend(queue_name: str, job_id: str) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("transient redis hiccup")
        if calls == 2:
            return True
        return False

    conn.extend_claim = flaky_extend  # type: ignore[method-assign]
    worker = QueueWorker(None, PayloadSerializer(), MemoryFailedRepository())  # type: ignore[arg-type]
    await worker._renew_claim(conn, "default", "j1", 3.0, worker_id=0, job_class_name="J")
    # Initial wait = 3.0s; after error retries at min(3.0/3, 1.0)=1.0s; after recovery resets to 3.0s
    assert sleeps == [3.0, 1.0, 3.0]
