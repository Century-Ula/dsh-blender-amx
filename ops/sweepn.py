"""sweep_* — deterministic swept-surface construction (bpy-free, pure python).

A sweep is declared, never guessed. Every station carries a position and a 2-D
profile; the frame comes from one stated rule, and the same spec always yields
the same vertices and the same specHash.

Family contract:

    sweep_analyze   report closure / winding / perimeter / centroid / twist, touch nothing
    sweep_build     tessellate, cap, validate, write .obj/.ply/.glb + a JSON sidecar
    sweep_selftest  prove the analytic cylinder and the planar loft locally
    sweep_help      usage and non-goals

Non-goals: no bpy objects, no booleans, no UVs, no subdivision, no G2 blending.
Anything this module cannot do honestly is reported as an approximation or
refused with `NOT_IMPLEMENTED`.
"""

import hashlib
import json
import math
import os
import struct

from ._util import write_json
from .errors import OpsError
from .registry import register

PRECISION = 9
FULL_PAIR_LIMIT = 4000
SAMPLE_FACES = 400

APPROXIMATIONS = [
    "caps are fan triangulated from ring vertex 0; that is exact for convex or star-shaped "
    "sections and a non-convex cap is reported as a fan, not detected",
    "self-intersection is an AABB face-pair proxy, not an exact triangle-triangle test",
    "thickness is a proxy: twice the smallest vertex-to-centroid distance of a station",
    "coordinates are rounded to %d decimals before hashing and writing" % PRECISION,
]

NON_GOALS = [
    "no bpy objects or scene edits (this family is data-only)",
    "no booleans, subdivisions, bevelling or G2 blending between stations",
    "no UV unwrap",
    "caps are fans, not a constrained triangulation",
]


# --------------------------------------------------------------------------- scalars

def _r(value, digits=PRECISION):
    out = round(float(value) + 0.0, digits)
    return 0.0 if out == 0.0 else out


def _num(value, what):
    try:
        return float(value)
    except (TypeError, ValueError):
        raise OpsError("BAD_ARGS", "%s must be a number, got %r" % (what, value))


def _vec3(value, what):
    if not isinstance(value, (list, tuple)) or len(value) < 3:
        raise OpsError("BAD_ARGS", "%s must be [x, y, z]" % what)
    return (_num(value[0], what), _num(value[1], what), _num(value[2], what))


def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _add(a, b):
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _mul(a, k):
    return (a[0] * k, a[1] * k, a[2] * k)


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _norm(a):
    return math.sqrt(_dot(a, a))


def _unit(a, what):
    length = _norm(a)
    if length < 1e-12:
        raise OpsError("STATION_DEGENERATE", "%s has zero length" % what,
                       hint="two stations coincide, so the sweep direction is undefined")
    return (a[0] / length, a[1] / length, a[2] / length)


def _centroid(points):
    count = float(len(points))
    return (
        sum(point[0] for point in points) / count,
        sum(point[1] for point in points) / count,
        sum(point[2] for point in points) / count,
    )


def _wrap(angle):
    while angle <= -math.pi:
        angle += math.tau
    while angle > math.pi:
        angle -= math.tau
    return angle


# --------------------------------------------------------------------------- spec

def _parse_profile(raw, index):
    if not isinstance(raw, list) or len(raw) < 3:
        raise OpsError(
            "BAD_ARGS",
            "station %d needs a 'profile' with at least 3 points" % index,
            hint="a profile is a list of [u, v] or [u, v, w] pairs",
        )
    points = []
    for order, point in enumerate(raw):
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            raise OpsError("BAD_ARGS", "station %d point %d must be [u, v] or [u, v, w]" % (index, order))
        u = _num(point[0], "station %d point %d u" % (index, order))
        v = _num(point[1], "station %d point %d v" % (index, order))
        w = _num(point[2], "station %d point %d w" % (index, order)) if len(point) > 2 else 0.0
        points.append((u, v, w))
    return points


def _parse_scale(raw, index):
    if raw is None:
        return (1.0, 1.0)
    if isinstance(raw, (list, tuple)):
        if not raw:
            return (1.0, 1.0)
        sx = _num(raw[0], "station %d scale" % index)
        sy = _num(raw[1], "station %d scale" % index) if len(raw) > 1 else sx
        return (sx, sy)
    value = _num(raw, "station %d scale" % index)
    return (value, value)


