"""QC / visual-regression family (``qc_*``) -- offline, bpy-free, pixels only.

Every handler here works on image files on disk.  NumPy and Pillow are imported
*inside* the helpers (:func:`_imaging`), never at module import time: the module
must stay importable on a python that has neither installed (``tests/ops.test.mjs``
spawns the PATH python, which has no numpy) and it must never need ``bpy`` -- these
ops run in plain python, on files, outside Blender.

What this family promises
-------------------------
* one purpose: decide whether two renders agree, and say *which numbers* support
  that claim -- there is no single invented "score" anywhere in these results;
* every approximation is reported in the result (``analysis.approx``,
  ``convention``, ``usedLargestComponent``, ``notes``), never silently assumed;
* a branch that cannot be implemented honestly raises
  ``OpsError("NOT_IMPLEMENTED", ...)`` with a hint instead of returning a
  fabricated success.

Sign conventions (also printed by ``qc_help``)
----------------------------------------------
``dx`` / ``dy``
    integer shift that was *applied to b* to make it line up with ``a``, in
    ``a``-axis pixels.  Zero fill: the wrapped band is blanked, never rolled.
``angleDeg``
    degrees, counter-clockwise positive, *applied to b* to line it up with
    ``a``, about the image centre (PIL's ``Image.rotate`` convention).
masks
    all mask geometry is reported on the *analysis grid*; ``analysis.scaleFactor``
    converts back to source pixels.  Ops that promise exact geometry say
    ``"exact": true``.
"""

import math
import os
import shutil
import tempfile

from . import registry
from ._util import state_dir, stamp
from .errors import OpsError

DEFAULT_ANALYSIS_MAX = 512
MAX_ANALYSIS_MAX = 4096
DEFAULT_THRESHOLD = 24.0
DEFAULT_MASK_THRESHOLD = 24.0
SSIM_BLOCK = 8
HIST_BINS = 32
CACHE_LIMIT = 8
COMPONENT_AREA_LIMIT = 400000

_CACHE = {}

PAIR_DEFINITIONS = {
    "ssim": (
        "mean structural similarity over non-overlapping 8x8 windows of 0-255 luminance, "
        "C1=(0.01*255)^2 and C2=(0.03*255)^2; 1.0 = identical"
    ),
    "psnr": "20*log10(255/rmse) in dB; null when rmse is exactly 0 (identical), which is not an error",
    "rmse": "root mean squared difference of luminance, 0-255 levels",
    "meanAbsDiff": "mean |lumaA - lumaB|, 0-255 levels; 0.0 when the luma grids agree exactly",
    "maxAbsDiff": "largest single-pixel luminance difference, 0-255 levels",
    "edgeIoU": "Jaccard IoU of Sobel gradient pixels whose magnitude exceeds `threshold`",
    "edgeCorrelation": "Pearson r of Sobel gradient magnitudes; null when either side has no gradient at all",
    "histogramIntersection": "sum(min(histA, histB))/N over 32 luminance bins; 1.0 = identical histograms",
}

CONVENTIONS = {
    "shift": "dx/dy is the integer shift applied TO b to align it with a; zero fill, the wrapped band is blanked rather than rolled",
    "rotation": "angleDeg is degrees counter-clockwise applied TO b to align it with a, about the image centre",
    "mask": "foreground = pixels whose max per-channel RGB distance to the background colour exceeds `threshold`, unless mode says otherwise",
    "grid": "all mask geometry and per-region numbers are on the analysis grid; multiply by analysis.scaleFactor for source pixels",
}

IMAGE_DEFINITIONS = {
    "mean": "arithmetic mean luminance, 0-255 levels",
    "std": "population standard deviation of luminance, 0-255 levels",
    "min": "darkest luminance value",
    "max": "brightest luminance value",
    "entropy": "Shannon entropy of the 256-bin luminance histogram, bits",
    "coverage": "fraction of analysis-grid pixels inside the foreground mask",
    "edgeDensity": "fraction of pixels whose Sobel gradient magnitude exceeds `threshold`",
    "symmetryVerticalIoU": "IoU between the foreground mask and its left-right mirror, on the mask bounding box",
}

NOT_IMPLEMENTED_LIST = [
    "subpixel=true (float shifts and float angles) -- only integer-pixel shifts and angleStep-quantised rotations are implemented",
    "mask modes other than background | flood_fill | threshold",
    "a learned/ML foreground segmenter -- qc_mask* is colour/threshold based only",
    "SSIM with a Gaussian window or a per-channel (non-luma) formulation -- this build is blockwise 8x8 on luma",
    "identical() optics/perceptual identity -- identity here means bit-equal luma on the analysis grid",
]


# ---------------------------------------------------------------------------
# lazy imaging / argument helpers
# ---------------------------------------------------------------------------


def _imaging():
    try:
        import numpy as np
    except Exception as exc:  # noqa: BLE001 - reported, never raised raw
        raise OpsError(
            "NO_IMAGING",
            "numpy is not importable: %s" % (exc,),
            hint="pip install numpy pillow; every qc_* op needs numpy for the maths and Pillow to decode",
        )
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception as exc:  # noqa: BLE001
        raise OpsError(
            "NO_IMAGING",
            "Pillow is not importable: %s" % (exc,),
            hint="pip install pillow; qc_* decodes image files with Pillow and never runs inside Blender",
        )
    return np, Image, ImageDraw, ImageFont


def _resample(Image, name):
    table = getattr(Image, "Resampling", Image)
    return getattr(table, name)


def _need_path(args, key="path"):
    raw = args.get(key)
    if raw is None:
        raise OpsError(
            "MISSING",
            "missing required argument %r" % (key,),
            hint="pass %s=<png/jpg path>; see op=\"qc_help\"" % key,
        )
    if not isinstance(raw, str) or not raw.strip():
        raise OpsError("BAD_ARGS", "%r must be a non-empty path string, got %r" % (key, raw))
    path = os.path.abspath(raw.strip())
    if os.path.isdir(path):
        raise OpsError("IMAGE_UNREADABLE", "%s is a directory, not an image file" % (path,), path=path)
    return path


def _out_path(args, source=None, required=True, key="out"):
    raw = args.get(key)
    if raw is None:
        if required:
            raise OpsError(
                "MISSING",
                "missing required argument %r" % (key,),
                hint="pass %s=<output png path>" % key,
            )
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise OpsError("BAD_ARGS", "%r must be a non-empty path string, got %r" % (key, raw))
    path = os.path.abspath(raw.strip())
    if source and os.path.normcase(path) == os.path.normcase(os.path.abspath(source)):
        raise OpsError("BAD_ARGS", "out must differ from the input path", path=path)
    folder = os.path.dirname(path)
    if folder:
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as exc:
            raise OpsError("NO_STORE", "cannot create %s: %s" % (folder, exc), path=folder)
    return path


def _number(args, key, default=None, low=None, high=None):
    raw = args.get(key)
    if raw is None:
        if default is None:
            return None
        value = float(default)
    else:
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise OpsError("BAD_ARGS", "%r must be a number, got %r" % (key, raw))
    if not math.isfinite(value):
        raise OpsError("BAD_ARGS", "%r must be finite, got %r" % (key, raw))
    if low is not None and value < low:
        raise OpsError("BAD_ARGS", "%r must be >= %s, got %s" % (key, low, value))
    if high is not None and value > high:
        raise OpsError("BAD_ARGS", "%r must be <= %s, got %s" % (key, high, value))
    return value


def _int(args, key, default=None, low=None, high=None):
    value = _number(args, key, default, low=low, high=high)
    return None if value is None else int(round(value))


def _flag(args, key, default=False):
    raw = args.get(key)
    if raw is None:
        return bool(default)
    if not isinstance(raw, bool):
        raise OpsError("BAD_ARGS", "%r must be true/false, got %r" % (key, raw))
    return raw


def _analysis_max(args):
    return _int(args, "analysisMax", DEFAULT_ANALYSIS_MAX, low=32, high=MAX_ANALYSIS_MAX)


def _color(raw, key="background"):
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)):
        if len(raw) != 3:
            raise OpsError("BAD_ARGS", "%r must be [r, g, b], got %r" % (key, raw))
        try:
            values = [int(round(float(item))) for item in raw]
        except (TypeError, ValueError):
            raise OpsError("BAD_ARGS", "%r must be [r, g, b] numbers, got %r" % (key, raw))
    elif isinstance(raw, str):
        text = raw.strip().lstrip("#")
        if len(text) != 6:
            raise OpsError("BAD_ARGS", "%r must be '#rrggbb' or [r, g, b], got %r" % (key, raw))
        try:
            values = [int(text[index:index + 2], 16) for index in (0, 2, 4)]
        except ValueError:
            raise OpsError("BAD_ARGS", "%r must be '#rrggbb' or [r, g, b], got %r" % (key, raw))
    else:
        raise OpsError("BAD_ARGS", "%r must be '#rrggbb' or [r, g, b], got %r" % (key, raw))
    if any(value < 0 or value > 255 for value in values):
        raise OpsError("BAD_ARGS", "%r channels must be within 0..255, got %r" % (key, raw))
    return values


def _number_list(raw, key, low, high):
    if not isinstance(raw, (list, tuple)) or not raw:
        raise OpsError("BAD_ARGS", "%r must be a non-empty list of numbers, got %r" % (key, raw))
    values = []
    for item in raw:
        try:
            value = float(item)
        except (TypeError, ValueError):
            raise OpsError("BAD_ARGS", "%r must contain numbers, got %r" % (key, raw))
        if not math.isfinite(value) or value < low or value > high:
            raise OpsError("BAD_ARGS", "%r entries must be finite and within %s..%s, got %r" % (key, low, high, raw))
        values.append(round(value, 6))
    return values


# ---------------------------------------------------------------------------
# decoding and the analysis grid
# ---------------------------------------------------------------------------


def _image_info(path):
    np, Image, _, _ = _imaging()
    try:
        size_bytes = os.path.getsize(path)
    except OSError as exc:
        raise OpsError("IMAGE_UNREADABLE", "cannot stat %s: %s" % (path, exc), path=path)
    try:
        with Image.open(path) as handle:
            width, height = handle.size
            payload = {
                "path": path,
                "format": handle.format,
                "mode": handle.mode,
                "size": {"w": int(width), "h": int(height)},
                "bytes": int(size_bytes),
                "hasAlpha": bool("A" in handle.mode or "transparency" in handle.info),
                "frames": int(getattr(handle, "n_frames", 1) or 1),
                "aspect": round(width / float(height), 6) if height else None,
            }
    except Exception as exc:  # noqa: BLE001
        raise OpsError("IMAGE_UNREADABLE", "cannot decode %s: %s" % (path, exc), path=path)
    return payload


def _open_rgba(path):
    np, Image, _, _ = _imaging()
    try:
        with Image.open(path) as handle:
            handle.load()
            rgba = handle.convert("RGBA")
            arr = np.asarray(rgba, dtype=np.uint8).copy()
    except Exception as exc:  # noqa: BLE001
        raise OpsError("IMAGE_UNREADABLE", "cannot decode %s: %s" % (path, exc), path=path)
    if arr.ndim != 3 or arr.shape[2] != 4:
        raise OpsError("IMAGE_UNREADABLE", "decoded %s to an unexpected shape %r" % (path, arr.shape), path=path)
    return arr


