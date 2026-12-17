"""Job handlers.

Every handler must be idempotent: a job can run more than once (retry after failure, or
recovery after its worker died mid-flight). Network I/O happens without holding a DB
session; results are persisted in short transactions.
"""
from __future__ import annotations

import datetime
import logging
import uuid
from typing import Awaitable, Callable

from sqlalchemy import select, update

from app.agents import executor
from app.database.connection import AsyncSessionLocal
from app.database.models import ActivityEvent, Agent, AgentRun, Evaluation, Job, Task
from app.evaluation import evaluator
from app.orchestrator.policy import JobError, PermanentJobError
from app.orchestrator.scheduler import KIND_EVALUATE, KIND_EXECUTE, KIND_FINALIZE

logger = logging.getLogger("arena.handlers")


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def log_activity(session, event_type: str, message: str, task_id: str | None = None,
                 agent_id: str | None = None, metadata: dict | None = None) -> None:
    session.add(ActivityEvent(
        id=str(uuid.uuid4()), task_id=task_id, agent_id=agent_id,
        event_type=event_type, message=message[:500], metadata_json=metadata,
    ))


class AgentRuntimePayload:
    def __init__(self, name, model, provider, system_prompt, temperature=0.7, max_tokens=1024, timeout=None):
        self.name = name
        self.model = model
        self.provider = provider
        self.system_prompt = system_prompt
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout = timeout


async def handle_execute(job: Job) -> dict:
    p = job.payload or {}
    async with AsyncSessionLocal() as session:
        run = await session.get(AgentRun, job.agent_run_id)
        task = await session.get(Task, job.task_id)
        agent = await session.get(Agent, p.get("agent_id"))
        if run is None or task is None or agent is None:
            raise PermanentJobError("agent run, task or agent no longer exists")
        run.status = "running"
        # Atomic compare-and-set: a plain read-modify-write here could overwrite a final
        # status committed concurrently by task.finalize (lost update).
        started = await session.execute(
            update(Task).where(Task.id == task.id, Task.status == "queued").values(status="running")
        )
        if started.rowcount:
            log_activity(session, "TASK_STARTED", f"Task {task.id[:8]} started", task_id=task.id)
        if job.attempts == 1:
            log_activity(session, "AGENT_DISPATCHED", f"{agent.name} dispatched for task",
                         task_id=task.id, agent_id=agent.id)
        prompt = task.prompt
        runtime = AgentRuntimePayload(
            agent.name, agent.model, agent.provider, agent.system_prompt,
            p.get("temperature", 0.7), p.get("max_tokens", 1024),
            # leave headroom under the job timeout so the provider call fails first
            timeout=max(1.0, job.timeout_seconds - 2),
        )
        await session.commit()

    result = await executor.execute_agent(runtime, prompt)

    if result.get("status") != "completed":
        message = result.get("response") or "agent execution failed"
        if result.get("retryable", True):
            raise JobError(message)
        raise PermanentJobError(message)

    async with AsyncSessionLocal() as session:
        run = await session.get(AgentRun, job.agent_run_id)
        run.status = "completed"
        run.response = result.get("response")
        run.input_tokens = result.get("input_tokens", 0)
        run.output_tokens = result.get("output_tokens", 0)
        run.total_tokens = result.get("total_tokens", 0)
        run.latency_ms = result.get("latency_ms", 0.0)
        run.estimated_cost = result.get("estimated_cost", 0.0)
        log_activity(session, "AGENT_COMPLETED",
                     f"{agent.name} completed in {run.latency_ms:.0f}ms",
                     task_id=job.task_id, agent_id=agent.id)
        await session.commit()
    return {"latency_ms": result.get("latency_ms"), "total_tokens": result.get("total_tokens")}


