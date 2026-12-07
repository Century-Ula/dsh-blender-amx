"""Parametric humanoid blockout (P6.8).

Six contract ops -- declare a body, build it from primitives, build the head
alone, measure a spec *and* a real mesh, self-test, help. Everything is pure
python: no bpy, no numpy, no Pillow, so the family answers under a bare
interpreter. Geometry comes from :mod:`ops.blockoutn` primitives and the
OBJ/GLB/sidecar writer is the one :mod:`ops.vehiclen` already uses, so both
massing families deliver the same artifact shape instead of drifting apart.

Units are millimetres, Z is up, X is the figure's left/right axis.
Determinism is part of the contract: the same spec always yields the same
specHash and the same vertex/face counts.
"""

import hashlib
import json
import os

from . import blockoutn, vehiclen
from .errors import OpsError
from .registry import register

FAMILY = "human"
SPEC_VERSION = 1

#: Total height used when the caller only names proportions.
DEFAULT_HEIGHT = 1750.0
#: Canonical figure is 7.5 heads tall.
DEFAULT_HEAD_UNITS = 7.5
DEFAULT_LIMB_STYLE = "box"
LIMB_STYLES = ("box", "cylinder")

# Proportions, as a fraction of total height unless the name says otherwise.
SHOULDER_RATIO = 0.245
LEG_RATIO = 0.53
HEAD_WIDTH_RATIO = 0.62
HEAD_DEPTH_RATIO = 0.78
TORSO_DEPTH_RATIO = 0.155
ARM_THICKNESS_RATIO = 0.16
LEG_WIDTH_RATIO = 0.34
LEG_DEPTH_RATIO = 0.30
LEG_OFFSET_RATIO = 0.275
SHOULDER_DROP_RATIO = 0.05

#: Sanity window for the whole body, in millimetres (baby .. giant).
HEIGHT_RANGE = (500.0, 2600.0)
HEAD_UNIT_RANGE = (5.0, 9.0)

SPEC_ARGS = [
    "spec",
    "height",
    "headUnits",
    "shoulderWidth",
    "armLength",
    "legLength",
    "limbStyle",
]

BODY_ARGS = SPEC_ARGS + ["name", "out_dir", "formats", "segments", "rings", "dry_run"]
HEAD_ARGS = SPEC_ARGS + ["name", "out_dir", "formats", "segments", "rings", "dry_run"]
MEASURE_ARGS = ["spec", "mesh", "ranges", "tolerance"]

APPROXIMATIONS = [
    "the body is boxes, with an optional cylinder limb style: torso, two arms, two legs",
    "the head is one sphere sized to the head-unit height, not a face model",
    "shoulder width, arm length and leg length default to fixed proportions of the total height",
    "no volume, mass or joint range is implied: these are massing numbers",
]

NON_GOALS = [
    "no rigging: no bones, no joints, no constraints",
    "no skinning or weight painting",
    "no face topology, eyes or mouth",
    "no clothing, hair, materials or UVs",
    "no animation, pose library or retargeting",
]

#: Range groups human_measure understands, keyed by the name a caller may use.
RANGE_GROUPS = {
    "head": ("head",),
    "torso": ("torso", "chest", "trunk"),
    "arms": ("arm", "arms"),
    "legs": ("leg", "legs"),
}


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #


def _err(code, message, hint=None, **extra):
    return OpsError(code, message, hint=hint, family=FAMILY, **extra)


def _r(value, digits=6):
    return round(float(value), digits)


def _num(value, what):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _err("BAD_SPEC", "%s must be a number, got %r" % (what, value))
    return float(value)


def _range_of(value, what, low, high, default):
    if value is None:
        return _r(default)
    number = _num(value, what)
    if not (low <= number <= high):
        raise _err(
            "BAD_SPEC",
            "%s must be between %s and %s, got %s" % (what, _r(low), _r(high), _r(number)),
            hint="values are millimetres; drop the key to use the derived default",
        )
    return _r(number)