def _downscale(arr, max_side):
    np, Image, _, _ = _imaging()
    height, width = arr.shape[:2]
    longest = max(height, width)
    if longest <= max_side:
        return arr, {
            "maxSide": int(max_side),
            "approx": False,
            "scaleFactor": 1.0,
            "from": {"w": int(width), "h": int(height)},
            "to": {"w": int(width), "h": int(height)},
        }
    factor = max_side / float(longest)
    size = (max(1, int(round(width * factor))), max(1, int(round(height * factor))))
    image = Image.fromarray(arr, "RGBA")
    small = image.resize(size, _resample(Image, "BILINEAR"))
    out = np.asarray(small, dtype=np.uint8).copy()
    image.close()
    small.close()
    return out, {
        "maxSide": int(max_side),
        "approx": True,
        "scaleFactor": round(factor, 6),
        "from": {"w": int(width), "h": int(height)},
        "to": {"w": int(size[0]), "h": int(size[1])},
        "method": "PIL bilinear",
    }


def _decode(path, max_side):
    """Decode once, cache the analysis-scale payload (bounded, LRU-ish)."""
    stat = os.stat(path)
    key = (os.path.normcase(path), int(stat.st_mtime_ns), int(max_side))
    hit = _CACHE.get(key)
    if hit is not None:
        _CACHE[key] = _CACHE.pop(key)
        return hit, True
    arr = _open_rgba(path)
    small, analysis = _downscale(arr, max_side)
    entry = {
        "path": path,
        "arr": small,
        "gray": _gray(small),
        "background": _background(small),
        "size": {"w": int(arr.shape[1]), "h": int(arr.shape[0])},
        "analysis": analysis,
    }
    _CACHE[key] = entry
    while len(_CACHE) > CACHE_LIMIT:
        _CACHE.pop(next(iter(_CACHE)))
    return entry, False


def _gray(arr):
    np, _, _, _ = _imaging()
    rgb = arr[:, :, :3].astype(np.float64)
    return rgb[:, :, 0] * 0.299 + rgb[:, :, 1] * 0.587 + rgb[:, :, 2] * 0.114


def _border_pixels(arr):
    np, _, _, _ = _imaging()
    rgb = arr[:, :, :3]
    return np.concatenate([rgb[0, :, :], rgb[-1, :, :], rgb[:, 0, :], rgb[:, -1, :]], axis=0)


def _background(arr):
    np, _, _, _ = _imaging()
    border = _border_pixels(arr).astype(np.float64)
    if not len(border):
        return [0.0, 0.0, 0.0]
    median = np.median(border, axis=0)
    return [round(float(value), 3) for value in median]


def _foreground_mask(arr, background=None, threshold=DEFAULT_MASK_THRESHOLD, mode="background"):
    np, Image, ImageDraw, _ = _imaging()
    if not isinstance(mode, str):
        raise OpsError("BAD_ARGS", "'mode' must be a string, got %r" % (mode,))
    mode = mode.strip().lower()
    if mode not in ("background", "flood_fill", "threshold"):
        raise OpsError(
            "NOT_IMPLEMENTED",
            "mask mode %r is not implemented" % (mode,),
            hint="supported: background (distance from the border background colour), flood_fill (PIL fill from the borders, inverted), threshold (absolute luminance cut)",
        )
    alpha = arr[:, :, 3]
    if int(alpha.min()) < 250:
        return alpha > 8

    if mode == "threshold":
        return _gray(arr) > float(threshold)

    if background is None:
        background = _background(arr)

    if mode == "flood_fill":
        rgb = arr[:, :, :3]
        marker = None
        for candidate in ((255, 0, 255), (0, 255, 0), (1, 2, 3), (17, 34, 51)):
            present = bool(np.any(np.all(rgb == np.array(candidate, dtype=np.uint8), axis=2)))
            if not present:
                marker = candidate
                break
        if marker is None:
            raise OpsError(
                "NOT_IMPLEMENTED",
                "flood_fill could not find a marker colour absent from the image",
                hint="use mode='background' (distance from the border background colour) instead",
            )
        image = Image.fromarray(arr, "RGBA").convert("RGB")
        draw = ImageDraw.Draw(image)
        height, width = arr.shape[:2]
        filled = 0
        for seed in ((0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1)):
            if image.getpixel(seed) == marker:
                continue
            ImageDraw.floodfill(image, seed, marker, thresh=float(threshold))
            filled += 1
        canvas = np.asarray(image, dtype=np.uint8)
        image.close()
        reachable = (canvas[:, :, 0] == marker[0]) & (canvas[:, :, 1] == marker[1]) & (canvas[:, :, 2] == marker[2])
        return ~reachable

    bg = np.asarray(background, dtype=np.float64).reshape(1, 1, 3)
    distance = np.abs(arr[:, :, :3].astype(np.float64) - bg).max(axis=2)
    return distance > float(threshold)


def _mask_stats(arr, background=None, threshold=DEFAULT_MASK_THRESHOLD, mode="background", largest=False,
                components=True):
    np, _, _, _ = _imaging()
    used_background = _color(background) if background is not None else None
    resolved = used_background if used_background is not None else _background(arr)
    mask = _foreground_mask(arr, resolved, threshold, mode)
    mask = mask.astype(bool)
    raw_area = int(mask.sum())
    comps = []
    labels = None
    skipped = None
    if raw_area > COMPONENT_AREA_LIMIT:
        skipped = "area>%d" % COMPONENT_AREA_LIMIT
    elif components or largest:
        comps, labels = _label(mask)
    if largest and labels is not None and comps:
        mask = labels == comps[0]["label"]
    box = _bbox(mask)
    area = int(mask.sum())
    total = int(mask.shape[0] * mask.shape[1])
    payload = {
        "mask": mask,
        "coverage": round(area / float(total), 6) if total else 0.0,
        "areaPx": area,
        "bbox": box,
        "components": comps,
        "componentCount": len(comps) if (components and skipped is None) else None,
        "background": resolved,
        "threshold": float(threshold),
        "mode": mode,
        "largest": bool(largest),
        "usedLargestComponent": bool(largest and labels is not None and comps),
        "rawAreaPx": raw_area,
        "componentsSkipped": skipped if skipped else (None if components else "components=false"),
        "center": {
            "x": round(float(np.mean(np.nonzero(mask)[1])), 3) if area else None,
            "y": round(float(np.mean(np.nonzero(mask)[0])), 3) if area else None,
        },
        "grid": {"w": int(mask.shape[1]), "h": int(mask.shape[0])},
    }
    return payload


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


def _iou(a, b):
    np, _, _, _ = _imaging()
    inter = int(np.logical_and(a, b).sum())
    union = int(np.logical_or(a, b).sum())
    return 1.0 if union == 0 else inter / float(union)


def _label(mask):
    """4-connected labelling; returns (components sorted by -area, int32 labels)."""
    np, _, _, _ = _imaging()
    height, width = mask.shape
    labels = np.zeros((height, width), dtype=np.int32)
    comps = []
    current = 0
    ys, xs = np.nonzero(mask)
    for start_y, start_x in zip(ys.tolist(), xs.tolist()):
        if labels[start_y, start_x]:
            continue
        current += 1
        stack = [(start_y, start_x)]
        labels[start_y, start_x] = current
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
            if y > 0 and mask[y - 1, x] and not labels[y - 1, x]:
                labels[y - 1, x] = current
                stack.append((y - 1, x))
            if y + 1 < height and mask[y + 1, x] and not labels[y + 1, x]:
                labels[y + 1, x] = current
                stack.append((y + 1, x))
            if x > 0 and mask[y, x - 1] and not labels[y, x - 1]:
                labels[y, x - 1] = current
                stack.append((y, x - 1))
            if x + 1 < width and mask[y, x + 1] and not labels[y, x + 1]:
                labels[y, x + 1] = current
                stack.append((y, x + 1))
        comps.append({
            "label": current,
            "area": area,
            "bbox": {"x": min_x, "y": min_y, "w": max_x - min_x + 1, "h": max_y - min_y + 1},
        })
    comps.sort(key=lambda item: -item["area"])
    return comps, labels


def _components(mask):
    comps, _ = _label(mask)
    return comps


# ---------------------------------------------------------------------------
# geometry
# ---------------------------------------------------------------------------


def _shift(array, dx, dy):
    np, _, _, _ = _imaging()
    height, width = array.shape[:2]
    out = np.zeros_like(array)
    src_x0 = max(0, -dx)
    src_x1 = min(width, width - dx)
    src_y0 = max(0, -dy)
    src_y1 = min(height, height - dy)
    if src_x1 <= src_x0 or src_y1 <= src_y0:
        return out
    out[src_y0 + dy:src_y1 + dy, src_x0 + dx:src_x1 + dx] = array[src_y0:src_y1, src_x0:src_x1]
    return out


def _rotate_mask(mask, angle, Image):
    np, _, _, _ = _imaging()
    image = Image.fromarray((mask.astype(np.uint8) * 255), "L")
    rotated = image.rotate(float(angle), _resample(Image, "NEAREST"), expand=False)
    out = np.asarray(rotated, dtype=np.uint8) > 127
    image.close()
    rotated.close()
    return out


def _best_shift(mask_a, mask_b, radius, step):
    best = None
    evaluated = 0
    for dy in range(-radius, radius + 1, step):
        for dx in range(-radius, radius + 1, step):
            score = _iou(mask_a, _shift(mask_b, dx, dy))
            evaluated += 1
            if best is None or score > best["iou"] + 1e-12:
                best = {"dx": int(dx), "dy": int(dy), "iou": round(float(score), 6)}
    return best, evaluated


def _best_rotation(mask_a, mask_b, angles, shift_radius, shift_step, Image):
    """Rotate b once per angle, then search integer shifts on the rotated mask."""
    best = None
    evaluated = 0
    per_angle = []
    for angle in angles:
        rotated = _rotate_mask(mask_b, angle, Image)
        entry = None
        for dy in range(-shift_radius, shift_radius + 1, shift_step):
            for dx in range(-shift_radius, shift_radius + 1, shift_step):
                score = _iou(mask_a, _shift(rotated, dx, dy))
                evaluated += 1
                if entry is None or score > entry["iou"] + 1e-12:
                    entry = {"angleDeg": round(float(angle), 4), "dx": int(dx), "dy": int(dy), "iou": round(float(score), 6)}
                if best is None or score > best["iou"] + 1e-12:
                    best = {"angleDeg": round(float(angle), 4), "dx": int(dx), "dy": int(dy), "iou": round(float(score), 6)}
        per_angle.append(entry)
    return best, per_angle, evaluated


# ---------------------------------------------------------------------------
# metrics
# ---------------------------------------------------------------------------


