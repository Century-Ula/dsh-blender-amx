/**
 * Regression test for the contract-op path (rt_plan).
 *
 * `requireCore()` returns the *error* when the engine is missing and `null` when
 * it is present. rt_plan used to invert that check, so every catalog/help/op call
 * answered "contractLayer: unavailable (dsh-Blender-Amx engine not attached)" while
 * the engine was in fact attached — the whole 217-op contract was unreachable
 * from the tool surface. This pins the correct behaviour with a stub core.
 */

import assert from 'node:assert/strict';

import { createToolDefinitions } from '../adapter/tools.mjs';

const calls = [];
const core = {
  logDir: '.',
  async opsCatalog(options) {
    calls.push(['catalog', options && options.family]);
    return { text: `CATALOG:${options && options.family}` };
  },
  async opsHelp(options) {
    calls.push(['help', options && options.op]);
    return { text: `HELP:${options && options.op}` };
  },
  async opsCall(op, args, options) {
    calls.push(['call', op, args, options]);
    return { ok: true, op, result: { stub: true } };
  },
};

const definitions = createToolDefinitions({
  ensureSession: async () => ({}),
  core,
  namespace: 't_',
  workDir: '.',
});
const plan = definitions.find((item) => item.name === 't_rt_plan');
assert.ok(plan, 'rt_plan definition missing');

const flatten = (value) => JSON.stringify(value);

const catalog = await plan.execute({ op: 'catalog', family: 'gate' });
assert.ok(flatten(catalog).includes('CATALOG:gate'), `rt_plan catalog must reach the core, got ${flatten(catalog)}`);
assert.ok(!flatten(catalog).includes('unavailable'), 'rt_plan must not report the contract layer unavailable while the engine is attached');

const help = await plan.execute({ op: 'help', args: { op: 'audit_mesh' } });
assert.ok(flatten(help).includes('HELP:audit_mesh'), `rt_plan help must reach the core, got ${flatten(help)}`);

const call = await plan.execute({ op: 'gate_preflight', args: { files: ['a.glb'] }, holder: 'qa', force: true });
assert.ok(flatten(call).includes('gate_preflight'), `rt_plan op call must reach the core, got ${flatten(call)}`);
const [kind, op, args, options] = calls.at(-1);
assert.deepEqual(kind, 'call');
assert.equal(op, 'gate_preflight');
assert.deepEqual(args, { files: ['a.glb'] });
assert.equal(options.holder, 'qa');
assert.equal(options.forceLease, true);

// Without a core the tool must say so, in one clear message, and not crash.
const bare = createToolDefinitions({ ensureSession: async () => ({}), namespace: 't_', workDir: '.' });
const barePlan = bare.find((item) => item.name === 't_rt_plan');
const unavailable = await barePlan.execute({ op: 'catalog' });
assert.ok(flatten(unavailable).includes('NOT_AVAILABLE'), `expected NOT_AVAILABLE, got ${flatten(unavailable)}`);

console.log(`rtplan.test.mjs ok — ${calls.length} core calls routed, missing-core guard intact`);
