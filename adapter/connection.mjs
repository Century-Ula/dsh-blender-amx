/**
 * Lazy connection manager for the adapter: attach to a running add-on, or launch
 * Blender when allowed. Keeps retry/backoff out of the tool handlers.
 */

import { createAmxEngine } from '../core/index.mjs';
import { formatError } from '../core/protocol.mjs';

export class CoreConnection {
  constructor(options = {}) {
    this.options = options;
    this.core = options.core || createAmxEngine({
      host: options.host,
      port: options.port,
      token: options.token,
      blenderExe: options.blenderExe,
      logDir: options.logDir,
    });
    this.autoLaunch = options.autoLaunch !== false;
    this.launchTimeoutMs = options.launchTimeoutMs || 120_000;
    this.lastError = null;
    this.starting = null;
  }

  get coreEngine() {
    return this.core;
  }

  get session() {
    return this.core.session;
  }

  get connected() {
    return this.core.session.connected;
  }

  /** Ensure a live session. Concurrent tool calls share a single attach/launch. */
  async ensure() {
    if (this.connected) return this.core.session;
    if (this.starting) return this.starting;
    this.starting = (async () => {
      try {
        await this.core.session.attach({ connectTimeoutMs: 2000 });
        this.lastError = null;
        return this.core.session;
      } catch (error) {
        this.lastError = formatError(error);
        if (!this.autoLaunch) throw error;
        await this.core.session.launch({ timeoutMs: this.launchTimeoutMs });
        this.lastError = null;
        return this.core.session;
      }
    })();
    try {
      return await this.starting;
    } finally {
      this.starting = null;
    }
  }

  async status() {
    const status = await this.core.session.status();
    return { ...status, autoLaunch: this.autoLaunch, lastError: this.lastError };
  }

  async close({ killProcess = false } = {}) {
    return this.core.session.close({ killProcess });
  }
}
