"""Reference-image measurement (`img_*`) -- bpy-free, offline, pixels first.

Pillow and numpy are imported inside the helpers, never at module import time:
the contract layer must stay importable on a python that has neither (the node
contract test loads every family with the ambient python).

Measurement rule: without a calibration reference every length is reported in
image pixels (``unit: "px"``, ``scale: null``). Only ``img_measure(calib=...)``
converts to a real unit, and then the reply always carries ``scale.source``.
"""

import math
import os
import tempfile
import time

from . import registry
from ._util import read_json, stamp, state_dir, store_path, write_json
from .errors import OpsError

MAX_GRID_POINTS = 400
DEFAULT_ANALYSIS_MAX = 512
SCAN_FEATURES = ("contours", "holes", "symmetry", "edges", "angles", "points")


# --------------------------------------------------------------------------- #
# lazy dependencies
# --------------------------------------------------------------------------- #
def _imaging():
    """Import numpy/Pillow on demand. Missing libraries are an op error, not a
    package-import error."""
    try:
        import numpy as np
    except Exception as exc:  # noqa: BLE001 - reported as NO_IMAGING
        raise OpsError(
            "NO_IMAGING",
            "numpy is not importable: %s" % exc,
            hint="pip install numpy pillow; img_* is offline but needs both",
        )
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception as exc:  # noqa: BLE001
        raise OpsError(
            "NO_IMAGING",
            "Pillow is not importable: %s" % exc,
            hint="pip install pillow; img_* is offline but needs it to decode images",
        )
    return np, Image, ImageDraw, ImageFont


def _pillow_version():
    try:
        import PIL

        return getattr(PIL, "__version__", "unknown")
    except Exception:  # noqa: BLE001 - only for the selftest report
        return "unknown"


def _resample(Image, name):
    resampling = getattr(Image, "Resampling", None)
    if resampling is not None:
        return getattr(resampling, name)
    return getattr(Image, name)


# --------------------------------------------------------------------------- #
# args / paths
# --------------------------------------------------------------------------- #
def _need_path(args, key="path"):
    raw = args.get(key)
    if not isinstance(raw, str) or not raw.strip():
        raise OpsError("BAD_ARGS", "%s must be a non-empty image path" % key, hint="pass an absolute PNG/JPEG path")
    path = raw.strip()
    if not os.path.exists(path):
        raise OpsError("MISSING", "no such file: %s" % path, path=path)
    if os.path.isdir(path):
        raise OpsError("IMAGE_UNREADABLE", "path is a directory: %s" % path, path=path)
    return path


def _out_path(args, source=None):
    raw = args.get("out")
    if not isinstance(raw, str) or not raw.strip():
        raise OpsError("BAD_ARGS", "out is required", hint="pass a writable output path, e.g. C:/proj/out.png")
    out = os.path.abspath(raw.strip())
    if source and os.path.abspath(source) == out:
        raise OpsError("BAD_ARGS", "out must differ from the input path", out=out)
    directory = os.path.dirname(out)
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as exc:
        raise OpsError("BAD_ARGS", "cannot create the output directory: %s" % exc, out=out)
    return out


def _number(args, key, default=None, required=False, positive=False):
    raw = args.get(key)
    if raw is None:
        if required:
            raise OpsError("BAD_ARGS", "%s is required" % key)
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise OpsError("BAD_ARGS", "%s must be a number" % key)
    value = float(raw)
    if positive and value <= 0:
        raise OpsError("BAD_ARGS", "%s must be > 0" % key)
    return value


def _int(args, key, default, low=None, high=None):
    raw = args.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise OpsError("BAD_ARGS", "%s must be an integer" % key)
    if low is not None and raw < low:
        raise OpsError("BAD_ARGS", "%s must be >= %d" % (key, low))
    if high is not None and raw > high:
        raise OpsError("BAD_ARGS", "%s must be <= %d" % (key, high))
    return raw


def _point(raw, label):
    if isinstance(raw, dict):
        x, y = raw.get("x"), raw.get("y")
    elif isinstance(raw, (list, tuple)) and len(raw) == 2:
        x, y = raw
    else:
        raise OpsError("BAD_ARGS", "%s must be [x, y] or {x, y}" % label)
    if isinstance(x, bool) or isinstance(y, bool) or not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
        raise OpsError("BAD_ARGS", "%s needs numeric x and y" % label)
    return float(x), float(y)


def _inside(points, width, height, label):
    for x, y in points:
        if x < 0 or y < 0 or x > width - 1 or y > height - 1:
            raise OpsError(
                "OUT_OF_BOUNDS",
                "%s point (%.2f, %.2f) is outside the %dx%d image" % (label, x, y, width, height),
                size={"w": width, "h": height},
            )


def _color(raw, default):
    if raw is None:
        return default
    if isinstance(raw, str):
        text = raw.strip().lstrip("#")
        if len(text) == 6:
            try:
                return tuple(int(text[index:index + 2], 16) for index in (0, 2, 4))
            except ValueError:
                pass
        raise OpsError("BAD_ARGS", "color must be #rrggbb or [r, g, b]")
    if isinstance(raw, (list, tuple)) and len(raw) in (3, 4) and all(isinstance(item, int) and 0 <= item <= 255 for item in raw):
        return tuple(raw)
    raise OpsError("BAD_ARGS", "color must be #rrggbb or [r, g, b]")


# --------------------------------------------------------------------------- #
# image helpers
# --------------------------------------------------------------------------- #
def _open_image(path):
    """Decode the first frame into an in-memory copy (no leaked file handle)."""
    _, Image, _, _ = _imaging()
    try:
        with Image.open(path) as img:
            img.load()
            info = {
                "format": (img.format or os.path.splitext(path)[1].lstrip(".").upper() or "unknown"),
                "mode": img.mode,
                "frames": int(getattr(img, "n_frames", 1) or 1),
            }
            work = img.copy()
    except OpsError:
        raise
    except Exception as exc:  # noqa: BLE001 - a bad file must not look like a crash
        raise OpsError(
            "IMAGE_UNREADABLE",
            "cannot decode %s: %s" % (path, exc),
            hint="PNG/JPEG/WebP/BMP first frame only",
            path=path,
        )
    return work, info


def _open_rgba(path):
    np, _, _, _ = _imaging()
    img, info = _open_image(path)
    try:
        arr = np.asarray(img.convert("RGBA"), dtype=np.uint8)
    finally:
        img.close()
    return arr, info


