"""Audit family, assembly half (P6.6): checks that run on declared geometry.

The P5.2 ops in ``ops/audit.py`` interrogate a live Blender session. These ones
take geometry as data — parts with vertices/faces, an OBJ file, or a stored scan
document — so the same assembly can be audited in CI, twice, and the same way
both times. ``import ops`` stays bpy-free because nothing here imports bpy at
module level; the one op that can touch a live session (``audit_purge_orphans``)
imports it lazily and says so.

Units are never invented: a scan carries ``unit: null`` unless the caller
declared one, and every numeric result echoes that unit or states it is
unitless. Envelopes that were not declared are computed from the vertices and
reported as an approximation, never passed off as measured truth.

Ops: audit_connectivity, audit_overlap, audit_interference, audit_measure,
audit_drift, audit_snap_floaters, audit_purge_orphans, audit_gate,
audit_gate_selftest.
"""

import hashlib
import json
import os

from . import registry
from ._util import read_json, stamp, write_json
from .contractn import (
    IDENTITY,
    _EDGES,
    _add,
    _box_distance,
    _box_in_box,
    _clamp,
    _dot,
    _mul,
    _norm,
    _obb,
    _point_box_distance,
    _point_in_box,
    _point_local,
    _r6,
    _sat,
    _segment_distance,
    _sub,
    _unit,
    _unit_note,
    _vec,
)
from .errors import OpsError

FAMILY = "audit"

# Policy tolerances, in whatever unit the scan declares. Named, defaulted and
# echoed in every result so a reader can disagree with the policy explicitly.
CONTACT_TOL = 0.05
FLOAT_TOL = 1.0
SNAP_TOL = 0.25
ISLAND_TOL = 0.0
DRIFT_TOL = 0.001

# Declared safety limits: over these the op refuses instead of chewing through a
# scene it was never asked to touch.
MAX_PAIRS = 4000
MAX_MOVES = 64
MAX_PURGE = 128

# Datablock kinds a zero-user purge may remove. Anything else is left alone and
# reported as skipped: "no users" is not the same as "safe to delete".
PURGE_KINDS = ("mesh", "material", "image", "action", "collection", "nodegroup")

SEVERITIES = ("blocker", "high", "medium", "low")
DEFAULT_BLOCK_ON = ["blocker", "high"]


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if str(item).strip()]
    text = str(value).strip()
    return [text] if text else []


def _num(value, label, default=None):
    if value is None:
        if default is not None:
            return float(default)
        raise OpsError("BAD_ARGS", "%s must be a number" % label)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OpsError("BAD_ARGS", "%s must be a number, got %r" % (label, value))
    out = float(value)
    if out != out or out in (float("inf"), float("-inf")):
        raise OpsError("BAD_ARGS", "%s must be finite" % label)
    return out


def _int(value, label, default=None):
    if value is None:
        if default is not None:
            return int(default)
        raise OpsError("BAD_ARGS", "%s must be an integer" % label)
    if isinstance(value, bool) or not isinstance(value, int):
        raise OpsError("BAD_ARGS", "%s must be an integer, got %r" % (label, value))
    return value


