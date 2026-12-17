"""End-to-end orchestration tests with a real worker pool and fake LLM providers."""
import asyncio
import time
import uuid

import httpx
import pytest
from sqlalchemy import select

from app.agents import executor
from app.database.connection import AsyncSessionLocal
from app.database.models import AgentRun, Evaluation, Job, JobAttempt, Task
from app.evaluation import evaluator
from app.orchestrator import runtime
from app.orchestrator.policy import RetryPolicy
from app.orchestrator.queue import MemoryQueue
from app.orchestrator.worker import WorkerPool
from app.services.task_service import submit_task

from tests.conftest import AGENT_IDS


def ok_result(latency=50.0):
    return {"status": "completed", "response": "answer", "input_tokens": 10, "output_tokens": 20,
            "total_tokens": 30, "latency_ms": latency, "estimated_cost": 0.0001}


def fail_result(msg="RateLimitError: slow down", retryable=True):
    return {"status": "failed", "response": f"Execution failed: {msg}", "input_tokens": 0, "output_tokens": 0,
            "total_tokens": 0, "latency_ms": 1.0, "estimated_cost": 0.0, "retryable": retryable}


async def good_eval(prompt, response):
    return {"quality_score": 80.0, "accuracy_score": 90.0, "evaluator_feedback": "good", "decision": "accepted"}


class FakeProviders:
    """Per-agent scripted behaviour; tracks concurrency."""

    def __init__(self, behaviours=None, delay=0.0):
        self.behaviours = behaviours or {}
        self.calls: dict[str, int] = {}
        self.delay = delay
        self.in_flight = 0
        self.max_in_flight = 0

    async def execute(self, agent, prompt):
        name = agent.name.lower()
        self.calls[name] = self.calls.get(name, 0) + 1
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            b = self.behaviours.get(name)
            return await b(self.calls[name]) if b else ok_result()
        finally:
            self.in_flight -= 1


@pytest.fixture
def providers(monkeypatch):
    fp = FakeProviders()
    monkeypatch.setattr(executor, "execute_agent", fp.execute)
    monkeypatch.setattr(evaluator, "evaluate_response", good_eval)
    return fp


@pytest.fixture
async def pool():
    queue = MemoryQueue()
    runtime.set_queue_for_tests(queue)
    p = WorkerPool(queue, 12, retry_policy=RetryPolicy(3, 0.05, 0.2), poll_interval=0.02,
                   heartbeat_interval=0.2, heartbeat_ttl=1.0, reaper_interval=0.2, reconcile_interval=1.0)
    await p.start()
    yield p
    await p.stop(grace=2)
    runtime.set_queue_for_tests(None)


async def make_task(agent_ids=AGENT_IDS, title="t"):
    tid = str(uuid.uuid4())
    async with AsyncSessionLocal() as s:
        s.add(Task(id=tid, title=title, prompt="What is 2+2?", status="queued"))
        await s.commit()
    await submit_task(tid, list(agent_ids))
    return tid


