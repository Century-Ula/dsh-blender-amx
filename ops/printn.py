"""print_* — 3-D printability estimates from a triangle mesh (bpy-free, pure python).

A printable part is described by triangles, never by a guess. The mesh comes from
`path` (an .obj, a binary .glb, or a .gltf with an embedded base64 buffer), from
`triangles` (a soup: ``[[[x,y,z],[x,y,z],[x,y,z]], ...]``) or from `mesh`
(``{vertices: [...], faces: [...]}``); every source is normalised to one
``(vertices, triangles)`` pair before any number is computed.

Family contract:

    print_walls     minimum wall thickness by sampling inward rays; the sampling
                    (how many faces, which rule) is part of the result
    print_overhang  overhang area and ratio above an angle threshold, measured
                    from the +Z build direction
    print_report    walls + overhang + topology in one document, carrying the
                    thresholds that produced it and the "not a slicer" caveat
    print_selftest  prove the plate / cube / wall / overhang / GLB / topology cases
    print_help      usage and explicit non-goals

Honesty: every number here is an ESTIMATE. There is no slicing, no layer plane, no
extrusion width, no support generation, no material or printer profile. Anything
this module cannot answer is stated as a caveat in the result, or refused with
`NOT_IMPLEMENTED` — never replaced by a fabricated value.
"""

import base64
import json
import math
import os
import struct

from ._util import write_json
from .errors import OpsError
from .registry import register

GLB_MAGIC = 0x46546C67
CHUNK_JSON = 0x4E4F534A
CHUNK_BIN = 0x004E4942

_COMPONENT = {
    5120: ("b", 1),
    5121: ("B", 1),
    5122: ("h", 2),
    5123: ("H", 2),
    5125: ("I", 4),
    5126: ("f", 4),
}
_TYPE_COMPONENTS = {
    "SCALAR": 1,
    "VEC2": 2,
    "VEC3": 3,
    "VEC4": 4,
    "MAT2": 4,
    "MAT3": 9,
    "MAT4": 16,
}

DEFAULT_SAMPLES = 2048
RAY_BUDGET = 1500000
SELF_PAIR_LIMIT = 4000
WELD = 1e-6

NOT_SLICER = (
    "estimated, not a slicer: no layer plane, no extrusion width, no support generation, "
    "no material or printer profile. The numbers describe the triangle mesh, not what a "
    "specific machine will deposit."
)

WALL_APPROXIMATIONS = [
    "wall thickness is the shortest inward ray hit from a sampled triangle centroid, not a "
    "medial-axis / ray-casting field over the whole surface",
    "faces are sampled with a fixed stride, so a thin island smaller than one stride can be missed",
    "the inward direction is the negated face normal; a face whose winding is flipped measures "
    "the outside instead and is reported as a miss",
    "degenerate (zero-area) triangles carry no direction and are skipped",
]

OVERHANG_APPROXIMATIONS = [
    "area is the exact triangle area, but the angle is per triangle: a curved surface is "
    "classified per facet, not per continuous normal",
    "the threshold is inclusive (tilt <= threshold needs support) and is stated in the result",
    "a vertical face (normal exactly horizontal) never counts as an overhang, even at 90 degrees",
]

TOPO_APPROXIMATIONS = [
    "vertices are welded on a %g grid, so two vertices closer than that tolerance can still "
    "land in different cells" % WELD,
    "self-intersection is an AABB face-pair proxy, not an exact triangle-triangle test, and the "
    "pair scan is capped",
    "a face is degenerate when its area is <= 1e-12 of the squared bounding-box diagonal",
]

NON_GOALS = [
    "no slicing, no layer/g-code inspection, no support placement",
    "no printer, material, nozzle or speed profile is read or assumed",
    "no repair: open edges and non-manifold edges are counted, not fixed",
    "no thickness field: only sampled rays from triangle centroids",
]


# --------------------------------------------------------------------------- scalars

def _r(value, digits=6):
    if value is None:
        return None
    out = round(float(value) + 0.0, digits)
    return 0.0 if out == 0.0 else out


def _fmt(value):
    return "%.6g" % float(value)


def _unit(args):
    return str(args.get("unit") or "mm").strip() or "mm"


def _num(args, key, default=None, positive=False):
    raw = args.get(key, default)
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise OpsError("BAD_ARGS", "%s must be a number, got a boolean" % key)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise OpsError("BAD_ARGS", "%s must be a number, got %r" % (key, raw))
    if not math.isfinite(value):
        raise OpsError("BAD_ARGS", "%s must be finite, got %r" % (key, raw))
    if positive and value <= 0:
        raise OpsError("BAD_ARGS", "%s must be > 0, got %r" % (key, value))
    return value


def _integer(args, key, default):
    raw = args.get(key, default)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise OpsError("BAD_ARGS", "%s must be an integer, got %r" % (key, raw))
    value = int(raw)
    if value < 1:
        raise OpsError("BAD_ARGS", "%s must be >= 1, got %r" % (key, raw))
    return value


# --------------------------------------------------------------------------- mesh input

def _point(raw, what):
    if not isinstance(raw, (list, tuple)) or len(raw) != 3:
        raise OpsError("BAD_MESH", "%s must be [x, y, z], got %r" % (what, raw))
    try:
        out = (float(raw[0]), float(raw[1]), float(raw[2]))
    except (TypeError, ValueError):
        raise OpsError("BAD_MESH", "%s must be three numbers, got %r" % (what, raw))
    for value in out:
        if not math.isfinite(value):
            raise OpsError("BAD_MESH", "%s is not finite: %r" % (what, out))
    return out


def _soup(raw):
    if not isinstance(raw, (list, tuple)) or not raw:
        raise OpsError("BAD_MESH", "triangles must be a non-empty list of [a, b, c] point triples")
    vertices = []
    triangles = []
    for index, item in enumerate(raw):
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            raise OpsError("BAD_MESH", "triangle %d is not three points, got %r" % (index, item))
        base = len(vertices)
        for slot, point in enumerate(item):
            vertices.append(_point(point, "triangles[%d][%d]" % (index, slot)))
        triangles.append((base, base + 1, base + 2))
    return vertices, triangles