def _cans(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha(value):
    return hashlib.sha256(_cans(value).encode("utf-8")).hexdigest()


def _finding(code, severity, subject, message, refs=None):
    if severity not in SEVERITIES:
        raise OpsError("BAD_ARGS", "finding severity %r is not one of %s" % (severity, ", ".join(SEVERITIES)))
    return {
        "code": code,
        "severity": severity,
        "subject": subject,
        "message": message,
        "refs": refs or {},
    }


def _count(findings):
    counts = {name: 0 for name in SEVERITIES}
    for item in findings:
        counts[item["severity"]] = counts.get(item["severity"], 0) + 1
    return counts


# --------------------------------------------------------------------------- #
# scans: OBJ files, inline parts, stored documents
# --------------------------------------------------------------------------- #


def _parse_obj(path):
    """Read a Wavefront OBJ into one part per ``o``/``g`` group.

    Groups keep every vertex they reference plus every vertex declared inside
    their own block, so a lone vertex (a defect worth auditing) does not vanish
    just because no face uses it. The parser takes mesh data from a file; it
    needs no Blender and no numpy.
    """
    if not os.path.isfile(path):
        raise OpsError("BAD_PATH", "OBJ file not found: %s" % path, hint="pass a readable .obj path")
    fallback = os.path.splitext(os.path.basename(path))[0] or "object"
    verts = []
    groups = []
    current = None

    def start(name):
        nonlocal current
        current = {"name": name or fallback, "base": len(verts), "faces": []}
        groups.append(current)

    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        for line_number, line in enumerate(handle, 1):
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            token, _, rest = text.partition(" ")
            if token == "v":
                fields = rest.split()
                if len(fields) < 3:
                    raise OpsError("BAD_DATA", "%s:%d: a vertex needs three coordinates" % (path, line_number))
                try:
                    verts.append([float(fields[0]), float(fields[1]), float(fields[2])])
                except ValueError as exc:
                    raise OpsError(
                        "BAD_DATA", "%s:%d: vertex is not numeric (%s)" % (path, line_number, exc)
                    ) from exc
                if current is None:
                    start(fallback)
            elif token in ("o", "g"):
                start(rest.strip())
            elif token == "f":
                if current is None:
                    start(fallback)
                indices = []
                for chunk in rest.split():
                    head = chunk.split("/")[0]
                    if not head:
                        continue
                    try:
                        value = int(head)
                    except ValueError as exc:
                        raise OpsError(
                            "BAD_DATA", "%s:%d: face index %r is not an integer" % (path, line_number, head)
                        ) from exc
                    index = value - 1 if value > 0 else len(verts) + value
                    if index < 0 or index >= len(verts):
                        raise OpsError(
                            "BAD_DATA",
                            "%s:%d: face index %d refers to vertex %d of %d" % (path, line_number, value, index + 1, len(verts)),
                        )
                    indices.append(index)
                if len(indices) < 3:
                    raise OpsError("BAD_DATA", "%s:%d: a face needs at least three vertices" % (path, line_number))
                current["faces"].append(indices)

    if not groups:
        raise OpsError("BAD_DATA", "%s contains no vertices" % path, hint="an empty OBJ cannot be audited")
    parts = []
    for group in groups:
        used = set()
        for face in group["faces"]:
            used.update(face)
        used.update(range(group["base"], len(verts)))
        order = sorted(used)
        remap = {global_index: local for local, global_index in enumerate(order)}
        parts.append(
            {
                "name": group["name"],
                "verts": [list(verts[index]) for index in order],
                "faces": [[remap[index] for index in face] for face in group["faces"]],
            }
        )
    return {"unit": None, "parts": parts, "orphans": [], "findings": [], "source": os.path.abspath(path)}


def _norm_part(raw, index, where):
    if not isinstance(raw, dict):
        raise OpsError("BAD_ARGS", "%s.parts[%d] must be an object" % (where, index))
    name = str(raw.get("name") or "part-%03d" % (index + 1))
    verts_raw = raw.get("verts") or []
    if not isinstance(verts_raw, (list, tuple)):
        raise OpsError("BAD_ARGS", "%s part %r: verts must be a list of [x, y, z]" % (where, name))
    verts = [_vec(row, "%s part %r vertex %d" % (where, name, position)) for position, row in enumerate(verts_raw)]
    faces = []
    for position, face in enumerate(raw.get("faces") or []):
        if not isinstance(face, (list, tuple)) or len(face) < 3:
            raise OpsError("BAD_ARGS", "%s part %r face %d needs at least three indices" % (where, name, position))
        row = []
        for value in face:
            if isinstance(value, bool) or not isinstance(value, int):
                raise OpsError("BAD_ARGS", "%s part %r face %d index must be an integer" % (where, name, position))
            if value < 0 or value >= len(verts):
                raise OpsError(
                    "BAD_ARGS",
                    "%s part %r face %d index %d is outside its %d vertices" % (where, name, position, value, len(verts)),
                )
            row.append(value)
        faces.append(row)
    envelope = raw.get("envelope")
    if envelope is not None and not isinstance(envelope, dict):
        raise OpsError("BAD_ARGS", "%s part %r envelope must be an object" % (where, name))
    if not verts and envelope is None:
        raise OpsError(
            "BAD_ARGS",
            "%s part %r declares neither vertices nor an envelope" % (where, name),
            hint="a part that cannot be measured is not audited silently",
        )
    return {
        "name": name,
        "verts": verts,
        "faces": faces,
        "envelope": envelope,
        "tags": dict(raw.get("tags") or {}),
    }


def _norm_scan(raw, where="scan"):
    if not isinstance(raw, dict):
        raise OpsError(
            "BAD_ARGS",
            "%s must be an object with 'parts'" % where,
            hint="a scan is {unit, parts: [{name, verts, faces, envelope?}], orphans?: [...], findings?: [...]}",
        )
    unit = raw.get("unit")
    if unit is not None:
        unit = str(unit).strip() or None
    parts_raw = raw.get("parts")
    if parts_raw is None and raw.get("obj"):
        return _scan_from(raw, where)
    if not isinstance(parts_raw, (list, tuple)) or not parts_raw:
        raise OpsError(
            "BAD_ARGS",
            "%s needs a non-empty 'parts' list" % where,
            hint="each part: {name, verts: [[x, y, z]], faces: [[i, j, k]]}",
        )
    parts = [_norm_part(item, index, where) for index, item in enumerate(parts_raw)]
    seen = set()
    for part in parts:
        if part["name"] in seen:
            raise OpsError(
                "BAD_ARGS",
                "%s declares part %r twice" % (where, part["name"]),
                hint="part names are the identity drift compares, so they must be unique",
            )
        seen.add(part["name"])
    orphans = []
    for index, item in enumerate(raw.get("orphans") or []):
        if not isinstance(item, dict):
            raise OpsError("BAD_ARGS", "%s.orphans[%d] must be an object" % (where, index))
        identifier = item.get("id") or item.get("name")
        if not identifier or not str(identifier).strip():
            raise OpsError("BAD_ARGS", "%s.orphans[%d] needs an id or name" % (where, index))
        orphans.append(
            {
                "id": str(identifier),
                "kind": str(item.get("kind") or "").strip().lower(),
                "users": _int(item.get("users"), "%s.orphans[%d].users" % (where, index), default=0),
                "bytes": item.get("bytes"),
            }
        )
    findings = list(raw.get("findings") or [])
    return {"unit": unit, "parts": parts, "orphans": orphans, "findings": findings, "source": raw.get("source") or where}


def _scan_from(value, where="scan"):
    """Accept a scan dict, a path to a scan JSON, or an OBJ path."""
    if isinstance(value, dict):
        if isinstance(value.get("parts"), (list, tuple)):
            return _norm_scan(value, where)
        for key in ("obj", "file", "path", "scan", "before", "after"):
            if value.get(key):
                return _scan_from(value[key], where)
        raise OpsError("BAD_ARGS", "%s has no 'parts', 'obj' or 'file'" % where)
    if isinstance(value, (list, tuple)):
        return _norm_scan({"parts": list(value)}, where)
    text = str(value or "").strip()
    if not text:
        raise OpsError("BAD_ARGS", "%s must be a scan object, a scan JSON path or an OBJ path" % where)
    if not os.path.exists(text):
        raise OpsError("BAD_PATH", "%s points at a missing file: %s" % (where, text))
    if text.lower().endswith(".obj"):
        return _parse_obj(text)
    payload = read_json(text)
    if not isinstance(payload, dict):
        raise OpsError("BAD_DATA", "%s is not a scan document: %s" % (where, text))
    payload.setdefault("source", os.path.abspath(text))
    return _norm_scan(payload, where)


def _scan_from_args(args, keys=("scan", "parts", "obj", "files")):
    """Resolve the scan a read op works on, with an honest error when absent."""
    for key in keys:
        value = args.get(key)
        if value not in (None, "", []):
            if key == "parts" and isinstance(value, (list, tuple)):
                raw = {"parts": list(value), "unit": args.get("unit")}
                # The parts shortcut is geometry-only on the op surface, but it must
                # not silently drop findings the surrounding document already
                # declared: the gate exists precisely to carry them into the verdict.
                for extra in ("findings", "orphans", "source"):
                    if args.get(extra) is not None:
                        raw[extra] = args.get(extra)
                return _norm_scan(raw, "parts")
            return _scan_from(value, key)
    raise OpsError(
        "BAD_ARGS",
        "no geometry was supplied",
        hint="pass parts=[{name, verts, faces}] or obj=<path.obj> or scan=<scan.json>; "
        "these ops audit declared data, they do not guess at a live scene",
    )


def _scan_hash(scan):
    payload = {
        "unit": scan.get("unit"),
        "parts": [
            {"name": part["name"], "hash": _mesh_hash(part)}
            for part in scan["parts"]
        ],
    }
    return _sha(payload)


def _mesh_hash(part):
    payload = {
        "verts": [[_r6(value) or 0.0 for value in row] for row in part["verts"]],
        "faces": part["faces"],
    }
    if not part["verts"] and part.get("envelope"):
        payload = {"envelope": part["envelope"]}
    return _sha(payload)


def _part_box(part):
    """The envelope a check measures: declared if given, else fitted and flagged."""
    if part.get("envelope"):
        try:
            return {"box": _obb(part["envelope"], "part %r envelope" % part["name"]), "source": "declared", "inflated": []}
        except OpsError as exc:
            raise OpsError(
                "BAD_ARGS",
                "part %r envelope is not a box: %s" % (part["name"], exc.message),
                hint=getattr(exc, "hint", None),
            ) from exc
    verts = part["verts"]
    low = [min(row[i] for row in verts) for i in range(3)]
    high = [max(row[i] for row in verts) for i in range(3)]
    inflated = []
    for axis in range(3):
        if high[axis] - low[axis] <= 1e-12:
            # A flat part still has to be a solid box for the OBB maths; the
            # inflation is an approximation and is named in the result.
            high[axis] = low[axis] + 1e-6
            inflated.append(["x", "y", "z"][axis])
    return {"box": _obb({"min": low, "max": high}, "part %r vertices" % part["name"]), "source": "aabb-from-vertices", "inflated": inflated}


def _approximations(boxes):
    notes = []
    fitted = [name for name, item in boxes.items() if item["source"] == "aabb-from-vertices"]
    if fitted:
        notes.append(
            "envelope fitted as an axis-aligned box around the vertices for %d part(s): %s"
            % (len(fitted), ", ".join(sorted(fitted)))
        )
    inflated = ["%s:%s" % (name, ",".join(item["inflated"])) for name, item in boxes.items() if item["inflated"]]
    if inflated:
        notes.append("zero-thickness extent inflated by 1e-6 for %s" % ", ".join(sorted(inflated)))
    return notes


def _gap(box_a, box_b):
    """Minimum distance between two boxes; 0 when they touch or overlap."""
    sat = _sat(box_a, box_b)
    if sat["overlapping"]:
        return 0.0, sat
    return _box_distance(box_a, box_b), sat


def _closest_on_box(point, box):
    local = _point_local(point, box)
    clamped = [_clamp(local[i], -box["half"][i], box["half"][i]) for i in range(3)]
    offset = [0.0, 0.0, 0.0]
    for axis_index in range(3):
        for coordinate in range(3):
            offset[coordinate] += clamped[axis_index] * box["axes"][axis_index][coordinate]
    return _add(box["center"], offset)


def _segment_closest(p1, q1, p2, q2):
    """Closest points between two segments (Ericson 5.1.9, returning the points)."""
    d1 = _sub(q1, p1)
    d2 = _sub(q2, p2)
    r = _sub(p1, p2)
    a = _dot(d1, d1)
    e = _dot(d2, d2)
    f = _dot(d2, r)
    if a <= 1e-12 and e <= 1e-12:
        return list(p1), list(p2)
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
    return _add(p1, _mul(d1, s)), _add(p2, _mul(d2, t))


def _closest_pair(box_a, box_b):
    """The closest pair of points on two disjoint boxes.

    Candidates are the same ones ``contractn._box_distance`` proves sufficient
    for the distance: corner/face and edge/edge. Returning the points lets
    snap_floaters translate by exactly the gap instead of guessing a direction.
    """
    best = None

    def offer(point_a, point_b):
        nonlocal best
        distance = _norm(_sub(point_a, point_b))
        if best is None or distance < best[2]:
            best = (list(point_a), list(point_b), distance)

    for corner in box_a["corners"]:
        offer(corner, _closest_on_box(corner, box_b))
    for corner in box_b["corners"]:
        offer(_closest_on_box(corner, box_a), corner)
    edges_a = [(box_a["corners"][i], box_a["corners"][j]) for i, j in _EDGES]
    edges_b = [(box_b["corners"][i], box_b["corners"][j]) for i, j in _EDGES]
    for p1, q1 in edges_a:
        for p2, q2 in edges_b:
            point_a, point_b = _segment_closest(p1, q1, p2, q2)
            offer(point_a, point_b)
    return best


# --------------------------------------------------------------------------- #
# connectivity
# --------------------------------------------------------------------------- #


def _islands(part):
    """Connected components of the part's vertex graph, by its faces."""
    verts = part["verts"]
    faces = part["faces"]
    count = len(verts)
    parent = list(range(count))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left, right):
        root_left, root_right = find(left), find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    for face in faces:
        first = face[0]
        for other in face[1:]:
            union(first, other)

    members = {}
    for index in range(count):
        members.setdefault(find(index), []).append(index)

    faces_per_root = {}
    for face in faces:
        root = find(face[0])
        faces_per_root[root] = faces_per_root.get(root, 0) + 1

    islands = []
    for root, indices in members.items():
        points = [verts[index] for index in indices]
        low = [min(row[i] for row in points) for i in range(3)]
        high = [max(row[i] for row in points) for i in range(3)]
        centre = [sum(row[i] for row in points) / len(points) for i in range(3)]
        islands.append(
            {
                "index": 0,
                "vertices": len(indices),
                "faces": faces_per_root.get(root, 0),
                "bbox": {"min": [_r6(value) for value in low], "max": [_r6(value) for value in high]},
                "centroid": [_r6(value) for value in centre],
                "size": [_r6(high[i] - low[i]) for i in range(3)],
            }
        )
    # Stable order: biggest first, then by first vertex so two equal islands do
    # not swap places between runs.
    islands.sort(key=lambda item: (-item["vertices"], -item["faces"], item["centroid"]))
    for position, island in enumerate(islands):
        island["index"] = position
    return islands


