"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { useRouter } from "next/navigation";
import { motion, AnimatePresence } from "framer-motion";
import {
  Activity,
  AlertTriangle,
  Ban,
  Cpu,
  GitBranch,
  Layers,
  Loader2,
  Pause,
  Play,
  RefreshCw,
  RotateCcw,
  Server,
  ShieldCheck,
  Timer,
  X,
} from "lucide-react";
import { API_BASE_URL } from "@/lib/api";
import { StatusBadge } from "@/components/ui/Badge";

// ---------------------------------------------------------------- types

interface WorkerInfo {
  id: string;
  pool_id: string;
  host: string;
  pid: number;
  state: "idle" | "busy";
  alive: boolean;
  current_job: string | null;
  current_kind: string | null;
  processed: number;
  succeeded: number;
  failed: number;
  heartbeat_age_s: number;
  uptime_s: number;
  job_elapsed_s?: number;
}

interface WorkersResponse {
  total: number;
  alive: number;
  busy: number;
  workers: WorkerInfo[];
}

interface QueueStats {
  backend: string;
  ready: number;
  processing: number;
  delayed: number;
  dead_letter: number;
  counters: Record<string, number>;
}

interface Metrics {
  jobs_total: number;
  by_status: Record<string, number>;
  success_rate: number | null;
  attempts_total: number;
  failed_attempts_total: number;
  window_minutes: number;
  window: {
    finished: number;
    throughput_per_min: number;
    duration_ms_avg: number | null;
    duration_ms_p50: number | null;
    duration_ms_p95: number | null;
    recovered_jobs: number;
    succeeded_after_retry: number;
    recovery_ms_avg: number | null;
    recovery_ms_p95: number | null;
  };
  queue: QueueStats;
  workers: { alive: number; busy: number };
}

interface Job {
  id: string;
  task_id: string | null;
  task_title: string | null;
  kind: string;
  agent_id: string | null;
  agent_name: string | null;
  status: string;
  attempts: number;
  max_attempts: number;
  timeout_seconds: number;
  depends_on: string[];
  trigger_rule: string;
  worker_id: string | null;
  last_error: string | null;
  duration_ms: number | null;
  created_at: string | null;
  started_at: string | null;
  finished_at: string | null;
  next_retry_at: string | null;
}

interface JobAttempt {
  attempt: number;
  worker_id: string | null;
  status: string;
  error: string | null;
  started_at: string | null;
  finished_at: string | null;
  duration_ms: number | null;
}

interface JobDetail extends Job {
  attempt_log: JobAttempt[];
  dependencies: { id: string; kind: string; status: string; agent_name: string | null }[];
  dependents: { id: string; kind: string; status: string; agent_name: string | null }[];
}

interface GraphResponse {
  nodes: Job[];
  edges: { from: string; to: string }[];
}

// ---------------------------------------------------------------- helpers

const STATUS_FILTERS = ["all", "running", "queued", "retrying", "pending", "succeeded", "dead", "skipped", "cancelled"] as const;
type StatusFilter = (typeof STATUS_FILTERS)[number];

const KIND_LABEL: Record<string, string> = {
  "agent.execute": "Execute",
  "agent.evaluate": "Evaluate",
  "task.finalize": "Finalize",
};

const NODE_COLORS: Record<string, string> = {
  succeeded: "border-emerald-500/40 bg-emerald-500/10 text-emerald-300",
  running: "border-sky-500/50 bg-sky-500/10 text-sky-300",
  queued: "border-amber-500/40 bg-amber-500/10 text-amber-300",
  retrying: "border-orange-500/50 bg-orange-500/10 text-orange-300",
  pending: "border-white/10 bg-white/[0.03] text-white/40",
  dead: "border-rose-500/50 bg-rose-500/10 text-rose-300",
  skipped: "border-white/10 bg-white/[0.02] text-white/25 line-through",
  cancelled: "border-white/10 bg-white/[0.02] text-white/25",
};