def _parse_stations(args):
    raw = args.get("stations")
    if not isinstance(raw, list):
        raise OpsError(
            "BAD_ARGS",
            "'stations' must be a list of {pos, profile} objects",
            hint="sweep needs at least two stations; see sweep_help",
        )
    if len(raw) < 2:
        raise OpsError("BAD_ARGS", "'stations' needs at least 2 entries, got %d" % len(raw),
                       hint="one station gives no sweep direction")
    stations = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise OpsError("BAD_ARGS", "station %d must be an object with pos/profile" % index)
        profile = _parse_profile(item.get("profile"), index)
        pos = item.get("pos")
        pos = [0.0, 0.0, float(index)] if pos is None else _vec3(pos, "station %d pos" % index)
        sx, sy = _parse_scale(item.get("scale"), index)
        rotate = _num(item.get("rotate") or 0.0, "station %d rotate" % index)
        normal = item.get("normal")
        if normal is not None:
            normal = _unit(_vec3(normal, "station %d normal" % index), "station %d normal" % index)
        stations.append(
            {
                "index": index,
                "pos": pos,
                "profile": profile,
                "scale": (sx, sy),
                "rotate": rotate,
                "normal": normal,
            }
        )
    return stations


def _spec_flags(args):
    frame = str(args.get("frame") or "auto").strip().lower()
    if frame not in ("auto", "plane"):
        raise OpsError("BAD_ARGS", "frame must be 'auto' or 'plane', got %r" % frame)
    return {
        "closed": bool(args.get("closed", True)),
        "cap": bool(args.get("cap", True)),
        "resample": bool(args.get("resample", False)),
        "count": args.get("count"),
        "frame": frame,
    }


def _target_count(counts, flags):
    distinct = sorted(set(counts))
    target = flags["count"]
    if target is not None:
        target = int(_num(target, "count"))
        if target < 3:
            raise OpsError("BAD_ARGS", "'count' must be at least 3, got %d" % target)
    if len(distinct) == 1 and (target is None or target == distinct[0]):
        return distinct[0], False
    if target is None:
        target = max(counts)
    if not flags["resample"]:
        if len(distinct) > 1:
            detail = "station profiles have %d different point counts (%s)" % (
                len(distinct), ", ".join(str(item) for item in distinct))
        else:
            detail = "every profile has %d points but count=%d" % (distinct[0], target)
        raise OpsError(
            "PROFILE_MISMATCH",
            detail + " and resample is off, so the sweep cannot tessellate",
            hint="set resample=true, or give every profile the same number of points",
            counts=distinct,
        )
    return target, True


# --------------------------------------------------------------------------- frames

def _tangents(positions):
    count = len(positions)
    out = []
    for index in range(count):
        if index == 0:
            delta = _sub(positions[1], positions[0])
        elif index == count - 1:
            delta = _sub(positions[count - 1], positions[count - 2])
        else:
            delta = _sub(positions[index + 1], positions[index - 1])
        if _norm(delta) < 1e-12:
            raise OpsError(
                "STATION_DEGENERATE",
                "stations %d and its neighbour share a position" % index,
                hint="give every station a distinct position; the sweep direction is undefined otherwise",
                index=index,
            )
        out.append(_unit(delta, "tangent at station %d" % index))
    return out


def _frame_of(normal):
    """One stated rule: reference Z, falling back to Y, side = ref x normal."""
    reference = (0.0, 0.0, 1.0)
    if abs(_dot(normal, reference)) > 0.999:
        reference = (0.0, 1.0, 0.0)
    side = _unit(_cross(reference, normal), "frame side")
    return side, _cross(normal, side)


def _frames(stations, flags):
    if flags["frame"] == "plane":
        normals = [(0.0, 0.0, 1.0)] * len(stations)
    else:
        tangents = None
        normals = []
        for index, station in enumerate(stations):
            if station["normal"] is not None:
                normals.append(station["normal"])
                continue
            if tangents is None:
                tangents = _tangents([item["pos"] for item in stations])
            normals.append(tangents[index])
    out = []
    for normal in normals:
        side, up = _frame_of(normal)
        out.append((side, up, normal))
    return out


