"""Deep tests for sillo.work QueueWorker end-to-end consumption,
WorkerOptions, WorkerPool, and MemoryFailedRepository.
"""

import asyncio
import json
import time

import pytest

from sillo.work.queue.connection import (
    ConnectionManager,
    QueueConnection,
    SyncConnection,
)
from sillo.work.queue.failed import FailedJob, MemoryFailedRepository
from sillo.work.queue.payloads import PayloadSerializer
from sillo.work.queue.workers import QueueWorker, WorkerOptions, WorkerPool
from tests.test_work.work_jobs import (
    FAILED_CALLBACKS,
    FLIGHTS,
    RETRY_ATTEMPTS,
    SENT_EMAILS,
    SendEmail,
)


async def test_worker_consumes_job_and_runs_handle():
    SENT_EMAILS.clear()
    mgr = ConnectionManager()
    conn = SyncConnection()
    mgr.add("default", conn)
    ser = PayloadSerializer()
    repo = MemoryFailedRepository()
    worker = QueueWorker(
        mgr,
        ser,
        repo,
        options=WorkerOptions(concurrency=1, sleep=0.05, queues=["default"]),
    )

    payload = json.dumps(
        {
            "job": "tests.test_work.work_jobs.SendEmail",
            "data": {"to": "end@to.end", "subject": "E2E"},
        }
    )
    await conn.push("default", payload)

    task = asyncio.create_task(worker.run())
    # wait until the job side-effect is observed
    for _ in range(100):
        if SENT_EMAILS:
            break
        await asyncio.sleep(0.02)
    worker.stop()
    await task

    assert SENT_EMAILS == ["end@to.end:E2E"]
    assert len(await repo.all()) == 0


async def test_worker_logs_failed_jobs():
    mgr = ConnectionManager()
    conn = SyncConnection()
    mgr.add("default", conn)
    ser = PayloadSerializer()
    repo = MemoryFailedRepository()
    worker = QueueWorker(
        mgr,
        ser,
        repo,
        options=WorkerOptions(concurrency=1, sleep=0.05, queues=["default"]),
    )

    # A job class that does not exist -> resolution failure -> logged
    import json

    payload = json.dumps({"job": "tests.test_work.work_jobs.NoSuchJob", "data": {}})
    await conn.push("default", payload)

    task = asyncio.create_task(worker.run())
    for _ in range(100):
        if len(await repo.all()) > 0:
            break
        await asyncio.sleep(0.02)
    worker.stop()
    await task

    failed = (await repo.all())[0]
    assert isinstance(failed, FailedJob)
    assert failed.job_class == "tests.test_work.work_jobs.NoSuchJob"
    assert failed.exception
    assert isinstance(failed.id, str) and failed.id


async def test_worker_retries_a_job_until_it_succeeds():
    RETRY_ATTEMPTS.clear()
    mgr = ConnectionManager()
    conn = SyncConnection()
    mgr.add("default", conn)
    repo = MemoryFailedRepository()
    worker = QueueWorker(
        mgr,
        PayloadSerializer(),
        repo,
        options=WorkerOptions(concurrency=1, sleep=0.01, queues=["default"]),
    )
    await conn.push(
        "default",
        json.dumps(
            {"job": "tests.test_work.work_jobs.FailsThenSucceeds", "args": ["retry"]}
        ),
    )

    task = asyncio.create_task(worker.run())
    for _ in range(100):
        if len(RETRY_ATTEMPTS) == 3:
            break
        await asyncio.sleep(0.02)
    worker.stop()
    await task

    assert RETRY_ATTEMPTS == ["retry", "retry", "retry"]
    assert await repo.all() == []


async def test_worker_calls_failed_and_settles_after_final_attempt():
    RETRY_ATTEMPTS.clear()
    FAILED_CALLBACKS.clear()
    mgr = ConnectionManager()
    conn = SyncConnection()
    mgr.add("default", conn)
    repo = MemoryFailedRepository()
    worker = QueueWorker(
        mgr,
        PayloadSerializer(),
        repo,
        options=WorkerOptions(concurrency=1, sleep=0.01, queues=["default"]),
    )
    await conn.push(
        "default",
        json.dumps({"job": "tests.test_work.work_jobs.AlwaysFails", "args": ["final"]}),
    )

    task = asyncio.create_task(worker.run())
    for _ in range(100):
        if len(await repo.all()) == 1:
            break
        await asyncio.sleep(0.02)
    worker.stop()
    await task

    assert RETRY_ATTEMPTS == ["final", "final"]
    assert FAILED_CALLBACKS == ["final:permanent failure"]
    assert len(await repo.all()) == 1
    assert await conn.size("default") == 0


