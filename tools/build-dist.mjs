#!/usr/bin/env node
/**
 * Build the distributable dsh-Blender-Amx archive.
 *
 *   node tools/build-dist.mjs [--out <dir>] [--no-scan]
 *
 * Produces <root>/dist/dsh-blender-amx-<version>.zip with the runtime payload only
 * (no tests, logs, or build tooling), plus BUILD_INFO.json inside the archive.
 * The build refuses to run when a private key or credential-looking string is
 * found in the payload.
 */

import fs from 'node:fs';
import path from 'node:path';
import zlib from 'node:zlib';
import crypto from 'node:crypto';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(fileURLToPath(new URL('..', import.meta.url)));
const pkg = JSON.parse(fs.readFileSync(path.join(ROOT, 'package.json'), 'utf8'));

const FLAG_OUT = readFlag('--out');
const SKIP_SCAN = process.argv.includes('--no-scan');

const DIST_DIR = path.resolve(FLAG_OUT || path.join(ROOT, 'dist'));
const ARCHIVE_NAME = `dsh-blender-amx-${pkg.version}.zip`;
const ARCHIVE_PATH = path.join(DIST_DIR, ARCHIVE_NAME);

const ROOT_FILES = ['package.json', 'README.md', 'CHANGELOG.md', 'LICENSE', 'cordis.patch.yml'];
const DIRS = ['addon', 'adapter', 'core', 'docs'];
const TOOL_FILES = ['tools/license-gen.mjs'];
const BUILD_INFO_NAME = 'BUILD_INFO.json';

function readFlag(name) {
  const index = process.argv.indexOf(name);
  return index >= 0 ? process.argv[index + 1] : undefined;
}

function walk(dir, prefix, out) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name))) {
    const abs = path.join(dir, entry.name);
    const rel = prefix ? `${prefix}/${entry.name}` : entry.name;
    if (entry.isDirectory()) {
      if (entry.name === '__pycache__' || entry.name === 'logs' || entry.name === '_tmp') continue;
      walk(abs, rel, out);
    } else if (entry.isFile()) {
      if (/\.(pyc|pyo|bak|log)$/i.test(entry.name)) continue;
      out.push({ rel, abs });
    }
  }
}

function collect() {
  const files = [];
  for (const name of ROOT_FILES) {
    const abs = path.join(ROOT, name);
    if (!fs.existsSync(abs)) throw new Error(`missing required payload file: ${name}`);
    files.push({ rel: name, abs });
  }
  for (const dir of DIRS) walk(path.join(ROOT, dir), dir, files);
  for (const name of TOOL_FILES) {
    const abs = path.join(ROOT, name);
    if (!fs.existsSync(abs)) throw new Error(`missing required payload file: ${name}`);
    files.push({ rel: name, abs });
  }
  return files;
}

