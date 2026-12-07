/**
 * dsh-Blender-Amx public facade.
 *
 * The facade keeps the pieces (discovery / session / transport) independent so a
 * future DSH plugin can inject its own tool catalog on top without touching the
 * transport, and so tests can drive a fake add-on.
 */

import os from 'node:os';
import fs from 'node:fs';
import path from 'node:path';
import { DEFAULT_HOST, DEFAULT_PORT, formatError } from './protocol.mjs';
import { discover, loadConfig, PACKAGE_ROOT } from './discovery.mjs';
import { stateDir } from './brand.mjs';
import { BlenderSession, createSession } from './session.mjs';
import { HeadlessWorker, createWorker, WORKER_SCRIPT } from './worker.mjs';
import { JobStore, createJobStore } from './jobs.mjs';
import { opsCall, opsCatalog, opsHelp, opsStatus } from './ops.mjs';

function readPackageVersion() {
  try {
    const raw = fs.readFileSync(path.join(PACKAGE_ROOT, 'package.json'), 'utf8');
    return JSON.parse(raw).version || '0.0.0';
  } catch {
    return '0.0.0';
  }
}

// Single source of truth: the engine version always matches package.json so the
// plugin's /dsh-blender-amx-version route cannot drift from the published package.
export const VERSION = readPackageVersion();
export const ENGINE = 'dsh-blender-amx';

export class AmxEngine {
  constructor(options = {}) {
    const { config, source } = loadConfig();
    // Callers routinely pass every key with `undefined` instead of omitting it
    // (the adapter and the CLI both do). Spreading those would silently erase
    // the config file's host/port/token/blenderExe/logDir, so undefined never wins.
    const explicit = Object.fromEntries(
      Object.entries(options).filter(([, value]) => value !== undefined),
    );
    this.config = { ...config, ...explicit };
    this.configSource = explicit.configSource || source;
    this.host = this.config.host || DEFAULT_HOST;
    this.port = Number(this.config.port || DEFAULT_PORT);
    this.token = this.config.token || '';
    this.blenderExe = this.config.blenderExe || '';
    this.logDir = stateDir({ logDir: this.config.logDir });
    this.session = createSession({ host: this.host, port: this.port, token: this.token, logDir: this.logDir });
    this.startedAt = null;
    this.workerCommand = this.config.workerCommand || null;
    this.jobs = createJobStore({ dir: path.join(this.logDir, 'jobs') });
    this.worker = null;
  }

  discover(options = {}) {
    return discover({ explicit: this.blenderExe, ...options });
  }

  attach(options = {}) {
    return this.session.attach(options);
  }

  async launch(options = {}) {
    const hello = await this.session.launch({ blenderExe: this.blenderExe || undefined, ...options });
    this.startedAt = new Date().toISOString();
    return hello;
  }

  ensure(options = {}) {
    return this.session.ensure({ blenderExe: this.blenderExe || undefined, ...options });
  }

  status() {
    return this.session.status();
  }

  info() {
    return this.session.info();
  }

  exec(code, options) {
    return this.session.exec(code, options);
  }

  capture(options) {
    return this.session.capture(options);
  }

  pause(reason) {
    return this.session.pause(reason);
  }

  resume() {
    return this.session.resume();
  }

  close(options) {
    return this.session.close(options);
  }

  /* ---------------------------- headless worker ---------------------------- */

  /** Resolve the Blender executable used for headless work (cached discovery). */
  resolveBlenderExe(options = {}) {
    if (this.blenderExe && fs.existsSync(this.blenderExe)) return this.blenderExe;
    const found = discover({ explicit: this.blenderExe || undefined, ...options });
    if (found.ok) {
      this.blenderExe = found.blenderExe;
      return found.blenderExe;
    }
    const error = new Error((found && found.error) || 'Blender executable not found');
    error.code = 'NO_BLENDER';
    throw error;
  }

  workerOptions(options = {}) {
    if (options.command) return { command: options.command, args: options.args };
    if (this.workerCommand) return this.workerCommand;
    return { blenderExe: this.resolveBlenderExe(options) };
  }

  /** Persistent headless worker (`blender -b`, line JSON over stdin/stdout). */
  async openWorker(options = {}) {
    if (this.worker && this.worker.state === 'running') return this.worker;
    const worker = createWorker({ ...this.workerOptions(options), logDir: this.logDir, timeoutMs: options.timeoutMs || 60000 });
    await worker.start();
    if (options.attach !== false) this.worker = worker;
    return worker;
  }

  async closeWorker(options = {}) {
    if (!this.worker) return { stopped: false };
    const worker = this.worker;
    this.worker = null;
    return worker.stop(options);
  }

  /** One-shot headless run: fresh Blender, exec code, optional render capture. */
  async headlessRun({ code, capture = false, timeoutMs = 120000, persistent = false, mode = 'render', maxBytes } = {}) {
    if (typeof code !== 'string' || !code.trim()) {
      const error = new Error("headlessRun needs a non-empty 'code'");
      error.code = 'BAD_ARGS';
      throw error;
    }
    const worker = await this.openWorker({ attach: false, timeoutMs });
    try {
      const exec = await worker.exec(code, { persistent, timeoutMs });
      let shot = null;
      if (capture) {
        try {
          shot = { ok: true, ...(await worker.capture({ mode, maxBytes, timeoutMs })) };
        } catch (error) {
          shot = { ok: false, error: formatError(error) };
        }
      }
      return { ok: true, exec, capture: shot, worker: worker.describe() };
    } finally {
      await worker.stop({ kill: true }).catch(() => {});
    }
  }

