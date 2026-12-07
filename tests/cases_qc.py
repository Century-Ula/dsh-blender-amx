"""Contract-layer cases for the P6.2 QC family set.

Covers the four families landed together -- ``qc`` (16 ops), ``visualreport``
(3), ``face`` (4) and ``montage`` (2) -- with a real functional run on
generated fixtures.  Every image case is skipped, not failed, when this
interpreter has no numpy/Pillow: the contract layer must stay importable on a
bare python, which means the *cases* have to tolerate the same environment.

Nothing here asserts a "quality score": the checks pin down the documented
metric arithmetic (identical -> ssim 1.0 / diff 0.0 / psnr None), the
transform conventions (dx/dy are the shift applied to b; angleDeg is CCW
applied to b), and the exact geometry of a known rectangle fixture.
"""

import os

from qc_support import Skip, call, drop, rect_fixture, scratch_dir, want


def _need_imaging():
    try:
        import numpy  # noqa: F401
        import PIL  # noqa: F401
    except Exception as exc:  # noqa: BLE001 - the environment, not the code
        raise Skip("numpy/Pillow are not importable here: %s" % exc) from exc


def _code(fn, *args, **kwargs):
    """Run fn and return the OpsError code it raises (or None)."""
    try:
        fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - the code under test
        return getattr(exc, "code", type(exc).__name__)
    return None


def _rotated_fixture(tmp, angle, rect=(60, 70, 140, 80), size=(200, 150)):
    """A dark bar, and the same bar rotated by `angle` degrees (positive = CCW)."""
    from PIL import Image, ImageDraw

    source = os.path.join(tmp, "bar.png")
    image = Image.new("RGB", size, (255, 255, 255))
    ImageDraw.Draw(image).rectangle(list(rect), fill=(30, 30, 30))
    image.save(source)
    turned = os.path.join(tmp, "bar-rotated.png")
    image.rotate(angle, resample=Image.BILINEAR, fillcolor=(255, 255, 255)).save(turned)
    image.close()
    return source, turned


def _shifted_rect(tmp, dx):
    """The default rect fixture with its rectangle translated by dx pixels."""
    left, top, right, bottom = 60, 45, 139, 104
    path = rect_fixture(rect=(left + dx, top, right + dx, bottom))
    return path


# --------------------------------------------------------------------------- #
# qc: metrics on a pair
# --------------------------------------------------------------------------- #

def qc_compare_identical():
    _need_imaging()
    path = rect_fixture()
    try:
        result = call("qc_compare", {"a": path, "b": path})
        metrics = result["metrics"]
        want(result["identical"] is True, "an image must compare identical to itself")
        want(abs(metrics["ssim"] - 1.0) <= 1e-6, "ssim should be exactly 1.0, got %r" % (metrics["ssim"],))
        want(metrics["meanAbsDiff"] == 0.0, "meanAbsDiff should be 0.0, got %r" % (metrics["meanAbsDiff"],))
        want(metrics["rmse"] == 0.0, "rmse should be 0.0, got %r" % (metrics["rmse"],))
        want(metrics["psnr"] is None, "psnr must be null on identical input, got %r" % (metrics["psnr"],))
        want(metrics["edgeIoU"] == 1.0, "edgeIoU should be 1.0, got %r" % (metrics["edgeIoU"],))
        want(result["alignment"]["dx"] == 0 and result["alignment"]["dy"] == 0,
             "no shift should be recovered, got %r" % (result["alignment"],))
        want(result["maskIoU"] == 1.0, "maskIoU should be 1.0, got %r" % (result["maskIoU"],))
    finally:
        drop(path)


def qc_compare_has_no_combined_score():
    _need_imaging()
    a = rect_fixture()
    b = _shifted_rect(None, 6)
    try:
        for op in ("qc_compare", "qc_compare_basic", "qc_compare_auto"):
            result = call(op, {"a": a, "b": b})
            names = set()
            if isinstance(result.get("metrics"), dict):
                names |= set(result["metrics"])
            if isinstance(result.get("metrics"), list):
                names |= {item["name"] for item in result["metrics"] if isinstance(item, dict)}
            for key in result:
                want("score" not in key.lower(), "%s must not invent a combined score (key %r)" % (op, key))
            for name in names:
                want("score" not in name.lower(), "%s must not invent a combined score (metric %r)" % (op, name))
            want("ssim" in names, "%s should report ssim, got %r" % (op, sorted(names)))
    finally:
        drop(a)
        drop(b)


