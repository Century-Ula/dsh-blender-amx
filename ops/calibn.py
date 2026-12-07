"""calib_* — turn pixels into a real length, and store the factor (bpy-free, pure python).

A scale is never invented. `calib_run` accepts one of two honest answers:

    1. two pixel points plus the real length between them -> unitPerPx = realLength / px
    2. a label that already holds a stored calibration -> that record is returned

With neither a measurement nor a stored record the answer is `unit: null`, because a
millimetre-per-pixel factor cannot be derived from an image alone. Anything that
*sounds* like a measurement but is incomplete (points without realLength, realLength
without points, two identical points) is refused with `BAD_ARGS` instead of being
rounded into a plausible number.

The image itself is used for one thing only: proving that the two pixel points lie
inside it. PNG dimensions are read from the IHDR header with `struct`, so the whole
family works without numpy or Pillow; other formats fall back to a lazy Pillow import
and, when that is unavailable too, the bounds check is reported as not performed.
"""

import json
import math
import os
import struct

from ._util import read_json, stamp, store_path, write_json
from .errors import OpsError
from .registry import register

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

APPROXIMATIONS = [
    "a two-point calibration is one global factor: it assumes both points sit in a plane parallel to the sensor",
    "lens and perspective distortion are not corrected, so the factor drifts away from the point pair",
    "the factor is reported at full float precision but is only as trustworthy as the two points",
    "image dimensions come from the PNG IHDR header; other formats need Pillow, and without it the bounds check is skipped",
]

NON_GOALS = [
    "does not find the object, its corners or any feature: the two pixel points are the caller's",
    "does not read a scale bar, a ruler or an Exif focal length",
    "does not infer a unit from the file name or the metadata; `unit` is whatever the caller declares",
    "does not convert the aspect ratio of a non-square pixel image",
    "does not calibrate a camera, only a flat length in the image plane",
]


# --------------------------------------------------------------------------- helpers


def _text(args, key, required=False):
    value = args.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise OpsError("BAD_ARGS", "%s is required" % key, hint="pass a non-empty string")
        return None
    if not isinstance(value, str):
        raise OpsError("BAD_ARGS", "%s must be a string, got %s" % (key, type(value).__name__))
    return value.strip()


def _number(args, key, positive=False):
    value = args.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OpsError("BAD_ARGS", "%s must be a number, got %r" % (key, value))
    number = float(value)
    if positive and number <= 0.0:
        raise OpsError("BAD_ARGS", "%s must be > 0, got %r" % (key, value))
    return number


def _pixel(value, where):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise OpsError("BAD_ARGS", "%s must be [x, y], got %r" % (where, value))
    out = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise OpsError("BAD_ARGS", "%s must hold numbers, got %r" % (where, value))
        out.append(float(item))
    return out


def _points(args):
    """{"a": [x, y], "b": [x, y]} from `points`, or None when the caller gave none."""
    raw = args.get("points")
    if raw is None:
        return None
    if isinstance(raw, dict):
        first = raw.get("a", raw.get("from"))
        second = raw.get("b", raw.get("to"))
        if first is None or second is None:
            raise OpsError("BAD_ARGS", "points must carry both a and b", hint='{"a": [x, y], "b": [x, y]}')
        return {"a": _pixel(first, "points.a"), "b": _pixel(second, "points.b")}
    if isinstance(raw, (list, tuple)):
        if len(raw) != 2:
            raise OpsError("BAD_ARGS", "points must hold exactly two [x, y] pairs, got %d" % len(raw))
        return {"a": _pixel(raw[0], "points[0]"), "b": _pixel(raw[1], "points[1]")}
    raise OpsError("BAD_ARGS", "points must be {a, b} or [[x, y], [x, y]], got %s" % type(raw).__name__)


