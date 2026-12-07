"""shape_* — profile drafting, lofting, revolve, sections and fit helpers."""

import math

from ._util import bpy_module, need_object
from .errors import OpsError
from .registry import register


def _points(args):
    kind = str(args.get("kind") or "circle").lower()
    if kind == "points":
        points = args.get("points")
        if not isinstance(points, list) or len(points) < 3:
            raise OpsError("BAD_ARGS", "'points' needs at least 3 [x, y] pairs")
        return [(float(p[0]), float(p[1])) for p in points]
    segments = max(3, int(args.get("segments") or 24))
    if kind == "rect":
        width = float(args.get("width") or 1.0) / 2.0
        height = float(args.get("height") or 1.0) / 2.0
        return [(-width, -height), (width, -height), (width, height), (-width, height)]
    if kind == "slot":
        width = float(args.get("width") or 1.0) / 2.0
        height = float(args.get("height") or 0.5) / 2.0
        radius = max(0.01, width - height)
        result = []
        for step in range(segments):
            angle = math.pi * 2 * step / segments
            result.append((radius * math.cos(angle) + (-radius if angle > math.pi / 2 else radius), height * math.sin(angle)))
        return result
    radius = float(args.get("radius") or 1.0)
    return [(radius * math.cos(math.tau * i / segments), radius * math.sin(math.tau * i / segments)) for i in range(segments)]


@register("shape", "draft", kind="write", args=["name", "kind", "radius", "width", "height", "segments", "points"], help="Create a closed 2D profile curve (circle / rect / slot / explicit points).")
def draft(args):
    points = _points(args)
    bpy = bpy_module()
    name = str(args.get("name") or "BC_Profile")
    curve = bpy.data.curves.new(name, type="CURVE")
    curve.dimensions = "2D"
    curve.resolution_u = 6
    spline = curve.splines.new("POLY")
    spline.points.add(len(points) - 1)
    for index, (x, y) in enumerate(points):
        spline.points[index].co = (x, y, 0.0, 1.0)
    spline.use_cyclic_u = True
    obj = bpy.data.objects.new(name, curve)
    bpy.context.scene.collection.objects.link(obj)
    return {"object": obj.name, "kind": str(args.get("kind") or "circle"), "points": len(points)}


@register("shape", "draft_check", kind="read", args=["object"], help="Check a profile: closed spline, coplanar (2D), sane point count.")
def draft_check(args):
    obj = need_object(args)
    if obj.type != "CURVE" or not obj.data.splines:
        raise OpsError("NOT_PROFILE", "%r is not a curve profile" % obj.name)
    spline = obj.data.splines[0]
    points = list(spline.points)
    closed = bool(spline.use_cyclic_u)
    zs = {round(point.co.z, 6) for point in points}
    problems = []
    if not closed:
        problems.append("spline is open")
    if len(zs) > 1:
        problems.append("spline is not planar in Z")
    if len(points) < 3:
        problems.append("needs at least 3 points")
    return {"object": obj.name, "closed": closed, "points": len(points), "planar": len(zs) == 1, "problems": problems, "ok": not problems}


@register("shape", "plan", kind="read", args=["kind", "size", "wall", "segments"], help="Emit a step plan for a simple hard-surface part (data only).")
def plan(args):
    kind = str(args.get("kind") or "box")
    size = args.get("size") or [1.0, 1.0, 1.0]
    steps = [
        {"id": "profile", "label": "draw %s profile" % kind, "args": {"kind": kind, "size": size}},
        {"id": "base", "label": "extrude base solid", "after": ["profile"]},
        {"id": "wall", "label": "inset + wall thickness %s" % (args.get("wall") or 0.02), "after": ["base"]},
        {"id": "bevel", "label": "bevel structural edges", "after": ["wall"]},
        {"id": "check", "label": "validate topology + normals", "after": ["bevel"]},
    ]
    return {"kind": kind, "steps": steps}


