"""Standalone worker process.

Run one or more of these next to the API (with EMBEDDED_WORKERS=false on the API) to
scale execution horizontally. All processes coordinate through the shared Redis queue:

    REDIS_URL=redis://localhost:6379/0 WORKER_CONCURRENCY=12 python worker.py
"""
import asyncio
import logging
import signal
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from app.config.settings import settings
from app.database import models  # noqa: F401
from app.database.connection import Base, engine
from app.orchestrator import runtime

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("arena.worker_main")


def dump_tasks() -> None:
    """Log the stack of every asyncio task (send SIGUSR1 to a stuck worker to diagnose it)."""
    import io
    for task in asyncio.all_tasks():
        buf = io.StringIO()
        task.print_stack(file=buf)
        logger.warning("Task %s:\n%s", task.get_name(), buf.getvalue())


async def main() -> None:
    if not settings.REDIS_URL:
        logger.warning("REDIS_URL is not set: this worker cannot share work with the API process")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await runtime.start(embedded_workers=True)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass
    if hasattr(signal, "SIGUSR1"):
        loop.add_signal_handler(signal.SIGUSR1, dump_tasks)
    try:
        await stop.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    logger.info("Shutting down worker pool (finishing in-flight jobs)...")
    await runtime.stop()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