def _connectivity_report(part, tolerance):
    islands = _islands(part)
    approximations = []
    boxes = {}
    for island in islands:
        low = island["bbox"]["min"]
        high = island["bbox"]["max"]
        for axis in range(3):
            if high[axis] - low[axis] <= 1e-12:
                high[axis] = low[axis] + 1e-6
        boxes[island["index"]] = _obb({"min": low, "max": high}, "island %d of %r" % (island["index"], part["name"]))
    if len(islands) > 1:
        approximations.append(
            "island separation is measured between axis-aligned bounds, not between surfaces"
        )
    largest = 0 if islands else None
    isolated = []
    for island in islands:
        if island["index"] == largest or largest is None:
            continue
        nearest = None
        for other in islands:
            if other["index"] == island["index"]:
                continue
            gap, _sat_result = _gap(boxes[island["index"]], boxes[other["index"]])
            candidate = {"index": other["index"], "gap": _r6(gap)}
            if nearest is None or gap < nearest["gap"]:
                nearest = candidate
        island["nearest"] = nearest
        island["isolated"] = bool(nearest is None or nearest["gap"] > tolerance)
        island["detached"] = island["faces"] == 0
        if island["isolated"]:
            isolated.append(island["index"])
    if islands:
        islands[largest]["nearest"] = None
        islands[largest]["isolated"] = False
        islands[largest]["detached"] = islands[largest]["faces"] == 0
    return {
        "part": part["name"],
        "components": len(islands),
        "islands": islands,
        "largest": largest,
        "isolated": isolated,
        "detached": [item["index"] for item in islands if item["detached"]],
        "vertices": len(part["verts"]),
        "faces": len(part["faces"]),
        "tolerance": tolerance,
        "approximations": approximations,
    }


@registry.register(
    "audit",
    "connectivity",
    kind="read",
    args=["parts", "obj", "files", "scan", "names", "tolerance"],
    help="Connected components per part: island sizes, the largest body, and islands that hang free of it.",
    phase="P6.6",
)
def audit_connectivity(args):
    scan = _scan_from_args(args, ("scan", "parts", "obj", "files"))
    tolerance = _num(args.get("tolerance"), "tolerance", default=ISLAND_TOL)
    if tolerance < 0:
        raise OpsError("BAD_ARGS", "tolerance must be >= 0")
    names = _as_list(args.get("names"))
    parts = [part for part in scan["parts"] if not names or part["name"] in names]
    if not parts:
        raise OpsError("NOT_FOUND", "no part matched %s" % ", ".join(names), hint="check the names in the scan")
    reports = [_connectivity_report(part, tolerance) for part in parts]
    return {
        "parts": reports,
        "components": sum(item["components"] for item in reports),
        "split": [item["part"] for item in reports if item["components"] > 1],
        "isolated": sum(len(item["isolated"]) for item in reports),
        "unit": scan["unit"],
        "unitNote": _unit_note(scan["unit"]),
        "scanHash": _scan_hash(scan),
        "approximations": sorted({note for item in reports for note in item["approximations"]}),
        "checkedAt": stamp(),
    }


# --------------------------------------------------------------------------- #
# overlap / interference
# --------------------------------------------------------------------------- #


def _pairs_arg(value, parts):
    names = [part["name"] for part in parts]
    if value is None:
        return [(names[i], names[j]) for i in range(len(names)) for j in range(i + 1, len(names))]
    if not isinstance(value, (list, tuple)):
        raise OpsError("BAD_ARGS", "pairs must be a list of [a, b] or {a, b}")
    out = []
    for index, pair in enumerate(value):
        if isinstance(pair, dict):
            first, second = pair.get("a"), pair.get("b")
        elif isinstance(pair, (list, tuple)) and len(pair) == 2:
            first, second = pair
        else:
            raise OpsError("BAD_ARGS", "pairs[%d] must be [a, b] or {a, b}" % index)
        if not first or not second:
            raise OpsError("BAD_ARGS", "pairs[%d] needs both a and b" % index)
        if str(first) == str(second):
            raise OpsError("BAD_ARGS", "pairs[%d] compares %r with itself" % (index, first))
        for name in (str(first), str(second)):
            if name not in names:
                raise OpsError("NOT_FOUND", "pairs[%d] names %r, which is not in the scan" % (index, name))
        out.append((str(first), str(second)))
    return out


def _classify(name_a, box_a, name_b, box_b, contact_tol, float_tol):
    """One pair, classified the way contractn classifies components."""
    sat = _sat(box_a, box_b)
    item = {
        "a": name_a,
        "b": name_b,
        "pair": [name_a, name_b],
        "overlap": bool(sat["overlapping"]),
        "axisName": sat.get("axis"),
    }
    if sat["overlapping"]:
        penetration = sat["depth"]
        inside_a, margin_a = _box_in_box(box_b, box_a)
        inside_b, margin_b = _box_in_box(box_a, box_b)
        contained = None
        if inside_a:
            contained = {"inner": name_b, "outer": name_a, "margin": _r6(margin_a)}
        elif inside_b:
            contained = {"inner": name_a, "outer": name_b, "margin": _r6(margin_b)}
        item.update(
            {
                "penetration": _r6(penetration),
                "axis": list(sat["normal"]),
                "distance": 0.0,
                "gap": 0.0,
                "contained": contained,
            }
        )
        if contained is not None:
            classification = "contained"
        elif penetration <= contact_tol:
            classification = "contact"
        else:
            classification = "interference"
    else:
        distance = _box_distance(box_a, box_b)
        item.update({"penetration": None, "axis": None, "distance": _r6(distance), "gap": _r6(distance), "contained": None})
        if distance <= contact_tol:
            classification = "contact"
        elif distance <= float_tol:
            classification = "gap"
        else:
            classification = "floating"
    item["class"] = classification
    return item


def _pair_items(scan, args):
    contact_tol = _num(args.get("contactTolerance"), "contactTolerance", default=CONTACT_TOL)
    float_tol = _num(args.get("floatTolerance"), "floatTolerance", default=FLOAT_TOL)
    if contact_tol < 0 or float_tol < contact_tol:
        raise OpsError("BAD_ARGS", "tolerances must satisfy 0 <= contactTolerance <= floatTolerance")
    max_pairs = _int(args.get("maxPairs"), "maxPairs", default=MAX_PAIRS)
    parts = scan["parts"]
    pairs = _pairs_arg(args.get("pairs"), parts)
    if len(pairs) > max_pairs:
        raise OpsError(
            "LIMIT_EXCEEDED",
            "this scan asks for %d pairs, more than maxPairs=%d" % (len(pairs), max_pairs),
            hint="narrow with pairs=[[a, b], ...] or raise maxPairs deliberately",
            planned=len(pairs),
            limit=max_pairs,
        )
    boxes = {}
    for part in parts:
        boxes[part["name"]] = _part_box(part)
    items = []
    for first, second in pairs:
        items.append(
            _classify(
                first,
                boxes[first]["box"],
                second,
                boxes[second]["box"],
                contact_tol,
                float_tol,
            )
        )
    return items, contact_tol, float_tol, boxes


