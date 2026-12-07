/**
 * dsh-Blender-Amx adapter - DSH tool surface.
 *
 * Maps the 15 `blender_*` tool names used by the previous plugin generation onto
 * dsh-Blender-Amx primitives (capture / exec / status). Tools whose backing layer is
 * not part of the P2 core (loops, jobs, headless workers, transactions, presets)
 * stay registered but answer with a structured `NOT_IN_CORE` result instead of
 * silently doing something else - callers can detect the gap and fall back.
 *
 * The adapter is deliberately plugin-framework free: `createToolDefinitions()`
 * returns plain descriptor objects, and `adapter/plugin.mjs` wires them into a
 * DSH `ctx`.
 */

import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import { VERSION } from '../core/index.mjs';

export const ADAPTER_VERSION = VERSION;

const ANY_SCHEMA = {
  type: 'object',
  properties: {},
  additionalProperties: true,
};

function text(value) {
  return { type: 'text', text: String(value ?? '') };
}

function textResult(value, extra = []) {
  return { content: [text(value), ...extra] };
}

function json(value) {
  return JSON.stringify(value, null, 2);
}

function defaultWorkDir() {
  return path.join(os.tmpdir(), 'amx-shots');
}

function saveShot(buffer, workDir, prefix = 'see') {
  fs.mkdirSync(workDir, { recursive: true });
  const file = path.join(workDir, `${prefix}-${Date.now()}.png`);
  fs.writeFileSync(file, buffer);
  return file;
}

function parseTriple(value) {
  if (!value) return null;
  if (Array.isArray(value) && value.length === 3) return value.map(Number);
  const parts = String(value).split(/[\s,]+/).filter(Boolean).map(Number);
  return parts.length === 3 && parts.every((item) => Number.isFinite(item)) ? parts : null;
}

/** Look at the scene and report what is worth knowing before acting. */
async function sceneSnapshot(session) {
  const info = await session.info();
  return {
    blender: info.blender,
    scene: info.scene,
    server: info.server,
  };
}

/**
 * @param {object} options
 * @param {() => Promise<import('../core/session.mjs').BlenderSession>} options.ensureSession
 * @param {string} [options.namespace] tool name prefix, default "blender_"
 * @param {string} [options.workDir]
 * @param {(code: string, callback: (line: string) => void) => Promise<object>} [options.headlessRunner]
 * @returns {Array<object>} DSH tool definitions (plain descriptors)
 */
