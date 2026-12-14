"""Contract checks for the tank100 v5 additions (document items O4/O10/O12/O16/O17).

Pure-Python: no Blender required. Blender-side behaviour is exercised by the
selftests (material_selftest, uv_selftest, audit_selftest) and by the before/after
render comparison recorded in docs/tank100-issue-to-change.md.
"""

import os
import sys
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ops import registry  # noqa: E402
from ops.errors import OpsError  # noqa: E402
from qc_support import Skip, call, want  # noqa: E402

APPENDED = {
    "material_build": ["textures", "uv_map", "interpolation"],
    "uv_stats": ["resolution", "perFace"],
    "audit_mesh": ["sharpAngle"],
    "audit_scene": ["manifest", "expected"],
    "deliver_export": ["strict", "manifestPath"],
    "qc_render_views": ["blend"],
}


def contract_surface_appended():
    for op, added in APPENDED.items():
        args = list(registry.resolve(op)["args"] or [])
        tail = args[-len(added):] if added else []
        want(tail == added, "%s args tail is %r, expected appended %r" % (op, tail, added))


def material_texture_slot_validation():
    from ops import material

    want(material._slot_key("Base Color") == "baseColor", "spaced slot name must normalise")
    want(material._slot_key("ambient_occlusion") == "ao", "underscored AO alias must normalise")
    want(material._slot_key("metalness") == "metallic", "metalness alias must map to metallic")
    want(material._slot_key("bogus") is None, "unknown slot must not normalise")
    specs = material._texture_specs({"textures": {"Base Color": "a.png", "Normal": " n.png "}})
    want(specs == {"baseColor": "a.png", "normal": "n.png"}, "unexpected specs: %r" % (specs,))
    want(material._texture_specs({}) == {}, "absent textures must be empty")
    want(material._COLOR_SPACES["baseColor"] == "sRGB", "Base Color must be sRGB")
    for slot in ("metallic", "roughness", "normal", "ao"):
        want(material._COLOR_SPACES[slot] == "Non-Color", "%s must be Non-Color" % slot)
    for bad in ("not-a-dict", ["Base Color"]):
        try:
            material._texture_specs({"textures": bad})
        except OpsError as exc:
            want(exc.code == "BAD_ARGS", "expected BAD_ARGS, got %s" % exc.code)
        else:
            raise AssertionError("textures=%r must raise BAD_ARGS" % (bad,))
    for bad in ({"No Such Slot": "a.png"}, {"": "a.png"}, {"Base Color": ""}):
        try:
            material._texture_specs({"textures": bad})
        except OpsError as exc:
            want(exc.code == "BAD_ARGS", "expected BAD_ARGS, got %s" % exc.code)
        else:
            raise AssertionError("textures=%r must raise BAD_ARGS" % (bad,))


def _fake_mesh(name, materials=("M",), polygons=(1,)):
    return SimpleNamespace(name=name, users=1, materials=list(materials), polygons=list(polygons))


def _fake_obj(name, mesh, scale=(1.0, 1.0, 1.0), rotation=(0.0, 0.0, 0.0)):
    return SimpleNamespace(name=name, type="MESH", data=mesh, scale=list(scale), rotation_euler=list(rotation))


def deliver_export_blockers_pure():
    from ops import deliver

    clean = _fake_obj("ok", _fake_mesh("ok-mesh"))
    want(deliver._export_blockers([clean]) == [], "a clean object must have no blockers")
    no_material = _fake_obj("bare", _fake_mesh("bare-mesh", materials=()))
    no_faces = _fake_obj("empty", _fake_mesh("empty-mesh", polygons=()))
    unmoved = _fake_obj("scaled", _fake_mesh("scaled-mesh"), scale=(2.0, 1.0, 1.0))
    shared = _fake_mesh("shared-mesh")
    codes = {item["code"] for item in deliver._export_blockers(
        [no_material, no_faces, unmoved, _fake_obj("a", shared), _fake_obj("b", shared)])}
    want(codes == {"NO_MATERIAL", "NO_FACES", "UNAPPLIED_TRANSFORM", "SHARED_MESH"},
         "unexpected blocker codes: %r" % (sorted(codes),))


def audit_sharp_angle_validation():
    for bad in (0, -5, 181, "wide"):
        try:
            call("audit_mesh", {"sharpAngle": bad})
        except OpsError as exc:
            want(exc.code == "BAD_ARGS", "expected BAD_ARGS for sharpAngle=%r, got %s" % (bad, exc.code))
        else:
            raise AssertionError("sharpAngle=%r must raise BAD_ARGS" % (bad,))


def uv_newell_2d():
    from ops import uv

    want(abs(uv._newell_2d([(0, 0), (1, 0), (1, 1), (0, 1)]) - 1.0) < 1e-12, "unit square area must be 1")
    want(abs(uv._newell_2d([(0, 0), (2, 0), (0, 2)]) - 2.0) < 1e-12, "right triangle area must be 2")


def qc_render_blend_source_pure():
    from ops import qc_rendern

    try:
        qc_rendern._source({"blend": os.path.join(ROOT, "no-such-file-tank100.blend")})
    except OpsError as exc:
        want(exc.code == "MISSING", "missing blend must raise MISSING, got %s" % exc.code)
    else:
        raise AssertionError("missing .blend must raise MISSING")
    try:
        qc_rendern._source({"path": os.path.join(ROOT, "no-such-file-tank100.blend")})
    except OpsError as exc:
        want(exc.code == "MISSING", "path ending .blend must take the blend branch, got %s" % exc.code)
    else:
        raise AssertionError("missing .blend path must raise MISSING")
    marker = os.path.join(HERE, "_tank100_probe.blend")
    try:
        with open(marker, "wb") as handle:
            handle.write(b"BLENDER-v000")
    except OSError as exc:
        raise Skip("cannot write a scratch .blend here (%s)" % exc) from exc
    try:
        mesh, source = qc_rendern._source({"blend": marker})
        want(source["kind"] == "blend", "blend source kind expected, got %r" % source.get("kind"))
        want(source["bytes"] == len(b"BLENDER-v000") and len(source["sha256"]) == 64, "blend source must carry bytes and sha256")
        want(mesh["bounds"] is None, "bounds must be probed later in Blender, not guessed")
    finally:
        try:
            os.unlink(marker)
        except OSError:
            pass
    try:
        qc_rendern._source({"blend": marker, "parts": [{"id": "x", "prim": "box", "size": [1, 1, 1]}]})
    except OpsError as exc:
        want(exc.code == "BAD_ARGS", "blend+parts must raise BAD_ARGS, got %s" % exc.code)
    else:
        raise AssertionError("blend plus parts must raise BAD_ARGS")


CHECKS = [
    ("tank100_contract_surface_appended", contract_surface_appended),
    ("tank100_material_texture_slot_validation", material_texture_slot_validation),
    ("tank100_deliver_export_blockers_pure", deliver_export_blockers_pure),
    ("tank100_audit_sharp_angle_validation", audit_sharp_angle_validation),
    ("tank100_uv_newell_2d", uv_newell_2d),
    ("tank100_qc_render_blend_source_pure", qc_render_blend_source_pure),
]
