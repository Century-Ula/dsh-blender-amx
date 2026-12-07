"""P6.3 vehicle family — a parametric vehicle blockout pipeline, pure python.

One declarative spec (millimetres, X forward, Y left, Z up) drives every stage:

    spec -> base (massing) -> sections (profiles) -> regions (named zones)
         -> panels (face ranges) -> loft (shell) -> fit (comparison)
         -> package (delivery set)

Geometry comes from ``blockoutn``'s primitives and ``sweepn``'s tessellation,
imported rather than copied, so this module needs no Blender, no numpy and no
Pillow at import time — it runs under a bare python 3 interpreter.

Determinism is part of the contract: every float is rounded before hashing and
every count is derived from the spec, so the same spec always yields the same
``specHash``, vertex count and face count.  Nothing here is a CAD kernel: the
massing is a box body with tapered ends plus four cylinders, and the loft is a
chamfered rectangular ring swept along X.  That is stated as an approximation
in every result instead of being passed off as a real body surface.
"""

import hashlib
import json
import math
import os

from . import blockoutn, sweepn
from ._util import stamp, write_json
from .errors import OpsError
from .registry import register

FAMILY = "vehicle"
SPEC_VERSION = 1

#: ring size of the lofted section: a rectangle with its four corners chamfered
RING = 8
#: chamfer, as a fraction of the half-width / half-height of a section
CHAMFER = 0.18
#: a wheel arch half-span, as a multiple of the wheel radius
ARCH_FACTOR = 1.15
#: guard against a zero denominator in the taper interpolation
EPS = 1e-9

MIN_LENGTH, MAX_LENGTH = 500.0, 20000.0
MIN_WIDTH, MAX_WIDTH = 300.0, 4000.0
MIN_HEIGHT, MAX_HEIGHT = 300.0, 6000.0
MIN_RADIUS, MAX_RADIUS = 50.0, 1200.0
MIN_PANEL, MAX_PANEL = 5.0, 2000.0
MIN_SECTIONS, MAX_SECTIONS = 2, 64
MIN_SEGMENTS, MAX_SEGMENTS = 3, 256
DEFAULT_SEGMENTS = 16
#: the smallest gap between the wheelbase and the overall length
AXLE_MARGIN = 100.0

#: body styles are a small table of dimensionless proportions, not a mesh
STYLES = {
    "sedan": {"bottom": 0.55, "cabinFront": 0.16, "cabinRear": 0.14, "hoodTop": 0.52, "trunkTop": 0.58, "taper": 0.78},
    "hatch": {"bottom": 0.55, "cabinFront": 0.12, "cabinRear": 0.06, "hoodTop": 0.54, "trunkTop": 0.92, "taper": 0.78},
    "suv": {"bottom": 0.70, "cabinFront": 0.14, "cabinRear": 0.10, "hoodTop": 0.60, "trunkTop": 0.86, "taper": 0.82},
    "van": {"bottom": 0.62, "cabinFront": 0.10, "cabinRear": 0.04, "hoodTop": 0.66, "trunkTop": 0.96, "taper": 0.88},
    "pickup": {"bottom": 0.72, "cabinFront": 0.30, "cabinRear": 0.18, "hoodTop": 0.58, "trunkTop": 0.42, "taper": 0.80},
}

#: dimensions a fit comparison understands, in the order it reports them
DIMENSIONS = ["length", "width", "height", "wheelbase", "track", "wheelRadius"]
DEFAULT_TOLERANCE = 5.0

#: stages a package can be declared to require
KNOWN_STAGES = ["base", "sections", "regions", "panels", "loft", "fit"]

SPEC_ARGS = [
    "length",
    "width",
    "height",
    "wheelbase",
    "track",
    "wheelRadius",
    "bodyStyle",
    "panelWidth",
    "sections",
    "frontOverhang",
    "rearOverhang",
]

APPROXIMATIONS = [
    "the massing body is one box; the loft is a chamfered rectangular ring swept along X",
    "the end taper is linear, so the nose and tail are faceted, not curved",
    "regions tile the body footprint in X; the wheel arches are reported below the body, not cut out of it",
    "no aero surface, no suspension geometry, no interior volume",
]

NON_GOALS = [
    "no aerodynamics or CFD: the loft is a massing shell, not a drag surface",
    "no suspension kinematics: axles are fixed stations, nothing steers or travels",
    "no materials, UVs or textures: the artifacts carry positions and indices only",
    "no crash or stiffness simulation: this is a blockout, not a structural model",
    "no wheel cut-outs in the body mesh; arches are reported as regions beside it",
]


def _err(code, message, hint=None, **extra):
    return OpsError(code, message, hint=hint, family=FAMILY, **extra)


def _r(value, digits=4):
    """Round for reporting, folding -0.0 into 0.0 so output stays stable."""
    rounded = round(float(value), digits)
    if rounded == 0.0:
        rounded = 0.0
    return rounded


def _num(value, what):
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise _err("BAD_ARGS", "%s must be a number, got %r" % (what, value)) from exc


def _range_of(value, what, low, high, default):
    if value is None or value == "":
        return float(default)
    number = _num(value, what)
    if number < low or number > high:
        raise _err(
            "BAD_SPEC",
            "%s must be between %g and %g, got %g" % (what, low, high, number),
            hint="the spec is in millimetres; %s=%g is outside the model's envelope" % (what, number),
        )
    return number


def _section_count(value):
    if value is None or value == "":
        return 13
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise _err("BAD_ARGS", "sections must be an integer, got %r" % (value,)) from exc
    if number < MIN_SECTIONS or number > MAX_SECTIONS:
        raise _err(
            "BAD_SPEC",
            "sections must be between %d and %d, got %d" % (MIN_SECTIONS, MAX_SECTIONS, number),
        )
    return number


# --------------------------------------------------------------------------- #
# spec normalisation + hashing
# --------------------------------------------------------------------------- #