const SECRET_PATTERNS = [
  { id: 'open-cloud-key', re: /openCloudKey["']?\s*[:=]\s*["'][^"']{12,}["']/ },
  { id: 'github-token', re: /\b(gho|ghp|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b/ },
  { id: 'github-pat', re: /\bgithub_pat_[A-Za-z0-9_]{20,}\b/ },
  { id: 'private-key', re: /-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----/ },
  { id: 'aws-key', re: /\bAKIA[0-9A-Z]{16}\b/ },
];

function scanSecrets(files) {
  const hits = [];
  for (const file of files) {
    const text = fs.readFileSync(file.abs, 'utf8');
    for (const pattern of SECRET_PATTERNS) {
      if (pattern.re.test(text)) hits.push({ file: file.rel, pattern: pattern.id });
    }
  }
  return hits;
}

function readEmbeddedPublicKey() {
  const source = fs.readFileSync(path.join(ROOT, 'core', 'licensing.mjs'), 'utf8');
  const match = source.match(/EMBEDDED_PUBLIC_KEY\s*=\s*'([^']*)'/);
  return match ? match[1] : '';
}

// ---- minimal deterministic ZIP writer (deflate, UTF-8 names, no deps) ----

const CRC_TABLE = (() => {
  const table = new Int32Array(256);
  for (let n = 0; n < 256; n += 1) {
    let c = n;
    for (let k = 0; k < 8; k += 1) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    table[n] = c;
  }
  return table;
})();

function crc32(buffer) {
  let crc = -1;
  for (let i = 0; i < buffer.length; i += 1) crc = (crc >>> 8) ^ CRC_TABLE[(crc ^ buffer[i]) & 0xff];
  return (crc ^ -1) >>> 0;
}

function dosDateTime(date = new Date()) {
  const time = (date.getHours() << 11) | (date.getMinutes() << 5) | Math.floor(date.getSeconds() / 2);
  const day = ((date.getFullYear() - 1980) << 9) | ((date.getMonth() + 1) << 5) | date.getDate();
  return { time, day };
}

function writeZip(entries) {
  const { time, day } = dosDateTime();
  const localParts = [];
  const centralParts = [];
  let offset = 0;

  for (const entry of entries) {
    const name = Buffer.from(entry.rel.replace(/\\/g, '/'), 'utf8');
    const raw = entry.data;
    const compressed = zlib.deflateRawSync(raw, { level: 9 });
    const useDeflate = compressed.length < raw.length;
    const payload = useDeflate ? compressed : raw;
    const method = useDeflate ? 8 : 0;
    const crc = crc32(raw);

    const local = Buffer.alloc(30);
    local.writeUInt32LE(0x04034b50, 0);
    local.writeUInt16LE(20, 4);
    local.writeUInt16LE(0x0800, 6);
    local.writeUInt16LE(method, 8);
    local.writeUInt16LE(time, 10);
    local.writeUInt16LE(day, 12);
    local.writeUInt32LE(crc, 14);
    local.writeUInt32LE(payload.length, 18);
    local.writeUInt32LE(raw.length, 22);
    local.writeUInt16LE(name.length, 26);
    local.writeUInt16LE(0, 28);
    localParts.push(local, name, payload);

    const central = Buffer.alloc(46);
    central.writeUInt32LE(0x02014b50, 0);
    central.writeUInt16LE(20, 4);
    central.writeUInt16LE(20, 6);
    central.writeUInt16LE(0x0800, 8);
    central.writeUInt16LE(method, 10);
    central.writeUInt16LE(time, 12);
    central.writeUInt16LE(day, 14);
    central.writeUInt32LE(crc, 16);
    central.writeUInt32LE(payload.length, 20);
    central.writeUInt32LE(raw.length, 24);
    central.writeUInt16LE(name.length, 28);
    central.writeUInt16LE(0, 30);
    central.writeUInt16LE(0, 32);
    central.writeUInt16LE(0, 34);
    central.writeUInt16LE(0, 36);
    central.writeUInt32LE(0, 38);
    central.writeUInt32LE(offset, 42);
    centralParts.push(central, name);

    offset += local.length + name.length + payload.length;
  }

  const centralBuffer = Buffer.concat(centralParts);
  const eocd = Buffer.alloc(22);
  eocd.writeUInt32LE(0x06054b50, 0);
  eocd.writeUInt16LE(0, 4);
  eocd.writeUInt16LE(0, 6);
  eocd.writeUInt16LE(entries.length, 8);
  eocd.writeUInt16LE(entries.length, 10);
  eocd.writeUInt32LE(centralBuffer.length, 12);
  eocd.writeUInt32LE(offset, 16);
  eocd.writeUInt16LE(0, 20);

  return Buffer.concat([...localParts, centralBuffer, eocd]);
}

// ---- main ----

function main() {
  const files = collect();
  if (!SKIP_SCAN) {
    const hits = scanSecrets(files);
    if (hits.length) {
      console.error('secret scan failed:');
      for (const hit of hits) console.error(`  - ${hit.file}: ${hit.pattern}`);
      process.exit(2);
    }
  }

  const embeddedKey = readEmbeddedPublicKey();
  const buildInfo = {
    name: pkg.name,
    version: pkg.version,
    builtAt: new Date().toISOString(),
    node: process.version,
    licensePublicKeyEmbedded: embeddedKey.length > 0,
    licenseMode: embeddedKey.length > 0 ? 'production' : 'dev',
    fileCount: files.length + 1,
    files: files.map((file) => file.rel).sort(),
  };

  const entries = files.map((file) => ({ rel: file.rel, data: fs.readFileSync(file.abs) }));
  entries.push({ rel: BUILD_INFO_NAME, data: Buffer.from(JSON.stringify(buildInfo, null, 2) + '\n', 'utf8') });
  entries.sort((a, b) => a.rel.localeCompare(b.rel));

  const archive = writeZip(entries);
  fs.mkdirSync(DIST_DIR, { recursive: true });
  fs.writeFileSync(ARCHIVE_PATH, archive);

  const digest = cryptoHash(archive);
  console.log(JSON.stringify({
    ok: true,
    archive: ARCHIVE_PATH,
    bytes: archive.length,
    sha256: digest,
    files: entries.length,
    licenseMode: buildInfo.licenseMode,
  }, null, 2));
}

function cryptoHash(buffer) {
  return crypto.createHash('sha256').update(buffer).digest('hex');
}

main();
