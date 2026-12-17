import os
from dotenv import load_dotenv

load_dotenv()

raw_db_url = os.getenv("DATABASE_URL", "postgresql+psycopg://postgres:postgres@localhost:5432/arena")
if raw_db_url.startswith("postgresql://"):
    raw_db_url = raw_db_url.replace("postgresql://", "postgresql+psycopg://", 1)

cors_origins_env = os.getenv("CORS_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000")
cors_origins_list = [o.strip() for o in cors_origins_env.split(",") if o.strip()]

raw_groq_key = os.getenv("GROQ_API_KEY", "").strip().strip('"').strip("'")
raw_gemini_key = os.getenv("GOOGLE_GEMINI_API_KEY", "").strip().strip('"').strip("'")
raw_openai_key = os.getenv("OPENAI_API_KEY", "").strip().strip('"').strip("'")
raw_anthropic_key = os.getenv("ANTHROPIC_API_KEY", "").strip().strip('"').strip("'")
raw_llm_model = os.getenv("LLM_MODEL", "openai/gpt-oss-20b").strip().strip('"').strip("'")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")

class Settings:
    DATABASE_URL: str = raw_db_url
    GROQ_API_KEY: str = raw_groq_key
    GOOGLE_GEMINI_API_KEY: str = raw_gemini_key
    OPENAI_API_KEY: str = raw_openai_key
    ANTHROPIC_API_KEY: str = raw_anthropic_key
    LLM_MODEL: str = raw_llm_model or "openai/gpt-oss-20b"
    CORS_ORIGINS: list[str] = cors_origins_list

    # --- Orchestration / worker pool ---
    # Redis URL for the distributed task queue. When empty, an in-process queue is used
    # (fine for a single instance, but workers cannot be scaled across processes).
    REDIS_URL: str = os.getenv("REDIS_URL", "").strip()
    QUEUE_NAMESPACE: str = os.getenv("QUEUE_NAMESPACE", "arena").strip() or "arena"
    # Run the worker pool inside the API process. Set false when running dedicated
    # worker processes (python worker.py) against a shared Redis.
    EMBEDDED_WORKERS: bool = _env_bool("EMBEDDED_WORKERS", True)
    WORKER_CONCURRENCY: int = max(1, _env_int("WORKER_CONCURRENCY", 12))
    WORKER_POLL_INTERVAL: float = _env_float("WORKER_POLL_INTERVAL", 0.25)
    WORKER_HEARTBEAT_INTERVAL: float = _env_float("WORKER_HEARTBEAT_INTERVAL", 3.0)
    WORKER_HEARTBEAT_TTL: float = _env_float("WORKER_HEARTBEAT_TTL", 10.0)
    REAPER_INTERVAL: float = _env_float("REAPER_INTERVAL", 2.0)
    RECONCILE_INTERVAL: float = _env_float("RECONCILE_INTERVAL", 30.0)
    # Retry policy: exponential backoff with full jitter, capped.
    JOB_MAX_ATTEMPTS: int = max(1, _env_int("JOB_MAX_ATTEMPTS", 3))
    RETRY_BASE_DELAY: float = _env_float("RETRY_BASE_DELAY", 1.0)
    RETRY_MAX_DELAY: float = _env_float("RETRY_MAX_DELAY", 30.0)
    # Per-job execution timeouts (seconds).
    AGENT_JOB_TIMEOUT: float = _env_float("AGENT_JOB_TIMEOUT", 90.0)
    EVAL_JOB_TIMEOUT: float = _env_float("EVAL_JOB_TIMEOUT", 60.0)
    FINALIZE_JOB_TIMEOUT: float = _env_float("FINALIZE_JOB_TIMEOUT", 30.0)

settings = Settings()