def _mesh_dict(raw):
    if not isinstance(raw, dict):
        raise OpsError("BAD_ARGS", "mesh must be {vertices: [...], faces: [...]}, got %r" % (raw,))
    vertices_raw = raw.get("vertices")
    faces_raw = raw.get("faces")
    if not isinstance(vertices_raw, (list, tuple)) or not vertices_raw:
        raise OpsError("BAD_MESH", "mesh.vertices must be a non-empty list of points")
    if not isinstance(faces_raw, (list, tuple)) or not faces_raw:
        raise OpsError("BAD_MESH", "mesh.faces must be a non-empty list of index tuples")
    vertices = [_point(item, "mesh.vertices[%d]" % index) for index, item in enumerate(vertices_raw)]
    triangles = []
    for index, face in enumerate(faces_raw):
        if not isinstance(face, (list, tuple)) or len(face) < 3:
            raise OpsError("BAD_MESH", "mesh.faces[%d] is not a polygon, got %r" % (index, face))
        resolved = []
        for token in face:
            if isinstance(token, bool) or not isinstance(token, int):
                raise OpsError("BAD_MESH", "mesh.faces[%d] has a non-integer index %r" % (index, token))
            if token > 0:
                resolved.append(token - 1)
            elif token < 0:
                resolved.append(len(vertices) + token)
            else:
                raise OpsError("BAD_MESH", "mesh.faces[%d] uses index 0; indices are 1-based" % index)
        for slot in resolved:
            if slot < 0 or slot >= len(vertices):
                raise OpsError("BAD_MESH", "mesh.faces[%d] references vertex %d of %d" % (index, slot + 1, len(vertices)))
        for step in range(1, len(resolved) - 1):
            triangles.append((resolved[0], resolved[step], resolved[step + 1]))
    return vertices, triangles


def _obj_text(text, where=""):
    vertices = []
    triangles = []
    has_normals = False
    for number, line in enumerate(text.splitlines(), 1):
        parts = line.split()
        if not parts or parts[0].startswith("#"):
            continue
        if parts[0] == "vn":
            has_normals = True
            continue
        if parts[0] == "v":
            if len(parts) < 4:
                raise OpsError("BAD_MESH", "line %d%s: a vertex needs three coordinates" % (number, where))
            try:
                vertices.append((float(parts[1]), float(parts[2]), float(parts[3])))
            except ValueError:
                raise OpsError("BAD_MESH", "line %d%s: vertex coordinates do not parse: %r" % (number, where, line.strip()))
            continue
        if parts[0] == "f":
            if len(parts) < 4:
                raise OpsError("BAD_MESH", "line %d%s: a face needs at least three vertices" % (number, where))
            resolved = []
            for token in parts[1:]:
                head = token.split("/")[0]
                if not head:
                    raise OpsError("BAD_MESH", "line %d%s: empty face index in %r" % (number, where, token))
                try:
                    value = int(head)
                except ValueError:
                    raise OpsError("BAD_MESH", "line %d%s: face index %r is not an integer" % (number, where, head))
                if value > 0:
                    resolved.append(value - 1)
                elif value < 0:
                    resolved.append(len(vertices) + value)
                else:
                    raise OpsError("BAD_MESH", "line %d%s: index 0 is not valid in OBJ" % (number, where))
            for slot in resolved:
                if slot < 0 or slot >= len(vertices):
                    raise OpsError(
                        "BAD_MESH",
                        "line %d%s: face references vertex %d of %d" % (number, where, slot + 1, len(vertices)),
                        hint="OBJ face indices are 1-based and must refer to a written vertex",
                    )
            for step in range(1, len(resolved) - 1):
                triangles.append((resolved[0], resolved[step], resolved[step + 1]))
    if not vertices:
        raise OpsError("BAD_MESH", "the OBJ has no vertices%s" % where)
    if not triangles:
        raise OpsError("BAD_MESH", "the OBJ has no faces%s" % where, hint="print_* needs triangles, not a point cloud")
    return vertices, triangles, has_normals


# --------------------------------------------------------------------------- glTF container

