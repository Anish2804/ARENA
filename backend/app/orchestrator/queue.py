"""Task queue backends.

The queue only transports job ids. Every backend implements the *reliable queue*
pattern:

    ready list  --(atomic lease)-->  processing list + lease hash
                                        |  ack            -> removed
                                        |  worker dies    -> reaper moves it back to ready
    delayed zset (retry backoff)  --(promote when due)--> ready list
    dead-letter list (retries exhausted)

``RedisQueue`` is used whenever ``REDIS_URL`` is configured, which lets any number of
worker processes share one queue. ``MemoryQueue`` keeps the same semantics inside a
single process so the app still runs where no Redis is available.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Optional

logger = logging.getLogger("arena.queue")


class BaseQueue:
    backend: str = "base"

    async def connect(self) -> None: ...
    async def close(self) -> None: ...
    async def ping(self) -> bool: return True

    async def enqueue(self, job_id: str) -> None: raise NotImplementedError
    async def lease(self, worker_id: str) -> Optional[str]: raise NotImplementedError
    async def ack(self, job_id: str) -> None: raise NotImplementedError
    async def schedule(self, job_id: str, run_at: float) -> None: raise NotImplementedError
    async def promote_due(self, now: Optional[float] = None) -> int: raise NotImplementedError
    async def dead_letter(self, job_id: str, reason: str) -> None: raise NotImplementedError
    async def remove(self, job_id: str) -> None: raise NotImplementedError
    async def contains(self, job_id: str) -> bool: raise NotImplementedError

    async def heartbeat(self, worker_id: str, info: dict, ttl: float) -> None: raise NotImplementedError
    async def unregister(self, worker_id: str) -> None: raise NotImplementedError
    async def workers(self) -> list[dict]: raise NotImplementedError
    async def alive_worker_ids(self) -> set[str]: raise NotImplementedError
    async def leases(self) -> dict[str, dict]: raise NotImplementedError
    async def recover(self, job_id: str) -> bool: raise NotImplementedError

    async def incr(self, counter: str, amount: int = 1) -> None: raise NotImplementedError
    async def stats(self) -> dict: raise NotImplementedError


# --------------------------------------------------------------------------- Redis

# Atomically move one job from ready -> processing and record who holds the lease.
_LEASE_LUA = """
local id = redis.call('RPOP', KEYS[1])
if not id then return false end
redis.call('LPUSH', KEYS[2], id)
redis.call('HSET', KEYS[3], id, ARGV[1])
return id
"""

# Move due jobs from the delayed zset back onto the ready list.
_PROMOTE_LUA = """
local ids = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1], 'LIMIT', 0, 500)
for _, id in ipairs(ids) do
  redis.call('ZREM', KEYS[1], id)
  redis.call('LPUSH', KEYS[2], id)
end
return #ids
"""

# Return a leased job to the ready list (only if it is still in processing, so two
# reapers racing on the same job cannot enqueue it twice).
_RECOVER_LUA = """
local removed = redis.call('LREM', KEYS[1], 0, ARGV[1])
redis.call('HDEL', KEYS[2], ARGV[1])
if removed > 0 then
  redis.call('RPUSH', KEYS[3], ARGV[1])
  return 1
