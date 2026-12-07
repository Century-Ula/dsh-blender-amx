/**
 * P3 tests: headless worker, job ledger, transactions and the seven adapter
 * tools that used to answer NOT_IN_CORE.
 *
 * Everything is offline: the worker is tests/fixture/fake-worker.mjs, spawned
 * through the engine's `workerCommand` test hook.
 */

import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { createAmxEngine } from '../core/index.mjs';
import { JobStore } from '../core/jobs.mjs';
import { createToolDefinitions } from '../adapter/tools.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const FAKE_WORKER = path.join(HERE, 'fixture', 'fake-worker.mjs');

let passed = 0;
const failures = [];
function check(name, fn) {
  return Promise.resolve()
    .then(fn)
    .then(() => { passed += 1; console.log(`[PASS] ${name}`); })
    .catch((error) => { failures.push({ name, error }); console.log(`[FAIL] ${name}\n  ${error && error.message}`); });
}

function tempDir(tag) {
  return fs.mkdtempSync(path.join(os.tmpdir(), `dsh-blender-amx-${tag}-`));
}

function coreWithWorker(tag, env = {}) {
  const logDir = tempDir(tag);
  const core = createAmxEngine({
    logDir,
    workerCommand: {
      command: process.execPath,
      args: [FAKE_WORKER],
      env: { ...env },
    },
  });
  return { core, logDir };
}