def _png_size(head):
    if len(head) < 24 or not head.startswith(PNG_SIGNATURE):
        return None
    if head[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", head[16:24])
    return int(width), int(height)


def _pillow_size(path):
    """((width, height) or None, why) — Pillow stays optional on purpose."""
    try:
        from PIL import Image
    except Exception as exc:  # noqa: BLE001 - the environment, not the code
        return None, "Pillow is not importable (%s)" % exc
    try:
        with Image.open(path) as image:
            return tuple(int(value) for value in image.size), None
    except Exception as exc:  # noqa: BLE001 - an unreadable image is caller input
        return None, "Pillow cannot open it (%s)" % exc


def _image_info(path):
    """What the image contributes: its dimensions, or why we do not know them."""
    if not path:
        return {"provided": False, "note": "no reference image was passed; pixel bounds were not checked"}
    target = os.path.abspath(os.path.expanduser(path))
    if not os.path.exists(target):
        raise OpsError("MISSING", "no such image: %s" % target, hint="pass an existing image path")
    try:
        with open(target, "rb") as handle:
            head = handle.read(64)
    except OSError as exc:
        raise OpsError("IMAGE_UNREADABLE", "cannot read %s: %s" % (target, exc)) from exc
    size = _png_size(head)
    if size:
        return {
            "provided": True,
            "path": target,
            "format": "png",
            "size": [size[0], size[1]],
            "sizeSource": "png-header",
            "note": "dimensions read from the IHDR header without Pillow",
        }
    size, why = _pillow_size(target)
    if size:
        return {
            "provided": True,
            "path": target,
            "format": os.path.splitext(target)[1].lstrip(".").lower() or "unknown",
            "size": [size[0], size[1]],
            "sizeSource": "pillow",
            "note": "dimensions read through Pillow",
        }
    return {
        "provided": True,
        "path": target,
        "format": os.path.splitext(target)[1].lstrip(".").lower() or "unknown",
        "size": None,
        "sizeSource": "unknown",
        "note": why or "the image size is unknown, so pixel bounds were not checked",
    }


def _inside(image, points):
    """True when both points fit the image strictly inside; None when the size is unknown."""
    size = (image or {}).get("size")
    if not size or not points:
        return None
    width, height = size
    for name in ("a", "b"):
        x, y = points[name]
        if not (0.0 <= x < width and 0.0 <= y < height):
            return False
    return True


def _scratch_dir():
    """First writable scratch directory among the state dir, the OS temp dir and the package.

    Copied from `ops/gate.py` on purpose: a hard-coded `tempfile.gettempdir()` is wrong
    often enough that a sandbox denying writes there would look like a selftest bug.
    The probe writes a plain file instead of creating a subdirectory first, because some
    sandboxes allow new files next to known ones and deny everything inside a directory
    the process just created.
    """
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
        probe = os.path.join(candidate, "bc-calib-probe-%d.tmp" % os.getpid())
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
        "no writable directory for the calibration fixtures",
        hint="set AMX_STATE to a writable directory",
        tried=problems,
    )


def _write_solid_png(path, width, height, rgb=(255, 255, 255)):
    """A hand-written PNG, so the selftest needs neither Pillow nor numpy."""
    import zlib

    row = b"\x00" + bytes(rgb) * width
    raw = row * height

    def chunk(tag, payload):
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    payload = (
        PNG_SIGNATURE
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )
    directory = os.path.dirname(path)
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(payload)
    return path


# --------------------------------------------------------------------------- op