async def handle_evaluate(job: Job) -> dict:
    p = job.payload or {}
    async with AsyncSessionLocal() as session:
        run = await session.get(AgentRun, job.agent_run_id)
        task = await session.get(Task, job.task_id)
        if run is None or task is None:
            raise PermanentJobError("agent run or task no longer exists")
        existing = (await session.execute(
            select(Evaluation).where(Evaluation.agent_run_id == run.id)
        )).scalar_one_or_none()
        if existing is not None:  # already evaluated by a previous attempt
            return {"final_score": existing.final_score, "decision": existing.decision}
        prompt, response = task.prompt, run.response or ""
        cost, latency = run.estimated_cost or 0.0, run.latency_ms or 0.0

    verdict = await evaluator.evaluate_response(prompt, response)
    if verdict.get("error"):
        message = verdict.get("evaluator_feedback") or "evaluation failed"
        if verdict.get("retryable", True):
            raise JobError(message)
        raise PermanentJobError(message)

    final_score = evaluator.calculate_final_score(
        verdict["quality_score"], verdict["accuracy_score"], cost, latency
    )
    async with AsyncSessionLocal() as session:
        session.add(Evaluation(
            id=str(uuid.uuid4()), agent_run_id=job.agent_run_id,
            quality_score=verdict["quality_score"], accuracy_score=verdict["accuracy_score"],
            evaluator_feedback=verdict["evaluator_feedback"], decision=verdict["decision"],
            final_score=final_score,
        ))
        log_activity(session, "AGENT_EVALUATED",
                     f"{p.get('agent_name', 'Agent')} scored {final_score}/100 ({verdict['decision'].upper()})",
                     task_id=job.task_id, agent_id=p.get("agent_id"))
        await session.commit()
    return {"final_score": final_score, "decision": verdict["decision"]}


async def handle_finalize(job: Job) -> dict:
    async with AsyncSessionLocal() as session:
        task = await session.get(Task, job.task_id)
        if task is None:
            raise PermanentJobError("task no longer exists")
        runs = (await session.execute(select(AgentRun).where(AgentRun.task_id == task.id))).scalars().all()
        evaluated = 0
        for run in runs:
            ev = (await session.execute(
                select(Evaluation.id).where(Evaluation.agent_run_id == run.id)
            )).first()
            if run.status == "completed" and ev is not None:
                evaluated += 1
        status = "completed" if evaluated else "failed"
        task.status = status
        task.completed_at = _now()
        log_activity(session, f"TASK_{status.upper()}",
                     f"Task {task.id[:8]} {status} ({evaluated}/{len(runs)} agents evaluated)",
                     task_id=task.id)
        await session.commit()
    return {"task_status": status, "evaluated_runs": evaluated, "total_runs": len(runs)}


async def on_dead(session, job: Job) -> None:
    """Record the user-visible effect of a job that exhausted its retries."""
    p = job.payload or {}
    if job.kind == KIND_EXECUTE and job.agent_run_id:
        run = await session.get(AgentRun, job.agent_run_id)
        if run is not None:
            run.status = "failed"
            run.response = (job.last_error or "Execution failed")[:4000]
        log_activity(session, "AGENT_FAILED",
                     f"{p.get('agent_name', 'Agent')} failed after {job.attempts} attempt(s): {(job.last_error or '')[:100]}",
                     task_id=job.task_id, agent_id=p.get("agent_id"))
    elif job.kind == KIND_EVALUATE and job.agent_run_id:
        log_activity(session, "AGENT_EVAL_FAILED",
                     f"Evaluation of {p.get('agent_name', 'agent')} failed after {job.attempts} attempt(s)",
                     task_id=job.task_id, agent_id=p.get("agent_id"))
    elif job.kind == KIND_FINALIZE and job.task_id:
        task = await session.get(Task, job.task_id)
        if task is not None:
            task.status = "failed"
            task.completed_at = _now()


HANDLERS: dict[str, Callable[[Job], Awaitable[dict]]] = {
    KIND_EXECUTE: handle_execute,
    KIND_EVALUATE: handle_evaluate,
    KIND_FINALIZE: handle_finalize,
}
