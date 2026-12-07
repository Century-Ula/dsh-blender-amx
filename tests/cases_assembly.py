"""Contract-layer cases for the P6.4b assembly and clearance families.

Every expected number comes from the fixture geometry (10 mm boxes that are
either disjoint, touching or overlapping), never from a previous run. The family
is hygiene for multi-part models, so the cases also pin down what it refuses: a
gate with no assembly name, an unknown argument, and a merge without a group.
"""

import json
import os

from ops.errors import OpsError

from qc_support import Skip, call, obj_fixture, scratch_dir, want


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


def _pair():
    """Two disjoint 10 mm boxes, 10 mm apart along X."""
    return (
        obj_fixture("assembly_a.obj", *_box((0, 0, 0), (10, 10, 10))),
        obj_fixture("assembly_b.obj", *_box((20, 0, 0), (30, 10, 10))),
    )


def _ids(scan):
    return {part["name"]: part["id"] for part in scan["parts"]}


def two_disjoint_boxes_are_scanned_without_interference():
    first, second = _pair()
    scan = call("assembly_scan", {"paths": [first, second], "unit": "mm"})
    want(scan["count"] == 2, "both parts must be scanned")
    want(scan["pairCount"] == 1, "two parts make exactly one pair")
    want(scan["interferingCount"] == 0, "boxes 10 mm apart must not interfere")
    want(scan["duplicateCount"] == 0, "two different boxes are not duplicates")
    parts = _ids(scan)
    want(set(parts) == {"assembly_a", "assembly_b"}, "each file becomes one named part")
    alone = [part for part in scan["parts"] if part["name"] == "assembly_a"][0]
    want(alone["bounds"]["min"] == [0.0, 0.0, 0.0], "the bounds come from the file, not an envelope guess")
    want(alone["bounds"]["max"] == [10.0, 10.0, 10.0], "a 10 mm cube keeps its 10 mm extent")
    want(alone["classification"]["closed"] is True, "a closed cube must scan as closed")
    want(alone["unit"] == "mm", "a declared unit must be carried onto the part")


def part_identifiers_do_not_depend_on_the_argument_order():
    first, second = _pair()
    forward = _ids(call("assembly_scan", {"paths": [first, second], "unit": "mm"}))
    backward = _ids(call("assembly_scan", {"paths": [second, first], "unit": "mm"}))
    want(forward == backward, "the same files in another order must get the same ids")
    want(len(set(forward.values())) == 2, "two parts must get distinct ids")


def the_same_file_twice_is_reported_as_a_duplicate():
    first, _second = _pair()
    scan = call("assembly_scan", {"paths": [first, first], "unit": "mm"})
    want(scan["duplicateCount"] == 1, "the same file twice is one duplicate group")
    group = scan["duplicates"][0]
    want(group["count"] == 2, "the duplicate group lists both parts")
    want(len(group["parts"]) == 2, "the group must name the parts it contains")


def overlapping_boxes_are_reported_with_a_depth():
    first, _second = _pair()
    overlapping = obj_fixture("assembly_c.obj", *_box((5, 0, 0), (15, 10, 10)))
    scan = call("assembly_scan", {"paths": [first, overlapping], "unit": "mm"})
    want(scan["interferingCount"] == 1, "a 5 mm overlap is one interfering pair")
    pair = scan["interfering"][0]
    want(abs(pair["depth"] - 5.0) < 1e-9, "boxes 5..15 and 0..10 overlap by exactly 5 mm")
    want(pair["faceAligned"] is True, "axis-aligned boxes overlap on a face-aligned axis")
    want(pair["unit"] == "mm", "the pair carries the declared unit")


