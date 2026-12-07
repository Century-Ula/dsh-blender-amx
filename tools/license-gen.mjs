#!/usr/bin/env node
/**
 * dsh-Blender-Amx licence tooling (P4).
 *
 *   node tools/license-gen.mjs keygen  --out-dir keys
 *   node tools/license-gen.mjs issue   --key keys/private.pem --customer ACME --plan pro --days 365 [--machine fp-xxxx] --out acme.license
 *   node tools/license-gen.mjs verify  --token acme.license [--public-key keys/public.pem] [--json]
 *   node tools/license-gen.mjs inspect --token acme.license [--json]
 *   node tools/license-gen.mjs fingerprint
 *
 * `keygen` prints the raw public key to paste into
 * `EMBEDDED_PUBLIC_KEY` in core/licensing.mjs (tools/build-dist.mjs can bake it
 * for you with `--public-key`). Keep the private key offline: it is the licence
 * signing authority and must never enter the repository or a release archive.
 */

import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import {
  LICENSE_PREFIX,
  LicenseError,
  generateKeyPair,
  issueLicense,
  machineFingerprint,
  verifyLicense,
} from '../core/licensing.mjs';

const USAGE = `dsh-Blender-Amx licence tool

  keygen       generate an Ed25519 key pair
  issue        sign a licence token
  verify       verify a licence token
  inspect      decode a licence payload without verifying (diagnostics only)
  fingerprint  print this machine's fingerprint

Run \`node tools/license-gen.mjs <command> --help\` for command options.`;

function parse(argv) {
  const out = { _: [] };
  for (let i = 0; i < argv.length; i += 1) {
    const token = argv[i];
    if (!token.startsWith('--')) { out._.push(token); continue; }
    const name = token.slice(2);
    if (name === 'help') { out.help = true; continue; }
    const next = argv[i + 1];
    if (next === undefined || next.startsWith('--')) { out[name] = true; continue; }
    out[name] = next;
    i += 1;
  }
  return out;
}

function fail(message) {
  console.error(`error: ${message}`);
  process.exit(1);
}

function days(ms) {
  return Math.round(ms / 86400000);
}

function expiresTimestamp(value) {
  if (!value) return undefined;
  if (/^\d+$/.test(value)) return Number(value);
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) throw new Error(`cannot parse --expires '${value}' (use YYYY-MM-DD or epoch ms)`);
  return parsed;
}

function printLicense(result, asJson) {
  if (asJson) { console.log(JSON.stringify(result, null, 2)); return; }
  console.log(`state      : ${result.ok ? 'OK' : 'FAILED'}`);
  console.log(`mode       : ${result.mode}`);
  console.log(`reason     : ${result.reason}`);
  if (result.payload) {
    const p = result.payload;
    console.log(`licence    : ${p.id} (v${p.v})`);
    console.log(`customer   : ${p.customer || '(none)'}   plan: ${p.plan || '(none)'}`);
    console.log(`issued     : ${new Date(p.issuedAt).toISOString()}`);
    console.log(`expires    : ${p.expiresAt ? new Date(p.expiresAt).toISOString() : 'never'}`);
    if (p.expiresAt) console.log(`days left  : ${days(p.expiresAt - Date.now())}`);
    if (p.machine) console.log(`machine    : ${p.machine}`);
    if (Array.isArray(p.features) && p.features.length) console.log(`features   : ${p.features.join(', ')}`);
  }
  console.log(`machine id : ${result.machine}`);
  if (result.source) console.log(`token from : ${result.source}`);
}

async function main() {
  const [command, ...rest] = process.argv.slice(2);
  if (!command || command === '--help' || command === 'help') { console.log(USAGE); return; }
  const args = parse(rest);
  if (args.help) { console.log(USAGE); return; }

  if (command === 'keygen') {
    const outDir = args['out-dir'] || args.out || '.';
    fs.mkdirSync(outDir, { recursive: true });
    const pair = generateKeyPair();
    const privatePath = path.join(outDir, 'private.pem');
    const publicPath = path.join(outDir, 'public.pem');
    const rawPath = path.join(outDir, 'public-raw.txt');
    fs.writeFileSync(privatePath, pair.privateKeyPem, { mode: 0o600 });
    fs.writeFileSync(publicPath, pair.publicKeyPem);
    fs.writeFileSync(rawPath, `${pair.publicKeyRaw}\n`);
    console.log(`private key : ${privatePath}   (KEEP OFFLINE, never commit, never ship)`);
    console.log(`public key  : ${publicPath}`);
    console.log(`raw key     : ${pair.publicKeyRaw}`);
    console.log(`             ^ paste into EMBEDDED_PUBLIC_KEY (core/licensing.mjs) or pass --public-key when building`);
    return;
  }

  if (command === 'issue') {
    if (!args.key) fail('--key <private.pem> is required');
    const privateKey = fs.readFileSync(args.key, 'utf8');
    const payload = {
      customer: args.customer || 'unknown',
      plan: args.plan || 'pro',
    };
    if (args.id) payload.id = args.id;
    const expiresAt = expiresTimestamp(args.expires) ?? (args.days ? Date.now() + Number(args.days) * 86400000 : undefined);
    if (expiresAt) payload.expiresAt = expiresAt;
    if (args.machine === 'auto') payload.machine = machineFingerprint();
    else if (typeof args.machine === 'string') payload.machine = args.machine;
    if (args.features) payload.features = String(args.features).split(',').map((f) => f.trim()).filter(Boolean);
    const token = issueLicense(payload, privateKey);
    if (args.out) {
      fs.writeFileSync(args.out, `${token}\n`);
      console.log(`licence written: ${args.out} (${token.length} chars)`);
    } else {
      console.log(token);
    }
    return;
  }

  if (command === 'verify' || command === 'inspect') {
    const token = args.token ? (fs.existsSync(args.token) ? fs.readFileSync(args.token, 'utf8').trim() : String(args.token)) : '';
    if (!token) fail('--token <file|token> is required');
    if (command === 'inspect') {
      const parts = token.split('.');
      if (parts.length !== 3 || parts[0] !== LICENSE_PREFIX) fail('not a dsh-Blender-Amx licence token');
      const payload = JSON.parse(Buffer.from(parts[1].replace(/-/g, '+').replace(/_/g, '/'), 'base64').toString('utf8'));
      if (args.json) console.log(JSON.stringify(payload, null, 2));
      else {
        printLicense(
          { ok: true, mode: 'inspect', reason: 'payload decoded (signature NOT checked)', payload, machine: machineFingerprint(), expiresInDays: payload.expiresAt ? days(payload.expiresAt - Date.now()) : null },
          false,
        );
      }
      return;
    }
    const publicKey = args['public-key']
      ? (fs.existsSync(args['public-key']) ? fs.readFileSync(args['public-key'], 'utf8').trim() : String(args['public-key']))
      : undefined;
    const result = verifyLicense(token, {
      publicKey,
      machine: typeof args.machine === 'string' ? args.machine : undefined,
    });
    printLicense({ ...result, machine: typeof args.machine === 'string' ? args.machine : machineFingerprint() }, Boolean(args.json));
    process.exitCode = result.ok ? 0 : 1;
    return;
  }

  if (command === 'fingerprint') {
    console.log(machineFingerprint());
    return;
  }

  fail(`unknown command '${command}'\n\n${USAGE}`);
}

main().catch((error) => {
  if (error instanceof LicenseError) fail(`${error.reason}: ${error.message}`);
  fail(error && error.message ? error.message : String(error));
});
