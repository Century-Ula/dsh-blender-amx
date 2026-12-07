/**
 * dsh-Blender-Amx — DSH host half.
 *
 * Three things are registered here, in this order of importance:
 *   1. the `blender_*` tools (the authoring channel an agent actually calls),
 *   2. the bundled skill that tells an agent how to use them,
 *   3. the `/amx` console route so a human can watch and drive the same session.
 *      (v2.0.0 removed the DSH sidebar panel on purpose: no `sidebar.panellist`
 *      and no `slots` dependency - tools and the console are the whole surface.)
 *
 * Both optional halfs (skill, console) are best-effort: a host without them still
 * gets working tools. The DSH sidebar panel is gone in v2.0.0, so `slots` is no
 * longer an inject target and there is nothing to unregister on the client. Nothing in this file may throw during load — a plugin that
 * fails to import shows up as "failed to import" with every tool gone, which is
 * worse than a plugin that runs with one feature missing.
 */

import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';

import { CoreConnection } from './connection.mjs';
import { createToolDefinitions } from './tools.mjs';
import { createApi, API_PREFIX } from './api.mjs';
import { createConsole, CONSOLE_PATH } from './console.mjs';
import { registerBundledSkill, SKILL_PROVIDER } from './skill.mjs';
import { licenseStatus } from '../core/licensing.mjs';
import { envAny } from '../core/brand.mjs';
import { VERSION as CORE_VERSION } from '../core/index.mjs';

export const name = 'dsh-blender-amx';

/** `skills` is optional on purpose: absent host support must not block tools. */
export const inject = { required: ['tools', 'webServer'], optional: ['skills'] };

export const VERSION_ROUTE = '/amx-version';

const PACKAGE_ROOT = fileURLToPath(new URL('..', import.meta.url));
const require = createRequire(import.meta.url);

/**
 * Resolve the host's schemastery at runtime, never at import time.
 *
 * `@deepseek-ai/schemastery` is an internal package; it only resolves when the
 * profile happens to keep a matching link. A top-level static `import` would
 * then kill the whole plugin the moment the link drifts, so the failure is kept
 * inside a value and the plugin keeps running without a settings form.
 */
const SCHEMA_MODULE_NAMES = ['@deepseek-ai/schemastery', 'schemastery'];

function pickSchemaModule(mod) {
  for (const candidate of [mod, mod?.default]) {
    if (candidate && typeof candidate.object === 'function') return candidate;
  }
  return null;
}

async function resolveSchema() {
  const tried = [];

  // 1. Normal resolution from this file: works when the plugin is installed into
  //    a tree that also carries the host packages.
  for (const id of SCHEMA_MODULE_NAMES) {
    try {
      const picked = pickSchemaModule(await import(id));
      if (picked) return { z: picked, id, tried };
      tried.push(`${id} (no .object export)`);
    } catch (error) {
      tried.push(`${id} (${error?.code || error?.message || 'failed'})`);
    }
  }
  for (const id of SCHEMA_MODULE_NAMES) {
    try {
      const picked = pickSchemaModule(require(id));
      if (picked) return { z: picked, id, tried };
      tried.push(`require:${id} (no .object export)`);
    } catch (error) {
      tried.push(`require:${id} (${error?.code || error?.message || 'failed'})`);
    }
  }

  // 2. Profile trees. A linked plugin lives outside the profile's node_modules,
  //    so the host package is not on this file's resolution path; resolve it
  //    from the profile root instead. Bound and guarded: this is a probe, never
  //    a hard requirement.
  for (const root of profileRoots()) {
    for (const id of SCHEMA_MODULE_NAMES) {
      try {
        const req = createRequire(path.join(root, 'node_modules', '_resolve.cjs'));
        const file = req.resolve(id);
        const picked = pickSchemaModule(await import(pathToFileURL(file).href));
        if (picked) return { z: picked, id: `${id} @ ${root}`, tried };
        tried.push(`${id} @ ${root} (no .object export)`);
      } catch (error) {
        tried.push(`${id} @ ${root} (${error?.code || error?.message || 'failed'})`);
      }
    }
  }

  return { z: null, id: null, tried };
}

