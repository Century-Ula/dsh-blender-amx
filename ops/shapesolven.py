"""shapesolve_* — fit a declared parametric surface family to points or a mesh.

Pure python on purpose: no numpy, no bpy, no eigen-solver dependency. The
families here are the ones whose least-squares algebra is simple enough to get
right in closed form:

    circle    2-D algebraic (Kasa) start + Gauss-Newton refinement
    cylinder  3-D axis from the covariance spectrum, radius from a projected circle fit
    sweep     cylinder fit plus the axial extent (a swept circular profile)
    sphere    algebraic 4x4 normal equations
    plane     total least squares (smallest covariance eigenvector)

Honesty rule: the residuals are recomputed from the parameters that are
returned, so a fit is never reported better than its own residual math. A family
this module cannot fit, or data that cannot identify one, is refused with
NOT_IMPLEMENTED instead of a fabricated result.
"""

import math
import os

from .errors import OpsError
from .registry import register

FAMILIES = ("circle", "cylinder", "sweep", "sphere", "plane")

REFUSALS = {
    "loft": "a section loft needs station topology (which point maps to which); this module only "
            "has a point cloud. Declare the stations and use sweep_build instead.",
    "section-loft": "same as loft: station correspondence is a modelling decision, not a fit.",
    "lofted": "same as loft.",
    "torus": "a torus fit needs two radii plus a full rotation axis and is not implemented.",
}

APPROXIMATIONS = [
    "cylinder/sweep pick the axis with the covariance 'odd eigenvalue out' rule; a point cloud "
    "whose three variances are all distinct but not elongated is refused rather than guessed",
    "the radius comes from one circle fit in the plane perpendicular to the axis, not from a "
    "joint nonlinear optimisation of axis and radius",
]

NON_GOALS = [
    "no station correspondence recovery (that is loft; refused with NOT_IMPLEMENTED)",
    "no torus, cone or NURBS fitting",
    "no bpy objects and no mesh import beyond OBJ vertex lines",
]


# --------------------------------------------------------------------------- linear algebra

def _solve_linear(matrix, rhs):
    """Gaussian elimination with partial pivoting; None when the system is singular."""
    size = len(matrix)
    work = [[float(value) for value in matrix[row]] + [float(rhs[row])] for row in range(size)]
    scale = max((abs(value) for row in matrix for value in row), default=0.0)
    if scale <= 0.0:
        return None
    for column in range(size):
        pivot = max(range(column, size), key=lambda row: abs(work[row][column]))
        if abs(work[pivot][column]) <= 1e-14 * scale:
            return None
        if pivot != column:
            work[column], work[pivot] = work[pivot], work[column]
        inverse = 1.0 / work[column][column]
        for row in range(column + 1, size):
            factor = work[row][column] * inverse
            if factor == 0.0:
                continue
            for entry in range(column, size + 1):
                work[row][entry] -= factor * work[column][entry]
    out = [0.0] * size
    for row in range(size - 1, -1, -1):
        total = work[row][size] - sum(work[row][entry] * out[entry] for entry in range(row + 1, size))
        out[row] = total / work[row][row]
    return out


def _matmul3(left, right):
    return [[sum(left[row][k] * right[k][col] for k in range(3)) for col in range(3)] for row in range(3)]


def _jacobi3(matrix, sweeps=32):
    """Deterministic cyclic Jacobi: eigenvalues and column eigenvectors of a symmetric 3x3."""
    work = [[float(value) for value in row] for row in matrix]
    vectors = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
    for _ in range(sweeps):
        if abs(work[0][1]) + abs(work[0][2]) + abs(work[1][2]) < 1e-18:
            break
        for p, q in ((0, 1), (0, 2), (1, 2)):
            if abs(work[p][q]) < 1e-20:
                continue
            theta = (work[q][q] - work[p][p]) / (2.0 * work[p][q])
            if theta >= 0.0:
                t = 1.0 / (theta + math.sqrt(theta * theta + 1.0))
            else:
                t = -1.0 / (-theta + math.sqrt(theta * theta + 1.0))
            c = 1.0 / math.sqrt(t * t + 1.0)
            s = t * c
            rotation = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
            rotation[p][p] = c
            rotation[q][q] = c
            rotation[p][q] = s
            rotation[q][p] = -s
            transposed = [[rotation[col][row] for col in range(3)] for row in range(3)]
            work = _matmul3(transposed, _matmul3(work, rotation))
            vectors = _matmul3(vectors, rotation)
    values = [work[0][0], work[1][1], work[2][2]]
    directions = [(vectors[0][index], vectors[1][index], vectors[2][index]) for index in range(3)]
    return values, directions