def _ssim(a, b, block=SSIM_BLOCK):
    np, _, _, _ = _imaging()
    a = a.astype(np.float64)
    b = b.astype(np.float64)
    if a.shape != b.shape:
        raise OpsError("SIZE_MISMATCH", "ssim needs equal shapes, got %r and %r" % (a.shape, b.shape))
    height, width = a.shape
    rows = height // block
    cols = width // block
    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2
    if rows and cols:
        pa = a[: rows * block, : cols * block].reshape(rows, block, cols, block).transpose(0, 2, 1, 3).reshape(rows * cols, block * block)
        pb = b[: rows * block, : cols * block].reshape(rows, block, cols, block).transpose(0, 2, 1, 3).reshape(rows * cols, block * block)
        mu_a = pa.mean(axis=1)
        mu_b = pb.mean(axis=1)
        var_a = pa.var(axis=1)
        var_b = pb.var(axis=1)
        cov = ((pa - mu_a[:, None]) * (pb - mu_b[:, None])).mean(axis=1)
        values = ((2 * mu_a * mu_b + c1) * (2 * cov + c2)) / ((mu_a ** 2 + mu_b ** 2 + c1) * (var_a + var_b + c2))
        return float(values.mean()), {
            "method": "blockwise-8x8",
            "windows": int(rows * cols),
            "block": int(block),
            "cropped": bool(height % block or width % block),
        }
    mu_a = float(a.mean())
    mu_b = float(b.mean())
    var_a = float(a.var())
    var_b = float(b.var())
    cov = float(((a - mu_a) * (b - mu_b)).mean())
    value = ((2 * mu_a * mu_b + c1) * (2 * cov + c2)) / ((mu_a ** 2 + mu_b ** 2 + c1) * (var_a + var_b + c2))
    return float(value), {"method": "global", "windows": 1, "block": int(min(height, width)), "cropped": False}


def _sobel(gray):
    np, _, _, _ = _imaging()
    padded = np.pad(gray.astype(np.float64), 1, mode="edge")
    # Sobel kernels, /8 so the response stays in luminance levels:
    #   Gx = [-1 0 1; -2 0 2; -1 0 1]      Gy = [-1 -2 -1; 0 0 0; 1 2 1]
    gx = (
        (padded[:-2, 2:] - padded[:-2, :-2])
        + 2.0 * (padded[1:-1, 2:] - padded[1:-1, :-2])
        + (padded[2:, 2:] - padded[2:, :-2])
    ) / 8.0
    gy = (
        (padded[2:, :-2] - padded[:-2, :-2])
        + 2.0 * (padded[2:, 1:-1] - padded[:-2, 1:-1])
        + (padded[2:, 2:] - padded[:-2, 2:])
    ) / 8.0
    return gx, gy, np.hypot(gx, gy)


def _edge_mask(magnitude, threshold):
    np, _, _, _ = _imaging()
    return magnitude > float(threshold)


def _pearson(a, b):
    np, _, _, _ = _imaging()
    a = a.astype(np.float64).ravel()
    b = b.astype(np.float64).ravel()
    a = a - a.mean()
    b = b - b.mean()
    denom = math.sqrt(float((a * a).sum()) * float((b * b).sum()))
    if denom <= 0.0:
        return None
    return float((a * b).sum() / denom)


def _histogram(gray, bins=HIST_BINS):
    np, _, _, _ = _imaging()
    counts, _ = np.histogram(gray, bins=bins, range=(0.0, 256.0))
    total = float(counts.sum())
    return counts.astype(np.float64) / total if total else counts.astype(np.float64)


def _histogram_intersection(gray_a, gray_b, bins=HIST_BINS):
    np, _, _, _ = _imaging()
    ha = _histogram(gray_a, bins)
    hb = _histogram(gray_b, bins)
    return float(np.minimum(ha, hb).sum())


def _entropy(gray):
    np, _, _, _ = _imaging()
    counts, _ = np.histogram(gray, bins=256, range=(0.0, 256.0))
    total = float(counts.sum())
    if total <= 0:
        return 0.0
    probabilities = counts.astype(np.float64) / total
    probabilities = probabilities[probabilities > 0]
    return float(-(probabilities * np.log2(probabilities)).sum())


def _pair_metrics(gray_a, gray_b, threshold=DEFAULT_THRESHOLD):
    np, _, _, _ = _imaging()
    if gray_a.shape != gray_b.shape:
        raise OpsError(
            "SIZE_MISMATCH",
            "luma grids differ in size: %dx%d vs %dx%d" % (
                gray_a.shape[1], gray_a.shape[0], gray_b.shape[1], gray_b.shape[0]
            ),
            hint="qc_compare* requires the same camera and resolution on both sides; resample outside, or use qc_align_* first",
        )
    diff = gray_b - gray_a
    mean_abs = float(np.abs(diff).mean())
    rmse = float(np.sqrt((diff ** 2).mean()))
    max_abs = float(np.abs(diff).max())
    ssim, ssim_meta = _ssim(gray_a, gray_b)
    psnr = None if rmse <= 0.0 else float(20.0 * math.log10(255.0 / rmse))
    _, _, mag_a = _sobel(gray_a)
    _, _, mag_b = _sobel(gray_b)
    edge_a = _edge_mask(mag_a, threshold)
    edge_b = _edge_mask(mag_b, threshold)
    edge_iou = _iou(edge_a, edge_b)
    edge_corr = _pearson(mag_a, mag_b)
    hist = _histogram_intersection(gray_a, gray_b)
    return {
        "metrics": {
            "ssim": round(ssim, 6),
            "psnr": None if psnr is None else round(psnr, 4),
            "rmse": round(rmse, 6),
            "meanAbsDiff": round(mean_abs, 6),
            "maxAbsDiff": round(max_abs, 6),
            "edgeIoU": round(edge_iou, 6),
            "edgeCorrelation": None if edge_corr is None else round(edge_corr, 6),
            "histogramIntersection": round(hist, 6),
        },
        "ssimMeta": ssim_meta,
        "edgePixels": {"a": int(edge_a.sum()), "b": int(edge_b.sum())},
        "identical": bool(mean_abs == 0.0),
        "threshold": float(threshold),
    }


def _image_metrics(gray, mask_payload, threshold=DEFAULT_THRESHOLD):
    np, _, _, _ = _imaging()
    _, _, magnitude = _sobel(gray)
    edge = _edge_mask(magnitude, threshold)
    mask = mask_payload["mask"]
    symmetry = None
    box = mask_payload["bbox"]
    if box and box["w"] > 1:
        crop = mask[box["y"]:box["y"] + box["h"], box["x"]:box["x"] + box["w"]]
        symmetry = round(float(_iou(crop, np.fliplr(crop))), 6)
    return {
        "mean": round(float(gray.mean()), 6),
        "std": round(float(gray.std()), 6),
        "min": round(float(gray.min()), 6),
        "max": round(float(gray.max()), 6),
        "entropy": round(_entropy(gray), 6),
        "coverage": mask_payload["coverage"],
        "edgeDensity": round(float(edge.mean()), 6),
        "symmetryVerticalIoU": symmetry,
    }


def _metric_rows(values, definitions):
    rows = []
    for name in definitions:
        value = values.get(name)
        rows.append({
            "name": name,
            "value": value,
            "unit": "dB" if name == "psnr" else ("bits" if name == "entropy" else ("levels" if name in ("rmse", "meanAbsDiff", "maxAbsDiff", "mean", "std", "min", "max") else "ratio")),
            "definition": definitions[name],
        })
    return rows


# ---------------------------------------------------------------------------
# pair plumbing shared by compare / align / robustness
# ---------------------------------------------------------------------------


def _decode_pair(args):
    max_side = _analysis_max(args)
    path_a = _need_path(args, "a")
    path_b = _need_path(args, "b")
    entry_a, cached_a = _decode(path_a, max_side)
    entry_b, cached_b = _decode(path_b, max_side)
    if entry_a["gray"].shape != entry_b["gray"].shape:
        raise OpsError(
            "SIZE_MISMATCH",
            "a and b differ on the analysis grid: %dx%d vs %dx%d" % (
                entry_a["gray"].shape[1], entry_a["gray"].shape[0],
                entry_b["gray"].shape[1], entry_b["gray"].shape[0],
            ),
            hint="same camera and render resolution are required; qc_compare* never resamples one image onto the other",
        )
    return entry_a, entry_b, cached_a, cached_b


def _side(entry, cached):
    return {
        "path": entry["path"],
        "size": entry["size"],
        "analysis": entry["analysis"],
        "cached": cached,
    }


def _regions(gray_a, gray_b, mask_a, mask_b, edge_a, edge_b, grid):
    np, _, _, _ = _imaging()
    height, width = gray_a.shape
    grid = max(1, min(int(grid), 12))
    row_edges = [int(round(index * height / float(grid))) for index in range(grid + 1)]
    col_edges = [int(round(index * width / float(grid))) for index in range(grid + 1)]
    tiles = []
    for row in range(grid):
        for col in range(grid):
            top, bottom = row_edges[row], max(row_edges[row] + 1, row_edges[row + 1])
            left, right = col_edges[col], max(col_edges[col] + 1, col_edges[col + 1])
            tile_diff = float(np.abs(gray_b[top:bottom, left:right] - gray_a[top:bottom, left:right]).mean())
            tile_edge = _iou(edge_a[top:bottom, left:right], edge_b[top:bottom, left:right])
            tile_mask_a = mask_a[top:bottom, left:right]
            tile_mask_b = mask_b[top:bottom, left:right]
            tiles.append({
                "row": row,
                "col": col,
                "box": {"x": left, "y": top, "w": right - left, "h": bottom - top},
                "meanAbsDiff": round(tile_diff, 6),
                "edgeIoU": round(float(tile_edge), 6),
                "maskCoverage": {
                    "a": round(float(tile_mask_a.mean()), 6),
                    "b": round(float(tile_mask_b.mean()), 6),
                },
            })
    worst = max(tiles, key=lambda item: item["meanAbsDiff"]) if tiles else None
    return {"grid": {"rows": grid, "cols": grid}, "tiles": tiles, "worstTile": worst}


def _region_breakdown(gray_a, gray_b, mask_a, mask_b):
    np, _, _, _ = _imaging()
    union = np.logical_or(mask_a, mask_b)
    intersection = np.logical_and(mask_a, mask_b)
    diff = np.abs(gray_b - gray_a)
    subject = None
    background = None
    if int(union.sum()):
        subject = {
            "pixels": int(union.sum()),
            "meanAbsDiff": round(float(diff[union].mean()), 6),
            "maxAbsDiff": round(float(diff[union].max()), 6),
        }
    outside = ~union
    if int(outside.sum()):
        background = {
            "pixels": int(outside.sum()),
            "meanAbsDiff": round(float(diff[outside].mean()), 6),
            "maxAbsDiff": round(float(diff[outside].max()), 6),
        }
    return {
        "subject": subject,
        "background": background,
        "maskIntersection": int(intersection.sum()),
        "maskUnion": int(union.sum()),
    }