/** Candidate package roots to look for host packages in (profile trees). */
function profileRoots() {
  const roots = new Set();
  const home = process.env.USERPROFILE || process.env.HOME || '';
  if (home) {
    const profilesDir = path.join(home, '.dsh', 'profiles');
    try {
      for (const entry of fs.readdirSync(profilesDir, { withFileTypes: true })) {
        if (entry.isDirectory()) roots.add(path.join(profilesDir, entry.name));
      }
    } catch {
      // no profiles directory: fine.
    }
    roots.add(path.join(home, '.dsh'));
  }
  roots.add(process.cwd());
  return [...roots];
}

const schemaResolve = await resolveSchema();
const z = schemaResolve.z;

/** Declared for the settings form; `undefined` keeps the plugin loadable. */
export const Config = z
  ? z.object({
      namespace: z.string().default('blender_').description('工具名前缀，例如 blender_ 会得到 blender_rt_do'),
      host: z.string().default('127.0.0.1').description('addon 监听的地址'),
      port: z.natural().default(9888).description('addon 端口，必须与 Blender 内插件一致（amx_addon.py 默认 9888）'),
      token: z.string().default('').description('addon 共享令牌，留空表示不校验'),
      blenderExe: z.string().default('').description('Blender 可执行文件路径，留空则自动探测'),
      autoLaunch: z.boolean().default(true).description('没有会话时自动拉起 Blender'),
      launchTimeoutMs: z.natural().default(120000).description('拉起 Blender 的等待上限（毫秒）'),
      logDir: z.string().default('').description('日志目录，留空则用包内 logs/'),
      licenseKey: z.string().default('').description('许可密钥；也可用环境变量 AMX_LICENSE'),
      licenseStrict: z.boolean().default(true).description('关闭后许可不通过也照常加载（开发用）'),
    })
  : undefined;

const LOG_DIR = path.join(PACKAGE_ROOT, 'logs');
const LOG_PATH = path.join(LOG_DIR, 'startup.log');

function fileLog(level, message, extra) {
  const line = `${new Date().toISOString()} [${level}] ${message}${extra === undefined ? '' : ` ${safeJson(extra)}`}\n`;
  try {
    fs.mkdirSync(LOG_DIR, { recursive: true });
    fs.appendFileSync(LOG_PATH, line);
  } catch {
    // Logging must never be the reason a tool call fails.
  }
  return line;
}

