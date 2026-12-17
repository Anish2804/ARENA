"""Dependency-aware scheduling.

A task is expanded into a DAG of jobs:

    agent.execute (A) --> agent.evaluate (A) --\\
    agent.execute (B) --> agent.evaluate (B) ---+--> task.finalize
    agent.execute (C) --> agent.evaluate (C) --/

A job becomes runnable only when its dependencies reach a terminal state that satisfies
its trigger rule:

* ``all_success`` - every dependency succeeded. If any dependency ends in
  dead/skipped/cancelled the job is *skipped*, and the skip cascades downstream.
* ``all_done``    - every dependency is terminal, whatever the outcome (used by
  ``task.finalize`` so a task always resolves even when some agents fail).
"""
from __future__ import annotations

import datetime
import uuid
from collections import defaultdict, deque
from typing import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import settings
from app.database.models import Agent, AgentRun, Job, Task

TERMINAL = {"succeeded", "dead", "skipped", "cancelled"}
FAILED_TERMINAL = {"dead", "skipped", "cancelled"}

KIND_EXECUTE = "agent.execute"
KIND_EVALUATE = "agent.evaluate"
KIND_FINALIZE = "task.finalize"

# Agent-specific inference profiles for sharp differentiation
AGENT_PROFILES = {
    "research-pro": {"temperature": 0.4, "max_tokens": 1500},
    "precision-x": {"temperature": 0.1, "max_tokens": 800},
    "fast-research": {"temperature": 0.5, "max_tokens": 400},
    "general-agent": {"temperature": 0.7, "max_tokens": 1000},
}


class CycleError(ValueError):
    pass


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def topological_order(nodes: dict[str, Iterable[str]]) -> list[str]:
    """Kahn's algorithm. ``nodes`` maps node id -> ids it depends on.

    Raises ``CycleError`` if the graph has a cycle or references an unknown node.
    """
    deps = {n: set(d) for n, d in nodes.items()}
    for n, d in deps.items():
        unknown = d - deps.keys()
        if unknown:
            raise CycleError(f"{n} depends on unknown job(s): {sorted(unknown)}")
    dependents: dict[str, set[str]] = defaultdict(set)
    indegree = {n: len(d) for n, d in deps.items()}
    for n, d in deps.items():
        for parent in d:
            dependents[parent].add(n)
    ready = deque(sorted(n for n, k in indegree.items() if k == 0))
    order: list[str] = []
    while ready:
        n = ready.popleft()
        order.append(n)
        for child in sorted(dependents[n]):
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
    if len(order) != len(deps):
        cyclic = sorted(n for n, k in indegree.items() if k > 0)
        raise CycleError(f"dependency cycle detected among: {cyclic}")
    return order


def resolve_state(trigger_rule: str, dep_statuses: list[str]) -> str | None:
    """Decide what a pending job should become given its dependencies' statuses.

    Returns "queued", "skipped", or None (still waiting).
    """
    if not dep_statuses:
        return "queued"
    if trigger_rule == "all_success" and any(s in FAILED_TERMINAL for s in dep_statuses):
        return "skipped"
    if not all(s in TERMINAL for s in dep_statuses):
        return None
    if trigger_rule == "all_done":
        return "queued"
    return "queued" if all(s == "succeeded" for s in dep_statuses) else "skipped"


def _new_job(task_id: str, kind: str, *, depends_on: list[str], trigger_rule: str = "all_success",
             timeout: float, agent_run_id: str | None = None, payload: dict | None = None) -> Job:
    return Job(
        id=str(uuid.uuid4()),
        task_id=task_id,
        agent_run_id=agent_run_id,
        kind=kind,
        status="pending",
        payload=payload or {},
        depends_on=depends_on,
        trigger_rule=trigger_rule,
        attempts=0,
        max_attempts=settings.JOB_MAX_ATTEMPTS,
        timeout_seconds=timeout,
    )


async def build_task_graph(session: AsyncSession, task: Task, agents: list[Agent]) -> list[Job]:
    """Create agent runs and the job DAG for a task. Returns the root jobs (to enqueue)."""
    jobs: list[Job] = []
    eval_ids: list[str] = []
    for agent in agents:
        run = AgentRun(
            id=str(uuid.uuid4()), task_id=task.id, agent_id=agent.id, status="queued",
            provider=agent.provider, model=agent.model,
        )
        session.add(run)
        profile = AGENT_PROFILES.get(agent.id, {"temperature": 0.7, "max_tokens": 1024})
        execute = _new_job(
            task.id, KIND_EXECUTE, depends_on=[], timeout=settings.AGENT_JOB_TIMEOUT,
            agent_run_id=run.id,
            payload={"agent_id": agent.id, "agent_name": agent.name, **profile},
        )
        evaluate = _new_job(
            task.id, KIND_EVALUATE, depends_on=[execute.id], timeout=settings.EVAL_JOB_TIMEOUT,
            agent_run_id=run.id, payload={"agent_id": agent.id, "agent_name": agent.name},
        )
        jobs += [execute, evaluate]
        eval_ids.append(evaluate.id)
    finalize = _new_job(
        task.id, KIND_FINALIZE, depends_on=eval_ids, trigger_rule="all_done",
        timeout=settings.FINALIZE_JOB_TIMEOUT,
    )
    jobs.append(finalize)

    topological_order({j.id: j.depends_on for j in jobs})  # validates before persisting

    now = _now()
    roots = []
    for j in jobs:
        if not j.depends_on:
            j.status = "queued"
            j.queued_at = now
            roots.append(j)
        session.add(j)
    return roots


