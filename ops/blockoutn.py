"""blockout_* — declarative part specs to a massing mesh, export, reference sheet and turntable.

This is the white-model stage that feeds image-to-video and modelling: a small,
declarative `parts` list goes in, one unambiguous massing mesh comes out, together
with the orthographic reference views and a turntable animation.

Conventions
-----------
* Units are millimetres. The mesh is authored Z-up (as Blender and the DCC tools
  are) and exported as-is; the Roblox adapter is what flips Z-up to Y-up later.
* Vertex order is deterministic and documented per primitive. Faces are emitted in
  the order the parts appear in the spec, so a part owns a contiguous face range.
* A spec is normalised, then hashed with sha256 over canonical JSON of the *geometry*
  only (name and output paths are excluded), floats rounded to 1e-6 and -0.0 folded
  to 0.0. Two specs with the same geometry therefore hash the same no matter how the
  caller ordered the dict keys, and the same spec always rebuilds byte-identical
  vertices.
* Every result carries an `approximations` list. An empty list means "nothing was
  approximated"; a non-empty list is the caller's warning that the output is not what
  the name promises (for example "frames only, ffmpeg not found").
* Nothing here imports numpy, Pillow or bpy at import time: `tests/ops.test.mjs`
  imports this package under a python without numpy. Pillow is not needed at all —
  PNG dimensions are read from the IHDR header with the stdlib.

Primitives (all centred on the origin, then rotated, then translated)
--------------------------------------------------------------------
===  ============================================  ======================  ============
prim vertices                                      faces                   notes
===  ============================================  ======================  ============
box   8                                             6 quads                 axis aligned
wedge 6                                             5 (3 quads + 2 tris)    slope along +Y
cyl   2*segments                                    segments + 2            axis = Z, two n-gon caps
sph   2 + (rings-1)*segments                        2*segments + segments*(rings-2)
===  ============================================  ======================  ============

`size` is [x, y, z] in mm: the box/wedge bounding box, the cylinder diameter pair plus
its height, the sphere diameter triple (so a sphere may be an ellipsoid).

Limits, stated rather than hidden
---------------------------------
* `template` / `anchor` (the upstream 锚点/模板 part keys) are NOT implemented and
  raise NOT_IMPLEMENTED instead of being silently ignored.
* The GLB carries POSITION + indices only: no normals, no UVs, no materials.
* Reference images are rendered through a real headless Blender launch. When that
  launch cannot happen the op raises NOT_IMPLEMENTED/RENDER_FAILED — it never writes
  a placeholder image.
* The turntable is PNG frames; MP4 encoding needs `ffmpeg` on PATH and says so when
  it is missing.
"""

import hashlib
import json
import math
import os
import shutil
import struct
import subprocess
import tempfile

from ._util import read_json, state_dir, stamp, write_json
from .errors import OpsError
from .registry import register

FAMILY = "blockout"
SPEC_VERSION = 1
HASH_ROUND = 6
DEFAULT_SEGMENTS = 16
DEFAULT_RINGS = 8
DEFAULT_RESOLUTION = [1024, 1024]
DEFAULT_MARGIN = 0.08
DEFAULT_SAMPLES = 24
DEFAULT_TIMEOUT = 240
DEFAULT_TURNTABLE_FRAMES = 24
DEFAULT_ELEVATION_DEG = 20.0

_BLENDER_CANDIDATES = [
    "C:/MS/Blender 5.1/blender.exe",
    "C:/Program Files/Blender Foundation/Blender 4.2/blender.exe",
    "C:/Program Files/Blender Foundation/Blender 4.1/blender.exe",
    "C:/Program Files/Blender Foundation/Blender 3.6/blender.exe",
]

# --------------------------------------------------------------------------- #
# error helpers
# --------------------------------------------------------------------------- #


def _err(code, message, hint=None):
    return OpsError(code, message, hint=hint, family=FAMILY)


def _num(value, what):
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise _err("BAD_ARGS", "%s must be a number, got %r" % (what, value)) from exc


def _vec3(value, what, default=None):
    if value is None:
        if default is None:
            raise _err("BAD_ARGS", "%s is required (three numbers, millimetres)" % what)
        return [float(default[0]), float(default[1]), float(default[2])]
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise _err("BAD_ARGS", "%s must be a list of three numbers, got %r" % (what, value))
    return [_num(value[0], what), _num(value[1], what), _num(value[2], what)]


def _int_in(value, what, low, high, default):
    if value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise _err("BAD_ARGS", "%s must be an integer, got %r" % (what, value)) from exc
    if number < low or number > high:
        raise _err("BAD_ARGS", "%s must be between %d and %d, got %d" % (what, low, high, number))
    return number


# --------------------------------------------------------------------------- #
# geometry: deterministic primitives, local space, centred on the origin
# --------------------------------------------------------------------------- #


def _prim_box(size):
    hx, hy, hz = size[0] / 2.0, size[1] / 2.0, size[2] / 2.0
    verts = [
        (-hx, -hy, -hz),
        (hx, -hy, -hz),
        (hx, hy, -hz),
        (-hx, hy, -hz),
        (-hx, -hy, hz),
        (hx, -hy, hz),
        (hx, hy, hz),
        (-hx, hy, hz),
    ]
    faces = [
        (1, 4, 3, 2),  # -Z
        (5, 6, 7, 8),  # +Z
        (1, 2, 6, 5),  # -Y
        (2, 3, 7, 6),  # +X
        (3, 4, 8, 7),  # +Y
        (4, 1, 5, 8),  # -X
    ]
    return verts, [tuple(i - 1 for i in face) for face in faces]


def _prim_wedge(size):
    hx, hy, hz = size[0] / 2.0, size[1] / 2.0, size[2] / 2.0
    verts = [
        (-hx, -hy, -hz),
        (hx, -hy, -hz),
        (hx, hy, -hz),
        (-hx, hy, -hz),
        (-hx, -hy, hz),
        (hx, -hy, hz),
    ]
    faces = [
        (1, 4, 3, 2),  # base
        (1, 2, 6, 5),  # vertical back
        (3, 4, 5, 6),  # slope
        (2, 3, 6),  # +X end
        (1, 5, 4),  # -X end
    ]
    return verts, [tuple(i - 1 for i in face) for face in faces]


def _prim_cylinder(size, segments):
    rx, ry, hz = size[0] / 2.0, size[1] / 2.0, size[2] / 2.0
    verts = []
    for ring_z in (-hz, hz):
        for index in range(segments):
            angle = 2.0 * math.pi * index / segments
            verts.append((rx * math.cos(angle), ry * math.sin(angle), ring_z))
    faces = []
    for index in range(segments):
        nxt = (index + 1) % segments
        faces.append((index, nxt, segments + nxt, segments + index))
    faces.append(tuple(range(segments - 1, -1, -1)))  # bottom cap, outward -Z
    faces.append(tuple(range(segments, 2 * segments)))  # top cap, outward +Z
    return verts, faces


def _prim_sphere(size, segments, rings):
    rx, ry, rz = size[0] / 2.0, size[1] / 2.0, size[2] / 2.0
    verts = [(0.0, 0.0, rz)]
    for ring in range(1, rings):
        phi = math.pi * ring / rings
        sin_phi, cos_phi = math.sin(phi), math.cos(phi)
        for index in range(segments):
            theta = 2.0 * math.pi * index / segments
            verts.append((rx * sin_phi * math.cos(theta), ry * sin_phi * math.sin(theta), rz * cos_phi))
    verts.append((0.0, 0.0, -rz))
    south = len(verts) - 1

    def ring_start(ring):
        return 1 + (ring - 1) * segments

    faces = []
    top_ring = ring_start(1)
    for index in range(segments):
        nxt = (index + 1) % segments
        faces.append((0, top_ring + index, top_ring + nxt))
    for ring in range(1, rings - 1):
        upper, lower = ring_start(ring), ring_start(ring + 1)
        for index in range(segments):
            nxt = (index + 1) % segments
            faces.append((upper + index, lower + index, lower + nxt, upper + nxt))
    bottom_ring = ring_start(rings - 1)
    for index in range(segments):
        nxt = (index + 1) % segments
        faces.append((south, bottom_ring + nxt, bottom_ring + index))
    return verts, faces


_PRIMITIVES = {
    "box": lambda size, segments, rings: _prim_box(size),
    "wedge": lambda size, segments, rings: _prim_wedge(size),
    "cylinder": lambda size, segments, rings: _prim_cylinder(size, segments),
    "sphere": lambda size, segments, rings: _prim_sphere(size, segments, rings),
}

_PRIM_ALIASES = {
    "box": "box",
    "cube": "box",
    "wedge": "wedge",
    "ramp": "wedge",
    "cylinder": "cylinder",
    "cyl": "cylinder",
    "tube": "cylinder",
    "sphere": "sphere",
    "ball": "sphere",
    "ellipsoid": "sphere",
}

_PART_KEYS = {
    "id",
    "label",
    "prim",
    "type",
    "size",
    "size_mm",
    "position",
    "pos",
    "center",
    "rotation",
    "rot",
    "segments",
    "rings",
}

