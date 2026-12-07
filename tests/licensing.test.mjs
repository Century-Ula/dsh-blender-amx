import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import test from 'node:test';
import {
  EMBEDDED_PUBLIC_KEY,
  LICENSE_PREFIX,
  LicenseError,
  generateKeyPair,
  issueLicense,
  licenseStatus,
  machineFingerprint,
  rawPublicKey,
  verifyLicense,
} from '../core/licensing.mjs';

const pair = generateKeyPair();
const other = generateKeyPair();
const rawKey = rawPublicKey(pair.publicKeyPem);

test('key pair: raw public key is the 32-byte JWK x-coordinate of the PEM key', () => {
  assert.equal(typeof rawKey, 'string');
  assert.equal(Buffer.from(rawKey.replace(/-/g, '+').replace(/_/g, '/'), 'base64').length, 32);
  const pemAsText = pair.publicKeyPem;
  assert.match(pemAsText, /BEGIN PUBLIC KEY/);
});

test('issue/verify: a signed licence verifies with both PEM and raw public keys', () => {
  const token = issueLicense({ customer: 'ACME', plan: 'pro' }, pair.privateKeyPem);
  assert.ok(token.startsWith(`${LICENSE_PREFIX}.`));
  assert.equal(token.split('.').length, 3);
  for (const publicKey of [pair.publicKeyPem, rawKey]) {
    const result = verifyLicense(token, { publicKey, machine: machineFingerprint() });
    assert.equal(result.ok, true);
    assert.equal(result.mode, 'licensed');
    assert.equal(result.payload.customer, 'ACME');
    assert.equal(result.payload.plan, 'pro');
  }
});

test('verify: a tampered payload is rejected by the signature', () => {
  const token = issueLicense({ customer: 'ACME', plan: 'pro' }, pair.privateKeyPem);
  const [prefix, body, signature] = token.split('.');
  const payload = JSON.parse(Buffer.from(body, 'base64').toString('utf8'));
  payload.plan = 'team';
  const tampered = `${prefix}.${Buffer.from(JSON.stringify(payload)).toString('base64').replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')}.${signature}`;
  assert.throws(() => verifyLicense(tampered, { publicKey: pair.publicKeyPem }), (error) => {
    assert.ok(error instanceof LicenseError);
    assert.equal(error.reason, 'bad-signature');
    return true;
  });
});

test('verify: a licence signed by another key is rejected', () => {
  const token = issueLicense({ customer: 'ACME', plan: 'pro' }, other.privateKeyPem);
  assert.throws(() => verifyLicense(token, { publicKey: pair.publicKeyPem }), /signature does not match/);
});

test('verify: expiry is enforced', () => {
  const token = issueLicense({ customer: 'ACME', plan: 'pro', expiresAt: Date.now() - 1000 }, pair.privateKeyPem);
  const result = verifyLicense(token, { publicKey: pair.publicKeyPem });
  assert.equal(result.ok, false);
  assert.equal(result.reason, 'licence expired');
});

test('verify: machine binding is enforced', () => {
  const token = issueLicense({ customer: 'ACME', plan: 'pro', machine: 'fp-aaaaaaaaaaaa' }, pair.privateKeyPem);
  assert.equal(verifyLicense(token, { publicKey: pair.publicKeyPem, machine: 'fp-aaaaaaaaaaaa' }).ok, true);
  const wrong = verifyLicense(token, { publicKey: pair.publicKeyPem, machine: 'fp-bbbbbbbbbbbb' });
  assert.equal(wrong.ok, false);
  assert.match(wrong.reason, /bound to another machine/);
});

test('verify: required features are checked', () => {
  const token = issueLicense({ customer: 'ACME', plan: 'pro', features: ['headless'] }, pair.privateKeyPem);
  assert.equal(verifyLicense(token, { publicKey: pair.publicKeyPem, requireFeatures: ['headless'] }).ok, true);
  const missing = verifyLicense(token, { publicKey: pair.publicKeyPem, requireFeatures: ['headless', 'jobs'] });
  assert.equal(missing.ok, false);
  assert.match(missing.reason, /lacks feature\(s\): jobs/);
});

test('development build (no embedded key) allows everything as mode=dev', () => {
  const result = verifyLicense('', { publicKey: '' });
  assert.equal(result.ok, true);
  assert.equal(result.mode, 'dev');
  assert.equal(EMBEDDED_PUBLIC_KEY, '');
});

test('release build without a token reports unlicensed, not a crash', () => {
  const result = verifyLicense('', { publicKey: pair.publicKeyPem, allowDev: false });
  assert.equal(result.ok, false);
  assert.equal(result.mode, 'unlicensed');
  assert.match(result.reason, /no licence token/);
});

test('malformed tokens are rejected with a reason', () => {
  for (const token of ['nope', 'AMX1.only-two', 'XX1.abc.def']) {
    assert.throws(() => verifyLicense(token, { publicKey: pair.publicKeyPem }), (error) => {
      assert.ok(error instanceof LicenseError);
      return true;
    });
  }
});

test('machine fingerprint format is stable and documented', () => {
  const fingerprint = machineFingerprint();
  assert.match(fingerprint, /^fp-[0-9a-f]{12}$/);
  assert.equal(fingerprint, machineFingerprint());
});

test('licenseStatus: reports source and payload for a valid licence file', () => {
  const token = issueLicense({ customer: 'ACME', plan: 'pro', expiresAt: Date.now() + 30 * 86400000 }, pair.privateKeyPem);
  const status = licenseStatus({ token, publicKey: pair.publicKeyPem });
  assert.equal(status.ok, true);
  assert.equal(status.mode, 'licensed');
  assert.equal(status.tokenPresent, true);
  assert.equal(status.source, 'option');
  assert.ok(status.expiresInDays >= 29 && status.expiresInDays <= 30);
});

test('licenseStatus: dev build with no token is a healthy dev mode', () => {
  const status = licenseStatus({ publicKey: '', token: '' });
  assert.equal(status.ok, true);
  assert.equal(status.mode, 'dev');
  assert.equal(status.tokenPresent, false);
});

test('licence payloads carry version and id', () => {
  const payload = JSON.parse(Buffer.from(issueLicense({ customer: 'x', plan: 'pro' }, pair.privateKeyPem).split('.')[1], 'base64').toString('utf8'));
  assert.equal(payload.v, 1);
  assert.match(payload.id, /^lic-/);
  assert.ok(payload.issuedAt > 0);
});

test('signing is deterministic-verifiable across key object and PEM inputs', () => {
  const privateKey = crypto.createPrivateKey(pair.privateKeyPem);
  const token = issueLicense({ customer: 'key-object', plan: 'team' }, privateKey);
  const result = verifyLicense(token, { publicKey: pair.publicKeyPem });
  assert.equal(result.ok, true);
  assert.equal(result.payload.customer, 'key-object');
});
