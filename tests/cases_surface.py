"""Contract-layer cases for the P6.3 parametric-surface family.

Covers `sweep_*` (analyze / build / selftest / help) and `shapesolve_*`
(solve / selftest / help). Every analytic expectation is derived from the spec,
not copied out of a previous run: the cylinder radius comes from the circle the
stations were generated on, and the volume from the exact prism area of the
16-gon the tube is tessellated from.
"""

import math
import os
import shutil

from ops.errors import OpsError

from qc_support import Skip, call, drop, obj_fixture, scratch_dir, want

RADIUS = 2.0
SEGMENTS = 16
STATIONS = 12
HEIGHT = 5.5


def _circle_profile(radius, segments):
    return [
        [radius * math.cos(math.tau * index / segments), radius * math.sin(math.tau * index / segments)]
        for index in range(segments)
    ]


def _stations(stations=STATIONS, segments=SEGMENTS, radius=RADIUS, height=HEIGHT):
    return [
        {"pos": [0.0, 0.0, height * index / float(stations - 1)], "profile": _circle_profile(radius, segments)}
        for index in range(stations)
    ]


def _mixed_stations():
    return [
        {"pos": [0.0, 0.0, 0.0], "profile": _circle_profile(1.0, 8)},
        {"pos": [0.0, 0.0, 1.0], "profile": _circle_profile(1.0, 6)},
    ]


def _cylinder_points(radius=RADIUS, height=HEIGHT, segments=24, rings=6):
    points = []
    for ring in range(rings):
        z = height * ring / float(rings - 1)
        for step in range(segments):
            angle = math.tau * step / segments
            points.append([5.0 + radius * math.cos(angle), -3.0 + radius * math.sin(angle), z])
    return points


def _obj_lines(path, prefix):
    with open(path, "r", encoding="utf-8") as handle:
        return [line.rstrip("\n") for line in handle if line.startswith(prefix)]


def sweep_cylinder_counts_radius():
    """A 12-station circular sweep: exact counts, analytic radius, sealed surface."""
    root = scratch_dir("bc-surface-")
    path = os.path.join(root, "cylinder.obj")
    try:
        built = call("sweep_build", {"stations": _stations(), "out": path, "includeVertices": True})
    finally:
        shutil.rmtree(root, ignore_errors=True)

    expected_vertices = STATIONS * SEGMENTS
    expected_quads = (STATIONS - 1) * SEGMENTS
    expected_tris = 2 * (SEGMENTS - 2)
    want(built["vertices"] == expected_vertices, "vertices %r, expected %r" % (built["vertices"], expected_vertices))
    want(built["faces"] == expected_quads + expected_tris,
         "faces %r, expected %r" % (built["faces"], expected_quads + expected_tris))
    want(built["quads"] == expected_quads, "quads %r, expected %r" % (built["quads"], expected_quads))
    want(built["triangles"] == expected_tris, "triangles %r, expected %r" % (built["triangles"], expected_tris))

    worst = max(abs(math.hypot(x, y) - RADIUS) for (x, y, _z) in built["vertexList"])
    want(worst < 1e-6, "max radius error %.3e exceeds 1e-6" % worst)

    want(built["validation"]["boundaryEdges"] == 0,
         "expected a sealed tube, got %d boundary edges" % built["validation"]["boundaryEdges"])
    want(built["validation"]["degenerateFaces"] == 0,
         "expected no degenerate faces, got %d" % built["validation"]["degenerateFaces"])

    prism_area = 0.5 * SEGMENTS * RADIUS * RADIUS * math.sin(math.tau / SEGMENTS)
    expected_volume = prism_area * HEIGHT
    want(abs(built["signedVolume"] - expected_volume) < 1e-6,
         "volume %r, expected %r" % (built["signedVolume"], expected_volume))


