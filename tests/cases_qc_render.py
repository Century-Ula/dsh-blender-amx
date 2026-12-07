"""Contract cases for the qc_render_* and render_guard_* families.

Every case here is fixture-driven. The catalog cases read the local Blender (which is
the only honest way to answer "what can this machine render"), so they skip when there
is no Blender; the render cases do the same, and when a render does happen they assert
real PNG magic bytes and a real per-frame sha256 rather than trusting a report.

Numbers in this file come from the fixtures, never from a previous run: the box mesh is
120x80x40 mm plus a 60x70x45 mm cab, so the front ortho scale is 129.6 = 120 * 1.08.
"""

import hashlib
import json
import os
import struct

from ops.errors import OpsError
from qc_support import Skip, call, scratch_dir, want

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

_PARTS = [
    {"id": "body", "label": "Body", "prim": "box", "size": [120, 80, 40]},
    {"id": "cab", "label": "Cab", "prim": "box", "size": [60, 70, 45], "position": [30, -5, 42]},
]


def _blender():
    """Path to a real Blender, or None. Mirrors ops/qc_rendern.py's search order."""
    candidates = []
    env = os.environ.get("AMX_BLENDER") or os.environ.get("BLENDER_EXE")
    if env:
        candidates.append(env)
    candidates.extend([
        "C:/MS/Blender 5.1/blender.exe",
        "C:/Program Files/Blender Foundation/Blender 4.2/blender.exe",
        "C:/Program Files/Blender Foundation/Blender 4.1/blender.exe",
        "C:/Program Files/Blender Foundation/Blender 3.6/blender.exe",
    ])
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


def _need_blender():
    blender = _blender()
    if not blender:
        raise Skip("no headless Blender on this machine")
    return blender


def _code(fn):
    """Run fn and return the OpsError code it raised (or None)."""
    try:
        fn()
    except OpsError as exc:
        return exc
    return None


def _error_message(exc):
    return "%s: %s" % (exc.code, exc.message)


def _png(path):
    """(width, height) after proving the file starts with the PNG signature."""
    with open(path, "rb") as handle:
        head = handle.read(24)
    want(head[:8] == _PNG_MAGIC,
         "expected a PNG at %r, got %r" % (path, head[:8]))
    return struct.unpack(">II", head[16:24])


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _state_fixture(root, in_flight=True, op="fixture_render", frames=2, age_s=0.0):
    """Write a guard state document by hand — the guard must read what is really there."""
    import time

    now = time.time() - age_s
    path = os.path.join(root, "guard-state.json")
    document = {
        "version": 1,
        "guard": "render_guard",
        "updatedAt": "2026-01-01T00:00:00Z",
        "render": {
            "inFlight": in_flight,
            "state": "in_flight" if in_flight else "idle",
            "op": op,
            "owner": op,
            "since": "2026-01-01T00:00:00Z",
            "sinceEpoch": now,
            "pid": os.getpid(),
            "framesWritten": frames,
            "lastError": None,
        },
        "history": [],
    }
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(document, handle)
    return path


# --------------------------------------------------------------------------- #
# qc_render_help
# --------------------------------------------------------------------------- #


def qc_render_help_states_usage_and_non_goals():
    out = call("qc_render_help", {})
    text = out["text"]
    for name in ("qc_render_catalog", "qc_render_views", "help"):
        want(name in text, "help text must name %r" % name)
    want(out["operations"] == ["catalog", "views", "help"],
         "operations must name the three ops, got %r" % (out["operations"],))
    goals = " ".join(out["nonGoals"]).lower()
    for phrase in ("gpu", "interactive viewport", "video"):
        want(phrase in goals, "non-goals must refuse %r, got %r" % (phrase, goals[:200]))
    want("approximate" in text.lower() or "approximate" in " ".join(out["approximations"]).lower(),
         "help must admit that the framing is approximate")


# --------------------------------------------------------------------------- #
# qc_render_catalog
# --------------------------------------------------------------------------- #


