"""Assembly family (P6.4): scene hygiene for multi-part models.

An *assembly* is a set of parts that a person ships as one deliverable. This
family answers five questions about it, and deliberately nothing else:

===================================  =========================================
question                             op
===================================  =========================================
what is in it, and does it collide   ``assembly_scan``
what is it, on the record            ``assembly_manifest``
what may be merged                   ``assembly_merge`` (typed refusals)
what may be fixed without judgement   ``assembly_repair`` (safe fixes only)
what may be shipped                  ``assembly_export`` / ``assembly_gate``
===================================  =========================================

Conventions
-----------
* Geometry is read from Wavefront ``.obj`` and binary glTF ``.glb`` files. No
  third-party reader is used: both parsers are here, so the family works in a
  plain Python without numpy, Pillow or Blender.
* A part is identified as ``"<fileIndex>:<objectName>"``. The index is the
  position of the file in the scan order, so an id is stable for a given
  argument list and does not leak a temp-directory path.
* Interference is decided on axis-aligned envelopes. That test is *sound in one
  direction only*: disjoint envelopes prove the parts are disjoint, but
  overlapping envelopes only prove an intersection is possible. Every result
  that reports interference says so in ``approximation``.
* This family never invents a unit. ``unit`` is whatever the caller declared,
  or ``null`` with a note that the numbers are unitless.
* Nothing is silently rewritten. ``assembly_repair`` either names the fix that
  ran and the count it changed, or reports the problem as ``needs_manual``.

Ops: assembly_scan, assembly_manifest, assembly_merge, assembly_repair,
assembly_export, assembly_gate, assembly_selftest, assembly_help.
"""

import hashlib
import json
import math
import os
import struct

from . import registry
from ._util import read_json, stamp, store_path
from .errors import OpsError

FAMILY = "assembly"

SUPPORTED_READ = (".obj", ".glb")
SUPPORTED_WRITE = ("obj", "glb")

# A weld tolerance of 1e-4 is small enough to leave distinct facets alone and
# large enough to catch the vertex duplication that OBJ exporters leave behind.
DEFAULT_WELD = 1e-4
_AREA_EPS = 1e-12
_VOL_EPS = 1e-12
_DECIMALS = 6
_SEP_EPS = 1e-9

FIXES = (
    "drop_zero_area_faces",
    "weld_doubles",
    "remove_loose_vertices",
    "recalculate_normals",
)

_SIGNS = (
    (-1, -1, -1),
    (1, -1, -1),
    (1, 1, -1),
    (-1, 1, -1),
    (-1, -1, 1),
    (1, -1, 1),
    (1, 1, 1),
    (-1, 1, 1),
)

_EDGES = (
    (0, 1), (1, 2), (2, 3), (3, 0),
    (4, 5), (5, 6), (6, 7), (7, 4),
    (0, 4), (1, 5), (2, 6), (3, 7),
)

IDENTITY = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]

APPROX_INTERFERENCE = (
    "interference is decided on axis-aligned envelopes: disjoint envelopes prove "
    "the parts are disjoint, overlapping envelopes only prove interference is "
    "possible (a rotated part can have a large axis-aligned envelope)"
)


# --------------------------------------------------------------------------- #
# numbers and vectors
# --------------------------------------------------------------------------- #


def _num(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OpsError("BAD_ARGS", "%s must be a number, got %r" % (label, value))
    number = float(value)
    if math.isnan(number) or math.isinf(number):
        raise OpsError("BAD_ARGS", "%s must be finite, got %r" % (label, value))
    return number


def _vec(value, label, default=None):
    if value is None:
        if default is None:
            raise OpsError("BAD_ARGS", "%s is required (three numbers)" % label)
        return [float(component) for component in default]
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise OpsError("BAD_ARGS", "%s must be three numbers, got %r" % (label, value))
    return [_num(item, "%s[%d]" % (label, index)) for index, item in enumerate(value)]


def _add(a, b):
    return [a[0] + b[0], a[1] + b[1], a[2] + b[2]]


def _sub(a, b):
    return [a[0] - b[0], a[1] - b[1], a[2] - b[2]]


def _mul(a, k):
    return [a[0] * k, a[1] * k, a[2] * k]


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a, b):
    return [
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    ]


def _norm(a):
    return math.sqrt(_dot(a, a))


def _clamp(value, low, high):
    return low if value < low else (high if value > high else value)


def _r6(value):
    return round(float(value), _DECIMALS) + 0.0


def _canon(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha(payload):
    return hashlib.sha256(_canon(payload).encode("utf-8")).hexdigest()


def _r_axis(value):
    return [_r6(component) for component in value]


# --------------------------------------------------------------------------- #
# envelopes (Axis-Aligned for a mesh, Oriented when the caller declares one)
# --------------------------------------------------------------------------- #


def _corners(obb):
    center, half, axes = obb["center"], obb["half"], obb["axes"]
    out = []
    for sx, sy, sz in _SIGNS:
        point = list(center)
        for axis, sign, extent in ((axes[0], sx, half[0]), (axes[1], sy, half[1]), (axes[2], sz, half[2])):
            point = _add(point, _mul(axis, sign * extent))
        out.append(point)
    return out


def _rotation_axes(rotation, label):
    if not isinstance(rotation, (list, tuple)) or len(rotation) != 3:
        raise OpsError("BAD_ARGS", "%s must be three Euler angles in degrees" % label)
    rx = math.radians(_num(rotation[0], label + "[0]"))
    ry = math.radians(_num(rotation[1], label + "[1]"))
    rz = math.radians(_num(rotation[2], label + "[2]"))
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)
    # R = Rz @ Ry @ Rx; the rows are the box axes expressed in world space.
    return [
        [cz * cy, cz * sy * sx - sz * cx, cz * sy * cx + sz * sx],
        [sz * cy, sz * sy * sx + cz * cx, sz * sy * cx - cz * sx],
        [-sy, cy * sx, cy * cx],
    ]


def _finalize(center, half, axes, where):
    for index, extent in enumerate(half):
        if extent < 0.0:
            raise OpsError(
                "BAD_ARGS",
                "%s has a negative half extent on axis %d (%r)" % (where, index, extent),
            )
    if all(extent <= 0.0 for extent in half):
        raise OpsError("BAD_ARGS", "%s has zero size on all three axes" % where)
    for row in axes:
        if abs(_norm(row) - 1.0) > 1e-6:
            raise OpsError("BAD_ARGS", "%s axes must be unit length" % where)
    for i in range(3):
        for j in range(i + 1, 3):
            if abs(_dot(axes[i], axes[j])) > 1e-6:
                raise OpsError("BAD_ARGS", "%s axes must be orthogonal" % where)
    obb = {
        "type": "obb",
        "center": [_r6(v) for v in center],
        "half": [_r6(v) for v in half],
        "axes": [[_r6(v) for v in row] for row in axes],
        "flat": [extent <= 0.0 for extent in half],
    }
    obb["size"] = [_r6(2.0 * extent) for extent in obb["half"]]
    corners = _corners(obb)
    obb["corners"] = corners
    obb["aabb"] = {
        "min": [_r6(min(point[i] for point in corners)) for i in range(3)],
        "max": [_r6(max(point[i] for point in corners)) for i in range(3)],
    }
    return obb


def _box_from_bounds(low, high, where="bounds"):
    """The envelope of a mesh: always axis-aligned, possibly flat."""
    half = [(high[i] - low[i]) / 2.0 for i in range(3)]
    center = [(high[i] + low[i]) / 2.0 for i in range(3)]
    return _finalize(center, half, IDENTITY, where)


def _obb(env, where="envelope"):
    """Normalise an accepted envelope spelling to an OBB dict."""
    if not isinstance(env, dict):
        raise OpsError(
            "BAD_ARGS",
            "%s must be an object: {size, center?, rotation?}, {min, max} or {corners}" % where,
        )
    if "min" in env or "max" in env:
        low = _vec(env.get("min"), where + ".min")
        high = _vec(env.get("max"), where + ".max")
        for i in range(3):
            if high[i] < low[i]:
                raise OpsError("BAD_ARGS", "%s.max[%d] is below min" % (where, i))
        return _box_from_bounds(low, high, where)
    if "size" not in env:
        raise OpsError(
            "BAD_ARGS",
            "%s needs 'size' (+ optional center/rotation) or 'min'/'max'" % where,
        )
    size = _vec(env.get("size"), where + ".size")
    center = _vec(env.get("center"), where + ".center", default=[0.0, 0.0, 0.0])
    rotation = env.get("rotation")
    axes = _rotation_axes(rotation, where + ".rotation") if rotation is not None else IDENTITY
    return _finalize(center, [value / 2.0 for value in size], axes, where)


def _point_local(point, obb):
    delta = _sub(point, obb["center"])
    return [_dot(delta, obb["axes"][i]) for i in range(3)]


def _point_box_distance(point, obb):
    local = _point_local(point, obb)
    delta = [local[i] - _clamp(local[i], -obb["half"][i], obb["half"][i]) for i in range(3)]
    return math.sqrt(delta[0] ** 2 + delta[1] ** 2 + delta[2] ** 2)


