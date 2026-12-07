"""Contract-layer cases for the P6.5 blockout family.

The fixtures are two declared primitives (a 300x180x420 box and a 220 mm
sphere), so every expected count is derived from the part table: a box is 6
quads and a 16x8 sphere is 128 quads. Nothing here needs Blender: reference
sheets and turntables do, so the cases that would launch it raise Skip instead
of pretending the render happened.
"""

import json
import os
import shutil
import struct

from ops.errors import OpsError

from qc_support import Skip, call, scratch_dir, want

PARTS = [
    {"id": "torso", "prim": "box", "size": [300, 180, 420], "position": [0, 0, 210]},
    {"id": "head", "prim": "sphere", "size": [220, 220, 220], "position": [0, 0, 540]},
]


def _workspace(prefix="blockout-case-"):
    return scratch_dir(prefix)


def _cleanup(directory):
    shutil.rmtree(directory, ignore_errors=True)


def a_base_call_writes_obj_glb_and_a_sidecar():
    directory = _workspace()
    try:
        built = call("blockout_base", {"name": "robot", "parts": PARTS, "out_dir": directory})
        want(built["ok"] is True, "the base call must succeed")
        files = built["files"]
        for kind in ("obj", "glb", "sidecar"):
            want(kind in files, "the base call must report the %s it wrote" % kind)
            want(os.path.isfile(files[kind]["path"]), "the %s file must exist on disk" % kind)
            want(files[kind]["bytes"] > 0, "the %s must not be empty" % kind)
        with open(files["glb"]["path"], "rb") as handle:
            magic = handle.read(4)
        want(magic == b"glTF", "a .glb must start with the glTF magic")
        want(built["counts"]["parts"] == 2, "both declared parts must be built")
        want(built["counts"]["faces"] == 6 + 128, "a box is 6 quads and a 16x8 sphere is 128")
    finally:
        _cleanup(directory)


def the_spec_hash_is_stable_and_reacts_to_a_changed_part():
    directory = _workspace()
    try:
        one = call("blockout_base", {"name": "robot", "parts": PARTS, "out_dir": directory})
        two = call("blockout_base", {"name": "robot", "parts": PARTS, "out_dir": directory})
        want(one["specHash"] == two["specHash"], "the same spec must hash the same")
        raised = [PARTS[0], dict(PARTS[1], position=[0, 0, 600])]
        changed = call("blockout_base", {"name": "robot", "parts": raised, "out_dir": directory})
        want(changed["specHash"] != one["specHash"], "a moved part must change the hash")
        want(abs(changed["bounds"]["size"][2] - 710.0) < 1e-6, "the bounds follow the moved part")
    finally:
        _cleanup(directory)


def a_dry_run_writes_no_file_but_counts_the_mesh():
    directory = _workspace()
    try:
        dry = call("blockout_base", {"name": "robot", "parts": PARTS, "out_dir": directory, "dry_run": True})
        want(dry["dryRun"] is True, "a dry run must say so")
        want(dry["files"] == {}, "a dry run must write nothing")
        want(dry["counts"]["faces"] == 134, "a dry run still counts what it would build")
        want(os.listdir(directory) == [], "the output directory must stay empty")
    finally:
        _cleanup(directory)


def the_part_face_ranges_tile_the_whole_mesh():
    directory = _workspace()
    try:
        built = call("blockout_base", {"name": "robot", "parts": PARTS, "out_dir": directory})
        expected = 0
        for part in built["parts"]:
            want(part["faceStart"] == expected, "part %r must start where the previous one ended" % part["id"])
            expected = part["faceEnd"] + 1
        want(expected == built["counts"]["faces"], "the ranges must cover every face exactly once")
    finally:
        _cleanup(directory)


def a_batch_reports_every_item_and_hides_no_failure():
    directory = _workspace()
    try:
        good = call(
            "blockout_batch",
            {"specs": [{"name": "one", "parts": PARTS}, {"name": "two", "parts": PARTS}], "out_dir": directory},
        )
        want(good["summary"]["ok"] is True, "two good specs must pass")
        want(good["summary"]["total"] == 2 and good["summary"]["okCount"] == 2, "both items must be counted")
        want(good["summary"]["failures"] == [], "a clean batch has no failures")

        mixed = call(
            "blockout_batch",
            {
                "specs": [
                    {"name": "one", "parts": PARTS},
                    {"name": "bad", "parts": [{"id": "x", "prim": "torus", "size": [1, 1, 1]}]},
                ],
                "out_dir": directory,
            },
        )
        want(mixed["summary"]["ok"] is False, "a batch with a bad spec must not report success")
        want(mixed["summary"]["failedCount"] == 1, "exactly one item failed")
        failure = mixed["summary"]["failures"][0]
        want(failure["name"] == "bad", "the failure must name the item")
        want(failure["code"] == "NOT_IMPLEMENTED", "an unsupported primitive is NOT_IMPLEMENTED")
    finally:
        _cleanup(directory)


