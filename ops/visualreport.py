"""Visual report family (``visualreport_*``) -- offline, bpy-free.

Assembles the numbers produced by the ``qc`` family (and the defect crops that
explain them) into one artefact on disk: a JSON body plus, optionally, the same
body rendered as Markdown or HTML.

The report is deliberately explicit about *what it used*: ``result["used"]``
lists every image path with its role and size and every metric with its
definition.  There is no combined score, and a format that cannot be produced
honestly (``pdf``) raises ``OpsError("NOT_IMPLEMENTED", ...)`` instead of
writing a fake file.

NumPy/Pillow are imported lazily through :func:`ops.qc._imaging`, so this module
still imports on a python without either installed.
"""

import html
import json
import os

from . import registry
from ._util import state_dir, stamp
from .errors import OpsError
from .qc import (
    CONVENTIONS,
    PAIR_DEFINITIONS,
    _analysis_max,
    _color,
    _decode,
    _flag,
    _gray,
    _image_info,
    _int,
    _iou,
    _mask_stats,
    _need_path,
    _number,
    _open_rgba,
    _out_path,
    _pair_metrics,
    _scratch_dir,
    _sobel,
    _edge_mask,
    _side,
    _write_png,
)

FORMATS = ("json", "md", "html", "list")
CROP_GRID = 3


def _fmt(args):
    raw = args.get("format")
    if raw is None:
        return "json"
    if not isinstance(raw, str):
        raise OpsError("BAD_ARGS", "'format' must be a string, got %r" % (raw,))
    value = raw.strip().lower()
    if value == "markdown":
        value = "md"
    if value == "pdf":
        raise OpsError(
            "NOT_IMPLEMENTED",
            "format='pdf' is not implemented",
            hint="use format='md' or format='html' and convert outside; this op writes json/md/html only",
        )
    if value not in FORMATS:
        raise OpsError("BAD_ARGS", "'format' must be one of %s, got %r" % (", ".join(FORMATS), raw))
    return value


def _paths(raw, key, required=False):
    if raw is None:
        if required:
            raise OpsError("MISSING", "missing required argument %r" % (key,), hint="pass %s=[<png>, ...]" % key)
        return []
    if isinstance(raw, str):
        return [os.path.abspath(raw.strip())]
    if not isinstance(raw, (list, tuple)):
        raise OpsError("BAD_ARGS", "%r must be a path or a list of paths, got %r" % (key, raw))
    out = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise OpsError("BAD_ARGS", "%r must contain non-empty path strings, got %r" % (key, raw))
        out.append(os.path.abspath(item.strip()))
    return out


def _pairs(args):
    raw = args.get("pairs")
    pairs = []
    if raw is not None:
        if not isinstance(raw, (list, tuple)):
            raise OpsError("BAD_ARGS", "'pairs' must be a list of {a, b} objects, got %r" % (raw,))
        for index, item in enumerate(raw):
            if not isinstance(item, dict):
                raise OpsError("BAD_ARGS", "'pairs[%d]' must be an object with a and b, got %r" % (index, item))
            path_a = item.get("a")
            path_b = item.get("b")
            if not isinstance(path_a, str) or not isinstance(path_b, str):
                raise OpsError("BAD_ARGS", "'pairs[%d]' needs string a and b paths" % index)
            pairs.append({
                "a": os.path.abspath(path_a.strip()),
                "b": os.path.abspath(path_b.strip()),
                "label": item.get("label") or "pair-%d" % (index + 1),
            })
    if args.get("a") is not None and args.get("b") is not None:
        pairs.append({
            "a": _need_path(args, "a"),
            "b": _need_path(args, "b"),
            "label": args.get("label") if isinstance(args.get("label"), str) else "pair-1",
        })
    return pairs


def _stem(path):
    base, ext = os.path.splitext(path)
    if ext.lower() in (".json", ".md", ".markdown", ".html", ".htm"):
        return base
    return path


