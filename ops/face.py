"""Face-proportion family (``face_*``) -- offline, bpy-free, 2-D only.

This family measures *proportions between named 2-D landmark points*.  It does
**not** ship a face detector: there is no learned model here, and inventing one
would be exactly the kind of fabricated success the contract forbids.  If you
have no landmarks, the op says so (``NOT_IMPLEMENTED``), or -- when you hand it
an explicit foreground mask -- falls back to a documented silhouette analysis
and reports ``landmarkRatios: null``.

Everything is 2-D.  Pose, yaw/pitch correction and 3-D reconstruction are out of
scope and raise ``NOT_IMPLEMENTED`` if asked for, rather than being approximated
silently.

NumPy/Pillow are imported lazily through :func:`ops.qc._imaging`.
"""

import math

from . import registry
from .errors import OpsError
from .qc import (
    _analysis_max,
    _color,
    _decode,
    _flag,
    _gray,
    _iou,
    _mask_stats,
    _need_path,
    _number,
)

# Named 2-D points.  Vertical points are read on .y, horizontal pairs on .x.
VERTICAL_POINTS = ("hairline", "brow", "eyeLine", "noseBase", "mouth", "chin")
HORIZONTAL_PAIRS = (
    ("leftEye", "rightEye", "interocular"),
    ("leftFace", "rightFace", "faceWidth"),
    ("noseLeft", "noseRight", "noseWidth"),
    ("mouthLeft", "mouthRight", "mouthWidth"),
    ("jawLeft", "jawRight", "jawWidth"),
)
POINT_NAMES = (
    "hairline", "brow", "eyeLine", "noseBase", "mouth", "chin",
    "leftEye", "rightEye", "leftFace", "rightFace",
    "noseLeft", "noseRight", "mouthLeft", "mouthRight", "jawLeft", "jawRight",
)

RATIO_DEFINITIONS = {
    "upperThird": "(brow.y - hairline.y) / faceHeight, where faceHeight = chin.y - hairline.y",
    "middleThird": "(noseBase.y - brow.y) / faceHeight",
    "lowerThird": "(chin.y - noseBase.y) / faceHeight",
    "eyeLinePosition": "(eyeLine.y - hairline.y) / faceHeight; 0.5 means the eye line sits half way down the face",
    "interocular": "|rightEye.x - leftEye.x| / faceWidth",
    "faceWidth": "|rightFace.x - leftFace.x| in input units (reported as a length, not a ratio)",
    "noseWidthRatio": "|noseRight.x - noseLeft.x| / faceWidth",
    "mouthWidthRatio": "|mouthRight.x - mouthLeft.x| / faceWidth",
    "jawWidthRatio": "|jawRight.x - jawLeft.x| / faceWidth",
    "faceAspect": "faceHeight / faceWidth",
    "noseToChin": "(chin.y - noseBase.y) / faceHeight; the lower-third split at the mouth",
    "mouthToChin": "(chin.y - mouth.y) / faceHeight",
}

SILHOUETTE_DEFINITIONS = {
    "faceAspect": "mask bounding-box height / width",
    "coverage": "foreground fraction of the analysis grid",
    "symmetryVerticalIoU": "IoU between the mask and its left-right mirror, on the mask bounding box",
    "centroid": "foreground centre of mass on the analysis grid",
}


def _points(raw, key="landmarks"):
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not raw:
        raise OpsError(
            "BAD_ARGS",
            "%r must be a non-empty object of name -> [x, y], got %r" % (key, raw),
            hint="known points: %s" % ", ".join(POINT_NAMES),
        )
    points = {}
    for name, value in raw.items():
        if name not in POINT_NAMES:
            raise OpsError(
                "BAD_ARGS",
                "unknown landmark %r" % (name,),
                hint="known points: %s" % ", ".join(POINT_NAMES),
            )
        if isinstance(value, dict):
            try:
                x = float(value["x"])
                y = float(value["y"])
            except (KeyError, TypeError, ValueError):
                raise OpsError("BAD_ARGS", "landmark %r must be [x, y] or {x, y}, got %r" % (name, value))
        elif isinstance(value, (list, tuple)) and len(value) == 2:
            try:
                x = float(value[0])
                y = float(value[1])
            except (TypeError, ValueError):
                raise OpsError("BAD_ARGS", "landmark %r must be two numbers, got %r" % (name, value))
        else:
            raise OpsError("BAD_ARGS", "landmark %r must be [x, y] or {x, y}, got %r" % (name, value))
        if not (math.isfinite(x) and math.isfinite(y)):
            raise OpsError("BAD_ARGS", "landmark %r must be finite, got %r" % (name, value))
        points[name] = (x, y)
    return points