def qc_compare_reports_regions_and_alignment():
    _need_imaging()
    a = rect_fixture()
    b = _shifted_rect(None, 6)
    try:
        result = call("qc_compare", {"a": a, "b": b})
        alignment = result["alignment"]
        want(alignment["dx"] == -6, "the shift applied to b should be -6, got %r" % (alignment["dx"],))
        want(alignment["dy"] == 0, "the vertical shift should be 0, got %r" % (alignment["dy"],))
        want(abs(alignment["iou"] - 1.0) <= 1e-6, "the recovered masks should overlap exactly, got %r" % (alignment["iou"],))
        tiles = result["regions"]["tiles"]
        want(tiles["grid"] == {"rows": 3, "cols": 3}, "expected a 3x3 region grid, got %r" % (tiles["grid"],))
        want(len(tiles["tiles"]) == 9, "expected 9 region tiles, got %d" % len(tiles["tiles"]))
        for tile in tiles["tiles"]:
            for key in ("row", "col", "box", "meanAbsDiff", "edgeIoU"):
                want(key in tile, "region tile is missing %r: %r" % (key, tile))
        breakdown = result["regions"]["breakdown"]
        want(breakdown["subject"]["meanAbsDiff"] == 0.0,
             "after alignment the subject must be identical, got %r" % (breakdown["subject"]["meanAbsDiff"],))
    finally:
        drop(a)
        drop(b)


def qc_metrics_documents_every_metric():
    _need_imaging()
    a = rect_fixture()
    b = _shifted_rect(None, 6)
    try:
        pair = call("qc_metrics", {"a": a, "b": b})
        want(pair["scope"] == "pair", "expected scope 'pair', got %r" % (pair["scope"],))
        want(len(pair["metrics"]) >= 8, "expected the documented pair metric bundle, got %d rows" % len(pair["metrics"]))
        for row in pair["metrics"]:
            for key in ("name", "value", "unit", "definition"):
                want(key in row, "metric row is missing %r: %r" % (key, row))
            want(isinstance(row["definition"], str) and len(row["definition"]) > 20,
                 "every metric needs a real definition, got %r" % (row["definition"],))
            want("score" not in row["name"].lower(), "no metric may be a combined score: %r" % (row["name"],))
        single = call("qc_metrics", {"path": a})
        want(single["scope"] == "image", "expected scope 'image' for a single path, got %r" % (single["scope"],))
        names = {row["name"] for row in single["metrics"]}
        for expected in ("mean", "std", "entropy", "coverage", "edgeDensity"):
            want(expected in names, "image metrics should include %r, got %r" % (expected, sorted(names)))
    finally:
        drop(a)
        drop(b)


# --------------------------------------------------------------------------- #
# qc: alignment
# --------------------------------------------------------------------------- #

def qc_align_iou_recovers_known_shift():
    _need_imaging()
    a = rect_fixture()
    b = _shifted_rect(None, 6)
    try:
        result = call("qc_align_iou", {"a": a, "b": b, "radius": 12, "step": 1})
        best = result["best"]
        want(best["dx"] == -6, "best dx should be -6 (applied to b), got %r" % (best["dx"],))
        want(best["dy"] == 0, "best dy should be 0, got %r" % (best["dy"],))
        want(best["iou"] >= 0.99, "IoU at the recovered shift should be >= 0.99, got %r" % (best["iou"],))
        want(result["baseline"]["iou"] < best["iou"],
             "the search must beat the unshifted baseline (%r vs %r)" % (result["baseline"]["iou"], best["iou"]))
        want(result["grid"]["evaluated"] > 1, "the search grid should be reported, got %r" % (result["grid"],))
        want(result["maskArea"]["a"] > 0 and result["maskArea"]["b"] > 0,
             "both mask areas should be positive, got %r" % (result["maskArea"],))
    finally:
        drop(a)
        drop(b)


def qc_align_rotate_recovers_known_angle():
    _need_imaging()
    tmp = scratch_dir("bc-qc-rot-")
    a, b = _rotated_fixture(tmp, 5)
    try:
        result = call("qc_align_rotate", {"a": a, "b": b, "angleRange": 10, "angleStep": 1, "shiftRadius": 2})
        best = result["best"]
        want(abs(best["angleDeg"] + 5.0) <= 1.0,
             "b was rotated +5 CCW, so the correction applied to b should be about -5, got %r" % (best["angleDeg"],))
        want(best["iou"] >= 0.90, "IoU at the recovered angle should be >= 0.90, got %r" % (best["iou"],))
        want(result["baseline"]["iou"] < best["iou"],
             "rotation search must beat the baseline (%r vs %r)" % (result["baseline"]["iou"], best["iou"]))
        want("applied" in result["convention"] or result["convention"], "the sign convention must be reported")
    finally:
        drop(a)
        drop(b)


