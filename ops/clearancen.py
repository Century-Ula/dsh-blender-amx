"""Clearance family (P6.4): how far apart are two declared parts?

This is a measurement, not a policy. ``clearance_check`` reports, for every pair
of declared parts, the distance between them and the unit that distance is in.
It never decides that a number is "too small" unless the caller supplied a
``minClearance`` threshold, and it never invents a unit: an undeclared unit is
reported as ``unit: null`` with an explicit note that the numbers are unitless.

Two measurements are available and both are named in the result:

``obb``
    The exact minimum distance between two oriented boxes (vertex/face and
    edge/edge candidates; for convex polytopes the minimum is attained at one of
    those). When the boxes overlap this degenerates to a penetration depth from
    a separating-axis test, with ``overlapping: true``.

``face-sampled``
    Used when a part also names a mesh file. Points are sampled on the triangles
    of A and the exact point-to-triangle distance to B is taken (and the reverse
    direction too). The result is an *upper bound* on the true surface distance,
    which the result says out loud; it is never presented as exact.

The geometry helpers are shared with ``ops/assemblyn.py`` rather than copied, so
the two families cannot disagree about what an envelope is.

Ops: clearance_check, clearance_selftest, clearance_help.
"""

import math

from . import registry
from .assemblyn import (
    _add,
    _box_distance,
    _clamp,
    _cross,
    _dot,
    _mul,
    _norm,
    _num,
    _obb,
    _read_parts,
    _r6,
    _sat,
    _sub,
    _triangulate,
)
from .errors import OpsError

FAMILY = "clearance"

APPROX_SAMPLED = (
    "face-sampled distance is an upper bound on the true surface distance: it can "
    "only overstate the clearance, never understate it"
)

APPROX_ENVELOPE = (
    "obb distance is exact for the declared boxes; if a box was derived from a mesh "
    "it is the mesh's axis-aligned envelope, not the mesh itself"
)

DEFAULT_MAX_TRIANGLES = 400


# --------------------------------------------------------------------------- #
# point / triangle
# --------------------------------------------------------------------------- #


def _closest_point_on_triangle(point, a, b, c):
    """Closest point on triangle abc to point (Ericson, Real-Time Collision Detection 5.1.5)."""
    ab = _sub(b, a)
    ac = _sub(c, a)
    ap = _sub(point, a)
    d1 = _dot(ab, ap)
    d2 = _dot(ac, ap)
    if d1 <= 0.0 and d2 <= 0.0:
        return list(a)
    bp = _sub(point, b)
    d3 = _dot(ab, bp)
    d4 = _dot(ac, bp)
    if d3 >= 0.0 and d4 <= d3:
        return list(b)
    vc = d1 * d4 - d3 * d2
    if vc <= 0.0 and d1 >= 0.0 and d3 <= 0.0:
        denominator = d1 - d3
        return _add(a, _mul(ab, d1 / denominator)) if denominator else list(a)
    cp = _sub(point, c)
    d5 = _dot(ab, cp)
    d6 = _dot(ac, cp)
    if d6 >= 0.0 and d5 <= d6:
        return list(c)
    vb = d5 * d2 - d1 * d6
    if vb <= 0.0 and d2 >= 0.0 and d6 <= 0.0:
        denominator = d2 - d6
        return _add(a, _mul(ac, d2 / denominator)) if denominator else list(a)
    va = d3 * d6 - d5 * d4
    if va <= 0.0 and (d4 - d3) >= 0.0 and (d5 - d6) >= 0.0:
        denominator = (d4 - d3) + (d5 - d6)
        return _add(b, _mul(_sub(c, b), (d4 - d3) / denominator)) if denominator else list(b)
    denominator = va + vb + vc
    if denominator == 0.0:
        return list(a)
    inverse = 1.0 / denominator
    v = vb * inverse
    w = vc * inverse
    return _add(a, _add(_mul(ab, v), _mul(ac, w)))


def _point_triangle_distance(point, a, b, c):
    return _norm(_sub(point, _closest_point_on_triangle(point, a, b, c)))


# --------------------------------------------------------------------------- #
# parts
# --------------------------------------------------------------------------- #


