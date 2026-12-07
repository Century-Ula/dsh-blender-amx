"""Checks for the `contract` op family (ops/contractn.py).

Every check builds its own assembly under a scratch state root, so the cases are
order-independent and never touch a real project store. The geometry is chosen so
the expected numbers are exact and can be asserted, not sampled: boxes are
axis-aligned except in the OBB case, where the expected margin is written as the
closed form (5 - 7/sqrt(2)) instead of a rounded literal.

`contract_qc.py` discovers CHECKS automatically; nothing here runs under Blender.
"""

import math
import os
import sys
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from qc_support import Skip, call, scratch_dir, want  # noqa: E402
from ops.errors import OpsError  # noqa: E402


# The store resolves its root once, from the environment. Point it at a temp
# directory before any op touches it, so a test run never litters the real store.
if not os.environ.get("AMX_STATE") and not os.environ.get("BLENDERCORE_STATE"):
    try:
        os.environ["AMX_STATE"] = scratch_dir("bc-contract-store-")
    except Skip:
        pass


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _asm(prefix):
    return "%s-%s" % (prefix, uuid.uuid4().hex[:10])


def _box(center, size):
    return {"size": list(size), "center": list(center)}


def _close(actual, expected, tol=1e-6):
    return actual is not None and abs(actual - expected) <= tol


def _want_close(actual, expected, tol, message):
    want(_close(actual, expected, tol), "%s (got %r, expected %r)" % (message, actual, expected))


def _raises(code, op, args):
    """Run an op that must fail and return the OpsError."""
    try:
        call(op, args)
    except OpsError as exc:
        want(
            exc.code == code,
            "expected %s from %s, got %s (%s)" % (code, op, exc.code, exc.message),
        )
        return exc
    raise AssertionError("%s was expected to fail with %s but succeeded" % (op, code))


def _status(name):
    return call("contract_status", {"assembly": name})


def _register(name, identifier, envelope, kind="part"):
    return call(
        "contract_register_component",
        {"assembly": name, "id": identifier, "kind": kind, "envelope": envelope},
    )


def _pairs(result):
    return {(item["a"], item["b"]): item for item in result["items"]}


# --------------------------------------------------------------------------- #
# registration
# --------------------------------------------------------------------------- #


def register_round_trips_through_status():
    name = _asm("qc-register")
    out = _register(name, "plate", _box([0, 0, 0], [20, 20, 20]), kind="plate")
    want(out["id"] == "plate", "registered id should come back, got %r" % (out["id"],))
    want(out["replaced"] is False, "a fresh registration is not a replacement")
    envelope = out["envelope"]
    want(envelope["type"] == "obb", "envelope should normalise to an obb, got %r" % (envelope["type"],))
    want(envelope["half"] == [10.0, 10.0, 10.0], "half extents should be 10, got %r" % (envelope["half"],))
    want(len(envelope["corners"]) == 8, "an obb has 8 corners")

    status = _status(name)
    want(status["registered"] is True, "status should see the assembly after registering")
    want(status["components"] == 1, "status should count 1 component, got %r" % (status["components"],))
    want(status["componentIds"] == ["plate"], "status should list the id, got %r" % (status["componentIds"],))
    want(status["stage"] == "draft", "a new assembly starts at draft, got %r" % (status["stage"],))
    want(status["unit"] is None, "a fresh assembly must not claim a unit")
    want(bool(status["unitNote"]) and "unitless" in status["unitNote"], "unitNote should say it is unitless")
    want(os.path.exists(status["storePath"]), "the store file should exist at %r" % (status["storePath"],))


def duplicate_component_is_refused_unless_overwrite():
    name = _asm("qc-duplicate")
    _register(name, "bracket", _box([0, 0, 0], [10, 10, 10]))
    _raises(
        "DUPLICATE_ID",
        "contract_register_component",
        {"assembly": name, "id": "bracket", "envelope": _box([0, 0, 0], [12, 12, 12])},
    )
    want(_status(name)["components"] == 1, "the refused duplicate must not add a component")

    replaced = call(
        "contract_register_component",
        {"assembly": name, "id": "bracket", "envelope": _box([0, 0, 5], [12, 12, 12]), "overwrite": True},
    )
    want(replaced["replaced"] is True, "overwrite:true should report a replacement")
    want(replaced["envelope"]["center"] == [0.0, 0.0, 5.0], "the new centre should be stored")
    want(_status(name)["components"] == 1, "replacing must not change the count")


