#!/usr/bin/env node
/**
 * Real-Blender adapter smoke test: launches Blender once, then drives every
 * tool handler through the DSH-facing surface (plain descriptors, fake ctx).
 * Run manually - takes ~20-40s.
 */

import path from 'node:path';
import fs from 'node:fs';
import { fileURLToPath } from 'node:url';
import { apply } from '../adapter/plugin.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..');
const OUT_DIR = path.join(ROOT, '_tmp');
fs.mkdirSync(OUT_DIR, { recursive: true });

const tools = new Map();
const routes = [];
const cleanups = [];
const ctx = {
  logger: { info() {}, error() {} },
  tools: { register(definition) { tools.set(definition.name, definition); return () => tools.delete(definition.name); } },
  webServer: { registerRoute(route) { routes.push(route); return () => routes.splice(routes.indexOf(route), 1); } },
  effect(fn) { const cleanup = fn(); if (typeof cleanup === 'function') cleanups.push(cleanup); },
};

const results = [];
function record(name, ok, detail) {
  results.push({ name, ok, detail });
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail ? `  ${detail}` : ''}`);
}

function text(result) {
  return (result.content || []).filter((item) => item.type === 'text').map((item) => item.text).join('\n');
}

function json(result) {
  return JSON.parse(text(result));
}

async function call(suffix, args = {}) {
  const definition = tools.get(`blender_${suffix}`);
  if (!definition) throw new Error(`tool blender_${suffix} is not registered`);
  return definition.execute(args, {});
}

const started = Date.now();
let core = null;
try {
  await apply(ctx, {
    namespace: 'blender_',
    blenderExe: process.env.AMX_BLENDER || 'C:\\MS\\Blender 5.1\\blender.exe',
    autoLaunch: true,
    logDir: path.join(OUT_DIR, 'logs'),
    workDir: path.join(OUT_DIR, 'shots'),
  });
  record('registered tools', tools.size === 15, `${tools.size} tools`);

  const versionRoute = routes.find((route) => route.path === '/amx-version');
  record('version route registered', Boolean(versionRoute));

  const doctor = json(await call('viewport', { op: 'doctor' }));
  record('viewport doctor', doctor.ok === true, `addon=${doctor.addon} blender=${doctor.blender} roundTrip=${doctor.roundTrip}`);

  const see = await call('rt_see', {});
  const seeSummary = json(see);
  const image = see.content.find((item) => item.type === 'image');
  const shotPath = path.join(OUT_DIR, 'adapter-see.png');
  fs.writeFileSync(shotPath, Buffer.from(image.data, 'base64'));
  record('rt_see capture', Boolean(image) && seeSummary.bytes > 1000, `${seeSummary.bytes} bytes -> ${shotPath}`);

  const run = json(await call('rt_do', { code: [
    'import bpy',
    'bpy.ops.mesh.primitive_uv_sphere_add(location=(0, 0, 3))',
    'result = {"objects": len(bpy.data.objects), "name": bpy.context.object.name}',
  ].join('\n') }));
  record('rt_do mutates the scene', run.ok === true && run.result.includes('objects'), run.result);

  const readBack = json(await call('rt_do', { code: 'result = len(bpy.data.objects)' }));
  record('rt_do reads the same scene back', readBack.result === '4', `objects=${readBack.result}`);

  const status = json(await call('rt_cmd', { command: 'status' }));
  record('rt_cmd status', status.server.running === true, JSON.stringify(status.server));

  const commands = json(await call('rt_commands'));
  record('rt_commands', commands.tools.includes('blender_rt_do'), `${commands.ops.length} ops / ${commands.tools.length} tools`);

  const plan = json(await call('rt_plan', { op: 'capabilities' }));
  record('rt_plan', plan.working.length >= 5 && Boolean(plan.notInCoreYet.rt_job));

  const perf = json(await call('rt_perf', { rounds: 1 }));
  record('rt_perf', perf.samples.length === 3, perf.samples.map((sample) => `${sample.label}=${sample.ms}ms`).join(' '));

  const opt = json(await call('rt_opt'));
  record('rt_opt', opt.snapshot.scene.objects > 0 && opt.suggestions.length >= 2);

  const gated = text(await call('rt_headless', {}));
  record('rt_headless is gated', gated.includes('[NOT_IN_CORE]'));

  const closeResult = await core?.close?.();

  const versionBody = await new Promise((resolve) => {
    let body = '';
    versionRoute.handler({}, { writeHead() {}, end(payload) { body += payload; } }).then(() => resolve(body));
  });
  const version = JSON.parse(versionBody);
  record('version route JSON', version.plugin === 'dsh-blender-amx' && version.namespace === 'blender_');
} catch (error) {
  record('fatal', false, error && error.stack ? error.stack.split('\n')[0] : String(error));
  process.exitCode = 1;
} finally {
  for (const cleanup of cleanups.reverse()) {
    try { await cleanup(); } catch { /* ignore */ }
  }
  const seconds = ((Date.now() - started) / 1000).toFixed(1);
  const failed = results.filter((item) => !item.ok);
  console.log(`\n${failed.length === 0 ? 'ALL PASS' : `${failed.length} FAILED`} (${results.length} checks, ${seconds}s)`);
  if (failed.length > 0) process.exitCode = 1;
  setTimeout(() => process.exit(process.exitCode || 0), 250);
}