def _resample(points, count, closed):
    total_points = len(points)
    if total_points == count:
        return list(points)
    if count < 3:
        raise OpsError("BAD_ARGS", "resample target must be at least 3, got %d" % count)
    span = total_points if closed else total_points - 1
    lengths = []
    total = 0.0
    for index in range(span):
        a = points[index]
        b = points[(index + 1) % total_points]
        length = _norm(_sub(a, b))
        lengths.append(length)
        total += length
    if total < 1e-12:
        raise OpsError("PROFILE_DEGENERATE", "a station profile has zero perimeter and cannot be resampled")
    out = []
    divisor = float(count) if closed else float(count - 1)
    for step in range(count):
        distance = total * (step / divisor)
        travelled = 0.0
        placed = None
        for index, length in enumerate(lengths):
            if travelled + length >= distance - 1e-15:
                ratio = 0.0 if length < 1e-15 else (distance - travelled) / length
                a = points[index]
                b = points[(index + 1) % total_points]
                placed = (
                    a[0] + (b[0] - a[0]) * ratio,
                    a[1] + (b[1] - a[1]) * ratio,
                    a[2] + (b[2] - a[2]) * ratio,
                )
                break
            travelled += length
        out.append(points[-1] if placed is None else placed)
    return out


def _placed_points(stations, frames, target, closed):
    rings = []
    for station, frame in zip(stations, frames):
        side, up, normal = frame
        cos_r = math.cos(station["rotate"] * math.pi / 180.0)
        sin_r = math.sin(station["rotate"] * math.pi / 180.0)
        su, sv = station["scale"]
        ring = []
        for (u, v, w) in station["profile"]:
            pu = u * su
            pv = v * sv
            ru = pu * cos_r - pv * sin_r
            rv = pu * sin_r + pv * cos_r
            ring.append(_add(station["pos"], _add(_mul(side, ru), _add(_mul(up, rv), _mul(normal, w)))))
        rings.append(ring)
    return [_resample(ring, target, closed) if len(ring) != target else list(ring) for ring in rings]


def _faces(station_count, ring_size, closed, cap):
    faces = []
    quads = 0
    triangles = 0
    span = ring_size if closed else ring_size - 1
    for index in range(station_count - 1):
        base = index * ring_size
        nxt = base + ring_size
        for step in range(span):
            follow = (step + 1) % ring_size
            faces.append((base + step, base + follow, nxt + follow, nxt + step))
            quads += 1
    if closed and cap and station_count >= 2:
        first = 0
        last = (station_count - 1) * ring_size
        for step in range(1, ring_size - 1):
            # the two ends face opposite ways, so the fans are counter-wound
            faces.append((first, first + step + 1, first + step))
            triangles += 1
            faces.append((last, last + step, last + step + 1))
            triangles += 1
    return faces, quads, triangles


# --------------------------------------------------------------------------- geometry checks

def _polygon_area(face, vertices):
    count = len(face)
    nx = ny = nz = 0.0
    for index in range(count):
        a = vertices[face[index]]
        b = vertices[face[(index + 1) % count]]
        nx += (a[1] - b[1]) * (a[2] + b[2])
        ny += (a[2] - b[2]) * (a[0] + b[0])
        nz += (a[0] - b[0]) * (a[1] + b[1])
    return 0.5 * math.sqrt(nx * nx + ny * ny + nz * nz)


def _signed_volume(faces, vertices):
    total = 0.0
    for face in faces:
        a = vertices[face[0]]
        for index in range(1, len(face) - 1):
            b = vertices[face[index]]
            c = vertices[face[index + 1]]
            total += _dot(a, _cross(b, c))
    return total / 6.0


def _edge_report(faces):
    uses = {}
    for face in faces:
        count = len(face)
        for index in range(count):
            a = face[index]
            b = face[(index + 1) % count]
            key = (a, b) if a < b else (b, a)
            uses[key] = uses.get(key, 0) + 1
    boundary = 0
    non_manifold = 0
    for value in uses.values():
        if value == 1:
            boundary += 1
        elif value > 2:
            non_manifold += 1
    return boundary, non_manifold, len(uses)


def _aabb(face, vertices):
    xs = [vertices[index][0] for index in face]
    ys = [vertices[index][1] for index in face]
    zs = [vertices[index][2] for index in face]
    return (min(xs), min(ys), min(zs), max(xs), max(ys), max(zs))


def _aabb_overlap(left, right):
    return not (
        left[3] < right[0] - 1e-12
        or right[3] < left[0] - 1e-12
        or left[4] < right[1] - 1e-12
        or right[4] < left[1] - 1e-12
        or left[5] < right[2] - 1e-12
        or right[5] < left[2] - 1e-12
    )


