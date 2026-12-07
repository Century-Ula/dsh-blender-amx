/**
 * Headless worker: a persistent `blender -b` process speaking the dsh-Blender-Amx
 * protocol over stdin/stdout.
 *
 * Why a separate transport instead of the add-on socket server? A background
 * Blender (`bpy.app.background`) has no UI thread, so it cannot own the socket
 * server's timer pump. The worker keeps the same protocol and dispatch table
 * but lets the host engine drive the process synchronously: the host writes a
 * request line, the worker answers one response line.
 *
 * Failure model:
 *  - spawn error / early exit -> WorkerError with `code=WORKER_EXITED` and the
 *    captured stderr tail (the engine logs it so a broken Blender install is
 *    diagnosable without a debugger).
 *  - per-request timeout -> `code=WORKER_TIMEOUT`; the process is left running
 *    unless the caller asks for `stop({ kill: true })`.
 */

import { spawn } from 'node:child_process';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { FrameReader, ProtocolError, encodeRequest, formatError, parseResponse } from './protocol.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
export const ADDON_DIR = path.resolve(HERE, '..', 'addon');
export const WORKER_SCRIPT = path.join(ADDON_DIR, 'headless_worker.py');
export const DEFAULT_WORKER_TIMEOUT_MS = 60000;

export class WorkerError extends Error {
  constructor(message, code = 'WORKER_ERROR', meta = {}) {
    super(message);
    this.name = 'WorkerError';
    this.code = code;
    Object.assign(this, meta);
  }
}

export class HeadlessWorker extends EventEmitter {
  /**
   * @param {{blenderExe:string, logDir?:string, timeoutMs?:number, command?:string, args?:string[], env?:object}} options
   *   `command`/`args` are a test hook: pass a fake worker instead of Blender.
   */
  constructor(options = {}) {
    super();
    this.blenderExe = options.blenderExe;
    this.command = options.command || options.blenderExe;
    this.args = options.args || ['-b', '--factory-startup', '--python', WORKER_SCRIPT];
    this.logDir = options.logDir || null;
    this.timeoutMs = Number(options.timeoutMs) > 0 ? Number(options.timeoutMs) : DEFAULT_WORKER_TIMEOUT_MS;
    this.env = options.env || process.env;

    this.state = 'idle';
    this.child = null;
    this.nextId = 1;
    this.pending = new Map();
    this.reader = null;
    this.ready = false;
    this.readyPromise = null;
    this.readyResolve = null;
    this.readyReject = null;
    this.stderrTail = '';
    this.stdoutTail = '';
    this.lastError = null;
    this.logFile = null;
    this.startedAt = null;
    this.exitCode = null;
  }

  start() {
    if (this.state === 'running') return Promise.resolve(this.ready ? this : this.readyPromise);
    if (!this.command) {
      return Promise.reject(new WorkerError('no Blender executable resolved for the headless worker', 'NO_BLENDER'));
    }
    if (!fs.existsSync(WORKER_SCRIPT)) {
      return Promise.reject(new WorkerError(`worker script missing: ${WORKER_SCRIPT}`, 'NO_WORKER_SCRIPT'));
    }
    fs.mkdirSync(this.logDir || path.join(process.cwd(), 'logs'), { recursive: true });
    if (this.logDir) this.logFile = path.join(this.logDir, `worker-${Date.now()}.log`);

    this.state = 'starting';
    this.ready = false;
    this.readyPromise = new Promise((resolve, reject) => { this.readyResolve = resolve; this.readyReject = reject; });
    const spawnEnv = Object.assign({}, process.env, this.env);
    if (this.logFile) spawnEnv.AMX_WORKER_LOG = this.logFile;
    this.child = spawn(this.command, this.args, { windowsHide: true, env: spawnEnv, stdio: ['pipe', 'pipe', 'pipe'] });
    this.startedAt = Date.now();

    this.reader = new FrameReader((message) => this.#onFrame(message));
    this.child.stdout.on('data', (chunk) => {
      this.stdoutTail = (this.stdoutTail + chunk.toString('utf8')).slice(-20000);
      try { this.reader.push(chunk); } catch (error) { this.#failAll(error); }
    });
    this.child.stderr.on('data', (chunk) => {
      const text = chunk.toString('utf8');
      this.stderrTail = (this.stderrTail + text).slice(-20000);
      if (this.logFile) { try { fs.appendFileSync(this.logFile, text); } catch { /* ignore */ } }
      this.emit('stderr', text);
    });
    this.child.once('error', (error) => {
      this.state = 'failed';
      this.lastError = { code: 'SPAWN_FAILED', message: error.message };
      this.readyReject(new WorkerError(`failed to start worker: ${error.message}`, 'SPAWN_FAILED'));
      this.#failAll(new WorkerError(`worker exited: ${error.message}`, 'WORKER_EXITED'));
    });
    this.child.once('exit', (code, signal) => {
      this.exitCode = code;
      this.state = 'exited';
      const error = new WorkerError(`worker exited (code=${code}${signal ? ` signal=${signal}` : ''})${this.stderrTail ? `: ${this.stderrTail.trim().split('\n').slice(-3).join(' | ')}` : ''}`, 'WORKER_EXITED');
      this.readyReject(error);
      this.#failAll(error);
      this.emit('exit', { code, signal, stderrTail: this.stderrTail });
    });
    this.state = 'running';
    return this.readyPromise;
  }

  #onFrame(message) {
    if (message && message.event === 'ready') {
      this.ready = true;
      this.emit('ready', message);
      if (this.readyResolve) this.readyResolve(this);
      return;
    }
    const pending = this.pending.get(message.id);
    if (!pending) return;
    this.pending.delete(message.id);
    clearTimeout(pending.timer);
    try { pending.resolve(parseResponse(message, pending.id)); } catch (error) { pending.reject(error); }
  }

  #failAll(error) {
    for (const [, pending] of this.pending) {
      clearTimeout(pending.timer);
      pending.reject(error);
    }
    this.pending.clear();
  }

