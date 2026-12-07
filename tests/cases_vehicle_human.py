"""Contract cases for the vehicle and human massing families (P6.3 / P6.8).

Every expected number is derived from the fixture geometry below, never copied
from a previous run:

* the vehicle fixture is a 4600 x 1850 x 1500 mm car on a 2700 mm wheelbase with
  1580 mm track and 320 mm wheels, sliced into 9 sections. The section step is
  length / (sections - 1) = 575 mm; each section reports height = top - bottom and
  centreZ = (top + bottom) / 2; the loft is a ring of 8 swept through 9 stations,
  so it must have 8 * 9 vertices, 8 * 9 quads and 2 * (8 - 2) cap triangles.
* the human fixture is a 1750 mm, 7.5-head figure. Head height is 1750 / 7.5,
  arm span is height by construction, leg length is 0.53 * height, and the box
  body is five boxes plus one sphere whose vertex/face counts come straight from
  ops.blockoutn._prim_sphere.

The negative cases pin the refusal codes (BAD_SPEC, BAD_ARGS, NOT_IMPLEMENTED,
MISSING_STAGE) so an honest failure stays distinguishable from a silent pass.
"""

import json
import os

from ops.errors import OpsError
from qc_support import call, scratch_dir, want

VEHICLE = {
    "length": 4600.0,
    "width": 1850.0,
    "height": 1500.0,
    "wheelbase": 2700.0,
    "track": 1580.0,
    "wheelRadius": 320.0,
    "sections": 9,
}

HUMAN = {"height": 1750.0, "headUnits": 7.5}


def _close(actual, expected, tolerance=1e-6):
    return abs(float(actual) - float(expected)) <= tolerance


def _obj_lines(path):
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read().splitlines()


def _obj_vertices(path):
    vertices = []
    for line in _obj_lines(path):
        if line.startswith("v "):
            vertices.append([float(part) for part in line.split()[1:4]])
    return vertices


def _obj_counts(path):
    vertices = faces = 0
    for line in _obj_lines(path):
        if line.startswith("v "):
            vertices += 1
        elif line.startswith("f "):
            faces += 1
    return vertices, faces


def _refused(op, args):
    try:
        call(op, args)
    except OpsError as exc:
        return exc
    raise AssertionError("%s accepted an argument set it should refuse" % op)


# --------------------------------------------------------------------------- #
# vehicle
# --------------------------------------------------------------------------- #


def vehicle_spec_is_deterministic():
    first = call("vehicle_spec", dict(VEHICLE))
    second = call("vehicle_spec", dict(VEHICLE))
    other = call("vehicle_spec", dict(VEHICLE, height=1600.0))
    want(first["specHash"] == second["specHash"], "the same spec must hash the same")
    want(first["specHash"] != other["specHash"], "a different height must change the hash")
    want(first["spec"]["sections"] == 9, "the section count must survive normalisation")
    derived = first["derived"]
    want(_close(derived["frontAxle"], 2700.0 / 2.0), "the front axle sits half a wheelbase forward")
    want(_close(derived["rearAxle"], -2700.0 / 2.0), "the rear axle sits half a wheelbase back")
    want(_close(derived["bodyBottom"], 2.0 * 320.0 * 0.275), "ground clearance follows the wheel radius")
    want(_close(derived["bodyHeight"], 1500.0 - derived["bodyBottom"]), "the body height is bodyTop - bodyBottom")
    want(derived["hoodTopZ"] > derived["bodyBottom"], "the hood must sit above the body floor")
    want(derived["trunkTopZ"] > derived["hoodTopZ"], "a sedan's tail deck sits above its hood")
    want(0.0 < derived["roofTaper"] <= 1.0, "the roof taper is a fraction")
    want(first["units"] == "mm", "the units are millimetres")


def vehicle_spec_refuses_a_long_wheelbase():
    exc = _refused("vehicle_spec", dict(VEHICLE, wheelbase=5000.0))
    want(exc.code == "BAD_SPEC", "a wheelbase longer than the car must be BAD_SPEC, got %s" % exc.code)


