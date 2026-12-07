#!/usr/bin/env node
/**
 * Minimal dsh-Blender-Amx-protocol server used by tests. Speaks the same wire
 * protocol as addon/amx_addon.py without requiring a Blender install,
 * so transport/session/facade logic can be exercised offline.
 *
 * Prints "FAKE_ADDON_PORT <n>" once listening (port 0 => ephemeral).
 */

import net from 'node:net';

const PORT = Number(process.env.FAKE_PORT || 0);
const SILENT = process.env.FAKE_ADDON_SILENT === '1';
const PACKET = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==',
  'base64',
);

let paused = false;
const kernel = new Map();

const server = net.createServer((socket) => {
  let buffer = Buffer.alloc(0);
  socket.on('data', (chunk) => {
    buffer = Buffer.concat([buffer, chunk]);
    let index = buffer.indexOf(0x0a);
    while (index !== -1) {
      const line = buffer.subarray(0, index);
      buffer = buffer.subarray(index + 1);
      if (line.length > 0) handle(socket, JSON.parse(line.toString('utf8')));
      index = buffer.indexOf(0x0a);
    }
  });
  socket.on('error', () => {});
});

function reply(socket, id, payload) {
  socket.write(JSON.stringify({ v: 1, id, ...payload }) + '\n');
}

function ok(socket, id, result) {
  reply(socket, id, { ok: true, result });
}

function fail(socket, id, code, message) {
  reply(socket, id, { ok: false, error: { code, message } });
}

function handle(socket, request) {
  const { id, op, args = {} } = request;
  if (SILENT) return;
  switch (op) {
    case 'hello':
      return ok(socket, id, {
        addon: 'dsh-blender-amx',
        addonVersion: '0.1.0',
        protocol: 1,
        blender: { version: '5.1.2', platform: 'win32', background: false },
        scene: { name: 'Scene', objects: 3, mode: 'OBJECT', engine: 'BLENDER_EEVEE' },
        server: { running: true, port: PORT, clients: 1, served: 0 },
      });
    case 'ping':
      return ok(socket, id, { pong: true, echo: args.echo });
    case 'info':
      return ok(socket, id, {
        blender: { version: '5.1.2', platform: 'win32' },
        scene: { name: 'Scene', objects: 3, mode: 'OBJECT' },
        server: { running: true, port: PORT },
      });
    case 'status':
      return ok(socket, id, { server: { running: true, paused, port: PORT }, kernel: [...kernel.keys()] });
    case 'pause':
      paused = true;
      return ok(socket, id, { paused: true });
    case 'resume':
      paused = false;
      return ok(socket, id, { paused: false });
    case 'exec': {
      if (paused) return fail(socket, id, 'PAUSED', 'engine is paused');
      const code = String(args.code || '');
      if (/boom/.test(code)) return fail(socket, id, 'EXEC_ERROR', 'boom');
      if (/6 \* 7/.test(code)) kernel.set('result', '42');
      return ok(socket, id, { ok: true, stdout: '', stderr: '', result: '42', kernelKeys: [...kernel.keys()], executedMs: 1 });
    }
    case 'capture':
      return ok(socket, id, { method: 'fake', mimeType: 'image/png', bytes: PACKET.length, base64: PACKET.toString('base64') });
    case 'silent':
      return undefined;
    default:
      return fail(socket, id, 'UNKNOWN_OP', `unknown op '${op}'`);
  }
}

server.listen(PORT, '127.0.0.1', () => {
  console.log(`FAKE_ADDON_PORT ${server.address().port}`);
});

process.on('SIGTERM', () => server.close(() => process.exit(0)));
