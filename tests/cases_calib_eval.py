"""Contract cases for the calib, eval and ext families (P6.6 / P6.7).

Every fixture here is generated in-process: a hand-written PNG (so no Pillow is needed),
a hand-written GLB container, a hand-written .gltf document and a hand-written .obj
through `obj_fixture`. No network, no Blender, no numpy.

The numbers are derived from the fixture geometry, never copied from a previous run:
a 10 mm cube has 6 quad faces and 0 boundary edges, a quad sheet has 4, a 30 px pair with
a 60 mm length is 2 mm/px, and a render with one painted rectangle has exactly one blob.
"""

import json
import os
import shutil
import struct
import zlib

from ops.errors import OpsError
from qc_support import Skip, call, obj_fixture, scratch_dir, want

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# 10 mm cube, wound outwards.
CUBE = {
    "vertices": [
        [0, 0, 0],
        [10, 0, 0],
        [10, 10, 0],
        [0, 10, 0],
        [0, 0, 10],
        [10, 0, 10],
        [10, 10, 10],
        [0, 10, 10],
    ],
    "faces": [[1, 4, 3, 2], [5, 6, 7, 8], [1, 2, 6, 5], [2, 3, 7, 6], [3, 4, 8, 7], [4, 1, 5, 8]],
}

QUAD = {
    "vertices": [[0, 0, 0], [10, 0, 0], [10, 10, 0], [0, 10, 0]],
    "faces": [[1, 2, 3, 4]],
}


# --------------------------------------------------------------------------- fixtures


def _png(path, width, height, rects=(), background=(255, 255, 255)):
    """An 8-bit RGB PNG, filter 0 only, so the fixture needs no Pillow."""
    rows = []
    for y in range(height):
        line = bytearray()
        for x in range(width):
            colour = background
            for x0, y0, x1, y1, fill in rects:
                if x0 <= x < x1 and y0 <= y < y1:
                    colour = fill
                    break
            line.extend(colour)
        rows.append(b"\x00" + bytes(line))

    def chunk(tag, body):
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

    payload = (
        PNG_SIGNATURE
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"".join(rows), 9))
        + chunk(b"IEND", b"")
    )
    with open(path, "wb") as handle:
        handle.write(payload)
    return path


def _glb(document, binary=b""):
    """A minimal GLB container: 12-byte header, JSON chunk, optional BIN chunk."""
    body = json.dumps(document).encode("utf-8")
    body += b" " * ((4 - len(body) % 4) % 4)
    chunks = struct.pack("<II", len(body), 0x4E4F534A) + body
    if binary:
        padded = binary + b"\x00" * ((4 - len(binary) % 4) % 4)
        chunks += struct.pack("<II", len(padded), 0x004E4942) + padded
    return b"glTF" + struct.pack("<II", 2, 12 + len(chunks)) + chunks


def _codes(result):
    return sorted({issue.get("code") for issue in result.get("issues") or []})


def _error(op, args):
    """Return the OpsError code, or fail the case if nothing was raised."""
    try:
        call(op, args)
    except OpsError as exc:
        return exc.code
    raise AssertionError("%s accepted arguments it should have refused: %r" % (op, sorted(args)))


class _Work(object):
    """A scratch directory that is always removed again."""

    def __enter__(self):
        self.path = scratch_dir()
        return self.path

    def __exit__(self, *exc):
        shutil.rmtree(self.path, ignore_errors=True)
        return False


# --------------------------------------------------------------------------- calib


def calib_points_give_the_expected_factor():
    with _Work() as work:
        image = _png(os.path.join(work, "ref.png"), 40, 20)
        store = os.path.join(work, "calib.json")
        result = call(
            "calib_run",
            {
                "label": "case-flat",
                "path": image,
                "points": {"a": [0, 0], "b": [30, 0]},
                "realLength": 60,
                "unit": "mm",
                "storePath": store,
            },
        )
        want(abs(result["unitPerPx"] - 2.0) < 1e-12, "60 mm over 30 px must be 2 mm/px, got %r" % result["unitPerPx"])
        want(result["lengthPx"] == 30.0, "lengthPx should be 30.0, got %r" % result["lengthPx"])
        want(result["data"]["pointsInsideImage"] is True, "both points are inside a 40x20 image")
        want(result["stored"]["written"] is True, "the factor should have been written to storePath")
        want(os.path.exists(store), "storePath %s was not created" % store)
        payload = json.load(open(store, "r", encoding="utf-8"))
        want(payload["unitPerPx"] == result["unitPerPx"], "stored unitPerPx must match the answer")