def reset_requires_an_explicit_confirm():
    name = _asm("qc-reset")
    _register(name, "part", _box([0, 0, 0], [4, 4, 4]))
    _raises("BAD_ARGS", "contract_reset", {"assembly": name})
    want(_status(name)["components"] == 1, "a refused reset must not clear the store")

    out = call("contract_reset", {"assembly": name, "confirm": True, "unit": "mm"})
    want(out["reset"] is True and out["stage"] == "draft", "reset should start a clean draft")
    status = _status(name)
    want(status["components"] == 0 and status["connections"] == 0, "reset should empty the registry")
    want(status["evidence"] == 0, "reset should drop evidence")
    want(status["unit"] == "mm", "reset should record the unit it was given, got %r" % (status["unit"],))


def unknown_assembly_is_an_error_not_an_empty_answer():
    exc = _raises("NO_ASSEMBLY", "contract_check_interference", {"assembly": _asm("qc-missing")})
    want(bool(exc.hint) and "register" in exc.hint, "the hint should point at registration, got %r" % (exc.hint,))


# --------------------------------------------------------------------------- #
# interference / envelopes
# --------------------------------------------------------------------------- #


def overlapping_boxes_report_penetration_on_the_z_axis():
    name = _asm("qc-overlap")
    _register(name, "lower", _box([0, 0, 0], [20, 20, 20]))   # z -10 .. 10
    _register(name, "upper", _box([0, 0, 19], [20, 20, 20]))  # z 9 .. 29
    result = call("contract_check_interference", {"assembly": name})
    item = _pairs(result)[("lower", "upper")]
    want(item["class"] == "interference", "expected interference, got %r" % (item["class"],))
    want(item["overlap"] is True, "the boxes do overlap")
    _want_close(item["penetration"], 1.0, 1e-9, "penetration should be exactly 1.0")
    want(item["axis"] is not None, "the penetration axis should be reported")
    _want_close(abs(item["axis"][2]), 1.0, 1e-9, "the penetration axis should be the z axis")
    want(item["contained"] is None, "neither box contains the other")
    want(result["satisfied"] is False, "an interference must not report satisfied")
    want(len(result["problems"]) == 1, "one problem expected, got %r" % (result["problems"],))
    want(result["findings"]["opened"] == ["find-001"], "the check should open a finding")
    want(result["openFindings"] == 1, "the finding should be open")


def disjoint_boxes_report_a_gap_and_satisfy():
    name = _asm("qc-gap")
    _register(name, "left", _box([0, 0, 0], [20, 20, 20]))   # z -10 .. 10
    _register(name, "right", _box([0, 0, 21], [20, 20, 20]))  # z 11 .. 31
    result = call("contract_check_interference", {"assembly": name})
    item = _pairs(result)[("left", "right")]
    want(item["class"] == "gap", "expected gap (<= floatTolerance), got %r" % (item["class"],))
    want(item["overlap"] is False, "the boxes are disjoint")
    want(item["penetration"] is None, "a gap has no penetration to report")
    _want_close(item["distance"], 1.0, 1e-9, "the gap should be exactly 1.0")
    want(result["satisfied"] is True, "a gap within floatTolerance is not a problem")
    want(result["problems"] == [], "no problems expected")

    far = _register(name, "far", _box([0, 0, 60], [20, 20, 20]))
    want(far["id"] == "far", "far part should register")
    again = _pairs(call("contract_check_interference", {"assembly": name, "pairs": [["right", "far"]]}))
    want(again[("right", "far")]["class"] == "floating",
         "beyond floatTolerance the class is floating, got %r" % (again[("right", "far")]["class"],))


