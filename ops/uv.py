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


def _newell_2d(points):
    total = 0.0
    count = len(points)
    for index in range(count):
        u0, v0 = points[index]
        u1, v1 = points[(index + 1) % count]
        total += u0 * v1 - u1 * v0
    return abs(total) * 0.5


def _texel_density(obj, mesh, layer, resolution, per_face=False):
    """Texels per world metre: resolution * sqrt(uv area / world area) for each face.

    World area is measured from the evaluated object transform, so unapplied
    scale shows up here instead of being silently divided out.
    """
    from mathutils import Vector

    matrix = obj.matrix_world
    vertices = mesh.vertices
    loops = mesh.loops
    data = layer.data
    values = []
    zero_area = 0
    zero_uv = 0
    faces = []
    for poly in mesh.polygons:
        indices = list(poly.loop_indices)
        world_normal = Vector((0.0, 0.0, 0.0))
        uv_points = []
        points = [matrix @ vertices[loops[i].vertex_index].co for i in indices]
        for k in range(len(points)):
            a = points[k]
            b = points[(k + 1) % len(points)]
            world_normal.x += (a.y - b.y) * (a.z + b.z)
            world_normal.y += (a.z - b.z) * (a.x + b.x)
            world_normal.z += (a.x - b.x) * (a.y + b.y)
            uv = data[indices[k]].uv
            uv_points.append((uv.x, uv.y))
        world_area = world_normal.length * 0.5
        uv_area = _newell_2d(uv_points)
        if world_area <= 1e-12:
            zero_area += 1
            faces.append({"face": poly.index, "density": None, "worldArea": world_area, "uvArea": uv_area})
            continue
        if uv_area <= 1e-12:
            zero_uv += 1
            faces.append({"face": poly.index, "density": 0.0, "worldArea": world_area, "uvArea": uv_area})
            values.append(0.0)
            continue
        density = resolution * (uv_area / world_area) ** 0.5
        values.append(density)
        faces.append({"face": poly.index, "density": density, "worldArea": world_area, "uvArea": uv_area})
    ordered = sorted(values)
    count = len(ordered)

    def _pct(p):
        if not count:
            return None
        pos = min(count - 1, max(0, int(round((count - 1) * p))))
        return ordered[pos]

    mean = sum(ordered) / count if count else None
    if count:
        median = ordered[count // 2] if count % 2 else (ordered[count // 2 - 1] + ordered[count // 2]) / 2.0
        variance = sum((value - mean) ** 2 for value in ordered) / count
        cv = (variance ** 0.5) / mean if mean else None
    else:
        median, cv = None, None
    result = {
        "layer": layer.name,
        "resolution": resolution,
        "facesMeasured": count,
        "zeroAreaFaces": zero_area,
        "zeroUvFaces": zero_uv,
        "mean": mean,
        "median": median,
        "min": ordered[0] if count else None,
        "max": ordered[-1] if count else None,
        "p10": _pct(0.10),
        "p90": _pct(0.90),
        "cv": cv,
        "uniform": bool(cv is not None and cv <= 0.15),
        "unit": "texels per world unit",
    }
    if per_face:
        result["perFace"] = faces
    return result


@register("uv", "stats", kind="read", args=["object", "resolution", "perFace"], help="Report UV layers, island-ish loop counts and texel density (texels per world unit) at the requested texture resolution.")
def stats(args):
    obj = _mesh(args)
    mesh = obj.data
    resolution = args.get("resolution")
    if resolution is None:
        resolution = 1024
    try:
        resolution = int(resolution)
    except (TypeError, ValueError):
        raise OpsError("BAD_ARGS", "resolution must be a positive integer")
    if resolution <= 0:
        raise OpsError("BAD_ARGS", "resolution must be a positive integer")
    layers = []
    for layer in mesh.uv_layers:
        used = sum(1 for loop in mesh.loops if layer.data[loop.index].uv.length_squared > 0)
        layers.append({"name": layer.name, "loops": used, "active": layer.active})
    active = mesh.uv_layers.active or (mesh.uv_layers[0] if len(mesh.uv_layers) else None)
    density = _texel_density(obj, mesh, active, resolution, bool(args.get("perFace"))) if active is not None else None
    return {
        "object": obj.name,
        "uvLayers": layers,
        "vertices": len(mesh.vertices),
        "faces": len(mesh.polygons),
        "texelDensity": density,
    }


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
    density = stats({"object": obj.name, "resolution": 1024})["texelDensity"]
    checks["texelDensity"] = bool(density and density["facesMeasured"] == 6 and density["mean"] is not None)
    bpy.data.objects.remove(obj, do_unlink=True)
    return {"checks": checks, "ok": all(checks.values())}


@register("uv", "help", kind="read", help="Cheat sheet for the uv family.")
def help_(args):
    return {
        "family": "uv",
        "ops": ["stats", "smart_project", "unwrap", "project", "pack", "selftest", "help"],
        "note": "All mutating ops enter/exit edit mode themselves; uv maps are kept, never replaced. uv_stats reports texel density as resolution * sqrt(uv area / world area) per face (texels per world unit) for the active layer; pass resolution to match the target texture size.",
    }
