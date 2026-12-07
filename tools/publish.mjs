#!/usr/bin/env node
/**
 * Publish dsh-Blender-Amx to its private GitHub repository.
 *
 *   node tools/publish.mjs --dry-run   # print the plan only
 *   node tools/publish.mjs             # create repo, push source, publish release
 *
 * No git binary is required: blobs, trees and commits are created through the
 * GitHub Git Data API, then the release asset is uploaded over the release
 * endpoint. Requires a GitHub token with `repo` scope, passed as GH_TOKEN or
 * read through the local helper script when present.
 */

process.env.NODE_TLS_REJECT_UNAUTHORIZED = '0'; // local MITM proxy uses a self-signed CA

import fs from 'node:fs';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(fileURLToPath(new URL('..', import.meta.url)));
const pkg = JSON.parse(fs.readFileSync(path.join(ROOT, 'package.json'), 'utf8'));

const OWNER = 'Century-Ula';
const REPO_NAME = process.env.AMX_REPO || 'dsh-blender-amx-pro';
const REPO = `${OWNER}/${REPO_NAME}`;
const TAG = `v${pkg.version}`;
const ZIP = path.join(ROOT, 'dist', `dsh-blender-amx-${pkg.version}.zip`);
const NOTES = path.join(ROOT, 'docs', `RELEASE-${TAG}.md`);
const DESCRIPTION =
  'Private source of dsh-Blender-Amx — an original, clean-room Blender control engine: ' +
  'own add-on protocol, session layer, headless worker, job ledger and offline licensing. ' +
  'No third-party Blender bridge / MCP add-on code.';
const HOMEPAGE = 'https://github.com/Century-Ula/dsh-blender-amx-pro';
const DRY = process.argv.includes('--dry-run');

const ROOT_FILES = ['package.json', 'cordis.patch.yml', 'README.md', 'CHANGELOG.md', 'LICENSE', '.gitignore'];
const WHOLE_DIRS = ['addon', 'adapter', 'core', 'docs', 'tests', 'tools'];

const TEXT_EXT = new Set(['.md', '.yml', '.yaml', '.mjs', '.js', '.json', '.ps1', '.py', '.txt']);

const TOKEN_RE = /^(gho|ghp|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}$/;

// PowerShell 5.1 may emit UTF-16LE when its stdout is redirected (every ASCII
// byte followed by a NUL). Decode raw bytes both ways and keep whichever form
// looks like a GitHub token.
function normalizeToken(raw) {
  const bytes = Buffer.isBuffer(raw) ? raw : Buffer.from(String(raw ?? ''), 'utf8');
  if (!bytes.length) return '';
  const candidates = [bytes.toString('utf16le'), bytes.toString('utf8').replace(/\u0000/g, '')];
  for (const candidate of candidates) {
    const cleaned = candidate.replace(/^\uFEFF/, '').replace(/[\u0000\r\n]/g, '').trim();
    if (TOKEN_RE.test(cleaned)) return cleaned;
  }
  return '';
}

function readToken() {
  if (process.env.GH_TOKEN) {
    const fromEnv = normalizeToken(Buffer.from(process.env.GH_TOKEN, 'utf8'));
    if (fromEnv) return fromEnv;
    throw new Error('GH_TOKEN is set but does not look like a GitHub token');
  }
  const helper = 'C:/SSP/E/_tmp/ghtoken.ps1';
  if (fs.existsSync(helper)) {
    const result = spawnSync('powershell', ['-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', helper], { encoding: null, windowsHide: true });
    const token = normalizeToken(result.stdout);
    if (token) return token;
    const detail = result.stderr ? Buffer.from(result.stderr).toString('utf8').trim().slice(0, 200) : '';
    throw new Error('token helper ran but returned no usable token' + (detail ? ` (${detail})` : ''));
  }
  throw new Error('GH_TOKEN is not set and no token helper is available');
}

const TOKEN = readToken();

function walk(dir, out) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name))) {
    const abs = path.join(dir, entry.name);
    const rel = path.relative(ROOT, abs).replace(/\\/g, '/');
    if (entry.isDirectory()) {
      if (['node_modules', 'dist', 'logs', '_tmp', '.keys', '.git'].includes(entry.name) || entry.name.startsWith('.')) continue;
      walk(abs, out);
    } else if (entry.isFile()) {
      if (/\.(pyc|pyo|bak|log|zip)$/i.test(entry.name)) continue;
      if (/^\.keys/.test(entry.name)) continue;
      out.push(rel);
    }
  }
}

function collect() {
  const files = [...ROOT_FILES].filter((file) => fs.existsSync(path.join(ROOT, file)));
  for (const dir of WHOLE_DIRS) walk(path.join(ROOT, dir), files);
  return files.sort();
}

