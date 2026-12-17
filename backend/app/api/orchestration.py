"""REST APIs for execution monitoring: jobs, workers, queue and orchestrator metrics."""
from __future__ import annotations

import datetime
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config.settings import settings
from app.database.connection import get_db
from app.database.models import Job, JobAttempt, Task
from app.orchestrator import runtime
from app.orchestrator.handlers import log_activity
from app.orchestrator.scheduler import TERMINAL, lock_task, propagate, reset_downstream

router = APIRouter()

JOB_STATUSES = ("pending", "queued", "running", "retrying", "succeeded", "dead", "skipped", "cancelled")


def _iso(dt: Optional[datetime.datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.isoformat()


def _job_dict(job: Job, task_title: Optional[str] = None) -> dict:
    p = job.payload or {}
    return {
        "id": job.id,
        "task_id": job.task_id,
        "task_title": task_title,
        "agent_run_id": job.agent_run_id,
        "kind": job.kind,
        "agent_id": p.get("agent_id"),
        "agent_name": p.get("agent_name"),
        "status": job.status,
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "timeout_seconds": job.timeout_seconds,
        "depends_on": job.depends_on or [],
        "trigger_rule": job.trigger_rule,
        "worker_id": job.worker_id,
        "last_error": job.last_error,
        "result": job.result,
        "duration_ms": job.duration_ms,
        "created_at": _iso(job.created_at),
        "queued_at": _iso(job.queued_at),
        "started_at": _iso(job.started_at),
        "finished_at": _iso(job.finished_at),
        "next_retry_at": _iso(job.next_retry_at),
        "first_failed_at": _iso(job.first_failed_at),
    }


def _percentile(sorted_vals: list[float], pct: float) -> Optional[float]:
    if not sorted_vals:
        return None
    k = (len(sorted_vals) - 1) * pct
    lo, hi = int(k), min(int(k) + 1, len(sorted_vals) - 1)
    return round(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo), 1)


@router.get("/orchestrator/health")
async def orchestrator_health():
    queue = await runtime.get_queue()
    pool = runtime.get_pool()
    workers = await queue.workers()
    return {
        "queue_backend": queue.backend,
        "queue_ok": await queue.ping(),
        "embedded_pool": pool.pool_id if pool else None,
        "embedded_concurrency": pool.concurrency if pool else 0,
        "workers_alive": sum(1 for w in workers if w.get("alive")),
        "workers_registered": len(workers),
    }


@router.get("/workers")
async def list_workers():
    queue = await runtime.get_queue()
    workers = await queue.workers()
    now = time.time()
    for w in workers:
        w["heartbeat_age_s"] = round(now - w.get("last_heartbeat", now), 1)
        w["uptime_s"] = round(now - w.get("started_at", now), 0)
        if w.get("job_started_at"):
            w["job_elapsed_s"] = round(now - w["job_started_at"], 1)
    workers.sort(key=lambda w: (not w.get("alive"), w.get("id", "")))
    return {
        "total": len(workers),
        "alive": sum(1 for w in workers if w.get("alive")),
        "busy": sum(1 for w in workers if w.get("alive") and w.get("state") == "busy"),
        "workers": workers,
    }


@router.get("/queue/stats")
async def queue_stats():
    queue = await runtime.get_queue()
    return await queue.stats()


@router.get("/jobs")
async def list_jobs(
    db: AsyncSession = Depends(get_db),
    status: Optional[str] = Query(None, description="Comma-separated job statuses"),
    kind: Optional[str] = None,
    task_id: Optional[str] = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    stmt = select(Job, Task.title).outerjoin(Task, Task.id == Job.task_id)
    count_stmt = select(func.count(Job.id))
    filters = []
    if status:
        statuses = [s.strip() for s in status.split(",") if s.strip()]
        bad = [s for s in statuses if s not in JOB_STATUSES]
        if bad:
            raise HTTPException(status_code=400, detail=f"Unknown status: {', '.join(bad)}")
        filters.append(Job.status.in_(statuses))
    if kind:
        filters.append(Job.kind == kind)
    if task_id:
        filters.append(Job.task_id == task_id)
    for f in filters:
        stmt = stmt.where(f)
        count_stmt = count_stmt.where(f)
    total = (await db.execute(count_stmt)).scalar_one()
    rows = (await db.execute(stmt.order_by(Job.created_at.desc(), Job.id).limit(limit).offset(offset))).all()
    return {"total": total, "limit": limit, "offset": offset,
            "jobs": [_job_dict(job, title) for job, title in rows]}


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, db: AsyncSession = Depends(get_db)):
    job = (await db.execute(
        select(Job).options(selectinload(Job.attempt_log)).where(Job.id == job_id)
    )).scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    task = await db.get(Task, job.task_id) if job.task_id else None
    siblings = (await db.execute(select(Job).where(Job.task_id == job.task_id))).scalars().all() if job.task_id else []
    data = _job_dict(job, task.title if task else None)
    data["payload"] = job.payload
    data["attempt_log"] = [
        {"attempt": a.attempt, "worker_id": a.worker_id, "status": a.status, "error": a.error,
         "started_at": _iso(a.started_at), "finished_at": _iso(a.finished_at), "duration_ms": a.duration_ms}
        for a in job.attempt_log
    ]
    data["dependencies"] = [
        {"id": s.id, "kind": s.kind, "status": s.status, "agent_name": (s.payload or {}).get("agent_name")}
        for s in siblings if s.id in (job.depends_on or [])
    ]
    data["dependents"] = [
        {"id": s.id, "kind": s.kind, "status": s.status, "agent_name": (s.payload or {}).get("agent_name")}
        for s in siblings if job.id in (s.depends_on or [])
    ]
    return data


@router.post("/jobs/{job_id}/retry")
async def retry_job(job_id: str, db: AsyncSession = Depends(get_db)):
    """Manually re-run a dead/cancelled/skipped job and re-open everything downstream of it."""
    job = await db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.task_id:
        await lock_task(db, job.task_id)  # before any write; see scheduler.lock_task
        await db.refresh(job)
    if job.status not in ("dead", "cancelled", "skipped"):
        raise HTTPException(status_code=409, detail=f"Only dead, cancelled or skipped jobs can be retried (job is {job.status})")
    if job.status == "skipped" and job.depends_on:
        deps = (await db.execute(select(Job.status).where(Job.id.in_(job.depends_on)))).scalars().all()
        if any(s != "succeeded" for s in deps) and job.trigger_rule == "all_success":
            raise HTTPException(status_code=409, detail="Upstream dependencies have not succeeded; retry those first")
    reopened = await reset_downstream(db, job)
    job.status = "queued"
    job.queued_at = datetime.datetime.now(datetime.timezone.utc)
    job.max_attempts = (job.attempts or 0) + settings.JOB_MAX_ATTEMPTS  # fresh retry budget
    job.finished_at = None
    job.next_retry_at = None
    if job.task_id:
        task = await db.get(Task, job.task_id)
        if task is not None and task.status in ("completed", "failed"):
            task.status = "running"
            task.completed_at = None
    log_activity(db, "JOB_MANUAL_RETRY", f"{job.kind} manually re-queued ({reopened} downstream job(s) reopened)",
                 task_id=job.task_id, metadata={"job_id": job.id})
    await db.commit()
    queue = await runtime.get_queue()
    await queue.enqueue(job.id)
    await queue.incr("manual_retries")
    return {"id": job.id, "status": job.status, "reopened_downstream": reopened}


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, db: AsyncSession = Depends(get_db)):
    job = await db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.task_id:
        await lock_task(db, job.task_id)
        await db.refresh(job)
    if job.status in TERMINAL:
        raise HTTPException(status_code=409, detail=f"Job already {job.status}")
    if job.status == "running":
        raise HTTPException(status_code=409, detail="Job is running; it will finish or time out on its own")
    job.status = "cancelled"
    job.finished_at = datetime.datetime.now(datetime.timezone.utc)
    job.last_error = "Cancelled by operator"
    to_enqueue = await propagate(db, job)
    log_activity(db, "JOB_CANCELLED", f"{job.kind} cancelled by operator", task_id=job.task_id,
                 metadata={"job_id": job.id})
    await db.commit()
    queue = await runtime.get_queue()
    await queue.remove(job.id)
    for nxt in to_enqueue:
        await queue.enqueue(nxt)
    return {"id": job.id, "status": job.status}