async def lock_task(session: AsyncSession, task_id: str) -> None:
    """Row-lock a task for the rest of the transaction (serialises DAG updates per task).

    FOR NO KEY UPDATE (not FOR UPDATE) so it does not conflict with the FOR KEY SHARE locks
    that foreign-key checks take when rows referencing the task are inserted. Callers should
    take it before their first write. No-op on SQLite, which serialises writers anyway.
    """
    await session.execute(select(Task.id).where(Task.id == task_id).with_for_update(key_share=True))


async def propagate(session: AsyncSession, job: Job) -> list[str]:
    """After ``job`` reaches a terminal state, advance its dependents.

    Updates job rows in ``session`` (caller commits) and returns ids of jobs that became
    runnable and must be pushed onto the queue *after* the commit.
    """
    if not job.task_id:
        return []
    # Serialise propagation per task. Without this, sibling jobs finishing at the same
    # moment in different workers each see the others as still running (uncommitted) and
    # nobody releases the shared dependent (e.g. task.finalize). Holding the task row lock
    # means the last transaction to get here reads every sibling's committed state.
    # (FOR UPDATE is a no-op on SQLite, which serialises writers anyway.)
    await lock_task(session, job.task_id)
    result = await session.execute(
        select(Job).where(Job.task_id == job.task_id).execution_options(populate_existing=True)
    )
    by_id = {j.id: j for j in result.scalars().all()}
    by_id[job.id] = job

    to_enqueue: list[str] = []
    frontier = deque([job.id])
    now = _now()
    while frontier:
        done_id = frontier.popleft()
        for cand in by_id.values():
            if cand.status != "pending" or done_id not in (cand.depends_on or []):
                continue
            new_state = resolve_state(
                cand.trigger_rule, [by_id[d].status if d in by_id else "dead" for d in cand.depends_on]
            )
            if new_state == "queued":
                cand.status = "queued"
                cand.queued_at = now
                to_enqueue.append(cand.id)
            elif new_state == "skipped":
                cand.status = "skipped"
                cand.finished_at = now
                cand.last_error = "Skipped: an upstream dependency did not succeed"
                frontier.append(cand.id)  # cascade
    return to_enqueue


async def reset_downstream(session: AsyncSession, job: Job) -> int:
    """Put every transitive dependent of ``job`` back to pending (used by manual retry)."""
    result = await session.execute(select(Job).where(Job.task_id == job.task_id))
    all_jobs = result.scalars().all()
    children: dict[str, list[Job]] = defaultdict(list)
    for j in all_jobs:
        for d in j.depends_on or []:
            children[d].append(j)
    count = 0
    frontier = deque([job.id])
    seen = set()
    while frontier:
        for child in children[frontier.popleft()]:
            if child.id in seen:
                continue
            seen.add(child.id)
            if child.status in ("running", "queued"):
                continue
            child.status = "pending"
            child.finished_at = None
            child.last_error = None
            child.next_retry_at = None
            count += 1
            frontier.append(child.id)
    return count


async def sweep_pending(session: AsyncSession) -> list[str]:
    """Safety net: resolve pending jobs whose dependencies are already terminal.

    Normally ``propagate`` does this the moment a dependency finishes; the sweep repairs
    anything left behind by a crash between a job finishing and its propagation.
    Returns ids of jobs that became runnable (enqueue after commit).
    """
    task_ids = (await session.execute(
        select(Job.task_id).where(Job.status == "pending").distinct()
    )).scalars().all()
    to_enqueue: list[str] = []
    now = _now()
    for task_id in task_ids:
        if task_id is None:
            continue
        await lock_task(session, task_id)
        jobs = (await session.execute(
            select(Job).where(Job.task_id == task_id).execution_options(populate_existing=True)
        )).scalars().all()
        by_id = {j.id: j for j in jobs}
        changed = True
        while changed:  # iterate to a fixed point so skips cascade
            changed = False
            for cand in jobs:
                if cand.status != "pending":
                    continue
                new_state = resolve_state(
                    cand.trigger_rule, [by_id[d].status if d in by_id else "dead" for d in cand.depends_on or []]
                )
                if new_state == "queued":
                    cand.status, cand.queued_at = "queued", now
                    to_enqueue.append(cand.id)
                    changed = True
                elif new_state == "skipped":
                    cand.status, cand.finished_at = "skipped", now
                    cand.last_error = "Skipped: an upstream dependency did not succeed"
                    changed = True
    return to_enqueue
