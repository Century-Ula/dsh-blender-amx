"""Contract-layer cases for the P6.7 print family.

Every expected number is derived from the fixture geometry (a 5 mm cube, a
0.8 mm plate, a vertical wall, a 30-degree ramp), never copied out of a previous
run. The family is explicitly an estimator, so the cases also pin down what it
must refuse: unknown argument keys, a .glb whose magic is wrong, and a report
that would claim to be a slicer.
"""

import json
import math
import os
import shutil

from ops.errors import OpsError

from qc_support import Skip, call, drop, scratch_dir, want


def _box(low, high):
    x0, y0, z0 = [float(value) for value in low]
    x1, y1, z1 = [float(value) for value in high]
    vertices = [
        [x0, y0, z0],
        [x1, y0, z0],
        [x1, y1, z0],
        [x0, y1, z0],
        [x0, y0, z1],
        [x1, y0, z1],
        [x1, y1, z1],
        [x0, y1, z1],
    ]
    # The `mesh` argument is 1-based, like an OBJ face line.
    faces = [[1, 4, 3, 2], [5, 6, 7, 8], [1, 2, 6, 5], [2, 3, 7, 6], [3, 4, 8, 7], [4, 1, 5, 8]]
    return vertices, faces


def _mesh(low, high):
    vertices, faces = _box(low, high)
    return {"vertices": vertices, "faces": faces}


def _dot(left, right):
    return sum(left[index] * right[index] for index in range(3))


def _quad(points):
    return {"vertices": [list(point) for point in points], "faces": [[1, 2, 3, 4]]}


def cube_walls_are_five_millimetres():
    result = call("print_walls", {"mesh": _mesh((0, 0, 0), (5, 5, 5)), "wallThreshold": 1.0})
    want(result["minThickness"] is not None, "a closed cube has a measurable wall")
    want(abs(result["minThickness"] - 5.0) < 1e-6, "cube wall is %r, expected 5" % (result["minThickness"],))
    want(result["underThreshold"] is False, "5 mm is not under a 1 mm threshold")
    want(result["watertight"] is True, "the cube is closed")


def plate_is_reported_as_a_thin_wall():
    result = call("print_walls", {"mesh": _mesh((0, 0, 0), (10, 10, 0.8)), "wallThreshold": 1.0})
    want(abs(result["minThickness"] - 0.8) < 1e-6, "plate wall is %r, expected 0.8" % (result["minThickness"],))
    want(result["underThreshold"] is True, "0.8 mm is under a 1 mm threshold")
    want("threshold" in result["summary"], "the summary must name the threshold it compared against")


def vertical_wall_has_no_overhang():
    wall = _quad([(0, 0, 0), (10, 0, 0), (10, 0, 10), (0, 0, 10)])
    result = call("print_overhang", {"mesh": wall, "overhangAngle": 45.0})
    want(result["overhangArea"] == 0.0, "a vertical wall overhangs nothing, got %r" % (result["overhangArea"],))
    want(result["needsSupports"] is False, "no overhang means no supports")


def a_thirty_degree_overhang_needs_supports_only_below_its_tilt():
    # A downward-facing 10x10 quad whose normal is 30 degrees away from -Z, so the
    # documented tilt (normal against the build direction) is exactly 30 degrees.
    tilt = math.radians(30.0)
    normal = (0.0, math.sin(tilt), -math.cos(tilt))
    across = (1.0, 0.0, 0.0)
    along = (0.0, -math.cos(tilt), -math.sin(tilt))
    half = 5.0

    def corner(sign_across, sign_along):
        return [
            across[axis] * half * sign_across + along[axis] * half * sign_along
            for axis in range(3)
        ]

    ramp = _quad(
        [
            corner(1.0, 1.0),
            corner(-1.0, 1.0),
            corner(-1.0, -1.0),
            corner(1.0, -1.0),
        ]
    )

    supported = call("print_overhang", {"mesh": ramp, "overhangAngle": 45.0})
    not_supported = call("print_overhang", {"mesh": ramp, "overhangAngle": 20.0})
    want(abs(supported["overhangArea"] - 100.0) < 1e-6, "the whole 100 mm2 quad overhangs at 45 degrees")
    want(not_supported["overhangArea"] == 0.0, "a face tilted 30 degrees is not an overhang below 20 degrees")
    largest = supported["largestOverhangs"][0]
    want(abs(largest["tiltDeg"] - 30.0) < 1e-6, "the reported tilt must be the 30 degrees the fixture encodes")
    want(abs(_dot(normal, (0.0, 0.0, -1.0)) - math.cos(tilt)) < 1e-12, "fixture sanity: normal is 30 degrees from -Z")


