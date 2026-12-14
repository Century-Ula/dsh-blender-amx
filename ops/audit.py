"""Audit family: geometry and scene checks that a render cannot hide.

A render shows surfaces, not topology. Flipped normals, loose vertices, degenerate
faces, unapplied scale and shared mesh datablocks all survive a looking-good
screenshot and then break on export, on import in the target engine, or two weeks
later when someone tries to rig the thing. These ops report numbers, not taste.

Ops in the contract directory: audit_mesh, audit_scene, audit_duplicates,
audit_selftest, audit_help.
"""

from . import registry
from ._util import bpy_module, stamp
from .errors import OpsError

# Below this a face is a numerical artefact, not geometry. Blender's own
# "degenerate" threshold is around here for unit-scale meshes.
AREA_EPS = 1e-9
SCALE_EPS = 1e-4
# Hard-surface shading threshold, in degrees. Anything at or above this is a
# hard edge: it needs a bevel (or at least a sharp mark) and a weighted normal,
# otherwise the render reads as plastic.
DEFAULT_SHARP_ANGLE = 30.0


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if str(item).strip()]
    text = str(value).strip()
    return [text] if text else []


def _meshes(names, selection_only=False):
    bpy = bpy_module()
    if names:
        out, missing = [], []
        for name in names:
            obj = bpy.data.objects.get(name)
            if obj is None:
                missing.append(name)
            elif obj.type != "MESH":
                missing.append("%s (%s)" % (name, obj.type))
            else:
                out.append(obj)
        if missing:
            raise OpsError("NOT_FOUND", "not a mesh object: %s" % ", ".join(missing))
        return out
    pool = bpy.context.selected_objects if selection_only else bpy.data.objects
    return [obj for obj in pool if obj.type == "MESH"]


def _hard_surface(obj, bm, sharp_angle_deg):
    """Shading facts a render cannot show: edge sharpness, bevels, normals."""
    angles = []
    manifold = 0
    for edge in bm.edges:
        if len(edge.link_faces) == 2:
            manifold += 1
            angles.append(edge.calc_face_angle(0.0) * 57.29577951308232)
    sharp = sum(1 for angle in angles if angle >= sharp_angle_deg)
    modifiers = [mod.type for mod in obj.modifiers]
    bevel_weights = False
    try:
        bevel_weights = bm.edges.layers.float.get("bevel_weight_edge") is not None
    except Exception:
        bevel_weights = False
    mesh = obj.data
    smooth_faces = sum(1 for poly in mesh.polygons if poly.use_smooth)
    return {
        "edges": len(bm.edges),
        "manifoldEdges": manifold,
        "sharpAngleDeg": sharp_angle_deg,
        "sharpEdges": sharp,
        "avgDihedralDeg": (sum(angles) / len(angles)) if angles else 0.0,
        "maxDihedralDeg": max(angles) if angles else 0.0,
        "bevelModifier": "BEVEL" in modifiers,
        "bevelWeights": bevel_weights,
        "weightedNormalModifier": "WEIGHTED_NORMAL" in modifiers,
        "customNormals": bool(getattr(mesh, "has_custom_normals", False)),
        "smoothFaces": smooth_faces,
        "flatFaces": len(mesh.polygons) - smooth_faces,
    }