function safeJson(value) {
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

const logInfo = (message, extra) => fileLog('info', message, extra);
const logError = (message, extra) => fileLog('error', message, extra);

function licenseInfo(options) {
  try {
    const info = licenseStatus({
      token: options.licenseKey || envAny('LICENSE'),
      packageRoot: PACKAGE_ROOT,
      logDir: options.logDir || LOG_DIR,
    });
    return info;
  } catch (error) {
    return { ok: false, mode: 'unknown', error: error?.message ?? String(error) };
  }
}

export function apply(ctx, config = {}) {
  const options = config && typeof config === 'object' ? config : {};
  const namespace = String(options.namespace || 'blender_');
  const license = licenseInfo(options);

  const health = {
    startupError: null,
    startedAt: new Date().toISOString(),
    engine: 'blender',
    engineVersion: CORE_VERSION,
    adapterVersion: null,
    namespace,
    license,
    routes: { version: false, api: false, console: false },
    skill: null,
    schemaModule: schemaResolve.id,
    schemaError: schemaResolve.z ? null : `schemastery unavailable: ${schemaResolve.tried.join(', ')}`,
  };

  // A licence that says no is a hard stop unless explicitly relaxed: shipping
  // a build that silently works is worse than one that refuses with a reason.
  if (!license.ok && license.mode !== 'dev' && options.licenseStrict !== false) {
    health.startupError = `licence not accepted: ${license.error || license.state || license.mode || 'unknown'}`;
    logError('licence rejected', license);
    throw new Error(`[dsh-blender-amx] ${health.startupError}`);
  }

  const connection = new CoreConnection({
    host: options.host,
    port: options.port,
    token: options.token,
    blenderExe: options.blenderExe,
    logDir: options.logDir || LOG_DIR,
    autoLaunch: options.autoLaunch,
    launchTimeoutMs: options.launchTimeoutMs,
  });

  try {
    health.adapterVersion = health.adapterVersion || CORE_VERSION;
  } catch {
    // facade not ready yet; the version route fills it in later.
  }

  logInfo('adapter starting', { namespace, schemaModule: schemaResolve.id, license: license.mode ?? null });

  /**
   * `webServer.register` throws on a duplicate (kind, path). Wrapping every
   * registration in an effect + try/catch means a reload that lost track of a
   * previous fiber degrades one route instead of killing the plugin.
   */
  const registerRoute = (key, route) => {
    const mount = () => {
      try {
        const dispose = ctx.webServer.register(route);
        health.routes[key] = true;
        return typeof dispose === 'function' ? dispose : () => {};
      } catch (error) {
        health.routes[key] = false;
        if (key !== 'version') logError(`route ${route.path} not registered`, error?.message ?? String(error));
        return () => {};
      }
    };
    try {
      ctx.effect(mount, `dsh-blender-amx: route ${route.path}`);
    } catch (error) {
      logError(`effect for route ${route.path} failed`, error?.message ?? String(error));
    }
  };

  const versionBody = () => ({
    ok: true,
    name,
    // `plugin` and `status` keep the health endpoint self-describing for callers
    // that only ever hit this one route (it answers before any tool call).
    plugin: name,
    status: {
      startedAt: health.startedAt,
      startupError: health.startupError,
      license: license.mode ?? null,
      routes: health.routes,
    },
    adapterVersion: health.adapterVersion,
    engineVersion: health.engineVersion,
    namespace,
    skill: health.skill,
    schemaModule: health.schemaModule,
    routes: health.routes,
  });

  registerRoute('version', {
    kind: 'exact',
    path: VERSION_ROUTE,
    handler: (req, res) => {
      const body = Buffer.from(JSON.stringify(versionBody()));
      res.writeHead(200, { 'content-type': 'application/json; charset=utf-8', 'content-length': body.length, 'cache-control': 'no-store' });
      res.end(body);
    },
  });

  registerRoute('api', {
    kind: 'prefix',
    path: API_PREFIX,
    handler: createApi({
      connection,
      logPath: LOG_PATH,
      log: logError,
      snapshot: () => ({
        name,
        namespace,
        adapterVersion: health.adapterVersion,
        engineVersion: health.engineVersion,
        startedAt: health.startedAt,
        startupError: health.startupError,
        license,
        skill: health.skill,
        routes: health.routes,
        pid: process.pid,
      }),
    }),
  });

  registerRoute('console', {
    kind: 'prefix',
    path: CONSOLE_PATH,
    handler: createConsole(),
  });

  // The tools are the point of the plugin, so they go in one effect that owns
  // their disposal; a failure here is reported but does not abort `apply`.
  try {
    ctx.effect(
      () => {
        const disposers = [];
        try {
          const definitions = createToolDefinitions({
            ensureSession: () => connection.ensure(),
            // A value, not a getter: tools.mjs reads `core.jobGet(...)`, `core.logDir`
            // directly. The facade object is stable for the life of the connection.
            core: connection.core,
            namespace,
            workDir: options.workDir,
            log: logError,
          });
          for (const definition of definitions) {
            try {
              const dispose = ctx.tools.register(definition);
              disposers.push(typeof dispose === 'function' ? dispose : () => {});
            } catch (error) {
              logError(`tool ${definition?.name ?? '?'} not registered`, error?.message ?? String(error));
            }
          }
        } catch (error) {
          logError('tool definitions failed', error?.message ?? String(error));
        }
        return () => {
          for (const dispose of disposers.splice(0).reverse()) {
            try {
              dispose();
            } catch {
              // ignore
            }
          }
        };
      },
      'dsh-blender-amx: tools',
    );
  } catch (error) {
    logError('tools effect failed', error?.message ?? String(error));
  }

  // Bundled skill: same package, so "install the plugin" is the whole install.
  try {
    registerBundledSkill(ctx, { warn: logError });
    health.skill = SKILL_PROVIDER;
  } catch (error) {
    health.skill = null;
    logError('bundled skill failed', error?.message ?? String(error));
  }

  try {
    ctx.effect(() => () => {
      logInfo('adapter stopping');
      try {
        connection.close({ killProcess: false });
      } catch (error) {
        logError('close failed', error?.message ?? String(error));
      }
    }, 'dsh-blender-amx: connection');
  } catch (error) {
    logError('connection effect failed', error?.message ?? String(error));
  }
}