def _part_list(parts):
    if not isinstance(parts, (list, tuple)) or len(parts) < 2:
        raise OpsError(
            "BAD_ARGS",
            "'parts' must list at least two declared parts",
            hint="each part is {id, envelope: {size, center?, rotation?} | {min, max}}",
        )
    declared = []
    seen = set()
    for index, item in enumerate(parts):
        if not isinstance(item, dict):
            raise OpsError("BAD_ARGS", "parts[%d] must be an object" % index)
        identifier = str(item.get("id") or "").strip()
        if not identifier:
            raise OpsError("BAD_ARGS", "parts[%d] needs an 'id'" % index)
        if identifier in seen:
            raise OpsError("BAD_ARGS", "part id %r is declared twice" % identifier)
        seen.add(identifier)
        envelope = item.get("envelope", item)
        box = _obb(envelope, "parts[%d](%s).envelope" % (index, identifier))
        declared.append({"id": identifier, "obb": box, "mesh": item.get("mesh"), "z": index})
    return declared


def _sampled_points(vertices, faces, samples, limit):
    """Points on the triangles of a mesh, plus the cost this actually incurred."""
    triangles = []
    for face in faces:
        triangles.extend(_triangulate(face))
    total = len(triangles)
    if total > limit:
        stride = max(1, int(math.ceil(total / float(limit))))
        triangles = triangles[::stride]
    step = max(1, int(samples))
    points = []
    for a, b, c in triangles:
        va, vb, vc = vertices[a], vertices[b], vertices[c]
        points.append(_mul(_add(_add(va, vb), vc), 1.0 / 3.0))
        for i in range(step + 1):
            for j in range(step + 1 - i):
                wa = (step - i - j) / float(step)
                wb = i / float(step)
                wc = j / float(step)
                point = [
                    va[0] * wa + vb[0] * wb + vc[0] * wc,
                    va[1] * wa + vb[1] * wb + vc[1] * wc,
                    va[2] * wa + vb[2] * wb + vc[2] * wc,
                ]
                points.append(point)
    return points, triangles, total


def _sampled_clearance(first, second, samples, limit):
    parts_a = _read_parts(first["mesh"])
    parts_b = _read_parts(second["mesh"])
    triangles_a = []
    vertices_a = []
    for part in parts_a:
        offset = len(vertices_a)
        vertices_a.extend(part["vertices"])
        for face in part["faces"]:
            for triangle in _triangulate(face):
                triangles_a.append(tuple(index + offset for index in triangle))
    vertices_b = []
    triangles_b = []
    for part in parts_b:
        offset = len(vertices_b)
        vertices_b.extend(part["vertices"])
        for face in part["faces"]:
            for triangle in _triangulate(face):
                triangles_b.append(tuple(index + offset for index in triangle))
    if not triangles_a or not triangles_b:
        raise OpsError("EMPTY_ASSEMBLY", "a supplied mesh has no triangle to sample")

    total_a, total_b = len(triangles_a), len(triangles_b)
    stride_a = max(1, int(math.ceil(total_a / float(limit))))
    stride_b = max(1, int(math.ceil(total_b / float(limit))))
    used_a = triangles_a[::stride_a]
    used_b = triangles_b[::stride_b]
    step = max(1, int(samples))

    def samples_of(vertices, triangles):
        points = []
        for a, b, c in triangles:
            va, vb, vc = vertices[a], vertices[b], vertices[c]
            points.append(_mul(_add(_add(va, vb), vc), 1.0 / 3.0))
            for i in range(step + 1):
                for j in range(step + 1 - i):
                    wa = (step - i - j) / float(step)
                    wb = i / float(step)
                    wc = j / float(step)
                    points.append([
                        va[0] * wa + vb[0] * wb + vc[0] * wc,
                        va[1] * wa + vb[1] * wb + vc[1] * wc,
                        va[2] * wa + vb[2] * wb + vc[2] * wc,
                    ])
        return points

    points_a = samples_of(vertices_a, used_a)
    points_b = samples_of(vertices_b, used_b)
    best = float("inf")
    for point in points_a:
        for tri in used_b:
            best = min(best, _point_triangle_distance(point, vertices_b[tri[0]], vertices_b[tri[1]], vertices_b[tri[2]]))
            if best == 0.0:
                break
        if best == 0.0:
            break
    for point in points_b:
        for tri in used_a:
            best = min(best, _point_triangle_distance(point, vertices_a[tri[0]], vertices_a[tri[1]], vertices_a[tri[2]]))
            if best == 0.0:
                break
        if best == 0.0:
            break
    return {
        "clearance": best,
        "samples": len(points_a) + len(points_b),
        "trianglesUsed": [len(used_a), len(used_b)],
        "trianglesTotal": [total_a, total_b],
        "reduced": len(used_a) < total_a or len(used_b) < total_b,
        "step": step,
    }