def the_report_writes_markdown_that_refuses_to_be_a_slicer():
    directory = scratch_dir("bc-qc-print-")
    try:
        markdown = os.path.join(directory, "report.md")
        result = call("print_report", {"mesh": _mesh((0, 0, 0), (10, 10, 0.8)), "out": markdown})
        want(result["wrote"] == os.path.abspath(markdown), "the report did not record where it wrote")
        with open(markdown, "r", encoding="utf-8") as handle:
            text = handle.read()
        want("not a slicer" in text, "the markdown must keep the 'not a slicer' caveat")
        want("minimum wall thickness" in text, "the markdown must report the wall thickness")
        want(result["verdict"]["thinWall"] is True, "the 0.8 mm plate is a thin wall at the default threshold")
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def the_report_also_writes_json():
    directory = scratch_dir("bc-qc-print-json-")
    try:
        target = os.path.join(directory, "report.json")
        result = call("print_report", {"mesh": _mesh((0, 0, 0), (5, 5, 5)), "out": target})
        with open(target, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        want(payload["verdict"]["printable"] is True, "a closed cube should be printable")
        want(payload["caveat"] == result["caveat"], "the file and the return value must carry the same caveat")
        want(payload["thresholds"]["wallThreshold"] == 1.0, "the report must record the threshold used")
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def an_open_shell_is_not_printable():
    quad = _quad([(0, 0, 0), (10, 0, 0), (10, 10, 0), (0, 10, 0)])
    result = call("print_report", {"mesh": quad})
    want(result["topology"]["boundaryEdges"] == 4, "a single quad has 4 open boundary edges")
    want(result["topology"]["closed"] is False, "a single quad is not closed")
    want(result["verdict"]["printable"] is False, "an open shell cannot be printed")
    want("OPEN_SURFACE" in result["verdict"]["faults"], "the fault list must name the open surface")


def a_glb_with_a_wrong_magic_is_refused():
    directory = scratch_dir("bc-qc-print-glb-")
    try:
        rotten = os.path.join(directory, "rotten.glb")
        with open(rotten, "wb") as handle:
            handle.write(b"JUNK" + b"\x00" * 32)
        try:
            call("print_walls", {"path": rotten})
        except OpsError as exc:
            want(exc.code == "BAD_MAGIC", "expected BAD_MAGIC, got %r" % (exc.code,))
            return
        raise AssertionError("a .glb with a wrong magic was accepted")
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def unknown_arguments_are_refused():
    try:
        call("print_walls", {"mesh": _mesh((0, 0, 0), (5, 5, 5)), "bogusKey": 1})
    except OpsError as exc:
        want(exc.code == "BAD_ARGS", "expected BAD_ARGS, got %r" % (exc.code,))
        want("bogusKey" in str(exc), "the error must name the offending key")
        return
    raise AssertionError("an unknown argument key was silently accepted")


def help_states_the_non_goals():
    result = call("print_help", {})
    text = json.dumps(result)
    want("slicer" in text.lower(), "the help must say this is not a slicer")
    want(len(result.get("nonGoals") or []) >= 1, "the help must list at least one non-goal")


CHECKS = [
    ("print_cube_walls_are_five_millimetres", cube_walls_are_five_millimetres),
    ("print_plate_is_a_thin_wall", plate_is_reported_as_a_thin_wall),
    ("print_vertical_wall_has_no_overhang", vertical_wall_has_no_overhang),
    ("print_overhang_tilt_threshold", a_thirty_degree_overhang_needs_supports_only_below_its_tilt),
    ("print_report_writes_markdown", the_report_writes_markdown_that_refuses_to_be_a_slicer),
    ("print_report_writes_json", the_report_also_writes_json),
    ("print_open_shell_not_printable", an_open_shell_is_not_printable),
    ("print_bad_glb_magic_refused", a_glb_with_a_wrong_magic_is_refused),
    ("print_unknown_argument_refused", unknown_arguments_are_refused),
    ("print_help_states_non_goals", help_states_the_non_goals),
]