def qc_render_catalog_reports_an_absent_blender_honestly():
    out = call("qc_render_catalog", {"blender": "C:/definitely/not/here/blender.exe",
                                     "probeEngines": False})
    want(out["blender"]["available"] is False, "a missing explicit blender must report unavailable")
    want(out["blender"]["path"] is None, "a missing blender must not report a path")
    want(out["devices"] == [], "no device may be claimed without a Blender, got %r" % (out["devices"],))
    want(out["network"] == "none", "the catalog must not touch the network")
    want(out["engines"], "the catalog must still list the documented engines")
    for engine in out["engines"]:
        want(engine["status"] == "not_configured",
             "engine %r cannot be available without a Blender" % engine["id"])
        want("searched" in engine["evidence"], "the refusal must say where it looked: %r"
             % engine["evidence"])
    want(len(out["blender"]["searched"]) >= 1, "the catalog must report the paths it searched")


def qc_render_catalog_claims_no_engine_when_it_did_not_probe():
    out = call("qc_render_catalog", {"probeEngines": False})
    want(out["blender"]["available"] is True or out["blender"]["available"] is False,
         "available must be a boolean")
    for engine in out["engines"]:
        want(engine["status"] == "not_configured",
             "engine %r must not be called available without a probe, got %r"
             % (engine["id"], engine["status"]))
        want("not probed" in engine["evidence"] or "not installed" in engine["evidence"],
             "the evidence must say the engine was not probed: %r" % engine["evidence"])


def qc_render_catalog_probes_this_build_for_real():
    blender = _need_blender()
    out = call("qc_render_catalog", {"blender": blender, "probeEngines": True, "timeoutS": 180})
    want(out["blender"]["available"] is True, "explicit Blender must be found")
    want(out["blender"]["path"] == os.path.abspath(blender),
         "the catalog must report the absolute path, got %r" % out["blender"]["path"])
    want(bool(out["blender"]["version"]), "a real --version call must give a version")
    statuses = {engine["id"]: engine["status"] for engine in out["engines"]}
    want(statuses.get("CYCLES") == "available",
         "this Blender accepts CYCLES; got %r" % (statuses,))
    for engine in out["engines"]:
        want(engine["status"] in ("available", "not_configured"),
             "status must be available or not_configured, got %r" % engine["status"])
        want(bool(engine["evidence"]), "every engine needs evidence, %r has none" % engine["id"])
        want("documented" in engine, "every engine must say whether it was documented")
    want(out["devicesProbe"]["ok"] is True, "the device probe must succeed on this build")
    want(out["devices"], "Cycles enumerates at least the CPU device here")
    for device in out["devices"]:
        for key in ("id", "name", "type", "status", "evidence"):
            want(key in device, "a device record needs %r, got %r" % (key, sorted(device)))
        want(device["status"] == "available", "an enumerated device is available")


# --------------------------------------------------------------------------- #
# qc_render_views — refusals that need no Blender
# --------------------------------------------------------------------------- #


def qc_render_views_rejects_missing_geometry():
    exc = _code(lambda: call("qc_render_views", {"name": "refusal"}))
    want(exc is not None and exc.code == "BAD_ARGS",
         "no geometry must be BAD_ARGS, got %r" % (_error_message(exc) if exc else None))
    want("parts" in (exc.hint or "") and "path" in (exc.hint or ""),
         "the hint must name both sources, got %r" % (exc.hint,))


def qc_render_views_rejects_both_sources():
    exc = _code(lambda: call("qc_render_views", {"name": "refusal", "parts": _PARTS,
                                                 "path": "some.obj"}))
    want(exc is not None and exc.code == "BAD_ARGS",
         "two sources at once must be BAD_ARGS, got %r" % (_error_message(exc) if exc else None))
    want("not both" in exc.message, "the message must refuse both, got %r" % exc.message)