def touching_and_nearly_overlapping_pairs_classify_as_contact():
    name = _asm("qc-contact")
    _register(name, "plate", _box([0, 0, 0], [20, 20, 20]))          # z -10 .. 10
    _register(name, "near", _box([0, 0, 20.02], [20, 20, 20]))       # z 10.02 .. 30.02
    _register(name, "sunk", _box([0, 0, 19.98], [20, 20, 20]))       # z 9.98 .. 29.98, overlaps 0.02
    result = call("contract_check_interference",
                  {"assembly": name, "pairs": [["near", "plate"], ["sunk", "plate"]]})
    items = _pairs(result)
    near = items[("near", "plate")]
    want(near["class"] == "contact", "a 0.02 gap is contact, got %r" % (near["class"],))
    want(near["overlap"] is False, "the near pair does not overlap")
    _want_close(near["distance"], 0.02, 1e-9, "the near pair is 0.02 apart")
    sunk = items[("sunk", "plate")]
    want(sunk["class"] == "contact", "a 0.02 overlap is contact, got %r" % (sunk["class"],))
    want(sunk["overlap"] is True, "the sunk pair does overlap")
    _want_close(sunk["penetration"], 0.02, 1e-9, "the sunk pair penetrates by 0.02")
    want(result["satisfied"] is True, "contacts are not problems")

    tight = call("contract_check_interference", {"assembly": name, "contactTolerance": 0.001})
    want(_pairs(tight)[("near", "plate")]["class"] == "gap",
         "with a tighter contact tolerance the same pair becomes a gap")


def a_swallowed_envelope_is_contained_not_merely_overlapping():
    name = _asm("qc-contained")
    _register(name, "shell", _box([0, 0, 0], [20, 20, 20]))
    _register(name, "core", _box([0, 0, 0], [2, 2, 2]))
    result = call("contract_check_interference", {"assembly": name})
    item = _pairs(result)[("core", "shell")]
    want(item["class"] == "contained", "expected contained, got %r" % (item["class"],))
    want(item["contained"]["inner"] == "core", "the inner component should be named")
    _want_close(item["contained"]["margin"], 9.0, 1e-9, "the core sits 9.0 inside the shell")
    want(result["satisfied"] is False, "a swallowed part is a problem")


def envelope_point_tests_use_real_half_space_math():
    name = _asm("qc-envelope")
    _register(name, "block", _box([0, 0, 0], [20, 20, 20]))
    inside = call("contract_check_envelope", {"assembly": name, "point": [0, 0, 9.5], "component": "block"})
    want(inside["satisfied"] is True, "a point 0.5 under the face is inside")
    _want_close(inside["items"][0]["margin"], 0.5, 1e-9, "the margin should be 0.5")

    outside = call("contract_check_envelope", {"assembly": name, "point": [0, 0, 10.25], "component": "block"})
    want(outside["satisfied"] is False, "a point 0.25 beyond the face is outside")
    _want_close(outside["items"][0]["margin"], -0.25, 1e-9, "the margin should be -0.25")

    contained = call("contract_check_envelope", {
        "assembly": name, "inner": {"size": [2, 2, 2], "center": [0, 0, 0]}, "outer": "block"})
    want(contained["items"][0]["contained"] is True, "the small box is inside the block")
    _want_close(contained["items"][0]["margin"], 9.0, 1e-9, "containment margin should be 9.0")


def rotated_envelope_uses_its_own_axes():
    name = _asm("qc-obb")
    out = _register(name, "tilted", {"size": [10, 10, 10], "center": [0, 0, 0], "rotation": [0, 0, 45]})
    envelope = out["envelope"]
    want(envelope["type"] == "obb", "a rotated envelope stays an obb")
    half_diagonal = 10.0 / math.sqrt(2.0)  # half extent projected on world x
    _want_close(envelope["aabb"]["max"][0], half_diagonal, 1e-9,
                "a 45 degree square reaches 5*sqrt(2) on world x")
    # A point on world x at 7.0: local x = y = 7/sqrt2 = 4.9497, so slack = 5 - that.
    inside = call("contract_check_envelope", {"assembly": name, "point": [7.0, 0, 0], "component": "tilted"})
    # margins are reported rounded to 1e-6, so compare at that resolution
    _want_close(inside["items"][0]["margin"], 5.0 - 7.0 / math.sqrt(2.0), 1e-6,
                "the rotated margin is 5 - 7/sqrt(2)")
    want(inside["satisfied"] is True, "7.0 is still inside the rotated square")
    outside = call("contract_check_envelope", {"assembly": name, "point": [7.2, 0, 0], "component": "tilted"})
    want(outside["satisfied"] is False, "7.2 is outside the rotated square")