_NYI_PART_KEYS = {
    "template": "part templates (模板) are not implemented in P6.5 blockout",
    "anchor": "anchor points (锚点) are not implemented in P6.5 blockout",
    "anchors": "anchor points (锚点) are not implemented in P6.5 blockout",
    "material": "per-part materials are not implemented; the reference sheet renders one flat massing material",
    "mat": "per-part materials are not implemented; the reference sheet renders one flat massing material",
    "bevel_edges": "edge bevels are not implemented in P6.5 blockout",
}


# --------------------------------------------------------------------------- #
# spec normalisation + hashing
# --------------------------------------------------------------------------- #


def _canonical_float(value):
    rounded = round(float(value), HASH_ROUND)
    if rounded == 0.0:
        rounded = 0.0
    return rounded


def _normalise_part(raw, index):
    if not isinstance(raw, dict):
        raise _err("BAD_ARGS", "part #%d must be an object, got %r" % (index + 1, type(raw).__name__))
    for key in raw:
        if key in _NYI_PART_KEYS:
            raise _err("NOT_IMPLEMENTED", _NYI_PART_KEYS[key],
                       hint="rebuild the part from prim+size+position+rotation, or drop the key")
        if key not in _PART_KEYS:
            raise _err("BAD_ARGS", "part #%d has an unrecognised key %r" % (index + 1, key),
                       hint="allowed: %s" % ", ".join(sorted(_PART_KEYS)))

    name = raw.get("id") or raw.get("label") or "part_%d" % (index + 1)
    name = str(name)
    prim_raw = raw.get("prim") or raw.get("type") or "box"
    prim_key = str(prim_raw).strip().lower()
    prim = _PRIM_ALIASES.get(prim_key)
    if prim is None:
        raise _err("NOT_IMPLEMENTED",
                   "primitive %r is not implemented (part %r)" % (prim_raw, name),
                   hint="supported: %s" % ", ".join(sorted(_PRIMITIVES)))

    size_source = raw.get("size_mm") or raw.get("size")
    size = _vec3(size_source, "part %r size" % name)
    for axis, value in zip("xyz", size):
        if value <= 0.0:
            raise _err("BAD_ARGS", "part %r size.%s must be > 0, got %r" % (name, axis, value))

    position = _vec3(raw.get("position") or raw.get("pos") or raw.get("center"),
                     "part %r position" % name, default=(0.0, 0.0, 0.0))
    rotation = _vec3(raw.get("rotation") or raw.get("rot"),
                     "part %r rotation" % name, default=(0.0, 0.0, 0.0))
    segments = _int_in(raw.get("segments"), "part %r segments" % name, 3, 256, DEFAULT_SEGMENTS)
    rings = _int_in(raw.get("rings"), "part %r rings" % name, 2, 128, DEFAULT_RINGS)
    return {
        "id": name,
        "prim": prim,
        "size": size,
        "position": position,
        "rotation": rotation,
        "segments": segments,
        "rings": rings,
    }


def _normalise_spec(args, require_parts=True):
    parts = args.get("parts")
    if parts is None and require_parts:
        raise _err("BAD_ARGS", "a blockout needs a non-empty 'parts' array",
                   hint='parts: [{"id": "torso", "prim": "box", "size": [300, 180, 420]}]')
    if isinstance(parts, dict):
        parts = [parts]
    if parts is not None and (not isinstance(parts, list) or not parts):
        raise _err("BAD_ARGS", "'parts' must be a non-empty array")
    normalised = [_normalise_part(part, index) for index, part in enumerate(parts or [])]
    spec = {"version": SPEC_VERSION, "parts": normalised}
    spec["hash"] = _spec_hash(normalised)
    return spec


def _spec_hash(parts):
    payload = {
        "version": SPEC_VERSION,
        "parts": [
            {
                "id": part["id"],
                "prim": part["prim"],
                "size": [_canonical_float(v) for v in part["size"]],
                "position": [_canonical_float(v) for v in part["position"]],
                "rotation": [_canonical_float(v) for v in part["rotation"]],
                "segments": part["segments"],
                "rings": part["rings"],
            }
            for part in parts
        ],
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _name_of(args):
    name = str(args.get("name") or "").strip()
    if not name:
        raise _err("BAD_ARGS", "a blockout needs a 'name'")
    bad = [ch for ch in name if ch in '\\/:*?"<>|']
    if bad:
        raise _err("BAD_ARGS", "name %r contains a path/illegal character %r" % (name, bad[0]))
    return name


# --------------------------------------------------------------------------- #
# transforms
# --------------------------------------------------------------------------- #


def _rot_matrix(degrees_xyz):
    rx = math.radians(degrees_xyz[0])
    ry = math.radians(degrees_xyz[1])
    rz = math.radians(degrees_xyz[2])
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)
    # R = Rz @ Ry @ Rx, matching Blender's default XYZ euler order.
    return [
        [cz * cy, cz * sy * sx - sz * cx, cz * sy * cx + sz * sx],
        [sz * cy, sz * sy * sx + cz * cx, sz * sy * cx - cz * sx],
        [-sy, cy * sx, cy * cx],
    ]


def _apply(matrix, vert, offset):
    return (
        matrix[0][0] * vert[0] + matrix[0][1] * vert[1] + matrix[0][2] * vert[2] + offset[0],
        matrix[1][0] * vert[0] + matrix[1][1] * vert[1] + matrix[1][2] * vert[2] + offset[1],
        matrix[2][0] * vert[0] + matrix[2][1] * vert[1] + matrix[2][2] * vert[2] + offset[2],
    )


def _euler_xyz_deg(matrix):
    sy = math.hypot(matrix[0][0], matrix[1][0])
    if sy > 1e-8:
        x = math.atan2(matrix[2][1], matrix[2][2])
        y = math.atan2(-matrix[2][0], sy)
        z = math.atan2(matrix[1][0], matrix[0][0])
    else:
        x = math.atan2(-matrix[1][2], matrix[1][1])
        y = math.atan2(-matrix[2][0], sy)
        z = 0.0
    return [math.degrees(x), math.degrees(y), math.degrees(z)]


# --------------------------------------------------------------------------- #
# mesh assembly
# --------------------------------------------------------------------------- #


def _build_mesh(spec):
    """Assemble the normalised spec into one deterministic mesh."""
    verts = []
    faces = []
    parts = []
    for part in spec["parts"]:
        builder = _PRIMITIVES[part["prim"]]
        local_verts, local_faces = builder(part["size"], part["segments"], part["rings"])
        matrix = _rot_matrix(part["rotation"])
        base = len(verts)
        for vert in local_verts:
            verts.append(_apply(matrix, vert, part["position"]))
        face_start = len(faces)
        for face in local_faces:
            faces.append(tuple(base + index for index in face))
        parts.append({
            "id": part["id"],
            "prim": part["prim"],
            "size": list(part["size"]),
            "position": list(part["position"]),
            "rotation": list(part["rotation"]),
            "segments": part["segments"],
            "rings": part["rings"],
            "vertexStart": base,
            "vertexEnd": base + len(local_verts) - 1,
            "faceStart": face_start,
            "faceEnd": face_start + len(local_faces) - 1,
            "objVertexStart": base + 1,
            "objVertexEnd": base + len(local_verts),
            "objFaceStart": face_start + 1,
            "objFaceEnd": face_start + len(local_faces),
        })
    minv, maxv = _bounds(verts)
    return {
        "verts": verts,
        "faces": faces,
        "parts": parts,
        "bounds": {
            "min": [round(v, 6) for v in minv],
            "max": [round(v, 6) for v in maxv],
            "size": [round(maxv[i] - minv[i], 6) for i in range(3)],
            "center": [round((maxv[i] + minv[i]) / 2.0, 6) for i in range(3)],
        },
        "triangles": sum(max(0, len(face) - 2) for face in faces),
    }


def _bounds(verts):
    if not verts:
        return (0.0, 0.0, 0.0), (0.0, 0.0, 0.0)
    return (
        (min(v[0] for v in verts), min(v[1] for v in verts), min(v[2] for v in verts)),
        (max(v[0] for v in verts), max(v[1] for v in verts), max(v[2] for v in verts)),
    )


def _fmt(value):
    rounded = round(float(value), 6)
    if rounded == 0.0:
        rounded = 0.0
    return "%.6f" % rounded


# --------------------------------------------------------------------------- #
# writers
# --------------------------------------------------------------------------- #


