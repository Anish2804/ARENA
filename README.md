# ARENA

**The Operating System for AI Workers.**  
*Orchestrate. Evaluate. Evolve.*

### Live

| | Link |
|---|---|
| **App** (Vercel) | https://arena-five-lilac.vercel.app |
| **Orchestration dashboard** | https://arena-five-lilac.vercel.app/orchestration |
| **API** (Render) | https://arena-backend-kehg.onrender.com |
| **API docs** (OpenAPI) | https://arena-backend-kehg.onrender.com/docs |
| **Worker / queue health** | https://arena-backend-kehg.onrender.com/api/orchestrator/health |

The backend runs on Render's free plan with a Render Key Value (Redis) queue and 12 embedded
workers. It sleeps when idle, so the first request after a quiet period can take 30–60 s.

![Orchestration dashboard: 12-worker pool on a Redis queue, job table with per-attempt timing, and a task's execute → evaluate → finalize dependency graph](docs/orchestration-dashboard.png)

*The live Orchestration dashboard after a 4-agent task: 12 heartbeat-monitored workers, 9 jobs
(execute → evaluate → finalize) all succeeding on the first attempt, and the task's dependency graph.*

---

## 1. Overview

ARENA is an enterprise-grade AI Workforce Orchestration & Evaluation Platform. 

In traditional enterprise services, human workforce orchestration matches tasks to specialists, monitors execution, evaluates quality against clear benchmarks, and optimizes business outcomes. ARENA elevates this abstraction into the autonomous AI era:

**What happens when the workers are specialized autonomous AI agents?**

ARENA receives a task, matches it across a roster of differentiated AI agents, executes them concurrently in isolated environments, evaluates their responses using an LLM-as-a-judge evaluator, and continuously scores and tracks performance along four vectors: **Quality**, **Accuracy**, **Cost**, and **Latency**.

---

## 2. Architecture

ARENA runs every task through a **distributed worker orchestration layer**: the API persists a
dependency graph of jobs in PostgreSQL, pushes runnable job ids onto a **Redis-backed reliable
queue**, and a pool of concurrent async workers (12 per process by default, any number of
processes) executes them with retry policies, timeouts and crash recovery.

```text
 Next.js dashboard ──REST──▶ FastAPI ──(1) persist job DAG──▶ PostgreSQL (jobs, job_attempts)
                                  │
                                  └─(2) enqueue roots──▶ Redis
                                                          ├─ queue:ready        (LIST)
                                                          ├─ queue:processing   (LIST)  + leases (HASH)
                                                          ├─ queue:delayed      (ZSET, retry backoff)
                                                          ├─ queue:dead         (dead-letter LIST)
                                                          └─ workers / heartbeats (TTL keys)
                                                                 │ atomic lease (Lua)
              ┌─────────────────────────┬──────────────────────┴─┬─────────────────────────┐
         worker process A          worker process B          worker process N   (python worker.py)
         12 async workers          12 async workers          ...
         + heartbeat / reaper / reconciler loops
              │
   per task DAG:  agent.execute(A) ─▶ agent.evaluate(A) ─┐
                  agent.execute(B) ─▶ agent.evaluate(B) ─┼─▶ task.finalize ─▶ leaderboard
                  agent.execute(C) ─▶ agent.evaluate(C) ─┘   (trigger rule: all_done)
```

### Technology Stack
- **Frontend**: Next.js 16 (App Router, Turbopack), React 19, TypeScript, Vanilla CSS design system.
- **Backend**: FastAPI 0.115+, Python 3.12, Uvicorn, Pydantic v2.
- **Database**: Remote Neon PostgreSQL serverless database with async pooling (`psycopg` / `SQLAlchemy 2.0`).
- **Inference Engine**: Groq Cloud API with `openai/gpt-oss-20b` for high-throughput ultra-low-latency execution.
- **Orchestration**: Redis 7 task queue (`redis.asyncio` + Lua), asyncio worker pool, PostgreSQL execution tracking.
- **Infrastructure**: Docker / Docker Compose (Postgres, Redis, API, horizontally scaled workers, dashboard).

---

## 3. Specialized Agent Roster & Differentiation

ARENA provides 4 distinct agent strategies, each tuned with custom system instructions and inference profiles:

| Agent | Role | Strategic Focus | Temperature | Max Tokens |
|---|---|---|---|---|
| **Research-Pro** | Deep Research Specialist | Exhaustive multi-dimensional coverage, edge-case analysis, structural breakdown, and risk identification. | `0.4` | `1500` |
| **Precision-X** | Factual Precision Analyst | Verifiable bullet points, deterministic assertions, zero speculation, zero conversational filler. | `0.1` | `800` |
| **Fast-Research** | High-Speed & Cost Optimizer | Minimal latency, maximal token efficiency, immediate high-signal conclusions in tight sections. | `0.5` | `400` |
| **General-Agent** | Balanced Strategy Analyst | Well-rounded general purpose analysis balancing clarity, practical depth, and readability. | `0.7` | `1000` |

---

## 4. Evaluation & Scoring Methodology

Completed agent responses are evaluated across 4 core dimensions:

1. **Quality (45%)**: Evaluates structure, comprehensiveness, clarity, and logical organization (0–100).
2. **Accuracy (30%)**: Evaluates factual precision, correctness, and adherence to domain principles (0–100).
3. **Cost (10%)**: Measures token expenditure converted to USD cost, normalized against benchmark:
   $$\text{Normalized Cost} = \max(0, \min(100, 100 - (\text{cost} / \$0.02 \times 100)))$$
   *Lower cost yields a higher score.*
4. **Latency (15%)**: Measures execution turnaround time in milliseconds, normalized against benchmark:
   $$\text{Normalized Latency} = \max(0, \min(100, 100 - (\text{latency\_ms} / 10000 \times 100)))$$
   *Lower latency yields a higher score.*

### Final Composite Score Formula
$$\text{Final Score} = (\text{Quality} \times 0.45) + (\text{Accuracy} \times 0.30) + (\text{Cost}_{\text{norm}} \times 0.10) + (\text{Latency}_{\text{norm}} \times 0.15)$$

The result is clamped between `0.0` and `100.0` and rounded to one decimal place.

---

## 5. Distributed Worker Orchestration

| Concern | Implementation (`backend/app/orchestrator/`) |
|---|---|
| **Task queue** | `queue.py` – reliable-queue pattern on Redis: a Lua script atomically moves a job from `ready` to `processing` and records the lease, so a job is never handed to two workers. An in-memory backend with identical semantics is used when `REDIS_URL` is unset. |
| **Dependency-aware scheduling** | `scheduler.py` – each task becomes a DAG (`execute → evaluate → finalize`), validated with Kahn's algorithm (cycle / unknown-dependency detection). Jobs are released when dependencies satisfy their trigger rule: `all_success` (skip cascades on upstream failure) or `all_done` (finalize always runs). Propagation is serialised per task with a `FOR NO KEY UPDATE` row lock so siblings finishing simultaneously can't strand a dependent. |
| **Worker pool** | `worker.py` – `WORKER_CONCURRENCY` async workers per process; claims are an atomic compare-and-set (`UPDATE … WHERE status IN ('queued','retrying')`) so duplicate deliveries execute once. Workers survive handler/DB errors and are restarted by a supervisor if they die. |
| **Retry policy** | `policy.py` – capped exponential backoff with jitter (`RETRY_BASE_DELAY`, `RETRY_MAX_DELAY`, `JOB_MAX_ATTEMPTS`). Errors are classified: rate limits, timeouts, 5xx and network errors are retried; auth/bad-request/missing-key errors go straight to the dead-letter queue. Delayed retries sit in a Redis ZSET until due. |
| **Timeouts** | Every job runs under `asyncio.wait_for` with a per-kind timeout (`AGENT_JOB_TIMEOUT`, `EVAL_JOB_TIMEOUT`); the provider call gets a slightly shorter timeout so it fails first. |
| **Failure recovery** | Workers heartbeat into Redis with a TTL. A **reaper** re-queues leases held by workers whose heartbeat expired (process crash, `kill -9`, node loss) or that no longer own the job; a **reconciler** re-enqueues anything PostgreSQL says is runnable but the queue lost, and releases stranded pending jobs. Handlers are idempotent, so re-execution is safe. |
| **Execution tracking** | `jobs` and `job_attempts` tables record status, attempt history (worker, outcome, error, duration), dependencies, results, `first_failed_at` → used to measure failure-recovery time. |

### Monitoring API

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/api/workers` | Every worker: alive/busy, current job and elapsed time, processed/failed counts, heartbeat age |
| `GET` | `/api/queue/stats` | Ready / leased / delayed / dead-letter depths and lifetime counters (retries, timeouts, recoveries) |
| `GET` | `/api/jobs?status=&kind=&task_id=&limit=&offset=` | Paginated, filterable job list |
| `GET` | `/api/jobs/{id}` | Job detail with attempt log, dependencies and dependents (failure diagnosis) |
| `POST` | `/api/jobs/{id}/retry` | Re-queue a dead/cancelled/skipped job and reopen everything downstream of it |
| `POST` | `/api/jobs/{id}/cancel` | Cancel a pending/queued/retrying job (dependents resolve by trigger rule) |
| `GET` | `/api/tasks/{id}/graph` | The task's job DAG as nodes and edges |
| `GET` | `/api/orchestrator/metrics` | Status/kind breakdown, success rate, p50/p95 job latency, throughput, recovered jobs and mean/p95 recovery time |
| `GET` | `/api/orchestrator/health`, `/health` | Queue backend + connectivity, live worker count |

The **Orchestration** page in the dashboard (`/orchestration`) visualises all of this live: worker grid per process, queue depth, retries, recovery time, a filterable job table, attempt timelines, the task DAG and retry/cancel actions.

### Verified behaviour

The test-suite (`backend/tests`, 42 tests, runs on SQLite or real Postgres via `TEST_DATABASE_URL`) covers DAG ordering, trigger rules, cycle detection, backoff bounds, error classification, both queue backends (exactly-once leasing under 12-way contention, delayed promotion, idempotent recovery, heartbeat expiry), retries, permanent failures, timeouts, crashed-worker recovery, reconciliation, manual retry/cancel through the REST API, and a load test of **1,008 job executions on 12 concurrent workers** (peak concurrency 12). It was also exercised with Docker Compose (Postgres + Redis + API + 2 worker processes): 360 tasks / 3,240 jobs submitted in bursts drained with no stuck jobs, and after `kill -9` of a worker container its 12 in-flight jobs were recovered by the surviving process within one heartbeat TTL.

---

## 6. Environment Variables & Security

Secrets and credentials are kept strictly server-side and are never committed to version control.

### Backend (`backend/.env`)
```env
# Neon PostgreSQL Connection URL
DATABASE_URL=postgresql+psycopg://<user>:<password>@<neon-host>/neondb?sslmode=require

# Groq Cloud API Key
GROQ_API_KEY=gsk_...

# Active Groq LLM Model
LLM_MODEL=openai/gpt-oss-20b

# Allowed CORS Origins (comma-separated)
CORS_ORIGINS=http://localhost:3000,http://127.0.0.1:3000

# Orchestration (optional; see backend/.env.example for every knob)
REDIS_URL=redis://localhost:6379/0
EMBEDDED_WORKERS=true
WORKER_CONCURRENCY=12
```

### Frontend (`frontend/.env.local`)
```env
# Backend API Base URL
NEXT_PUBLIC_API_URL=http://localhost:8000
```

---

## 7. Setup & Local Development

### Option A – Docker Compose (full distributed stack)

```bash
docker compose up --build                    # Postgres, Redis, API, 2 worker processes (24 workers), dashboard
docker compose up --build --scale worker=4   # scale workers horizontally
```
Dashboard: `http://localhost:3000` · API: `http://localhost:8000/docs`. Put LLM keys in `backend/.env`.

### Option B – Local processes

Docker is not required. The backend connects directly to your PostgreSQL (e.g. Neon) instance and the frontend connects via `NEXT_PUBLIC_API_URL`. Without `REDIS_URL` the worker pool runs inside the API process on an in-memory queue.

### Prerequisites
- Python 3.10 – 3.12
- Node.js 18+ and npm
- Neon PostgreSQL connection string
- Groq Cloud API key

### Backend Setup

```bash
cd backend

# Create virtual environment
python -m venv .venv

# Activate virtual environment:
# Windows (PowerShell):
.\.venv\Scripts\Activate.ps1
# Linux/macOS:
source .venv/bin/activate

# Install dependencies
pip install -r requirements.txt

# Seed or update agent profiles in Neon PostgreSQL
python -m app.database.seed

# Run the backend server
# Note: On Windows, run.py enforces SelectorEventLoop for psycopg compatibility
python run.py
```
To run workers as separate processes, start the API with `EMBEDDED_WORKERS=false` and run `python worker.py` (any number of times) with the same `REDIS_URL`. Send `SIGUSR1` to a worker to log every task's stack.

Run the tests: `pip install -r requirements-dev.txt && pytest` (add `TEST_DATABASE_URL=postgresql+psycopg://…` to run them against Postgres).

Backend API will be available at `http://localhost:8000`. Interactive OpenAPI documentation is available at `http://localhost:8000/docs`.

### Frontend Setup

```bash
cd frontend

# Install dependencies
npm install

# Start Next.js development server
npm run dev
```
Frontend application will be available at `http://localhost:3000`.

---

## 8. API Endpoints Reference

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/api/agents` | Lists all registered agents and their active profiles |
| `POST` | `/api/tasks` | Validates and creates a task, expands it into a job DAG and enqueues it |
| `GET` | `/api/tasks` | Lists all tasks ordered by creation date |
| `GET` | `/api/tasks/{task_id}` | Retrieves full task detail including agent runs, responses, latencies, costs, and judge evaluations |
| `GET` | `/api/leaderboard` | Real-time leaderboard aggregated from database evaluation records |
| `GET` | `/api/activity` | Recent activity stream of task, agent and job lifecycle events (retries, recoveries, dead letters) |

See [Monitoring API](#monitoring-api) for the orchestration endpoints.

---

## 9. Reliability & Production Safeguards

- **No Concurrency Violations**: SQLAlchemy `AsyncSession` instances are strictly isolated from concurrent asynchronous network I/O. Agents run pure async HTTP requests in parallel and persist cleanly in sequential commits.
- **Fail-Safe Orchestration**: A failure in a single agent or evaluator does not crash the orchestration. Transient failures are retried with backoff; permanent ones are dead-lettered, their downstream jobs skipped, and the task still finalizes with the remaining runs.
- **At-least-once delivery, exactly-once effect**: leases + heartbeats guarantee no job is lost when a worker dies; atomic claims and idempotent handlers guarantee re-delivered jobs don't double-apply.
- **Credential Redaction**: Unhandled exceptions, loggers, and evaluation error handlers automatically scrub API keys and database credentials before returning or logging messages.
- **Connection Health**: Database connections utilize `pool_pre_ping=True` and connection recycling to handle serverless database sleeps and idle disconnects seamlessly.