def _audit_one(obj, sharp_angle_deg=DEFAULT_SHARP_ANGLE):
    import bmesh

    mesh = obj.data
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        bm.verts.ensure_lookup_table()
        bm.edges.ensure_lookup_table()
        bm.faces.ensure_lookup_table()

        boundary = sum(1 for edge in bm.edges if len(edge.link_faces) == 1)
        nonmanifold = sum(1 for edge in bm.edges if len(edge.link_faces) > 2)
        loose_edges = sum(1 for edge in bm.edges if len(edge.link_faces) == 0)
        loose_verts = sum(1 for vert in bm.verts if not vert.link_edges)
        degenerate = sum(1 for face in bm.faces if face.calc_area() < AREA_EPS)
        ngons = sum(1 for face in bm.faces if len(face.verts) > 4)
        quads = sum(1 for face in bm.faces if len(face.verts) == 4)
        tris = sum(len(face.verts) - 2 for face in bm.faces)
        face_count = len(bm.faces)
        vert_count = len(bm.verts)
        edge_count = len(bm.edges)
        hard = _hard_surface(obj, bm, sharp_angle_deg)
    finally:
        bm.free()

    scale = tuple(round(value, 6) for value in obj.scale)
    unapplied_scale = any(abs(value - 1.0) > SCALE_EPS for value in scale)
    rotation = tuple(round(value, 6) for value in obj.rotation_euler)
    unapplied_rotation = any(abs(value) > SCALE_EPS for value in rotation)
    issues = []
    if nonmanifold:
        issues.append({"code": "NONMANIFOLD", "severity": "high", "count": nonmanifold, "detail": "edges shared by more than two faces"})
    if boundary:
        issues.append({"code": "BOUNDARY", "severity": "medium", "count": boundary, "detail": "edges with a single face (open mesh or missing caps)"})
    if degenerate:
        issues.append({"code": "DEGENERATE", "severity": "high", "count": degenerate, "detail": "faces with ~zero area"})
    if loose_verts:
        issues.append({"code": "LOOSE_VERTS", "severity": "low", "count": loose_verts, "detail": "vertices attached to no edge"})
    if loose_edges:
        issues.append({"code": "LOOSE_EDGES", "severity": "low", "count": loose_edges, "detail": "edges attached to no face"})
    if ngons:
        issues.append({"code": "NGONS", "severity": "low", "count": ngons, "detail": "faces with more than four vertices; triangulation varies by exporter"})
    if unapplied_scale:
        issues.append({"code": "UNAPPLIED_SCALE", "severity": "medium", "count": 1, "detail": "object scale %s" % (scale,)})
    if unapplied_rotation:
        issues.append({"code": "UNAPPLIED_ROTATION", "severity": "low", "count": 1, "detail": "object rotation %s" % (rotation,)})
    if not face_count:
        issues.append({"code": "NO_FACES", "severity": "high", "count": 0, "detail": "mesh has no faces"})
    if hard["sharpEdges"] and not (hard["bevelModifier"] or hard["bevelWeights"]):
        issues.append({
            "code": "HARD_EDGES_UNBEVELED",
            "severity": "low",
            "count": hard["sharpEdges"],
            "detail": "edges sharper than %.1f deg with no bevel modifier or bevel weights" % sharp_angle_deg,
        })
    if hard["sharpEdges"] and not (hard["weightedNormalModifier"] or hard["customNormals"]):
        issues.append({
            "code": "NO_WEIGHTED_NORMALS",
            "severity": "low",
            "count": hard["sharpEdges"],
            "detail": "hard edges without weighted normals; large faces shade grey/flat",
        })

    return {
        "object": obj.name,
        "mesh": mesh.name,
        "users": mesh.users,
        "verts": vert_count,
        "edges": edge_count,
        "faces": face_count,
        "tris": tris,
        "quads": quads,
        "boundaryEdges": boundary,
        "nonmanifoldEdges": nonmanifold,
        "looseVerts": loose_verts,
        "looseEdges": loose_edges,
        "degenerateFaces": degenerate,
        "ngons": ngons,
        "scale": list(scale),
        "rotation": list(rotation),
        "modifiers": [mod.type for mod in obj.modifiers],
        "hardSurface": hard,
        "issues": issues,
    }


@registry.register(
    "audit",
    "mesh",
    kind="read",
    args=["objects", "selectionOnly", "sharpAngle"],
    help="Per-object topology audit: non-manifold/boundary edges, loose geometry, degenerate faces, n-gons, unapplied transforms, plus hard-surface facts (sharp edge count, bevels, weighted normals).",
)
def audit_mesh(args):
    sharp_angle = args.get("sharpAngle")
    if sharp_angle is None:
        sharp_angle = DEFAULT_SHARP_ANGLE
    try:
        sharp_angle = float(sharp_angle)
    except (TypeError, ValueError):
        raise OpsError("BAD_ARGS", "sharpAngle must be a number of degrees")
    if not (0.0 < sharp_angle <= 180.0):
        raise OpsError("BAD_ARGS", "sharpAngle must be within (0, 180] degrees")
    objects = _meshes(_as_list(args.get("objects")), bool(args.get("selectionOnly")))
    if not objects:
        raise OpsError("NO_TARGETS", "no mesh objects matched", hint="pass objects=['Name'] or select meshes")
    reports = [_audit_one(obj, sharp_angle) for obj in objects]
    totals = {
        "objects": len(reports),
        "verts": sum(item["verts"] for item in reports),
        "tris": sum(item["tris"] for item in reports),
        "nonmanifoldEdges": sum(item["nonmanifoldEdges"] for item in reports),
        "boundaryEdges": sum(item["boundaryEdges"] for item in reports),
        "looseVerts": sum(item["looseVerts"] for item in reports),
        "degenerateFaces": sum(item["degenerateFaces"] for item in reports),
        "ngons": sum(item["ngons"] for item in reports),
        "sharpEdges": sum(item["hardSurface"]["sharpEdges"] for item in reports),
        "sharpAngleDeg": sharp_angle,
    }
    high = [issue for item in reports for issue in item["issues"] if issue["severity"] == "high"]
    return {
        "ok": not high,
        "totals": totals,
        "objects": reports,
        "auditedAt": stamp(),
        "note": "ok means no high-severity issue; medium/low findings are reported, not hidden.",
    }