def _self_intersection(faces, vertices):
    count = len(faces)
    if count < 2:
        return {"method": "aabb-pair", "sampled": False, "facesChecked": 0, "candidates": 0,
                "note": "too few faces to compare"}
    boxes = [_aabb(face, vertices) for face in faces]
    members = [frozenset(face) for face in faces]
    if count <= FULL_PAIR_LIMIT:
        checked = 0
        candidates = 0
        for i in range(count):
            for j in range(i + 1, count):
                if not members[i].isdisjoint(members[j]):
                    continue
                checked += 1
                if _aabb_overlap(boxes[i], boxes[j]):
                    candidates += 1
        return {
            "method": "aabb-pair",
            "sampled": False,
            "facesChecked": checked,
            "candidates": candidates,
            "note": "AABB overlap is a conservative proxy; candidates are not proven intersections",
        }
    step = max(1, count // SAMPLE_FACES)
    subset = list(range(0, count, step))
    checked = 0
    candidates = 0
    for i in subset:
        for j in range(count):
            if j == i or not members[i].isdisjoint(members[j]):
                continue
            checked += 1
            if _aabb_overlap(boxes[i], boxes[j]):
                candidates += 1
    return {
        "method": "aabb-pair-sampled",
        "sampled": True,
        "sampleFaces": len(subset),
        "facesChecked": checked,
        "candidates": candidates,
        "note": "sampled subset of %d faces; AABB proxy only" % len(subset),
    }


def _thickness(rings):
    thinnest = None
    thinnest_index = None
    for index, ring in enumerate(rings):
        centre = _centroid(ring)
        nearest = min(_norm(_sub(point, centre)) for point in ring)
        value = 2.0 * nearest
        if thinnest is None or value < thinnest:
            thinnest = value
            thinnest_index = index
    return {"proxy": _r(thinnest or 0.0), "station": thinnest_index,
            "note": "twice the smallest vertex-to-centroid distance; a proxy, not a wall thickness"}


# --------------------------------------------------------------------------- writers

def _format_float(value):
    text = "%.*f" % (PRECISION, float(value))
    if text.startswith("-") and text[1:].strip("0.") == "":
        text = text[1:]
    if "." in text:
        text = text.rstrip("0")
        if text.endswith("."):
            text += "0"
    return text


def _write_text(path, text, binary=False):
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    if binary:
        with open(path, "wb") as handle:
            handle.write(text)
    else:
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)


def _obj_text(vertices, faces, spec_hash):
    lines = ["# dsh-blender-amx sweep", "# specHash %s" % spec_hash]
    for (x, y, z) in vertices:
        lines.append("v %s %s %s" % (_format_float(x), _format_float(y), _format_float(z)))
    for face in faces:
        lines.append("f %s" % " ".join(str(index + 1) for index in face))
    return "\n".join(lines) + "\n"


def _triangles(faces):
    out = []
    for face in faces:
        for index in range(1, len(face) - 1):
            out.append((face[0], face[index], face[index + 1]))
    return out


def _ply_text(vertices, triangles, spec_hash):
    lines = [
        "ply",
        "format ascii 1.0",
        "comment dsh-blender-amx sweep",
        "comment specHash %s" % spec_hash,
        "element vertex %d" % len(vertices),
        "property float x",
        "property float y",
        "property float z",
        "element face %d" % len(triangles),
        "property list uchar int vertex_indices",
        "end_header",
    ]
    for (x, y, z) in vertices:
        lines.append("%s %s %s" % (_format_float(x), _format_float(y), _format_float(z)))
    for (a, b, c) in triangles:
        lines.append("3 %d %d %d" % (a, b, c))
    return "\n".join(lines) + "\n"


def _f32(value):
    return struct.unpack("<f", struct.pack("<f", float(value)))[0]


def _glb_bytes(vertices, triangles, spec_hash):
    positions = bytearray()
    low = [float("inf"), float("inf"), float("inf")]
    high = [float("-inf"), float("-inf"), float("-inf")]
    for (x, y, z) in vertices:
        triple = (_f32(x), _f32(y), _f32(z))
        positions += struct.pack("<3f", *triple)
        for axis in range(3):
            low[axis] = min(low[axis], triple[axis])
            high[axis] = max(high[axis], triple[axis])
    indices = bytearray()
    for (a, b, c) in triangles:
        indices += struct.pack("<3I", a, b, c)
    blob = bytes(positions) + bytes(indices)
    blob += b"\x00" * ((-len(blob)) % 4)
    payload = {
        "asset": {"version": "2.0", "generator": "dsh-blender-amx sweep"},
        "extras": {"specHash": spec_hash},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0, "name": "sweep"}],
        "meshes": [{"name": "sweep", "primitives": [{"attributes": {"POSITION": 0}, "indices": 1, "mode": 4}]}],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": len(vertices),
                "type": "VEC3",
                "min": [_r(item) for item in low],
                "max": [_r(item) for item in high],
            },
            {"bufferView": 1, "componentType": 5125, "count": len(triangles) * 3, "type": "SCALAR"},
        ],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(positions), "target": 34962},
            {"buffer": 0, "byteOffset": len(positions), "byteLength": len(indices), "target": 34963},
        ],
        "buffers": [{"byteLength": len(blob)}],
    }
    chunk = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    chunk += b" " * ((-len(chunk)) % 4)
    total = 12 + 8 + len(chunk) + 8 + len(blob)
    out = bytearray()
    out += struct.pack("<III", 0x46546C67, 2, total)
    out += struct.pack("<II", len(chunk), 0x4E4F534A)
    out += chunk
    out += struct.pack("<II", len(blob), 0x004E4942)
    out += blob
    return bytes(out)


