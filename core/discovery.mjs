/**
 * Locate a Blender installation without guessing at user data.
 *
 * Resolution order:
 *   1. explicit option / AMX_BLENDER
 *   2. config file: $AMX_CONFIG -> ./dsh-blender-amx.config.json -> ~/.dsh/dsh-blender-amx.config.json
 *   3. PATH (`blender` / `blender.exe`)
 *   4. well-known install roots, newest version first
 */

import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { envAny, defaultStateDir, legacyStateDir } from './brand.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
export const PACKAGE_ROOT = path.resolve(HERE, '..');

export const CONFIG_FILES = [
  envAny('CONFIG'),
  path.join(PACKAGE_ROOT, 'dsh-blender-amx.config.json'),
  path.join(defaultStateDir(), 'dsh-blender-amx.config.json'),
  path.join(os.homedir(), '.dsh', 'dsh-blender-amx.config.json'),
  // pre-2.0.0 layouts, still read so an upgrade keeps the engine path
  path.join(PACKAGE_ROOT, 'blendercore.config.json'),
  path.join(os.homedir(), '.dsh', 'blendercore.config.json'),
  path.join(legacyStateDir(), 'blendercore.config.json'),
].filter(Boolean);

export function loadConfig() {
  for (const file of CONFIG_FILES) {
    try {
      const parsed = JSON.parse(fs.readFileSync(file, 'utf8'));
      if (parsed && typeof parsed === 'object') return { config: parsed, source: file };
    } catch {
      // unreadable / malformed config is simply skipped; discovery still works
    }
  }
  return { config: {}, source: null };
}

function exeName() {
  return process.platform === 'win32' ? 'blender.exe' : 'blender';
}

function versionKey(versionText) {
  const parts = String(versionText || '0').split(/[^0-9]+/).filter(Boolean).map(Number);
  return [parts[0] || 0, parts[1] || 0, parts[2] || 0];
}

function compareVersions(a, b) {
  const left = versionKey(a);
  const right = versionKey(b);
  for (let i = 0; i < 3; i += 1) {
    if (left[i] !== right[i]) return left[i] - right[i];
  }
  return 0;
}

function readBlenderVersion(exe) {
  try {
    const output = execFileSync(exe, ['--version'], { timeout: 15000, encoding: 'utf8', windowsHide: true });
    const match = output.match(/^Blender\s+(\S+)/m);
    return match ? match[1] : null;
  } catch {
    return null;
  }
}

function pathLookup(env = process.env) {
  const names = process.platform === 'win32' ? ['blender.exe'] : ['blender'];
  const dirs = (env.PATH || '').split(path.delimiter).filter(Boolean);
  const found = [];
  for (const dir of dirs) {
    for (const name of names) {
      const candidate = path.join(dir, name);
      if (fs.existsSync(candidate)) found.push(candidate);
    }
  }
  return found;
}

/** Roots that commonly hold versioned Blender folders. */
export function installRoots(platform = process.platform, env = process.env) {
  if (platform === 'win32') {
    const roots = [
      env.ProgramFiles,
      env['ProgramFiles(x86)'],
      env.LOCALAPPDATA ? path.join(env.LOCALAPPDATA, 'Programs') : null,
      'C:\\MS',
      'C:\\Tools',
      'D:\\',
    ].filter(Boolean);
    return roots.map((root) => path.join(root)).filter((root) => fs.existsSync(root));
  }
  if (platform === 'darwin') {
    return ['/Applications'].filter((root) => fs.existsSync(root));
  }
  return ['/usr/local', '/opt', '/snap'].filter((root) => fs.existsSync(root));
}

function scanForBlender(root) {
  const results = [];
  let entries = [];
  try {
    entries = fs.readdirSync(root, { withFileTypes: true });
  } catch {
    return results;
  }
  for (const entry of entries) {
    if (!entry.isDirectory()) continue;
    if (!/^blender/i.test(entry.name) && entry.name !== 'Blender Foundation') continue;
    const base = path.join(root, entry.name);
    if (entry.name === 'Blender Foundation') {
      let versions = [];
      try {
        versions = fs.readdirSync(base, { withFileTypes: true }).filter((item) => item.isDirectory());
      } catch {
        continue;
      }
      for (const version of versions) {
        const exe = path.join(base, version.name, exeName());
        if (fs.existsSync(exe)) results.push({ exe, versionDir: path.dirname(exe), version: version.name });
      }
      continue;
    }
    const direct = path.join(base, exeName());
    if (fs.existsSync(direct)) {
      results.push({ exe: direct, versionDir: base, version: entry.name.replace(/^Blender\s*/i, '') });
      continue;
    }
    // e.g. C:\MS\Blender 5.1\Blender 5.1\blender.exe is unusual; check one nested level
    try {
      for (const nested of fs.readdirSync(base, { withFileTypes: true }).filter((item) => item.isDirectory())) {
        const nestedExe = path.join(base, nested.name, exeName());
        if (fs.existsSync(nestedExe)) results.push({ exe: nestedExe, versionDir: path.dirname(nestedExe), version: nested.name.replace(/^Blender\s*/i, '') });
      }
    } catch {
      // ignore unreadable folders
    }
  }
  return results;
}

/**
 * @param {{explicit?: string, roots?: string[], env?: object, probeVersion?: boolean}} options
 */
export function discover(options = {}) {
  const env = options.env || process.env;
  const { config, source } = loadConfig();
  const explicit = options.explicit || envAny('BLENDER', env) || config.blenderExe || '';
  const searched = [];

  if (explicit) {
    searched.push({ path: explicit, source: 'explicit' });
    let exe = explicit;
    if (fs.existsSync(exe) && fs.statSync(exe).isDirectory()) {
      const nested = path.join(exe, exeName());
      if (fs.existsSync(nested)) exe = nested;
    }
    if (fs.existsSync(exe)) {
      return {
        ok: true,
        blenderExe: exe,
        version: options.probeVersion === false ? null : readBlenderVersion(exe),
        source: source ? `${source} (blenderExe)` : 'explicit',
        candidates: [{ exe, source: 'explicit' }],
        searched,
      };
    }
  }

  for (const candidate of pathLookup(env)) {
    searched.push({ path: candidate, source: 'path' });
    const found = { exe: candidate, source: 'path' };
    return { ok: true, blenderExe: candidate, version: options.probeVersion === false ? null : readBlenderVersion(candidate), source: 'path', candidates: [found], searched };
  }

  const candidates = [];
  for (const root of (options.roots || installRoots(undefined, env))) {
    searched.push({ path: root, source: 'install-root' });
    candidates.push(...scanForBlender(root).map((item) => ({ ...item, source: 'install-root' })));
  }
  candidates.sort((a, b) => compareVersions(b.version, a.version));
  if (candidates.length === 0) {
    return { ok: false, blenderExe: null, version: null, source: null, candidates: [], searched, error: 'no Blender installation found; set AMX_BLENDER' };
  }
  const chosen = candidates[0];
  return {
    ok: true,
    blenderExe: chosen.exe,
    version: options.probeVersion === false ? chosen.version : readBlenderVersion(chosen.exe) || chosen.version,
    source: chosen.source,
    versionDir: chosen.versionDir,
    candidates,
    searched,
  };
}