# --------------------------------------------------------------------------- #
# qc: masks
# --------------------------------------------------------------------------- #

def qc_mask_rect_has_exact_area():
    _need_imaging()
    path = rect_fixture()
    try:
        result = call("qc_mask", {"path": path})
        mask = result["mask"]
        # rect_fixture draws (60,45)-(139,104) inclusive: exactly 80x60 pixels.
        want(mask["areaPx"] == 4800, "expected 4800 foreground pixels, got %r" % (mask["areaPx"],))
        want(mask["bbox"] == {"x": 60, "y": 45, "w": 80, "h": 60},
             "expected bbox (60,45,80,60), got %r" % (mask["bbox"],))
        want(abs(mask["coverage"] - 0.16) <= 1e-6, "expected coverage 0.16, got %r" % (mask["coverage"],))
        want(result["out"] is None, "no 'out' was requested, so nothing should be written, got %r" % (result["out"],))
        want(result["unit"] == "px", "the write op should declare its unit, got %r" % (result["unit"],))
    finally:
        drop(path)


def qc_mask_sweep_reports_stability():
    _need_imaging()
    path = rect_fixture()
    try:
        result = call("qc_mask_sweep", {"path": path, "steps": 5})
        want(len(result["rows"]) == 5, "expected 5 sweep rows, got %d" % len(result["rows"]))
        for row in result["rows"]:
            for key in ("threshold", "areaPx", "coverage", "bbox", "iouVsMedian"):
                want(key in row, "sweep row is missing %r: %r" % (key, row))
        stability = result["stability"]
        want(stability["areaMin"] == stability["areaMax"] == 4800,
             "a flat-colour fixture should give a constant area, got %r..%r"
             % (stability["areaMin"], stability["areaMax"]))
        want(stability["areaStdFraction"] == 0.0,
             "constant area means zero spread, got %r" % (stability["areaStdFraction"],))
        want(stability["plateaus"] and stability["longestPlateau"]["length"] == 5,
             "all five thresholds should sit on one plateau, got %r" % (stability["plateaus"],))
    finally:
        drop(path)


def qc_mask_auto_picks_a_threshold():
    _need_imaging()
    path = rect_fixture()
    try:
        result = call("qc_mask_auto", {"path": path})
        want(isinstance(result["threshold"], (int, float)), "an automatic threshold must be reported")
        want(0.0 <= result["threshold"] <= 255.0, "threshold must be a 0..255 level, got %r" % (result["threshold"],))
        want(isinstance(result.get("method"), str) and result["method"], "the selection method must be named, got %r" % (result.get("method"),))
        want(result["mask"]["areaPx"] == 4800, "Otsu on this fixture should still find 4800 px, got %r" % (result["mask"]["areaPx"],))
        want(result.get("reason") is not None or result.get("notes"), "the choice needs a stated reason")
    finally:
        drop(path)


# --------------------------------------------------------------------------- #
# qc: profiles, robustness, crop, load, self check
# --------------------------------------------------------------------------- #

def qc_profile_diff_is_zero_for_identical():
    _need_imaging()
    path = rect_fixture()
    b = _shifted_rect(None, 6)
    try:
        same = call("qc_profile_diff", {"a": path, "b": path})
        want(same["identical"] is True, "identical profiles should be flagged identical")
        want(same["absMax"] == 0.0, "identical profiles should have absMax 0.0, got %r" % (same["absMax"],))
        want(all(value == 0.0 for value in same["diff"]), "every profile difference should be 0.0")
        moved = call("qc_profile_diff", {"a": path, "b": b, "axis": "column"})
        want(moved["absMax"] > 0.0, "a shifted rectangle must move the column profile, got %r" % (moved["absMax"],))
        want(moved["argAbsMax"] >= 0, "the argmax index must be reported, got %r" % (moved["argAbsMax"],))
    finally:
        drop(path)
        drop(b)