def vehicle_sections_slice_the_body():
    result = call("vehicle_sections", dict(VEHICLE))
    want(result["count"] == VEHICLE["sections"], "one station per declared section")
    want(result["axis"] == "X", "the body is sliced along X")
    want(result["symmetric"] is True, "the sections must mirror about X = 0")
    want(_close(result["maxWidth"], VEHICLE["width"]), "the widest station is the body width")
    want(
        _close(result["step"], VEHICLE["length"] / (VEHICLE["sections"] - 1)),
        "the station step is length / (sections - 1)",
    )
    want(_close(result["span"]["from"], -VEHICLE["length"] / 2.0), "the first station is the tail")
    want(_close(result["span"]["to"], VEHICLE["length"] / 2.0), "the last station is the nose")
    stations = result["stations"]
    for index, station in enumerate(stations):
        want(station["index"] == index, "stations are numbered in order")
        want(_close(station["height"], station["top"] - station["bottom"], 1e-3), "height is top - bottom")
        want(_close(station["centreZ"], (station["top"] + station["bottom"]) / 2.0, 1e-3), "centreZ is the midpoint")
        want(_close(station["halfWidth"], station["width"] / 2.0, 1e-3), "halfWidth is width / 2")
        want(station["width"] <= VEHICLE["width"] + 1e-6, "no station is wider than the body")
    for left, right in zip(stations, reversed(stations)):
        want(_close(left["width"], right["width"]), "the section widths must mirror")
        want(_close(left["x"], -right["x"]), "the station positions must mirror about X = 0")
    # the roofline is deliberately asymmetric: the hood sits lower than the trunk
    want(stations[0]["top"] > stations[-1]["top"], "the trunk of a sedan sits above the hood")


def vehicle_regions_name_the_body_parts():
    result = call("vehicle_regions", dict(VEHICLE))
    names = set(result["names"])
    for expected in ("hood", "cabin", "trunk"):
        want(expected in names, "the %s region must be named" % expected)
    want("wheelArchFront" in names and "wheelArchRear" in names, "both wheel arches must be regions")
    tiling = result["tiling"]
    want(tiling["coversBody"] is True, "the regions must cover the whole body footprint")
    want(tiling["gaps"] == [], "the region tiling must not leave gaps")
    want(_close(tiling["from"], -VEHICLE["length"] / 2.0), "the tiling starts at the tail")
    want(_close(tiling["to"], VEHICLE["length"] / 2.0), "the tiling ends at the nose")
    front_axle = VEHICLE["wheelbase"] / 2.0
    for row in result["regions"]:
        want(row["xMin"] <= row["xMax"], "%s must have xMin <= xMax" % row["region"])
        want(row["yMin"] <= row["yMax"], "%s must have yMin <= yMax" % row["region"])
        want(row["zMin"] <= row["zMax"], "%s must have zMin <= zMax" % row["region"])
        want(-VEHICLE["length"] / 2.0 - 1e-6 <= row["xMin"], "%s starts inside the body" % row["region"])
        want(row["xMax"] <= VEHICLE["length"] / 2.0 + 1e-6, "%s ends inside the body" % row["region"])
    front = [row for row in result["regions"] if row["region"] == "wheelArchFront"][0]
    want(front["xMin"] <= front_axle <= front["xMax"], "the front arch must straddle the front axle")


def vehicle_panels_tile_every_face():
    loft = call("vehicle_loft", {"name": "car_loft", "spec": dict(VEHICLE), "dry_run": True})
    panels = call("vehicle_panels", dict(VEHICLE))
    # the panels split the lofted body surface, so the two stages must agree face for face
    want(
        panels["totalFaces"] == loft["counts"]["faces"],
        "the panels cover %d faces but the loft has %d" % (panels["totalFaces"], loft["counts"]["faces"]),
    )
    want(panels["covered"] == panels["totalFaces"], "every face must belong to a panel")
    want(panels["contiguous"] is True, "the panel ranges must be contiguous")
    want(panels["indexBase"]["faces"] == 0, "face ranges are 0-based")
    want(panels["indexBase"]["objFace"] == 1, "OBJ face indices are 1-based")
    rows = panels["panels"]
    want(len(rows) >= 3, "at least trunk, cabin and hood panels")
    want(rows[0]["faceStart"] == 0, "the first panel starts at face 0")
    want(rows[-1]["faceEnd"] == panels["totalFaces"] - 1, "the last panel ends at the last face")
    for index, row in enumerate(rows):
        want(row["faceStart"] <= row["faceEnd"], "panel %s must span at least one face" % row["panel"])
        want(row["faces"] == row["faceEnd"] - row["faceStart"] + 1, "the face count must match the range")
        want(row["region"] in {"trunk", "cabin", "hood"}, "unexpected panel region %r" % row["region"])
        if index:
            want(row["faceStart"] == rows[index - 1]["faceEnd"] + 1, "panel ranges must not overlap or skip")