def _canonical(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _hash_of(payload):
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _spec_hash(spec):
    return _hash_of({"version": SPEC_VERSION, "spec": spec})


def _case(name, ok, detail):
    return {"name": name, "ok": bool(ok), "detail": detail}


def _out_dir(args):
    return blockoutn._out_dir(args, default_sub="human")


def _formats(args):
    return blockoutn._formats(args)


def _segments(args):
    return blockoutn._int_in(args.get("segments"), "segments", 3, 128, 16)


def _rings(args):
    return blockoutn._int_in(args.get("rings"), "rings", 2, 64, 8)


# --------------------------------------------------------------------------- #
# spec
# --------------------------------------------------------------------------- #


def _normalise(args):
    """Turn loose arguments into a canonical spec, or refuse them."""
    raw = args.get("spec")
    if raw is None:
        raw = args
    if not isinstance(raw, dict):
        raise _err("BAD_ARGS", "spec must be an object", hint="pass spec={height: 1750, ...} or slice the keys flat")

    height = _range_of(raw.get("height", DEFAULT_HEIGHT), "height", HEIGHT_RANGE[0], HEIGHT_RANGE[1], DEFAULT_HEIGHT)
    head_units = _range_of(
        raw.get("headUnits", DEFAULT_HEAD_UNITS), "headUnits", HEAD_UNIT_RANGE[0], HEAD_UNIT_RANGE[1], DEFAULT_HEAD_UNITS
    )

    shoulder = raw.get("shoulderWidth")
    if shoulder is None:
        shoulder = _r(SHOULDER_RATIO * height)
    else:
        shoulder = _range_of(shoulder, "shoulderWidth", 100.0, 0.8 * height, SHOULDER_RATIO * height)

    arm = raw.get("armLength")
    if arm is None:
        arm = _r((height - shoulder) / 2.0)
    else:
        arm = _range_of(arm, "armLength", 50.0, height, (height - shoulder) / 2.0)

    leg = raw.get("legLength")
    if leg is None:
        leg = _r(LEG_RATIO * height)
    else:
        leg = _range_of(leg, "legLength", 0.2 * height, 0.7 * height, LEG_RATIO * height)

    style = raw.get("limbStyle", DEFAULT_LIMB_STYLE)
    if not isinstance(style, str):
        raise _err("BAD_SPEC", "limbStyle must be a string, got %r" % (style,))
    style = style.strip().lower()
    if style not in LIMB_STYLES:
        raise _err(
            "NOT_IMPLEMENTED",
            "limbStyle %r has no mesher in P6.8" % (style,),
            hint="implemented styles: %s" % ", ".join(LIMB_STYLES),
        )

    spec = {
        "version": SPEC_VERSION,
        "height": _r(height),
        "headUnits": _r(head_units),
        "shoulderWidth": _r(shoulder),
        "armLength": _r(arm),
        "legLength": _r(leg),
        "limbStyle": style,
    }

    torso_height = _r((height - height / head_units) - leg)
    if torso_height <= 0.0:
        raise _err(
            "BAD_SPEC",
            "legLength %s leaves no torso under a %s mm figure" % (_r(leg), _r(height)),
            hint="legLength must stay below height - head height",
        )
    return spec


def _derived(spec):
    """Every length the mesher needs, all derived from the spec."""
    height = spec["height"]
    head_height = _r(height / spec["headUnits"])
    shoulder = spec["shoulderWidth"]
    arm = spec["armLength"]
    leg = spec["legLength"]
    chest_top = _r(height - head_height)
    torso_bottom = _r(leg)
    leg_offset = _r(shoulder * LEG_OFFSET_RATIO)
    leg_width = _r(shoulder * LEG_WIDTH_RATIO)
    return {
        "headHeight": head_height,
        "headWidth": _r(head_height * HEAD_WIDTH_RATIO),
        "headDepth": _r(head_height * HEAD_DEPTH_RATIO),
        "chestTop": chest_top,
        "torsoBottom": torso_bottom,
        "torsoHeight": _r(chest_top - torso_bottom),
        "torsoDepth": _r(height * TORSO_DEPTH_RATIO),
        "armThickness": _r(shoulder * ARM_THICKNESS_RATIO),
        "armSpan": _r(shoulder + 2.0 * arm),
        "legWidth": leg_width,
        "legDepth": _r(shoulder * LEG_DEPTH_RATIO),
        "legOffset": leg_offset,
        "hipWidth": _r(2.0 * leg_offset + leg_width),
        "shoulderZ": _r(chest_top - height * SHOULDER_DROP_RATIO),
        "shoulderHeight": _r(chest_top - height * SHOULDER_DROP_RATIO),
    }


# --------------------------------------------------------------------------- #
# geometry
# --------------------------------------------------------------------------- #


def _limb_prim(spec):
    return "cylinder" if spec["limbStyle"] == "cylinder" else "box"


def _head_part(derived, segments, rings, base_z=0.0):
    """The head sphere, with its chin at ``base_z`` (0 for the standalone head)."""
    return {
        "id": "head",
        "prim": "sphere",
        "size": [derived["headWidth"], derived["headDepth"], derived["headHeight"]],
        "position": [0.0, 0.0, _r(base_z + derived["headHeight"] / 2.0)],
        "segments": segments,
        "rings": rings,
    }


def _base_parts(spec, segments, rings):
    derived = _derived(spec)
    limb = _limb_prim(spec)
    thickness = derived["armThickness"]
    arm_length = spec["armLength"]
    # Arms are modelled in the anthropometric T-pose: straight out along X, so the
    # modelled arm span is exactly shoulderWidth + 2 * armLength and can be measured
    # back from the mesh instead of being asserted only on paper.
    arm_x = _r(spec["shoulderWidth"] / 2.0 + arm_length / 2.0)
    parts = [
        {
            "id": "torso",
            "prim": "box",
            "size": [spec["shoulderWidth"], derived["torsoDepth"], derived["torsoHeight"]],
            "position": [0.0, 0.0, _r((derived["torsoBottom"] + derived["chestTop"]) / 2.0)],
        },
        _head_part(derived, segments, rings, derived["chestTop"]),
    ]
    for ident, sign in (("arm_l", 1.0), ("arm_r", -1.0)):
        parts.append(
            {
                "id": ident,
                "prim": limb,
                # cylinder's axis is Z, so it is laid along X by the rotation below
                "size": [thickness, thickness, arm_length] if limb == "cylinder" else [arm_length, thickness, thickness],
                "position": [_r(sign * arm_x), 0.0, derived["shoulderZ"]],
                "segments": segments,
                "rotation": [0.0, 90.0, 0.0] if limb == "cylinder" else [0.0, 0.0, 0.0],
            }
        )
    for ident, sign in (("leg_l", 1.0), ("leg_r", -1.0)):
        parts.append(
            {
                "id": ident,
                "prim": "box",
                "size": [derived["legWidth"], derived["legDepth"], spec["legLength"]],
                "position": [_r(sign * derived["legOffset"]), 0.0, _r(spec["legLength"] / 2.0)],
            }
        )
    return parts


def _base_mesh(spec, segments, rings):
    block_spec = blockoutn._normalise_spec({"parts": _base_parts(spec, segments, rings)})
    return blockoutn._build_mesh(block_spec), block_spec


def _head_mesh(derived, segments, rings):
    block_spec = blockoutn._normalise_spec({"parts": [_head_part(derived, segments, rings)]})
    return blockoutn._build_mesh(block_spec), block_spec


def _part_ranges(mesh):
    """Vertex index ranges per part id, so a built mesh can be measured back."""
    return {
        part["id"]: [int(part["vertexStart"]), int(part["vertexEnd"])] for part in mesh["parts"]
    }


# --------------------------------------------------------------------------- #
# measurement
# --------------------------------------------------------------------------- #


def _extents(points):
    if not points:
        raise _err("BAD_ARGS", "a range selected no vertices")
    xs = [float(point[0]) for point in points]
    ys = [float(point[1]) for point in points]
    zs = [float(point[2]) for point in points]
    return {
        "x": [_r(min(xs)), _r(max(xs))],
        "y": [_r(min(ys)), _r(max(ys))],
        "z": [_r(min(zs)), _r(max(zs))],
    }


def _size(extents, axis):
    return _r(extents[axis][1] - extents[axis][0])


def _vertices_of(raw_mesh):
    if isinstance(raw_mesh, str):
        raise _err(
            "NOT_IMPLEMENTED",
            "human_measure cannot read a serialised mesh back from disk yet",
            hint="pass vertices inline: mesh={vertices: [[x, y, z], ...]}",
        )
    if not isinstance(raw_mesh, dict):
        raise _err("BAD_ARGS", "mesh must be an object carrying a vertices list")
    raw = raw_mesh.get("vertices")
    if not isinstance(raw, (list, tuple)) or not raw:
        raise _err("BAD_ARGS", "mesh.vertices must be a non-empty list of [x, y, z]")
    vertices = []
    for index, point in enumerate(raw):
        if not isinstance(point, (list, tuple)) or len(point) != 3:
            raise _err("BAD_ARGS", "mesh.vertices[%d] must be [x, y, z]" % index)
        vertices.append(tuple(_num(value, "mesh.vertices[%d]" % index) for value in point))
    return vertices


def _range_pairs(value, what):
    """Accept [start, end], a list of them, or a dict of them."""
    if isinstance(value, dict):
        pairs = []
        for key in sorted(value):
            pairs.extend(_range_pairs(value[key], "%s.%s" % (what, key)))
        return pairs
    if isinstance(value, (list, tuple)):
        if len(value) == 2 and all(isinstance(item, (int, float)) and not isinstance(item, bool) for item in value):
            return [(int(value[0]), int(value[1]))]
        pairs = []
        for item in value:
            pairs.extend(_range_pairs(item, what))
        return pairs
    raise _err("BAD_ARGS", "%s must be [start, end] or a list of them" % what)


def _normalise_ranges(raw_ranges, count):
    if raw_ranges is None:
        return {}
    if not isinstance(raw_ranges, dict) or not raw_ranges:
        raise _err(
            "BAD_ARGS",
            "ranges must be an object like {head: [0, 23], torso: [24, 31], arms: [...], legs: [...]}",
        )
    grouped = {}
    for key in sorted(raw_ranges):
        lowered = str(key).lower()
        group = None
        for candidate, prefixes in RANGE_GROUPS.items():
            if any(lowered.startswith(prefix) for prefix in prefixes):
                group = candidate
                break
        if group is None:
            raise _err(
                "BAD_ARGS",
                "unknown range group %r" % (key,),
                hint="known groups: %s" % ", ".join(sorted(RANGE_GROUPS)),
            )
        pairs = _range_pairs(raw_ranges[key], "ranges.%s" % key)
        for start, end in pairs:
            if start < 0 or end < start or end >= count:
                raise _err(
                    "BAD_ARGS",
                    "ranges.%s = [%d, %d] is outside a %d vertex mesh" % (key, start, end, count),
                )
        grouped.setdefault(group, []).extend(pairs)
    return grouped


def _select(vertices, pairs):
    points = []
    for start, end in pairs:
        points.extend(vertices[start : end + 1])
    return points


def _measure_mesh(vertices, ranges):
    extents = _extents(vertices)
    measures = {
        "totalHeight": _size(extents, "z"),
        "width": _size(extents, "x"),
        "depth": _size(extents, "y"),
        "headHeight": None,
        "shoulderWidth": None,
        "armSpan": None,
        "legLength": None,
    }
    missing = [name for name in ("head", "torso", "arms", "legs") if name not in ranges]
    if "head" in ranges:
        measures["headHeight"] = _size(_extents(_select(vertices, ranges["head"])), "z")
    if "torso" in ranges:
        measures["shoulderWidth"] = _size(_extents(_select(vertices, ranges["torso"])), "x")
    if "arms" in ranges:
        measures["armSpan"] = _size(_extents(_select(vertices, ranges["arms"])), "x")
    if "legs" in ranges:
        measures["legLength"] = _size(_extents(_select(vertices, ranges["legs"])), "z")
    return measures, missing


# --------------------------------------------------------------------------- #
# ops
# --------------------------------------------------------------------------- #


@register(
    FAMILY,
    "spec",
    kind="read",
    args=SPEC_ARGS,
    help="Validate and normalise a declarative human spec into a canonical spec with a stable specHash.",
)
def human_spec(args):
    spec = _normalise(args)
    derived = _derived(spec)
    return {
        "spec": spec,
        "specHash": _spec_hash(spec),
        "derived": derived,
        "units": "mm",
        "up": "Z",
        "axes": {"x": "right", "y": "forward", "z": "up"},
        "proportions": {
            "headUnits": spec["headUnits"],
            "headHeight": derived["headHeight"],
            "headHeightFraction": _r(1.0 / spec["headUnits"]),
            "shoulderFraction": _r(spec["shoulderWidth"] / spec["height"]),
            "legFraction": _r(spec["legLength"] / spec["height"]),
            "armSpanEqualsHeight": abs(derived["armSpan"] - spec["height"]) < 1e-6,
        },
        "approximations": APPROXIMATIONS,
        "nonGoals": list(NON_GOALS),
    }


@register(
    FAMILY,
    "base",
    kind="write",
    args=BODY_ARGS,
    help="Build the primitive body (torso, head, arms, legs) as OBJ/GLB plus a sidecar.",
)
def human_base(args):
    name = blockoutn._name_of(args)
    spec = _normalise(args)
    spec_hash = _spec_hash(spec)
    segments = _segments(args)
    rings = _rings(args)
    mesh, block_spec = _base_mesh(spec, segments, rings)
    out_dir = _out_dir(args)
    dry_run = bool(args.get("dry_run"))
    formats = _formats(args)
    files = {}
    if not dry_run:
        files = vehiclen._write_stage(
            name, spec, spec_hash, mesh, out_dir, formats, "human", "base", APPROXIMATIONS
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
        "rings": rings,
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
        "ranges": _part_ranges(mesh),
        "files": files,
        "approximations": APPROXIMATIONS,
    }


@register(
    FAMILY,
    "head",
    kind="write",
    args=HEAD_ARGS,
    help="Build the head primitive alone from the spec proportions, and report the landmarks used.",
)
def human_head(args):
    name = blockoutn._name_of(args)
    spec = _normalise(args)
    spec_hash = _spec_hash(spec)
    derived = _derived(spec)
    segments = _segments(args)
    rings = _rings(args)
    mesh, block_spec = _head_mesh(derived, segments, rings)
    out_dir = _out_dir(args)
    dry_run = bool(args.get("dry_run"))
    formats = _formats(args)
    files = {}
    if not dry_run:
        files = vehiclen._write_stage(
            name, spec, spec_hash, mesh, out_dir, formats, "human", "head", APPROXIMATIONS
        )
    height = derived["headHeight"]
    landmarks = {
        "chinZ": 0.0,
        "crownZ": _r(height),
        "eyeLineZ": _r(height / 2.0),
        "headHeight": _r(height),
        "headWidth": derived["headWidth"],
        "headDepth": derived["headDepth"],
        "headUnits": spec["headUnits"],
        "heightRatio": _r(height / spec["height"]),
        "source": "spec",
    }
    measured = mesh["bounds"]["size"]
    return {
        "name": name,
        "stage": "head",
        "specHash": spec_hash,
        "meshHash": block_spec["hash"],
        "dryRun": dry_run,
        "outDir": out_dir,
        "formats": formats,
        "segments": segments,
        "rings": rings,
        "counts": {
            "parts": len(mesh["parts"]),
            "vertices": len(mesh["verts"]),
            "faces": len(mesh["faces"]),
            "triangles": mesh["triangles"],
        },
        "bounds": mesh["bounds"],
        "landmarks": landmarks,
        "measured": {
            "headHeight": _r(measured[2]),
            "headWidth": _r(measured[0]),
            "headDepth": _r(measured[1]),
        },
        "matches": all(
            abs(landmarks[key] - measured[index]) < 1e-6
            for key, index in (("headWidth", 0), ("headDepth", 1), ("headHeight", 2))
        ),
        "files": files,
        "approximations": APPROXIMATIONS,
    }


@register(
    FAMILY,
    "measure",
    kind="read",
    args=MEASURE_ARGS,
    help="Derived anthropometric measures from a spec and/or from an actual mesh, so the numbers can be checked.",
)
def human_measure(args):
    raw_spec = args.get("spec")
    raw_mesh = args.get("mesh")
    if raw_spec is None and raw_mesh is None:
        raise _err(
            "BAD_ARGS",
            "human_measure needs a spec, a mesh, or both",
            hint="pass spec={height: 1750} and/or mesh={vertices: [[x, y, z], ...]}",
        )
    tolerance = _range_of(args.get("tolerance"), "tolerance", 0.0, 1000.0, 1.0)

    spec_measures = None
    if raw_spec is not None:
        spec = _normalise({"spec": raw_spec} if not isinstance(raw_spec, dict) else {"spec": raw_spec})
        derived = _derived(spec)
        spec_measures = {
            "totalHeight": spec["height"],
            "headHeight": derived["headHeight"],
            "shoulderWidth": spec["shoulderWidth"],
            "armSpan": derived["armSpan"],
            "legLength": spec["legLength"],
        }

    mesh_measures = None
    missing = []
    vertex_count = 0
    if raw_mesh is not None:
        vertices = _vertices_of(raw_mesh)
        vertex_count = len(vertices)
        ranges = _normalise_ranges(args.get("ranges"), vertex_count)
        mesh_measures, missing = _measure_mesh(vertices, ranges)

    delta = None
    agreement = None
    if spec_measures is not None and mesh_measures is not None:
        delta = {}
        for key, spec_value in spec_measures.items():
            mesh_value = mesh_measures.get(key)
            if mesh_value is None:
                continue
            delta[key] = {"spec": _r(spec_value), "mesh": _r(mesh_value), "delta": _r(mesh_value - spec_value)}
        worst = None
        failures = []
        for key, row in delta.items():
            if abs(row["delta"]) > tolerance:
                failures.append(key)
            if worst is None or abs(row["delta"]) > abs(worst["delta"]):
                worst = dict(row, key=key)
        agreement = {
            "ok": not failures,
            "tolerance": tolerance,
            "failed": failures,
            "worst": worst,
        }

    notes = []
    if mesh_measures is not None and missing:
        notes.append(
            "mesh ranges missing for %s: only the overall extents could be measured for them"
            % ", ".join(missing)
        )
    if mesh_measures is None:
        notes.append("no mesh given: the mesh column and the delta are omitted")

    return {
        "unit": "mm",
        "vertices": vertex_count,
        "spec": spec_measures,
        "mesh": mesh_measures,
        "delta": delta,
        "agreement": agreement,
        "missingRanges": missing,
        "notes": notes,
        "approximations": APPROXIMATIONS,
    }


@register(
    "human",
    "help",
    kind="read",
    args=[],
    help="What the human family does, its flow, and what it refuses to do.",
)
def human_help(_args):
    from . import registry

    entries = []
    for suffix in ("spec", "base", "head", "measure", "selftest", "help"):
        name = "human_" + suffix
        try:
            spec = registry.resolve(name)
        except OpsError:
            continue
        entries.append(
            {
                "op": name,
                "args": list(spec.get("args") or []),
                "kind": spec.get("kind"),
                "phase": spec.get("phase"),
                "implemented": spec.get("handler") is not None,
                "help": spec.get("help") or "",
            }
        )
    return {
        "family": FAMILY,
        "phase": "P6.8",
        "flow": [
            "human_spec -> canonical spec + specHash",
            "human_base -> torso/head/arms/legs primitives as OBJ/GLB + sidecar",
            "human_head -> the head alone, with its landmarks",
            "human_measure -> derived measures from the spec and from a real mesh",
            "human_selftest -> determinism, proportions and artifact checks without bpy",
        ],
        "units": "mm",
        "up": "Z",
        "styles": list(LIMB_STYLES),
        "defaults": {
            "height": DEFAULT_HEIGHT,
            "headUnits": DEFAULT_HEAD_UNITS,
            "limbStyle": DEFAULT_LIMB_STYLE,
            "proportions": {
                "shoulder": SHOULDER_RATIO,
                "leg": LEG_RATIO,
                "armSpanEqualsHeight": True,
            },
        },
        "ops": entries,
        "nonGoals": list(NON_GOALS),
        "approximations": APPROXIMATIONS,
    }


@register(
    "human",
    "selftest",
    kind="read",
    args=[],
    help="Deterministic self-check of the human family: spec, build, head, measure, artifacts. No bpy needed.",
)
def human_selftest(_args):
    import shutil
    import tempfile

    cases = []

    fixture = {"height": 1750.0, "headUnits": 7.5, "limbStyle": "box"}

    try:
        spec = _normalise({"spec": fixture})
    except OpsError as exc:  # pragma: no cover - a broken normaliser is the failure
        return {
            "ok": False,
            "cases": [_case("spec-normalises", False, "%s: %s" % (exc.code, exc))],
            "passed": 0,
            "failed": 1,
            "approximations": APPROXIMATIONS,
            "nonGoals": NON_GOALS,
        }

    first = _spec_hash(spec)
    second = _spec_hash(_normalise({"spec": dict(fixture)}))
    other = _spec_hash(_normalise({"spec": dict(fixture, height=1600.0)}))
    cases.append(
        _case(
            "spec-deterministic",
            first == second and first != other,
            "%s vs %s / %s" % (first[:12], second[:12], other[:12]),
        )
    )

    refused = []
    for bad in (
        {"height": 100.0},
        {"height": 1750.0, "headUnits": 3.0},
        {"height": 1750.0, "legLength": 1600.0},
    ):
        try:
            _normalise({"spec": bad})
        except OpsError as exc:
            if exc.code in ("BAD_SPEC", "BAD_ARGS"):
                refused.append(exc.code)
            else:
                refused.append("%s:%s" % (exc.code, exc))
        else:
            refused.append("accepted")
    cases.append(_case("spec-refuses-bad-proportions", refused == ["BAD_SPEC"] * 3, str(refused)))

    try:
        _normalise({"spec": {"limbStyle": "nurbs"}})
    except OpsError as exc:
        ok = exc.code == "NOT_IMPLEMENTED" and "box" in (exc.hint or "")
        detail = "%s: %s" % (exc.code, exc)
    else:
        ok, detail = False, "accepted an unknown limb style"
    cases.append(_case("unknown-limb-style-not-implemented", ok, detail))

    derived = _derived(spec)
    composition = _r(spec["legLength"] + derived["torsoHeight"] + derived["headHeight"], 6)
    cases.append(
        _case(
            "proportions-compose-the-height",
            abs(composition - spec["height"]) < 1e-6,
            "%s vs %s" % (composition, spec["height"]),
        )
    )

    sphere_verts, sphere_faces = blockoutn._prim_sphere(
        [1.0, 1.0, 1.0], 16, 8
    )
    mesh, block_spec = _base_mesh(spec, 16, 8)
    expected_verts = 5 * 8 + len(sphere_verts)
    expected_faces = 5 * 6 + len(sphere_faces)
    cases.append(
        _case(
            "base-counts-follow-the-primitives",
            len(mesh["verts"]) == expected_verts and len(mesh["faces"]) == expected_faces,
            "%d verts / %d faces, expected %d / %d"
            % (len(mesh["verts"]), len(mesh["faces"]), expected_verts, expected_faces),
        )
    )

    size = mesh["bounds"]["size"]
    expected = [_r(derived["armSpan"], 6), derived["torsoDepth"], _r(spec["height"], 6)]
    body_ok = (
        all(abs(size[index] - expected[index]) < 1e-6 for index in range(3))
        and abs(mesh["bounds"]["min"][2]) < 1e-6
    )
    cases.append(
        _case(
            "base-extents-match-the-spec",
            body_ok,
            "size=%s expected=%s minZ=%s" % (size, expected, mesh["bounds"]["min"][2]),
        )
    )

    cylinder_spec = _normalise({"spec": dict(fixture, limbStyle="cylinder")})
    cylinder_mesh, _cylinder_block = _base_mesh(cylinder_spec, 16, 8)
    style_ok = (
        len(cylinder_mesh["verts"]) != len(mesh["verts"])
        and len(cylinder_mesh["parts"]) == len(mesh["parts"])
        and all(
            abs(cylinder_mesh["bounds"]["size"][axis] - size[axis]) < 1e-6 for axis in range(3)
        )
    )
    cases.append(
        _case(
            "limb-style-changes-counts-not-extents",
            style_ok,
            "%d verts (cylinder) vs %d (box), size=%s"
            % (len(cylinder_mesh["verts"]), len(mesh["verts"]), cylinder_mesh["bounds"]["size"]),
        )
    )

    again, again_spec = _base_mesh(spec, 16, 8)
    cases.append(
        _case(
            "base-deterministic",
            block_spec["hash"] == again_spec["hash"]
            and vehiclen._vertex_digest(mesh["verts"]) == vehiclen._vertex_digest(again["verts"]),
            "meshHash=%s" % block_spec["hash"][:12],
        )
    )

    head_mesh, head_spec = _head_mesh(derived, 16, 8)
    head_size = head_mesh["bounds"]["size"]
    head_ok = (
        abs(head_size[0] - derived["headWidth"]) < 1e-6
        and abs(head_size[1] - derived["headDepth"]) < 1e-6
        and abs(head_size[2] - derived["headHeight"]) < 1e-6
        and abs(head_mesh["bounds"]["min"][2]) < 1e-6
    )
    cases.append(
        _case(
            "head-matches-the-head-unit",
            head_ok and len(head_mesh["parts"]) == 1,
            "size=%s parts=%d" % (head_size, len(head_mesh["parts"])),
        )
    )

    spec_measures = {
        "totalHeight": spec["height"],
        "headHeight": derived["headHeight"],
        "shoulderWidth": spec["shoulderWidth"],
        "armSpan": derived["armSpan"],
        "legLength": spec["legLength"],
    }
    cases.append(
        _case(
            "measure-from-spec",
            abs(spec_measures["headHeight"] - 1750.0 / 7.5) < 1e-6
            and abs(spec_measures["armSpan"] - 1750.0) < 1e-6
            and abs(spec_measures["legLength"] - 0.53 * 1750.0) < 1e-6,
            "head=%s armSpan=%s leg=%s"
            % (spec_measures["headHeight"], spec_measures["armSpan"], spec_measures["legLength"]),
        )
    )

    ranges = _part_ranges(mesh)
    vertices = [list(vertex) for vertex in mesh["verts"]]
    measured, missing = _measure_mesh(
        [tuple(vertex) for vertex in vertices],
        {
            "head": [tuple(ranges["head"])],
            "torso": [tuple(ranges["torso"])],
            "arms": [tuple(ranges["arm_l"]), tuple(ranges["arm_r"])],
            "legs": [tuple(ranges["leg_l"]), tuple(ranges["leg_r"])],
        },
    )
    mesh_ok = not missing and all(
        abs(measured[key] - spec_measures[key]) < 1e-6 for key in spec_measures
    )
    cases.append(
        _case(
            "measure-from-mesh-agrees-with-the-spec",
            mesh_ok,
            "missing=%s head=%s armSpan=%s" % (missing, measured["headHeight"], measured["armSpan"]),
        )
    )

    scratch = None
    written_ok = False
    written_detail = ""
    try:
        try:
            scratch = tempfile.mkdtemp(prefix="bc-human-")
        except OSError as exc:  # pragma: no cover - no temp dir is a broken box
            written_detail = "no scratch directory: %s" % exc
        else:
            out = os.path.join(scratch, "base")
            files = vehiclen._write_stage(
                "selftest_body", spec, first, mesh, out, ["obj", "glb"], "human", "base", APPROXIMATIONS
            )
            sidecar_path = files["sidecar"]["path"]
            with open(sidecar_path, "r", encoding="utf-8") as handle:
                sidecar = json.load(handle)
            written_ok = (
                os.path.getsize(files["obj"]["path"]) > 0
                and os.path.getsize(files["glb"]["path"]) > 0
                and sidecar["kind"] == "human"
                and sidecar["specHash"] == first
                and sidecar["units"] == "mm"
                and sidecar["counts"]["vertices"] == len(mesh["verts"])
            )
            written_detail = "%d files, kind=%s" % (len(files), sidecar["kind"])
    finally:
        if scratch:
            shutil.rmtree(scratch, ignore_errors=True)
    cases.append(_case("base-writes-artifacts", written_ok, written_detail))

    passed = sum(1 for case in cases if case["ok"])
    failed = len(cases) - passed
    return {
        "ok": failed == 0,
        "cases": cases,
        "passed": passed,
        "failed": failed,
        "assertions": passed,
        "approximations": APPROXIMATIONS,
        "nonGoals": list(NON_GOALS),
    }