# --------------------------------------------------------------------------- assembly

def _spec_payload(stations, flags, target):
    return {
        "frame": flags["frame"],
        "closed": flags["closed"],
        "cap": flags["cap"],
        "resample": flags["resample"],
        "count": target,
        "stations": [
            {
                "pos": [_r(value) for value in station["pos"]],
                "scale": [_r(station["scale"][0]), _r(station["scale"][1])],
                "rotate": _r(station["rotate"]),
                "normal": [_r(value) for value in station["normal"]] if station["normal"] else None,
                "profile": [[_r(u), _r(v), _r(w)] for (u, v, w) in station["profile"]],
            }
            for station in stations
        ],
    }


def _canonical(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _geometry(args):
    stations = _parse_stations(args)
    flags = _spec_flags(args)
    counts = [len(station["profile"]) for station in stations]
    target, resampled = _target_count(counts, flags)
    frames = _frames(stations, flags)
    rings = _placed_points(stations, frames, target, flags["closed"])
    vertices = [point for ring in rings for point in ring]
    faces, quads, triangles = _faces(len(rings), target, flags["closed"], flags["cap"])
    sealed = flags["closed"] and flags["cap"]
    volume = _signed_volume(faces, vertices) if sealed else None
    flipped = False
    if volume is not None and volume < 0.0:
        faces = [tuple(reversed(face)) for face in faces]
        volume = -volume
        flipped = True
    boundary, non_manifold, unique_edges = _edge_report(faces)
    degenerate = sum(1 for face in faces if _polygon_area(face, vertices) < 1e-12)
    return {
        "stations": stations,
        "flags": flags,
        "counts": counts,
        "target": target,
        "resampled": resampled,
        "frames": frames,
        "rings": rings,
        "vertices": vertices,
        "faces": faces,
        "quads": quads,
        "triangles": triangles,
        "volume": volume,
        "flipped": flipped,
        "boundary": boundary,
        "non_manifold": non_manifold,
        "unique_edges": unique_edges,
        "degenerate": degenerate,
    }


def _bounds(vertices):
    if not vertices:
        return {"min": [0.0, 0.0, 0.0], "max": [0.0, 0.0, 0.0]}
    low = [min(point[axis] for point in vertices) for axis in range(3)]
    high = [max(point[axis] for point in vertices) for axis in range(3)]
    return {"min": [_r(item) for item in low], "max": [_r(item) for item in high]}


def _vertex_digest(vertices):
    joined = "\n".join(
        "v %s %s %s" % (_format_float(x), _format_float(y), _format_float(z)) for (x, y, z) in vertices
    )
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- ops

@register(
    "sweep",
    "analyze",
    kind="read",
    args=["stations", "closed", "cap", "resample", "count", "frame"],
    help="Report closure, winding, perimeter, centroid and inter-station twist before building anything.",
)
def sweep_analyze(args):
    stations = _parse_stations(args)
    flags = _spec_flags(args)
    counts = [len(station["profile"]) for station in stations]
    problems = []

    target = max(counts)
    resampled = False
    try:
        target, resampled = _target_count(counts, flags)
    except OpsError as exc:
        problems.append({"code": exc.code, "message": exc.message})

    frames = None
    rings = None
    try:
        frames = _frames(stations, flags)
        rings = _placed_points(stations, frames, target, flags["closed"])
    except OpsError as exc:
        problems.append({"code": exc.code, "message": exc.message})

    rows = []
    windings = []
    for index, station in enumerate(stations):
        profile = station["profile"]
        count = len(profile)
        span = count if flags["closed"] else count - 1
        local_perimeter = 0.0
        for step in range(span):
            a = profile[step]
            b = profile[(step + 1) % count]
            local_perimeter += math.sqrt(
                (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2
            )
        signed_area = 0.0
        if flags["closed"]:
            for step in range(count):
                a = profile[step]
                b = profile[(step + 1) % count]
                signed_area += a[0] * b[1] - b[0] * a[1]
            signed_area *= 0.5
        if abs(signed_area) < 1e-12:
            winding = None
        else:
            winding = "ccw" if signed_area > 0.0 else "cw"
        if winding:
            windings.append(winding)
        world_perimeter = None
        world_centroid = None
        if rings is not None:
            ring = rings[index]
            world_perimeter = 0.0
            link = len(ring) if flags["closed"] else len(ring) - 1
            for step in range(link):
                a = ring[step]
                b = ring[(step + 1) % len(ring)]
                world_perimeter += _norm(_sub(a, b))
            world_centroid = [_r(value) for value in _centroid(ring)]
        rows.append(
            {
                "index": index,
                "points": count,
                "pos": [_r(value) for value in station["pos"]],
                "localPerimeter": _r(local_perimeter),
                "worldPerimeter": _r(world_perimeter) if world_perimeter is not None else None,
                "centroid2d": [
                    _r(sum(point[0] for point in profile) / count),
                    _r(sum(point[1] for point in profile) / count),
                ],
                "centroid3d": world_centroid,
                "signedArea": _r(signed_area) if flags["closed"] else None,
                "winding": winding,
                "explicitClose": bool(count > 3 and _norm(_sub(profile[0], profile[-1])) < 1e-9),
            }
        )

    twist = []
    if rings is not None and len(rings) > 1:
        for index in range(len(rings) - 1):
            side_a, up_a, _ = frames[index]
            side_b, up_b, _ = frames[index + 1]
            centre_a = _centroid(rings[index])
            centre_b = _centroid(rings[index + 1])
            deltas = []
            for point_a, point_b in zip(rings[index], rings[index + 1]):
                diff_a = _sub(point_a, centre_a)
                diff_b = _sub(point_b, centre_b)
                angle_a = math.atan2(_dot(diff_a, up_a), _dot(diff_a, side_a))
                angle_b = math.atan2(_dot(diff_b, up_b), _dot(diff_b, side_b))
                deltas.append(_wrap(angle_b - angle_a))
            mean = sum(deltas) / len(deltas)
            spread = max(deltas) - min(deltas)
            twist.append(
                {
                    "from": index,
                    "to": index + 1,
                    "meanTwistDeg": _r(math.degrees(mean)),
                    "spreadDeg": _r(math.degrees(spread)),
                    "uniform": _r(math.degrees(spread)) < 1e-6,
                }
            )

    if len(counts) > 0 and len(set(counts)) > 1 and not resampled:
        problems.append({"code": "PROFILE_MISMATCH", "message": "station point counts differ"})
    if windings and len(set(windings)) > 1:
        problems.append({"code": "WINDING_MIXED", "message": "stations do not all wind the same way"})
    if flags["closed"] and not flags["cap"]:
        problems.append({"code": "OPEN_ENDS", "message": "closed profile with cap=false leaves the two ends open"})
    if not flags["closed"]:
        problems.append({"code": "OPEN_PROFILE", "message": "closed=false sweeps a sheet, not a solid"})

    return {
        "stationCount": len(stations),
        "pointsPerStation": counts,
        "targetPoints": target,
        "resampled": resampled,
        "closed": flags["closed"],
        "cap": flags["cap"],
        "frame": flags["frame"],
        "stations": rows,
        "twist": twist,
        "windingConsistent": bool(windings) and len(set(windings)) == 1,
        "stable": not problems,
        "problems": problems,
        "notes": [
            "twist is measured between consecutive stations in their own frames; "
            "it is only comparable when every station ends up with the same point count",
            "worldPerimeter is measured on the placed ring, localPerimeter on the raw profile",
        ],
    }


@register(
    "sweep",
    "build",
    kind="write",
    args=["stations", "out", "closed", "cap", "resample", "count", "frame", "includeVertices"],
    help="Build a swept mesh from stations, validate it, and write .obj/.ply/.glb plus a JSON sidecar.",
)
def sweep_build(args):
    raw_out = args.get("out")
    if not isinstance(raw_out, str) or not raw_out.strip():
        raise OpsError("BAD_ARGS", "'out' must be a file path",
                       hint="sweep_build writes .obj (always available), .ply or .glb")
    path = os.path.abspath(raw_out.strip())
    extension = os.path.splitext(path)[1].lower()
    if not extension:
        path += ".obj"
        extension = ".obj"
    if extension not in (".obj", ".ply", ".glb"):
        raise OpsError("BAD_ARGS", "unsupported extension %r" % extension,
                       hint="use .obj, .ply or .glb")

    bundle = _geometry(args)
    vertices = bundle["vertices"]
    faces = bundle["faces"]
    spec_hash = hashlib.sha256(_canonical(_spec_payload(bundle["stations"], bundle["flags"], bundle["target"])).encode("utf-8")).hexdigest()

    triangles = _triangles(faces) if extension != ".obj" else []
    if extension == ".obj":
        _write_text(path, _obj_text(vertices, faces, spec_hash))
    elif extension == ".ply":
        _write_text(path, _ply_text(vertices, triangles, spec_hash))
    else:
        _write_text(path, _glb_bytes(vertices, triangles, spec_hash), binary=True)

    validation = {
        "boundaryEdges": bundle["boundary"],
        "nonManifoldEdges": bundle["non_manifold"],
        "degenerateFaces": bundle["degenerate"],
        "selfIntersection": _self_intersection(faces, vertices),
        "thickness": _thickness(bundle["rings"]),
        "sealed": bundle["flags"]["closed"] and bundle["flags"]["cap"],
    }
    validation["ok"] = validation["degenerateFaces"] == 0 and (
        not validation["sealed"] or validation["boundaryEdges"] == 0
    )
    validation["watertight"] = bool(
        validation["sealed"]
        and validation["boundaryEdges"] == 0
        and validation["nonManifoldEdges"] == 0
    )

    result = {
        "out": path,
        "format": extension.lstrip("."),
        "specHash": spec_hash,
        "specHashNote": "specHash covers the geometry spec only; 'out' is excluded, "
                        "so the same shape written to a different path keeps the same hash",
        "stationCount": len(bundle["rings"]),
        "profilePoints": bundle["target"],
        "vertices": len(vertices),
        "faces": len(faces),
        "quads": bundle["quads"],
        "triangles": bundle["triangles"],
        "trianglesIfTriangulated": bundle["quads"] * 2 + bundle["triangles"],
        "closed": bundle["flags"]["closed"],
        "capped": bool(bundle["flags"]["cap"] and bundle["flags"]["closed"]),
        "resampled": bundle["resampled"],
        "orientationFlipped": bundle["flipped"],
        "signedVolume": _r(bundle["volume"]) if bundle["volume"] is not None else None,
        "bounds": _bounds(vertices),
        "vertexDigest": _vertex_digest(vertices),
        "validation": validation,
        "approximations": list(APPROXIMATIONS),
    }

    sidecar = os.path.splitext(path)[0] + ".json"
    payload = {"out": path, "format": result["format"], **{key: value for key, value in result.items() if key != "out"}}
    if args.get("includeVertices"):
        payload["vertexList"] = [[_r(x), _r(y), _r(z)] for (x, y, z) in vertices]
        result["vertexList"] = payload["vertexList"]
    write_json(sidecar, payload)
    result["sidecar"] = sidecar
    return result


def _scratch_dir():
    import tempfile

    try:
        return tempfile.mkdtemp(prefix="bc-sweep-")
    except OSError as exc:
        raise OpsError("NO_SCRATCH", "no writable directory for sweep selftest fixtures", hint=str(exc))


def _circle_profile(radius, segments):
    return [
        [radius * math.cos(math.tau * index / segments), radius * math.sin(math.tau * index / segments)]
        for index in range(segments)
    ]


@register("sweep", "selftest", kind="read", args=[], help="Prove the analytic cylinder and the planar loft locally.")
def sweep_selftest(_args):
    import shutil

    root = _scratch_dir()
    cases = []

    def case(name, ok, detail=""):
        cases.append({"name": name, "ok": bool(ok), "detail": detail})

    stations = [
        {"pos": [0.0, 0.0, 5.5 * index / 11.0], "profile": _circle_profile(2.0, 16)}
        for index in range(12)
    ]
    first_path = os.path.join(root, "cylinder-a.obj")
    second_path = os.path.join(root, "cylinder-b.obj")
    try:
        first = sweep_build({"stations": stations, "out": first_path, "includeVertices": True})
        second = sweep_build({"stations": stations, "out": second_path})
        case("cylinder-vertices", first["vertices"] == 192, str(first["vertices"]))
        case("cylinder-faces", first["faces"] == 204 and first["quads"] == 176 and first["triangles"] == 28,
             "%d faces = %d quads + %d tris" % (first["faces"], first["quads"], first["triangles"]))
        worst = max(abs(math.hypot(x, y) - 2.0) for (x, y, _z) in first["vertexList"])
        case("cylinder-radius", worst < 1e-9, "max radius error %.3e" % worst)
        case("cylinder-sealed", first["validation"]["boundaryEdges"] == 0,
             "boundary edges %d" % first["validation"]["boundaryEdges"])
        case("spec-hash-stable", first["specHash"] == second["specHash"] and first["vertexDigest"] == second["vertexDigest"],
             first["specHash"][:16])

        changed = [dict(stations[0], profile=_circle_profile(3.0, 16))] + stations[1:]
        third = sweep_build({"stations": changed, "out": os.path.join(root, "cylinder-c.obj")})
        case("spec-hash-sensitive", third["specHash"] != first["specHash"], third["specHash"][:16])

        loft = [
            {"pos": [0.0, 0.0, 0.0], "profile": [[-1.0, -1.0], [1.0, -1.0], [1.0, 1.0], [-1.0, 1.0]]},
            {"pos": [0.0, 0.0, 2.0], "profile": [[-1.5, -1.5], [1.5, -1.5], [1.5, 1.5], [-1.5, 1.5]]},
        ]
        lofted = sweep_build({"stations": loft, "out": os.path.join(root, "loft.obj")})
        case("planar-loft", lofted["vertices"] == 8 and lofted["faces"] == 8,
             "%d verts / %d faces" % (lofted["vertices"], lofted["faces"]))

        mixed = [
            {"pos": [0.0, 0.0, 0.0], "profile": _circle_profile(1.0, 8)},
            {"pos": [0.0, 0.0, 1.0], "profile": _circle_profile(1.0, 6)},
        ]
        refused = None
        try:
            sweep_build({"stations": mixed, "out": os.path.join(root, "mixed.obj")})
        except OpsError as exc:
            refused = exc.code
        case("mismatch-refused", refused == "PROFILE_MISMATCH", str(refused))

        tolerant = sweep_build({"stations": mixed, "out": os.path.join(root, "mixed.obj"), "resample": True})
        case("mismatch-resampled", tolerant["profilePoints"] == 8 and tolerant["resampled"] is True,
             "target %d" % tolerant["profilePoints"])

        with open(first_path, "r", encoding="utf-8") as handle:
            obj_lines = [line for line in handle if line.startswith("v ")]
        case("obj-roundtrip", len(obj_lines) == 192, "%d v lines" % len(obj_lines))

        glb_path = os.path.join(root, "cylinder.glb")
        sweep_build({"stations": stations, "out": glb_path})
        with open(glb_path, "rb") as handle:
            blob = handle.read()
        magic = struct.unpack("<I", blob[:4])[0] if len(blob) >= 12 else 0
        case("glb-roundtrip", magic == 0x46546C67 and struct.unpack("<I", blob[8:12])[0] == len(blob),
             "%d bytes" % len(blob))
    finally:
        shutil.rmtree(root, ignore_errors=True)

    return {"ok": all(item["ok"] for item in cases), "cases": cases, "approximations": list(APPROXIMATIONS)}


@register("sweep", "help", kind="read", args=[], help="How sweep is meant to be used, and what it refuses.")
def sweep_help(_args):
    return {
        "text": (
            "sweep — deterministic swept surfaces from a declared spec\n"
            "  sweep_analyze   closure / winding / perimeter / centroid / twist, no side effects\n"
            "  sweep_build     tessellate, cap, validate, write .obj|.ply|.glb + a JSON sidecar\n"
            "  sweep_selftest  analytic cylinder + planar loft, locally\n"
            "  sweep_help      this text\n"
            "\n"
            "spec: stations = [ {pos:[x,y,z], profile:[[u,v],...], scale:1.0|[su,sv],\n"
            "                    rotate: degrees, normal:[nx,ny,nz]} , ... ]\n"
            "      closed (default true)  cap (default true)  resample (default false)  count\n"
            "      frame: auto (tangent) | plane (every station faces +Z)\n"
            "\n"
            "The frame is one stated rule: reference Z, falling back to Y when the tangent is\n"
            "nearly parallel to Z, then side = reference x normal and up = normal x side.\n"
            "For a +Z tangent that yields exactly the world XY plane.\n"
            "\n"
            "Determinism: coordinates are rounded to 9 decimals, specHash covers the geometry\n"
            "spec only ('out' excluded), and nothing here reads a clock or a random source.\n"
            "\n"
            "Non-goals: " + "; ".join(NON_GOALS) + ".\n"
            "A spec that cannot tessellate honestly (differing profile counts without\n"
            "resample) is refused with PROFILE_MISMATCH, not guessed at.\n"
        ),
        "nonGoals": list(NON_GOALS),
        "approximations": list(APPROXIMATIONS),
    }