def sweep_spec_hash_stable():
    """The same spec into two different files: same specHash, same vertices, same bytes."""
    root = scratch_dir("bc-surface-")
    first_path = os.path.join(root, "a.obj")
    second_path = os.path.join(root, "b.obj")
    try:
        first = call("sweep_build", {"stations": _stations(), "out": first_path})
        second = call("sweep_build", {"stations": _stations(), "out": second_path})
        want(first["specHash"] == second["specHash"],
             "specHash drifted: %r vs %r" % (first["specHash"], second["specHash"]))
        want(len(first["specHash"]) == 64, "specHash is not a sha256 hex digest: %r" % first["specHash"])
        want(first["vertexDigest"] == second["vertexDigest"], "vertex digests differ for the same spec")
        want(_obj_lines(first_path, "v ") == _obj_lines(second_path, "v "),
             "the two runs wrote different vertex lines")
        with open(first_path, "r", encoding="utf-8") as handle:
            left = handle.read()
        with open(second_path, "r", encoding="utf-8") as handle:
            right = handle.read()
        want(left == right, "the two OBJ files are not byte identical")

        changed = [{"pos": [0.0, 0.0, 0.0], "profile": _circle_profile(3.0, SEGMENTS)}] + _stations()[1:]
        other = call("sweep_build", {"stations": changed, "out": os.path.join(root, "c.obj")})
        want(other["specHash"] != first["specHash"], "a different radius produced the same specHash")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def sweep_rejects_mismatched_profiles():
    """Differing profile counts without resample is refused with a typed error, and writes nothing."""
    root = scratch_dir("bc-surface-")
    path = os.path.join(root, "mixed.obj")
    try:
        try:
            call("sweep_build", {"stations": _mixed_stations(), "out": path})
        except OpsError as exc:
            want(exc.code == "PROFILE_MISMATCH", "expected PROFILE_MISMATCH, got %r (%s)" % (exc.code, exc.message))
            want("resample" in (exc.hint or ""), "the refusal carries no actionable hint: %r" % exc.hint)
        else:
            raise AssertionError("a mismatched sweep was accepted instead of refused")
        want(not os.path.exists(path), "the refused build still wrote %r" % path)

        tolerant = call("sweep_build", {"stations": _mixed_stations(), "out": path, "resample": True})
        want(tolerant["resampled"] is True, "resample=true did not report that it resampled")
        want(tolerant["profilePoints"] == 8, "resampled to %r points, expected 8" % tolerant["profilePoints"])
        want(tolerant["vertices"] == 16, "resampled tube has %r vertices, expected 16" % tolerant["vertices"])
    finally:
        shutil.rmtree(root, ignore_errors=True)


def sweep_obj_roundtrip():
    """The written OBJ parses back to the reported counts, with every index in range."""
    root = scratch_dir("bc-surface-")
    path = os.path.join(root, "roundtrip.obj")
    try:
        built = call("sweep_build", {"stations": _stations(), "out": path})
        want(os.path.basename(built["out"]) == "roundtrip.obj", "build reported %r" % built["out"])
        want(os.path.exists(built["sidecar"]), "no JSON sidecar at %r" % built["sidecar"])

        vertex_lines = _obj_lines(path, "v ")
        face_lines = _obj_lines(path, "f ")
        want(len(vertex_lines) == built["vertices"], "OBJ has %d v lines, build reported %d"
             % (len(vertex_lines), built["vertices"]))
        want(len(face_lines) == built["faces"], "OBJ has %d f lines, build reported %d"
             % (len(face_lines), built["faces"]))

        highest = 0
        for line in face_lines:
            for token in line.split()[1:]:
                highest = max(highest, int(token))
        want(highest == built["vertices"], "OBJ references vertex %d but only %d exist"
             % (highest, built["vertices"]))

        import json

        with open(built["sidecar"], "r", encoding="utf-8") as handle:
            sidecar = json.load(handle)
        want(sidecar["specHash"] == built["specHash"], "sidecar specHash does not match the build")
        want(sidecar["stationCount"] == STATIONS, "sidecar stationCount %r" % sidecar["stationCount"])
        want(sidecar["vertices"] == built["vertices"] and sidecar["faces"] == built["faces"],
             "sidecar counts disagree with the build")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def sweep_analyze_reports():
    """Analyze reports closure, winding, perimeter and twist, and does not call a bad spec stable."""
    report = call("sweep_analyze", {"stations": _stations()})
    want(report["stationCount"] == STATIONS, "stationCount %r" % report["stationCount"])
    want(report["stable"] is True, "the clean cylinder was reported unstable: %r" % report["problems"])
    want(report["windingConsistent"] is True, "winding was reported inconsistent")
    want(all(row["points"] == SEGMENTS for row in report["stations"]), "per-station point counts drifted")

    circumference = math.tau * RADIUS
    for row in report["stations"]:
        want(abs(row["localPerimeter"] - circumference) < 0.1,
             "station %d perimeter %.6f is not within 0.1 of %.6f"
             % (row["index"], row["localPerimeter"], circumference))
        want(row["winding"] == "ccw", "station %d winding %r" % (row["index"], row["winding"]))
        want(row["worldPerimeter"] is not None, "station %d has no world perimeter" % row["index"])

    want(len(report["twist"]) == STATIONS - 1, "expected %d twist rows, got %d"
         % (STATIONS - 1, len(report["twist"])))
    for item in report["twist"]:
        want(abs(item["meanTwistDeg"]) < 1e-9,
             "aligned stations reported %r degrees of twist" % item["meanTwistDeg"])

    broken = call("sweep_analyze", {"stations": _mixed_stations()})
    want(broken["stable"] is False, "a mismatched spec was reported stable")
    codes = [problem["code"] for problem in broken["problems"]]
    want("PROFILE_MISMATCH" in codes, "problems %r do not include PROFILE_MISMATCH" % codes)


