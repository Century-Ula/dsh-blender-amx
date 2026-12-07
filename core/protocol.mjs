/**
 * dsh-Blender-Amx wire protocol v1.
 *
 * Frame = one UTF-8 JSON object + "\n" over a loopback TCP stream:
 *   request  { v: 1, id, op, args }
 *   response { v: 1, id, ok, result | error: { code, message } }
 *
 * The parser is deliberately intolerant of stray bytes: a malformed frame is a
 * protocol error, not something to guess around. Line-based framing keeps the
 * add-on side trivial (no length prefixes to desync).
 */

export const PROTOCOL_VERSION = 1;
export const MAX_FRAME_BYTES = 8 * 1024 * 1024;
export const DEFAULT_HOST = '127.0.0.1';
export const DEFAULT_PORT = 9888;

export class ProtocolError extends Error {
  constructor(message, code = 'PROTOCOL_ERROR') {
    super(message);
    this.name = 'ProtocolError';
    this.code = code;
  }
}

export function encodeRequest(id, op, args = {}) {
  return Buffer.from(JSON.stringify({ v: PROTOCOL_VERSION, id, op, args }) + '\n', 'utf8');
}

/** Incremental newline-delimited JSON reader. */
export class FrameReader {
  constructor(onFrame, { maxBytes = MAX_FRAME_BYTES } = {}) {
    this.onFrame = onFrame;
    this.maxBytes = maxBytes;
    this.buffer = Buffer.alloc(0);
  }

  push(chunk) {
    this.buffer = this.buffer.length === 0 ? chunk : Buffer.concat([this.buffer, chunk]);
    if (this.buffer.length > this.maxBytes) {
      this.buffer = Buffer.alloc(0);
      throw new ProtocolError(`frame exceeds ${this.maxBytes} bytes`, 'FRAME_TOO_LARGE');
    }
    let index = this.buffer.indexOf(0x0a);
    while (index !== -1) {
      const line = this.buffer.subarray(0, index);
      this.buffer = this.buffer.subarray(index + 1);
      if (line.length > 0) this.#dispatch(line);
      index = this.buffer.indexOf(0x0a);
    }
  }

  #dispatch(line) {
    let message;
    try {
      message = JSON.parse(line.toString('utf8'));
    } catch {
      throw new ProtocolError('received a frame that is not valid JSON', 'BAD_JSON');
    }
    if (!message || typeof message !== 'object' || Array.isArray(message)) {
      throw new ProtocolError('frame must be a JSON object', 'BAD_ENVELOPE');
    }
    this.onFrame(message);
  }
}

export function parseResponse(message, expectedId) {
  if (message.id !== expectedId) {
    throw new ProtocolError(`response id ${message.id} does not match request ${expectedId}`, 'ID_MISMATCH');
  }
  if (message.ok === true) return message.result;
  const error = message.error || { code: 'REMOTE_ERROR', message: 'remote side returned ok:false without an error' };
  const err = new ProtocolError(error.message || String(error), error.code || 'REMOTE_ERROR');
  err.remote = error;
  throw err;
}

export function formatError(error) {
  if (!error) return { code: 'UNKNOWN', message: 'unknown error' };
  return {
    code: error.code || 'UNKNOWN',
    message: error.message || String(error),
    ...(error.remote && typeof error.remote === 'object' ? { remote: error.remote } : {}),
  };
}
