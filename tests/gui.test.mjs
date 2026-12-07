/**
 * Live GUI integration check (not part of `npm test` - it launches Blender).
 *
 *   node tests/gui.test.mjs [--keep]
 *
 * Launches Blender with the add-on bootstrap on 127.0.0.1:9888, runs an exec,
 * captures a real window screenshot, then closes the connection and Blender.
 */

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createAmxEngine } from '../core/index.mjs';
import { discover } from '../core/discovery.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const OUT_DIR = path.join(HERE, '..', '_tmp');
const keep = process.argv.includes('--keep');

async function main() {
  const discovery = discover();
  if (!discovery.ok) {
    console.error(JSON.stringify({ ok: false, error: discovery.error }, null, 2));
    process.exit(1);
  }
  const core = createAmxEngine({
    blenderExe: discovery.blenderExe,
    port: 9888,
    logDir: OUT_DIR,
  });
  const started = Date.now();
  const checks = [];
  try {
    const hello = await core.launch({ timeoutMs: 150000 });
    checks.push({ name: 'launch+hello', ok: hello.addon === 'dsh-blender-amx', detail: { blender: hello.blender.version, ms: Date.now() - started } });
    const info = await core.info();
    checks.push({ name: 'info', ok: Boolean(info.scene), detail: { scene: info.scene.name, objects: info.scene.objects } });
    const exec = await core.exec('result = 21 * 2');
    checks.push({ name: 'exec', ok: exec.result === '42', detail: { result: exec.result } });
    const persistent = await core.exec('result = blender_counter = globals().get("blender_counter", 0) + 1');
    checks.push({ name: 'kernel', ok: Boolean(persistent.kernelKeys && persistent.kernelKeys.includes('blender_counter')), detail: persistent.kernelKeys });
    const shot = await core.capture({ mode: 'auto' });
    fs.mkdirSync(OUT_DIR, { recursive: true });
    const outPath = path.join(OUT_DIR, 'gui-capture.png');
    fs.writeFileSync(outPath, shot.buffer);
    checks.push({ name: 'capture', ok: shot.buffer.length > 1000, detail: { bytes: shot.bytes, method: shot.method, path: outPath } });
    const status = await core.status();
    checks.push({ name: 'status', ok: status.connected === true, detail: status.server });
  } finally {
    await core.close({ killProcess: !keep });
  }
  const ok = checks.every((item) => item.ok);
  console.log(JSON.stringify({ ok, engine: 'dsh-blender-amx', checks, elapsedMs: Date.now() - started }, null, 2));
  process.exit(ok ? 0 : 1);
}

main().catch((error) => {
  console.error(JSON.stringify({ ok: false, error: { code: error.code || 'ERROR', message: error.message }, stack: error.stack }, null, 2));
  process.exit(1);
});