# --------------------------------------------------------------------------- #
# connections
# --------------------------------------------------------------------------- #


def mating_parts_pass_interface_and_mate_checks():
    name = _asm("qc-mate")
    _register(name, "base", _box([0, 0, 0], [40, 40, 6]))    # z -3 .. 3
    _register(name, "post", _box([0, 0, 18], [6, 6, 30]))    # z 3 .. 33, sits on the base
    call("contract_register_connection",
         {"assembly": name, "id": "base-post", "a": "base", "b": "post", "type": "mate"})

    interface = call("contract_check_interface", {"assembly": name, "connection": "base-post"})
    item = interface["items"][0]
    want(item["satisfied"] is True, "a part resting on the base keeps its interface")
    _want_close(item["distance"], 0.0, 1e-9, "the interface distance is 0")
    _want_close(item["residual"], 0.0, 1e-9, "the residual against a 0 clearance is 0")

    mate = call("contract_mate_check", {"assembly": name, "connection": "base-post"})
    want(mate["parallel"] is True and mate["coincident"] is True, "the mate should hold")
    _want_close(mate["minAngleDeg"], 0.0, 1e-9, "the best axis pair is parallel")
    want(len(mate["residuals"]) == 9, "a box pair has 3x3 axis pairs, got %r" % (len(mate["residuals"]),))


def a_declared_clearance_that_is_not_met_fails_the_interface():
    name = _asm("qc-clearance")
    _register(name, "a", _box([0, 0, 0], [10, 10, 10]))
    _register(name, "b", _box([0, 0, 10], [10, 10, 10]))  # touches a at z=5
    call("contract_register_connection",
         {"assembly": name, "id": "ab", "a": "a", "b": "b", "type": "interface", "clearance": 5})
    result = call("contract_check_interface", {"assembly": name, "connection": "ab"})
    item = result["items"][0]
    want(item["satisfied"] is False, "a 5.0 clearance is not met by touching parts")
    _want_close(item["target"], 5.0, 1e-9, "the target is the declared clearance")
    _want_close(item["residual"], -5.0, 1e-9, "the residual is distance - clearance")
    want(result["satisfied"] is False and len(result["unsatisfied"]) == 1, "the summary should agree")


def connection_endpoints_must_exist():
    name = _asm("qc-endpoints")
    _register(name, "only", _box([0, 0, 0], [4, 4, 4]))
    _raises("MISSING_COMPONENT", "contract_register_connection",
            {"assembly": name, "a": "only", "b": "ghost", "type": "bolt"})
    _raises("BAD_ARGS", "contract_register_connection",
            {"assembly": name, "a": "only", "b": "only", "type": "bolt"})
    want(_status(name)["connections"] == 0, "neither refused connection should be stored")


def flip_reverses_a_connection_and_says_what_happened_to_the_evidence():
    name = _asm("qc-flip")
    _register(name, "base", _box([0, 0, 0], [40, 40, 6]))
    _register(name, "post", _box([0, 0, 18], [6, 6, 30]))
    call("contract_register_connection", {"assembly": name, "id": "bp", "a": "base", "b": "post", "type": "mate"})
    call("contract_evidence", {"assembly": name, "kind": "interface", "args": {"connection": "bp"}})

    flipped = call("contract_flip", {"assembly": name, "connection": "bp"})
    want(flipped["from"] == ["base", "post"] and flipped["to"] == ["post", "base"],
         "flip should swap the endpoints, got %r -> %r" % (flipped["from"], flipped["to"]))
    want(flipped["reversed"] is True, "the connection should be marked reversed")
    want(flipped["marking"] == "re-verified",
         "a still-satisfied interface re-verifies its evidence, got %r" % (flipped["marking"],))
    want(flipped["reverifiedEvidence"] == ["ev-001"], "the evidence should be re-verified")
    want(_status(name)["lastFlip"]["connection"] == "bp", "status should remember the last flip")


