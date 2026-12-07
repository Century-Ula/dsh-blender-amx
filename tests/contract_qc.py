"""Contract-layer checks for the delivery-quality and reference-image families.

Runs without Blender: the gate family is bpy-free by design, audit/deliver
degrade to a skip when `bpy` is unavailable, and the img checks skip when
Pillow is missing. Also skips the write-path checks when the sandbox refuses
file creation, and says so instead of pretending.

    python tests/contract_qc.py
"""

import glob
import importlib.util
import os
import sys
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ops.errors import OpsError  # noqa: E402
from qc_support import Skip, call, want  # noqa: E402

passed, failed, skipped = [], [], []


def check(name, fn):
    try:
        fn()
    except Skip as exc:
        skipped.append((name, str(exc)))
        print("skip %s - %s" % (name, exc))
    except Exception as exc:  # noqa: BLE001 - a test runner reports, it does not crash
        failed.append((name, exc))
        print("FAIL %s\n     %s" % (name, traceback.format_exc(limit=3).replace("\n", "\n     ")))
    else:
        passed.append(name)
        print("ok   %s" % name)


def discover_cases():
    """Every `tests/cases_*.py` exposing CHECKS = [(name, fn), ...] joins the run.

    The split exists so different contract families can be written at the same
    time without every author editing this runner.
    """
    extra = []
    for path in sorted(glob.glob(os.path.join(HERE, "cases_*.py"))):
        module_name = os.path.splitext(os.path.basename(path))[0]
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        for name, fn in getattr(module, "CHECKS", []):
            extra.append((name, fn))
    return extra


def gate_plan_lists_checks():
    result = call("gate_plan", {"files": ["x.fbx"], "checks": ["size", "bogus"]})
    ids = [item["id"] for item in result["checks"]]
    want(ids == ["size"], "expected only the requested check, got %r" % (ids,))
    want(result["skipped"] == ["bogus"], "unknown check should be reported as skipped")


def gate_preflight_flags_missing():
    result = call("gate_preflight", {"files": ["C:/definitely/not/here.fbx"]})
    want(result["verdict"] == "fail", "a missing file must fail")
    want(result["failures"][0]["code"] == "MISSING", "expected MISSING, got %r" % (result["failures"],))


def gate_preflight_rejects_bad_args():
    try:
        call("gate_preflight", {})
    except OpsError as exc:
        want(exc.code == "BAD_ARGS", "expected BAD_ARGS, got %s" % exc.code)
        return
    raise AssertionError("gate_preflight without files must raise BAD_ARGS")


def deliver_verify_reports_problems():
    target = os.path.join(ROOT, "README.md")
    result = call("deliver_verify", {"path": target, "minBytes": 10**9})
    want(result["ok"] is False, "an undersized file must not verify")
    want(any("minBytes" in problem for problem in result["problems"]), "expected a size problem")


def deliver_verify_missing_path():
    try:
        call("deliver_verify", {"path": os.path.join(ROOT, "no-such-file.glb")})
    except OpsError as exc:
        want(exc.code == "MISSING", "expected MISSING, got %s" % exc.code)
        return
    raise AssertionError("a missing path must raise MISSING")


def gate_selftest():
    try:
        result = call("gate_selftest", {})
    except OpsError as exc:
        if exc.code == "NO_SCRATCH":
            raise Skip("this environment denies file writes (%s)" % exc) from exc
        raise
    bad = [case for case in result["cases"] if not case["ok"]]
    want(not bad, "selftest cases failed: %r" % (bad,))


def audit_selftest():
    try:
        import bpy  # noqa: F401
    except Exception as exc:
        raise Skip("bpy is not importable outside Blender") from exc
    result = call("audit_selftest", {})
    want(result["ok"], "audit selftest missed %r" % (set(result["expected"]) - set(result["found"]),))


def _img_fixture():
    """A 100x50 white PNG in the system temp dir (skips when imaging is absent)."""
    from qc_support import img_fixture

    return img_fixture()


def _drop(path):
    from qc_support import drop

    drop(path)


def img_selftest():
    try:
        result = call("img_selftest", {})
    except OpsError as exc:
        if exc.code in ("NO_SCRATCH", "NO_IMAGING"):
            raise Skip("this environment cannot run the img selftest (%s)" % exc) from exc
        raise
    bad = [case for case in result["cases"] if not case["ok"]]
    want(not bad, "img selftest cases failed: %r" % (bad,))
    want(len(result["cases"]) >= 17, "expected at least 17 img selftest cases, got %d" % len(result["cases"]))


