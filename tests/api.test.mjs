/**
 * HTTP surface test for the panel/console API and the console page.
 *
 * No sockets and no child processes: the handlers are driven with recording
 * request/response stand-ins, so this runs in restricted environments where
 * spawning is denied. What is pinned here is the contract the client half and
 * the console page rely on — paths, shapes, status codes.
 */

import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

import { createApi, API_PREFIX } from '../adapter/api.mjs';
import { createConsole, CONSOLE_PATH } from '../adapter/console.mjs';

function makeReq(method, url, body) {
  const req = new EventEmitter();
  req.method = method;
  req.url = url;
  setImmediate(() => {
    if (body !== undefined) req.emit('data', Buffer.from(JSON.stringify(body)));
    req.emit('end');
  });
  return req;
}

function makeRes() {
  const chunks = [];
  const res = {
    statusCode: 0,
    headers: {},
    writeHead(status, headers) {
      res.statusCode = status;
      res.headers = headers || {};
    },
    end(chunk) {
      if (chunk) chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(String(chunk)));
    },
    get text() {
      return Buffer.concat(chunks).toString('utf8');
    },
    get json() {
      return JSON.parse(res.text);
    },
  };
  return res;
}

async function call(handler, method, url, body) {
  const res = makeRes();
  await handler(makeReq(method, url, body), res);
  return res;
}

const calls = [];
const coreStub = {
  opsCatalog: async (args) => ({ families: [{ family: 'qc', total: 16, implemented: 0 }], args }),
  opsHelp: async (args) => ({ op: args.op || null, family: args.family || null, usage: 'qc_mesh_check(mesh)' }),
  capture: async () => ({ base64: 'iVBORw0KGgo=', mimeType: 'image/png', bytes: 8, width: 64, height: 64, mode: 'window', elapsedMs: 12 }),
  exec: async (code) => ({ result: `ran:${code}`, elapsedMs: 3 }),
  opsCall: async (op, args, options) => {
    calls.push({ op, args, options });
    return { op, args, ok: true };
  },
  jobStart: async (spec) => ({ id: 'job-1', ...spec }),
  jobGet: (id) => ({ id, state: 'done' }),
  jobList: () => [{ id: 'job-1', state: 'done' }],
};

const connection = {
  core: coreStub,
  ensure: async () => ({ connected: true }),
  status: async () => ({ connected: true, host: '127.0.0.1', port: 9876 }),
};

const logPath = path.join(os.tmpdir(), `dsh-blender-amx-api-test-${process.pid}.log`);
fs.writeFileSync(logPath, ['line-1', 'line-2', 'line-3'].join('\n'));

const api = createApi({
  connection,
  logPath,
  snapshot: () => ({ name: 'dsh-blender-amx', namespace: 'blender_', engineVersion: '1.1.0', license: { ok: true, mode: 'dev' }, skill: 'dsh-blender-amx' }),
});

// ---- status ----------------------------------------------------------------
const status = await call(api, 'GET', `${API_PREFIX}/status`);
assert.equal(status.statusCode, 200);
assert.equal(status.json.ok, true);
assert.equal(status.json.namespace, 'blender_');
assert.equal(status.json.skill, 'dsh-blender-amx');
assert.equal(status.json.status.connected, true);

// ---- log tail --------------------------------------------------------------
const log = await call(api, 'GET', `${API_PREFIX}/log?lines=2`);
assert.equal(log.statusCode, 200);
assert.deepEqual(log.json.lines, ['line-2', 'line-3']);

// ---- catalog ---------------------------------------------------------------
const ops = await call(api, 'GET', `${API_PREFIX}/ops?family=qc`);
assert.equal(ops.statusCode, 200);
assert.equal(ops.json.catalog.args.family, 'qc');

const help = await call(api, 'GET', `${API_PREFIX}/help?op=qc_mesh_check`);
assert.equal(help.statusCode, 200);
assert.equal(help.json.help.op, 'qc_mesh_check');