def _ratios(points):
    ratios = []
    unavailable = []

    def add(name, value, inputs):
        ratios.append({
            "name": name,
            "value": None if value is None else round(float(value), 6),
            "inputs": list(inputs),
            "definition": RATIO_DEFINITIONS[name],
        })

    def vertical(name, required, compute):
        missing = [item for item in required if item not in points]
        if missing:
            unavailable.append({"name": name, "missing": missing, "definition": RATIO_DEFINITIONS[name]})
            return None
        return compute()

    face_height = vertical("faceAspect", ("chin", "hairline"), lambda: points["chin"][1] - points["hairline"][1])
    face_width = None
    missing_width = [item for item in ("leftFace", "rightFace") if item not in points]
    if missing_width:
        unavailable.append({"name": "faceWidth", "missing": missing_width, "definition": RATIO_DEFINITIONS["faceWidth"]})
    else:
        face_width = abs(points["rightFace"][0] - points["leftFace"][0])
        ratios.append({
            "name": "faceWidth",
            "value": round(float(face_width), 6),
            "inputs": ["leftFace", "rightFace"],
            "definition": RATIO_DEFINITIONS["faceWidth"],
            "unit": "input-units",
        })

    if face_height is not None and face_height > 0:
        add("upperThird", vertical(
            "upperThird", ("brow",), lambda: (points["brow"][1] - points["hairline"][1]) / face_height
        ), ["hairline", "brow", "chin"])
        add("middleThird", vertical(
            "middleThird", ("noseBase",), lambda: (points["noseBase"][1] - points["brow"][1]) / face_height
        ), ["hairline", "brow", "noseBase", "chin"])
        add("lowerThird", vertical(
            "lowerThird", ("noseBase",), lambda: (points["chin"][1] - points["noseBase"][1]) / face_height
        ), ["hairline", "noseBase", "chin"])
        add("eyeLinePosition", vertical(
            "eyeLinePosition", ("eyeLine",), lambda: (points["eyeLine"][1] - points["hairline"][1]) / face_height
        ), ["hairline", "eyeLine", "chin"])
        add("noseToChin", vertical(
            "noseToChin", ("noseBase",), lambda: (points["chin"][1] - points["noseBase"][1]) / face_height
        ), ["hairline", "noseBase", "chin"])
        add("mouthToChin", vertical(
            "mouthToChin", ("mouth",), lambda: (points["chin"][1] - points["mouth"][1]) / face_height
        ), ["hairline", "mouth", "chin"])
    else:
        if face_height is not None and face_height <= 0:
            raise OpsError(
                "BAD_ARGS",
                "landmarks imply a non-positive faceHeight (%s): chin.y must be below hairline.y" % face_height,
                hint="y grows downwards; check that the landmarks are in image coordinates, not flipped",
            )
        for name in ("upperThird", "middleThird", "lowerThird", "eyeLinePosition", "noseToChin", "mouthToChin"):
            unavailable.append({"name": name, "missing": ["chin", "hairline"], "definition": RATIO_DEFINITIONS[name]})

    if face_width:
        for left, right, leg in (
            ("leftEye", "rightEye", "interocular"),
            ("noseLeft", "noseRight", "noseWidthRatio"),
            ("mouthLeft", "mouthRight", "mouthWidthRatio"),
            ("jawLeft", "jawRight", "jawWidthRatio"),
        ):
            missing = [item for item in (left, right) if item not in points]
            if missing:
                unavailable.append({"name": leg, "missing": missing, "definition": RATIO_DEFINITIONS[leg]})
                continue
            span = abs(points[right][0] - points[left][0])
            add(leg, span / face_width, [left, right, "leftFace", "rightFace"])
        add("faceAspect", vertical(
            "faceAspect", ("chin", "hairline"), lambda: face_height / face_width
        ), ["hairline", "chin", "leftFace", "rightFace"])
    else:
        unavailable.append({
            "name": "faceAspect",
            "missing": missing_width or ["leftFace", "rightFace"],
            "definition": RATIO_DEFINITIONS["faceAspect"],
        })
        for leg in ("interocular", "noseWidthRatio", "mouthWidthRatio", "jawWidthRatio"):
            unavailable.append({
                "name": leg,
                "missing": ["leftFace", "rightFace"],
                "definition": RATIO_DEFINITIONS[leg],
            })
    return ratios, unavailable