def calib_length_px_form():
    with _Work() as work:
        image = _png(os.path.join(work, "ref.png"), 32, 32)
        result = call(
            "calib_run",
            {
                "label": "case-px",
                "path": image,
                "lengthPx": 8,
                "realLength": 4,
                "unit": "cm",
                "storePath": os.path.join(work, "px.json"),
            },
        )
        want(abs(result["unitPerPx"] - 0.5) < 1e-12, "4 cm over 8 px must be 0.5 cm/px, got %r" % result["unitPerPx"])
        want(result["unitPerPxUnit"] == "cm/px", "the declared unit must be carried, got %r" % result["unitPerPxUnit"])


def calib_stored_label_roundtrips():
    with _Work() as work:
        image = _png(os.path.join(work, "ref.png"), 40, 20)
        store = os.path.join(work, "calib.json")
        first = call("calib_run", {"label": "case-rt", "path": image, "lengthPx": 10, "realLength": 25, "storePath": store})
        second = call("calib_run", {"label": "case-rt", "path": image, "storePath": store})
        want(second["source"]["kind"] == "store", "a label that is already calibrated must be reused")
        want(second["unitPerPx"] == first["unitPerPx"], "%r != %r" % (second["unitPerPx"], first["unitPerPx"]))
        want(second["stored"]["reused"] is True, "the reused record should say so")


def calib_without_a_length_never_invents_one():
    with _Work() as work:
        image = _png(os.path.join(work, "ref.png"), 40, 20)
        result = call("calib_run", {"label": "case-blank", "path": image, "storePath": os.path.join(work, "blank.json")})
        want(result["unit"] is None, "without a real length the unit must stay null, got %r" % result["unit"])
        want(result["unitPerPx"] is None, "without a real length unitPerPx must stay null")
        want(result["stored"] is None, "nothing may be stored without a measurement")


def calib_incomplete_measurement_is_refused():
    with _Work() as work:
        image = _png(os.path.join(work, "ref.png"), 40, 20)
        code = _error("calib_run", {"label": "case-gap", "path": image, "points": [[0, 0], [10, 0]]})
        want(code == "BAD_ARGS", "points without realLength must be BAD_ARGS, got %r" % code)
        code = _error("calib_run", {"label": "case-out", "path": image, "points": [[0, 0], [99, 0]], "realLength": 10})
        want(code == "BAD_ARGS", "a point outside the image must be BAD_ARGS, got %r" % code)


def calib_help_states_the_non_goals():
    result = call("calib_help", {})
    text = json.dumps(result).lower()
    want("invent" in text, "calib_help must say a length is never invented")
    want(len(result["nonGoals"]) >= 3, "calib_help should list its non-goals")
    want(result["formula"] == "unitPerPx = realLength / lengthPx", "the formula should be stated")


def calib_selftest_is_green():
    result = call("calib_selftest", {})
    want(result["ok"] is True, "calib_selftest reported %r failures" % result["failed"])
    want(result["passed"] == len(result["cases"]), "passed must count the cases")
    want(result["failed"] == 0, "failed should be 0, got %r" % result["failed"])
    want(result["passed"] >= 10, "expected at least 10 cases, got %r" % result["passed"])


# --------------------------------------------------------------------------- eval


def eval_run_scores_the_builtin_cases():
    result = call("eval_run", {})
    want(result["ok"] is True, "the built-in cases should all pass, failed=%r" % result["failed"])
    want(len(result["cases"]) >= 6, "expected at least 6 built-in cases, got %r" % len(result["cases"]))
    want(abs(result["detectionRate"] - 1.0) < 1e-12, "detection rate should be 1.0, got %r" % result["detectionRate"])
    want(result["falsePositives"] == 0, "the clean control case must not invent defects, got %r" % result["falsePositives"])
    want(result["missed"] == 0, "no injected defect should be missed, got %r" % result["missed"])