def _segment_distance(p1, q1, p2, q2):
    """Closest distance between two segments (Ericson, Real-Time Collision Detection 5.1.9)."""
    d1 = _sub(q1, p1)
    d2 = _sub(q2, p2)
    r = _sub(p1, p2)
    a = _dot(d1, d1)
    e = _dot(d2, d2)
    f = _dot(d2, r)
    if a <= 1e-12 and e <= 1e-12:
        return _norm(r)
    if a <= 1e-12:
        s = 0.0
        t = _clamp(f / e, 0.0, 1.0)
    else:
        c = _dot(d1, r)
        if e <= 1e-12:
            t = 0.0
            s = _clamp(-c / a, 0.0, 1.0)
        else:
            b = _dot(d1, d2)
            denom = a * e - b * b
            s = _clamp((b * f - c * e) / denom, 0.0, 1.0) if abs(denom) > 1e-12 else 0.0
            t = (b * s + f) / e
            if t < 0.0:
                t = 0.0
                s = _clamp(-c / a, 0.0, 1.0)
            elif t > 1.0:
                t = 1.0
                s = _clamp((b - c) / a, 0.0, 1.0)
    c1 = _add(p1, _mul(d1, s))
    c2 = _add(p2, _mul(d2, t))
    return _norm(_sub(c1, c2))


def _box_distance(a, b):
    """Exact minimum distance between two disjoint boxes.

    For convex polytopes the minimum is attained at a vertex/face pair or at an
    edge/edge pair, so this is the distance, not an estimate.
    """
    best = float("inf")
    for corner in a["corners"]:
        best = min(best, _point_box_distance(corner, b))
    for corner in b["corners"]:
        best = min(best, _point_box_distance(corner, a))
    edges_a = [(a["corners"][i], a["corners"][j]) for i, j in _EDGES]
    edges_b = [(b["corners"][i], b["corners"][j]) for i, j in _EDGES]
    for p1, q1 in edges_a:
        for p2, q2 in edges_b:
            best = min(best, _segment_distance(p1, q1, p2, q2))
    return best


def _sat(a, b):
    """Separating-axis test for two OBBs (15 candidate axes)."""
    axes_a, axes_b = a["axes"], b["axes"]
    half_a, half_b = a["half"], b["half"]
    delta = _sub(b["center"], a["center"])
    candidates = []
    for i in range(3):
        candidates.append(("a%d" % i, axes_a[i]))
    for j in range(3):
        candidates.append(("b%d" % j, axes_b[j]))
    for i in range(3):
        for j in range(3):
            candidates.append(("a%d x b%d" % (i, j), _cross(axes_a[i], axes_b[j])))
    best = None
    for name, axis in candidates:
        length = _norm(axis)
        if length < 1e-9:  # parallel edges produce no usable axis
            continue
        direction = [axis[0] / length, axis[1] / length, axis[2] / length]
        distance = abs(_dot(delta, direction))
        radius_a = sum(abs(_dot(axes_a[k], direction)) * half_a[k] for k in range(3))
        radius_b = sum(abs(_dot(axes_b[k], direction)) * half_b[k] for k in range(3))
        overlap = radius_a + radius_b - distance
        if overlap < -_SEP_EPS:
            return {"overlapping": False, "axis": name, "separation": -overlap}
        if best is None or overlap < best["depth"]:
            best = {
                "overlapping": True,
                "depth": max(overlap, 0.0),
                "axis": name,
                "normal": direction,
                "faceAligned": name[0] in ("a", "b"),
            }
    if best is None:
        raise OpsError(
            "NOT_IMPLEMENTED",
            "no usable separating axis was found for these two envelopes",
            hint="this happens for degenerate (zero-extent) boxes; give a non-zero size",
        )
    return best


# --------------------------------------------------------------------------- #
# meshes
# --------------------------------------------------------------------------- #


def _triangulate(face):
    """Fan-triangulate a polygon; triangles keep the polygon winding."""
    if len(face) < 3:
        return []
    if len(face) == 3:
        return [(face[0], face[1], face[2])]
    return [(face[0], face[i], face[i + 1]) for i in range(1, len(face) - 1)]


def _polygon_area(vertices, face):
    """Newell's vector area, halved: correct for non-planar polygons too."""
    total = [0.0, 0.0, 0.0]
    count = len(face)
    for index in range(count):
        current = vertices[face[index]]
        nxt = vertices[face[(index + 1) % count]]
        total = _add(total, _cross(current, nxt))
    return _norm(total) / 2.0


def _bounds(vertices):
    if not vertices:
        raise OpsError("BAD_ARGS", "a mesh with no vertices has no bounds")
    low = [min(vertex[i] for vertex in vertices) for i in range(3)]
    high = [max(vertex[i] for vertex in vertices) for i in range(3)]
    return {"min": [_r6(v) for v in low], "max": [_r6(v) for v in high]}


def _mesh_hash(vertices, faces):
    return _sha({
        "format": "amx-mesh/1",
        "vertices": [[_r6(component) for component in vertex] for vertex in vertices],
        "faces": [list(int(index) for index in face) for face in faces],
    })


def _edge_counts(faces):
    counts = {}
    for face in faces:
        count = len(face)
        for index in range(count):
            a = int(face[index])
            b = int(face[(index + 1) % count])
            key = (a, b) if a < b else (b, a)
            counts[key] = counts.get(key, 0) + 1
    return counts


def _closed(faces):
    """Watertight: every undirected edge is shared by exactly two faces."""
    if not faces:
        return False
    return all(count == 2 for count in _edge_counts(faces).values())


def _signed_volume(vertices, faces):
    total = 0.0
    for face in faces:
        for a, b, c in _triangulate(face):
            total += _dot(vertices[a], _cross(vertices[b], vertices[c]))
    return total / 6.0


def _classify(vertices, faces, bounds):
    size = [_r6(bounds["max"][i] - bounds["min"][i]) for i in range(3)]
    largest = max(size) or 1.0
    thin = [axis for axis in range(3) if size[axis] <= largest * 1e-6]
    closed = _closed(faces)
    if thin:
        kind = "sheet" if len(thin) == 1 else ("line" if len(thin) == 2 else "point")
    elif not faces:
        kind = "empty"
    elif closed:
        long_axes = [axis for axis in range(3) if size[axis] > largest * 0.6]
        kind = "block" if len(long_axes) == 3 else "bar"
    else:
        kind = "shell"
    return {"kind": kind, "closed": closed, "thinAxes": thin, "size": size}


# --------------------------------------------------------------------------- #
# readers
# --------------------------------------------------------------------------- #


def _obj_name(path):
    return os.path.splitext(os.path.basename(path))[0] or "part"


def _read_obj(path):
    """Parse a Wavefront OBJ into parts.

    A part is a maximal run of faces under one ``o``/``g`` name. Vertices are
    attached to the part that declared them *and* to every part that references
    them, which keeps a loose (unfaced) vertex attached to its own object and
    lets ``assembly_repair`` find it later.
    """
    vertices = []
    parts = []
    current = {"name": None, "faces": [], "declared": set(), "materials": []}
    parts.append(current)
    libraries = []
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        for lineno, raw in enumerate(handle, 1):
            line = raw.strip()
            if not line or line[0] == "#":
                continue
            bits = line.split()
            key = bits[0]
            if key == "v":
                if len(bits) < 4:
                    raise OpsError("BAD_OBJ", "%s:%d: 'v' needs three coordinates" % (path, lineno))
                try:
                    vertex = [float(bits[1]), float(bits[2]), float(bits[3])]
                except ValueError as exc:
                    raise OpsError(
                        "BAD_OBJ", "%s:%d: malformed vertex (%s)" % (path, lineno, exc)
                    ) from exc
                vertices.append(vertex)
                current["declared"].add(len(vertices) - 1)
            elif key in ("o", "g"):
                name = " ".join(bits[1:]) or None
                if not current["faces"] and not current["declared"]:
                    current["name"] = name
                    continue
                if name is not None and name == current["name"]:
                    continue  # repeated group label, same object
                current = {"name": name, "faces": [], "declared": set(), "materials": []}
                parts.append(current)
            elif key == "usemtl":
                slot = " ".join(bits[1:]) or "default"
                if slot not in current["materials"]:
                    current["materials"].append(slot)
            elif key == "mtllib":
                library = " ".join(bits[1:])
                if library and library not in libraries:
                    libraries.append(library)
            elif key == "f":
                if len(bits) < 4:
                    raise OpsError("BAD_OBJ", "%s:%d: a face needs three or more vertices" % (path, lineno))
                face = []
                for token in bits[1:]:
                    head = token.split("/")[0]
                    try:
                        raw_index = int(head)
                    except ValueError as exc:
                        raise OpsError(
                            "BAD_OBJ", "%s:%d: malformed face index %r" % (path, lineno, token)
                        ) from exc
                    index = raw_index - 1 if raw_index > 0 else len(vertices) + raw_index
                    if index < 0 or index >= len(vertices):
                        raise OpsError(
                            "BAD_OBJ",
                            "%s:%d: face index %r is outside the %d vertices read so far"
                            % (path, lineno, raw_index, len(vertices)),
                        )
                    face.append(index)
                current["faces"].append(face)
    return _assemble_obj(parts, vertices, path, libraries)


def _assemble_obj(parts, vertices, path, libraries):
    out = []
    seen = {}
    for position, part in enumerate(parts):
        if not part["faces"]:
            continue
        used = set(part["declared"])
        for face in part["faces"]:
            used.update(face)
        order = sorted(used)
        remap = {global_index: local for local, global_index in enumerate(order)}
        name = part["name"] or _obj_name(path)
        if name in seen:
            seen[name] += 1
            name = "%s#%d" % (name, seen[name])
        else:
            seen[name] = 1
        out.append({
            "name": name,
            "vertices": [list(vertices[global_index]) for global_index in order],
            "faces": [[remap[index] for index in face] for face in part["faces"]],
            "materials": list(part["materials"]),
            "libraries": list(libraries),
            "index": position,
        })
    return out