def flip_marks_evidence_stale_when_the_interface_no_longer_holds():
    name = _asm("qc-flip-stale")
    _register(name, "a", _box([0, 0, 0], [10, 10, 10]))
    _register(name, "b", _box([0, 0, 10], [10, 10, 10]))
    call("contract_register_connection",
         {"assembly": name, "id": "ab", "a": "a", "b": "b", "type": "interface", "clearance": 5})
    call("contract_evidence", {"assembly": name, "kind": "interface", "args": {"connection": "ab"}})
    flipped = call("contract_flip", {"assembly": name, "connection": "ab"})
    want(flipped["marking"] == "stale", "an unmet clearance must not be blessed, got %r" % (flipped["marking"],))
    want(flipped["staleEvidence"] == ["ev-001"], "the evidence should be marked stale")


# --------------------------------------------------------------------------- #
# guard, evidence, advance
# --------------------------------------------------------------------------- #


def destructive_guard_refuses_and_hands_back_a_token():
    name = _asm("qc-guard")
    _register(name, "frame", _box([0, 0, 0], [20, 20, 20]))
    _register(name, "cover", _box([0, 0, 15], [20, 20, 10]))
    call("contract_register_connection",
         {"assembly": name, "id": "fc", "a": "frame", "b": "cover", "type": "bolt"})
    call("contract_evidence", {"assembly": name, "kind": "interference", "args": {}})

    guarded = call("contract_destructive_guard",
                   {"assembly": name, "components": ["cover"], "operation": "remove"})
    want(guarded["allowed"] is False, "the guard must refuse without a token")
    want(guarded["refused"] is True, "refused should be explicit")
    token = guarded["requiredConfirm"]
    want(isinstance(token, str) and token.startswith("guard-"), "a confirm token is required, got %r" % (token,))
    kinds = {entry["kind"] for entry in guarded["breaks"]}
    want({"component", "connection", "evidence"} <= kinds,
         "the guard should list the component, its connection and the evidence it invalidates, got %r" % (kinds,))
    want(_status(name)["components"] == 2 and _status(name)["connections"] == 1,
         "a refused guard must change nothing")

    confirmed = call("contract_destructive_guard",
                     {"assembly": name, "components": ["cover"], "operation": "remove", "confirm": token})
    want(confirmed["allowed"] is True and confirmed["refused"] is False, "the token should unlock it")


def evidence_and_verify_catch_a_moved_component():
    name = _asm("qc-evidence")
    _register(name, "base", _box([0, 0, 0], [40, 40, 6]))
    _register(name, "post", _box([0, 0, 18], [6, 6, 30]))
    call("contract_register_connection", {"assembly": name, "id": "bp", "a": "base", "b": "post", "type": "mate"})
    recorded = call("contract_evidence", {
        "assembly": name, "kind": "interface", "args": {"connection": "bp"}, "note": "as designed"})
    entry = recorded["evidence"]
    want(entry["id"] == "ev-001" and len(entry["hash"]) == 64, "evidence carries a sha256 hash")
    want(entry["satisfied"] is True, "the baseline interface is satisfied")

    clean = call("contract_verify", {"assembly": name})
    want(clean["ok"] is True and clean["drift"] == [], "nothing moved, so nothing should drift")

    call("contract_register_envelope",
         {"assembly": name, "id": "post", "envelope": _box([0, 0, 26], [6, 6, 30])})
    moved = call("contract_verify", {"assembly": name})
    want(moved["ok"] is False, "the post moved, so the evidence is no longer true")
    want([d["code"] for d in moved["drift"]] == ["EVIDENCE_STALE"],
         "expected one EVIDENCE_STALE, got %r" % ([d["code"] for d in moved["drift"]],))
    want(moved["drift"][0]["recordedHash"] != moved["drift"][0]["currentHash"],
         "the two hashes should differ")
    want(moved["verdict"] == "drift", "the verdict should say drift")


