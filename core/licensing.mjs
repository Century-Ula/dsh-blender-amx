/**
 * Offline licence verification for dsh-Blender-Amx (P4).
 *
 * dsh-Blender-Amx is closed-source: the distributed build carries one Ed25519 public
 * key (as a raw base64url string) and never needs network access to check a
 * licence. A licence is a compact token:
 *
 *   AMX1.<base64url(payload JSON)>.<base64url(Ed25519 signature)>
 *
 * The payload is a small JSON object:
 *   {
 *     "v": 1,
 *     "id": "lic-...",            unique licence id
 *     "customer": "ACME",
 *     "plan": "pro" | "team" | "trial",
 *     "issuedAt": 1764000000000,  ms epoch
 *     "expiresAt": 1795536000000, optional; absent = perpetual
 *     "machine": "fp-0123456789ab", optional; absent = machine-independent
 *     "features": ["headless", "jobs", "txn"] optional
 *   }
 *
 * `EMBEDDED_PUBLIC_KEY` is empty in development: with no key the engine reports
 * `mode: 'dev'` and the licence gate allows everything. `tools/build-dist.mjs`
 * bakes the real key into the release build (it rewrites this constant), keeps
 * the private key out of the archive, and records a fingerprint in BUILD_INFO.
 *
 * Everything here is pure Node (node:crypto ed25519), no third-party code.
 */

import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { stateDir, envAny } from './brand.mjs';

export const LICENSE_PREFIX = 'AMX1';
/** Tokens minted before the 2.0.0 rename still verify. */
export const LEGACY_LICENSE_PREFIXES = ['BC1'];
export const LICENSE_VERSION = 1;
export const LICENSE_FILE_NAMES = ['dsh-blender-amx.license', 'license.txt', 'dsh-blender-amx.license.txt'];
export const LICENSE_ENV = 'AMX_LICENSE';

/**
 * Raw base64url Ed25519 public key (32 bytes) baked into release builds.
 * Empty string = development build, licence gate disabled.
 */
export const EMBEDDED_PUBLIC_KEY = '';

export class LicenseError extends Error {
  constructor(message, reason = 'invalid') {
    super(message);
    this.name = 'LicenseError';
    this.reason = reason;
  }
}

/* ------------------------------ machine id ------------------------------ */

function sha256Hex(value) {
  return crypto.createHash('sha256').update(value).digest('hex');
}

/**
 * Stable-ish machine fingerprint: hostname + platform + arch + OS user.
 * Deliberately not hardware-bound (motherboard IDs change with docks, VMs and
 * Windows resets); a licence can opt into binding with `machine`.
 */
export function machineFingerprint() {
  const user = (() => {
    try { return os.userInfo().username; } catch { return 'unknown'; }
  })();
  return `fp-${sha256Hex([os.hostname(), os.platform(), os.arch(), user].join('|')).slice(0, 12)}`;
}

/* -------------------------------- encoding ------------------------------- */

