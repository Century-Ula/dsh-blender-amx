#!/usr/bin/env node
/**
 * dsh-Blender-Amx CLI - one-shot diagnostics and scripting without a DSH plugin.
 *
 *   node core/cli.mjs discover            [--json]
 *   node core/cli.mjs status              [--launch]
 *   node core/cli.mjs doctor              [--launch] [--json]
 *   node core/cli.mjs info
 *   node core/cli.mjs exec --code "result = 1+1"
 *   node core/cli.mjs exec --file script.py
 *   node core/cli.mjs capture --out shot.png
 *   node core/cli.mjs selftest
 */

import fs from 'node:fs';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { createAmxEngine, ENGINE, VERSION } from './index.mjs';
import { ADDON_DIR } from './session.mjs';
import { discover } from './discovery.mjs';
import { formatError } from './protocol.mjs';
import { envAny } from './brand.mjs';
import { licenseStatus } from './licensing.mjs';

function parseArgs(argv) {
  const flags = {};
  const positional = [];
  for (let i = 0; i < argv.length; i += 1) {
    const token = argv[i];
    if (token.startsWith('--')) {
      const key = token.slice(2);
      const next = argv[i + 1];
      if (next !== undefined && !next.startsWith('--')) {
        flags[key] = next;
        i += 1;
      } else {
        flags[key] = true;
      }
    } else {
      positional.push(token);
    }
  }
  return { flags, positional };
}

function print(value, asJson) {
  if (asJson) {
    console.log(JSON.stringify(value, null, 2));
    return;
  }
  console.log(typeof value === 'string' ? value : JSON.stringify(value, null, 2));
}

async function withCore(flags) {
  const core = createAmxEngine({
    host: flags.host,
    port: flags.port ? Number(flags.port) : undefined,
    token: flags.token,
    blenderExe: flags.blender,
    logDir: flags['log-dir'],
  });
  return core;
}

async function cmdDiscover(flags) {
  const result = discover({ explicit: flags.blender, probeVersion: flags['no-probe'] !== true });
  print(result, flags.json);
  return result.ok ? 0 : 1;
}

async function cmdStatus(flags) {
  const core = await withCore(flags);
  let status = await core.status();
  if (!status.connected && flags.launch) {
    try {
      await core.launch({ timeoutMs: Number(flags.timeout || 90000) });
      status = await core.status();
    } catch (error) {
      print({ ok: false, error: formatError(error) }, flags.json);
      return 1;
    }
  }
  print({ engine: ENGINE, version: VERSION, pid: process.pid, ...status }, flags.json);
  return status.connected ? 0 : 1;
}

async function cmdDoctor(flags) {
  const core = await withCore(flags);
  const report = await core.doctor({ launch: Boolean(flags.launch), probeVersion: flags['no-probe'] !== true });
  print(report, flags.json !== false);
  return report.ok ? 0 : 1;
}

async function cmdInfo(flags) {
  const core = await withCore(flags);
  try {
    if (!(await core.status()).connected) await core.ensure({ timeoutMs: Number(flags.timeout || 90000) });
    const info = await core.info();
    print(info, flags.json);
    return 0;
  } catch (error) {
    print({ ok: false, error: formatError(error) }, true);
    return 1;
  }
}

async function cmdExec(flags) {
  let code = flags.code;
  if (!code && flags.file) code = fs.readFileSync(path.resolve(String(flags.file)), 'utf8');
  if (!code) {
    console.error('exec needs --code "<python>" or --file <path>');
    return 2;
  }
  const core = await withCore(flags);
  try {
    if (!(await core.status()).connected) await core.ensure({ timeoutMs: Number(flags.timeout || 90000) });
    const result = await core.exec(String(code), { persistent: flags['no-kernel'] !== true, timeoutMs: Number(flags.timeout || 60000) });
    print({ ok: true, ...result }, flags.json !== false);
    return 0;
  } catch (error) {
    print({ ok: false, error: formatError(error) }, true);
    return 1;
  }
}