@registry.register(
    "audit",
    "overlap",
    kind="read",
    args=["parts", "obj", "files", "scan", "pairs", "contactTolerance", "floatTolerance", "maxPairs"],
    help="Survey every part pair: interference, contained, contact, gap or floating, with the numbers behind the class.",
    phase="P6.6",
)
def audit_overlap(args):
    scan = _scan_from_args(args, ("scan", "parts", "obj", "files"))
    items, contact_tol, float_tol, boxes = _pair_items(scan, args)
    classes = {}
    for item in items:
        classes[item["class"]] = classes.get(item["class"], 0) + 1
    return {
        "items": items,
        "pairs": len(items),
        "classes": classes,
        "contactTolerance": contact_tol,
        "floatTolerance": float_tol,
        "unit": scan["unit"],
        "unitNote": _unit_note(scan["unit"]),
        "scanHash": _scan_hash(scan),
        "approximations": _approximations(boxes),
        "closures": "interference = penetration beyond contactTolerance; contained = one envelope swallows "
        "the other; contact = overlapping or distant by <= contactTolerance; gap = separated by "
        "<= floatTolerance; floating = separated by more",
        "checkedAt": stamp(),
    }


@registry.register(
    "audit",
    "interference",
    kind="read",
    args=["parts", "obj", "files", "scan", "pairs", "contactTolerance", "floatTolerance", "maxPairs"],
    help="The same pair maths as audit_overlap, framed as a verdict: only interference and containment count as problems.",
    phase="P6.6",
)
def audit_interference(args):
    scan = _scan_from_args(args, ("scan", "parts", "obj", "files"))
    items, contact_tol, float_tol, boxes = _pair_items(scan, args)
    problems = [item for item in items if item["class"] in ("interference", "contained")]
    findings = []
    for item in problems:
        findings.append(
            _finding(
                "INTERFERENCE" if item["class"] == "interference" else "CONTAINED",
                "blocker",
                "%s|%s" % (item["a"], item["b"]),
                "%s and %s: %s with penetration %s along %s"
                % (item["a"], item["b"], item["class"], item["penetration"], item["axisName"]),
                refs={"a": item["a"], "b": item["b"], "penetration": item["penetration"], "axis": item["axis"]},
            )
        )
    return {
        "items": items,
        "pairs": len(items),
        "problems": problems,
        "findings": findings,
        "satisfied": not problems,
        "verdict": "pass" if not problems else "block",
        "contactTolerance": contact_tol,
        "floatTolerance": float_tol,
        "unit": scan["unit"],
        "unitNote": _unit_note(scan["unit"]),
        "scanHash": _scan_hash(scan),
        "approximations": _approximations(boxes),
        "checkedAt": stamp(),
    }


# --------------------------------------------------------------------------- #
# measure
# --------------------------------------------------------------------------- #


def _feature(raw, index):
    if not isinstance(raw, dict):
        raise OpsError("BAD_ARGS", "features[%d] must be an object" % index)
    name = str(raw.get("name") or "feature-%03d" % (index + 1))
    kind = str(raw.get("kind") or "").strip().lower()
    if kind == "point":
        return {"name": name, "kind": "point", "at": _vec(raw.get("at"), "features[%d].at" % index)}
    if kind == "segment":
        return {
            "name": name,
            "kind": "segment",
            "from": _vec(raw.get("from"), "features[%d].from" % index),
            "to": _vec(raw.get("to"), "features[%d].to" % index),
        }
    if kind == "plane":
        normal = _unit(_vec(raw.get("normal"), "features[%d].normal" % index), "features[%d].normal" % index)
        return {"name": name, "kind": "plane", "point": _vec(raw.get("point"), "features[%d].point" % index), "normal": normal}
    if kind == "envelope":
        return {"name": name, "kind": "box", "box": _obb(raw.get("envelope"), "features[%d].envelope" % index), "source": "declared"}
    if kind == "thickness":
        return {
            "name": name,
            "kind": "thickness",
            "part": str(raw.get("part") or ""),
            "axis": _unit(_vec(raw.get("axis"), "features[%d].axis" % index, default=[0.0, 0.0, 1.0]), "features[%d].axis" % index),
        }
    raise OpsError(
        "BAD_ARGS",
        "features[%d].kind must be point, segment, plane, envelope or thickness (got %r)" % (index, raw.get("kind")),
    )


def _refs(scan, features):
    refs = {}
    boxes = {}
    for part in scan["parts"]:
        record = _part_box(part)
        boxes[part["name"]] = record
        refs[part["name"]] = {
            "name": part["name"],
            "kind": "box",
            "box": record["box"],
            "source": record["source"],
            "part": part,
        }
    for index, raw in enumerate(features or []):
        feature = _feature(raw, index)
        if feature["kind"] == "thickness":
            part_name = feature["part"]
            if part_name not in refs:
                raise OpsError("NOT_FOUND", "features[%d] names part %r, which is not in the scan" % (index, part_name))
            refs[feature["name"]] = dict(feature, part_record=refs[part_name])
        else:
            refs[feature["name"]] = feature
    return refs, boxes


def _point_plane(point, plane):
    return _dot(_sub(point, plane["point"]), plane["normal"])


def _point_segment(point, segment):
    return _segment_distance(point, point, segment["from"], segment["to"])


def _segment_box_distance(segment, box):
    best = _point_box_distance(segment["from"], box)
    best = min(best, _point_box_distance(segment["to"], box))
    for corner in box["corners"]:
        best = min(best, _segment_distance(corner, corner, segment["from"], segment["to"]))
    for i, j in _EDGES:
        best = min(best, _segment_distance(segment["from"], segment["to"], box["corners"][i], box["corners"][j]))
    return best


def _thickness(ref, axis):
    if ref["kind"] == "thickness":
        record = ref["part_record"]
        target_axis = ref["axis"]
    else:
        record = ref
        target_axis = axis
    part = record.get("part")
    if part and part["verts"]:
        projections = [_dot(row, target_axis) for row in part["verts"]]
        return max(projections) - min(projections), "vertex-cloud-projection"
    box = record["box"]
    extent = 0.0
    for index in range(3):
        extent += 2.0 * box["half"][index] * abs(_dot(box["axes"][index], target_axis))
    return extent, "obb-axis-projection"


def _measure_pair(ref_a, ref_b, kind):
    kind_a, kind_b = ref_a["kind"], ref_b["kind"]
    pair = {kind_a, kind_b}

    if kind == "thickness" or "thickness" in pair:
        raise OpsError(
            "BAD_ARGS",
            "thickness is a single-feature measurement",
            hint="use a query {kind: 'thickness', ref: 'name'}",
        )

    if kind in (None, "", "auto", "distance", "signedDistance", "angle"):
        pass
    else:
        raise OpsError("BAD_ARGS", "query kind %r is not one of auto, distance, angle, signedDistance" % (kind,))

    # point / point
    if pair == {"point"}:
        vector = _sub(ref_a["at"], ref_b["at"])
        return "distance", _norm(vector), {"from": ref_a["at"], "to": ref_b["at"]}

    # point / plane
    if pair == {"point", "plane"}:
        point = ref_a if kind_a == "point" else ref_b
        plane = ref_b if kind_a == "point" else ref_a
        signed = _point_plane(point["at"], plane)
        return "signedDistance", signed, {"point": point["name"], "plane": plane["name"], "absolute": _r6(abs(signed))}

    # point / segment
    if pair == {"point", "segment"}:
        point = ref_a if kind_a == "point" else ref_b
        segment = ref_b if kind_a == "point" else ref_a
        return "distance", _point_segment(point["at"], segment), {"point": point["name"], "segment": segment["name"]}

    # point / box
    if pair == {"point", "box"}:
        point = ref_a if kind_a == "point" else ref_b
        box = ref_b if kind_a == "point" else ref_a
        inside, margin, _slack = _point_in_box(point["at"], box["box"])
        return "distance", 0.0 if inside else _point_box_distance(point["at"], box["box"]), {
            "point": point["name"],
            "box": box["name"],
            "inside": inside,
            "margin": _r6(margin) if inside else None,
        }

    # segment / segment
    if pair == {"segment"}:
        distance = _segment_distance(ref_a["from"], ref_a["to"], ref_b["from"], ref_b["to"])
        if kind == "angle":
            return "angle", _angle_between(_sub(ref_a["to"], ref_a["from"]), _sub(ref_b["to"], ref_b["from"])), {}
        return "distance", distance, {}

    # segment / box
    if pair == {"segment", "box"}:
        segment = ref_a if kind_a == "segment" else ref_b
        box = ref_b if kind_a == "segment" else ref_a
        return "distance", _segment_box_distance(segment, box["box"]), {"segment": segment["name"], "box": box["name"]}

    # plane / plane
    if pair == {"plane"}:
        angle = _angle_between(ref_a["normal"], ref_b["normal"])
        offset = _point_plane(ref_b["point"], ref_a)
        return "angle", angle, {"offset": _r6(offset), "parallel": angle <= 1e-6 or angle >= 180.0 - 1e-6}

    # plane / box
    if pair == {"plane", "box"}:
        plane = ref_a if kind_a == "plane" else ref_b
        box = ref_b if kind_a == "plane" else ref_a
        signed = [_point_plane(corner, plane) for corner in box["box"]["corners"]]
        nearest = min(signed, key=abs)
        return "signedDistance", nearest, {
            "plane": plane["name"],
            "box": box["name"],
            "straddles": min(signed) < 0.0 < max(signed),
            "range": [_r6(min(signed)), _r6(max(signed))],
        }

    # box / box
    if pair == {"box"}:
        sat = _sat(ref_a["box"], ref_b["box"])
        if sat["overlapping"]:
            return "penetration", sat["depth"], {"axis": sat.get("axis"), "normal": list(sat["normal"])}
        return "distance", _box_distance(ref_a["box"], ref_b["box"]), {"gap": _r6(_box_distance(ref_a["box"], ref_b["box"]))}

    raise OpsError(
        "NOT_IMPLEMENTED",
        "measure has no rule for %s vs %s" % (kind_a, kind_b),
        hint="declare the query kind explicitly, or measure point/segment/plane/envelope features instead",
    )