def _unit(vector, what):
    length = math.sqrt(vector[0] ** 2 + vector[1] ** 2 + vector[2] ** 2)
    if length < 1e-15:
        raise OpsError("NOT_IMPLEMENTED", "%s has zero length, so the fit is undefined" % what,
                       hint="the points are degenerate; give a spread-out sample")
    return (vector[0] / length, vector[1] / length, vector[2] / length)


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _complement(axis):
    """Same stated frame rule sweep uses: reference Z, fall back to Y."""
    reference = (0.0, 0.0, 1.0)
    if abs(_dot(axis, reference)) > 0.999:
        reference = (0.0, 1.0, 0.0)
    side = _unit(_cross(reference, axis), "frame side")
    up = _cross(axis, side)
    return side, up


def _r(value, digits=12):
    out = round(float(value) + 0.0, digits)
    return 0.0 if out == 0.0 else out


# --------------------------------------------------------------------------- data

def _obj_vertices(path):
    if not os.path.exists(path):
        raise OpsError("MISSING", "mesh %r does not exist" % path, hint="pass the path of a Wavefront .obj file")
    points = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.startswith("v "):
                    parts = line.split()
                    if len(parts) >= 4:
                        points.append((float(parts[1]), float(parts[2]), float(parts[3])))
    except (OSError, ValueError) as exc:
        raise OpsError("MISSING", "mesh %r cannot be read: %s" % (path, exc))
    if len(points) < 3:
        raise OpsError("NOT_IMPLEMENTED", "mesh %r has %d vertices; a fit needs at least 3" % (path, len(points)),
                       hint="export the target as an OBJ with vertex lines")
    return points


def _target_points(args):
    raw = args.get("points")
    if raw is None:
        mesh = args.get("mesh")
        if not mesh:
            raise OpsError("BAD_ARGS", "give 'points' (a list of [x, y, z]) or 'mesh' (an OBJ path)",
                           hint="shapesolve_solve needs target geometry")
        raw = _obj_vertices(str(mesh))
    if not isinstance(raw, list) or len(raw) < 3:
        raise OpsError("BAD_ARGS", "'points' needs at least 3 entries", hint="a fit needs 3 points minimum")
    points = []
    for index, item in enumerate(raw):
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            raise OpsError("BAD_ARGS", "point %d must be [x, y] or [x, y, z]" % index)
        try:
            x = float(item[0])
            y = float(item[1])
            z = float(item[2]) if len(item) > 2 else 0.0
        except (TypeError, ValueError):
            raise OpsError("BAD_ARGS", "point %d is not numeric" % index)
        points.append((x, y, z))
    return points