def vehicle_loft_closes_the_shell():
    spec = call("vehicle_spec", dict(VEHICLE))
    result = call("vehicle_loft", {"name": "car_loft", "spec": dict(VEHICLE), "formats": ["obj"], "out_dir": scratch_dir("veh-loft")})
    ring = result["ringSize"]
    count = result["counts"]["stations"]
    want(result["specHash"] == spec["specHash"], "the loft must report the same specHash")
    want(result["counts"]["vertices"] == ring * count, "one ring of %d per station" % ring)
    want(result["counts"]["quads"] == ring * (count - 1), "one quad band per station gap per ring edge")
    want(result["counts"]["triangles"] == 2 * (ring - 2), "two n-gon caps of %d triangles each" % (ring - 2))
    want(
        result["counts"]["faces"] == result["counts"]["quads"] + result["counts"]["triangles"],
        "every face is either a band quad or a cap triangle",
    )
    want(result["closed"] is True, "the loft must be a closed shell")
    want(result["boundaryEdges"] == 0, "a closed shell has no boundary edges")
    want(result["nonManifoldEdges"] == 0, "a swept ring has no non-manifold edges")
    want(result["degenerateFaces"] == 0, "no zero-area faces")
    want(result["volume"] > 0.0, "the closed shell must enclose a volume")
    size = result["bounds"]["size"]
    want(_close(size[0], VEHICLE["length"]), "the shell spans the car length")
    want(_close(size[1], VEHICLE["width"]), "the shell spans the car width")
    want(_close(size[2], spec["derived"]["bodyHeight"]), "the shell is the body, without the wheels")


def vehicle_base_counts_follow_the_wheels():
    result = call("vehicle_base", {"name": "car", "spec": dict(VEHICLE), "segments": 16, "out_dir": scratch_dir("veh-base")})
    segments = result["segments"]
    want(result["counts"]["parts"] == 5, "one body plus four wheels")
    want(result["counts"]["vertices"] == 8 + 4 * 2 * segments, "box plus four cylinders of %d segments" % segments)
    want(result["counts"]["faces"] == 6 + 4 * (segments + 2), "six box quads plus four capped cylinders")
    size = result["bounds"]["size"]
    want(_close(size[0], VEHICLE["length"]), "the massing box spans the car length")
    want(_close(size[1], VEHICLE["width"]), "the massing box is the car width")
    want(_close(size[2], VEHICLE["height"]), "the body plus the wheels is the car height")
    want(_close(result["bounds"]["min"][2], 0.0), "the wheels must touch Z = 0")
    ids = [part["id"] for part in result["parts"]]
    want(ids[0] == "body", "the body is the first part")
    want(sorted(ids[1:]) == ["wheel_fl", "wheel_fr", "wheel_rl", "wheel_rr"], "four named wheels")


def vehicle_base_writes_the_delivery_set():
    out_dir = scratch_dir("veh-write")
    result = call(
        "vehicle_base",
        {"name": "car", "spec": dict(VEHICLE), "segments": 12, "formats": ["obj", "glb"], "out_dir": out_dir},
    )
    files = result["files"]
    for key in ("obj", "glb", "sidecar"):
        want(key in files, "the base stage must write a %s" % key)
        want(os.path.getsize(files[key]["path"]) > 0, "the %s must not be empty" % key)
    vertices, faces = _obj_counts(files["obj"]["path"])
    want(vertices == result["counts"]["vertices"], "the OBJ vertex count must match the report")
    want(faces == result["counts"]["faces"], "the OBJ face count must match the report")
    with open(files["sidecar"]["path"], "r", encoding="utf-8") as handle:
        sidecar = json.load(handle)
    want(sidecar["kind"] == "vehicle", "the sidecar declares the vehicle family")
    want(sidecar["stage"] == "base", "the sidecar declares the base stage")
    want(sidecar["specHash"] == result["specHash"], "the sidecar carries the specHash")
    want(sidecar["units"] == "mm", "the sidecar declares millimetres")
    want(sidecar["counts"]["vertices"] == result["counts"]["vertices"], "the sidecar repeats the counts")
    want(len(sidecar["parts"]) == 5, "the sidecar lists every part")