def _silhouette(args, key_prefix=""):
    """Silhouette-only analysis from an explicit mask image or an image path."""
    mask_arg = args.get("mask")
    path_arg = args.get("path")
    if mask_arg is not None:
        if not isinstance(mask_arg, str) or not mask_arg.strip():
            raise OpsError("BAD_ARGS", "'mask' must be a path to a mask image, got %r" % (mask_arg,))
        path = _need_path({"mask": mask_arg}, "mask")
        entry, cached = _decode(path, _analysis_max(args))
        mask = _gray(entry["arr"]) > 127.0
        source = {"path": path, "role": "mask-image", "size": entry["size"], "analysis": entry["analysis"], "cached": cached}
        stats = _mask_from(mask, entry)
    elif path_arg is not None:
        path = _need_path(args, "path")
        entry, cached = _decode(path, _analysis_max(args))
        threshold = _number(args, "threshold", 24.0, low=0.0, high=255.0)
        supplied = _color(args.get("background"))
        stats = _mask_stats(entry["arr"], supplied, threshold, "background", components=False)
        source = {"path": path, "role": "image", "size": entry["size"], "analysis": entry["analysis"], "cached": cached}
    else:
        return None, None
    box = stats["bbox"]
    aspect = None
    if box and box["w"]:
        aspect = round(box["h"] / float(box["w"]), 6)
    return {
        "source": source,
        "bbox": box,
        "coverage": stats["coverage"],
        "areaPx": stats["areaPx"],
        "centroid": stats["center"],
        "faceAspect": aspect,
        "symmetryVerticalIoU": _symmetry(stats["mask"]),
        "grid": stats["grid"],
    }, stats


def _mask_from(mask, entry):
    import numpy as _np

    box = None
    ys, xs = _np.nonzero(mask)
    if len(xs):
        box = {"x": int(xs.min()), "y": int(ys.min()), "w": int(xs.max() - xs.min() + 1), "h": int(ys.max() - ys.min() + 1)}
    area = int(mask.sum())
    total = int(mask.shape[0] * mask.shape[1])
    return {
        "mask": mask,
        "bbox": box,
        "coverage": round(area / float(total), 6) if total else 0.0,
        "areaPx": area,
        "center": {
            "x": round(float(_np.mean(xs)), 3) if area else None,
            "y": round(float(_np.mean(ys)), 3) if area else None,
        },
        "grid": {"w": int(mask.shape[1]), "h": int(mask.shape[0])},
        "background": None,
        "threshold": None,
    }


def _symmetry(mask):
    import numpy as _np

    ys, xs = _np.nonzero(mask)
    if not len(xs):
        return None
    box = {"x": int(xs.min()), "y": int(ys.min()), "w": int(xs.max() - xs.min() + 1), "h": int(ys.max() - ys.min() + 1)}
    crop = mask[box["y"]:box["y"] + box["h"], box["x"]:box["x"] + box["w"]]
    if crop.shape[1] < 2:
        return None
    return round(float(_iou(crop, _np.fliplr(crop))), 6)