def _pair_clearance(first, second, samples, limit):
    sat = _sat(first["obb"], second["obb"])
    result = {
        "a": first["id"],
        "b": second["id"],
        "overlapping": bool(sat["overlapping"]),
        "axis": sat["axis"],
        "method": "obb",
    }
    if sat["overlapping"]:
        result["clearance"] = 0.0
        result["penetrationDepth"] = _r6(sat["depth"])
    else:
        result["clearance"] = _r6(_box_distance(first["obb"], second["obb"]))
    if first.get("mesh") and second.get("mesh"):
        sampled = _sampled_clearance(first, second, samples, limit)
        result["method"] = "face-sampled"
        result["sampled"] = {
            "clearance": _r6(sampled["clearance"]),
            "samples": sampled["samples"],
            "trianglesUsed": sampled["trianglesUsed"],
            "trianglesTotal": sampled["trianglesTotal"],
            "reduced": sampled["reduced"],
            "step": sampled["step"],
        }
        result["envelopeClearance"] = result["clearance"]
        result["clearance"] = _r6(sampled["clearance"])
        result["approximation"] = APPROX_SAMPLED
    else:
        result["approximation"] = APPROX_ENVELOPE
    return result


# --------------------------------------------------------------------------- #
# ops
# --------------------------------------------------------------------------- #


@registry.register(
    "clearance",
    "check",
    kind="read",
    args=["parts", "pairs", "unit", "minClearance", "samples", "maxTriangles"],
    help="Minimum distance (or penetration depth) between declared parts, as exact OBB distance and optionally as a face-sampled mesh distance; reports the pair, the value and the declared unit.",
)
def clearance_check(args):
    declared = _part_list(args.get("parts"))
    by_id = {item["id"]: item for item in declared}

    unit = args.get("unit")
    if unit is not None:
        unit = str(unit)

    wanted = args.get("pairs")
    if wanted is None:
        combinations = [
            (declared[first], declared[second])
            for first in range(len(declared))
            for second in range(first + 1, len(declared))
        ]
    else:
        if not isinstance(wanted, (list, tuple)) or not wanted:
            raise OpsError("BAD_ARGS", "'pairs' must be a non-empty list of [a, b] ids")
        combinations = []
        for entry in wanted:
            if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                raise OpsError("BAD_ARGS", "every entry of 'pairs' must be an [a, b] pair")
            first, second = str(entry[0]), str(entry[1])
            unknown = [item for item in (first, second) if item not in by_id]
            if unknown:
                raise OpsError(
                    "PART_MISSING",
                    "unknown part id(s): %s" % ", ".join(unknown),
                    hint="declared: %s" % ", ".join(sorted(by_id)),
                )
            if first == second:
                raise OpsError("BAD_ARGS", "a pair must name two different parts")
            combinations.append((by_id[first], by_id[second]))

    samples = _num(args.get("samples", 1), "samples")
    if samples < 1:
        raise OpsError("BAD_ARGS", "'samples' must be at least 1")
    limit = _num(args.get("maxTriangles", DEFAULT_MAX_TRIANGLES), "maxTriangles")
    if limit < 1:
        raise OpsError("BAD_ARGS", "'maxTriangles' must be at least 1")

    threshold = args.get("minClearance")
    if threshold is not None:
        threshold = _num(threshold, "minClearance")

    items = []
    for first, second in combinations:
        entry = _pair_clearance(first, second, int(samples), int(limit))
        entry["unit"] = unit
        if threshold is not None:
            if entry["overlapping"]:
                entry["belowMinimum"] = True
            else:
                entry["belowMinimum"] = entry["clearance"] < threshold
        items.append(entry)
    items.sort(key=lambda item: (item["a"], item["b"]))

    tightest = None
    for entry in items:
        if tightest is None or entry["clearance"] < tightest["clearance"]:
            tightest = {"a": entry["a"], "b": entry["b"], "clearance": entry["clearance"]}

    violations = [entry for entry in items if entry.get("belowMinimum")]
    return {
        "unit": unit,
        "unitNote": None if unit is not None else "no unit declared; every number is in the parts' own units",
        "pairs": items,
        "count": len(items),
        "minimum": tightest,
        "minClearance": threshold,
        "violations": violations,
        "violationCount": len(violations),
        "samples": int(samples),
        "approximation": APPROX_SAMPLED + "; " + APPROX_ENVELOPE,
    }


