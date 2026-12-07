"""Contract-layer cases for the P6.6 audit family.

The audit family is "geometry facts a render hides". Three of its ops need bpy,
so those cases assert the refusal instead of pretending a scene was inspected:
an environment without bpy must produce OP_FAILED that names bpy. Every number
below is derived from the box fixtures (10 mm cubes that are stacked, 5 mm
apart, or 10 mm apart).
"""

from ops.errors import OpsError

from qc_support import call, obj_fixture, want


def _box(low, high):
    x0, y0, z0 = [float(value) for value in low]
    x1, y1, z1 = [float(value) for value in high]
    verts = [
        (x0, y0, z0),
        (x1, y0, z0),
        (x1, y1, z0),
        (x0, y1, z0),
        (x0, y0, z1),
        (x1, y0, z1),
        (x1, y1, z1),
        (x0, y1, z1),
    ]
    faces = [(1, 4, 3, 2), (5, 6, 7, 8), (1, 2, 6, 5), (2, 3, 7, 6), (3, 4, 8, 7), (4, 1, 5, 8)]
    return verts, faces


def _obj(name, *boxes):
    verts = []
    faces = []
    for low, high in boxes:
        part_verts, part_faces = _box(low, high)
        offset = len(verts)
        verts.extend(part_verts)
        faces.extend(tuple(index + offset for index in face) for face in part_faces)
    return obj_fixture(name, verts, faces)


def _part(name, low, high):
    return {"name": name, "envelope": {"min": list(low), "max": list(high)}}


def one_closed_box_is_one_island():
    path = _obj("audit_one.obj", ((0, 0, 0), (10, 10, 10)))
    result = call("audit_connectivity", {"obj": path})
    want(result["components"] == 1, "one box is one connected component")
    part = result["parts"][0]
    want(part["islands"][0]["vertices"] == 8, "the island keeps all eight vertices")
    want(part["islands"][0]["faces"] == 6, "the island keeps all six faces")
    want(part["isolated"] == [] and part["detached"] == [], "a lone box is not isolated from itself")
    want(result["unit"] is None, "a family that never invents a unit keeps it null")


def two_far_boxes_are_two_islands():
    path = _obj("audit_two.obj", ((0, 0, 0), (10, 10, 10)), ((100, 0, 0), (110, 10, 10)))
    result = call("audit_connectivity", {"obj": path})
    want(result["components"] == 2, "boxes 100 mm apart are two components")
    want(len(result["parts"][0]["islands"]) == 2, "each island is reported")
    gaps = [island["nearest"] for island in result["parts"][0]["islands"] if island["nearest"] is not None]
    want(len(gaps) == 1, "one of the two islands must record its nearest neighbour")
    want(abs(gaps[0]["gap"] - 90.0) < 1e-9, "the 90 mm air gap between the boxes must be measured")


def disjoint_envelopes_pass_interference():
    passed = call(
        "audit_interference",
        {"parts": [_part("a", (0, 0, 0), (10, 10, 10)), _part("b", (20, 0, 0), (30, 10, 10))]},
    )
    want(passed["verdict"] == "pass", "disjoint parts must pass")
    want(passed["pairs"] == 1, "the one declared pair is measured")
    want(passed["problems"] == [], "a clean scene has no problems")
    item = passed["items"][0]
    want(item["overlap"] is False, "disjoint envelopes do not overlap")
    want(item["class"] == "floating", "boxes 10 mm apart are classified as floating")
    want(abs(item["distance"] - 10.0) < 1e-9, "the distance must be the 10 mm gap")


def overlapping_envelopes_are_a_blocker():
    result = call(
        "audit_interference",
        {"parts": [_part("a", (0, 0, 0), (10, 10, 10)), _part("b", (5, 0, 0), (15, 10, 10))]},
    )
    want(result["verdict"] == "block", "an overlap must block")
    item = result["items"][0]
    want(item["class"] == "interference", "a 5 mm overlap is interference")
    want(abs(item["penetration"] - 5.0) < 1e-9, "the penetration depth must be the 5 mm overlap")
    codes = [finding["code"] for finding in result["findings"]]
    want("INTERFERENCE" in codes, "the findings must name INTERFERENCE")
    severity = [finding["severity"] for finding in result["findings"] if finding["code"] == "INTERFERENCE"][0]
    want(severity == "blocker", "interference blocks a delivery")