@registry.register(
    "face",
    "ratios",
    kind="read",
    args=[
        "landmarks", "mask", "path", "width", "height", "threshold", "background",
        "analysisMax", "pose", "threeD", "3d",
    ],
    help="2-D face proportions (thirds, eye-line position, interocular, nose/mouth/jaw width, face aspect) from named landmark points; without landmarks it either does a documented silhouette analysis or raises NOT_IMPLEMENTED",
)
def face_ratios(args):
    if _flag(args, "pose", False) or _flag(args, "threeD", False) or _flag(args, "3d", False):
        raise OpsError(
            "NOT_IMPLEMENTED",
            "pose / 3-D face analysis is not implemented",
            hint="face_ratios is a 2-D proportion calculator over named points; pre-align or use a real 3-D face model pipeline",
        )
    raw = args.get("landmarks")
    points = _points(raw)
    width = _number(args, "width", None, low=1.0)
    height = _number(args, "height", None, low=1.0)
    result = {
        "width": width,
        "height": height,
        "unit": "input-units",
        "notes": [],
    }
    if points:
        ratios, unavailable = _ratios(points)
        result.update({
            "mode": "landmarks",
            "pointCount": len(points),
            "points": {name: [round(x, 6), round(y, 6)] for name, (x, y) in points.items()},
            "ratios": ratios,
            "unavailable": unavailable,
            "landmarkRatios": ratios,
            "silhouette": None,
            "definitions": dict(RATIO_DEFINITIONS),
            "notes": [
                "ratios are pure 2-D arithmetic over the points you supplied; no detector ran",
                "a ratio whose inputs are missing is listed in 'unavailable' instead of being guessed",
                "y grows downwards in image coordinates",
            ],
        })
        if width and height:
            result["notes"].append("width/height were supplied but landmark ratios are already normalised by faceWidth/faceHeight")
        return result

    silhouette, _stats = _silhouette(args)
    if silhouette:
        return {
            "mode": "silhouette",
            "points": {},
            "pointCount": 0,
            "ratios": [],
            "landmarkRatios": None,
            "unavailable": [
                {"name": name, "missing": ["landmarks"], "definition": RATIO_DEFINITIONS[name]}
                for name in ("upperThird", "middleThird", "lowerThird", "eyeLinePosition", "interocular", "noseWidthRatio", "mouthWidthRatio", "jawWidthRatio")
            ],
            "silhouette": silhouette,
            "definitions": dict(SILHOUETTE_DEFINITIONS),
            "unit": "analysis-grid pixels",
            "notes": [
                "no landmarks were supplied: landmark ratios are null rather than invented",
                "this build has no face detector, so only silhouette geometry is reported",
                "pass landmarks={name: [x, y], ...} for real proportions",
            ],
        }
    raise OpsError(
        "NOT_IMPLEMENTED",
        "face_ratios needs landmarks, or an explicit mask/path for the silhouette fallback",
        hint="pass landmarks={hairline:[x,y], brow:[x,y], ...}; this build deliberately ships no face detector",
    )


def _resolve_side(raw, key):
    if not isinstance(raw, dict):
        raise OpsError(
            "BAD_ARGS",
            "%r must be an object (landmarks or a face_ratios payload), got %r" % (key, raw),
            hint='pass {"landmarks": {...}} or the "ratios" list from a previous face_ratios call',
        )
    values = {}
    if isinstance(raw.get("ratios"), (list, tuple)):
        for item in raw["ratios"]:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                raise OpsError("BAD_ARGS", "%r.ratios entries must be {name, value}, got %r" % (key, item))
            value = item.get("value")
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)):
                values[item["name"]] = float(value)
        return values, "payload"
    if raw.get("landmarks") is not None:
        points = _points(raw.get("landmarks"), "%s.landmarks" % key)
        ratios, _ = _ratios(points)
        for item in ratios:
            if item["value"] is not None:
                values[item["name"]] = float(item["value"])
        return values, "landmarks"
    points = _points(raw, key)
    ratios, _ = _ratios(points)
    for item in ratios:
        if item["value"] is not None:
            values[item["name"]] = float(item["value"])
    return values, "landmarks"