def _compare_payload(entry_a, entry_b, cached_a, cached_b, args, align_mode, grid, notes):
    np, Image, _, _ = _imaging()
    threshold = _number(args, "threshold", DEFAULT_THRESHOLD, low=0.0, high=255.0)
    mask_threshold = _number(args, "maskThreshold", DEFAULT_MASK_THRESHOLD, low=0.0, high=255.0)
    supplied = _color(args.get("background"))
    background = supplied if supplied is not None else entry_a["background"]

    mask_a = _foreground_mask(entry_a["arr"], background, mask_threshold, "background").astype(bool)
    mask_b = _foreground_mask(entry_b["arr"], background, mask_threshold, "background").astype(bool)

    gray_b = entry_b["gray"]
    alignment = None
    metrics_basis = "raw"
    if align_mode:
        radius = _int(args, "radius", 8, low=0, high=64)
        step = _int(args, "step", 1, low=1, high=16)
        best, evaluated = _best_shift(mask_a, mask_b, radius, step)
        alignment = dict(best)
        alignment["evaluated"] = evaluated
        alignment["radius"] = radius
        alignment["step"] = step
        if best and (best["dx"] or best["dy"]):
            gray_b = _shift(gray_b, best["dx"], best["dy"])
            mask_b = _shift(mask_b, best["dx"], best["dy"])
            metrics_basis = "aligned"
    bundle = _pair_metrics(entry_a["gray"], gray_b, threshold)
    _, _, mag_a = _sobel(entry_a["gray"])
    _, _, mag_b = _sobel(gray_b)
    edge_a = _edge_mask(mag_a, threshold)
    edge_b = _edge_mask(mag_b, threshold)

    mask_iou = _iou(mask_a, mask_b)
    cov_a = float(mask_a.mean())
    cov_b = float(mask_b.mean())
    identical = bool(
        (not entry_a["analysis"]["approx"])
        and (not entry_b["analysis"]["approx"])
        and np.array_equal(entry_a["arr"], entry_b["arr"])
    )
    if entry_a["analysis"]["approx"] or entry_b["analysis"]["approx"]:
        notes = list(notes) + ["identical is evaluated on the downscaled analysis grid (analysis.approx=true)"]

    payload = {
        "a": _side(entry_a, cached_a),
        "b": _side(entry_b, cached_b),
        "identical": identical,
        "identicalBasis": "source-pixels" if not (entry_a["analysis"]["approx"] or entry_b["analysis"]["approx"]) else "analysis-grid",
        "metrics": bundle["metrics"],
        "metricDefinitions": dict(PAIR_DEFINITIONS),
        "metricsBasis": metrics_basis,
        "ssimMeta": bundle["ssimMeta"],
        "edgePixels": bundle["edgePixels"],
        "threshold": threshold,
        "maskThreshold": mask_threshold,
        "background": {"rgb": background, "source": "argument" if supplied is not None else "a.border-median"},
        "maskIoU": round(float(mask_iou), 6),
        "maskCoverage": {"a": round(cov_a, 6), "b": round(cov_b, 6), "delta": round(abs(cov_a - cov_b), 6)},
        "alignment": alignment,
        "regions": None,
        "convention": dict(CONVENTIONS),
        "notes": notes,
    }
    if grid:
        payload["regions"] = {
            "breakdown": _region_breakdown(entry_a["gray"], gray_b, mask_a, mask_b),
            "tiles": _regions(entry_a["gray"], gray_b, mask_a, mask_b, edge_a, edge_b, grid),
        }
    return payload


# ---------------------------------------------------------------------------
# qc_load
# ---------------------------------------------------------------------------


@registry.register(
    "qc",
    "load",
    kind="read",
    args=["path", "paths", "analysisMax"],
    help="Read one or more images and report format/mode/size/bytes/hasAlpha/frames/aspect; warms the bounded decode cache used by the other qc ops",
)
def qc_load(args):
    max_side = _analysis_max(args)
    paths = args.get("paths")
    entries = []
    if paths is not None:
        if not isinstance(paths, (list, tuple)) or not paths:
            raise OpsError("BAD_ARGS", "'paths' must be a non-empty list of paths, got %r" % (paths,))
        for item in paths:
            entries.append(_need_path({"path": item}, "path"))
    elif args.get("path") is not None:
        entries.append(_need_path(args, "path"))
    else:
        raise OpsError(
            "MISSING",
            "qc_load needs 'path' or 'paths'",
            hint="pass path=<png> or paths=[<png>, <png>]",
        )
    images = []
    for path in entries:
        info = _image_info(path)
        entry, cached = _decode(path, max_side)
        info["analysis"] = entry["analysis"]
        info["cached"] = cached
        info["background"] = entry["background"]
        images.append(info)
    return {
        "count": len(images),
        "images": images,
        "cacheSize": len(_CACHE),
        "cacheLimit": CACHE_LIMIT,
        "notes": ["decoding is bounded at analysisMax=%d; qc_load warms the same LRU cache the compare ops read" % max_side],
    }


# ---------------------------------------------------------------------------
# qc_compare_basic / qc_compare / qc_compare_auto
# ---------------------------------------------------------------------------


@registry.register(
    "qc",
    "compare_basic",
    kind="read",
    args=["a", "b", "analysisMax", "threshold"],
    help="Global metrics only (ssim/psnr/rmse/mean+max abs diff/edgeIoU/edgeCorrelation/histogram intersection) for one render pair; no alignment, no masks",
)
def qc_compare_basic(args):
    entry_a, entry_b, cached_a, cached_b = _decode_pair(args)
    threshold = _number(args, "threshold", DEFAULT_THRESHOLD, low=0.0, high=255.0)
    bundle = _pair_metrics(entry_a["gray"], entry_b["gray"], threshold)
    identical = bool(
        (not entry_a["analysis"]["approx"])
        and (not entry_b["analysis"]["approx"])
        and _pixels_equal(entry_a["arr"], entry_b["arr"])
    )
    notes = ["global metrics only; this op never aligns and never builds a foreground mask"]
    if entry_a["analysis"]["approx"] or entry_b["analysis"]["approx"]:
        notes.append("analysis downscaled to analysisMax=%d (approx=true); ssim/psnr are measured on that grid" % entry_a["analysis"]["maxSide"])
    return {
        "a": _side(entry_a, cached_a),
        "b": _side(entry_b, cached_b),
        "identical": identical,
        "identicalBasis": "source-pixels" if not (entry_a["analysis"]["approx"] or entry_b["analysis"]["approx"]) else "analysis-grid",
        "metrics": bundle["metrics"],
        "metricDefinitions": dict(PAIR_DEFINITIONS),
        "ssimMeta": bundle["ssimMeta"],
        "edgePixels": bundle["edgePixels"],
        "threshold": threshold,
        "convention": dict(CONVENTIONS),
        "notes": notes,
    }


def _pixels_equal(arr_a, arr_b):
    np, _, _, _ = _imaging()
    return bool(np.array_equal(arr_a, arr_b))


@registry.register(
    "qc",
    "compare",
    kind="read",
    args=[
        "a", "b", "analysisMax", "threshold", "background", "maskThreshold", "align",
        "grid", "radius", "step", "subpixel",
    ],
    help="Full pass: global metrics + optional integer alignment + mask IoU + subject/background/tile breakdown. Never returns a single combined score",
)
def qc_compare(args):
    if _flag(args, "subpixel", False):
        raise OpsError(
            "NOT_IMPLEMENTED",
            "subpixel=true is not implemented",
            hint="pass subpixel=false; only integer-pixel shifts are searched, use qc_align_rotate for angle search",
        )
    grid = _int(args, "grid", 3, low=0, high=12)
    align = _flag(args, "align", True)
    entry_a, entry_b, cached_a, cached_b = _decode_pair(args)
    notes = [
        "no combined score is produced on purpose: read the individual metrics",
        "maskIoU uses the background/threshold mask model described in qc_help",
    ]
    if not align:
        notes.append("align=false: metrics are computed without any shift compensation")
    return _compare_payload(entry_a, entry_b, cached_a, cached_b, args, align, grid, notes)


@registry.register(
    "qc",
    "compare_auto",
    kind="read",
    args=[
        "a", "b", "analysisMax", "threshold", "maskThreshold", "align", "grid", "radius",
        "step",
    ],
    help="Compare with no hand tuning: background auto-derived per side from the border median, alignment always searched, tile breakdown included",
)
def qc_compare_auto(args):
    grid = _int(args, "grid", 3, low=1, high=12)
    align = _flag(args, "align", True)
    entry_a, entry_b, cached_a, cached_b = _decode_pair(args)
    threshold = _number(args, "threshold", DEFAULT_THRESHOLD, low=0.0, high=255.0)
    mask_threshold = _number(args, "maskThreshold", DEFAULT_MASK_THRESHOLD, low=0.0, high=255.0)
    radius = _int(args, "radius", 12, low=0, high=64)
    step = _int(args, "step", 1, low=1, high=16)

    background_a = entry_a["background"]
    background_b = entry_b["background"]
    mask_a = _foreground_mask(entry_a["arr"], background_a, mask_threshold, "background").astype(bool)
    mask_b_raw = _foreground_mask(entry_b["arr"], background_b, mask_threshold, "background").astype(bool)
    if align:
        best, evaluated = _best_shift(mask_a, mask_b_raw, radius, step)
    else:
        best, evaluated = {"dx": 0, "dy": 0, "iou": round(float(_iou(mask_a, mask_b_raw)), 6)}, 0
    gray_b = _shift(entry_b["gray"], best["dx"], best["dy"]) if (best["dx"] or best["dy"]) else entry_b["gray"]
    mask_b = _shift(mask_b_raw, best["dx"], best["dy"]) if (best["dx"] or best["dy"]) else mask_b_raw

    bundle = _pair_metrics(entry_a["gray"], gray_b, threshold)
    _, _, mag_a = _sobel(entry_a["gray"])
    _, _, mag_b = _sobel(gray_b)
    edge_a = _edge_mask(mag_a, threshold)
    edge_b = _edge_mask(mag_b, threshold)
    cov_a = float(mask_a.mean())
    cov_b = float(mask_b.mean())
    identical = bool(
        (not entry_a["analysis"]["approx"])
        and (not entry_b["analysis"]["approx"])
        and _pixels_equal(entry_a["arr"], entry_b["arr"])
    )
    return {
        "a": _side(entry_a, cached_a),
        "b": _side(entry_b, cached_b),
        "identical": identical,
        "identicalBasis": "source-pixels" if not (entry_a["analysis"]["approx"] or entry_b["analysis"]["approx"]) else "analysis-grid",
        "metrics": bundle["metrics"],
        "metricDefinitions": dict(PAIR_DEFINITIONS),
        "metricsBasis": "aligned" if (best["dx"] or best["dy"]) else "raw",
        "ssimMeta": bundle["ssimMeta"],
        "edgePixels": bundle["edgePixels"],
        "threshold": threshold,
        "maskThreshold": mask_threshold,
        "auto": {
            "background": {"a": background_a, "b": background_b, "method": "border-median"},
            "alignment": dict(best, evaluated=evaluated, radius=radius, step=step),
            "maskThreshold": mask_threshold,
        },
        "maskIoU": round(float(_iou(mask_a, mask_b)), 6),
        "maskCoverage": {"a": round(cov_a, 6), "b": round(cov_b, 6), "delta": round(abs(cov_a - cov_b), 6)},
        "regions": {
            "breakdown": _region_breakdown(entry_a["gray"], gray_b, mask_a, mask_b),
            "tiles": _regions(entry_a["gray"], gray_b, mask_a, mask_b, edge_a, edge_b, grid),
        },
        "convention": dict(CONVENTIONS),
        "notes": [
            "background is estimated independently per side from the border median; a differing estimate is reported, never averaged away",
            "no combined score is produced on purpose",
        ] + ([] if align else ["align=false: no shift was searched, the reported dx/dy are 0 by construction"]),
    }


# ---------------------------------------------------------------------------
# qc_align_iou / qc_align_rotate
# ---------------------------------------------------------------------------


