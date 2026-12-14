"""Deliver family: turn a scene into files, then prove the files are what you think.

`deliver_export` is the only op here that needs Blender; it exports through the
operators Blender actually ships (glTF, FBX, OBJ, STL, USD) rather than writing
formats by hand, and then verifies the result on disk — an export operator that
returns `{'FINISHED'}` and produces no file is a real failure mode.

`deliver_verify` is bpy-free and is what a gate or a reviewer calls later: file
present, non-empty, plausible extension, optional size and sha256 match against a
previous delivery record.

Ops in the contract directory: deliver_export, deliver_verify, deliver_help.
"""

import os

from . import registry
from ._util import bpy_module, read_json, stamp, write_json
from .errors import OpsError

FORMATS = {
    "glb": "gltf",
    "gltf": "gltf",
    "fbx": "fbx",
    "obj": "obj",
    "stl": "stl",
    "usd": "usd",
    "usda": "usd",
    "usdc": "usd",
}

DEFAULT_EXT = [".blend", ".fbx", ".glb", ".gltf", ".obj", ".stl", ".usd", ".usda", ".usdc", ".mtl", ".png", ".exr", ".json", ".md"]


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if str(item).strip()]
    text = str(value).strip()
    return [text] if text else []


def _target_objects(names):
    bpy = bpy_module()
    if not names:
        selected = [obj for obj in bpy.context.selected_objects if obj.type in {"MESH", "CURVE", "SURFACE", "META", "FONT"}]
        if not selected:
            raise OpsError(
                "NO_SELECTION",
                "nothing is selected and no 'objects' were named",
                hint="pass objects=['Name'] or select the objects in Blender first",
            )
        return selected
    out = []
    missing = []
    for name in names:
        obj = bpy.data.objects.get(name)
        if obj is None:
            missing.append(name)
        else:
            out.append(obj)
    if missing:
        raise OpsError("NOT_FOUND", "object(s) not found: %s" % ", ".join(missing), hint="check object names in the outliner")
    return out


def _export_blockers(objects):
    """Pre-export facts from O16: no material, no faces, unapplied transform, shared mesh."""
    blockers = []
    owners = {}
    for obj in objects:
        if obj.type != "MESH":
            continue
        mesh = obj.data
        if not mesh.materials:
            blockers.append({"object": obj.name, "code": "NO_MATERIAL", "detail": "mesh has no material slot"})
        if not len(mesh.polygons):
            blockers.append({"object": obj.name, "code": "NO_FACES", "detail": "mesh has no polygons"})
        if any(abs(value - 1.0) > 1e-4 for value in obj.scale) or any(abs(value) > 1e-4 for value in obj.rotation_euler):
            blockers.append({"object": obj.name, "code": "UNAPPLIED_TRANSFORM",
                             "detail": "scale %s rotation %s" % (tuple(round(v, 6) for v in obj.scale),
                                                                 tuple(round(v, 6) for v in obj.rotation_euler))})
        owners.setdefault(mesh.name, []).append(obj.name)
    for mesh_name, names in owners.items():
        if len(names) > 1:
            blockers.append({"object": names[0], "code": "SHARED_MESH",
                             "detail": "%d objects share mesh %r: %s" % (len(names), mesh_name, ", ".join(names))})
    return blockers