@registry.register(
    "face",
    "compare",
    kind="read",
    args=["a", "b", "tolerance", "tolerancePercent", "metrics"],
    help="Compare two landmark-derived ratio sets metric by metric (delta + relative delta + out-of-tolerance list); no combined score, and NOT_IMPLEMENTED when neither side has landmark ratios",
)
def face_compare(args):
    values_a, mode_a = _resolve_side(args.get("a"), "a")
    values_b, mode_b = _resolve_side(args.get("b"), "b")
    if not values_a and not values_b:
        raise OpsError(
            "NOT_IMPLEMENTED",
            "face_compare has no landmark-derived ratios on either side",
            hint="supply landmarks={...} (or a face_ratios payload) on at least one side; silhouette-only sets carry no comparable proportions in this build",
        )
    raw_tolerance = args.get("tolerance")
    tolerance_default = 0.02
    tolerance_map = {}
    if isinstance(raw_tolerance, dict):
        for name, value in raw_tolerance.items():
            try:
                tolerance_map[str(name)] = float(value)
            except (TypeError, ValueError):
                raise OpsError("BAD_ARGS", "'tolerance' map values must be numbers, got %r" % (value,))
    elif raw_tolerance is not None:
        tolerance_default = _number(args, "tolerance", tolerance_default, low=0.0, high=1e9)
    percent = _number(args, "tolerancePercent", None, low=0.0, high=1e6)

    wanted = args.get("metrics")
    if wanted is not None:
        if not isinstance(wanted, (list, tuple)) or not wanted:
            raise OpsError("BAD_ARGS", "'metrics' must be a non-empty list of ratio names, got %r" % (wanted,))
        for item in wanted:
            if not isinstance(item, str):
                raise OpsError("BAD_ARGS", "'metrics' must contain strings, got %r" % (wanted,))

    names = []
    for name in list(values_a) + list(values_b):
        if name not in names:
            names.append(name)
    if wanted is not None:
        missing = [item for item in wanted if item not in names]
        if missing:
            raise OpsError(
                "BAD_ARGS",
                "requested metrics not present on either side: %s" % ", ".join(missing),
                hint="available: %s" % ", ".join(names),
            )
        names = [item for item in names if item in set(wanted)]

    rows = []
    skipped = []
    out_of_tolerance = []
    for name in names:
        if name not in values_a or name not in values_b:
            skipped.append({
                "name": name,
                "reason": "missing on a" if name not in values_a else "missing on b",
            })
            continue
        value_a = values_a[name]
        value_b = values_b[name]
        delta = value_b - value_a
        relative = None if value_a == 0.0 else delta / abs(value_a)
        tolerance = tolerance_map.get(name, tolerance_default)
        within = abs(delta) <= tolerance
        if percent is not None and value_a != 0.0:
            within = within or abs(relative) <= percent / 100.0
        row = {
            "name": name,
            "a": round(value_a, 6),
            "b": round(value_b, 6),
            "delta": round(delta, 6),
            "relativeDelta": None if relative is None else round(relative, 6),
            "tolerance": tolerance,
            "withinTolerance": bool(within),
            "definition": RATIO_DEFINITIONS.get(name),
        }
        rows.append(row)
        if not within:
            out_of_tolerance.append(row)
    return {
        "mode": {"a": mode_a, "b": mode_b},
        "rows": rows,
        "metricCount": len(rows),
        "outOfTolerance": out_of_tolerance,
        "outOfToleranceCount": len(out_of_tolerance),
        "skipped": skipped,
        "tolerance": {"default": tolerance_default, "perMetric": tolerance_map, "percent": percent},
        "notes": [
            "delta = b - a; the comparison is per metric, there is no aggregate score",
            "a ratio absent on either side is reported under 'skipped', never defaulted to 0",
        ],
    }


@registry.register(
    "face",
    "selftest",
    kind="read",
    args=[],
    help="Synthetic-landmark self check: the three thirds must equal 1/3, interocular must be exact, and a request with no landmarks must raise NOT_IMPLEMENTED",
)
def face_selftest(args):
    cases = []

    def case(name, expected, observed, ok=None):
        passed = bool(observed == expected) if ok is None else bool(ok)
        cases.append({"name": name, "ok": passed, "expected": expected, "observed": observed})

    landmarks = {
        "hairline": [50, 10],
        "brow": [50, 30],
        "eyeLine": [50, 40],
        "noseBase": [50, 50],
        "mouth": [50, 60],
        "chin": [50, 70],
        "leftEye": [30, 40],
        "rightEye": [70, 40],
        "leftFace": [10, 40],
        "rightFace": [90, 40],
        "noseLeft": [40, 50],
        "noseRight": [60, 50],
        "mouthLeft": [35, 60],
        "mouthRight": [65, 60],
        "jawLeft": [20, 55],
        "jawRight": [80, 55],
    }
    problems = {}
    try:
        result = face_ratios({"landmarks": landmarks})
        by_name = {item["name"]: item["value"] for item in result["ratios"]}
        thirds = (by_name.get("upperThird"), by_name.get("middleThird"), by_name.get("lowerThird"))
        case("thirds-equal-one-third", True, all(value is not None and abs(value - 1.0 / 3.0) < 1e-6 for value in thirds))
        case("upperThird", 0.333333, by_name.get("upperThird"))
        case("interocular", 0.5, by_name.get("interocular"))
        case("eyeLinePosition", 0.5, by_name.get("eyeLinePosition"))
        case("noseWidthRatio", 0.25, by_name.get("noseWidthRatio"))
        case("mouthWidthRatio", 0.375, by_name.get("mouthWidthRatio"))
        case("jawWidthRatio", 0.75, by_name.get("jawWidthRatio"))
        case("faceAspect", 0.75, by_name.get("faceAspect"))
        case("faceWidth", 80.0, by_name.get("faceWidth"))
        case("unavailable-empty", 0, len(result["unavailable"]))

        partial = face_ratios({"landmarks": {"hairline": [10, 10], "chin": [10, 70]}})
        case("partial-unavailable-nonempty", True, len(partial["unavailable"]) > 0)
        case("partial-ratios-empty", 0, len([item for item in partial["ratios"] if item["value"] is not None]))

        flipped = None
        try:
            face_ratios({"landmarks": {"hairline": [10, 70], "chin": [10, 10], "leftFace": [0, 0], "rightFace": [20, 0]}})
        except OpsError as exc:
            flipped = exc.code
        case("flipped-y-is-bad-args", "BAD_ARGS", flipped)

        nothing = None
        try:
            face_ratios({})
        except OpsError as exc:
            nothing = exc.code
        case("no-landmarks-no-mask-is-not-implemented", "NOT_IMPLEMENTED", nothing)

        pose = None
        try:
            face_ratios({"landmarks": landmarks, "pose": True})
        except OpsError as exc:
            pose = exc.code
        case("pose-is-not-implemented", "NOT_IMPLEMENTED", pose)

        comparison = face_compare({"a": {"landmarks": landmarks}, "b": {"landmarks": landmarks}})
        case("compare-self-delta-zero", True, all(row["delta"] == 0.0 for row in comparison["rows"]))
        case("compare-self-in-tolerance", 0, comparison["outOfToleranceCount"])
        wider = dict(landmarks)
        wider["rightEye"] = [76, 40]
        off = face_compare({"a": {"landmarks": landmarks}, "b": {"landmarks": wider}})
        names = {row["name"] for row in off["outOfTolerance"]}
        case("compare-detects-interocular", True, "interocular" in names)

        neither = None
        try:
            face_compare({"a": {"ratios": []}, "b": {"ratios": []}})
        except OpsError as exc:
            neither = exc.code
        case("compare-without-ratios-is-not-implemented", "NOT_IMPLEMENTED", neither)
    except OpsError as exc:
        problems["opsError"] = {"code": exc.code, "message": exc.message}

    return {
        "ok": bool(cases) and all(item["ok"] for item in cases) and not problems,
        "cases": cases,
        "caseCount": len(cases),
        "failed": [item["name"] for item in cases if not item["ok"]],
        "problems": problems,
        "notes": ["all arithmetic runs on synthetic points; no image is decoded for the landmark cases"],
    }