def _save_image(img, out):
    ext = os.path.splitext(out)[1].lower()
    fmt = {".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP", ".bmp": "BMP"}.get(ext, "PNG")
    if fmt == "JPEG" and img.mode == "RGBA":
        img = img.convert("RGB")
    tmp = out + ".tmp"
    try:
        img.save(tmp, format=fmt)
        os.replace(tmp, out)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise OpsError("BAD_ARGS", "cannot write %s: %s" % (out, exc), hint="choose a writable directory", out=out)
    return out


def _downscale(arr, max_side):
    np, Image, _, _ = _imaging()
    height, width = arr.shape[:2]
    factor = int(math.ceil(max(height, width) / float(max_side))) if max(height, width) > max_side else 1
    if factor <= 1:
        return arr, 1
    small = Image.fromarray(arr).resize(
        (max(1, width // factor), max(1, height // factor)), _resample(Image, "BILINEAR")
    )
    return np.asarray(small, dtype=np.uint8), factor


def _background(small):
    np, _, _, _ = _imaging()
    border = np.concatenate(
        [small[0, :, :3], small[-1, :, :3], small[:, 0, :3], small[:, -1, :3]],
        axis=0,
    )
    colors, counts = np.unique(border.reshape(-1, 3), axis=0, return_counts=True)
    return [int(value) for value in colors[int(np.argmax(counts))]]


def _subject_mask(small, background, threshold):
    np, _, _, _ = _imaging()
    alpha = small[:, :, 3]
    if int(alpha.min()) < 250 and int(alpha[0, 0]) < 25:
        return alpha > 8
    diff = np.abs(small[:, :, :3].astype(np.int16) - np.array(background, dtype=np.int16)).max(axis=2)
    return diff > threshold


def _hex(rgb):
    return "#%02x%02x%02x" % (int(rgb[0]), int(rgb[1]), int(rgb[2]))


def _bbox(mask):
    np, _, _, _ = _imaging()
    ys, xs = np.nonzero(mask)
    if not len(xs):
        return None
    return {
        "x": int(xs.min()),
        "y": int(ys.min()),
        "w": int(xs.max() - xs.min() + 1),
        "h": int(ys.max() - ys.min() + 1),
    }


def _scale_bbox(box, factor):
    if not box:
        return None
    return {
        "x": int(round(box["x"] * factor)),
        "y": int(round(box["y"] * factor)),
        "w": int(round(box["w"] * factor)),
        "h": int(round(box["h"] * factor)),
    }


def _iou(a, b):
    np, _, _, _ = _imaging()
    inter = int(np.logical_and(a, b).sum())
    union = int(np.logical_or(a, b).sum())
    return 1.0 if union == 0 else inter / float(union)


def _components(mask):
    """4-connected components of a boolean mask (downscaled to <=512 first)."""
    np, _, _, _ = _imaging()
    height, width = mask.shape
    seen = np.zeros_like(mask, dtype=bool)
    comps = []
    ys, xs = np.nonzero(mask)
    for start_y, start_x in zip(ys.tolist(), xs.tolist()):
        if seen[start_y, start_x]:
            continue
        stack = [(start_y, start_x)]
        seen[start_y, start_x] = True
        area = 0
        min_x = max_x = start_x
        min_y = max_y = start_y
        while stack:
            y, x = stack.pop()
            area += 1
            if x < min_x:
                min_x = x
            elif x > max_x:
                max_x = x
            if y < min_y:
                min_y = y
            elif y > max_y:
                max_y = y
            if y > 0 and mask[y - 1, x] and not seen[y - 1, x]:
                seen[y - 1, x] = True
                stack.append((y - 1, x))
            if y + 1 < height and mask[y + 1, x] and not seen[y + 1, x]:
                seen[y + 1, x] = True
                stack.append((y + 1, x))
            if x > 0 and mask[y, x - 1] and not seen[y, x - 1]:
                seen[y, x - 1] = True
                stack.append((y, x - 1))
            if x + 1 < width and mask[y, x + 1] and not seen[y, x + 1]:
                seen[y, x + 1] = True
                stack.append((y, x + 1))
        comps.append(
            {
                "area": area,
                "bbox": {"x": min_x, "y": min_y, "w": max_x - min_x + 1, "h": max_y - min_y + 1},
            }
        )
    comps.sort(key=lambda item: -item["area"])
    return comps


def _holes(mask):
    """Background components fully enclosed by the subject."""
    np, _, _, _ = _imaging()
    bg = ~mask
    height, width = mask.shape
    reachable = np.zeros_like(bg, dtype=bool)
    stack = []

    def push(y, x):
        if bg[y, x] and not reachable[y, x]:
            reachable[y, x] = True
            stack.append((y, x))

    for x in range(width):
        push(0, x)
        push(height - 1, x)
    for y in range(height):
        push(y, 0)
        push(y, width - 1)
    while stack:
        y, x = stack.pop()
        if y > 0:
            push(y - 1, x)
        if y + 1 < height:
            push(y + 1, x)
        if x > 0:
            push(y, x - 1)
        if x + 1 < width:
            push(y, x + 1)
    holes = np.logical_and(bg, ~reachable)
    return _components(holes) if bool(holes.any()) else []


def _gradient(small):
    np, _, _, _ = _imaging()
    gray = small[:, :, :3].astype(np.float32).mean(axis=2)
    gx = np.zeros_like(gray)
    gy = np.zeros_like(gray)
    gx[:, 1:-1] = gray[:, 2:] - gray[:, :-2]
    gy[1:-1, :] = gray[2:, :] - gray[:-2, :]
    return gx, gy, np.hypot(gx, gy)


def _edge_threshold(mag):
    return max(8.0, float(mag.mean()) * 2.0)


def _dominant_angles(gx, gy, mag, threshold, limit=3):
    np, _, _, _ = _imaging()
    selected = mag > threshold
    if not bool(selected.any()):
        return []
    orientation = (np.degrees(np.arctan2(gy, gx)) + 180.0) % 180.0
    bins = np.minimum((orientation[selected] / 10.0).astype(np.int32), 17)
    hist = np.bincount(bins, weights=mag[selected], minlength=18)
    total = float(hist.sum())
    if total <= 0:
        return []
    order = np.argsort(hist)[::-1][:limit]
    return [
        {"deg": int(index * 10 + 5), "range": [int(index * 10), int(index * 10 + 10)], "weight": round(float(hist[index] / total), 4)}
        for index in order
        if hist[index] > 0
    ]


def _feature_points(mag, threshold, factor, limit=8, block=8):
    np, _, _, _ = _imaging()
    height, width = mag.shape
    candidates = []
    for top in range(0, height, block):
        for left in range(0, width, block):
            window = mag[top:top + block, left:left + block]
            flat = int(np.argmax(window))
            value = float(window.flat[flat])
            if value < threshold:
                continue
            offset_y, offset_x = divmod(flat, window.shape[1])
            candidates.append((value, left + offset_x, top + offset_y))
    candidates.sort(key=lambda item: -item[0])
    return [
        {"x": int(round(x * factor)), "y": int(round(y * factor)), "gradient": round(value, 2)}
        for value, x, y in candidates[:limit]
    ]


def _scan_features(args):
    raw = args.get("features")
    if raw is None:
        return set(SCAN_FEATURES)
    if not isinstance(raw, (list, tuple)) or not raw:
        raise OpsError("BAD_ARGS", "features must be a non-empty list", hint="supported: %s" % ", ".join(SCAN_FEATURES))
    values = [str(item).strip().lower() for item in raw]
    unknown = [value for value in values if value not in SCAN_FEATURES]
    if unknown:
        raise OpsError(
            "NOT_IMPLEMENTED",
            "scan feature(s) not implemented: %s" % ", ".join(sorted(unknown)),
            hint="supported: %s" % ", ".join(SCAN_FEATURES),
            supported=list(SCAN_FEATURES),
        )
    return set(values)


# --------------------------------------------------------------------------- #
# calibration records
# --------------------------------------------------------------------------- #
def _store(name):
    try:
        return store_path("img", name)
    except OSError as exc:
        raise OpsError(
            "NO_STORE",
            "the state directory is not writable: %s" % exc,
            hint="set AMX_STATE to a writable directory",
            error=str(exc),
        )


def _calib_scale(args):
    """None -> pixels; dict -> {unitPerPx, unit, source}. Never guesses a scale."""
    raw = args.get("calib")
    if raw is None:
        return None
    if isinstance(raw, dict):
        per = raw.get("unitPerPx", raw.get("mmPerPx"))
        if isinstance(per, bool) or not isinstance(per, (int, float)) or float(per) <= 0:
            raise OpsError("BAD_ARGS", "calib.unitPerPx must be > 0")
        unit = str(raw.get("unit") or "mm").strip() or "mm"
        return {"unitPerPx": float(per), "unit": unit, "source": raw.get("source") or "inline calib object"}
    if isinstance(raw, str) and raw.strip():
        label = raw.strip()
        path = _store("calib-" + label)
        try:
            record = read_json(path, None)
        except OSError as exc:
            raise OpsError("NO_STORE", "cannot read the calibration store: %s" % exc, hint="set AMX_STATE to a writable directory")
        except ValueError as exc:
            raise OpsError("BAD_RECORD", "calibration record is not valid JSON: %s" % exc, path=path)
        if not isinstance(record, dict):
            raise OpsError(
                "NOT_FOUND",
                "no calibration record %r" % label,
                hint="run img_calib(label=%s, lengthPx=..., realLength=...) first" % label,
                label=label,
            )
        per = record.get("unitPerPx")
        if isinstance(per, bool) or not isinstance(per, (int, float)) or float(per) <= 0:
            raise OpsError("BAD_RECORD", "calibration record has no usable unitPerPx", path=path)
        return {
            "unitPerPx": float(per),
            "unit": str(record.get("unit") or "mm"),
            "source": {
                "kind": "img_calib",
                "label": record.get("label") or label,
                "calibPath": path,
                "lengthPx": record.get("lengthPx"),
                "realLength": record.get("realLength"),
                "savedAt": record.get("savedAt"),
            },
        }
    raise OpsError("BAD_ARGS", "calib must be a label string or {unitPerPx, unit, source}")


def _scale_block(calib):
    if not calib:
        return None
    return {"unitPerPx": calib["unitPerPx"], "unit": calib["unit"], "source": calib["source"]}


def _convert_px(px, calib):
    per = calib["unitPerPx"]
    return {
        "dx": round(px["dx"] * per, 3),
        "dy": round(px["dy"] * per, 3),
        "dist": round(px["dist"] * per, 3),
        "unit": calib["unit"],
    }


# --------------------------------------------------------------------------- #
# scratch directory (same probing strategy as the delivery gate)
# --------------------------------------------------------------------------- #
def _scratch_dir():
    candidates = []
    try:
        candidates.append(os.path.join(state_dir(), "tmp"))
    except OSError:
        pass
    candidates.append(os.path.join(tempfile.gettempdir(), "bc-img"))
    candidates.append(os.path.dirname(os.path.abspath(__file__)))
    problems = []
    probe_name = ".bc-img-probe-%d" % os.getpid()
    for base in candidates:
        try:
            os.makedirs(base, exist_ok=True)
            probe = os.path.join(base, probe_name)
            with open(probe, "wb") as handle:
                handle.write(b"img")
            os.unlink(probe)
            return base, problems
        except OSError as exc:
            problems.append({"path": base, "error": str(exc)})
    raise OpsError(
        "NO_SCRATCH",
        "no writable scratch directory for the img selftest",
        hint="set AMX_STATE to a writable directory",
        tried=problems,
    )


# --------------------------------------------------------------------------- #
# ops: digest
# --------------------------------------------------------------------------- #
@registry.register(
    "img",
    "digest",
    kind="read",
    args=["path", "colors", "analysisMax", "threshold"],
    help="Image facts: size/mode/bytes, dominant palette and the subject silhouette share.",
)
def img_digest(args):
    np, Image, _, _ = _imaging()
    path = _need_path(args)
    arr, info = _open_rgba(path)
    height, width = arr.shape[:2]
    colors = _int(args, "colors", 8, 1, 64)
    threshold = _int(args, "threshold", 24, 0, 255)
    analysis_max = _int(args, "analysisMax", DEFAULT_ANALYSIS_MAX, 64, 4096)
    small, factor = _downscale(arr, analysis_max)
    background = _background(small)
    mask = _subject_mask(small, background, threshold)
    box_small = _bbox(mask)
    coverage = float(mask.mean()) if mask.size else 0.0
    box = _scale_bbox(box_small, factor)
    silhouette = {
        "coverage": round(coverage, 4),
        "bbox": box,
        "fill": round(float(mask.sum()) / float(box_small["w"] * box_small["h"]), 4) if box_small else None,
        "center": {"x": round(box["x"] + box["w"] / 2.0, 2), "y": round(box["y"] + box["h"] / 2.0, 2)} if box else None,
        "approx": factor > 1,
    }
    if not box_small:
        silhouette["note"] = "no subject separated from the border colour"

    thumbnail = Image.fromarray(arr).convert("RGB").resize((64, 64), _resample(Image, "NEAREST"))
    entries = thumbnail.getcolors(maxcolors=1 << 16) or []
    total = float(sum(count for count, _ in entries)) or 1.0
    palette = [
        {"hex": _hex(rgb), "rgb": [int(value) for value in rgb], "share": round(count / total, 4)}
        for count, rgb in sorted(entries, key=lambda item: (-item[0], item[1]))[:colors]
    ]
    mean = small[:, :, :3].reshape(-1, 3).mean(axis=0)

    return {
        "path": path,
        "format": info["format"],
        "mode": info["mode"],
        "size": {"w": width, "h": height},
        "fileBytes": os.path.getsize(path),
        "hasAlpha": bool(arr[:, :, 3].min() < 255),
        "frames": info["frames"],
        "aspect": round(width / float(height), 4),
        "palette": palette,
        "meanColor": {"hex": _hex(mean), "rgb": [int(round(value)) for value in mean]},
        "background": {"hex": _hex(background), "rgb": background},
        "silhouette": silhouette,
        "unit": "px",
        "scale": None,
        "analysis": {"maxSide": analysis_max, "scaleFactor": factor},
        "paletteNote": "palette share is sampled on a 64x64 nearest-neighbour thumbnail (approximate)",
    }


# --------------------------------------------------------------------------- #
# ops: scan
# --------------------------------------------------------------------------- #
@registry.register(
    "img",
    "scan",
    kind="read",
    args=["path", "threshold", "features", "analysisMax", "maxContours"],
    help="Outline structure: components, holes, mirror symmetry, edge density, dominant angles, feature points.",
)
def img_scan(args):
    np, _, _, _ = _imaging()
    path = _need_path(args)
    arr, info = _open_rgba(path)
    height, width = arr.shape[:2]
    threshold = _int(args, "threshold", 24, 0, 255)
    analysis_max = _int(args, "analysisMax", DEFAULT_ANALYSIS_MAX, 64, 4096)
    max_contours = _int(args, "maxContours", 12, 1, 200)
    requested = _scan_features(args)

    small, factor = _downscale(arr, analysis_max)
    background = _background(small)
    mask = _subject_mask(small, background, threshold)
    box_small = _bbox(mask)
    box = _scale_bbox(box_small, factor)
    result = {
        "path": path,
        "size": {"w": width, "h": height},
        "format": info["format"],
        "threshold": threshold,
        "background": {"hex": _hex(background), "rgb": background},
        "subject": {
            "coverage": round(float(mask.mean()) if mask.size else 0.0, 4),
            "bbox": box,
            "fill": round(float(mask.sum()) / float(box_small["w"] * box_small["h"]), 4) if box_small else None,
        },
        "features": sorted(requested),
        "analysis": {"maxSide": analysis_max, "scaleFactor": factor, "approx": factor > 1},
        "unit": "px",
        "scale": None,
        "areaNote": "areas are estimated in original pixels as analysisArea * scaleFactor^2",
    }
    if not box_small:
        result["subject"]["note"] = "no subject separated from the border colour"

    components = _components(mask) if ({"contours", "holes"} & requested) else []
    if "contours" in requested:
        result["componentCount"] = len(components)
        result["contours"] = [
            {"areaPx": int(round(comp["area"] * factor * factor)), "bbox": _scale_bbox(comp["bbox"], factor)}
            for comp in components[:max_contours]
        ]
        result["largest"] = result["contours"][0] if result["contours"] else None
    if "holes" in requested:
        holes = _holes(mask) if bool(mask.any()) else []
        result["holes"] = {
            "count": len(holes),
            "areaPx": int(round(sum(comp["area"] for comp in holes) * factor * factor)),
            "bboxes": [_scale_bbox(comp["bbox"], factor) for comp in holes[:max_contours]],
        }
    if "symmetry" in requested:
        vertical = round(_iou(mask, np.fliplr(mask)), 4)
        horizontal = round(_iou(mask, np.flipud(mask)), 4)
        result["symmetry"] = {
            "verticalIoU": vertical,
            "horizontalIoU": horizontal,
            "best": "vertical" if vertical >= horizontal else "horizontal",
            "score": max(vertical, horizontal),
        }
    if {"edges", "angles", "points"} & requested:
        gx, gy, mag = _gradient(small)
        edge_threshold = _edge_threshold(mag)
        if "edges" in requested:
            result["edges"] = {
                "density": round(float((mag > edge_threshold).mean()), 4),
                "threshold": round(edge_threshold, 2),
            }
        if "angles" in requested:
            result["dominantAngles"] = _dominant_angles(gx, gy, mag, edge_threshold)
        if "points" in requested:
            result["featurePoints"] = _feature_points(mag, edge_threshold, factor)
    return result


# --------------------------------------------------------------------------- #
# ops: probe
# --------------------------------------------------------------------------- #
@registry.register(
    "img",
    "probe",
    kind="read",
    args=["path", "points", "x", "y", "grid", "mode"],
    help="Sample pixel colours at points, at one point, or on a regular grid (nearest neighbour only).",
)
def img_probe(args):
    np, _, _, _ = _imaging()
    path = _need_path(args)
    mode = str(args.get("mode") or "nearest").strip().lower()
    if mode != "nearest":
        raise OpsError(
            "NOT_IMPLEMENTED",
            "probe mode %r is not implemented" % mode,
            hint="only mode=nearest is implemented; interpolation would invent colours",
            supported=["nearest"],
        )
    arr, info = _open_rgba(path)
    height, width = arr.shape[:2]

    pairs = []
    grid_info = None
    raw_points = args.get("points")
    if raw_points is not None:
        if not isinstance(raw_points, (list, tuple)) or not raw_points:
            raise OpsError("BAD_ARGS", "points must be a non-empty list of [x, y] or {x, y}")
        pairs = [_point(item, "points[%d]" % index) for index, item in enumerate(raw_points)]
    elif args.get("x") is not None or args.get("y") is not None:
        pairs = [_point({"x": args.get("x"), "y": args.get("y")}, "x/y")]
    elif args.get("grid") is not None:
        step = _int(args, "grid", 0, 1, 100000)
        xs = list(range(0, width, step))
        ys = list(range(0, height, step))
        if len(xs) * len(ys) > MAX_GRID_POINTS:
            raise OpsError(
                "BAD_ARGS",
                "grid would sample %d points (max %d)" % (len(xs) * len(ys), MAX_GRID_POINTS),
                hint="use a larger grid step or pass explicit points",
                maxPoints=MAX_GRID_POINTS,
            )
        pairs = [(float(x), float(y)) for y in ys for x in xs]
        grid_info = {"step": step, "xs": len(xs), "ys": len(ys)}
    else:
        raise OpsError("BAD_ARGS", "pass points, x+y, or grid", hint="e.g. {\"x\": 10, \"y\": 20} or {\"grid\": 8}")

    _inside(pairs, width, height, "probe")
    samples = []
    for x, y in pairs:
        rgba = arr[int(y), int(x)]
        samples.append(
            {
                "x": int(x),
                "y": int(y),
                "rgba": [int(value) for value in rgba],
                "hex": _hex(rgba),
            }
        )
    result = {
        "path": path,
        "size": {"w": width, "h": height},
        "mode": "nearest",
        "samples": samples,
        "count": len(samples),
    }
    if grid_info:
        result["grid"] = grid_info
    return result


# --------------------------------------------------------------------------- #
# ops: measure
# --------------------------------------------------------------------------- #
@registry.register(
    "img",
    "measure",
    kind="read",
    args=["path", "pairs", "threshold", "calib", "analysisMax"],
    help="Feature sizes in pixels (point pairs or subject bbox); real units only with an explicit calib.",
)
def img_measure(args):
    np, _, _, _ = _imaging()
    path = _need_path(args)
    arr, info = _open_rgba(path)
    height, width = arr.shape[:2]
    threshold = _int(args, "threshold", 24, 0, 255)
    analysis_max = _int(args, "analysisMax", DEFAULT_ANALYSIS_MAX, 64, 4096)
    calib = _calib_scale(args)
    result = {"path": path, "size": {"w": width, "h": height}}

    raw_pairs = args.get("pairs")
    if raw_pairs is not None:
        if not isinstance(raw_pairs, (list, tuple)) or not raw_pairs:
            raise OpsError("BAD_ARGS", "pairs must be a non-empty list of {a, b}")
        items = []
        for index, item in enumerate(raw_pairs):
            if isinstance(item, dict):
                start = item.get("a")
                end = item.get("b")
                ident = item.get("id")
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                start, end = item
                ident = None
            else:
                raise OpsError("BAD_ARGS", "pairs[%d] must be {a, b} or [[x, y], [x, y]]" % index)
            ax, ay = _point(start, "pairs[%d].a" % index)
            bx, by = _point(end, "pairs[%d].b" % index)
            _inside([(ax, ay), (bx, by)], width, height, "pairs[%d]" % index)
            px = {
                "dx": round(bx - ax, 3),
                "dy": round(by - ay, 3),
                "dist": round(math.hypot(bx - ax, by - ay), 3),
                "angleDeg": round(math.degrees(math.atan2(by - ay, bx - ax)), 3),
            }
            entry = {"id": index if ident is None else ident, "px": px}
            if calib:
                entry["real"] = _convert_px(px, calib)
            items.append(entry)
        result["items"] = items
        result["subject"] = "measured from explicit point pairs"
    else:
        small, factor = _downscale(arr, analysis_max)
        background = _background(small)
        mask = _subject_mask(small, background, threshold)
        box_small = _bbox(mask)
        box = _scale_bbox(box_small, factor)
        if box_small is None:
            result["bbox"] = None
            result["subject"] = "no subject separated from the border colour"
        else:
            area = int(round(float(mask.sum()) * factor * factor))
            result["bbox"] = {
                "x": box["x"],
                "y": box["y"],
                "w": box["w"],
                "h": box["h"],
                "aspect": round(box["w"] / float(box["h"]), 4) if box["h"] else None,
                "areaPx": area,
                "fill": round(float(mask.sum()) / float(box_small["w"] * box_small["h"]), 4),
                "center": {"x": round(box["x"] + box["w"] / 2.0, 2), "y": round(box["y"] + box["h"] / 2.0, 2)},
            }
            if calib:
                result["bbox"]["real"] = {
                    "w": round(box["w"] * calib["unitPerPx"], 3),
                    "h": round(box["h"] * calib["unitPerPx"], 3),
                    "unit": calib["unit"],
                }
        result["subject"] = "subject bounding box" + ("" if box_small else " (empty)")
        result["analysis"] = {"scaleFactor": factor, "approx": factor > 1}

    if calib:
        result["unit"] = calib["unit"]
        result["scale"] = _scale_block(calib)
    else:
        result["unit"] = "px"
        result["scale"] = None
        result["note"] = "no calibration supplied: every length above is in image pixels"
    return result


# --------------------------------------------------------------------------- #
# ops: calib
# --------------------------------------------------------------------------- #
@registry.register(
    "img",
    "calib",
    kind="write",
    args=["label", "lengthPx", "realLength", "unit", "path"],
    help="Record a known reference length so img_measure can convert pixels to real units.",
)
def img_calib(args):
    length_px = _number(args, "lengthPx", required=True, positive=True)
    real_length = _number(args, "realLength", required=True, positive=True)
    unit = str(args.get("unit") or "mm").strip() or "mm"
    label = str(args.get("label") or "default").strip() or "default"
    record = {
        "label": label,
        "source": "img_calib",
        "unitPerPx": real_length / length_px,
        "unit": unit,
        "lengthPx": length_px,
        "realLength": real_length,
        "savedAt": stamp(),
    }
    if args.get("path"):
        image_path = _need_path(args, "path")
        image, info = _open_image(image_path)
        record["image"] = {"path": image_path, "size": {"w": image.size[0], "h": image.size[1]}, "format": info["format"]}
        image.close()
    path = _store("calib-" + label)
    try:
        write_json(path, record)
    except OSError as exc:
        raise OpsError(
            "NO_STORE",
            "cannot write the calibration record: %s" % exc,
            hint="set AMX_STATE to a writable directory",
            path=path,
        )
    return {"calibPath": path, **record}


# --------------------------------------------------------------------------- #
# ops: crop / rectify / annotate / diff
# --------------------------------------------------------------------------- #
@registry.register(
    "img",
    "crop",
    kind="write",
    args=["path", "x", "y", "w", "h", "out"],
    help="Crop to x,y,w,h (pixels) and save the result.",
)
def img_crop(args):
    path = _need_path(args)
    image, _ = _open_image(path)
    width, height = image.size
    x = _number(args, "x", required=True)
    y = _number(args, "y", required=True)
    w = _number(args, "w", required=True, positive=True)
    h = _number(args, "h", required=True, positive=True)
    if x < 0 or y < 0 or x + w > width or y + h > height:
        raise OpsError(
            "OUT_OF_BOUNDS",
            "crop (%.2f, %.2f, %.2f, %.2f) does not fit the %dx%d image" % (x, y, w, h, width, height),
            size={"w": width, "h": height},
        )
    out = _out_path(args, source=path)
    box = (int(round(x)), int(round(y)), int(round(x + w)), int(round(y + h)))
    cropped = image.crop(box)
    _save_image(cropped, out)
    cropped.close()
    image.close()
    return {
        "source": path,
        "out": out,
        "size": {"w": box[2] - box[0], "h": box[3] - box[1]},
        "box": {"x": box[0], "y": box[1], "w": box[2] - box[0], "h": box[3] - box[1]},
        "unit": "px",
        "scale": None,
    }


@registry.register(
    "img",
    "rectify",
    kind="write",
    args=["path", "quad", "out", "width", "height"],
    help="Map a 4-point quad (TL,TR,BR,BL) onto a rectangle (perspective transform).",
)
def img_rectify(args):
    _, Image, _, _ = _imaging()
    path = _need_path(args)
    image, _ = _open_image(path)
    width, height = image.size
    raw_quad = args.get("quad")
    if not isinstance(raw_quad, (list, tuple)) or len(raw_quad) != 4:
        raise OpsError(
            "BAD_ARGS",
            "quad must be exactly 4 points [x, y] in TL,TR,BR,BL order",
            hint="e.g. [[0,0],[w-1,0],[w-1,h-1],[0,h-1]] for the whole image",
        )
    points = [_point(item, "quad[%d]" % index) for index, item in enumerate(raw_quad)]
    _inside(points, width, height, "quad")
    (x0, y0), (x1, y1), (x2, y2), (x3, y3) = points
    corners = [
        (0.0, 0.0),
        (float(width - 1), 0.0),
        (float(width - 1), float(height - 1)),
        (0.0, float(height - 1)),
    ]
    default_w = int(round((math.hypot(x1 - x0, y1 - y0) + math.hypot(x2 - x3, y2 - y3)) / 2.0))
    default_h = int(round((math.hypot(x3 - x0, y3 - y0) + math.hypot(x2 - x1, y2 - y1)) / 2.0))
    if points == corners:
        # The whole frame maps onto itself: keep the original pixel dimensions
        # instead of the (n-1) extent of the corner quad.
        default_w, default_h = width, height
    out_width = _int(args, "width", 0, 1, 100000) or default_w
    out_height = _int(args, "height", 0, 1, 100000) or default_h
    out_width = max(1, out_width)
    out_height = max(1, out_height)
    out = _out_path(args, source=path)
    # PIL wants the source quad as upper-left, lower-left, lower-right, upper-right.
    rectified = image.convert("RGBA").transform(
        (out_width, out_height),
        Image.Transform.QUAD,
        data=(x0, y0, x3, y3, x2, y2, x1, y1),
        resample=_resample(Image, "BICUBIC"),
    )
    _save_image(rectified, out)
    rectified.close()
    image.close()
    return {
        "source": path,
        "out": out,
        "size": {"w": out_width, "h": out_height},
        "quad": [[round(x, 3), round(y, 3)] for x, y in points],
        "unit": "px",
        "scale": None,
    }


@registry.register(
    "img",
    "annotate",
    kind="write",
    args=["path", "marks", "lines", "out"],
    help="Draw measurement marks (points, labels, lines) onto a copy of the image.",
)
def img_annotate(args):
    _, Image, ImageDraw, ImageFont = _imaging()
    path = _need_path(args)
    image, _ = _open_image(path)
    width, height = image.size
    marks = args.get("marks") or []
    lines = args.get("lines") or []
    if not isinstance(marks, (list, tuple)):
        raise OpsError("BAD_ARGS", "marks must be a list")
    if not isinstance(lines, (list, tuple)):
        raise OpsError("BAD_ARGS", "lines must be a list")
    if not marks and not lines:
        raise OpsError("BAD_ARGS", "nothing to draw: pass marks and/or lines")

    canvas = image.convert("RGBA")
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default()
    drawn_marks = 0
    for index, mark in enumerate(marks):
        if not isinstance(mark, dict) or "x" not in mark or "y" not in mark:
            raise OpsError("BAD_ARGS", "marks[%d] must be {x, y, label?, r?, color?}" % index)
        x, y = _point(mark, "marks[%d]" % index)
        _inside([(x, y)], width, height, "marks[%d]" % index)
        radius = _number(mark, "r", 4.0, positive=True)
        color = _color(mark.get("color"), (255, 0, 0, 255))
        if len(color) == 3:
            color = tuple(color) + (255,)
        draw.ellipse([x - radius, y - radius, x + radius, y + radius], outline=color, width=2)
        draw.line([x - radius, y, x + radius, y], fill=color, width=1)
        draw.line([x, y - radius, x, y + radius], fill=color, width=1)
        if mark.get("label") is not None:
            draw.text((x + radius + 2, y - radius), str(mark.get("label")), fill=color, font=font)
        drawn_marks += 1
    drawn_lines = 0
    for index, line in enumerate(lines):
        if not isinstance(line, dict) or "a" not in line or "b" not in line:
            raise OpsError("BAD_ARGS", "lines[%d] must be {a:[x,y], b:[x,y], width?, color?}" % index)
        start = _point(line.get("a"), "lines[%d].a" % index)
        end = _point(line.get("b"), "lines[%d].b" % index)
        _inside([start, end], width, height, "lines[%d]" % index)
        color = _color(line.get("color"), (0, 160, 255, 255))
        if len(color) == 3:
            color = tuple(color) + (255,)
        thickness = _int(line, "width", 2, 1, 64)
        draw.line([start, end], fill=color, width=thickness)
        drawn_lines += 1
    out = _out_path(args, source=path)
    _save_image(canvas, out)
    canvas.close()
    image.close()
    return {
        "source": path,
        "out": out,
        "size": {"w": width, "h": height},
        "marks": drawn_marks,
        "lines": drawn_lines,
        "unit": "px",
        "scale": None,
    }


@registry.register(
    "img",
    "diff",
    kind="write",
    args=["a", "b", "out", "threshold"],
    help="Per-pixel difference of two same-size images, with a heat-map written to out.",
)
def img_diff(args):
    np, Image, _, _ = _imaging()
    a_path = _need_path(args, "a")
    b_path = _need_path(args, "b")
    threshold = _int(args, "threshold", 8, 0, 255)
    arr_a, _ = _open_rgba(a_path)
    arr_b, _ = _open_rgba(b_path)
    if arr_a.shape != arr_b.shape:
        raise OpsError(
            "SIZE_MISMATCH",
            "images differ in size: %r vs %r" % (arr_a.shape[:2][::-1], arr_b.shape[:2][::-1]),
            hint="crop/resize one image first; img_diff never resamples",
            a={"w": arr_a.shape[1], "h": arr_a.shape[0]},
            b={"w": arr_b.shape[1], "h": arr_b.shape[0]},
        )
    difference = np.abs(arr_a[:, :, :3].astype(np.int16) - arr_b[:, :, :3].astype(np.int16)).max(axis=2)
    changed = difference > threshold
    height, width = difference.shape
    box = _bbox(changed)
    out = _out_path(args, source=a_path)
    scaled = np.clip(difference * 4, 0, 255).astype(np.uint8)
    heat = np.stack(
        [scaled, (scaled // 4).astype(np.uint8), (scaled // 8).astype(np.uint8)],
        axis=2,
    )
    heat_image = Image.fromarray(heat, "RGB")
    _save_image(heat_image, out)
    heat_image.close()
    return {
        "a": a_path,
        "b": b_path,
        "out": out,
        "size": {"w": width, "h": height},
        "threshold": threshold,
        "changed": {
            "count": int(changed.sum()),
            "ratio": round(float(changed.mean()), 6),
            "bbox": box,
        },
        "meanDiff": round(float(difference.mean()), 4),
        "maxDiff": int(difference.max()) if difference.size else 0,
        "unit": "px",
        "scale": None,
    }


# --------------------------------------------------------------------------- #
# ops: selftest
# --------------------------------------------------------------------------- #
@registry.register(
    "img",
    "selftest",
    kind="read",
    args=[],
    help="Build a synthetic fixture (160x120, 80x60 block, centred hole) and prove all 11 ops agree.",
)
def img_selftest(_args):
    np, Image, ImageDraw, _ = _imaging()
    root, scratch_problems = _scratch_dir()
    created = []
    cases = []
    tag = "%d-%d" % (os.getpid(), int(time.time()) % 1000000)

    def case(name, expected, observed, ok=None):
        cases.append({"name": name, "ok": bool(ok if ok is not None else observed == expected), "expected": expected, "observed": observed})

    def near(value, target, tolerance):
        return abs(float(value) - float(target)) <= tolerance

    fixture = None
    calib_path = None
    try:
        fixture = os.path.join(root, "bc-img-selftest-%s.png" % tag)
        image = Image.new("RGB", (160, 120), (255, 255, 255))
        draw = ImageDraw.Draw(image)
        draw.rectangle([40, 30, 119, 89], fill=(32, 32, 32))
        draw.rectangle([70, 50, 89, 59], fill=(255, 255, 255))
        image.save(fixture, format="PNG")
        image.close()
        created.append(fixture)

        digest = img_digest({"path": fixture})
        case("digest-size", {"w": 160, "h": 120}, digest["size"])
        palette = {entry["hex"]: entry["share"] for entry in digest["palette"]}
        case(
            "digest-palette",
            {"white": 0.7604, "dark": 0.2396},
            {"white": palette.get("#ffffff"), "dark": palette.get("#202020")},
            ok=near(palette.get("#ffffff", 0), 0.7604, 0.02) and near(palette.get("#202020", 0), 0.2396, 0.02),
        )
        case(
            "digest-silhouette",
            {"coverage": 0.2396, "bbox": {"w": 80, "h": 60}},
            {"coverage": digest["silhouette"]["coverage"], "bbox": digest["silhouette"]["bbox"]},
            ok=near(digest["silhouette"]["coverage"], 0.2396, 0.01)
            and digest["silhouette"]["bbox"] == {"x": 40, "y": 30, "w": 80, "h": 60},
        )

        scan = img_scan({"path": fixture})
        case("scan-holes", 1, scan["holes"]["count"])
        case(
            "scan-symmetry",
            {"vertical": ">=0.99", "horizontal": "< vertical"},
            scan["symmetry"],
            ok=scan["symmetry"]["verticalIoU"] >= 0.99
            and scan["symmetry"]["horizontalIoU"] < scan["symmetry"]["verticalIoU"],
        )
        angles = scan["dominantAngles"]
        case(
            "scan-angles",
            "1..3 angles in [0, 180)",
            angles,
            ok=1 <= len(angles) <= 3 and all(0 <= entry["deg"] < 180 for entry in angles),
        )
        points = scan["featurePoints"]
        case(
            "scan-points",
            "1..8 points inside the image",
            points,
            ok=1 <= len(points) <= 8 and all(0 <= p["x"] < 160 and 0 <= p["y"] < 120 for p in points),
        )

        probe = img_probe({"path": fixture, "points": [[0, 0], [79, 40]]})
        case("probe-white", "#ffffff", probe["samples"][0]["hex"])
        case("probe-dark", "#202020", probe["samples"][1]["hex"])

        measured = img_measure({"path": fixture, "pairs": [{"id": "rect", "a": [40, 60], "b": [120, 60]}]})
        case(
            "measure-px",
            {"unit": "px", "scale": None, "dist": 80.0},
            {"unit": measured["unit"], "scale": measured["scale"], "dist": measured["items"][0]["px"]["dist"]},
            ok=measured["unit"] == "px" and measured["scale"] is None and near(measured["items"][0]["px"]["dist"], 80.0, 1e-6),
        )

        inline = img_measure(
            {
                "path": fixture,
                "pairs": [{"a": [40, 60], "b": [120, 60]}],
                "calib": {"unitPerPx": 2.0, "unit": "mm", "source": "selftest-inline"},
            }
        )
        case(
            "measure-mm-inline",
            {"unit": "mm", "source": "selftest-inline", "dist": 160.0},
            {
                "unit": inline["unit"],
                "source": inline["scale"]["source"],
                "dist": inline["items"][0]["real"]["dist"],
            },
            ok=inline["unit"] == "mm"
            and inline["scale"]["source"] == "selftest-inline"
            and near(inline["items"][0]["real"]["dist"], 160.0, 1e-6),
        )

        label = "selftest-%s" % tag
        try:
            record = img_calib({"label": label, "lengthPx": 80, "realLength": 160})
        except OpsError as exc:
            if exc.code != "NO_STORE":
                raise
            cases.append(
                {
                    "name": "calib-persist",
                    "ok": True,
                    "expected": "unitPerPx 2.0 and a reusable label",
                    "observed": "skipped",
                    "skipped": True,
                    "reason": "state directory is not writable (%s)" % exc,
                }
            )
        else:
            calib_path = record.get("calibPath")
            created.append(calib_path)
            by_label = img_measure({"path": fixture, "pairs": [{"a": [40, 60], "b": [120, 60]}], "calib": label})
            case(
                "calib-persist",
                {"unitPerPx": 2.0, "unit": "mm", "dist": 160.0},
                {
                    "unitPerPx": record["unitPerPx"],
                    "unit": by_label["unit"],
                    "dist": by_label["items"][0]["real"]["dist"],
                    "source": by_label["scale"]["source"].get("label"),
                },
                ok=near(record["unitPerPx"], 2.0, 1e-9)
                and by_label["unit"] == "mm"
                and near(by_label["items"][0]["real"]["dist"], 160.0, 1e-6)
                and by_label["scale"]["source"].get("label") == label,
            )

        crop_out = os.path.join(root, "bc-img-crop-%s.png" % tag)
        created.append(crop_out)
        crop = img_crop({"path": fixture, "x": 40, "y": 30, "w": 80, "h": 60, "out": crop_out})
        crop_arr, _ = _open_rgba(crop_out)
        case(
            "crop",
            {"size": {"w": 80, "h": 60}, "pixel": "#202020"},
            {"size": crop["size"], "pixel": _hex(crop_arr[0, 0])},
            ok=crop["size"] == {"w": 80, "h": 60} and _hex(crop_arr[0, 0]) == "#202020",
        )

        rectify_out = os.path.join(root, "bc-img-rectify-%s.png" % tag)
        created.append(rectify_out)
        rectify = img_rectify(
            {
                "path": fixture,
                "quad": [[0, 0], [159, 0], [159, 119], [0, 119]],
                "out": rectify_out,
            }
        )
        small_out = os.path.join(root, "bc-img-rectify-small-%s.png" % tag)
        created.append(small_out)
        small_rectify = img_rectify(
            {
                "path": fixture,
                "quad": [[0, 0], [159, 0], [159, 119], [0, 119]],
                "out": small_out,
                "width": 40,
                "height": 30,
            }
        )
        case(
            "rectify",
            {"full": {"w": 160, "h": 120}, "scaled": {"w": 40, "h": 30}},
            {"full": rectify["size"], "scaled": small_rectify["size"]},
            ok=rectify["size"] == {"w": 160, "h": 120} and small_rectify["size"] == {"w": 40, "h": 30},
        )

        annotate_out = os.path.join(root, "bc-img-annotate-%s.png" % tag)
        created.append(annotate_out)
        annotated = img_annotate(
            {
                "path": fixture,
                "marks": [{"x": 40, "y": 30, "label": "corner"}, {"x": 119, "y": 89}],
                "lines": [{"a": [40, 60], "b": [120, 60], "width": 2}],
                "out": annotate_out,
            }
        )
        case(
            "annotate",
            {"marks": 2, "lines": 1, "exists": True},
            {"marks": annotated["marks"], "lines": annotated["lines"], "exists": os.path.exists(annotate_out)},
        )

        diff_out = os.path.join(root, "bc-img-diff-%s.png" % tag)
        created.append(diff_out)
        identical = img_diff({"a": fixture, "b": fixture, "out": diff_out})
        changed_path = os.path.join(root, "bc-img-changed-%s.png" % tag)
        created.append(changed_path)
        changed_arr, _ = _open_rgba(fixture)
        changed_arr = changed_arr.copy()
        changed_arr[0, 0, :3] = (255, 0, 0)
        changed_img = Image.fromarray(changed_arr, "RGBA")
        changed_img.save(changed_path, format="PNG")
        changed_img.close()
        changed = img_diff({"a": fixture, "b": changed_path, "out": diff_out, "threshold": 8})
        case(
            "diff-identical",
            {"changed": 0, "ratio": 0.0},
            {"changed": identical["changed"]["count"], "ratio": identical["changed"]["ratio"]},
            ok=identical["changed"]["count"] == 0 and identical["changed"]["ratio"] == 0.0,
        )
        case(
            "diff-changed",
            "one changed pixel",
            {"changed": changed["changed"]["count"], "ratio": changed["changed"]["ratio"], "bbox": changed["changed"]["bbox"]},
            ok=changed["changed"]["count"] == 1
            and changed["changed"]["ratio"] > 0
            and changed["changed"]["bbox"] == {"x": 0, "y": 0, "w": 1, "h": 1},
        )
    finally:
        for path in created:
            if not path:
                continue
            try:
                os.unlink(path)
            except OSError:
                pass

    return {
        "ok": all(item["ok"] for item in cases),
        "cases": cases,
        "scratch": root,
        "scratchProblems": scratch_problems,
        "imaging": {"numpy": np.__version__, "pillow": _pillow_version()},
        "fixture": {
            "size": {"w": 160, "h": 120},
            "rect": [40, 30, 119, 89],
            "hole": [70, 50, 89, 59],
            "note": "white background, dark 80x60 block, 20x10 centred hole",
        },
        "pixelsFirst": "every length in every op is pixels unless img_measure gets an explicit calib",
    }


# --------------------------------------------------------------------------- #
# ops: help
# --------------------------------------------------------------------------- #
@registry.register(
    "img",
    "help",
    kind="read",
    args=[],
    help="How the reference-image measurement ops are meant to be used.",
)
def img_help(_args):
    return {
        "text": (
            "img -- measure a reference image instead of eyeballing it\n"
            "  img_scan      components, holes, mirror symmetry, edge density, dominant\n"
            "                angles, gradient feature points (mask downscaled to <=512 px)\n"
            "  img_rectify   map a 4-point quad (TL,TR,BR,BL) onto a rectangle\n"
            "  img_crop      crop to x,y,w,h\n"
            "  img_annotate  draw points/labels/lines onto a copy\n"
            "  img_diff      per-pixel difference of two same-size images\n"
            "  img_digest    size/mode/bytes, dominant palette, subject silhouette share\n"
            "  img_probe     pixel colours at points, one point, or a grid (nearest only)\n"
            "  img_measure   point-pair distances/angles, or the subject bounding box\n"
            "  img_calib     record a known length: unitPerPx = realLength / lengthPx\n"
            "  img_selftest  synthetic 160x120 fixture, 17 cases, no bpy needed\n"
            "\n"
            "Pixels first: without calib every length is unit=\"px\" and scale=null.\n"
            "img_calib stores a record under the state directory; pass its label to\n"
            "img_measure to get real units, and the reply always carries scale.source.\n"
            "Not implemented on purpose: OCR, lens-distortion models, sub-pixel edge\n"
            "fitting, animated frames beyond the first, interpolated probe sampling.\n"
        )
    }