@registry.register(
    "qc",
    "align_iou",
    kind="read",
    args=[
        "a", "b", "analysisMax", "background", "maskThreshold", "mode", "radius", "step",
        "subpixel",
    ],
    help="Search a small integer shift grid for the transform applied to b that maximises foreground-mask IoU against a; returns the best dx/dy and the IoU there",
)
def qc_align_iou(args):
    if _flag(args, "subpixel", False):
        raise OpsError(
            "NOT_IMPLEMENTED",
            "subpixel=true is not implemented",
            hint="pass subpixel=false; the shift grid is integer-pixel only, see qc_help for the convention",
        )
    radius = _int(args, "radius", 16, low=0, high=128)
    step = _int(args, "step", 1, low=1, high=32)
    mask_threshold = _number(args, "maskThreshold", DEFAULT_MASK_THRESHOLD, low=0.0, high=255.0)
    mode = args.get("mode") or "background"
    if not isinstance(mode, str):
        raise OpsError("BAD_ARGS", "'mode' must be a string, got %r" % (mode,))
    entry_a, entry_b, cached_a, cached_b = _decode_pair(args)
    supplied = _color(args.get("background"))
    background = supplied if supplied is not None else entry_a["background"]

    stats_a = _mask_stats(entry_a["arr"], background, mask_threshold, mode, largest=True)
    stats_b = _mask_stats(entry_b["arr"], background, mask_threshold, mode, largest=True)
    mask_a = stats_a["mask"]
    mask_b = stats_b["mask"]
    baseline = _iou(mask_a, mask_b)
    best, evaluated = _best_shift(mask_a, mask_b, radius, step)
    grid_steps = len(range(-radius, radius + 1, step))
    return {
        "a": _side(entry_a, cached_a),
        "b": _side(entry_b, cached_b),
        "best": best,
        "baseline": {"dx": 0, "dy": 0, "iou": round(float(baseline), 6)},
        "improvement": round(float(best["iou"] - baseline), 6),
        "grid": {"radius": radius, "step": step, "candidatesPerAxis": grid_steps, "evaluated": evaluated},
        "maskArea": {"a": stats_a["areaPx"], "b": stats_b["areaPx"]},
        "maskCoverage": {"a": stats_a["coverage"], "b": stats_b["coverage"]},
        "maskBbox": {"a": stats_a["bbox"], "b": stats_b["bbox"]},
        "background": {"rgb": background, "source": "argument" if supplied is not None else "a.border-median"},
        "maskThreshold": mask_threshold,
        "maskMode": stats_a["mode"],
        "usedLargestComponent": True,
        "convention": dict(CONVENTIONS),
        "notes": [
            "dx/dy is applied TO b to align it with a",
            "IoU is computed on the largest 4-connected foreground component of each side, at analysisMax resolution",
            "an ambiguous plateau (several shifts with the same IoU) is not arbitrated: the first best in row-major order wins",
        ],
    }


@registry.register(
    "qc",
    "align_rotate",
    kind="read",
    args=[
        "a", "b", "analysisMax", "background", "maskThreshold", "mode", "angleRange",
        "angleStep", "shiftRadius", "shiftStep", "subpixel",
    ],
    help="Search angle (CCW, applied to b) x integer shift for the best foreground-mask IoU; returns best angleDeg/dx/dy plus the per-angle curve",
)
def qc_align_rotate(args):
    if _flag(args, "subpixel", False):
        raise OpsError(
            "NOT_IMPLEMENTED",
            "subpixel=true is not implemented",
            hint="pass subpixel=false; angles are quantised by angleStep and shifts are integer pixels",
        )
    range_deg = _number(args, "angleRange", 10.0, low=0.0, high=180.0)
    step_deg = _number(args, "angleStep", 1.0, low=0.1, high=45.0)
    shift_radius = _int(args, "shiftRadius", 2, low=0, high=64)
    shift_step = _int(args, "shiftStep", 1, low=1, high=16)
    mask_threshold = _number(args, "maskThreshold", DEFAULT_MASK_THRESHOLD, low=0.0, high=255.0)
    mode = args.get("mode") or "background"
    if not isinstance(mode, str):
        raise OpsError("BAD_ARGS", "'mode' must be a string, got %r" % (mode,))
    np, Image, _, _ = _imaging()
    entry_a, entry_b, cached_a, cached_b = _decode_pair(args)
    supplied = _color(args.get("background"))
    background = supplied if supplied is not None else entry_a["background"]

    stats_a = _mask_stats(entry_a["arr"], background, mask_threshold, mode, largest=True, components=False)
    stats_b = _mask_stats(entry_b["arr"], background, mask_threshold, mode, largest=True, components=False)
    mask_a = stats_a["mask"]
    mask_b = stats_b["mask"]
    if not stats_a["areaPx"] or not stats_b["areaPx"]:
        raise OpsError(
            "BAD_ARGS",
            "cannot align rotation: at least one side has an empty foreground mask",
            hint="lower maskThreshold, pass an explicit background colour, or use mode='threshold' with a luminance cut",
        )
    count = int(round(range_deg / step_deg))
    angles = [round(-range_deg + index * step_deg, 6) for index in range(2 * count + 1)]
    baseline = _iou(mask_a, mask_b)
    best, per_angle, evaluated = _best_rotation(mask_a, mask_b, angles, shift_radius, shift_step, Image)
    return {
        "a": _side(entry_a, cached_a),
        "b": _side(entry_b, cached_b),
        "best": best,
        "baseline": {"angleDeg": 0.0, "dx": 0, "dy": 0, "iou": round(float(baseline), 6)},
        "improvement": round(float(best["iou"] - baseline), 6),
        "grid": {
            "angles": angles,
            "angleRange": range_deg,
            "angleStep": step_deg,
            "shiftRadius": shift_radius,
            "shiftStep": shift_step,
            "evaluated": evaluated,
        },
        "perAngle": per_angle,
        "maskArea": {"a": stats_a["areaPx"], "b": stats_b["areaPx"]},
        "maskBbox": {"a": stats_a["bbox"], "b": stats_b["bbox"]},
        "background": {"rgb": background, "source": "argument" if supplied is not None else "a.border-median"},
        "maskThreshold": mask_threshold,
        "maskMode": stats_a["mode"],
        "usedLargestComponent": True,
        "convention": dict(CONVENTIONS),
        "notes": [
            "angleDeg is applied TO b, counter-clockwise positive, about the image centre",
            "rotation resampling is NEAREST (masks are binary); this loses thin features at large angles and that is reflected in the IoU",
            "each angle is rotated once and then shifted over the integer grid, so the angle and the shift are searched jointly",
        ],
    }


# ---------------------------------------------------------------------------
# qc_mask / qc_mask_auto / qc_mask_sweep
# ---------------------------------------------------------------------------


@registry.register(
    "qc",
    "mask",
    kind="write",
    args=["path", "background", "threshold", "mode", "analysisMax", "out", "largest"],
    help="Foreground mask (background-distance | flood_fill | luminance threshold) with area/coverage/bbox/centre/components; writes a white-on-black PNG when 'out' is given",
)
def qc_mask(args):
    path = _need_path(args, "path")
    out = _out_path(args, source=path, required=False)
    threshold = _number(args, "threshold", DEFAULT_MASK_THRESHOLD, low=0.0, high=255.0)
    mode = args.get("mode") or "background"
    if not isinstance(mode, str):
        raise OpsError("BAD_ARGS", "'mode' must be a string, got %r" % (mode,))
    largest = _flag(args, "largest", False)
    entry, cached = _decode(path, _analysis_max(args))
    supplied = _color(args.get("background"))
    stats = _mask_stats(entry["arr"], supplied, threshold, mode, largest=largest)
    written = None
    if out:
        written = _write_mask(out, stats["mask"])
    return {
        "source": _side(entry, cached),
        "out": out,
        "mask": {
            "coverage": stats["coverage"],
            "areaPx": stats["areaPx"],
            "bbox": stats["bbox"],
            "center": stats["center"],
            "components": stats["components"][:8],
            "componentCount": stats["componentCount"],
            "componentsSkipped": stats["componentsSkipped"],
            "rawAreaPx": stats["rawAreaPx"],
            "grid": stats["grid"],
        },
        "mode": stats["mode"],
        "threshold": float(threshold),
        "background": {"rgb": stats["background"], "source": "argument" if supplied is not None else "border-median"},
        "largest": bool(largest),
        "unit": "px",
        "scale": None,
        "analysis": entry["analysis"],
        "convention": dict(CONVENTIONS),
        "notes": [
            "coverage and areaPx are on the analysis grid; multiply bbox by analysis.scaleFactor for source pixels",
            "mask modes: background (default), flood_fill, threshold -- anything else raises NOT_IMPLEMENTED",
        ],
    }


def _write_mask(path, mask):
    np, Image, _, _ = _imaging()
    image = Image.fromarray((mask.astype(np.uint8) * 255), "L")
    try:
        image.save(path, format="PNG")
    except Exception as exc:  # noqa: BLE001
        raise OpsError("NO_STORE", "cannot write %s: %s" % (path, exc), path=path)
    finally:
        image.close()
    return path


@registry.register(
    "qc",
    "mask_auto",
    kind="read",
    args=["path", "analysisMax", "minCoverage", "maxCoverage"],
    help="Pick a mask threshold automatically (Otsu on the background-distance map) and report the resulting area/coverage/bbox plus why the threshold was chosen",
)
def qc_mask_auto(args):
    np, _, _, _ = _imaging()
    path = _need_path(args, "path")
    min_coverage = _number(args, "minCoverage", 0.001, low=0.0, high=1.0)
    max_coverage = _number(args, "maxCoverage", 0.98, low=0.0, high=1.0)
    if min_coverage >= max_coverage:
        raise OpsError("BAD_ARGS", "minCoverage must be < maxCoverage, got %s and %s" % (min_coverage, max_coverage))
    entry, cached = _decode(path, _analysis_max(args))
    background = entry["background"]
    bg = np.asarray(background, dtype=np.float64).reshape(1, 1, 3)
    distance = np.abs(entry["arr"][:, :, :3].astype(np.float64) - bg).max(axis=2)

    threshold = _otsu(distance)
    stats = _mask_stats(entry["arr"], background, threshold, "background")
    coverage = stats["coverage"]
    reason = "otsu on the background-distance map"
    if coverage < min_coverage or coverage > max_coverage:
        reason = "otsu gave coverage %.4f outside [%s, %s]; reported as-is, not silently clamped" % (coverage, min_coverage, max_coverage)
    return {
        "source": _side(entry, cached),
        "mask": {
            "coverage": stats["coverage"],
            "areaPx": stats["areaPx"],
            "bbox": stats["bbox"],
            "center": stats["center"],
            "components": stats["components"][:8],
            "componentCount": stats["componentCount"],
            "grid": stats["grid"],
        },
        "threshold": round(float(threshold), 6),
        "method": "otsu",
        "reason": reason,
        "background": {"rgb": background, "source": "border-median"},
        "distanceRange": {
            "min": round(float(distance.min()), 4),
            "max": round(float(distance.max()), 4),
            "mean": round(float(distance.mean()), 4),
        },
        "bounds": {"minCoverage": min_coverage, "maxCoverage": max_coverage, "satisfied": bool(min_coverage <= coverage <= max_coverage)},
        "unit": "px",
        "analysis": entry["analysis"],
        "convention": dict(CONVENTIONS),
        "notes": ["threshold is chosen by Otsu on the per-pixel max-channel distance to the border-median background; no learned segmenter is involved"],
    }


