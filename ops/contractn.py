"""Contract family (P6.4): the engineering contract an assembly is held to.

One JSON document per named assembly holds the parts that exist (each with an
envelope a check can actually measure), the connections declared between them,
the checks that were run, and the evidence that a check saw the geometry it
claims to have seen. Nothing here touches bpy: this is plain geometry plus a
store, so a contract can be audited outside Blender.

Conventions
-----------
* An envelope is a box. Accepted spellings: ``{size, center?, rotation?}``,
  ``{min, max}`` or ``{corners: [8 rows]}`` (validated to be a rectangular
  box). Everything normalises to an OBB: centre, half extents, three orthonormal
  axes, the eight corners, and an AABB for the fast path.
* Distances carry whatever unit the caller used. This family never invents a
  scale: an assembly starts at ``unit: null`` and every numeric result echoes
  the unit it was given, or ``null`` plus a note that the numbers are unitless.
* Tolerances are policy, not measurement. They are named, defaulted below and
  echoed in every result, so a reader can disagree with the policy explicitly.

Ops: contract_status, contract_help, contract_reset, contract_register_component,
contract_register_connection, contract_register_envelope,
contract_check_envelope, contract_check_interference, contract_check_interface,
contract_destructive_guard, contract_evidence, contract_ledger, contract_report,
contract_verify, contract_flip, contract_advance, contract_mate_check,
contract_fit_help, contract_interference_report.
"""

import hashlib
import json
import math
import os

from . import registry
from ._util import read_json, stamp, store_path, write_json
from .errors import OpsError

FAMILY = "contract"

# Assembly stages, in order. `advance` walks this list and refuses to skip a
# stage that still has an open finding.
STAGES = ["draft", "layout", "clearance", "fit", "frozen"]

# Policy tolerances (same unit as the geometry). Named, defaulted, echoed.
CONTACT_TOL = 0.05
FLOAT_TOL = 1.0
ANGULAR_TOL = 0.5  # degrees
_SEP_EPS = 1e-9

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

# Corner index pairs that form the twelve edges of a box (differ by one bit).
_EDGES = (
    (0, 1), (1, 2), (2, 3), (3, 0),
    (4, 5), (5, 6), (6, 7), (7, 4),
    (0, 4), (1, 5), (2, 6), (3, 7),
)

IDENTITY = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]


# --------------------------------------------------------------------------- #
# numbers and vectors
# --------------------------------------------------------------------------- #


