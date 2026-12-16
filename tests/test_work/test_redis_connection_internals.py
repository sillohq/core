"""Coverage for RedisConnection._r()'s lazy-connect/cache behavior and the
blocking (timeout > 0) branch of pop(), against an in-process fakeredis
server rather than a real one — same approach as
test_redis_queue_reliability.py.
"""

from __future__ import annotations

import asyncio
import time

import pytest

fakeredis = pytest.importorskip(
    "fakeredis", reason="fakeredis provides the in-process Redis these tests need"
)

from sillo.work.queue import connection as connection_module
from sillo.work.queue.connection import RedisConnection


@pytest.fixture(autouse=True)
def _fake_aioredis(monkeypatch):
    """Point RedisConnection._r()'s aioredis.from_url at a fake server."""
    server = fakeredis.aioredis.FakeRedis(decode_responses=True)

    class FakeAioredisModule:
        @staticmethod
        def from_url(url, decode_responses=True):
            return server

    monkeypatch.setattr(connection_module, "aioredis", FakeAioredisModule)
    return server


async def test_r_connects_lazily_and_caches_the_client():
    conn = RedisConnection()
    assert conn._redis is None

    first = await conn._r()
    assert conn._redis is first

    second = await conn._r()
    assert second is first


async def test_pop_with_timeout_uses_blmove_and_claims_the_job():
    conn = RedisConnection(visibility_timeout=30.0)

    job_id = await conn.push("emails", "payload-a")
    result = await conn.pop("emails", timeout=1)

    assert result == (job_id, "payload-a")
    assert await conn.in_flight("emails") == 1


async def test_pop_with_timeout_returns_none_when_nothing_is_ready():
    conn = RedisConnection(visibility_timeout=30.0)
    assert await conn.pop("emails", timeout=0.1) is None


async def test_pop_preferred_takes_the_earlier_queue_when_both_have_work():
    conn = RedisConnection(visibility_timeout=30.0)
    await conn.push("reports", "export")
    await conn.push("mail", "ping")

    found = await conn.pop_preferred(["mail", "reports"], timeout=0)

    assert found is not None
    queue_name, _job_id, payload = found
    assert queue_name == "mail"
    assert payload == "ping"
    assert await conn.in_flight("mail") == 1
    assert await conn.in_flight("reports") == 0


async def test_pop_preferred_wakes_when_a_later_queue_receives_a_job():
    """Blocking on ``mail`` alone used to hide a job pushed to ``reports``."""
    conn = RedisConnection(visibility_timeout=30.0)
    waiting = asyncio.create_task(conn.pop_preferred(["mail", "reports"], timeout=2))
    await asyncio.sleep(0.05)
    assert not waiting.done()

    started = time.monotonic()
    await conn.push("reports", "export")
    found = await asyncio.wait_for(waiting, timeout=1)

    assert found is not None
    queue_name, _job_id, payload = found
    assert (queue_name, payload) == ("reports", "export")
    assert time.monotonic() - started < 0.5
    assert await conn.in_flight("reports") == 1


async def test_pop_preferred_wakes_every_waiter():
    conn = RedisConnection(visibility_timeout=30.0)
    waiters = [
        asyncio.create_task(conn.pop_preferred(["mail", "reports"], timeout=2))
        for _ in range(2)
    ]
    await asyncio.sleep(0.05)
    assert not any(waiter.done() for waiter in waiters)

    await conn.push("reports", "one")
    await conn.push("reports", "two")
    found = await asyncio.wait_for(asyncio.gather(*waiters), timeout=1)

    assert sorted(item[2] for item in found) == ["one", "two"]


async def test_pop_preferred_ignores_wakes_for_queues_it_is_not_listening_to():
    conn = RedisConnection(visibility_timeout=30.0)
    waiting = asyncio.create_task(conn.pop_preferred(["mail", "reports"], timeout=1))
    await asyncio.sleep(0.05)
    await (await conn._r()).publish(conn._notify_channel(), "other")
    await conn.push("reports", "export")
    found = await asyncio.wait_for(waiting, timeout=1)
    assert found is not None
    assert found[0] == "reports"
    assert found[2] == "export"


async def test_pop_preferred_claims_a_job_that_lands_while_subscribing():
    conn = RedisConnection(visibility_timeout=30.0)
    client = await conn._r()
    original = client.pubsub

    def pubsub():
        subscription = original()
        subscribe = subscription.subscribe

        async def subscribe_and_push(channel):
            await conn.push("reports", "during-subscribe")
            return await subscribe(channel)

        subscription.subscribe = subscribe_and_push
        return subscription

    client.pubsub = pubsub
    found = await conn.pop_preferred(["mail", "reports"], timeout=1)
    assert found is not None
    assert found[2] == "during-subscribe"


async def test_pop_preferred_returns_none_when_the_wait_expires():
    conn = RedisConnection(visibility_timeout=30.0)
    assert await conn.pop_preferred([], timeout=1) is None
    assert await conn.pop_preferred(["mail", "reports"], timeout=0.1) is None


async def test_pop_preferred_returns_when_the_deadline_passed_during_a_wake():
    conn = RedisConnection(visibility_timeout=30.0)
    waiting = asyncio.create_task(conn.pop_preferred(["mail", "reports"], timeout=0.2))
    await asyncio.sleep(0.25)
    await (await conn._r()).publish(conn._notify_channel(), "other")
    assert await asyncio.wait_for(waiting, timeout=1) is None


async def test_pop_preferred_decodes_binary_replies():
    server = fakeredis.aioredis.FakeRedis(decode_responses=False)

    class BinaryRedis(RedisConnection):
        async def _r(self):
            return server

    conn = BinaryRedis(visibility_timeout=30.0)
    waiting = asyncio.create_task(conn.pop_preferred(["mail", "reports"], timeout=1))
    await asyncio.sleep(0.05)
    await conn.push("reports", "export")
    found = await asyncio.wait_for(waiting, timeout=1)
    assert found is not None
    assert found[0] == "reports"
    payload = found[2]
    assert payload == "export" or payload == b"export"


async def test_a_failing_notify_close_does_not_lose_the_job():
    conn = RedisConnection(visibility_timeout=30.0)
    client = await conn._r()
    original = client.pubsub

    def pubsub():
        subscription = original()
        close = subscription.aclose

        async def close_and_fail():
            await close()
            raise RuntimeError("close failed")

        subscription.aclose = close_and_fail
        return subscription

    client.pubsub = pubsub
    waiting = asyncio.create_task(conn.pop_preferred(["mail", "reports"], timeout=1))
    await asyncio.sleep(0.05)
    await conn.push("reports", "export")
    found = await asyncio.wait_for(waiting, timeout=1)
    assert found is not None
    assert found[2] == "export"


async def test_pop_preferred_can_be_cancelled_while_waiting():
    conn = RedisConnection(visibility_timeout=30.0)
    waiting = asyncio.create_task(conn.pop_preferred(["mail", "reports"], timeout=30))
    await asyncio.sleep(0.05)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(waiting, timeout=1)


async def test_r_reports_a_missing_redis_client(monkeypatch):
    monkeypatch.setattr(connection_module, "aioredis", None)
    conn = RedisConnection()

    with pytest.raises(RuntimeError, match="pip install sillo\\[events\\]"):
        await conn._r()
