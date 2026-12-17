"""Task submission: expand a task into a dependency-aware job DAG and enqueue its roots."""
import logging

from sqlalchemy import select

from app.database.connection import AsyncSessionLocal
from app.database.models import Agent, Task
from app.orchestrator import runtime
from app.orchestrator.handlers import log_activity
from app.orchestrator.scheduler import build_task_graph

logger = logging.getLogger("arena.task_service")


async def submit_task(task_id: str, agent_ids: list[str]) -> int:
    """Persist the job graph for ``task_id`` and push its runnable jobs onto the queue.

    Returns the number of jobs created. Job rows are committed before anything is pushed
    to the queue, so a worker never sees a job id that is not yet in the database.
    """
    async with AsyncSessionLocal() as session:
        task = await session.get(Task, task_id)
        if task is None:
            raise ValueError(f"task {task_id} not found")
        agents = (await session.execute(select(Agent).where(Agent.id.in_(agent_ids)))).scalars().all()
        # Keep the caller's agent order for deterministic graphs.
        order = {aid: i for i, aid in enumerate(agent_ids)}
        agents = sorted(agents, key=lambda a: order.get(a.id, len(order)))
        roots = await build_task_graph(session, task, agents)
        log_activity(session, "TASK_QUEUED",
                     f"Task {task.id[:8]} queued as {len(agents) * 2 + 1} jobs across {len(agents)} agents",
                     task_id=task.id)
        await session.commit()
        root_ids = [j.id for j in roots]

    queue = await runtime.get_queue()
    for job_id in root_ids:
        await queue.enqueue(job_id)
    await queue.incr("submitted", len(agents) * 2 + 1)
    return len(agents) * 2 + 1