def vehicle_fit_reports_deltas():
    result = call("vehicle_fit", {"spec": dict(VEHICLE), "target": {"length": 4700.0, "width": 1800.0}})
    rows = {row["dimension"]: row for row in result["dimensions"]}
    want(_close(rows["length"]["delta"], 100.0), "4700 - 4600 = +100 mm")
    want(_close(rows["length"]["deltaPct"], round(100.0 / 4600.0 * 100.0, 4)), "the delta is reported as a percentage")
    want(_close(rows["width"]["delta"], -50.0), "1800 - 1850 = -50 mm")
    want(result["verdict"]["ok"] is False, "the default tolerance of %s mm is exceeded" % result["defaultTolerance"])
    want(sorted(result["verdict"]["failed"]) == ["length", "width"], "both dimensions must fail")
    relaxed = call(
        "vehicle_fit",
        {"spec": dict(VEHICLE), "target": {"length": 4700.0}, "tolerances": {"length": 200.0}},
    )
    want(relaxed["verdict"]["ok"] is True, "a 200 mm tolerance passes a 100 mm delta")
    want(relaxed["verdict"]["failed"] == [], "nothing fails once the tolerance is relaxed")


def vehicle_package_refuses_a_missing_stage():
    out_dir = scratch_dir("veh-package")
    base = call("vehicle_base", {"name": "car", "spec": dict(VEHICLE), "out_dir": out_dir, "formats": ["obj"]})
    args = {
        "name": "car",
        "spec": dict(VEHICLE),
        "required": ["base", "loft"],
        "artifacts": [{"stage": "base", "path": base["files"]["obj"]["path"]}],
        "out_dir": out_dir,
    }
    exc = _refused("vehicle_package", args)
    want(exc.code == "MISSING_STAGE", "a missing loft must be MISSING_STAGE, got %s" % exc.code)
    want("loft" in str(exc), "the error must name the missing stage")

    loft = call("vehicle_loft", {"name": "car_loft", "spec": dict(VEHICLE), "out_dir": out_dir, "formats": ["obj"]})
    args["artifacts"].append({"stage": "loft", "path": loft["files"]["obj"]["path"]})
    result = call("vehicle_package", args)
    want(result["delivered"] is True, "a complete package is delivered")
    want(result["missing"] == [], "nothing is missing once both stages are listed")
    want(os.path.isfile(result["manifest"]["path"]), "the manifest must be written")
    with open(result["manifest"]["path"], "r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    want(manifest["kind"] == "vehicle-package", "the manifest declares itself")
    want(manifest["specHash"] == base["specHash"], "the manifest repeats the specHash")
    want(sorted(manifest["required"]) == ["base", "loft"], "the manifest records what was required")
    want(sorted(row["stage"] for row in result["stages"]) == ["base", "loft"], "both stages are listed")
    for row in result["stages"]:
        want(os.path.isfile(row["path"]), "the %s artifact must exist on disk" % row["stage"])
        want(row["bytes"] > 0, "the %s artifact must have content" % row["stage"])


def vehicle_selftest_is_green():
    result = call("vehicle_selftest", {})
    want(result["ok"] is True, "the vehicle selftest must be green without bpy")
    want(result["failed"] == 0, "no failed vehicle cases")
    want(result["passed"] == len(result["cases"]), "every case is counted")
    for case in result["cases"]:
        want(case["ok"], "vehicle case %r failed: %s" % (case["name"], case["detail"]))
    return result["passed"]


def vehicle_help_states_the_non_goals():
    result = call("vehicle_help", {})
    want(len(result["ops"]) == 10, "the vehicle family has ten ops")
    want(len(result["nonGoals"]) >= 3, "the help must spell out the non-goals")
    blob = json.dumps(result).lower()
    for word in ("aero", "suspension", "uv"):
        want(word in blob, "the help must mention %r among the non-goals" % word)


# --------------------------------------------------------------------------- #
# human
# --------------------------------------------------------------------------- #


def human_spec_is_deterministic():
    first = call("human_spec", dict(HUMAN))
    second = call("human_spec", dict(HUMAN))
    other = call("human_spec", dict(HUMAN, height=1600.0))
    want(first["specHash"] == second["specHash"], "the same human spec must hash the same")
    want(first["specHash"] != other["specHash"], "a different height must change the hash")
    derived = first["derived"]
    want(_close(derived["headHeight"], 1750.0 / 7.5), "head height is height / head units")
    want(_close(derived["headWidth"], 1750.0 / 7.5 * 0.62), "head width follows the head height")
    want(_close(derived["armSpan"], 1750.0), "arm span equals the height by construction")
    want(_close(derived["chestTop"], 1750.0 - 1750.0 / 7.5), "the chest top is one head below the crown")
    want(_close(derived["torsoBottom"], 0.53 * 1750.0), "leg length defaults to 0.53 of the height")
    want(
        _close(derived["torsoHeight"], derived["chestTop"] - derived["torsoBottom"]),
        "the torso is whatever is left between the legs and the chest top",
    )
    want(first["spec"]["limbStyle"] == "box", "the default limb style is a box")
    want(_close(first["proportions"]["headUnits"], 7.5), "the figure is 7.5 heads tall")


def human_spec_refuses_bad_proportions():
    for bad in ({"height": 100.0}, {"height": 1750.0, "headUnits": 3.0}, {"height": 1750.0, "legLength": 1600.0}):
        exc = _refused("human_spec", dict(bad))
        want(exc.code == "BAD_SPEC", "%r must be BAD_SPEC, got %s" % (bad, exc.code))


def human_unknown_limb_style_is_not_implemented():
    exc = _refused("human_spec", {"limbStyle": "nurbs"})
    want(exc.code == "NOT_IMPLEMENTED", "an unknown limb style is NOT_IMPLEMENTED, got %s" % exc.code)
    want("box" in (exc.hint or ""), "the hint must name the implemented styles")
    want("cylinder" in (exc.hint or ""), "the hint must name every implemented style")


def human_base_matches_the_spec():
    from ops import blockoutn

    result = call("human_base", {"name": "figure", "spec": dict(HUMAN), "out_dir": scratch_dir("hum-base")})
    spec = call("human_spec", dict(HUMAN))
    derived = spec["derived"]
    sphere_vertices, sphere_faces = blockoutn._prim_sphere([1.0, 1.0, 1.0], result["segments"], result["rings"])
    want(result["counts"]["parts"] == 6, "torso, head, two arms, two legs")
    want(result["counts"]["vertices"] == 5 * 8 + len(sphere_vertices), "five boxes plus one sphere")
    want(result["counts"]["faces"] == 5 * 6 + len(sphere_faces), "five boxes plus one sphere")
    size = result["bounds"]["size"]
    want(_close(size[0], derived["armSpan"]), "the T-pose arm span is the width")
    want(_close(size[1], derived["torsoDepth"]), "the torso depth is the depth")
    want(_close(size[2], HUMAN["height"]), "the figure is exactly as tall as its spec")
    want(_close(result["bounds"]["min"][2], 0.0), "the feet stand on Z = 0")
    want(result["specHash"] == spec["specHash"], "the base must report the specHash")
    ranges = result["ranges"]
    want(sorted(ranges) == ["arm_l", "arm_r", "head", "leg_l", "leg_r", "torso"], "one range per part")
    for part, (start, end) in ranges.items():
        want(0 <= start <= end < result["counts"]["vertices"], "range %s must stay inside the mesh" % part)


def human_base_writes_the_delivery_set():
    out_dir = scratch_dir("hum-write")
    result = call("human_base", {"name": "figure", "spec": dict(HUMAN), "out_dir": out_dir})
    files = result["files"]
    for key in ("obj", "glb", "sidecar"):
        want(key in files and os.path.getsize(files[key]["path"]) > 0, "the %s must be written" % key)
    with open(files["sidecar"]["path"], "r", encoding="utf-8") as handle:
        sidecar = json.load(handle)
    want(sidecar["kind"] == "human", "the sidecar declares the human family")
    want(sidecar["stage"] == "base", "the sidecar declares the base stage")
    want(sidecar["specHash"] == result["specHash"], "the sidecar carries the specHash")
    vertices, faces = _obj_counts(files["obj"]["path"])
    want(vertices == result["counts"]["vertices"], "the OBJ vertex count must match the report")
    want(faces == result["counts"]["faces"], "the OBJ face count must match the report")


def human_head_reports_its_landmarks():
    result = call("human_head", {"name": "figure_head", "spec": dict(HUMAN), "out_dir": scratch_dir("hum-head")})
    derived = call("human_spec", dict(HUMAN))["derived"]
    head_height = derived["headHeight"]
    landmarks = result["landmarks"]
    want(_close(landmarks["chinZ"], 0.0), "the standalone head stands on Z = 0")
    want(_close(landmarks["crownZ"], head_height), "the crown is one head height up")
    want(_close(landmarks["eyeLineZ"], head_height / 2.0), "the eye line bisects the head")
    want(_close(landmarks["headWidth"], derived["headWidth"]), "the landmark width comes from the spec")
    want(_close(landmarks["headDepth"], derived["headDepth"]), "the landmark depth comes from the spec")
    want(_close(landmarks["heightRatio"], 1.0 / 7.5), "the head is 1/7.5 of the figure")
    want(result["matches"] is True, "the built head must agree with the landmarks it reports")
    want(result["counts"]["parts"] == 1, "the head stage builds one part")
    size = result["bounds"]["size"]
    want(_close(size[2], head_height), "the head mesh is exactly one head tall")


def human_measure_agrees_between_spec_and_mesh():
    out_dir = scratch_dir("hum-measure")
    base = call("human_base", {"name": "figure", "spec": dict(HUMAN), "out_dir": out_dir})
    vertices = _obj_vertices(base["files"]["obj"]["path"])
    ranges = base["ranges"]
    result = call(
        "human_measure",
        {
            "spec": dict(HUMAN),
            "mesh": {"vertices": vertices},
            "ranges": {
                "head": ranges["head"],
                "torso": ranges["torso"],
                "arms": [ranges["arm_l"], ranges["arm_r"]],
                "legs": [ranges["leg_l"], ranges["leg_r"]],
            },
        },
    )
    spec_side = result["spec"]
    mesh_side = result["mesh"]
    want(_close(spec_side["totalHeight"], HUMAN["height"]), "the spec reports the declared height")
    want(_close(spec_side["headHeight"], 1750.0 / 7.5), "the spec head height is height / head units")
    want(_close(spec_side["armSpan"], HUMAN["height"]), "the spec arm span is the height")
    want(_close(mesh_side["totalHeight"], HUMAN["height"]), "the mesh measures the declared height")
    want(_close(mesh_side["headHeight"], 1750.0 / 7.5), "the measured head height matches the spec")
    want(_close(mesh_side["armSpan"], HUMAN["height"]), "the measured arm span matches the spec")
    want(_close(mesh_side["legLength"], 0.53 * 1750.0), "the measured leg length matches the spec")
    want(result["missingRanges"] == [], "every group was supplied")
    for name, row in result["delta"].items():
        want(_close(row["delta"], 0.0), "%s must not drift between the spec and the mesh" % name)
    want(result["agreement"]["ok"] is True, "the two measurement paths must agree")


def human_measure_without_ranges_says_what_it_cannot_measure():
    out_dir = scratch_dir("hum-bare")
    base = call("human_base", {"name": "figure", "spec": dict(HUMAN), "out_dir": out_dir})
    vertices = _obj_vertices(base["files"]["obj"]["path"])
    result = call("human_measure", {"mesh": {"vertices": vertices}})
    want(result["spec"] is None, "no spec was given")
    want(_close(result["mesh"]["totalHeight"], HUMAN["height"]), "the overall height is still measurable")
    want(result["mesh"]["headHeight"] is None, "a head height needs a head range")
    want(sorted(result["missingRanges"]) == ["arms", "head", "legs", "torso"], "every group is reported missing")
    want(result["notes"], "the result must explain what it could not measure")


def human_measure_refuses_bad_input():
    unknown = _refused("human_measure", {"mesh": {"vertices": [[0, 0, 0], [1, 1, 1]]}, "ranges": {"wing": [0, 1]}})
    want(unknown.code == "BAD_ARGS", "an unknown range group is BAD_ARGS, got %s" % unknown.code)
    outside = _refused("human_measure", {"mesh": {"vertices": [[0, 0, 0], [1, 1, 1]]}, "ranges": {"head": [0, 9]}})
    want(outside.code == "BAD_ARGS", "a range past the mesh is BAD_ARGS, got %s" % outside.code)
    missing = _refused("human_measure", {})
    want(missing.code == "BAD_ARGS", "neither spec nor mesh is BAD_ARGS, got %s" % missing.code)
    path = _refused("human_measure", {"mesh": "figure.obj"})
    want(path.code == "NOT_IMPLEMENTED", "reading a mesh path is NOT_IMPLEMENTED, got %s" % path.code)


def human_selftest_is_green():
    result = call("human_selftest", {})
    want(result["ok"] is True, "the human selftest must be green without bpy")
    want(result["failed"] == 0, "no failed human cases")
    want(result["passed"] == len(result["cases"]), "every case is counted")
    for case in result["cases"]:
        want(case["ok"], "human case %r failed: %s" % (case["name"], case["detail"]))
    return result["passed"]


def human_help_states_the_non_goals():
    result = call("human_help", {})
    want(len(result["ops"]) == 6, "the human family has six ops")
    want(len(result["nonGoals"]) >= 3, "the help must spell out the non-goals")
    blob = json.dumps(result).lower()
    for word in ("rigging", "skinning", "face topology"):
        want(word in blob, "the help must mention %r among the non-goals" % word)


# --------------------------------------------------------------------------- #
# shared
# --------------------------------------------------------------------------- #


def unknown_arguments_are_refused():
    exc = _refused("vehicle_spec", dict(VEHICLE, bogusKey=1))
    want(exc.code == "BAD_ARGS", "an unknown key is BAD_ARGS, got %s" % exc.code)
    want("bogusKey" in str(exc), "the error must name the offending key")
    human = _refused("human_spec", dict(HUMAN, nope=2))
    want(human.code == "BAD_ARGS", "the human family refuses unknown keys too")
    want("nope" in str(human), "the error must name the offending human key")


CHECKS = [
    ("vehicle_spec_is_deterministic", vehicle_spec_is_deterministic),
    ("vehicle_spec_refuses_a_long_wheelbase", vehicle_spec_refuses_a_long_wheelbase),
    ("vehicle_sections_slice_the_body", vehicle_sections_slice_the_body),
    ("vehicle_regions_name_the_body_parts", vehicle_regions_name_the_body_parts),
    ("vehicle_panels_tile_every_face", vehicle_panels_tile_every_face),
    ("vehicle_loft_closes_the_shell", vehicle_loft_closes_the_shell),
    ("vehicle_base_counts_follow_the_wheels", vehicle_base_counts_follow_the_wheels),
    ("vehicle_base_writes_the_delivery_set", vehicle_base_writes_the_delivery_set),
    ("vehicle_fit_reports_deltas", vehicle_fit_reports_deltas),
    ("vehicle_package_refuses_a_missing_stage", vehicle_package_refuses_a_missing_stage),
    ("vehicle_selftest_is_green", vehicle_selftest_is_green),
    ("vehicle_help_states_the_non_goals", vehicle_help_states_the_non_goals),
    ("human_spec_is_deterministic", human_spec_is_deterministic),
    ("human_spec_refuses_bad_proportions", human_spec_refuses_bad_proportions),
    ("human_unknown_limb_style_is_not_implemented", human_unknown_limb_style_is_not_implemented),
    ("human_base_matches_the_spec", human_base_matches_the_spec),
    ("human_base_writes_the_delivery_set", human_base_writes_the_delivery_set),
    ("human_head_reports_its_landmarks", human_head_reports_its_landmarks),
    ("human_measure_agrees_between_spec_and_mesh", human_measure_agrees_between_spec_and_mesh),
    ("human_measure_without_ranges_says_what_it_cannot_measure", human_measure_without_ranges_says_what_it_cannot_measure),
    ("human_measure_refuses_bad_input", human_measure_refuses_bad_input),
    ("human_selftest_is_green", human_selftest_is_green),
    ("human_help_states_the_non_goals", human_help_states_the_non_goals),
    ("unknown_arguments_are_refused", unknown_arguments_are_refused),
]