  request(op, args = {}, { timeoutMs } = {}) {
    if (this.state !== 'running' || !this.child) {
      return Promise.reject(new WorkerError(`worker is not running (state=${this.state})`, 'WORKER_NOT_RUNNING'));
    }
    const id = this.nextId++;
    const limit = Number(timeoutMs) > 0 ? Number(timeoutMs) : this.timeoutMs;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new WorkerError(`worker did not answer '${op}' within ${limit}ms`, 'WORKER_TIMEOUT', { op }));
      }, limit);
      this.pending.set(id, { id, resolve, reject, timer, op });
      try {
        this.child.stdin.write(encodeRequest(id, op, args));
      } catch (error) {
        clearTimeout(timer);
        this.pending.delete(id);
        reject(new WorkerError(`failed to write to worker: ${error.message}`, 'WORKER_WRITE_FAILED'));
      }
    });
  }

  exec(code, options = {}) {
    return this.request('exec', { code, persistent: options.persistent !== false }, { timeoutMs: options.timeoutMs });
  }

  info() { return this.request('info', {}, { timeoutMs: 15000 }); }
  status() { return this.request('status', {}, { timeoutMs: 15000 }); }
  capture(options = {}) { return this.request('capture', { mode: options.mode || 'render', maxBytes: options.maxBytes }, { timeoutMs: options.timeoutMs }); }

  async stop({ kill = false, timeoutMs = 3000 } = {}) {
    if (!this.child) { this.state = 'closed'; return { stopped: false }; }
    const child = this.child;
    try { child.stdin.end(); } catch { /* ignore */ }
    const exited = await new Promise((resolve) => {
      if (this.state === 'exited') return resolve(true);
      const timer = setTimeout(() => resolve(false), timeoutMs);
      child.once('exit', () => { clearTimeout(timer); resolve(true); });
    });
    if (!exited && (kill || process.platform === 'win32')) {
      try {
        if (process.platform === 'win32') {
          spawn('taskkill', ['/PID', String(child.pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore' });
        } else {
          try { process.kill(-child.pid, 'SIGKILL'); } catch { child.kill('SIGKILL'); }
        }
      } catch { /* ignore */ }
      await new Promise((resolve) => setTimeout(resolve, 200));
    }
    this.state = 'closed';
    this.#failAll(new WorkerError('worker stopped', 'WORKER_STOPPED'));
    return { stopped: true, exitCode: this.exitCode };
  }

  describe() {
    return {
      state: this.state,
      ready: this.ready,
      pid: this.child ? this.child.pid : null,
      blenderExe: this.blenderExe || this.command,
      startedAt: this.startedAt,
      uptimeMs: this.startedAt ? Date.now() - this.startedAt : 0,
      exitCode: this.exitCode,
      stderrTail: this.stderrTail.slice(-2000),
    };
  }
}

export function createWorker(options) { return new HeadlessWorker(options); }

export function formatWorkerError(error) { return formatError(error); }
export { ProtocolError };
