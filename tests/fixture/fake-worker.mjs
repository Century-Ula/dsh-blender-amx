#!/usr/bin/env node
/**
 * Fake headless worker used by the P3 tests.
 *
 * Speaks the same line-JSON protocol as addon/headless_worker.py:
 *   stdout: {"v":1,"event":"ready","blender":{...}}
 *   stdin/stdout: {"v":1,"id":n,"op":"...","args":{...}} -> {"v":1,"id":n,"ok":true,"result":{...}}
 *
 * Env knobs:
 *   FAKE_WORKER_EXIT_ON_START=1   exit before ready (launch failure path)
 *   FAKE_WORKER_DELAY_MS=n        delay each response
 *   FAKE_WORKER_CRASH_ON_EXEC=1   exit(7) when exec is called
 */

import readline from 'node:readline';

const delayMs = Number(process.env.FAKE_WORKER_DELAY_MS || 0);
const crashOnExec = process.env.FAKE_WORKER_CRASH_ON_EXEC === '1';

// tiny transparent 1x1 PNG
const PNG_B64 = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==';

function send(payload) {
  process.stdout.write(`${JSON.stringify(payload)}\n`);
}

function ok(id, result) { send({ v: 1, id, ok: true, result }); }
function fail(id, code, message) { send({ v: 1, id, ok: false, error: { code, message } }); }

if (process.env.FAKE_WORKER_EXIT_ON_START === '1') {
  process.exit(3);
}

function handle(request) {
  const id = request.id;
  const op = request.op;
  const args = request.args || {};
  if (op === 'hello') {
    return ok(id, { addon: 'dsh-blender-amx', protocol: 1, addonVersion: '0.1.0', blender: { version: '5.1.2' }, scene: { name: 'Scene', objects: 3, mode: 'OBJECT' } });
  }
  if (op === 'ping') return ok(id, { pong: true, ts: Date.now() });
  if (op === 'info') return ok(id, { blender: { version: '5.1.2' }, scene: { name: 'Scene', objects: 3, mode: 'OBJECT' }, server: { running: true, port: 0 } });
  if (op === 'status') return ok(id, { running: true, port: 0, served: 1, clients: 0 });
  if (op === 'list_ops') return ok(id, { ops: ['hello', 'ping', 'info', 'exec', 'capture', 'pause', 'resume', 'status', 'list_ops'] });
  if (op === 'pause') return ok(id, { paused: true, reason: args.reason || '' });
  if (op === 'resume') return ok(id, { paused: false });
  if (op === 'exec') {
    if (crashOnExec) process.exit(7);
    const code = String(args.code || '');
    if (code.includes('raise ')) return fail(id, 'EXEC_ERROR', 'simulated traceback');
    const marker = code.match(/result\s*=\s*([^\n;]+)/);
    let result = 'None';
    if (marker) {
      try { result = String(Function('"use strict"; return (' + marker[1] + ')')()); } catch { result = marker[1].trim().replace(/['"]/g, ''); }
    }
    return ok(id, { result, stdout: '', stderr: '', executedMs: 1, persistent: Boolean(args.persistent) });
  }
  if (op === 'capture') {
    return ok(id, { method: 'render', mimeType: 'image/png', bytes: 68, base64: PNG_B64 });
  }
  return fail(id, 'UNKNOWN_OP', `unknown op '${op}'`);
}

send({ v: 1, event: 'ready', blender: { version: '5.1.2' }, protocol: 1 });

const rl = readline.createInterface({ input: process.stdin });
rl.on('line', (line) => {
  let request = null;
  try { request = JSON.parse(line); } catch { return; }
  const run = () => handle(request);
  if (delayMs > 0) setTimeout(run, delayMs); else run();
});
