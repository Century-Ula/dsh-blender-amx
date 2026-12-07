"""generator_* — store and replay small procedural build recipes (JSON, no code eval)."""

import os

from ._util import bpy_module, read_json, stamp, store_path, write_json
from .errors import OpsError
from .registry import register

_PRIMITIVES = {
    "cube": ("mesh", "primitive_cube_add"),
    "sphere": ("mesh", "primitive_uv_sphere_add"),
    "cylinder": ("mesh", "primitive_cylinder_add"),
    "cone": ("mesh", "primitive_cone_add"),
    "torus": ("mesh", "primitive_torus_add"),
    "plane": ("mesh", "primitive_plane_add"),
    "empty": ("object", "empty_add"),
}


def _record(args, name):
    if not name:
        raise OpsError("BAD_ARGS", "recipe needs a name")
    steps = args.get("steps")
    if not isinstance(steps, list) or not steps:
        raise OpsError("BAD_ARGS", "recipe needs a non-empty 'steps' array")
    return {"name": name, "steps": steps, "description": str(args.get("description") or ""), "savedAt": stamp()}


@register("generator", "save", kind="write", args=["name", "steps", "description", "replace"], help="Persist a procedural recipe (primitive steps only; no code execution).")
def save(args):
    name = str(args.get("name") or "")
    record = _record(args, name)
    path = store_path("generator", name)
    existing = read_json(path)
    if existing and not args.get("replace"):
        raise OpsError("ALREADY_EXISTS", "recipe %r exists; pass replace=true to overwrite" % name)
    write_json(path, record)
    return {"saved": name, "steps": len(record["steps"]), "file": path}


@register("generator", "run", kind="write", args=["name", "steps", "prefix"], help="Replay a recipe: adds primitives to the scene and returns the created object names.")
def run(args):
    steps = args.get("steps")
    if not steps:
        if not args.get("name"):
            raise OpsError("BAD_ARGS", "pass 'name' or inline 'steps'")
        record = read_json(store_path("generator", args["name"]))
        if not record:
            raise OpsError("RECIPE_NOT_FOUND", "no recipe named %r" % args["name"])
        steps = record["steps"]
    prefix = str(args.get("prefix") or "")
    created = []
    bpy = bpy_module()
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            raise OpsError("BAD_ARGS", "step %d is not an object" % index)
        kind = str(step.get("op") or step.get("type") or "cube").lower()
        if kind not in _PRIMITIVES:
            raise OpsError("BAD_ARGS", "unknown primitive %r in step %d" % (kind, index))
        namespace, opname = _PRIMITIVES[kind]
        getattr(getattr(bpy.ops, namespace), opname)()
        obj = bpy.context.active_object or (bpy.context.selected_objects[0] if bpy.context.selected_objects else None)
        if obj is None:
            raise OpsError("OP_FAILED", "primitive %r created nothing" % kind)
        obj.name = str(step.get("name") or "%s%s_%d" % (prefix, kind, index))
        if step.get("location"):
            obj.location = [float(v) for v in step["location"]]
        if step.get("scale"):
            obj.scale = [float(v) for v in step["scale"]]
        created.append(obj.name)
    return {"created": created, "count": len(created)}


@register("generator", "list", kind="read", help="List stored recipes.")
def list_(args):
    folder = os.path.dirname(store_path("generator", "x"))
    rows = []
    if os.path.isdir(folder):
        for entry in sorted(os.listdir(folder)):
            if not entry.endswith(".json"):
                continue
            record = read_json(os.path.join(folder, entry), {}) or {}
            rows.append({"name": record.get("name", entry[:-5]), "steps": len(record.get("steps") or []), "savedAt": record.get("savedAt")})
    return {"recipes": rows, "count": len(rows)}


@register("generator", "get", kind="read", args=["name"], help="Read one stored recipe.")
def get(args):
    record = read_json(store_path("generator", args.get("name") or ""))
    if not record:
        raise OpsError("RECIPE_NOT_FOUND", "no recipe named %r" % args.get("name"))
    return record


@register("generator", "diff", kind="read", args=["a", "b"], help="Compare two recipes step by step (JSON equality).")
def diff(args):
    left = read_json(store_path("generator", args.get("a") or ""))
    right = read_json(store_path("generator", args.get("b") or ""))
    if not left or not right:
        raise OpsError("RECIPE_NOT_FOUND", "both recipes must exist")
    changed = []
    for index in range(max(len(left["steps"]), len(right["steps"]))):
        a = left["steps"][index] if index < len(left["steps"]) else None
        b = right["steps"][index] if index < len(right["steps"]) else None
        if a != b:
            changed.append({"index": index, "a": a, "b": b})
    return {"a": left["name"], "b": right["name"], "changes": changed, "count": len(changed)}


@register("generator", "selftest", kind="write", help="Build two throwaway primitives, then delete them.")
def selftest(args):
    created = run({"steps": [{"op": "cube", "name": "blender_gen_selftest_a"}, {"op": "sphere", "name": "blender_gen_selftest_b"}]})
    removed = []
    for name in created["created"]:
        obj = bpy_module().data.objects.get(name)
        if obj is not None:
            bpy_module().data.objects.remove(obj, do_unlink=True)
            removed.append(name)
    return {"created": created["created"], "removed": removed, "ok": len(removed) == len(created["created"])}


@register("generator", "help", kind="read", help="Cheat sheet for the generator family.")
def help_(args):
    return {
        "family": "generator",
        "ops": ["save", "run", "list", "get", "diff", "selftest", "help"],
        "note": "Recipes are JSON: [{op: cube|sphere|cylinder|cone|torus|plane|empty, name, location, scale}].",
    }
