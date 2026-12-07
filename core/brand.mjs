/**
 * dsh-Blender-Amx branding and the compatibility shim for the pre-2.0.0 name.
 *
 * The rename (BlenderCore → dsh-Blender-Amx) must not break an installation
 * that already exists on disk, so every renamed surface has a fallback:
 *
 *   - environment variables  AMX_*        <- BLENDERCORE_*
 *   - licence token prefix   AMX1.        <- BC1.
 *   - state directory        ~/.dsh/dsh-blender-amx <- ~/.dsh/blendercore
 *
 * The fallbacks are read-only: nothing writes the legacy names again, and the
 * old directory is copied (not moved) the first time the new one is needed, so
 * a rollback to the previous build still finds its files.
 */

import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

export const BRAND = 'dsh-Blender-Amx';
export const PACKAGE_NAME = 'dsh-blender-amx';
export const LEGACY_NAME = 'blendercore';

export const ENV_PREFIX = 'AMX';
export const LEGACY_ENV_PREFIX = 'BLENDERCORE';

/** Primary env var first, then the legacy spelling, then undefined. */
export function envAny(name, env = process.env) {
  const primary = `${ENV_PREFIX}_${name}`;
  const legacy = `${LEGACY_ENV_PREFIX}_${name}`;
  if (env[primary] !== undefined && env[primary] !== '') return env[primary];
  if (env[legacy] !== undefined && env[legacy] !== '') return env[legacy];
  return undefined;
}

export function legacyStateDir(home = os.homedir()) {
  return path.join(home, '.dsh', LEGACY_NAME);
}

export function defaultStateDir(home = os.homedir()) {
  return path.join(home, '.dsh', PACKAGE_NAME);
}

let migrated = false;

/**
 * Resolve the state directory, copying a legacy `~/.dsh/blendercore` tree into
 * the new location once. Best-effort: an unwritable home must not stop a call.
 */
export function stateDir(options = {}) {
  if (options.logDir) return options.logDir;
  const fromEnv = envAny('STATE', options.env || process.env);
  if (fromEnv) return fromEnv;

  const home = options.home || os.homedir();
  const target = defaultStateDir(home);
  const legacy = legacyStateDir(home);

  if (!migrated) {
    migrated = true;
    try {
      const targetExists = fs.existsSync(target);
      const legacyExists = fs.existsSync(legacy);
      if (legacyExists && !targetExists) {
        fs.mkdirSync(path.dirname(target), { recursive: true });
        fs.cpSync(legacy, target, { recursive: true, force: false, errorOnExist: false });
      }
    } catch {
      // A failed migration only costs history, never correctness.
    }
  }
  return target;
}