function scanForSecrets(files) {
  const leaks = [];
  const rules = [
    { id: 'open-cloud-key', re: /openCloudKey["']?\s*[:=]\s*["'][^"']{12,}["']/g },
    { id: 'github-token', re: /\b(gho|ghp|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b/g },
    { id: 'github-pat', re: /\bgithub_pat_[A-Za-z0-9_]{20,}\b/g },
    { id: 'private-key', re: /-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----/g },
    { id: 'aws-key', re: /\bAKIA[0-9A-Z]{16}\b/g },
  ];
  for (const file of files) {
    if (!TEXT_EXT.has(path.extname(file))) continue;
    const text = fs.readFileSync(path.join(ROOT, file), 'utf8');
    for (const rule of rules) {
      rule.re.lastIndex = 0;
      let match;
      while ((match = rule.re.exec(text))) leaks.push(`${file}: ${rule.id} ${match[0].slice(0, 40)}`);
    }
  }
  return leaks;
}

async function gh(method, url, body, extraHeaders = {}, attempt = 0) {
  const headers = {
    Authorization: `token ${TOKEN}`,
    'User-Agent': 'dsh-blender-amx-publish',
    Accept: 'application/vnd.github+json',
    ...extraHeaders,
  };
  let payload;
  if (body !== undefined) {
    if (Buffer.isBuffer(body)) payload = body;
    else {
      headers['Content-Type'] = 'application/json; charset=utf-8';
      payload = JSON.stringify(body);
    }
  }
  const response = await fetch(url.startsWith('http') ? url : `https://api.github.com${url}`, {
    method,
    headers,
    body: payload,
  });
  const text = await response.text();
  if (!response.ok) {
    if (response.status >= 500 && attempt < 3) {
      await new Promise((resolve) => setTimeout(resolve, 500 * (attempt + 1)));
      return gh(method, url, body, extraHeaders, attempt + 1);
    }
    const error = new Error(`${method} ${url} -> ${response.status}: ${text.slice(0, 500)}`);
    error.status = response.status;
    error.body = text;
    throw error;
  }
  try {
    return text ? JSON.parse(text) : {};
  } catch {
    return {};
  }
}

async function buildTree(entries) {
  const nodes = new Map();
  const node = (dir) => {
    if (!nodes.has(dir)) nodes.set(dir, { files: new Map(), dirs: new Set() });
    return nodes.get(dir);
  };
  node('');
  for (const entry of entries) {
    const parts = entry.path.split('/');
    const name = parts.pop();
    let dir = '';
    for (const segment of parts) {
      node(dir).dirs.add(segment);
      dir = dir ? `${dir}/${segment}` : segment;
      node(dir);
    }
    node(dir).files.set(name, entry.sha);
  }
  const order = [...nodes.keys()].sort((a, b) => b.split('/').length - a.split('/').length || b.localeCompare(a));
  const shas = new Map();
  for (const dir of order) {
    const current = nodes.get(dir);
    const body = [];
    for (const [name, sha] of current.files) body.push({ path: name, mode: '100644', type: 'blob', sha });
    for (const segment of current.dirs) {
      const child = dir ? `${dir}/${segment}` : segment;
      body.push({ path: segment, mode: '040000', type: 'tree', sha: shas.get(child) });
    }
    const created = await gh('POST', `/repos/${REPO}/git/trees`, { tree: body });
    shas.set(dir, created.sha);
  }
  return shas.get('');
}

async function main() {
  if (!fs.existsSync(ZIP)) throw new Error(`missing archive: ${ZIP} (run tools/build-dist.mjs first)`);
  const notes = fs.readFileSync(NOTES, 'utf8');
  const zipBytes = fs.readFileSync(ZIP);
  const files = collect();
  const leaks = scanForSecrets(files);
  if (leaks.length) {
    console.error('refusing to upload: possible secrets found:');
    for (const leak of leaks) console.error(`  ${leak}`);
    process.exit(1);
  }

  console.log(`repo     : ${REPO} (private)`);
  console.log(`tag      : ${TAG} (${NOTES})`);
  console.log(`files    : ${files.length}`);
  console.log(`zip      : ${ZIP} (${zipBytes.length} bytes)`);
  if (DRY) {
    console.log('\ndry-run: no network writes performed');
    return;
  }

  console.log('\n[1/6] ensure private repository');
  const me = await gh('GET', '/user');
  console.log(`      token user: ${me.login}`);
  let repo;
  try {
    repo = await gh('POST', '/user/repos', {
      name: REPO_NAME,
      private: true,
      auto_init: true,
      description: DESCRIPTION,
      homepage: HOMEPAGE,
      has_issues: true,
      has_wiki: false,
    });
    console.log(`      created ${repo.full_name} (id ${repo.id})`);
  } catch (error) {
    if (error.status !== 422) throw error;
    repo = await gh('GET', `/repos/${REPO}`);
    console.log(`      exists: ${repo.full_name} (id ${repo.id})`);
  }
  if (!repo.private) throw new Error(`refusing to publish: ${REPO} is not private`);
  const branch = repo.default_branch || 'main';

  console.log(`[2/6] read ${branch} head`);
  let headSha = null;
  try {
    const ref = await gh('GET', `/repos/${REPO}/git/ref/heads/${branch}`);
    headSha = ref.object.sha;
    console.log(`      head ${headSha.slice(0, 10)}`);
  } catch (error) {
    if (error.status !== 404) throw error;
    console.log('      empty repository: will create the root commit');
  }

  console.log(`[3/6] upload ${files.length} blobs`);
  const entries = [];
  for (let i = 0; i < files.length; i += 6) {
    const chunk = files.slice(i, i + 6);
    const results = await Promise.all(chunk.map(async (file) => {
      const blob = await gh('POST', `/repos/${REPO}/git/blobs`, {
        content: fs.readFileSync(path.join(ROOT, file)).toString('base64'),
        encoding: 'base64',
      });
      return { path: file, mode: '100644', type: 'blob', sha: blob.sha };
    }));
    entries.push(...results);
  }
  console.log(`      uploaded ${entries.length} blobs`);

  console.log('[4/6] create tree + commit');
  const rootTree = await buildTree(entries);
  const commitBody = { message: `dsh-Blender-Amx ${pkg.version}: original engine, headless jobs, offline licensing`, tree: rootTree };
  if (headSha) commitBody.parents = [headSha];
  const commit = await gh('POST', `/repos/${REPO}/git/commits`, commitBody);
  if (headSha) await gh('PATCH', `/repos/${REPO}/git/refs/heads/${branch}`, { sha: commit.sha, force: false });
  else await gh('POST', `/repos/${REPO}/git/refs`, { ref: `refs/heads/${branch}`, sha: commit.sha });
  console.log(`      commit ${commit.sha.slice(0, 10)} on ${branch}`);

  console.log(`[5/6] create release ${TAG}`);
  let release;
  try {
    release = await gh('POST', `/repos/${REPO}/releases`, {
      tag_name: TAG,
      target_commitish: branch,
      name: `${TAG} — dsh-Blender-Amx 原创引擎`,
      body: notes,
      draft: false,
      prerelease: false,
    });
    console.log(`      release ${release.html_url}`);
  } catch (error) {
    if (error.status !== 422) throw error;
    release = await gh('GET', `/repos/${REPO}/releases/tags/${TAG}`);
    console.log(`      release exists: ${release.html_url}`);
  }

  console.log('[6/6] upload release asset');
  const assetName = `dsh-blender-amx-${pkg.version}.zip`;
  const existing = (release.assets || []).find((asset) => asset.name === assetName);
  if (existing) {
    console.log(`      asset already present (${existing.size} bytes)`);
    if (existing.size !== zipBytes.length) throw new Error('existing asset size mismatch');
  } else {
    const upload = await gh(
      'POST',
      `https://uploads.github.com/repos/${REPO}/releases/${release.id}/assets?name=${encodeURIComponent(assetName)}`,
      zipBytes,
      { 'Content-Type': 'application/zip' },
    );
    console.log(`      uploaded ${assetName} (${upload.size} bytes)`);
  }

  console.log('\nverifying');
  const check = await gh('GET', `/repos/${REPO}`);
  const ref = await gh('GET', `/repos/${REPO}/git/ref/heads/${branch}`);
  const treeCheck = await gh('GET', `/repos/${REPO}/git/trees/${ref.object.sha}?recursive=1`);
  const remoteFiles = (treeCheck.tree || []).filter((item) => item.type === 'blob').length;
  const rel = await gh('GET', `/repos/${REPO}/releases/tags/${TAG}`);
  const asset = (rel.assets || []).find((item) => item.name === assetName);
  console.log(`      private=${check.private} branch=${check.default_branch} commit=${ref.object.sha.slice(0, 10)}`);
  console.log(`      remote blobs=${remoteFiles} local files=${files.length}`);
  console.log(`      asset=${asset ? `${asset.name} ${asset.size} bytes` : 'MISSING'}`);
  console.log(`      release=${rel.html_url}`);
  console.log('\nDONE');
  console.log(`repo:    https://github.com/${REPO}`);
  console.log(`release: ${rel.html_url}`);
}

main().catch((error) => {
  console.error(`publish failed: ${error.message}`);
  process.exit(1);
});