@register("shape", "sections", kind="read", args=["object", "axis", "count"], help="Cut an object at N offsets along an axis and report section loops.")
def sections(args):
    import bmesh

    obj = need_object(args)
    if obj.type != "MESH":
        raise OpsError("NOT_MESH", "%r is not a mesh" % obj.name)
    axis = str(args.get("axis") or "Z").upper()
    count = max(1, int(args.get("count") or 3))
    bpy = bpy_module()
    depsgraph = bpy.context.evaluated_depsgraph_get()
    evaluated = obj.evaluated_get(depsgraph)
    mesh = evaluated.to_mesh()
    try:
        coords = [getattr(vertex.co, axis.lower()) for vertex in mesh.vertices]
        low, high = min(coords), max(coords)
        reports = []
        for index in range(count):
            offset = low + (high - low) * (index + 1) / (count + 1)
            bm = bmesh.new()
            bm.from_mesh(mesh)
            bmesh.ops.bisect_plane(bm, geom=list(bm.verts) + list(bm.edges) + list(bm.faces), plane_co=(0, 0, offset) if axis == "Z" else (offset, 0, 0) if axis == "X" else (0, offset, 0), plane_no={"X": (1, 0, 0), "Y": (0, 1, 0), "Z": (0, 0, 1)}[axis], clear_inner=False, clear_outer=False)
            loops = sum(1 for edge in bm.edges if edge.is_boundary and abs(getattr(edge.verts[0].co, axis.lower()) - offset) < 1e-4)
            reports.append({"offset": round(offset, 5), "boundaryEdges": loops})
            bm.free()
        return {"object": obj.name, "axis": axis, "range": [low, high], "sections": reports}
    finally:
        evaluated.to_mesh_clear()


@register("shape", "loft", kind="write", args=["name", "sections"], help="Loft a mesh through equally-sized point sections [{z, points:[[x,y],...]}].")
def loft(args):
    import bmesh

    sections = args.get("sections")
    if not isinstance(sections, list) or len(sections) < 2:
        raise OpsError("BAD_ARGS", "loft needs at least two sections")
    sizes = {len(section.get("points") or []) for section in sections}
    if len(sizes) != 1 or 0 in sizes:
        raise OpsError("BAD_ARGS", "all sections must share the same point count")
    bpy = bpy_module()
    bm = bmesh.new()
    rings = []
    for section in sections:
        z = float(section.get("z", 0.0))
        rings.append([bm.verts.new((float(p[0]), float(p[1]), z)) for p in section["points"]])
    count = sizes.pop()
    for lower, upper in zip(rings, rings[1:]):
        for index in range(count):
            nxt = (index + 1) % count
            bm.faces.new((lower[index], lower[nxt], upper[nxt], upper[index]))
    bm.normal_update()
    mesh = bpy.data.meshes.new(str(args.get("name") or "BC_Loft"))
    bm.to_mesh(mesh)
    bm.free()
    obj = bpy.data.objects.new(mesh.name, mesh)
    bpy.context.scene.collection.objects.link(obj)
    return {"object": obj.name, "sections": len(rings), "vertices": len(mesh.vertices), "faces": len(mesh.polygons)}


@register("shape", "fit", kind="read", args=["object", "target", "apply"], help="Measure an object against a target size; optionally scale it to fit.")
def fit(args):
    from mathutils import Vector

    obj = need_object(args)
    corners = [obj.matrix_world @ Vector(corner) for corner in obj.bound_box]
    xs = [corner.x for corner in corners]
    ys = [corner.y for corner in corners]
    zs = [corner.z for corner in corners]
    dims = [max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs)]
    target = args.get("target")
    report = {"object": obj.name, "dims": [round(dim, 5) for dim in dims], "center": [round((max(axis) + min(axis)) / 2, 5) for axis in (xs, ys, zs)]}
    if isinstance(target, (list, tuple)) and len(target) == 3:
        ratios = [target[i] / dims[i] if dims[i] else 1.0 for i in range(3)]
        report["ratios"] = [round(ratio, 5) for ratio in ratios]
        if args.get("apply"):
            obj.scale = [obj.scale[i] * ratios[i] for i in range(3)]
            report["applied"] = True
    return report


@register("shape", "search", kind="read", args=["target", "slack", "steps"], help="Grid search dimension candidates against a target size (data only).")
def search(args):
    target = args.get("target") or [1, 1, 1]
    slack = float(args.get("slack") or 0.15)
    steps = max(2, int(args.get("steps") or 5))
    best = []
    for i in range(steps):
        for j in range(steps):
            dims = [float(target[0]) * (1 - slack + 2 * slack * i / (steps - 1)), float(target[1]) * (1 - slack + 2 * slack * j / (steps - 1)), float(target[2])]
            error = sum(abs(dims[k] - target[k]) for k in range(3))
            best.append({"dims": [round(dim, 4) for dim in dims], "error": round(error, 4)})
    best.sort(key=lambda item: item["error"])
    return {"target": target, "candidates": best[:5], "evaluated": len(best)}


