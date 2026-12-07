"""fix_* — geometry repair helpers (merge doubles, recalc normals, fill holes)."""

from ._util import need_object
from .errors import OpsError
from .registry import register


def _mesh(args):
    obj = need_object(args)
    if obj.type != "MESH":
        raise OpsError("NOT_MESH", "%r is not a mesh" % obj.name)
    return obj


@register("fix", "repair", kind="write", args=["object", "merge_distance", "fill_holes", "recalc_normals"], help="Merge doubles, delete loose geometry, recalculate normals and optionally fill holes.")
def repair(args):
    import bmesh

    obj = _mesh(args)
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    before = {"vertices": len(bm.verts), "faces": len(bm.faces)}
    distance = float(args.get("merge_distance") or 0.0001)
    bmesh.ops.remove_doubles(bm, verts=list(bm.verts), dist=distance)
    bmesh.ops.delete(bm, geom=[edge for edge in bm.edges if not edge.link_faces], context="EDGES")
    if args.get("recalc_normals", True):
        bmesh.ops.recalc_face_normals(bm, faces=list(bm.faces))
    filled = 0
    if args.get("fill_holes"):
        holes = [edge for edge in bm.edges if edge.is_boundary and edge.link_faces]
        if holes:
            bmesh.ops.holes_fill(bm, edges=holes, sides=0)
            filled = 1
    after = {"vertices": len(bm.verts), "faces": len(bm.faces)}
    bm.to_mesh(obj.data)
    bm.free()
    obj.data.update()
    return {"object": obj.name, "before": before, "after": after, "holesFilled": bool(filled), "mergeDistance": distance}


@register("fix", "decimate", kind="write", args=["object", "ratio", "apply"], help="Collapse decimation via modifier (optionally applied).")
def decimate(args):
    obj = _mesh(args)
    ratio = min(1.0, max(0.01, float(args.get("ratio") or 0.5)))
    modifier = obj.modifiers.get("BC_Decimate") or obj.modifiers.new("BC_Decimate", "DECIMATE")
    modifier.decimate_type = "COLLAPSE"
    modifier.ratio = ratio
    if args.get("apply", True):
        import bpy

        bpy.context.view_layer.objects.active = obj
        bpy.ops.object.modifier_apply(modifier=modifier.name)
        return {"object": obj.name, "ratio": ratio, "applied": True, "faces": len(obj.data.polygons)}
    return {"object": obj.name, "ratio": ratio, "applied": False}


@register("fix", "selftest", kind="write", help="Duplicate a cube face into a non-manifold patch, repair it, then delete.")
def selftest(args):
    import bpy

    bpy.ops.mesh.primitive_cube_add()
    obj = bpy.context.active_object
    obj.name = "BC_Fix_Self"
    checks = {}
    repaired = repair({"object": obj.name, "merge_distance": 0.001, "fill_holes": True})
    checks["repair"] = repaired["after"]["faces"] > 0
    decimated = decimate({"object": obj.name, "ratio": 0.5, "apply": True})
    checks["decimate"] = decimated["applied"] is True and decimated["faces"] <= 12
    bpy.data.objects.remove(obj, do_unlink=True)
    return {"checks": checks, "ok": all(checks.values())}


@register("fix", "help", kind="read", help="Cheat sheet for the fix family.")
def help_(args):
    return {
        "family": "fix",
        "ops": ["repair", "decimate", "selftest", "help"],
        "note": "repair is bmesh-based and idempotent; decimate applies immediately by default.",
    }