@registry.register(
    "face",
    "help",
    kind="read",
    args=[],
    help="Usage for the face family: the named landmark points, every ratio definition, the silhouette fallback, and the explicit non-goals (no detector, no 3-D, no pose)",
)
def face_help(args):
    lines = [
        "face family -- 2-D face proportions from named landmark points. There is NO face detector in this build.",
        "",
        "USAGE",
        '  face_ratios {"landmarks": {"hairline": [x, y], "brow": [x, y], "chin": [x, y], ...}}',
        '  face_ratios {"mask": "silhouette.png"}          # silhouette fallback, landmarkRatios = null',
        '  face_ratios {"path": "render.png"}              # silhouette via the qc background mask',
        '  face_compare {"a": {"landmarks": {...}}, "b": {"landmarks": {...}}, "tolerance": 0.02}',
        "  face_selftest {}",
        "  face_help {}",
        "",
        "NAMED POINTS (y grows downwards)",
        "  vertical  hairline brow eyeLine noseBase mouth chin",
        "  eyes      leftEye rightEye",
        "  face      leftFace rightFace (outer face width at the cheekbone line)",
        "  nose      noseLeft noseRight",
        "  mouth     mouthLeft mouthRight",
        "  jaw       jawLeft jawRight",
        "",
        "RATIOS (value, inputs, definition in the result)",
    ]
    for name, text in RATIO_DEFINITIONS.items():
        lines.append("  %-16s %s" % (name, text))
    lines.extend([
        "",
        "SILHOUETTE FALLBACK (only when no landmarks are given)",
    ])
    for name, text in SILHOUETTE_DEFINITIONS.items():
        lines.append("  %-20s %s" % (name, text))
    lines.extend([
        "",
        "NOT IMPLEMENTED (raises NOT_IMPLEMENTED with a hint)",
        "  - a face detector or landmark estimator: bring your own points",
        "  - pose / yaw / pitch normalisation and any 3-D face model",
        "  - landmark ratios from a mask alone: a silhouette has no eye/nose/mouth positions",
        "  - face_compare when neither side carries landmark ratios",
        "",
        "COMPARE SEMANTICS: delta = b - a, judged against tolerance (absolute, default 0.02) or",
        "tolerancePercent; per-metric overrides via tolerance={name: value}. No aggregate score.",
    ])
    return {"text": "\n".join(lines)}