_GLTF_COMPONENT = {
    5120: ("b", 1),
    5121: ("B", 1),
    5122: ("h", 2),
    5123: ("H", 2),
    5125: ("I", 4),
    5126: ("f", 4),
}
_GLTF_TYPE_COUNT = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}

_IDENT4 = [
    [1.0, 0.0, 0.0, 0.0],
    [0.0, 1.0, 0.0, 0.0],
    [0.0, 0.0, 1.0, 0.0],
    [0.0, 0.0, 0.0, 1.0],
]


def _mat_mul(a, b):
    return [
        [sum(a[i][k] * b[k][j] for k in range(4)) for j in range(4)]
        for i in range(4)
    ]


def _apply(m, point):
    return [
        m[0][0] * point[0] + m[0][1] * point[1] + m[0][2] * point[2] + m[0][3],
        m[1][0] * point[0] + m[1][1] * point[1] + m[1][2] * point[2] + m[1][3],
        m[2][0] * point[0] + m[2][1] * point[1] + m[2][2] * point[2] + m[2][3],
    ]


def _node_matrix(node):
    if "matrix" in node:
        values = node["matrix"]
        if not isinstance(values, (list, tuple)) or len(values) != 16:
            raise OpsError("BAD_GLB", "a node matrix must be 16 numbers")
        # glTF stores matrices column-major.
        return [[float(values[column * 4 + row]) for column in range(4)] for row in range(4)]
    translation = node.get("translation") or [0.0, 0.0, 0.0]
    rotation = node.get("rotation") or [0.0, 0.0, 0.0, 1.0]
    scale = node.get("scale") or [1.0, 1.0, 1.0]
    x, y, z, w = [float(value) for value in rotation]
    length = math.sqrt(x * x + y * y + z * z + w * w) or 1.0
    x, y, z, w = x / length, y / length, z / length, w / length
    rot = [
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
    ]
    rows = [
        [rot[i][j] * float(scale[j]) for j in range(3)] + [float(translation[i])]
        for i in range(3)
    ]
    rows.append([0.0, 0.0, 0.0, 1.0])
    return rows


def _gltf_accessor(doc, blob, index, label):
    accessors = doc.get("accessors") or []
    views = doc.get("bufferViews") or []
    if not isinstance(index, int) or index < 0 or index >= len(accessors):
        raise OpsError("BAD_GLB", "%s refers to accessor %r, which does not exist" % (label, index))
    accessor = accessors[index]
    if accessor.get("sparse"):
        raise OpsError(
            "NOT_IMPLEMENTED",
            "%s uses a sparse accessor" % label,
            hint="re-export the GLB without sparse accessors, or supply an OBJ",
        )
    count = int(accessor["count"])
    type_count = _GLTF_TYPE_COUNT.get(accessor["type"])
    if type_count is None:
        raise OpsError("NOT_IMPLEMENTED", "%s uses accessor type %r" % (label, accessor["type"]))
    pair = _GLTF_COMPONENT.get(accessor["componentType"])
    if pair is None:
        raise OpsError("NOT_IMPLEMENTED", "%s uses component type %r" % (label, accessor["componentType"]))
    code, size = pair
    view_index = accessor.get("bufferView")
    if view_index is None:
        return [tuple([0] * type_count) for _ in range(count)], accessor
    view = views[view_index]
    if int(view.get("buffer", 0) or 0) != 0:
        raise OpsError(
            "NOT_IMPLEMENTED",
            "%s reads buffer %r; only the embedded GLB buffer is supported"
            % (label, view.get("buffer")),
        )
    stride = int(view.get("byteStride") or (size * type_count))
    start = int(view.get("byteOffset", 0)) + int(accessor.get("byteOffset", 0))
    stride_code = "<" + code * type_count
    out = []
    for step in range(count):
        base = start + step * stride
        try:
            out.append(struct.unpack_from(stride_code, blob, base))
        except struct.error as exc:
            raise OpsError(
                "BAD_GLB", "%s runs past the end of the binary chunk (%s)" % (label, exc)
            ) from exc
    return out, accessor


def _read_glb(path):
    """Parse a binary glTF (2.0) into parts using only the standard library."""
    with open(path, "rb") as handle:
        data = handle.read()
    if len(data) < 12 or data[:4] != b"glTF":
        raise OpsError("BAD_GLB", "%s is not a binary glTF file" % path)
    version, = struct.unpack_from("<I", data, 4)
    if version != 2:
        raise OpsError(
            "NOT_IMPLEMENTED",
            "glTF version %d is not supported (only 2.0)" % version,
            hint="re-export the file as glTF 2.0",
        )
    offset = 12
    doc = None
    blob = b""
    while offset + 8 <= len(data):
        chunk_length, chunk_type = struct.unpack_from("<II", data, offset)
        body = data[offset + 8: offset + 8 + chunk_length]
        offset += 8 + chunk_length
        if chunk_type == 0x4E4F534A and doc is None:
            try:
                doc = json.loads(body.decode("utf-8"))
            except ValueError as exc:
                raise OpsError("BAD_GLB", "%s has an unreadable JSON chunk (%s)" % (path, exc)) from exc
        elif chunk_type == 0x004E4942 and not blob:
            blob = body
    if doc is None:
        raise OpsError("BAD_GLB", "%s has no JSON chunk" % path)

    meshes = doc.get("meshes") or []
    nodes = doc.get("nodes") or []
    materials = [entry.get("name") or "material-%d" % index for index, entry in enumerate(doc.get("materials") or [])]
    tokens = path.lower()  # keep the path in the error messages below
    del tokens

    parts = []

    def add_mesh(mesh_index, world, node_name):
        mesh = meshes[mesh_index]
        base = mesh.get("name") or node_name or "mesh-%d" % mesh_index
        for prim_index, primitive in enumerate(mesh.get("primitives") or []):
            extensions = primitive.get("extensions") or {}
            if "KHR_draco_mesh_compression" in extensions:
                raise OpsError(
                    "NOT_IMPLEMENTED",
                    "%s uses Draco mesh compression" % path,
                    hint="export the GLB without Draco, or supply an OBJ",
                )
            attributes = primitive.get("attributes") or {}
            if "POSITION" not in attributes:
                continue
            positions, _accessor = _gltf_accessor(
                doc, blob, attributes["POSITION"], "%s POSITION" % base
            )
            vertices = [_apply(world, list(position[:3])) for position in positions]
            faces = []
            if "indices" in primitive:
                indices, _ignored = _gltf_accessor(doc, blob, primitive["indices"], "%s indices" % base)
                flat = [int(row[0]) for row in indices]
                mode = int(primitive.get("mode", 4))
                if mode == 4:
                    for start in range(0, len(flat) - 2, 3):
                        faces.append([flat[start], flat[start + 1], flat[start + 2]])
                elif mode == 5:
                    for start in range(0, len(flat) - 2):
                        faces.append([flat[start], flat[start + 1], flat[start + 2]])
                else:
                    raise OpsError(
                        "NOT_IMPLEMENTED",
                        "%s uses primitive mode %d (only triangles are supported)" % (base, mode),
                        hint="triangulate the mesh before exporting",
                    )
            else:
                for start in range(0, len(vertices) - 2, 3):
                    faces.append([start, start + 1, start + 2])
            slot = primitive.get("material")
            name = base if len(mesh.get("primitives") or []) == 1 else "%s#%d" % (base, prim_index)
            parts.append({
                "name": name,
                "vertices": vertices,
                "faces": faces,
                "materials": [materials[slot]] if isinstance(slot, int) and 0 <= slot < len(materials) else [],
                "libraries": [],
                "index": len(parts),
            })

    if nodes:
        scene_index = doc.get("scene", 0)
        scenes = doc.get("scenes") or []
        roots = scenes[scene_index].get("nodes") if scenes and scene_index < len(scenes) else None
        if roots is None:
            children = {child for node in nodes for child in (node.get("children") or [])}
            roots = [index for index in range(len(nodes)) if index not in children]
        stack = [(int(root), _IDENT4) for root in roots]
        guard = 0
        while stack:
            index, parent = stack.pop(0)
            guard += 1
            if guard > 100000:
                raise OpsError("BAD_GLB", "%s node graph is too deep or cyclic" % path)
            node = nodes[index]
            world = _mat_mul(parent, _node_matrix(node))
            if "mesh" in node:
                add_mesh(int(node["mesh"]), world, node.get("name"))
            for child in node.get("children") or []:
                stack.append((int(child), world))
    else:
        for mesh_index in range(len(meshes)):
            add_mesh(mesh_index, _IDENT4, None)

    seen = {}
    for part in parts:
        name = part["name"]
        if name in seen:
            seen[name] += 1
            part["name"] = "%s#%d" % (name, seen[name])
        else:
            seen[name] = 1
    return parts


def _read_parts(path):
    extension = os.path.splitext(path)[1].lower()
    if extension == ".obj":
        return _read_obj(path)
    if extension == ".glb":
        return _read_glb(path)
    raise OpsError(
        "NOT_IMPLEMENTED",
        "cannot read %s files" % (extension or "<no extension>"),
        hint="this family reads .obj and .glb only",
        path=path,
    )


# --------------------------------------------------------------------------- #
# writers
# --------------------------------------------------------------------------- #


def _ensure_parent(path):
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)


def _fmt(value):
    text = "%.6f" % float(value)
    if text.startswith("-") and float(text) == 0.0:
        text = text[1:]
    return text


