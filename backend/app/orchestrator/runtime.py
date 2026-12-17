"""Process-wide orchestrator state: one queue connection, optionally one worker pool."""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

from app.config.settings import settings
from app.orchestrator.queue import BaseQueue, create_queue
from app.orchestrator.worker import WorkerPool

logger = logging.getLogger("arena.runtime")

_queue: Optional[BaseQueue] = None
_pool: Optional[WorkerPool] = None
_lock = asyncio.Lock()


async def get_queue() -> BaseQueue:
    global _queue
    if _queue is None:
        async with _lock:
            if _queue is None:
                _queue = await create_queue(settings.REDIS_URL, settings.QUEUE_NAMESPACE)
    return _queue


def get_pool() -> Optional[WorkerPool]:
    return _pool


async def start(embedded_workers: Optional[bool] = None, concurrency: Optional[int] = None) -> Optional[WorkerPool]:
    global _pool
    queue = await get_queue()
    run_workers = settings.EMBEDDED_WORKERS if embedded_workers is None else embedded_workers
    if run_workers and _pool is None:
        _pool = WorkerPool(queue, concurrency)
        await _pool.start()
    return _pool


async def stop() -> None:
    global _pool, _queue
    if _pool is not None:
        await _pool.stop()
        _pool = None
    if _queue is not None:
        await _queue.close()
        _queue = None


def set_queue_for_tests(queue: Optional[BaseQueue]) -> None:
    global _queue, _pool
    _queue = queue
    _pool = None
