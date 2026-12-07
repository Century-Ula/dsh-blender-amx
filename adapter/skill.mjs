/**
 * Bundled skill: `skills/amx-modeling/` ships inside this package, so
 * installing the plugin is enough to get both the channel (tools) and the
 * procedure (skill). No separate clone, no `npx skills add`.
 *
 * Registration goes through the host `skills` service only. There is no import
 * of the host's skill package: this file depends on one stable method
 * (`registerProvider`) plus plain-text frontmatter parsing, so a DSH release
 * cannot break it by moving its own internals around.
 *
 * Rank 600 mirrors the host's bundled-skill rank: a copy a user installed in
 * `~/.dsh/skills` (lower rank) still wins, while our copy beats nothing else.
 */

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

export const SKILL_PROVIDER = 'dsh-blender-amx';
export const SKILL_RANK = 600;
export const SKILL_DIR = fileURLToPath(new URL('../skills/amx-modeling/', import.meta.url));

/** name/description from a `---` frontmatter block; no YAML dependency. */
export function parseFrontmatter(raw) {
  const match = /^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/.exec(raw);
  if (!match) return { meta: {}, body: raw };
  const meta = {};
  let key = '';
  for (const line of match[1].split(/\r?\n/)) {
    const pair = /^([A-Za-z0-9_-]+):\s*(.*)$/.exec(line);
    if (pair) {
      key = pair[1];
      let value = pair[2].trim();
      if ((value.startsWith('"') && value.endsWith('"')) || (value.startsWith("'") && value.endsWith("'"))) {
        value = value.slice(1, -1);
      }
      meta[key] = value;
      continue;
    }
    // Folded/multi-line continuation: an indented line extends the previous key.
    if (key && /^\s+\S/.test(line)) meta[key] = meta[key] ? `${meta[key]} ${line.trim()}` : line.trim();
  }
  return { meta, body: raw.slice(match[0].length) };
}

let cached;
let warned = false;

/** @returns {{name:string,description:string,content:string}|null} */
export function readBundledSkill() {
  if (cached !== undefined) return cached;
  try {
    const skillFile = path.join(SKILL_DIR, 'SKILL.md');
    const { meta, body } = parseFrontmatter(fs.readFileSync(skillFile, 'utf8'));
    const name = String(meta.name || '').trim();
    const description = String(meta.description || '').trim();
    if (!/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(name) || !description) {
      cached = null;
      return null;
    }
    cached = { name, description, content: body, whenToUse: String(meta.whenToUse || meta.when_to_use || '').trim() };
    return cached;
  } catch {
    cached = null;
    return null;
  }
}

function resourceBase() {
  return { kind: 'directory', path: SKILL_DIR.split(path.sep).join('/') };
}

function summary(skill) {
  const base = {
    name: skill.name,
    description: skill.description,
    invocation: { modelInvocable: true, userInvocable: true },
    source: 'bundled',
    provider: SKILL_PROVIDER,
    resourceBase: resourceBase(),
    path: path.join(SKILL_DIR, 'SKILL.md'),
  };
  if (skill.whenToUse) base.whenToUse = skill.whenToUse;
  return base;
}

export function createBundledSkillProvider() {
  const skill = readBundledSkill();
  if (!skill) return null;
  return {
    name: SKILL_PROVIDER,
    // These must be async: the host registry calls `promise.then(...)` on every
    // model-side lookup, so a synchronous return makes the provider be skipped
    // silently — the skill then exists on disk but never loads.
    list: async () => [summary(skill)],
    get: async () => ({ ...summary(skill), content: skill.content }),
  };
}

/**
 * Mount the bundled skill if the host exposes a skills service.
 * Attaching through `ctx.inject(['skills'], …)` keeps the child fiber dormant on
 * hosts without the service instead of failing the whole plugin.
 */
export function registerBundledSkill(ctx, { warn } = {}) {
  const note = (message) => {
    if (warn) warn(message);
    else if (!warned) {
      warned = true;
      try { ctx?.logger?.warn?.(`[dsh-blender-amx] ${message}`); } catch { /* optional */ }
    }
  };

  const provider = createBundledSkillProvider();
  if (!provider) {
    note('bundled skill not registered: skills/amx-modeling/SKILL.md missing or frontmatter invalid (tools unaffected)');
    return () => {};
  }

  let dispose = () => {};
  const mount = (scope) => {
    try {
      const result = scope.skills.registerProvider(() => provider);
      dispose = typeof result === 'function' ? result : () => {};
    } catch (error) {
      note(`bundled skill registration failed: ${error?.message ?? error} (tools unaffected)`);
    }
  };

  try {
    if (typeof ctx?.inject === 'function') ctx.inject(['skills'], (scope) => mount(scope));
    else if (typeof ctx?.skills?.registerProvider === 'function') mount(ctx);
    else note('bundled skill not registered: host has no skills service (tools unaffected)');
  } catch (error) {
    note(`bundled skill mount failed: ${error?.message ?? error} (tools unaffected)`);
  }

  return () => {
    try { dispose(); } catch { /* ignore */ }
  };
}