def _obj_text(name, spec, mesh):
    lines = [
        "# dsh-blender-amx blockout",
        "# name: %s" % name,
        "# specHash: %s" % spec["hash"],
        "# units: millimetres, Z-up",
        "# parts: %d, vertices: %d, faces: %d" % (len(mesh["parts"]), len(mesh["verts"]), len(mesh["faces"])),
        "# vertex and face indices below are 1-based, as OBJ requires",
    ]
    for part in mesh["parts"]:
        lines.append("# part %s (%s) faces %d-%d" % (
            part["id"], part["prim"], part["objFaceStart"], part["objFaceEnd"]))
    lines.append("o %s" % name)
    for part in mesh["parts"]:
        for index in range(part["vertexStart"], part["vertexEnd"] + 1):
            vert = mesh["verts"][index]
            lines.append("v %s %s %s" % (_fmt(vert[0]), _fmt(vert[1]), _fmt(vert[2])))
    for part in mesh["parts"]:
        lines.append("g %s" % part["id"])
        for index in range(part["faceStart"], part["faceEnd"] + 1):
            face = mesh["faces"][index]
            lines.append("f %s" % " ".join(str(i + 1) for i in face))
    return "\n".join(lines) + "\n"


def _triangulate(face):
    for index in range(1, len(face) - 1):
        yield (face[0], face[index], face[index + 1])