def _num(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OpsError("BAD_ARGS", "%s must be a number, got %r" % (label, value))
    out = float(value)
    if not math.isfinite(out):
        raise OpsError("BAD_ARGS", "%s must be finite, got %r" % (label, value))
    return out


def _vec(value, label, default=None):
    if value is None and default is not None:
        return [float(item) for item in default]
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise OpsError("BAD_ARGS", "%s must be [x, y, z]" % label)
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


def _unit(a, label):
    length = _norm(a)
    if length < 1e-12:
        raise OpsError("BAD_ARGS", "%s is a zero-length vector" % label)
    return [a[0] / length, a[1] / length, a[2] / length]


def _clamp(value, low, high):
    return low if value < low else (high if value > high else value)


def _r6(value):
    return None if value is None else round(float(value), 6)


def _cans(obj):
    """Canonical JSON: the hash must not depend on dict insertion order."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha(obj):
    return hashlib.sha256(_cans(obj).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# envelopes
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
    rx = math.radians(_num(rotation[0], label + "[0]"))
    ry = math.radians(_num(rotation[1], label + "[1]"))
    rz = math.radians(_num(rotation[2], label + "[2]"))
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)
    # R = Rz @ Ry @ Rx; rows are the box axes in world space.
    rows = [
        [cz * cy, cz * sy * sx - sz * cx, cz * sy * cx + sz * sx],
        [sz * cy, sz * sy * sx + cz * cx, sz * sy * cx - cz * sx],
        [-sy, cy * sx, cy * cx],
    ]
    return [[float(v) for v in row] for row in rows]


def _finalize(center, half, axes, where):
    for index, extent in enumerate(half):
        if extent <= 0.0:
            raise OpsError(
                "BAD_ARGS",
                "%s has a non-positive half extent on axis %d (%r); an envelope is a solid box"
                % (where, index, extent),
            )
    for row in axes:
        if abs(_norm(row) - 1.0) > 1e-6:
            raise OpsError("BAD_ARGS", "%s axes must be unit length" % where)
    for i in range(3):
        for j in range(i + 1, 3):
            if abs(_dot(axes[i], axes[j])) > 1e-6:
                raise OpsError("BAD_ARGS", "%s axes must be orthogonal" % where)
    obb = {
        "type": "obb",
        "center": [float(v) for v in center],
        "half": [float(v) for v in half],
        "axes": [[float(v) for v in row] for row in axes],
    }
    obb["size"] = [2.0 * extent for extent in obb["half"]]
    corners = _corners(obb)
    obb["corners"] = corners
    obb["aabb"] = {
        "min": [min(point[i] for point in corners) for i in range(3)],
        "max": [max(point[i] for point in corners) for i in range(3)],
    }
    return obb


def _obb(env, where="envelope"):
    """Normalise any accepted envelope spelling to an OBB dict."""
    if not isinstance(env, dict):
        raise OpsError(
            "BAD_ARGS",
            "%s must be an object: {size, center?, rotation?}, {min, max} or {corners}" % where,
        )

    if "corners" in env:
        corners = env["corners"]
        if not isinstance(corners, (list, tuple)) or len(corners) != 8:
            raise OpsError("BAD_ARGS", "%s.corners must be 8 [x, y, z] rows" % where)
        points = [_vec(row, "%s.corners[%d]" % (where, index)) for index, row in enumerate(corners)]
        center = [sum(point[i] for point in points) / 8.0 for i in range(3)]
        edge0 = _sub(points[1], points[0])
        edge1 = _sub(points[3], points[0])
        edge2 = _sub(points[4], points[0])
        axes = [_unit(edge0, where + " corner edge 0-1"), _unit(edge1, where + " corner edge 0-3"), _unit(edge2, where + " corner edge 0-4")]
        half = [_norm(edge0) / 2.0, _norm(edge1) / 2.0, _norm(edge2) / 2.0]
        obb = _finalize(center, half, axes, where)
        rebuilt = obb["corners"]
        drift = max(_norm(_sub(rebuilt[index], points[index])) for index in range(8))
        if drift > 1e-6:
            raise OpsError(
                "BAD_ARGS",
                "%s.corners do not form a rectangular box (corner 0..7 order is "
                "-x-y-z, +x-y-z, +x+y-z, -x+y-z, -x-y+z, +x-y+z, +x+y+z, -x+y+z; "
                "max reconstruction error %g)" % (where, drift),
                hint="pass {size, center, rotation} or {min, max} instead",
            )
        return obb

    if "min" in env or "max" in env:
        low = _vec(env.get("min"), where + ".min")
        high = _vec(env.get("max"), where + ".max")
        half = [(high[i] - low[i]) / 2.0 for i in range(3)]
        center = [(high[i] + low[i]) / 2.0 for i in range(3)]
        return _finalize(center, half, IDENTITY, where)

    if "size" not in env:
        raise OpsError(
            "BAD_ARGS",
            "%s needs 'size' (+ optional center/rotation), 'min'/'max' or 'corners'" % where,
        )
    size = _vec(env.get("size"), where + ".size")
    center = _vec(env.get("center"), where + ".center", default=[0.0, 0.0, 0.0])
    rotation = env.get("rotation")
    axes = _rotation_axes(rotation, where + ".rotation") if rotation is not None else IDENTITY
    return _finalize(center, [value / 2.0 for value in size], axes, where)


def _point_local(point, obb):
    delta = _sub(point, obb["center"])
    return [_dot(delta, obb["axes"][i]) for i in range(3)]


def _point_in_box(point, obb):
    """Six half-space tests in the box frame; margin is the smallest slack."""
    local = _point_local(point, obb)
    slack = [obb["half"][i] - abs(local[i]) for i in range(3)]
    return all(value >= 0.0 for value in slack), min(slack), slack


def _box_in_box(inner, outer):
    """Is `inner` inside `outer`? Convexity makes the eight corners sufficient."""
    margins = []
    for corner in inner["corners"]:
        inside, margin, _slack = _point_in_box(corner, outer)
        if not inside:
            return False, margin
        margins.append(margin)
    return True, min(margins)


def _point_box_distance(point, obb):
    local = _point_local(point, obb)
    delta = [
        local[i] - _clamp(local[i], -obb["half"][i], obb["half"][i]) for i in range(3)
    ]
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

    For convex polytopes the minimum is attained either at a vertex/face pair or
    at an edge/edge pair, so the minimum over those candidates is the distance -
    not an estimate.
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
    """Separating-axis test for two OBBs.

    Fifteen candidate axes: three per box plus the nine edge crosses. Any axis
    that separates proves disjointness; otherwise the smallest overlap is the
    penetration depth and names the axis it was measured on.
    """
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
# state
# --------------------------------------------------------------------------- #


def _safe(name):
    return "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in str(name))


def _path(assembly):
    if not str(assembly or "").strip():
        raise OpsError("BAD_ARGS", "an assembly name is required", hint="pass assembly='<name>'")
    return store_path(FAMILY, "assembly-" + _safe(assembly))


def _new_state(assembly, unit=None):
    now = stamp()
    return {
        "assembly": str(assembly),
        "family": FAMILY,
        "stage": STAGES[0],
        "unit": unit,
        "createdAt": now,
        "updatedAt": now,
        "components": {},
        "connections": {},
        "checks": [],
        "evidence": [],
        "findings": [],
        "ledger": [],
        "advance": None,
        "lastFlip": None,
    }


def _load(assembly):
    path = _path(assembly)
    state = read_json(path, None)
    if not isinstance(state, dict):
        raise OpsError(
            "NO_ASSEMBLY",
            "no contract registered for assembly %r" % (assembly,),
            hint="call contract_register_component first, or contract_status to list",
        )
    for key, default in (
        ("components", {}), ("connections", {}), ("checks", []), ("evidence", []),
        ("findings", []), ("ledger", []),
    ):
        state.setdefault(key, default)
    return state


def _save(state):
    state["updatedAt"] = stamp()
    path = store_path(FAMILY, "assembly-" + _safe(state["assembly"]))
    try:
        write_json(path, state)
    except OSError as exc:
        raise OpsError(
            "NO_STORE",
            "cannot write the contract store: %s" % exc,
            hint="set AMX_STATE to a writable directory",
        ) from exc
    return path


def _journal(state, action, payload):
    state["ledger"].append(
        {
            "seq": len(state["ledger"]) + 1,
            "at": stamp(),
            "action": action,
            "hash": _sha({"action": action, "payload": payload}),
        }
    )


def _component(state, identifier):
    comp = state["components"].get(str(identifier))
    if comp is None:
        raise OpsError(
            "MISSING_COMPONENT",
            "component %r is not registered in assembly %r" % (identifier, state["assembly"]),
            hint="register_component first, or contract_status to see what exists",
        )
    return comp


def _envelope_for(state, value, where):
    """An envelope argument may be a component id or an inline envelope."""
    if isinstance(value, str):
        return _component(state, value)["envelope"]
    if isinstance(value, dict):
        return _obb(value, where)
    raise OpsError("BAD_ARGS", "%s must be a component id or an envelope object" % where)


def _unit_note(unit):
    if unit:
        return None
    return (
        "unitless: no scale was supplied, so these numbers are in the caller's own "
        "units; nothing here was converted to millimetres"
    )


# --------------------------------------------------------------------------- #
# findings
# --------------------------------------------------------------------------- #


def _open_finding(state, code, subject, message, severity="high", refs=None):
    now = stamp()
    for finding in state["findings"]:
        if finding["code"] == code and finding["subject"] == subject:
            finding.update({"message": message, "open": True, "updatedAt": now, "severity": severity})
            if refs is not None:
                finding["refs"] = refs
            return finding
    finding = {
        "id": "find-%03d" % (len(state["findings"]) + 1),
        "code": code,
        "subject": subject,
        "message": message,
        "severity": severity,
        "refs": refs or {},
        "open": True,
        "at": now,
        "updatedAt": now,
    }
    state["findings"].append(finding)
    return finding


def _close_resolved(state, code, closeable):
    """Close findings in `closeable` and nothing else.

    A finding may only be closed by a run that actually re-examined its subject:
    a filtered check over two unrelated parts must not silently bless a third.
    """
    now = stamp()
    closed = []
    for finding in state["findings"]:
        if finding["code"] == code and finding.get("open") and finding["subject"] in closeable:
            finding["open"] = False
            finding["closedAt"] = now
            closed.append(finding["id"])
    return closed


def _open_findings(state):
    return [finding for finding in state["findings"] if finding.get("open")]


# --------------------------------------------------------------------------- #
# checks (pure: they read state and return a result; they never mutate it)
# --------------------------------------------------------------------------- #


def _pair_list(state, pairs):
    if pairs is None:
        ids = sorted(state["components"])
        return [(ids[i], ids[j]) for i in range(len(ids)) for j in range(i + 1, len(ids))]
    if not isinstance(pairs, (list, tuple)):
        raise OpsError("BAD_ARGS", "pairs must be a list of [a, b] or {a, b}")
    out = []
    for index, pair in enumerate(pairs):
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
        out.append((str(first), str(second)))
    return out


def _interference(state, cargs):
    contact_tol = _num(cargs.get("contactTolerance", CONTACT_TOL), "contactTolerance")
    float_tol = _num(cargs.get("floatTolerance", FLOAT_TOL), "floatTolerance")
    if contact_tol < 0 or float_tol < contact_tol:
        raise OpsError("BAD_ARGS", "tolerances must satisfy 0 <= contactTolerance <= floatTolerance")
    items = []
    for first, second in _pair_list(state, cargs.get("pairs")):
        box_a = _obb(_component(state, first)["envelope"], "component %r" % first)
        box_b = _obb(_component(state, second)["envelope"], "component %r" % second)
        sat = _sat(box_a, box_b)
        contained = None
        penetration = None
        axis = None
        distance = 0.0
        if sat["overlapping"]:
            penetration = sat["depth"]
            axis = list(sat["normal"])
            inside_a, margin_a = _box_in_box(box_b, box_a)
            inside_b, margin_b = _box_in_box(box_a, box_b)
            if inside_a:
                contained = {"inner": second, "outer": first, "margin": margin_a}
            elif inside_b:
                contained = {"inner": first, "outer": second, "margin": margin_b}
            if contained is not None:
                classification = "contained"
            elif penetration <= contact_tol:
                classification = "contact"
            else:
                classification = "interference"
        else:
            distance = _box_distance(box_a, box_b)
            if distance <= contact_tol:
                classification = "contact"
            elif distance <= float_tol:
                classification = "gap"
            else:
                classification = "floating"
        items.append(
            {
                "a": first,
                "b": second,
                "class": classification,
                "overlap": bool(sat["overlapping"]),
                "penetration": _r6(penetration),
                "axis": axis,
                "axisName": sat.get("axis"),
                "distance": _r6(distance),
                "gap": _r6(distance if not sat["overlapping"] else 0.0),
                "contained": contained,
            }
        )
    problems = [item for item in items if item["class"] in ("interference", "contained")]
    return {
        "items": items,
        "pairs": len(items),
        "problems": problems,
        "satisfied": not problems,
        "contactTolerance": contact_tol,
        "floatTolerance": float_tol,
        "closures": "interference = penetration beyond contactTolerance; contact = overlapping "
        "or distant by <= contactTolerance; gap = separated by <= floatTolerance; "
        "floating = separated by more; contained = one envelope swallows the other",
    }


def _interface(state, cargs):
    tolerance = _num(cargs.get("tolerance", CONTACT_TOL), "tolerance")
    wanted = cargs.get("connection")
    if wanted:
        connection = state["connections"].get(str(wanted))
        if connection is None:
            raise OpsError("MISSING_CONNECTION", "connection %r is not registered" % (wanted,))
        targets = [connection]
    else:
        targets = sorted(state["connections"].values(), key=lambda row: row["id"])
        if not targets:
            raise OpsError(
                "BAD_ARGS",
                "no connection to check",
                hint="pass connection='<id>' or register one with contract_register_connection",
            )
    items = []
    for connection in targets:
        box_a = _obb(_component(state, connection["a"])["envelope"], "component %r" % connection["a"])
        box_b = _obb(_component(state, connection["b"])["envelope"], "component %r" % connection["b"])
        sat = _sat(box_a, box_b)
        penetration = sat["depth"] if sat["overlapping"] else 0.0
        distance = 0.0 if sat["overlapping"] else _box_distance(box_a, box_b)
        clearance = connection.get("clearance")
        if clearance is None:
            target = 0.0
            satisfied = distance <= tolerance and penetration <= tolerance
            residual = distance - target
        else:
            target = float(clearance)
            satisfied = abs(distance - target) <= tolerance
            residual = distance - target
        items.append(
            {
                "connection": connection["id"],
                "a": connection["a"],
                "b": connection["b"],
                "type": connection.get("type"),
                "distance": _r6(distance),
                "penetration": _r6(penetration),
                "clearance": None if clearance is None else float(clearance),
                "target": target,
                "residual": _r6(residual),
                "tolerance": tolerance,
                "satisfied": bool(satisfied),
                "interfering": bool(penetration > tolerance),
            }
        )
    return {
        "items": items,
        "connections": len(items),
        "unsatisfied": [item for item in items if not item["satisfied"]],
        "satisfied": all(item["satisfied"] for item in items),
        "tolerance": tolerance,
    }


def _mate(state, cargs):
    tolerance = _num(cargs.get("tolerance", CONTACT_TOL), "tolerance")
    angular = _num(cargs.get("angularTolerance", ANGULAR_TOL), "angularTolerance")
    wanted = cargs.get("connection")
    if wanted:
        connection = state["connections"].get(str(wanted))
        if connection is None:
            raise OpsError("MISSING_CONNECTION", "connection %r is not registered" % (wanted,))
        first, second = connection["a"], connection["b"]
        label = connection["id"]
    else:
        first, second = str(cargs.get("a") or ""), str(cargs.get("b") or "")
        if not first or not second:
            raise OpsError("BAD_ARGS", "mate_check needs connection='<id>' or both a and b")
        label = "%s|%s" % (first, second)
    box_a = _obb(_component(state, first)["envelope"], "component %r" % first)
    box_b = _obb(_component(state, second)["envelope"], "component %r" % second)

    pairs = []
    for i in range(3):
        for j in range(3):
            cosine = abs(_dot(box_a["axes"][i], box_b["axes"][j]))
            angle = math.degrees(math.acos(_clamp(cosine, -1.0, 1.0)))
            pairs.append({"aAxis": i, "bAxis": j, "angleDeg": round(angle, 6)})
    best = min(pairs, key=lambda row: row["angleDeg"])
    parallel = best["angleDeg"] <= angular

    sat = _sat(box_a, box_b)
    penetration = sat["depth"] if sat["overlapping"] else 0.0
    distance = 0.0 if sat["overlapping"] else _box_distance(box_a, box_b)
    coincident = distance <= tolerance
    return {
        "pair": label,
        "a": first,
        "b": second,
        "parallel": bool(parallel),
        "coincident": bool(coincident),
        "minAngleDeg": best["angleDeg"],
        "angularTolerance": angular,
        "distance": _r6(distance),
        "penetration": _r6(penetration),
        "tolerance": tolerance,
        "residuals": pairs,
        "satisfied": bool(parallel and coincident),
    }


def _envelope_check(state, cargs):
    unit = cargs.get("unit") if "unit" in cargs else state.get("unit")
    tolerance = _num(cargs.get("tolerance", 1e-9), "tolerance")
    items = []

    point = cargs.get("point")
    if point is not None:
        target_point = _vec(point, "point")
        if cargs.get("component"):
            identifier = str(cargs["component"])
            box = _obb(_component(state, identifier)["envelope"], "component %r" % identifier)
            inside, margin, slack = _point_in_box(target_point, box)
            items.append(
                {
                    "kind": "point-in-envelope",
                    "component": identifier,
                    "point": target_point,
                    "inside": bool(inside),
                    "margin": _r6(margin),
                    "margins": {"x": _r6(slack[0]), "y": _r6(slack[1]), "z": _r6(slack[2])},
                }
            )
        elif cargs.get("envelope") is not None:
            box = _obb(cargs["envelope"], "envelope")
            inside, margin, slack = _point_in_box(target_point, box)
            items.append(
                {
                    "kind": "point-in-envelope",
                    "component": None,
                    "point": target_point,
                    "inside": bool(inside),
                    "margin": _r6(margin),
                    "margins": {"x": _r6(slack[0]), "y": _r6(slack[1]), "z": _r6(slack[2])},
                }
            )
        else:
            raise OpsError("BAD_ARGS", "a point test needs component='<id>' or envelope={...}")

    inner, outer = cargs.get("inner"), cargs.get("outer")
    if inner is not None or outer is not None:
        if inner is None or outer is None:
            raise OpsError("BAD_ARGS", "containment needs both inner and outer")
        inner_box = _envelope_for(state, inner, "inner")
        outer_box = _envelope_for(state, outer, "outer")
        contained, margin = _box_in_box(inner_box, outer_box)
        items.append(
            {
                "kind": "envelope-in-envelope",
                "inner": inner if isinstance(inner, str) else "<inline>",
                "outer": outer if isinstance(outer, str) else "<inline>",
                "contained": bool(contained),
                "margin": _r6(margin),
            }
        )

    if not items:
        raise OpsError(
            "BAD_ARGS",
            "nothing to check",
            hint="pass point + component, point + envelope, or inner + outer",
        )

    def ok(item):
        if item["kind"] == "point-in-envelope":
            return item["inside"] or item["margin"] >= -tolerance
        return item["contained"] or item["margin"] >= -tolerance

    return {
        "items": items,
        "satisfied": all(ok(item) for item in items),
        "tolerance": tolerance,
        "unit": unit,
        "unitNote": _unit_note(unit),
    }


_CHECKS = {
    "interference": _interference,
    "interface": _interface,
    "mate": _mate,
    "envelope": _envelope_check,
}


def _run_check(state, kind, cargs):
    runner = _CHECKS.get(kind)
    if runner is None:
        raise OpsError(
            "BAD_ARGS",
            "unknown check kind %r" % (kind,),
            hint="allowed: %s" % ", ".join(sorted(_CHECKS)),
        )
    if not isinstance(cargs, dict):
        raise OpsError("BAD_ARGS", "args must be an object of check inputs")
    return runner(state, cargs)


def _evidence_scope(state, kind, cargs):
    """The components/connections a check actually read.

    Hashing the whole assembly would flag drift for a part the check never
    looked at; hashing only what was read keeps `verify` precise. Inline
    envelopes, points and tolerances live in `args`, which is hashed too.
    """
    components, connections = [], []

    def add_component(identifier):
        identifier = str(identifier)
        if identifier in state["components"] and identifier not in components:
            components.append(identifier)

    def add_connection(identifier):
        connection = state["connections"].get(str(identifier))
        if connection is None or connection["id"] in connections:
            return
        connections.append(connection["id"])
        add_component(connection["a"])
        add_component(connection["b"])

    if kind == "interference":
        pairs = cargs.get("pairs")
        if pairs is None:
            for identifier in sorted(state["components"]):
                add_component(identifier)
        else:
            for first, second in _pair_list(state, pairs):
                add_component(first)
                add_component(second)
    elif kind in ("interface", "mate"):
        if cargs.get("connection"):
            add_connection(cargs["connection"])
        elif kind == "interface":
            for identifier in sorted(state["connections"]):
                add_connection(identifier)
        else:
            for key in ("a", "b"):
                if cargs.get(key):
                    add_component(cargs[key])
    else:  # envelope
        for key in ("component", "inner", "outer"):
            value = cargs.get(key)
            if isinstance(value, str):
                add_component(value)
    return components, connections


def _evidence_hash(state, kind, cargs):
    """Content hash of the inputs a check saw: scoped envelopes, connections and args."""
    components, connections = _evidence_scope(state, kind, cargs)
    payload = {
        "kind": kind,
        "args": cargs,
        "components": {
            identifier: {"envelope": state["components"][identifier].get("envelope")}
            for identifier in components
        },
        "connections": {
            identifier: {
                "a": state["connections"][identifier].get("a"),
                "b": state["connections"][identifier].get("b"),
                "type": state["connections"][identifier].get("type"),
                "clearance": state["connections"][identifier].get("clearance"),
            }
            for identifier in connections
        },
    }
    return _sha(payload)


def _record_check(state, kind, cargs, result):
    record = {
        "id": "chk-%03d" % (len(state["checks"]) + 1),
        "kind": kind,
        "args": cargs,
        "at": stamp(),
        "satisfied": bool(result.get("satisfied")),
        "summary": _summarise(kind, result),
        "result": result,
    }
    state["checks"].append(record)
    return record


def _summarise(kind, result):
    if kind == "interference":
        return "%d pair(s), %d problem(s)" % (result.get("pairs", 0), len(result.get("problems") or []))
    if kind == "interface":
        return "%d connection(s), %d unsatisfied" % (
            result.get("connections", 0),
            len(result.get("unsatisfied") or []),
        )
    if kind == "mate":
        return "parallel=%s coincident=%s minAngleDeg=%s" % (
            result.get("parallel"),
            result.get("coincident"),
            result.get("minAngleDeg"),
        )
    return "%d item(s), satisfied=%s" % (len(result.get("items") or []), result.get("satisfied"))


def _apply_findings(state, kind, result):
    """A check leaves its problems open; a clean re-run closes them again."""
    if kind != "interference":
        return []
    problems = result.get("problems") or []
    examined = set()
    subjects = set()
    opened = []
    for item in result.get("items") or []:
        examined.add("%s|%s" % tuple(sorted((item["a"], item["b"]))))
    for item in problems:
        subject = "%s|%s" % tuple(sorted((item["a"], item["b"])))
        subjects.add(subject)
        opened.append(
            _open_finding(
                state,
                "INTERFERENCE",
                subject,
                "%s between %s and %s (penetration %s, axis %s)"
                % (item["class"], item["a"], item["b"], item["penetration"], item["axisName"]),
                refs={"a": item["a"], "b": item["b"], "class": item["class"]},
            )
        )
    closed = _close_resolved(state, "INTERFERENCE", examined - subjects)
    return {"opened": [finding["id"] for finding in opened], "closed": closed}


# --------------------------------------------------------------------------- #
# ops
# --------------------------------------------------------------------------- #


@registry.register(
    FAMILY,
    "status",
    kind="read",
    args=["assembly"],
    help="What is registered for this assembly: counts, stage, last advance/flip, store path.",
)
def contract_status(args):
    name = str(args.get("assembly") or "main")
    path = _path(name)
    state = read_json(path, None)
    if not isinstance(state, dict):
        return {
            "assembly": name,
            "registered": False,
            "storePath": path,
            "components": 0,
            "connections": 0,
            "checks": 0,
            "evidence": 0,
            "openFindings": 0,
            "ledger": 0,
            "stage": None,
            "advance": None,
            "lastFlip": None,
            "unit": None,
            "unitNote": _unit_note(None),
        }
    return {
        "assembly": state.get("assembly", name),
        "registered": True,
        "storePath": path,
        "components": len(state.get("components") or {}),
        "connections": len(state.get("connections") or {}),
        "checks": len(state.get("checks") or []),
        "evidence": len(state.get("evidence") or []),
        "openFindings": len(_open_findings(state)),
        "findings": len(state.get("findings") or []),
        "ledger": len(state.get("ledger") or []),
        "stage": state.get("stage"),
        "advance": state.get("advance"),
        "lastFlip": state.get("lastFlip"),
        "unit": state.get("unit"),
        "unitNote": _unit_note(state.get("unit")),
        "componentIds": sorted((state.get("components") or {}).keys()),
        "connectionIds": sorted((state.get("connections") or {}).keys()),
    }


@registry.register(
    FAMILY,
    "reset",
    kind="write",
    args=["assembly", "confirm", "stage", "unit"],
    help="Clear the registry for one assembly. Requires confirm=<assembly name> or confirm=true.",
)
def contract_reset(args):
    name = str(args.get("assembly") or "main")
    confirm = args.get("confirm")
    if not (confirm is True or str(confirm) == name):
        raise OpsError(
            "BAD_ARGS",
            "reset would drop every registered component, connection and piece of evidence",
            hint="pass confirm=true or confirm=%r to mean it" % name,
        )
    stage = args.get("stage")
    if stage is not None and stage not in STAGES:
        raise OpsError("BAD_ARGS", "stage must be one of %s" % ", ".join(STAGES))
    unit = args.get("unit")
    state = _new_state(name, unit)
    if stage:
        state["stage"] = stage
    _journal(state, "reset", {"assembly": name, "stage": state["stage"]})
    path = _save(state)
    return {"assembly": name, "reset": True, "storePath": path, "stage": state["stage"], "unit": unit}


@registry.register(
    FAMILY,
    "register_component",
    kind="write",
    args=["assembly", "id", "kind", "envelope", "tags", "overwrite", "note"],
    help="Register one component (id + kind + envelope). Duplicate ids are refused unless overwrite=true.",
)
def contract_register_component(args):
    identifier = str(args.get("id") or "").strip()
    if not identifier:
        raise OpsError("BAD_ARGS", "register_component needs a non-empty id")
    name = str(args.get("assembly") or "main")
    envelope = _obb(args.get("envelope"), "envelope")
    try:
        state = _load(name)
    except OpsError as exc:
        if exc.code != "NO_ASSEMBLY":
            raise
        state = _new_state(name)
    existing = state["components"].get(identifier)
    if existing is not None and not args.get("overwrite"):
        raise OpsError(
            "DUPLICATE_ID",
            "component %r is already registered in %r" % (identifier, name),
            hint="pass overwrite=true to replace it (this is a destructive change; "
            "contract_destructive_guard lists what it breaks)",
        )
    tags = args.get("tags")
    if tags is None:
        tags = []
    elif isinstance(tags, str):
        tags = [tags]
    elif not isinstance(tags, (list, tuple)):
        raise OpsError("BAD_ARGS", "tags must be a string or a list of strings")
    component = {
        "id": identifier,
        "kind": str(args.get("kind") or "part"),
        "tags": [str(tag) for tag in tags],
        "envelope": envelope,
        "note": str(args.get("note") or ""),
        "registeredAt": stamp(),
    }
    if existing is not None:
        component["registeredAt"] = existing.get("registeredAt") or component["registeredAt"]
        component["replacedAt"] = stamp()
    state["components"][identifier] = component
    _journal(
        state,
        "register_component",
        {"id": identifier, "kind": component["kind"], "overwrite": bool(existing)},
    )
    path = _save(state)
    return {
        "assembly": name,
        "id": identifier,
        "kind": component["kind"],
        "replaced": existing is not None,
        "components": len(state["components"]),
        "envelope": envelope,
        "storePath": path,
    }


@registry.register(
    FAMILY,
    "register_connection",
    kind="write",
    args=["assembly", "id", "a", "b", "type", "clearance", "overwrite", "note"],
    help="Declare a connection (bolt/mate/socket/interface) between two registered components.",
)
def contract_register_connection(args):
    name = str(args.get("assembly") or "main")
    first = str(args.get("a") or "").strip()
    second = str(args.get("b") or "").strip()
    if not first or not second:
        raise OpsError("BAD_ARGS", "register_connection needs both a and b")
    if first == second:
        raise OpsError("BAD_ARGS", "a connection needs two different components, got %r twice" % first)
    identifier = str(args.get("id") or "").strip() or ("%s--%s" % (first, second))
    kind = str(args.get("type") or "interface")
    allowed = ("bolt", "mate", "socket", "interface")
    if kind not in allowed:
        raise OpsError("BAD_ARGS", "type must be one of %s" % ", ".join(allowed))
    clearance = args.get("clearance")
    if clearance is not None:
        clearance = _num(clearance, "clearance")
        if clearance < 0:
            raise OpsError("BAD_ARGS", "clearance cannot be negative")
    state = _load(name)
    _component(state, first)
    _component(state, second)
    existing = state["connections"].get(identifier)
    if existing is not None and not args.get("overwrite"):
        raise OpsError(
            "DUPLICATE_ID",
            "connection %r already exists" % identifier,
            hint="pass overwrite=true to replace it",
        )
    connection = {
        "id": identifier,
        "a": first,
        "b": second,
        "type": kind,
        "clearance": clearance,
        "note": str(args.get("note") or ""),
        "registeredAt": stamp(),
        "reversed": False,
    }
    state["connections"][identifier] = connection
    _journal(state, "register_connection", {"id": identifier, "a": first, "b": second, "type": kind})
    path = _save(state)
    return {
        "assembly": name,
        "id": identifier,
        "a": first,
        "b": second,
        "type": kind,
        "clearance": clearance,
        "connections": len(state["connections"]),
        "storePath": path,
    }


@registry.register(
    FAMILY,
    "register_envelope",
    kind="write",
    args=["assembly", "id", "envelope", "items"],
    help="Attach or replace an envelope for one component, or bulk-load a list of {id, envelope}.",
)
def contract_register_envelope(args):
    name = str(args.get("assembly") or "main")
    items = args.get("items")
    try:
        state = _load(name)
    except OpsError as exc:
        if exc.code != "NO_ASSEMBLY":
            raise
        state = _new_state(name)

    if items is not None:
        if not isinstance(items, (list, tuple)) or not items:
            raise OpsError("BAD_ARGS", "items must be a non-empty list of {id, envelope}")
        written = []
        for index, item in enumerate(items):
            if not isinstance(item, dict) or not item.get("id"):
                raise OpsError("BAD_ARGS", "items[%d] needs an id" % index)
            identifier = str(item["id"])
            envelope = _obb(item.get("envelope"), "items[%d].envelope" % index)
            component = state["components"].get(identifier)
            if component is None:
                component = {
                    "id": identifier,
                    "kind": str(item.get("kind") or "part"),
                    "tags": [],
                    "envelope": envelope,
                    "note": "",
                    "registeredAt": stamp(),
                }
                state["components"][identifier] = component
            else:
                component["envelope"] = envelope
                component["envelopeUpdatedAt"] = stamp()
            written.append(identifier)
        _journal(state, "register_envelope", {"bulk": written})
        path = _save(state)
        return {
            "assembly": name,
            "bulk": True,
            "updated": written,
            "components": len(state["components"]),
            "storePath": path,
        }

    identifier = str(args.get("id") or "").strip()
    if not identifier:
        raise OpsError("BAD_ARGS", "register_envelope needs id + envelope, or items=[...]")
    if args.get("envelope") is None:
        raise OpsError("BAD_ARGS", "register_envelope needs an envelope")
    component = _component(state, identifier)
    component["envelope"] = _obb(args.get("envelope"), "envelope")
    component["envelopeUpdatedAt"] = stamp()
    _journal(state, "register_envelope", {"id": identifier})
    path = _save(state)
    return {
        "assembly": name,
        "id": identifier,
        "envelope": component["envelope"],
        "storePath": path,
    }


@registry.register(
    FAMILY,
    "check_envelope",
    kind="read",
    args=["assembly", "point", "component", "inner", "outer", "envelope", "tolerance", "unit"],
    help="Point-in-envelope / envelope-in-envelope containment with per-axis half-space margins.",
)
def contract_check_envelope(args):
    state = _load(args.get("assembly") or "main")
    cargs = {key: args[key] for key in ("point", "component", "inner", "outer", "envelope", "tolerance", "unit") if key in args}
    return _envelope_check(state, cargs)


@registry.register(
    FAMILY,
    "check_interference",
    kind="write",
    args=["assembly", "pairs", "contactTolerance", "floatTolerance", "unit"],
    help="Pairwise box overlap: SAT classification with penetration depth and axis.",
)
def contract_check_interference(args):
    state = _load(args.get("assembly") or "main")
    cargs = {
        key: args[key]
        for key in ("pairs", "contactTolerance", "floatTolerance", "unit")
        if key in args
    }
    result = _interference(state, cargs)
    unit = cargs.get("unit") if "unit" in cargs else state.get("unit")
    result["unit"] = unit
    result["unitNote"] = _unit_note(unit)
    changed = _apply_findings(state, "interference", result)
    record = _record_check(state, "interference", cargs, result)
    _journal(state, "check_interference", {"check": record["id"], "problems": len(result["problems"])})
    _save(state)
    result.update({"check": record["id"], "findings": changed, "openFindings": len(_open_findings(state))})
    return result


@registry.register(
    FAMILY,
    "check_interface",
    kind="read",
    args=["assembly", "connection", "tolerance"],
    help="Does the pair behind a connection actually touch (or sit at its declared clearance)?",
)
def contract_check_interface(args):
    state = _load(args.get("assembly") or "main")
    cargs = {key: args[key] for key in ("connection", "tolerance") if key in args}
    return _interface(state, cargs)


@registry.register(
    FAMILY,
    "destructive_guard",
    kind="write",
    args=["assembly", "components", "operation", "confirm", "note"],
    help="List what a proposed change breaks; returns the confirm token instead of proceeding.",
)
def contract_destructive_guard(args):
    state = _load(args.get("assembly") or "main")
    components = args.get("components")
    if isinstance(components, str):
        components = [components]
    if not isinstance(components, (list, tuple)) or not components:
        raise OpsError("BAD_ARGS", "destructive_guard needs components=[id, ...]")
    ids = []
    for item in components:
        identifier = str(item)
        _component(state, identifier)
        ids.append(identifier)
    operation = str(args.get("operation") or "remove")
    allowed_ops = ("remove", "replace", "move")
    if operation not in allowed_ops:
        raise OpsError("BAD_ARGS", "operation must be one of %s" % ", ".join(allowed_ops))

    breaks = [
        {
            "kind": "component",
            "id": identifier,
            "why": "would be %s" % ("removed" if operation == "remove" else "changed by " + operation),
        }
        for identifier in ids
    ]
    for connection in sorted(state["connections"].values(), key=lambda row: row["id"]):
        touched = [end for end in (connection["a"], connection["b"]) if end in ids]
        if touched:
            breaks.append(
                {
                    "kind": "connection",
                    "id": connection["id"],
                    "why": "endpoint %s would change" % ", ".join(touched),
                }
            )
    for entry in state["evidence"]:
        scope = entry.get("scope") or {}
        touched = sorted(set(scope.get("components") or []) & set(ids))
        if touched:
            breaks.append(
                {
                    "kind": "evidence",
                    "id": entry["id"],
                    "why": "its recorded hash covers %s, which this change would alter" % ", ".join(touched),
                }
            )
    for finding in _open_findings(state):
        if finding["subject"] in ids or any(end in ids for end in finding["subject"].split("|")):
            breaks.append({"kind": "finding", "id": finding["id"], "why": "refers to %s" % finding["subject"]})

    token = "guard-" + _sha({"assembly": state["assembly"], "ids": sorted(ids), "operation": operation})[:12]
    confirm = args.get("confirm")
    allowed = str(confirm) == token
    payload = {"ids": sorted(ids), "operation": operation, "allowed": allowed, "breaks": len(breaks)}
    _journal(state, "destructive_guard", payload)
    path = _save(state)
    result = {
        "assembly": state["assembly"],
        "operation": operation,
        "components": ids,
        "allowed": allowed,
        "refused": not allowed,
        "requiredConfirm": None if allowed else token,
        "confirmToken": token,
        "breaks": breaks,
        "note": str(args.get("note") or ""),
        "storePath": path,
    }
    if not allowed:
        result["hint"] = (
            "this is a guard, not a warning: nothing was changed. Repeat the call with "
            "confirm=%r once the breakage is accepted." % token
        )
    return result


@registry.register(
    FAMILY,
    "evidence",
    kind="write",
    args=["assembly", "kind", "args", "note"],
    help="Run a check and record its result with a content hash of the inputs it saw.",
)
def contract_evidence(args):
    state = _load(args.get("assembly") or "main")
    kind = str(args.get("kind") or "").strip()
    if kind not in _CHECKS:
        raise OpsError(
            "BAD_ARGS",
            "unknown check kind %r" % (kind,),
            hint="allowed: %s" % ", ".join(sorted(_CHECKS)),
        )
    cargs = args.get("args")
    if cargs is None:
        cargs = {}
    if not isinstance(cargs, dict):
        raise OpsError("BAD_ARGS", "args must be an object of check inputs")
    result = _run_check(state, kind, cargs)
    record = _record_check(state, kind, cargs, result)
    components, connections = _evidence_scope(state, kind, cargs)
    entry = {
        "id": "ev-%03d" % (len(state["evidence"]) + 1),
        "check": record["id"],
        "kind": kind,
        "args": cargs,
        "scope": {"components": components, "connections": connections},
        "hash": _evidence_hash(state, kind, cargs),
        "at": stamp(),
        "satisfied": bool(result.get("satisfied")),
        "summary": record["summary"],
        "note": str(args.get("note") or ""),
        "stale": False,
    }
    state["evidence"].append(entry)
    _journal(state, "evidence", {"id": entry["id"], "kind": kind, "hash": entry["hash"]})
    path = _save(state)
    return {
        "assembly": state["assembly"],
        "evidence": entry,
        "result": result,
        "storePath": path,
    }


@registry.register(
    FAMILY,
    "ledger",
    kind="read",
    args=["assembly", "limit", "offset"],
    help="Append-only action log (id, time, action, payload hash), newest last, pageable.",
)
def contract_ledger(args):
    state = _load(args.get("assembly") or "main")
    entries = state["ledger"]
    limit = int(_num(args.get("limit", 50), "limit"))
    offset = int(_num(args.get("offset", 0), "offset"))
    if limit <= 0:
        raise OpsError("BAD_ARGS", "limit must be positive")
    if offset < 0:
        raise OpsError("BAD_ARGS", "offset cannot be negative")
    page = entries[offset:offset + limit]
    return {
        "assembly": state["assembly"],
        "entries": page,
        "total": len(entries),
        "offset": offset,
        "limit": limit,
        "nextOffset": offset + len(page) if offset + len(page) < len(entries) else None,
        "appendOnly": True,
    }


@registry.register(
    FAMILY,
    "report",
    kind="write",
    args=["assembly", "path"],
    help="Structured snapshot of the contract (components, connections, checks, evidence, findings).",
)
def contract_report(args):
    state = _load(args.get("assembly") or "main")
    components = []
    for identifier, component in sorted(state["components"].items()):
        envelope = component.get("envelope") or {}
        components.append(
            {
                "id": identifier,
                "kind": component.get("kind"),
                "tags": component.get("tags") or [],
                "type": envelope.get("type"),
                "center": envelope.get("center"),
                "size": envelope.get("size"),
                "aabb": envelope.get("aabb"),
            }
        )
    connections = [
        {
            "id": connection["id"],
            "a": connection["a"],
            "b": connection["b"],
            "type": connection.get("type"),
            "clearance": connection.get("clearance"),
            "reversed": connection.get("reversed", False),
        }
        for connection in sorted(state["connections"].values(), key=lambda row: row["id"])
    ]
    open_findings = _open_findings(state)
    report = {
        "assembly": state["assembly"],
        "generatedAt": stamp(),
        "stage": state.get("stage"),
        "unit": state.get("unit"),
        "unitNote": _unit_note(state.get("unit")),
        "storePath": _path(state["assembly"]),
        "components": components,
        "componentCount": len(components),
        "connections": connections,
        "connectionCount": len(connections),
        "checks": [
            {"id": row["id"], "kind": row["kind"], "at": row["at"], "satisfied": row["satisfied"], "summary": row["summary"]}
            for row in state["checks"]
        ],
        "checkCount": len(state["checks"]),
        "evidence": [
            {
                "id": row["id"],
                "kind": row["kind"],
                "at": row["at"],
                "hash": row["hash"],
                "satisfied": row["satisfied"],
                "stale": row.get("stale", False),
                "summary": row["summary"],
            }
            for row in state["evidence"]
        ],
        "evidenceCount": len(state["evidence"]),
        "findings": {
            "open": open_findings,
            "openCount": len(open_findings),
            "total": len(state["findings"]),
        },
        "advance": state.get("advance"),
        "lastFlip": state.get("lastFlip"),
        "ledger": {"entries": len(state["ledger"]), "last": state["ledger"][-1] if state["ledger"] else None},
        "verdict": "open findings" if open_findings else "no open findings",
    }
    path = args.get("path")
    if path:
        target = str(path)
        try:
            if target.lower().endswith(".md"):
                text = _report_markdown(report)
                directory = __import__("os").path.dirname(target)
                if directory:
                    __import__("os").makedirs(directory, exist_ok=True)
                with open(target, "w", encoding="utf-8") as handle:
                    handle.write(text)
            else:
                write_json(target, report)
                directory = __import__("os").path.dirname(target)
                if directory and not __import__("os").path.exists(directory):
                    __import__("os").makedirs(directory, exist_ok=True)
        except OSError as exc:
            raise OpsError(
                "NO_STORE",
                "cannot write the report: %s" % exc,
                hint="pass a writable path or omit 'path'",
            ) from exc
        report["reportPath"] = target
    return report


def _report_markdown(report):
    lines = ["# Contract report: %s" % report["assembly"], ""]
    lines.append("- stage: %s" % report.get("stage"))
    lines.append("- unit: %s" % (report.get("unit") or "null (unitless)"))
    lines.append("- components: %d, connections: %d, checks: %d, evidence: %d"
                 % (report["componentCount"], report["connectionCount"], report["checkCount"], report["evidenceCount"]))
    lines.append("- verdict: %s" % report["verdict"])
    lines.append("")
    lines.append("## Components")
    lines.append("")
    lines.append("| id | kind | center | size |")
    lines.append("| --- | --- | --- | --- |")
    for component in report["components"]:
        lines.append(
            "| %s | %s | %s | %s |"
            % (
                component["id"],
                component["kind"],
                _fmt(component["center"]),
                _fmt(component["size"]),
            )
        )
    lines.append("")
    lines.append("## Connections")
    lines.append("")
    lines.append("| id | a | b | type | clearance | reversed |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for connection in report["connections"]:
        lines.append(
            "| %s | %s | %s | %s | %s | %s |"
            % (
                connection["id"],
                connection["a"],
                connection["b"],
                connection["type"],
                connection["clearance"],
                connection["reversed"],
            )
        )
    lines.append("")
    lines.append("## Evidence")
    lines.append("")
    lines.append("| id | kind | at | satisfied | hash |")
    lines.append("| --- | --- | --- | --- | --- |")
    for entry in report["evidence"]:
        lines.append(
            "| %s | %s | %s | %s | %s |"
            % (entry["id"], entry["kind"], entry["at"], entry["satisfied"], entry["hash"][:16])
        )
    lines.append("")
    lines.append("## Open findings")
    lines.append("")
    if not report["findings"]["open"]:
        lines.append("None.")
    for finding in report["findings"]["open"]:
        lines.append("- %s %s: %s" % (finding["id"], finding["code"], finding["message"]))
    return "\n".join(lines) + "\n"


def _fmt(value):
    if value is None:
        return "-"
    return "(" + ", ".join("%g" % item for item in value) + ")"


@registry.register(
    FAMILY,
    "verify",
    kind="read",
    args=["assembly", "evidence"],
    help="Re-run recorded evidence against the current state and report drift.",
)
def contract_verify(args):
    state = _load(args.get("assembly") or "main")
    wanted = args.get("evidence")
    if isinstance(wanted, str):
        wanted = [wanted]
    if wanted is not None and not isinstance(wanted, (list, tuple)):
        raise OpsError("BAD_ARGS", "evidence must be an id or a list of ids")
    drifting = []
    checked = []
    for entry in state["evidence"]:
        if wanted is not None and entry["id"] not in wanted:
            continue
        checked.append(entry["id"])
        current = _evidence_hash(state, entry["kind"], entry.get("args") or {})
        if current != entry["hash"]:
            drifting.append(
                {
                    "code": "EVIDENCE_STALE",
                    "evidence": entry["id"],
                    "why": "the inputs a check saw are no longer what is registered "
                    "(a component moved, was replaced or a connection changed)",
                    "recordedHash": entry["hash"],
                    "currentHash": current,
                }
            )
            continue
        try:
            result = _run_check(state, entry["kind"], entry.get("args") or {})
        except OpsError as exc:
            drifting.append(
                {"code": "CHECK_FAILED", "evidence": entry["id"], "why": "%s: %s" % (exc.code, exc.message)}
            )
            continue
        if bool(result.get("satisfied")) != bool(entry.get("satisfied")):
            drifting.append(
                {
                    "code": "VERDICT_CHANGED",
                    "evidence": entry["id"],
                    "why": "the check now says satisfied=%s (recorded %s)"
                    % (result.get("satisfied"), entry.get("satisfied")),
                }
            )
    missing = []
    if wanted is not None:
        known = {entry["id"] for entry in state["evidence"]}
        missing = [identifier for identifier in wanted if identifier not in known]
    open_findings = _open_findings(state)
    return {
        "assembly": state["assembly"],
        "evidence": len(checked),
        "checked": checked,
        "drift": drifting,
        "missing": missing,
        "ok": not drifting and not missing,
        "openFindings": len(open_findings),
        "verdict": "drift" if drifting else ("missing evidence" if missing else "matches"),
        "checkedAt": stamp(),
    }


@registry.register(
    FAMILY,
    "flip",
    kind="write",
    args=["assembly", "connection", "note"],
    help="Invert a connection's direction, carrying its evidence as re-verified or stale.",
)
def contract_flip(args):
    state = _load(args.get("assembly") or "main")
    identifier = args.get("connection")
    if not identifier:
        raise OpsError("BAD_ARGS", "flip needs connection='<id>'")
    connection = state["connections"].get(str(identifier))
    if connection is None:
        raise OpsError("MISSING_CONNECTION", "connection %r is not registered" % (identifier,))
    before = (connection["a"], connection["b"])
    connection["a"], connection["b"] = before[1], before[0]
    connection["reversed"] = not connection.get("reversed", False)
    connection["flippedAt"] = stamp()

    try:
        result = _interface(state, {"connection": connection["id"]})
        still_holds = bool(result.get("satisfied"))
    except OpsError:
        result = None
        still_holds = False

    reverified, stale = [], []
    for entry in state["evidence"]:
        cargs = entry.get("args") or {}
        touches = str(cargs.get("connection") or "") == connection["id"]
        if not touches:
            continue
        if still_holds:
            entry["hash"] = _evidence_hash(state, entry["kind"], cargs)
            entry["reverifiedAt"] = stamp()
            entry["stale"] = False
            reverified.append(entry["id"])
        else:
            entry["stale"] = True
            entry["staleReason"] = "connection %s was flipped and its interface check no longer passes" % connection["id"]
            stale.append(entry["id"])

    state["lastFlip"] = {
        "connection": connection["id"],
        "from": list(before),
        "to": [connection["a"], connection["b"]],
        "at": connection["flippedAt"],
        "reverified": reverified,
        "stale": stale,
        "note": str(args.get("note") or ""),
    }
    _journal(state, "flip", {"connection": connection["id"], "from": list(before), "to": [connection["a"], connection["b"]]})
    path = _save(state)
    return {
        "assembly": state["assembly"],
        "connection": connection["id"],
        "from": list(before),
        "to": [connection["a"], connection["b"]],
        "reversed": connection["reversed"],
        "reverifiedEvidence": reverified,
        "staleEvidence": stale,
        "interface": result,
        "marking": "re-verified" if still_holds else "stale",
        "storePath": path,
    }


@registry.register(
    FAMILY,
    "advance",
    kind="write",
    args=["assembly", "to", "note"],
    help="Move the assembly to the next stage; refuses while any finding is open.",
)
def contract_advance(args):
    state = _load(args.get("assembly") or "main")
    current = state.get("stage") or STAGES[0]
    if current not in STAGES:
        raise OpsError("BAD_ARGS", "the stored stage %r is not in %s" % (current, ", ".join(STAGES)))
    target = args.get("to")
    if target is None:
        index = STAGES.index(current) + 1
        if index >= len(STAGES):
            raise OpsError(
                "ALREADY_FINAL",
                "assembly %r is already at the final stage %r" % (state["assembly"], current),
                hint="call contract_reset to start a new cycle",
            )
        target = STAGES[index]
    if target not in STAGES:
        raise OpsError("BAD_ARGS", "to must be one of %s" % ", ".join(STAGES))
    if STAGES.index(target) <= STAGES.index(current):
        raise OpsError(
            "BAD_ARGS",
            "advance only moves forward: %r -> %r is backwards" % (current, target),
            hint="use contract_reset(stage=...) to move back deliberately",
        )
    open_findings = _open_findings(state)
    if open_findings:
        raise OpsError(
            "OPEN_FINDINGS",
            "%d open finding(s) block the move from %r to %r" % (len(open_findings), current, target),
            hint="fix the geometry and re-run the check that raised them (a clean re-run closes "
            "the finding), then advance again",
            findings=[
                {"id": row["id"], "code": row["code"], "subject": row["subject"]} for row in open_findings
            ],
        )
    state["stage"] = target
    state["advance"] = {"from": current, "to": target, "at": stamp(), "note": str(args.get("note") or "")}
    _journal(state, "advance", {"from": current, "to": target})
    path = _save(state)
    return {
        "assembly": state["assembly"],
        "from": current,
        "to": target,
        "stage": target,
        "stages": STAGES,
        "storePath": path,
    }


@registry.register(
    FAMILY,
    "mate_check",
    kind="read",
    args=["assembly", "connection", "a", "b", "tolerance", "angularTolerance"],
    help="Are the two surfaces of a mate parallel and coincident? Reports the residuals.",
)
def contract_mate_check(args):
    state = _load(args.get("assembly") or "main")
    cargs = {
        key: args[key]
        for key in ("connection", "a", "b", "tolerance", "angularTolerance")
        if key in args
    }
    return _mate(state, cargs)


@registry.register(
    FAMILY,
    "fit_help",
    kind="read",
    args=[],
    help="The definition of 'fit' this family uses, and the tolerances it applies.",
)
def contract_fit_help(_args):
    text = (
        "contract: what 'fit' means here\n"
        "\n"
        "An interface fits when the measured gap between the two envelopes is inside\n"
        "the declared clearance by no more than the tolerance:\n"
        "    |distance - clearance| <= tolerance        (clearance declared)\n"
        "    distance <= tolerance                      (no clearance: they must touch)\n"
        "and the two envelopes never interpenetrate by more than contactTolerance.\n"
        "\n"
        "A mate fits when, in addition, at least one axis pair of the two boxes is\n"
        "parallel within angularTolerance degrees and the surfaces are coincident\n"
        "within tolerance.\n"
        "\n"
        "A pair is classified as:\n"
        "    interference  overlapping by more than contactTolerance\n"
        "    contact       overlapping, or separated by at most contactTolerance\n"
        "    gap           separated by at most floatTolerance\n"
        "    floating      separated by more than floatTolerance\n"
        "    contained     one envelope entirely swallows the other\n"
        "\n"
        "Defaults: contactTolerance=%g, floatTolerance=%g, angularTolerance=%g degrees.\n"
        "They are policy, not measurement: pass your own and the result echoes them.\n"
        "Distances are in the caller's unit. An assembly with no unit reports unit=null;\n"
        "nothing here converts to millimetres on a guess.\n" % (CONTACT_TOL, FLOAT_TOL, ANGULAR_TOL)
    )
    return {
        "family": FAMILY,
        "text": text,
        "tolerances": {
            "contactTolerance": CONTACT_TOL,
            "floatTolerance": FLOAT_TOL,
            "angularTolerance": ANGULAR_TOL,
            "unit": None,
        },
        "classes": ["interference", "contact", "gap", "floating", "contained"],
        "unit": None,
        "unitNote": _unit_note(None),
    }


@registry.register(
    FAMILY,
    "interference_report",
    kind="write",
    args=["assembly", "path", "limit"],
    help="Human-readable interference summary from the latest pairwise check.",
)
def contract_interference_report(args):
    state = _load(args.get("assembly") or "main")
    limit = int(_num(args.get("limit", 20), "limit"))
    if limit <= 0:
        raise OpsError("BAD_ARGS", "limit must be positive")
    checks = [row for row in state["checks"] if row["kind"] == "interference"]
    if not checks:
        raise OpsError(
            "NO_CHECK",
            "no interference check has been recorded for assembly %r" % state["assembly"],
            hint="run contract_check_interference (or contract_evidence kind='interference') first",
        )
    latest = checks[-1]
    result = latest["result"]
    unit = result.get("unit")
    lines = ["interference report: %s" % state["assembly"], ""]
    lines.append(
        "checked %s; %d pair(s); contactTolerance=%s floatTolerance=%s; unit=%s"
        % (
            latest["at"],
            result.get("pairs", 0),
            result.get("contactTolerance"),
            result.get("floatTolerance"),
            unit or "null",
        )
    )
    if not unit:
        lines.append("(unitless: no scale was supplied, so no value was converted to millimetres)")
    lines.append("")
    problems = result.get("problems") or []
    if problems:
        lines.append("PROBLEMS (%d)" % len(problems))
        for item in problems[:limit]:
            lines.append(
                "  %-12s %s <-> %s  penetration=%s  axis=%s"
                % (item["class"], item["a"], item["b"], item["penetration"], item["axisName"])
            )
    else:
        lines.append("PROBLEMS (0)")
    lines.append("")
    others = [item for item in result.get("items") or [] if item["class"] not in ("interference", "contained")]
    lines.append("OTHER PAIRS (%d)" % len(others))
    for item in others[:limit]:
        lines.append(
            "  %-12s %s <-> %s  distance=%s" % (item["class"], item["a"], item["b"], item["distance"])
        )
    open_findings = _open_findings(state)
    lines.append("")
    lines.append("open findings: %d" % len(open_findings))
    for finding in open_findings[:limit]:
        lines.append("  %s %s: %s" % (finding["id"], finding["code"], finding["message"]))
    text = "\n".join(lines) + "\n"
    target = args.get("path")
    if target:
        try:
            import os

            directory = os.path.dirname(str(target))
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(str(target), "w", encoding="utf-8") as handle:
                handle.write(text)
        except OSError as exc:
            raise OpsError("NO_STORE", "cannot write the report: %s" % exc) from exc
    return {
        "assembly": state["assembly"],
        "text": text,
        "check": latest["id"],
        "problems": problems,
        "openFindings": len(open_findings),
        "unit": unit,
        "unitNote": _unit_note(unit),
        "path": target,
    }


@registry.register(
    FAMILY,
    "help",
    kind="read",
    args=[],
    help="Cheat sheet for the contract family.",
)
def contract_help(_args):
    return {
        "family": FAMILY,
        "ops": [
            "status", "help", "reset", "register_component", "register_connection",
            "register_envelope", "check_envelope", "check_interference",
            "check_interface", "destructive_guard", "evidence", "ledger", "report",
            "verify", "flip", "advance", "mate_check", "fit_help",
            "interference_report",
        ],
        "text": (
            "contract: the engineering contract of an assembly\n"
            "\n"
            "  register_component   id + kind + envelope {size,center,rotation} | {min,max} | {corners}\n"
            "  register_connection  a <-> b, type bolt|mate|socket|interface, optional clearance\n"
            "  register_envelope    attach/replace one envelope, or bulk-load items=[{id,envelope}]\n"
            "  check_envelope       point-in-box and box-in-box with per-axis margins\n"
            "  check_interference   SAT pair test: interference|contact|gap|floating|contained,\n"
            "                       with penetration depth and the axis it was measured on\n"
            "  check_interface      does a declared connection actually meet (gap vs clearance)?\n"
            "  mate_check           parallel + coincident residuals for a mate pair\n"
            "  destructive_guard    lists what a change breaks and hands back a confirm token\n"
            "  evidence             run a check and record its result + a hash of the inputs\n"
            "  ledger               append-only log of every action (payload hash only)\n"
            "  verify               re-run the evidence against the current state, report drift\n"
            "  flip                 reverse a connection, carrying its evidence as re-verified or stale\n"
            "  advance              next stage; refuses while a finding is open\n"
            "  report               structured snapshot, optionally written to a file\n"
            "  interference_report  the human-readable summary of the latest pair check\n"
            "\n"
            "Everything is bpy-free and unit-agnostic: an assembly with no declared unit\n"
            "reports unit=null rather than inventing millimetres. Run fit_help for the\n"
            "definition of 'fit' and the default tolerances.\n"
        ),
        "stages": STAGES,
        "unit": None,
    }