def _write_obj(path, parts, merged_name="merged"):
    _ensure_parent(path)
    lines = ["# dsh-blender-amx assembly export"]
    libraries = []
    for part in parts:
        for library in part.get("libraries") or []:
            if library not in libraries:
                libraries.append(library)
    for library in libraries:
        lines.append("mtllib %s" % library)
    for part in parts:
        lines.append("o %s" % part["name"])
        for material in part.get("materials") or []:
            lines.append("usemtl %s" % material)
        for vertex in part["vertices"]:
            lines.append("v %s %s %s" % (_fmt(vertex[0]), _fmt(vertex[1]), _fmt(vertex[2])))
        for face in part["faces"]:
            lines.append("f %s" % " ".join(str(int(index) + 1) for index in face))
    text = "\n".join(lines) + "\n"
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    return path, len(parts)


def _write_glb(path, parts):
    _ensure_parent(path)
    binary = bytearray()
    views = []
    accessors = []
    meshes = []
    nodes = []

    def align():
        while len(binary) % 4:
            binary.append(0)

    for part in parts:
        if not part["vertices"] or not part["faces"]:
            continue
        align()
        position_offset = len(binary)
        for vertex in part["vertices"]:
            binary += struct.pack("<3f", float(vertex[0]), float(vertex[1]), float(vertex[2]))
        align()
        index_offset = len(binary)
        flat = []
        for face in part["faces"]:
            for triangle in _triangulate(face):
                flat.extend(int(index) for index in triangle)
        for index in flat:
            binary += struct.pack("<I", index)
        align()

        position_view = len(views)
        views.append({
            "buffer": 0,
            "byteOffset": position_offset,
            "byteLength": len(part["vertices"]) * 12,
            "target": 34962,
        })
        index_view = len(views)
        views.append({
            "buffer": 0,
            "byteOffset": index_offset,
            "byteLength": len(flat) * 4,
            "target": 34963,
        })
        low = [min(vertex[axis] for vertex in part["vertices"]) for axis in range(3)]
        high = [max(vertex[axis] for vertex in part["vertices"]) for axis in range(3)]
        position_accessor = len(accessors)
        accessors.append({
            "bufferView": position_view,
            "componentType": 5126,
            "count": len(part["vertices"]),
            "type": "VEC3",
            "min": [_r6(value) for value in low],
            "max": [_r6(value) for value in high],
        })
        index_accessor = len(accessors)
        accessors.append({
            "bufferView": index_view,
            "componentType": 5125,
            "count": len(flat),
            "type": "SCALAR",
        })
        meshes.append({
            "name": part["name"],
            "primitives": [{
                "attributes": {"POSITION": position_accessor},
                "indices": index_accessor,
                "mode": 4,
            }],
        })
        nodes.append({"mesh": len(meshes) - 1, "name": part["name"]})

    if not meshes:
        raise OpsError("EMPTY_ASSEMBLY", "nothing to write: no part has both vertices and faces")

    doc = {
        "asset": {"version": "2.0", "generator": "dsh-blender-amx assembly export"},
        "scene": 0,
        "scenes": [{"nodes": list(range(len(nodes)))}],
        "nodes": nodes,
        "meshes": meshes,
        "accessors": accessors,
        "bufferViews": views,
        "buffers": [{"byteLength": len(binary)}],
    }
    json_bytes = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    json_bytes += b" " * ((4 - len(json_bytes) % 4) % 4)
    bin_bytes = bytes(binary)
    bin_bytes += b"\x00" * ((4 - len(bin_bytes) % 4) % 4)
    total = 12 + 8 + len(json_bytes) + 8 + len(bin_bytes)
    payload = (
        b"glTF"
        + struct.pack("<II", 2, total)
        + struct.pack("<II", len(json_bytes), 0x4E4F534A)
        + json_bytes
        + struct.pack("<II", len(bin_bytes), 0x004E4942)
        + bin_bytes
    )
    with open(path, "wb") as handle:
        handle.write(payload)
    return path, len(meshes)


# --------------------------------------------------------------------------- #
# store
# --------------------------------------------------------------------------- #


def _safe(name):
    return "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in str(name))


def _store_path(name):
    if not str(name or "").strip():
        raise OpsError("BAD_ARGS", "an assembly name is required", hint="pass assembly='<name>'")
    return store_path(FAMILY, "assembly-" + _safe(name))


def _store_load(name):
    return read_json(_store_path(name), None) or {}


def _store_save(name, payload):
    path = _store_path(name)
    _ensure_parent(path)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)
    return path


def _write_text(path, text):
    _ensure_parent(path)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    return path


# --------------------------------------------------------------------------- #
# scan
# --------------------------------------------------------------------------- #


def _unit_block(unit):
    if unit is None:
        return {"unit": None, "unitNote": "no unit declared; every number is in the file's own units"}
    return {"unit": str(unit), "unitNote": None}


def _scan_bpy_scene():
    try:
        import bpy  # noqa: F401 - only inside Blender
    except Exception as exc:  # noqa: BLE001 - the environment, not the code
        raise OpsError(
            "NO_BPY",
            "the live scene is only readable inside Blender (%s)" % exc,
            hint="pass paths=[...] with .obj/.glb files instead",
        ) from exc

    scene = bpy.context.scene
    parts = []
    for index, obj in enumerate(sorted((item for item in scene.objects if item.type == "MESH"), key=lambda item: item.name)):
        matrix = obj.matrix_world
        mesh = obj.data
        vertices = [list(matrix @ vertex.co) for vertex in mesh.vertices]
        faces = [list(polygon.vertices) for polygon in mesh.polygons]
        parts.append({
            "name": obj.name,
            "vertices": vertices,
            "faces": faces,
            "materials": [slot.material.name for slot in obj.material_slots if slot.material],
            "libraries": [],
            "index": index,
        })
    return parts


def _scan_parts(paths):
    files = []
    for entry in paths:
        path = os.fspath(entry)
        if not os.path.isfile(path):
            raise OpsError(
                "MISSING",
                "part file not found: %s" % path,
                hint="pass .obj or .glb paths that exist",
            )
        files.append(path)
    if not files:
        raise OpsError("BAD_ARGS", "scan needs at least one part file", hint="pass paths=['a.obj', ...]")

    collected = []
    warnings = []
    for file_index, path in enumerate(files):
        for part in _read_parts(path):
            if not part["vertices"] or not part["faces"]:
                warnings.append("%s: part %r has no faces and was skipped" % (os.path.basename(path), part["name"]))
                continue
            collected.append((file_index, path, part))
    if not collected:
        raise OpsError(
            "EMPTY_ASSEMBLY",
            "none of the supplied files contained a face",
            hint="check that the files are not empty and actually hold geometry",
        )
    # Part ids are "index:name" selectors, so the index must be a property of the
    # assembly rather than of the caller's argument order: sort by resolved path
    # (then by the part index inside that file) and renumber. The same set of
    # files therefore yields the same ids, the same scan and the same hashes no
    # matter which order they were passed in.
    collected.sort(key=lambda entry: (os.path.abspath(entry[1]), entry[2]["index"]))
    collected = [(position, path, part) for position, (_old, path, part) in enumerate(collected)]
    return collected, warnings


def _summarise_part(file_index, path, part, unit):
    bounds = _bounds(part["vertices"])
    classification = _classify(part["vertices"], part["faces"], bounds)
    mesh_hash = _mesh_hash(part["vertices"], part["faces"])
    bounds_key = [_r6(value) for value in bounds["min"]] + [_r6(value) for value in bounds["max"]]
    duplicate_key = _sha({
        "format": "amx-dup/1",
        "vertices": len(part["vertices"]),
        "bounds": bounds_key,
        "mesh": mesh_hash,
    })
    envelope = _box_from_bounds(bounds["min"], bounds["max"], "envelope")
    return {
        "id": "%d:%s" % (file_index, part["name"]),
        "file": os.path.abspath(path),
        "format": os.path.splitext(path)[1].lower().lstrip("."),
        "name": part["name"],
        "index": part["index"],
        "vertices": len(part["vertices"]),
        "faces": len(part["faces"]),
        "triangles": sum(max(0, len(face) - 2) for face in part["faces"]),
        "materials": list(part["materials"]),
        "libraries": list(part["libraries"]),
        "bounds": {
            "min": bounds["min"],
            "max": bounds["max"],
            "size": [_r6(bounds["max"][i] - bounds["min"][i]) for i in range(3)],
            "center": [_r6((bounds["max"][i] + bounds["min"][i]) / 2.0) for i in range(3)],
        },
        "envelope": {
            "center": envelope["center"],
            "size": envelope["size"],
            "axes": envelope["axes"],
        },
        "classification": classification,
        "hash": mesh_hash,
        "duplicateKey": duplicate_key,
        "unit": unit,
        "_geometry": part,
        "_envelope": envelope,
    }


def _pair_up(summaries, unit):
    pairs = []
    for first in range(len(summaries)):
        for second in range(first + 1, len(summaries)):
            a = summaries[first]
            b = summaries[second]
            sat = _sat(a["_envelope"], b["_envelope"])
            if sat["overlapping"]:
                pairs.append({
                    "a": a["id"],
                    "b": b["id"],
                    "envelope": "overlap",
                    "interfering": True,
                    "depth": _r6(sat["depth"]),
                    "axis": sat["axis"],
                    "faceAligned": sat["faceAligned"],
                    "clearance": 0.0,
                    "unit": unit,
                })
            else:
                distance = _box_distance(a["_envelope"], b["_envelope"])
                pairs.append({
                    "a": a["id"],
                    "b": b["id"],
                    "envelope": "disjoint",
                    "interfering": False,
                    "clearance": _r6(distance),
                    "axis": sat["axis"],
                    "unit": unit,
                })
    pairs.sort(key=lambda item: (item["a"], item["b"]))
    return pairs


