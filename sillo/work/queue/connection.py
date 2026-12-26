"""
sillo.work.queue.connection — Multi-backend queue connection broker.

Manages named queue connections (sync, Redis, database) — inspired by
Laravel's queue connection system.  A single ``ConnectionManager``
brokers multiple backends, each identified by a name like ``"default"``,
``"redis"``, or ``"database"``.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
import uuid
from abc import ABC, abstractmethod
from typing import Annotated, Any

from typing_extensions import Doc

logger = logging.getLogger("sillo.work.queue.connection")

try:
    import redis.asyncio as aioredis  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - exercised only without redis installed
    aioredis = None  # ty: ignore[invalid-assignment]


class QueueConnection(ABC):
    """Abstract queue connection — push / pop / size / clear."""

    @abstractmethod
    async def push(
        self,
        queue_name: Annotated[str, Doc("Target queue name.")],
        payload: Annotated[str, Doc("Serialised job payload.")],
        *,
        delay: Annotated[int, Doc("Seconds to delay before the job is available.")] = 0,
    ) -> str:
        """Push a job onto the queue. Returns a job ID."""
        ...  # pragma: no cover - abstract method

    @abstractmethod
    async def pop(
        self,
        queue_name: Annotated[str, Doc("Queue to pop from.")],
        *,
        timeout: Annotated[float, Doc("Seconds to block waiting for a job.")] = 0,
    ) -> tuple[str, str] | None:
        """Pop the next available job. Returns (job_id, payload) or None."""
        ...  # pragma: no cover - abstract method

    async def pop_preferred(
        self,
        queue_names: Annotated[list[str], Doc("Queues to watch, earlier names first.")],
        *,
        timeout: Annotated[
            float, Doc("Seconds to wait for a job on any of the queues.")
        ] = 0,
    ) -> tuple[str, str, str] | None:
        """Pop the next job, preferring earlier queue names.

        The wait covers every name at once. An empty queue at the front of
        the list must not hide a job sitting further along, and when more
        than one queue has a job the earlier name wins.

        Connections that can wait on several queues at once should override
        this. The default polls each queue without blocking, then sleeps
        briefly, so a job is still noticed within a short poll.

        Returns:
            ``(queue_name, job_id, payload)``, or None when the wait expires.
        """
        if not queue_names:
            return None
        deadline = time.monotonic() + max(timeout, 0)
        while True:
            for name in queue_names:
                popped = await self.pop(name, timeout=0)
                if popped:
                    job_id, payload = popped
                    return name, job_id, payload
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            await asyncio.sleep(min(0.05, remaining))

    @abstractmethod
    async def size(self, queue_name: Annotated[str, Doc("Queue name.")]) -> int:
        """Number of pending jobs."""
        ...  # pragma: no cover - abstract method

    async def clear(self, queue_name: Annotated[str, Doc("Queue name.")]) -> None:
        """Remove all pending jobs from *queue_name*."""

    def heartbeat_interval(self) -> float | None:
        """Seconds between claim renewals while a worker runs a job.

        Returns ``None`` when claims do not expire (e.g. :class:`SyncConnection`)
        and no background heartbeat is needed.
        """
        return None

    async def extend_claim(
        self,
        queue_name: Annotated[str, Doc("Queue name.")],
        job_id: Annotated[str, Doc("ID of the in-flight job.")],
    ) -> bool:
        """Extend the lease on an in-flight job.

        Backends with expiring visibility claims should override this to
        atomically push the claim's deadline forward only while the job is
        still held. Returns ``True`` if the claim is still active, or
        ``False`` if it has been acknowledged, released, or expired.
        """
        return True

    async def ack(
        self,
        queue_name: Annotated[str, Doc("Queue name.")],
        job_id: Annotated[str, Doc("Job ID to acknowledge.")],
    ) -> None:
        """Mark a job as successfully processed."""

    async def release(
        self,
        queue_name: Annotated[str, Doc("Queue name.")],
        job_id: Annotated[str, Doc("ID of the in-flight job.")],
        payload: Annotated[str, Doc("Serialised payload for the next attempt.")],
        *,
        delay: Annotated[int, Doc("Seconds before the next attempt is available.")] = 0,
    ) -> bool:
        """Requeue an in-flight job and release its existing claim.

        Backends with durable in-flight state should override this method to
        make the handoff atomic.  The default is sufficient for connections
        whose ``pop`` removes a job outright, such as :class:`SyncConnection`.
        """
        await self.push(queue_name, payload, delay=delay)
        await self.ack(queue_name, job_id)
        return True

    async def fail(
        self,
        queue_name: Annotated[str, Doc("Queue name.")],
        job_id: Annotated[str, Doc("Job ID that failed.")],
        payload: Annotated[
            str, Doc("Serialised job payload for the failed repository.")
        ],
        exception: Annotated[str, Doc("Exception message.")],
    ) -> None:
        """Record a permanently failed job."""


class SyncConnection(QueueConnection):
    """In-process queue — backed by an ``asyncio.Queue`` with priority heap.

    Suitable for development and single-process deployments.  Not persistent.
    """

    def __init__(self):
        """Init"""
        self._queues: dict[str, asyncio.PriorityQueue] = {}
        self._delayed: dict[str, list[tuple[float, str, str]]] = {}
        self._pending: dict[str, dict[str, str]] = {}
        self._acks: dict[str, set[str]] = {}
        # Set when a ready job lands. ``pop_preferred`` waits on these so an
        # idle worker wakes on whichever queue actually received the job.
        self._ready: dict[str, asyncio.Event] = {}

    def _ensure(self, name: str) -> None:
        """Ensure"""
        if name not in self._queues:
            self._queues[name] = asyncio.PriorityQueue()
            self._delayed[name] = []
            self._pending[name] = {}
            self._acks[name] = set()
            self._ready[name] = asyncio.Event()

    async def push(self, queue_name: str, payload: str, *, delay: int = 0) -> str:
        """Push"""
        self._ensure(queue_name)
        job_id = uuid.uuid4().hex
        if delay > 0:
            self._delayed[queue_name].append(
                (time.monotonic() + delay, job_id, payload)
            )
        else:
            await self._queues[queue_name].put((0, job_id, payload))
            self._ready[queue_name].set()
        self._pending[queue_name][job_id] = payload
        return job_id

    async def pop(
        self, queue_name: str, *, timeout: float = 0
    ) -> tuple[str, str] | None:
        """Pop"""
        self._ensure(queue_name)
        self._release_delayed(queue_name)

        # ``timeout=0`` is a non-blocking claim. Treating it as "wait forever"
        # (``timeout or None``) made a priority scan of several queues hang
        # on the first empty one — the same stall a blocking pop causes.
        if timeout <= 0:
            return self._take_now(queue_name)

        try:
            _, job_id, payload = await asyncio.wait_for(
                self._queues[queue_name].get(), timeout=timeout
            )
            if self._queues[queue_name].empty():
                self._ready[queue_name].clear()
            return job_id, payload
        except asyncio.TimeoutError:
            return None

    async def pop_preferred(
        self,
        queue_names: list[str],
        *,
        timeout: float = 0,
    ) -> tuple[str, str, str] | None:
        """Pop the earliest queue that has a job, waiting on all of them."""
        if not queue_names:
            return None
        for name in queue_names:
            self._ensure(name)

        deadline = time.monotonic() + max(timeout, 0)
        while True:
            for name in queue_names:
                self._release_delayed(name)
            found = self._take_preferred(queue_names)
            if found is not None:
                return found
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None

            # Clear only while the queues are still empty, and do it before
            # waiting, with no await in between. A push that lands after the
            # clear sets the event and the wait returns; a push that landed
            # before it was taken above.
            for name in queue_names:
                if self._queues[name].empty():
                    self._ready[name].clear()
            waiters = [
                asyncio.create_task(self._ready[name].wait()) for name in queue_names
            ]
            try:
                done, _pending = await asyncio.wait(
                    waiters,
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for waiter in waiters:
                    if not waiter.done():
                        waiter.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)
            if not done:
                return None

    def _take_now(self, queue_name: str) -> tuple[str, str] | None:
        """Take one ready job without waiting. None when the queue is empty."""
        found = self._take_preferred([queue_name])
        if found is None:
            return None
        _name, job_id, payload = found
        return job_id, payload

    def _take_preferred(self, queue_names: list[str]) -> tuple[str, str, str] | None:
        """Take from the earliest non-empty queue. No awaiting."""
        for name in queue_names:
            queue = self._queues[name]
            if queue.empty():
                continue
            _, job_id, payload = queue.get_nowait()
            if queue.empty():
                self._ready[name].clear()
            return name, job_id, payload
        return None

    async def size(self, queue_name: str) -> int:
        """Size"""
        self._ensure(queue_name)
        return self._queues[queue_name].qsize() + len(self._delayed.get(queue_name, []))

    async def clear(self, queue_name: str) -> None:
        """Clear"""
        self._ensure(queue_name)
        while not self._queues[queue_name].empty():
            self._queues[queue_name].get_nowait()
        self._delayed[queue_name].clear()
        self._pending[queue_name].clear()
        self._ready[queue_name].clear()

    def _release_delayed(self, name: str) -> None:
        """Release Delayed"""
        now = time.monotonic()
        remaining = []
        for when, jid, payload in self._delayed[name]:
            if when <= now:
                self._queues[name].put_nowait((0, jid, payload))
                self._ready[name].set()
            else:
                remaining.append((when, jid, payload))
        self._delayed[name] = remaining


#: Move every job whose delay has elapsed onto the ready list, atomically.
#:
#: The read-then-write this replaces could not be made safe from the client:
#: two workers both saw the same due set and pushed it twice, and the delete
#: was ``ZREMRANGEBYSCORE(0, now)`` — a *range* — so a job that became due
#: between the read and the delete was erased without ever being pushed.
#: Removing each member by name, inside one script, closes both.
_MIGRATE_LUA = """
local due = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
for i = 1, #due do
    redis.call('LPUSH', KEYS[2], due[i])
    redis.call('ZREM', KEYS[1], due[i])
