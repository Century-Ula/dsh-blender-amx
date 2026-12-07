#!/usr/bin/env node
// Dev-only: build docs/contract-manifest.json from the upstream plan catalog.
//
// The manifest records *names only* (family + op suffix). It is the parity
// baseline for dsh-blender-amx's own contract layer; no upstream code, help text or
// descriptions are copied here.
//
// Usage:
//   node tools/extract-contract.mjs                       # read _tmp/upstream-catalog.json
//   node tools/extract-contract.mjs --url http://127.0.0.1:9877/plan
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const OUT = path.join(ROOT, 'docs', 'contract-manifest.json');
const SOURCE = path.join(ROOT, '_tmp', 'upstream-catalog.json');

const urlArg = (() => {
  const i = process.argv.indexOf('--url');
  return i >= 0 ? process.argv[i + 1] : '';
})();

async function readCatalog() {
  if (urlArg) {
    const res = await fetch(urlArg, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ op: 'catalog', args: {} }),
    });
    if (!res.ok) throw new Error(`catalog request failed: HTTP ${res.status}`);
    return await res.json();
  }
  if (fs.existsSync(SOURCE)) return JSON.parse(fs.readFileSync(SOURCE, 'utf8'));
  throw new Error(`missing ${SOURCE}; pass --url http://127.0.0.1:9877/plan or fetch it first`);
}

function parseCatalogText(text) {
  const families = [];
  let current = null;
  for (const raw of text.split(/\r?\n/)) {
    const head = raw.match(/^·\s*([a-z][a-z0-9_]*)\s*[：:（(]/);
    if (head) {
      current = { family: head[1], ops: [] };
      families.push(current);
      continue;
    }
    const ops = raw.match(/^\s+ops:\s*(.+)$/);
    if (ops && current) {
      const names = ops[1]
        .trim()
        .split(/\s+/)
        .map((name) => name.replace(/[^\w]+$/, ''))
        .filter(Boolean);
      current.ops = Array.from(new Set(names));
    }
  }
  return families.filter((family) => family.ops.length > 0 || family.family === 'plan');
}

const payload = await readCatalog();
const result = payload.result || payload;
if (!result || typeof result.text !== 'string') throw new Error('catalog payload has no text field');

const families = parseCatalogText(result.text);
if (!families.length) throw new Error('parsed 0 families from catalog text');

const manifest = {
  generatedAt: new Date().toISOString(),
  source: urlArg || 'upstream-catalog.json',
  upstream: {
    pluginVersion: result.provenance?.pluginVersion || null,
    catalogHash: result.provenance?.catalogHash || null,
    opsCount: result.ops_count ?? null,
  },
  counts: {
    families: families.length,
    ops: families.reduce((sum, family) => sum + family.ops.length, 0),
  },
  families,
};

fs.mkdirSync(path.dirname(OUT), { recursive: true });
fs.writeFileSync(OUT, JSON.stringify(manifest, null, 2) + '\n');

console.log(
  `wrote ${path.relative(ROOT, OUT)}: ${manifest.counts.families} families / ${manifest.counts.ops} ops` +
    (result.ops_count != null && result.ops_count !== manifest.counts.ops
      ? ` (upstream reports ${result.ops_count})`
      : ''),
);
