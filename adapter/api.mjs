/**
 * HTTP API behind the standalone `/amx` console page (v2.0.0 dropped the DSH
 * sidebar panel; the API is unchanged, only its consumer moved).
 *
 * The console page is deliberately dumb: it never imports host internals, it just
 * calls these JSON endpoints on the same origin. That keeps the browser bundle
 * free of generated Remotes and makes the panel and the console page share one
 * code path (`POST /run` is whatever `/dsh-blender-amx` clicked).
 *
 * Routes (mounted under API_PREFIX):
 *   GET  /status                     plugin + engine + licence snapshot
 *   GET  /ops[?family=&q=]           contract catalogue (needs a live session)
 *   GET  /help?op=<name>             one op's signature/help
 *   GET  /log[?lines=200]            tail of the startup log
 *   GET  /jobs[?id=]                 job ledger
 *   POST /see   {mode,maxSize}       viewport/render frame as base64
 *   POST /run   {code,persistent}    arbitrary bpy code in the live session
 *   POST /call  {op,args,holder}     one contract op
 *   POST /jobs  {code,capture,title} start a headless job
 *   POST /jobs/cancel {id}           cancel a job
 *
 * Every response is `{ ok, ... }`; failures are `{ ok:false, error:{code,message} }`
 * with a 4xx/5xx status so `fetch` callers can branch on either signal.
 */

import fs from 'node:fs';
import { formatError } from '../core/protocol.mjs';

export const API_PREFIX = '/amx/api';

const JSON_HEADERS = { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' };
const MAX_BODY_BYTES = 4 * 1024 * 1024;
const MAX_LOG_LINES = 2000;

function send(res, status, body) {
  const text = JSON.stringify(body);
  res.writeHead(status, { ...JSON_HEADERS, 'content-length': Buffer.byteLength(text) });
  res.end(text);
}

function fail(res, error, fallbackStatus = 500) {
  const shaped = formatError(error);
  const status = shaped.code === 'BAD_ARGS' ? 400 : shaped.code === 'NO_SESSION' ? 503 : fallbackStatus;
  send(res, status, { ok: false, error: shaped });
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    req.on('data', (chunk) => {
      size += chunk.length;
      if (size > MAX_BODY_BYTES) {
        reject(Object.assign(new Error('request body too large'), { code: 'BAD_ARGS' }));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      const raw = Buffer.concat(chunks).toString('utf8').trim();
      if (!raw) return resolve({});
      try {
        const parsed = JSON.parse(raw);
        resolve(parsed && typeof parsed === 'object' ? parsed : {});
      } catch {
        reject(Object.assign(new Error('request body is not valid JSON'), { code: 'BAD_ARGS' }));
      }
    });
    req.on('error', reject);
  });
}

/** Read the last N lines without loading a multi-megabyte log into memory. */
function tailFile(file, lines) {
  try {
    const stat = fs.statSync(file);
    const window = Math.min(stat.size, 512 * 1024);
    const fd = fs.openSync(file, 'r');
    try {
      const buffer = Buffer.alloc(window);
      fs.readSync(fd, buffer, 0, window, stat.size - window);
      const text = buffer.toString('utf8');
      const all = text.split(/\r?\n/);
      // A partial first line is expected when the window starts mid-file.
      if (window < stat.size) all.shift();
      return all.filter((line, index) => line.length > 0 || index < all.length - 1).slice(-lines);
    } finally {
      fs.closeSync(fd);
    }
  } catch (error) {
    return [`(log unavailable: ${formatError(error).message})`];
  }
}

/**
 * @param {object} options
 * @param {import('./connection.mjs').CoreConnection} options.connection
 * @param {string} options.logPath             absolute path of startup.log
 * @param {() => object} options.snapshot      plugin identity/health record
 * @param {(line: string) => void} [options.log]
 */