  /* --------------------------------- jobs --------------------------------- */

  async jobStart({ code, capture = false, title = '', timeoutMs = 300000 } = {}) {
    if (typeof code !== 'string' || !code.trim()) {
      const error = new Error("jobStart needs a non-empty 'code'");
      error.code = 'BAD_ARGS';
      throw error;
    }
    const store = this.jobs;
    const job = store.create({ kind: 'headless', title: title || code.trim().slice(0, 80), code, args: { capture } });
    let worker = null;
    store.attachRunner(job.id, {
      cancel: async () => { if (worker) await worker.stop({ kill: true }).catch(() => {}); },
    });
    (async () => {
      store.markRunning(job.id);
      try {
        worker = await this.openWorker({ attach: false, timeoutMs });
        const exec = await worker.exec(code, { timeoutMs });
        let shot = null;
        if (capture) shot = await worker.capture({ mode: 'render', timeoutMs }).catch((error) => ({ ok: false, error: formatError(error) }));
        store.succeed(job.id, { exec, capture: shot });
      } catch (error) {
        store.fail(job.id, error);
      } finally {
        store.detachRunner(job.id);
        if (worker) await worker.stop({ kill: true }).catch(() => {});
      }
    })();
    return store.get(job.id);
  }

  jobList(options = {}) { return this.jobs.list(options); }
  jobGet(id) { return this.jobs.get(id); }
  jobCancel(id) { return this.jobs.cancel(id); }
  jobSummary() { return this.jobs.summary(); }

  /* ------------------------------ transactions ----------------------------- */

  /** Snapshot / restore the persistent worker's scene through .blend files. */
  async workerTxn(action, options = {}) {
    const worker = await this.openWorker({ timeoutMs: options.timeoutMs || 60000 });
    const dir = path.join(this.logDir, 'txn');
    fs.mkdirSync(dir, { recursive: true });
    const name = String(options.name || `txn-${Date.now()}`).replace(/[^\w.-]/g, '_');
    const file = path.join(dir, `${name}.blend`);
    const code = action === 'begin'
      ? `bpy.ops.wm.save_as_mainfile(filepath=${JSON.stringify(file)})\nresult = ${JSON.stringify(file)}`
      : `bpy.ops.wm.open_mainfile(filepath=${JSON.stringify(file)})\nresult = ${JSON.stringify(file)}`;
    const result = await worker.exec(code, { persistent: false, timeoutMs: options.timeoutMs || 60000 });
    return { ok: true, action, file, ...result };
  }

  /** Structured health report used by CLI/tests and, later, the DSH plugin. */
  // -- contract layer (33 families / 217 ops) ---------------------------
  async opsCatalog(options = {}) {
    await this.ensure();
    return opsCatalog(this.session, options);
  }

  async opsHelp(options = {}) {
    await this.ensure();
    return opsHelp(this.session, options);
  }

  async opsStatus(options = {}) {
    await this.ensure();
    return opsStatus(this.session, options);
  }

  async opsCall(op, args = {}, options = {}) {
    await this.ensure();
    return opsCall(this.session, op, args, options);
  }

  async doctor(options = {}) {
    const checks = [];
    const add = (name, ok, detail) => {
      checks.push({ name, ok: Boolean(ok), detail });
      return ok;
    };
    const discovery = this.discover({ probeVersion: options.probeVersion !== false });
    add('discovery', discovery.ok, discovery.ok
      ? { blenderExe: discovery.blenderExe, version: discovery.version, source: discovery.source }
      : { error: discovery.error, searched: discovery.searched });

    let hello = null;
    let launched = false;
    try {
      hello = await this.attach({ connectTimeoutMs: options.connectTimeoutMs || 4000 });
      add('attach', true, { protocol: hello.protocol, addonVersion: hello.addonVersion });
    } catch (error) {
      if (options.launch && discovery.ok) {
        try {
          hello = await this.launch({ timeoutMs: options.launchTimeoutMs || 120000 });
          launched = true;
          add('launch', true, { blenderExe: discovery.blenderExe, pid: this.session.pid });
        } catch (launchError) {
          add('launch', false, formatError(launchError));
        }
      }
      if (!launched) add('attach', false, formatError(error));
    }

    if (hello) {
      add('handshake', hello.addon === 'dsh-blender-amx' && hello.protocol === 1, {
        addon: hello.addon,
        protocol: hello.protocol,
        blender: hello.blender && hello.blender.version,
      });
      add('scene', Boolean(hello.scene), hello.scene ? { objects: hello.scene.objects, mode: hello.scene.mode } : null);
      try {
        const info = await this.info();
        add('info', Boolean(info), { blender: info.blender.version, scene: info.scene.name });
      } catch (error) {
        add('info', false, formatError(error));
      }
      try {
        const result = await this.exec('result = 6 * 7', { persistent: true });
        add('exec', result.result === '42', { result: result.result, stdout: result.stdout });
      } catch (error) {
        add('exec', false, formatError(error));
      }
    }

    const ok = checks.every((item) => item.ok);
    return {
      ok,
      engine: ENGINE,
      version: VERSION,
      pid: process.pid,
      node: process.version,
      configSource: this.configSource,
      checks,
      hello: hello ? { addon: hello.addon, blender: hello.blender, scene: hello.scene } : null,
    };
  }
}

export function createAmxEngine(options = {}) {
  return new AmxEngine(options);
}
