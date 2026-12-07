/**
 * P3 real-headless integration test.
 *
 * Spawns a real Blender with `-b` through the engine's worker path (no GUI), so
 * it is safe to run in CI-ish environments. Skips cleanly when Blender cannot be
 * discovered.
 *
 * Run manually: node tests/headless.test.mjs   (or npm run test:headless)
 */

import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

import { createAmxEngine } from '../core/index.mjs';

const logDir = fs.mkdtempSync(path.join(os.tmpdir(), 'dsh-blender-amx-headless-'));
const core = createAmxEngine({ logDir });

let passed = 0;
const failures = [];
async function check(name, fn) {
  try {
    await fn();
    passed += 1;
    console.log(`[PASS] ${name}`);
  } catch (error) {
    failures.push({ name, error });
    console.log(`[FAIL] ${name}\n  ${error && error.message}`);
  }
}

async function main() {
  const discovery = core.discover({ probeVersion: true });
  if (!discovery.ok) {
    console.log(`SKIP: no Blender found (${discovery.error || 'unknown'})`);
    process.exit(0);
  }
  console.log(`Using Blender ${discovery.version}: ${discovery.blenderExe}`);

  await check('headlessRun builds a scene and renders a frame', async () => {
    const code = [
      'import bpy',
      'bpy.ops.mesh.primitive_uv_sphere_add(location=(0, 0, 0))',
      'bpy.ops.object.shade_smooth()',
      'result = len(bpy.data.objects)',
    ].join('\n');
    const started = Date.now();
    const run = await core.headlessRun({ code, capture: true, timeoutMs: 180000 });
    const elapsed = Date.now() - started;
    assert.equal(run.ok, true);
    assert.equal(run.exec.result, '4');
    assert.equal(run.capture.ok, true);
    assert.ok(run.capture.bytes > 10000, `expected a real render, got ${run.capture.bytes} bytes`);
    assert.equal(run.capture.method, 'render');
    console.log(`  one-shot: ${elapsed}ms, capture ${run.capture.bytes}B`);
  });

  await check('jobStart records a durable headless job', async () => {
    const job = await core.jobStart({ code: 'result = "job-ok"', title: 'headless smoke' });
    const started = Date.now();
    for (;;) {
      const current = core.jobGet(job.id);
      if (current && ['succeeded', 'failed', 'interrupted'].includes(current.state)) {
        assert.equal(current.state, 'succeeded');
        assert.equal(current.result.exec.result, "'job-ok'");
        console.log(`  job ${job.id}: ${Date.now() - started}ms`);
        break;
      }
      if (Date.now() - started > 180000) throw new Error('job did not finish in 180s');
      await new Promise((resolve) => setTimeout(resolve, 500));
    }
  });

  await check('workerTxn produces a .blend checkpoint on disk', async () => {
    const begun = await core.workerTxn('begin', { name: 'headless-checkpoint' });
    assert.equal(begun.ok, true);
    const file = path.join(logDir, 'txn', 'headless-checkpoint.blend');
    assert.ok(fs.existsSync(file), `checkpoint missing: ${file}`);
    assert.ok(fs.statSync(file).size > 10000);
  });

  await core.closeWorker({ kill: true }).catch(() => {});
  console.log(failures.length ? `\nHEADLESS TESTS FAILED (${failures.length})` : '\nALL PASS');
  process.exit(failures.length ? 1 : 0);
}

main().catch((error) => {
  console.error('headless test harness error:', error);
  process.exit(1);
});