def a_filtered_rerun_cannot_close_a_finding_it_did_not_examine():
    name = _asm("qc-filtered")
    _register(name, "a", _box([0, 0, 0], [20, 20, 20]))
    _register(name, "b", _box([0, 0, 19], [20, 20, 20]))   # interferes with a
    _register(name, "c", _box([0, 0, 60], [20, 20, 20]))
    first = call("contract_check_interference", {"assembly": name})
    want(first["openFindings"] == 1, "the a/b overlap should open one finding")

    filtered = call("contract_check_interference", {"assembly": name, "pairs": [["a", "c"]]})
    want(filtered["findings"]["closed"] == [],
         "a run that never examined a|b must not close its finding, closed %r" % (filtered["findings"]["closed"],))
    want(filtered["openFindings"] == 1, "the a/b finding should still be open")

    call("contract_register_envelope", {"assembly": name, "id": "b", "envelope": _box([0, 0, 30], [20, 20, 20])})
    fixed = call("contract_check_interference", {"assembly": name, "pairs": [["a", "b"]]})
    want(fixed["findings"]["closed"] == ["find-001"], "re-examining the pair should close it")
    want(fixed["openFindings"] == 0, "nothing should remain open")


def verify_ignores_parts_the_check_never_looked_at():
    """The evidence hash is scoped to what the check read, so unrelated edits do not drift."""
    name = _asm("qc-scope")
    _register(name, "a", _box([0, 0, 0], [10, 10, 10]))
    _register(name, "b", _box([0, 0, 10], [10, 10, 10]))
    _register(name, "elsewhere", _box([100, 0, 0], [4, 4, 4]))
    call("contract_register_connection", {"assembly": name, "id": "ab", "a": "a", "b": "b", "type": "mate"})
    evidence = call("contract_evidence", {"assembly": name, "kind": "interface", "args": {"connection": "ab"}})
    want(evidence["evidence"]["scope"]["components"] == ["a", "b"],
         "the scope should be the two endpoints, got %r" % (evidence["evidence"]["scope"],))
    want(evidence["evidence"]["scope"]["connections"] == ["ab"], "the scope should name the connection")

    call("contract_register_envelope", {"assembly": name, "id": "elsewhere",
                                        "envelope": _box([200, 0, 0], [4, 4, 4])})
    untouched = call("contract_verify", {"assembly": name})
    want(untouched["ok"] is True,
         "moving a part outside the check's scope must not be called drift, got %r" % (untouched["drift"],))

    guarded = call("contract_destructive_guard",
                   {"assembly": name, "components": ["elsewhere"], "operation": "remove"})
    kinds = [entry["kind"] for entry in guarded["breaks"]]
    want("evidence" not in kinds, "the guard must not blame evidence the change does not touch, got %r" % (kinds,))
    blamed = call("contract_destructive_guard", {"assembly": name, "components": ["b"], "operation": "move"})
    want([entry["id"] for entry in blamed["breaks"] if entry["kind"] == "evidence"] == ["ev-001"],
         "moving an endpoint does invalidate the evidence")


def verify_reports_missing_evidence_truthfully():
    name = _asm("qc-verify-missing")
    _register(name, "solo", _box([0, 0, 0], [4, 4, 4]))
    call("contract_evidence", {"assembly": name, "kind": "envelope",
                               "args": {"point": [0, 0, 0], "component": "solo"}})
    result = call("contract_verify", {"assembly": name, "evidence": ["ev-001", "ev-404"]})
    want(result["missing"] == ["ev-404"], "an unknown evidence id should be reported, got %r" % (result["missing"],))
    want(result["ok"] is False, "missing evidence is not ok")