def _duplicates(summaries):
    buckets = {}
    for summary in summaries:
        buckets.setdefault(summary["duplicateKey"], []).append(summary["id"])
    groups = []
    for key in sorted(buckets):
        members = sorted(buckets[key])
        if len(members) > 1:
            groups.append({"key": key, "parts": members, "count": len(members)})
    return groups


def _scan(paths, unit, assembly=None):
    collected, warnings = _scan_parts(paths)
    summaries = []
    for file_index, path, part in collected:
        summaries.append(_summarise_part(file_index, path, part, unit))
    summaries.sort(key=lambda item: item["id"])
    pairs = _pair_up(summaries, unit)
    duplicates = _duplicates(summaries)
    for summary in summaries:
        for group in duplicates:
            if summary["id"] in group["parts"]:
                summary["duplicateOf"] = [other for other in group["parts"] if other != summary["id"]]
                break
    clean = []
    for summary in summaries:
        clean.append({key: value for key, value in summary.items() if not key.startswith("_")})
    interfering = [pair for pair in pairs if pair["interfering"]]
    return {
        "assembly": assembly,
        "source": "paths",
        "count": len(clean),
        "parts": clean,
        "pairs": pairs,
        "pairCount": len(pairs),
        "interfering": interfering,
        "interferingCount": len(interfering),
        "duplicates": duplicates,
        "duplicateCount": len(duplicates),
        "warnings": warnings,
        "approximation": APPROX_INTERFERENCE,
        **_unit_block(unit),
    }, summaries


def _resolve_scan(args):
    """Return (scan result, raw summaries) from either a stored assembly or paths."""
    unit = args.get("unit")
    if args.get("paths"):
        return _scan(list(args["paths"]), unit, args.get("assembly"))
    name = args.get("assembly")
    if not name:
        raise OpsError(
            "BAD_ARGS",
            "pass paths=[...] or assembly='<name>'",
            hint="assembly names a scan stored by assembly_manifest",
        )
    stored = _store_load(name)
    manifest = stored.get("manifest")
    if not manifest:
        raise OpsError(
            "NOT_SCANNED",
            "no manifest is stored for assembly %r" % name,
            hint="run assembly_manifest with assembly=%r first" % name,
        )
    paths = [part["provenance"]["file"] for part in manifest.get("parts") or []]
    if not paths:
        raise OpsError("NOT_SCANNED", "the stored manifest for %r lists no parts" % name)
    return _scan(paths, unit if unit is not None else manifest.get("unit"), name)


def _merged_geometry(parts, merged_name):
    vertices = []
    faces = []
    materials = []
    for part in parts:
        offset = len(vertices)
        vertices.extend([list(vertex) for vertex in part["vertices"]])
        for face in part["faces"]:
            faces.append([index + offset for index in face])
        for material in part.get("materials") or []:
            if material not in materials:
                materials.append(material)
    return {
        "name": merged_name,
        "vertices": vertices,
        "faces": faces,
        "materials": materials,
        "libraries": [],
        "index": 0,
    }


def _raw_geometry(summary):
    """Re-read one part's geometry from disk, by provenance."""
    path = summary["file"]
    name = summary["name"]
    if not os.path.isfile(path):
        raise OpsError(
            "PART_MISSING",
            "source file for part %s is gone: %s" % (summary["id"], path),
            hint="re-run assembly_scan after restoring the file",
        )
    found = [part for part in _read_parts(path) if part["name"] == name]
    if not found:
        raise OpsError(
            "PART_MISSING",
            "part %r is no longer in %s" % (name, path),
            hint="the file changed since the scan; re-run assembly_scan",
        )
    return found[0]


# --------------------------------------------------------------------------- #
# repair
# --------------------------------------------------------------------------- #


def _drop_zero_area(vertices, faces):
    kept = []
    dropped = []
    for index, face in enumerate(faces):
        if len(set(face)) < 3 or _polygon_area(vertices, face) <= _AREA_EPS:
            dropped.append(index)
        else:
            kept.append(face)
    return kept, len(dropped)


def _weld(vertices, faces, tolerance):
    if tolerance <= 0.0:
        raise OpsError("BAD_ARGS", "tolerance must be positive")
    cell = float(tolerance)
    buckets = {}
    keep = []
    remap = [0] * len(vertices)
    for index, vertex in enumerate(vertices):
        key = (int(math.floor(vertex[0] / cell)), int(math.floor(vertex[1] / cell)), int(math.floor(vertex[2] / cell)))
        target = None
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for dz in (-1, 0, 1):
                    for candidate in buckets.get((key[0] + dx, key[1] + dy, key[2] + dz), ()):  # noqa: E501
                        if _norm(_sub(vertices[candidate], vertex)) <= tolerance:
                            target = candidate
                            break
                    if target is not None:
                        break
                if target is not None:
                    break
            if target is not None:
                break
        if target is None:
            remap[index] = len(keep)
            keep.append(list(vertex))
            buckets.setdefault(key, []).append(index)
        else:
            remap[index] = remap[target]
    merged = len(vertices) - len(keep)
    new_faces = []
    for face in faces:
        new_faces.append([remap[index] for index in face])
    return keep, new_faces, merged


def _remove_loose(vertices, faces):
    used = set()
    for face in faces:
        used.update(face)
    if len(used) == len(vertices):
        return vertices, faces, 0
    order = sorted(used)
    remap = {old: new for new, old in enumerate(order)}
    return [list(vertices[index]) for index in order], [[remap[index] for index in face] for face in faces], len(vertices) - len(order)


def _recalculate_normals(faces):
    """Propagate a consistent winding over a closed mesh. Face order is preserved."""
    incident = {}
    for face_index, face in enumerate(faces):
        count = len(face)
        for step in range(count):
            a = int(face[step])
            b = int(face[(step + 1) % count])
            key = (a, b) if a < b else (b, a)
            incident.setdefault(key, []).append((face_index, b > a))
    for entries in incident.values():
        if len(entries) != 2:
            return list(faces), 0, False
    adjacency = {}
    for entries in incident.values():
        (face_a, direction_a), (face_b, direction_b) = entries
        # Two faces that traverse their shared edge in opposite directions are
        # already consistent, so they take the same flip state; two that traverse
        # it the same way need opposite flip states.
        same_direction = direction_a == direction_b
        adjacency.setdefault(face_a, []).append((face_b, same_direction))
        adjacency.setdefault(face_b, []).append((face_a, same_direction))
    flips = {}
    for seed in range(len(faces)):
        if seed in flips:
            continue
        flips[seed] = False
        queue = [seed]
        while queue:
            current = queue.pop(0)
            for neighbour, same_direction in adjacency.get(current, ()):
                wanted = (not flips[current]) if same_direction else flips[current]
                if neighbour not in flips:
                    flips[neighbour] = wanted
                    queue.append(neighbour)
                elif flips[neighbour] != wanted:
                    return list(faces), 0, False
    flipped = 0
    out = []
    for face_index, face in enumerate(faces):
        if flips.get(face_index):
            out.append(list(reversed(face)))
            flipped += 1
        else:
            out.append(list(face))
    return out, flipped, True


def _repair_mesh(part, tolerance, requested):
    vertices = [list(vertex) for vertex in part["vertices"]]
    faces = [list(face) for face in part["faces"]]
    applied = []
    manual = []

    before_faces = len(faces)
    before_vertices = len(vertices)
    before_hash = _mesh_hash(vertices, faces)

    if "drop_zero_area_faces" in requested:
        faces, dropped = _drop_zero_area(vertices, faces)
        applied.append({"fix": "drop_zero_area_faces", "ran": True, "changed": dropped, "facesRemoved": dropped, "facesBefore": before_faces, "facesAfter": len(faces)})
    if "weld_doubles" in requested:
        vertices, faces, merged = _weld(vertices, faces, tolerance)
        faces, dropped = _drop_zero_area(vertices, faces)
        applied.append({"fix": "weld_doubles", "ran": True, "changed": merged, "verticesMerged": merged, "tolerance": _r6(tolerance), "degenerateFacesRemoved": dropped})
    if "remove_loose_vertices" in requested:
        vertices, faces, removed = _remove_loose(vertices, faces)
        applied.append({"fix": "remove_loose_vertices", "ran": True, "changed": removed, "verticesRemoved": removed})
    if "recalculate_normals" in requested:
        new_faces, flipped, closed = _recalculate_normals(faces)
        if not closed:
            manual.append({
                "issue": "recalculate_normals",
                "reason": "the mesh is not closed (some edge is not shared by exactly two faces)",
                "action": "not applied; orient the open shell by hand or close it first",
            })
            applied.append({"fix": "recalculate_normals", "ran": False, "changed": 0, "skipped": "mesh is not closed"})
        else:
            volume = _signed_volume(vertices, new_faces)
            if volume < -_VOL_EPS:
                new_faces = [list(reversed(face)) for face in new_faces]
                flipped = len(new_faces)
            faces = new_faces
            applied.append({"fix": "recalculate_normals", "ran": True, "changed": flipped, "facesFlipped": flipped, "signedVolume": _r6(volume), "normalsWritten": False})

    after_hash = _mesh_hash(vertices, faces)
    changed = after_hash != before_hash
    return {
        "vertices": vertices,
        "faces": faces,
        "hash": after_hash,
        "applied": applied,
        "needsManual": manual,
        "changed": changed,
        "before": {"vertices": before_vertices, "faces": before_faces, "hash": before_hash},
        "after": {"vertices": len(vertices), "faces": len(faces), "hash": after_hash},
    }


# --------------------------------------------------------------------------- #
# ops
# --------------------------------------------------------------------------- #