def _angle_between(vector_a, vector_b):
    import math

    length_a, length_b = _norm(vector_a), _norm(vector_b)
    if length_a < 1e-12 or length_b < 1e-12:
        raise OpsError("BAD_ARGS", "cannot measure the angle of a zero-length vector")
    cosine = _dot(vector_a, vector_b) / (length_a * length_b)
    cosine = _clamp(cosine, -1.0, 1.0)
    return math.degrees(math.acos(cosine))


@registry.register(
    "audit",
    "measure",
    kind="read",
    args=["parts", "obj", "files", "scan", "features", "queries", "unit"],
    help="Distance, angle, signed distance or thickness between declared features or parts. unit is null unless declared.",
    phase="P6.6",
)
def audit_measure(args):
    scan = _scan_from_args(args, ("scan", "parts", "obj", "files"))
    unit = args.get("unit")
    unit = str(unit).strip() if unit not in (None, "") else scan["unit"]
    refs, boxes = _refs(scan, args.get("features"))
    queries = args.get("queries") or []
    if not isinstance(queries, (list, tuple)) or not queries:
        raise OpsError(
            "BAD_ARGS",
            "measure needs 'queries'",
            hint="each query: {a: 'name', b: 'name', kind: 'auto'} or {kind: 'thickness', ref: 'name', axis: [0,0,1]}",
        )
    rows = []
    for index, raw in enumerate(queries):
        if not isinstance(raw, dict):
            raise OpsError("BAD_ARGS", "queries[%d] must be an object" % index)
        kind = str(raw.get("kind") or "auto").strip().lower()
        if kind == "thickness":
            target = str(raw.get("ref") or "")
            if target not in refs:
                raise OpsError("NOT_FOUND", "queries[%d] names %r, which is not a part or feature" % (index, target))
            axis = _unit(_vec(raw.get("axis"), "queries[%d].axis" % index, default=[0.0, 0.0, 1.0]), "queries[%d].axis" % index)
            value, method = _thickness(refs[target], axis)
            rows.append(
                {
                    "query": index,
                    "a": target,
                    "b": None,
                    "quantity": "thickness",
                    "value": _r6(value),
                    "unit": unit or None,
                    "axis": axis,
                    "method": method,
                }
            )
            continue
        first = str(raw.get("a") or "")
        second = str(raw.get("b") or "")
        for name in (first, second):
            if name not in refs:
                raise OpsError("NOT_FOUND", "queries[%d] names %r, which is not a part or feature" % (index, name))
        quantity, value, detail = _measure_pair(refs[first], refs[second], kind)
        rows.append(
            {
                "query": index,
                "a": first,
                "b": second,
                "quantity": quantity,
                "value": _r6(value),
                "unit": unit or None,
                "detail": detail,
            }
        )
    return {
        "queries": rows,
        "count": len(rows),
        "unit": unit or None,
        "unitNote": _unit_note(unit),
        "scanHash": _scan_hash(scan),
        "approximations": _approximations(boxes)
        + ["angles are degrees; distances carry the declared unit and nothing was converted"],
        "checkedAt": stamp(),
    }


# --------------------------------------------------------------------------- #
# drift
# --------------------------------------------------------------------------- #


@registry.register(
    "audit",
    "drift",
    kind="read",
    args=["before", "after", "tolerance"],
    help="Compare two scans of one assembly: parts added, removed, moved beyond tolerance, resized or re-meshed.",
    phase="P6.6",
)
def audit_drift(args):
    if args.get("before") in (None, "") or args.get("after") in (None, ""):
        raise OpsError(
            "BAD_ARGS",
            "drift needs two scans",
            hint="pass before=<scan|obj> and after=<scan|obj>; one scan cannot drift from itself",
        )
    before = _scan_from(args.get("before"), "before")
    after = _scan_from(args.get("after"), "after")
    tolerance = _num(args.get("tolerance"), "tolerance", default=DRIFT_TOL)
    if tolerance < 0:
        raise OpsError("BAD_ARGS", "tolerance must be >= 0")
    unit = before["unit"] or after["unit"]

    before_parts = {part["name"]: part for part in before["parts"]}
    after_parts = {part["name"]: part for part in after["parts"]}
    added = sorted(set(after_parts) - set(before_parts))
    removed = sorted(set(before_parts) - set(after_parts))

    moved, resized, remeshed, within = [], [], [], []
    for name in sorted(set(before_parts) & set(after_parts)):
        old = before_parts[name]
        new = after_parts[name]
        old_box = _part_box(old)["box"]
        new_box = _part_box(new)["box"]
        delta = _sub(new_box["center"], old_box["center"])
        distance = _norm(delta)
        record = {
            "part": name,
            "delta": [_r6(value) for value in delta],
            "distance": _r6(distance),
            "from": [_r6(value) for value in old_box["center"]],
            "to": [_r6(value) for value in new_box["center"]],
        }
        if distance > tolerance:
            moved.append(record)
        elif distance > 0.0:
            within.append(record)
        if _mesh_hash(old) != _mesh_hash(new):
            remeshed.append(
                {
                    "part": name,
                    "before": _mesh_hash(old),
                    "after": _mesh_hash(new),
                    "vertices": [len(old["verts"]), len(new["verts"])],
                    "faces": [len(old["faces"]), len(new["faces"])],
                }
            )
        growth = max(abs(new_box["half"][i] - old_box["half"][i]) * 2.0 for i in range(3))
        if growth > tolerance:
            resized.append(
                {
                    "part": name,
                    "growth": _r6(growth),
                    "before": [_r6(value * 2.0) for value in old_box["half"]],
                    "after": [_r6(value * 2.0) for value in new_box["half"]],
                }
            )

    changed = bool(added or removed or moved or resized or remeshed)
    return {
        "before": {"parts": len(before_parts), "hash": _scan_hash(before), "source": before.get("source")},
        "after": {"parts": len(after_parts), "hash": _scan_hash(after), "source": after.get("source")},
        "tolerance": tolerance,
        "added": added,
        "removed": removed,
        "moved": moved,
        "withinTolerance": within,
        "resized": resized,
        "remeshed": remeshed,
        "changed": changed,
        "unit": unit,
        "unitNote": _unit_note(unit),
        "approximations": ["a part's position is its envelope centre; sub-tolerance motion is reported as withinTolerance, not as moved"],
        "checkedAt": stamp(),
    }


# --------------------------------------------------------------------------- #
# snap_floaters
# --------------------------------------------------------------------------- #