def _read_container(blob, where=""):
    """Parse a binary .glb container. Container-level faults raise; content faults do not."""
    if len(blob) < 12:
        raise OpsError(
            "TRUNCATED",
            "file is %d byte(s); a GLB header alone is 12%s" % (len(blob), where),
            hint="the container was cut short — re-export the .glb",
            bytes=len(blob),
        )
    magic, version, length = struct.unpack("<III", blob[:12])
    if magic != GLB_MAGIC:
        raise OpsError(
            "BAD_MAGIC",
            "not a .glb container: magic 0x%08X, expected 0x%08X (\"glTF\")%s" % (magic, GLB_MAGIC, where),
            hint="pass a .glb/.gltf file, or hand the mesh over as triangles/mesh",
            magic="0x%08X" % magic,
        )
    if version != 2:
        raise OpsError(
            "BAD_VERSION",
            "GLB version %d is not 2%s" % (version, where),
            hint="only glTF 2.0 containers are supported",
            version=version,
        )
    if length > len(blob):
        raise OpsError(
            "TRUNCATED",
            "header declares %d bytes but the file holds %d%s" % (length, len(blob), where),
            hint="bytes are missing from the end of the container",
            declared=length,
            actual=len(blob),
        )

    container = {
        "chunks": [],
        "gltf": None,
        "bin": None,
        "declaredLength": length,
        "fileLength": len(blob),
        "version": version,
        "trailing": 0,
    }
    offset = 12
    while offset + 8 <= length:
        chunk_length, chunk_type = struct.unpack("<II", blob[offset:offset + 8])
        start = offset + 8
        end = start + chunk_length
        if end > length:
            raise OpsError(
                "CHUNK_OVERFLOW",
                "chunk %d declares %d bytes but only %d remain%s" % (len(container["chunks"]), chunk_length, length - start, where),
                hint="the container was cut short",
            )
        data = blob[start:end]
        index = len(container["chunks"])
        if index == 0 and chunk_type != CHUNK_JSON:
            raise OpsError(
                "BAD_CHUNK_ORDER",
                "the first chunk is 0x%08X, not JSON%s" % (chunk_type, where),
                hint="a glTF 2.0 GLB must start with a JSON chunk",
            )
        container["chunks"].append(
            {"index": index, "type": "0x%08X" % chunk_type, "length": chunk_length, "aligned": chunk_length % 4 == 0}
        )
        if chunk_type == CHUNK_JSON:
            try:
                container["gltf"] = json.loads(data.decode("utf-8").rstrip("\x00 \t\r\n"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise OpsError(
                    "JSON_PARSE_ERROR",
                    "the JSON chunk does not parse: %s%s" % (exc, where),
                    hint="re-export the .glb; the JSON chunk is corrupt",
                )
        elif chunk_type == CHUNK_BIN and container["bin"] is None:
            container["bin"] = data
        offset = end
    if container["gltf"] is None:
        raise OpsError("NO_JSON_CHUNK", "no JSON chunk found%s" % where, hint="a GLB needs a JSON chunk first")
    if offset < length:
        container["trailing"] = length - offset
    return container


def _buffer_bytes(gltf, bin_blob, buffer_index, where=""):
    buffers = gltf.get("buffers") or []
    if isinstance(buffer_index, bool) or not isinstance(buffer_index, int) or not (0 <= buffer_index < len(buffers)):
        raise OpsError("BUFFER_RANGE", "bufferView refers to buffer %r, the file has %d%s" % (buffer_index, len(buffers), where))
    buffer = buffers[buffer_index]
    uri = buffer.get("uri")
    if uri is None:
        if bin_blob is None:
            raise OpsError("BUFFER_MISSING", "buffer %d has no uri and there is no BIN chunk%s" % (buffer_index, where))
        data = bin_blob
    elif str(uri).startswith("data:"):
        try:
            data = base64.b64decode(str(uri).split(",", 1)[1])
        except Exception:  # noqa: BLE001 - reported as a typed container fault
            raise OpsError("BUFFER_URI", "buffer %d has an undecodable data: URI%s" % (buffer_index, where))
    else:
        raise OpsError(
            "NOT_IMPLEMENTED",
            "buffer %d points at the external file %r%s" % (buffer_index, uri, where),
            hint="embed the buffer as a data: URI or ship a .glb; this module never reads sibling files",
        )
    declared = buffer.get("byteLength")
    if isinstance(declared, int) and len(data) < declared:
        raise OpsError(
            "BUFFER_UNDERFLOW",
            "buffer %d declares %d bytes, %d available%s" % (buffer_index, declared, len(data), where),
        )
    return data


def _accessor_values(gltf, bin_blob, index, where="", components=None):
    accessors = gltf.get("accessors") or []
    if isinstance(index, bool) or not isinstance(index, int) or not (0 <= index < len(accessors)):
        raise OpsError("ACCESSOR_RANGE", "accessor %r does not exist (%d accessors)%s" % (index, len(accessors), where))
    accessor = accessors[index]
    component_type = accessor.get("componentType")
    if component_type not in _COMPONENT:
        raise OpsError("ACCESSOR_TYPE", "accessor %d has componentType %r%s" % (index, component_type, where))
    fmt, size = _COMPONENT[component_type]
    kind = accessor.get("type")
    width = _TYPE_COMPONENTS.get(kind)
    if width is None:
        raise OpsError("ACCESSOR_TYPE", "accessor %d has type %r%s" % (index, kind, where))
    if components is not None and width != components:
        raise OpsError("ACCESSOR_TYPE", "accessor %d is %s, expected %d components%s" % (index, kind, components, where))
    count = accessor.get("count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise OpsError("ACCESSOR_TYPE", "accessor %d has an unusable count %r%s" % (index, count, where))
    if not count:
        return []

    buffer_view_index = accessor.get("bufferView")
    if buffer_view_index is None:
        return [(0.0,) * width] * count
    views = gltf.get("bufferViews") or []
    if isinstance(buffer_view_index, bool) or not isinstance(buffer_view_index, int) or not (0 <= buffer_view_index < len(views)):
        raise OpsError("BUFFERVIEW_RANGE", "accessor %d refers to bufferView %r%s" % (index, buffer_view_index, where))
    view = views[buffer_view_index]
    data = _buffer_bytes(gltf, bin_blob, view.get("buffer"), where)
    view_offset = int(view.get("byteOffset") or 0)
    view_length = int(view.get("byteLength") or 0)
    accessor_offset = int(accessor.get("byteOffset") or 0)
    element = width * size
    stride = int(view.get("byteStride") or 0) or element
    span = accessor_offset + stride * (count - 1) + element
    if span > view_length:
        raise OpsError(
            "ACCESSOR_RANGE",
            "accessor %d needs %d bytes of bufferView %d, which declares %d%s" % (index, span, buffer_view_index, view_length, where),
        )
    start = view_offset + accessor_offset
    if start + stride * (count - 1) + element > len(data):
        raise OpsError(
            "BUFFER_UNDERFLOW",
            "accessor %d reads past the end of its buffer (%d > %d)%s" % (index, start + span, len(data), where),
        )
    out = []
    for step in range(count):
        out.append(struct.unpack_from("<" + fmt * width, data, start + step * stride))
    return out


def _gltf_mesh(container, where=""):
    gltf = container["gltf"]
    if not isinstance(gltf, dict):
        raise OpsError("BAD_GLTF", "the JSON chunk is not an object%s" % where)
    meshes = gltf.get("meshes")
    if not isinstance(meshes, list) or not meshes:
        raise OpsError("MESH_MISSING", "the glTF declares no meshes%s" % where, hint="export one mesh with triangles")
    vertices = []
    triangles = []
    has_normals = False
    for mesh_index, mesh in enumerate(meshes):
        primitives = (mesh or {}).get("primitives")
        if not isinstance(primitives, list) or not primitives:
            continue
        for primitive_index, primitive in enumerate(primitives):
            attributes = (primitive or {}).get("attributes") or {}
            if "POSITION" not in attributes:
                raise OpsError(
                    "MESH_NO_POSITION",
                    "mesh %d primitive %d has no POSITION attribute%s" % (mesh_index, primitive_index, where),
                    hint="positions are what makes a mesh printable",
                )
            if "NORMAL" in attributes:
                has_normals = True
            mode = (primitive or {}).get("mode", 4)
            if mode != 4:
                raise OpsError(
                    "NOT_IMPLEMENTED",
                    "mesh %d primitive %d uses primitive mode %r%s" % (mesh_index, primitive_index, mode, where),
                    hint="only triangle lists (mode 4) are supported; export triangles, not strips/fans/points",
                    mode=mode,
                )
            positions = _accessor_values(gltf, container["bin"], attributes["POSITION"], where, components=3)
            base = len(vertices)
            vertices.extend([(float(p[0]), float(p[1]), float(p[2])) for p in positions])
            count = len(positions)
            if (primitive or {}).get("indices") is not None:
                flat = [int(item[0]) for item in _accessor_values(gltf, container["bin"], primitive["indices"], where, components=1)]
            else:
                flat = list(range(count))
            if len(flat) % 3:
                raise OpsError(
                    "BAD_MESH",
                    "mesh %d primitive %d has %d indices, not a multiple of 3%s" % (mesh_index, primitive_index, len(flat), where),
                )
            for step in range(0, len(flat), 3):
                triple = (flat[step], flat[step + 1], flat[step + 2])
                for value in triple:
                    if value < 0 or value >= count:
                        raise OpsError(
                            "BAD_MESH",
                            "mesh %d primitive %d index %d outside its %d vertices%s" % (mesh_index, primitive_index, value, count, where),
                        )
                triangles.append((base + triple[0], base + triple[1], base + triple[2]))
    if not triangles:
        raise OpsError("BAD_MESH", "the glTF has no triangles%s" % where, hint="print_* needs a triangle list")
    return vertices, triangles, has_normals


def _gltf_json_file(blob, where):
    try:
        gltf = json.loads(blob.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise OpsError("JSON_PARSE_ERROR", "the .gltf JSON does not parse: %s%s" % (exc, where))
    return {"chunks": [], "gltf": gltf, "bin": None, "declaredLength": len(blob), "fileLength": len(blob), "version": None, "trailing": 0}


def _mesh_from_args(args, op):
    """Resolve `path` / `triangles` / `mesh` into (vertices, triangles, source)."""
    triangles = args.get("triangles")
    if triangles is not None:
        vertices, faces = _soup(triangles)
        return vertices, faces, {"kind": "triangles", "vertices": len(vertices), "triangles": len(faces), "normals": None}

    mesh = args.get("mesh")
    if mesh is not None:
        vertices, faces = _mesh_dict(mesh)
        return vertices, faces, {"kind": "mesh", "vertices": len(vertices), "triangles": len(faces), "normals": None}

    raw_path = args.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise OpsError(
            "BAD_ARGS",
            "no mesh: pass path, triangles or mesh",
            hint="%s accepts path (.obj/.glb/.gltf), triangles (a soup) or mesh ({vertices, faces})" % op,
        )
    path = os.path.abspath(raw_path.strip())
    if not os.path.isfile(path):
        raise OpsError("BAD_ARGS", "no file at %s" % path, hint="check the path; nothing was read")
    extension = os.path.splitext(path)[1].lower()
    where = " in %s" % os.path.basename(path)
    with open(path, "rb") as handle:
        blob = handle.read()

    if extension == ".obj":
        try:
            text = blob.decode("utf-8")
        except UnicodeDecodeError:
            raise OpsError("BAD_MESH", "%s is not UTF-8 text%s" % ("file", where))
        vertices, faces, has_normals = _obj_text(text, where)
    elif extension in (".glb", ".gltf"):
        # .glb is always a binary container; a .gltf that happens to carry the GLB
        # magic is accepted too, but a .glb whose magic is wrong must fail as a
        # container fault instead of being misread as JSON text.
        if extension == ".glb" or blob[:4] == GLB_MAGIC:
            container = _read_container(blob, where)
        else:
            container = _gltf_json_file(blob, where)
        vertices, faces, has_normals = _gltf_mesh(container, where)
    else:
        raise OpsError(
            "BAD_ARGS",
            "unsupported mesh extension %r%s" % (extension or "(none)", where),
            hint="use .obj, .glb or .gltf, or pass triangles/mesh",
        )
    return vertices, faces, {
        "kind": extension.lstrip("."),
        "path": path,
        "bytes": len(blob),
        "vertices": len(vertices),
        "triangles": len(faces),
        "normals": has_normals,
    }


# --------------------------------------------------------------------------- geometry

def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _cross(u, v):
    return (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0])


def _dot(u, v):
    return u[0] * v[0] + u[1] * v[1] + u[2] * v[2]


def _bbox(vertices):
    low = [float("inf")] * 3
    high = [float("-inf")] * 3
    for point in vertices:
        for axis in range(3):
            if point[axis] < low[axis]:
                low[axis] = point[axis]
            if point[axis] > high[axis]:
                high[axis] = point[axis]
    if low[0] == float("inf"):
        return [0.0, 0.0, 0.0], [0.0, 0.0, 0.0], 0.0
    diagonal = math.sqrt(sum((high[axis] - low[axis]) ** 2 for axis in range(3)))
    return low, high, diagonal


def _face_rows(vertices, triangles):
    rows = []
    for index, triple in enumerate(triangles):
        a = vertices[triple[0]]
        b = vertices[triple[1]]
        c = vertices[triple[2]]
        cross = _cross(_sub(b, a), _sub(c, a))
        norm = math.sqrt(_dot(cross, cross))
        rows.append(
            {
                "index": index,
                "a": a,
                "b": b,
                "c": c,
                "area": norm / 2.0,
                "normal": None if norm <= 0.0 else (cross[0] / norm, cross[1] / norm, cross[2] / norm),
                "centroid": ((a[0] + b[0] + c[0]) / 3.0, (a[1] + b[1] + c[1]) / 3.0, (a[2] + b[2] + c[2]) / 3.0),
            }
        )
    return rows


def _ray_triangle(origin, direction, a, b, c, epsilon):
    edge1 = _sub(b, a)
    edge2 = _sub(c, a)
    pvec = _cross(direction, edge2)
    det = _dot(edge1, pvec)
    if abs(det) <= epsilon:
        return None
    inv = 1.0 / det
    tvec = _sub(origin, a)
    u = _dot(tvec, pvec) * inv
    if u < -1e-9 or u > 1.0 + 1e-9:
        return None
    qvec = _cross(tvec, edge1)
    v = _dot(direction, qvec) * inv
    if v < -1e-9 or u + v > 1.0 + 1e-9:
        return None
    distance = _dot(edge2, qvec) * inv
    return distance if distance > epsilon else None


def _percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = fraction * (len(ordered) - 1)
    low = int(math.floor(position))
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def _weld(vertices, tolerance):
    table = {}
    canonical = []
    for point in vertices:
        key = (
            int(round(point[0] / tolerance)),
            int(round(point[1] / tolerance)),
            int(round(point[2] / tolerance)),
        )
        canonical.append(table.setdefault(key, len(table)))
    return canonical


def _topology(vertices, triangles, tolerance=WELD):
    canonical = _weld(vertices, tolerance)
    _low, _high, diagonal = _bbox(vertices)
    area_epsilon = 1e-12 * max(diagonal * diagonal, 1e-12)

    edges = {}
    duplicate = {}
    parents = {}

    def find(node):
        root = node
        while parents.get(root, root) != root:
            root = parents.get(root, root)
        while parents.get(node, node) != node:
            parents[node], node = root, parents[node]
        return root

    def union(left, right):
        left_root = find(left)
        right_root = find(right)
        if left_root != right_root:
            parents[right_root] = left_root

    degenerate = 0
    for triple in triangles:
        welded = [canonical[triple[0]], canonical[triple[1]], canonical[triple[2]]]
        if len(set(welded)) < 3:
            degenerate += 1
            continue
        a = vertices[triple[0]]
        b = vertices[triple[1]]
        c = vertices[triple[2]]
        cross = _cross(_sub(b, a), _sub(c, a))
        if math.sqrt(_dot(cross, cross)) / 2.0 <= area_epsilon:
            degenerate += 1
            continue
        key = tuple(sorted(welded))
        duplicate[key] = duplicate.get(key, 0) + 1
        for slot in range(3):
            edge = tuple(sorted((welded[slot], welded[(slot + 1) % 3])))
            edges[edge] = edges.get(edge, 0) + 1
        for node in welded:
            parents.setdefault(node, node)
        union(welded[0], welded[1])
        union(welded[1], welded[2])

    boundary = [edge for edge, count in edges.items() if count == 1]
    non_manifold = [edge for edge, count in edges.items() if count > 2]
    duplicate_faces = sum(count - 1 for count in duplicate.values() if count > 1)
    components = len({find(node) for node in parents})

    return {
        "vertices": len(vertices),
        "weldedVertices": len(set(canonical)),
        "triangles": len(triangles),
        "boundaryEdges": len(boundary),
        "nonManifoldEdges": len(non_manifold),
        "degenerateFaces": degenerate,
        "duplicateFaces": duplicate_faces,
        "components": components,
        "closed": not boundary and not non_manifold,
        "areaEpsilon": area_epsilon,
        "weldTolerance": tolerance,
    }


def _wall_thickness(rows, diagonal, threshold, samples):
    total = len(rows)
    if not total:
        raise OpsError("BAD_MESH", "no triangles to sample", hint="pass a mesh with faces")
    allowed = max(8, RAY_BUDGET // max(1, total))
    wanted = min(samples, total)
    effective = min(wanted, allowed)
    stride = max(1, total // max(1, effective))
    picked = list(range(0, total, stride))[:effective]
    epsilon = max(1e-9, 1e-9 * max(diagonal, 1e-12))

    distances = []
    escaped = 0
    skipped = 0
    tests = 0
    for index in picked:
        row = rows[index]
        normal = row["normal"]
        if normal is None:
            skipped += 1
            continue
        origin = row["centroid"]
        direction = (-normal[0], -normal[1], -normal[2])
        best = None
        for other_index, other in enumerate(rows):
            if other_index == index:
                continue
            tests += 1
            distance = _ray_triangle(origin, direction, other["a"], other["b"], other["c"], epsilon)
            if distance is not None and (best is None or distance < best):
                best = distance
        if best is None:
            escaped += 1
        else:
            distances.append(best)

    minimum = min(distances) if distances else None
    return {
        "minThickness": _r(minimum),
        "threshold": _r(threshold),
        "underThreshold": bool(minimum is not None and minimum < threshold - 1e-9),
        "raysCast": len(picked) - skipped,
        "raysEscaped": escaped,
        "raysSkipped": skipped,
        "hits": len(distances),
        "triangleTests": tests,
        "percentiles": {
            "p05": _r(_percentile(distances, 0.05)),
            "p50": _r(_percentile(distances, 0.50)),
            "p95": _r(_percentile(distances, 0.95)),
        },
        "sampling": (
            "one inward ray from the centroid of %d of %d triangles (stride %d, requested %d, "
            "budget allows %d); brute-force Moller-Trumbore against every triangle"
            % (len(picked), total, stride, samples, allowed)
        ),
        "budgetLimited": effective < wanted,
        "note": None if distances else "no inward ray hit any face: the surface is open along every sampled ray, so thickness is undefined",
    }


def _overhang(rows, threshold_deg):
    if threshold_deg < 0.0 or threshold_deg > 180.0:
        raise OpsError("BAD_ARGS", "overhangAngle must be within 0..180 degrees, got %r" % threshold_deg)
    total = 0.0
    downward = 0.0
    overhang = 0.0
    skipped = 0
    biggest = []
    for row in rows:
        normal = row["normal"]
        if normal is None:
            skipped += 1
            continue
        area = row["area"]
        total += area
        if normal[2] < 0.0:
            downward += area
            tilt = math.degrees(math.acos(max(-1.0, min(1.0, -normal[2]))))
            if tilt <= threshold_deg + 1e-9:
                overhang += area
                biggest.append({"tiltDeg": _r(tilt, 4), "area": _r(area, 6), "normal": [_r(component, 6) for component in normal]})
    biggest.sort(key=lambda item: -item["area"])
    return {
        "thresholdDeg": _r(threshold_deg),
        "totalArea": _r(total),
        "downwardArea": _r(downward),
        "overhangArea": _r(overhang),
        "overhangRatio": _r(overhang / total) if total > 0 else None,
        "overhangRatioOfDownward": _r(overhang / downward) if downward > 0 else None,
        "faces": len(rows),
        "facesSkipped": skipped,
        "largestOverhangs": biggest[:5],
        "angleDefinition": (
            "tilt = angle between the face normal and -Z (the build direction); a face needs "
            "support when its normal points down (n.z < 0) and tilt <= thresholdDeg. The "
            "boundary is inclusive; a vertical face (n.z == 0) never counts."
        ),
    }


def _plane_cross_points(triangle, other_normal, other_point, eps):
    """Points where a triangle's edges cross the other triangle's plane."""
    distances = [_dot(other_normal, _sub(vertex, other_point)) for vertex in triangle]
    points = []
    for index in range(3):
        current = distances[index]
        following = distances[(index + 1) % 3]
        if abs(current) <= eps:
            points.append(triangle[index])
            continue
        if (current < 0.0 < following) or (following < 0.0 < current):
            factor = current / (current - following)
            points.append(
                (
                    triangle[index][0] + (triangle[(index + 1) % 3][0] - triangle[index][0]) * factor,
                    triangle[index][1] + (triangle[(index + 1) % 3][1] - triangle[index][1]) * factor,
                    triangle[index][2] + (triangle[(index + 1) % 3][2] - triangle[index][2]) * factor,
                )
            )
    return points


def _triangles_intersect(first, second, eps):
    """Exact triangle/triangle overlap test (plane rejection + interval on the shared line).

    Coplanar pairs are reported as not proven; two faces that merely touch along an
    edge or a vertex are not a self-intersection either.
    """
    base_second = second[0]
    normal_second = _cross(_sub(second[1], base_second), _sub(second[2], base_second))
    if _dot(normal_second, normal_second) <= eps * eps:
        return False
    distances = [_dot(normal_second, _sub(vertex, base_second)) for vertex in first]
    if all(value > eps for value in distances) or all(value < -eps for value in distances):
        return False

    base_first = first[0]
    normal_first = _cross(_sub(first[1], base_first), _sub(first[2], base_first))
    if _dot(normal_first, normal_first) <= eps * eps:
        return False
    opposite = [_dot(normal_first, _sub(vertex, base_first)) for vertex in second]
    if all(value > eps for value in opposite) or all(value < -eps for value in opposite):
        return False

    direction = _cross(normal_first, normal_second)
    axis = max(range(3), key=lambda index: abs(direction[index]))
    if abs(direction[axis]) <= eps:
        return False  # coplanar: a shared plane is not a proven crossing

    first_points = _plane_cross_points(first, normal_second, base_second, eps)
    second_points = _plane_cross_points(second, normal_first, base_first, eps)
    if len(first_points) < 2 or len(second_points) < 2:
        return False

    def interval(points):
        values = [point[axis] for point in points]
        return min(values), max(values)

    low_first, high_first = interval(first_points)
    low_second, high_second = interval(second_points)
    return not (high_first < low_second - eps or high_second < low_first - eps)


def _self_intersections(rows, triangles, limit=SELF_PAIR_LIMIT, tolerance=WELD):
    boxes = []
    for row in rows:
        points = (row["a"], row["b"], row["c"])
        boxes.append(tuple((min(point[axis] for point in points), max(point[axis] for point in points)) for axis in range(3)))
    tested = 0
    candidates = 0
    proven = 0
    capped = False
    sample = []
    for left in range(len(rows)):
        if capped:
            break
        left_tri = set(triangles[left])
        left_box = boxes[left]
        for right in range(left + 1, len(rows)):
            tested += 1
            if tested > limit:
                capped = True
                break
            if left_tri & set(triangles[right]):
                continue
            right_box = boxes[right]
            overlap = True
            for axis in range(3):
                if left_box[axis][1] < right_box[axis][0] or right_box[axis][1] < left_box[axis][0]:
                    overlap = False
                    break
            if not overlap:
                continue
            candidates += 1
            first = (rows[left]["a"], rows[left]["b"], rows[left]["c"])
            second = (rows[right]["a"], rows[right]["b"], rows[right]["c"])
            if _triangles_intersect(first, second, max(tolerance * 1e-6, 1e-12)):
                proven += 1
                if len(sample) < 8:
                    sample.append({"left": left, "right": right})
    return {
        "pairsTested": tested,
        "candidates": candidates,
        "proven": proven,
        "capped": capped,
        "limit": limit,
        "sample": sample,
        "note": (
            "AABB broad phase plus an exact plane/interval narrow phase: only pairs that survive the "
            "narrow phase are proven self-intersections. Pairs that share a vertex are skipped, and a "
            "coplanar or edge-touching pair is not counted."
        ),
    }


# --------------------------------------------------------------------------- ops

def _finish_walls(walls, unit, source, threshold, watertight):
    walls.update(
        {
            "unit": unit,
            "source": source,
            "watertight": watertight,
            "sampledValue": walls["minThickness"],
            "approximations": list(WALL_APPROXIMATIONS),
            "notSlicer": NOT_SLICER,
        }
    )
    if walls["minThickness"] is None:
        walls["summary"] = "thickness undefined: %d of %d rays escaped" % (walls["raysEscaped"], walls["raysCast"])
    else:
        walls["summary"] = "min wall %s %s over %d sampled rays (threshold %s %s)" % (
            _fmt(walls["minThickness"]),
            unit,
            walls["hits"],
            _fmt(threshold),
            unit,
        )
    return walls


@register(
    "print",
    "walls",
    kind="read",
    args=["path", "triangles", "mesh", "wallThreshold", "samples", "unit", "weld"],
    help="Minimum wall thickness by sampling inward rays from triangle centroids; the sampling is reported.",
)
def print_walls(args):
    vertices, triangles, source = _mesh_from_args(args, "print_walls")
    threshold = _num(args, "wallThreshold", 1.0, positive=True)
    samples = _integer(args, "samples", DEFAULT_SAMPLES)
    unit = _unit(args)
    tolerance = _num(args, "weld", WELD, positive=True)

    rows = _face_rows(vertices, triangles)
    _low, _high, diagonal = _bbox(vertices)
    topology = _topology(vertices, triangles, tolerance)
    walls = _wall_thickness(rows, diagonal, threshold, samples)
    return _finish_walls(walls, unit, source, threshold, topology["closed"])


@register(
    "print",
    "overhang",
    kind="read",
    args=["path", "triangles", "mesh", "overhangAngle", "unit", "weld"],
    help="Overhang area and ratio above an angle threshold, measured from the +Z build direction.",
)
def print_overhang(args):
    vertices, triangles, source = _mesh_from_args(args, "print_overhang")
    threshold = _num(args, "overhangAngle", 45.0)
    unit = _unit(args)
    tolerance = _num(args, "weld", WELD, positive=True)

    rows = _face_rows(vertices, triangles)
    _low, _high, diagonal = _bbox(vertices)
    topology = _topology(vertices, triangles, tolerance)
    overhang = _overhang(rows, threshold)
    overhang.update(
        {
            "unit": unit,
            "areaUnitSquared": unit + "^2",
            "source": source,
            "watertight": topology["closed"],
            "needsSupports": bool(overhang["overhangArea"] and overhang["overhangArea"] > 0.0),
            "approximations": list(OVERHANG_APPROXIMATIONS),
            "notSlicer": NOT_SLICER,
        }
    )
    overhang["summary"] = "overhang %s of %s %s^2 (%.2f%% of the surface) above %s degrees" % (
        _fmt(overhang["overhangArea"]),
        _fmt(overhang["totalArea"]),
        unit,
        100.0 * (overhang["overhangRatio"] or 0.0),
        _fmt(threshold),
    )
    return overhang


@register(
    "print",
    "report",
    kind="write",
    args=["path", "triangles", "mesh", "wallThreshold", "overhangAngle", "samples", "unit", "weld", "out"],
    help="Walls + overhang + topology in one document, carrying the thresholds used and the 'not a slicer' caveat.",
)
def print_report(args):
    vertices, triangles, source = _mesh_from_args(args, "print_report")
    threshold = _num(args, "wallThreshold", 1.0, positive=True)
    angle = _num(args, "overhangAngle", 45.0)
    samples = _integer(args, "samples", DEFAULT_SAMPLES)
    unit = _unit(args)
    tolerance = _num(args, "weld", WELD, positive=True)

    rows = _face_rows(vertices, triangles)
    _low, _high, diagonal = _bbox(vertices)
    topology = _topology(vertices, triangles, tolerance)
    walls = _finish_walls(_wall_thickness(rows, diagonal, threshold, samples), unit, source, threshold, topology["closed"])
    overhang = _overhang(rows, angle)
    intersections = _self_intersections(rows, triangles)

    faults = []
    if not topology["closed"]:
        faults.append("OPEN_SURFACE" if topology["boundaryEdges"] else "NON_MANIFOLD")
    if topology["nonManifoldEdges"]:
        faults.append("NON_MANIFOLD")
    if topology["degenerateFaces"]:
        faults.append("DEGENERATE_FACES")
    if topology["duplicateFaces"]:
        faults.append("DUPLICATE_FACES")
    if intersections["proven"]:
        faults.append("SELF_INTERSECTION")
    seen = []
    for code in faults:
        if code not in seen:
            seen.append(code)

    report = {
        "source": source,
        "thresholds": {
            "wallThreshold": _r(threshold),
            "overhangAngleDeg": _r(angle),
            "unit": unit,
            "weldTolerance": tolerance,
            "overhangBoundary": "inclusive; n.z < 0 required",
        },
        "walls": walls,
        "overhang": overhang,
        "topology": topology,
        "selfIntersection": intersections,
        "verdict": {
            "printable": not seen,
            "faults": seen,
            "needsSupports": bool(overhang["overhangArea"] and overhang["overhangArea"] > 0.0),
            "thinWall": walls["underThreshold"],
            "thicknessKnown": walls["minThickness"] is not None,
        },
        "caveat": NOT_SLICER,
        "approximations": list(WALL_APPROXIMATIONS) + list(OVERHANG_APPROXIMATIONS) + list(TOPO_APPROXIMATIONS),
        "wrote": None,
    }

    raw_out = args.get("out")
    if raw_out is not None:
        if not isinstance(raw_out, str) or not raw_out.strip():
            raise OpsError("BAD_ARGS", "out must be a file path", hint="use out=...md or out=...json")
        path = os.path.abspath(raw_out.strip())
        extension = os.path.splitext(path)[1].lower()
        if extension == ".json":
            write_json(path, report)
        elif extension in (".md", ".markdown"):
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(_report_markdown(report))
        else:
            raise OpsError("BAD_ARGS", "unsupported report extension %r" % (extension or "(none)"), hint="use .md or .json")
        report["wrote"] = path
    return report


def _report_markdown(report):
    walls = report["walls"]
    overhang = report["overhang"]
    topology = report["topology"]
    thresholds = report["thresholds"]
    unit = thresholds["unit"]
    lines = [
        "# Printability report (estimated, not a slicer)",
        "",
        report["caveat"],
        "",
        "## Thresholds used",
        "",
        "| threshold | value |",
        "| --- | --- |",
        "| wall thickness | %s %s |" % (_fmt(thresholds["wallThreshold"]), unit),
        "| overhang angle | %s deg |" % _fmt(thresholds["overhangAngleDeg"]),
        "| weld tolerance | %g |" % thresholds["weldTolerance"],
        "",
        "## Walls",
        "",
        "- minimum wall thickness: **%s** %s (%s)"
        % ("undefined" if walls["minThickness"] is None else _fmt(walls["minThickness"]), unit, walls["summary"]),
        "- under the threshold: %s" % ("yes" if walls["underThreshold"] else "no"),
        "- rays cast: %d, escaped: %d, hits: %d" % (walls["raysCast"], walls["raysEscaped"], walls["hits"]),
        "- sampling: %s" % walls["sampling"],
        "",
        "## Overhang",
        "",
        "- overhang area: %s %s^2 of %s %s^2 (%.2f%%)"
        % (_fmt(overhang["overhangArea"]), unit, _fmt(overhang["totalArea"]), unit, 100.0 * (overhang["overhangRatio"] or 0.0)),
        "- downward area: %s %s^2" % (_fmt(overhang["downwardArea"]), unit),
        "- definition: %s" % overhang["angleDefinition"],
        "",
        "## Topology",
        "",
        "| metric | value |",
        "| --- | --- |",
        "| vertices | %d (%d welded) |" % (topology["vertices"], topology["weldedVertices"]),
        "| triangles | %d |" % topology["triangles"],
        "| open boundary edges | %d |" % topology["boundaryEdges"],
        "| non-manifold edges | %d |" % topology["nonManifoldEdges"],
        "| degenerate faces | %d |" % topology["degenerateFaces"],
        "| duplicate faces | %d |" % topology["duplicateFaces"],
        "| components | %d |" % topology["components"],
        "| closed | %s |" % ("yes" if topology["closed"] else "no"),
        "| self-intersection candidates (AABB proxy) | %d of %d pairs |"
        % (report["selfIntersection"]["candidates"], report["selfIntersection"]["pairsTested"]),
        "",
        "## Verdict",
        "",
        "- printable geometry: %s" % ("yes" if report["verdict"]["printable"] else "no"),
        "- faults: %s" % (", ".join(report["verdict"]["faults"]) or "none"),
        "- needs supports: %s" % ("yes" if report["verdict"]["needsSupports"] else "no"),
        "",
        "## Approximations",
        "",
    ]
    lines.extend("- " + item for item in report["approximations"])
    return "\n".join(lines) + "\n"


@register(
    "print",
    "selftest",
    kind="read",
    args=[],
    help="Prove the plate / cube / wall / overhang / GLB / topology cases on generated fixtures.",
)
def print_selftest(_args):
    import shutil
    import tempfile

    cases = []

    def case(name, ok, detail):
        cases.append({"name": name, "ok": bool(ok), "detail": str(detail)})

    root = tempfile.mkdtemp(prefix="bc-print-")
    try:
        cube = _box_soup((0.0, 0.0, 0.0), (5.0, 5.0, 5.0))
        cube_walls = print_walls({"triangles": cube, "wallThreshold": 1.0})
        case(
            "cube-min-wall-5",
            cube_walls["minThickness"] is not None and abs(cube_walls["minThickness"] - 5.0) < 1e-6,
            "minThickness=%r" % (cube_walls["minThickness"],),
        )

        plate = _box_soup((0.0, 0.0, 0.0), (10.0, 10.0, 0.8))
        plate_walls = print_walls({"triangles": plate, "wallThreshold": 1.0})
        case(
            "plate-thin-0.8",
            plate_walls["underThreshold"] and abs((plate_walls["minThickness"] or 0.0) - 0.8) < 1e-6,
            "minThickness=%r under=%r" % (plate_walls["minThickness"], plate_walls["underThreshold"]),
        )

        wall = _quad_soup((0.0, 0.0, 0.0), (10.0, 0.0, 0.0), (10.0, 0.0, 10.0), (0.0, 0.0, 10.0))
        wall_over = print_overhang({"triangles": wall, "overhangAngle": 45.0})
        case(
            "vertical-wall-no-overhang",
            wall_over["overhangArea"] == 0.0,
            "overhangArea=%r of %r" % (wall_over["overhangArea"], wall_over["totalArea"]),
        )

        tilted = _tilted_soup(30.0)
        at45 = print_overhang({"triangles": tilted, "overhangAngle": 45.0})
        at20 = print_overhang({"triangles": tilted, "overhangAngle": 20.0})
        case(
            "tilted-30-degree-is-overhang-above-20",
            at45["overhangArea"] > 0.0 and abs(at45["overhangRatio"] - 1.0) < 1e-9 and at20["overhangArea"] == 0.0,
            "at45=%r at20=%r" % (at45["overhangArea"], at20["overhangArea"]),
        )

        boundary = print_overhang({"triangles": _tilted_soup(45.0), "overhangAngle": 45.0})
        case(
            "threshold-inclusive-at-45",
            abs((boundary["overhangArea"] or 0.0) - boundary["totalArea"]) < 1e-9,
            "overhangArea=%r total=%r" % (boundary["overhangArea"], boundary["totalArea"]),
        )

        quad_open = print_report({"triangles": wall})
        case(
            "open-quad-boundary-4",
            quad_open["topology"]["boundaryEdges"] == 4 and quad_open["topology"]["closed"] is False,
            "boundaryEdges=%r" % (quad_open["topology"]["boundaryEdges"],),
        )

        broken = _nonmanifold_soup()
        broken_report = print_report({"triangles": broken})
        case(
            "nonmanifold-and-degenerate",
            broken_report["topology"]["nonManifoldEdges"] >= 1 and broken_report["topology"]["degenerateFaces"] >= 1,
            "nonManifold=%r degenerate=%r"
            % (broken_report["topology"]["nonManifoldEdges"], broken_report["topology"]["degenerateFaces"]),
        )

        markdown = os.path.join(root, "report.md")
        written = print_report({"triangles": plate, "out": markdown})
        text = ""
        if os.path.exists(markdown):
            with open(markdown, "r", encoding="utf-8") as handle:
                text = handle.read()
        case(
            "markdown-written",
            written["wrote"] == os.path.abspath(markdown) and "not a slicer" in text and "minimum wall thickness" in text,
            "%d bytes" % len(text),
        )

        glb_path = os.path.join(root, "cube.glb")
        with open(glb_path, "wb") as handle:
            handle.write(_glb_bytes([p for tri in cube for p in tri], list(range(len(cube) * 3))))
        glb_walls = print_walls({"path": glb_path, "wallThreshold": 1.0})
        case(
            "glb-roundtrip-thickness-5",
            glb_walls["minThickness"] is not None and abs(glb_walls["minThickness"] - 5.0) < 1e-4,
            "minThickness=%r" % (glb_walls["minThickness"],),
        )

        rotten = os.path.join(root, "rotten.glb")
        with open(rotten, "wb") as handle:
            handle.write(b"JUNKm" + b"\x00" * 16)
        try:
            print_walls({"path": rotten})
            refused = False
            detail = "no error raised"
        except OpsError as exc:
            refused = exc.code in ("BAD_MAGIC", "TRUNCATED", "BAD_VERSION", "NO_JSON_CHUNK")
            detail = exc.code
        case("bad-glb-refused", refused, detail)
    finally:
        shutil.rmtree(root, ignore_errors=True)

    return {
        "ok": all(item["ok"] for item in cases),
        "cases": cases,
        "assertions": len(cases),
        "approximations": list(WALL_APPROXIMATIONS) + list(OVERHANG_APPROXIMATIONS) + list(TOPO_APPROXIMATIONS),
        "nonGoals": list(NON_GOALS),
    }


@register("print", "help", kind="read", args=[], help="How print_* is meant to be used, and what it refuses to do.")
def print_help(_args):
    lines = [
        "print_* — 3-D printability estimates from a triangle mesh (no bpy, no numpy)",
        "",
        "  print_walls     min wall thickness; accepts path|triangles|mesh, wallThreshold, samples, unit",
        "  print_overhang  overhang area/ratio; accepts path|triangles|mesh, overhangAngle (degrees, default 45)",
        "  print_report    walls + overhang + topology + verdict; optional out=...md|...json (needs the lease)",
        "  print_selftest  prove the plate / cube / wall / overhang / GLB / topology cases locally",
        "  print_help      this text",
        "",
        "Mesh sources: .obj, .glb (glTF 2.0 binary), .gltf with an embedded base64 buffer, a",
        "triangle soup, or {vertices, faces}. The built direction is +Z.",
        "",
        "Every number is an ESTIMATE: " + NOT_SLICER,
        "",
        "Non-goals:",
    ]
    lines.extend("  - " + item for item in NON_GOALS)
    lines.append("")
    lines.append("Refused with NOT_IMPLEMENTED: GLB primitives that are not triangle lists, external buffers.")
    lines.append("")
    return {"text": "\n".join(lines), "operations": ["walls", "overhang", "report", "selftest", "help"], "nonGoals": list(NON_GOALS)}


# --------------------------------------------------------------------------- selftest fixtures

def _box_soup(low, high):
    x0, y0, z0 = low
    x1, y1, z1 = high
    corners = {
        "000": (x0, y0, z0),
        "100": (x1, y0, z0),
        "110": (x1, y1, z0),
        "010": (x0, y1, z0),
        "001": (x0, y0, z1),
        "101": (x1, y0, z1),
        "111": (x1, y1, z1),
        "011": (x0, y1, z1),
    }
    quads = [
        ("001", "101", "111", "011"),
        ("000", "010", "110", "100"),
        ("100", "110", "111", "101"),
        ("000", "001", "011", "010"),
        ("010", "011", "111", "110"),
        ("000", "100", "101", "001"),
    ]
    triangles = []
    for a, b, c, d in quads:
        triangles.append([corners[a], corners[b], corners[c]])
        triangles.append([corners[a], corners[c], corners[d]])
    return triangles


def _quad_soup(p0, p1, p2, p3):
    return [[p0, p1, p2], [p0, p2, p3]]


def _tilted_soup(tilt_deg, size=10.0):
    angle = math.radians(tilt_deg)
    normal = (0.0, -math.sin(angle), -math.cos(angle))
    u = (1.0, 0.0, 0.0)
    v = _cross(normal, u)
    p0 = (0.0, 0.0, 0.0)
    p1 = (p0[0] + size * u[0], p0[1] + size * u[1], p0[2] + size * u[2])
    p3 = (p0[0] + size * v[0], p0[1] + size * v[1], p0[2] + size * v[2])
    p2 = (p1[0] + size * v[0], p1[1] + size * v[1], p1[2] + size * v[2])
    return _quad_soup(p0, p1, p2, p3)


def _nonmanifold_soup():
    v0 = (0.0, 0.0, 0.0)
    v1 = (1.0, 0.0, 0.0)
    v2 = (0.0, 1.0, 0.0)
    v3 = (0.0, -1.0, 0.0)
    v4 = (2.0, 0.0, 0.0)
    return [[v0, v1, v2], [v0, v3, v1], [v0, v1, v2], [v0, v1, v4]]


def _glb_bytes(positions, indices):
    """Minimal glTF 2.0 binary container (one mesh, one triangle-list primitive)."""
    position_blob = b"".join(struct.pack("<3f", *point) for point in positions)
    index_blob = b"".join(struct.pack("<I", int(index)) for index in indices)
    while len(position_blob) % 4:
        position_blob += b"\x00"
    while len(index_blob) % 4:
        index_blob += b"\x00"
    binary = position_blob + index_blob
    gltf = {
        "asset": {"version": "2.0", "generator": "dsh-blender-amx print_selftest"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1, "mode": 4}]}],
        "buffers": [{"byteLength": len(binary)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(position_blob), "target": 34962},
            {"buffer": 0, "byteOffset": len(position_blob), "byteLength": len(index_blob), "target": 34963},
        ],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": len(positions),
                "type": "VEC3",
                "min": [min(point[axis] for point in positions) for axis in range(3)],
                "max": [max(point[axis] for point in positions) for axis in range(3)],
            },
            {"bufferView": 1, "componentType": 5125, "count": len(indices), "type": "SCALAR"},
        ],
    }
    json_blob = json.dumps(gltf, separators=(",", ":")).encode("utf-8")
    while len(json_blob) % 4:
        json_blob += b" "
    total = 12 + 8 + len(json_blob) + 8 + len(binary)
    header = struct.pack("<III", GLB_MAGIC, 2, total)
    return (
        header
        + struct.pack("<II", len(json_blob), CHUNK_JSON)
        + json_blob
        + struct.pack("<II", len(binary), CHUNK_BIN)
        + binary
    )