def _round_tree(value):
    if isinstance(value, dict):
        return {key: _round_tree(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_round_tree(item) for item in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return blockoutn._canonical_float(value)
    return value


def _canonical(spec):
    return json.dumps(_round_tree(spec), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _spec_hash(spec):
    return hashlib.sha256(_canonical(spec).encode("utf-8")).hexdigest()


def _normalise(args):
    """Validate and normalise into a canonical spec; geometry contradictions refuse."""
    length = _range_of(args.get("length"), "length", MIN_LENGTH, MAX_LENGTH, 4600.0)
    width = _range_of(args.get("width"), "width", MIN_WIDTH, MAX_WIDTH, 1850.0)
    height = _range_of(args.get("height"), "height", MIN_HEIGHT, MAX_HEIGHT, 1500.0)
    wheelbase = _range_of(args.get("wheelbase"), "wheelbase", 0.0, MAX_LENGTH, 2700.0)
    track = _range_of(args.get("track"), "track", 0.0, MAX_WIDTH, 1580.0)
    radius = _range_of(args.get("wheelRadius"), "wheelRadius", MIN_RADIUS, MAX_RADIUS, 320.0)
    panel = _range_of(args.get("panelWidth"), "panelWidth", MIN_PANEL, MAX_PANEL, 60.0)
    sections = _section_count(args.get("sections"))

    raw_style = args.get("bodyStyle")
    style_key = "sedan" if raw_style in (None, "") else str(raw_style).strip().lower()
    if style_key not in STYLES:
        raise _err(
            "NOT_IMPLEMENTED",
            "body style %r is not implemented" % (raw_style,),
            hint="supported: %s" % ", ".join(sorted(STYLES)),
        )

    if wheelbase >= length - AXLE_MARGIN:
        raise _err(
            "BAD_SPEC",
            "wheelbase %g must be at least %g mm shorter than length %g" % (wheelbase, AXLE_MARGIN, length),
            hint="a wheelbase longer than the body is a contradiction, not a vehicle",
        )
    if track >= width:
        raise _err(
            "BAD_SPEC",
            "track %g must be narrower than width %g" % (track, width),
            hint="the wheels have to sit inside the body width",
        )
    if radius * 2.0 >= height:
        raise _err(
            "BAD_SPEC",
            "wheelRadius %g leaves no body above the wheel (height %g)" % (radius, height),
            hint="2 * wheelRadius must stay below the overall height",
        )

    gap = length - wheelbase
    front = args.get("frontOverhang")
    rear = args.get("rearOverhang")
    if front is None and rear is None:
        front_value = gap / 2.0
        rear_value = gap / 2.0
    elif front is None:
        rear_value = _num(rear, "rearOverhang")
        front_value = gap - rear_value
    elif rear is None:
        front_value = _num(front, "frontOverhang")
        rear_value = gap - front_value
    else:
        front_value = _num(front, "frontOverhang")
        rear_value = _num(rear, "rearOverhang")
        if abs(front_value + rear_value + wheelbase - length) > 1e-6:
            raise _err(
                "BAD_SPEC",
                "frontOverhang + rearOverhang + wheelbase (%.3f) must equal length (%g)"
                % (front_value + rear_value + wheelbase, length),
                hint="drop one overhang to let it be derived, or make the three numbers add up",
            )
    if front_value < 0.0 or rear_value < 0.0:
        raise _err(
            "BAD_SPEC",
            "overhangs must be >= 0, got front=%g rear=%g" % (front_value, rear_value),
            hint="length must exceed wheelbase plus the overhangs you asked for",
        )

    return {
        "version": SPEC_VERSION,
        "units": "mm",
        "up": "Z",
        "length": _r(length),
        "width": _r(width),
        "height": _r(height),
        "wheelbase": _r(wheelbase),
        "track": _r(track),
        "wheelRadius": _r(radius),
        "bodyStyle": style_key,
        "panelWidth": _r(panel),
        "sections": sections,
        "frontOverhang": _r(front_value),
        "rearOverhang": _r(rear_value),
    }


def _derived(spec):
    style = STYLES[spec["bodyStyle"]]
    wheelbase = spec["wheelbase"]
    radius = spec["wheelRadius"]
    bottom = style["bottom"] * radius
    top = spec["height"]
    span = top - bottom
    return {
        "frontAxle": _r(wheelbase / 2.0),
        "rearAxle": _r(-wheelbase / 2.0),
        "cabinFrontX": _r(wheelbase / 2.0 - style["cabinFront"] * wheelbase),
        "cabinRearX": _r(-wheelbase / 2.0 + style["cabinRear"] * wheelbase),
        "bodyBottom": _r(bottom),
        "bodyTop": _r(top),
        "bodyHeight": _r(span),
        "hoodTopZ": _r(bottom + style["hoodTop"] * span),
        "trunkTopZ": _r(bottom + style["trunkTop"] * span),
        "wheelWidth": _r(_wheel_width(spec)),
        "archHalfSpan": _r(ARCH_FACTOR * radius),
        "roofTaper": _r(style["taper"]),
    }


def _wheel_width(spec):
    return max(120.0, min(0.10 * spec["width"], 0.90 * spec["wheelRadius"]))


def _segments(args):
    return blockoutn._int_in(args.get("segments"), "segments", MIN_SEGMENTS, MAX_SEGMENTS, DEFAULT_SEGMENTS)


# --------------------------------------------------------------------------- #
# section profiles
# --------------------------------------------------------------------------- #


def _top_at(spec, derived, x):
    """Roof line: full height over the cabin, falling to the hood / trunk tops."""
    top = derived["bodyTop"]
    half = spec["length"] / 2.0
    cabin_front = derived["cabinFrontX"]
    cabin_rear = derived["cabinRearX"]
    if x >= cabin_front:
        span = max(half - cabin_front, EPS)
        factor = min(1.0, (x - cabin_front) / span)
        return top + (derived["hoodTopZ"] - top) * factor
    if x <= cabin_rear:
        span = max(cabin_rear + half, EPS)
        factor = min(1.0, (cabin_rear - x) / span)
        return top + (derived["trunkTopZ"] - top) * factor
    return top


def _width_at(spec, derived, x):
    """Plan view: full width between the axles, linear taper over the overhangs."""
    half = spec["length"] / 2.0
    axle = spec["wheelbase"] / 2.0
    distance = abs(x)
    if distance <= axle:
        return spec["width"]
    span = max(half - axle, EPS)
    factor = min(1.0, (distance - axle) / span)
    return spec["width"] * (1.0 - (1.0 - derived["roofTaper"]) * factor)


def _station(spec, derived, index):
    count = spec["sections"]
    if count <= 1:
        x = 0.0
    else:
        x = -spec["length"] / 2.0 + spec["length"] * index / (count - 1.0)
    width = _width_at(spec, derived, x)
    bottom = derived["bodyBottom"]
    top = _top_at(spec, derived, x)
    return {
        "index": index,
        "x": _r(x),
        "width": _r(width),
        "bottom": _r(bottom),
        "top": _r(top),
        "height": _r(top - bottom),
        "centreZ": _r((top + bottom) / 2.0),
        "halfWidth": _r(width / 2.0),
        "region": _region_name(derived, x),
    }


def _sections(spec, derived=None):
    derived = derived or _derived(spec)
    return [_station(spec, derived, index) for index in range(spec["sections"])]


def _section_ring(station):
    """A chamfered rectangle in the YZ plane at station.x, counter-clockwise from +X."""
    half_width = station["width"] / 2.0
    half_height = station["height"] / 2.0
    centre = station["centreZ"]
    cut_w = CHAMFER * half_width
    cut_h = CHAMFER * half_height
    x = station["x"]
    offsets = [
        (half_width, centre + half_height - cut_h),
        (half_width - cut_w, centre + half_height),
        (-half_width + cut_w, centre + half_height),
        (-half_width, centre + half_height - cut_h),
        (-half_width, centre - half_height + cut_h),
        (-half_width + cut_w, centre - half_height),
        (half_width - cut_w, centre - half_height),
        (half_width, centre - half_height + cut_h),
    ]
    return [(x, y, z) for (y, z) in offsets]


# --------------------------------------------------------------------------- #
# mesh assembly (blockoutn-compatible mesh dict, sweepn-style tessellation)
# --------------------------------------------------------------------------- #


def _mesh_of(verts, faces, parts):
    minv, maxv = blockoutn._bounds(verts)
    return {
        "verts": [tuple(vert) for vert in verts],
        "faces": [tuple(face) for face in faces],
        "parts": parts,
        "bounds": {
            "min": [round(value, 6) for value in minv],
            "max": [round(value, 6) for value in maxv],
            "size": [round(maxv[axis] - minv[axis], 6) for axis in range(3)],
            "center": [round((maxv[axis] + minv[axis]) / 2.0, 6) for axis in range(3)],
        },
        "triangles": sum(max(0, len(face) - 2) for face in faces),
    }


def _vertex_digest(verts):
    joined = "\n".join(
        "v %s %s %s" % (blockoutn._fmt(x), blockoutn._fmt(y), blockoutn._fmt(z)) for (x, y, z) in verts
    )
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def _loft(spec, derived=None):
    """Sweep the section rings along X and close both ends."""
    derived = derived or _derived(spec)
    stations = _sections(spec, derived)
    rings = [_section_ring(station) for station in stations]
    verts = [point for ring in rings for point in ring]
    faces, quads, triangles = sweepn._faces(len(rings), RING, True, True)

    volume = sweepn._signed_volume(faces, verts)
    flipped = False
    if volume < 0.0:
        faces = [tuple(reversed(face)) for face in faces]
        volume = -volume
        flipped = True

    boundary, non_manifold, unique_edges = sweepn._edge_report(faces)
    degenerate = sum(1 for face in faces if sweepn._polygon_area(face, verts) < 1e-12)
    return {
        "stations": stations,
        "verts": verts,
        "faces": faces,
        "quads": quads,
        "triangles": triangles,
        "volume": _r(volume, 3),
        "flipped": flipped,
        "boundary": boundary,
        "nonManifold": non_manifold,
        "uniqueEdges": unique_edges,
        "degenerate": degenerate,
        "vertexDigest": _vertex_digest(verts),
    }


def _base_parts(spec, segments):
    derived = _derived(spec)
    body = {
        "id": "body",
        "prim": "box",
        "size": [spec["length"], spec["width"], derived["bodyHeight"]],
        "position": [0.0, 0.0, (derived["bodyBottom"] + derived["bodyTop"]) / 2.0],
    }
    diameter = 2.0 * spec["wheelRadius"]
    wheel_size = [diameter, diameter, derived["wheelWidth"]]
    wheels = [
        ("wheel_fl", derived["frontAxle"], spec["track"] / 2.0),
        ("wheel_fr", derived["frontAxle"], -spec["track"] / 2.0),
        ("wheel_rl", derived["rearAxle"], spec["track"] / 2.0),
        ("wheel_rr", derived["rearAxle"], -spec["track"] / 2.0),
    ]
    parts = [body]
    for ident, x, y in wheels:
        parts.append(
            {
                "id": ident,
                "prim": "cylinder",
                "size": wheel_size,
                # the cylinder's axis is Z; the wheel's axis is lateral, so rotate it onto Y
                "rotation": [90.0, 0.0, 0.0],
                "position": [x, y, spec["wheelRadius"]],
                "segments": segments,
            }
        )
    return parts


def _base_mesh(spec, segments):
    block_spec = blockoutn._normalise_spec({"parts": _base_parts(spec, segments)})
    return blockoutn._build_mesh(block_spec), block_spec


# --------------------------------------------------------------------------- #
# regions + panels
# --------------------------------------------------------------------------- #


def _region_name(derived, x):
    if x < derived["cabinRearX"]:
        return "trunk"
    if x > derived["cabinFrontX"]:
        return "hood"
    return "cabin"


def _region_rows(spec, derived):
    half = spec["length"] / 2.0
    half_width = spec["width"] / 2.0
    bottom = derived["bodyBottom"]
    arch = derived["archHalfSpan"]
    rows = [
        {
            "region": "trunk",
            "kind": "volume",
            "xMin": _r(-half),
            "xMax": _r(derived["cabinRearX"]),
            "yMin": _r(-half_width),
            "yMax": _r(half_width),
            "zMin": _r(bottom),
            "zMax": _r(derived["trunkTopZ"]),
        },
        {
            "region": "cabin",
            "kind": "volume",
            "xMin": _r(derived["cabinRearX"]),
            "xMax": _r(derived["cabinFrontX"]),
            "yMin": _r(-half_width),
            "yMax": _r(half_width),
            "zMin": _r(bottom),
            "zMax": _r(derived["bodyTop"]),
        },
        {
            "region": "hood",
            "kind": "volume",
            "xMin": _r(derived["cabinFrontX"]),
            "xMax": _r(half),
            "yMin": _r(-half_width),
            "yMax": _r(half_width),
            "zMin": _r(bottom),
            "zMax": _r(derived["hoodTopZ"]),
        },
        {
            "region": "wheelArchFront",
            "kind": "cutout",
            "xMin": _r(derived["frontAxle"] - arch),
            "xMax": _r(derived["frontAxle"] + arch),
            "yMin": _r(-half_width),
            "yMax": _r(half_width),
            "zMin": 0.0,
            "zMax": _r(2.0 * spec["wheelRadius"]),
        },
        {
            "region": "wheelArchRear",
            "kind": "cutout",
            "xMin": _r(derived["rearAxle"] - arch),
            "xMax": _r(derived["rearAxle"] + arch),
            "yMin": _r(-half_width),
            "yMax": _r(half_width),
            "zMin": 0.0,
            "zMax": _r(2.0 * spec["wheelRadius"]),
        },
    ]
    return rows


def _tiling(spec, derived):
    half = spec["length"] / 2.0
    left = -half
    gaps = []
    for name in ("trunk", "cabin", "hood"):
        row = [item for item in _region_rows(spec, derived) if item["region"] == name][0]
        if abs(row["xMin"] - left) > 1e-6:
            gaps.append({"at": _r(left), "expected": row["xMin"], "region": name})
        left = row["xMax"]
    if abs(left - half) > 1e-6:
        gaps.append({"at": _r(left), "expected": _r(half), "region": "end"})
    return {"coversBody": not gaps, "from": _r(-half), "to": _r(half), "gaps": gaps}


def _panels_of(spec, derived, faces):
    stations = _sections(spec, derived)
    count = len(stations)
    panels = []
    for band in range(count - 1):
        mid = (stations[band]["x"] + stations[band + 1]["x"]) / 2.0
        region = _region_name(derived, mid)
        start = band * RING
        end = start + RING - 1
        previous = panels[-1] if panels else None
        if previous is not None and previous["region"] == region and previous["faceEnd"] + 1 == start and not previous.get("cap"):
            previous["faceEnd"] = end
            previous["faces"] = previous["faces"] + RING
            previous["stationEnd"] = band + 1
            previous["xMax"] = stations[band + 1]["x"]
        else:
            panels.append(
                {
                    "panel": "panel_%d" % (len(panels) + 1),
                    "region": region,
                    "faceStart": start,
                    "faceEnd": end,
                    "faces": RING,
                    "stationStart": band,
                    "stationEnd": band + 1,
                    "xMin": stations[band]["x"],
                    "xMax": stations[band + 1]["x"],
                }
            )
    # the two cap fans are the last faces sweepn emits: rear first, then front
    cap_faces = 2 * (RING - 2)
    band_faces = (count - 1) * RING
    panels.append(
        {
            "panel": "panel_%d" % (len(panels) + 1),
            "region": _region_name(derived, stations[0]["x"]),
            "cap": True,
            "faceStart": band_faces,
            "faceEnd": band_faces + cap_faces // 2 - 1,
            "faces": cap_faces // 2,
            "stationStart": 0,
            "stationEnd": 0,
            "xMin": stations[0]["x"],
            "xMax": stations[0]["x"],
        }
    )
    panels.append(
        {
            "panel": "panel_%d" % (len(panels) + 1),
            "region": _region_name(derived, stations[-1]["x"]),
            "cap": True,
            "faceStart": band_faces + cap_faces // 2,
            "faceEnd": band_faces + cap_faces - 1,
            "faces": cap_faces // 2,
            "stationStart": count - 1,
            "stationEnd": count - 1,
            "xMin": stations[-1]["x"],
            "xMax": stations[-1]["x"],
        }
    )
    tiling = []
    expected = 0
    for panel in panels:
        if panel["faceStart"] != expected:
            tiling.append({"panel": panel["panel"], "expected": expected, "got": panel["faceStart"]})
        expected = panel["faceEnd"] + 1
    return {
        "panels": panels,
        "totalFaces": len(faces),
        "covered": expected,
        "contiguous": not tiling and expected == len(faces),
        "breaks": tiling,
        "rule": "a face band belongs to the region of its band midpoint; cap fans go to the nose/tail region",
    }


# --------------------------------------------------------------------------- #
# writing
# --------------------------------------------------------------------------- #


def _out_dir(args):
    return blockoutn._out_dir(args, "vehicle")


def _formats(args):
    return blockoutn._formats(args)


def _write_stage(name, spec, spec_hash, mesh, out_dir, formats, kind, stage, approximations):
    """Write OBJ/GLB through blockoutn's writers plus a sidecar of our own shape.

    The human family calls this too (``kind="human"``), so the artifact contract
    stays identical across families instead of drifting per module.
    """
    blockoutn._ensure_dir(out_dir)
    files = {}
    obj_path = os.path.join(out_dir, name + ".obj")
    blockoutn._write_text(obj_path, blockoutn._obj_text(name, {"hash": spec_hash}, mesh))
    files["obj"] = blockoutn._file_record(obj_path)
    if "glb" in formats:
        glb_path = os.path.join(out_dir, name + ".glb")
        blockoutn._write_bytes(glb_path, blockoutn._glb_bytes(name, mesh))
        files["glb"] = blockoutn._file_record(glb_path)
    sidecar = {
        "kind": kind,
        "stage": stage,
        "version": SPEC_VERSION,
        "name": name,
        "createdAt": stamp(),
        "units": "mm",
        "up": "Z",
        "specHash": spec_hash,
        "spec": spec,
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
        "approximations": list(approximations),
    }
    sidecar_path = os.path.join(out_dir, name + ".json")
    write_json(sidecar_path, sidecar)
    files["sidecar"] = blockoutn._file_record(sidecar_path)
    return files


# --------------------------------------------------------------------------- #
# ops
# --------------------------------------------------------------------------- #


@register(
    "vehicle",
    "spec",
    kind="read",
    args=SPEC_ARGS,
    help="Validate and normalise a declarative vehicle spec into a canonical spec with a stable specHash.",
)
def vehicle_spec(args):
    spec = _normalise(args)
    derived = _derived(spec)
    return {
        "spec": spec,
        "specHash": _spec_hash(spec),
        "derived": derived,
        "units": "mm",
        "up": "Z",
        "axes": {"x": "forward", "y": "left", "z": "up"},
        "dimensions": {key: spec[key] for key in DIMENSIONS},
        "approximations": list(APPROXIMATIONS),
        "nonGoals": list(NON_GOALS),
    }


@register(
    "vehicle",
    "base",
    kind="write",
    args=["name", "spec", "out_dir", "formats", "segments", "dry_run"],
    help="Build the massing mesh (one box body + four cylinder wheels) as OBJ/GLB plus a sidecar.",
)
def vehicle_base(args):
    name = blockoutn._name_of(args)
    spec = _normalise(args.get("spec") or {})
    spec_hash = _spec_hash(spec)
    segments = _segments(args)
    formats = _formats(args)
    mesh, block_spec = _base_mesh(spec, segments)
    out_dir = _out_dir(args)
    dry_run = bool(args.get("dry_run"))
    files = {}
    if not dry_run:
        files = _write_stage(
            name, spec, spec_hash, mesh, out_dir, formats, "vehicle", "base", APPROXIMATIONS
        )
    return {
        "name": name,
        "stage": "base",
        "specHash": spec_hash,
        "meshHash": block_spec["hash"],
        "dryRun": dry_run,
        "outDir": out_dir,
        "formats": formats,
        "segments": segments,
        "counts": {
            "parts": len(mesh["parts"]),
            "vertices": len(mesh["verts"]),
            "faces": len(mesh["faces"]),
            "triangles": mesh["triangles"],
        },
        "bounds": mesh["bounds"],
        "parts": [
            {
                "id": part["id"],
                "prim": part["prim"],
                "vertexStart": part["vertexStart"],
                "vertexEnd": part["vertexEnd"],
                "faceStart": part["faceStart"],
                "faceEnd": part["faceEnd"],
            }
            for part in mesh["parts"]
        ],
        "files": files,
        "approximations": list(APPROXIMATIONS),
    }


@register(
    "vehicle",
    "sections",
    kind="read",
    args=SPEC_ARGS,
    help="Slice the body along X at N stations and report width, height and position per station.",
)
def vehicle_sections(args):
    spec = _normalise(args)
    derived = _derived(spec)
    stations = _sections(spec, derived)
    widths = [station["width"] for station in stations]
    step = 0.0 if len(stations) < 2 else stations[1]["x"] - stations[0]["x"]
    return {
        "specHash": _spec_hash(spec),
        "axis": "X",
        "count": len(stations),
        "step": _r(step),
        "span": {"from": stations[0]["x"], "to": stations[-1]["x"]},
        "stations": stations,
        "maxWidth": _r(max(widths)),
        "symmetric": all(abs(stations[index]["x"] + stations[-1 - index]["x"]) < 1e-6 for index in range(len(stations))),
        "approximations": [
            "the section is a chamfered rectangle, not a body cross-section",
            "width tapers linearly over the overhangs and is constant between the axles",
        ],
    }


@register(
    "vehicle",
    "regions",
    kind="read",
    args=SPEC_ARGS,
    help="Name the body regions (hood / cabin / trunk / wheel arches) with bounds derived from the spec.",
)
def vehicle_regions(args):
    spec = _normalise(args)
    derived = _derived(spec)
    rows = _region_rows(spec, derived)
    return {
        "specHash": _spec_hash(spec),
        "regions": rows,
        "names": [row["region"] for row in rows],
        "tiling": _tiling(spec, derived),
        "approximations": [
            "hood / cabin / trunk tile the footprint in X and never overlap",
            "the wheel arches are reported as cutout boxes below the cabin floor, not subtracted from the mesh",
        ],
    }


@register(
    "vehicle",
    "panels",
    kind="read",
    args=SPEC_ARGS,
    help="Split the lofted body surface into panel face ranges, one per region (ranges, not a new mesh).",
)
def vehicle_panels(args):
    spec = _normalise(args)
    derived = _derived(spec)
    loft = _loft(spec, derived)
    split = _panels_of(spec, derived, loft["faces"])
    return {
        "specHash": _spec_hash(spec),
        "faceCount": len(loft["faces"]),
        "vertexCount": len(loft["verts"]),
        "panels": split["panels"],
        "contiguous": split["contiguous"],
        "breaks": split["breaks"],
        "totalFaces": split["totalFaces"],
        "covered": split["covered"],
        "rule": split["rule"],
        "indexBase": {"faces": 0, "objFace": 1},
        "approximations": [
            "panels are face ranges over the loft's face list; no new mesh is written",
            "a panel never mixes regions, so its range stops at a region boundary",
        ],
    }


@register(
    "vehicle",
    "loft",
    kind="write",
    args=["name", "spec", "out_dir", "formats", "dry_run"],
    help="Loft the sections into a closed shell (sweep tessellation) and write OBJ/GLB plus a sidecar.",
)
def vehicle_loft(args):
    name = blockoutn._name_of(args)
    spec = _normalise(args.get("spec") or {})
    spec_hash = _spec_hash(spec)
    formats = _formats(args)
    loft = _loft(spec)
    mesh = _mesh_of(
        loft["verts"],
        loft["faces"],
        [
            {
                "id": "shell",
                "prim": "loft",
                "vertexStart": 0,
                "vertexEnd": len(loft["verts"]) - 1,
                "faceStart": 0,
                "faceEnd": len(loft["faces"]) - 1,
                "objVertexStart": 1,
                "objVertexEnd": len(loft["verts"]),
                "objFaceStart": 1,
                "objFaceEnd": len(loft["faces"]),
            }
        ],
    )
    out_dir = _out_dir(args)
    dry_run = bool(args.get("dry_run"))
    files = {}
    if not dry_run:
        files = _write_stage(
            name, spec, spec_hash, mesh, out_dir, formats, "vehicle", "loft",
            ["the shell is a chamfered rectangular ring swept through the section profiles"] + APPROXIMATIONS,
        )
    return {
        "name": name,
        "stage": "loft",
        "specHash": spec_hash,
        "dryRun": dry_run,
        "outDir": out_dir,
        "formats": formats,
        "ringSize": RING,
        "counts": {
            "stations": len(loft["stations"]),
            "vertices": len(loft["verts"]),
            "faces": len(loft["faces"]),
            "quads": loft["quads"],
            "triangles": loft["triangles"],
        },
        "closed": loft["boundary"] == 0,
        "boundaryEdges": loft["boundary"],
        "nonManifoldEdges": loft["nonManifold"],
        "degenerateFaces": loft["degenerate"],
        "volume": loft["volume"],
        "flipped": loft["flipped"],
        "vertexDigest": loft["vertexDigest"],
        "bounds": mesh["bounds"],
        "files": files,
        "approximations": [
            "the shell is a massing body: sections are chamfered rectangles, the taper is linear"
        ]
        + APPROXIMATIONS,
    }


@register(
    "vehicle",
    "fit",
    kind="read",
    args=["spec", "target", "tolerances"],
    help="Compare a spec against a target (a second spec or per-dimension numbers) and pass/fail per declared tolerance.",
)
def vehicle_fit(args):
    raw_spec = args.get("spec")
    if not isinstance(raw_spec, dict) or not raw_spec:
        raise _err("BAD_ARGS", "vehicle_fit needs a 'spec' object to measure", hint="pass the spec you normalised with vehicle_spec")
    spec = _normalise(raw_spec)
    raw_target = args.get("target")
    if not isinstance(raw_target, dict) or not raw_target:
        raise _err("BAD_ARGS", "vehicle_fit needs a 'target' object", hint='target: {"length": 4550, "height": 1480}')

    unknown = sorted(key for key in raw_target if key not in DIMENSIONS)
    if unknown:
        raise _err(
            "BAD_ARGS",
            "target has an unrecognised dimension %r" % (unknown[0],),
            hint="allowed: %s" % ", ".join(DIMENSIONS),
        )

    raw_tolerances = args.get("tolerances")
    tolerances = {}
    if isinstance(raw_tolerances, dict):
        for key, value in raw_tolerances.items():
            if key not in DIMENSIONS:
                raise _err(
                    "BAD_ARGS",
                    "tolerances has an unrecognised dimension %r" % (key,),
                    hint="allowed: %s" % ", ".join(DIMENSIONS),
                )
            tolerances[key] = abs(_num(value, "tolerance %r" % key))
    elif isinstance(raw_tolerances, (int, float)):
        tolerances = dict.fromkeys(list(raw_target), abs(float(raw_tolerances)))

    rows = []
    failed = []
    for dimension in DIMENSIONS:
        if dimension not in raw_target:
            continue
        target = _num(raw_target[dimension], "target %r" % dimension)
        actual = float(spec[dimension])
        delta = target - actual
        tolerance = float(tolerances.get(dimension, DEFAULT_TOLERANCE))
        ok = abs(delta) <= tolerance + 1e-9
        rows.append(
            {
                "dimension": dimension,
                "actual": _r(actual),
                "target": _r(target),
                "delta": _r(delta),
                "deltaPct": _r(100.0 * delta / actual) if actual else 0.0,
                "tolerance": _r(tolerance),
                "ok": ok,
            }
        )
        if not ok:
            failed.append(dimension)
    return {
        "specHash": _spec_hash(spec),
        "defaultTolerance": DEFAULT_TOLERANCE,
        "dimensions": rows,
        "verdict": {"ok": not failed, "failed": failed, "compared": len(rows)},
        "worst": max(rows, key=lambda row: abs(row["delta"])) if rows else None,
        "approximations": ["a fit compares declared dimensions only; it never measures a mesh"],
    }


@register(
    "vehicle",
    "package",
    kind="write",
    args=["name", "spec", "required", "artifacts", "out_dir", "formats"],
    help="Write the delivery manifest for the built stages, and refuse when a required stage is missing.",
)
def vehicle_package(args):
    name = blockoutn._name_of(args)
    raw_spec = args.get("spec")
    if not isinstance(raw_spec, dict) or not raw_spec:
        raise _err(
            "BAD_ARGS",
            "vehicle_package needs the 'spec' it is delivering",
            hint="pass the same spec you built from; the manifest records its specHash",
        )
    spec = _normalise(raw_spec)
    spec_hash = _spec_hash(spec)
    out_dir = _out_dir(args)

    raw_required = args.get("required")
    if raw_required in (None, ""):
        required = ["base"]
    elif isinstance(raw_required, str):
        required = [raw_required.strip().lower()]
    elif isinstance(raw_required, (list, tuple, set)):
        required = [str(item).strip().lower() for item in raw_required]
    else:
        raise _err("BAD_ARGS", "'required' must be a stage name or a list of them")
    if not required:
        required = ["base"]
    for stage in required:
        if stage not in KNOWN_STAGES:
            raise _err(
                "BAD_ARGS",
                "required stage %r is not a vehicle stage" % (stage,),
                hint="allowed: %s" % ", ".join(KNOWN_STAGES),
            )

    raw_artifacts = args.get("artifacts")
    if raw_artifacts in (None, ""):
        raw_artifacts = []
    if not isinstance(raw_artifacts, (list, tuple)):
        raise _err("BAD_ARGS", "'artifacts' must be a list of {stage, path} objects")
    rows = []
    for index, item in enumerate(raw_artifacts):
        if not isinstance(item, dict):
            raise _err("BAD_ARGS", "artifact #%d must be an object {stage, path}" % (index + 1,))
        stage = str(item.get("stage") or "").strip().lower()
        if stage not in KNOWN_STAGES:
            raise _err(
                "BAD_ARGS",
                "artifact #%d has an unrecognised stage %r" % (index + 1, item.get("stage")),
                hint="allowed: %s" % ", ".join(KNOWN_STAGES),
            )
        path = item.get("path")
        rows.append({"stage": stage, "path": os.path.abspath(str(path)) if path else None})

    present = {row["stage"] for row in rows}
    missing = [stage for stage in required if stage not in present]
    if missing:
        raise _err(
            "MISSING_STAGE",
            "package %r is missing required stage(s): %s" % (name, ", ".join(missing)),
            hint="build them first (vehicle_base, vehicle_loft, ...) and list them in 'artifacts'",
            missing=missing,
        )

    absent = []
    for stage in required:
        row = [item for item in rows if item["stage"] == stage][0]
        if not row["path"]:
            absent.append({"stage": stage, "reason": "declared without a path"})
        elif not os.path.exists(row["path"]):
            absent.append({"stage": stage, "reason": "missing on disk", "path": row["path"]})
    if absent:
        detail = "; ".join("%s (%s)" % (item["stage"], item["reason"]) for item in absent)
        raise _err(
            "MISSING_STAGE",
            "package %r cannot be delivered: %s" % (name, detail),
            hint="run the stage again, or point 'artifacts' at the file it wrote",
            missing=[item["stage"] for item in absent],
        )

    stages = []
    for row in rows:
        record = {"stage": row["stage"], "path": row["path"]}
        if row["path"] and os.path.exists(row["path"]):
            record["bytes"] = os.path.getsize(row["path"])
            record["sha256"] = blockoutn._sha256_file(row["path"])[:16]
        stages.append(record)

    manifest = {
        "kind": "vehicle-package",
        "version": SPEC_VERSION,
        "name": name,
        "createdAt": stamp(),
        "units": "mm",
        "up": "Z",
        "specHash": spec_hash,
        "spec": spec,
        "required": required,
        "stages": stages,
        "formats": _formats(args),
        "approximations": list(APPROXIMATIONS),
        "nonGoals": list(NON_GOALS),
    }
    manifest_path = os.path.join(out_dir, name + "-package.json")
    write_json(manifest_path, manifest)
    return {
        "name": name,
        "specHash": spec_hash,
        "outDir": out_dir,
        "required": required,
        "stages": stages,
        "manifest": blockoutn._file_record(manifest_path),
        "missing": [],
        "delivered": True,
    }


@register("vehicle", "help", kind="read", args=[], help="What the vehicle family does, its flow, and what it refuses to do.")
def vehicle_help(_args):
    from . import registry

    rows = []
    for suffix in ("spec", "base", "sections", "regions", "panels", "loft", "fit", "package", "selftest", "help"):
        name = "vehicle_" + suffix
        try:
            spec = registry.resolve(name)
        except OpsError:
            continue
        rows.append(
            {
                "op": name,
                "kind": spec.get("kind"),
                "args": list(spec.get("args") or []),
                "help": spec.get("help"),
            }
        )
    return {
        "family": FAMILY,
        "phase": "P6.3",
        "ops": rows,
        "flow": [
            "vehicle_spec: normalise the numbers, get a specHash",
            "vehicle_base: massing box + four wheels, OBJ/GLB + sidecar",
            "vehicle_sections: N station profiles along X",
            "vehicle_regions: hood / cabin / trunk / wheel arches with bounds",
            "vehicle_panels: face ranges per region over the lofted surface",
            "vehicle_loft: closed shell through the sections",
            "vehicle_fit: compare two specs dimension by dimension",
            "vehicle_package: manifest, or MISSING_STAGE",
        ],
        "nonGoals": list(NON_GOALS),
        "approximations": list(APPROXIMATIONS),
        "units": "mm",
        "axes": {"x": "forward", "y": "left", "z": "up"},
        "notImplemented": [
            "body style outside sedan / hatch / suv / van / pickup raises NOT_IMPLEMENTED",
            "wheel arch cut-outs are regions, not boolean cuts in the mesh",
        ],
    }


def _case(cases, name, ok, detail):
    cases.append({"name": name, "ok": bool(ok), "detail": str(detail)})


@register(
    "vehicle",
    "selftest",
    kind="read",
    args=[],
    help="Prove spec determinism, symmetric sections, region tiling, panel coverage, loft closure, fit and package refusal.",
)
def vehicle_selftest(_args):
    import shutil
    import tempfile

    cases = []
    try:
        root = tempfile.mkdtemp(prefix="bc-vehicle-")
    except OSError as exc:
        raise _err(
            "NO_SCRATCH",
            "cannot create a scratch directory for the vehicle selftest: %s" % exc,
            hint="set AMX_STATE to a writable directory",
        ) from exc

    base_spec = {
        "length": 4600.0,
        "width": 1850.0,
        "height": 1500.0,
        "wheelbase": 2700.0,
        "track": 1580.0,
        "wheelRadius": 320.0,
        "sections": 9,
    }
    try:
        spec = _normalise(base_spec)
        first = _spec_hash(spec)
        second = _spec_hash(_normalise(base_spec))
        changed = _spec_hash(_normalise(dict(base_spec, wheelRadius=300.0)))
        _case(cases, "spec-deterministic", first == second and first != changed, "%s vs %s" % (first[:12], changed[:12]))

        try:
            _normalise(dict(base_spec, wheelbase=5000.0))
            _case(cases, "spec-refuses-long-wheelbase", False, "no error raised")
        except OpsError as exc:
            _case(cases, "spec-refuses-long-wheelbase", exc.code == "BAD_SPEC", exc.code)

        try:
            _normalise(dict(base_spec, bodyStyle="tank"))
            _case(cases, "unknown-style-not-implemented", False, "no error raised")
        except OpsError as exc:
            _case(cases, "unknown-style-not-implemented", exc.code == "NOT_IMPLEMENTED", exc.code)

        segments = 12
        mesh, block_spec = _base_mesh(spec, segments)
        expected_vertices = 8 + 8 * segments
        expected_faces = 6 + 4 * (segments + 2)
        _case(
            cases,
            "base-counts-follow-segments",
            len(mesh["verts"]) == expected_vertices and len(mesh["faces"]) == expected_faces,
            "%d verts / %d faces, expected %d / %d"
            % (len(mesh["verts"]), len(mesh["faces"]), expected_vertices, expected_faces),
        )

        again, block_again = _base_mesh(_normalise(base_spec), segments)
        _case(
            cases,
            "base-deterministic",
            len(again["verts"]) == len(mesh["verts"])
            and [tuple(v) for v in again["verts"]] == [tuple(v) for v in mesh["verts"]]
            and block_again["hash"] == block_spec["hash"],
            "meshHash=%s" % (block_spec["hash"][:12],),
        )

        stations = _sections(spec)
        width_ok = abs(max(station["width"] for station in stations) - spec["width"]) < 1e-6
        ends_ok = abs(stations[0]["x"] + spec["length"] / 2.0) < 1e-6 and abs(stations[-1]["x"] - spec["length"] / 2.0) < 1e-6
        symmetric = all(
            abs(stations[index]["width"] - stations[-1 - index]["width"]) < 1e-6
            for index in range(len(stations))
        )
        _case(
            cases,
            "sections-symmetric-and-counted",
            len(stations) == spec["sections"] and width_ok and ends_ok and symmetric,
            "%d stations, maxWidth=%r" % (len(stations), max(station["width"] for station in stations)),
        )

        derived = _derived(spec)
        tiling = _tiling(spec, derived)
        _case(cases, "regions-tile-the-body", tiling["coversBody"], "%s..%s gaps=%r" % (tiling["from"], tiling["to"], tiling["gaps"]))

        loft = _loft(spec, derived)
        split = _panels_of(spec, derived, loft["faces"])
        _case(
            cases,
            "panels-cover-every-face",
            split["contiguous"] and split["covered"] == len(loft["faces"]) == 8 * spec["sections"] + 4,
            "%d faces over %d panels" % (split["covered"], len(split["panels"])),
        )

        _case(
            cases,
            "loft-closed-and-consistent",
            loft["boundary"] == 0 and loft["nonManifold"] == 0 and loft["volume"] > 0.0 and len(loft["faces"]) == 8 * spec["sections"] + 4,
            "boundary=%d volume=%r" % (loft["boundary"], loft["volume"]),
        )

        fitted = vehicle_fit({"spec": spec, "target": {"length": spec["length"] + 100.0}})
        generous = vehicle_fit({"spec": spec, "target": {"length": spec["length"] + 100.0}, "tolerances": {"length": 200.0}})
        _case(
            cases,
            "fit-detects-delta",
            fitted["verdict"]["ok"] is False and generous["verdict"]["ok"] is True,
            "delta=%r" % (fitted["dimensions"][0]["delta"],),
        )

        base_out = os.path.join(root, "base")
        written = vehicle_base(
            {"name": "selftest_car", "spec": base_spec, "out_dir": base_out, "segments": 12, "formats": ["obj"]}
        )
        _case(
            cases,
            "base-writes-artifacts",
            os.path.exists(written["files"]["obj"]["path"])
            and os.path.exists(written["files"]["sidecar"]["path"])
            and written["counts"]["vertices"] == expected_vertices,
            "%d files" % (len(written["files"]),),
        )

        try:
            vehicle_package(
                {
                    "name": "selftest_car",
                    "spec": base_spec,
                    "required": ["base", "loft"],
                    "artifacts": [{"stage": "base", "path": written["files"]["obj"]["path"]}],
                    "out_dir": base_out,
                }
            )
            _case(cases, "package-refuses-missing-stage", False, "no error raised")
        except OpsError as exc:
            named = "loft" in str(exc)
            _case(cases, "package-refuses-missing-stage", exc.code == "MISSING_STAGE" and named, exc.code)

        packed = vehicle_package(
            {
                "name": "selftest_car",
                "spec": base_spec,
                "required": ["base"],
                "artifacts": [{"stage": "base", "path": written["files"]["obj"]["path"]}],
                "out_dir": base_out,
            }
        )
        _case(
            cases,
            "package-writes-manifest",
            os.path.exists(packed["manifest"]["path"]) and packed["delivered"] is True,
            packed["manifest"]["path"],
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)

    passed = sum(1 for item in cases if item["ok"])
    return {
        "ok": passed == len(cases),
        "cases": cases,
        "passed": passed,
        "failed": len(cases) - passed,
        "assertions": len(cases),
        "approximations": list(APPROXIMATIONS),
        "nonGoals": list(NON_GOALS),
    }