def _render_markdown(body):
    lines = ["# %s" % body["title"], ""]
    lines.append("Generated %s (visualreport_report)." % body["generatedAt"])
    lines.append("")
    lines.append("## What this report used")
    lines.append("")
    lines.append("| role | path | size | analysis |")
    lines.append("| --- | --- | --- | --- |")
    for item in body["used"]["images"]:
        analysis = item.get("analysis") or {}
        lines.append(
            "| %s | %s | %dx%d | maxSide=%s approx=%s |"
            % (
                item["role"],
                item["path"],
                item["size"]["w"],
                item["size"]["h"],
                analysis.get("maxSide"),
                analysis.get("approx"),
            )
        )
    lines.append("")
    lines.append("| metric | definition |")
    lines.append("| --- | --- |")
    for item in body["used"]["metrics"]:
        lines.append("| %s | %s |" % (item["name"], item["definition"].replace("|", "/")))
    lines.append("")
    for pair in body["pairs"]:
        lines.append("## %s" % pair["label"])
        lines.append("")
        lines.append("- a: `%s`" % pair["a"]["path"])
        lines.append("- b: `%s`" % pair["b"]["path"])
        lines.append("- identical: %s" % pair["identical"])
        lines.append("")
        lines.append("| metric | value |")
        lines.append("| --- | --- |")
        for name, value in pair["metrics"].items():
            lines.append("| %s | %s |" % (name, "null" if value is None else value))
        lines.append("")
        if pair["crops"]:
            lines.append("Defect crops (worst %d tiles by meanAbsDiff):" % len(pair["crops"]))
            lines.append("")
            for crop in pair["crops"]:
                lines.append(
                    "- `%s` box=(%d,%d,%d,%d) meanAbsDiff=%s"
                    % (
                        crop["path"],
                        crop["box"]["x"],
                        crop["box"]["y"],
                        crop["box"]["w"],
                        crop["box"]["h"],
                        crop["meanAbsDiff"],
                    )
                )
            lines.append("")
    if body["notes"]:
        lines.append("## Notes")
        lines.append("")
        for note in body["notes"]:
            lines.append("- %s" % note)
        lines.append("")
    lines.append("## Conventions")
    lines.append("")
    for key, text in CONVENTIONS.items():
        lines.append("- **%s**: %s" % (key, text))
    lines.append("")
    return "\n".join(lines)


def _render_html(body):
    parts = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        "<title>%s</title>" % html.escape(body["title"]),
        "<style>body{font-family:system-ui,sans-serif;margin:2rem;max-width:70rem}"
        "table{border-collapse:collapse;margin:.5rem 0 1.5rem}"
        "th,td{border:1px solid #ccc;padding:.25rem .5rem;font-size:.9rem;text-align:left}"
        "code{background:#f4f4f4;padding:0 .2rem}</style>",
        "</head><body>",
        "<h1>%s</h1>" % html.escape(body["title"]),
        "<p>Generated %s (visualreport_report).</p>" % html.escape(body["generatedAt"]),
        "<h2>What this report used</h2>",
        "<table><tr><th>role</th><th>path</th><th>size</th><th>analysis</th></tr>",
    ]
    for item in body["used"]["images"]:
        analysis = item.get("analysis") or {}
        parts.append(
            "<tr><td>%s</td><td><code>%s</code></td><td>%dx%d</td><td>maxSide=%s approx=%s</td></tr>"
            % (
                html.escape(item["role"]),
                html.escape(item["path"]),
                item["size"]["w"],
                item["size"]["h"],
                analysis.get("maxSide"),
                analysis.get("approx"),
            )
        )
    parts.append("</table>")
    parts.append("<table><tr><th>metric</th><th>definition</th></tr>")
    for item in body["used"]["metrics"]:
        parts.append("<tr><td>%s</td><td>%s</td></tr>" % (html.escape(item["name"]), html.escape(item["definition"])))
    parts.append("</table>")
    for pair in body["pairs"]:
        parts.append("<h2>%s</h2>" % html.escape(pair["label"]))
        parts.append("<p>a: <code>%s</code><br>b: <code>%s</code><br>identical: %s</p>"
                     % (html.escape(pair["a"]["path"]), html.escape(pair["b"]["path"]), pair["identical"]))
        parts.append("<table><tr><th>metric</th><th>value</th></tr>")
        for name, value in pair["metrics"].items():
            parts.append("<tr><td>%s</td><td>%s</td></tr>" % (html.escape(name), "null" if value is None else value))
        parts.append("</table>")
        if pair["crops"]:
            parts.append("<ul>")
            for crop in pair["crops"]:
                parts.append(
                    "<li><code>%s</code> box=(%d,%d,%d,%d) meanAbsDiff=%s</li>"
                    % (
                        html.escape(crop["path"]),
                        crop["box"]["x"],
                        crop["box"]["y"],
                        crop["box"]["w"],
                        crop["box"]["h"],
                        crop["meanAbsDiff"],
                    )
                )
            parts.append("</ul>")
    if body["notes"]:
        parts.append("<h2>Notes</h2><ul>")
        for note in body["notes"]:
            parts.append("<li>%s</li>" % html.escape(note))
        parts.append("</ul>")
    parts.append("<h2>Conventions</h2><ul>")
    for key, text in CONVENTIONS.items():
        parts.append("<li><strong>%s</strong>: %s</li>" % (html.escape(key), html.escape(text)))
    parts.append("</ul></body></html>")
    return "\n".join(parts)


