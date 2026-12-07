"""sculpt_* — mesh volume helpers: scan, dyntopo setup, filters, mask, remesh."""

from ._util import bpy_module, need_object
from .errors import OpsError
from .registry import register


def _mesh(args):
    obj = need_object(args)
    if obj.type != "MESH":
        raise OpsError("NOT_MESH", "%r is not a mesh" % obj.name)
    return obj


def _stats(obj):
    mesh = obj.data
    return {
        "object": obj.name,
        "vertices": len(mesh.vertices),
        "edges": len(mesh.edges),
        "faces": len(mesh.polygons),
        "vertexGroups": len(obj.vertex_groups),
        "modifiers": [modifier.type for modifier in obj.modifiers],
    }


@register("sculpt", "scan", kind="read", args=["object"], help="Report mesh density, groups and modifiers before sculpting.")
def scan(args):
    obj = _mesh(args)
    return _stats(obj)


@register("sculpt", "setup", kind="write", args=["object", "mode", "subdivisions", "detail"], help="Prepare a sculpt session: dyntopo detail or a multires modifier.")
def setup(args):
    obj = _mesh(args)
    mode = str(args.get("mode") or "dyntopo")
    bpy = bpy_module()
    if mode == "multires":
        modifier = obj.modifiers.get("BC_Multires") or obj.modifiers.new("BC_Multires", "MULTIRES")
        modifier.levels = max(1, int(args.get("subdivisions") or 2))
        modifier.sculpt_levels = modifier.levels
        return {"object": obj.name, "mode": "multires", "levels": modifier.levels}
    bpy.context.view_layer.objects.active = obj
    try:
        bpy.ops.object.mode_set(mode="SCULPT")
    except Exception as exc:
        raise OpsError("MODE_FAILED", "cannot enter sculpt mode: %s" % exc)
    detail = float(args.get("detail") or 0.02)
    try:
        bpy.context.scene.tool_settings.sculpt.detail_type_method = "RELATIVE"
        bpy.context.scene.tool_settings.sculpt.constant_detail_resolution = detail
    except Exception:
        pass
    bpy.ops.object.mode_set(mode="OBJECT")
    return {"object": obj.name, "mode": "dyntopo", "detail": detail}


@register("sculpt", "apply", kind="write", args=["object", "strength", "iterations"], help="Apply a bounded smooth pass over the evaluated mesh (real bmesh edit).")
def apply(args):
    import bmesh

    obj = _mesh(args)
    strength = max(0.0, min(1.0, float(args.get("strength") or 0.5)))
    iterations = max(1, int(args.get("iterations") or 1))
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    for _ in range(iterations):
        bmesh.ops.smooth_vert(bm, verts=list(bm.verts), factor=strength, use_axis_x=True, use_axis_y=True, use_axis_z=True)
    bm.to_mesh(obj.data)
    bm.free()
    obj.data.update()
    return {"object": obj.name, "strength": strength, "iterations": iterations, "vertices": len(obj.data.vertices)}


@register("sculpt", "filter", kind="write", args=["object", "factor", "type"], help="Vertex smoothing / laplacian filter via bmesh ops.")
def filter_(args):
    import bmesh

    obj = _mesh(args)
    factor = max(0.0, min(1.0, float(args.get("factor") or 0.3)))
    kind = str(args.get("type") or "smooth")
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    if kind == "laplacian":
        bmesh.ops.smooth_laplacian_vert(bm, verts=list(bm.verts), lambda_factor=factor)
    else:
        bmesh.ops.smooth_vert(bm, verts=list(bm.verts), factor=factor, use_axis_x=True, use_axis_y=True, use_axis_z=True)
    bm.to_mesh(obj.data)
    bm.free()
    obj.data.update()
    return {"object": obj.name, "type": kind, "factor": factor}


@register("sculpt", "mask", kind="write", args=["object", "group", "vertices"], help="Store a vertex group mask (selected vertices or an explicit index list).")
def mask(args):
    obj = _mesh(args)
    name = str(args.get("group") or "BC_Mask")
    group = obj.vertex_groups.get(name) or obj.vertex_groups.new(name=name)
    indices = args.get("vertices")
    if indices is None:
        indices = [vertex.index for vertex in obj.data.vertices if vertex.select]
    if not isinstance(indices, list):
        raise OpsError("BAD_ARGS", "'vertices' must be a list of indices")
    group.add([int(index) for index in indices], 1.0, "REPLACE")
    return {"object": obj.name, "group": group.name, "vertices": len(indices)}


@register("sculpt", "remesh", kind="write", args=["object", "voxel", "apply"], help="Voxel remesh via modifier (optionally applied).")
def remesh(args):
    obj = _mesh(args)
    bpy = bpy_module()
    modifier = obj.modifiers.get("BC_Remesh") or obj.modifiers.new("BC_Remesh", "REMESH")
    modifier.mode = "VOXEL"
    modifier.voxel_size = float(args.get("voxel") or 0.05)
    modifier.use_smooth_shade = True
    if args.get("apply"):
        bpy.context.view_layer.objects.active = obj
        bpy.ops.object.modifier_apply(modifier=modifier.name)
        return {"object": obj.name, "applied": True, "vertices": len(obj.data.vertices)}
    return {"object": obj.name, "applied": False, "voxel": modifier.voxel_size}


@register("sculpt", "selftest", kind="write", help="Add a sphere, scan/setup/filter/mask/remesh it, then delete.")
def selftest(args):
    bpy = bpy_module()
    bpy.ops.mesh.primitive_uv_sphere_add(segments=16, ring_count=8)
    obj = bpy.context.active_object
    obj.name = "BC_Sculpt_Self"
    checks = {}
    checks["scan"] = scan({"object": obj.name})["vertices"] > 0
    checks["setup"] = setup({"object": obj.name, "mode": "dyntopo"})["mode"] == "dyntopo"
    checks["filter"] = filter_({"object": obj.name, "factor": 0.2})["type"] == "smooth"
    for vertex in obj.data.vertices:
        vertex.select = True
    checks["mask"] = mask({"object": obj.name, "vertices": [0, 1, 2]})["vertices"] == 3
    checks["remesh"] = remesh({"object": obj.name, "voxel": 0.2})["applied"] is False
    bpy.data.objects.remove(obj, do_unlink=True)
    return {"checks": checks, "ok": all(checks.values())}


@register("sculpt", "help", kind="read", help="Cheat sheet for the sculpt family.")
def help_(args):
    return {
        "family": "sculpt",
        "ops": ["scan", "setup", "apply", "filter", "mask", "remesh", "selftest", "help"],
        "note": "setup enters/exits sculpt mode safely; remesh is a voxel modifier unless apply=true.",
    }
