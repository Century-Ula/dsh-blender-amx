#!/usr/bin/env node
/**
 * Offline adapter tests: no Blender required. Exercises the DSH-facing tool
 * surface against the fake add-on, including registration, tool-name mapping,
 * capability gating and the version route.
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import path from 'node:path';
import os from 'node:os';
import { fileURLToPath } from 'node:url';

import { apply } from '../adapter/plugin.mjs';
import { TOOL_SUFFIXES } from '../adapter/tools.mjs';
import { VERSION } from '../core/index.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const FIXTURE = path.join(HERE, 'fixture', 'fake-addon.mjs');

function startFakeAddon() {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [FIXTURE], { env: { ...process.env, FAKE_PORT: '0' }, stdio: ['ignore', 'pipe', 'pipe'] });
    let buffer = '';
    const timer = setTimeout(() => { child.kill(); reject(new Error('fake addon did not start')); }, 8_000);
    child.stdout.on('data', (chunk) => {
      buffer += chunk.toString();
      const match = buffer.match(/FAKE_ADDON_PORT (\d+)/);
      if (!match) return;
      clearTimeout(timer);
      resolve({ child, port: Number(match[1]) });
    });
    child.stderr.on('data', () => {});
    child.on('error', reject);
  });
}

function createFakeContext() {
  const tools = new Map();
  const routes = [];
  const cleanups = [];
  const ctx = {
    logger: { info() {}, error() {} },
    tools: {
      register(definition) {
        tools.set(definition.name, definition);
        return () => tools.delete(definition.name);
      },
    },
    webServer: {
      register(route) {
        routes.push(route);
        return () => {
          const index = routes.indexOf(route);
          if (index >= 0) routes.splice(index, 1);
        };
      },
    },
    effect(fn) {
      const cleanup = fn();
      if (typeof cleanup === 'function') cleanups.push(cleanup);
    },
  };
  return { ctx, tools, routes, cleanups };
}

function textOf(result) {
  return (result.content || []).filter((item) => item.type === 'text').map((item) => item.text).join('\n');
}

function parseText(result) {
  return JSON.parse(textOf(result));
}

async function boot() {
  const fake = await startFakeAddon();
  const harness = createFakeContext();
  await apply(harness.ctx, {
    host: '127.0.0.1',
    port: fake.port,
    autoLaunch: false,
    namespace: 'blender_',
    workDir: path.join(os.tmpdir(), 'dsh-blender-amx-adapter-test'),
  });
  return { fake, ...harness };
}

const call = (env, suffix, args = {}) => env.tools.get(`blender_${suffix}`).execute(args, {});

test('adapter registers the full 15-tool surface with the configured prefix', async () => {
  const env = await boot();
  try {
    assert.equal(env.tools.size, 15);
    for (const suffix of TOOL_SUFFIXES) assert.ok(env.tools.has(`blender_${suffix}`), `missing blender_${suffix}`);
    assert.ok(env.routes.some((route) => route.path === '/amx-version'));
  } finally {
    env.cleanups.forEach((fn) => fn());
    env.fake.child.kill();
  }
});

test('viewport doctor proves a real round trip', async () => {
  const env = await boot();
  try {
    const result = parseText(await call(env, 'viewport', { op: 'doctor' }));
    assert.equal(result.ok, true);
    assert.equal(result.addon, 'dsh-blender-amx');
    assert.equal(result.roundTrip, '42');
  } finally {
    env.cleanups.forEach((fn) => fn());
    env.fake.child.kill();
  }
});

test('rt_see returns a saved file plus an image block', async () => {
  const env = await boot();
  try {
    const result = await call(env, 'rt_see', { mode: 'auto', from: '1,2,3' });
    const summary = parseText(result);
    assert.equal(summary.ok, true);
    assert.ok(summary.path.endsWith('.png'));
    assert.ok(summary.notes.includes('custom view (from/look_at) is not in P2 yet; default view returned'));
    const image = result.content.find((item) => item.type === 'image');
    assert.ok(image, 'image block missing');
    assert.equal(image.mimeType, 'image/png');
    assert.ok(image.data.length > 8);
  } finally {
    env.cleanups.forEach((fn) => fn());
    env.fake.child.kill();
  }
});

test('rt_do executes code through the persistent kernel', async () => {
  const env = await boot();
  try {
    const result = parseText(await call(env, 'rt_do', { code: 'result = 6 * 7' }));
    assert.equal(result.result, '42');
    const alias = parseText(await call(env, 'rt_do', { python: 'result = 1 + 1' }));
    assert.equal(alias.result, '42');
    const missing = await call(env, 'rt_do', {});
    assert.match(textOf(missing), /rt_do needs `code`/);
  } finally {
    env.cleanups.forEach((fn) => fn());
    env.fake.child.kill();
  }
});

test('rt_cmd maps core ops and rejects foreign command names', async () => {
  const env = await boot();
  try {
    const status = parseText(await call(env, 'rt_cmd', { command: 'status' }));
    assert.equal(status.server.running, true);
    const unsupported = await call(env, 'rt_cmd', { command: 'turn_into_pancake' });
    assert.match(textOf(unsupported), /^\[UNSUPPORTED_COMMAND\]/);
    const inline = parseText(await call(env, 'rt_cmd', { code: 'result = 6 * 7' }));
    assert.equal(inline.result, '42');
  } finally {
    env.cleanups.forEach((fn) => fn());
    env.fake.child.kill();
  }
});

test('rt_commands, rt_plan and rt_opt describe what is available', async () => {
  const env = await boot();
  try {
    const commands = parseText(await call(env, 'rt_commands'));
    assert.ok(commands.ops.includes('capture'));
    assert.ok(commands.tools.includes('blender_rt_see'));

    const plan = parseText(await call(env, 'rt_plan', { op: 'capabilities' }));
    assert.ok(plan.working.length >= 5);
    assert.ok(plan.working.some((item) => item.includes('rt_headless')));
    assert.ok(plan.notInCoreYet.customViews);

    const optimization = parseText(await call(env, 'rt_opt'));
    assert.equal(optimization.snapshot.scene.objects, 3);
    assert.ok(optimization.suggestions.length >= 2);

    const perf = parseText(await call(env, 'rt_perf', { rounds: 1 }));
    assert.equal(perf.samples.length, 3);
    assert.ok(perf.samples.every((sample) => sample.ms >= 0));
  } finally {
    env.cleanups.forEach((fn) => fn());
    env.fake.child.kill();
  }
});

test('advanced tools are registered and answer explicitly instead of pretending', async () => {
  const env = await boot();
  try {
    const tools = [...env.tools.keys()];
    for (const suffix of ['rt_headless', 'rt_worker', 'rt_watch', 'rt_loop', 'rt_job', 'rt_txn', 'rt_preset']) {
      assert.ok(tools.includes(`blender_${suffix}`), `${suffix} should be registered`);
    }
    // Safe probes only: tools that would spawn Blender or launch the GUI are
    // covered by tests/p3.test.mjs with a fake worker.
    const headless = textOf(await call(env, 'rt_headless', {}));
    assert.match(headless, /needs `code`/);
    const worker = parseText(await call(env, 'rt_worker', { op: 'status' }));
    assert.equal(worker.ok, true);
    const loop = textOf(await call(env, 'rt_loop', {}));
    assert.match(loop, /needs `steps`/);
    const jobs = parseText(await call(env, 'rt_job', { op: 'list' }));
    assert.ok(Array.isArray(jobs.jobs));
    const presets = parseText(await call(env, 'rt_preset', { op: 'list' }));
    assert.ok(Array.isArray(presets.presets));
  } finally {
    env.cleanups.forEach((fn) => fn());
    env.fake.child.kill();
  }
});

test('the version route answers before any tool call', async () => {
  const env = await boot();
  try {
    const route = env.routes.find((item) => item.path === '/amx-version');
    let body = '';
    const res = {
      writeHead() {},
      end(payload) { body += payload; },
    };
    await route.handler({}, res);
    const payload = JSON.parse(body);
    assert.equal(payload.plugin, 'dsh-blender-amx');
    assert.equal(payload.namespace, 'blender_');
    assert.equal(payload.adapterVersion, VERSION);
    assert.ok(payload.status);
  } finally {
    env.cleanups.forEach((fn) => fn());
    env.fake.child.kill();
  }
});