def _otsu(values):
    np, _, _, _ = _imaging()
    flat = values.astype(np.float64).ravel()
    if not flat.size:
        return 0.0
    low = float(flat.min())
    high = float(flat.max())
    if high <= low:
        return low
    counts, edges = np.histogram(flat, bins=256, range=(low, high))
    centres = (edges[:-1] + edges[1:]) / 2.0
    weights = counts.astype(np.float64)
    total = weights.sum()
    if total <= 0:
        return low
    omega = np.cumsum(weights) / total
    mu = np.cumsum(weights * centres) / total
    mu_total = mu[-1]
    denominator = omega * (1.0 - omega)
    with np.errstate(divide="ignore", invalid="ignore"):
        between = (mu_total * omega - mu) ** 2 / denominator
    between = np.nan_to_num(between, nan=0.0, posinf=0.0, neginf=0.0)
    index = int(np.argmax(between))
    omega0 = float(omega[index])
    if omega0 <= 0.0 or omega0 >= 1.0:
        return float(centres[index])
    # Otsu's own convention: the separating value sits between the two class means,
    # which is far more meaningful than the lower edge of the winning bin.
    mu0 = float(mu[index]) / omega0
    mu1 = (mu_total - float(mu[index])) / (1.0 - omega0)
    return (mu0 + mu1) / 2.0