async function cmdCapture(flags) {
  if (!flags.out) {
    console.error('capture needs --out <file.png>');
    return 2;
  }
  const core = await withCore(flags);
  try {
    if (!(await core.status()).connected) await core.ensure({ timeoutMs: Number(flags.timeout || 90000) });
    const shot = await core.capture({ mode: flags.mode, maxBytes: Number(flags['max-bytes'] || 4 * 1024 * 1024) });
    const outPath = path.resolve(String(flags.out));
    fs.mkdirSync(path.dirname(outPath), { recursive: true });
    fs.writeFileSync(outPath, shot.buffer);
    print({ ok: true, path: outPath, bytes: shot.bytes, method: shot.method, mimeType: shot.mimeType }, flags.json !== false);
    return 0;
  } catch (error) {
    print({ ok: false, error: formatError(error) }, true);
    return 1;
  }
}

function cmdSelftest(flags) {  const discovery = discover({ explicit: flags.blender });
  if (!discovery.ok) {
    print({ ok: false, error: discovery.error }, true);
    return 1;
  }
  const expr = [
    'import sys, json',
    `sys.path.insert(0, ${JSON.stringify(ADDON_DIR)})`,
    'import amx_addon as m',
    'm.run_selftest()',
  ].join('; ');
  const result = spawnSync(discovery.blenderExe, ['-b', '--factory-startup', '--python-expr', expr], {
    encoding: 'utf8',
    timeout: 180000,
    windowsHide: true,
  });
  const stdout = result.stdout || '';
  const line = stdout.split(/\r?\n/).find((item) => item.startsWith('AMX_SELFTEST '));
  if (!line) {
    print({ ok: false, error: 'no selftest payload', exitCode: result.status, stderr: (result.stderr || '').slice(-4000), stdout: stdout.slice(-2000) }, true);
    return 1;
  }
  const payload = JSON.parse(line.slice('AMX_SELFTEST '.length));
  print(payload, flags.json !== false);
  return payload.ok ? 0 : 1;
}

function cmdLicense(flags) {
  const result = licenseStatus({
    token: flags.token || envAny('LICENSE'),
    publicKey: flags['public-key'],
    machine: flags.machine,
    packageRoot: fileURLToPath(new URL('..', import.meta.url)),
    logDir: flags['log-dir'],
  });
  print(result, flags.json !== false);
  return result.ok || result.mode === 'dev' ? 0 : 1;
}

function usage() {
  console.log(`dsh-Blender-Amx ${VERSION}

  node core/cli.mjs discover [--json] [--blender <exe>]
  node core/cli.mjs status   [--launch] [--json]
  node core/cli.mjs doctor   [--launch] [--json]
  node core/cli.mjs info     [--json]
  node core/cli.mjs exec     --code "<python>" | --file <script.py>
  node core/cli.mjs capture  --out <file.png> [--mode auto|window|render]
  node core/cli.mjs selftest [--json]
  node core/cli.mjs license  [--token <file|token>] [--public-key <pem|raw>] [--machine <fp>] [--json]

  global: --host --port --token --blender --log-dir --timeout`);
}

async function main() {
  const { flags, positional } = parseArgs(process.argv.slice(2));
  const command = positional[0] || 'help';
  switch (command) {
    case 'discover': return cmdDiscover(flags);
    case 'status': return cmdStatus(flags);
    case 'doctor': return cmdDoctor(flags);
    case 'info': return cmdInfo(flags);
    case 'exec': return cmdExec(flags);
    case 'capture': return cmdCapture(flags);
    case 'selftest': return cmdSelftest(flags);
    case 'license': return cmdLicense(flags);
    case 'help': usage(); return 0;
    default:
      console.error(`unknown command '${command}'`);
      usage();
      return 2;
  }
}

main()
  .then((code) => process.exit(code))
  .catch((error) => {
    console.error(JSON.stringify({ ok: false, error: formatError(error), stack: error && error.stack }, null, 2));
    process.exit(1);
  });
