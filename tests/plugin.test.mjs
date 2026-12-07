/**
 * Host-half contract test.
 *
 * Runs `apply()` against a recording stand-in for the Cordis context, so the
 * registrations this plugin makes are pinned without starting a real host:
 *   - 15 tools under the configured namespace,
 *   - the version / API / console routes,
 *   - the bundled skill provider.
 *
 * The stand-in is deliberately dumb: if `apply` ever starts depending on some
 * undocumented ctx method, this test fails loudly instead of failing inside a
 * user's session with every tool gone.
 */

import assert from 'node:assert/strict';

const tools = new Map();
const routes = new Map();
const providers = [];
const effects = [];

const ctx = {
  logger: { info() {}, warn() {}, error() {} },
  tools: {
    register(definition) {
      tools.set(definition.name, definition);
      return () => tools.delete(definition.name);
    },
  },
  webServer: {
    register(route) {
      const key = `${route.kind}:${route.path}`;
      if (routes.has(key)) throw new Error(`duplicate route ${key}`);
      routes.set(key, route);
      return () => routes.delete(key);
    },
  },
  skills: {
    registerProvider(create) {
      providers.push(create);
      return () => providers.pop();
    },
  },
  effect(fn, label) {
    effects.push(label);
    const dispose = fn();
    return typeof dispose === 'function' ? dispose : () => {};
  },
  inject(services, callback) {
    const scope = {};
    for (const name of services) {
      if (ctx[name]) scope[name] = ctx[name];
    }
    if (Object.keys(scope).length !== services.length) return () => {};
    callback(scope);
    return () => {};
  },
};

const plugin = await import('../adapter/plugin.mjs');

assert.equal(plugin.name, 'dsh-blender-amx');
assert.ok(plugin.inject, 'inject must be declared');
assert.deepEqual(plugin.inject.required, ['tools', 'webServer']);
assert.deepEqual(plugin.inject.optional, ['skills']);
// `Config` is the settings-form schema and is best-effort by design: the host's
// schemastery is an internal package that plain `node` cannot resolve (it lives
// inside the app asar). The plugin must stay loadable without it, so the test
// accepts either "resolved to a schema" or "undefined, plugin still loads".
assert.ok(
  plugin.Config === undefined || typeof plugin.Config === 'function',
  'Config must be a schema when schemastery resolves, or undefined when it does not',
);
assert.equal(typeof plugin.apply, 'function');

plugin.apply(ctx, { namespace: 't_', licenseStrict: false });

// ---- tools -----------------------------------------------------------------
assert.equal(tools.size, 15, `expected 15 tools, got ${[...tools.keys()].join(', ')}`);
const expected = [
  'viewport',
  'rt_cmd',
  'rt_commands',
  'rt_do',
  'rt_headless',
  'rt_job',
  'rt_loop',
  'rt_opt',
  'rt_perf',
  'rt_plan',
  'rt_preset',
  'rt_see',
  'rt_txn',
  'rt_watch',
  'rt_worker',
];
for (const suffix of expected) {
  const name = `t_${suffix}`;
  assert.ok(tools.has(name), `missing tool ${name}`);
  const definition = tools.get(name);
  assert.equal(typeof definition.description, 'string');
  assert.ok(definition.description.length > 20, `${name} needs a usable description`);
  assert.equal(typeof definition.parameters, 'object');
  assert.equal(typeof definition.execute, 'function');
}

// ---- routes ----------------------------------------------------------------
assert.ok(routes.has('exact:/amx-version'), 'version route missing');
assert.ok(routes.has('prefix:/amx/api'), 'api route missing');
assert.ok(routes.has('prefix:/amx'), 'console route missing');

// ---- bundled skill ---------------------------------------------------------
assert.equal(providers.length, 1, 'bundled skill provider not registered');
const provider = providers[0]();
assert.equal(provider.name, 'dsh-blender-amx');
const listed = await provider.list();
assert.equal(listed.length, 1);
assert.equal(listed[0].name, 'amx-modeling');
assert.equal(listed[0].source, 'bundled');
assert.equal(listed[0].invocation.modelInvocable, true);
assert.equal(listed[0].resourceBase.kind, 'directory');
const fetched = await provider.get('amx-modeling');
assert.ok(fetched.content.includes('blender_rt_do'), 'skill body should mention the real tool names');

console.log(`plugin.test.mjs ok — 15 tools, 3 routes, 1 skill provider, ${effects.length} effects`);
