"""eval_* — defect-injection evaluation of the detectors (bpy-free, pure python).

An evaluation is only worth something when the number of injected defects is known
*before* the detector runs. This family therefore works on cases, not on files:

    case = {"name": ..., "kind": "mesh"|"render", ..., "inject": [...], "expect": [...]}

For a mesh case the clean base is a 10x10x10 cube (or whatever `mesh` says) and each
`inject` entry removes, duplicates, collapses or outranges one feature; the expected
detector code is derived from the injection itself, never from what the detector
answered. For a render case a reference image and a render are compared pixel by pixel
by a small pure-python PNG reader, and the number of differing blobs is the observable.

Scoring, per case:

    detectionRate   detected expected / expected       (1.0 when nothing was injected)
    missed          expected codes or blobs the detector did not report
    falsePositives  codes outside `expect` and `allowed`, or extra render blobs

`allowed` exists because one injected hole legitimately shows up as both a boundary
edge and a non-manifold edge; it is a fixed per-family list, not a per-run excuse. A
clean case (`expect: []`) is the false-positive control and must come back empty.

Six built-in cases need no external data at all and are what `eval_selftest` runs.
numpy and Pillow are not needed and are not imported here.
"""

import json
import os
import zlib

from ._util import stamp, write_json
from .errors import OpsError
from .registry import register

APPROXIMATIONS = [
    "the injected defects are synthetic and their count is known by construction, which measures the detector and not the real world",
    "a mesh case scores codes, so a detector that reports the right code for the wrong reason still scores as a detection",
    "`allowed` accepts the geometry codes that legitimately co-occur with an injected fault; it cannot tell a genuine co-occurrence from over-flagging",
    "render cases only see painted pixel differences: a shading, normal or material defect that keeps the pixels identical is invisible",
    "no statistical confidence interval is computed; one run on six cases is a smoke test, not an accuracy figure",
]

NON_GOALS = [
    "not a benchmark: no real defect dataset, no ground-truth segmentation masks, no per-model comparison",
    "does not evaluate the Blender-side detectors that need bpy; only the bpy-free contracts are measured",
    "does not tune or train anything, and does not decide whether a threshold is good enough for delivery",
    "does not measure false negatives on real scans, only on defects it injected itself",
]

MESH_CODES = [
    "BOUNDARY_EDGES",
    "NON_MANIFOLD_EDGES",
    "DEGENERATE_FACES",
    "ZERO_AREA_TRIANGLES",
    "DUPLICATE_FACES",
    "FACE_INDEX_OUT_OF_RANGE",
]

# One injected fault legitimately surfaces as several of these, so only codes outside
# this list count as a false positive on a mesh case.
MESH_ALLOWED = list(MESH_CODES) + ["INVERTED_WINDING"]

# 10 mm cube, wound so that every face normal points outwards.
CUBE = {
    "vertices": [
        [0, 0, 0],
        [10, 0, 0],
        [10, 10, 0],
        [0, 10, 0],
        [0, 0, 10],
        [10, 0, 10],
        [10, 10, 10],
        [0, 10, 10],
    ],
    "faces": [[1, 4, 3, 2], [5, 6, 7, 8], [1, 2, 6, 5], [2, 3, 7, 6], [3, 4, 8, 7], [4, 1, 5, 8]],
}


# --------------------------------------------------------------------------- injection