def eval_run_finds_an_injected_hole():
    result = call("eval_run", {"case": "mesh-hole"})
    case = result["cases"][0]
    want("BOUNDARY_EDGES" in case["detectedCodes"], "a dropped face must show as BOUNDARY_EDGES, got %r" % case["detectedCodes"])
    want(case["missed"] == [], "nothing should be missed, got %r" % case["missed"])
    want(case["detectionRate"] == 1.0, "one injected defect, one detection, got %r" % case["detectionRate"])


def eval_run_clean_mesh_has_no_codes():
    result = call("eval_run", {"case": {"name": "inline-clean", "kind": "mesh", "mesh": CUBE, "expect": []}})
    case = result["cases"][0]
    want(case["detectedCodes"] == [], "a clean cube should raise no error code, got %r" % case["detectedCodes"])
    want(case["passed"] is True, "a clean case with no codes must pass")


def eval_run_counts_a_render_pair():
    with _Work() as work:
        reference = _png(os.path.join(work, "ref.png"), 24, 16)
        render = _png(os.path.join(work, "render.png"), 24, 16, rects=[(4, 4, 10, 10, (0, 0, 0))])
        result = call("eval_run", {"reference": reference, "render": render, "expectBlobs": 1})
        case = result["cases"][0]
        want(case["detectedBlobs"] == 1, "one painted rectangle is one blob, got %r" % case["detectedBlobs"])
        want(case["passed"] is True and case["falsePositives"] == [], "one declared blob must pass")
        want(case["blobs"][0]["x0"] == 4 and case["blobs"][0]["y1"] == 10, "the blob box should cover the rectangle")


def eval_run_refuses_an_unknown_case():
    code = _error("eval_run", {"case": "no-such-builtin"})
    want(code == "BAD_ARGS", "an unknown built-in name must be BAD_ARGS, got %r" % code)


def eval_help_documents_the_scoring():
    result = call("eval_help", {})
    text = result["text"].lower()
    want("detectionrate" in text.replace(" ", ""), "eval_help must document the detection rate")
    want(len(result["builtinCases"]) >= 2, "eval_help should list its built-in cases")
    want(len(result["nonGoals"]) >= 2, "eval_help should state non-goals")


def eval_selftest_is_green():
    result = call("eval_selftest", {})
    want(result["ok"] is True, "eval_selftest reported %r failures" % result["failed"])
    want(result["passed"] == len(result["cases"]) and result["failed"] == 0, "the counters must agree with the cases")


# --------------------------------------------------------------------------- ext


def ext_gltf_validate_minimal_json_document():
    with _Work() as work:
        path = os.path.join(work, "min.gltf")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"asset": {"version": "2.0"}}, handle)
        result = call("ext_gltf_validate", {"path": path})
        want(result["container"] == "gltf", "a bare JSON document is the gltf container, got %r" % result["container"])
        want(result["json"]["valid"] is True, "the JSON must parse")
        want(result["asset"]["version"] == "2.0", "asset.version should be read, got %r" % result["asset"])
        want(result["verdict"]["ok"] is True, "a minimal 2.0 document has no errors, got %r" % result["verdict"])
        want(result["counts"]["meshes"] == 0, "there are no meshes in it")


def ext_gltf_validate_minimal_glb_container():
    result = call("ext_gltf_validate", {"bytes": _glb({"asset": {"version": "2.0"}})})
    want(result["container"] == "glb", "the glTF magic makes this a glb, got %r" % result["container"])
    want(result["header"]["magic"] == "glTF", "the header magic should be glTF, got %r" % result["header"]["magic"])
    want(len(result["chunks"]) == 1, "this container has one chunk, got %r" % len(result["chunks"]))
    want(result["chunks"][0]["name"] == "JSON", "the first chunk is JSON, got %r" % result["chunks"][0]["name"])
    want(result["verdict"]["ok"] is True, "no errors expected, got %r" % result["verdict"])


def ext_gltf_validate_reports_an_accessor_overrun():
    document = {
        "asset": {"version": "2.0"},
        "buffers": [{"byteLength": 4, "uri": "data:application/octet-stream;base64,AAAAAA=="}],
        "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": 400}],
        "accessors": [{"bufferView": 0, "componentType": 5126, "count": 100, "type": "VEC3"}],
    }
    result = call("ext_gltf_validate", {"bytes": _glb(document)})
    codes = _codes(result)
    want(any("OVERRUN" in code for code in codes), "a bufferView longer than its buffer must be flagged, got %r" % codes)
    want(result["verdict"]["ok"] is False, "that document must not verdict ok")