def a_box_inside_another_box_is_contained_not_interference():
    result = call(
        "audit_overlap",
        {"parts": [_part("outer", (0, 0, 0), (10, 10, 10)), _part("inner", (2, 2, 2), (8, 8, 8))]},
    )
    want(result["items"][0]["class"] == "contained", "a nested box is contained, not an accident")
    want(abs(result["items"][0]["contained"]["margin"] - 2.0) < 1e-9, "the margin must be the 2 mm wall")
    want(result["classes"] == {"contained": 1}, "the class tally must say contained")


def the_gate_passes_stacked_contact_and_blocks_a_floater():
    stacked = call(
        "audit_gate",
        {"parts": [_part("a", (0, 0, 0), (10, 10, 10)), _part("b", (0, 0, 10), (10, 10, 20))]},
    )
    want(stacked["verdict"] == "pass", "a stacked pair in contact must pass")
    want(stacked["blocking"] == 0, "a passing gate blocks nothing")

    floating = call(
        "audit_gate",
        {"parts": [_part("a", (0, 0, 0), (10, 10, 10)), _part("b", (20, 0, 50), (30, 10, 60))]},
    )
    want(floating["verdict"] == "block", "a part 50 mm above everything must block")
    codes = [finding["code"] for finding in floating["findings"]]
    want("FLOATING" in codes, "the blocking finding must be FLOATING")
    want(floating["counts"]["blocker"] == 0 and floating["counts"]["high"] >= 1, "a floater is high, not a blocker")


def the_measure_family_reports_the_distance_of_two_points():
    path = _obj("audit_measure.obj", ((0, 0, 0), (10, 10, 10)))
    measured = call(
        "audit_measure",
        {
            "obj": path,
            "features": [
                {"kind": "point", "at": [0, 0, 0], "name": "origin"},
                {"kind": "point", "at": [3, 4, 0], "name": "tip"},
            ],
            "queries": [{"a": "origin", "b": "tip"}],
        },
    )
    want(measured["count"] == 1, "one query is one measurement")
    want(abs(measured["queries"][0]["value"] - 5.0) < 1e-9, "a 3-4-5 triangle is exactly 5 units")
    want(measured["queries"][0]["unit"] is None, "no unit declared means a null unit")


def snap_floaters_leaves_a_far_floater_alone():
    result = call(
        "audit_snap_floaters",
        {"parts": [_part("a", (0, 0, 0), (10, 10, 10)), _part("b", (20, 0, 50), (30, 10, 60))]},
    )
    want(result["moved"] == [], "a far floater must not be moved")
    left = {item["part"]: item for item in result["left"]}
    want("a" in left and "b" in left, "both far parts must be left in place")
    want("exceeds snapTolerance" in left["a"]["reason"], "the reason must name the tolerance it exceeded")


def a_bpy_only_op_refuses_honestly():
    for op, args in (("audit_mesh", {}), ("audit_duplicates", {}), ("audit_scene", {})):
        try:
            call(op, args)
        except OpsError as error:
            want(error.code == "OP_FAILED", "%s must fail with OP_FAILED, got %s" % (op, error.code))
            want("bpy" in str(error), "%s must say bpy is missing, got %r" % (op, str(error)))
        else:
            raise AssertionError("%s must not pretend it inspected a scene without bpy" % op)


def the_help_names_what_is_deliberately_unchecked():
    text = call("audit_help", {})["text"]
    want("Deliberately not checked" in text, "the help must keep the deliberate gap list")
    want("normals direction" in text, "normals direction must stay a stated non-check")


CHECKS = [
    ("audit_connectivity_one_box", one_closed_box_is_one_island),
    ("audit_connectivity_two_islands", two_far_boxes_are_two_islands),
    ("audit_interference_disjoint", disjoint_envelopes_pass_interference),
    ("audit_interference_overlap", overlapping_envelopes_are_a_blocker),
    ("audit_overlap_contained", a_box_inside_another_box_is_contained_not_interference),
    ("audit_gate_contact_and_floater", the_gate_passes_stacked_contact_and_blocks_a_floater),
    ("audit_measure_point_distance", the_measure_family_reports_the_distance_of_two_points),
    ("audit_snap_leaves_far_floater", snap_floaters_leaves_a_far_floater_alone),
    ("audit_bpy_ops_refuse", a_bpy_only_op_refuses_honestly),
    ("audit_help_deliberate_gaps", the_help_names_what_is_deliberately_unchecked),
]