function b64url(buffer) {
  return Buffer.from(buffer).toString('base64').replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function b64urlDecode(text) {
  const padded = String(text).replace(/-/g, '+').replace(/_/g, '/');
  return Buffer.from(padded + '='.repeat((4 - (padded.length % 4)) % 4), 'base64');
}

/** Accepts a PEM public key or a raw base64url 32-byte Ed25519 key. */
export function publicKeyFrom(text) {
  const value = String(text || '').trim();
  if (!value) throw new LicenseError('public key is empty', 'no-public-key');
  if (value.includes('BEGIN PUBLIC KEY')) return crypto.createPublicKey(value);
  const raw = b64urlDecode(value);
  if (raw.length !== 32) throw new LicenseError(`raw public key must be 32 bytes, got ${raw.length}`, 'bad-public-key');
  return crypto.createPublicKey({ key: { kty: 'OKP', crv: 'Ed25519', x: b64url(raw) }, format: 'jwk' });
}

/** Convenience for keygen: raw base64url of the public key. */
export function rawPublicKey(publicKeyPem) {
  const key = typeof publicKeyPem === 'string' ? crypto.createPublicKey(publicKeyPem) : publicKeyPem;
  const jwk = key.export({ format: 'jwk' });
  return jwk.x;
}

/* --------------------------------- issue --------------------------------- */

export function generateKeyPair() {
  const { publicKey, privateKey } = crypto.generateKeyPairSync('ed25519');
  const publicKeyPem = publicKey.export({ format: 'pem', type: 'spki' }).toString();
  const privateKeyPem = privateKey.export({ format: 'pem', type: 'pkcs8' }).toString();
  return { publicKeyPem, privateKeyPem, publicKeyRaw: rawPublicKey(publicKey) };
}

/**
 * @param {object} payload licence fields (v/id filled in when absent)
 * @param {string|import('node:crypto').KeyObject} privateKeyPem
 * @returns {string} token
 */
export function issueLicense(payload, privateKeyPem) {
  const body = { v: LICENSE_VERSION, ...payload };
  if (!body.id) body.id = `lic-${Date.now().toString(36)}-${crypto.randomBytes(3).toString('hex')}`;
  if (!body.issuedAt) body.issuedAt = Date.now();
  const json = Buffer.from(JSON.stringify(body), 'utf8');
  const key = typeof privateKeyPem === 'string' ? crypto.createPrivateKey(privateKeyPem) : privateKeyPem;
  const signature = crypto.sign(null, json, key);
  return `${LICENSE_PREFIX}.${b64url(json)}.${b64url(signature)}`;
}

/* -------------------------------- verify --------------------------------- */

/**
 * Verify a licence token offline.
 *
 * @param {string} token
 * @param {object} [options]
 * @param {string} [options.publicKey] PEM or raw b64url; defaults to EMBEDDED_PUBLIC_KEY
 * @param {string} [options.machine] fingerprint to compare; defaults to machineFingerprint()
 * @param {number} [options.now]
 * @param {string[]} [options.requireFeatures]
 * @param {boolean} [options.allowDev] when true and no public key is configured, return dev mode
 * @returns {{ok:boolean, mode:'licensed'|'dev'|'unlicensed', reason:string, payload:object|null, expiresInDays:number|null}}
 */
export function verifyLicense(token, options = {}) {
  const publicKey = options.publicKey !== undefined ? options.publicKey : EMBEDDED_PUBLIC_KEY;
  const allowDev = options.allowDev !== false;
  const now = options.now || Date.now();
  const machine = options.machine || machineFingerprint();

  if (!publicKey) {
    if (allowDev) return { ok: true, mode: 'dev', reason: 'development build: no licence public key embedded', payload: null, expiresInDays: null };
    return { ok: false, mode: 'unlicensed', reason: 'this build has no licence public key', payload: null, expiresInDays: null };
  }
  if (!token) return { ok: false, mode: 'unlicensed', reason: 'no licence token provided', payload: null, expiresInDays: null };

  const parts = String(token).trim().split('.');
  if (parts.length !== 3) throw new LicenseError('licence token must have three dot-separated parts', 'malformed');
  const [prefix, bodyText, signatureText] = parts;
  if (prefix !== LICENSE_PREFIX && !LEGACY_LICENSE_PREFIXES.includes(prefix)) {
    throw new LicenseError(`unknown licence prefix '${prefix}'`, 'malformed');
  }

  const body = b64urlDecode(bodyText);
  const signature = b64urlDecode(signatureText);
  if (!crypto.verify(null, body, publicKeyFrom(publicKey), signature)) {
    throw new LicenseError('licence signature does not match', 'bad-signature');
  }

  let payload;
  try { payload = JSON.parse(body.toString('utf8')); } catch { throw new LicenseError('licence payload is not valid JSON', 'malformed'); }
  if (payload.v !== LICENSE_VERSION) throw new LicenseError(`unsupported licence version ${payload.v}`, 'bad-version');

  if (payload.expiresAt && now > Number(payload.expiresAt)) {
    return { ok: false, mode: 'unlicensed', reason: 'licence expired', payload, expiresInDays: 0 };
  }
  if (payload.machine && payload.machine !== machine) {
    return { ok: false, mode: 'unlicensed', reason: `licence is bound to another machine (${payload.machine} ≠ ${machine})`, payload, expiresInDays: null };
  }
  if (Array.isArray(options.requireFeatures)) {
    const granted = new Set(Array.isArray(payload.features) ? payload.features : []);
    const missing = options.requireFeatures.filter((feature) => !granted.has(feature));
    if (missing.length) return { ok: false, mode: 'unlicensed', reason: `licence lacks feature(s): ${missing.join(', ')}`, payload, expiresInDays: null };
  }
  const expiresInDays = payload.expiresAt ? Math.max(0, Math.round((payload.expiresAt - now) / 86400000)) : null;
  return { ok: true, mode: 'licensed', reason: 'ok', payload, expiresInDays };
}

/* ------------------------------- discovery ------------------------------- */

/**
 * Find the licence token: explicit value → env → files next to the package or in
 * the engine log directory.
 */
export function findLicenseToken(options = {}) {
  if (options.token) return { token: String(options.token), source: 'option' };
  const fromEnv = envAny('LICENSE');
  if (fromEnv) return { token: fromEnv, source: 'env' };
  const dirs = [
    options.packageRoot || process.cwd(),
    stateDir({ logDir: options.logDir }),
  ];
  for (const dir of dirs) {
    for (const file of LICENSE_FILE_NAMES) {
      const full = path.join(dir, file);
      try {
        const fs = require('node:fs');
        if (fs.existsSync(full)) return { token: fs.readFileSync(full, 'utf8').trim(), source: full };
      } catch { /* try the next location */ }
    }
  }
  return { token: '', source: 'none' };
}

/**
 * Full status used by the version route/CLI: dev builds report `dev`; release
 * builds report `licensed` / `unlicensed` with the reason and the machine id.
 */
export function licenseStatus(options = {}) {
  const { token, source } = options.token !== undefined
    ? { token: String(options.token || ''), source: 'option' }
    : findLicenseToken(options);
  const machine = options.machine || machineFingerprint();
  try {
    const result = verifyLicense(token, { ...options, machine });
    return { ...result, machine, source, tokenPresent: Boolean(token) };
  } catch (error) {
    return {
      ok: false,
      mode: 'unlicensed',
      reason: error instanceof LicenseError ? error.message : String(error && error.message),
      payload: null,
      expiresInDays: null,
      machine,
      source,
      tokenPresent: Boolean(token),
    };
  }
}