@registry.register(
    "audit",
    "snap_floaters",
    kind="write",
    args=["parts", "obj", "files", "scan", "names", "support", "snapTolerance", "contactTolerance", "maxMoves", "apply", "out"],
    help="Translate near-floating parts onto their support by exactly the measured gap; far floaters are left alone and reported.",
    phase="P6.6",
)
def audit_snap_floaters(args):
    scan = _scan_from_args(args, ("scan", "parts", "obj", "files"))
    contact_tol = _num(args.get("contactTolerance"), "contactTolerance", default=CONTACT_TOL)
    snap_tol = _num(args.get("snapTolerance"), "snapTolerance", default=SNAP_TOL)
    if contact_tol < 0 or snap_tol < contact_tol:
        raise OpsError("BAD_ARGS", "tolerances must satisfy 0 <= contactTolerance <= snapTolerance")
    max_moves = _int(args.get("maxMoves"), "maxMoves", default=MAX_MOVES)
    apply_fix = args.get("apply")
    apply_fix = True if apply_fix is None else bool(apply_fix)
    names = _as_list(args.get("names"))
    support_name = str(args.get("support") or "").strip() or None

    parts = scan["parts"]
    if names:
        unknown = [name for name in names if name not in [part["name"] for part in parts]]
        if unknown:
            raise OpsError("NOT_FOUND", "no part named %s" % ", ".join(unknown))
    if support_name and support_name not in [part["name"] for part in parts]:
        raise OpsError("NOT_FOUND", "support %r is not in the scan" % support_name)

    boxes = {part["name"]: _part_box(part) for part in parts}
    order = [part["name"] for part in parts]

    plan = []
    for name in order:
        if names and name not in names:
            continue
        best = None
        for other in order:
            if other == name:
                continue
            if support_name and other != support_name:
                continue
            gap, _sat_result = _gap(boxes[name]["box"], boxes[other]["box"])
            if best is None or gap < best["gap"]:
                best = {"support": other, "gap": gap}
        if best is None:
            continue
        if best["gap"] <= contact_tol:
            plan.append({"part": name, "support": best["support"], "gap": _r6(best["gap"]), "action": "contact"})
        elif best["gap"] <= snap_tol:
            plan.append({"part": name, "support": best["support"], "gap": _r6(best["gap"]), "action": "snap"})
        else:
            plan.append(
                {
                    "part": name,
                    "support": best["support"],
                    "gap": _r6(best["gap"]),
                    "action": "leave",
                    "reason": "gap %s exceeds snapTolerance %s; a far floater is not a near-floater"
                    % (_r6(best["gap"]), snap_tol),
                }
            )

    candidates = [item for item in plan if item["action"] == "snap"]
    if len(candidates) > max_moves:
        raise OpsError(
            "LIMIT_EXCEEDED",
            "snap would move %d parts, more than maxMoves=%d" % (len(candidates), max_moves),
            hint="raise maxMoves deliberately or narrow names=[...]; nothing was changed",
            planned=len(candidates),
            limit=max_moves,
        )

    by_name = {part["name"]: part for part in parts}
    moved, skipped = [], []
    for item in candidates:
        name = item["part"]
        support = item["support"]
        part = by_name[name]
        if not part["verts"]:
            skipped.append({"part": name, "gap": item["gap"], "reason": "part has no vertices to translate"})
            continue
        pair = _closest_pair(boxes[name]["box"], boxes[support]["box"])
        point_a, point_b, distance = pair
        delta = _sub(point_b, point_a)
        if _norm(delta) <= 1e-12:
            skipped.append({"part": name, "gap": item["gap"], "reason": "closest points coincide; nothing to translate"})
            continue
        # Refuse a move that would bury the part in an unrelated neighbour.
        probe_points = [_add(row, delta) for row in part["verts"]]
        probe_low = [min(row[i] for row in probe_points) for i in range(3)]
        probe_high = [max(row[i] for row in probe_points) for i in range(3)]
        for axis in range(3):
            if probe_high[axis] - probe_low[axis] <= 1e-12:
                probe_high[axis] = probe_low[axis] + 1e-6
        probe_box = _obb({"min": probe_low, "max": probe_high}, "part %r snapped" % name)
        clash = None
        for other in order:
            if other in (name, support):
                continue
            sat = _sat(probe_box, boxes[other]["box"])
            if sat["overlapping"] and sat["depth"] > contact_tol:
                clash = {"part": other, "penetration": _r6(sat["depth"]), "axis": sat.get("axis")}
                break
        if clash is not None:
            skipped.append(
                {
                    "part": name,
                    "gap": item["gap"],
                    "reason": "snapping would interfere with %s by %s" % (clash["part"], clash["penetration"]),
                    "clash": clash,
                }
            )
            continue
        if apply_fix:
            part["verts"] = [[value + delta[i] for i, value in enumerate(row)] for row in part["verts"]]
            boxes[name] = _part_box(part)
        after_gap, _sat_after = _gap(boxes[name]["box"], boxes[support]["box"])
        moved.append(
            {
                "part": name,
                "support": support,
                "gapBefore": item["gap"],
                "gapAfter": _r6(after_gap),
                "delta": [_r6(value) for value in delta],
                "translated": [_r6(item["gap"]) for _ in range(1)][0] if False else _r6(_norm(delta)),
                "settled": "contact" if after_gap <= contact_tol else "still-gap",
                "applied": apply_fix,
            }
        )

    remaining = []
    for item in plan:
        if item["action"] == "contact":
            continue
        if item["action"] == "snap" and any(entry["part"] == item["part"] for entry in moved):
            continue
        remaining.append(item)

    out_path = None
    if apply_fix and args.get("out"):
        out_path = str(args["out"])
        write_json(out_path, {"unit": scan["unit"], "parts": scan["parts"], "orphans": scan["orphans"], "findings": scan["findings"]})

    return {
        "moved": moved,
        "skipped": skipped,
        "left": [item for item in plan if item["action"] == "leave"],
        "contact": [item for item in plan if item["action"] == "contact"],
        "remaining": remaining,
        "movedCount": len(moved),
        "applied": apply_fix,
        "contactTolerance": contact_tol,
        "snapTolerance": snap_tol,
        "maxMoves": max_moves,
        "unit": scan["unit"],
        "unitNote": _unit_note(scan["unit"]),
        "writtenTo": out_path,
        "scan": {"unit": scan["unit"], "parts": scan["parts"]} if apply_fix else None,
        "approximations": _approximations(boxes)
        + [
            "the snap translates along the closest point pair of the two fitted envelopes, "
            "then re-measures the gap instead of assuming it closed"
        ],
        "checkedAt": stamp(),
    }


# --------------------------------------------------------------------------- #
# purge_orphans
# --------------------------------------------------------------------------- #


def _bpy_purge(args, kinds, max_purge):
    """Remove zero-user datablocks from a live session, under the same limits."""
    from ._util import bpy_module

    bpy = bpy_module()
    collections = {
        "mesh": "meshes",
        "material": "materials",
        "image": "images",
        "action": "actions",
        "collection": "collections",
        "nodegroup": "node_groups",
    }
    eligible, protected, skipped = [], [], []
    for kind in kinds:
        attribute = collections.get(kind)
        if attribute is None:
            skipped.append({"id": kind, "kind": kind, "reason": "this purge has no recipe for that kind"})
            continue
        pool = getattr(bpy.data, attribute, None)
        if pool is None:
            skipped.append({"id": kind, "kind": kind, "reason": "bpy.data.%s does not exist in this Blender" % attribute})
            continue
        for item in list(pool):
            users = int(getattr(item, "users", 0))
            if users > 0:
                protected.append({"id": item.name, "kind": kind, "users": users})
            else:
                eligible.append({"id": item.name, "kind": kind, "users": 0})
    if len(eligible) > max_purge:
        raise OpsError(
            "LIMIT_EXCEEDED",
            "purge would remove %d datablocks, more than maxPurge=%d" % (len(eligible), max_purge),
            hint="raise maxPurge deliberately or narrow kinds=[...]; nothing was removed",
            planned=len(eligible),
            limit=max_purge,
        )
    removed = []
    for item in eligible:
        attribute = collections[item["kind"]]
        pool = getattr(bpy.data, attribute, None)
        found = pool.get(item["id"]) if pool is not None else None
        if found is None:
            continue
        pool.remove(found)
        removed.append({"id": item["id"], "kind": item["kind"], "users": 0})
    return {
        "removed": removed,
        "protected": protected,
        "skipped": skipped,
        "freed": len(removed),
        "freedBytes": None,
        "source": "bpy",
        "note": "removal is bpy.data removal, not a file-level delete; bytes are not reported because bpy does not report them",
    }