def ext_gltf_validate_refuses_bad_magic():
    code = _error("ext_gltf_validate", {"bytes": b"JUNK" + b"\x00" * 32})
    want(code == "BAD_MAGIC", "a non-glTF payload must be BAD_MAGIC, got %r" % code)


def ext_gltf_validate_states_what_it_checked():
    with _Work() as work:
        path = os.path.join(work, "min.gltf")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"asset": {"version": "2.0"}}, handle)
        result = call("ext_gltf_validate", {"path": path})
        want(len(result["checked"]) >= 5, "the result must list what was checked")
        want(len(result["notChecked"]) >= 1, "the result must list what was not checked")
        want("conformance" in result["conformance"].lower(), "conformance must not be claimed")


def ext_mesh_check_clean_cube_is_deliverable():
    result = call("ext_mesh_check", {"mesh": CUBE})
    want(result["topology"]["closed"] is True, "the cube should be closed")
    want(result["topology"]["boundaryEdges"] == 0, "a closed cube has no boundary edges, got %r" % result["topology"]["boundaryEdges"])
    want(result["topology"]["triangles"] == 12, "6 quads is 12 triangles, got %r" % result["topology"]["triangles"])
    want(result["verdict"]["deliverable"] is True, "a clean cube is deliverable, got %r" % result["verdict"])
    want(result["counts"]["vertices"] == 8, "8 corner vertices, got %r" % result["counts"]["vertices"])


def ext_mesh_check_open_surface_is_blocked():
    result = call("ext_mesh_check", {"mesh": QUAD})
    want(result["topology"]["boundaryEdges"] == 4, "one quad has 4 boundary edges, got %r" % result["topology"]["boundaryEdges"])
    want(result["topology"]["closed"] is False, "a quad sheet is not closed")
    want(result["verdict"]["deliverable"] is False, "an open sheet is not deliverable")
    want("BOUNDARY_EDGES" in _codes(result), "BOUNDARY_EDGES should be reported, got %r" % _codes(result))


def ext_mesh_check_duplicate_and_zero_area():
    duplicated = call("ext_mesh_check", {"mesh": {"vertices": QUAD["vertices"], "faces": [[1, 2, 3], [1, 2, 3]]}})
    want(duplicated["topology"]["duplicateFaces"] == 1, "one repeated triangle, got %r" % duplicated["topology"]["duplicateFaces"])
    want("DUPLICATE_FACES" in _codes(duplicated), "DUPLICATE_FACES should be reported, got %r" % _codes(duplicated))

    collinear = {"vertices": [[0, 0, 0], [1, 0, 0], [2, 0, 0]], "faces": [[1, 2, 3]]}
    flat = call("ext_mesh_check", {"mesh": collinear})
    want(flat["topology"]["zeroAreaFaces"] == 1, "a collinear triangle has zero area, got %r" % flat["topology"]["zeroAreaFaces"])
    want("ZERO_AREA_TRIANGLES" in _codes(flat), "ZERO_AREA_TRIANGLES should be reported, got %r" % _codes(flat))


def ext_mesh_check_non_manifold_edge():
    mesh = {"vertices": [[0, 0, 0], [10, 0, 0], [0, 10, 0], [0, -10, 0], [0, 0, 10]], "faces": [[1, 2, 3], [1, 2, 4], [1, 2, 5]]}
    result = call("ext_mesh_check", {"mesh": mesh})
    want(result["topology"]["nonManifoldEdges"] >= 1, "an edge shared by three faces is non-manifold, got %r" % result["topology"])
    want("NON_MANIFOLD_EDGES" in _codes(result), "NON_MANIFOLD_EDGES should be reported, got %r" % _codes(result))