@registry.register(
    "assembly",
    "scan",
    kind="read",
    args=["paths", "assembly", "unit", "tolerance", "scene"],
    help="Read OBJ/GLB files (or the live bpy scene) and report per-part bounds, counts, materials, envelope interference and duplicate meshes.",
)
def assembly_scan(args):
    unit = args.get("unit")
    if args.get("scene"):
        parts = _scan_bpy_scene()
        if not parts:
            raise OpsError("EMPTY_ASSEMBLY", "the live scene has no mesh objects")
        summaries = []
        for index, part in enumerate(parts):
            summaries.append(_summarise_part(0, "<bpy:%s>" % part["name"], part, unit))
            summaries[-1]["id"] = "bpy:%s" % part["name"]
        summaries.sort(key=lambda item: item["id"])
        pairs = _pair_up(summaries, unit)
        duplicates = _duplicates(summaries)
        clean = [{key: value for key, value in summary.items() if not key.startswith("_")} for summary in summaries]
        return {
            "assembly": args.get("assembly"),
            "source": "bpy",
            "count": len(clean),
            "parts": clean,
            "pairs": pairs,
            "pairCount": len(pairs),
            "interfering": [pair for pair in pairs if pair["interfering"]],
            "interferingCount": len([pair for pair in pairs if pair["interfering"]]),
            "duplicates": duplicates,
            "duplicateCount": len(duplicates),
            "warnings": [],
            "approximation": APPROX_INTERFERENCE,
            **_unit_block(unit),
        }
    result, _summaries = _scan(list(args.get("paths") or []), unit, args.get("assembly"))
    return result


@registry.register(
    "assembly",
    "manifest",
    kind="write",
    args=["paths", "assembly", "out", "unit", "stamp"],
    help="Write a deterministic machine-readable manifest (parts, bounds, hashes, classification, provenance) to out and store it under the assembly name.",
)
def assembly_manifest(args):
    name = args.get("assembly")
    if not name:
        raise OpsError("BAD_ARGS", "an assembly name is required", hint="pass assembly='<name>'")
    unit = args.get("unit")
    scan, _summaries = _resolve_scan({"paths": args.get("paths"), "assembly": name if not args.get("paths") else None, "unit": unit})
    parts = []
    for part in scan["parts"]:
        parts.append({
            "id": part["id"],
            "name": part["name"],
            "bounds": part["bounds"],
            "envelope": part["envelope"],
            "vertices": part["vertices"],
            "faces": part["faces"],
            "triangles": part["triangles"],
            "materials": part["materials"],
            "hash": part["hash"],
            "duplicateKey": part["duplicateKey"],
            "classification": part["classification"],
            "duplicateOf": part.get("duplicateOf", []),
            "provenance": {
                "file": part["file"],
                "format": part["format"],
                "name": part["name"],
                "index": part["index"],
            },
        })
    parts.sort(key=lambda item: item["id"])
    manifest = {
        "format": "amx-assembly-manifest/1",
        "assembly": name,
        "unit": unit,
        "partCount": len(parts),
        "parts": parts,
        "duplicates": scan["duplicates"],
        "interfering": [
            {"a": pair["a"], "b": pair["b"], "depth": pair.get("depth", 0.0), "axis": pair.get("axis")}
            for pair in scan["interfering"]
        ],
        "approximation": APPROX_INTERFERENCE,
    }
    if args.get("stamp"):
        manifest["generatedAt"] = stamp()
    text = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    out = args.get("out")
    path = _write_text(out, text) if out else None

    stored = _store_load(name)
    stored.update({
        "assembly": name,
        "unit": unit,
        "manifest": manifest,
        "manifestPath": path,
        "manifestHash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "writtenAt": stamp(),
    })
    stored.setdefault("merges", [])
    _store_save(name, stored)
    return {
        "assembly": name,
        "out": path,
        "parts": len(parts),
        "manifestHash": stored["manifestHash"],
        "bytes": len(text.encode("utf-8")),
        "duplicateCount": len(scan["duplicates"]),
        "interferingCount": scan["interferingCount"],
        "unit": unit,
    }


@registry.register(
    "assembly",
    "merge",
    kind="write",
    args=["assembly", "paths", "group", "out", "separations", "unit", "tolerance", "name"],
    help="Merge a declared group of parts into one OBJ and record a ledger entry (source parts, their hashes, the resulting hash); refuses missing parts and declared separations.",
)
def assembly_merge(args):
    scan, summaries = _resolve_scan(args)
    by_id = {summary["id"]: summary for summary in summaries}
    group = args.get("group")
    if not isinstance(group, (list, tuple)) or len(group) < 2:
        raise OpsError(
            "BAD_ARGS",
            "'group' must list at least two part ids",
            hint="available: %s" % ", ".join(sorted(by_id)),
        )
    group = [str(item) for item in group]
    missing = [item for item in group if item not in by_id]
    if missing:
        raise OpsError(
            "PART_MISSING",
            "part(s) not in this assembly: %s" % ", ".join(missing),
            hint="available: %s" % ", ".join(sorted(by_id)),
            missing=missing,
        )
    if len(set(group)) != len(group):
        raise OpsError("BAD_ARGS", "'group' lists the same part twice")

    separations = args.get("separations") or []
    if not isinstance(separations, (list, tuple)):
        raise OpsError("BAD_ARGS", "'separations' must be a list of [a, b] pairs")
    for entry in separations:
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            raise OpsError("BAD_ARGS", "every separation must be an [a, b] pair")
        first, second = str(entry[0]), str(entry[1])
        if first in group and second in group:
            raise OpsError(
                "GROUP_SPANS_SEPARATION",
                "parts %s and %s are declared apart and may not be merged" % (first, second),
                hint="remove one of them from 'group', or drop that separation if it is outdated",
            )

    geometries = [_raw_geometry(by_id[item]) for item in group]
    merged_name = str(args.get("name") or ("merged-" + "-".join(item.split(":", 1)[-1] for item in group)))
    merged = _merged_geometry(geometries, merged_name)
    out = args.get("out")
    if out:
        _write_obj(out, [merged], merged_name)
    result_hash = _mesh_hash(merged["vertices"], merged["faces"])
    entry = {
        "ledger": "merge",
        "group": list(group),
        "sources": [
            {"part": item, "hash": by_id[item]["hash"], "vertices": by_id[item]["vertices"], "faces": by_id[item]["faces"]}
            for item in group
        ],
        "resultHash": result_hash,
        "result": {"name": merged_name, "vertices": len(merged["vertices"]), "faces": len(merged["faces"])},
        "out": os.path.abspath(out) if out else None,
        "unit": args.get("unit"),
        "at": stamp(),
    }
    name = args.get("assembly")
    ledger_count = 0
    if name:
        stored = _store_load(name)
        merges = stored.setdefault("merges", [])
        merges.append(entry)
        ledger_count = len(merges)
        _store_save(name, stored)
    return {
        "merged": True,
        "out": os.path.abspath(out) if out else None,
        "entry": entry,
        "ledgerCount": ledger_count,
        "wrote": bool(out),
    }


@registry.register(
    "assembly",
    "repair",
    kind="write",
    args=["assembly", "paths", "part", "path", "out", "tolerance", "fixes", "unit", "name"],
    help="Apply only safe mesh fixes (drop zero-area faces, weld doubles, remove loose vertices, recalculate normals on a closed mesh) and report exactly what each one changed.",
)
def assembly_repair(args):
    tolerance = _num(args.get("tolerance", DEFAULT_WELD), "tolerance")
    requested = args.get("fixes")
    if requested is None:
        requested = list(FIXES)
    else:
        if not isinstance(requested, (list, tuple)):
            raise OpsError("BAD_ARGS", "'fixes' must be a list of fix names")
        requested = [str(item) for item in requested]
        unknown = [item for item in requested if item not in FIXES]
        if unknown:
            raise OpsError(
                "BAD_ARGS",
                "unknown fix(es): %s" % ", ".join(unknown),
                hint="known fixes: %s" % ", ".join(FIXES),
            )

    if args.get("path"):
        path = os.fspath(args["path"])
        if not os.path.isfile(path):
            raise OpsError("MISSING", "no mesh file at %s" % path)
        candidates = _read_parts(path)
        wanted = args.get("name") or args.get("part")
        if wanted:
            candidates = [part for part in candidates if part["name"] == wanted]
            if not candidates:
                raise OpsError("PART_MISSING", "no part named %r in %s" % (wanted, path))
        part = dict(candidates[0])
        label = os.path.basename(path)
    else:
        scan, summaries = _resolve_scan(args)
        pid = args.get("part")
        by_id = {summary["id"]: summary for summary in summaries}
        if not pid:
            raise OpsError(
                "BAD_ARGS",
                "pass part='<id>' (or path='<file>') to name the mesh to repair",
                hint="available: %s" % ", ".join(sorted(by_id)),
            )
        if str(pid) not in by_id:
            raise OpsError(
                "PART_MISSING",
                "part %r is not in this assembly" % pid,
                hint="available: %s" % ", ".join(sorted(by_id)),
            )
        part = _raw_geometry(by_id[str(pid)])
        label = str(pid)

    report = _repair_mesh(part, tolerance, requested)
    out = args.get("out")
    wrote = False
    if out and report["changed"]:
        _write_obj(out, [{"name": part["name"], "vertices": report["vertices"], "faces": report["faces"], "materials": part.get("materials") or [], "libraries": part.get("libraries") or []}], part["name"])
        wrote = True
    return {
        "part": label,
        "name": part["name"],
        "changed": report["changed"],
        "out": os.path.abspath(out) if (out and wrote) else None,
        "wrote": wrote,
        "applied": report["applied"],
        "needsManual": report["needsManual"],
        "before": report["before"],
        "after": report["after"],
        "tolerance": _r6(tolerance),
        "requested": requested,
        "unit": args.get("unit"),
    }