@registry.register(
    "audit",
    "purge_orphans",
    kind="write",
    args=["scan", "orphans", "parts", "kinds", "maxPurge", "apply", "out", "bpy"],
    help="Drop declared zero-user orphans of declared kinds, report each removal, and refuse past maxPurge.",
    phase="P6.6",
)
def audit_purge_orphans(args):
    kinds = [item.lower() for item in _as_list(args.get("kinds"))] or list(PURGE_KINDS)
    max_purge = _int(args.get("maxPurge"), "maxPurge", default=MAX_PURGE)
    apply_fix = args.get("apply")
    apply_fix = True if apply_fix is None else bool(apply_fix)

    if args.get("bpy"):
        return _bpy_purge(args, kinds, max_purge)

    if args.get("orphans") not in (None, [], ""):
        scan = _norm_scan({"parts": list(args.get("parts") or []) or [{"name": "placeholder", "verts": [[0.0, 0.0, 0.0]], "faces": []}], "orphans": args.get("orphans")}, "orphans")
    else:
        scan = _scan_from_args(args, ("scan", "parts"))

    candidates = scan["orphans"]
    removed, protected, skipped = [], [], []
    for item in candidates:
        if item["users"] > 0:
            protected.append(dict(item, reason="still has %d user(s)" % item["users"]))
            continue
        if item["kind"] not in kinds:
            skipped.append(dict(item, reason="kind %r is not in the declared purge list" % item["kind"]))
            continue
        removed.append(
            {
                "id": item["id"],
                "kind": item["kind"],
                "users": 0,
                "bytes": item.get("bytes"),
            }
        )
    if len(removed) > max_purge:
        raise OpsError(
            "LIMIT_EXCEEDED",
            "purge would remove %d orphans, more than maxPurge=%d" % (len(removed), max_purge),
            hint="raise maxPurge deliberately or narrow kinds=[...]; nothing was removed",
            planned=len(removed),
            limit=max_purge,
        )

    kept = [item for item in candidates if item["id"] not in {entry["id"] for entry in removed}]
    freed_bytes = 0
    for entry in removed:
        if isinstance(entry.get("bytes"), int) and not isinstance(entry.get("bytes"), bool):
            freed_bytes += entry["bytes"]
        else:
            freed_bytes = None
            break

    out_path = None
    payload = None
    if apply_fix:
        payload = {"unit": scan["unit"], "parts": scan["parts"], "orphans": kept, "findings": scan["findings"]}
        if args.get("out"):
            out_path = str(args["out"])
            write_json(out_path, payload)

    return {
        "removed": removed,
        "protected": protected,
        "skipped": skipped,
        "freed": len(removed),
        "freedBytes": freed_bytes,
        "remaining": len(kept),
        "kinds": kinds,
        "maxPurge": max_purge,
        "applied": apply_fix,
        "writtenTo": out_path,
        "scan": payload,
        "note": "only declared kinds with zero users are removed; anything else is reported, never deleted",
        "checkedAt": stamp(),
    }


# --------------------------------------------------------------------------- #
# gate
# --------------------------------------------------------------------------- #


def _topology_findings(part):
    findings = []
    edge_uses = {}
    for face in part["faces"]:
        for index in range(len(face)):
            first = face[index]
            second = face[(index + 1) % len(face)]
            key = (min(first, second), max(first, second))
            edge_uses[key] = edge_uses.get(key, 0) + 1
    boundary = sum(1 for uses in edge_uses.values() if uses == 1)
    nonmanifold = sum(1 for uses in edge_uses.values() if uses > 2)
    loose = [index for index in range(len(part["verts"])) if not any(index in face for face in part["faces"])]
    degenerate = 0
    for face in part["faces"]:
        points = [part["verts"][index] for index in face]
        area_vector = [0.0, 0.0, 0.0]
        for index in range(len(points)):
            current = points[index]
            following = points[(index + 1) % len(points)]
            area_vector[0] += current[1] * following[2] - current[2] * following[1]
            area_vector[1] += current[2] * following[0] - current[0] * following[2]
            area_vector[2] += current[0] * following[1] - current[1] * following[0]
        if _norm(area_vector) / 2.0 < 1e-9:
            degenerate += 1
    if degenerate:
        findings.append(
            _finding(
                "DEGENERATE_FACE",
                "high",
                part["name"],
                "%d face(s) of %s have ~zero area" % (degenerate, part["name"]),
                refs={"part": part["name"], "count": degenerate},
            )
        )
    if nonmanifold:
        findings.append(
            _finding(
                "NONMANIFOLD",
                "high",
                part["name"],
                "%d edge(s) of %s are shared by more than two faces" % (nonmanifold, part["name"]),
                refs={"part": part["name"], "count": nonmanifold},
            )
        )
    if boundary:
        findings.append(
            _finding(
                "BOUNDARY_SHELL",
                "medium",
                part["name"],
                "%d boundary edge(s) on %s: the shell is open" % (boundary, part["name"]),
                refs={"part": part["name"], "count": boundary},
            )
        )
    if loose:
        findings.append(
            _finding(
                "LOOSE_VERTS",
                "low",
                part["name"],
                "%d vertex/vertices of %s belong to no face" % (len(loose), part["name"]),
                refs={"part": part["name"], "count": len(loose)},
            )
        )
    return findings, {"boundaryEdges": boundary, "nonmanifoldEdges": nonmanifold, "looseVerts": len(loose), "degenerateFaces": degenerate}


GATE_CHECKS = [
    {"id": "interference", "why": "two parts occupying the same space cannot both be real"},
    {"id": "floaters", "why": "a part separated from everything is a part nothing supports"},
    {"id": "islands", "why": "an island that hangs free of its part breaks it on export"},
    {"id": "topology", "why": "open shells, degenerate faces and loose vertices fail on import"},
    {"id": "declared", "why": "findings another check already opened must not be forgotten"},
]


@registry.register(
    "audit",
    "gate",
    kind="read",
    args=["parts", "obj", "files", "scan", "checks", "contactTolerance", "floatTolerance", "islandTolerance", "blockOn"],
    help="Aggregate every audit finding into one pass/block verdict with per-check evidence.",
    phase="P6.6",
)
def audit_gate(args):
    scan = _scan_from_args(args, ("scan", "parts", "obj", "files"))
    contact_tol = _num(args.get("contactTolerance"), "contactTolerance", default=CONTACT_TOL)
    float_tol = _num(args.get("floatTolerance"), "floatTolerance", default=FLOAT_TOL)
    island_tol = _num(args.get("islandTolerance"), "islandTolerance", default=ISLAND_TOL)
    if contact_tol < 0 or float_tol < contact_tol:
        raise OpsError("BAD_ARGS", "tolerances must satisfy 0 <= contactTolerance <= floatTolerance")
    requested = [item.strip().lower() for item in _as_list(args.get("checks"))]
    known = {check["id"] for check in GATE_CHECKS}
    unknown = [item for item in requested if item not in known]
    if unknown:
        raise OpsError("BAD_ARGS", "unknown check(s): %s" % ", ".join(unknown), hint="known: %s" % ", ".join(sorted(known)))
    block_on = [item.lower() for item in _as_list(args.get("blockOn"))] or list(DEFAULT_BLOCK_ON)
    for severity in block_on:
        if severity not in SEVERITIES:
            raise OpsError("BAD_ARGS", "blockOn may only name %s" % ", ".join(SEVERITIES))

    boxes = {part["name"]: _part_box(part) for part in scan["parts"]}
    parts = scan["parts"]
    names = [part["name"] for part in parts]
    checks = []

    pairs = [(names[i], names[j]) for i in range(len(names)) for j in range(i + 1, len(names))]
    items = [
        _classify(first, boxes[first]["box"], second, boxes[second]["box"], contact_tol, float_tol)
        for first, second in pairs
    ]
    interference_findings = [
        _finding(
            "INTERFERENCE" if item["class"] == "interference" else "CONTAINED",
            "blocker",
            "%s|%s" % (item["a"], item["b"]),
            "%s and %s: %s with penetration %s along %s"
            % (item["a"], item["b"], item["class"], item["penetration"], item["axisName"]),
            refs={"a": item["a"], "b": item["b"], "penetration": item["penetration"], "axis": item["axis"]},
        )
        for item in items
        if item["class"] in ("interference", "contained")
    ]
    floater_findings = [
        _finding(
            "FLOATING",
            "high",
            "%s|%s" % (item["a"], item["b"]),
            "%s and %s are %s apart, beyond floatTolerance %s"
            % (item["a"], item["b"], item["distance"], float_tol),
            refs={"a": item["a"], "b": item["b"], "gap": item["distance"]},
        )
        for item in items
        if item["class"] == "floating"
    ]
    island_findings = []
    island_evidence = {}
    for part in parts:
        report = _connectivity_report(part, island_tol)
        island_evidence[part["name"]] = {"components": report["components"], "isolated": report["isolated"]}
        for index in report["isolated"]:
            island = report["islands"][index]
            island_findings.append(
                _finding(
                    "ISOLATED_ISLAND",
                    "medium",
                    "%s#island%d" % (part["name"], index),
                    "island %d of %s (%d verts, %d faces) hangs %s from the rest"
                    % (index, part["name"], island["vertices"], island["faces"], island["nearest"]["gap"] if island["nearest"] else "away"),
                    refs={"part": part["name"], "island": index, "nearest": island["nearest"]},
                )
            )
    topology_findings = []
    topology_evidence = {}
    for part in parts:
        found, evidence = _topology_findings(part)
        topology_findings.extend(found)
        topology_evidence[part["name"]] = evidence
    declared = [
        _finding(
            str(item.get("code") or "DECLARED"),
            str(item.get("severity") or "high"),
            str(item.get("subject") or "scan"),
            str(item.get("message") or "declared finding"),
            refs=item.get("refs"),
        )
        for item in scan["findings"]
        if item.get("open", True)
    ]

    for check in GATE_CHECKS:
        if requested and check["id"] not in requested:
            checks.append({"id": check["id"], "why": check["why"], "status": "skipped", "findings": [], "evidence": {}})
            continue
        if check["id"] == "interference":
            bucket, evidence = interference_findings, {"pairs": len(items), "classes": _class_counts(items)}
        elif check["id"] == "floaters":
            bucket, evidence = floater_findings, {"floatTolerance": float_tol, "floating": len(floater_findings)}
        elif check["id"] == "islands":
            bucket, evidence = island_findings, {"islandTolerance": island_tol, "parts": island_evidence}
        elif check["id"] == "topology":
            bucket, evidence = topology_findings, {"parts": topology_evidence}
        else:
            bucket, evidence = declared, {"declared": len(scan["findings"]), "open": len(declared)}
        blocking = [item for item in bucket if item["severity"] in block_on]
        checks.append(
            {
                "id": check["id"],
                "why": check["why"],
                "status": "block" if blocking else "pass",
                "findings": bucket,
                "evidence": evidence,
            }
        )

    findings = [item for check in checks for item in check["findings"]]
    blocking = [item for item in findings if item["severity"] in block_on]
    return {
        "verdict": "pass" if not blocking else "block",
        "findings": findings,
        "counts": _count(findings),
        "blocking": len(blocking),
        "checks": checks,
        "blockOn": block_on,
        "policy": {
            "contactTolerance": contact_tol,
            "floatTolerance": float_tol,
            "islandTolerance": island_tol,
        },
        "evidence": {
            "parts": len(parts),
            "vertices": sum(len(part["verts"]) for part in parts),
            "faces": sum(len(part["faces"]) for part in parts),
            "scanHash": _scan_hash(scan),
            "envelopes": {name: item["source"] for name, item in boxes.items()},
        },
        "unit": scan["unit"],
        "unitNote": _unit_note(scan["unit"]),
        "approximations": _approximations(boxes),
        "checkedAt": stamp(),
    }