@register(
    "calib",
    "run",
    kind="write",
    args=["label", "path", "image", "points", "lengthPx", "realLength", "unit", "storePath"],
    help="Compute unitPerPx from two pixel points plus a real length (or reuse a stored label) and persist it.",
)
def calib_run(args):
    label = _text(args, "label", required=True)
    image_path = _text(args, "path") or _text(args, "image")
    unit = _text(args, "unit") or "mm"
    store_target = _text(args, "storePath") or store_path("calib", label)
    real_length = _number(args, "realLength", positive=True)
    measured_px = _number(args, "lengthPx", positive=True)
    points = _points(args)
    image = _image_info(image_path)

    has_measurement = points is not None or measured_px is not None

    if real_length is None and not has_measurement:
        stored = read_json(store_target)
        if isinstance(stored, dict) and stored.get("unitPerPx"):
            reused = dict(stored)
            reused.update(
                {
                    "ok": True,
                    "label": label,
                    "unit": stored.get("unit", unit),
                    "unitPerPxUnit": "%s/px" % stored.get("unit", unit),
                    "source": {"kind": "store", "path": os.path.abspath(store_target)},
                    "image": image,
                    "stored": {"path": os.path.abspath(store_target), "written": False, "reused": True},
                    "notes": ["no measurement was passed, so the stored record was returned unchanged"],
                    "approximations": list(APPROXIMATIONS),
                    "nonGoals": list(NON_GOALS),
                }
            )
            return reused
        return {
            "ok": True,
            "label": label,
            "unit": None,
            "unitPerPx": None,
            "unitPerPxUnit": None,
            "realLength": None,
            "lengthPx": None,
            "reason": "no known real length: pass realLength with points or lengthPx, or a label that is already calibrated",
            "source": {"kind": "none"},
            "image": image,
            "storePath": os.path.abspath(store_target),
            "stored": None,
            "neverInventsLengths": True,
            "approximations": list(APPROXIMATIONS),
            "nonGoals": list(NON_GOALS),
        }

    if real_length is None:
        raise OpsError(
            "BAD_ARGS",
            "realLength is required to turn pixels into a length",
            hint="pass realLength (the real-world length between the two points) as well",
        )

    if points is not None:
        dx = points["b"][0] - points["a"][0]
        dy = points["b"][1] - points["a"][1]
        length_px = math.hypot(dx, dy)
        if length_px <= 0.0:
            raise OpsError(
                "BAD_ARGS",
                "the two points are the same pixel, so no pixel length exists",
                hint="pass two distinct points",
                points=points,
            )
        inside = _inside(image, points)
        if inside is False:
            raise OpsError(
                "BAD_ARGS",
                "a calibration point lies outside the %dx%d image" % tuple(image["size"]),
                hint="points are [x, y] in pixels with 0 <= x < width, 0 <= y < height",
                points=points,
                imageSize=image["size"],
            )
        source_kind = "points"
    elif measured_px is not None:
        length_px = measured_px
        inside = None
        source_kind = "lengthPx"
    else:
        raise OpsError(
            "BAD_ARGS",
            "realLength alone cannot give unitPerPx",
            hint="also pass points (two pixel points) or lengthPx",
        )

    unit_per_px = real_length / length_px
    record = {
        "kind": "calib_run",
        "label": label,
        "unit": unit,
        "unitPerPx": unit_per_px,
        "realLength": real_length,
        "lengthPx": length_px,
        "points": points,
        "image": {key: value for key, value in image.items() if key != "note"},
        "source": {"kind": source_kind, "label": label},
        "computedAt": stamp(),
    }
    try:
        write_json(store_target, record)
    except OSError as exc:
        raise OpsError(
            "NO_STORE",
            "cannot write the calibration to %s: %s" % (store_target, exc),
            hint="pass storePath=... pointing at a writable file, or set AMX_STATE",
        ) from exc

    return {
        "ok": True,
        "label": label,
        "unit": unit,
        "unitPerPx": unit_per_px,
        "unitPerPxUnit": "%s/px" % unit,
        "realLength": real_length,
        "lengthPx": length_px,
        "data": {
            "points": points,
            "lengthPx": length_px,
            "realLength": real_length,
            "unit": unit,
            "image": image,
            "pointsInsideImage": inside,
        },
        "source": {"kind": source_kind, "label": label},
        "scale": {"unitPerPx": unit_per_px, "unit": unit, "source": record["source"]},
        "image": image,
        "stored": {
            "path": os.path.abspath(store_target),
            "written": True,
            "bytes": len(json.dumps(record, ensure_ascii=False).encode("utf-8")),
        },
        "computedAt": record["computedAt"],
        "notes": [
            "unitPerPx = realLength / lengthPx; both sides of that division are reported above",
            "the record is stored so img_measure accepts this label as its calibration",
        ],
        "approximations": list(APPROXIMATIONS),
        "nonGoals": list(NON_GOALS),
    }