@registry.register(
    "audit",
    "scene",
    kind="read",
    args=["includeHidden", "manifest", "expected"],
    help="Scene inventory: object/mesh/material counts, hidden objects, meshes with no material, empty collections. manifest=true adds the object inventory, orphan datablock counts and an unexpected-object diff against expected names.",
)
def audit_scene(args):
    bpy = bpy_module()
    include_hidden = bool(args.get("includeHidden"))
    objects = list(bpy.data.objects)
    visible = [obj for obj in objects if not obj.hide_viewport]
    pool = objects if include_hidden else visible
    by_type = {}
    for obj in pool:
        by_type[obj.type] = by_type.get(obj.type, 0) + 1
    no_material = [obj.name for obj in pool if obj.type == "MESH" and not obj.data.materials]
    no_faces = [obj.name for obj in pool if obj.type == "MESH" and not obj.data.polygons]
    meshes = [obj for obj in pool if obj.type == "MESH"]
    result = {
        "objects": len(pool),
        "hidden": len(objects) - len(visible),
        "byType": by_type,
        "meshes": len(meshes),
        "materials": len(bpy.data.materials),
        "collections": len(bpy.data.collections),
        "sceneCollections": len(bpy.context.scene.collection.children),
        "meshWithoutMaterial": no_material[:40],
        "meshWithoutFaces": no_faces[:40],
        "auditedAt": stamp(),
    }
    if args.get("manifest"):
        manifest = []
        for obj in pool:
            manifest.append({
                "name": obj.name,
                "type": obj.type,
                "visible": not obj.hide_viewport,
                "hideRender": bool(obj.hide_render),
                "parent": obj.parent.name if obj.parent else None,
                "data": obj.data.name if obj.data is not None else None,
                "modifiers": [mod.type for mod in obj.modifiers],
            })
        result["manifest"] = manifest
        result["orphans"] = {
            "objects": sum(1 for obj in bpy.data.objects if obj.users == 0),
            "meshes": sum(1 for mesh in bpy.data.meshes if mesh.users == 0),
            "materials": sum(1 for mat in bpy.data.materials if mat.users == 0),
            "images": sum(1 for img in bpy.data.images if img.users == 0),
        }
    expected = args.get("expected")
    if expected is not None:
        expected_list = _as_list(expected)
        expected_set = set(expected_list)
        names = [obj.name for obj in objects]
        unexpected = [name for name in names if name not in expected_set]
        result["expected"] = expected_list
        result["unexpected"] = unexpected
        result["ok"] = not unexpected
    return result


@registry.register(
    "audit",
    "duplicates",
    kind="read",
    args=["objects"],
    help="Objects sharing one mesh datablock, and names that differ only by Blender's .001 suffix.",
)
def audit_duplicates(args):
    bpy = bpy_module()
    names = _as_list(args.get("objects"))
    pool = [bpy.data.objects[name] for name in names if bpy.data.objects.get(name)] if names else list(bpy.data.objects)
    shared = {}
    for obj in pool:
        if obj.type == "MESH" and obj.data.users > 1:
            shared.setdefault(obj.data.name, []).append(obj.name)

    import re

    suffix = re.compile(r"^(.*)\.\d{3}$")
    groups = {}
    for obj in pool:
        match = suffix.match(obj.name)
        if match:
            groups.setdefault(match.group(1), []).append(obj.name)

    return {
        "sharedMeshes": [{"mesh": key, "objects": value} for key, value in sorted(shared.items())],
        "suffixedNames": [{"base": key, "objects": value} for key, value in sorted(groups.items())],
        "objects": len(pool),
        "auditedAt": stamp(),
    }


@registry.register("audit", "selftest", kind="read", args=[], help="Audit a throwaway mesh with a known defect and confirm it is reported.")
def audit_selftest(_args):
    bpy = bpy_module()
    mesh = bpy.data.meshes.new("bc-audit-selftest")
    # One triangle, one detached edge, one detached vertex: three defects at once.
    mesh.from_pydata(
        [(0, 0, 0), (1, 0, 0), (0, 1, 0), (5, 5, 5), (6, 6, 6), (9, 9, 9)],
        [(3, 4)],
        [(0, 1, 2)],
    )
    mesh.update()
    obj = bpy.data.objects.new("bc-audit-selftest", mesh)
    bpy.context.scene.collection.objects.link(obj)
    try:
        report = _audit_one(obj)
    finally:
        bpy.data.objects.remove(obj, do_unlink=True)
        bpy.data.meshes.remove(mesh)
    codes = {issue["code"] for issue in report["issues"]}
    expect = {"BOUNDARY", "LOOSE_VERTS", "LOOSE_EDGES"}
    return {"ok": expect.issubset(codes), "found": sorted(codes), "expected": sorted(expect), "report": report}


@registry.register("audit", "help", kind="read", args=[], help="What the audit ops check, and what they deliberately do not.")
def audit_help(_args):
    return {
        "text": (
            "audit — geometry facts a render hides\n"
            "  audit_mesh        per mesh: non-manifold and boundary edges, loose verts/edges,\n"
            "                    degenerate faces, n-gons, unapplied scale/rotation, modifiers\n"
            "  audit_scene       counts by type, hidden objects, meshes without material/faces\n"
            "  audit_duplicates  shared mesh datablocks, names differing only by .001\n"
            "\n"
            "Deliberately not checked: normals direction (unreliable across mesh types),\n"
            "UV overlap, texel density, shading artefacts. Use a render (blender_rt_see) for\n"
            "how it looks and these ops for whether it will survive export.\n"
        )
    }