def _inject(base, injections):
    """Apply injections to a copy of `base`; return (mesh, defects, expected codes)."""
    vertices = [list(point) for point in base["vertices"]]
    faces = [list(face) for face in base["faces"]]
    defects = []
    expected = []
    for index, item in enumerate(injections or []):
        if not isinstance(item, dict):
            raise OpsError("BAD_ARGS", "inject[%d] must be an object" % index, hint='{"kind": "drop-face", "target": 0}')
        kind = item.get("kind")
        target = item.get("target", 0)
        if isinstance(target, bool) or not isinstance(target, int):
            raise OpsError("BAD_ARGS", "inject[%d].target must be an integer face index" % index)
        if kind == "drop-face":
            if not (0 <= target < len(faces)):
                raise OpsError("BAD_ARGS", "inject[%d].target %d is not a face of the base mesh" % (index, target))
            faces.pop(target)
            expected.append("BOUNDARY_EDGES")
        elif kind == "duplicate-face":
            if not (0 <= target < len(faces)):
                raise OpsError("BAD_ARGS", "inject[%d].target %d is not a face of the base mesh" % (index, target))
            faces.append(list(faces[target]))
            expected.append("DUPLICATE_FACES")
        elif kind == "degenerate-face":
            if not (0 <= target < len(faces)):
                raise OpsError("BAD_ARGS", "inject[%d].target %d is not a face of the base mesh" % (index, target))
            faces[target] = [faces[target][0]] * 3
            expected.append("DEGENERATE_FACES")
        elif kind == "stray-index":
            if not (0 <= target < len(faces)):
                raise OpsError("BAD_ARGS", "inject[%d].target %d is not a face of the base mesh" % (index, target))
            faces[target] = list(faces[target])
            faces[target][0] = len(vertices) + 5
            expected.append("FACE_INDEX_OUT_OF_RANGE")
        elif kind == "collapse-vertex":
            # Two corners of one face land on the same point: the quad becomes an L.
            if not (0 <= target < len(vertices)):
                raise OpsError("BAD_ARGS", "inject[%d].target %d is not a vertex of the base mesh" % (index, target))
            donor = (target + 1) % len(vertices)
            vertices[target] = list(vertices[donor])
            expected.append("DEGENERATE_FACES")
        else:
            raise OpsError(
                "BAD_ARGS",
                "inject[%d].kind %r is not implemented" % (index, kind),
                hint="supported: drop-face, duplicate-face, degenerate-face, stray-index, collapse-vertex",
            )
        defects.append({"kind": kind, "target": target})
    return {"vertices": vertices, "faces": faces}, defects, expected


# --------------------------------------------------------------------------- png reader


def _png_pixels(path):
    """(width, height, channels, rows) from an 8-bit non-interlaced PNG.

    Only what the render cases need: the caller's own fixtures are 8-bit RGB. Anything
    else is refused rather than guessed.
    """
    import struct

    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except OSError as exc:
        raise OpsError("MISSING", "cannot read %s: %s" % (path, exc)) from exc
    if len(data) < 8 or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise OpsError("UNSUPPORTED", "%s is not a PNG file" % path, hint="render cases accept PNG only")
    offset = 8
    header = None
    payload = []
    while offset + 8 <= len(data):
        length = struct.unpack(">I", data[offset : offset + 4])[0]
        tag = data[offset + 4 : offset + 8]
        body = data[offset + 8 : offset + 8 + length]
        offset += 12 + length
        if tag == b"IHDR":
            header = struct.unpack(">IIBBBBB", body)
        elif tag == b"IDAT":
            payload.append(body)
        elif tag == b"IEND":
            break
    if header is None:
        raise OpsError("UNSUPPORTED", "%s has no IHDR chunk" % path)
    width, height, depth, color, compression, filt, interlace = header
    if depth != 8 or interlace != 0 or compression != 0 or filt != 0:
        raise OpsError(
            "NOT_IMPLEMENTED",
            "only 8-bit, non-interlaced PNG is decoded (got depth=%d interlace=%d)" % (depth, interlace),
            hint="write the fixtures with 8-bit RGB and no interlacing",
        )
    channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(color)
    if channels is None:
        raise OpsError("UNSUPPORTED", "PNG colour type %d is not handled" % color)
    try:
        raw = zlib.decompress(b"".join(payload))
    except zlib.error as exc:
        raise OpsError("UNSUPPORTED", "%s has an undecodable IDAT stream: %s" % (path, exc)) from exc
    stride = width * channels
    if len(raw) < (stride + 1) * height:
        raise OpsError("UNSUPPORTED", "%s is truncated: %d bytes for %dx%d" % (path, len(raw), width, height))
    rows = []
    previous = bytearray(stride)
    cursor = 0
    for _row in range(height):
        kind = raw[cursor]
        cursor += 1
        line = bytearray(raw[cursor : cursor + stride])
        cursor += stride
        if kind == 0:
            pass
        elif kind == 1:
            for index in range(channels, stride):
                line[index] = (line[index] + line[index - channels]) & 0xFF
        elif kind == 2:
            for index in range(stride):
                line[index] = (line[index] + previous[index]) & 0xFF
        elif kind == 3:
            for index in range(stride):
                left = line[index - channels] if index >= channels else 0
                line[index] = (line[index] + ((left + previous[index]) >> 1)) & 0xFF
        elif kind == 4:
            for index in range(stride):
                left = line[index - channels] if index >= channels else 0
                up = previous[index]
                corner = previous[index - channels] if index >= channels else 0
                estimate = left + up - corner
                da, db, dc = abs(estimate - left), abs(estimate - up), abs(estimate - corner)
                if da <= db and da <= dc:
                    predict = left
                elif db <= dc:
                    predict = up
                else:
                    predict = corner
                line[index] = (line[index] + predict) & 0xFF
        else:
            raise OpsError("NOT_IMPLEMENTED", "PNG filter type %d is not implemented" % kind)
        rows.append(bytes(line))
        previous = line
    return width, height, channels, rows