async function waitFor(fn, timeoutMs = 15000, intervalMs = 100) {
  const started = Date.now();
  for (;;) {
    const value = await fn();
    if (value) return value;
    if (Date.now() - started > timeoutMs) throw new Error('timed out waiting for condition');
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
}

async function main() {
  await check('headlessRun executes code in a one-shot worker', async () => {
    const { core } = coreWithWorker('headless');
    try {
      const run = await core.headlessRun({ code: 'result = 6 * 7' });
      assert.equal(run.ok, true);
      assert.equal(run.exec.result, '42');
      assert.equal(run.worker.state, 'running');
    } finally {
      await core.closeWorker({ kill: true });
    }
  });

  await check('headlessRun captures a rendered frame', async () => {
    const { core } = coreWithWorker('capture');
    try {
      const run = await core.headlessRun({ code: 'result = 1', capture: true });
      assert.equal(run.capture.ok, true);
      assert.equal(run.capture.method, 'render');
      assert.ok(run.capture.base64.length > 10);
    } finally {
      await core.closeWorker({ kill: true });
    }
  });

  await check('persistent worker keeps a kernel across calls', async () => {
    const { core } = coreWithWorker('kernel');
    try {
      const worker = await core.openWorker({});
      const first = await worker.exec('result = 41');
      const second = await worker.exec('result = 42');
      assert.equal(first.result, '41');
      assert.equal(second.result, '42');
      const captured = await worker.capture({ mode: 'render' });
      assert.equal(captured.bytes, 68);
    } finally {
      await core.closeWorker({ kill: true });
    }
  });

  await check('worker reports EXEC_ERROR for failing code', async () => {
    const { core } = coreWithWorker('error');
    try {
      const worker = await core.openWorker({});
      await assert.rejects(() => worker.exec('raise RuntimeError("boom")'), /simulated traceback/);
    } finally {
      await core.closeWorker({ kill: true });
    }
  });

  await check('jobStart runs a job to succeeded and persists it', async () => {
    const { core, logDir } = coreWithWorker('job');
    try {
      const job = await core.jobStart({ code: 'result = 7', title: 'unit job' });
      assert.ok(['queued', 'running'].includes(job.state));
      const done = await waitFor(() => {
        const current = core.jobGet(job.id);
        return current && ['succeeded', 'failed'].includes(current.state) ? current : null;
      });
      assert.equal(done.state, 'succeeded');
      assert.equal(done.result.exec.result, '7');
      assert.ok(fs.existsSync(path.join(logDir, 'jobs', `${job.id}.json`)));
      const listed = core.jobList({ limit: 5 });
      assert.equal(listed[0].id, job.id);
    } finally {
      await core.closeWorker({ kill: true });
    }
  });

  await check('job failure is recorded with an error code', async () => {
    const { core } = coreWithWorker('jobfail');
    try {
      const job = await core.jobStart({ code: 'raise RuntimeError("nope")' });
      const failed = await waitFor(() => {
        const current = core.jobGet(job.id);
        return current && current.state === 'failed' ? current : null;
      });
      assert.equal(failed.error.code, 'EXEC_ERROR');
    } finally {
      await core.closeWorker({ kill: true });
    }
  });

  await check('JobStore marks unfinished jobs interrupted after a restart', async () => {
    const dir = tempDir('ledger');
    const first = new JobStore({ dir });
    const job = first.create({ code: 'result = 1' });
    first.markRunning(job.id);
    const second = new JobStore({ dir });
    const recovered = second.get(job.id);
    assert.equal(recovered.state, 'interrupted');
    assert.equal(recovered.error.code, 'ENGINE_RESTARTED');
  });

  await check('workerTxn saves and restores a checkpoint', async () => {
    const { core, logDir } = coreWithWorker('txn');
    try {
      const begun = await core.workerTxn('begin', { name: 'checkpoint-1' });
      assert.equal(begun.ok, true);
      assert.match(String(begun.result), /checkpoint-1\.blend/);
      const restored = await core.workerTxn('restore', { name: 'checkpoint-1' });
      assert.equal(restored.ok, true);
    } finally {
      await core.closeWorker({ kill: true });
    }
  });

  await check('adapter rt_headless / rt_worker / rt_job / rt_txn / rt_preset work', async () => {
    const { core, logDir } = coreWithWorker('adapter');
    const tools = createToolDefinitions({
      ensureSession: async () => { throw new Error('session must not be needed by P3 tools'); },
      core,
      namespace: 'p3_',
      workDir: tempDir('shots'),
    });
    const byName = Object.fromEntries(tools.map((tool) => [tool.name, tool]));
    const call = async (suffix, args) => {
      const value = await byName[`p3_${suffix}`].execute(args, {});
      return value.content;
    };
    try {
      const headless = await call('rt_headless', { code: 'result = 42' });
      assert.match(headless[0].text, /"result": "42"/);

      const worker = await call('rt_worker', { op: 'exec', code: 'result = 9' });
      assert.match(worker[0].text, /"result": "9"/);
      const status = await call('rt_worker', { op: 'status' });
      assert.match(status[0].text, /"ready"/);

      const started = await call('rt_job', { op: 'start', code: 'result = 5' });
      const jobId = JSON.parse(started[0].text).job.id;
      const finished = await waitFor(async () => {
        const listed = JSON.parse((await call('rt_job', { op: 'get', id: jobId }))[0].text);
        return listed.job && listed.job.state === 'succeeded' ? listed.job : null;
      });
      assert.equal(finished.result.exec.result, '5');

      const txn = await call('rt_txn', { op: 'begin', name: 'p3' });
      assert.match(txn[0].text, /"ok": true/);
      const txnList = await call('rt_txn', { op: 'list' });
      assert.match(txnList[0].text, /"ok": true/);

      const saved = await call('rt_preset', { op: 'save', name: 'hello', code: 'result = 1 + 1' });
      assert.match(saved[0].text, /"saved": "hello"/);
      const presets = await call('rt_preset', { op: 'list' });
      assert.match(presets[0].text, /hello/);
      assert.ok(fs.existsSync(path.join(logDir, 'presets', 'presets.json')));
    } finally {
      await core.closeWorker({ kill: true });
    }
  });

  await check('adapter rt_watch / rt_loop use the session primitives', async () => {
    const shots = tempDir('watch');
    let captures = 0;
    const fakeSession = {
      async capture() {
        captures += 1;
        return { bytes: 68, method: 'render', mimeType: 'image/png', base64: 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==' };
      },
      async exec(code) { return { ok: true, result: code.includes('2 + 2') ? '4' : 'None', stdout: '' }; },
    };
    const tools = createToolDefinitions({
      ensureSession: async () => fakeSession,
      core: null,
      namespace: 'p3_',
      workDir: shots,
    });
    const byName = Object.fromEntries(tools.map((tool) => [tool.name, tool]));
    const watch = await byName.p3_rt_watch.execute({ count: 2, interval_ms: 50 }, {});
    assert.equal(captures, 2);
    assert.match(watch.content[0].text, /"frames"/);
    assert.equal(watch.content[1].type, 'image');

    const loop = await byName.p3_rt_loop.execute({ steps: [{ code: 'result = 2 + 2' }], times: 2 }, {});
    const parsed = JSON.parse(loop.content[0].text);
    assert.equal(parsed.rounds, 2);
    assert.equal(parsed.results.length, 2);
    assert.equal(parsed.results[0].result, '4');
  });

  console.log(failures.length ? `\nP3 TESTS FAILED (${failures.length})` : '\nALL PASS');
  process.exit(failures.length ? 1 : 0);
}

main().catch((error) => {
  console.error('P3 test harness error:', error);
  process.exit(1);
});