export function createToolDefinitions(options) {
  const ensureSession = options.ensureSession;
  const namespace = options.namespace || 'blender_';
  const workDir = options.workDir || defaultWorkDir();
  const core = options.core || null;
  const name = (suffix) => `${namespace}${suffix}`;

  function requireCore(toolName) {
    if (core) return null;
    return textResult(`[NOT_AVAILABLE] ${toolName} 需要引擎实例（createToolDefinitions 未传 core）。这次调用没有执行任何 Blender 操作。`);
  }

  function presetDir() {
    return core && core.logDir ? path.join(core.logDir, 'presets') : path.join(workDir, 'presets');
  }
  function presetFile() {
    fs.mkdirSync(presetDir(), { recursive: true });
    return path.join(presetDir(), 'presets.json');
  }
  function readPresets() {
    try { return JSON.parse(fs.readFileSync(presetFile(), 'utf8')) || {}; } catch { return {}; }
  }
  function writePresets(map) {
    fs.writeFileSync(presetFile(), JSON.stringify(map, null, 2) + '\n', 'utf8');
  }
  function captureSummary(shot, prefix) {
    const file = saveShot(Buffer.from(shot.base64, 'base64'), workDir, prefix);
    return { path: file, bytes: shot.bytes, method: shot.method, mimeType: shot.mimeType || 'image/png' };
  }

  const tool = (suffix, spec) => ({
    name: name(suffix),
    description: spec.description,
    parameters: spec.parameters || ANY_SCHEMA,
    output: {
      schema: ANY_SCHEMA,
      render: spec.render || ((_args, value) => (value && value.content ? value.content : [text(json(value))])),
    },
    isConcurrencySafe: spec.isConcurrencySafe || (() => true),
    timeoutMs: spec.timeoutMs || 180_000,
    async execute(args = {}, execContext) {
      const session = spec.needsSession === false ? null : await ensureSession();
      return spec.execute(session, args, execContext);
    },
  });

  return [
    tool('viewport', {
      description:
        'dsh-Blender-Amx viewport/status probe. op="doctor" runs a live round trip; op="status" reports the engine and ' +
        'scene without touching geometry; op="info" returns version, scene summary and server state.',
      parameters: {
        type: 'object',
        properties: {
          op: { type: 'string', description: 'doctor | status | info (default: status)' },
        },
        additionalProperties: true,
      },
      async execute(session, args) {
        const op = String(args.op || 'status');
        if (op === 'doctor') {
          const hello = await session.hello();
          const exec = await session.exec('result = 6 * 7', { persistent: true });
          return textResult(
            json({
              ok: hello.addon === 'dsh-blender-amx' && exec.result === '42',
              addon: hello.addon,
              protocol: hello.protocol,
              blender: hello.blender && hello.blender.version,
              roundTrip: exec.result,
            }),
          );
        }
        if (op === 'info') {
          return textResult(json(await sceneSnapshot(session)));
        }
        const status = await session.status();
        return textResult(json({ engine: 'dsh-blender-amx', adapter: ADAPTER_VERSION, ...status }));
      },
    }),

    tool('rt_see', {
      description:
        'Capture the current view as a PNG through dsh-Blender-Amx. Default: window screenshot with render fallback. ' +
        'Returns the saved path and, when the routed model accepts images, the frame itself.',
      parameters: {
        type: 'object',
        properties: {
          max_size: { type: 'integer', description: 'longest edge hint (core renders at most 60% resolution)' },
          mode: { type: 'string', description: 'auto | window | render (default auto)' },
          full: { type: 'boolean', description: 'accepted for compatibility; capture already targets the window' },
          force: { type: 'boolean', description: 'accepted for compatibility; dsh-Blender-Amx always returns a fresh frame' },
          from: { type: 'string', description: 'accepted for compatibility; custom views arrive with the camera module' },
          look_at: { type: 'string', description: 'accepted for compatibility; custom views arrive with the camera module' },
        },
        additionalProperties: true,
      },
      timeoutMs: 180_000,
      async execute(session, args) {
        const shot = await session.capture({ mode: String(args.mode || 'auto') });
        const file = saveShot(shot.buffer, workDir, 'see');
        const notes = [];
        if (args.from || args.look_at) notes.push('custom view (from/look_at) is not in P2 yet; default view returned');
        const summary = { ok: true, path: file, bytes: shot.bytes, method: shot.method, mimeType: shot.mimeType, notes };
        return textResult(json(summary), [{ type: 'image', data: shot.base64, mimeType: shot.mimeType || 'image/png' }]);
      },
    }),

    tool('rt_do', {
      description:
        'Run Python inside the connected Blender on the main thread and return stdout / the value of a `result` ' +
        'variable. The kernel is persistent between calls (same semantics as a REPL).',
      parameters: {
        type: 'object',
        properties: {
          code: { type: 'string', description: 'Python source to execute' },
          python: { type: 'string', description: 'alias of code' },
          persistent: { type: 'boolean', description: 'keep namespace state between calls (default true)' },
        },
        additionalProperties: true,
      },
      async execute(session, args) {
        const code = args.code || args.python;
        if (!code) return textResult('rt_do needs `code` (Python source)');
        const result = await session.exec(String(code), { persistent: args.persistent !== false });
        return textResult(json(result));
      },
    }),

    tool('rt_cmd', {
      description:
        'Run one dsh-Blender-Amx op by name (see rt_commands) or execute inline Python via args.code. Any other ' +
        'upstream command name is reported as unsupported instead of being translated silently.',
      parameters: {
        type: 'object',
        properties: {
          command: { type: 'string', description: 'core op: hello | ping | info | exec | capture | pause | resume | status | list_ops' },
          code: { type: 'string', description: 'inline Python instead of an op' },
          params: { type: 'object', description: 'arguments forwarded to the op / available as `params` in Python' },
        },
        additionalProperties: true,
      },
      async execute(session, args, _execContext) {
        if (args.code) {
          const result = await session.exec(String(args.code), { persistent: true });
          return textResult(json(result));
        }
        const op = String(args.command || '');
        const params = args.params || {};
        if (op === 'capture') {
          const shot = await session.capture({ mode: params.mode || 'auto' });
          const file = saveShot(shot.buffer, workDir, 'cmd');
          return textResult(json({ ok: true, path: file, bytes: shot.bytes, method: shot.method }));
        }
        if (op === 'exec') {
          const result = await session.exec(String(params.code || params.python || ''), { persistent: params.persistent !== false });
          return textResult(json(result));
        }
        if (!['hello', 'ping', 'info', 'pause', 'resume', 'status', 'list_ops'].includes(op)) {
          return textResult(`[UNSUPPORTED_COMMAND] '${op}' 不是 dsh-Blender-Amx 的 op；用 rt_commands 查看可用列表。`);
        }
        const allowed = { hello: [], ping: [], info: [], pause: ['reason'], resume: [], status: [], list_ops: [] };
        const payload = {};
        for (const key of allowed[op]) if (params[key] !== undefined) payload[key] = params[key];
        const result = await session.request(op, payload);
        return textResult(json(result));
      },
    }),

    tool('rt_commands', {
      description: 'List the ops dsh-Blender-Amx currently exposes, plus the adapter tool surface.',
      async execute() {
        const ops = ['hello', 'ping', 'info', 'exec', 'capture', 'pause', 'resume', 'status', 'list_ops'];
        const tools = ['viewport', 'rt_see', 'rt_do', 'rt_cmd', 'rt_commands', 'rt_plan', 'rt_perf', 'rt_opt',
          'rt_headless', 'rt_worker', 'rt_watch', 'rt_loop', 'rt_job', 'rt_txn', 'rt_preset'];
        return textResult(json({ ops, tools: tools.map((item) => name(item)) }));
      },
    }),

    tool('rt_plan', {
      description: 'Contract catalog for the original 33 family / 217 op layer. op="catalog" (default) prints families with implementation marks; op="help" takes family or args.op; op="capabilities" reports adapter capabilities; any other value is executed as a contract op (e.g. "qc_render_views").',
      parameters: {
        type: 'object',
        properties: {
          op: { type: 'string', description: 'catalog | help | capabilities | <contract op name>' },
          family: { type: 'string', description: 'narrow catalog/help to one family' },
          args: { type: 'object', description: 'arguments forwarded to the contract op' },
          force: { type: 'boolean', description: 'take over the write lease' },
          holder: { type: 'string', description: 'lease holder label (default agent)' },
        },
        additionalProperties: true,
      },
      async execute(_session, args) {
        const requested = typeof args.op === 'string' && args.op.trim() ? args.op.trim() : 'catalog';
        const capabilities = {
          adapter: ADAPTER_VERSION,
          working: [
            'viewport (doctor/status/info)', 'rt_see (window/render capture)', 'rt_do (python + persistent kernel)',
            'rt_cmd (core ops + inline python)', 'rt_commands', 'rt_perf', 'rt_opt',
            'rt_watch (frame series)', 'rt_loop (step sequence)', 'rt_preset (snippet library)',
            'rt_headless (one-shot blender -b)', 'rt_worker (persistent blender -b)',
            'rt_job (durable headless job ledger)', 'rt_txn (headless scene checkpoints)',
            'rt_plan (contract catalog + op execution)',
          ],
          notInCoreYet: { customViews: 'from/look_at camera control is still pending' },
        };
        if (requested === 'capabilities') return textResult(json(capabilities));
        const missing = requireCore(name('rt_plan'));
        if (missing) return missing;
        try {
          if (requested === 'catalog') {
            const out = await core.opsCatalog({ family: args.family });
            return textResult(out.text);
          }
          if (requested === 'help') {
            const out = await core.opsHelp({ op: args.args && args.args.op, family: args.family });
            return textResult(out.text);
          }
          const out = await core.opsCall(requested, args.args || {}, {
            holder: typeof args.holder === 'string' && args.holder ? args.holder : 'agent',
            forceLease: args.force === true,
          });
          return textResult(json(out));
        } catch (error) {
          const code = (error && error.code) || 'OPS_ERROR';
          return textResult('[OPS_ERROR] ' + code + ' ' + ((error && error.message) || 'contract op failed'));
        }
      },
    }),

    tool('rt_perf', {
      description: 'Measure a few round trips (ping/info/exec/capture) so slow channels are obvious before blaming Blender.',
      parameters: {
        type: 'object',
        properties: { rounds: { type: 'integer', description: 'sample count, default 3' } },
        additionalProperties: true,
      },
      timeoutMs: 240_000,
      async execute(session, args) {
        const rounds = Math.max(1, Math.min(10, Number(args.rounds || 3)));
        const measure = async (label, fn) => {
          const started = process.hrtime.bigint();
          await fn();
          const ms = Number(process.hrtime.bigint() - started) / 1e6;
          return { label, ms: Math.round(ms * 100) / 100 };
        };
        const samples = [];
        for (let i = 0; i < rounds; i += 1) {
          samples.push(await measure('ping', () => session.request('ping', {})));
          samples.push(await measure('exec', () => session.exec('result = len(bpy.data.objects)', { persistent: true })));
        }
        samples.push(await measure('capture', () => session.capture({ mode: 'auto' })));
        return textResult(json({ rounds, samples }));
      },
    }),

    tool('rt_opt', {
      description: 'Optimisation hints for the current scene/channel (read-only; returns status + suggestions).',
      async execute(session) {
        const snapshot = await sceneSnapshot(session);
        const suggestions = [
          'Prefer rt_do over many tiny rt_cmd calls: one exec that does N steps keeps the main thread budget low.',
          'Captures are the most expensive round trip; batch visual checks (one frame after a group of edits).',
        ];
        if (snapshot.scene && snapshot.scene.objects > 2000) {
          suggestions.push('Large scene: switch the viewport to Workbench/SOLID before capturing for faster frames.');
        }
        return textResult(json({ snapshot, suggestions }));
      },
    }),

    tool('rt_headless', {
      description:
        'Run Python in a fresh headless Blender (`blender -b`, no GUI) and optionally render a frame. Use this when no ' +
        'window is available; the process exits when the call returns.',
      needsSession: false,
      parameters: {
        type: 'object',
        properties: {
          code: { type: 'string', description: 'Python source to execute' },
          python: { type: 'string', description: 'alias of code' },
          capture: { type: 'boolean', description: 'also render a frame (default false)' },
          persistent: { type: 'boolean', description: 'keep kernel state between calls (only matters inside one run)' },
          timeout_ms: { type: 'integer', description: 'run timeout, default 120000' },
        },
        additionalProperties: true,
      },
      timeoutMs: 300_000,
      async execute(_session, args) {
        const missing = requireCore(name('rt_headless'));
        if (missing) return missing;
        const code = args.code || args.python;
        if (!code) return textResult('rt_headless needs `code` (Python source)');
        const run = await core.headlessRun({
          code: String(code),
          capture: Boolean(args.capture),
          persistent: Boolean(args.persistent),
          timeoutMs: Number(args.timeout_ms || 120000),
        });
        const summary = { ok: run.ok, exec: run.exec, worker: run.worker };
        if (run.capture && run.capture.ok) {
          summary.capture = captureSummary(run.capture, 'headless');
          return textResult(json(summary), [{
            type: 'image',
            data: run.capture.base64,
            mimeType: run.capture.mimeType || 'image/png',
          }]);
        }
        if (run.capture) summary.capture = run.capture;
        return textResult(json(summary));
      },
    }),
    tool('rt_worker', {
      description:
        'Persistent headless worker (`blender -b`) with a shared Python kernel across calls. ops: start, exec, capture, ' +
        'status, stop. The worker stays alive until stopped or the engine closes.',
      needsSession: false,
      parameters: {
        type: 'object',
        properties: {
          op: { type: 'string', description: 'start | exec | capture | status | stop (default: exec when code is given, else status)' },
          code: { type: 'string', description: 'Python source for op=exec' },
          python: { type: 'string', description: 'alias of code' },
          persistent: { type: 'boolean', description: 'keep the kernel between calls (default true)' },
          timeout_ms: { type: 'integer', description: 'call timeout, default 120000' },
        },
        additionalProperties: true,
      },
      timeoutMs: 300_000,
      async execute(_session, args) {
        const missing = requireCore(name('rt_worker'));
        if (missing) return missing;
        const op = String(args.op || (args.code || args.python ? 'exec' : 'status'));
        if (op === 'start') {
          const worker = await core.openWorker({ attach: true });
          return textResult(json({ ok: true, worker: worker.describe() }));
        }
        if (op === 'stop') {
          const stopped = await core.closeWorker({ kill: true }).catch((error) => ({ stopped: false, error: formatError(error) }));
          return textResult(json({ ok: true, ...stopped }));
        }
        if (op === 'status') {
          return textResult(json({ ok: true, worker: core.worker ? core.worker.describe() : null }));
        }
        if (op === 'capture') {
          const worker = await core.openWorker({});
          const shot = await worker.capture({ mode: 'render', timeoutMs: Number(args.timeout_ms || 120000) });
          return textResult(json({ ok: true, capture: captureSummary(shot, 'worker') }), [{
            type: 'image',
            data: shot.base64,
            mimeType: shot.mimeType || 'image/png',
          }]);
        }
        if (op !== 'exec') return textResult(`[UNSUPPORTED_COMMAND] rt_worker op '${op}'；可用 start | exec | capture | status | stop。`);
        const code = args.code || args.python;
        if (!code) return textResult('rt_worker exec needs `code` (Python source)');
        const worker = await core.openWorker({});
        const result = await worker.exec(String(code), {
          persistent: args.persistent !== false,
          timeoutMs: Number(args.timeout_ms || 120000),
        });
        return textResult(json(result));
      },
    }),
    tool('rt_watch', {
      description: 'Capture a short frame series from the live view to watch motion/edit progress (count frames + interval).',
      parameters: {
        type: 'object',
        properties: {
          count: { type: 'integer', description: 'number of frames, default 3 (max 20)' },
          interval_ms: { type: 'integer', description: 'delay between frames, default 500' },
          mode: { type: 'string', description: 'auto | window | render (default auto)' },
          max_size: { type: 'integer', description: 'longest-edge hint' },
        },
        additionalProperties: true,
      },
      timeoutMs: 300_000,
      async execute(session, args) {
        const count = Math.max(1, Math.min(20, Number(args.count || 3)));
        const interval = Math.max(50, Math.min(5000, Number(args.interval_ms || 500)));
        const frames = [];
        let lastShot = null;
        for (let i = 0; i < count; i += 1) {
          lastShot = await session.capture({ mode: String(args.mode || 'auto') });
          frames.push({ index: i, ...captureSummary(lastShot, 'watch') });
          if (i < count - 1) await new Promise((resolve) => setTimeout(resolve, interval));
        }
        return textResult(json({ ok: true, count, interval_ms: interval, frames }), [
          { type: 'image', data: lastShot.base64, mimeType: lastShot.mimeType || 'image/png' },
        ]);
      },
    }),
    tool('rt_loop', {
      description:
        'Run a short sequence of Python steps on the persistent kernel, optionally capturing after steps that set ' +
        '`capture: true`. `times` repeats the sequence; every result is reported.',
      parameters: {
        type: 'object',
        properties: {
          steps: { type: 'array', items: { type: 'object' }, description: 'each {code, capture?}' },
          code: { type: 'string', description: 'single-step shorthand' },
          capture: { type: 'boolean', description: 'capture after the single-step shorthand' },
          times: { type: 'integer', description: 'repeat the sequence, default 1 (max 50)' },
        },
        additionalProperties: true,
      },
      timeoutMs: 300_000,
      async execute(session, args) {
        const steps = Array.isArray(args.steps)
          ? args.steps
          : (args.code ? [{ code: args.code, capture: args.capture }] : []);
        if (!steps.length) return textResult('rt_loop needs `steps` (array of {code}) or `code`');
        const times = Math.max(1, Math.min(50, Number(args.times || 1)));
        const results = [];
        for (let round = 0; round < times; round += 1) {
          for (const step of steps) {
            const code = step && (step.code || step.python);
            if (!code) continue;
            const result = await session.exec(String(code), { persistent: true });
            const entry = { round, code: String(code).slice(0, 160), result: result.result, stdout: result.stdout, error: result.error };
            if (step.capture) {
              const shot = await session.capture({ mode: String(step.mode || 'auto') });
              entry.capture = captureSummary(shot, 'loop');
            }
            results.push(entry);
          }
        }
        return textResult(json({ ok: true, rounds: times, results }));
      },
    }),
    tool('rt_job', {
      description:
        'Durable headless job ledger: start runs `blender -b` in the background, then list / get / cancel / summary. ' +
        'Records survive engine restarts (unfinished work is marked interrupted).',
      needsSession: false,
      parameters: {
        type: 'object',
        properties: {
          op: { type: 'string', description: 'start | list | get | cancel | summary (default list)' },
          id: { type: 'string', description: 'job id for get/cancel' },
          code: { type: 'string', description: 'Python source for start' },
          title: { type: 'string', description: 'human label for start' },
          capture: { type: 'boolean', description: 'render a frame when the job finishes' },
          state: { type: 'string', description: 'filter for list' },
          limit: { type: 'integer', description: 'page size for list, default 20' },
        },
        additionalProperties: true,
      },
      timeoutMs: 60_000,
      async execute(_session, args) {
        const missing = requireCore(name('rt_job'));
        if (missing) return missing;
        const op = String(args.op || 'list');
        if (op === 'start') {
          const code = args.code || args.python;
          if (!code) return textResult('rt_job start needs `code` (Python source)');
          const job = await core.jobStart({ code: String(code), capture: Boolean(args.capture), title: String(args.title || '') });
          return textResult(json({ ok: true, job }));
        }
        if (op === 'get') return textResult(json({ ok: true, job: core.jobGet(String(args.id || '')) }));
        if (op === 'cancel') return textResult(json({ ok: true, job: core.jobCancel(String(args.id || '')) }));
        if (op === 'summary') return textResult(json({ ok: true, ...core.jobSummary() }));
        if (op !== 'list') return textResult(`[UNSUPPORTED_COMMAND] rt_job op '${op}'；可用 start | list | get | cancel | summary。`);
        return textResult(json({ ok: true, jobs: core.jobList({ limit: Number(args.limit || 20), state: args.state }) }));
      },
    }),
    tool('rt_txn', {
      description:
        'Scene transaction checkpoints for the persistent headless worker: begin saves a .blend checkpoint, restore ' +
        'reopens it. ops: begin (checkpoint), restore (rollback), list.',
      needsSession: false,
      parameters: {
        type: 'object',
        properties: {
          op: { type: 'string', description: 'begin | restore | list (default begin)' },
          name: { type: 'string', description: 'checkpoint name (default timestamped)' },
        },
        additionalProperties: true,
      },
      timeoutMs: 120_000,
      async execute(_session, args) {
        const missing = requireCore(name('rt_txn'));
        if (missing) return missing;
        const op = String(args.op || 'begin');
        if (op === 'list') {
          const dir = path.join(core.logDir, 'txn');
          let files = [];
          try {
            files = fs.readdirSync(dir).filter((file) => file.endsWith('.blend')).map((file) => {
              const full = path.join(dir, file);
              return { name: file.replace(/\.blend$/, ''), file: full, bytes: fs.statSync(full).size };
            });
          } catch { /* no checkpoints yet */ }
          return textResult(json({ ok: true, checkpoints: files }));
        }
        if (op !== 'begin' && op !== 'restore') {
          return textResult(`[UNSUPPORTED_COMMAND] rt_txn op '${op}'；可用 begin | restore | list。`);
        }
        const result = await core.workerTxn(op, { name: args.name });
        return textResult(json({ ok: true, op, result }));
      },
    }),
    tool('rt_preset', {
      description:
        'Tiny preset library: save a named Python snippet (op=save), list them (op=list), or apply one (op=apply). ' +
        'Presets live next to the engine log dir and are independent of Blender.',
      needsSession: false,
      parameters: {
        type: 'object',
        properties: {
          op: { type: 'string', description: 'save | list | get | apply | delete (default list)' },
          name: { type: 'string', description: 'preset name' },
          code: { type: 'string', description: 'Python source for save' },
          description: { type: 'string', description: 'note shown in list' },
        },
        additionalProperties: true,
      },
      timeoutMs: 120_000,
      async execute(_session, args) {
        const missing = requireCore(name('rt_preset'));
        if (missing) return missing;
        const op = String(args.op || 'list');
        const presets = readPresets();
        if (op === 'list') {
          return textResult(json({
            ok: true,
            presets: Object.entries(presets).map(([key, value]) => ({ name: key, description: value.description || '', bytes: Buffer.byteLength(String(value.code || '')) })),
          }));
        }
        const presetName = String(args.name || '').trim();
        if (op === 'get') return textResult(json({ ok: true, preset: presets[presetName] || null }));
        if (op === 'delete') {
          if (!presets[presetName]) return textResult(json({ ok: false, error: `no preset '${presetName}'` }));
          delete presets[presetName];
          writePresets(presets);
          return textResult(json({ ok: true, deleted: presetName }));
        }
        if (op === 'save') {
          if (!presetName) return textResult('rt_preset save needs `name`');
          const code = args.code || args.python;
          if (!code) return textResult('rt_preset save needs `code`');
          presets[presetName] = { code: String(code), description: String(args.description || ''), savedAt: new Date().toISOString() };
          writePresets(presets);
          return textResult(json({ ok: true, saved: presetName }));
        }
        if (op === 'apply') {
          const preset = presets[presetName];
          if (!preset) return textResult(json({ ok: false, error: `no preset '${presetName}'` }));
          const session = await ensureSession();
          const result = await session.exec(String(preset.code), { persistent: true });
          return textResult(json({ ok: true, preset: presetName, result }));
        }
        return textResult(`[UNSUPPORTED_COMMAND] rt_preset op '${op}'；可用 save | list | get | apply | delete。`);
      },
    }),
  ];
}

export const TOOL_SUFFIXES = [
  'viewport', 'rt_see', 'rt_do', 'rt_cmd', 'rt_commands', 'rt_plan', 'rt_perf', 'rt_opt',
  'rt_headless', 'rt_worker', 'rt_watch', 'rt_loop', 'rt_job', 'rt_txn', 'rt_preset',
];