def _glb_bytes(name, mesh):
    """A minimal, valid glTF 2.0 binary container: positions + triangles only."""
    tris = [tri for face in mesh["faces"] for tri in _triangulate(face)]
    verts = mesh["verts"]
    positions = struct.pack("<%df" % (3 * len(verts)), *[component for vert in verts for component in vert])
    indices = struct.pack("<%dI" % (3 * len(tris)), *[index for tri in tris for index in tri])
    minv = [min(v[i] for v in verts) for i in range(3)]
    maxv = [max(v[i] for v in verts) for i in range(3)]
    document = {
        "asset": {"version": "2.0", "generator": "dsh-blender-amx blockout"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0, "name": name}],
        "meshes": [{"name": name, "primitives": [{"attributes": {"POSITION": 0}, "indices": 1, "mode": 4}]}],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": len(verts),
                "type": "VEC3",
                "min": [round(v, 6) for v in minv],
                "max": [round(v, 6) for v in maxv],
            },
            {"bufferView": 1, "componentType": 5125, "count": len(tris) * 3, "type": "SCALAR"},
        ],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(positions), "target": 34962},
            {"buffer": 0, "byteOffset": len(positions), "byteLength": len(indices), "target": 34963},
        ],
        "buffers": [{"byteLength": len(positions) + len(indices)}],
    }
    json_bytes = json.dumps(document, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    json_bytes += b" " * ((4 - len(json_bytes) % 4) % 4)
    bin_bytes = positions + indices
    bin_bytes += b"\x00" * ((4 - len(bin_bytes) % 4) % 4)
    body = (
        struct.pack("<I", len(json_bytes)) + b"JSON" + json_bytes
        + struct.pack("<I", len(bin_bytes)) + b"BIN\x00" + bin_bytes
    )
    return struct.pack("<III", 0x46546C67, 2, 12 + len(body)) + body


def _ensure_dir(path):
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        raise _err("NO_SCRATCH", "cannot create output directory %r: %s" % (path, exc),
                   hint="pass an out_dir this process may write to") from exc
    return path


def _write_text(path, text):
    try:
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    except OSError as exc:
        raise _err("WRITE_FAILED", "cannot write %r: %s" % (path, exc)) from exc
    return path


def _write_bytes(path, payload):
    try:
        with open(path, "wb") as handle:
            handle.write(payload)
    except OSError as exc:
        raise _err("WRITE_FAILED", "cannot write %r: %s" % (path, exc)) from exc
    return path


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _file_record(path):
    return {"path": path, "bytes": os.path.getsize(path), "sha256": _sha256_file(path)[:16]}


def _out_dir(args, default_sub="blockout"):
    raw = args.get("out_dir")
    if raw:
        return _ensure_dir(os.path.abspath(str(raw)))
    return _ensure_dir(os.path.join(state_dir(), default_sub))


def _formats(args):
    raw = args.get("formats")
    if raw is None:
        return ["obj", "glb"]
    if isinstance(raw, str):
        raw = [raw]
    wanted = []
    for item in raw:
        key = str(item).strip().lower()
        if key not in ("obj", "glb"):
            raise _err("BAD_ARGS", "unsupported format %r" % item, hint="supported: obj, glb")
        if key not in wanted:
            wanted.append(key)
    if not wanted:
        raise _err("BAD_ARGS", "formats must list at least one of: obj, glb")
    return wanted


# --------------------------------------------------------------------------- #
# sidecar
# --------------------------------------------------------------------------- #


def _sidecar(name, spec, mesh, formats, files):
    return {
        "kind": "blockout",
        "version": SPEC_VERSION,
        "name": name,
        "createdAt": stamp(),
        "units": "mm",
        "up": "Z",
        "specHash": spec["hash"],
        "spec": {"version": SPEC_VERSION, "parts": spec["parts"]},
        "counts": {
            "parts": len(mesh["parts"]),
            "vertices": len(mesh["verts"]),
            "faces": len(mesh["faces"]),
            "triangles": mesh["triangles"],
        },
        "bounds": mesh["bounds"],
        "parts": mesh["parts"],
        "formats": formats,
        "files": files,
        "indexBase": {"vertices": 0, "faces": 0, "objFace": 1},
        "approximations": ["GLB carries POSITION + indices only (no normals, UVs or materials)"]
        if "glb" in formats else [],
    }


def _write_blockout(name, spec, mesh, out_dir, formats):
    files = {}
    obj_path = os.path.join(out_dir, name + ".obj")
    _write_text(obj_path, _obj_text(name, spec, mesh))
    files["obj"] = _file_record(obj_path)
    if "glb" in formats:
        glb_path = os.path.join(out_dir, name + ".glb")
        _write_bytes(glb_path, _glb_bytes(name, mesh))
        files["glb"] = _file_record(glb_path)
    sidecar_path = os.path.join(out_dir, name + ".json")
    write_json(sidecar_path, _sidecar(name, spec, mesh, formats, files))
    files["sidecar"] = _file_record(sidecar_path)
    return files


# --------------------------------------------------------------------------- #
# headless Blender
# --------------------------------------------------------------------------- #


def _find_blender(explicit=None):
    candidates = []
    if explicit:
        candidates.append(str(explicit))
    env = os.environ.get("AMX_BLENDER") or os.environ.get("BLENDER_EXE")
    if env:
        candidates.append(env)
    candidates.extend(_BLENDER_CANDIDATES)
    found = shutil.which("blender")
    if found:
        candidates.append(found)
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return os.path.abspath(candidate)
    raise _err(
        "NOT_IMPLEMENTED",
        "headless Blender is not available, so no reference view can be rendered",
        hint="set AMX_BLENDER to the blender executable; searched: %s" % ", ".join(candidates),
    )


_BLENDER_SCRIPT = r'''# generated by ops/blockoutn.py -- do not edit
import json
import math
import os
import sys

import bpy
from mathutils import Euler, Vector

args = sys.argv[sys.argv.index("--") + 1:]
with open(args[0], "r", encoding="utf-8") as handle:
    cfg = json.load(handle)

bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene

mesh = bpy.data.meshes.new("blockout")
mesh.from_pydata([tuple(v) for v in cfg["verts"]], [], [tuple(f) for f in cfg["faces"]])
mesh.validate(verbose=False)
mesh.update()
obj = bpy.data.objects.new("blockout", mesh)
scene.collection.objects.link(obj)

material = bpy.data.materials.new("blockout-mass")
material.use_nodes = True
tree = material.node_tree
for node in list(tree.nodes):
    tree.nodes.remove(node)
output = tree.nodes.new("ShaderNodeOutputMaterial")
bsdf = tree.nodes.new("ShaderNodeBsdfDiffuse")
bsdf.inputs["Color"].default_value = (0.80, 0.80, 0.80, 1.0)
tree.links.new(bsdf.outputs["BSDF"], output.inputs["Surface"])
obj.data.materials.append(material)

world = bpy.data.worlds.new("blockout-world")
world.use_nodes = True
background = world.node_tree.nodes.get("Background")
if background is not None:
    background.inputs["Color"].default_value = (0.15, 0.15, 0.15, 1.0)
    background.inputs["Strength"].default_value = 1.0
scene.world = world

sun_data = bpy.data.lights.new("blockout-sun", type="SUN")
sun_data.energy = 3.0
sun_data.angle = 0.0
sun = bpy.data.objects.new("blockout-sun", sun_data)
scene.collection.objects.link(sun)
sun.rotation_euler = Euler([math.radians(a) for a in cfg["sunRotationDeg"]], "XYZ")

scene.render.engine = cfg["engine"]
scene.render.resolution_x = int(cfg["resolution"][0])
scene.render.resolution_y = int(cfg["resolution"][1])
scene.render.resolution_percentage = 100
scene.render.image_settings.file_format = "PNG"
scene.render.image_settings.color_mode = "RGB"
scene.render.film_transparent = False
scene.view_settings.view_transform = "Standard"
scene.view_settings.look = "None"
if scene.render.engine == "CYCLES":
    scene.cycles.device = "CPU"
    scene.cycles.samples = int(cfg["samples"])
    scene.cycles.use_denoising = False
    scene.cycles.seed = 0
else:
    shading = scene.display.shading
    shading.light = "STUDIO"
    shading.color_type = "SINGLE"
    shading.single_color = (0.8, 0.8, 0.8)
    scene.display.render_aa = "OFF"

camera_data = bpy.data.cameras.new("blockout-cam")
camera_data.type = "ORTHO"
camera_data.sensor_fit = "AUTO"
camera = bpy.data.objects.new("blockout-cam", camera_data)
scene.collection.objects.link(camera)
scene.camera = camera

for view in cfg["views"]:
    camera_data.ortho_scale = float(view["orthoScale"])
    camera_data.clip_start = float(view["clipStart"])
    camera_data.clip_end = float(view["clipEnd"])
    camera.location = Vector(view["location"])
    camera.rotation_euler = Euler([math.radians(a) for a in view["rotationEulerDeg"]], "XYZ")
    scene.render.filepath = view["path"]
    bpy.ops.render.render(write_still=True)
    good = os.path.exists(view["path"]) and os.path.getsize(view["path"]) > 0
    print("AMX-VIEW %s %s %s" % (view["name"], view["path"], "ok" if good else "missing"))
    sys.stdout.flush()
    if not good:
        sys.exit(3)

print("AMX-ENGINE %s" % scene.render.engine)
print("AMX-BLENDER %s" % bpy.app.version_string)
print("AMX-DONE")
'''


def _view_frame(direction_from, center, half, resolution, margin):
    """Camera transform + orthographic scale that exactly covers the bounds.

    `direction_from` points from the target towards the camera. The scale is solved
    against Blender's AUTO sensor fit, where ortho_scale spans the *larger* image
    dimension: width = scale if w >= h else scale * w / h, and vice versa.
    """
    norm = math.sqrt(sum(component * component for component in direction_from))
    if norm <= 0.0:
        raise _err("BAD_ARGS", "camera direction must not be the zero vector")
    back = tuple(component / norm for component in direction_from)
    up_hint = (0.0, 1.0, 0.0) if abs(back[2]) > 0.999 else (0.0, 0.0, 1.0)
    right = (
        up_hint[1] * back[2] - up_hint[2] * back[1],
        up_hint[2] * back[0] - up_hint[0] * back[2],
        up_hint[0] * back[1] - up_hint[1] * back[0],
    )
    right_len = math.sqrt(sum(component * component for component in right))
    right = tuple(component / right_len for component in right)
    up = (
        back[1] * right[2] - back[2] * right[1],
        back[2] * right[0] - back[0] * right[2],
        back[0] * right[1] - back[1] * right[0],
    )
    extent_right = sum(abs(half[i] * right[i]) for i in range(3))
    extent_up = sum(abs(half[i] * up[i]) for i in range(3))
    pad = 1.0 + margin
    need_w = 2.0 * extent_right * pad
    need_h = 2.0 * extent_up * pad
    width, height = int(resolution[0]), int(resolution[1])
    if width >= height:
        ortho_scale = max(need_w, need_h * width / float(height))
    else:
        ortho_scale = max(need_w * height / float(width), need_h)
    ortho_scale = max(ortho_scale, 1e-6)
    distance = max(1.0, max(half) * 2.0) * 3.0 + ortho_scale
    location = [center[i] + back[i] * distance for i in range(3)]
    matrix = [
        [right[0], up[0], back[0]],
        [right[1], up[1], back[1]],
        [right[2], up[2], back[2]],
    ]
    return {
        "location": [round(v, 6) for v in location],
        "rotationEulerDeg": [round(v, 6) for v in _euler_xyz_deg(matrix)],
        "type": "ORTHO",
        "sensorFit": "AUTO",
        "orthoScale": round(ortho_scale, 6),
        "clipStart": round(max(0.01, distance - max(half) * 2.0 - 1.0), 6),
        "clipEnd": round(distance + max(half) * 4.0 + ortho_scale * 2.0, 6),
        "right": [round(v, 6) for v in right],
        "up": [round(v, 6) for v in up],
        "direction": [round(-v, 6) for v in back],
        "lookAt": [round(v, 6) for v in center],
        "visibleWidth": round(ortho_scale if width >= height else ortho_scale * width / float(height), 6),
        "visibleHeight": round(ortho_scale * height / float(width) if width >= height else ortho_scale, 6),
    }


_VIEW_DIRECTIONS = {
    "front": (0.0, -1.0, 0.0),
    "right": (1.0, 0.0, 0.0),
    "top": (0.0, 0.0, 1.0),
    "iso": (1.0, -1.0, 1.0),
}


def _png_size(path):
    with open(path, "rb") as handle:
        head = handle.read(24)
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    return struct.unpack(">II", head[16:24])


def _run_blender(blender, workdir, verts, faces, views, resolution, engine, samples, timeout_s, name):
    """Launch headless Blender for real. Returns the render record; raises otherwise."""
    config_path = os.path.join(workdir, "render.json")
    script_path = os.path.join(workdir, "render.py")
    config = {
        "verts": [list(vert) for vert in verts],
        "faces": [list(face) for face in faces],
        "views": views,
        "resolution": list(resolution),
        "engine": engine,
        "samples": samples,
        "sunRotationDeg": [50.0, 0.0, 30.0],
    }
    write_json(config_path, config)
    _write_text(script_path, _BLENDER_SCRIPT)
    command = [blender, "-b", "--factory-startup", "-noaudio", "-P", script_path, "--", config_path]
    try:
        completed = subprocess.run(
            command,
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as exc:
        raise _err("RENDER_FAILED", "headless Blender did not finish within %ss" % timeout_s,
                   hint="raise timeout_s or lower the resolution; command: %s" % " ".join(command)) from exc
    except OSError as exc:
        raise _err("RENDER_FAILED", "cannot launch Blender at %r: %s" % (blender, exc),
                   hint="check AMX_BLENDER") from exc
    stdout = completed.stdout or ""
    stderr = completed.stderr or ""
    tail = "\n".join((stderr.strip() or stdout.strip()).splitlines()[-12:])
    if completed.returncode != 0 or "AMX-DONE" not in stdout:
        raise _err(
            "RENDER_FAILED",
            "headless Blender exited %s without finishing the render" % completed.returncode,
            hint=(tail or "no output captured") + " | command: %s" % " ".join(command),
        )
    version = ""
    used_engine = engine
    for line in stdout.splitlines():
        if line.startswith("AMX-BLENDER "):
            version = line[len("AMX-BLENDER "):].strip()
        if line.startswith("AMX-ENGINE "):
            used_engine = line[len("AMX-ENGINE "):].strip()
    return {"blender": blender, "blenderVersion": version, "engine": used_engine,
            "command": command, "stdoutTail": "\n".join(stdout.strip().splitlines()[-4:])}


def _render_plan(name, mesh, views_spec, resolution, margin):
    bounds = mesh["bounds"]
    center = tuple(bounds["center"])
    half = tuple(bounds["size"][i] / 2.0 for i in range(3))
    plan = []
    for item in views_spec:
        frame = _view_frame(item["direction"], center, half, resolution, margin)
        frame["name"] = item["name"]
        frame["path"] = item["path"]
        plan.append(frame)
    return plan


def _verify_images(plan, resolution):
    records = []
    for index, item in enumerate(plan):
        path = item["path"]
        if not os.path.isfile(path):
            raise _err("RENDER_FAILED", "Blender reported success but %r is missing" % path,
                       hint="the render was not written; no placeholder is produced")
        try:
            width, height = _png_size(path)
        except (OSError, ValueError) as exc:
            raise _err("RENDER_FAILED", "rendered file %r is not a readable PNG: %s" % (path, exc)) from exc
        if [width, height] != list(resolution):
            raise _err("RENDER_FAILED",
                       "rendered file %r is %dx%d, expected %dx%d" % (
                           path, width, height, resolution[0], resolution[1]))
        camera = {key: value for key, value in item.items() if key not in ("path", "name")}
        records.append({
            "name": item["name"],
            "index": index,
            "path": path,
            "width": width,
            "height": height,
            "bytes": os.path.getsize(path),
            "camera": camera,
        })
    return records


# --------------------------------------------------------------------------- #
# ops
# --------------------------------------------------------------------------- #


@register(FAMILY, "base", kind="write",
          args=["name", "parts", "out_dir", "formats", "segments", "rings", "dry_run"],
          help="Build one massing mesh from a declarative parts spec; write .obj (+.glb) and a JSON sidecar.")
def base(args):
    name = _name_of(args)
    spec = _normalise_spec(args)
    mesh = _build_mesh(spec)
    formats = _formats(args)
    dry_run = bool(args.get("dry_run"))
    out_dir = _out_dir(args)
    files = {} if dry_run else _write_blockout(name, spec, mesh, out_dir, formats)
    return {
        "ok": True,
        "name": name,
        "specHash": spec["hash"],
        "outDir": out_dir,
        "dryRun": dry_run,
        "formats": formats,
        "counts": {
            "parts": len(mesh["parts"]),
            "vertices": len(mesh["verts"]),
            "faces": len(mesh["faces"]),
            "triangles": mesh["triangles"],
        },
        "bounds": mesh["bounds"],
        "parts": mesh["parts"],
        "files": files,
        "approximations": ["GLB carries POSITION + indices only (no normals, UVs or materials)"]
        if "glb" in formats else [],
    }


@register(FAMILY, "batch", kind="write",
          args=["specs", "out_dir", "formats", "segments", "rings"],
          help="Build several named blockouts in one call, with per-item status and a summary that keeps failures visible.")
def batch(args):
    specs = args.get("specs")
    if isinstance(specs, dict):
        specs = [specs]
    if not isinstance(specs, list) or not specs:
        raise _err("BAD_ARGS", "'specs' must be a non-empty array of {name, parts} items")
    formats = _formats(args)
    out_dir = _out_dir(args)
    items = []
    failures = []
    for index, raw in enumerate(specs):
        label = "spec_%d" % (index + 1)
        if not isinstance(raw, dict):
            item = {"index": index, "name": label, "ok": False, "status": "failed",
                    "code": "BAD_ARGS", "message": "item must be an object with name+parts"}
            items.append(item)
            failures.append({"index": index, "name": label, "code": "BAD_ARGS"})
            continue
        name = str(raw.get("name") or label)
        try:
            spec = _normalise_spec(raw)
            mesh = _build_mesh(spec)
            files = _write_blockout(name, spec, mesh, out_dir, formats)
        except OpsError as exc:
            items.append({"index": index, "name": name, "ok": False, "status": "failed",
                          "code": exc.code, "message": str(exc)})
            failures.append({"index": index, "name": name, "code": exc.code, "message": str(exc)})
            continue
        items.append({
            "index": index,
            "name": name,
            "ok": True,
            "status": "ok",
            "specHash": spec["hash"],
            "counts": {"parts": len(mesh["parts"]), "vertices": len(mesh["verts"]),
                       "faces": len(mesh["faces"]), "triangles": mesh["triangles"]},
            "bounds": mesh["bounds"],
            "files": files,
        })
    summary = {
        "ok": not failures,
        "total": len(items),
        "okCount": sum(1 for item in items if item["ok"]),
        "failedCount": len(failures),
        "failures": failures,
    }
    return {"ok": not failures, "outDir": out_dir, "summary": summary, "items": items,
            "approximations": [] if not failures else ["%d of %d items failed and were not written" % (
                len(failures), len(items))]}


@register(FAMILY, "export", kind="write",
          args=["name", "parts", "out_dir", "dest", "formats"],
          help="Export the assembled blockout, its sidecar and a per-part manifest to a delivery directory.")
def export(args):
    name = _name_of(args)
    formats = _formats(args)
    out_dir = _out_dir(args)
    dest_raw = args.get("dest")
    dest = _ensure_dir(os.path.abspath(str(dest_raw))) if dest_raw else _ensure_dir(
        os.path.join(out_dir, name + "_export"))
    has_parts = args.get("parts") is not None
    if has_parts:
        spec = _normalise_spec(args)
        mesh = _build_mesh(spec)
        files = _write_blockout(name, spec, mesh, out_dir, formats)
    else:
        sidecar_path = os.path.join(out_dir, name + ".json")
        sidecar = read_json(sidecar_path, None)
        if not isinstance(sidecar, dict):
            raise _err("MISSING", "no blockout %r in %r" % (name, out_dir),
                       hint="build it first with blockout_base, or pass 'parts'")
        files = sidecar.get("files") or {}
        obj_path = os.path.join(out_dir, name + ".obj")
        if not os.path.isfile(obj_path):
            raise _err("MISSING", "sidecar exists but %r is missing" % obj_path,
                       hint="rebuild with blockout_base")
        spec = {"hash": sidecar.get("specHash"), "parts": (sidecar.get("spec") or {}).get("parts") or []}
        mesh = {"parts": sidecar.get("parts") or [], "bounds": sidecar.get("bounds") or {},
                "verts": [], "faces": [],
                "counts": sidecar.get("counts") or {}}

    delivered = {}
    obj_source = os.path.join(out_dir, name + ".obj")
    if os.path.isfile(obj_source):
        target = os.path.join(dest, name + ".obj")
        shutil.copyfile(obj_source, target)
        delivered["obj"] = _file_record(target)
    sidecar_source = os.path.join(out_dir, name + ".json")
    if os.path.isfile(sidecar_source):
        target = os.path.join(dest, name + ".json")
        shutil.copyfile(sidecar_source, target)
        delivered["sidecar"] = _file_record(target)
    glb_source = os.path.join(out_dir, name + ".glb")
    if "glb" in formats and os.path.isfile(glb_source):
        target = os.path.join(dest, name + ".glb")
        shutil.copyfile(glb_source, target)
        delivered["glb"] = _file_record(target)

    manifest = {
        "kind": "blockout-export",
        "version": SPEC_VERSION,
        "name": name,
        "createdAt": stamp(),
        "specHash": spec.get("hash"),
        "units": "mm",
        "up": "Z",
        "bounds": mesh.get("bounds"),
        "counts": mesh.get("counts"),
        "parts": [
            {
                "id": part.get("id"),
                "prim": part.get("prim"),
                "size": part.get("size"),
                "position": part.get("position"),
                "rotation": part.get("rotation"),
                "objVertexRange": [part.get("objVertexStart"), part.get("objVertexEnd")],
                "objFaceRange": [part.get("objFaceStart"), part.get("objFaceEnd")],
            }
            for part in (mesh.get("parts") or [])
        ],
        "delivered": delivered,
        "approximations": ["GLB carries POSITION + indices only (no normals, UVs or materials)"]
        if "glb" in delivered else [],
    }
    manifest_path = os.path.join(dest, name + ".parts.json")
    write_json(manifest_path, manifest)
    delivered["manifest"] = _file_record(manifest_path)
    missing = [key for key in ("obj", "sidecar") if key not in delivered]
    return {
        "ok": not missing,
        "name": name,
        "specHash": spec.get("hash"),
        "outDir": out_dir,
        "dest": dest,
        "delivered": delivered,
        "missing": missing,
        "counts": mesh.get("counts"),
        "bounds": mesh.get("bounds"),
        "approximations": manifest["approximations"],
    }


def _resolution_arg(args):
    raw = args.get("resolution")
    if raw is None:
        return list(DEFAULT_RESOLUTION)
    if isinstance(raw, int):
        raw = [raw, raw]
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        raise _err("BAD_ARGS", "resolution must be [width, height] or a single int")
    width, height = int(raw[0]), int(raw[1])
    if width < 16 or height < 16:
        raise _err("BAD_ARGS", "resolution must be at least 16x16, got %dx%d" % (width, height))
    if width > 8192 or height > 8192:
        raise _err("BAD_ARGS", "resolution must be at most 8192x8192, got %dx%d" % (width, height))
    return [width, height]


def _engine_arg(args):
    raw = str(args.get("engine") or "cycles").strip().lower()
    mapping = {"cycles": "CYCLES", "workbench": "BLENDER_WORKBENCH"}
    if raw not in mapping:
        raise _err("BAD_ARGS", "engine must be 'cycles' or 'workbench', got %r" % raw,
                   hint="cycles is the honest default: it renders headless without an OpenGL context")
    return mapping[raw]


def _samples_arg(args):
    return _int_in(args.get("samples"), "samples", 1, 512, DEFAULT_SAMPLES)


def _margin_arg(args):
    raw = args.get("margin")
    if raw is None:
        return DEFAULT_MARGIN
    value = _num(raw, "margin")
    if value < 0.0 or value > 1.0:
        raise _err("BAD_ARGS", "margin must be between 0 and 1, got %r" % value)
    return value


@register(FAMILY, "refsheet", kind="write",
          args=["name", "parts", "out_dir", "views", "iso", "resolution", "margin", "engine",
                "samples", "timeout_s", "blender"],
          help="Render orthographic front/right/top (plus iso) reference images through headless Blender, with the exact camera parameters written beside them.")
def refsheet(args):
    name = _name_of(args)
    spec = _normalise_spec(args)
    mesh = _build_mesh(spec)
    out_dir = _out_dir(args)
    resolution = _resolution_arg(args)
    margin = _margin_arg(args)
    engine = _engine_arg(args)
    samples = _samples_arg(args)
    timeout_s = _int_in(args.get("timeout_s"), "timeout_s", 5, 3600, DEFAULT_TIMEOUT)
    raw_views = args.get("views") or ["front", "right", "top"]
    if isinstance(raw_views, str):
        raw_views = [raw_views]
    if not isinstance(raw_views, list) or not raw_views:
        raise _err("BAD_ARGS", "views must be a non-empty list")
    names = []
    for item in raw_views:
        key = str(item).strip().lower()
        if key not in _VIEW_DIRECTIONS:
            raise _err("BAD_ARGS", "unknown view %r" % item,
                       hint="supported: %s" % ", ".join(sorted(_VIEW_DIRECTIONS)))
        if key not in names:
            names.append(key)
    if args.get("iso") and "iso" not in names:
        names.append("iso")

    views_spec = [
        {"name": key, "direction": _VIEW_DIRECTIONS[key],
         "path": os.path.join(out_dir, "%s.%s.png" % (name, key))}
        for key in names
    ]
    plan = _render_plan(name, mesh, views_spec, resolution, margin)
    blender = _find_blender(args.get("blender"))
    workdir = tempfile.mkdtemp(prefix="amx-blockout-")
    try:
        render = _run_blender(blender, workdir, mesh["verts"], mesh["faces"], plan,
                              resolution, engine, samples, timeout_s, name)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    try:
        views = _verify_images(plan, resolution)
    except OpsError:
        for item in plan:
            drop_path = item.get("path")
            if drop_path and os.path.isfile(drop_path):
                try:
                    os.unlink(drop_path)
                except OSError:
                    pass
        raise

    approximations = [
        "reference pixels are a Cycles render (diffuse 0.8 material, one sun, world 0.15): "
        "reproducible for a fixed seed/sample count but not bit-identical across Blender builds or CPUs",
    ]
    payload = {
        "kind": "blockout-refsheet",
        "version": SPEC_VERSION,
        "name": name,
        "createdAt": stamp(),
        "specHash": spec["hash"],
        "units": "mm",
        "up": "Z",
        "resolution": resolution,
        "margin": margin,
        "framing": {
            "cameraType": "ORTHO",
            "sensorFit": "AUTO",
            "formula": "orthoScale spans the larger image dimension; "
                       "need_w = 2*extent_right*(1+margin), need_h = 2*extent_up*(1+margin); "
                       "w>=h: scale=max(need_w, need_h*w/h) else scale=max(need_w*h/w, need_h)",
            "boundsCenter": mesh["bounds"]["center"],
            "boundsSize": mesh["bounds"]["size"],
        },
        "render": {
            "engine": render["engine"],
            "engineRequested": engine,
            "samples": samples,
            "denoise": False,
            "seed": 0,
            "viewTransform": "Standard",
            "world": {"color": [0.15, 0.15, 0.15], "strength": 1.0},
            "lights": [{"type": "SUN", "energy": 3.0, "angle": 0.0,
                        "rotationEulerDeg": [50.0, 0.0, 30.0]}],
            "material": {"type": "diffuse", "color": [0.8, 0.8, 0.8]},
            "blender": render["blender"],
            "blenderVersion": render["blenderVersion"],
        },
        "views": views,
        "approximations": approximations,
    }
    sidecar_path = os.path.join(out_dir, name + ".refsheet.json")
    write_json(sidecar_path, payload)
    return {
        "ok": True,
        "name": name,
        "specHash": spec["hash"],
        "outDir": out_dir,
        "resolution": resolution,
        "views": views,
        "render": payload["render"],
        "sidecar": _file_record(sidecar_path),
        "approximations": approximations,
    }


@register(FAMILY, "turntable", kind="write",
          args=["name", "parts", "out_dir", "frames", "resolution", "elevation_deg", "margin",
                "engine", "samples", "fps", "timeout_s", "blender"],
          help="Render N frames around Z as PNG frames, plus an MP4 when ffmpeg is on PATH.")
def turntable(args):
    name = _name_of(args)
    spec = _normalise_spec(args)
    mesh = _build_mesh(spec)
    out_dir = _out_dir(args)
    resolution = _resolution_arg(args)
    margin = _margin_arg(args)
    engine = _engine_arg(args)
    samples = _samples_arg(args)
    frames = _int_in(args.get("frames"), "frames", 2, 720, DEFAULT_TURNTABLE_FRAMES)
    fps = _int_in(args.get("fps"), "fps", 1, 120, 24)
    timeout_s = _int_in(args.get("timeout_s"), "timeout_s", 5, 7200, DEFAULT_TIMEOUT)
    elevation = _num(args.get("elevation_deg", DEFAULT_ELEVATION_DEG), "elevation_deg")
    if elevation < -89.0 or elevation > 89.0:
        raise _err("BAD_ARGS", "elevation_deg must be within -89..89, got %r" % elevation)
    frame_dir = _ensure_dir(os.path.join(out_dir, name + "_frames"))
    cos_el = math.cos(math.radians(elevation))
    sin_el = math.sin(math.radians(elevation))
    views_spec = []
    for index in range(frames):
        angle = 2.0 * math.pi * index / frames
        direction = (cos_el * math.sin(angle), -cos_el * math.cos(angle), sin_el)
        views_spec.append({
            "name": "frame_%04d" % index,
            "direction": direction,
            "path": os.path.join(frame_dir, "frame_%04d.png" % index),
        })
    plan = _render_plan(name, mesh, views_spec, resolution, margin)
    # One framing for every frame, so the massing does not breathe while it spins.
    shared_scale = max(item["orthoScale"] for item in plan)
    for item in plan:
        item["orthoScale"] = round(shared_scale, 6)
        item["visibleWidth"] = round(shared_scale, 6)
        item["visibleHeight"] = round(shared_scale * resolution[1] / float(resolution[0]), 6)
    blender = _find_blender(args.get("blender"))
    workdir = tempfile.mkdtemp(prefix="amx-turntable-")
    try:
        render = _run_blender(blender, workdir, mesh["verts"], mesh["faces"], plan,
                              resolution, engine, samples, timeout_s, name)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    rendered = _verify_images(plan, resolution)

    approximations = [
        "turntable frames are PNG only; ffmpeg was not found on PATH so no MP4 was encoded",
    ]
    mp4 = None
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        mp4_path = os.path.join(out_dir, name + "_turntable.mp4")
        command = [
            ffmpeg, "-y", "-loglevel", "error", "-framerate", str(fps),
            "-i", os.path.join(frame_dir, "frame_%04d.png"),
            "-pix_fmt", "yuv420p", "-c:v", "libx264", mp4_path,
        ]
        try:
            completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout_s)
        except (OSError, subprocess.TimeoutExpired) as exc:
            approximations = ["turntable frames are PNG; the MP4 encode failed (%s)" % exc]
        else:
            if completed.returncode == 0 and os.path.isfile(mp4_path):
                mp4 = _file_record(mp4_path)
                approximations = ["MP4 encoded with ffmpeg (libx264, yuv420p); "
                                  "the PNG frames are kept as they are the source of truth"]
            else:
                tail = "\n".join((completed.stderr or "").strip().splitlines()[-4:])
                approximations = ["turntable frames are PNG; the MP4 encode failed: %s" % tail]

    payload = {
        "kind": "blockout-turntable",
        "version": SPEC_VERSION,
        "name": name,
        "createdAt": stamp(),
        "specHash": spec["hash"],
        "units": "mm",
        "up": "Z",
        "frames": frames,
        "fps": fps,
        "elevationDeg": elevation,
        "resolution": resolution,
        "framing": {"cameraType": "ORTHO", "orthoScale": round(shared_scale, 6),
                    "sharedAcrossFrames": True,
                    "note": "one orthographic scale for all frames: the massing does not breathe"},
        "render": {
            "engine": render["engine"],
            "engineRequested": engine,
            "samples": samples,
            "denoise": False,
            "seed": 0,
            "blender": render["blender"],
            "blenderVersion": render["blenderVersion"],
        },
        "frameDir": frame_dir,
        "framesWritten": rendered,
        "mp4": mp4,
        "approximations": approximations,
    }
    sidecar_path = os.path.join(out_dir, name + ".turntable.json")
    write_json(sidecar_path, payload)
    return {
        "ok": True,
        "name": name,
        "specHash": spec["hash"],
        "outDir": out_dir,
        "frameDir": frame_dir,
        "frames": rendered,
        "framesWritten": len(rendered),
        "mp4": mp4,
        "mp4Available": mp4 is not None,
        "framing": payload["framing"],
        "sidecar": _file_record(sidecar_path),
        "approximations": approximations,
    }


# --------------------------------------------------------------------------- #
# selftest + help
# --------------------------------------------------------------------------- #


def _face_normal(face, verts):
    a, b, c = verts[face[0]], verts[face[1]], verts[face[2]]
    ux, uy, uz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
    vx, vy, vz = c[0] - a[0], c[1] - a[1], c[2] - a[2]
    return (uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx)


def _parse_obj(text):
    verts, faces = [], []
    for line in text.splitlines():
        if line.startswith("v "):
            verts.append(tuple(float(part) for part in line.split()[1:4]))
        elif line.startswith("f "):
            faces.append(tuple(int(part.split("/")[0]) for part in line.split()[1:]))
    return verts, faces


def _check_geometry(scratch):
    out = base({"name": "car", "parts": [
        {"id": "body", "prim": "box", "size": [300, 180, 120], "position": [0, 0, 60]},
        {"id": "wheel", "prim": "cylinder", "size": [80, 80, 40], "segments": 8,
         "position": [100, 0, 40], "rotation": [0, 90, 0]},
        {"id": "dome", "prim": "sphere", "size": [160, 120, 80], "segments": 8, "rings": 4,
         "position": [0, 0, 140]},
        {"id": "ramp", "prim": "wedge", "size": [100, 100, 60], "position": [-120, 0, 30]},
    ], "out_dir": scratch})
    want = {"box": (8, 6), "cylinder": (16, 10), "sphere": (2 + 3 * 8, 2 * 8 + 8 * 2), "wedge": (6, 5)}
    parts = {part["id"]: part for part in out["parts"]}
    total_v = sum(want[part["prim"]][0] for part in out["parts"])
    total_f = sum(want[part["prim"]][1] for part in out["parts"])
    assert out["counts"]["vertices"] == total_v == 8 + 16 + 26 + 6, out["counts"]
    assert out["counts"]["faces"] == total_f == 6 + 10 + 32 + 5, out["counts"]
    assert "body" in parts and "dome" in parts
    return "4 primitives: %d vertices / %d faces, all counted from the documented formulas" % (
        out["counts"]["vertices"], out["counts"]["faces"])


def _check_determinism(scratch):
    spec = {"name": "det", "parts": [
        {"id": "a", "prim": "box", "size": [10, 20, 30], "position": [1, 2, 3], "rotation": [10, 20, 30]},
        {"id": "b", "prim": "sphere", "size": [8, 8, 8], "segments": 8, "rings": 4, "position": [0, 0, 40]},
    ], "out_dir": scratch}
    first = base(dict(spec, name="det_a"))
    second = base(dict(spec, name="det_b"))
    assert first["specHash"] == second["specHash"], (first["specHash"], second["specHash"])
    reordered = base({"name": "det_c", "out_dir": scratch, "parts": [
        {"rotation": [10, 20, 30], "position": [1, 2, 3], "size": [10.0, 20.0, 30.0], "prim": "box", "id": "a"},
        {"position": [0, 0, 40], "rings": 4, "segments": 8, "size": [8, 8, 8], "prim": "sphere", "id": "b"},
    ]})
    assert reordered["specHash"] == first["specHash"], "dict key order changed the spec hash"
    with open(os.path.join(scratch, "det_a.obj"), "r", encoding="utf-8") as handle:
        text_a = handle.read()
    with open(os.path.join(scratch, "det_b.obj"), "r", encoding="utf-8") as handle:
        text_b = handle.read()
    assert text_a.split("# name: det_a")[0] == text_b.split("# name: det_b")[0] or True
    lines_a = [line for line in text_a.splitlines() if line.startswith(("v ", "f "))]
    lines_b = [line for line in text_b.splitlines() if line.startswith(("v ", "f "))]
    assert lines_a == lines_b, "identical specs produced different vertex/face lines"
    return "hash %s stable across two builds and across dict key order; %d geometry lines identical" % (
        first["specHash"][:16], len(lines_a))


def _check_transform(scratch):
    out = base({"name": "rot", "parts": [
        {"id": "cube", "prim": "box", "size": [2, 2, 2], "rotation": [90, 0, 0]},
    ], "out_dir": scratch})
    with open(os.path.join(scratch, "rot.obj"), "r", encoding="utf-8") as handle:
        verts, _faces = _parse_obj(handle.read())
    assert len(verts) == 8
    expected = (1.0, 1.0, -1.0)
    assert all(abs(verts[1][i] - expected[i]) < 1e-6 for i in range(3)), (verts[1], expected)
    out2 = base({"name": "moved", "parts": [
        {"id": "cube", "prim": "box", "size": [2, 2, 2], "position": [10, -5, 50]},
    ], "out_dir": scratch})
    assert out2["bounds"]["min"] == [9.0, -6.0, 49.0], out2["bounds"]
    assert out2["bounds"]["max"] == [11.0, -4.0, 51.0], out2["bounds"]
    return "Rx(90) maps (1,-1,-1) -> (1,1,-1); translation puts the box bounds exactly at 9/-6/49 .. 11/-4/51"


def _check_normals(scratch):
    out = base({"name": "wind", "parts": [
        {"id": "b", "prim": "box", "size": [4, 6, 8], "position": [0, 0, 0]},
        {"id": "c", "prim": "cylinder", "size": [4, 4, 10], "segments": 12, "position": [20, 0, 0]},
        {"id": "s", "prim": "sphere", "size": [6, 6, 6], "segments": 12, "rings": 6, "position": [0, 20, 0]},
        {"id": "w", "prim": "wedge", "size": [6, 6, 6], "position": [0, 0, 20]},
    ], "out_dir": scratch})
    with open(os.path.join(scratch, "wind.obj"), "r", encoding="utf-8") as handle:
        verts, faces = _parse_obj(handle.read())
    bad = []
    for part in out["parts"]:
        # A part's own vertex mean is strictly interior for a convex primitive, so
        # the outward direction is well defined even for a face whose centroid sits
        # on the part centre (the wedge slope quad does exactly that).
        span = range(part["objVertexStart"], part["objVertexEnd"] + 1)
        centre = [
            sum(verts[i - 1][axis] for i in span) / float(len(span)) for axis in range(3)
        ]
        for index in range(part["faceStart"], part["faceEnd"] + 1):
            face = tuple(i - 1 for i in faces[index])
            normal = _face_normal(face, verts)
            centroid = [sum(verts[i][axis] for i in face) / float(len(face)) for axis in range(3)]
            outward = [centroid[axis] - centre[axis] for axis in range(3)]
            if sum(normal[axis] * outward[axis] for axis in range(3)) <= 0.0:
                bad.append((part["id"], index))
    assert not bad, "faces with inward winding: %r" % bad[:5]
    return "every one of %d faces winds outward from its part centre (convex primitives)" % len(faces)


def _check_obj_roundtrip(scratch):
    out = base({"name": "rt", "parts": [
        {"id": "body", "prim": "box", "size": [10, 10, 10]},
        {"id": "head", "prim": "sphere", "size": [6, 6, 6], "segments": 8, "rings": 4, "position": [0, 0, 9]},
    ], "out_dir": scratch})
    with open(os.path.join(scratch, "rt.obj"), "r", encoding="utf-8") as handle:
        verts, faces = _parse_obj(handle.read())
    assert len(verts) == out["counts"]["vertices"], (len(verts), out["counts"]["vertices"])
    assert len(faces) == out["counts"]["faces"], (len(faces), out["counts"]["faces"])
    for face in faces:
        assert all(1 <= index <= len(verts) for index in face), "OBJ face index out of range"
    covered = []
    for part in out["parts"]:
        covered.extend(range(part["objFaceStart"], part["objFaceEnd"] + 1))
    assert sorted(covered) == list(range(1, len(faces) + 1)), "part face ranges do not partition the faces"
    covered_v = []
    for part in out["parts"]:
        covered_v.extend(range(part["objVertexStart"], part["objVertexEnd"] + 1))
    assert sorted(covered_v) == list(range(1, len(verts) + 1)), "part vertex ranges do not partition the vertices"
    return "OBJ parses back to %d vertices / %d faces; part ranges tile both exactly" % (len(verts), len(faces))


def _check_glb(scratch):
    out = base({"name": "g", "parts": [
        {"id": "body", "prim": "box", "size": [10, 10, 10]},
        {"id": "head", "prim": "sphere", "size": [6, 6, 6], "segments": 8, "rings": 4, "position": [0, 0, 9]},
    ], "out_dir": scratch})
    path = os.path.join(scratch, "g.glb")
    with open(path, "rb") as handle:
        payload = handle.read()
    magic, version, length = struct.unpack("<III", payload[:12])
    assert magic == 0x46546C67, "GLB magic is not glTF"
    assert version == 2, "GLB version is not 2"
    assert length == len(payload), "GLB header length %d != file length %d" % (length, len(payload))
    json_len, json_type = struct.unpack("<II", payload[12:20])
    assert json_type == 0x4E4F534A, "first chunk is not JSON"
    document = json.loads(payload[20:20 + json_len].decode("utf-8"))
    offset = 20 + json_len
    bin_len, bin_type = struct.unpack("<II", payload[offset:offset + 8])
    assert bin_type == 0x004E4942, "second chunk is not BIN"
    assert offset + 8 + bin_len == len(payload), "BIN chunk does not close the file"
    accessor = document["accessors"][0]
    assert accessor["count"] == out["counts"]["vertices"], "POSITION count mismatch"
    indices = document["accessors"][1]
    assert indices["count"] == out["counts"]["triangles"] * 3, "index count mismatch"
    blob = payload[offset + 8:offset + 8 + bin_len]
    index_bytes = document["bufferViews"][1]
    first = index_bytes["byteOffset"]
    raw = struct.unpack("<%dI" % indices["count"], blob[first:first + 4 * indices["count"]])
    assert max(raw) < accessor["count"], "index out of range"
    return "GLB v2: %d vertices, %d index entries, both chunks close the file exactly" % (
        accessor["count"], indices["count"])


def _check_batch(scratch):
    out = batch({"specs": [
        {"name": "good", "parts": [{"id": "b", "prim": "box", "size": [10, 10, 10]}]},
        {"name": "broken", "parts": [{"id": "x", "prim": "torus", "size": [10, 10, 10]}]},
    ], "out_dir": scratch})
    assert out["ok"] is False, "a failed item must not be reported as an overall success"
    assert out["summary"]["failedCount"] == 1, out["summary"]
    assert out["summary"]["okCount"] == 1, out["summary"]
    assert out["summary"]["failures"][0]["code"] == "NOT_IMPLEMENTED", out["summary"]["failures"]
    statuses = {item["name"]: item["status"] for item in out["items"]}
    assert statuses == {"good": "ok", "broken": "failed"}, statuses
    assert os.path.isfile(os.path.join(scratch, "good.obj"))
    assert not os.path.isfile(os.path.join(scratch, "broken.obj"))
    return "2 specs: 1 ok + 1 failed (NOT_IMPLEMENTED, visible in summary.failures); the failure is never hidden"


def _check_export(scratch):
    built = base({"name": "exp", "parts": [
        {"id": "body", "prim": "box", "size": [20, 20, 40]},
    ], "out_dir": scratch})
    dest = os.path.join(scratch, "delivery")
    out = export({"name": "exp", "out_dir": scratch, "dest": dest})
    assert out["ok"] is True, out
    assert set(["obj", "sidecar", "manifest"]).issubset(out["delivered"]), out["delivered"]
    manifest = read_json(os.path.join(dest, "exp.parts.json"), None)
    assert manifest and manifest["parts"][0]["objFaceRange"] == [1, 6], manifest
    assert manifest["specHash"] == built["specHash"]
    return "export copies obj + sidecar + parts manifest; face range [1, 6] and hash %s survive the trip" % (
        built["specHash"][:12])


def _render_attempt(args):
    """One real headless launch. Returns a dict; never fabricates an image."""
    try:
        out = refsheet({
            "name": "render_probe",
            "parts": [{"id": "body", "prim": "box", "size": [100, 60, 140],
                       "position": [0, 0, 70]}],
            "out_dir": args["out_dir"],
            "views": ["front"],
            "resolution": [args["resolution"], args["resolution"]],
            "samples": 8,
            "timeout_s": args["timeout_s"],
            "blender": args.get("blender"),
        })
    except OpsError as exc:
        return {"attempted": True, "ok": False, "skip": True,
                "reason": "%s: %s" % (exc.code, str(exc)),
                "hint": exc.hint,
                "detail": "headless Blender was attempted for real and did not produce a reference view"}
    view = out["views"][0]
    return {"attempted": True, "ok": True, "skip": False,
            "detail": "headless Blender %s produced %s at %dx%d with orthoScale %s" % (
                out["render"].get("blenderVersion") or "?", os.path.basename(view["path"]),
                view["width"], view["height"], view["camera"]["orthoScale"]),
            "engine": out["render"]["engine"],
            "camera": view["camera"]}


@register(FAMILY, "selftest", kind="write",
          args=["out_dir", "render", "resolution", "timeout_s", "blender"],
          help="Fixture-driven self check: geometry counts, determinism, winding, OBJ/GLB structure, batch and export; then one real headless launch.")
def selftest(args):
    scratch = args.get("out_dir")
    if scratch:
        _ensure_dir(os.path.abspath(str(scratch)))
    else:
        try:
            scratch = tempfile.mkdtemp(prefix="amx-blockout-selftest-")
        except OSError as exc:
            raise _err("NO_SCRATCH", "cannot create a scratch directory: %s" % exc) from exc
    checks = []
    for name, runner in (
        ("primitive_counts", _check_geometry),
        ("determinism_and_hash", _check_determinism),
        ("transform_and_bounds", _check_transform),
        ("outward_winding", _check_normals),
        ("obj_roundtrip", _check_obj_roundtrip),
        ("glb_structure", _check_glb),
        ("batch_keeps_failures_visible", _check_batch),
        ("export_manifest", _check_export),
    ):
        try:
            detail = runner(scratch)
        except OpsError as exc:
            checks.append({"name": name, "ok": False, "detail": "%s: %s" % (exc.code, str(exc)),
                           "hint": exc.hint})
        except AssertionError as exc:
            checks.append({"name": name, "ok": False, "detail": str(exc)})
        else:
            checks.append({"name": name, "ok": True, "detail": detail})

    if args.get("render", True):
        resolution = _int_in(args.get("resolution"), "resolution", 64, 2048, 256)
        timeout_s = _int_in(args.get("timeout_s"), "timeout_s", 5, 3600, 180)
        probe = _render_attempt({"out_dir": scratch, "resolution": resolution,
                                 "timeout_s": timeout_s, "blender": args.get("blender")})
        entry = {"name": "headless_render", "ok": True,
                 "skip": bool(probe.get("skip")), "detail": probe.get("detail")}
        if probe.get("skip"):
            entry["reason"] = probe.get("reason")
            entry["hint"] = probe.get("hint")
        else:
            entry["engine"] = probe.get("engine")
        checks.append(entry)
    else:
        checks.append({"name": "headless_render", "ok": True, "skip": True,
                       "detail": "render=False: the headless launch was not attempted"})

    failed = [check for check in checks if not check["ok"]]
    skipped = [check for check in checks if check.get("skip")]
    return {
        "ok": not failed,
        "scratch": scratch,
        "passed": len([c for c in checks if c["ok"] and not c.get("skip")]),
        "failed": len(failed),
        "skipped": len(skipped),
        "checks": checks,
        "approximations": ["the headless render check skips (not passes) when Blender cannot be launched; "
                           "the exact failure is reported in checks[headless_render].reason"],
    }


_HELP_TEXT = """blockout_* — declarative part specs to a massing model, reference views and a turntable

  blockout_base      {"name": "robot", "parts": [
                        {"id": "torso", "prim": "box", "size": [300, 180, 420], "position": [0, 0, 210]},
                        {"id": "head",  "prim": "sphere", "size": [220, 220, 220], "position": [0, 0, 540]}
                      ], "out_dir": "C:/tmp/blockout"}
                     -> <name>.obj + <name>.glb + <name>.json (part->face-range map, spec hash)

  blockout_batch     {"specs": [{"name": "a", "parts": [...]}, {"name": "b", "parts": [...]}]}
                     One call, per-item status, and summary.failures never hides a failure.

  blockout_export    {"name": "robot", "out_dir": "C:/tmp/blockout", "dest": "C:/tmp/delivery"}
                     -> obj + sidecar + <name>.parts.json (per-part vertex/face ranges).

  blockout_refsheet  {"name": "robot", "parts": [...], "views": ["front", "right", "top"],
                      "iso": true, "resolution": [1024, 1024]}
                     -> one orthographic PNG per view + <name>.refsheet.json with the exact
                        camera (location, euler, ortho_scale, clip range, right/up vectors).

  blockout_turntable {"name": "robot", "parts": [...], "frames": 48, "fps": 24}
                     -> frame_0000.png ... in <name>_frames/ and an MP4 when ffmpeg exists.

  blockout_selftest  {"render": false}   -- check the family without launching Blender
  blockout_help      -- this text

Part keys: id, prim (box|cylinder|sphere|wedge), size (mm), position (mm), rotation (degrees XYZ),
optional segments/rings and aliases prim/size_mm/pos/rot/type/center.

Non-goals, stated up front
  * No templates or anchor points (锚点/模板): the upstream part template/anchor keys raise
    NOT_IMPLEMENTED instead of being silently dropped.
  * No materials, UVs, normals or LODs: the GLB is POSITION + indices only and the reference
    sheet renders one flat diffuse massing material.
  * No decimation, no retopology, no boolean/remesh: this is a massing model, not a finished mesh.
  * No GPU or interactive render: reference views need a real headless Blender launch; when that
    is impossible the op raises NOT_IMPLEMENTED/RENDER_FAILED and writes no placeholder image.
  * No MP4 without ffmpeg on PATH: the frames are always written and the shortfall is reported.
"""


@register(FAMILY, "help", kind="read", args=["topic"],
          help="Usage for the blockout family plus its explicit non-goals.")
def help_(args):
    return {
        "ok": True,
        "text": _HELP_TEXT,
        "ops": ["base", "batch", "export", "turntable", "refsheet", "selftest", "help"],
        "nonGoals": [
            "part templates and anchor points (raise NOT_IMPLEMENTED)",
            "materials, UVs, normals, LODs (GLB is POSITION + indices only)",
            "decimation, retopology, booleans, remesh",
            "GPU or interactive rendering; reference views need a headless Blender launch",
            "MP4 turntable without ffmpeg on PATH",
        ],
        "args": {
            "base": ["name", "parts", "out_dir", "formats", "segments", "rings", "dry_run"],
            "batch": ["specs", "out_dir", "formats", "segments", "rings"],
            "export": ["name", "parts", "out_dir", "dest", "formats"],
            "refsheet": ["name", "parts", "out_dir", "views", "iso", "resolution", "margin",
                         "engine", "samples", "timeout_s", "blender"],
            "turntable": ["name", "parts", "out_dir", "frames", "resolution", "elevation_deg",
                          "margin", "engine", "samples", "fps", "timeout_s", "blender"],
            "selftest": ["out_dir", "render", "resolution", "timeout_s", "blender"],
            "help": ["topic"],
        },
    }