@registry.register(
    "assembly",
    "export",
    kind="write",
    args=["assembly", "paths", "out", "format", "manifest", "unit", "name"],
    help="Export the whole assembly to .obj or .glb plus a deterministic sidecar manifest.",
)
def assembly_export(args):
    scan, summaries = _resolve_scan(args)
    fmt = str(args.get("format") or "").lower().lstrip(".")
    out = args.get("out")
    if not out:
        raise OpsError("BAD_ARGS", "an output path is required", hint="pass out='<file>.obj' or out='<dir>'")
    out = os.fspath(out)
    if not fmt:
        fmt = os.path.splitext(out)[1].lower().lstrip(".") or "obj"
    if fmt not in SUPPORTED_WRITE:
        raise OpsError(
            "NOT_IMPLEMENTED",
            "cannot write .%s files" % fmt,
            hint="this family writes .obj and .glb only",
        )
    if os.path.isdir(out) or not os.path.splitext(out)[1]:
        os.makedirs(out, exist_ok=True)
        base = args.get("name") or args.get("assembly") or "assembly"
        out = os.path.join(out, "%s.%s" % (_safe(base), fmt))
    elif os.path.splitext(out)[1].lower().lstrip(".") != fmt:
        out = os.path.splitext(out)[0] + "." + fmt

    geometries = [_raw_geometry(summary) for summary in summaries]
    if fmt == "obj":
        _write_obj(out, geometries, "assembly")
    else:
        _write_glb(out, geometries)

    manifest = {
        "format": "amx-assembly-manifest/1",
        "assembly": args.get("assembly") or args.get("name") or os.path.splitext(os.path.basename(out))[0],
        "unit": args.get("unit"),
        "partCount": len(summaries),
        "parts": [
            {
                "id": summary["id"],
                "name": summary["name"],
                "bounds": summary["bounds"],
                "vertices": summary["vertices"],
                "faces": summary["faces"],
                "hash": summary["hash"],
                "classification": summary["classification"],
                "provenance": {"file": summary["file"], "format": summary["format"], "name": summary["name"]},
            }
            for summary in summaries
        ],
        "duplicates": scan["duplicates"],
        "approximation": APPROX_INTERFERENCE,
    }
    sidecar = args.get("manifest") or (out + ".manifest.json")
    text = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    _write_text(sidecar, text)
    size = os.path.getsize(out)
    return {
        "out": os.path.abspath(out),
        "format": fmt,
        "bytes": size,
        "parts": len(summaries),
        "manifest": os.path.abspath(sidecar),
        "manifestBytes": len(text.encode("utf-8")),
        "unit": args.get("unit"),
    }


@registry.register(
    "assembly",
    "gate",
    kind="read",
    args=["assembly", "paths", "unit", "requiredMerges"],
    help="Refuse delivery while an assembly has unresolved findings (missing manifest, duplicates, interference, unmerged required merges) and pass with per-check evidence.",
)
def assembly_gate(args):
    unit = args.get("unit")
    name = args.get("assembly")
    findings = []
    checks = []

    stored = _store_load(name) if name else {}
    manifest = stored.get("manifest") if name else None

    if name:
        if not manifest:
            findings.append({
                "code": "MISSING_MANIFEST",
                "severity": "blocker",
                "message": "assembly %r has no stored manifest" % name,
                "fix": "run assembly_manifest with assembly=%r" % name,
            })
            checks.append({"id": "manifest", "ok": False, "evidence": "no manifest stored under %r" % name})
        else:
            checks.append({
                "id": "manifest",
                "ok": True,
                "evidence": "manifest hash %s, %d part(s)" % (stored.get("manifestHash", "?")[:12], len(manifest.get("parts") or [])),
            })
    else:
        findings.append({
            "code": "MISSING_MANIFEST",
            "severity": "blocker",
            "message": "no assembly name was given, so there is no manifest to gate against",
            "fix": "pass assembly='<name>' after running assembly_manifest",
        })
        checks.append({"id": "manifest", "ok": False, "evidence": "no assembly name given"})

    if args.get("paths"):
        scan, summaries = _scan(list(args["paths"]), unit, name)
    elif manifest:
        scan, summaries = _scan(
            [part["provenance"]["file"] for part in manifest.get("parts") or []],
            unit if unit is not None else manifest.get("unit"),
            name,
        )
    else:
        scan, summaries = {"parts": [], "pairs": [], "interfering": [], "duplicates": [], "interferingCount": 0, "duplicateCount": 0}, []

    if not scan["parts"] and not args.get("paths"):
        return {
            "assembly": name,
            "verdict": "fail",
            "deliveryAllowed": False,
            "checks": checks,
            "findings": findings,
            "unit": unit,
            "approximation": APPROX_INTERFERENCE,
            "evidence": "no geometry could be read; the gate cannot pass without a scan",
        }

    if scan["duplicates"]:
        for group in scan["duplicates"]:
            findings.append({
                "code": "DUPLICATE_PARTS",
                "severity": "blocker",
                "message": "parts %s are byte-identical meshes" % ", ".join(group["parts"]),
                "fix": "drop the copies, or merge them into one part and record the merge",
                "parts": group["parts"],
            })
        checks.append({"id": "duplicates", "ok": False, "evidence": "%d duplicate group(s)" % len(scan["duplicates"])})
    else:
        checks.append({"id": "duplicates", "ok": True, "evidence": "no two parts share vertices, bounds and hash"})

    if scan["interfering"]:
        for pair in scan["interfering"]:
            findings.append({
                "code": "INTERFERENCE",
                "severity": "blocker",
                "message": "envelopes of %s and %s overlap by %r" % (pair["a"], pair["b"], pair.get("depth")),
                "fix": "move one part, or record the overlap as intentional",
                "pair": [pair["a"], pair["b"]],
            })
        checks.append({"id": "interference", "ok": False, "evidence": "%d overlapping pair(s)" % len(scan["interfering"])})
    else:
        checks.append({"id": "interference", "ok": True, "evidence": "all %d pair(s) have disjoint envelopes" % len(scan["pairs"])})

    required = args.get("requiredMerges") or []
    if not isinstance(required, (list, tuple)):
        raise OpsError("BAD_ARGS", "'requiredMerges' must be a list of groups")
    ledger = [entry for entry in (stored.get("merges") or []) if entry.get("ledger") == "merge"]
    ledger_sets = [set(entry.get("group") or []) for entry in ledger]
    outstanding = []
    for group in required:
        if not isinstance(group, (list, tuple)) or not group:
            raise OpsError("BAD_ARGS", "every required merge must be a non-empty list of part ids")
        wanted = set(str(item) for item in group)
        if not any(wanted <= recorded for recorded in ledger_sets):
            outstanding.append(sorted(wanted))
    if outstanding:
        for group in outstanding:
            findings.append({
                "code": "UNMERGED_SEPARATION",
                "severity": "blocker",
                "message": "parts %s were required to be merged and no ledger entry records it" % ", ".join(group),
                "fix": "run assembly_merge with group=[%s]" % ", ".join(repr(item) for item in group),
                "group": group,
            })
        checks.append({"id": "merges", "ok": False, "evidence": "%d required merge(s) outstanding" % len(outstanding)})
    else:
        checks.append({
            "id": "merges",
            "ok": True,
            "evidence": "%d required merge group(s), %d ledger entr(y/ies)" % (len(required), len(ledger)),
        })

    if manifest:
        recorded = {part["id"]: part["hash"] for part in manifest.get("parts") or []}
        current = {part["id"]: part["hash"] for part in scan["parts"]}
        drifted = sorted(set(recorded) ^ set(current))
        changed = sorted(key for key in set(recorded) & set(current) if recorded[key] != current[key])
        if drifted or changed:
            findings.append({
                "code": "STALE_MANIFEST",
                "severity": "blocker",
                "message": "the stored manifest does not describe the current geometry",
                "fix": "re-run assembly_manifest",
                "appeared": sorted(set(current) - set(recorded)),
                "vanished": sorted(set(recorded) - set(current)),
                "changed": changed,
            })
            checks.append({"id": "manifestFresh", "ok": False, "evidence": "%d drifted, %d changed" % (len(drifted), len(changed))})
        else:
            checks.append({"id": "manifestFresh", "ok": True, "evidence": "every part hash matches the manifest"})

    verdict = "pass" if not findings else "fail"
    return {
        "assembly": name,
        "verdict": verdict,
        "deliveryAllowed": verdict == "pass",
        "checks": checks,
        "findings": findings,
        "findingCount": len(findings),
        "parts": scan.get("count", len(scan["parts"])),
        "unit": unit,
        "approximation": APPROX_INTERFERENCE,
    }


# --------------------------------------------------------------------------- #
# selftest
# --------------------------------------------------------------------------- #


class _Case:
    def __init__(self):
        self.cases = []

    def run(self, name, fn):
        try:
            fn()
        except OpsError:
            raise
        except Exception as exc:  # noqa: BLE001 - the selftest reports, it does not crash
            self.cases.append({"name": name, "ok": False, "detail": "%s: %s" % (type(exc).__name__, exc)})
        else:
            self.cases.append({"name": name, "ok": True, "detail": None})