def img_pixels_without_scale():
    path = _img_fixture()
    try:
        result = call("img_measure", {"path": path, "pairs": [{"a": [0, 0], "b": [50, 0]}]})
    finally:
        _drop(path)
    want(result["unit"] == "px", "an uncalibrated measure must report px, got %r" % (result["unit"],))
    want(result["scale"] is None, "an uncalibrated measure must report scale=None, got %r" % (result["scale"],))
    want(abs(result["items"][0]["px"]["dist"] - 50.0) < 1e-9, "expected 50 px, got %r" % (result["items"][0]["px"],))
    want("real" not in result["items"][0], "no real-unit block may appear without a calibration")


def img_inline_calib_conversion():
    path = _img_fixture()
    try:
        result = call(
            "img_measure",
            {
                "path": path,
                "pairs": [{"a": [0, 0], "b": [50, 0]}],
                "calib": {"unitPerPx": 3.0, "unit": "cm", "source": "qc-inline"},
            },
        )
    finally:
        _drop(path)
    want(result["unit"] == "cm", "expected the calibration unit, got %r" % (result["unit"],))
    want(result["scale"]["unitPerPx"] == 3.0, "expected unitPerPx 3.0, got %r" % (result["scale"],))
    want(result["scale"]["source"] == "qc-inline", "the calibration source must be reported")
    want(abs(result["items"][0]["real"]["dist"] - 150.0) < 1e-9, "50 px at 3 cm/px is 150 cm")


def img_calib_roundtrip():
    label = "qc-%d" % os.getpid()
    path = _img_fixture()
    record = None
    try:
        try:
            record = call("img_calib", {"label": label, "lengthPx": 10, "realLength": 25})
        except OpsError as exc:
            if exc.code == "NO_STORE":
                raise Skip("this environment denies state writes (%s)" % exc) from exc
            raise
        want(abs(record["unitPerPx"] - 2.5) < 1e-9, "unitPerPx must be realLength/lengthPx, got %r" % (record["unitPerPx"],))
        measured = call("img_measure", {"path": path, "pairs": [{"a": [0, 0], "b": [40, 0]}], "calib": label})
        want(measured["unit"] == "mm", "a default calib must report mm, got %r" % (measured["unit"],))
        want(abs(measured["items"][0]["real"]["dist"] - 100.0) < 1e-9, "40 px at 2.5 mm/px is 100 mm")
        source = measured["scale"]["source"]
        want(source.get("kind") == "img_calib" and source.get("label") == label, "the store must name its record: %r" % (source,))
    finally:
        _drop(path)
        if record:
            _drop(record.get("calibPath"))


def coverage_counts():
    from ops import registry

    coverage = registry.coverage()
    want(coverage["total"] == 217, "contract total changed: %r" % (coverage["total"],))
    names = set(registry.implemented_names())
    for op in ("gate_deliver", "gate_preflight", "deliver_export", "deliver_verify", "audit_mesh"):
        want(op in names, "%s is not registered" % op)
    img = [item for item in coverage["families"] if item["family"] == "img"]
    want(len(img) == 1, "the img family is missing from coverage")
    want(img[0]["total"] == 11 and img[0]["implemented"] == 11, "img coverage is not 11/11: %r" % (img[0],))
    want(img[0]["phase"] == "P6.1", "img phase must be P6.1, got %r" % (img[0]["phase"],))


def main():
    for name, fn in [
        ("gate_plan_lists_checks", gate_plan_lists_checks),
        ("gate_preflight_flags_missing", gate_preflight_flags_missing),
        ("gate_preflight_rejects_bad_args", gate_preflight_rejects_bad_args),
        ("gate_selftest", gate_selftest),
        ("deliver_verify_reports_problems", deliver_verify_reports_problems),
        ("deliver_verify_missing_path", deliver_verify_missing_path),
        ("audit_selftest", audit_selftest),
        ("img_selftest", img_selftest),
        ("img_pixels_without_scale", img_pixels_without_scale),
        ("img_inline_calib_conversion", img_inline_calib_conversion),
        ("img_calib_roundtrip", img_calib_roundtrip),
        ("coverage_counts", coverage_counts),
    ] + discover_cases():
        check(name, fn)

    print("\n%d passed, %d failed, %d skipped" % (len(passed), len(failed), len(skipped)))
    if failed:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