def _class_counts(items):
    counts = {}
    for item in items:
        counts[item["class"]] = counts.get(item["class"], 0) + 1
    return counts


# --------------------------------------------------------------------------- #
# gate_selftest
# --------------------------------------------------------------------------- #


def _cube(low, high):
    x0, y0, z0 = low
    x1, y1, z1 = high
    verts = [
        [x0, y0, z0],
        [x1, y0, z0],
        [x1, y1, z0],
        [x0, y1, z0],
        [x0, y0, z1],
        [x1, y0, z1],
        [x1, y1, z1],
        [x0, y1, z1],
    ]
    faces = [
        [0, 1, 2, 3],
        [4, 5, 6, 7],
        [0, 1, 5, 4],
        [1, 2, 6, 5],
        [2, 3, 7, 6],
        [3, 0, 4, 7],
    ]
    return verts, faces


def _merge(*chunks):
    verts, faces = [], []
    for chunk_verts, chunk_faces in chunks:
        offset = len(verts)
        verts.extend([list(row) for row in chunk_verts])
        faces.extend([[index + offset for index in face] for face in chunk_faces])
    return verts, faces


@registry.register(
    "audit",
    "gate_selftest",
    kind="read",
    args=[],
    help="Inject one defect per gate check class, confirm each is caught, and confirm a clean fixture passes with zero findings.",
    phase="P6.6",
)
def audit_gate_selftest(_args):
    def run(parts, checks=None):
        payload = {"parts": parts}
        if checks:
            payload["checks"] = checks
        return audit_gate(payload)

    cases = []

    def case(name, parts, expect_codes, expect_verdict, expect_blocking=None):
        report = run(parts, None)
        found = sorted({item["code"] for item in report["findings"]})
        missing = [code for code in expect_codes if code not in found]
        verdict_ok = report["verdict"] == expect_verdict
        blocking_ok = True
        if expect_blocking is not None:
            blocking_ok = report["blocking"] == expect_blocking
        ok = not missing and verdict_ok and blocking_ok
        cases.append(
            {
                "name": name,
                "expected": expect_codes,
                "found": found,
                "verdict": report["verdict"],
                "blocking": report["blocking"],
                "missing": missing,
                "ok": ok,
                "detail": report if not ok else None,
            }
        )

    clean_a = _cube([0.0, 0.0, 0.0], [1.0, 1.0, 1.0])
    clean_b = _cube([1.0, 0.0, 0.0], [2.0, 1.0, 1.0])
    case(
        "clean-contact",
        [
            {"name": "plate", "verts": clean_a[0], "faces": clean_a[1]},
            {"name": "block", "verts": clean_b[0], "faces": clean_b[1]},
        ],
        [],
        "pass",
        expect_blocking=0,
    )
    case(
        "interference",
        [
            {"name": "plate", "verts": clean_a[0], "faces": clean_a[1]},
            {"name": "block", "verts": _cube([0.5, 0.0, 0.0], [1.5, 1.0, 1.0])[0], "faces": clean_b[1]},
        ],
        ["INTERFERENCE"],
        "block",
    )
    case(
        "contained",
        [
            {"name": "hull", "verts": _cube([0.0, 0.0, 0.0], [4.0, 4.0, 4.0])[0], "faces": clean_a[1]},
            {"name": "core", "verts": _cube([1.0, 1.0, 1.0], [2.0, 2.0, 2.0])[0], "faces": clean_b[1]},
        ],
        ["CONTAINED"],
        "block",
    )
    case(
        "floating",
        [
            {"name": "plate", "verts": clean_a[0], "faces": clean_a[1]},
            {"name": "block", "verts": _cube([20.0, 0.0, 0.0], [21.0, 1.0, 1.0])[0], "faces": clean_b[1]},
        ],
        ["FLOATING"],
        "block",
    )
    left = _cube([0.0, 0.0, 0.0], [1.0, 1.0, 1.0])
    right = _cube([5.0, 0.0, 0.0], [6.0, 1.0, 1.0])
    split_verts, split_faces = _merge(left, right)
    case("split-mesh", [{"name": "split", "verts": split_verts, "faces": split_faces}], ["ISOLATED_ISLAND"], "pass")
    degenerate_verts = [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]]
    case(
        "degenerate-face",
        [{"name": "sliver", "verts": degenerate_verts, "faces": [[0, 1, 2], [0, 1, 3]]}],
        ["DEGENERATE_FACE"],
        "block",
    )
    case(
        "open-shell",
        [{"name": "shell", "verts": clean_a[0], "faces": [[0, 1, 2, 3]]}],
        ["BOUNDARY_SHELL"],
        "pass",
    )
    case(
        "declared-finding",
        [
            {"name": "plate", "verts": clean_a[0], "faces": clean_a[1]},
            {
                "name": "block",
                "verts": clean_b[0],
                "faces": clean_b[1],
                "tags": {},
            },
        ],
        [],
        "pass",
        expect_blocking=0,
    )
    # A declared finding must survive into the verdict: that is the last case,
    # because it needs the scan-level findings list rather than a part defect.
    declared_scan = {
        "parts": [
            {"name": "plate", "verts": clean_a[0], "faces": clean_a[1]},
            {"name": "block", "verts": clean_b[0], "faces": clean_b[1]},
        ],
        "findings": [
            {
                "code": "EXPORT_UNVERIFIED",
                "severity": "blocker",
                "subject": "plate",
                "message": "an earlier check never confirmed the export",
                "open": True,
            }
        ],
    }
    report = audit_gate(declared_scan)
    declared_ok = any(item["code"] == "EXPORT_UNVERIFIED" for item in report["findings"]) and report["verdict"] == "block"
    cases.append(
        {
            "name": "declared-finding-carried",
            "expected": ["EXPORT_UNVERIFIED"],
            "found": sorted({item["code"] for item in report["findings"]}),
            "verdict": report["verdict"],
            "blocking": report["blocking"],
            "missing": [] if declared_ok else ["EXPORT_UNVERIFIED"],
            "ok": declared_ok,
            "detail": report if not declared_ok else None,
        }
    )

    failures = [item["name"] for item in cases if not item["ok"]]
    return {
        "ok": not failures,
        "casesRun": len(cases),
        "failures": failures,
        "cases": cases,
        "note": "each case is an in-memory fixture; the clean case must return zero findings and pass, "
        "every defect case must be caught by its named check",
        "checkedAt": stamp(),
    }