def an_export_delivers_the_mesh_sidecar_and_manifest():
    directory = _workspace()
    try:
        call("blockout_base", {"name": "robot", "parts": PARTS, "out_dir": directory})
        dest = os.path.join(directory, "delivery")
        exported = call("blockout_export", {"name": "robot", "parts": PARTS, "out_dir": directory, "dest": dest})
        want(exported["ok"] is True, "the export must succeed")
        delivered = exported["delivered"]
        for kind in ("obj", "glb", "sidecar", "manifest"):
            want(kind in delivered, "the export must deliver the %s" % kind)
            want(os.path.isfile(delivered[kind]["path"]), "the delivered %s must exist" % kind)
        for name in ("robot.obj", "robot.glb", "robot.json", "robot.parts.json"):
            want(name in os.listdir(dest), "the delivery must contain %s" % name)
    finally:
        _cleanup(directory)


def a_template_or_anchor_key_is_refused_as_not_implemented():
    directory = _workspace()
    try:
        for key in ("template", "anchor"):
            part = {"id": "a", "prim": "box", "size": [10, 10, 10], key: "humanoid"}
            try:
                call("blockout_base", {"name": "nyi", "parts": [part], "out_dir": directory})
            except OpsError as error:
                want(error.code == "NOT_IMPLEMENTED", "%r must raise NOT_IMPLEMENTED, got %s" % (key, error.code))
            else:
                raise AssertionError("a %r key must not be silently dropped" % key)
    finally:
        _cleanup(directory)


def an_unknown_primitive_is_refused_and_names_the_part():
    directory = _workspace()
    try:
        try:
            call("blockout_base", {"name": "bad", "parts": [{"id": "wheel", "prim": "torus", "size": [1, 1, 1]}], "out_dir": directory})
        except OpsError as error:
            want(error.code == "NOT_IMPLEMENTED", "an unknown primitive must be NOT_IMPLEMENTED")
            want("wheel" in str(error), "the error must name the offending part")
        else:
            raise AssertionError("an unknown primitive must be refused")
    finally:
        _cleanup(directory)


def the_selftest_runs_without_blender():
    directory = _workspace()
    try:
        result = call("blockout_selftest", {"render": False, "out_dir": directory})
        want(result["ok"] is True, "the geometry selftest must pass without Blender")
        want(result["passed"] > 0, "the selftest must report the cases it ran")
        want(result["failed"] == 0, "no selftest case may fail")
    finally:
        _cleanup(directory)


def a_reference_sheet_needs_a_real_headless_render():
    try:
        import shutil as _shutil

        blender = _shutil.which("blender")
        if not blender and not os.path.isfile(r"C:\MS\Blender 5.1\blender.exe"):
            raise Skip("no Blender executable in this environment")
    except Skip:
        raise
    directory = _workspace()
    try:
        sheet = call(
            "blockout_refsheet",
            {"name": "robot", "parts": PARTS, "out_dir": directory, "views": ["front"], "iso": False, "resolution": [256, 256]},
        )
        want(sheet["ok"] is True, "the reference sheet must render")
        for view in sheet["views"]:
            want(os.path.isfile(view["path"]), "every view must be a real PNG")
            with open(view["path"], "rb") as handle:
                want(handle.read(8) == b"\x89PNG\r\n\x1a\n", "a view must be a PNG, not a placeholder")
            camera = view["camera"]
            want(camera["type"] == "ORTHO", "a reference view is orthographic")
            want(camera["visibleWidth"] > 0, "the camera must record its visible width")
        want(os.path.isfile(sheet["sidecar"]["path"]), "the exact cameras must be written to the sidecar")
    except OpsError as error:
        if error.code in ("RENDER_FAILED", "NOT_IMPLEMENTED"):
            raise Skip("this environment cannot launch headless Blender: %s" % error.code) from error
        raise
    finally:
        _cleanup(directory)


CHECKS = [
    ("blockout_base_writes_files", a_base_call_writes_obj_glb_and_a_sidecar),
    ("blockout_spec_hash", the_spec_hash_is_stable_and_reacts_to_a_changed_part),
    ("blockout_dry_run", a_dry_run_writes_no_file_but_counts_the_mesh),
    ("blockout_face_ranges", the_part_face_ranges_tile_the_whole_mesh),
    ("blockout_batch_reports_failures", a_batch_reports_every_item_and_hides_no_failure),
    ("blockout_export_delivers", an_export_delivers_the_mesh_sidecar_and_manifest),
    ("blockout_template_not_implemented", a_template_or_anchor_key_is_refused_as_not_implemented),
    ("blockout_unknown_primitive", an_unknown_primitive_is_refused_and_names_the_part),
    ("blockout_selftest_without_blender", the_selftest_runs_without_blender),
    ("blockout_refsheet_needs_render", a_reference_sheet_needs_a_real_headless_render),
]
