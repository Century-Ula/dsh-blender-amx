/**
 * Contract-layer tests: the Python registry/catalog (33 families / 217 ops)
 * and argument validation.
 */
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

function python(code) {
  const result = spawnSync('python', ['-c', code], { encoding: 'utf8', cwd: ROOT });
  assert.equal(result.status, 0, result.stderr || 'python failed');
  return result.stdout.trim();
}

const BOOT = 'import os,sys,json; sys.path.insert(0, os.getcwd()); import ops';

test('catalog covers 33 families and 217 ops', () => {
  const out = python(`${BOOT}; cov = ops.plan("catalog")["coverage"]; print(json.dumps({"total": cov["total"], "families": len(cov["families"])}))`);
  const parsed = JSON.parse(out);
  assert.equal(parsed.total, 217);
  assert.equal(parsed.families, 33);
});

test('every manifest name resolves and reports a batch', () => {
  const out = python(`${BOOT}
rows = {}
for name in ops.registry.all_names():
    spec = ops.registry.resolve(name)
    rows[spec["op"]] = spec["phase"]
print(json.dumps({"count": len(rows), "missing": sorted(k for k, v in rows.items() if not v)}))`);
  const parsed = JSON.parse(out);
  assert.equal(parsed.count, 217);
  assert.deepEqual(parsed.missing, []);
});

test('unimplemented ops raise NOT_IMPLEMENTED, unknown ops raise UNKNOWN_OP', () => {
  const out = python(`${BOOT}
codes = {}
for name in ("motion_joints", "no_such_op"):
    try:
        ops.plan(name)
    except ops.OpsError as exc:
        codes[name] = {"code": exc.code, "hint": exc.hint}
print(json.dumps(codes))`);
  const codes = JSON.parse(out);
  assert.equal(codes.motion_joints.code, 'NOT_IMPLEMENTED');
  assert.match(codes.motion_joints.hint, /batch/);
  assert.equal(codes.no_such_op.code, 'UNKNOWN_OP');
});

test('bad args are rejected before the handler runs', () => {
  const out = python(`${BOOT}
from ops.registry import register
from ops.dispatch import call

@register("plan", "load", kind="read", args=["value"])
def probe(args):
    return {"value": args["value"]}

try:
    call("plan_load", {"nope": 1})
except ops.OpsError as exc:
    print(json.dumps({"code": exc.code, "hint": exc.hint}))
else:
    print(json.dumps({"code": "allowed"}))`);
  const parsed = JSON.parse(out);
  assert.equal(parsed.code, 'BAD_ARGS');
  assert.match(parsed.hint, /allowed: value/);
});

test('img family registers 11 ops and answers help without numpy', () => {
  const out = python(`${BOOT}
from ops import registry

cov = registry.coverage()
img = [row for row in cov["families"] if row["family"] == "img"][0]
help_text = ops.plan("img_help")["result"]["text"]
print(json.dumps({
    "total": cov["total"],
    "img": img,
    "registered": sorted(name for name in registry.implemented_names() if name.startswith("img_")),
    "helpMentionsPixels": ("px" in help_text) or ("pixel" in help_text),
}))`);
  const parsed = JSON.parse(out);
  assert.equal(parsed.total, 217);
  assert.deepEqual(parsed.img, { family: 'img', total: 11, implemented: 11, phase: 'P6.1' });
  assert.equal(parsed.registered.length, 11);
  assert.ok(parsed.helpMentionsPixels);
});
