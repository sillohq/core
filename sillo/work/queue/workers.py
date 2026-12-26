"""
sillo.work.queue.workers — Process-level queue worker with signal handling.

Inspired by Laravel's ``queue:work`` command.  A ``QueueWorker`` pulls
jobs from a connection, deserialises them, runs them through middleware,
and handles retries / failures.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import signal
import time
import traceback
from typing import Annotated, Any

from typing_extensions import Doc

from .connection import ConnectionManager, QueueConnection
from .failed import FailedJobRepository
from .payloads import PayloadSerializer

logger = logging.getLogger("sillo.work.queue.workers")


class WorkerOptions:
    """Configuration for a :class:`QueueWorker`."""

    def __init__(
        self,
        *,
        concurrency: Annotated[int, Doc("Number of simultaneous workers.")] = 4,
        memory_limit: Annotated[
            int, Doc("Max memory in MB before restarting worker.")
        ] = 128,
        timeout: Annotated[float, Doc("Max seconds a job may run.")] = 60.0,
        sleep: Annotated[float, Doc("Seconds to sleep when queue is empty.")] = 3.0,
        max_jobs: Annotated[
            int, Doc("Process this many jobs before restarting. 0 = unlimited.")
        ] = 0,
        max_exec_time: Annotated[
            float, Doc("Max seconds the worker runs before restarting. 0 = unlimited.")
        ] = 0,
        queues: Annotated[
            list[str],
            Doc("Queue names to listen on. First queue has highest priority."),
        ] = ["default"],
        backoff: Annotated[float, Doc("Base backoff seconds for retries.")] = 0.0,
    ):
        """Init"""
        self.concurrency = concurrency
        self.memory_limit = memory_limit
        self.timeout = timeout
        self.sleep = sleep
        self.max_jobs = max_jobs
        self.max_exec_time = max_exec_time
        self.queues = queues
        self.backoff = backoff


class QueueWorker:
    """Long-running process that pulls jobs from a queue connection.

    Usage::

        worker = QueueWorker(manager, serializer, failed_repo, options=WorkerOptions(concurrency=4))
        await worker.run()
    """

    def __init__(
        self,
        manager: Annotated[ConnectionManager, Doc("Connection broker.")],
        serializer: Annotated[PayloadSerializer, Doc("Payload codec.")],
        failed_repo: Annotated[FailedJobRepository, Doc("Failed job storage.")],
        *,
        options: Annotated[WorkerOptions | None, Doc("Worker configuration.")] = None,
    ):
        """Init"""
        self.manager = manager
        self.serializer = serializer
        self.failed_repo = failed_repo
        self.options = options or WorkerOptions()
        self._running = False
        self._shutting_down = False
        self._paused = False
        self._active: set[asyncio.Task] = set()
        self._jobs_processed = 0
        self._started_at = 0.0

    async def run(self) -> None:
        """Start the worker loop. Blocks until stopped."""
        self._running = True
        self._started_at = time.time()
        self._register_signals()

        workers = [
            asyncio.create_task(self._run_worker(i))
            for i in range(self.options.concurrency)
        ]
        logger.info(
            "QueueWorker started — concurrency=%d queues=%s",
            self.options.concurrency,
            self.options.queues,
        )

        await asyncio.gather(*workers, return_exceptions=True)
        logger.info("QueueWorker stopped — processed=%d", self._jobs_processed)

    def stop(self) -> None:
        """Signal the worker to shut down gracefully."""
        self._running = False

    def pause(self) -> None:
        """Pause job processing (workers sleep until resumed)."""
        self._paused = True
        logger.info("QueueWorker paused")

    def resume(self) -> None:
        """Resume job processing."""
        self._paused = False
        logger.info("QueueWorker resumed")

    def _register_signals(self) -> None:
        """Register Signals"""
        try:
            loop = asyncio.get_event_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, self.stop)
        except NotImplementedError:
            pass

    def _connection_for(self, queue_name: str) -> QueueConnection:
        """The broker that serves ``queue_name``.

        Queue names are not connection names. ``queue:work`` registers one
        broker as ``"default"`` and every queue is popped from it. A name
        that does have its own registration still wins.
        """
        try:
            return self.manager.connection(queue_name)
        except KeyError:
            return self.manager.connection("default")

    async def _reserve_job(
        self,
    ) -> tuple[QueueConnection, str, tuple[str, str]] | None:
        """Take the next job, preferring earlier queues.

        One queue blocks inside ``pop``: a ``BLMOVE`` (or the in-process
        queue) wakes as soon as that list gets a job. Several queues on the
        same connection block once, on all of them, so an idle name at the
        front cannot hide a job behind it. Names that resolve to different
        connections cannot share that wait; those are scanned without
        blocking and then polled until ``sleep`` elapses.
        """
        names = self.options.queues
        bound = [(self._connection_for(name), name) for name in names]
        if len(bound) == 1:
            conn, name = bound[0]
            popped = await conn.pop(name, timeout=self.options.sleep)
            if popped is None:
                return None
            return conn, name, popped

        same_connection = all(conn is bound[0][0] for conn, _name in bound)
        if same_connection:
            conn = bound[0][0]
            found = await conn.pop_preferred(
                [name for _conn, name in bound],
                timeout=self.options.sleep,
            )
            if found is None:
                return None
            queue_name, job_id, payload = found
            return conn, queue_name, (job_id, payload)

        deadline = time.monotonic() + self.options.sleep
        while self._running:
            for conn, name in bound:
                popped = await conn.pop(name, timeout=0)
                if popped is not None:
                    return conn, name, popped
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            await asyncio.sleep(min(0.05, remaining))
        return None

    async def _run_worker(self, worker_id: int) -> None:
        """Run Worker"""
        while self._running:
            if self._paused:
                await asyncio.sleep(1)
                continue

            try:
                reserved = await self._reserve_job()
                if reserved is None:
                    continue

                conn, queue_name, (job_id, payload_str) = reserved
                job_data = self.serializer.deserialize(payload_str)
                job_data["_job_id"] = job_id
                await self._process_job(conn, queue_name, job_data, worker_id)

            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("[worker-%d] loop crash", worker_id)

    async def _process_job(
        self,
        conn: QueueConnection,
        queue_name: str,
        job_data: dict[str, Any],
        worker_id: int,
    ) -> None:
        """Process Job"""
        job_id = job_data.get("_job_id", "unknown")
        job_class_name = job_data.get("job", "unknown")
        job_instance: Any | None = None
        attempt = int(job_data.get("attempts", 0)) + 1

        try:
            job_cls = self._resolve_job_class(job_class_name)
            job_instance = self._build_job(job_cls, job_data)
            job_instance._job_id = job_id
            job_instance._attempts = attempt

            claimed = await self._fire_with_heartbeat(
                conn, queue_name, job_id, job_instance, worker_id, job_class_name
            )
            if not claimed:
                return
            await conn.ack(queue_name, job_id)
            self._jobs_processed += 1
            logger.debug("[worker-%d] ✓ %s", worker_id, job_class_name)

        except Exception as exc:
            tb = traceback.format_exc()
            logger.error("[worker-%d] ✗ %s: %s", worker_id, job_class_name, exc)

            if job_instance is not None and attempt < job_instance.max_tries():
                retry_data = {
                    key: value for key, value in job_data.items() if key != "_job_id"
                }
                retry_data["attempts"] = attempt
                released = await conn.release(
                    queue_name,
                    job_id,
                    json.dumps(retry_data),
                    delay=max(job_instance.retry_after(), 0),
                )
                if released:
                    logger.info(
                        "[worker-%d] ↻ %s (attempt %d/%d)",
                        worker_id,
                        job_class_name,
                        attempt,
                        job_instance.max_tries(),
                    )
                    return

                # A lost claim means the visibility reaper owns recovery. Do
                # not log a permanent failure or call failed() while another
                # worker might already hold the original delivery.
                logger.warning(
                    "[worker-%d] could not release %s for retry; "
                    "waiting for visibility recovery",
                    worker_id,
                    job_class_name,
                )
                return

            if job_instance is not None:
                try:
                    await job_instance.failed(exc)
                except Exception:
                    logger.exception(
                        "[worker-%d] failed() callback raised for %s",
                        worker_id,
                        job_class_name,
                    )

            try:
                from .connection import RedisConnection
                from .failed import RedisFailedRepository

                payload = json.dumps(
                    {key: value for key, value in job_data.items() if key != "_job_id"}
                )
                repo = self.failed_repo
                if (
                    isinstance(conn, RedisConnection)
                    and isinstance(repo, RedisFailedRepository)
                    and repo.connection.url == conn.url
                    and repo.connection.prefix == conn.prefix
                ):
                    recorded = await repo.fail_claim(
                        conn, queue_name, job_id, job_class_name, payload, tb
                    )
                    if not recorded:
                        logger.warning("Lost claim for failed job %s", job_id)
                    return
                await repo.log(
                    queue=queue_name,
                    job_id=job_id,
                    job_class=job_class_name,
                    payload=payload,
                    exception=tb,
                )
            except Exception:
                logger.exception("Failed to log failed job")
                return
            try:
                await conn.fail(queue_name, job_id, payload, tb)
            except Exception:
                logger.exception("Failed to settle failed job")

    async def _fire_with_heartbeat(
        self,
        conn: QueueConnection,
        queue_name: str,
        job_id: str,
        job_instance: Any,
        worker_id: int,
        job_class_name: str,
    ) -> bool:
        """Run ``job_instance.fire()`` while extending its claim on a heartbeat.

        Stops extending before returning or propagating any error, timeout, or
        cancellation. Returns ``False`` if the backend reports the claim was
        lost while running, cancelling execution without killing the worker.
        """
        interval = conn.heartbeat_interval()
        if interval is None or interval <= 0:
            await job_instance.fire()
            return True

        job_task = asyncio.create_task(job_instance.fire())
        heartbeat = asyncio.create_task(
            self._renew_claim(
                conn,
                queue_name,
                job_id,
                interval,
                worker_id,
                job_class_name,
            )
        )
        try:
            done, _ = await asyncio.wait(
                {job_task, heartbeat}, return_when=asyncio.FIRST_COMPLETED
            )
            if heartbeat in done:
                heartbeat.result()
                if not job_task.done():
                    job_task.cancel()
                results = await asyncio.gather(job_task, return_exceptions=True)
                if isinstance(results[0], Exception):
                    logger.warning(
                        "[worker-%d] ignoring error from %s (%s) after lost claim: %s",
                        worker_id,
                        job_class_name,
                        job_id,
                        results[0],
                    )
                return False
            job_task.result()
            return True
        finally:
            pending = [t for t in (heartbeat, job_task) if not t.done()]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    async def _renew_claim(
        self,
        conn: QueueConnection,
        queue_name: str,
        job_id: str,
        interval: float,
        worker_id: int,
        job_class_name: str,
    ) -> None:
        """Periodically extend ``job_id``'s claim until cancelled or lost."""
        sleep_for = interval
        while True:
            await asyncio.sleep(sleep_for)
            try:
                extended = await conn.extend_claim(queue_name, job_id)
            except Exception:
                logger.warning(
                    "[worker-%d] failed to extend claim for %s (%s); will retry",
                    worker_id,
                    job_class_name,
                    job_id,
                    exc_info=True,
                )
                sleep_for = min(interval / 3, 1.0)
                continue
            sleep_for = interval
            if not extended:
                logger.warning(
                    "[worker-%d] lost claim for %s (%s); cancelling execution",
                    worker_id,
                    job_class_name,
                    job_id,
                )
                return

    @staticmethod
    def _build_job(job_cls: type, job_data: dict[str, Any]) -> Any:
        """Reconstruct the job from what was queued.

        Two payload shapes exist. ``dispatch`` records the call —
        ``{"args": [...], "kwargs": {...}}`` — and :meth:`Job.payload` records
        the instance's attributes under ``data``. Reading only ``data`` meant a
        dispatched job was rebuilt with no arguments at all: it ran, reported
        success, and used its defaults.

        Args:
            job_cls: The class to build.
            job_data: The decoded payload.

        Returns:
            The job instance to run.
        """
        if "args" in job_data or "kwargs" in job_data:
            return job_cls(*job_data.get("args", []), **job_data.get("kwargs", {}))
        return job_cls(**job_data.get("data", {}))

    def _resolve_job_class(self, name: str) -> type:
        """Find the class that handles a queued payload.

        Args:
            name: What the payload names, either ``module.Class`` as
                :meth:`Dispatchable.job_reference` writes it, or a bare class
                name from a payload queued by an older release.

        Returns:
            The job class.

        Raises:
            RuntimeError: If nothing of that name can be found, saying what
                would make it findable.
        """
        module_path, _, attribute = name.rpartition(".")
        if module_path:
            module = importlib.import_module(module_path)
            return getattr(module, attribute)

        # A bare name: search the classes that have been imported. This is how
        # payloads written before job references were qualified still run, and
        # it is why a project imports its jobs in one package — a class nobody
        # imported is a class this cannot find.
        found = self._search_subclasses(name)
        if found is not None:
            return found

        raise RuntimeError(
            f"Cannot resolve job class: {name}. Import it before the worker "
            f"starts — a project's jobs package is the usual place — or queue "
            f"it from a release that records where the class lives."
        )

    @staticmethod
    def _search_subclasses(name: str) -> type | None:
        """Depth-first search of every imported job class for *name*."""
        from .job import Dispatchable

        seen: set = set()
        stack = list(Dispatchable.__subclasses__())
        while stack:
            candidate = stack.pop()
            if candidate in seen:
                continue
            seen.add(candidate)
            if candidate.__name__ == name:
                return candidate
            stack.extend(candidate.__subclasses__())
        return None


class WorkerPool:
    """Manage multiple :class:`QueueWorker` instances.

    Usage::

        pool = WorkerPool()
        pool.add(worker1).add(worker2)
        await pool.start()
        await pool.shutdown()
    """

    def __init__(self):
        """Init"""
        self._workers: list[QueueWorker] = []
        self._tasks: list[asyncio.Task] = []

    def add(self, worker: QueueWorker) -> WorkerPool:
        """Add"""
        self._workers.append(worker)
        return self

    async def start(self) -> None:
        """Start"""
        self._tasks = [asyncio.create_task(w.run()) for w in self._workers]

    async def shutdown(self) -> None:
        """Shutdown"""
        for w in self._workers:
            w.stop()
        await asyncio.gather(*self._tasks, return_exceptions=True)