function fmtMs(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return "—";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`;
  return `${(ms / 60_000).toFixed(1)}m`;
}

function fmtAgo(iso: string | null): string {
  if (!iso) return "—";
  const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 60) return `${Math.round(s)}s ago`;
  if (s < 3600) return `${Math.round(s / 60)}m ago`;
  if (s < 86400) return `${Math.round(s / 3600)}h ago`;
  return `${Math.round(s / 86400)}d ago`;
}

function shortWorker(id: string | null): string {
  if (!id) return "—";
  const m = id.match(/-(w\d+)$/);
  return m ? `${id.split("-")[0].slice(0, 6)}·${m[1]}` : id.slice(0, 12);
}

async function getJSON<T>(path: string): Promise<T | null> {
  try {
    const res = await fetch(`${API_BASE_URL}${path}`, { cache: "no-store" });
    if (!res.ok) return null;
    return (await res.json()) as T;
  } catch {
    return null;
  }
}

// ---------------------------------------------------------------- small components

function Stat({ label, value, sub, icon, tone = "default" }: {
  label: string; value: string; sub?: string; icon: React.ReactNode;
  tone?: "default" | "good" | "warn" | "bad";
}) {
  const toneCls = {
    default: "text-white/85",
    good: "text-emerald-300",
    warn: "text-amber-300",
    bad: "text-rose-300",
  }[tone];
  return (
    <div className="rounded-xl border border-white/[0.06] bg-white/[0.015] p-4 flex flex-col gap-2">
      <div className="flex items-center justify-between text-[11px] uppercase tracking-wider text-white/35 font-medium">
        {label}
        <span className="text-white/25">{icon}</span>
      </div>
      <div className={`text-[24px] font-semibold tracking-tight font-mono ${toneCls}`}>{value}</div>
      {sub && <div className="text-[11px] text-white/30 font-mono truncate">{sub}</div>}
    </div>
  );
}

function WorkerCell({ w }: { w: WorkerInfo }) {
  const busy = w.alive && w.state === "busy";
  return (
    <div
      title={`${w.id}\nhost ${w.host} pid ${w.pid}\nprocessed ${w.processed} (ok ${w.succeeded} / failed ${w.failed})\nheartbeat ${w.heartbeat_age_s}s ago`}
      className={`rounded-lg border p-2.5 flex flex-col gap-1.5 transition-colors ${
        !w.alive
          ? "border-rose-500/20 bg-rose-500/[0.04]"
          : busy
          ? "border-sky-500/25 bg-sky-500/[0.06]"
          : "border-white/[0.06] bg-white/[0.02]"
      }`}
    >
      <div className="flex items-center justify-between">
        <span className="text-[11px] font-mono text-white/55">{w.id.match(/w\d+$/)?.[0] ?? w.id}</span>
        <span className="relative flex h-2 w-2">
          {busy && <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-sky-400 opacity-60" />}
          <span className={`relative inline-flex h-2 w-2 rounded-full ${!w.alive ? "bg-rose-500" : busy ? "bg-sky-400" : "bg-emerald-500/70"}`} />
        </span>
      </div>
      <div className="text-[11px] text-white/40 truncate h-4">
        {!w.alive ? "no heartbeat" : busy ? `${KIND_LABEL[w.current_kind ?? ""] ?? "claiming"} · ${w.job_elapsed_s ?? 0}s` : "idle"}
      </div>
      <div className="text-[10px] font-mono text-white/25">
        {w.processed} done{w.failed ? ` · ${w.failed} err` : ""}
      </div>
    </div>
  );
}

function DagView({ graph, selectedId, onSelect }: { graph: GraphResponse; selectedId: string; onSelect: (id: string) => void }) {
  const cols = useMemo(() => {
    const execute = graph.nodes.filter((n) => n.kind === "agent.execute");
    const evaluate = graph.nodes.filter((n) => n.kind === "agent.evaluate");
    const finalize = graph.nodes.filter((n) => n.kind === "task.finalize");
    return [
      { title: "Execute", nodes: execute },
      { title: "Evaluate", nodes: evaluate },
      { title: "Finalize", nodes: finalize },
    ];
  }, [graph]);
  return (
    <div className="grid grid-cols-3 gap-3">
      {cols.map((col, ci) => (
        <div key={col.title} className="flex flex-col gap-2">
          <div className="text-[10px] uppercase tracking-wider text-white/30 flex items-center gap-1">
            {col.title}
            {ci < 2 && <span className="text-white/15">→</span>}
          </div>
          <div className={`flex flex-col gap-1.5 ${col.title === "Finalize" ? "justify-center h-full" : ""}`}>
            {col.nodes.map((n) => (
              <button
                key={n.id}
                onClick={() => onSelect(n.id)}
                className={`text-left rounded-md border px-2 py-1.5 text-[11px] transition-all ${NODE_COLORS[n.status] ?? NODE_COLORS.pending} ${
                  n.id === selectedId ? "ring-1 ring-white/40" : "hover:brightness-125"
                }`}
              >
                <div className="truncate font-medium">{n.agent_name ?? "Task"}</div>
                <div className="font-mono text-[10px] opacity-70">
                  {n.status}
                  {n.attempts > 1 ? ` · ${n.attempts} tries` : ""}
                </div>
              </button>
            ))}
          </div>
        </div>
      ))}
    </div>
  );
}

// ---------------------------------------------------------------- page

export default function OrchestrationPage() {
  const router = useRouter();
  const [workers, setWorkers] = useState<WorkersResponse | null>(null);
  const [metrics, setMetrics] = useState<Metrics | null>(null);
  const [jobs, setJobs] = useState<Job[]>([]);
  const [jobsTotal, setJobsTotal] = useState(0);
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const [kindFilter, setKindFilter] = useState<string>("");
  const [taskFilter, setTaskFilter] = useState<string>("");
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<JobDetail | null>(null);
  const [graph, setGraph] = useState<GraphResponse | null>(null);
  const [live, setLive] = useState(true);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [actionBusy, setActionBusy] = useState(false);
  const [actionMsg, setActionMsg] = useState<string | null>(null);
  const [offline, setOffline] = useState(false);

  // Deep link: /orchestration?task=<id>
  useEffect(() => {
    const t = new URLSearchParams(window.location.search).get("task");
    // eslint-disable-next-line react-hooks/set-state-in-effect
    if (t) setTaskFilter(t);
  }, []);

  const refresh = useCallback(async () => {
    setRefreshing(true);
    const params = new URLSearchParams({ limit: "100" });
    if (statusFilter !== "all") params.set("status", statusFilter);
    if (kindFilter) params.set("kind", kindFilter);
    if (taskFilter) params.set("task_id", taskFilter);
    const [w, m, j] = await Promise.all([
      getJSON<WorkersResponse>("/api/workers"),
      getJSON<Metrics>("/api/orchestrator/metrics?window_minutes=60"),
      getJSON<{ total: number; jobs: Job[] }>(`/api/jobs?${params}`),
    ]);
    setOffline(!w && !m && !j);
    if (w) setWorkers(w);
    if (m) setMetrics(m);
    if (j) {
      setJobs(j.jobs);
      setJobsTotal(j.total);
    }
    setRefreshing(false);
    setLoading(false);
  }, [statusFilter, kindFilter, taskFilter]);

  const loadDetail = useCallback(async (id: string) => {
    const d = await getJSON<JobDetail>(`/api/jobs/${id}`);
    setDetail(d);
    if (d?.task_id) setGraph(await getJSON<GraphResponse>(`/api/tasks/${d.task_id}/graph`));
  }, []);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    refresh();
    if (!live) return;
    const iv = setInterval(refresh, 3000);
    return () => clearInterval(iv);
  }, [refresh, live]);

  useEffect(() => {
    if (!selectedId) return;
    // eslint-disable-next-line react-hooks/set-state-in-effect
    loadDetail(selectedId);
    if (!live) return;
    const iv = setInterval(() => loadDetail(selectedId), 3000);
    return () => clearInterval(iv);
  }, [selectedId, live, loadDetail]);

  const act = async (action: "retry" | "cancel") => {
    if (!detail) return;
    setActionBusy(true);
    setActionMsg(null);
    try {
      const res = await fetch(`${API_BASE_URL}/api/jobs/${detail.id}/${action}`, { method: "POST" });
      const body = await res.json().catch(() => ({}));
      setActionMsg(res.ok
        ? action === "retry"
          ? `Re-queued${body.reopened_downstream ? ` · ${body.reopened_downstream} downstream job(s) reopened` : ""}`
          : "Cancelled"
        : body.detail ?? `Request failed (${res.status})`);
      await Promise.all([refresh(), loadDetail(detail.id)]);
    } finally {
      setActionBusy(false);
    }
  };

  const pools = useMemo(() => {
    const groups: Record<string, WorkerInfo[]> = {};
    for (const w of workers?.workers ?? []) (groups[w.pool_id] ??= []).push(w);
    return Object.entries(groups).sort(([a], [b]) => a.localeCompare(b));
  }, [workers]);

  const q = metrics?.queue;
  const counters = q?.counters ?? {};

  return (
    <div className="flex flex-col space-y-6 animate-fade-in pb-10">
      {/* Header */}
      <div className="flex flex-col sm:flex-row justify-between items-start sm:items-end gap-4 pb-5 border-b border-white/[0.06]">
        <div className="flex items-center gap-3">
          <button
            onClick={() => router.back()}
            className="flex items-center justify-center w-8 h-8 rounded-full bg-white/5 hover:bg-white/10 border border-white/10 text-white/70 hover:text-white transition-colors"
            title="Go Back"
          >
            &lt;
          </button>
          <div>
            <h1 className="text-[24px] sm:text-[28px] font-semibold tracking-tight text-white/90">Orchestration</h1>
            <p className="text-[13px] sm:text-[14px] text-white/35 mt-1">
              Distributed worker pool, task queue and execution tracking.
            </p>
          </div>
        </div>
        <div className="flex items-center gap-3 w-full sm:w-auto">
          <span className="hidden md:inline-flex items-center gap-1.5 text-[11px] font-mono text-white/30">
            <Server className="w-3.5 h-3.5" />
            queue: {q?.backend ?? "—"}
          </span>
          <button
            onClick={() => setLive((v) => !v)}
            className={`flex-1 sm:flex-none justify-center inline-flex items-center gap-2 rounded-xl border px-4 py-2 text-[13px] font-medium transition-all ${
              live ? "border-emerald-500/25 bg-emerald-500/10 text-emerald-300" : "border-white/8 bg-white/[0.04] text-white/50"
            }`}
          >
            {live ? <Pause className="w-3.5 h-3.5" /> : <Play className="w-3.5 h-3.5" />}
            {live ? "Live" : "Paused"}
          </button>
          <button
            onClick={refresh}
            disabled={refreshing}
            className="flex-1 sm:flex-none justify-center inline-flex items-center gap-2 rounded-xl border border-white/8 bg-white/[0.04] px-4 py-2 text-[13px] font-medium text-white/50 transition-all hover:bg-white/[0.08] hover:text-white/80 disabled:opacity-50"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${refreshing ? "animate-spin" : ""}`} />
            Refresh
          </button>
        </div>
      </div>

      {offline && !loading && (
        <div className="rounded-xl border border-rose-500/20 bg-rose-500/[0.06] px-4 py-3 text-[13px] text-rose-300/80 flex items-center gap-2">
          <AlertTriangle className="w-4 h-4" /> Backend unreachable at {API_BASE_URL}
        </div>
      )}

      {/* Stats */}
      <div className="grid grid-cols-2 md:grid-cols-3 xl:grid-cols-6 gap-3">
        <Stat
          label="Workers"
          value={workers ? `${workers.busy}/${workers.alive}` : "—"}
          sub={workers ? `busy / alive · ${pools.length} process${pools.length === 1 ? "" : "es"}` : undefined}
          icon={<Cpu className="w-4 h-4" />}
          tone={workers && workers.alive === 0 ? "bad" : "default"}
        />
        <Stat
          label="Queue"
          value={q ? String(q.ready) : "—"}
          sub={q ? `${q.processing} leased · ${q.delayed} backoff` : undefined}
          icon={<Layers className="w-4 h-4" />}
          tone={q && q.ready > 50 ? "warn" : "default"}
        />
        <Stat
          label="Success rate"
          value={metrics?.success_rate != null ? `${metrics.success_rate.toFixed(1)}%` : "—"}
          sub={metrics ? `${metrics.by_status.succeeded ?? 0} ok · ${metrics.by_status.dead ?? 0} dead` : undefined}
          icon={<ShieldCheck className="w-4 h-4" />}
          tone={metrics?.success_rate == null ? "default" : metrics.success_rate >= 95 ? "good" : metrics.success_rate >= 80 ? "warn" : "bad"}
        />
        <Stat
          label="Retries"
          value={String(counters.retries ?? 0)}
          sub={`${counters.timeouts ?? 0} timeouts · ${q?.dead_letter ?? 0} dead-lettered`}
          icon={<RotateCcw className="w-4 h-4" />}
        />
        <Stat
          label="Recovery time"
          value={fmtMs(metrics?.window.recovery_ms_avg)}
          sub={metrics ? `${metrics.window.recovered_jobs} recovered · p95 ${fmtMs(metrics.window.recovery_ms_p95)}` : undefined}
          icon={<Activity className="w-4 h-4" />}
        />
        <Stat
          label="Job latency"
          value={fmtMs(metrics?.window.duration_ms_p50)}
          sub={metrics ? `p95 ${fmtMs(metrics.window.duration_ms_p95)} · ${metrics.window.throughput_per_min}/min` : undefined}
          icon={<Timer className="w-4 h-4" />}
        />
      </div>

      {/* Worker pool */}
      <section className="rounded-xl border border-white/[0.06] bg-white/[0.015] p-4 space-y-4">
        <div className="flex items-center justify-between">
          <h2 className="text-[13px] font-medium text-white/70 flex items-center gap-2">
            <Cpu className="w-4 h-4 text-white/30" /> Worker pool
          </h2>
          <span className="text-[11px] font-mono text-white/25">
            {counters.recovered_stale_leases ? `${counters.recovered_stale_leases} lease(s) recovered from dead workers` : "heartbeat-monitored"}
          </span>
        </div>
        {loading ? (
          <div className="flex items-center gap-2 text-[13px] text-white/30"><Loader2 className="w-4 h-4 animate-spin" /> Loading…</div>
        ) : pools.length === 0 ? (
          <div className="text-[13px] text-white/30">No workers registered. Start one with <code className="font-mono text-white/50">python worker.py</code> or enable embedded workers.</div>
        ) : (
          pools.map(([poolId, ws]) => (
            <div key={poolId} className="space-y-2">
              <div className="text-[11px] font-mono text-white/30">
                {ws[0].host} · pid {ws[0].pid} · {ws.filter((w) => w.alive).length}/{ws.length} alive
              </div>
              <div className="grid grid-cols-3 sm:grid-cols-4 md:grid-cols-6 xl:grid-cols-12 gap-2">
                {ws.map((w) => <WorkerCell key={w.id} w={w} />)}
              </div>
            </div>
          ))
        )}
      </section>

      {/* Jobs + detail */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-5">
        <section className="lg:col-span-7 rounded-xl border border-white/[0.06] bg-white/[0.015] flex flex-col overflow-hidden">
          <div className="p-4 border-b border-white/[0.06] space-y-3">
            <div className="flex items-center justify-between gap-2">
              <h2 className="text-[13px] font-medium text-white/70 flex items-center gap-2">
                <GitBranch className="w-4 h-4 text-white/30" /> Jobs
                <span className="text-[11px] font-mono text-white/25">{jobsTotal}</span>
              </h2>
              <div className="flex items-center gap-2">
                {taskFilter && (
                  <button
                    onClick={() => setTaskFilter("")}
                    className="inline-flex items-center gap-1 rounded-md border border-white/10 bg-white/[0.04] px-2 py-1 text-[11px] font-mono text-white/50 hover:text-white/80"
                  >
                    task {taskFilter.slice(0, 8)} <X className="w-3 h-3" />
                  </button>
                )}
                <select
                  value={kindFilter}
                  onChange={(e) => setKindFilter(e.target.value)}
                  className="rounded-md border border-white/[0.08] bg-black/40 px-2 py-1 text-[12px] text-white/60 outline-none"
                >
                  <option value="">All kinds</option>
                  <option value="agent.execute">Execute</option>
                  <option value="agent.evaluate">Evaluate</option>
                  <option value="task.finalize">Finalize</option>
                </select>
              </div>
            </div>
            <div className="flex flex-wrap gap-1.5">
              {STATUS_FILTERS.map((s) => {
                const count = s === "all" ? metrics?.jobs_total : metrics?.by_status[s];
                const active = statusFilter === s;
                return (
                  <button
                    key={s}
                    onClick={() => setStatusFilter(s)}
                    className={`rounded-lg border px-2.5 py-1 text-[11px] font-medium capitalize transition-all ${
                      active ? "bg-white/10 text-white/80 border-white/15" : "border-transparent text-white/30 hover:text-white/50 hover:bg-white/[0.04]"
                    }`}
                  >
                    {s}
                    {count ? <span className="ml-1 font-mono text-white/25">{count}</span> : null}
                  </button>
                );
              })}
            </div>
          </div>
          <div className="overflow-x-auto max-h-[560px] overflow-y-auto">
            <table className="w-full text-[12px]">
              <thead className="sticky top-0 bg-[#0b0b0d] text-white/30 text-[10px] uppercase tracking-wider">
                <tr>
                  <th className="text-left font-medium px-4 py-2">Job</th>
                  <th className="text-left font-medium px-2 py-2">Agent / task</th>
                  <th className="text-left font-medium px-2 py-2">Status</th>
                  <th className="text-right font-medium px-2 py-2">Tries</th>
                  <th className="text-right font-medium px-2 py-2">Time</th>
                  <th className="text-left font-medium px-4 py-2 hidden md:table-cell">Worker</th>
                </tr>
              </thead>
              <tbody>
                {jobs.length === 0 && !loading && (
                  <tr><td colSpan={6} className="px-4 py-10 text-center text-white/25">No jobs match these filters.</td></tr>
                )}
                {jobs.map((j) => (
                  <tr
                    key={j.id}
                    onClick={() => { setSelectedId(j.id); setActionMsg(null); }}
                    className={`cursor-pointer border-t border-white/[0.04] transition-colors ${
                      j.id === selectedId ? "bg-white/[0.06]" : "hover:bg-white/[0.03]"
                    }`}
                  >
                    <td className="px-4 py-2.5">
                      <div className="text-white/70">{KIND_LABEL[j.kind] ?? j.kind}</div>
                      <div className="font-mono text-[10px] text-white/25">{j.id.slice(0, 8)} · {fmtAgo(j.created_at)}</div>
                    </td>
                    <td className="px-2 py-2.5 max-w-[180px]">
                      <div className="text-white/60 truncate">{j.agent_name ?? "—"}</div>
                      <div className="text-[10px] text-white/25 truncate">{j.task_title ?? j.task_id?.slice(0, 8)}</div>
                    </td>
                    <td className="px-2 py-2.5"><StatusBadge status={j.status} /></td>
                    <td className={`px-2 py-2.5 text-right font-mono ${j.attempts > 1 ? "text-orange-300/80" : "text-white/40"}`}>
                      {j.attempts}/{j.max_attempts}
                    </td>
                    <td className="px-2 py-2.5 text-right font-mono text-white/40">{fmtMs(j.duration_ms)}</td>
                    <td className="px-4 py-2.5 font-mono text-[11px] text-white/30 hidden md:table-cell">{shortWorker(j.worker_id)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>

        {/* Detail */}
        <section className="lg:col-span-5 rounded-xl border border-white/[0.06] bg-white/[0.015] p-5">
          <AnimatePresence mode="wait">
            {!detail ? (
              <motion.div key="empty" initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }}
                className="h-full min-h-[300px] flex flex-col items-center justify-center text-center gap-2 text-white/25">
                <GitBranch className="w-6 h-6" />
                <p className="text-[13px]">Select a job to inspect its attempts, dependencies and DAG.</p>
              </motion.div>
            ) : (
              <motion.div key={detail.id} initial={{ opacity: 0, y: 6 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0 }} className="space-y-5">
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0">
                    <div className="text-[11px] font-mono text-white/30">{detail.id}</div>
                    <h3 className="text-[16px] font-semibold text-white/85 mt-1">
                      {KIND_LABEL[detail.kind] ?? detail.kind}
                      {detail.agent_name ? <span className="text-white/40 font-normal"> · {detail.agent_name}</span> : null}
                    </h3>
                    {detail.task_id && (
                      <button
                        onClick={() => setTaskFilter(detail.task_id!)}
                        className="text-[12px] text-white/35 hover:text-white/60 truncate max-w-full text-left"
                      >
                        {detail.task_title ?? detail.task_id}
                      </button>
                    )}
                  </div>
                  <StatusBadge status={detail.status} />
                </div>

                <div className="grid grid-cols-3 gap-2 text-[11px]">
                  {[
                    ["Attempts", `${detail.attempts}/${detail.max_attempts}`],
                    ["Timeout", `${Math.round(detail.timeout_seconds)}s`],
                    ["Trigger", detail.trigger_rule.replace("_", " ")],
                  ].map(([k, v]) => (
                    <div key={k} className="rounded-lg border border-white/[0.05] bg-white/[0.02] px-3 py-2">
                      <div className="text-white/30 uppercase tracking-wider text-[9px]">{k}</div>
                      <div className="font-mono text-white/70 mt-0.5">{v}</div>
                    </div>
                  ))}
                </div>

                {detail.next_retry_at && detail.status === "retrying" && (
                  <div className="text-[12px] text-orange-300/80 flex items-center gap-1.5">
                    <RotateCcw className="w-3.5 h-3.5" /> Next attempt {new Date(detail.next_retry_at).toLocaleTimeString()} (exponential backoff)
                  </div>
                )}

                {detail.last_error && (
                  <div className="rounded-lg border border-rose-500/15 bg-rose-500/[0.05] p-3">
                    <div className="text-[10px] uppercase tracking-wider text-rose-300/60 mb-1">Last error</div>
                    <pre className="text-[11px] text-rose-200/70 whitespace-pre-wrap break-words font-mono max-h-28 overflow-y-auto">{detail.last_error}</pre>
                  </div>
                )}

                <div className="flex gap-2">
                  <button
                    disabled={actionBusy || !["dead", "cancelled", "skipped"].includes(detail.status)}
                    onClick={() => act("retry")}
                    className="inline-flex items-center gap-1.5 rounded-lg border border-white/10 bg-white/[0.06] px-3 py-1.5 text-[12px] text-white/70 hover:bg-white/[0.1] disabled:opacity-30 disabled:cursor-not-allowed"
                  >
                    <RotateCcw className="w-3.5 h-3.5" /> Retry
                  </button>
                  <button
                    disabled={actionBusy || !["pending", "queued", "retrying"].includes(detail.status)}
                    onClick={() => act("cancel")}
                    className="inline-flex items-center gap-1.5 rounded-lg border border-white/10 bg-white/[0.03] px-3 py-1.5 text-[12px] text-white/50 hover:bg-white/[0.08] disabled:opacity-30 disabled:cursor-not-allowed"
                  >
                    <Ban className="w-3.5 h-3.5" /> Cancel
                  </button>
                  {actionMsg && <span className="self-center text-[11px] text-white/40">{actionMsg}</span>}
                </div>

                {/* Attempts timeline */}
                <div>
                  <div className="text-[10px] uppercase tracking-wider text-white/30 mb-2">Attempts</div>
                  {detail.attempt_log.length === 0 ? (
                    <div className="text-[12px] text-white/25">Not started yet.</div>
                  ) : (
                    <ol className="space-y-1.5">
                      {detail.attempt_log.map((a) => (
                        <li key={a.attempt} className="flex items-start gap-2 text-[12px]">
                          <span className={`mt-1.5 h-1.5 w-1.5 rounded-full shrink-0 ${
                            a.status === "succeeded" ? "bg-emerald-400" : a.status === "running" ? "bg-sky-400 animate-pulse" : a.status === "recovered" ? "bg-amber-400" : "bg-rose-400"
                          }`} />
                          <div className="min-w-0 flex-1">
                            <div className="flex items-center gap-2">
                              <span className="text-white/60">#{a.attempt}</span>
                              <span className="font-mono text-white/40">{a.status}</span>
                              <span className="font-mono text-white/25">{fmtMs(a.duration_ms)}</span>
                              <span className="font-mono text-[10px] text-white/20 ml-auto">{shortWorker(a.worker_id)}</span>
                            </div>
                            {a.error && <div className="text-[11px] text-white/30 truncate" title={a.error}>{a.error}</div>}
                          </div>
                        </li>
                      ))}
                    </ol>
                  )}
                </div>

                {/* DAG */}
                {graph && (
                  <div>
                    <div className="text-[10px] uppercase tracking-wider text-white/30 mb-2">Task pipeline (dependency graph)</div>
                    <DagView graph={graph} selectedId={detail.id} onSelect={(id) => { setSelectedId(id); setActionMsg(null); }} />
                  </div>
                )}
              </motion.div>
            )}
          </AnimatePresence>
        </section>
      </div>
    </div>
  );
}
