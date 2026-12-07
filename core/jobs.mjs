/**
 * Job store for headless Blender work.
 *
 * A job is a durable record of one async headless run: id, state, timestamps,
 * the code hash/summary, and the result or error. Records live in an
 * append-only JSONL ledger plus a per-job JSON snapshot, so a crash or restart
 * does not silently lose queued/running work:
 *
 *  - on construction the ledger is replayed and any job still marked
 *    queued/running is rewritten as `interrupted` (nothing can be waiting for
 *    it after a restart),
 *  - `cancel()` asks the registered runner to stop the worker; the state moves
 *    to `cancelled` and the ledger records it,
 *  - `list()` returns newest-first with a bounded limit.
 *
 * The store is transport-agnostic: the engine supplies `runJob()` and wires the
 * worker; the store only owns identity, persistence and lifecycle bookkeeping.
 */

import fs from 'node:fs';
import path from 'node:path';

export const JOB_STATES = ['queued', 'running', 'succeeded', 'failed', 'cancelled', 'interrupted'];

function nowIso() { return new Date().toISOString(); }

export class JobStore {
  constructor(options = {}) {
    this.dir = options.dir || path.join(process.cwd(), 'jobs');
    this.limit = Number(options.limit) > 0 ? Number(options.limit) : 200;
    this.ledgerFile = path.join(this.dir, 'ledger.jsonl');
    this.jobs = new Map();
    this.runners = new Map();
    fs.mkdirSync(this.dir, { recursive: true });
    this.recover();
  }

  recover() {
    this.jobs.clear();
    let lines = [];
    try {
      lines = fs.readFileSync(this.ledgerFile, 'utf8').split('\n').filter(Boolean);
    } catch { /* fresh store */ }
    for (const line of lines) {
      let event;
      try { event = JSON.parse(line); } catch { continue; }
      if (event && event.job && event.job.id) this.jobs.set(event.job.id, event.job);
    }
    let changed = false;
    for (const job of this.jobs.values()) {
      if (job.state === 'queued' || job.state === 'running') {
        job.state = 'interrupted';
        job.finishedAt = nowIso();
        job.error = { code: 'ENGINE_RESTARTED', message: 'engine restarted before this job finished' };
        this.#persist(job);
        changed = true;
      }
    }
    return { jobs: this.jobs.size, changed };
  }

  #persist(job) {
    try {
      fs.writeFileSync(path.join(this.dir, `${job.id}.json`), JSON.stringify(job, null, 2) + '\n', 'utf8');
      fs.appendFileSync(this.ledgerFile, JSON.stringify({ at: nowIso(), job }) + '\n', 'utf8');
    } catch { /* persistence is best effort; the in-memory record still works */ }
  }

  create({ kind = 'headless', title = '', code = '', args = {} } = {}) {
    const stamp = new Date().toISOString().replace(/[-:.TZ]/g, '').slice(0, 14);
    const id = `job-${stamp}-${Math.random().toString(36).slice(2, 8)}`;
    const job = {
      id,
      kind,
      title: String(title || '').slice(0, 200),
      codeBytes: Buffer.byteLength(String(code || ''), 'utf8'),
      args,
      state: 'queued',
      createdAt: nowIso(),
      startedAt: null,
      finishedAt: null,
      result: null,
      error: null,
    };
    this.jobs.set(id, job);
    this.#persist(job);
    return job;
  }

  get(id) { return this.jobs.get(id) || null; }

  update(id, patch = {}) {
    const job = this.jobs.get(id);
    if (!job) return null;
    Object.assign(job, patch, { updatedAt: nowIso() });
    this.#persist(job);
    return job;
  }

  markRunning(id) { return this.update(id, { state: 'running', startedAt: nowIso() }); }

  succeed(id, result) {
    return this.update(id, { state: 'succeeded', finishedAt: nowIso(), result: summarizeResult(result), error: null });
  }

  fail(id, error) {
    return this.update(id, {
      state: 'failed',
      finishedAt: nowIso(),
      error: { code: (error && error.code) || 'JOB_FAILED', message: (error && error.message) || String(error) },
    });
  }

  cancel(id) {
    const job = this.jobs.get(id);
    if (!job) return null;
    if (['succeeded', 'failed', 'cancelled', 'interrupted'].includes(job.state)) return job;
    const runner = this.runners.get(id);
    this.runners.delete(id);
    this.update(id, { state: 'cancelled', finishedAt: nowIso(), error: { code: 'CANCELLED', message: 'cancelled by client' } });
    if (runner && typeof runner.cancel === 'function') {
      Promise.resolve().then(() => runner.cancel()).catch(() => { /* runner cancellation is best effort */ });
    }
    return this.jobs.get(id);
  }

  /** Register the live runner (the thing that owns the worker) for a job. */
  attachRunner(id, runner) { this.runners.set(id, runner); return runner; }
  detachRunner(id) { this.runners.delete(id); }

  list(options = {}) {
    const limit = Number(options.limit) > 0 ? Number(options.limit) : 20;
    const state = options.state;
    return [...this.jobs.values()]
      .filter((job) => !state || job.state === state)
      .sort((a, b) => String(b.createdAt).localeCompare(String(a.createdAt)))
      .slice(0, limit);
  }

  summary() {
    const out = {};
    for (const job of this.jobs.values()) out[job.state] = (out[job.state] || 0) + 1;
    return { total: this.jobs.size, byState: out };
  }
}

/** Keep job results small enough for the ledger and tool outputs. */
export function summarizeResult(result) {
  if (result == null) return null;
  const clone = JSON.parse(JSON.stringify(result, (key, value) => (typeof value === 'string' && value.length > 20000 ? `${value.slice(0, 20000)}…` : value)));
  return clone;
}

export function createJobStore(options) { return new JobStore(options); }