end
return 0
"""


class RedisQueue(BaseQueue):
    backend = "redis"

    def __init__(self, url: str, namespace: str = "arena"):
        self.url = url
        self.ns = namespace
        self.r = None
        self.k_ready = f"{namespace}:queue:ready"
        self.k_processing = f"{namespace}:queue:processing"
        self.k_leases = f"{namespace}:queue:leases"
        self.k_delayed = f"{namespace}:queue:delayed"
        self.k_dead = f"{namespace}:queue:dead"
        self.k_workers = f"{namespace}:workers"
        self.k_metrics = f"{namespace}:metrics"

    def _alive_key(self, worker_id: str) -> str:
        return f"{self.ns}:worker:{worker_id}:alive"

    async def connect(self) -> None:
        import redis.asyncio as redis_async

        self.r = redis_async.from_url(self.url, decode_responses=True)
        await self.r.ping()
        self._lease = self.r.register_script(_LEASE_LUA)
        self._promote = self.r.register_script(_PROMOTE_LUA)
        self._recover = self.r.register_script(_RECOVER_LUA)

    async def close(self) -> None:
        if self.r is not None:
            await self.r.aclose()
            self.r = None

    async def ping(self) -> bool:
        try:
            return bool(await self.r.ping())
        except Exception:
            return False

    async def enqueue(self, job_id: str) -> None:
        await self.r.lpush(self.k_ready, job_id)

    async def lease(self, worker_id: str) -> Optional[str]:
        payload = json.dumps({"worker_id": worker_id, "ts": time.time()})
        job_id = await self._lease(keys=[self.k_ready, self.k_processing, self.k_leases], args=[payload])
        return job_id or None

    async def ack(self, job_id: str) -> None:
        async with self.r.pipeline(transaction=True) as p:
            p.lrem(self.k_processing, 0, job_id)
            p.hdel(self.k_leases, job_id)
            await p.execute()

    async def schedule(self, job_id: str, run_at: float) -> None:
        await self.r.zadd(self.k_delayed, {job_id: run_at})

    async def promote_due(self, now: Optional[float] = None) -> int:
        return int(await self._promote(keys=[self.k_delayed, self.k_ready], args=[now or time.time()]))

    async def dead_letter(self, job_id: str, reason: str) -> None:
        await self.r.lpush(self.k_dead, json.dumps({"job_id": job_id, "reason": reason[:500], "ts": time.time()}))
        await self.r.ltrim(self.k_dead, 0, 999)

    async def remove(self, job_id: str) -> None:
        async with self.r.pipeline(transaction=True) as p:
            p.lrem(self.k_ready, 0, job_id)
            p.zrem(self.k_delayed, job_id)
            await p.execute()

    async def contains(self, job_id: str) -> bool:
        async with self.r.pipeline(transaction=False) as p:
            p.lpos(self.k_ready, job_id)
            p.lpos(self.k_processing, job_id)
            p.zscore(self.k_delayed, job_id)
            ready, processing, delayed = await p.execute()
        return ready is not None or processing is not None or delayed is not None

    async def heartbeat(self, worker_id: str, info: dict, ttl: float) -> None:
        async with self.r.pipeline(transaction=False) as p:
            p.hset(self.k_workers, worker_id, json.dumps(info))
            p.set(self._alive_key(worker_id), "1", px=int(ttl * 1000))
            await p.execute()

    async def unregister(self, worker_id: str) -> None:
        async with self.r.pipeline(transaction=False) as p:
            p.hdel(self.k_workers, worker_id)
            p.delete(self._alive_key(worker_id))
            await p.execute()

    async def workers(self) -> list[dict]:
        raw = await self.r.hgetall(self.k_workers)
        alive = await self.alive_worker_ids()
        out = []
        stale = []
        now = time.time()
        for wid, blob in raw.items():
            info = json.loads(blob)
            info["alive"] = wid in alive
            # Forget workers that have been dead for a long time.
            if not info["alive"] and now - info.get("last_heartbeat", now) > 3600:
                stale.append(wid)
                continue
            out.append(info)
        if stale:
            await self.r.hdel(self.k_workers, *stale)
        return out

    async def alive_worker_ids(self) -> set[str]:
        ids = await self.r.hkeys(self.k_workers)
        if not ids:
            return set()
        flags = await self.r.mget([self._alive_key(w) for w in ids])
        return {w for w, f in zip(ids, flags) if f}

    async def leases(self) -> dict[str, dict]:
        raw = await self.r.hgetall(self.k_leases)
        return {jid: json.loads(v) for jid, v in raw.items()}

    async def recover(self, job_id: str) -> bool:
        res = await self._recover(keys=[self.k_processing, self.k_leases, self.k_ready], args=[job_id])
        return bool(res)

    async def incr(self, counter: str, amount: int = 1) -> None:
        await self.r.hincrby(self.k_metrics, counter, amount)

    async def stats(self) -> dict:
        async with self.r.pipeline(transaction=False) as p:
            p.llen(self.k_ready)
            p.llen(self.k_processing)
            p.zcard(self.k_delayed)
            p.llen(self.k_dead)
            p.hgetall(self.k_metrics)
            ready, processing, delayed, dead, counters = await p.execute()
        return {
            "backend": self.backend,
            "ready": ready,
            "processing": processing,
            "delayed": delayed,
            "dead_letter": dead,
            "counters": {k: int(v) for k, v in counters.items()},
        }


# --------------------------------------------------------------------------- Memory

class MemoryQueue(BaseQueue):
    """Single-process queue with the same semantics as ``RedisQueue``."""

    backend = "memory"

    def __init__(self):
        self._ready: list[str] = []          # left = newest, pop from right (FIFO)
        self._processing: dict[str, dict] = {}
        self._delayed: dict[str, float] = {}
        self._dead: list[dict] = []
        self._workers: dict[str, dict] = {}
        self._alive_until: dict[str, float] = {}
        self._counters: dict[str, int] = {}
        self._lock = asyncio.Lock()

    async def enqueue(self, job_id: str) -> None:
        async with self._lock:
            self._ready.insert(0, job_id)

    async def lease(self, worker_id: str) -> Optional[str]:
        async with self._lock:
            if not self._ready:
                return None
            job_id = self._ready.pop()
            self._processing[job_id] = {"worker_id": worker_id, "ts": time.time()}
            return job_id

    async def ack(self, job_id: str) -> None:
        async with self._lock:
            self._processing.pop(job_id, None)

    async def schedule(self, job_id: str, run_at: float) -> None:
        async with self._lock:
            self._delayed[job_id] = run_at

    async def promote_due(self, now: Optional[float] = None) -> int:
        now = now or time.time()
        async with self._lock:
            due = sorted((t, j) for j, t in self._delayed.items() if t <= now)
            for _, job_id in due:
                del self._delayed[job_id]
                self._ready.insert(0, job_id)
            return len(due)

    async def dead_letter(self, job_id: str, reason: str) -> None:
        async with self._lock:
            self._dead.insert(0, {"job_id": job_id, "reason": reason[:500], "ts": time.time()})
            del self._dead[1000:]

    async def remove(self, job_id: str) -> None:
        async with self._lock:
            self._ready = [j for j in self._ready if j != job_id]
            self._delayed.pop(job_id, None)

    async def contains(self, job_id: str) -> bool:
        async with self._lock:
            return job_id in self._ready or job_id in self._processing or job_id in self._delayed

    async def heartbeat(self, worker_id: str, info: dict, ttl: float) -> None:
        self._workers[worker_id] = dict(info)
        self._alive_until[worker_id] = time.time() + ttl

    async def unregister(self, worker_id: str) -> None:
        self._workers.pop(worker_id, None)
        self._alive_until.pop(worker_id, None)

    async def workers(self) -> list[dict]:
        alive = await self.alive_worker_ids()
        return [dict(info, alive=wid in alive) for wid, info in self._workers.items()]

    async def alive_worker_ids(self) -> set[str]:
        now = time.time()
        return {w for w, until in self._alive_until.items() if until > now}

    async def leases(self) -> dict[str, dict]:
        async with self._lock:
            return {k: dict(v) for k, v in self._processing.items()}

    async def recover(self, job_id: str) -> bool:
        async with self._lock:
            if self._processing.pop(job_id, None) is None:
                return False
            self._ready.append(job_id)  # recovered jobs go to the front of the line
            return True

    async def incr(self, counter: str, amount: int = 1) -> None:
        self._counters[counter] = self._counters.get(counter, 0) + amount

    async def stats(self) -> dict:
        return {
            "backend": self.backend,
            "ready": len(self._ready),
            "processing": len(self._processing),
            "delayed": len(self._delayed),
            "dead_letter": len(self._dead),
            "counters": dict(self._counters),
        }


async def create_queue(redis_url: str, namespace: str) -> BaseQueue:
    """Build the configured queue, falling back to memory if Redis is unreachable."""
    if redis_url:
        q = RedisQueue(redis_url, namespace)
        try:
            await q.connect()
            logger.info("Task queue: Redis (%s)", namespace)
            return q
        except Exception as exc:  # pragma: no cover - depends on environment
            logger.error("Redis unavailable (%s); falling back to in-memory queue", type(exc).__name__)
    else:
        logger.warning("REDIS_URL not set; using in-memory task queue (single process only)")
    return MemoryQueue()
