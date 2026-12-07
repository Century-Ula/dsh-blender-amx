/**
 * Offline unit tests for the dsh-Blender-Amx engine. No Blender required: a fake
 * add-on fixture serves the wire protocol over loopback.
 *
 *   node tests/core.test.mjs
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';

import { FrameReader, ProtocolError, encodeRequest, parseResponse } from '../core/protocol.mjs';
import { CoreTransport } from '../core/transport.mjs';
import { createSession } from '../core/session.mjs';
import { createAmxEngine } from '../core/index.mjs';
import { discover } from '../core/discovery.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const FIXTURE = path.join(HERE, 'fixture', 'fake-addon.mjs');
const BLENDER_EXE = 'C:/MS/Blender 5.1/blender.exe';

function startFakeAddon(env = {}) {
  const child = spawn(process.execPath, [FIXTURE], {
    env: { ...process.env, ...env },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  return new Promise((resolve, reject) => {
    let buffer = '';
    const timer = setTimeout(() => reject(new Error('fake addon did not start')), 10000);
    child.stdout.on('data', (chunk) => {
      buffer += chunk.toString('utf8');
      const match = buffer.match(/FAKE_ADDON_PORT (\d+)/);
      if (match) {
        clearTimeout(timer);
        resolve({ child, port: Number(match[1]) });
      }
    });
    child.stderr.on('data', (chunk) => process.stderr.write(chunk));
    child.on('error', reject);
  });
}

async function stopFakeAddon(handle) {
  if (!handle) return;
  handle.child.kill();
  await new Promise((resolve) => handle.child.once('exit', resolve));
}

test('protocol: frames are split across arbitrary chunk boundaries', () => {
  const frames = [];
  const reader = new FrameReader((message) => frames.push(message));
  const payload = Buffer.from('{"id":"1","ok":true,"result":{"a":1}}\n{"id":"2","ok":true,"result":2}\n');
  for (let offset = 0; offset < payload.length; offset += 3) {
    reader.push(payload.subarray(offset, Math.min(offset + 3, payload.length)));
  }
  assert.equal(frames.length, 2);
  assert.equal(frames[0].id, '1');
  assert.equal(frames[1].result, 2);
});

test('protocol: invalid JSON is a protocol error', () => {
  const reader = new FrameReader(() => {});
  assert.throws(() => reader.push(Buffer.from('not json\n')), ProtocolError);
});

test('protocol: encodeRequest emits exactly one newline-framed request', () => {
  const wire = encodeRequest('7', 'ping', { echo: 'x' }).toString('utf8');
  assert.equal(wire.endsWith('\n'), true);
  const parsed = JSON.parse(wire.trim());
  assert.deepEqual(parsed, { v: 1, id: '7', op: 'ping', args: { echo: 'x' } });
});

test('protocol: parseResponse rejects id mismatch and surfaces remote errors', () => {
  assert.throws(() => parseResponse({ id: 'a', ok: true }, 'b'), ProtocolError);
  const error = (() => {
    try {
      parseResponse({ id: 'a', ok: false, error: { code: 'EXEC_ERROR', message: 'boom' } }, 'a');
    } catch (caught) {
      return caught;
    }
  })();
  assert.equal(error.code, 'EXEC_ERROR');
  assert.equal(error.message, 'boom');
});

test('discovery: explicit blender exe resolves; missing exe reports an error', () => {
  const found = discover({ explicit: BLENDER_EXE, probeVersion: false });
  assert.equal(found.ok, true);
  assert.equal(found.blenderExe, BLENDER_EXE);
  const missing = discover({ explicit: 'C:/definitely/not/blender.exe', roots: [], env: { PATH: '' } });
  assert.equal(missing.ok, false);
  assert.match(missing.error, /no Blender installation found/i);
});

test('transport: request/response round trip against the fake add-on', async () => {
  const handle = await startFakeAddon();
  const transport = new CoreTransport({ port: handle.port, connectTimeoutMs: 3000 });
  try {
    await transport.connect();
    const hello = await transport.request('hello', { token: '' });
    assert.equal(hello.addon, 'dsh-blender-amx');
    assert.equal(hello.protocol, 1);
    const pong = await transport.request('ping', { echo: 'hi' });
    assert.equal(pong.pong, true);
    assert.equal(pong.echo, 'hi');
  } finally {
    await transport.close();
    await stopFakeAddon(handle);
  }
});

test('transport: silent op times out with REQUEST_TIMEOUT', async () => {
  const handle = await startFakeAddon();
  const transport = new CoreTransport({ port: handle.port, connectTimeoutMs: 3000 });
  try {
    await transport.connect();
    await assert.rejects(
      transport.request('silent', {}, { timeoutMs: 300 }),
      (error) => error.code === 'REQUEST_TIMEOUT',
    );
  } finally {
    await transport.close();
    await stopFakeAddon(handle);
  }
});

test('transport: connection refused surfaces as a connect error', async () => {
  const transport = new CoreTransport({ port: 1, connectTimeoutMs: 1500 });
  await assert.rejects(transport.connect(), (error) => error.code === 'ECONNREFUSED');
});

test('session: attach, exec success/failure, pause gate, capture bytes', async () => {
  const handle = await startFakeAddon();
  const session = createSession({ port: handle.port });
  try {
    const hello = await session.attach();
    assert.equal(hello.protocol, 1);
    const info = await session.info();
    assert.equal(info.scene.name, 'Scene');

    const result = await session.exec('result = 6 * 7');
    assert.equal(result.result, '42');

    await assert.rejects(session.exec('raise boom'), (error) => error.code === 'EXEC_ERROR');

    await session.pause('test');
    await assert.rejects(session.exec('result = 1'), (error) => error.code === 'PAUSED');
    await session.resume();
    assert.equal((await session.exec('result = 1')).ok, true);

    const shot = await session.capture();
    assert.equal(shot.mimeType, 'image/png');
    assert.equal(shot.buffer.length, shot.bytes);
    assert.ok(shot.buffer.length > 0);

    const status = await session.status();
    assert.equal(status.connected, true);
    assert.equal(status.server.running, true);
  } finally {
    await session.close();
    await stopFakeAddon(handle);
  }
});

test('facade: doctor aggregates discovery and add-on checks', async () => {
  const handle = await startFakeAddon();
  const core = createAmxEngine({ port: handle.port, blenderExe: BLENDER_EXE });
  try {
    const report = await core.doctor({ probeVersion: false });
    assert.equal(report.engine, 'dsh-blender-amx');
    assert.equal(report.checks.find((item) => item.name === 'discovery').ok, true);
    assert.equal(report.checks.find((item) => item.name === 'attach').ok, true);
    assert.equal(report.checks.find((item) => item.name === 'exec').ok, true);
    assert.equal(report.ok, true);
  } finally {
    await core.close();
    await stopFakeAddon(handle);
  }
});

test('facade: exec and capture return usable payloads', async () => {
  const handle = await startFakeAddon();
  const core = createAmxEngine({ port: handle.port });
  try {
    await core.attach();
    const result = await core.exec('result = 6 * 7');
    assert.equal(result.result, '42');
    const shot = await core.capture({ maxBytes: 1024 * 1024 });
    assert.ok(shot.buffer.length > 0);
    assert.equal(shot.method, 'fake');
  } finally {
    await core.close();
    await stopFakeAddon(handle);
  }
});

test('fixture files exist where the engine expects them', () => {
  assert.equal(fs.existsSync(path.join(HERE, '..', 'addon', 'amx_addon.py')), true);
  assert.equal(fs.existsSync(path.join(HERE, '..', 'addon', 'bootstrap.py')), true);
  assert.equal(fs.existsSync(FIXTURE), true);
});