@router.get("/tasks/{task_id}/graph")
async def task_graph(task_id: str, db: AsyncSession = Depends(get_db)):
    """The task's job DAG as nodes + edges, for visualising dependency-aware execution."""
    jobs = (await db.execute(select(Job).where(Job.task_id == task_id).order_by(Job.created_at))).scalars().all()
    if not jobs:
        raise HTTPException(status_code=404, detail="No jobs for this task")
    return {
        "task_id": task_id,
        "nodes": [_job_dict(j) for j in jobs],
        "edges": [{"from": d, "to": j.id} for j in jobs for d in (j.depends_on or [])],
    }


@router.get("/orchestrator/metrics")
async def orchestrator_metrics(db: AsyncSession = Depends(get_db), window_minutes: int = Query(60, ge=1, le=10080)):
    by_status = dict((await db.execute(select(Job.status, func.count(Job.id)).group_by(Job.status))).all())
    by_kind_rows = (await db.execute(
        select(Job.kind, Job.status, func.count(Job.id)).group_by(Job.kind, Job.status)
    )).all()
    by_kind: dict[str, dict[str, int]] = {}
    for kind, st, n in by_kind_rows:
        by_kind.setdefault(kind, {})[st] = n

    total = sum(by_status.values())
    succeeded = by_status.get("succeeded", 0)
    dead = by_status.get("dead", 0)
    finished = succeeded + dead

    attempt_stats = (await db.execute(select(
        func.count(JobAttempt.id),
        func.sum(case((JobAttempt.status.not_in(("succeeded", "running")), 1), else_=0)),
    ))).one()

    since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=window_minutes)
    recent = (await db.execute(
        select(Job.kind, Job.duration_ms, Job.first_failed_at, Job.finished_at, Job.status, Job.attempts)
        .where(Job.finished_at.is_not(None), Job.finished_at >= since)
    )).all()
    durations = sorted(d for _, d, _, _, st, _ in recent if d is not None and st == "succeeded")
    recoveries = []
    for _, _, first_failed, finished_at, st, _ in recent:
        if st == "succeeded" and first_failed is not None and finished_at is not None:
            ff = first_failed if first_failed.tzinfo else first_failed.replace(tzinfo=datetime.timezone.utc)
            fa = finished_at if finished_at.tzinfo else finished_at.replace(tzinfo=datetime.timezone.utc)
            recoveries.append(max(0.0, (fa - ff).total_seconds() * 1000))
    recoveries.sort()
    retried_ok = sum(1 for *_, st, att in recent if st == "succeeded" and (att or 0) > 1)

    queue = await runtime.get_queue()
    qstats = await queue.stats()
    workers = await queue.workers()
    return {
        "jobs_total": total,
        "by_status": {s: by_status.get(s, 0) for s in JOB_STATUSES},
        "by_kind": by_kind,
        "success_rate": round(succeeded / finished * 100, 2) if finished else None,
        "attempts_total": int(attempt_stats[0] or 0),
        "failed_attempts_total": int(attempt_stats[1] or 0),
        "window_minutes": window_minutes,
        "window": {
            "finished": len(recent),
            "throughput_per_min": round(len(recent) / window_minutes, 2),
            "duration_ms_avg": round(sum(durations) / len(durations), 1) if durations else None,
            "duration_ms_p50": _percentile(durations, 0.50),
            "duration_ms_p95": _percentile(durations, 0.95),
            "recovered_jobs": len(recoveries),
            "succeeded_after_retry": retried_ok,
            "recovery_ms_avg": round(sum(recoveries) / len(recoveries), 1) if recoveries else None,
            "recovery_ms_p95": _percentile(recoveries, 0.95),
        },
        "queue": qstats,
        "workers": {
            "alive": sum(1 for w in workers if w.get("alive")),
            "busy": sum(1 for w in workers if w.get("alive") and w.get("state") == "busy"),
        },
    }
