/**
 * TCP transport for the dsh-Blender-Amx protocol.
 *
 * One socket, one in-flight request map, per-request timeouts. No reconnection
 * magic here: the session layer owns lifecycle and retries.
 */

import net from 'node:net';
import { EventEmitter } from 'node:events';
import { DEFAULT_HOST, DEFAULT_PORT, FrameReader, ProtocolError, encodeRequest, formatError, parseResponse } from './protocol.mjs';

export class CoreTransport extends EventEmitter {
  constructor({ host = DEFAULT_HOST, port = DEFAULT_PORT, connectTimeoutMs = 5000, requestTimeoutMs = 30000 } = {}) {
    super();
    this.host = host;
    this.port = Number(port);
    this.connectTimeoutMs = connectTimeoutMs;
    this.requestTimeoutMs = requestTimeoutMs;
    this.state = 'idle';
    this.socket = null;
    this.nextId = 1;
    this.pending = new Map();
    this.reader = null;
    this.lastError = null;
  }

  connect() {
    if (this.state === 'open') return Promise.resolve(this);
    if (this.state === 'connecting') {
      return new Promise((resolve, reject) => {
        const done = (error) => {
          this.off('open', onOpen);
          this.off('error', onError);
          if (error) reject(error); else resolve(this);
        };
        const onOpen = () => done(null);
        const onError = (error) => done(error);
        this.once('open', onOpen);
        this.once('error', onError);
      });
    }
    this.state = 'connecting';
    return new Promise((resolve, reject) => {
      const socket = net.createConnection({ host: this.host, port: this.port });
      this.socket = socket;
      let settled = false;
      const settle = (error) => {
        if (settled) return;
        settled = true;
        if (error) {
          this.state = 'closed';
          this.lastError = formatError(error);
          this.#failAll(error);
          try { socket.destroy(); } catch { /* ignore */ }
          reject(error);
          return;
        }
        this.state = 'open';
        this.lastError = null;
        this.reader = new FrameReader((message) => this.#onFrame(message));
        socket.on('data', (chunk) => {
          try {
            this.reader.push(chunk);
          } catch (error) {
            this.lastError = formatError(error);
            this.emit('error', error);
            this.#failAll(error);
            this.#shutdownSocket();
          }
        });
        resolve(this);
      };
      const timer = setTimeout(() => {
        settle(new ProtocolError(`connect to ${this.host}:${this.port} timed out after ${this.connectTimeoutMs}ms`, 'CONNECT_TIMEOUT'));
      }, this.connectTimeoutMs);
      socket.once('connect', () => {
        clearTimeout(timer);
        socket.setNoDelay(true);
        settle(null);
      });
      socket.once('error', (error) => {
        clearTimeout(timer);
        settle(error);
      });
      socket.on('close', () => {
        clearTimeout(timer);
        if (this.state === 'open') {
          this.state = 'closed';
          this.emit('close');
        }
        this.#failAll(new ProtocolError('connection closed', 'CONNECTION_CLOSED'));
      });
    });
  }

  #failAll(error) {
    for (const [, entry] of this.pending) {
      clearTimeout(entry.timer);
      entry.reject(error);
    }
    this.pending.clear();
  }

  #shutdownSocket() {
    const socket = this.socket;
    this.socket = null;
    this.state = 'closed';
    if (socket) {
      try { socket.destroy(); } catch { /* ignore */ }
    }
  }

  #onFrame(message) {
    const entry = this.pending.get(message.id);
    if (!entry) {
      this.emit('orphan', message);
      return;
    }
    this.pending.delete(message.id);
    clearTimeout(entry.timer);
    try {
      entry.resolve(parseResponse(message, entry.id));
    } catch (error) {
      entry.reject(error);
    }
  }

  request(op, args = {}, { timeoutMs = this.requestTimeoutMs } = {}) {
    if (this.state !== 'open') {
      return Promise.reject(new ProtocolError(`transport is ${this.state}, not open`, 'NOT_CONNECTED'));
    }
    const id = String(this.nextId++);
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new ProtocolError(`op '${op}' timed out after ${timeoutMs}ms`, 'REQUEST_TIMEOUT'));
      }, timeoutMs);
      this.pending.set(id, { id, resolve, reject, timer });
      try {
        this.socket.write(encodeRequest(id, op, args));
      } catch (error) {
        clearTimeout(timer);
        this.pending.delete(id);
        reject(error);
      }
    });
  }

  async close() {
    this.#failAll(new ProtocolError('transport closed by client', 'CLOSED'));
    this.#shutdownSocket();
    this.removeAllListeners();
  }
}

export function connectTransport(options = {}) {
  const transport = new CoreTransport(options);
  return transport.connect();
}