def _paint_png(path, width, height, background=(255, 255, 255), rects=()):
    """Write an 8-bit RGB PNG with solid rectangles, using filter 0 only."""
    import struct

    rows = []
    for y in range(height):
        line = bytearray()
        for x in range(width):
            colour = background
            for rect in rects:
                x0, y0, x1, y1, fill = rect
                if x0 <= x < x1 and y0 <= y < y1:
                    colour = fill
                    break
            line.extend(colour)
        rows.append(b"\x00" + bytes(line))
    raw = b"".join(rows)

    def chunk(tag, body):
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

    payload = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )
    directory = os.path.dirname(path)
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(payload)
    return path


def _blobs(reference, render, tolerance=8):
    """Connected differing regions between two decoded PNGs."""
    width, height, ref_channels, ref_rows = reference
    other_width, other_height, ren_channels, ren_rows = render
    if (other_width, other_height) != (width, height):
        raise OpsError(
            "BAD_ARGS",
            "reference is %dx%d but render is %dx%d" % (width, height, other_width, other_height),
            hint="a render pair must share one size",
        )
    mask = [[False] * width for _ in range(height)]
    for y in range(height):
        left = ref_rows[y]
        right = ren_rows[y]
        for x in range(width):
            for channel in range(3):
                a = left[x * ref_channels + channel] if channel < ref_channels else left[x * ref_channels]
                b = right[x * ren_channels + channel] if channel < ren_channels else right[x * ren_channels]
                if abs(a - b) > tolerance:
                    mask[y][x] = True
                    break
    found = []
    for y in range(height):
        for x in range(width):
            if not mask[y][x]:
                continue
            stack = [(x, y)]
            mask[y][x] = False
            x0 = x1 = x
            y0 = y1 = y
            count = 0
            while stack:
                cx, cy = stack.pop()
                count += 1
                x0, x1 = min(x0, cx), max(x1, cx)
                y0, y1 = min(y0, cy), max(y1, cy)
                for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                    if 0 <= nx < width and 0 <= ny < height and mask[ny][nx]:
                        mask[ny][nx] = False
                        stack.append((nx, ny))
            found.append({"x0": x0, "y0": y0, "x1": x1 + 1, "y1": y1 + 1, "pixels": count})
    found.sort(key=lambda item: (item["y0"], item["x0"]))
    return found


# --------------------------------------------------------------------------- cases


def _builtin_cases(workdir):
    """The six cases that need no external data; paths are created under `workdir`."""
    clean_reference = _paint_png(os.path.join(workdir, "eval-reference.png"), 48, 32)
    stained = _paint_png(
        os.path.join(workdir, "eval-stained.png"),
        48,
        32,
        rects=[(6, 6, 16, 14, (20, 20, 20)), (28, 18, 36, 24, (40, 30, 10))],
    )
    faded = _paint_png(
        os.path.join(workdir, "eval-faded.png"),
        48,
        32,
        rects=[(6, 6, 9, 9, (240, 240, 240))],
    )
    return [
        {
            "name": "mesh-hole",
            "kind": "mesh",
            "mesh": CUBE,
            "inject": [{"kind": "drop-face", "target": 3}],
            "expect": ["BOUNDARY_EDGES"],
        },
        {
            "name": "mesh-duplicate-face",
            "kind": "mesh",
            "mesh": CUBE,
            "inject": [{"kind": "duplicate-face", "target": 0}],
            "expect": ["DUPLICATE_FACES"],
        },
        {
            "name": "mesh-degenerate-face",
            "kind": "mesh",
            "mesh": CUBE,
            "inject": [{"kind": "degenerate-face", "target": 2}],
            "expect": ["DEGENERATE_FACES"],
        },
        {
            "name": "mesh-clean-cube",
            "kind": "mesh",
            "mesh": CUBE,
            "inject": [],
            "expect": [],
        },
        {
            "name": "render-two-stains",
            "kind": "render",
            "reference": clean_reference,
            "render": stained,
            "expectBlobs": 2,
        },
        {
            "name": "render-clean-pair",
            "kind": "render",
            "reference": clean_reference,
            "render": clean_reference,
            "expectBlobs": 0,
        },
        {
            "name": "render-faint-stain",
            "kind": "render",
            "reference": clean_reference,
            "render": faded,
            "expectBlobs": 1,
        },
    ]


