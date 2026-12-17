import datetime
from sqlalchemy import Column, String, Float, Integer, DateTime, ForeignKey, Text, JSON
from sqlalchemy.orm import relationship
from app.database.connection import Base
from sqlalchemy.sql import func

class Agent(Base):
    __tablename__ = "agents"

    id = Column(String, primary_key=True, index=True)
    name = Column(String, nullable=False)
    role = Column(String, nullable=False)
    description = Column(String, nullable=False)
    model = Column(String, nullable=False)
    provider = Column(String, nullable=False, server_default="groq")
    system_prompt = Column(Text, nullable=False)
    status = Column(String, default="active")
    created_at = Column(DateTime(timezone=True), server_default=func.now())

class Task(Base):
    __tablename__ = "tasks"

    id = Column(String, primary_key=True, index=True)
    title = Column(String, nullable=False)
    prompt = Column(Text, nullable=False)
    status = Column(String, default="queued") # queued, dispatching, running, completed
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)

    runs = relationship("AgentRun", back_populates="task")

class AgentRun(Base):
    __tablename__ = "agent_runs"

    id = Column(String, primary_key=True, index=True)
    task_id = Column(String, ForeignKey("tasks.id"), nullable=False)
    agent_id = Column(String, ForeignKey("agents.id"), nullable=False)
    prompt_version = Column(String, nullable=True)
    provider = Column(String, nullable=True)
    model = Column(String, nullable=True)
    response = Column(Text, nullable=True)
    input_tokens = Column(Integer, nullable=True)
    output_tokens = Column(Integer, nullable=True)
    total_tokens = Column(Integer, nullable=True)
    latency_ms = Column(Float, nullable=True)
    estimated_cost = Column(Float, nullable=True)
    status = Column(String, default="running") # running, completed, failed
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    
    task = relationship("Task", back_populates="runs")
    agent = relationship("Agent")
    evaluation = relationship("Evaluation", back_populates="agent_run", uselist=False)

class Evaluation(Base):
    __tablename__ = "evaluations"

    id = Column(String, primary_key=True, index=True)
    agent_run_id = Column(String, ForeignKey("agent_runs.id"), nullable=False)
    quality_score = Column(Float, nullable=False)
    accuracy_score = Column(Float, nullable=False)
    evaluator_feedback = Column(Text, nullable=True)
    decision = Column(String, nullable=True)
    final_score = Column(Float, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    agent_run = relationship("AgentRun", back_populates="evaluation")

class ActivityEvent(Base):
    __tablename__ = "activity_events"

    id = Column(String, primary_key=True, index=True)
    task_id = Column(String, ForeignKey("tasks.id"), nullable=True)
    agent_id = Column(String, ForeignKey("agents.id"), nullable=True)
    event_type = Column(String, nullable=False)
    message = Column(String, nullable=False)
    metadata_json = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class Job(Base):
    """A unit of work in the orchestration DAG, persisted for execution tracking.

    Redis (or the in-process queue) only transports job ids; PostgreSQL is the
    source of truth for state, attempts, results and dependencies.
    """
    __tablename__ = "jobs"

    id = Column(String, primary_key=True, index=True)
    task_id = Column(String, ForeignKey("tasks.id"), nullable=True, index=True)
    agent_run_id = Column(String, ForeignKey("agent_runs.id"), nullable=True)
    kind = Column(String, nullable=False)  # agent.execute | agent.evaluate | task.finalize
    # pending -> queued -> running -> succeeded
    #                      running -> retrying -> queued ...
    #                      running -> dead (retries exhausted / permanent error)
    # pending -> skipped (upstream failed)   pending|queued|retrying -> cancelled
    status = Column(String, nullable=False, default="pending", index=True)
    payload = Column(JSON, nullable=True)
    result = Column(JSON, nullable=True)
    depends_on = Column(JSON, nullable=False, default=list)
    trigger_rule = Column(String, nullable=False, default="all_success")  # all_success | all_done
    attempts = Column(Integer, nullable=False, default=0)
    max_attempts = Column(Integer, nullable=False, default=3)
    timeout_seconds = Column(Float, nullable=False, default=60.0)
    worker_id = Column(String, nullable=True)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    queued_at = Column(DateTime(timezone=True), nullable=True)
    started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)
    next_retry_at = Column(DateTime(timezone=True), nullable=True)
    first_failed_at = Column(DateTime(timezone=True), nullable=True)
    duration_ms = Column(Float, nullable=True)

    attempt_log = relationship("JobAttempt", back_populates="job", order_by="JobAttempt.attempt")


class JobAttempt(Base):
    """One execution attempt of a job by a worker (for failure diagnosis)."""
    __tablename__ = "job_attempts"

    id = Column(String, primary_key=True, index=True)
    job_id = Column(String, ForeignKey("jobs.id"), nullable=False, index=True)
    attempt = Column(Integer, nullable=False)
    worker_id = Column(String, nullable=True)
    status = Column(String, nullable=False, default="running")  # running | succeeded | failed | timeout | recovered
    error = Column(Text, nullable=True)
    started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)
    duration_ms = Column(Float, nullable=True)

    job = relationship("Job", back_populates="attempt_log")