async def test_worker_pause_resume_stops_consumption():
    mgr = ConnectionManager()
    conn = SyncConnection()
    mgr.add("default", conn)
    ser = PayloadSerializer()
    repo = MemoryFailedRepository()
    worker = QueueWorker(
        mgr,
        ser,
        repo,
        options=WorkerOptions(concurrency=1, sleep=0.05, queues=["default"]),
    )
    SENT_EMAILS.clear()
    payload = json.dumps(
        {
            "job": "tests.test_work.work_jobs.SendEmail",
            "data": {"to": "p@u", "subject": "P"},
        }
    )
    await conn.push("default", payload)

    task = asyncio.create_task(worker.run())
    worker.pause()
    await asyncio.sleep(0.15)
    assert SENT_EMAILS == []  # paused: nothing consumed
    worker.resume()
    for _ in range(100):
        if SENT_EMAILS:
            break
        await asyncio.sleep(0.02)
    worker.stop()
    await task
    assert SENT_EMAILS == ["p@u:P"]


async def test_register_signals_tolerates_notimplementederror(monkeypatch):
    """Some platforms (Windows) don't support add_signal_handler at all."""
    mgr = ConnectionManager()
    mgr.add("default", SyncConnection())
    worker = QueueWorker(mgr, PayloadSerializer(), MemoryFailedRepository())

    loop = asyncio.get_event_loop()

    def raise_not_implemented(sig, callback):
        raise NotImplementedError("signal handlers unsupported here")

    monkeypatch.setattr(loop, "add_signal_handler", raise_not_implemented)

    worker._register_signals()  # should not raise


async def test_run_worker_survives_an_unexpected_exception(monkeypatch):
    mgr = ConnectionManager()
    conn = SyncConnection()
    mgr.add("default", conn)
    worker = QueueWorker(
        mgr,
        PayloadSerializer(),
        MemoryFailedRepository(),
        options=WorkerOptions(concurrency=1, sleep=0.05, queues=["default"]),
    )

    calls = {"count": 0}
    real_pop = conn.pop

    async def flaky_pop(queue_name, *, timeout=0):
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("transient connection error")
        return await real_pop(queue_name, timeout=timeout)

    monkeypatch.setattr(conn, "pop", flaky_pop)

    task = asyncio.create_task(worker.run())
    for _ in range(100):
        if calls["count"] >= 2:
            break
        await asyncio.sleep(0.02)
    worker.stop()
    await task

    # The loop logged the crash and kept going rather than dying.
    assert calls["count"] >= 2


async def test_process_job_survives_a_failed_repo_that_itself_raises(monkeypatch):
    mgr = ConnectionManager()
    conn = SyncConnection()
    mgr.add("default", conn)
    repo = MemoryFailedRepository()

    async def broken_log(*args, **kwargs):
        raise RuntimeError("repo is down too")

    monkeypatch.setattr(repo, "log", broken_log)

    worker = QueueWorker(
        mgr,
        PayloadSerializer(),
        repo,
        options=WorkerOptions(concurrency=1, sleep=0.05, queues=["default"]),
    )

    payload = json.dumps({"job": "tests.test_work.work_jobs.NoSuchJob", "data": {}})
    await conn.push("default", payload)

    task = asyncio.create_task(worker.run())
    await asyncio.sleep(0.2)  # give it time to fail and hit the broken logger
    worker.stop()
    await task  # must not propagate the repo's exception


async def test_search_subclasses_skips_an_already_visited_candidate():
    from sillo.work.queue.job import Dispatchable

    class Base(Dispatchable):
        pass

    class LeftChild(Base):
        pass

    class RightChild(Base):
        pass

    # A class with two paths to it in the subclass graph (diamond shape),
    # so the depth-first search visits it via both parents.
    class Grandchild(LeftChild, RightChild):
        pass

    worker = QueueWorker(
        ConnectionManager(), PayloadSerializer(), MemoryFailedRepository()
    )
    # Grandchild is reachable via both LeftChild and RightChild, so it is
    # pushed onto the search stack twice. Searching for a name that isn't
    # found forces the full traversal, including the second (already-seen)
    # visit to Grandchild — a name that *is* found would return on the
    # first visit and never revisit the duplicate.
    assert worker._search_subclasses("NoSuchClassAtAll") is None
    assert worker._search_subclasses("Grandchild") is Grandchild