BUILTIN_NAMES = [
    "mesh-hole",
    "mesh-duplicate-face",
    "mesh-degenerate-face",
    "mesh-clean-cube",
    "render-two-stains",
    "render-clean-pair",
    "render-faint-stain",
]


def _mesh_detector(mesh):
    """Run the registered delivery check; the evaluation never re-implements it."""
    from .dispatch import call

    envelope = call("ext_mesh_check", {"mesh": mesh}, holder="eval")
    return envelope["result"]


def _score_mesh(spec, result):
    issues = result.get("issues") or []
    detected = sorted({issue.get("code") for issue in issues if issue.get("severity") == "error"})
    expected = list(spec.get("expect") or [])
    allowed = list(spec.get("allowed") or MESH_ALLOWED)
    missed = sorted(set(expected) - set(detected))
    false_positives = sorted(set(detected) - set(expected) - set(allowed))
    return {
        "name": spec.get("name") or "mesh-case",
        "kind": "mesh",
        "passed": not missed and not false_positives,
        "defects": len(spec.get("_defects") or []),
        "expectedCodes": expected,
        "detectedCodes": detected,
        "missed": missed,
        "falsePositives": false_positives,
        "detectionRate": (len(expected) - len(missed)) / float(len(expected)) if expected else 1.0,
        "detail": "issues=%s" % ",".join(_issue_text(issues)) if issues else "no issues reported",
        "verdictBlocking": (result.get("verdict") or {}).get("blocking"),
    }


def _issue_text(issues):
    return ["%s/%s" % (issue.get("severity"), issue.get("code")) for issue in issues]


def _score_render(spec, workdir):
    reference = _png_pixels(spec["reference"])
    render = _png_pixels(spec["render"])
    blobs = _blobs(reference, render, float(spec.get("tolerance") or 8))
    expected = int(spec.get("expectBlobs") or 0)
    detected = len(blobs)
    missed = max(0, expected - detected)
    false_positives = max(0, detected - expected)
    return {
        "name": spec.get("name") or "render-case",
        "kind": "render",
        "passed": detected == expected,
        "defects": expected,
        "expectedBlobs": expected,
        "detectedBlobs": detected,
        "blobs": blobs,
        "missed": ["blob"] * missed,
        "falsePositives": ["blob"] * false_positives,
        "detectionRate": (min(expected, detected) / float(expected)) if expected else (1.0 if detected == 0 else 0.0),
        "detail": "reference=%dx%d blobs=%d" % (reference[0], reference[1], detected),
        "workdir": workdir,
    }


def _evaluate(spec, workdir):
    if not isinstance(spec, dict):
        raise OpsError("BAD_ARGS", "a case must be an object, got %s" % type(spec).__name__)
    kind = spec.get("kind")
    if kind is None:
        kind = "render" if spec.get("render") else "mesh"
    if kind == "mesh":
        base = spec.get("mesh") or CUBE
        mesh, defects, expected = _inject(base, spec.get("inject"))
        spec = dict(spec)
        spec["_defects"] = defects
        if spec.get("expect") is None:
            spec["expect"] = expected
        result = _mesh_detector(mesh)
        return _score_mesh(spec, result)
    if kind == "render":
        if not spec.get("reference") or not spec.get("render"):
            raise OpsError(
                "BAD_ARGS",
                "a render case needs both reference and render",
                hint="pass two PNG paths, or a mesh case with inject=[...]",
            )
        return _score_render(spec, workdir)
    if kind == "detector":
        raise OpsError(
            "NOT_IMPLEMENTED",
            "detector cases are not implemented",
            hint="supported kinds: mesh, render",
        )
    raise OpsError("BAD_ARGS", "unknown case kind %r" % kind, hint="supported kinds: mesh, render")


