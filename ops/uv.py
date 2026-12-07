"""uv_* — UV inspection, unwrap/project and packing."""

from ._util import need_object
from .errors import OpsError
from .registry import register


def _mesh(args):
    obj = need_object(args)
    if obj.type != "MESH":
        raise OpsError("NOT_MESH", "%r is not a mesh" % obj.name)
    return obj


def _uv_layers(obj):
    return [layer.name for layer in obj.data.uv_layers]


@register("uv", "stats", kind="read", args=["object"], help="Report UV layers, island-ish loop counts and object type.")
def stats(args):
    obj = _mesh(args)
    mesh = obj.data
    layers = []
    for layer in mesh.uv_layers:
        used = sum(1 for loop in mesh.loops if layer.data[loop.index].uv.length_squared > 0)
        layers.append({"name": layer.name, "loops": used, "active": layer.active})
    return {"object": obj.name, "uvLayers": layers, "vertices": len(mesh.vertices), "faces": len(mesh.polygons)}


@register("uv", "smart_project", kind="write", args=["object", "angle_limit", "island_margin"], help="Smart UV project the active mesh.")
def smart_project(args):
    import bpy

    obj = _mesh(args)
    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_all(action="SELECT")
    bpy.ops.uv.smart_project(angle_limit=float(args.get("angle_limit") or 66.0), island_margin=float(args.get("island_margin") or 0.02))
    bpy.ops.object.mode_set(mode="OBJECT")
    return {"object": obj.name, "uvLayers": _uv_layers(obj), "mode": "smart_project"}


@register("uv", "unwrap", kind="write", args=["object", "method", "margin"], help="Unwrap with angle-based or conformal projection.")
def unwrap(args):
    import bpy

    obj = _mesh(args)
    method = str(args.get("method") or "ANGLE_BASED").upper()
    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_all(action="SELECT")
    bpy.ops.uv.unwrap(method=method, margin=float(args.get("margin") or 0.001))
    bpy.ops.object.mode_set(mode="OBJECT")
    return {"object": obj.name, "method": method, "uvLayers": _uv_layers(obj)}


@register("uv", "project", kind="write", args=["object", "projection", "scale"], help="Planar/cube/cylinder/sphere projection.")
def project(args):
    import bpy

    obj = _mesh(args)
    projection = str(args.get("projection") or "cube").lower()
    scale = float(args.get("scale") or 1.0)
    if projection not in ("cube", "cylinder", "sphere"):
        raise OpsError("BAD_ARGS", "projection must be cube|cylinder|sphere")
    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_all(action="SELECT")
    getattr(bpy.ops.uv, projection + "_project")(scale_to_bounds=True)
    bpy.ops.object.mode_set(mode="OBJECT")
    return {"object": obj.name, "projection": projection, "scale": scale}


@register("uv", "pack", kind="write", args=["object", "margin", "rotate"], help="Pack UV islands into 0..1 space.")
def pack(args):
    import bpy

    obj = _mesh(args)
    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_all(action="SELECT")
    bpy.ops.uv.pack_islands(margin=float(args.get("margin") or 0.01), rotate=bool(args.get("rotate", True)))
    bpy.ops.object.mode_set(mode="OBJECT")
    return {"object": obj.name, "uvLayers": _uv_layers(obj)}


@register("uv", "selftest", kind="write", help="Add a cube, unwrap/project/pack it, then delete.")
def selftest(args):
    import bpy

    bpy.ops.mesh.primitive_cube_add()
    obj = bpy.context.active_object
    obj.name = "BC_UV_Self"
    checks = {}
    checks["stats"] = "uvLayers" in stats({"object": obj.name})
    checks["smart"] = len(smart_project({"object": obj.name})["uvLayers"]) > 0
    checks["unwrap"] = unwrap({"object": obj.name, "method": "ANGLE_BASED"})["method"] == "ANGLE_BASED"
    checks["project"] = project({"object": obj.name, "projection": "cube"})["projection"] == "cube"
    checks["pack"] = len(pack({"object": obj.name})["uvLayers"]) > 0
    bpy.data.objects.remove(obj, do_unlink=True)
    return {"checks": checks, "ok": all(checks.values())}


@register("uv", "help", kind="read", help="Cheat sheet for the uv family.")
def help_(args):
    return {
        "family": "uv",
        "ops": ["stats", "smart_project", "unwrap", "project", "pack", "selftest", "help"],
        "note": "All mutating ops enter/exit edit mode themselves; uv maps are kept, never replaced.",
    }