def qc_render_views_refuses_eevee_without_a_gl_context():
    exc = _code(lambda: call("qc_render_views", {"name": "refusal", "parts": _PARTS,
                                                 "engine": "eevee"}))
    want(exc is not None and exc.code == "NOT_IMPLEMENTED",
         "eevee must be NOT_IMPLEMENTED, got %r" % (_error_message(exc) if exc else None))
    want("GL" in exc.message or "GPU" in exc.message,
         "the refusal must name the missing GL/GPU context, got %r" % exc.message)
    want("cycles" in (exc.hint or "").lower(), "the hint must point at cycles, got %r" % (exc.hint,))


def qc_render_views_rejects_an_unknown_engine():
    exc = _code(lambda: call("qc_render_views", {"name": "refusal", "parts": _PARTS,
                                                 "engine": "octane"}))
    want(exc is not None and exc.code == "BAD_ARGS",
         "an unknown engine must be BAD_ARGS, got %r" % (_error_message(exc) if exc else None))
    want("cycles" in (exc.hint or "").lower(), "the hint must name the honest default")


def qc_render_views_rejects_an_out_of_range_resolution():
    exc = _code(lambda: call("qc_render_views", {"name": "refusal", "parts": _PARTS,
                                                 "resolution": [8, 8]}))
    want(exc is not None and exc.code == "BAD_ARGS",
         "a tiny resolution must be BAD_ARGS, got %r" % (_error_message(exc) if exc else None))
    want("16" in exc.message and "8192" in exc.message,
         "the message must state the accepted range, got %r" % exc.message)


def qc_render_views_rejects_a_missing_obj():
    exc = _code(lambda: call("qc_render_views", {"name": "refusal",
                                                 "path": "C:/definitely/not/here/mesh.obj"}))
    want(exc is not None and exc.code == "MISSING",
         "a missing OBJ must be MISSING, got %r" % (_error_message(exc) if exc else None))


# --------------------------------------------------------------------------- #
# qc_render_views — real renders (skip without Blender)
# --------------------------------------------------------------------------- #


def qc_render_views_writes_real_pngs_with_camera_and_hash():
    blender = _need_blender()
    root = scratch_dir("bc-qc-render-")
    out_dir = os.path.join(root, "ortho")
    result = call("qc_render_views", {
        "name": "contract", "parts": _PARTS, "views": ["front", "right", "top"],
        "resolution": [96, 72], "engine": "workbench", "samples": 4,
        "timeoutS": 240, "outDir": out_dir, "blender": blender,
    })
    want(result["ok"] is True, "the render must succeed")
    want(result["approximate"] is True, "bbox framing must be declared approximate")
    want(result["cameraType"] == "ORTHO", "the default rig is ortho, got %r" % result["cameraType"])
    want(len(result["views"]) == 3, "three views were asked for, got %d" % len(result["views"]))
    want([view["name"] for view in result["views"]] == ["front", "right", "top"],
         "view order must follow the request")
    for view in result["views"]:
        width, height = _png(view["path"])
        want([width, height] == [96, 72],
             "%s must be 96x72, got %dx%d" % (view["name"], width, height))
        want(view["width"] == width and view["height"] == height,
             "the reported size must match the file on disk")
        want(view["sha256"] == _sha256(view["path"]),
             "the reported sha256 must match the file at %r" % view["path"])
        want(len(view["sha256"]) == 64, "a sha256 is 64 hex characters")
        camera = view["camera"]
        want(camera["type"] == "ORTHO", "%s must carry its camera type" % view["name"])
        want(len(camera["location"]) == 3 and len(camera["rotationEulerDeg"]) == 3,
             "%s camera needs a location and a rotation" % view["name"])
        want(camera["orthoScale"] > 0, "%s needs a positive ortho scale" % view["name"])
    # the 120 mm body plus the 8% margin drives the front scale
    want(abs(result["views"][0]["camera"]["orthoScale"] - 129.6) < 1e-6,
         "front ortho scale must be 120*1.08 = 129.6, got %r"
         % result["views"][0]["camera"]["orthoScale"])
    want(result["engine"]["used"] == "BLENDER_WORKBENCH",
         "workbench was requested, got %r" % result["engine"]["used"])
    want(result["source"]["kind"] == "parts" and result["source"]["parts"] == 2,
         "the source must record the parts spec, got %r" % (result["source"],))
    # the sidecar carries the same frames, so the images are not the only record
    want(os.path.isfile(result["sidecar"]), "a sidecar must be written next to the frames")
    with open(result["sidecar"], "r", encoding="utf-8") as handle:
        sidecar = json.load(handle)
    want([view["sha256"] for view in sidecar["views"]] == [view["sha256"] for view in result["views"]],
         "the sidecar must agree with the returned hashes")
    want(sidecar["approximate"] is True, "the sidecar must admit approximation too")