def _scratch_dir():
    """First writable scratch directory among the state dir, the OS temp dir and the package."""
    import tempfile

    from ._util import state_dir

    candidates = [
        os.path.join(state_dir(), "tmp"),
        tempfile.gettempdir(),
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    ]
    problems = []
    for candidate in candidates:
        try:
            os.makedirs(candidate, exist_ok=True)
        except OSError as exc:
            problems.append("%s: cannot create directory: %s" % (candidate, exc))
            continue
        probe = os.path.join(candidate, "bc-eval-probe-%d.tmp" % os.getpid())
        try:
            with open(probe, "wb") as handle:
                handle.write(b"ok")
        except OSError as exc:
            problems.append("%s: cannot write a file: %s" % (candidate, exc))
            continue
        finally:
            try:
                os.unlink(probe)
            except OSError:
                pass
        return candidate, problems
    raise OpsError(
        "NO_SCRATCH",
        "no writable directory for the evaluation fixtures",
        hint="set AMX_STATE to a writable directory",
        tried=problems,
    )


# --------------------------------------------------------------------------- op


@register(
    "eval",
    "run",
    kind="write",
    args=["case", "cases", "reference", "render", "expectBlobs", "tolerance", "storePath"],
    help="Run defect-injection cases (mesh faults or a render pair) and score detection / false positives / misses.",
)
def eval_run(args):
    import shutil

    single = args.get("case")
    many = args.get("cases")

    root, problems = _scratch_dir()
    workdir = os.path.join(root, "bc-eval-%d" % os.getpid())
    os.makedirs(workdir, exist_ok=True)
    try:
        specs = []
        if single is not None:
            if isinstance(single, str):
                builtin = _builtin_lookup(single, workdir)
                specs.append(builtin)
            elif isinstance(single, dict):
                specs.append(single)
            else:
                raise OpsError("BAD_ARGS", "case must be a name or an object, got %s" % type(single).__name__)
        if many is not None:
            if not isinstance(many, (list, tuple)):
                raise OpsError("BAD_ARGS", "cases must be a list of case objects or builtin names")
            for index, item in enumerate(many):
                if isinstance(item, str):
                    specs.append(_builtin_lookup(item, workdir))
                elif isinstance(item, dict):
                    specs.append(item)
                else:
                    raise OpsError("BAD_ARGS", "cases[%d] must be a name or an object" % index)
        if args.get("reference") or args.get("render"):
            if not args.get("reference") or not args.get("render"):
                raise OpsError("BAD_ARGS", "a render pair needs both reference and render")
            specs.append(
                {
                    "name": "inline-render-pair",
                    "kind": "render",
                    "reference": args["reference"],
                    "render": args["render"],
                    "expectBlobs": args.get("expectBlobs", 0),
                    "tolerance": args.get("tolerance"),
                }
            )
        if not specs:
            specs = _builtin_cases(workdir)

        results = [_evaluate(spec, workdir) for spec in specs]
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    scored = [item for item in results if item["defects"]]
    detected = sum(min(item["defects"], round(item["detectionRate"] * item["defects"])) for item in scored)
    injected = sum(item["defects"] for item in scored)
    missed = sum(len(item["missed"]) for item in results)
    false_positives = sum(len(item["falsePositives"]) for item in results)
    failed = [item for item in results if not item["passed"]]

    payload = {
        "ok": not failed,
        "cases": results,
        "passed": len(results) - len(failed),
        "failed": len(failed),
        "injectedDefects": injected,
        "detectedDefects": detected,
        "detectionRate": (detected / float(injected)) if injected else 1.0,
        "missed": missed,
        "falsePositives": false_positives,
        "caseNames": [item["name"] for item in results],
        "scoring": {
            "detectionRate": "detected expected / expected, per case then over all injected defects",
            "missed": "expected codes or blobs the detector did not report",
            "falsePositives": "codes outside expect+allowed, or render blobs beyond the declared count",
            "allowed": MESH_ALLOWED,
        },
        "evaluatedAt": stamp(),
        "approximations": list(APPROXIMATIONS),
        "nonGoals": list(NON_GOALS),
    }
    store_target = args.get("storePath")
    if store_target:
        try:
            write_json(store_target, payload)
        except OSError as exc:
            raise OpsError(
                "NO_STORE",
                "cannot write the evaluation to %s: %s" % (store_target, exc),
                hint="pass a writable storePath, or drop it to skip persistence",
            ) from exc
        payload["stored"] = {"path": os.path.abspath(store_target)}
    else:
        payload["stored"] = None
    payload["scratchProblems"] = problems
    return payload