def shapesolve_recovers_radius():
    """Recover a known radius/axis from points, and from an OBJ mesh, without over-claiming the fit."""
    points = _cylinder_points()
    fitted = call("shapesolve_solve", {"family": "cylinder", "points": points})
    want(abs(fitted["params"]["radius"] - RADIUS) < 1e-6,
         "radius %r, expected %r" % (fitted["params"]["radius"], RADIUS))
    want(abs(abs(fitted["params"]["axis"][2]) - 1.0) < 1e-6,
         "axis %r is not the expected +Z" % (fitted["params"]["axis"],))
    want(fitted["residuals"]["max"] < 1e-6, "max residual %r" % fitted["residuals"]["max"])
    want(fitted["residuals"]["rms"] <= fitted["residuals"]["max"] + 1e-12,
         "rms %r exceeds max %r" % (fitted["residuals"]["rms"], fitted["residuals"]["max"]))
    want(fitted["iterations"] >= 1, "iterations %r" % fitted["iterations"])
    want(bool(fitted["approximations"]), "the fit does not state its approximations")

    sweep = call("shapesolve_solve", {"family": "sweep", "points": points})
    want(abs(sweep["params"]["length"] - HEIGHT) < 1e-6,
         "swept length %r, expected %r" % (sweep["params"]["length"], HEIGHT))

    mesh_path = obj_fixture(name="target.obj", verts=[tuple(point) for point in points], faces=[(1, 2, 3)])
    try:
        from_mesh = call("shapesolve_solve", {"family": "cylinder", "mesh": mesh_path})
    finally:
        drop(mesh_path)
    want(abs(from_mesh["params"]["radius"] - RADIUS) < 1e-6,
         "mesh-fit radius %r, expected %r" % (from_mesh["params"]["radius"], RADIUS))

    try:
        call("shapesolve_solve", {"family": "loft", "points": points})
    except OpsError as exc:
        want(exc.code == "NOT_IMPLEMENTED", "loft refusal code %r" % exc.code)
        want(bool(exc.hint), "the loft refusal has no hint")
    else:
        raise AssertionError("shapesolve claimed to fit an unsupported family")


def sweep_selftest_passes():
    """The family's own fixture assertions all hold."""
    report = call("sweep_selftest", {})
    want(report["ok"] is True, "sweep_selftest failed: %r"
         % [item["name"] for item in report["cases"] if not item["ok"]])
    want(len(report["cases"]) >= 8, "sweep_selftest only ran %d cases" % len(report["cases"]))
    names = [item["name"] for item in report["cases"]]
    want("cylinder-radius" in names and "planar-loft" in names,
         "sweep_selftest does not cover the cylinder and the loft: %r" % names)


def shapesolve_selftest_passes():
    """The fitting family's own fixture assertions all hold."""
    report = call("shapesolve_selftest", {})
    want(report["ok"] is True, "shapesolve_selftest failed: %r"
         % [item["name"] for item in report["cases"] if not item["ok"]])
    want(len(report["cases"]) >= 8, "shapesolve_selftest only ran %d cases" % len(report["cases"]))


CHECKS = [
    ("surface_sweep_cylinder_counts_radius", sweep_cylinder_counts_radius),
    ("surface_sweep_spec_hash_stable", sweep_spec_hash_stable),
    ("surface_sweep_rejects_mismatched_profiles", sweep_rejects_mismatched_profiles),
    ("surface_sweep_obj_roundtrip", sweep_obj_roundtrip),
    ("surface_sweep_analyze_reports", sweep_analyze_reports),
    ("surface_shapesolve_recovers_radius", shapesolve_recovers_radius),
    ("surface_sweep_selftest", sweep_selftest_passes),
    ("surface_shapesolve_selftest", shapesolve_selftest_passes),
]