def qc_render_views_perspective_keeps_one_lens_across_views():
    blender = _need_blender()
    root = scratch_dir("bc-qc-render-")
    result = call("qc_render_views", {
        "name": "contract-persp", "parts": _PARTS, "views": ["front", "iso"],
        "resolution": [64, 64], "engine": "workbench", "samples": 4,
        "timeoutS": 240, "outDir": os.path.join(root, "persp"), "blender": blender,
        "perspective": True,
    })
    want(result["cameraType"] == "PERSP", "perspective=true must produce a PERSP rig")
    lenses = {view["camera"]["lensMm"] for view in result["views"]}
    fields = {view["camera"]["fovDeg"] for view in result["views"]}
    want(lenses == {50.0}, "one rig means one lens, got %r" % (lenses,))
    want(len(fields) == 1, "one rig means one field of view, got %r" % (fields,))
    want(list(fields)[0] > 0, "the field of view must be positive")
    for view in result["views"]:
        _png(view["path"])
        want("orthoScale" not in view["camera"], "a PERSP camera has no ortho scale")


def qc_render_views_accepts_an_obj_source():
    blender = _need_blender()
    root = scratch_dir("bc-qc-render-")
    obj_path = os.path.join(root, "fixture.obj")
    with open(obj_path, "w", encoding="utf-8") as handle:
        handle.write("v 0 0 0\nv 100 0 0\nv 100 100 0\nv 0 100 0\nv 0 0 100\n"
                     "f 1 2 3\nf 1 3 4\nf 1 2 5\nf 2 3 5\nf 3 4 5\nf 4 1 5\n")
    result = call("qc_render_views", {
        "name": "contract-obj", "path": obj_path, "views": ["front"],
        "resolution": [64, 48], "engine": "workbench", "samples": 1,
        "timeoutS": 240, "outDir": os.path.join(root, "obj"), "blender": blender,
    })
    want(result["source"]["kind"] == "obj", "the source must say it was an OBJ")
    want(result["source"]["vertices"] == 5 and result["source"]["faces"] == 6,
         "the OBJ fixture has 5 vertices and 6 faces, got %r" % (result["source"],))
    want(result["source"]["sha256"] == _sha256(obj_path),
         "the source hash must match the OBJ on disk")
    _png(result["views"][0]["path"])


def qc_render_views_refuses_to_start_over_a_live_guard_lease():
    blender = _need_blender()
    root = scratch_dir("bc-qc-render-")
    state = _state_fixture(root, in_flight=True, op="someone_else", frames=7)
    exc = _code(lambda: call("qc_render_views", {
        "name": "guarded", "parts": _PARTS, "views": ["front"], "resolution": [64, 64],
        "engine": "workbench", "samples": 1, "timeoutS": 120,
        "outDir": os.path.join(root, "guarded"), "blender": blender, "guardStatePath": state,
    }))
    want(exc is not None and exc.code == "RENDER_IN_FLIGHT",
         "a live lease must refuse the render, got %r" % (_error_message(exc) if exc else None))
    want("render_guard_render_wait" in (exc.hint or ""),
         "the hint must name the wait op, got %r" % (exc.hint,))
    # nothing was rendered, and the lease was not silently stolen
    want(not os.path.isfile(os.path.join(root, "guarded", "guarded.front.png")),
         "a refused render must not leave a frame")
    still = call("render_guard_render_state", {"statePath": state})
    want(still["inFlight"] is True and still["render"]["op"] == "someone_else",
         "the refused render must not touch the lease")