def _box_geometry(low, high):
    x0, y0, z0 = [float(v) for v in low]
    x1, y1, z1 = [float(v) for v in high]
    vertices = [
        [x0, y0, z0], [x1, y0, z0], [x1, y1, z0], [x0, y1, z0],
        [x0, y0, z1], [x1, y0, z1], [x1, y1, z1], [x0, y1, z1],
    ]
    faces = [
        [0, 3, 2, 1], [4, 5, 6, 7],
        [0, 1, 5, 4], [1, 2, 6, 5],
        [2, 3, 7, 6], [3, 0, 4, 7],
    ]
    return vertices, faces


def _write_fixture(directory, name, low, high):
    vertices, faces = _box_geometry(low, high)
    path = os.path.join(directory, name)
    _write_obj(path, [{"name": os.path.splitext(name)[0], "vertices": vertices, "faces": faces, "materials": []}])
    return path


@registry.register(
    "assembly",
    "selftest",
    kind="read",
    args=[],
    help="Fixture-based self check for the assembly family (writes into the OS temp dir and cleans up).",
)
def assembly_selftest(_args):
    import tempfile

    try:
        directory = tempfile.mkdtemp(prefix="amx-assembly-")
    except OSError as exc:
        raise OpsError(
            "NO_SCRATCH",
            "this environment denies temp writes (%s)" % exc,
            hint="the selftest needs a writable temp directory",
        ) from exc

    cases = _Case()
    try:
        plate = _write_fixture(directory, "plate.obj", (0, 0, 0), (2, 2, 2))
        bar = _write_fixture(directory, "bar.obj", (10, 0, 0), (12, 2, 2))
        overlap = _write_fixture(directory, "overlap.obj", (1, 1, 1), (3, 3, 3))
        copy = os.path.join(directory, "plate-copy.obj")
        with open(plate, "r", encoding="utf-8") as handle:
            _write_text(copy, handle.read())

        scan = _scan([plate, bar], None)[0]
        ids = {item["name"]: item["id"] for item in scan["parts"]}
        plate_id, bar_id = ids["plate"], ids["bar"]

        def two_parts():
            if scan["count"] != 2:
                raise AssertionError("expected 2 parts, got %r" % (scan["count"],))

        def correct_bounds():
            part = [item for item in scan["parts"] if item["name"] == "plate"][0]
            if part["bounds"]["min"] != [0.0, 0.0, 0.0]:
                raise AssertionError("plate min is %r" % (part["bounds"]["min"],))
            if part["bounds"]["max"] != [2.0, 2.0, 2.0]:
                raise AssertionError("plate max is %r" % (part["bounds"]["max"],))

        def disjoint_pair():
            if scan["pairs"][0]["envelope"] != "disjoint":
                raise AssertionError("expected a disjoint pair, got %r" % (scan["pairs"][0],))
            if abs(scan["pairs"][0]["clearance"] - 8.0) > 1e-9:
                raise AssertionError("expected a clearance of 8, got %r" % (scan["pairs"][0]["clearance"],))

        def interference():
            clashing = _scan([plate, overlap], None)[0]
            if not clashing["interfering"]:
                raise AssertionError("overlapping envelopes were not flagged")
            if clashing["interfering"][0]["depth"] <= 0.0:
                raise AssertionError("expected a positive overlap depth")

        def duplicates():
            both = _scan([plate, copy], None)[0]
            if both["duplicateCount"] != 1:
                raise AssertionError("expected one duplicate group, got %r" % (both["duplicateCount"],))

        def deterministic():
            first = json.dumps(_scan([plate, bar], None)[0]["parts"], sort_keys=True)
            second = json.dumps(_scan([bar, plate], None)[0]["parts"], sort_keys=True)
            if first != second:
                raise AssertionError("the part list depends on the file order")

        def merge_and_ledger():
            merged = assembly_merge({
                "paths": [plate, bar],
                "group": [plate_id, bar_id],
                "out": os.path.join(directory, "merged.obj"),
            })
            if not os.path.isfile(merged["out"]):
                raise AssertionError("merge did not write a file")
            if len(merged["entry"]["sources"]) != 2:
                raise AssertionError("the ledger entry does not list both sources")
            if len(merged["entry"]["resultHash"]) != 64:
                raise AssertionError("the ledger entry has no result hash")

        def merge_refuses_separation():
            try:
                assembly_merge({
                    "paths": [plate, bar],
                    "group": [plate_id, bar_id],
                    "separations": [[plate_id, bar_id]],
                })
            except OpsError as exc:
                if exc.code == "GROUP_SPANS_SEPARATION":
                    return
                raise
            raise AssertionError("merging across a declared separation was allowed")

        def repair_is_a_noop_on_a_clean_box():
            report = assembly_repair({"path": plate, "out": os.path.join(directory, "repaired.obj")})
            if report["changed"]:
                raise AssertionError("a clean closed box was reported as changed")
            if report["wrote"]:
                raise AssertionError("nothing changed, so nothing should have been written")
            if report["needsManual"]:
                raise AssertionError("a closed box needs no manual work")

        def repair_welds_and_reports():
            vertices, faces = _box_geometry((0, 0, 0), (1, 1, 1))
            vertices.append([5.0, 5.0, 5.0])  # a loose vertex
            vertices.append([0.0, 0.0, 0.0])  # an exact double of vertex 0
            dirty = os.path.join(directory, "dirty.obj")
            _write_text(dirty, "\n".join(
                ["v %s" % " ".join("%.6f" % c for c in vertex) for vertex in vertices]
                + ["f %s" % " ".join(str(i + 1) for i in face) for face in faces]
            ) + "\n")
            report = assembly_repair({"path": dirty})
            fixes = {entry["fix"]: entry for entry in report["applied"]}
            if fixes["weld_doubles"]["verticesMerged"] != 1:
                raise AssertionError("expected one weld, got %r" % (fixes["weld_doubles"],))
            if fixes["remove_loose_vertices"]["verticesRemoved"] != 1:
                raise AssertionError("expected one loose vertex, got %r" % (fixes["remove_loose_vertices"],))
            if not report["changed"]:
                raise AssertionError("the repaired mesh must report a change")

        def gate_blocks_then_passes():
            name = "selftest-gate"
            assembly_manifest({"paths": [plate, copy], "assembly": name})
            blocked = assembly_gate({"assembly": name})
            if blocked["verdict"] != "fail":
                raise AssertionError("a duplicate must block delivery")
            if not any(item["code"] == "DUPLICATE_PARTS" for item in blocked["findings"]):
                raise AssertionError("the duplicate finding is missing: %r" % (blocked["findings"],))
            assembly_manifest({"paths": [plate, bar], "assembly": name})
            allowed = assembly_gate({"assembly": name})
            if allowed["verdict"] != "pass":
                raise AssertionError("a clean assembly must pass: %r" % (allowed["findings"],))

        def glb_round_trip():
            path = os.path.join(directory, "assembly.glb")
            _write_glb(path, [_raw_geometry(item) for item in _scan([plate, bar], None)[1]])
            back = _scan([path], None)[0]
            if back["count"] != 2:
                raise AssertionError("the GLB round trip produced %r parts" % (back["count"],))
            total = sum(part["vertices"] for part in back["parts"])
            if total != 16:
                raise AssertionError("expected 16 vertices back, got %r" % (total,))

        for name, fn in [
            ("two_parts", two_parts),
            ("correct_bounds", correct_bounds),
            ("disjoint_pair", disjoint_pair),
            ("interference", interference),
            ("duplicates", duplicates),
            ("deterministic", deterministic),
            ("merge_and_ledger", merge_and_ledger),
            ("merge_refuses_separation", merge_refuses_separation),
            ("repair_is_a_noop_on_a_clean_box", repair_is_a_noop_on_a_clean_box),
            ("repair_welds_and_reports", repair_welds_and_reports),
            ("gate_blocks_then_passes", gate_blocks_then_passes),
            ("glb_round_trip", glb_round_trip),
        ]:
            cases.run(name, fn)
    finally:
        import shutil

        shutil.rmtree(directory, ignore_errors=True)

    ok = all(case["ok"] for case in cases.cases)
    return {"ok": ok, "cases": cases.cases, "count": len(cases.cases), "assertions": len(cases.cases)}


@registry.register(
    "assembly",
    "help",
    kind="read",
    args=[],
    help="Cheat sheet for the assembly family: ops, arguments, and explicit non-goals.",
)
def assembly_help(_args):
    return {
        "family": "assembly",
        "text": (
            "assembly family: scene hygiene for multi-part models. "
            "assembly_scan reads .obj/.glb (or the live bpy scene) and reports per-part "
            "bounds, vertex/face counts, material slots, envelope interference and duplicate "
            "meshes. assembly_manifest writes a deterministic manifest of parts, bounds, "
            "hashes, classification and provenance. assembly_merge merges a declared group "
            "and keeps a ledger of source hashes and the result hash. assembly_repair applies "
            "only safe fixes and names what changed. assembly_export writes .obj/.glb plus a "
            "sidecar manifest. assembly_gate refuses delivery while a finding is open. "
            "Numbers carry whatever unit the caller declared, or null."
        ),
        "ops": ["scan", "manifest", "merge", "repair", "export", "gate", "selftest", "help"],
        "reads": list(SUPPORTED_READ),
        "writes": list(SUPPORTED_WRITE),
        "fixes": list(FIXES),
        "nonGoals": [
            "no boolean or CSG work: merging concatenates meshes, it does not unite them",
            "no smoothing, remeshing, decimation or retopology",
            "no material authoring: material slot names are carried through, never created",
            "no unit or scale decision: the family never invents millimetres",
            "interference is decided on axis-aligned envelopes, not on face-to-face intersection",
            "no .fbx, .stl, .ply, .usd or Draco-compressed GLB support",
        ],
    }
