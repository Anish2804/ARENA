"""Worker pool.

A ``WorkerPool`` runs ``concurrency`` async workers plus three maintenance loops:

* heartbeat  - publishes each worker's state (idle/busy, current job, counters) with a TTL
* scheduler  - promotes delayed retries whose backoff has elapsed; reaps leases held by
               workers whose heartbeat expired (crashed process) and re-queues those jobs
* reconciler - re-enqueues jobs that PostgreSQL says are queued but the queue lost
               (e.g. in-memory queue after a restart, or a crash between commit and push)

Any number of pools (processes / machines) can share one Redis queue.
"""
from __future__ import annotations

import asyncio
import datetime
import logging
import os
import socket
import time
import uuid
from typing import Optional

from sqlalchemy import func, select, update

from app.config.settings import settings
from app.database.connection import AsyncSessionLocal
from app.database.models import Job, JobAttempt
from app.orchestrator import handlers as handlers_mod
from app.orchestrator.policy import RetryPolicy, is_retryable_exception
from app.orchestrator.queue import BaseQueue
from app.orchestrator.scheduler import TERMINAL, lock_task, propagate, sweep_pending

logger = logging.getLogger("arena.worker")


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


class Worker:
    def __init__(self, pool: "WorkerPool", index: int):
        self.pool = pool
        self.id = f"{pool.pool_id}-w{index:02d}"
        self.state = "idle"
        self.current_job: Optional[str] = None
        self.current_kind: Optional[str] = None
        self.job_started: Optional[float] = None
        self.processed = 0
        self.succeeded = 0
        self.failed = 0
        self.started_at = time.time()

    def info(self) -> dict:
        return {
            "id": self.id,
            "pool_id": self.pool.pool_id,
            "host": self.pool.host,
            "pid": self.pool.pid,
            "state": self.state,
            "current_job": self.current_job,
            "current_kind": self.current_kind,
            "job_started_at": self.job_started,
            "processed": self.processed,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "started_at": self.started_at,
            "last_heartbeat": time.time(),
        }

    async def run(self) -> None:
        q = self.pool.queue
        while not self.pool.stopping.is_set():
            try:
                job_id = await q.lease(self.id)
            except Exception as exc:
                logger.error("%s: lease failed: %s", self.id, exc)
                await asyncio.sleep(1.0)
                continue
            if job_id is None:
                try:
                    await asyncio.wait_for(self.pool.stopping.wait(), timeout=self.pool.poll_interval)
                except asyncio.TimeoutError:
                    pass
                continue
            try:
                await self.process(job_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                # Never let one bad job kill the worker. Hand the job back so it is re-run.
                logger.exception("%s: unexpected error processing job %s; releasing it", self.id, job_id)
                await self._release(job_id)
                self.state, self.current_job, self.current_kind, self.job_started = "idle", None, None, None
                await asyncio.sleep(0.5)

    async def _release(self, job_id: str) -> None:
        try:
            async with AsyncSessionLocal() as session:
                await session.execute(
                    update(Job)
                    .where(Job.id == job_id, Job.status == "running", Job.worker_id == self.id)
                    .values(status="queued", queued_at=_now())
                    .execution_options(synchronize_session=False)
                )
                await session.commit()
        except Exception:
            logger.exception("%s: could not reset job %s in the database", self.id, job_id)
        try:
            if await self.pool.queue.recover(job_id):
                await self.pool.queue.incr("released_after_error")
        except Exception:
            logger.exception("%s: could not release job %s (the reconciler will pick it up)", self.id, job_id)

    async def process(self, job_id: str) -> None:
        q = self.pool.queue
        # Record ownership before touching the DB so the reaper never mistakes this lease
        # for an orphan while the claim is in flight.
        self.state, self.current_job, self.current_kind = "busy", job_id, None
        self.job_started = time.time()

        # ---- claim: atomic compare-and-set, so a job delivered twice (recovery race,
        # reconciler, manual retry) is executed by exactly one worker.
        async with AsyncSessionLocal() as session:
            started_at = _now()
            claimed = await session.execute(
                update(Job)
                .where(Job.id == job_id, Job.status.in_(("queued", "retrying")))
                .values(status="running", attempts=Job.attempts + 1, worker_id=self.id,
                        started_at=started_at, next_retry_at=None)
                .execution_options(synchronize_session=False)
            )
            if claimed.rowcount != 1:
                await session.rollback()
                await q.ack(job_id)  # finished, cancelled, or owned by another worker
                self.state, self.current_job, self.job_started = "idle", None, None
                return
            job = await session.get(Job, job_id)
            attempt = JobAttempt(
                id=str(uuid.uuid4()), job_id=job.id, attempt=job.attempts,
                worker_id=self.id, status="running", started_at=started_at,
            )
            session.add(attempt)
            await session.commit()
            attempt_id = attempt.id

        self.current_kind = job.kind
        await self.pool.publish(self)

        handler = handlers_mod.HANDLERS.get(job.kind)
        started = time.perf_counter()
        result, error, outcome, retryable = None, None, "succeeded", False
        try:
            if handler is None:
                raise handlers_mod.PermanentJobError(f"no handler registered for kind '{job.kind}'")
            result = await asyncio.wait_for(handler(job), timeout=job.timeout_seconds)
        except asyncio.TimeoutError:
            outcome, retryable = "timeout", True
            error = f"Timed out after {job.timeout_seconds:.0f}s"
        except asyncio.CancelledError:
            # Pool shutting down mid-job: leave the lease so the reaper re-queues it.
            raise
        except Exception as exc:
            outcome, retryable = "failed", is_retryable_exception(exc)
            error = f"{type(exc).__name__}: {exc}"[:4000]
        duration_ms = (time.perf_counter() - started) * 1000

        # Recording the outcome is retried on transient DB errors (deadlock victim,
        # serialization failure, dropped connection). If it keeps failing the exception
        # propagates and run() hands the job back to the queue.
        for db_try in range(1, 4):
            try:
                await self._complete(job_id, attempt_id, outcome, result, error, retryable, duration_ms)
                break
            except Exception as exc:
                if db_try == 3:
                    raise
                logger.warning("%s: recording result of %s failed (%s), retrying",
                               self.id, job_id, type(exc).__name__)
                await asyncio.sleep(0.1 * db_try)
        await q.ack(job_id)

        self.processed += 1
        if outcome == "succeeded":
            self.succeeded += 1
        else:
            self.failed += 1
        self.state, self.current_job, self.current_kind, self.job_started = "idle", None, None, None
        await self.pool.publish(self)

    async def _complete(self, job_id, attempt_id, outcome, result, error, retryable, duration_ms):
        q = self.pool.queue
        policy = self.pool.retry_policy
        to_enqueue: list[str] = []
        retry_at: Optional[float] = None
        dead_reason: Optional[str] = None
        counters: list[str] = []

        async with AsyncSessionLocal() as session:
            job = await session.get(Job, job_id)
            if job.task_id:
                # Take the per-task lock before writing anything: inserting rows that
                # reference the task (activity events) takes a FOR KEY SHARE lock on it,
                # and acquiring a stronger lock afterwards deadlocks with sibling jobs.
                await lock_task(session, job.task_id)
            attempt = await session.get(JobAttempt, attempt_id)
            now = _now()
            attempt.status = outcome
            attempt.error = error
            attempt.finished_at = now
            attempt.duration_ms = duration_ms
            job.duration_ms = duration_ms

            if job.status == "cancelled":
                pass  # cancelled while running: keep it cancelled, don't schedule more work
            elif outcome == "succeeded":
                job.status = "succeeded"
                job.result = result
                job.last_error = None
                job.finished_at = now
                counters.append("succeeded")
                if job.first_failed_at is not None:
                    counters.append("recovered_after_failure")
                to_enqueue = await propagate(session, job)
            else:
                job.last_error = error
                if job.first_failed_at is None:
                    job.first_failed_at = now
                counters.append("timeouts" if outcome == "timeout" else "failures")
                if RetryPolicy(job.max_attempts, policy.base_delay, policy.max_delay).should_retry(job.attempts, retryable):
                    delay = policy.backoff(job.attempts)
                    retry_at = time.time() + delay
                    job.status = "retrying"
                    job.next_retry_at = now + datetime.timedelta(seconds=delay)
                    counters.append("retries")
                    handlers_mod.log_activity(
                        session, "JOB_RETRY",
                        f"{job.kind} attempt {job.attempts}/{job.max_attempts} failed ({outcome}); retrying in {delay:.1f}s",
                        task_id=job.task_id, metadata={"job_id": job.id, "error": (error or "")[:200]},
                    )
                else:
                    job.status = "dead"
                    job.finished_at = now
                    dead_reason = error or outcome
                    counters.append("dead")
                    await handlers_mod.on_dead(session, job)
                    to_enqueue = await propagate(session, job)
            await session.commit()

        # Queue side-effects strictly after the DB commit (the reconciler covers a crash here).
        if retry_at is not None:
            await q.schedule(job_id, retry_at)
        if dead_reason is not None:
            await q.dead_letter(job_id, dead_reason)
        for nxt in to_enqueue:
            await q.enqueue(nxt)
        for c in counters:
            await q.incr(c)


class WorkerPool:
    def __init__(self, queue: BaseQueue, concurrency: Optional[int] = None, *,
                 retry_policy: Optional[RetryPolicy] = None, poll_interval: Optional[float] = None,
                 heartbeat_interval: Optional[float] = None, heartbeat_ttl: Optional[float] = None,
                 reaper_interval: Optional[float] = None, reconcile_interval: Optional[float] = None):
        self.queue = queue
        self.concurrency = concurrency or settings.WORKER_CONCURRENCY
        self.retry_policy = retry_policy or RetryPolicy(
            settings.JOB_MAX_ATTEMPTS, settings.RETRY_BASE_DELAY, settings.RETRY_MAX_DELAY
        )
        self.poll_interval = poll_interval or settings.WORKER_POLL_INTERVAL
        self.heartbeat_interval = heartbeat_interval or settings.WORKER_HEARTBEAT_INTERVAL
        self.heartbeat_ttl = heartbeat_ttl or settings.WORKER_HEARTBEAT_TTL
        self.reaper_interval = reaper_interval or settings.REAPER_INTERVAL
        self.reconcile_interval = reconcile_interval or settings.RECONCILE_INTERVAL
        self.host = socket.gethostname()
        self.pid = os.getpid()
        self.pool_id = f"{self.host}-{self.pid}-{uuid.uuid4().hex[:4]}"
        self.workers = [Worker(self, i) for i in range(self.concurrency)]
        self._by_task_name = {w.id: w for w in self.workers}
        self.stopping = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        self.started_at: Optional[float] = None

    async def publish(self, worker: Worker) -> None:
        try:
            await self.queue.heartbeat(worker.id, worker.info(), self.heartbeat_ttl)
        except Exception as exc:
            logger.warning("heartbeat for %s failed: %s", worker.id, exc)

    async def start(self) -> None:
        self.started_at = time.time()
        await self.reconcile()  # pick up work left over from a previous run
        for w in self.workers:
            await self.publish(w)
            self._tasks.append(asyncio.create_task(w.run(), name=w.id))
        self._tasks.append(asyncio.create_task(self._heartbeat_loop(), name="heartbeat"))
        self._tasks.append(asyncio.create_task(self._scheduler_loop(), name="scheduler"))
        self._tasks.append(asyncio.create_task(self._reconcile_loop(), name="reconciler"))
        logger.info("Worker pool %s started with %d workers on %s queue",
                    self.pool_id, self.concurrency, self.queue.backend)

    async def stop(self, grace: float = 10.0) -> None:
        self.stopping.set()
        workers = [t for t in self._tasks if t.get_name().startswith(self.pool_id)]
        if workers:
            _, pending = await asyncio.wait(workers, timeout=grace)
            for t in pending:
                t.cancel()
        for t in self._tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for w in self.workers:
            try:
                await self.queue.unregister(w.id)
            except Exception:
                pass
        logger.info("Worker pool %s stopped", self.pool_id)

    async def _heartbeat_loop(self) -> None:
        while not self.stopping.is_set():
            for i, t in enumerate(self._tasks):
                w = self._by_task_name.get(t.get_name())
                if w is not None and t.done() and not self.stopping.is_set():
                    exc = None if t.cancelled() else t.exception()
                    logger.error("Worker %s exited unexpectedly (%r); restarting it", w.id, exc)
                    w.state, w.current_job, w.current_kind = "idle", None, None
                    self._tasks[i] = asyncio.create_task(w.run(), name=w.id)
            for w in self.workers:
                await self.publish(w)
            await self._sleep(self.heartbeat_interval)

    async def _scheduler_loop(self) -> None:
        last_reap = 0.0
        while not self.stopping.is_set():
            try:
                await self.queue.promote_due()
                if time.monotonic() - last_reap >= self.reaper_interval:
                    last_reap = time.monotonic()
                    await self.reap()
            except Exception as exc:
                logger.error("scheduler loop error: %s", exc)
            await self._sleep(min(0.5, self.poll_interval * 2))

    async def _reconcile_loop(self) -> None:
        while not self.stopping.is_set():
            await self._sleep(self.reconcile_interval)
            if self.stopping.is_set():
                break
            try:
                await self.reconcile()
            except Exception as exc:
                logger.error("reconcile error: %s", exc)

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self.stopping.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def reap(self) -> int:
        """Re-queue jobs leased by workers whose heartbeat has expired."""
        leases = await self.queue.leases()
        if not leases:
            return 0
        alive = await self.queue.alive_worker_ids()
        current = {w["id"]: w.get("current_job") for w in await self.queue.workers()}
        recovered = 0
        for job_id, lease in leases.items():
            owner = lease.get("worker_id")
            if owner in alive and current.get(owner) == job_id:
                continue
            if owner in alive and time.time() - float(lease.get("ts", 0)) < self.heartbeat_ttl * 3:
                continue  # live worker may simply not have published the new job yet
            # Grace period so a lease taken a moment ago by a just-started worker is kept.
            if time.time() - float(lease.get("ts", 0)) < self.heartbeat_ttl:
                continue
            # DB first, so whoever leases the job next finds it claimable.
            async with AsyncSessionLocal() as session:
                job = await session.get(Job, job_id)
                if job is not None and job.status == "running" and job.worker_id == owner:
                    job.status = "queued"
                    job.queued_at = _now()
                    if job.first_failed_at is None:
                        job.first_failed_at = _now()
                    job.last_error = f"Lease held by {owner} went stale (worker died or lost the job); recovered"
                    open_attempts = (await session.execute(
                        select(JobAttempt).where(JobAttempt.job_id == job_id, JobAttempt.status == "running")
                    )).scalars().all()
                    for a in open_attempts:
                        a.status = "recovered"
                        a.error = job.last_error
                        a.finished_at = _now()
                    handlers_mod.log_activity(
                        session, "JOB_RECOVERED", f"{job.kind} recovered from stale lease held by {owner}",
                        task_id=job.task_id, metadata={"job_id": job.id, "worker_id": owner},
                    )
                    await session.commit()
            if not await self.queue.recover(job_id):
                continue
            recovered += 1
            await self.queue.incr("recovered_stale_leases")
            logger.warning("Recovered job %s from stale lease held by %s", job_id, owner)
        return recovered

    async def reconcile(self) -> int:
        """Make the queue agree with PostgreSQL for jobs that should be in it."""
        cutoff = _now() - datetime.timedelta(seconds=5)
        async with AsyncSessionLocal() as session:
            rows = (await session.execute(
                select(Job.id, Job.status, Job.next_retry_at, Job.queued_at)
                .where(Job.status.in_(("queued", "retrying", "running")))
            )).all()
        async with AsyncSessionLocal() as session:
            released = await sweep_pending(session)
            await session.commit()
        for job_id in released:
            await self.queue.enqueue(job_id)
        if released:
            logger.warning("Reconciler released %d stuck pending job(s)", len(released))
        leases = await self.queue.leases()
        fixed = len(released)
        suspects = []
        for job_id, status, next_retry_at, queued_at in rows:
            if job_id in leases or await self.queue.contains(job_id):
                continue
            if queued_at is not None and queued_at.replace(tzinfo=queued_at.tzinfo or datetime.timezone.utc) > cutoff:
                continue  # just queued; its enqueue may still be in flight
            suspects.append(job_id)
        if suspects:
            # Re-read: during a burst many suspects finish while we were checking the queue.
            async with AsyncSessionLocal() as session:
                current = (await session.execute(
                    select(Job.id, Job.status, Job.next_retry_at)
                    .where(Job.id.in_(suspects), Job.status.in_(("queued", "retrying", "running")))
                )).all()
            leases = await self.queue.leases()
            for job_id, status, next_retry_at in current:
                if job_id in leases or await self.queue.contains(job_id):
                    continue
                if status == "retrying" and next_retry_at is not None:
                    ts = next_retry_at.replace(tzinfo=next_retry_at.tzinfo or datetime.timezone.utc).timestamp()
                    await self.queue.schedule(job_id, ts)
                else:
                    if status == "running":
                        # Its process died and the lease was lost with it (e.g. in-memory queue).
                        async with AsyncSessionLocal() as session:
                            await session.execute(
                                update(Job).where(Job.id == job_id, Job.status == "running")
                                .values(status="queued", queued_at=_now(),
                                        first_failed_at=func.coalesce(Job.first_failed_at, _now()))
                                .execution_options(synchronize_session=False)
                            )
                            await session.commit()
                    await self.queue.enqueue(job_id)
                fixed += 1
        if fixed:
            await self.queue.incr("reconciled", fixed)
            logger.warning("Reconciler re-enqueued %d job(s)", fixed)
        return fixed
