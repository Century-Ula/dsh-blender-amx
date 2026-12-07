/**
 * Session layer: attach to a running dsh-Blender-Amx add-on, or launch Blender with
 * a bootstrap script that starts it, then speak the protocol.
 */

import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { DEFAULT_HOST, DEFAULT_PORT, ProtocolError, formatError } from './protocol.mjs';
import { CoreTransport } from './transport.mjs';
import { discover } from './discovery.mjs';
import { stateDir } from './brand.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
export const PACKAGE_ROOT = path.resolve(HERE, '..');
export const ADDON_DIR = path.join(PACKAGE_ROOT, 'addon');
export const BOOTSTRAP_FILE = path.join(ADDON_DIR, 'bootstrap.py');

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function killTree(pid) {
  if (!pid) return;
  if (process.platform === 'win32') {
    spawn('taskkill', ['/PID', String(pid), '/T', '/F'], { stdio: 'ignore', windowsHide: true });
    return;
  }
  try {
    process.kill(-pid, 'SIGKILL');
  } catch {
    try { process.kill(pid, 'SIGKILL'); } catch { /* already gone */ }
  }
}

export class BlenderSession {
  constructor(options = {}) {
    this.host = options.host || DEFAULT_HOST;
    this.port = Number(options.port || DEFAULT_PORT);
    this.token = options.token || '';
    this.logDir = stateDir({ logDir: options.logDir });
    this.transport = null;
    this.child = null;
    this.bootLog = null;
    this.proc = null;
    this.helloResult = null;
    this.lastError = null;
  }

  get connected() {
    return Boolean(this.transport) && this.transport.state === 'open';
  }

  get pid() {
    return this.child ? this.child.pid : this.proc ? this.proc.pid : null;
  }

  /** Connect to an already-running add-on server. */
  async attach({ connectTimeoutMs = 5000 } = {}) {
    const transport = new CoreTransport({
      host: this.host,
      port: this.port,
      connectTimeoutMs,
      requestTimeoutMs: 30000,
    });
    await transport.connect();
    this.transport = transport;
    try {
      this.helloResult = await transport.request('hello', { token: this.token, client: { name: 'dsh-blender-amx-node', version: '0.1.0' } }, { timeoutMs: 10000 });
      return this.helloResult;
    } catch (error) {
      this.lastError = formatError(error);
      await this.close();
      throw error;
    }
  }

  /**
   * Launch Blender GUI with the add-on bootstrap, then attach.
   * @param {{blenderExe?: string, timeoutMs?: number, args?: string[], env?: object}} options
   */
  async launch(options = {}) {
    const discovery = options.blenderExe ? { ok: true, blenderExe: options.blenderExe } : discover({ explicit: options.blenderExe });
    if (!discovery.ok) {
      throw new ProtocolError(discovery.error || 'Blender installation not found', 'NO_BLENDER');
    }
    if (!fs.existsSync(BOOTSTRAP_FILE)) {
      throw new ProtocolError(`bootstrap script missing at ${BOOTSTRAP_FILE}`, 'NO_BOOTSTRAP');
    }
    fs.mkdirSync(this.logDir, { recursive: true });
    const logPath = path.join(this.logDir, `blender-${Date.now()}.log`);
    const out = fs.createWriteStream(logPath, { flags: 'a' });
    this.bootLog = logPath;
    const env = {
      ...process.env,
      AMX_PORT: String(this.port),
      AMX_TOKEN: this.token || '',
      ...(options.env || {}),
    };
    const args = [
      '--factory-startup',
      ...(options.args || []),
      '--python',
      BOOTSTRAP_FILE,
    ];
    this.child = spawn(discovery.blenderExe, args, {
      env,
      stdio: ['ignore', 'pipe', 'pipe'],
      windowsHide: false,
    });
    this.child.stdout.pipe(out);
    this.child.stderr.pipe(out);
    this.child.on('exit', (code, signal) => {
      out.write(`\n[dsh-blender-amx] blender exited code=${code} signal=${signal}\n`);
      out.end();
      this.child = null;
    });
    const timeoutMs = options.timeoutMs ?? 90000;
    const deadline = Date.now() + timeoutMs;
    let lastError = null;
    while (Date.now() < deadline) {
      if (!this.child) {
        throw new ProtocolError(`Blender exited before the add-on became ready; see ${logPath}`, 'BLENDER_EXITED');
      }
      try {
        return await this.attach({ connectTimeoutMs: 1500 });
      } catch (error) {
        lastError = error;
        await sleep(400);
      }
    }
    throw new ProtocolError(`add-on did not become ready within ${timeoutMs}ms: ${lastError ? lastError.message : 'timeout'}; see ${logPath}`, 'READY_TIMEOUT');
  }

  async ensure(options = {}) {
    if (this.connected) return this.helloResult;
    try {
      return await this.attach({ connectTimeoutMs: 1500 });
    } catch {
      return this.launch(options);
    }
  }

  request(op, args = {}, options) {
    if (!this.connected) {
      return Promise.reject(new ProtocolError('not connected to a dsh-Blender-Amx add-on', 'NOT_CONNECTED'));
    }
    return this.transport.request(op, args, options);
  }

  async info() {
    const result = await this.request('info', {}, { timeoutMs: 15000 });
    this.proc = result.server || null;
    return result;
  }

  async status() {
    try {
      const result = await this.request('status', {}, { timeoutMs: 15000 });
      return { ok: true, connected: true, ...result };
    } catch (error) {
      return { ok: false, connected: false, error: formatError(error) };
    }
  }

  async hello() {
    this.helloResult = await this.request('hello', { token: this.token, client: { name: 'dsh-blender-amx-node', version: '0.1.0' } }, { timeoutMs: 10000 });
    return this.helloResult;
  }

  async exec(code, { persistent = true, timeoutMs = 60000 } = {}) {
    const result = await this.request('exec', { code, persistent }, { timeoutMs });
    if (result && result.ok === false) {
      const error = new ProtocolError(result.error && result.error.message ? result.error.message : 'exec failed', 'EXEC_ERROR');
      error.remote = result;
      throw error;
    }
    return result;
  }

  async capture({ mode = 'auto', maxBytes = 4 * 1024 * 1024, timeoutMs = 120000 } = {}) {
    const result = await this.request('capture', { mode, maxBytes }, { timeoutMs });
    return { ...result, buffer: Buffer.from(result.base64 || '', 'base64') };
  }

  async pause(reason = 'paused by client') {
    return this.request('pause', { reason });
  }

  async resume() {
    return this.request('resume', {});
  }

  async close({ killProcess = false } = {}) {
    try {
      if (this.transport) await this.transport.close();
    } finally {
      this.transport = null;
    }
    if (killProcess && this.child) killTree(this.child.pid);
    if (killProcess) this.child = null;
  }
}

export function createSession(options = {}) {
  return new BlenderSession(options);
}