@register(
    "calib",
    "selftest",
    kind="read",
    args=[],
    help="Prove the point pair / stored label / refusal / PNG-header cases on generated fixtures.",
)
def calib_selftest(_args):
    import shutil

    cases = []

    def case(name, ok, detail):
        cases.append({"name": name, "ok": bool(ok), "detail": str(detail)})

    root, problems = _scratch_dir()
    work = os.path.join(root, "bc-calib-%d" % os.getpid())
    os.makedirs(work, exist_ok=True)
    try:
        # 1. a horizontal 50 px pair with a 100 mm real length is exactly 2 mm/px
        image_path = _write_solid_png(os.path.join(work, "ref.png"), 40, 20)
        store = os.path.join(work, "calib.json")
        flat = calib_run(
            {
                "label": "p6-6-flat",
                "path": image_path,
                "points": {"a": [0, 0], "b": [30, 0]},
                "realLength": 60,
                "unit": "mm",
                "storePath": store,
            }
        )
        case(
            "points-30px-60mm-is-2-per-px",
            flat["unitPerPx"] is not None and abs(flat["unitPerPx"] - 2.0) < 1e-12,
            "unitPerPx=%r lengthPx=%r" % (flat["unitPerPx"], flat["lengthPx"]),
        )

        # 2. a 15-8-17 triple: 30 px across and 16 px down is exactly 34 px, so 17 mm is 0.5 mm/px
        diagonal = calib_run(
            {
                "label": "p6-6-diagonal",
                "path": image_path,
                "points": [[0, 0], [30, 16]],
                "realLength": 17,
                "storePath": os.path.join(work, "diagonal.json"),
            }
        )
        case(
            "diagonal-15-8-17-is-0.5-per-px",
            abs((diagonal["lengthPx"] or 0.0) - 34.0) < 1e-12 and abs(diagonal["unitPerPx"] - 0.5) < 1e-12,
            "lengthPx=%r unitPerPx=%r" % (diagonal["lengthPx"], diagonal["unitPerPx"]),
        )

        # 3. the stored label comes back unchanged
        reused = calib_run({"label": "p6-6-flat", "path": image_path, "storePath": store})
        case(
            "stored-label-roundtrip",
            reused["source"]["kind"] == "store"
            and abs((reused["unitPerPx"] or 0.0) - 2.0) < 1e-12
            and reused["stored"]["reused"] is True,
            "source=%r unitPerPx=%r" % (reused["source"], reused["unitPerPx"]),
        )

        # 4. no length at all is unit: null, never a fabricated millimetre
        blank = calib_run({"label": "p6-6-blank", "path": image_path, "storePath": os.path.join(work, "blank.json")})
        case(
            "no-real-length-is-unit-null",
            blank["unit"] is None and blank["unitPerPx"] is None and blank["stored"] is None,
            "unit=%r unitPerPx=%r stored=%r" % (blank["unit"], blank["unitPerPx"], blank["stored"]),
        )

        # 5. points without a real length is an incomplete request, not a guess
        try:
            calib_run({"label": "p6-6-gap", "path": image_path, "points": [[0, 0], [10, 0]]})
            refused = (False, "no error raised")
        except OpsError as exc:
            refused = (exc.code == "BAD_ARGS", exc.code)
        case("points-without-realLength-refused", refused[0], refused[1])

        # 6. two identical points have no pixel length
        try:
            calib_run({"label": "p6-6-zero", "path": image_path, "points": [[5, 5], [5, 5]], "realLength": 10})
            zero = (False, "no error raised")
        except OpsError as exc:
            zero = (exc.code == "BAD_ARGS", exc.code)
        case("identical-points-refused", zero[0], zero[1])

        # 7. a negative real length is not a length
        try:
            calib_run({"label": "p6-6-neg", "path": image_path, "lengthPx": 10, "realLength": -5})
            negative = (False, "no error raised")
        except OpsError as exc:
            negative = (exc.code == "BAD_ARGS", exc.code)
        case("negative-realLength-refused", negative[0], negative[1])

        # 8. a point outside the 40x20 image is refused
        try:
            calib_run({"label": "p6-6-out", "path": image_path, "points": [[0, 0], [100, 0]], "realLength": 10})
            outside = (False, "no error raised")
        except OpsError as exc:
            outside = (exc.code == "BAD_ARGS", exc.code)
        case("point-outside-image-refused", outside[0], outside[1])

        # 9. the PNG header alone gives the dimensions (no Pillow, no numpy)
        info = _image_info(image_path)
        case(
            "png-header-dimensions",
            info["size"] == [40, 20] and info["sizeSource"] == "png-header",
            "size=%r via %r" % (info["size"], info["sizeSource"]),
        )

        # 10. a missing image is MISSING, not a silent zero-size image
        try:
            calib_run(
                {
                    "label": "p6-6-missing",
                    "path": os.path.join(work, "no-such-image.png"),
                    "points": [[0, 0], [10, 0]],
                    "realLength": 10,
                }
            )
            missing = (False, "no error raised")
        except OpsError as exc:
            missing = (exc.code == "MISSING", exc.code)
        case("missing-image-refused", missing[0], missing[1])

        # 11. the declared unit is carried through, never assumed
        centred = calib_run(
            {
                "label": "p6-6-cm",
                "path": image_path,
                "lengthPx": 8,
                "realLength": 4,
                "unit": "cm",
                "storePath": os.path.join(work, "cm.json"),
            }
        )
        case(
            "declared-unit-is-carried",
            centred["unit"] == "cm" and centred["unitPerPxUnit"] == "cm/px" and abs(centred["unitPerPx"] - 0.5) < 1e-12,
            "unit=%r unitPerPxUnit=%r" % (centred["unit"], centred["unitPerPxUnit"]),
        )

        # 12. the default store path lives under the state dir and is a .json file
        default_path = store_path("calib", "p6-6-default")
        case(
            "default-store-path-is-json",
            default_path.endswith(".json") and "calib" in default_path.replace("\\", "/"),
            default_path,
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)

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