def _covariance(points):
    count = float(len(points))
    cx = sum(point[0] for point in points) / count
    cy = sum(point[1] for point in points) / count
    cz = sum(point[2] for point in points) / count
    matrix = [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
    for point in points:
        delta = (point[0] - cx, point[1] - cy, point[2] - cz)
        for row in range(3):
            for col in range(3):
                matrix[row][col] += delta[row] * delta[col]
    return [[value / count for value in row] for row in matrix], (cx, cy, cz)


def _residual_block(residuals):
    count = len(residuals)
    rms = math.sqrt(sum(value * value for value in residuals) / count)
    largest = max(residuals)
    if rms > largest + 1e-12:
        raise OpsError("OP_FAILED", "residual bookkeeping is inconsistent (rms %.12g > max %.12g)" % (rms, largest),
                       hint="this is a bug in shapesolve, not in the data")
    return {"rms": _r(rms), "max": _r(largest), "count": count}


# --------------------------------------------------------------------------- fits

def _fit_circle_2d(points, max_iterations, tol):
    count = float(len(points))
    sxx = sxy = syy = sx = sy = sz = sxz = syz = 0.0
    for x, y in points:
        z = x * x + y * y
        sxx += x * x
        sxy += x * y
        syy += y * y
        sx += x
        sy += y
        sz += z
        sxz += x * z
        syz += y * z
    solution = _solve_linear([[sxx, sxy, sx], [sxy, syy, sy], [sx, sy, count]], [sxz, syz, sz])
    if solution is None:
        raise OpsError("NOT_IMPLEMENTED", "the points are collinear, so a circle radius is not identifiable",
                       hint="sample more than one direction around the expected circle")
    a, b, c = solution
    cx = a / 2.0
    cy = b / 2.0
    inside = c + cx * cx + cy * cy
    if inside <= 0.0:
        raise OpsError("NOT_IMPLEMENTED", "the algebraic circle fit has no real radius",
                       hint="the points do not lie near any circle")
    radius = math.sqrt(inside)
    iterations = 1
    converged = False
    for _ in range(max_iterations):
        jtj = [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
        jtr = [0.0, 0.0, 0.0]
        for x, y in points:
            dx = x - cx
            dy = y - cy
            distance = math.hypot(dx, dy)
            if distance < 1e-15:
                distance = 1e-15
            residual = distance - radius
            jacobian = (-dx / distance, -dy / distance, -1.0)
            for row in range(3):
                jtr[row] += jacobian[row] * residual
                for col in range(3):
                    jtj[row][col] += jacobian[row] * jacobian[col]
        delta = _solve_linear(jtj, [-value for value in jtr])
        if delta is None:
            break
        cx += delta[0]
        cy += delta[1]
        radius += delta[2]
        iterations += 1
        if max(abs(value) for value in delta) < tol:
            converged = True
            break
    return cx, cy, radius, iterations, converged


def _circle_residuals(points, cx, cy, radius):
    return [abs(math.hypot(x - cx, y - cy) - radius) for x, y in points]


def _fit_circle(points, max_iterations, tol):
    depths = [point[2] for point in points]
    if max(depths) - min(depths) > 1e-9:
        raise OpsError("NOT_IMPLEMENTED", "circle fits 2-D (planar) points only",
                       hint="these points are not coplanar in Z; use family 'cylinder' for 3-D data")
    flat = [(point[0], point[1]) for point in points]
    cx, cy, radius, iterations, converged = _fit_circle_2d(flat, max_iterations, tol)
    residuals = _circle_residuals(flat, cx, cy, radius)
    return {
        "params": {"cx": _r(cx), "cy": _r(cy), "radius": _r(radius)},
        "residuals": _residual_block(residuals),
        "iterations": iterations,
        "converged": converged,
        "notes": ["circle fit is 2-D; every point must share one Z within 1e-9"],
    }


def _fit_plane(points, _max_iterations, _tol):
    matrix, centre = _covariance(points)
    values, directions = _jacobi3(matrix)
    order = sorted(range(3), key=lambda index: values[index])
    normal = _unit(directions[order[0]], "plane normal")
    offset = _dot(normal, centre)
    residuals = [abs(_dot(point, normal) - offset) for point in points]
    return {
        "params": {
            "normal": [_r(value) for value in normal],
            "offset": _r(offset),
            "center": [_r(value) for value in centre],
        },
        "residuals": _residual_block(residuals),
        "iterations": 1,
        "converged": True,
        "notes": ["plane is total least squares: the normal is the smallest covariance eigenvector"],
    }


def _fit_sphere(points, _max_iterations, _tol):
    count = float(len(points))
    sxx = sxy = sxz = syy = syz = szz = 0.0
    sx = sy = sz = 0.0
    sxr = syr = szr = 0.0
    for x, y, z in points:
        radius_sq = x * x + y * y + z * z
        sxx += x * x
        sxy += x * y
        sxz += x * z
        syy += y * y
        syz += y * z
        szz += z * z
        sx += x
        sy += y
        sz += z
        sxr += x * radius_sq
        syr += y * radius_sq
        szr += z * radius_sq
    matrix = [
        [sxx, sxy, sxz, sx],
        [sxy, syy, syz, sy],
        [sxz, syz, szz, sz],
        [sx, sy, sz, count],
    ]
    solution = _solve_linear(matrix, [-sxr, -syr, -szr, -(sxx + syy + szz)])
    if solution is None:
        raise OpsError("NOT_IMPLEMENTED", "the points are coplanar, so a sphere is not identifiable",
                       hint="sample points off a single plane")
    d, e, f, g = solution
    centre = (-d / 2.0, -e / 2.0, -f / 2.0)
    inside = centre[0] ** 2 + centre[1] ** 2 + centre[2] ** 2 - g
    if inside <= 0.0:
        raise OpsError("NOT_IMPLEMENTED", "the algebraic sphere fit has no real radius",
                       hint="the points do not lie near any sphere")
    radius = math.sqrt(inside)
    residuals = [
        abs(math.sqrt((x - centre[0]) ** 2 + (y - centre[1]) ** 2 + (z - centre[2]) ** 2) - radius)
        for x, y, z in points
    ]
    return {
        "params": {"center": [_r(value) for value in centre], "radius": _r(radius)},
        "residuals": _residual_block(residuals),
        "iterations": 1,
        "converged": True,
        "notes": ["sphere is an algebraic fit on x^2+y^2+z^2 + Dx + Ey + Fz + G = 0"],
    }


def _axis_from_spectrum(values, directions):
    order = sorted(range(3), key=lambda index: values[index])
    low, middle, high = order
    span = max(abs(values[high]), 1e-18)
    gap_low = abs(values[middle] - values[low])
    gap_high = abs(values[high] - values[middle])
    if gap_low <= 1e-9 * span and gap_high > 1e-9 * span:
        return _unit(directions[high], "axis"), "covariance: the other two axes are equal"
    if gap_high <= 1e-9 * span and gap_low > 1e-9 * span:
        return _unit(directions[low], "axis"), "covariance: the other two axes are equal"
    if gap_high > 1e-6 * span and gap_high >= gap_low:
        return _unit(directions[high], "axis"), "covariance: elongated cloud, largest axis"
    raise OpsError(
        "NOT_IMPLEMENTED",
        "the axis is not identifiable: the covariance spectrum is %.6g / %.6g / %.6g" % tuple(values),
        hint="a cylinder needs two equal cross-section variances; sample a full ring around a clear axis, "
             "or pass axis=[nx,ny,nz] explicitly",
    )


def _fit_cylinder(points, axis_hint, max_iterations, tol):
    matrix, centre = _covariance(points)
    values, directions = _jacobi3(matrix)
    if axis_hint is not None:
        axis = axis_hint
        axis_source = "declared by the caller"
    else:
        axis, axis_source = _axis_from_spectrum(values, directions)
    side, up = _complement(axis)
    flat = []
    for x, y, z in points:
        delta = (x - centre[0], y - centre[1], z - centre[2])
        flat.append((_dot(delta, side), _dot(delta, up)))
    cx, cy, radius, iterations, converged = _fit_circle_2d(flat, max_iterations, tol)
    axis_point = (
        centre[0] + side[0] * cx + up[0] * cy,
        centre[1] + side[1] * cx + up[1] * cy,
        centre[2] + side[2] * cx + up[2] * cy,
    )
    residuals = []
    for x, y, z in points:
        delta = (x - axis_point[0], y - axis_point[1], z - axis_point[2])
        along = _dot(delta, axis)
        perp = (delta[0] - axis[0] * along, delta[1] - axis[1] * along, delta[2] - axis[2] * along)
        residuals.append(abs(math.sqrt(_dot(perp, perp)) - radius))
    return {
        "axis": axis,
        "axisPoint": axis_point,
        "radius": radius,
        "iterations": iterations + 1,
        "converged": converged,
        "residuals": residuals,
        "axisSource": axis_source,
    }


def _fit_sweep(points, axis_hint, max_iterations, tol):
    fitted = _fit_cylinder(points, axis_hint, max_iterations, tol)
    axis = fitted["axis"]
    origin = fitted["axisPoint"]
    along = [_dot((x - origin[0], y - origin[1], z - origin[2]), axis) for x, y, z in points]
    return {
        "params": {
            "radius": _r(fitted["radius"]),
            "axis": [_r(value) for value in axis],
            "center": [_r(value) for value in origin],
            "length": _r(max(along) - min(along)),
            "minAlongAxis": _r(min(along)),
            "maxAlongAxis": _r(max(along)),
        },
        "residuals": _residual_block(fitted["residuals"]),
        "iterations": fitted["iterations"],
        "converged": fitted["converged"],
        "notes": [
            "sweep is a circular profile swept along the fitted axis; %s" % fitted["axisSource"],
            "length is the axial extent of the sample, not a fitted parameter",
        ],
    }


def _fit_cylinder_family(points, axis_hint, max_iterations, tol):
    fitted = _fit_cylinder(points, axis_hint, max_iterations, tol)
    return {
        "params": {
            "radius": _r(fitted["radius"]),
            "axis": [_r(value) for value in fitted["axis"]],
            "center": [_r(value) for value in fitted["axisPoint"]],
        },
        "residuals": _residual_block(fitted["residuals"]),
        "iterations": fitted["iterations"],
        "converged": fitted["converged"],
        "notes": [
            "axis %s" % fitted["axisSource"],
            "center is one point on the axis, not a range",
        ],
    }


# --------------------------------------------------------------------------- ops

@register(
    "shapesolve",
    "solve",
    kind="read",
    args=["family", "points", "mesh", "axis", "tol", "maxIterations"],
    help="Least-squares fit of a declared surface family (circle/cylinder/sweep/sphere/plane); "
         "residuals are recomputed from the returned parameters.",
)
def shapesolve_solve(args):
    family = str(args.get("family") or "").strip().lower()
    if family in REFUSALS:
        raise OpsError(
            "NOT_IMPLEMENTED",
            "shapesolve does not fit family %r" % family,
            hint=REFUSALS[family] + " Supported families: " + ", ".join(FAMILIES) + ".",
        )
    if family not in FAMILIES:
        raise OpsError(
            "NOT_IMPLEMENTED",
            "unknown surface family %r" % family,
            hint="supported families: " + ", ".join(FAMILIES),
        )
    points = _target_points(args)
    if family in ("cylinder", "sweep") and len(points) < 6:
        raise OpsError(
            "NOT_IMPLEMENTED",
            "a %s fit needs at least 6 points around the axis, got %d" % (family, len(points)),
            hint="sample a full ring at two or more stations",
        )
    if family == "sphere" and len(points) < 4:
        raise OpsError("NOT_IMPLEMENTED", "a sphere fit needs at least 4 points, got %d" % len(points),
                       hint="sample points off a single plane")
    tol = float(args.get("tol") or 1e-9)
    max_iterations = int(args.get("maxIterations") or 50)
    if max_iterations < 1:
        raise OpsError("BAD_ARGS", "'maxIterations' must be at least 1")

    axis_hint = None
    if args.get("axis") is not None:
        raw_axis = args.get("axis")
        if not isinstance(raw_axis, (list, tuple)) or len(raw_axis) < 3:
            raise OpsError("BAD_ARGS", "'axis' must be [nx, ny, nz]")
        try:
            axis_hint = _unit((float(raw_axis[0]), float(raw_axis[1]), float(raw_axis[2])), "axis")
        except (TypeError, ValueError):
            raise OpsError("BAD_ARGS", "'axis' must be three numbers")

    if family == "circle":
        fitted = _fit_circle(points, max_iterations, tol)
    elif family == "plane":
        fitted = _fit_plane(points, max_iterations, tol)
    elif family == "sphere":
        fitted = _fit_sphere(points, max_iterations, tol)
    elif family == "cylinder":
        fitted = _fit_cylinder_family(points, axis_hint, max_iterations, tol)
    else:
        fitted = _fit_sweep(points, axis_hint, max_iterations, tol)

    return {
        "family": family,
        "params": fitted["params"],
        "residuals": fitted["residuals"],
        "iterations": fitted["iterations"],
        "converged": fitted["converged"],
        "pointCount": len(points),
        "notes": fitted["notes"],
        "approximations": list(APPROXIMATIONS),
    }


@register(
    "shapesolve",
    "selftest",
    kind="read",
    args=[],
    help="Prove each supported fit recovers its analytic parameters and refuses what it cannot fit.",
)
def shapesolve_selftest(_args):
    cases = []

    def case(name, ok, detail=""):
        cases.append({"name": name, "ok": bool(ok), "detail": detail})

    circle_points = []
    for step in range(36):
        angle = math.tau * step / 36.0
        circle_points.append([1.0 + 3.0 * math.cos(angle), 2.0 + 3.0 * math.sin(angle)])
    circle = shapesolve_solve({"family": "circle", "points": circle_points})
    case("circle-centre", abs(circle["params"]["cx"] - 1.0) < 1e-9 and abs(circle["params"]["cy"] - 2.0) < 1e-9,
         "cx=%r cy=%r" % (circle["params"]["cx"], circle["params"]["cy"]))
    case("circle-radius", abs(circle["params"]["radius"] - 3.0) < 1e-9, "r=%r" % circle["params"]["radius"])

    cylinder_points = []
    for ring in range(6):
        z = 5.5 * ring / 5.0
        for step in range(24):
            angle = math.tau * step / 24.0
            cylinder_points.append([5.0 + 2.0 * math.cos(angle), -3.0 + 2.0 * math.sin(angle), z])
    cylinder = shapesolve_solve({"family": "cylinder", "points": cylinder_points})
    case("cylinder-radius", abs(cylinder["params"]["radius"] - 2.0) < 1e-9, "r=%r" % cylinder["params"]["radius"])
    axis = cylinder["params"]["axis"]
    case("cylinder-axis", abs(abs(axis[2]) - 1.0) < 1e-9, "axis=%r" % (axis,))
    centre = cylinder["params"]["center"]
    case("cylinder-centre", abs(centre[0] - 5.0) < 1e-9 and abs(centre[1] + 3.0) < 1e-9,
         "center=%r" % (centre,))
    case("cylinder-residuals", cylinder["residuals"]["max"] < 1e-9 and abs(cylinder["residuals"]["rms"]) <= abs(cylinder["residuals"]["max"]) + 1e-12,
         "rms=%r max=%r" % (cylinder["residuals"]["rms"], cylinder["residuals"]["max"]))

    sweep = shapesolve_solve({"family": "sweep", "points": cylinder_points})
    case("sweep-length", abs(sweep["params"]["length"] - 5.5) < 1e-9, "length=%r" % sweep["params"]["length"])

    sphere_points = []
    for step in range(60):
        theta = math.tau * step / 60.0
        phi = math.pi * (step % 7) / 7.0
        sphere_points.append([1.5 * math.sin(phi) * math.cos(theta), 1.0 + 1.5 * math.sin(phi) * math.sin(theta),
                              2.0 + 1.5 * math.cos(phi)])
    sphere = shapesolve_solve({"family": "sphere", "points": sphere_points})
    case("sphere-radius", abs(sphere["params"]["radius"] - 1.5) < 1e-6, "r=%r" % sphere["params"]["radius"])

    plane_points = [[float(x), float(y), 0.0] for x in range(-2, 3) for y in range(-2, 3)]
    plane = shapesolve_solve({"family": "plane", "points": plane_points})
    case("plane-normal", abs(abs(plane["params"]["normal"][2]) - 1.0) < 1e-9, "normal=%r" % (plane["params"]["normal"],))

    refused = None
    try:
        shapesolve_solve({"family": "loft", "points": circle_points})
    except OpsError as exc:
        refused = exc.code
    case("unknown-family-refused", refused == "NOT_IMPLEMENTED", str(refused))

    starved = None
    try:
        shapesolve_solve({"family": "cylinder", "points": [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]]})
    except OpsError as exc:
        starved = exc.code
    case("too-few-points-refused", starved == "NOT_IMPLEMENTED", str(starved))

    return {"ok": all(item["ok"] for item in cases), "cases": cases, "families": list(FAMILIES),
            "approximations": list(APPROXIMATIONS)}


@register("shapesolve", "help", kind="read", args=[], help="How shapesolve is meant to be used, and what it refuses.")
def shapesolve_help(_args):
    return {
        "text": (
            "shapesolve — least-squares fit of one declared surface family\n"
            "  shapesolve_solve     fit 'points' (or an OBJ via 'mesh') and return the parameters\n"
            "  shapesolve_selftest  recover the analytic parameters of each family locally\n"
            "  shapesolve_help      this text\n"
            "\n"
            "families: " + ", ".join(FAMILIES) + "\n"
            "  circle    centre + radius, 2-D (all points share one Z)\n"
            "  cylinder  axis + axis point + radius (axis optional via axis=[nx,ny,nz])\n"
            "  sweep     cylinder plus the axial extent (a circular profile swept along the axis)\n"
            "  sphere    centre + radius\n"
            "  plane     normal + offset (total least squares)\n"
            "\n"
            "Residuals are recomputed from the parameters that are returned, so the reported\n"
            "rms/max can never be better than the geometry allows. iterations is the real count.\n"
            "A family that is not implemented, or data that cannot identify one, raises\n"
            "NOT_IMPLEMENTED with a hint: no fabricated fit is ever returned.\n"
            "\n"
            "Non-goals: " + "; ".join(NON_GOALS) + ".\n"
        ),
        "families": list(FAMILIES),
        "nonGoals": list(NON_GOALS),
        "approximations": list(APPROXIMATIONS),
    }