@registry.register(
    "qc",
    "mask_sweep",
    kind="read",
    args=["path", "thresholds", "min", "max", "steps", "analysisMax", "background", "mode"],
    help="Sweep a threshold range and report how stable the resulting mask is (area range/std fraction, plateaus, IoU against the median-threshold mask) -- a stability statement, not a verdict",
)
def qc_mask_sweep(args):
    np, _, _, _ = _imaging()
    path = _need_path(args, "path")
    thresholds_raw = args.get("thresholds")
    if thresholds_raw is not None:
        thresholds = _number_list(thresholds_raw, "thresholds", 0.0, 255.0)
    else:
        low = _number(args, "min", 8.0, low=0.0, high=255.0)
        high = _number(args, "max", 64.0, low=0.0, high=255.0)
        steps = _int(args, "steps", 8, low=2, high=64)
        if high <= low:
            raise OpsError("BAD_ARGS", "'max' must be > 'min' for a sweep, got %s and %s" % (low, high))
        thresholds = [round(low + index * (high - low) / float(steps - 1), 6) for index in range(steps)]
    mode = args.get("mode") or "background"
    if not isinstance(mode, str):
        raise OpsError("BAD_ARGS", "'mode' must be a string, got %r" % (mode,))
    entry, cached = _decode(path, _analysis_max(args))
    supplied = _color(args.get("background"))
    background = supplied if supplied is not None else entry["background"]
    masks = []
    rows = []
    for threshold in thresholds:
        mask = _foreground_mask(entry["arr"], background, threshold, mode).astype(bool)
        masks.append(mask)
        rows.append({
            "threshold": round(float(threshold), 6),
            "areaPx": int(mask.sum()),
            "coverage": round(float(mask.mean()), 6),
            "bbox": _bbox(mask),
        })
    areas = np.array([row["areaPx"] for row in rows], dtype=np.float64)
    median_index = int(np.argsort(areas)[len(areas) // 2])
    reference = masks[median_index]
    for row, mask in zip(rows, masks):
        row["iouVsMedian"] = round(float(_iou(reference, mask)), 6)
    mean_area = float(areas.mean())
    spread = float(areas.max() - areas.min())
    std_fraction = float(areas.std() / mean_area) if mean_area > 0 else 0.0
    tolerance = max(1.0, 0.01 * mean_area)
    plateaus = []
    start = 0
    for index in range(1, len(areas) + 1):
        if index == len(areas) or abs(areas[index] - areas[index - 1]) > tolerance:
            length = index - start
            if length >= 2:
                plateaus.append({
                    "startThreshold": rows[start]["threshold"],
                    "endThreshold": rows[index - 1]["threshold"],
                    "length": length,
                    "meanAreaPx": round(float(areas[start:index].mean()), 3),
                })
            start = index
    return {
        "source": _side(entry, cached),
        "mode": mode,
        "background": {"rgb": background, "source": "argument" if supplied is not None else "border-median"},
        "rows": rows,
        "stability": {
            "areaMin": int(areas.min()),
            "areaMax": int(areas.max()),
            "areaRange": int(spread),
            "areaMean": round(mean_area, 3),
            "areaStdFraction": round(std_fraction, 6),
            "plateauTolerancePx": round(tolerance, 3),
            "plateaus": plateaus,
            "longestPlateau": max(plateaus, key=lambda item: item["length"]) if plateaus else None,
            "medianThreshold": rows[median_index]["threshold"],
        },
        "unit": "px",
        "analysis": entry["analysis"],
        "convention": dict(CONVENTIONS),
        "notes": [
            "this op reports stability only -- it never decides that a mask is correct",
            "iouVsMedian compares each mask against the mask at the median-area threshold",
        ],
    }


# ---------------------------------------------------------------------------
# qc_metrics
# ---------------------------------------------------------------------------


@registry.register(
    "qc",
    "metrics",
    kind="read",
    args=["a", "b", "path", "analysisMax", "threshold", "background", "maskThreshold"],
    help="The metric bundle for one pair (a+b) or one image (path), each metric carrying its unit and an explicit definition; never a combined score",
)
def qc_metrics(args):
    np, _, _, _ = _imaging()
    max_side = _analysis_max(args)
    if args.get("path") is not None and args.get("a") is None and args.get("b") is None:
        path = _need_path(args, "path")
        entry, cached = _decode(path, max_side)
        threshold = _number(args, "threshold", DEFAULT_THRESHOLD, low=0.0, high=255.0)
        supplied = _color(args.get("background"))
        mask_threshold = _number(args, "maskThreshold", DEFAULT_MASK_THRESHOLD, low=0.0, high=255.0)
        stats = _mask_stats(entry["arr"], supplied, mask_threshold, "background", components=False)
        values = _image_metrics(entry["gray"], stats, threshold)
        return {
            "scope": "image",
            "source": _side(entry, cached),
            "metrics": _metric_rows(values, IMAGE_DEFINITIONS),
            "mask": {"coverage": stats["coverage"], "areaPx": stats["areaPx"], "bbox": stats["bbox"]},
            "threshold": threshold,
            "maskThreshold": mask_threshold,
            "convention": dict(CONVENTIONS),
            "notes": ["single-image metrics only; pass a and b for the pair bundle"],
        }
    if args.get("a") is None or args.get("b") is None:
        raise OpsError(
            "MISSING",
            "qc_metrics needs either path=<image> or both a=<image> and b=<image>",
            hint="pass path for a single-image bundle, or a and b for a pair bundle",
        )
    entry_a, entry_b, cached_a, cached_b = _decode_pair(args)
    threshold = _number(args, "threshold", DEFAULT_THRESHOLD, low=0.0, high=255.0)
    supplied = _color(args.get("background"))
    mask_threshold = _number(args, "maskThreshold", DEFAULT_MASK_THRESHOLD, low=0.0, high=255.0)
    bundle = _pair_metrics(entry_a["gray"], entry_b["gray"], threshold)
    background = supplied if supplied is not None else entry_a["background"]
    stats_a = _mask_stats(entry_a["arr"], background, mask_threshold, "background", components=False)
    stats_b = _mask_stats(entry_b["arr"], background, mask_threshold, "background", components=False)
    mask_iou = _iou(stats_a["mask"], stats_b["mask"])
    definitions = dict(PAIR_DEFINITIONS)
    definitions["maskIoU"] = "IoU of the foreground masks of a and b under the same background colour and maskThreshold"
    definitions["coverageDelta"] = "|coverage(a) - coverage(b)| of those foreground masks"
    values = dict(bundle["metrics"])
    values["maskIoU"] = round(float(mask_iou), 6)
    values["coverageDelta"] = round(abs(stats_a["coverage"] - stats_b["coverage"]), 6)
    return {
        "scope": "pair",
        "a": _side(entry_a, cached_a),
        "b": _side(entry_b, cached_b),
        "identical": bool(
            (not entry_a["analysis"]["approx"])
            and (not entry_b["analysis"]["approx"])
            and _pixels_equal(entry_a["arr"], entry_b["arr"])
        ),
        "metrics": _metric_rows(values, definitions),
        "ssimMeta": bundle["ssimMeta"],
        "background": {"rgb": background, "source": "argument" if supplied is not None else "a.border-median"},
        "maskThreshold": mask_threshold,
        "threshold": threshold,
        "convention": dict(CONVENTIONS),
        "notes": ["every row carries its own definition; there is deliberately no aggregate score row"],
    }


# ---------------------------------------------------------------------------
# qc_profile / qc_profile_diff
# ---------------------------------------------------------------------------


def _profile_values(gray, axis, bands, mask=None):
    np, _, _, _ = _imaging()
    height, width = gray.shape
    if axis == "row":
        return [round(float(value), 6) for value in gray.mean(axis=1)], None, {"axis": "row", "count": int(height)}
    if axis == "column":
        return [round(float(value), 6) for value in gray.mean(axis=0)], None, {"axis": "column", "count": int(width)}
    if axis != "bands":
        raise OpsError("BAD_ARGS", "'axis' must be row | column | bands, got %r" % (axis,))
    count = max(1, min(int(bands), width))
    edges = [int(round(index * width / float(count))) for index in range(count + 1)]
    values = []
    coverage = []
    for index in range(count):
        left = edges[index]
        right = max(left + 1, edges[index + 1])
        values.append(round(float(gray[:, left:right].mean()), 6))
        if mask is not None:
            coverage.append(round(float(mask[:, left:right].mean()), 6))
    return values, coverage, {"axis": "bands", "count": count, "bandEdges": edges}


@registry.register(
    "qc",
    "profile",
    kind="read",
    args=["path", "axis", "bands", "analysisMax"],
    help="1-D luminance profile of one image: per-row means (axis=row), per-column means (axis=column) or per-band means with foreground coverage (axis=bands)",
)
def qc_profile(args):
    axis = args.get("axis") or "row"
    if not isinstance(axis, str):
        raise OpsError("BAD_ARGS", "'axis' must be a string, got %r" % (axis,))
    axis = axis.strip().lower()
    bands = _int(args, "bands", 16, low=1, high=256)
    path = _need_path(args, "path")
    entry, cached = _decode(path, _analysis_max(args))
    mask = _foreground_mask(entry["arr"], entry["background"], DEFAULT_MASK_THRESHOLD, "background").astype(bool)
    values, coverage, meta = _profile_values(entry["gray"], axis, bands, mask)
    return {
        "source": _side(entry, cached),
        "axis": axis,
        "values": values,
        "coverage": coverage,
        "meta": meta,
        "min": min(values) if values else None,
        "max": max(values) if values else None,
        "mean": round(sum(values) / float(len(values)), 6) if values else None,
        "unit": "levels",
        "analysis": entry["analysis"],
        "notes": [
            "values are mean luminance per row/column/band on the analysis grid",
        ] + (
            ["'bands' only applies to axis='bands'; it was ignored for axis=%r" % axis]
            if ("bands" in args and axis != "bands") else []
        ),
    }


@registry.register(
    "qc",
    "profile_diff",
    kind="read",
    args=["a", "b", "axis", "bands", "analysisMax"],
    help="1-D profiles of a and b on the same axis, plus their element-wise difference (diff = b - a) with absMax/argAbsMax/rms",
)
def qc_profile_diff(args):
    np, _, _, _ = _imaging()
    axis = args.get("axis") or "row"
    if not isinstance(axis, str):
        raise OpsError("BAD_ARGS", "'axis' must be a string, got %r" % (axis,))
    axis = axis.strip().lower()
    bands = _int(args, "bands", 16, low=1, high=256)
    entry_a, entry_b, cached_a, cached_b = _decode_pair(args)
    values_a, _, meta = _profile_values(entry_a["gray"], axis, bands)
    values_b, _, _ = _profile_values(entry_b["gray"], axis, bands)
    if len(values_a) != len(values_b):
        raise OpsError(
            "SIZE_MISMATCH",
            "profiles have different lengths (%d vs %d) on axis=%s" % (len(values_a), len(values_b), axis),
            hint="a and b must share a resolution on the analysis grid",
        )
    array = np.asarray(values_b, dtype=np.float64) - np.asarray(values_a, dtype=np.float64)
    index = int(np.argmax(np.abs(array))) if array.size else 0
    return {
        "a": _side(entry_a, cached_a),
        "b": _side(entry_b, cached_b),
        "axis": axis,
        "aValues": values_a,
        "bValues": values_b,
        "diff": [round(float(value), 6) for value in array],
        "absMax": round(float(np.abs(array).max()), 6) if array.size else 0.0,
        "argAbsMax": index,
        "rms": round(float(np.sqrt((array ** 2).mean())), 6) if array.size else 0.0,
        "identical": bool(np.all(array == 0.0)),
        "meta": meta,
        "unit": "levels",
        "notes": ["diff = b - a per row/column/band; argAbsMax indexes that axis"],
    }


# ---------------------------------------------------------------------------
# qc_robustness_check
# ---------------------------------------------------------------------------


KINDS = ("blur", "noise", "scale", "shift")


@registry.register(
    "qc",
    "robustness_check",
    kind="read",
    args=[
        "a", "b", "perturbations", "amount", "seed", "analysisMax", "threshold",
    ],
    help="Perturb b (blur/noise/scale/shift, seeded) and re-run the metric bundle, reporting how far each number moves -- a stability statement with no pass/fail verdict",
)
def qc_robustness_check(args):
    np, Image, _, _ = _imaging()
    raw = args.get("perturbations")
    kinds = list(KINDS)
    if raw is not None:
        if not isinstance(raw, (list, tuple)) or not raw:
            raise OpsError("BAD_ARGS", "'perturbations' must be a non-empty list of %r, got %r" % (KINDS, raw))
        kinds = []
        for item in raw:
            if not isinstance(item, str) or item.strip().lower() not in KINDS:
                raise OpsError("BAD_ARGS", "unknown perturbation %r; allowed: %s" % (item, ", ".join(KINDS)))
            kinds.append(item.strip().lower())
    amount = _number(args, "amount", 1.0, low=0.0, high=20.0)
    seed = _int(args, "seed", 12345, low=0, high=2 ** 31 - 1)
    threshold = _number(args, "threshold", DEFAULT_THRESHOLD, low=0.0, high=255.0)
    entry_a, entry_b, cached_a, cached_b = _decode_pair(args)
    baseline = _pair_metrics(entry_a["gray"], entry_b["gray"], threshold)

    rng = np.random.default_rng(seed)
    runs = []
    for kind in kinds:
        params, perturbed = _perturb(entry_b["arr"], kind, amount, rng, Image)
        gray = _gray(perturbed)
        metrics = _pair_metrics(entry_a["gray"], gray, threshold)
        delta = {}
        for name, value in metrics["metrics"].items():
            previous = baseline["metrics"].get(name)
            delta[name] = None if (value is None or previous is None) else round(float(value) - float(previous), 6)
        runs.append({
            "kind": kind,
            "params": params,
            "metrics": metrics["metrics"],
            "delta": delta,
        })
    spread = {}
    for name in baseline["metrics"]:
        values = [baseline["metrics"][name]] + [run["metrics"][name] for run in runs]
        values = [float(value) for value in values if value is not None]
        spread[name] = round(max(values) - min(values), 6) if values else None
    biggest = max(
        (name for name in spread if spread[name] is not None),
        key=lambda name: spread[name],
        default=None,
    )
    statement = (
        "under %d seeded perturbation(s) at amount=%s the largest movement is %s (%s); "
        "this is a stability observation, not a pass/fail verdict"
        % (len(runs), amount, biggest, spread.get(biggest))
        if biggest
        else "no comparable metric moved under the requested perturbations"
    )
    return {
        "a": _side(entry_a, cached_a),
        "b": _side(entry_b, cached_b),
        "baseline": baseline["metrics"],
        "runs": runs,
        "spread": spread,
        "largestMovement": biggest,
        "statement": statement,
        "seed": seed,
        "amount": amount,
        "metricDefinitions": dict(PAIR_DEFINITIONS),
        "threshold": threshold,
        "notes": [
            "perturbations are applied to b only, deterministically from 'seed'",
            "no verdict field is emitted on purpose; compare 'spread' against your own tolerance",
        ],
    }


def _perturb(arr, kind, amount, rng, Image):
    np, _, _, _ = _imaging()
    height, width = arr.shape[:2]
    if kind == "blur":
        from PIL import ImageFilter

        radius = max(0.0, 0.6 * amount)
        image = Image.fromarray(arr, "RGBA")
        blurred = image.filter(ImageFilter.GaussianBlur(radius))
        out = np.asarray(blurred, dtype=np.uint8).copy()
        image.close()
        blurred.close()
        return {"radiusPx": round(radius, 4)}, out
    if kind == "noise":
        sigma = 8.0 * amount
        noise = rng.normal(0.0, sigma, size=(height, width, 1))
        out = np.clip(arr[:, :, :3].astype(np.float64) + noise, 0, 255).astype(np.uint8)
        out = np.dstack([out, arr[:, :, 3]])
        return {"sigma": round(sigma, 4), "channels": "rgb"}, out
    if kind == "scale":
        factor = 1.0 + 0.02 * amount
        small = (max(1, int(round(width / factor))), max(1, int(round(height / factor))))
        image = Image.fromarray(arr, "RGBA")
        down = image.resize(small, _resample(Image, "BILINEAR"))
        back = down.resize((width, height), _resample(Image, "BILINEAR"))
        out = np.asarray(back, dtype=np.uint8).copy()
        image.close()
        down.close()
        back.close()
        return {"factor": round(factor, 4), "intermediate": {"w": small[0], "h": small[1]}, "resample": "bilinear"}, out
    if kind == "shift":
        dx = int(round(amount))
        dy = 0
        out = np.zeros_like(arr)
        for channel in range(arr.shape[2]):
            out[:, :, channel] = _shift(arr[:, :, channel], dx, dy)
        return {"dx": dx, "dy": dy, "fill": 0}, out
    raise OpsError("NOT_IMPLEMENTED", "perturbation %r is not implemented" % (kind,), hint="allowed: %s" % ", ".join(KINDS))


# ---------------------------------------------------------------------------
# qc_self_check
# ---------------------------------------------------------------------------


@registry.register(
    "qc",
    "self_check",
    kind="read",
    args=[],
    help="Fixture-based self check over the qc primitives (ssim/diff/shift/rotation/mask/profile/crop); every case reports expected vs observed",
)
def qc_self_check(args):
    np, Image, ImageDraw, _ = _imaging()
    scratch = _scratch_dir("qc-self-check-")
    cases = []
    problems = {}

    def case(name, expected, observed, ok=None):
        passed = bool(observed == expected) if ok is None else bool(ok)
        cases.append({"name": name, "ok": passed, "expected": expected, "observed": observed})

    try:
        canvas_size = (200, 150)
        background = (255, 255, 255)
        rect = (60, 45, 139, 104)
        plain = Image.new("RGB", canvas_size, background)
        blocked = plain.copy()
        ImageDraw.Draw(blocked).rectangle(rect, fill=(30, 30, 30))
        plain_path = os.path.join(scratch, "plain.png")
        rect_path = os.path.join(scratch, "rect.png")
        plain.save(plain_path)
        blocked.save(rect_path)

        gray_plain = _gray(_open_rgba(plain_path))
        gray_rect = _gray(_open_rgba(rect_path))
        ssim_same, meta = _ssim(gray_rect, gray_rect)
        case("ssim-identical", 1.0, round(float(ssim_same), 6), ok=abs(ssim_same - 1.0) < 1e-9)
        bundle = _pair_metrics(gray_rect, gray_rect, DEFAULT_THRESHOLD)
        case("diff-identical", 0.0, bundle["metrics"]["meanAbsDiff"])
        case("psnr-identical-is-null", None, bundle["metrics"]["psnr"])
        ssim_ab, _ = _ssim(gray_rect, gray_plain)
        ssim_ba, _ = _ssim(gray_plain, gray_rect)
        case("ssim-symmetric", round(ssim_ab, 9), round(ssim_ba, 9))

        stats_rect = _mask_stats(_open_rgba(rect_path), None, DEFAULT_MASK_THRESHOLD, "background")
        case("mask-area", 4800, stats_rect["areaPx"])
        case("mask-bbox", {"x": 60, "y": 45, "w": 80, "h": 60}, stats_rect["bbox"])
        case("mask-coverage", 0.16, stats_rect["coverage"])

        moved = plain.copy()
        ImageDraw.Draw(moved).rectangle((66, 45, 145, 104), fill=(30, 30, 30))
        moved_path = os.path.join(scratch, "moved.png")
        moved.save(moved_path)
        stats_moved = _mask_stats(_open_rgba(moved_path), None, DEFAULT_MASK_THRESHOLD, "background")
        best, evaluated = _best_shift(stats_rect["mask"], stats_moved["mask"], 12, 1)
        case("shift-recovered-dx", -6, best["dx"])
        case("shift-recovered-dy", 0, best["dy"])
        case("shift-iou", 1.0, best["iou"], ok=best["iou"] >= 0.999)
        case("shift-candidates", 625, evaluated)

        bar = Image.new("RGB", canvas_size, background)
        ImageDraw.Draw(bar).rectangle((60, 70, 140, 80), fill=(30, 30, 30))
        bar_path = os.path.join(scratch, "bar.png")
        bar.save(bar_path)
        stats_bar = _mask_stats(_open_rgba(bar_path), None, DEFAULT_MASK_THRESHOLD, "background", components=False)
        rotated_image = Image.fromarray((stats_bar["mask"].astype(np.uint8) * 255), "L").rotate(5.0, _resample(Image, "NEAREST"), expand=False)
        rotated_path = os.path.join(scratch, "bar-rot.png")
        rotated_image.save(rotated_path)
        rotated_image.close()
        stats_rot = _mask_stats(_open_rgba(rotated_path), None, DEFAULT_MASK_THRESHOLD, "background", components=False)
        angles = [round(-8.0 + index * 1.0, 4) for index in range(17)]
        rot_best, _, _ = _best_rotation(stats_bar["mask"], stats_rot["mask"], angles, 2, 1, Image)
        case("rotate-recovered", -5.0, rot_best["angleDeg"], ok=abs(rot_best["angleDeg"] + 5.0) <= 1.0)
        case("rotate-iou", 0.9, rot_best["iou"], ok=rot_best["iou"] >= 0.9)

        values, coverage, meta_profile = _profile_values(gray_rect, "bands", 4, stats_rect["mask"])
        case("profile-band-count", 4, len(values))
        case("profile-band-coverage-length", 4, len(coverage))
        same = np.asarray(values, dtype=np.float64) - np.asarray(values, dtype=np.float64)
        case("profile-diff-zero-identical", 0.0, round(float(np.abs(same).max()), 6))
        plain_values, _, _ = _profile_values(gray_plain, "bands", 4)
        shifted = np.asarray(plain_values, dtype=np.float64) - np.asarray(values, dtype=np.float64)
        case("profile-diff-detects-change", True, bool(np.abs(shifted).max() > 1.0))

        cropped = os.path.join(scratch, "crop.png")
        box = stats_rect["bbox"]
        source_arr = _open_rgba(rect_path)
        _write_png(cropped, source_arr[box["y"]:box["y"] + box["h"], box["x"]:box["x"] + box["w"]])
        with Image.open(cropped) as handle:
            crop_size = {"w": int(handle.size[0]), "h": int(handle.size[1])}
        case("crop-size", {"w": 80, "h": 60}, crop_size)

        case("otsu-splits-bimodal", True, bool(_otsu(np.concatenate([np.zeros(500), np.full(500, 200.0)])) > 20.0))
        case("histogram-identical", 1.0, round(_histogram_intersection(gray_rect, gray_rect), 6))
        case("shift-fill-is-zero", 0.0, float(_shift(gray_rect, 5, 3)[0:3, :].sum()))
    except OpsError as exc:
        problems["opsError"] = {"code": exc.code, "message": exc.message}
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    return {
        "ok": bool(cases) and all(item["ok"] for item in cases) and not problems,
        "cases": cases,
        "caseCount": len(cases),
        "failed": [item["name"] for item in cases if not item["ok"]],
        "problems": problems,
        "fixture": {"size": {"w": 200, "h": 150}, "rect": [60, 45, 139, 104], "bar": [60, 70, 140, 80]},
        "imaging": {"numpy": getattr(np, "__version__", "unknown"), "pillow": _pillow_version()},
        "notes": [
            "fixtures are generated with Pillow into a temp dir and removed afterwards",
            "these cases prove the primitives, not the presence of a defect in your own renders",
        ],
    }


def _pillow_version():
    try:
        import PIL

        return getattr(PIL, "__version__", "unknown")
    except Exception:  # noqa: BLE001
        return "unknown"


def _write_png(path, arr):
    np, Image, _, _ = _imaging()
    mode = "RGBA" if arr.shape[2] == 4 else "RGB"
    image = Image.fromarray(arr, mode)
    try:
        image.save(path, format="PNG")
    except Exception as exc:  # noqa: BLE001
        raise OpsError("NO_STORE", "cannot write %s: %s" % (path, exc), path=path)
    finally:
        image.close()
    return path


def _scratch_dir(prefix):
    try:
        return tempfile.mkdtemp(prefix=prefix)
    except OSError as exc:
        raise OpsError(
            "NO_SCRATCH",
            "cannot create a scratch directory: %s" % (exc,),
            hint="set TMPDIR/TEMP to a writable directory; qc_self_check needs a temp dir for its fixtures",
        )


# ---------------------------------------------------------------------------
# qc_crop
# ---------------------------------------------------------------------------


@registry.register(
    "qc",
    "crop",
    kind="write",
    args=[
        "path", "x", "y", "w", "h", "box", "toMask", "pad", "maskThreshold", "background",
        "mode", "out",
    ],
    help="Crop to an explicit x/y/w/h box (or box=[x,y,w,h]) or to the foreground-mask bounds (toMask=true, optional pad) and write a PNG",
)
def qc_crop(args):
    np, _, _, _ = _imaging()
    path = _need_path(args, "path")
    out = _out_path(args, source=path, required=True)
    arr = _open_rgba(path)
    height, width = arr.shape[:2]
    box = args.get("box")
    to_mask = _flag(args, "toMask", False)
    pad = _int(args, "pad", 0, low=0, high=4096)
    mode = args.get("mode") or "background"
    if not isinstance(mode, str):
        raise OpsError("BAD_ARGS", "'mode' must be a string, got %r" % (mode,))

    if box is not None:
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            raise OpsError("BAD_ARGS", "'box' must be [x, y, w, h], got %r" % (box,))
        try:
            x, y, w, h = [int(round(float(item))) for item in box]
        except (TypeError, ValueError):
            raise OpsError("BAD_ARGS", "'box' must be 4 integers, got %r" % (box,))
    elif to_mask:
        threshold = _number(args, "maskThreshold", DEFAULT_MASK_THRESHOLD, low=0.0, high=255.0)
        supplied = _color(args.get("background"))
        stats = _mask_stats(arr, supplied, threshold, mode, components=False)
        bounds = stats["bbox"]
        if not bounds:
            raise OpsError(
                "OUT_OF_BOUNDS",
                "the foreground mask is empty, so there is nothing to crop to",
                hint="lower maskThreshold, pass an explicit background colour, or crop with x/y/w/h instead",
            )
        x = max(0, bounds["x"] - pad)
        y = max(0, bounds["y"] - pad)
        w = min(width - x, bounds["w"] + 2 * pad)
        h = min(height - y, bounds["h"] + 2 * pad)
    else:
        x = _int(args, "x")
        y = _int(args, "y")
        w = _int(args, "w")
        h = _int(args, "h")
        if None in (x, y, w, h):
            raise OpsError(
                "MISSING",
                "qc_crop needs box=[x,y,w,h], x/y/w/h, or toMask=true",
                hint="pass toMask=true to crop to the foreground bounds, or an explicit box",
            )

    if x < 0 or y < 0 or w <= 0 or h <= 0:
        raise OpsError("OUT_OF_BOUNDS", "crop box must have x,y >= 0 and w,h > 0, got x=%s y=%s w=%s h=%s" % (x, y, w, h))
    if x + w > width or y + h > height:
        raise OpsError(
            "OUT_OF_BOUNDS",
            "crop box %dx%d at (%d,%d) exceeds the %dx%d source" % (w, h, x, y, width, height),
            hint="clamp the box to the image, or use toMask=true which always stays inside",
        )
    patch = arr[y:y + h, x:x + w]
    _write_png(out, patch)
    return {
        "source": {"path": path, "size": {"w": int(width), "h": int(height)}},
        "out": out,
        "box": {"x": int(x), "y": int(y), "w": int(w), "h": int(h)},
        "size": {"w": int(w), "h": int(h)},
        "mode": "mask" if (box is None and to_mask) else "bbox",
        "pad": pad if (box is None and to_mask) else 0,
        "unit": "px",
        "scale": None,
        "exact": True,
        "analysis": {"maxSide": 0, "approx": False, "scaleFactor": 1.0},
        "notes": ["qc_crop always works at full source resolution, so box/bbox coordinates are exact source pixels"],
    }


# ---------------------------------------------------------------------------
# qc_help
# ---------------------------------------------------------------------------


@registry.register(
    "qc",
    "help",
    kind="read",
    args=[],
    help="Per-op usage for the whole qc family, the exact metric definitions, the sign conventions and the explicit non-goals",
)
def qc_help(args):
    operations = [
        ("qc_load", '{"path": "a.png"} or {"paths": ["a.png", "b.png"]}', "format/mode/size/bytes/hasAlpha/frames/aspect per image; warms the decode cache"),
        ("qc_compare_basic", '{"a": "a.png", "b": "b.png"}', "global metrics only; no alignment, no masks"),
        ("qc_compare", '{"a": "a.png", "b": "b.png", "align": true, "grid": 3}', "global metrics + integer alignment + maskIoU + subject/background/tile breakdown"),
        ("qc_compare_auto", '{"a": "a.png", "b": "b.png"}', "same as qc_compare but background is derived per side and alignment is always searched"),
        ("qc_align_iou", '{"a": "a.png", "b": "b.png", "radius": 16, "step": 1}', "best integer dx/dy applied to b by mask IoU, plus the baseline IoU"),
        ("qc_align_rotate", '{"a": "a.png", "b": "b.png", "angleRange": 10, "angleStep": 1}', "best angleDeg (CCW, applied to b) x shift, plus the per-angle curve"),
        ("qc_mask", '{"path": "a.png", "mode": "background", "threshold": 24, "out": "mask.png"}', "foreground mask stats; writes a white-on-black PNG only when out is given"),
        ("qc_mask_auto", '{"path": "a.png"}', "Otsu threshold on the background-distance map, with the reason it was chosen"),
        ("qc_mask_sweep", '{"path": "a.png", "min": 8, "max": 64, "steps": 8}', "area/coverage per threshold plus stability (range, std fraction, plateaus)"),
        ("qc_metrics", '{"a": "a.png", "b": "b.png"} or {"path": "a.png"}', "the metric bundle with unit + definition on every row"),
        ("qc_profile", '{"path": "a.png", "axis": "row"}', "1-D luminance profile: row | column | bands"),
        ("qc_profile_diff", '{"a": "a.png", "b": "b.png", "axis": "bands", "bands": 16}', "profile difference diff = b - a with absMax/argAbsMax/rms"),
        ("qc_robustness_check", '{"a": "a.png", "b": "b.png", "perturbations": ["blur", "noise"]}', "how far each metric moves under seeded perturbations; no verdict"),
        ("qc_self_check", "{}", "fixture-based self check of the qc primitives"),
        ("qc_crop", '{"path": "a.png", "toMask": true, "pad": 4, "out": "crop.png"}', "crop to a box or to the mask bounds and write a PNG"),
        ("qc_help", "{}", "this text"),
    ]
    lines = [
        "qc family -- visual regression over two renders or one image, offline and bpy-free.",
        "",
        "Every op returns numbers with their definition; no op returns a combined 'score'.",
        "",
        "USAGE (JSON args for op=\"<name>\")",
    ]
    for name, usage, summary in operations:
        lines.append("  %-22s %s" % (name, summary))
        lines.append("  %-22s args: %s" % ("", usage))
    lines.extend([
        "",
        "SIGN CONVENTIONS",
    ])
    for key, text in CONVENTIONS.items():
        lines.append("  %-10s %s" % (key, text))
    lines.extend(["", "METRIC DEFINITIONS (pair)"])
    for key, text in PAIR_DEFINITIONS.items():
        lines.append("  %-22s %s" % (key, text))
    lines.extend(["", "METRIC DEFINITIONS (single image)"])
    for key, text in IMAGE_DEFINITIONS.items():
        lines.append("  %-22s %s" % (key, text))
    lines.extend(["", "MASK MODES"])
    lines.extend([
        "  background   max per-channel RGB distance to the border-median background > threshold (default)",
        "  flood_fill   real PIL flood fill from the four borders (tolerance=threshold), inverted; needs a marker colour absent from the image",
        "  threshold    absolute luminance cut: luminance > threshold (pass e.g. 128, it is NOT the same scale as background distance)",
    ])
    lines.extend(["", "APPROXIMATIONS (always reported in the result)"])
    lines.extend([
        "  - analysis downscale to analysisMax (default %d, cap %d): analysis.scaleFactor and analysis.approx" % (DEFAULT_ANALYSIS_MAX, MAX_ANALYSIS_MAX),
        "  - SSIM is blockwise 8x8 on luma with the tail cropped (ssimMeta.cropped), not a Gaussian window",
        "  - background is a border median, so an image whose subject touches the border skews it (maskCoverage and maskBbox expose that)",
        "  - shifts are integer pixels; rotations are NEAREST-resampled and quantised by angleStep",
        "  - components are not labelled above %d foreground pixels (componentsSkipped says so)" % COMPONENT_AREA_LIMIT,
    ])
    lines.extend(["", "DELIBERATELY NOT IMPLEMENTED"])
    for item in NOT_IMPLEMENTED_LIST:
        lines.append("  - %s" % item)
    lines.extend([
        "  - qc_render_* belongs to another batch and is not implemented here",
        "",
        "RELATED: op=\"visualreport_report\" assembles these numbers into a report file;",
        "op=\"montage_montage\" tiles crops into a contact sheet.",
    ])
    return {"text": "\n".join(lines)}
