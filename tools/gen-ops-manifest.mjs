#!/usr/bin/env node
// Generate ops/manifest.py from docs/contract-manifest.json (names only).
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const SRC = path.join(ROOT, 'docs', 'contract-manifest.json');
const OUT = path.join(ROOT, 'ops', 'manifest.py');

const manifest = JSON.parse(fs.readFileSync(SRC, 'utf8'));
const lines = [];
lines.push('"""Contract family/op names (generated — do not edit by hand).');
lines.push('');
lines.push('Names only: this file records the upstream 33-family / 217-op directory so our');
lines.push('own registry can report honest coverage. No upstream code or help text lives here.');
lines.push('Regenerate with: node tools/gen-ops-manifest.mjs');
lines.push('"""');
lines.push('');
lines.push(`CONTRACT_FAMILIES = ${JSON.stringify(Object.fromEntries(manifest.families.map((family) => [family.family, family.ops])), null, 4)}`);
lines.push('');
lines.push(`CONTRACT_COUNTS = ${JSON.stringify(manifest.counts)}`);
lines.push('');

fs.mkdirSync(path.dirname(OUT), { recursive: true });
fs.writeFileSync(OUT, lines.join('\n'));
console.log(`wrote ${path.relative(ROOT, OUT)} (${manifest.counts.families} families / ${manifest.counts.ops} ops)`);