def ext_mesh_check_accepts_obj_and_zero_based_mesh():
    with _Work() as work:
        path = obj_fixture(name=os.path.join(work, "quad.obj"))
        from_obj = call("ext_mesh_check", {"path": path})
        want(from_obj["topology"]["boundaryEdges"] == 4, "the quad fixture has 4 boundary edges, got %r" % from_obj["topology"]["boundaryEdges"])
        want(from_obj["source"]["kind"] == "path", "the source should say it came from a file, got %r" % from_obj["source"])

    zero_based = {"vertices": CUBE["vertices"], "faces": [[index - 1 for index in face] for face in CUBE["faces"]]}
    result = call("ext_mesh_check", {"mesh": zero_based})
    want(result["topology"]["closed"] is True, "a 0-based cube is the same cube")
    want(result["counts"]["vertices"] == 8, "the 0-based cube still has 8 vertices, got %r" % result["counts"]["vertices"])


def ext_mesh_check_warns_on_unapplied_scale():
    result = call("ext_mesh_check", {"mesh": CUBE, "scale": 2})
    want(result["scale"]["provided"] is True and result["scale"]["applied"] is False, "a bare scale factor is not applied")
    want("UNAPPLIED_SCALE" in _codes(result), "UNAPPLIED_SCALE should be a warning, got %r" % _codes(result))
    want(result["verdict"]["deliverable"] is True, "an unapplied scale alone should not block delivery")


def ext_mesh_check_states_the_axis_convention():
    result = call("ext_mesh_check", {"mesh": CUBE, "axis": "Z"})
    want(result["conventions"]["converted"] is False, "no axis conversion is performed")
    want("AXIS_CONVENTION" in _codes(result), "the Z-up note should be stated, got %r" % _codes(result))


def ext_unknown_key_is_bad_args():
    code = _error("ext_mesh_check", {"mesh": CUBE, "bogusKey": 1})
    want(code == "BAD_ARGS", "an unknown key must be BAD_ARGS, got %r" % code)


CHECKS = [
    ("calib_points_give_the_expected_factor", calib_points_give_the_expected_factor),
    ("calib_length_px_form", calib_length_px_form),
    ("calib_stored_label_roundtrips", calib_stored_label_roundtrips),
    ("calib_without_a_length_never_invents_one", calib_without_a_length_never_invents_one),
    ("calib_incomplete_measurement_is_refused", calib_incomplete_measurement_is_refused),
    ("calib_help_states_the_non_goals", calib_help_states_the_non_goals),
    ("calib_selftest_is_green", calib_selftest_is_green),
    ("eval_run_scores_the_builtin_cases", eval_run_scores_the_builtin_cases),
    ("eval_run_finds_an_injected_hole", eval_run_finds_an_injected_hole),
    ("eval_run_clean_mesh_has_no_codes", eval_run_clean_mesh_has_no_codes),
    ("eval_run_counts_a_render_pair", eval_run_counts_a_render_pair),
    ("eval_run_refuses_an_unknown_case", eval_run_refuses_an_unknown_case),
    ("eval_help_documents_the_scoring", eval_help_documents_the_scoring),
    ("eval_selftest_is_green", eval_selftest_is_green),
    ("ext_gltf_validate_minimal_json_document", ext_gltf_validate_minimal_json_document),
    ("ext_gltf_validate_minimal_glb_container", ext_gltf_validate_minimal_glb_container),
    ("ext_gltf_validate_reports_an_accessor_overrun", ext_gltf_validate_reports_an_accessor_overrun),
    ("ext_gltf_validate_refuses_bad_magic", ext_gltf_validate_refuses_bad_magic),
    ("ext_gltf_validate_states_what_it_checked", ext_gltf_validate_states_what_it_checked),
    ("ext_mesh_check_clean_cube_is_deliverable", ext_mesh_check_clean_cube_is_deliverable),
    ("ext_mesh_check_open_surface_is_blocked", ext_mesh_check_open_surface_is_blocked),
    ("ext_mesh_check_duplicate_and_zero_area", ext_mesh_check_duplicate_and_zero_area),
    ("ext_mesh_check_non_manifold_edge", ext_mesh_check_non_manifold_edge),
    ("ext_mesh_check_accepts_obj_and_zero_based_mesh", ext_mesh_check_accepts_obj_and_zero_based_mesh),
    ("ext_mesh_check_warns_on_unapplied_scale", ext_mesh_check_warns_on_unapplied_scale),
    ("ext_mesh_check_states_the_axis_convention", ext_mesh_check_states_the_axis_convention),
    ("ext_unknown_key_is_bad_args", ext_unknown_key_is_bad_args),
]