async def test_worker_pool_runs_multiple_workers():
    FLIGHTS.clear()
    mgr = ConnectionManager()
    conn = SyncConnection()
    mgr.add("default", conn)
    ser = PayloadSerializer()
    repo = MemoryFailedRepository()
    pool = WorkerPool()
    for _ in range(2):
        pool.add(
            QueueWorker(
                mgr,
                ser,
                repo,
                options=WorkerOptions(concurrency=1, sleep=0.05, queues=["default"]),
            )
        )
    for i in range(3):
        await conn.push(
            "default",
            json.dumps(
                {
                    "job": "tests.test_work.work_jobs.RecordFlight",
                    "data": {"flight": f"F{i}"},
                }
            ),
        )
    await pool.start()
    for _ in range(150):
        if len(FLIGHTS) >= 3:
            break
        await asyncio.sleep(0.02)
    await pool.shutdown()
    assert set(FLIGHTS) == {"F0", "F1", "F2"}


def test_memory_failed_repository_store_and_clear():
    repo = MemoryFailedRepository()
    import asyncio

    asyncio.run(repo.log("default", "j1", "MyJob", "{}", "boom"))
    assert len(asyncio.run(repo.all())) == 1
    assert asyncio.run(repo.all())[0].id == "j1"
    asyncio.run(repo.flush())
    assert len(asyncio.run(repo.all())) == 0


async def test_memory_failed_repository_retains_only_recent_failures():
    repo = MemoryFailedRepository(max_failures=2)
    for job_id in ("j1", "j2", "j3"):
        await repo.log("default", job_id, "MyJob", "{}", "boom")

    assert [job.id for job in await repo.all()] == ["j3", "j2"]
    assert await repo.find("j1") is None


def test_memory_failed_repository_default_is_bounded():
    assert MemoryFailedRepository().max_failures == 1000
    with pytest.raises(ValueError, match="max_failures must be at least 1"):
        MemoryFailedRepository(max_failures=0)


def _email(to: str, subject: str) -> str:
    return json.dumps(
        {
            "job": "tests.test_work.work_jobs.SendEmail",
            "data": {"to": to, "subject": subject},
        }
    )


def _worker(conn: SyncConnection, queues: list[str], *, sleep: float) -> QueueWorker:
    manager = ConnectionManager()
    manager.add("default", conn)
    return QueueWorker(
        manager,
        PayloadSerializer(),
        MemoryFailedRepository(),
        options=WorkerOptions(concurrency=1, sleep=sleep, queues=queues),
    )


async def _stop_worker(worker: QueueWorker, task: asyncio.Task) -> None:
    worker.stop()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def test_idle_first_queue_does_not_block_a_later_one():
    """A quiet queue at the front of the list must not hide work behind it.

    The worker used to ``pop`` ``mail`` with the full sleep as its timeout,
    so a report pushed while mail was empty sat until that pop gave up.
    """
    SENT_EMAILS.clear()
    conn = SyncConnection()
    worker = _worker(conn, ["mail", "reports"], sleep=5)
    task = asyncio.create_task(worker.run())
    try:
        await asyncio.sleep(0.05)
        assert SENT_EMAILS == []
        started = time.monotonic()
        await conn.push("reports", _email("r@ex", "export"))
        for _ in range(50):
            if SENT_EMAILS:
                break
            await asyncio.sleep(0.02)
        assert SENT_EMAILS == ["r@ex:export"]
        assert time.monotonic() - started < 0.5
    finally:
        await _stop_worker(worker, task)


async def test_earlier_queue_still_wins_when_both_have_work():
    SENT_EMAILS.clear()
    conn = SyncConnection()
    await conn.push("reports", _email("r@ex", "export"))
    await conn.push("mail", _email("m@ex", "ping"))
    worker = _worker(conn, ["mail", "reports"], sleep=5)
    task = asyncio.create_task(worker.run())
    try:
        for _ in range(50):
            if len(SENT_EMAILS) == 2:
                break
            await asyncio.sleep(0.02)
        assert SENT_EMAILS == ["m@ex:ping", "r@ex:export"]
    finally:
        await _stop_worker(worker, task)