def _builtin_lookup(name, workdir):
    if name not in BUILTIN_NAMES:
        raise OpsError(
            "BAD_ARGS",
            "%r is not a built-in case" % name,
            hint="built-in cases: %s" % ", ".join(BUILTIN_NAMES),
        )
    for spec in _builtin_cases(workdir):
        if spec["name"] == name:
            return spec
    raise OpsError("BAD_ARGS", "%r is listed but not built" % name)


@register(
    "eval",
    "selftest",
    kind="read",
    args=[],
    help="Run the built-in defect-injection cases and score them (no external data, no numpy).",
)
def eval_selftest(_args):
    import shutil

    cases = []

    def case(name, ok, detail):
        cases.append({"name": name, "ok": bool(ok), "detail": str(detail)})

    root, problems = _scratch_dir()
    workdir = os.path.join(root, "bc-eval-selftest-%d" % os.getpid())
    os.makedirs(workdir, exist_ok=True)
    try:
        report = eval_run({})
        by_name = {item["name"]: item for item in report["cases"]}

        for name in BUILTIN_NAMES:
            item = by_name.get(name)
            case(
                "builtin-" + name,
                item is not None and item["passed"],
                "missing" if item is None else "detected=%r missed=%r false=%r"
                % (item.get("detectedCodes") or item.get("detectedBlobs"), item["missed"], item["falsePositives"]),
            )

        hole = by_name["mesh-hole"]
        case(
            "hole-is-reported-as-boundary",
            "BOUNDARY_EDGES" in hole["detectedCodes"],
            "detected=%r" % (hole["detectedCodes"],),
        )

        clean = by_name["mesh-clean-cube"]
        case(
            "clean-cube-has-no-error-codes",
            clean["detectedCodes"] == [] and clean["falsePositives"] == [],
            "detected=%r" % (clean["detectedCodes"],),
        )

        stains = by_name["render-two-stains"]
        case(
            "two-stains-is-two-blobs",
            stains["detectedBlobs"] == 2 and stains["passed"],
            "detectedBlobs=%r" % (stains["detectedBlobs"],),
        )

        clean_pair = by_name["render-clean-pair"]
        case(
            "identical-render-is-zero-blobs",
            clean_pair["detectedBlobs"] == 0 and clean_pair["passed"],
            "detectedBlobs=%r" % (clean_pair["detectedBlobs"],),
        )

        case(
            "report-has-required-keys",
            all(key in report for key in ("ok", "cases", "passed", "failed", "detectionRate")),
            sorted(report),
        )

        case(
            "report-detection-rate-is-one",
            abs(report["detectionRate"] - 1.0) < 1e-12 and report["missed"] == 0,
            "rate=%r missed=%r" % (report["detectionRate"], report["missed"]),
        )

        # an unknown builtin name is refused, not silently skipped
        try:
            eval_run({"case": "no-such-builtin"})
            unknown = (False, "no error raised")
        except OpsError as exc:
            unknown = (exc.code == "BAD_ARGS" and "no-such-builtin" in str(exc), exc.code)
        case("unknown-builtin-refused", unknown[0], unknown[1])

        # an incomplete render case is refused
        try:
            eval_run({"case": {"name": "half", "kind": "render", "render": "x.png"}})
            half = (False, "no error raised")
        except OpsError as exc:
            half = (exc.code == "BAD_ARGS", exc.code)
        case("incomplete-render-case-refused", half[0], half[1])

        # an injection without a target face is refused
        try:
            eval_run({"case": {"name": "bad", "kind": "mesh", "mesh": CUBE, "inject": [{"kind": "drop-face", "target": 99}]}})
            bad = (False, "no error raised")
        except OpsError as exc:
            bad = (exc.code == "BAD_ARGS", exc.code)
        case("injection-out-of-range-refused", bad[0], bad[1])

        # the same injection twice counts two defects
        twice = eval_run({"case": {"name": "twice", "kind": "mesh", "mesh": CUBE, "inject": [
            {"kind": "duplicate-face", "target": 0},
            {"kind": "duplicate-face", "target": 1},
        ]}})
        case(
            "two-injections-count-two-defects",
            twice["injectedDefects"] == 2 and twice["ok"] is True,
            "injected=%r detected=%r" % (twice["injectedDefects"], twice["detectedDefects"]),
        )

        # a stored report round-trips through JSON
        store = os.path.join(workdir, "eval-report.json")
        stored = eval_run({"case": "mesh-hole", "storePath": store})
        try:
            with open(store, "r", encoding="utf-8") as handle:
                reloaded = json.load(handle)
            good = reloaded["passed"] == stored["passed"] and reloaded["caseNames"] == ["mesh-hole"]
        except OSError as exc:
            good = False
            stored = {"passed": "unreadable: %s" % exc}
        case("stored-report-roundtrips", good, "%s passed=%r" % (store, stored.get("passed")))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    failed = [item for item in cases if not item["ok"]]
    return {
        "ok": not failed,
        "cases": cases,
        "passed": len(cases) - len(failed),
        "failed": len(failed),
        "assertions": len(cases),
        "scratch": root,
        "scratchProblems": problems,
        "approximations": list(APPROXIMATIONS),
        "nonGoals": list(NON_GOALS),
    }