@registry.register(
    "deliver",
    "export",
    kind="write",
    args=["path", "format", "objects", "applyModifiers", "selectionOnly", "strict", "manifestPath"],
    help="Export the selection (or named objects) with Blender's own operators, then verify the file exists, report its sha256 and optionally write a manifest receipt; strict=true refuses on export blockers (no material, no faces, unapplied transform, shared mesh).",
)
def deliver_export(args):
    path = str(args.get("path") or "").strip()
    if not path:
        raise OpsError("BAD_ARGS", "deliver_export needs 'path'", hint="an absolute file path ending in .glb/.fbx/.obj/.stl/.usd")
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    fmt = str(args.get("format") or ext or "").lower().lstrip(".")
    if fmt not in FORMATS:
        raise OpsError(
            "BAD_FORMAT",
            "unsupported export format %r" % fmt,
            hint="supported: %s" % ", ".join(sorted(FORMATS)),
        )

    bpy = bpy_module()
    objects = _target_objects(_as_list(args.get("objects")))
    apply_modifiers = args.get("applyModifiers") is not False
    selection_only = bool(args.get("selectionOnly"))
    strict = bool(args.get("strict"))
    blockers = _export_blockers(objects)
    if strict and blockers:
        raise OpsError(
            "STRICT_BLOCKED",
            "%d export blocker(s) on the selected objects" % len(blockers),
            hint="; ".join("%s: %s" % (item["code"], item["object"]) for item in blockers[:8]),
        )

    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    for obj in objects:
        obj.select_set(True)
    bpy.context.view_layer.objects.active = objects[0]

    kind = FORMATS[fmt]
    if kind == "gltf":
        bpy.ops.export_scene.gltf(filepath=path, export_format="GLB" if fmt == "glb" else "GLTF_SEPARATE", use_selection=True, export_apply=apply_modifiers)
    elif kind == "fbx":
        bpy.ops.export_scene.fbx(filepath=path, use_selection=True, use_mesh_modifiers=apply_modifiers, apply_scale_options="FBX_SCALE_ALL")
    elif kind == "obj":
        bpy.ops.wm.obj_export(filepath=path, export_selected_objects=True, export_materials=True, apply_modifiers=apply_modifiers)
    elif kind == "stl":
        bpy.ops.wm.stl_export(filepath=path, export_selected_objects=True, ascii_format=False, apply_modifiers=apply_modifiers)
    else:
        bpy.ops.wm.usd_export(filepath=path, selected_objects_only=True, export_materials=True)

    if not os.path.exists(path):
        raise OpsError(
            "EXPORT_MISSING",
            "Blender's export operator returned without writing %s" % path,
            hint="check the addon log; some operators write next to the path or refuse silently",
        )
    size = os.path.getsize(path)
    digest = _digest(path)
    result = {
        "path": os.path.abspath(path),
        "format": fmt,
        "bytes": size,
        "sha256": digest,
        "objects": [obj.name for obj in objects],
        "applyModifiers": apply_modifiers,
        "selectionOnly": selection_only,
        "strict": strict,
        "blockers": blockers,
        "exportedAt": stamp(),
        "note": "size is the only proof available without re-importing; deliver_verify checks it again later.",
    }
    manifest_path = str(args.get("manifestPath") or "").strip()
    if manifest_path:
        manifest_path = os.path.abspath(manifest_path)
        os.makedirs(os.path.dirname(manifest_path), exist_ok=True)
        record = {
            "kind": "deliver-export-manifest",
            "version": 1,
            "createdAt": stamp(),
            "files": [{
                "path": result["path"],
                "bytes": size,
                "sha256": digest,
                "format": fmt,
                "objects": result["objects"],
                "applyModifiers": apply_modifiers,
            }],
        }
        write_json(manifest_path, record)
        result["manifestPath"] = manifest_path
    return result


def _digest(path):
    import hashlib

    sha = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 256), b""):
            sha.update(block)
    return sha.hexdigest()


@registry.register(
    "deliver",
    "verify",
    kind="read",
    args=["path", "manifest", "expectBytes", "minBytes"],
    help="Check an existing deliverable: present, non-empty, plausible type, optional size/hash match.",
)
def deliver_verify(args):
    path = str(args.get("path") or "").strip()
    if not path:
        raise OpsError("BAD_ARGS", "deliver_verify needs 'path'")
    if not os.path.exists(path):
        raise OpsError("MISSING", "%s does not exist" % path, hint="export first, or fix the path")
    if os.path.isdir(path):
        raise OpsError("IS_DIR", "%s is a directory" % path)

    size = os.path.getsize(path)
    ext = os.path.splitext(path)[1].lower()
    problems = []
    if size == 0:
        problems.append("zero-byte file")
    min_bytes = int(args.get("minBytes") or 1)
    if size < min_bytes:
        problems.append("%d bytes < minBytes %d" % (size, min_bytes))
    if ext and ext not in DEFAULT_EXT:
        problems.append("unexpected extension %s" % ext)

    expect = args.get("expectBytes")
    if expect is not None and int(expect) != size:
        problems.append("size %d does not match expected %d" % (size, int(expect)))

    digest = None
    manifest = args.get("manifest")
    if manifest:
        record = manifest if isinstance(manifest, dict) else read_json(str(manifest), None)
        if record is None:
            problems.append("manifest %r could not be read" % manifest)
        else:
            digest = _digest(path)
            listed = None
            for item in record.get("files") or []:
                if os.path.abspath(str(item.get("path") or "")) == os.path.abspath(path):
                    listed = item
                    break
            if listed is None:
                problems.append("file is not listed in the manifest")
            elif listed.get("sha256") and listed["sha256"] != digest:
                problems.append("sha256 differs from the manifest record")

    return {
        "path": os.path.abspath(path),
        "bytes": size,
        "extension": ext,
        "sha256": digest,
        "ok": not problems,
        "problems": problems,
        "verifiedAt": stamp(),
    }


@registry.register("deliver", "help", kind="read", args=[], help="What deliver_export and deliver_verify actually guarantee.")
def deliver_help(_args):
    return {
        "text": (
            "deliver\n"
            "  deliver_export  export via Blender's own operators (glb/gltf/fbx/obj/stl/usd),\n"
            "                  then assert the file exists and report its size\n"
            "  deliver_verify  present + non-empty + plausible extension, optional size and\n"
            "                  sha256 match against a gate_deliver record\n"
            "\n"
            "Export proves a file exists, not that it is correct. Re-import or render the\n"
            "result when correctness matters; use gate_deliver to record what was shipped.\n"
        )
    }