def qc_robustness_check_is_a_statement_not_a_verdict():
    _need_imaging()
    a = rect_fixture()
    b = _shifted_rect(None, 6)
    try:
        result = call("qc_robustness_check", {"a": a, "b": b, "perturbations": ["blur", "noise"], "seed": 7})
        want(isinstance(result["statement"], str) and result["statement"],
             "the op must return a plain-language statement, got %r" % (result.get("statement"),))
        for verdict in ("pass", "fail", "verdict", "ok"):
            want(verdict not in {key.lower() for key in result},
                 "robustness_check must not emit a %r verdict" % (verdict,))
        want(len(result["runs"]) == 2, "expected one run per perturbation, got %d" % len(result["runs"]))
        for run in result["runs"]:
            for key in ("kind", "params", "metrics", "delta"):
                want(key in run, "perturbation run is missing %r: %r" % (key, run))
            want("ssim" in run["metrics"], "every run should re-measure the documented metrics")
        want(result["baseline"]["ssim"] is not None, "the baseline metrics must be reported")
        again = call("qc_robustness_check", {"a": a, "b": b, "perturbations": ["noise"], "seed": 7})
        want(again["runs"][0]["metrics"]["meanAbsDiff"] == result["runs"][1]["metrics"]["meanAbsDiff"],
             "the same seed must reproduce the same perturbation")
    finally:
        drop(a)
        drop(b)


def qc_crop_to_mask_bounds():
    _need_imaging()
    path = rect_fixture()
    tmp = scratch_dir("bc-qc-crop-")
    out = os.path.join(tmp, "crop.png")
    try:
        result = call("qc_crop", {"path": path, "toMask": True, "out": out})
        want(result["mode"] == "mask", "toMask=True should crop to the mask, got %r" % (result["mode"],))
        want(result["size"] == {"w": 80, "h": 60}, "expected an 80x60 crop, got %r" % (result["size"],))
        want(result["box"] == {"x": 60, "y": 45, "w": 80, "h": 60}, "unexpected crop box %r" % (result["box"],))
        want(os.path.isfile(result["out"]), "the crop file should exist at %r" % (result["out"],))
        from PIL import Image

        with Image.open(result["out"]) as image:
            want(image.size == (80, 60), "the written crop is %r, expected (80, 60)" % (image.size,))
    finally:
        drop(path)
        drop(out)


def qc_load_reports_metadata():
    _need_imaging()
    path = rect_fixture()
    try:
        result = call("qc_load", {"path": path})
        want(result["count"] == 1, "expected one image, got %r" % (result["count"],))
        image = result["images"][0]
        want(image["format"] == "PNG", "expected PNG, got %r" % (image["format"],))
        want(image["size"] == {"w": 200, "h": 150}, "expected 200x150, got %r" % (image["size"],))
        want(image["hasAlpha"] is False, "an RGB PNG has no alpha, got %r" % (image["hasAlpha"],))
        want(image["bytes"] > 0, "the on-disk size must be reported, got %r" % (image["bytes"],))
        with_shift = call("qc_load", {"paths": [path, _shifted_rect(None, 6)]})
        want(with_shift["count"] == 2, "expected two images, got %r" % (with_shift["count"],))
    finally:
        drop(path)


def qc_self_check_passes():
    _need_imaging()
    result = call("qc_self_check", {})
    want(result["ok"] is True, "qc_self_check reported failures: %r" % (result.get("failed"),))
    want(len(result["cases"]) >= 15, "expected a substantive self check, got %d cases" % len(result["cases"]))
    for case in result["cases"]:
        if not case["ok"]:
            raise AssertionError("self-check case failed: %r" % (case,))
    want(not result.get("problems"), "the self check reported problems: %r" % (result.get("problems"),))


# --------------------------------------------------------------------------- #
# montage / visualreport
# --------------------------------------------------------------------------- #