def _write_text(path, text):
    folder = os.path.dirname(path)
    if folder:
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as exc:
            raise OpsError("NO_STORE", "cannot create %s: %s" % (folder, exc), path=folder)
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.write("\n")
    except OSError as exc:
        raise OpsError("NO_STORE", "cannot write %s: %s" % (path, exc), path=path)
    return path


def _write_json(path, body):
    try:
        text = json.dumps(body, indent=2, sort_keys=False, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise OpsError("BAD_ARGS", "report body is not JSON serialisable: %s" % (exc,))
    return _write_text(path, text)


@registry.register(
    "visualreport",
    "report",
    kind="write",
    args=[
        "out", "title", "label", "a", "b", "pairs", "images", "crops", "grid", "format",
        "threshold", "maskThreshold", "background", "analysisMax", "notes",
    ],
    help="Assemble qc numbers + defect crops into one report on disk (json default, optional md/html); result.used states exactly which images and metrics were used",
)
def visualreport_report(args):
    fmt = _fmt(args)
    title = args.get("title") if isinstance(args.get("title"), str) else "visual report"
    pairs_spec = _pairs(args)
    listed = _paths(args.get("images"), "images")
    if not pairs_spec and not listed:
        raise OpsError(
            "MISSING",
            "visualreport_report needs at least one pair (a+b or pairs=[...]) or one image (images=[...])",
            hint='pass a=<png> b=<png>, or pairs=[{"a": ..., "b": ...}], or images=[...]',
        )
    threshold = _number(args, "threshold", 24.0, low=0.0, high=255.0)
    mask_threshold = _number(args, "maskThreshold", 24.0, low=0.0, high=255.0)
    supplied_background = _color(args.get("background"))
    max_side = _analysis_max(args)
    crop_count = _int(args, "crops", 3, low=0, high=24)
    grid = _int(args, "grid", CROP_GRID, low=1, high=12)

    out_raw = args.get("out")
    if out_raw is None:
        stem = os.path.join(state_dir(), "visualreport", "report-%s" % stamp().replace(":", "").replace("-", ""))
    else:
        if not isinstance(out_raw, str) or not out_raw.strip():
            raise OpsError("BAD_ARGS", "'out' must be a non-empty path string, got %r" % (out_raw,))
        stem = _stem(os.path.abspath(out_raw.strip()))
    if pairs_spec:
        for spec in pairs_spec:
            for key in ("a", "b"):
                source = spec[key]
                if not os.path.isfile(source):
                    raise OpsError("IMAGE_UNREADABLE", "%s does not exist" % (source,), path=source)
    for path in listed:
        if not os.path.isfile(path):
            raise OpsError("IMAGE_UNREADABLE", "%s does not exist" % (path,), path=path)

    used_images = []
    image_infos = []
    for index, path in enumerate(listed):
        info = _image_info(path)
        entry, cached = _decode(path, max_side)
        info["analysis"] = entry["analysis"]
        info["cached"] = cached
        info["role"] = "listed"
        info["listedIndex"] = index
        image_infos.append(info)
        used_images.append({
            "path": path,
            "role": "listed",
            "size": info["size"],
            "analysis": entry["analysis"],
        })

    pairs_out = []
    crop_paths = []
    crops_dir = "%s-crops" % stem
    for index, spec in enumerate(pairs_spec):
        entry_a, cached_a = _decode(spec["a"], max_side)
        entry_b, cached_b = _decode(spec["b"], max_side)
        if entry_a["gray"].shape != entry_b["gray"].shape:
            raise OpsError(
                "SIZE_MISMATCH",
                "%s: analysis grids differ, %dx%d vs %dx%d" % (
                    spec["label"],
                    entry_a["gray"].shape[1], entry_a["gray"].shape[0],
                    entry_b["gray"].shape[1], entry_b["gray"].shape[0],
                ),
                hint="a report compares renders from the same camera and resolution only",
            )
        background = supplied_background if supplied_background is not None else entry_a["background"]
        stats_a = _mask_stats(entry_a["arr"], background, mask_threshold, "background", components=False)
        stats_b = _mask_stats(entry_b["arr"], background, mask_threshold, "background", components=False)
        bundle = _pair_metrics(entry_a["gray"], entry_b["gray"], threshold)
        _, _, mag_a = _sobel(entry_a["gray"])
        _, _, mag_b = _sobel(entry_b["gray"])
        edge_a = _edge_mask(mag_a, threshold)
        edge_b = _edge_mask(mag_b, threshold)
        tiles = _tiles(entry_a["gray"], entry_b["gray"], edge_a, edge_b, grid)
        worst = sorted(tiles, key=lambda item: -item["meanAbsDiff"])[:crop_count] if crop_count else []

        pair_crops = []
        if worst and any(item["meanAbsDiff"] > 0.0 for item in worst):
            source_b = _open_rgba(spec["b"])
            height, width = source_b.shape[:2]
            scale_x = width / float(entry_b["gray"].shape[1])
            scale_y = height / float(entry_b["gray"].shape[0])
            for crop_index, tile in enumerate(worst):
                if tile["meanAbsDiff"] <= 0.0:
                    continue
                box = tile["box"]
                x = max(0, min(width - 1, int(round(box["x"] * scale_x))))
                y = max(0, min(height - 1, int(round(box["y"] * scale_y))))
                w = max(1, min(width - x, int(round(box["w"] * scale_x))))
                h = max(1, min(height - y, int(round(box["h"] * scale_y))))
                folder = os.path.join(crops_dir)
                try:
                    os.makedirs(folder, exist_ok=True)
                except OSError as exc:
                    raise OpsError("NO_STORE", "cannot create %s: %s" % (folder, exc), path=folder)
                crop_path = os.path.join(folder, "%d-rows%d-cols%d.png" % (index + 1, tile["row"], tile["col"]))
                _write_png(crop_path, source_b[y:y + h, x:x + w])
                crop_paths.append(crop_path)
                pair_crops.append({
                    "path": crop_path,
                    "label": "pair%d-row%d-col%d" % (index + 1, tile["row"], tile["col"]),
                    "box": {"x": int(x), "y": int(y), "w": int(w), "h": int(h)},
                    "analysisBox": box,
                    "meanAbsDiff": tile["meanAbsDiff"],
                    "edgeIoU": tile["edgeIoU"],
                    "source": "b",
                    "cropIndex": crop_index + 1,
                })
        pairs_out.append({
            "label": spec["label"],
            "a": _side(entry_a, cached_a),
            "b": _side(entry_b, cached_b),
            "identical": bundle["identical"],
            "metrics": bundle["metrics"],
            "ssimMeta": bundle["ssimMeta"],
            "threshold": threshold,
            "maskThreshold": mask_threshold,
            "background": {"rgb": background, "source": "argument" if supplied_background is not None else "a.border-median"},
            "maskIoU": round(float(_iou(stats_a["mask"], stats_b["mask"])), 6),
            "maskCoverage": {"a": stats_a["coverage"], "b": stats_b["coverage"]},
            "tiles": tiles,
            "crops": pair_crops,
        })
        used_images.append({"path": spec["a"], "role": "%s.a" % spec["label"], "size": entry_a["size"], "analysis": entry_a["analysis"]})
        used_images.append({"path": spec["b"], "role": "%s.b" % spec["label"], "size": entry_b["size"], "analysis": entry_b["analysis"]})

    used_metrics = [{"name": name, "definition": text} for name, text in PAIR_DEFINITIONS.items()]
    used_metrics.append({"name": "maskIoU", "definition": "IoU of the foreground masks of a and b under the same background colour and maskThreshold"})
    used_metrics.append({"name": "maskCoverage", "definition": "fraction of analysis-grid pixels inside the foreground mask, per side"})

    notes = [
        "every number here comes from the qc family's helpers; the report adds no new metric",
        "no combined score is produced on purpose",
        "defect crops come from b and are cut at full source resolution",
    ]
    extra = args.get("notes")
    if extra is not None:
        if not isinstance(extra, (list, tuple)):
            raise OpsError("BAD_ARGS", "'notes' must be a list of strings, got %r" % (extra,))
        for item in extra:
            if not isinstance(item, str):
                raise OpsError("BAD_ARGS", "'notes' must contain strings, got %r" % (extra,))
            notes.append(item)

    body = {
        "title": title,
        "generatedAt": stamp(),
        "op": "visualreport_report",
        "protocol": 1,
        "used": {"images": used_images, "metrics": used_metrics},
        "images": image_infos,
        "pairs": pairs_out,
        "crops": crop_paths,
        "analysis": {"maxSide": max_side, "downscaled": any(item["analysis"]["approx"] for item in used_images)},
        "conventions": dict(CONVENTIONS),
        "notes": notes,
    }

    json_path = _write_json("%s.json" % stem, body)
    written = {"json": json_path}
    primary = json_path
    rendered = None
    if fmt in ("md", "html", "list"):
        rendered = _render_markdown(body) if fmt in ("md", "list") else _render_html(body)
        if fmt == "md" or fmt == "list":
            target = _write_text("%s.md" % stem, _render_markdown(body))
            written["markdown"] = target
            if fmt == "md":
                primary = target
        if fmt == "html":
            target = _write_text("%s.html" % stem, _render_html(body))
            written["html"] = target
            primary = target
        if fmt == "list":
            written["primary"] = "json (format='list' writes json + the rendered markdown sidecar)"
            primary = json_path

    result = {
        "out": primary,
        "written": written,
        "format": fmt,
        "title": title,
        "generatedAt": body["generatedAt"],
        "used": body["used"],
        "pairs": pairs_out,
        "images": image_infos,
        "crops": crop_paths,
        "cropCount": len(crop_paths),
        "analysis": body["analysis"],
        "notes": notes,
    }
    if fmt == "list":
        result["body"] = body
    return result


def _tiles(gray_a, gray_b, edge_a, edge_b, grid):
    import numpy as _np  # noqa: F401 - only to keep the import local, qc owns the real one

    height, width = gray_a.shape
    row_edges = [int(round(index * height / float(grid))) for index in range(grid + 1)]
    col_edges = [int(round(index * width / float(grid))) for index in range(grid + 1)]
    tiles = []
    for row in range(grid):
        for col in range(grid):
            top = row_edges[row]
            bottom = max(row_edges[row] + 1, row_edges[row + 1])
            left = col_edges[col]
            right = max(col_edges[col] + 1, col_edges[col + 1])
            diff = float(_np.abs(gray_b[top:bottom, left:right] - gray_a[top:bottom, left:right]).mean())
            tiles.append({
                "row": row,
                "col": col,
                "box": {"x": left, "y": top, "w": right - left, "h": bottom - top},
                "meanAbsDiff": round(diff, 6),
                "edgeIoU": round(float(_iou(edge_a[top:bottom, left:right], edge_b[top:bottom, left:right])), 6),
            })
    return tiles


@registry.register(
    "visualreport",
    "selftest",
    kind="read",
    args=[],
    help="Build a fixture pair in a temp dir, write a real report with it, and verify the file exists, parses, and carries used.images / used.metrics",
)
def visualreport_selftest(args):
    from .qc import _imaging

    np, Image, ImageDraw, _ = _imaging()
    scratch = _scratch_dir("visualreport-selftest-")
    cases = []

    def case(name, expected, observed, ok=None):
        passed = bool(observed == expected) if ok is None else bool(ok)
        cases.append({"name": name, "ok": passed, "expected": expected, "observed": observed})

    problems = {}
    try:
        plain = Image.new("RGB", (120, 90), (250, 250, 250))
        blocked = plain.copy()
        ImageDraw.Draw(blocked).rectangle((30, 25, 89, 64), fill=(20, 20, 20))
        path_a = os.path.join(scratch, "a.png")
        path_b = os.path.join(scratch, "b.png")
        plain.save(path_a)
        blocked.save(path_b)

        out = os.path.join(scratch, "report.json")
        result = visualreport_report({"a": path_a, "b": path_b, "out": out, "title": "selftest", "format": "md"})
        case("report-json-exists", True, os.path.isfile(result["written"]["json"]))
        case("report-md-exists", True, os.path.isfile(result["written"]["markdown"]))
        with open(result["written"]["json"], "r", encoding="utf-8") as handle:
            parsed = json.load(handle)
        case("report-json-parses", True, isinstance(parsed, dict))
        case("used-images", 2, len(parsed["used"]["images"]))
        case("used-metrics", True, len(parsed["used"]["metrics"]) > 5)
        case("pairs", 1, len(parsed["pairs"]))
        case("identical-false", False, parsed["pairs"][0]["identical"])
        case("crops-written", True, isinstance(parsed["crops"], list))
        different = parsed["pairs"][0]["metrics"]["meanAbsDiff"]
        case("diff-positive", True, bool(different > 0.0))

        pdf_out = os.path.join(scratch, "nope.pdf")
        raised = None
        try:
            visualreport_report({"a": path_a, "b": path_b, "out": pdf_out, "format": "pdf"})
        except OpsError as exc:
            raised = exc.code
        case("pdf-is-not-implemented", "NOT_IMPLEMENTED", raised)
    except OpsError as exc:
        problems["opsError"] = {"code": exc.code, "message": exc.message}
    finally:
        import shutil

        shutil.rmtree(scratch, ignore_errors=True)

    return {
        "ok": bool(cases) and all(item["ok"] for item in cases) and not problems,
        "cases": cases,
        "caseCount": len(cases),
        "failed": [item["name"] for item in cases if not item["ok"]],
        "problems": problems,
        "notes": ["fixtures live in a temp dir that is removed before returning"],
    }


@registry.register(
    "visualreport",
    "help",
    kind="read",
    args=[],
    help="Usage for the visualreport family: what the report body contains, which formats exist, and what is deliberately not implemented",
)
def visualreport_help(args):
    lines = [
        "visualreport family -- turn qc numbers plus defect crops into one artefact on disk.",
        "",
        "USAGE",
        '  visualreport_report {"a": "ref.png", "b": "render.png", "out": "report.json"}',
        '  visualreport_report {"pairs": [{"a": "a1.png", "b": "b1.png", "label": "front"}], "format": "md"}',
        '  visualreport_report {"images": ["ref.png", "render.png"], "out": "list.json", "format": "list"}',
        "  visualreport_selftest {}",
        "  visualreport_help {}",
        "",
        "WHAT THE BODY CONTAINS",
        "  used.images    every path used, with its role (listed | <label>.a | <label>.b), size and analysis grid",
        "  used.metrics   every metric name with its exact definition",
        "  pairs[]        per pair: identical, metrics (ssim/psnr/rmse/mean+max abs diff/edgeIoU/edgeCorrelation/histogram),",
        "                 maskIoU, maskCoverage, the 3x3 tile table and the defect crops",
        "  crops[]        paths of the defect crops cut from b at full source resolution",
        "  analysis       maxSide and whether any image was downscaled",
        "  conventions    shift/rotation/mask/grid sign conventions",
        "",
        "FORMATS",
        "  json   (default) one JSON file at <stem>.json",
        "  md     <stem>.md plus the <stem>.json sidecar",
        "  html   <stem>.html plus the <stem>.json sidecar",
        "  list   the <stem>.json sidecar plus a markdown rendering, with the whole body echoed back in result.body",
        "  <stem> is 'out' with any .json/.md/.html suffix removed; with no out the file lands in",
        "  the plugin state dir under visualreport/.",
        "",
        "NOT IMPLEMENTED (raises NOT_IMPLEMENTED with a hint)",
        "  - format='pdf': convert md/html outside; this op never writes a file it cannot render",
        "  - any new metric: the report only reorganises what the qc family already measured",
        "",
        "NO COMBINED SCORE: read the individual metrics and the tile table.",
    ]
    return {"text": "\n".join(lines)}