const helpMissing = await call(api, 'GET', `${API_PREFIX}/help`);
assert.equal(helpMissing.statusCode, 400);
assert.equal(helpMissing.json.error.code, 'BAD_ARGS');

// ---- capture ---------------------------------------------------------------
const see = await call(api, 'POST', `${API_PREFIX}/see`, { mode: 'auto' });
assert.equal(see.statusCode, 200);
assert.equal(see.json.image.mimeType, 'image/png');
assert.equal(see.json.image.data, 'iVBORw0KGgo=');
assert.equal(see.json.meta.width, 64);

// ---- code execution --------------------------------------------------------
const run = await call(api, 'POST', `${API_PREFIX}/run`, { code: 'x = 1' });
assert.equal(run.statusCode, 200);
assert.equal(run.json.result.result, 'ran:x = 1');

const runEmpty = await call(api, 'POST', `${API_PREFIX}/run`, { code: '   ' });
assert.equal(runEmpty.statusCode, 400);

// ---- contract op -----------------------------------------------------------
const opCall = await call(api, 'POST', `${API_PREFIX}/call`, { op: 'qc_mesh_check', args: { mesh: 'Body' } });
assert.equal(opCall.statusCode, 200);
assert.equal(opCall.json.result.ok, true);
assert.deepEqual(calls.at(-1), { op: 'qc_mesh_check', args: { mesh: 'Body' }, options: { holder: 'panel', forceLease: false } });

const opMissing = await call(api, 'POST', `${API_PREFIX}/call`, {});
assert.equal(opMissing.statusCode, 400);
assert.equal(opMissing.json.error.code, 'BAD_ARGS');

// ---- jobs ------------------------------------------------------------------
const jobStart = await call(api, 'POST', `${API_PREFIX}/jobs`, { code: 'y=2', title: 'batch' });
assert.equal(jobStart.statusCode, 200);
assert.equal(jobStart.json.job.id, 'job-1');
const jobGet = await call(api, 'GET', `${API_PREFIX}/jobs?id=job-1`);
assert.equal(jobGet.json.jobs.state, 'done');

// ---- unknown route ---------------------------------------------------------
const unknown = await call(api, 'GET', `${API_PREFIX}/nope`);
assert.equal(unknown.statusCode, 404);
assert.equal(unknown.json.ok, false);

// ---- failure shape: no session --------------------------------------------
const failing = createApi({
  connection: {
    core: coreStub,
    ensure: async () => {
      throw Object.assign(new Error('no Blender session'), { code: 'NO_SESSION' });
    },
    status: async () => ({ connected: false }),
  },
  logPath,
  snapshot: () => ({ name: 'dsh-blender-amx' }),
});
const noSession = await call(failing, 'GET', `${API_PREFIX}/ops`);
assert.equal(noSession.statusCode, 503);
assert.equal(noSession.json.error.code, 'NO_SESSION');

// ---- console page ----------------------------------------------------------
const consoleHandler = createConsole();
const page = await call(consoleHandler, 'GET', CONSOLE_PATH);
assert.equal(page.statusCode, 200);
assert.match(page.headers['content-type'], /text\/html/);
assert.ok(page.text.includes('dsh-Blender-Amx 控制台'));
assert.ok(page.text.includes('/amx/api'), 'console must point at the same API');
assert.ok(page.text.includes('id="see"'), 'console should expose a capture button');

const pageSlash = await call(consoleHandler, 'GET', `${CONSOLE_PATH}/`);
assert.equal(pageSlash.statusCode, 200, 'trailing slash should still serve the page');

const missing = await call(consoleHandler, 'GET', '/elsewhere');
assert.equal(missing.statusCode, 404);

fs.unlinkSync(logPath);
console.log('api.test.mjs ok — status/log/ops/help/see/run/call/jobs/console/no-session');