@registry.register(
    "clearance",
    "selftest",
    kind="read",
    args=[],
    help="Fixture-based self check for the clearance family (analytic box distances and a sampled mesh distance).",
)
def clearance_selftest(_args):
    cases = []

    def run(name, fn):
        try:
            fn()
        except OpsError:
            raise
        except Exception as exc:  # noqa: BLE001 - the selftest reports, it does not crash
            cases.append({"name": name, "ok": False, "detail": "%s: %s" % (type(exc).__name__, exc)})
        else:
            cases.append({"name": name, "ok": True, "detail": None})

    def box(center, size, rotation=None):
        envelope = {"size": list(size), "center": list(center)}
        if rotation is not None:
            envelope["rotation"] = list(rotation)
        return envelope

    def check(parts, **kwargs):
        return clearance_check(dict({"parts": parts}, **kwargs))

    def analytic_pair():
        result = check([
            {"id": "a", "envelope": box([0, 0, 0], [2, 2, 2])},
            {"id": "b", "envelope": box([5, 0, 0], [2, 2, 2])},
        ])
        value = result["pairs"][0]["clearance"]
        if abs(value - 3.0) > 1e-9:
            raise AssertionError("expected the analytic distance 3.0, got %r" % (value,))

    def unit_is_null_by_default():
        result = check([
            {"id": "a", "envelope": box([0, 0, 0], [2, 2, 2])},
            {"id": "b", "envelope": box([5, 0, 0], [2, 2, 2])},
        ])
        if result["unit"] is not None:
            raise AssertionError("an undeclared unit must stay null, got %r" % (result["unit"],))
        if result["pairs"][0]["unit"] is not None:
            raise AssertionError("the pair must echo unit: null")

    def unit_is_echoed():
        result = check([
            {"id": "a", "envelope": box([0, 0, 0], [2, 2, 2])},
            {"id": "b", "envelope": box([5, 0, 0], [2, 2, 2])},
        ], unit="mm")
        if result["unit"] != "mm":
            raise AssertionError("the declared unit must be echoed, got %r" % (result["unit"],))
        if result["unitNote"] is not None:
            raise AssertionError("a declared unit must not carry the unitless note")

    def overlapping_boxes():
        result = check([
            {"id": "a", "envelope": box([0, 0, 0], [4, 4, 4])},
            {"id": "b", "envelope": box([2, 0, 0], [4, 4, 4])},
        ])
        pair = result["pairs"][0]
        if not pair["overlapping"]:
            raise AssertionError("these boxes overlap")
        if pair["clearance"] != 0.0:
            raise AssertionError("an overlapping pair has clearance 0, got %r" % (pair["clearance"],))
        if pair["penetrationDepth"] != 2.0:
            raise AssertionError("expected a penetration depth of 2.0, got %r" % (pair["penetrationDepth"],))

    def touching_boxes():
        result = check([
            {"id": "a", "envelope": box([0, 0, 0], [2, 2, 2])},
            {"id": "b", "envelope": box([2, 0, 0], [2, 2, 2])},
        ])
        if result["pairs"][0]["clearance"] > 1e-9:
            raise AssertionError("touching boxes have clearance 0, got %r" % (result["pairs"][0]["clearance"],))

    def rotated_box_is_closer():
        axis_aligned = check([
            {"id": "a", "envelope": box([0, 0, 0], [2, 2, 2])},
            {"id": "b", "envelope": box([4, 0, 0], [2, 2, 2])},
        ])["pairs"][0]["clearance"]
        rotated = check([
            {"id": "a", "envelope": box([0, 0, 0], [2, 2, 2])},
            {"id": "b", "envelope": box([4, 0, 0], [2, 2, 2], rotation=[0, 0, 45])},
        ])["pairs"][0]["clearance"]
        expected = 4.0 - 1.0 - math.sqrt(2.0)
        if abs(rotated - expected) > 1e-6:
            raise AssertionError("expected %r for the 45-degree box, got %r" % (expected, rotated))
        if not rotated < axis_aligned:
            raise AssertionError("rotating a box by 45 degrees must reduce the clearance")

    def minimum_clearance_threshold():
        result = check([
            {"id": "a", "envelope": box([0, 0, 0], [2, 2, 2])},
            {"id": "b", "envelope": box([3, 0, 0], [2, 2, 2])},
        ], minClearance=2.0)
        pair = result["pairs"][0]
        if pair["clearance"] != 1.0:
            raise AssertionError("expected 1.0, got %r" % (pair["clearance"],))
        if not pair["belowMinimum"]:
            raise AssertionError("1.0 is below the declared minimum of 2.0")
        if result["violationCount"] != 1:
            raise AssertionError("expected one violation")

    def pair_filter_and_minimum():
        result = check([
            {"id": "a", "envelope": box([0, 0, 0], [2, 2, 2])},
            {"id": "b", "envelope": box([5, 0, 0], [2, 2, 2])},
            {"id": "c", "envelope": box([0, 0, 0], [2, 2, 2])},
        ], pairs=[["a", "b"]])
        if result["count"] != 1:
            raise AssertionError("the pair filter did not apply, got %r pairs" % (result["count"],))
        if result["minimum"]["a"] != "a" or result["minimum"]["b"] != "b":
            raise AssertionError("the minimum must name the measured pair: %r" % (result["minimum"],))

    def sampled_mesh_distance():
        import tempfile

        from .assemblyn import _write_fixture, _write_obj  # shared fixture builders

        try:
            directory = tempfile.mkdtemp(prefix="amx-clearance-")
        except OSError as exc:
            raise OpsError("NO_SCRATCH", "this environment denies temp writes (%s)" % exc) from exc
        try:
            first = _write_fixture(directory, "near.obj", (0, 0, 0), (2, 2, 2))
            second = _write_fixture(directory, "far.obj", (6, 0, 0), (8, 2, 2))
            result = check([
                {"id": "a", "envelope": box([0, 0, 0], [2, 2, 2]), "mesh": first},
                {"id": "b", "envelope": box([6, 0, 0], [2, 2, 2]), "mesh": second},
            ], samples=2)
            pair = result["pairs"][0]
            if pair["method"] != "face-sampled":
                raise AssertionError("a supplied mesh must switch the method, got %r" % (pair["method"],))
            if pair["sampled"]["clearance"] != 4.0:
                raise AssertionError("two 2-unit boxes 4 apart sample at 4.0, got %r" % (pair["sampled"]["clearance"],))
            if pair["envelopeClearance"] != 4.0:
                raise AssertionError("the envelope distance must also be reported")
        finally:
            import shutil

            shutil.rmtree(directory, ignore_errors=True)

    def refuses_missing_parts():
        try:
            clearance_check({"parts": [{"id": "only", "envelope": box([0, 0, 0], [1, 1, 1])}]})
        except OpsError as exc:
            if exc.code == "BAD_ARGS":
                return
            raise
        raise AssertionError("a single part cannot have a clearance")

    for name, fn in [
        ("analytic_pair", analytic_pair),
        ("unit_is_null_by_default", unit_is_null_by_default),
        ("unit_is_echoed", unit_is_echoed),
        ("overlapping_boxes", overlapping_boxes),
        ("touching_boxes", touching_boxes),
        ("rotated_box_is_closer", rotated_box_is_closer),
        ("minimum_clearance_threshold", minimum_clearance_threshold),
        ("pair_filter_and_minimum", pair_filter_and_minimum),
        ("sampled_mesh_distance", sampled_mesh_distance),
        ("refuses_missing_parts", refuses_missing_parts),
    ]:
        run(name, fn)

    ok = all(case["ok"] for case in cases)
    return {"ok": ok, "cases": cases, "count": len(cases), "assertions": len(cases)}


@registry.register(
    "clearance",
    "help",
    kind="read",
    args=[],
    help="Cheat sheet for the clearance family: arguments, methods used, and explicit non-goals.",
)
def clearance_help(_args):
    return {
        "family": "clearance",
        "text": (
            "clearance family: how far apart are two declared parts. clearance_check measures "
            "every pair of declared envelopes with an exact oriented-box distance (or a "
            "penetration depth when they overlap) and, when the parts also name mesh files, a "
            "face-sampled surface distance that is an upper bound. Every pair reports its value "
            "and its unit; unit stays null when the caller never declared one, and the family "
            "never invents millimetres."
        ),
        "ops": ["check", "selftest", "help"],
        "methods": ["obb", "face-sampled"],
        "nonGoals": [
            "no interference verdict: an overlap is reported as overlapping with a depth, not as a failure",
            "no tolerance policy beyond the caller's own minClearance",
            "no unit conversion, no scale guessing, no inch or millimetre defaults",
            "no exact triangle-to-triangle surface distance: the sampled value is a stated upper bound",
            "no clearance against a whole assembly at once: it measures the pairs you declare",
        ],
    }