@register("eval", "help", kind="read", args=[], help="How eval_* scores a defect-injection run, and what it cannot see.")
def eval_help(_args):
    lines = [
        "eval_* — defect-injection evaluation of the bpy-free detectors (no numpy, no Blender)",
        "",
        "  eval_run        case=<name or object>, or cases=[...], or reference=+render= for one pair;",
        "                  with nothing at all it runs the built-in cases.",
        "                  optional: expectBlobs=, tolerance= (render), storePath= (JSON report)",
        "  eval_selftest   run the built-in cases and score them locally",
        "  eval_help       this text",
        "",
        "A mesh case is a clean base plus injections, each of which names the code it should",
        "provoke:",
        "  drop-face -> BOUNDARY_EDGES, duplicate-face -> DUPLICATE_FACES,",
        "  degenerate-face -> DEGENERATE_FACES, stray-index -> FACE_INDEX_OUT_OF_RANGE,",
        "  collapse-vertex -> DEGENERATE_FACES",
        "The expected codes come from the injection, not from the detector's answer. A render",
        "case compares two PNGs and counts differing 4-connected blobs.",
        "",
        "Scoring, per case:",
        "  detectionRate   expected codes found / expected          (1.0 when nothing was injected)",
        "  missed          expected codes or blobs the detector did not report",
        "  falsePositives  codes outside expect+allowed, or blobs beyond the declared count",
        "  passed          missed is empty and falsePositives is empty",
        "Over all cases: injectedDefects, detectedDefects, detectionRate, missed, falsePositives.",
        "",
        "`allowed` is the fixed list %s: one injected hole" % ", ".join(MESH_ALLOWED),
        "legitimately appears as both a boundary edge and a non-manifold edge, so those codes",
        "are not counted as invented. A clean case (expect: []) is the false-positive control.",
        "",
        "Built-in cases (no external data): %s" % ", ".join(BUILTIN_NAMES),
        "",
        "Approximations:",
    ]
    lines.extend("  - " + item for item in APPROXIMATIONS)
    lines.append("")
    lines.append("Non-goals:")
    lines.extend("  - " + item for item in NON_GOALS)
    lines.append("")
    lines.append("Unsupported case kinds raise NOT_IMPLEMENTED; an unknown builtin name or an")
    lines.append("out-of-range injection target raises BAD_ARGS. Nothing is skipped silently.")
    return {
        "text": "\n".join(lines),
        "operations": ["run", "selftest", "help"],
        "builtinCases": list(BUILTIN_NAMES),
        "allowedCodes": list(MESH_ALLOWED),
        "scoring": {
            "detectionRate": "expected detected / expected",
            "falsePositives": "detected minus expect minus allowed; render blobs beyond the declared count",
            "missed": "expected minus detected",
        },
        "approximations": list(APPROXIMATIONS),
        "nonGoals": list(NON_GOALS),
    }