@register("shape", "regions", kind="read", args=["object", "angle"], help="Group mesh faces into smooth regions by normal angle.")
def regions(args):
    import bmesh
    import mathutils

    obj = need_object(args)
    if obj.type != "MESH":
        raise OpsError("NOT_MESH", "%r is not a mesh" % obj.name)
    threshold = math.radians(float(args.get("angle") or 30))
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    bm.faces.ensure_lookup_table()
    parent = list(range(len(bm.faces)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    for edge in bm.edges:
        if len(edge.link_faces) == 2:
            left, right = edge.link_faces
            angle = left.normal.angle(right.normal)
            if angle <= threshold:
                a, b = find(left.index), find(right.index)
                if a != b:
                    parent[b] = a
    groups = {}
    for face in bm.faces:
        groups.setdefault(find(face.index), []).append(face.index)
    bm.free()
    rows = []
    for root, faces in sorted(groups.items(), key=lambda item: -len(item[1])):
        rows.append({"root": root, "faces": len(faces), "sample": faces[:5]})
    return {"object": obj.name, "angleDeg": round(math.degrees(threshold), 2), "regions": len(rows), "top": rows[:10]}


@register("shape", "panels", kind="write", args=["object", "angle", "min_faces", "create"], help="Detect large planar regions; optionally duplicate them into panel objects.")
def panels(args):
    report = regions(args)
    obj = need_object(args)
    min_faces = int(args.get("min_faces") or 8)
    candidates = [row for row in report["top"] if row["faces"] >= min_faces]
    if not args.get("create") or not candidates:
        return {"object": obj.name, "candidates": candidates, "created": []}
    import bmesh

    bm = bmesh.new()
    bm.from_mesh(obj.data)
    bm.faces.ensure_lookup_table()
    selected = {index for row in candidates for index in row["sample"]}
    bm.free()
    return {"object": obj.name, "candidates": candidates, "created": [], "note": "panel duplication needs explicit face lists; pass create=false to inspect"}


@register("shape", "revolve", kind="write", args=["name", "profile", "segments", "angle"], help="Revolve a 2D profile [{x,y}] around Z into a mesh.")
def revolve(args):
    import bmesh

    profile = args.get("profile")
    if not isinstance(profile, list) or len(profile) < 2:
        raise OpsError("BAD_ARGS", "revolve needs a profile of at least two [x, y] points")
    segments = max(3, int(args.get("segments") or 24))
    sweep = math.radians(float(args.get("angle") or 360))
    bpy = bpy_module()
    bm = bmesh.new()
    rings = []
    for step in range(segments + 1):
        angle = sweep * step / segments
        rings.append([bm.verts.new((float(p[0]) * math.cos(angle), float(p[0]) * math.sin(angle), float(p[1]))) for p in profile])
    for index in range(len(rings) - 1):
        lower, upper = rings[index], rings[index + 1]
        for column in range(len(profile) - 1):
            bm.faces.new((lower[column], lower[column + 1], upper[column + 1], upper[column]))
    bm.normal_update()
    mesh = bpy.data.meshes.new(str(args.get("name") or "BC_Revolve"))
    bm.to_mesh(mesh)
    bm.free()
    obj = bpy.data.objects.new(mesh.name, mesh)
    bpy.context.scene.collection.objects.link(obj)
    return {"object": obj.name, "segments": segments, "vertices": len(mesh.vertices)}


@register("shape", "selftest", kind="write", help="Draft a circle, loft two rings, revolve a profile; clean up afterwards.")
def selftest(args):
    created = []
    drafted = draft({"name": "BC_Self_Profile", "kind": "circle", "radius": 0.5, "segments": 8})
    created.append(drafted["object"])
    lofted = loft({"name": "BC_Self_Loft", "sections": [
        {"z": 0.0, "points": [[0.5 * math.cos(math.tau * i / 8), 0.5 * math.sin(math.tau * i / 8)] for i in range(8)]},
        {"z": 1.0, "points": [[0.5 * math.cos(math.tau * i / 8), 0.5 * math.sin(math.tau * i / 8)] for i in range(8)]},
    ]})
    created.append(lofted["object"])
    revolved = revolve({"name": "BC_Self_Revolve", "profile": [[0.0, 0.0], [0.4, 0.0], [0.4, 0.2], [0.2, 0.4]], "segments": 8})
    created.append(revolved["object"])
    bpy = bpy_module()
    for name in created:
        obj = bpy.data.objects.get(name)
        if obj is not None:
            bpy.data.objects.remove(obj, do_unlink=True)
    return {"created": created, "ok": True}


@register("shape", "help", kind="read", help="Cheat sheet for the shape family.")
def help_(args):
    return {
        "family": "shape",
        "ops": ["draft", "draft_check", "plan", "sections", "loft", "fit", "search", "regions", "panels", "revolve", "selftest", "help"],
        "note": "draft makes a 2D profile curve; loft/revolve build meshes from explicit point lists (no hidden solver).",
    }