end
return #due
"""

#: Take one job from the ready list and claim it, atomically.
#:
#: The move and the claim have to happen together, or a crash between them
#: leaves an entry in ``processing`` that no deadline covers.
_CLAIM_LUA = """
local raw = redis.call('RPOP', KEYS[1])
if not raw then return false end
redis.call('LPUSH', KEYS[2], raw)
redis.call('ZADD', KEYS[3], ARGV[1], raw)
return raw
"""

#: Claim the first non-empty ready list, in the order the keys are given.
#:
#: One script, so two workers cannot each believe they took the same job, and
#: the decision "mail before reports" happens atomically with the claim.
#: Keys are ``(ready, processing, claims)`` repeated once per queue. The
#: returned index is 0-based and selects which queue the payload came from.
_CLAIM_PREFERRED_LUA = """
local deadline = ARGV[1]
local groups = math.floor(#KEYS / 3)
for i = 0, groups - 1 do
    local ready = KEYS[i * 3 + 1]
    local processing = KEYS[i * 3 + 2]
    local claims = KEYS[i * 3 + 3]
    local raw = redis.call('RPOP', ready)
    if raw then
        redis.call('LPUSH', processing, raw)
        redis.call('ZADD', claims, deadline, raw)
        return {i, raw}
    end
end
return false
"""

#: Return timed-out claims to the ready list, and adopt orphans.
#:
#: Two jobs in one script. Any claim past its deadline goes back to the ready
#: list — that is the recovery path for a worker that died holding a job. And
#: anything sitting in ``processing`` with no claim at all is given one: that
#: is the entry a crash in the gap between ``BLMOVE`` and the claim would
#: otherwise strand forever, invisible to the deadline sweep.
_REAP_LUA = """
local expired = redis.call('ZRANGEBYSCORE', KEYS[2], '-inf', ARGV[1])
for i = 1, #expired do
    if redis.call('LREM', KEYS[1], 1, expired[i]) > 0 then
        redis.call('LPUSH', KEYS[3], expired[i])
    end
    redis.call('ZREM', KEYS[2], expired[i])
end
local held = redis.call('LRANGE', KEYS[1], 0, -1)
for i = 1, #held do
    if redis.call('ZSCORE', KEYS[2], held[i]) == false then
        redis.call('ZADD', KEYS[2], ARGV[2], held[i])
    end
end
return #expired
"""

#: Drop a finished job's claim.
#:
#: ``ack`` is handed a job id, not the raw entry, and the raw entry is what
#: the list holds. The in-flight list is bounded by the number of workers, so
#: scanning it is cheaper than maintaining a second index to avoid the scan.
_ACK_LUA = """
local held = redis.call('LRANGE', KEYS[1], 0, -1)
local prefix = ARGV[1] .. ':'
for i = 1, #held do
    if string.sub(held[i], 1, string.len(prefix)) == prefix then
        redis.call('LREM', KEYS[1], 1, held[i])
        redis.call('ZREM', KEYS[2], held[i])
        return 1
    end
end
return 0
"""


#: Atomically extend a live in-flight job's claim deadline.
#:
#: Only an entry still held in ``processing`` with a non-expired score in
#: ``claims`` is extended. Checking ``processing`` and the live score prevents
#: a late heartbeat after ``ack``, ``release``, ``fail``, or reaping from
#: resurrecting a ghost entry in ``claims``, and never shrinks the deadline if
#: the local clock steps backward.
_EXTEND_LUA = """
local held = redis.call('LRANGE', KEYS[1], 0, -1)
local prefix = ARGV[1] .. ':'
local now = tonumber(ARGV[2])
local deadline = tonumber(ARGV[3])
for i = 1, #held do
    if string.sub(held[i], 1, string.len(prefix)) == prefix then
        local current = redis.call('ZSCORE', KEYS[2], held[i])
        if not current or tonumber(current) <= now then
            return 0
        end
        if deadline > tonumber(current) then
            redis.call('ZADD', KEYS[2], deadline, held[i])
        end
        return 1
    end
end
return 0
"""


#: Atomically replace an in-flight job with its next attempt.
#:
#: Retrying with ``push`` followed by ``ack`` risks duplicate work if the
#: worker dies between calls.  Doing the handoff in Redis means a retry is
#: either wholly scheduled or the original claim remains for recovery.
_RELEASE_LUA = """
local held = redis.call('LRANGE', KEYS[1], 0, -1)
local prefix = ARGV[1] .. ':'
for i = 1, #held do
    if string.sub(held[i], 1, string.len(prefix)) == prefix then
        if redis.call('LREM', KEYS[1], 1, held[i]) == 0 then return 0 end
        redis.call('ZREM', KEYS[2], held[i])
        if tonumber(ARGV[3]) > 0 then
            redis.call('ZADD', KEYS[4], ARGV[3], ARGV[2])
        else
            redis.call('LPUSH', KEYS[3], ARGV[2])
        end
        return 1
    end
end
return 0
"""


class RedisConnection(QueueConnection):
    """Redis-backed persistent queue connection.

    Delivery is **at-least-once**. A job is moved to an in-flight list when a
    worker takes it and only removed once that worker acknowledges it, so a
    worker that dies mid-job does not take the job with it — the job returns
    to the queue after ``visibility_timeout`` seconds and another worker runs
    it.

    The cost of that guarantee is that a job can run twice: once if a worker
    stalls past its visibility timeout without renewing its claim, and once if
    a worker dies after finishing but before acknowledging. :class:`QueueWorker`
    extends the claim periodically while ``handle()`` is running so healthy
    long-running jobs are not reaped out from under themselves. **Jobs must
    still be idempotent.** There is no configuration that removes this;
    exactly-once delivery is not something a queue can offer.

    Attributes:
        visibility_timeout: Seconds an unrenewed claim may remain in flight
            before the job is considered abandoned and returned to the queue.
            :class:`QueueWorker` renews active claims every third of this
            duration.
    """

    def __init__(
        self,
        url: Annotated[str, Doc("Redis connection URL.")] = "redis://localhost:6379",
        *,
        prefix: Annotated[str, Doc("Key prefix.")] = "sillo:queue:",
        visibility_timeout: Annotated[
            float,
            Doc("Seconds before an unacknowledged job is handed to another worker."),
        ] = 300.0,
    ):
        """Init"""
        if (
            isinstance(visibility_timeout, bool)
            or not math.isfinite(visibility_timeout)
            or visibility_timeout <= 0
        ):
            raise ValueError("visibility_timeout must be finite and greater than zero")
        self.url = url
        self.prefix = prefix
        self.visibility_timeout = visibility_timeout
        self._redis: Any = None

    async def _r(self):
        """R"""
        if self._redis is not None:
            return self._redis
        if aioredis is None:
            raise RuntimeError("Redis queue requires redis: pip install sillo[events]")
        self._redis = aioredis.from_url(self.url, decode_responses=True)
        return self._redis

    def _keys(self, queue_name: str) -> tuple[str, str, str, str]:
        """The four keys a queue occupies.

        Args:
            queue_name: Logical queue name.

        Returns:
            ``(ready, delayed, processing, claims)``. ``ready`` is the list
            workers take from, ``delayed`` the sorted set of not-yet-due jobs,
            ``processing`` the list of jobs currently held by a worker, and
            ``claims`` the sorted set of their deadlines.
        """
        key = f"{self.prefix}{queue_name}"
        return key, f"{key}:delayed", f"{key}:processing", f"{key}:claims"

    async def push(self, queue_name: str, payload: str, *, delay: int = 0) -> str:
        """Push"""
        r = await self._r()
        # `hash()` is seeded per process, so the same payload produced a
        # different id in every worker and ids collided within a microsecond.
        # An id nothing can correlate on is not an id.
        job_id = uuid.uuid4().hex
        key, delayed, _, _ = self._keys(queue_name)
        if delay > 0:
            await r.zadd(delayed, {f"{job_id}:{payload}": time.time() + delay})
        else:
            await r.lpush(key, f"{job_id}:{payload}")
            # Wake workers blocked in ``pop_preferred``. The job itself stays
            # on this queue's ready list until a claim script moves it, so a
            # worker that dies during the wait loses nothing.
            await self._signal_ready(r, queue_name)
        return job_id

    async def pop(
        self, queue_name: str, *, timeout: float = 0
    ) -> tuple[str, str] | None:
        """Pop"""
        r = await self._r()
        key, _delayed, processing, claims = self._keys(queue_name)

        await self._migrate_delayed(r, key)
        await self._reap_expired(r, queue_name)

        if timeout > 0:
            # BLMOVE is itself atomic, so the job is never in neither list.
            # Compute the deadline after BLMOVE returns so waiting for work
            # never eats into the new job's visibility window; an entry that
            # misses the claim because this process died in between is adopted
            # by the next reap.
            raw = await r.blmove(key, processing, timeout, "RIGHT", "LEFT")
            if raw:
                await r.zadd(claims, {raw: time.time() + self.visibility_timeout})
        else:
            deadline = time.time() + self.visibility_timeout
            raw = await r.eval(_CLAIM_LUA, 3, key, processing, claims, deadline)

        if not raw:
            return None
        jid, _, payload = raw.partition(":")
        return jid, payload

    async def pop_preferred(
        self,
        queue_names: list[str],
        *,
        timeout: float = 0,
    ) -> tuple[str, str, str] | None:
        """Pop the earliest ready queue, blocking until any of them has a job.

        ``BLMOVE`` waits on a single list, so calling it once per queue makes
        an idle name at the front hide everything behind it. The claim script
        walks the lists in order, and the wait is a pub/sub wake that ``push``
        publishes to — the payload is never taken off its list just to be
        noticed.
        """
        if not queue_names:
            return None
        r = await self._r()
        found = await self._claim_preferred(r, queue_names)
        if found is not None or timeout <= 0:
            return found

        pubsub = r.pubsub()
        channel = self._notify_channel()
        names = set(queue_names)
        try:
            await pubsub.subscribe(channel)
            # A job pushed between the claim above and this subscribe is
            # already on its list. Claim again before blocking so that gap
            # cannot hide it for the rest of the timeout.
            found = await self._claim_preferred(r, queue_names)
            if found is not None:
                return found

            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                # ``subscribe`` does not read its own acknowledgement, so the
                # first message back is that ack, not a timeout. Only a
                # missing response means the wait expired.
                message = await pubsub.get_message(timeout=remaining)
                if message is None:
                    return None
                if message.get("type") != "message":
                    continue
                data = message.get("data")
                if isinstance(data, bytes):
                    data = data.decode()
                if data not in names:
                    continue
                found = await self._claim_preferred(r, queue_names)
                if found is not None:
                    return found
        finally:
            try:
                await pubsub.aclose()
            except Exception:
                logger.debug("closing queue notify subscription failed", exc_info=True)

    async def _claim_preferred(
        self, r: Any, queue_names: list[str]
    ) -> tuple[str, str, str] | None:
        """Maintenance, then one atomic claim across ``queue_names``."""
        for name in queue_names:
            ready, _, _, _ = self._keys(name)
            await self._migrate_delayed(r, ready)
            await self._reap_expired(r, name)

        keys: list[str] = []
        for name in queue_names:
            ready, _, processing, claims = self._keys(name)
            keys.extend((ready, processing, claims))
        deadline = time.time() + self.visibility_timeout
        result = await r.eval(_CLAIM_PREFERRED_LUA, len(keys), *keys, deadline)
        if not result:
            return None
        index = int(result[0])
        raw = result[1]
        if isinstance(raw, bytes):
            raw = raw.decode()
        job_id, _, payload = raw.partition(":")
        return queue_names[index], job_id, payload

    def _notify_channel(self) -> str:
        """Channel ``push`` publishes on when a job becomes ready."""
        return f"{self.prefix}notify"

    async def _signal_ready(self, r: Any, queue_name: str) -> None:
        """Tell idle ``pop_preferred`` waiters that ``queue_name`` may have work."""
        await r.publish(self._notify_channel(), queue_name)

    async def size(self, queue_name: str) -> int:
        """Size"""
        r = await self._r()
        key, delayed, _, _ = self._keys(queue_name)
        return int(await r.llen(key)) + int(await r.zcard(delayed))

    async def clear(self, queue_name: str) -> None:
        """Clear"""
        r = await self._r()
        await r.delete(*self._keys(queue_name))

    def heartbeat_interval(self) -> float | None:
        """Renew active claims every third of ``visibility_timeout``."""
        timeout = self.visibility_timeout
        if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("visibility_timeout must be finite and greater than zero")
        return max(timeout / 3, 0.001)

    async def extend_claim(self, queue_name: str, job_id: str) -> bool:
        """Atomically push an in-flight job's visibility deadline forward."""
        r = await self._r()
        _, _, processing, claims = self._keys(queue_name)
        now = time.time()
        deadline = now + self.visibility_timeout
        extended = await r.eval(
            _EXTEND_LUA, 2, processing, claims, job_id, now, deadline
        )
        return bool(extended)

    async def ack(self, queue_name: str, job_id: str) -> None:
        """Drop a finished job's claim so it is never redelivered.

        Until this lands the job is still in flight as far as the queue is
        concerned, which is the whole point — a worker that dies before
        acknowledging has its job handed to someone else.

        Args:
            queue_name: Queue the job came from.
            job_id: Id returned by :meth:`push` and handed back by
                :meth:`pop`.
        """
        r = await self._r()
        _, _, processing, claims = self._keys(queue_name)
        await r.eval(_ACK_LUA, 2, processing, claims, job_id)

    async def release(
        self, queue_name: str, job_id: str, payload: str, *, delay: int = 0
    ) -> bool:
        """Atomically schedule a retry and release the current claim."""
        r = await self._r()
        ready, delayed, processing, claims = self._keys(queue_name)
        next_job_id = uuid.uuid4().hex
        raw = f"{next_job_id}:{payload}"
        available_at = time.time() + delay if delay > 0 else 0
        released = await r.eval(
            _RELEASE_LUA,
            4,
            processing,
            claims,
            ready,
            delayed,
            job_id,
            raw,
            available_at,
        )
        if released and delay <= 0:
            await self._signal_ready(r, queue_name)
        return bool(released)

    async def fail(
        self, queue_name: str, job_id: str, payload: str, exception: str
    ) -> None:
        """Release a permanently failed job.

        The failure itself is recorded by the worker's failed-job repository;
        all this does is stop the queue holding the job in flight, so it is
        not redelivered once its visibility window closes.

        Args:
            queue_name: Queue the job came from.
            job_id: Id of the failed job.
            payload: Serialised payload, kept for the repository's benefit.
            exception: Exception message, likewise.
        """
        await self.ack(queue_name, job_id)

    async def in_flight(self, queue_name: str) -> int:
        """How many jobs are currently held by workers.

        Args:
            queue_name: Queue name.

        Returns:
            The number of jobs taken but not yet acknowledged. A number that
            keeps climbing means jobs are being taken and never acknowledged.
        """
        r = await self._r()
        _, _, processing, _ = self._keys(queue_name)
        return int(await r.llen(processing))

    async def _migrate_delayed(self, r, key: str) -> int:
        """Move every due delayed job onto the ready list.

        Args:
            r: Redis client.
            key: The ready-list key; the delayed set is derived from it.

        Returns:
            How many jobs became ready.
        """
        moved = int(
            await r.eval(_MIGRATE_LUA, 2, f"{key}:delayed", key, time.time()) or 0
        )
        if moved and key.startswith(self.prefix):
            await self._signal_ready(r, key.removeprefix(self.prefix))
        return moved

    async def _reap_expired(self, r, queue_name: str) -> int:
        """Return abandoned jobs to the queue.

        Args:
            r: Redis client.
            queue_name: Queue name.

        Returns:
            How many jobs were reclaimed.
        """
        key, _, processing, claims = self._keys(queue_name)
        now = time.time()
        reclaimed = int(
            await r.eval(
                _REAP_LUA,
                3,
                processing,
                claims,
                key,
                now,
                now + self.visibility_timeout,
            )
            or 0
        )
        if reclaimed:
            await self._signal_ready(r, queue_name)
        return reclaimed


class ConnectionManager:
    """Broker for multiple named queue connections.

    Usage::

        mgr = ConnectionManager()
        mgr.add("default", SyncConnection())
        mgr.add("redis", RedisConnection("redis://localhost:6379"))

        await mgr.connection("redis").push("emails", payload)
    """

    def __init__(self):
        """Init"""
        self._connections: dict[str, QueueConnection] = {}

    def add(
        self,
        name: Annotated[str, Doc("Connection name (e.g. 'default', 'redis').")],
        connection: Annotated[QueueConnection, Doc("Connection instance.")],
    ) -> ConnectionManager:
        """Register a named connection. Returns self for chaining."""
        self._connections[name] = connection
        return self

    def connection(
        self, name: Annotated[str, Doc("Connection name.")] = "default"
    ) -> QueueConnection:
        """Retrieve a connection by name. Raises KeyError if not found."""
        if name not in self._connections:
            raise KeyError(
                f"Queue connection '{name}' not registered. Use manager.add('{name}', ...)"
            )
        return self._connections[name]