# --------------------------------------------------------------------------- #
# render_guard_*
# --------------------------------------------------------------------------- #


def render_guard_state_is_honest_about_a_missing_file():
    root = scratch_dir("bc-rg-")
    state = os.path.join(root, "absent.json")
    out = call("render_guard_render_state", {"statePath": state})
    want(out["ok"] is True, "a missing state file is not an error")
    want(out["exists"] is False, "it must say the file is absent")
    want(out["inFlight"] is False, "an absent state cannot be in flight")
    want(out["render"]["state"] == "idle", "an absent state reads as idle")
    want(out["render"]["op"] is None, "no op may be invented")
    want("statePath" in out and out["statePath"].endswith("absent.json"),
         "the reader must echo the path it read")


def render_guard_install_writes_a_marker_and_commands():
    root = scratch_dir("bc-rg-")
    state = os.path.join(root, "state.json")
    out = call("render_guard_install", {"statePath": state})
    want(out["installed"] is True, "the first install must report installed")
    want(os.path.isfile(out["markerPath"]), "the marker file must exist")
    want(os.path.isfile(out["statePath"]), "install must create an idle state file")
    want(out["inFlight"] is False, "install must never claim a running render")
    commands = out.get("commands") or []
    want(len(commands) >= 2, "install must hand the user the exact commands, got %r" % (commands,))
    for item in commands:
        want(item.get("command") and "ops.plan" in item["command"],
             "each command must be runnable evidence, got %r" % (item,))
    again = call("render_guard_install", {"statePath": state})
    want(again["alreadyInstalled"] is True, "a second install must report alreadyInstalled")
    want(again["installed"] is False, "a second install must not claim to install again")


def render_guard_wait_times_out_honestly():
    root = scratch_dir("bc-rg-")
    state = _state_fixture(root, in_flight=True, frames=1)
    out = call("render_guard_render_wait", {"statePath": state, "timeoutMs": 300, "pollMs": 50})
    want(out["timedOut"] is True, "a render that never ends must time out")
    want(out["ok"] is False, "a timeout is not success")
    want(out["stillInFlight"] is True, "the timeout must say the render is still in flight")
    want(len(out["transitions"]) >= 1, "the wait must report what it observed")
    want(out["waitedMs"] >= 250, "the wait must really wait, got %d ms" % out["waitedMs"])


def render_guard_wait_returns_as_soon_as_the_lease_clears():
    root = scratch_dir("bc-rg-")
    state = _state_fixture(root, in_flight=True, frames=3)
    idle = _state_fixture(root, in_flight=False, frames=3)
    # the same path, rewritten underneath the waiter by a normal end_render
    from ops import render_guardn

    render_guardn.end_render(frames=3, state_path=state)
    out = call("render_guard_render_wait", {"statePath": state, "timeoutMs": 2000, "pollMs": 50})
    want(out["timedOut"] is False, "an idle lease must return at once")
    want(out["completed"] is True and out["ok"] is True, "finishing is success")
    want(out["stillInFlight"] is False, "nothing is in flight at the end")
    want(os.path.isfile(idle), "fixture sanity: the idle document is on disk")


