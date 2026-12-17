"""Test configuration: SQLite database, fast retry policy, no real LLM calls."""
import os
import sys
import tempfile
from pathlib import Path

_DB_FILE = Path(tempfile.mkdtemp(prefix="arena-test-")) / "arena.db"
# Set TEST_DATABASE_URL (e.g. a throwaway Postgres) to run the suite against real row locking.
os.environ["DATABASE_URL"] = os.getenv("TEST_DATABASE_URL", f"sqlite+aiosqlite:///{_DB_FILE}")
os.environ["REDIS_URL"] = ""
os.environ["EMBEDDED_WORKERS"] = "false"
os.environ["GROQ_API_KEY"] = "test-key"
os.environ["RETRY_BASE_DELAY"] = "0.05"
os.environ["RETRY_MAX_DELAY"] = "0.2"
os.environ["AGENT_JOB_TIMEOUT"] = "1.0"
os.environ["EVAL_JOB_TIMEOUT"] = "1.0"
os.environ["JOB_MAX_ATTEMPTS"] = "3"
os.environ["WORKER_CONCURRENCY"] = "12"

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from app.database import models  # noqa: E402,F401
from app.database.connection import AsyncSessionLocal, Base, engine  # noqa: E402
from app.database.models import Agent  # noqa: E402

AGENT_IDS = ["research-pro", "precision-x", "fast-research", "general-agent"]


@pytest.fixture(autouse=True)
async def fresh_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as s:
        for aid in AGENT_IDS:
            s.add(Agent(id=aid, name=aid.title(), role="Tester", description="test agent",
                        model="test-model", provider="groq", system_prompt="You are a test agent."))
        await s.commit()
    yield
    await engine.dispose()