def advance_refuses_while_a_finding_is_open():
    name = _asm("qc-advance")
    _register(name, "plate", _box([0, 0, 0], [20, 20, 20]))
    _register(name, "post", _box([0, 0, 19], [6, 6, 20]))  # 1.0 into the plate
    call("contract_check_interference", {"assembly": name})
    want(_status(name)["openFindings"] == 1, "the overlap should have opened a finding")

    exc = _raises("OPEN_FINDINGS", "contract_advance", {"assembly": name})
    want(bool(exc.hint), "the refusal should explain how to clear it")
    want(_status(name)["stage"] == "draft", "a refused advance must not move the stage")

    # Fix the geometry; a clean re-run is what closes the finding.
    call("contract_register_envelope",
         {"assembly": name, "id": "post", "envelope": _box([0, 0, 26], [6, 6, 20])})
    cleaned = call("contract_check_interference", {"assembly": name})
    want(cleaned["findings"]["closed"] == ["find-001"], "the clean re-run should close the finding")
    want(cleaned["openFindings"] == 0, "no finding should stay open")

    moved = call("contract_advance", {"assembly": name})
    want(moved["from"] == "draft" and moved["to"] == "layout", "advance should step to layout")
    want(_status(name)["stage"] == "layout", "status should show the new stage")
    _raises("BAD_ARGS", "contract_advance", {"assembly": name, "to": "draft"})


# --------------------------------------------------------------------------- #
# ledger / report / help
# --------------------------------------------------------------------------- #


def ledger_is_append_only_and_pages():
    name = _asm("qc-ledger")
    _register(name, "a", _box([0, 0, 0], [10, 10, 10]))
    _register(name, "b", _box([0, 0, 30], [10, 10, 10]))
    call("contract_check_interference", {"assembly": name, "pairs": [["a", "b"]]})
    call("contract_evidence", {"assembly": name, "kind": "interference", "args": {"pairs": [["a", "b"]]}})

    first = call("contract_ledger", {"assembly": name, "limit": 2})
    want(first["total"] >= 4, "every mutation should be journaled, got %r" % (first["total"],))
    want(len(first["entries"]) == 2, "limit should bound the page")
    want(first["entries"][0]["seq"] == 1, "the log starts at seq 1")
    want(all(len(entry["hash"]) == 64 for entry in first["entries"]), "each entry carries a payload hash")
    want(all(entry["action"] for entry in first["entries"]), "each entry names its action")
    want(first["nextOffset"] == 2, "the page should say where to continue")

    tail = call("contract_ledger", {"assembly": name, "offset": first["total"] - 1, "limit": 5})
    want(len(tail["entries"]) == 1, "the last page holds the remaining entry")
    want(tail["nextOffset"] is None, "there is nothing after the last page")
    _raises("BAD_ARGS", "contract_ledger", {"assembly": name, "limit": 0})


def report_renders_state_and_writes_a_file():
    name = _asm("qc-report")
    _register(name, "base", _box([0, 0, 0], [40, 40, 6]))
    _register(name, "bolt", _box([0, 0, 2], [6, 6, 6]))
    call("contract_check_interference", {"assembly": name})
    reported = call("contract_report", {"assembly": name})
    want(reported["componentCount"] == 2, "report should list both components")
    want(reported["findings"]["openCount"] == 1, "report should carry the open finding")
    want(reported["verdict"] == "open findings", "the verdict should name the blocker")
    want(reported["unit"] is None, "no unit was declared, so the report must not invent one")

    target = os.path.join(scratch_dir("bc-contract-report-"), "contract.md")
    written = call("contract_report", {"assembly": name, "path": target})
    want(written["reportPath"] == target, "the report should say where it landed")
    want(os.path.exists(target), "the report file should exist")
    with open(target, "r", encoding="utf-8") as handle:
        body = handle.read()
    want("# Contract report" in body and "bolt" in body, "the markdown should name the assembly parts")