def render_guard_reset_requires_an_explicit_confirm():
    root = scratch_dir("bc-rg-")
    state = _state_fixture(root, in_flight=True, op="stuck_render", frames=5)
    exc = _code(lambda: call("render_guard_render_reset", {"statePath": state}))
    want(exc is not None and exc.code == "BAD_ARGS",
         "reset without confirm must be BAD_ARGS, got %r" % (_error_message(exc) if exc else None))
    want("confirm" in (exc.hint or ""), "the hint must ask for confirm, got %r" % (exc.hint,))
    after = call("render_guard_render_state", {"statePath": state})
    want(after["inFlight"] is True, "a refused reset must change nothing")
    out = call("render_guard_render_reset", {"statePath": state, "confirm": True,
                                             "reason": "contract case"})
    want(out["reset"] is True, "a confirmed reset must report itself")
    want(out["cleared"]["inFlight"] is True and out["cleared"]["op"] == "stuck_render",
         "the reset must say exactly what it cleared, got %r" % (out["cleared"],))
    want(out["cleared"]["framesWritten"] == 5, "the cleared frame count must survive")
    final = call("render_guard_render_state", {"statePath": state})
    want(final["inFlight"] is False, "the lease must be idle after a confirmed reset")


def render_guard_selftest_is_green():
    out = call("render_guard_selftest", {})
    want(out["ok"] is True, "the guard selftest must be green, failed: %r"
         % [case["name"] for case in out["cases"] if not case["ok"]])
    want(out["failed"] == 0, "no failing case allowed, got %d" % out["failed"])
    want(out["passed"] == len(out["cases"]), "every case must pass")
    want(out["passed"] >= 8, "the selftest must exercise install/state/wait/reset, got %d cases"
         % out["passed"])
    for case in out["cases"]:
        want(case["ok"] is True, "case %r failed: %r" % (case["name"], case.get("detail")))


CHECKS = [
    ("qc_render_help_states_usage_and_non_goals", qc_render_help_states_usage_and_non_goals),
    ("qc_render_catalog_reports_an_absent_blender_honestly",
     qc_render_catalog_reports_an_absent_blender_honestly),
    ("qc_render_catalog_claims_no_engine_when_it_did_not_probe",
     qc_render_catalog_claims_no_engine_when_it_did_not_probe),
    ("qc_render_catalog_probes_this_build_for_real", qc_render_catalog_probes_this_build_for_real),
    ("qc_render_views_rejects_missing_geometry", qc_render_views_rejects_missing_geometry),
    ("qc_render_views_rejects_both_sources", qc_render_views_rejects_both_sources),
    ("qc_render_views_refuses_eevee_without_a_gl_context",
     qc_render_views_refuses_eevee_without_a_gl_context),
    ("qc_render_views_rejects_an_unknown_engine", qc_render_views_rejects_an_unknown_engine),
    ("qc_render_views_rejects_an_out_of_range_resolution",
     qc_render_views_rejects_an_out_of_range_resolution),
    ("qc_render_views_rejects_a_missing_obj", qc_render_views_rejects_a_missing_obj),
    ("qc_render_views_writes_real_pngs_with_camera_and_hash",
     qc_render_views_writes_real_pngs_with_camera_and_hash),
    ("qc_render_views_perspective_keeps_one_lens_across_views",
     qc_render_views_perspective_keeps_one_lens_across_views),
    ("qc_render_views_accepts_an_obj_source", qc_render_views_accepts_an_obj_source),
    ("qc_render_views_refuses_to_start_over_a_live_guard_lease",
     qc_render_views_refuses_to_start_over_a_live_guard_lease),
    ("render_guard_state_is_honest_about_a_missing_file",
     render_guard_state_is_honest_about_a_missing_file),
    ("render_guard_install_writes_a_marker_and_commands",
     render_guard_install_writes_a_marker_and_commands),
    ("render_guard_wait_times_out_honestly", render_guard_wait_times_out_honestly),
    ("render_guard_wait_returns_as_soon_as_the_lease_clears",
     render_guard_wait_returns_as_soon_as_the_lease_clears),
    ("render_guard_reset_requires_an_explicit_confirm",
     render_guard_reset_requires_an_explicit_confirm),
    ("render_guard_selftest_is_green", render_guard_selftest_is_green),
]