async def wait_for_tasks(task_ids, timeout=20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        async with AsyncSessionLocal() as s:
            rows = (await s.execute(select(Task.status).where(Task.id.in_(task_ids)))).scalars().all()
            open_jobs = (await s.execute(select(Job.id).where(
                Job.task_id.in_(task_ids), Job.status.in_(("queued", "running", "retrying"))
            ).limit(1))).first()
        if rows and all(r in ("completed", "failed") for r in rows) and open_jobs is None:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("tasks did not finish in time")


async def jobs_for(task_id):
    async with AsyncSessionLocal() as s:
        return (await s.execute(select(Job).where(Job.task_id == task_id))).scalars().all()


async def test_dag_executes_in_dependency_order(providers, pool):
    tid = await make_task()
    await wait_for_tasks([tid])
    jobs = await jobs_for(tid)
    assert len(jobs) == 9
    assert all(j.status == "succeeded" for j in jobs)
    by_id = {j.id: j for j in jobs}
    for j in jobs:
        for d in j.depends_on:
            assert by_id[d].finished_at <= j.started_at, f"{j.kind} started before its dependency finished"
    async with AsyncSessionLocal() as s:
        task = await s.get(Task, tid)
        evals = (await s.execute(select(Evaluation))).scalars().all()
    assert task.status == "completed" and len(evals) == 4


async def test_transient_failures_are_retried_with_backoff(providers, pool):
    async def flaky(n):
        return fail_result() if n <= 2 else ok_result()
    providers.behaviours["research-pro"] = flaky

    tid = await make_task()
    await wait_for_tasks([tid])
    jobs = await jobs_for(tid)
    ex = next(j for j in jobs if j.kind == "agent.execute" and j.payload["agent_id"] == "research-pro")
    assert ex.status == "succeeded" and ex.attempts == 3 and ex.first_failed_at is not None
    async with AsyncSessionLocal() as s:
        attempts = (await s.execute(select(JobAttempt).where(JobAttempt.job_id == ex.id)
                                    .order_by(JobAttempt.attempt))).scalars().all()
    assert [a.status for a in attempts] == ["failed", "failed", "succeeded"]
    # backoff: each attempt starts after the previous one finished plus a delay
    assert attempts[1].started_at > attempts[0].finished_at
    stats = await pool.queue.stats()
    assert stats["counters"]["retries"] == 2 and stats["counters"]["recovered_after_failure"] == 1


async def test_permanent_failure_skips_downstream_but_task_finalizes(providers, pool):
    async def broken(n):
        return fail_result("AuthenticationError: bad key", retryable=False)
    providers.behaviours["precision-x"] = broken

    tid = await make_task()
    await wait_for_tasks([tid])
    jobs = await jobs_for(tid)
    ex = next(j for j in jobs if j.kind == "agent.execute" and j.payload["agent_id"] == "precision-x")
    ev = next(j for j in jobs if j.kind == "agent.evaluate" and j.payload["agent_id"] == "precision-x")
    fin = next(j for j in jobs if j.kind == "task.finalize")
    assert ex.status == "dead" and ex.attempts == 1  # no pointless retries
    assert ev.status == "skipped"
    assert fin.status == "succeeded" and fin.result["evaluated_runs"] == 3
    async with AsyncSessionLocal() as s:
        run = await s.get(AgentRun, ex.agent_run_id)
        task = await s.get(Task, tid)
    assert run.status == "failed" and "AuthenticationError" in run.response
    assert task.status == "completed"
    assert (await pool.queue.stats())["dead_letter"] == 1


async def test_all_agents_failing_marks_task_failed(providers, pool):
    async def broken(n):
        return fail_result(retryable=False)
    for a in AGENT_IDS:
        providers.behaviours[a] = broken
    tid = await make_task()
    await wait_for_tasks([tid])
    async with AsyncSessionLocal() as s:
        assert (await s.get(Task, tid)).status == "failed"


async def test_timeouts_are_enforced_and_retried(providers, pool):
    async def hang(n):
        await asyncio.sleep(10)
    providers.behaviours["fast-research"] = hang
    tid = await make_task(["fast-research", "general-agent"])
    await wait_for_tasks([tid], timeout=30)
    jobs = await jobs_for(tid)
    ex = next(j for j in jobs if j.kind == "agent.execute" and j.payload["agent_id"] == "fast-research")
    assert ex.status == "dead" and ex.attempts == 3
    assert "Timed out" in ex.last_error
    assert (await pool.queue.stats())["counters"]["timeouts"] == 3


async def test_jobs_leased_by_a_crashed_worker_are_recovered(providers, pool):
    # Pause the real workers' view of the queue by stealing the root jobs with a ghost
    # worker that never heartbeats (simulates a process that died mid-job).
    q = pool.queue
    tid = str(uuid.uuid4())
    async with AsyncSessionLocal() as s:
        s.add(Task(id=tid, title="crash", prompt="p", status="queued"))
        await s.commit()
    original_enqueue = q.enqueue
    stolen = []

    async def steal(job_id):
        await original_enqueue(job_id)
        async with q._lock:
            q._ready.remove(job_id)
            q._processing[job_id] = {"worker_id": "ghost-worker", "ts": time.time()}
        stolen.append(job_id)

    q.enqueue = steal
    await submit_task(tid, ["research-pro"])
    q.enqueue = original_enqueue
    async with AsyncSessionLocal() as s:  # the ghost had claimed it in the DB too
        job = await s.get(Job, stolen[0])
        job.status = "running"
        job.worker_id = "ghost-worker"
        job.attempts = 1
        await s.commit()

    await wait_for_tasks([tid])
    jobs = await jobs_for(tid)
    assert all(j.status == "succeeded" for j in jobs)
    recovered = next(j for j in jobs if j.id == stolen[0])
    assert recovered.first_failed_at is not None
    assert (await q.stats())["counters"]["recovered_stale_leases"] == 1


async def test_reconciler_requeues_jobs_lost_by_the_queue(providers, pool):
    q = pool.queue
    original_enqueue = q.enqueue

    async def drop(job_id):  # simulate a crash between DB commit and queue push
        pass

    q.enqueue = drop
    tid = await make_task(["general-agent"])
    q.enqueue = original_enqueue
    async with AsyncSessionLocal() as s:
        for j in (await s.execute(select(Job).where(Job.task_id == tid))).scalars():
            if j.queued_at is not None:
                j.queued_at = j.queued_at.replace(year=2000)
        await s.commit()
    assert await pool.reconcile() == 1
    await wait_for_tasks([tid])


async def test_twelve_workers_process_a_thousand_plus_jobs_concurrently(providers, pool, monkeypatch):
    from app.config.settings import settings
    # The suite uses 1s job timeouts to keep timeout tests fast; under SQLite write
    # contention a handler's own DB writes can exceed that, so use a realistic one here.
    monkeypatch.setattr(settings, "AGENT_JOB_TIMEOUT", 30.0)
    monkeypatch.setattr(settings, "EVAL_JOB_TIMEOUT", 30.0)
    providers.delay = 0.3  # simulated LLM latency; keeps the test about the pool, not SQLite locks
    n_tasks = 112  # 112 tasks x 9 jobs = 1008 job executions
    started = time.perf_counter()
    tids = [await make_task(title=f"load-{i}") for i in range(n_tasks)]
    await wait_for_tasks(tids, timeout=180)
    elapsed = time.perf_counter() - started
    async with AsyncSessionLocal() as s:
        rows = (await s.execute(select(Job.status))).scalars().all()
    assert len(rows) == n_tasks * 9 >= 1000
    if set(rows) != {"succeeded"}:
        async with AsyncSessionLocal() as s:
            bad = (await s.execute(select(Job.kind, Job.last_error).where(Job.status != "succeeded").limit(5))).all()
        raise AssertionError(f"not all jobs succeeded: {bad}")
    assert providers.max_in_flight >= 10, providers.max_in_flight
    print(f"\n{len(rows)} jobs in {elapsed:.1f}s, peak concurrency {providers.max_in_flight}")


async def test_rest_api_monitoring_and_manual_retry(providers, pool):
    calls = {"n": 0}

    async def fail_then_ok(n):
        calls["n"] += 1
        return fail_result(retryable=False) if calls["n"] == 1 else ok_result()
    providers.behaviours["research-pro"] = fail_then_ok

    from app.main import app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.post("/api/tasks", json={"title": "API", "prompt": "hi", "agent_ids": ["research-pro", "precision-x"]})
        assert r.status_code == 200, r.text
        tid = r.json()["id"]
        await wait_for_tasks([tid])

        r = await client.get(f"/api/jobs?task_id={tid}&status=dead")
        assert r.status_code == 200 and r.json()["total"] == 1
        dead = r.json()["jobs"][0]
        assert dead["kind"] == "agent.execute" and dead["agent_id"] == "research-pro"

        detail = (await client.get(f"/api/jobs/{dead['id']}")).json()
        assert detail["attempt_log"][0]["status"] == "failed"
        assert detail["dependents"][0]["status"] == "skipped"

        graph = (await client.get(f"/api/tasks/{tid}/graph")).json()
        assert len(graph["nodes"]) == 5 and len(graph["edges"]) == 4

        # manual retry re-opens the skipped evaluation and re-runs finalize
        r = await client.post(f"/api/jobs/{dead['id']}/retry")
        assert r.status_code == 200 and r.json()["reopened_downstream"] == 2
        await asyncio.sleep(0.2)
        await wait_for_tasks([tid])
        jobs = (await client.get(f"/api/jobs?task_id={tid}")).json()["jobs"]
        assert {j["status"] for j in jobs} == {"succeeded"}
        assert (await client.post(f"/api/jobs/{dead['id']}/retry")).status_code == 409

        workers = (await client.get("/api/workers")).json()
        assert workers["alive"] == 12

        m = (await client.get("/api/orchestrator/metrics")).json()
        assert m["by_status"]["succeeded"] == 5
        assert m["window"]["recovered_jobs"] == 1 and m["window"]["recovery_ms_avg"] is not None
        assert m["failed_attempts_total"] == 1

        assert (await client.get("/api/queue/stats")).json()["backend"] == "memory"
        assert (await client.get("/api/orchestrator/health")).json()["queue_ok"] is True
        assert (await client.get("/api/jobs?status=bogus")).status_code == 400


async def test_cancel_pending_job_cascades(providers, pool):
    gate = asyncio.Event()

    async def blocked(n):
        await gate.wait()
        return ok_result()
    providers.behaviours["general-agent"] = blocked
    tid = await make_task(["general-agent"])
    jobs = await jobs_for(tid)
    ev = next(j for j in jobs if j.kind == "agent.evaluate")
    from app.main import app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post(f"/api/jobs/{ev.id}/cancel")
        assert r.status_code == 200
    gate.set()
    await wait_for_tasks([tid])
    statuses = {j.kind: j.status for j in await jobs_for(tid)}
    assert statuses == {"agent.execute": "succeeded", "agent.evaluate": "cancelled", "task.finalize": "succeeded"}
    async with AsyncSessionLocal() as s:
        # finalize (all_done) ran as soon as the evaluation was cancelled; the late
        # execute must not resurrect the task to "running".
        assert (await s.get(Task, tid)).status == "failed"