@register("calib", "help", kind="read", args=[], help="How calib_* is meant to be used, and what it refuses to do.")
def calib_help(_args):
    lines = [
        "calib_* — one global mm-per-pixel factor from two points and a known length (no bpy, no numpy)",
        "",
        "  calib_run       label=... plus points={a: [x, y], b: [x, y]} and realLength=...",
        "                  alternative: label=... plus lengthPx=... and realLength=...",
        "                  alternative: label=... only, which returns the stored record if there is one",
        "                  optional: path=/image=... (the reference image), unit=... (default mm),",
        "                  storePath=... (defaults to the state dir under calib/)",
        "  calib_selftest  prove the point pair / stored label / refusal / PNG-header cases locally",
        "  calib_help      this text",
        "",
        "unitPerPx = realLength / lengthPx. Both sides of that division are returned, so the",
        "number can be checked instead of trusted. The record is written to",
        "store_path('calib', label) or to storePath, and img_measure accepts the label as its",
        "`calib` argument.",
        "",
        "Without a real length the answer is unit: null and nothing is stored. A real length",
        "cannot be invented from an image, so it is not.",
        "",
        "Approximations:",
    ]
    lines.extend("  - " + item for item in APPROXIMATIONS)
    lines.append("")
    lines.append("Non-goals:")
    lines.extend("  - " + item for item in NON_GOALS)
    lines.append("")
    lines.append("Refused with BAD_ARGS: points without realLength, realLength without points or lengthPx,")
    lines.append("two identical points, a non-positive realLength, and a point outside the image.")
    lines.append("Refused with MISSING: an image path that does not exist.")
    lines.append("Refused with NO_STORE: a storePath or state dir that cannot be written.")
    lines.append("")
    return {
        "text": "\n".join(lines),
        "operations": ["run", "selftest", "help"],
        "approximations": list(APPROXIMATIONS),
        "nonGoals": list(NON_GOALS),
        "formula": "unitPerPx = realLength / lengthPx",
    }