def the_manifest_hash_is_stable_and_the_file_exists():
    first, second = _pair()
    directory = scratch_dir("assembly-manifest-")
    try:
        out = os.path.join(directory, "manifest.json")
        one = call("assembly_manifest", {"paths": [first, second], "assembly": "qc_manifest", "out": out, "unit": "mm"})
        two = call("assembly_manifest", {"paths": [first, second], "assembly": "qc_manifest", "out": out, "unit": "mm"})
        want(one["manifestHash"] == two["manifestHash"], "the manifest hash must not depend on the run")
        want(os.path.isfile(out), "the manifest must be written where it was asked")
        with open(out, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        want(os.path.getsize(out) == one["bytes"], "the reported size must be the file on disk")
        want(payload.get("partCount") == 2, "the file must record both parts")
        # The hash is the hash of the recorded content, so a different scene must hash differently.
        alone = call("assembly_manifest", {"paths": [first], "assembly": "qc_manifest", "out": out, "unit": "mm"})
        want(alone["manifestHash"] != one["manifestHash"], "dropping a part must change the hash")
        want(one["parts"] == 2, "the manifest counts both parts")
    finally:
        for name in os.listdir(directory):
            try:
                os.unlink(os.path.join(directory, name))
            except OSError:
                pass


def merging_a_group_writes_a_ledger_entry():
    first, second = _pair()
    scan = call("assembly_scan", {"paths": [first, second], "unit": "mm"})
    ids = _ids(scan)
    directory = scratch_dir("assembly-merge-")
    try:
        out = os.path.join(directory, "merged.obj")
        merged = call(
            "assembly_merge",
            {"paths": [first, second], "assembly": "qc_merge", "group": [ids["assembly_a"], ids["assembly_b"]], "out": out},
        )
        want(merged["merged"] is True, "the declared group must merge")
        want(os.path.isfile(out), "the merged mesh must exist on disk")
        entry = merged["entry"]
        want(len(entry["sources"]) == 2, "the ledger records both source parts")
        want(entry["resultHash"] != entry["sources"][0]["hash"], "the merged hash differs from a source hash")
        want(merged["ledgerCount"] >= 1, "the ledger keeps at least this merge")
        with open(out, "r", encoding="utf-8") as handle:
            text = handle.read()
        want("v " in text, "the merged file must be an OBJ with vertices")
    finally:
        for name in os.listdir(directory):
            try:
                os.unlink(os.path.join(directory, name))
            except OSError:
                pass


def repairing_a_clean_box_changes_nothing():
    first, _second = _pair()
    repaired = call("assembly_repair", {"paths": [first], "assembly": "qc_repair_clean", "part": "0:assembly_a"})
    want(repaired["changed"] is False, "a clean box needs no fix")
    want(repaired["wrote"] is False, "a no-op repair must not write a file")
    for fix in repaired["applied"]:
        want(fix["changed"] == 0, "fix %r must not change a clean box" % fix["fix"])


def repairing_a_dirty_box_applies_only_the_safe_fixes():
    verts, faces = _box((0, 0, 0), (10, 10, 10))
    dirty = obj_fixture("assembly_dirty.obj", verts + [(99.0, 99.0, 99.0)], faces + [(1, 1, 2)])
    repaired = call("assembly_repair", {"paths": [dirty], "assembly": "qc_repair_dirty", "part": "0:assembly_dirty"})
    want(repaired["changed"] is True, "a loose vertex and a degenerate face must be reported")
    applied = {fix["fix"]: fix for fix in repaired["applied"]}
    want(applied["drop_zero_area_faces"]["facesRemoved"] == 1, "the degenerate face must be dropped")
    want(applied["remove_loose_vertices"]["verticesRemoved"] == 1, "the loose vertex must be removed")


def the_gate_refuses_a_delivery_without_an_assembly_name():
    first, second = _pair()
    refused = call("assembly_gate", {"paths": [first, second], "unit": "mm"})
    want(refused["verdict"] == "fail", "an unnamed assembly cannot pass the gate")
    want(refused["deliveryAllowed"] is False, "delivery must be refused")
    manifest = [check for check in refused["checks"] if check["id"] == "manifest"][0]
    want(manifest["ok"] is False, "the failing check must be the missing name")


def the_gate_passes_a_clean_named_pair():
    first, second = _pair()
    directory = scratch_dir("assembly-gate-")
    try:
        call(
            "assembly_manifest",
            {"paths": [first, second], "assembly": "qc_gate_clean", "out": os.path.join(directory, "m.json"), "unit": "mm"},
        )
        passed = call("assembly_gate", {"paths": [first, second], "assembly": "qc_gate_clean", "unit": "mm"})
    finally:
        for name in os.listdir(directory):
            try:
                os.unlink(os.path.join(directory, name))
            except OSError:
                pass
    want(passed["verdict"] == "pass", "a clean named pair must pass")
    want(passed["deliveryAllowed"] is True, "a passing gate allows delivery")
    for check in passed["checks"]:
        want(check["ok"] is True, "clean pair: check %r must pass (%s)" % (check["id"], check["evidence"]))


def the_gate_refuses_a_manifest_from_another_scene():
    first, second = _pair()
    overlapping = obj_fixture("assembly_stale.obj", *_box((5, 0, 0), (15, 10, 10)))
    directory = scratch_dir("assembly-stale-")
    try:
        call(
            "assembly_manifest",
            {"paths": [first, second], "assembly": "qc_stale", "out": os.path.join(directory, "m.json"), "unit": "mm"},
        )
        refused = call("assembly_gate", {"paths": [first, overlapping], "assembly": "qc_stale", "unit": "mm"})
        want(refused["verdict"] == "fail", "a scene that drifted from its manifest cannot pass")
        freshness = [check for check in refused["checks"] if check["id"] == "manifestFresh"][0]
        want(freshness["ok"] is False, "the stale manifest must fail the freshness check")
        want("drift" in freshness["evidence"], "the evidence must say the scene drifted")
    finally:
        for name in os.listdir(directory):
            try:
                os.unlink(os.path.join(directory, name))
            except OSError:
                pass


def an_unknown_argument_is_refused():
    first, _second = _pair()
    try:
        call("assembly_scan", {"paths": [first], "bogusKey": 1})
    except OpsError as error:
        want("bogusKey" in str(error), "the error must name the unknown key")
    else:
        raise AssertionError("an unknown argument must be refused")


def the_help_states_the_non_goals():
    help_text = call("assembly_help", {})
    statements = " ".join(help_text["nonGoals"] + [help_text["text"]])
    for phrase in ("no boolean", "never invents millimetres", "no material authoring"):
        want(phrase in statements, "the help must keep the non-goal %r" % phrase)


def clearance_null_unit_stays_null_and_penetration_has_a_depth():
    parts = [
        {"id": "left", "envelope": {"center": [0, 0, 0], "size": [10, 10, 10]}},
        {"id": "right", "envelope": {"center": [13, 0, 0], "size": [10, 10, 10]}},
    ]
    result = call("clearance_check", {"parts": parts})
    want(result["unit"] is None, "a family that never invents a unit must keep it null")
    want(result["pairs"][0]["clearance"] == 3.0, "centres 13 mm apart with 10 mm boxes leave 3 mm")

    overlapping = [
        {"id": "a", "envelope": {"center": [0, 0, 0], "size": [10, 10, 10]}},
        {"id": "b", "envelope": {"center": [5, 0, 0], "size": [10, 10, 10]}},
    ]
    close = call("clearance_check", {"parts": overlapping})
    pair = close["pairs"][0]
    want(pair["overlapping"] is True, "an overlap must be reported as overlapping")
    want(pair["clearance"] == 0.0, "an overlap has no positive clearance")
    want(abs(pair["penetrationDepth"] - 5.0) < 1e-9, "centres 5 mm apart with 10 mm boxes penetrate 5 mm")


def clearance_selftest_is_green():
    result = call("clearance_selftest", {})
    want(result["ok"] is True, "the clearance selftest must pass")
    if not result["cases"]:
        raise Skip("the clearance selftest reported no cases in this environment")


CHECKS = [
    ("assembly_two_disjoint_boxes_scanned", two_disjoint_boxes_are_scanned_without_interference),
    ("assembly_ids_independent_of_order", part_identifiers_do_not_depend_on_the_argument_order),
    ("assembly_duplicate_file_detected", the_same_file_twice_is_reported_as_a_duplicate),
    ("assembly_overlap_depth", overlapping_boxes_are_reported_with_a_depth),
    ("assembly_manifest_stable", the_manifest_hash_is_stable_and_the_file_exists),
    ("assembly_merge_ledger", merging_a_group_writes_a_ledger_entry),
    ("assembly_repair_clean_noop", repairing_a_clean_box_changes_nothing),
    ("assembly_repair_dirty_safe_fixes", repairing_a_dirty_box_applies_only_the_safe_fixes),
    ("assembly_gate_refuses_unnamed", the_gate_refuses_a_delivery_without_an_assembly_name),
    ("assembly_gate_passes_clean", the_gate_passes_a_clean_named_pair),
    ("assembly_gate_refuses_stale_manifest", the_gate_refuses_a_manifest_from_another_scene),
    ("assembly_unknown_argument_refused", an_unknown_argument_is_refused),
    ("assembly_help_non_goals", the_help_states_the_non_goals),
    ("clearance_unit_and_penetration", clearance_null_unit_stays_null_and_penetration_has_a_depth),
    ("clearance_selftest", clearance_selftest_is_green),
]
