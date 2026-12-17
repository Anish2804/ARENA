import asyncio
import os
import time
import uuid

import pytest

from app.orchestrator.queue import MemoryQueue, RedisQueue

TEST_REDIS_URL = os.getenv("TEST_REDIS_URL", "redis://localhost:6379/15")


async def _redis_queue():
    q = RedisQueue(TEST_REDIS_URL, namespace=f"arena-test-{uuid.uuid4().hex[:8]}")
    try:
        await q.connect()
    except Exception:
        pytest.skip(f"Redis not reachable at {TEST_REDIS_URL}")
    return q


async def _cleanup(q):
    if isinstance(q, RedisQueue):
        keys = await q.r.keys(f"{q.ns}:*")
        if keys:
            await q.r.delete(*keys)
        await q.close()


@pytest.fixture(params=["memory", "redis"])
async def queue(request):
    q = MemoryQueue() if request.param == "memory" else await _redis_queue()
    yield q
    await _cleanup(q)


async def test_fifo_lease_and_ack(queue):
    for j in ("a", "b", "c"):
        await queue.enqueue(j)
    assert await queue.lease("w1") == "a"
    assert await queue.lease("w2") == "b"
    stats = await queue.stats()
    assert stats["ready"] == 1 and stats["processing"] == 2
    leases = await queue.leases()
    assert leases["a"]["worker_id"] == "w1" and leases["b"]["worker_id"] == "w2"
    await queue.ack("a")
    assert "a" not in await queue.leases()
    assert await queue.contains("b") and not await queue.contains("a")


async def test_lease_on_empty_queue_returns_none(queue):
    assert await queue.lease("w1") is None


async def test_each_job_is_leased_exactly_once_under_contention(queue):
    ids = [f"job-{i}" for i in range(200)]
    for j in ids:
        await queue.enqueue(j)

    got: list[str] = []

    async def worker(n):
        while (jid := await queue.lease(f"w{n}")) is not None:
            got.append(jid)

    await asyncio.gather(*(worker(n) for n in range(12)))
    assert sorted(got) == sorted(ids)


async def test_delayed_retry_is_promoted_when_due(queue):
    await queue.schedule("later", time.time() + 60)
    await queue.schedule("now", time.time() - 1)
    assert await queue.promote_due() == 1
    assert await queue.lease("w") == "now"
    assert await queue.lease("w") is None
    assert await queue.promote_due(now=time.time() + 120) == 1
    assert await queue.lease("w") == "later"


async def test_recover_requeues_once(queue):
    await queue.enqueue("j")
    assert await queue.lease("dead-worker") == "j"
    assert await queue.recover("j") is True
    assert await queue.recover("j") is False  # a second reaper must not duplicate it
    assert await queue.lease("w2") == "j"


async def test_heartbeats_and_liveness(queue):
    await queue.heartbeat("w1", {"id": "w1", "state": "idle", "last_heartbeat": time.time()}, ttl=0.3)
    await queue.heartbeat("w2", {"id": "w2", "state": "busy", "last_heartbeat": time.time()}, ttl=30)
    assert await queue.alive_worker_ids() == {"w1", "w2"}
    await asyncio.sleep(0.45)
    assert await queue.alive_worker_ids() == {"w2"}
    workers = {w["id"]: w for w in await queue.workers()}
    assert workers["w1"]["alive"] is False and workers["w2"]["alive"] is True
    await queue.unregister("w2")
    assert "w2" not in {w["id"] for w in await queue.workers()}


async def test_dead_letter_and_counters(queue):
    await queue.dead_letter("j1", "boom")
    await queue.incr("retries")
    await queue.incr("retries", 2)
    stats = await queue.stats()
    assert stats["dead_letter"] == 1
    assert stats["counters"]["retries"] == 3


async def test_remove(queue):
    await queue.enqueue("x")
    await queue.schedule("y", time.time() + 100)
    await queue.remove("x")
    await queue.remove("y")
    assert not await queue.contains("x") and not await queue.contains("y")