async def test_queues_on_different_connections_are_polled():
    """Names bound to different brokers cannot share one blocking wait."""
    SENT_EMAILS.clear()
    mail = SyncConnection()
    reports = SyncConnection()
    manager = ConnectionManager()
    manager.add("mail", mail)
    manager.add("reports", reports)
    worker = QueueWorker(
        manager,
        PayloadSerializer(),
        MemoryFailedRepository(),
        options=WorkerOptions(concurrency=1, sleep=5, queues=["mail", "reports"]),
    )
    task = asyncio.create_task(worker.run())
    try:
        await asyncio.sleep(0.05)
        started = time.monotonic()
        await reports.push("reports", _email("r@ex", "export"))
        for _ in range(50):
            if SENT_EMAILS:
                break
            await asyncio.sleep(0.02)
        assert SENT_EMAILS == ["r@ex:export"]
        assert time.monotonic() - started < 0.5
    finally:
        await _stop_worker(worker, task)


async def test_same_connection_idle_timeout_returns_without_a_job():
    conn = SyncConnection()
    worker = _worker(conn, ["mail", "reports"], sleep=0.05)
    task = asyncio.create_task(worker.run())
    await asyncio.sleep(0.15)
    await _stop_worker(worker, task)
    assert worker._jobs_processed == 0


async def test_different_connections_stop_during_the_poll():
    mail = SyncConnection()
    reports = SyncConnection()
    manager = ConnectionManager()
    manager.add("mail", mail)
    manager.add("reports", reports)
    worker = QueueWorker(
        manager,
        PayloadSerializer(),
        MemoryFailedRepository(),
        options=WorkerOptions(concurrency=1, sleep=5, queues=["mail", "reports"]),
    )
    task = asyncio.create_task(worker.run())
    await asyncio.sleep(0.05)
    worker.stop()
    await asyncio.wait_for(task, timeout=1)
    assert worker._jobs_processed == 0


async def test_different_connections_give_up_when_nothing_arrives():
    mail = SyncConnection()
    reports = SyncConnection()
    manager = ConnectionManager()
    manager.add("mail", mail)
    manager.add("reports", reports)
    worker = QueueWorker(
        manager,
        PayloadSerializer(),
        MemoryFailedRepository(),
        options=WorkerOptions(concurrency=1, sleep=0.05, queues=["mail", "reports"]),
    )
    task = asyncio.create_task(worker.run())
    await asyncio.sleep(0.2)
    await _stop_worker(worker, task)
    assert worker._jobs_processed == 0


class _PollingConnection(QueueConnection):
    """A connection that only implements ``pop``, so the default wait is used."""

    def __init__(self):
        self.ready: dict[str, list[str]] = {}

    async def push(self, queue_name: str, payload: str, *, delay: int = 0) -> str:
        self.ready.setdefault(queue_name, []).append(payload)
        return "job"

    async def pop(self, queue_name: str, *, timeout: float = 0):
        items = self.ready.get(queue_name, [])
        if not items:
            return None
        return "job", items.pop(0)

    async def size(self, queue_name: str) -> int:
        return len(self.ready.get(queue_name, []))


async def test_default_pop_preferred_polls_every_queue():
    conn = _PollingConnection()
    assert await conn.pop_preferred([], timeout=1) is None
    assert await conn.pop_preferred(["mail", "reports"], timeout=0) is None

    await conn.push("reports", "export")
    await conn.push("mail", "ping")
    assert await conn.pop_preferred(["mail", "reports"], timeout=0) == (
        "mail",
        "job",
        "ping",
    )
    assert await conn.pop_preferred(["mail", "reports"], timeout=0) == (
        "reports",
        "job",
        "export",
    )

    async def push_late():
        await asyncio.sleep(0.02)
        await conn.push("reports", "export")

    asyncio.create_task(push_late())
    found = await conn.pop_preferred(["mail", "reports"], timeout=0.3)
    assert found == ("reports", "job", "export")


async def test_sync_pop_preferred_times_out_when_nothing_arrives():
    conn = SyncConnection()
    assert await conn.pop_preferred([], timeout=1) is None
    assert await conn.pop_preferred(["mail", "reports"], timeout=0) is None
    assert await conn.pop_preferred(["mail"], timeout=0.05) is None