def interference_report_speaks_in_numbers():
    name = _asm("qc-ir")
    _register(name, "plate", _box([0, 0, 0], [20, 20, 20]))
    _register(name, "post", _box([0, 0, 19], [6, 6, 20]))
    _raises("NO_CHECK", "contract_interference_report", {"assembly": name})
    call("contract_check_interference", {"assembly": name, "unit": "mm"})
    out = call("contract_interference_report", {"assembly": name})
    text = out["text"]
    want("interference" in text, "the report should name the class")
    want("penetration=" in text, "the report should quote the penetration")
    want("unit=mm" in text, "the declared unit should be echoed")
    want(out["unit"] == "mm", "the result should carry the unit it used")


def fit_help_states_the_tolerances_it_uses():
    out = call("contract_fit_help", {})
    text = out["text"]
    for word in ("contac", "floating", "contained", "interference"):
        want(word in text, "fit_help should define %r" % (word,))
    want(out["tolerances"]["contactTolerance"] is not None, "the defaults should be quoted, not implied")
    want(out["unit"] is None, "fit_help must not invent a unit")


def help_lists_every_op_of_the_family():
    out = call("contract_help", {})
    names = out["ops"]
    want(len(names) == 19, "the family has 19 ops, help lists %r" % (len(names),))
    want("fit_help" in names and "interference_report" in names, "the odd two must be listed")

    from ops import registry

    advertised = sorted("contract_%s" % suffix for suffix in names)
    implemented = sorted(name for name in registry.implemented_names() if name.startswith("contract_"))
    want(advertised == implemented,
         "help and the registry must agree: help=%r registry=%r" % (advertised, implemented))
    for name in advertised:
        spec = registry.resolve(name)
        want(spec is not None and spec.get("phase"), "%s should resolve with a phase" % name)


# --------------------------------------------------------------------------- #

CHECKS = [
    ("contract_register_round_trips_through_status", register_round_trips_through_status),
    ("contract_duplicate_component_refused", duplicate_component_is_refused_unless_overwrite),
    ("contract_reset_requires_confirm", reset_requires_an_explicit_confirm),
    ("contract_unknown_assembly_errors", unknown_assembly_is_an_error_not_an_empty_answer),
    ("contract_overlap_penetration", overlapping_boxes_report_penetration_on_the_z_axis),
    ("contract_disjoint_gap", disjoint_boxes_report_a_gap_and_satisfy),
    ("contract_contact_tolerance", touching_and_nearly_overlapping_pairs_classify_as_contact),
    ("contract_contained_class", a_swallowed_envelope_is_contained_not_merely_overlapping),
    ("contract_envelope_half_space", envelope_point_tests_use_real_half_space_math),
    ("contract_obb_axes", rotated_envelope_uses_its_own_axes),
    ("contract_mate_pair", mating_parts_pass_interface_and_mate_checks),
    ("contract_clearance_mismatch", a_declared_clearance_that_is_not_met_fails_the_interface),
    ("contract_connection_endpoints", connection_endpoints_must_exist),
    ("contract_flip_carries_evidence", flip_reverses_a_connection_and_says_what_happened_to_the_evidence),
    ("contract_flip_marks_stale", flip_marks_evidence_stale_when_the_interface_no_longer_holds),
    ("contract_destructive_guard", destructive_guard_refuses_and_hands_back_a_token),
    ("contract_verify_detects_drift", evidence_and_verify_catch_a_moved_component),
    ("contract_evidence_scope", verify_ignores_parts_the_check_never_looked_at),
    ("contract_verify_missing_evidence", verify_reports_missing_evidence_truthfully),
    ("contract_advance_blocked", advance_refuses_while_a_finding_is_open),
    ("contract_finding_needs_reexamination", a_filtered_rerun_cannot_close_a_finding_it_did_not_examine),
    ("contract_ledger_paging", ledger_is_append_only_and_pages),
    ("contract_report_and_file", report_renders_state_and_writes_a_file),
    ("contract_interference_text", interference_report_speaks_in_numbers),
    ("contract_fit_help", fit_help_states_the_tolerances_it_uses),
    ("contract_help_catalog", help_lists_every_op_of_the_family),
]