def montage_tiles_every_image():
    _need_imaging()
    tmp = scratch_dir("bc-qc-montage-")
    a = rect_fixture()
    b = _shifted_rect(None, 6)
    out = os.path.join(tmp, "sheet.png")
    try:
        result = call("montage_montage", {"paths": [a, b, a], "out": out, "labels": ["A", "B", "C"]})
        want(result["count"] == 3, "expected 3 tiles, got %r" % (result["count"],))
        want(len(result["tiles"]) == 3, "the result must describe every tile, got %d" % len(result["tiles"]))
        want([tile["label"] for tile in result["tiles"]] == ["A", "B", "C"],
             "labels should be applied in order, got %r" % ([tile["index"] for tile in result["tiles"]],))
        want([tile["slot"] for tile in result["tiles"]] == [{"row": 0, "col": 0}, {"row": 0, "col": 1}, {"row": 1, "col": 0}],
             "tiles should fill the grid row-major, got %r" % ([tile["slot"] for tile in result["tiles"]],))
        want(result["grid"]["cols"] * result["grid"]["rows"] >= 3,
             "the grid must have room for three tiles, got %r" % (result["grid"],))
        want(os.path.isfile(result["out"]), "the sheet should exist at %r" % (result["out"],))
        from PIL import Image

        with Image.open(result["out"]) as image:
            want(image.size == (result["size"]["w"], result["size"]["h"]),
                 "the written sheet is %r, expected %r" % (image.size, (result["size"]["w"], result["size"]["h"])))
        want(_code(call, "montage_montage", {"paths": [], "out": out}) == "BAD_ARGS",
             "an empty 'paths' list must be rejected")
    finally:
        drop(a)
        drop(b)
        drop(out)


def montage_help_lists_non_goals():
    text = call("montage_help", {})["text"]
    want("NOT IMPLEMENTED" in text, "montage_help should name its non-goals")
    want("font" in text.lower(), "montage_help should state which font is used")


def visualreport_writes_a_readable_report():
    _need_imaging()
    import json

    tmp = scratch_dir("bc-qc-report-")
    a = rect_fixture()
    b = _shifted_rect(None, 6)
    try:
        result = call("visualreport_report", {"a": a, "b": b, "out": os.path.join(tmp, "report.json"), "format": "md"})
        want(result["out"], "the report must be written somewhere")
        want(os.path.isfile(result["out"]), "the report file should exist at %r" % (result["out"],))
        written = result["written"]
        want(isinstance(written, dict) and written, "the op must list what it wrote, got %r" % (written,))
        for path in written.values():
            want(os.path.isfile(path), "claimed output %r does not exist" % (path,))
        json_path = [path for path in written.values() if str(path).endswith(".json")]
        want(json_path, "a JSON body must always be written, got %r" % (written,))
        with open(json_path[0], "r", encoding="utf-8") as handle:
            body = json.load(handle)
        want(len(body["used"]["images"]) == 2, "the report must state which images it used, got %r" % (body["used"]["images"],))
        for image in body["used"]["images"]:
            want("path" in image and "role" in image, "each used image needs a path and a role: %r" % (image,))
        want([item["name"] for item in body["used"]["metrics"]], "the report must state which metrics it used")
        want(body["pairs"] and body["pairs"][0]["metrics"]["ssim"] is not None,
             "the pair metrics should be embedded in the report")
        want(_code(call, "visualreport_report", {"a": a, "b": b, "format": "pdf"}) == "NOT_IMPLEMENTED",
             "pdf export must be declared unimplemented rather than faked")
    finally:
        drop(a)
        drop(b)


def visualreport_selftest_passes():
    _need_imaging()
    result = call("visualreport_selftest", {})
    want(result["ok"] is True, "visualreport_selftest reported failures: %r" % (result.get("failed"),))
    want(result["caseCount"] >= 5, "expected a substantive self test, got %d cases" % result["caseCount"])


# --------------------------------------------------------------------------- #
# face
# --------------------------------------------------------------------------- #

LANDMARKS = {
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
}


def face_ratios_without_landmarks_is_not_implemented():
    want(_code(call, "face_ratios", {}) == "NOT_IMPLEMENTED",
         "face_ratios must refuse to invent a detector")
    want(_code(call, "face_ratios", {"landmarks": LANDMARKS, "pose": True}) == "NOT_IMPLEMENTED",
         "pose analysis must be declared unimplemented")
    want(_code(call, "face_compare", {"a": {"ratios": []}, "b": {"ratios": []}}) == "NOT_IMPLEMENTED",
         "face_compare must refuse two empty ratio sets")