export function createApi({ connection, logPath, snapshot, log = () => {} }) {
  const core = () => connection.core;

  async function ensure() {
    return connection.ensure();
  }

  return async function handle(req, res) {
    let url;
    try {
      url = new URL(req.url || '/', 'http://localhost');
    } catch {
      return fail(res, Object.assign(new Error('bad request url'), { code: 'BAD_ARGS' }), 400);
    }

    const route = (url.pathname.startsWith(API_PREFIX) ? url.pathname.slice(API_PREFIX.length) : url.pathname) || '/';
    const method = String(req.method || 'GET').toUpperCase();

    try {
      if (method === 'GET' && route === '/status') {
        let status;
        try {
          status = await connection.status();
        } catch (error) {
          status = { ok: false, error: formatError(error) };
        }
        return send(res, 200, { ok: true, ...snapshot(), status });
      }

      if (method === 'GET' && route === '/log') {
        const requested = Number(url.searchParams.get('lines') || 200);
        const lines = Math.max(1, Math.min(MAX_LOG_LINES, Number.isFinite(requested) ? requested : 200));
        return send(res, 200, { ok: true, path: logPath, lines: tailFile(logPath, lines) });
      }

      if (method === 'GET' && route === '/ops') {
        const family = url.searchParams.get('family') || undefined;
        await ensure();
        const catalog = await core().opsCatalog({ family });
        return send(res, 200, { ok: true, catalog });
      }

      if (method === 'GET' && route === '/help') {
        const op = url.searchParams.get('op');
        const family = url.searchParams.get('family');
        if (!op && !family) throw Object.assign(new Error('help needs ?op= or ?family='), { code: 'BAD_ARGS' });
        await ensure();
        const help = await core().opsHelp({ op, family });
        return send(res, 200, { ok: true, help });
      }

      if (method === 'GET' && route === '/jobs') {
        const id = url.searchParams.get('id');
        return send(res, 200, { ok: true, jobs: id ? core().jobGet(id) : core().jobList({ limit: 50 }) });
      }

      if (method === 'POST' && route === '/see') {
        const body = await readBody(req);
        await ensure();
        const shot = await core().capture({ mode: body.mode || 'auto', maxSize: body.maxSize });
        log(`see: ${shot.bytes || '?'} bytes`);
        return send(res, 200, {
          ok: true,
          image: { data: shot.base64, mimeType: shot.mimeType || 'image/png' },
          meta: { bytes: shot.bytes, width: shot.width, height: shot.height, mode: shot.mode, elapsedMs: shot.elapsedMs },
        });
      }

      if (method === 'POST' && route === '/run') {
        const body = await readBody(req);
        const code = typeof body.code === 'string' ? body.code : '';
        if (!code.trim()) throw Object.assign(new Error("'code' is required"), { code: 'BAD_ARGS' });
        await ensure();
        const result = await core().exec(code, { persistent: body.persistent !== false });
        return send(res, 200, { ok: true, result });
      }

      if (method === 'POST' && route === '/call') {
        const body = await readBody(req);
        if (!body.op) throw Object.assign(new Error("'op' is required"), { code: 'BAD_ARGS' });
        await ensure();
        const result = await core().opsCall(String(body.op), body.args || {}, {
          holder: body.holder || 'panel',
          forceLease: body.force === true,
        });
        return send(res, 200, { ok: true, result });
      }

      if (method === 'POST' && route === '/jobs') {
        const body = await readBody(req);
        const job = await core().jobStart({
          code: String(body.code || ''),
          capture: body.capture === true,
          title: body.title || '',
        });
        return send(res, 200, { ok: true, job });
      }

      if (method === 'POST' && route === '/jobs/cancel') {
        const body = await readBody(req);
        if (!body.id) throw Object.assign(new Error("'id' is required"), { code: 'BAD_ARGS' });
        return send(res, 200, { ok: true, job: await core().jobCancel(String(body.id)) });
      }

      return fail(res, Object.assign(new Error(`no such endpoint: ${method} ${route}`), { code: 'NOT_FOUND' }), 404);
    } catch (error) {
      return fail(res, error);
    }
  };
}