def face_ratios_and_compare_from_landmarks():
    result = call("face_ratios", {"landmarks": LANDMARKS})
    want(result["mode"] == "landmarks", "expected landmark mode, got %r" % (result["mode"],))
    ratios = {item["name"]: item["value"] for item in result["ratios"]}
    for name in ("upperThird", "middleThird", "lowerThird"):
        want(abs(ratios[name] - 1.0 / 3.0) <= 1e-5, "%s should be 1/3, got %r" % (name, ratios[name]))
    want(ratios["interocular"] == 0.5, "interocular should be 0.5, got %r" % (ratios["interocular"],))
    want(ratios["faceAspect"] == 0.75, "faceAspect should be 0.75, got %r" % (ratios["faceAspect"],))
    for item in result["ratios"]:
        want(item["definition"], "every ratio needs a definition: %r" % (item,))
        want(item["inputs"], "every ratio needs its input points: %r" % (item,))
    same = call("face_compare", {"a": {"landmarks": LANDMARKS}, "b": {"landmarks": LANDMARKS}})
    want(all(row["delta"] == 0.0 for row in same["rows"]), "comparing a set to itself must give delta 0")
    want(same["outOfToleranceCount"] == 0, "no metric should be out of tolerance for identical sets")
    wider = dict(LANDMARKS)
    wider["rightEye"] = [76, 40]
    moved = call("face_compare", {"a": {"landmarks": LANDMARKS}, "b": {"landmarks": wider}, "tolerance": 0.01})
    names = {row["name"] for row in moved["outOfTolerance"]}
    want("interocular" in names, "a moved eye must show up as an out-of-tolerance interocular, got %r" % (sorted(names),))
    for key in moved:
        want("score" not in key.lower(), "face_compare must not invent a combined score (key %r)" % (key,))


def face_help_documents_the_missing_detector():
    text = call("face_help", {})["text"]
    want("NOT IMPLEMENTED" in text, "face_help should name what it does not do")
    want("detector" in text.lower(), "face_help should say there is no face detector")
    want("hairline" in text, "face_help should list the named landmark points")


def face_selftest_passes():
    result = call("face_selftest", {})
    want(result["ok"] is True, "face_selftest reported failures: %r" % (result.get("failed"),))
    want(result["caseCount"] >= 8, "expected a substantive self test, got %d cases" % result["caseCount"])


# --------------------------------------------------------------------------- #
# help text
# --------------------------------------------------------------------------- #

def qc_help_documents_metrics_and_non_goals():
    text = call("qc_help", {})["text"]
    for needle in ("ssim", "psnr", "maskIoU", "edgeIoU", "NOT IMPLEMENTED"):
        want(needle in text, "qc_help should document %r" % (needle,))
    want("dx" in text and "applied to b" in text, "qc_help must state the shift sign convention")


CHECKS = [
    ("qc_compare_identical", qc_compare_identical),
    ("qc_compare_has_no_combined_score", qc_compare_has_no_combined_score),
    ("qc_compare_reports_regions_and_alignment", qc_compare_reports_regions_and_alignment),
    ("qc_metrics_documents_every_metric", qc_metrics_documents_every_metric),
    ("qc_align_iou_recovers_known_shift", qc_align_iou_recovers_known_shift),
    ("qc_align_rotate_recovers_known_angle", qc_align_rotate_recovers_known_angle),
    ("qc_mask_rect_has_exact_area", qc_mask_rect_has_exact_area),
    ("qc_mask_sweep_reports_stability", qc_mask_sweep_reports_stability),
    ("qc_mask_auto_picks_a_threshold", qc_mask_auto_picks_a_threshold),
    ("qc_profile_diff_is_zero_for_identical", qc_profile_diff_is_zero_for_identical),
    ("qc_robustness_check_is_a_statement_not_a_verdict", qc_robustness_check_is_a_statement_not_a_verdict),
    ("qc_crop_to_mask_bounds", qc_crop_to_mask_bounds),
    ("qc_load_reports_metadata", qc_load_reports_metadata),
    ("qc_self_check_passes", qc_self_check_passes),
    ("qc_help_documents_metrics_and_non_goals", qc_help_documents_metrics_and_non_goals),
    ("montage_tiles_every_image", montage_tiles_every_image),
    ("montage_help_lists_non_goals", montage_help_lists_non_goals),
    ("visualreport_writes_a_readable_report", visualreport_writes_a_readable_report),
    ("visualreport_selftest_passes", visualreport_selftest_passes),
    ("face_ratios_without_landmarks_is_not_implemented", face_ratios_without_landmarks_is_not_implemented),
    ("face_ratios_and_compare_from_landmarks", face_ratios_and_compare_from_landmarks),
    ("face_help_documents_the_missing_detector", face_help_documents_the_missing_detector),
    ("face_selftest_passes", face_selftest_passes),
]
