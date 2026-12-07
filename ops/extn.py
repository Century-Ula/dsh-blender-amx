"""ext_* — glTF container inspection and delivery mesh checks (bpy-free, pure python).

Two questions, two answers:

    ext_gltf_validate  Is this .glb/.gltf file internally consistent? Reports the
                       magic, version and chunk layout of a GLB, the parsed JSON,
                       `asset.version`, the scene/node/mesh/accessor counts, and every
                       accessor <-> bufferView <-> buffer reference problem it can
                       actually see. The issue list IS the verdict: each entry carries
                       a severity and a code.
    ext_mesh_check     Is this mesh fit to hand over for delivery? Boundary and
                       non-manifold edges, degenerate / zero-area / duplicated faces,
                       the sign of the signed volume, an unapplied scale when the
                       caller declares one, and the unit/axis convention as a stated
                       note.

Neither op claims full glTF 2.0 conformance. `checked` and `notChecked` list exactly
what ran; anything outside `checked` is refused with `NOT_IMPLEMENTED` rather than
guessed, and a caller that needs a real conformance run is told to use a bundled
validator instead of trusting this module.
"""

import base64
import json
import math
import os
import struct

from .errors import OpsError
from .registry import register

GLB_MAGIC = b"glTF"
CHUNK_JSON = 0x4E4F534A
CHUNK_BIN = 0x004E4942
CHUNK_NAMES = {CHUNK_JSON: "JSON", CHUNK_BIN: "BIN"}

COMPONENT_BYTES = {5120: 1, 5121: 1, 5122: 2, 5123: 2, 5125: 4, 5126: 4}
COMPONENT_FORMATS = {5120: "b", 5121: "B", 5122: "h", 5123: "H", 5125: "I", 5126: "f"}
TYPE_COMPONENTS = {
    "SCALAR": 1,
    "VEC2": 2,
    "VEC3": 3,
    "VEC4": 4,
    "MAT2": 4,
    "MAT3": 9,
    "MAT4": 16,
}

DEFAULT_MAX_ISSUES = 200
DEFAULT_WELD = 1e-6

VALIDATED = [
    "glb-magic-and-version",
    "glb-chunk-layout-and-lengths",
    "json-parse",
    "asset.version",
    "scene/node/mesh/accessor/bufferView/buffer counts",
    "accessor-componentType-and-type",
    "accessor-count-and-stride-fit-inside-its-bufferView",
    "bufferView-inside-its-buffer",
    "bufferView-0-inside-the-BIN-chunk",
    "mesh-primitive-attribute-and-index-references",
    "node-children-mesh-skin-scene-references",
    "animation-channel-and-sampler-references",
    "required-extensions-are-named-not-evaluated",
]

NOT_VALIDATED = [
    "full glTF 2.0 conformance (no Khronos validator is bundled)",
    "material / texture / image semantic validity",
    "animation keyframe values or interpolation correctness",
    "accessor data types versus their semantic (e.g. JOINTS_0 must be unsigned byte)",
    "Draco / Meshopt compressed payloads",
    "min/max bounds matching the actual accessor data",
    "gltfp/pbr extension schemas beyond naming them",
]

MESH_CHECKED = [
    "face indices in range",
    "boundary edges",
    "non-manifold edges (3+ faces on one edge)",
    "degenerate faces (repeated vertex)",
    "zero-area triangles",
    "duplicated faces (same vertex set)",
    "sign of the signed volume (winding heuristic)",
    "unapplied scale when the caller declares one",
    "unit and axis convention as a stated note",
]

MESH_NOT_CHECKED = [
    "self-intersection between non-adjacent faces",
    "wall thickness / printability (use print_walls)",
    "UV seams, normals, tangents, vertex colour",
    "whether the triangles are a valid manifold surface at all (only edge counts)",
    "unit conversion (the `unit` argument is reported, never applied)",
    "axis conversion (the `axis` argument is reported, never applied)",
]

MESH_NON_GOALS = [
    "does not repair anything, does not write a mesh, does not convert units or axes",
    "does not check self-intersection or wall thickness",
    "does not decide whether the model is good art, only whether it is fit to deliver",
]


# --------------------------------------------------------------------------- small helpers


def _text(args, key, required=False):
    value = args.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise OpsError("BAD_ARGS", "%s is required" % key, hint="pass a non-empty string")
        return None
    if not isinstance(value, str):
        raise OpsError("BAD_ARGS", "%s must be a string, got %s" % (key, type(value).__name__))
    return value.strip()


def _number(args, key, default=None, positive=False, minimum=None, maximum=None):
    value = args.get(key, default)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OpsError("BAD_ARGS", "%s must be a number, got %r" % (key, value))
    number = float(value)
    if positive and number <= 0.0:
        raise OpsError("BAD_ARGS", "%s must be > 0, got %r" % (key, value))
    if minimum is not None and number < minimum:
        raise OpsError("BAD_ARGS", "%s must be >= %r" % (key, minimum))
    if maximum is not None and number > maximum:
        raise OpsError("BAD_ARGS", "%s must be <= %r" % (key, maximum))
    return number


def _integer(args, key, default):
    value = args.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise OpsError("BAD_ARGS", "%s must be an integer, got %r" % (key, value))
    return value


def _point3(value, where):
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise OpsError("BAD_ARGS", "%s must be [x, y, z], got %r" % (where, value))
    out = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise OpsError("BAD_ARGS", "%s must hold numbers, got %r" % (where, value))
        out.append(float(item))
    return out


def _payload(args):
    """(bytes, source) from `path` or `bytes` (base64 string, data URI, or int list)."""
    path = _text(args, "path")
    raw = args.get("bytes")
    if path and raw is not None:
        raise OpsError("BAD_ARGS", "pass either path or bytes, not both", hint="bytes is for in-memory payloads")
    if path:
        target = os.path.abspath(os.path.expanduser(path))
        if not os.path.exists(target):
            raise OpsError("MISSING", "no such file: %s" % target, hint="pass an existing .glb/.gltf path")
        try:
            with open(target, "rb") as handle:
                data = handle.read()
        except OSError as exc:
            raise OpsError("IO", "cannot read %s: %s" % (target, exc)) from exc
        return data, {"kind": "path", "path": target, "bytes": len(data), "name": os.path.basename(target)}
    if raw is None:
        raise OpsError("BAD_ARGS", "ext_gltf_validate needs path or bytes", hint="one of: path=..., bytes=...")
    return _bytes_argument(raw), {"kind": "bytes", "bytes": None, "name": "bytes"}


def _bytes_argument(raw):
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("data:"):
            _, _, text = text.partition(",")
        try:
            return base64.b64decode(text, validate=False)
        except Exception as exc:  # noqa: BLE001 - a bad payload is caller input, not a bug
            raise OpsError("BAD_ARGS", "bytes is not valid base64: %s" % exc) from exc
    if isinstance(raw, (bytes, bytearray, memoryview)):
        return bytes(raw)
    if isinstance(raw, (list, tuple)):
        values = []
        for item in raw:
            if isinstance(item, bool) or not isinstance(item, int) or not 0 <= item <= 255:
                raise OpsError("BAD_ARGS", "bytes must hold integers 0..255, got %r" % (item,))
            values.append(item)
        return bytes(values)
    raise OpsError("BAD_ARGS", "bytes must be base64, bytes or a list of ints, got %s" % type(raw).__name__)


def _is_json_container(data):
    stripped = data.lstrip(b"\xef\xbb\xbf \t\r\n")
    return bool(stripped) and stripped[:1] in (b"{", b"[")


# --------------------------------------------------------------------------- GLB container


def _glb_chunks(data):
    """(header, chunks) for a GLB payload; raises OpsError on a container it cannot read."""
    if len(data) < 12:
        raise OpsError(
            "TRUNCATED",
            "a GLB header is 12 bytes, got %d" % len(data),
            hint="the file was cut short or is not a GLB",
        )
    magic, version, declared = struct.unpack_from("<4sII", data, 0)
    if magic != GLB_MAGIC:
        raise OpsError(
            "BAD_MAGIC",
            "GLB magic is %r, expected %r" % (magic, GLB_MAGIC),
            hint="pass a .glb (binary glTF) or a .gltf JSON file",
        )
    header = {"magic": magic.decode("ascii"), "version": version, "declaredLength": declared, "actualLength": len(data)}
    chunks = []
    offset = 12
    while offset + 8 <= len(data):
        length, kind = struct.unpack_from("<II", data, offset)
        body_start = offset + 8
        body_end = body_start + length
        chunks.append(
            {
                "index": len(chunks),
                "type": kind,
                "name": CHUNK_NAMES.get(kind, "0x%08X" % kind),
                "offset": offset,
                "length": length,
                "fits": body_end <= len(data),
                "body": data[body_start:min(body_end, len(data))],
            }
        )
        offset = body_end
        if length % 4:
            # The spec pads every chunk to 4 bytes; an unpadded chunk means we cannot
            # trust what follows, so stop walking instead of misreading it.
            break
    header["trailingBytes"] = max(0, len(data) - offset)
    return header, chunks


def _validate_glb(data, max_issues):
    header, chunks = _glb_chunks(data)
    issues = []
    skipped = [0]

    def add(severity, code, message, where=None):
        if len(issues) >= max_issues:
            skipped[0] += 1
            return
        item = {"severity": severity, "code": code, "message": message}
        if where:
            item["where"] = where
        issues.append(item)

    if header["version"] != 2:
        add("error", "BAD_VERSION", "GLB version is %d, glTF 2.0 is version 2" % header["version"])
    if header["declaredLength"] != header["actualLength"]:
        add(
            "error" if header["declaredLength"] > header["actualLength"] else "warning",
            "LENGTH_MISMATCH",
            "header declares %d bytes, the file is %d" % (header["declaredLength"], header["actualLength"]),
        )
    if not chunks:
        add("error", "NO_JSON_CHUNK", "the GLB carries no chunks")
    else:
        if chunks[0]["type"] != CHUNK_JSON:
            add("error", "NO_JSON_CHUNK", "chunk 0 is %s, a GLB must start with the JSON chunk" % chunks[0]["name"])
        for chunk in chunks:
            if not chunk["fits"]:
                add(
                    "error",
                    "CHUNK_TRUNCATED",
                    "chunk %d (%s) declares %d bytes but the file ends first" % (chunk["index"], chunk["name"], chunk["length"]),
                    where="chunks[%d]" % chunk["index"],
                )
            if chunk["index"] > 1:
                add(
                    "warning",
                    "EXTRA_CHUNK",
                    "chunk %d (%s) is beyond JSON+BIN and is not defined by glTF 2.0" % (chunk["index"], chunk["name"]),
                )
        json_chunk = chunks[0]
        if json_chunk["fits"]:
            body = json_chunk["body"]
            trimmed = body.rstrip(b" \t\r\n\x00")
            if len(body) % 4 != 0:
                add(
                    "warning",
                    "CHUNK_MISALIGNED",
                    "the JSON chunk is %d bytes: glTF 2.0 requires 4-byte alignment" % len(body),
                    where="chunks[0]",
                )
            elif len(trimmed) == len(body):
                add("note", "CHUNK_PADDING", "the JSON chunk is already 4-byte aligned, so no padding was needed")
            else:
                add("note", "CHUNK_PADDING", "the JSON chunk is space-padded to a 4-byte boundary, which is allowed")
        if len(chunks) > 1 and chunks[1]["type"] != CHUNK_BIN:
            add("note", "SECOND_CHUNK_NOT_BIN", "chunk 1 is %s, external buffers are used" % chunks[1]["name"])

    bin_chunk = None
    for chunk in chunks:
        if chunk["type"] == CHUNK_BIN:
            bin_chunk = chunk["body"]
            break

    document = None
    if chunks and chunks[0]["type"] == CHUNK_JSON and chunks[0]["fits"]:
        document = _parse_json(chunks[0]["body"], issues, add)
    return header, chunks, document, bin_chunk, issues, skipped[0], add


def _parse_json(body, issues, add):
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise OpsError("BAD_JSON", "the JSON chunk is not UTF-8: %s" % exc) from exc
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise OpsError(
            "BAD_JSON",
            "the JSON chunk does not parse: %s" % exc,
            hint="fix the JSON before asking for a per-reference verdict",
        ) from exc
    if not isinstance(document, dict):
        raise OpsError("BAD_JSON", "the glTF root must be a JSON object, got %s" % type(document).__name__)
    add("note", "JSON_OK", "the JSON chunk parses as one object")
    return document


# --------------------------------------------------------------------------- reference checks


def _validate_document(document, bin_length, max_issues, add):
    """Every accessor/bufferView/primitive/node/scene reference we can actually see."""

    def listing(key):
        value = document.get(key)
        if value is None:
            return []
        if not isinstance(value, list):
            add("error", "BAD_ROOT_MEMBER", "%s must be an array, got %s" % (key, type(value).__name__))
            return []
        return value

    asset = document.get("asset")
    if not isinstance(asset, dict):
        add("error", "ASSET_MISSING", "the root has no asset object")
        asset = {}
    else:
        version = asset.get("version")
        if not isinstance(version, str) or not version.strip():
            add("error", "ASSET_VERSION_MISSING", "asset.version is absent")
        elif not version.startswith("2."):
            add("error", "ASSET_VERSION", "asset.version is %r, this validator reads glTF 2.x" % version)
        else:
            add("note", "ASSET_VERSION", "asset.version is %s" % version)
        if "minVersion" in asset and isinstance(asset["minVersion"], str) and not version.startswith(asset["minVersion"][:2]):
            add("warning", "ASSET_MIN_VERSION", "asset.minVersion is %r but version is %r" % (asset["minVersion"], version))

    for extension in document.get("extensionsRequired") or []:
        add("note", "EXTENSION_NOT_EVALUATED", "extensionsRequired names %r; this validator does not read it" % (extension,))

    scenes = listing("scenes")
    nodes = listing("nodes")
    meshes = listing("meshes")
    accessors = listing("accessors")
    buffer_views = listing("bufferViews")
    buffers = listing("buffers")
    skins = listing("skins")
    animations = listing("animations")

    def flagged(where, items):
        return "%s[%s]" % (where, items)

    # --- accessors ---------------------------------------------------------
    for index, accessor in enumerate(accessors):
        where = "accessors[%d]" % index
        if not isinstance(accessor, dict):
            add("error", "ACCESSOR_NOT_OBJECT", "an accessor must be an object", where)
            continue
        component = accessor.get("componentType")
        if component not in COMPONENT_BYTES:
            add("error", "ACCESSOR_COMPONENT_TYPE", "componentType %r is not a glTF component type" % (component,), where)
            component = None
        kind = accessor.get("type")
        if kind not in TYPE_COMPONENTS:
            add("error", "ACCESSOR_TYPE", "type %r is not a glTF accessor type" % (kind,), where)
            kind = None
        count = accessor.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
            add("error", "ACCESSOR_COUNT", "count %r must be a positive integer" % (count,), where)
            count = None
        if accessor.get("sparse"):
            add("note", "ACCESSOR_SPARSE_NOT_READ", "sparse substitution is not applied by this validator", where)
        view_index = accessor.get("bufferView")
        if view_index is None:
            if not accessor.get("sparse"):
                add("warning", "ACCESSOR_NO_BUFFER", "neither bufferView nor sparse data backs this accessor", where)
            continue
        if isinstance(view_index, bool) or not isinstance(view_index, int) or not 0 <= view_index < len(buffer_views):
            add("error", "ACCESSOR_BUFFERVIEW_MISSING", "bufferView %r does not exist" % (view_index,), where)
            continue
        view = buffer_views[view_index]
        if not isinstance(view, dict):
            continue
        length = view.get("byteLength")
        if component is None or kind is None or count is None or not isinstance(length, int):
            continue
        element = COMPONENT_BYTES[component] * TYPE_COMPONENTS[kind]
        stride = view.get("byteStride") or element
        offset = accessor.get("byteOffset") or 0
        if not isinstance(stride, int) or not isinstance(offset, int):
            add("error", "ACCESSOR_OFFSET", "byteOffset/byteStride must be integers", where)
            continue
        needed = offset + (count - 1) * stride + element
        if needed > length:
            add(
                "error",
                "ACCESSOR_OVERRUN",
                "needs %d bytes of bufferView %d, which holds %d" % (needed, view_index, length),
                where,
            )
        if stride != element:
            add("note", "ACCESSOR_STRIDED", "byteStride %d differs from the tight element size %d" % (stride, element), where)

    # --- bufferViews -------------------------------------------------------
    for index, view in enumerate(buffer_views):
        where = "bufferViews[%d]" % index
        if not isinstance(view, dict):
            add("error", "BUFFERVIEW_NOT_OBJECT", "a bufferView must be an object", where)
            continue
        offset = view.get("byteOffset") or 0
        length = view.get("byteLength")
        if not isinstance(offset, int) or not isinstance(length, int) or length < 0:
            add("error", "BUFFERVIEW_OFFSET", "byteOffset/byteLength must be non-negative integers", where)
            continue
        buffer_index = view.get("buffer")
        if isinstance(buffer_index, bool) or not isinstance(buffer_index, int) or not 0 <= buffer_index < len(buffers):
            add("error", "BUFFERVIEW_BUFFER_MISSING", "buffer %r does not exist" % (buffer_index,), where)
            continue
        buffer = buffers[buffer_index]
        if not isinstance(buffer, dict):
            continue
        declared = buffer.get("byteLength")
        if isinstance(declared, int) and offset + length > declared:
            add(
                "error",
                "BUFFERVIEW_OVERRUN",
                "bufferView spans %d..%d but buffer %d is %d bytes" % (offset, offset + length, buffer_index, declared),
                where,
            )

    # --- buffers -----------------------------------------------------------
    for index, buffer in enumerate(buffers):
        if not isinstance(buffer, dict):
            continue
        where = "buffers[%d]" % index
        uri = buffer.get("uri")
        declared = buffer.get("byteLength")
        if uri is None:
            if index != 0:
                add("error", "BUFFER_NO_URI", "only buffer 0 may omit its uri", where)
            if bin_length is not None and isinstance(declared, int) and declared > bin_length:
                add(
                    "error",
                    "BUFFER_BIN_OVERRUN",
                    "buffer 0 declares %d bytes but the BIN chunk holds %d" % (declared, bin_length),
                    where,
                )
            continue
        if not isinstance(uri, str):
            add("error", "BUFFER_URI", "buffer uri must be a string", where)
            continue
        if not uri.startswith("data:"):
            add("warning", "EXTERNAL_BUFFER", "buffer %d points at %r; this validator does not fetch it" % (index, uri), where)
            continue
        try:
            payload = base64.b64decode(uri.partition(",")[2], validate=False)
        except Exception as exc:  # noqa: BLE001 - caller payload
            add("error", "BUFFER_URI", "embedded buffer %d does not decode: %s" % (index, exc), where)
            continue
        if isinstance(declared, int) and len(payload) < declared:
            add(
                "error",
                "BUFFER_URI_SHORT",
                "embedded buffer %d decodes to %d bytes, declares %d" % (index, len(payload), declared),
                where,
            )

    # --- meshes / primitives ----------------------------------------------
    for mesh_index, mesh in enumerate(meshes):
        where = "meshes[%d]" % mesh_index
        if not isinstance(mesh, dict):
            add("error", "MESH_NOT_OBJECT", "a mesh must be an object", where)
            continue
        primitives = mesh.get("primitives")
        if not isinstance(primitives, list) or not primitives:
            add("error", "MESH_NO_PRIMITIVES", "a mesh must carry at least one primitive", where)
            continue
        for prim_index, primitive in enumerate(primitives):
            prim_where = "%s.primitives[%d]" % (where, prim_index)
            if not isinstance(primitive, dict):
                add("error", "PRIMITIVE_NOT_OBJECT", "a primitive must be an object", prim_where)
                continue
            mode = primitive.get("mode", 4)
            if mode not in (0, 1, 2, 3, 4, 5, 6):
                add("error", "PRIMITIVE_MODE", "mode %r is not a glTF primitive mode" % (mode,), prim_where)
            attributes = primitive.get("attributes")
            if not isinstance(attributes, dict) or not attributes:
                add("error", "PRIMITIVE_NO_ATTRIBUTES", "a primitive needs an attributes object", prim_where)
            else:
                if "POSITION" not in attributes:
                    add("error", "PRIMITIVE_NO_POSITION", "a renderable primitive needs POSITION", prim_where)
                for name, accessor_index in attributes.items():
                    if (
                        isinstance(accessor_index, bool)
                        or not isinstance(accessor_index, int)
                        or not 0 <= accessor_index < len(accessors)
                    ):
                        add(
                            "error",
                            "PRIMITIVE_ATTRIBUTE_OOB",
                            "attribute %s points at accessor %r, which does not exist" % (name, accessor_index),
                            prim_where,
                        )
            if "indices" in primitive:
                index_accessor = primitive["indices"]
                if (
                    isinstance(index_accessor, bool)
                    or not isinstance(index_accessor, int)
                    or not 0 <= index_accessor < len(accessors)
                ):
                    add("error", "PRIMITIVE_INDEX_OOB", "indices points at accessor %r" % (index_accessor,), prim_where)
                elif accessors[index_accessor].get("type") != "SCALAR":
                    add("error", "PRIMITIVE_INDEX_NOT_SCALAR", "the index accessor must be SCALAR", prim_where)

    # --- nodes / scenes ----------------------------------------------------
    for node_index, node in enumerate(nodes):
        if not isinstance(node, dict):
            continue
        where = "nodes[%d]" % node_index
        if "mesh" in node:
            mesh_index = node["mesh"]
            if isinstance(mesh_index, bool) or not isinstance(mesh_index, int) or not 0 <= mesh_index < len(meshes):
                add("error", "NODE_MESH_OOB", "mesh %r does not exist" % (mesh_index,), where)
        if "skin" in node:
            skin_index = node["skin"]
            if isinstance(skin_index, bool) or not isinstance(skin_index, int) or not 0 <= skin_index < len(skins):
                add("error", "NODE_SKIN_OOB", "skin %r does not exist" % (skin_index,), where)
        children = node.get("children")
        if children is not None:
            if not isinstance(children, list):
                add("error", "NODE_CHILDREN", "children must be an array", where)
            else:
                for child in children:
                    if isinstance(child, bool) or not isinstance(child, int) or not 0 <= child < len(nodes):
                        add("error", "NODE_CHILD_OOB", "child %r does not exist" % (child,), where)
                    if child == node_index:
                        add("error", "NODE_SELF_CHILD", "node lists itself as its own child", where)

    for scene_index, scene in enumerate(scenes):
        if not isinstance(scene, dict):
            continue
        for node_index in scene.get("nodes") or []:
            if isinstance(node_index, bool) or not isinstance(node_index, int) or not 0 <= node_index < len(nodes):
                add("error", "SCENE_NODE_OOB", "scene node %r does not exist" % (node_index,), "scenes[%d]" % scene_index)

    default_scene = document.get("scene")
    if default_scene is not None:
        if isinstance(default_scene, bool) or not isinstance(default_scene, int) or not 0 <= default_scene < len(scenes):
            add("error", "SCENE_INDEX_OOB", "the default scene index %r does not exist" % (default_scene,))

    # --- animations --------------------------------------------------------
    for animation_index, animation in enumerate(animations):
        if not isinstance(animation, dict):
            continue
        where = "animations[%d]" % animation_index
        for channel_index, channel in enumerate(animation.get("channels") or []):
            if not isinstance(channel, dict):
                continue
            sampler_index = channel.get("sampler")
            if (
                isinstance(sampler_index, bool)
                or not isinstance(sampler_index, int)
                or not 0 <= sampler_index < len(animation.get("samplers") or [])
            ):
                add("error", "ANIMATION_SAMPLER_OOB", "channel %d names sampler %r" % (channel_index, sampler_index), where)
            target = channel.get("target")
            if isinstance(target, dict):
                node_index = target.get("node")
                if node_index is None:
                    add("note", "ANIMATION_NO_NODE", "channel %d targets no node" % channel_index, where)
                elif isinstance(node_index, bool) or not isinstance(node_index, int) or not 0 <= node_index < len(nodes):
                    add("error", "ANIMATION_TARGET_OOB", "channel %d targets node %r" % (channel_index, node_index), where)
        for sampler_index, sampler in enumerate(animation.get("samplers") or []):
            if not isinstance(sampler, dict):
                continue
            for key in ("input", "output"):
                accessor_index = sampler.get(key)
                if (
                    isinstance(accessor_index, bool)
                    or not isinstance(accessor_index, int)
                    or not 0 <= accessor_index < len(accessors)
                ):
                    add(
                        "error",
                        "ANIMATION_ACCESSOR_OOB",
                        "sampler %d %s names accessor %r" % (sampler_index, key, accessor_index),
                        where,
                    )

    return {
        "scenes": len(scenes),
        "nodes": len(nodes),
        "meshes": len(meshes),
        "primitives": sum(len(mesh.get("primitives") or []) for mesh in meshes if isinstance(mesh, dict)),
        "accessors": len(accessors),
        "bufferViews": len(buffer_views),
        "buffers": len(buffers),
        "materials": len(listing("materials")),
        "textures": len(listing("textures")),
        "images": len(listing("images")),
        "samplers": len(listing("samplers")),
        "skins": len(skins),
        "animations": len(animations),
        "cameras": len(listing("cameras")),
    }


def _summarise_issues(issues, skipped):
    errors = [item for item in issues if item["severity"] == "error"]
    warnings = [item for item in issues if item["severity"] == "warning"]
    notes = [item for item in issues if item["severity"] == "note"]

    def codes(items):
        seen = []
        for item in items:
            if item["code"] not in seen:
                seen.append(item["code"])
        return seen

    return {
        "verdict": {
            "ok": not errors,
            "errorCount": len(errors),
            "warningCount": len(warnings),
            "noteCount": len(notes),
            "errorCodes": codes(errors),
            "warningCodes": codes(warnings),
        },
        "issueCounts": {"error": len(errors), "warning": len(warnings), "note": len(notes), "suppressed": skipped},
    }


# --------------------------------------------------------------------------- handlers


@register(
    "ext",
    "gltf_validate",
    kind="read",
    args=["path", "bytes", "maxIssues"],
    help="Inspect a .glb/.gltf container and its cross-references; the issue list is the verdict.",
)
def ext_gltf_validate(args):
    data, source = _payload(args)
    source["bytes"] = len(data)
    max_issues = _integer(args, "maxIssues", DEFAULT_MAX_ISSUES)
    if max_issues < 1:
        raise OpsError("BAD_ARGS", "maxIssues must be >= 1, got %r" % (max_issues,))

    header = None
    chunks = []
    document = None
    bin_chunk = None
    if _is_json_container(data):
        container = "gltf"
        issues = []
        skipped = [0]

        def add(severity, code, message, where=None):
            if len(issues) >= max_issues:
                skipped[0] += 1
                return
            item = {"severity": severity, "code": code, "message": message}
            if where:
                item["where"] = where
            issues.append(item)

        document = _parse_json(data, issues, add)
    else:
        container = "glb"
        header, chunks, document, bin_chunk, issues, suppressed, add = _validate_glb(data, max_issues)
        skipped = [suppressed]

    if document is None:
        counts = {}
    else:
        counts = _validate_document(document, len(bin_chunk) if bin_chunk is not None else None, max_issues, add)

    summary = _summarise_issues(issues, skipped[0])
    result = {
        "ok": summary["verdict"]["ok"],
        "container": container,
        "source": source,
        "bytes": len(data),
        "chunks": [
            {key: value for key, value in chunk.items() if key != "body"} for chunk in chunks
        ],
        "json": {"valid": document is not None, "bytes": len(chunks[0]["body"]) if chunks else 0},
        "asset": (document or {}).get("asset") or {},
        "counts": counts,
        "issues": issues,
        "checked": list(VALIDATED),
        "notChecked": list(NOT_VALIDATED),
        "conformance": "not claimed: only `checked` ran; use a Khronos validator for conformance",
    }
    result.update(summary)
    if header:
        result["header"] = {
            "magic": header["magic"],
            "version": header["version"],
            "declaredLength": header["declaredLength"],
            "actualLength": header["actualLength"],
            "trailingBytes": header["trailingBytes"],
        }
    return result


# --------------------------------------------------------------------------- mesh loading


def _weld(vertices, tolerance):
    """Merge co-located vertices so an unwelded triangle soup can still have topology."""
    step = tolerance if tolerance and tolerance > 0 else 1e-9
    index = {}
    welded = []
    remap = []
    for point in vertices:
        key = tuple(int(round(value / step)) for value in point)
        slot = index.get(key)
        if slot is None:
            slot = len(welded)
            index[key] = slot
            welded.append(list(point))
        remap.append(slot)
    return welded, remap


def _triangles_from_faces(faces, vertex_count, base, where):
    triangles = []
    rejected = []
    for position, face in enumerate(faces):
        if not isinstance(face, (list, tuple)) or len(face) < 3:
            rejected.append({"face": position, "reason": "fewer than 3 indices"})
            continue
        indices = []
        bad = None
        for item in face:
            if isinstance(item, bool) or not isinstance(item, int):
                bad = "index %r is not an integer" % (item,)
                break
            value = item - base
            if not 0 <= value < vertex_count:
                bad = "index %r is outside 0..%d" % (item, vertex_count - 1)
                break
            indices.append(value)
        if bad:
            rejected.append({"face": position, "reason": bad})
            continue
        for corner in range(1, len(indices) - 1):
            triangles.append([indices[0], indices[corner], indices[corner + 1]])
    if rejected and not triangles:
        raise OpsError(
            "BAD_MESH",
            "no usable face in %s" % where,
            hint="faces are 1-based OBJ-style index lists",
            rejected=rejected[:5],
        )
    return triangles, rejected


def _obj_mesh(text, source):
    vertices = []
    faces = []
    skipped_lines = []
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        tag = parts[0]
        if tag == "v":
            try:
                vertices.append(_point3([float(token) for token in parts[1:4]], "v line %d" % number))
            except (OpsError, ValueError):
                skipped_lines.append(number)
        elif tag == "f":
            indices = []
            for token in parts[1:]:
                head = token.split("/")[0]
                try:
                    indices.append(int(head))
                except ValueError:
                    indices = []
                    break
            if len(indices) >= 3:
                faces.append(indices)
            else:
                skipped_lines.append(number)
    if not vertices or not faces:
        raise OpsError("BAD_MESH", "the OBJ has %d vertices and %d faces" % (len(vertices), len(faces)))
    # A negative OBJ index counts from the end of the vertex list.
    resolved = []
    for face in faces:
        resolved.append([index if index > 0 else len(vertices) + index + 1 for index in face])
    triangles, rejected = _triangles_from_faces(resolved, len(vertices), 1, "the OBJ")
    source.update({"format": "obj", "skippedLines": skipped_lines, "rejectedFaces": rejected})
    return vertices, triangles


def _buffer_payloads(document, bin_chunk):
    buffers = []
    for index, buffer in enumerate(document.get("buffers") or []):
        uri = (buffer or {}).get("uri")
        if uri is None:
            if bin_chunk is None:
                raise OpsError("BAD_BUFFER", "buffer %d points at a BIN chunk that is not there" % index)
            buffers.append(bin_chunk)
            continue
        if not isinstance(uri, str) or not uri.startswith("data:"):
            raise OpsError(
                "NOT_IMPLEMENTED",
                "buffer %d needs an external file (%r); this reader only reads embedded buffers" % (index, uri),
                hint="bundle the .glb so every buffer rides inside the BIN chunk",
            )
        try:
            buffers.append(base64.b64decode(uri.partition(",")[2], validate=False))
        except Exception as exc:  # noqa: BLE001 - caller payload
            raise OpsError("BAD_BUFFER", "buffer %d does not decode: %s" % (index, exc)) from exc
    return buffers


def _read_accessor(document, buffers, index):
    accessors = document.get("accessors") or []
    views = document.get("bufferViews") or []
    if not isinstance(index, int) or not 0 <= index < len(accessors):
        raise OpsError("BAD_MESH", "accessor %r does not exist" % (index,))
    accessor = accessors[index]
    if "bufferView" not in accessor:
        raise OpsError("NOT_IMPLEMENTED", "accessor %d has no bufferView (sparse accessors are not read)" % index)
    view = views[accessor["bufferView"]]
    data = buffers[view["buffer"]]
    component = accessor.get("componentType")
    kind = accessor.get("type")
    if component not in COMPONENT_FORMATS or kind not in TYPE_COMPONENTS:
        raise OpsError("NOT_IMPLEMENTED", "accessor %d uses componentType %r / type %r" % (index, component, kind))
    count = accessor.get("count")
    width = TYPE_COMPONENTS[kind]
    size = COMPONENT_BYTES[component] * width
    stride = view.get("byteStride") or size
    offset = (view.get("byteOffset") or 0) + (accessor.get("byteOffset") or 0)
    if offset + (count - 1) * stride + size > len(data):
        raise OpsError("BAD_MESH", "accessor %d runs past its buffer" % index)
    pattern = "<" + COMPONENT_FORMATS[component] * width
    values = []
    for step in range(count):
        values.append(struct.unpack_from(pattern, data, offset + step * stride))
    return values


def _glb_mesh(data, source):
    header, chunks, document, bin_chunk, _issues, _suppressed = _validate_glb(data, 1)
    if document is None:
        raise OpsError("BAD_JSON", "the GLB has no readable JSON chunk")
    if header["version"] != 2:
        raise OpsError("BAD_VERSION", "GLB version %d is not glTF 2.0" % header["version"])
    buffers = _buffer_payloads(document, bin_chunk)
    vertices = []
    triangles = []
    skipped_modes = []
    for mesh in document.get("meshes") or []:
        for primitive in mesh.get("primitives") or []:
            mode = primitive.get("mode", 4)
            if mode != 4:
                skipped_modes.append(mode)
                continue
            attributes = primitive.get("attributes") or {}
            if "POSITION" not in attributes:
                raise OpsError("BAD_MESH", "a primitive has no POSITION attribute")
            positions = _read_accessor(document, buffers, attributes["POSITION"])
            base = len(vertices)
            vertices.extend([[float(value) for value in row[:3]] for row in positions])
            if "indices" in primitive:
                index_rows = _read_accessor(document, buffers, primitive["indices"])
                flat = [int(row[0]) for row in index_rows]
                for corner in range(0, len(flat) - 2, 3):
                    triangles.append([base + flat[corner], base + flat[corner + 1], base + flat[corner + 2]])
            else:
                for corner in range(0, len(positions) - 2, 3):
                    triangles.append([base + corner, base + corner + 1, base + corner + 2])
    if not triangles:
        raise OpsError(
            "NOT_IMPLEMENTED",
            "the GLB holds no TRIANGLES primitive this reader can read",
            hint="primitive modes seen: %r" % (sorted(set(skipped_modes)) or [4],),
        )
    source.update({"format": "glb", "skippedPrimitiveModes": sorted(set(skipped_modes))})
    return vertices, triangles


def _mesh_from_args(args):
    mesh = args.get("mesh")
    soup = args.get("triangles")
    path = _text(args, "path")
    given = [name for name, value in (("mesh", mesh), ("triangles", soup), ("path", path)) if value is not None]
    if not given:
        raise OpsError("BAD_ARGS", "ext_mesh_check needs one mesh source", hint="one of: mesh=..., triangles=..., path=...")
    if len(given) > 1:
        raise OpsError("BAD_ARGS", "pass exactly one mesh source, got %r" % (given,))

    if mesh is not None:
        if not isinstance(mesh, dict):
            raise OpsError("BAD_ARGS", "mesh must be {vertices, faces}, got %s" % type(mesh).__name__)
        vertices = mesh.get("vertices")
        faces = mesh.get("faces")
        if not isinstance(vertices, list) or not vertices:
            raise OpsError("BAD_ARGS", "mesh.vertices must be a non-empty list")
        if not isinstance(faces, list) or not faces:
            raise OpsError("BAD_ARGS", "mesh.faces must be a non-empty list")
        points = [_point3(point, "mesh.vertices[%d]" % index) for index, point in enumerate(vertices)]
        flat = [item for face in faces if isinstance(face, (list, tuple)) for item in face]
        base = 0 if any(item == 0 for item in flat if isinstance(item, int)) else 1
        triangles, rejected = _triangles_from_faces(faces, len(points), base, "mesh.faces")
        return points, triangles, {
            "kind": "mesh",
            "indexBase": base,
            "rejectedFaces": rejected,
            "note": "faces were read as %d-based" % base,
        }

    if soup is not None:
        if not isinstance(soup, list) or not soup:
            raise OpsError("BAD_ARGS", "triangles must be a non-empty list of [p0, p1, p2]")
        points = []
        triangles = []
        for index, triangle in enumerate(soup):
            if not isinstance(triangle, (list, tuple)) or len(triangle) != 3:
                raise OpsError("BAD_ARGS", "triangles[%d] must hold exactly 3 points" % index)
            for corner in range(3):
                points.append(_point3(triangle[corner], "triangles[%d][%d]" % (index, corner)))
            triangles.append([3 * index, 3 * index + 1, 3 * index + 2])
        return points, triangles, {"kind": "triangles", "indexBase": 0, "note": "soup welded by coordinate"}

    target = os.path.abspath(os.path.expanduser(path))
    if not os.path.exists(target):
        raise OpsError("MISSING", "no such file: %s" % target, hint="pass an existing .obj/.glb/.gltf path")
    extension = os.path.splitext(target)[1].lower()
    try:
        with open(target, "rb") as handle:
            data = handle.read()
    except OSError as exc:
        raise OpsError("IO", "cannot read %s: %s" % (target, exc)) from exc
    source = {"kind": "path", "path": target, "bytes": len(data), "name": os.path.basename(target)}
    if extension == ".obj":
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("latin-1")
        vertices, triangles = _obj_mesh(text, source)
        return vertices, triangles, source
    if extension in (".glb", ".gltf") or data[:4] == GLB_MAGIC or _is_json_container(data):
        if _is_json_container(data):
            raise OpsError(
                "NOT_IMPLEMENTED",
                "a .gltf JSON file with external buffers is not read here",
                hint="export a .glb so the geometry rides in the BIN chunk",
            )
        vertices, triangles = _glb_mesh(data, source)
        return vertices, triangles, source
    raise OpsError(
        "NOT_IMPLEMENTED",
        "cannot read geometry from %r" % (extension or os.path.basename(target),),
        hint="supported: .obj, .glb; or pass mesh= / triangles=",
    )


# --------------------------------------------------------------------------- mesh checks


def _cross(left, right):
    return (
        left[1] * right[2] - left[2] * right[1],
        left[2] * right[0] - left[0] * right[2],
        left[0] * right[1] - left[1] * right[0],
    )


def _sub(left, right):
    return (left[0] - right[0], left[1] - right[1], left[2] - right[2])


def _triangle_area(vertices, triangle):
    a, b, c = (vertices[index] for index in triangle)
    return 0.5 * math.sqrt(sum(value * value for value in _cross(_sub(b, a), _sub(c, a))))


def _signed_volume(vertices, triangles):
    total = 0.0
    for triangle in triangles:
        a, b, c = (vertices[index] for index in triangle)
        total += (
            a[0] * (b[1] * c[2] - b[2] * c[1])
            - a[1] * (b[0] * c[2] - b[2] * c[0])
            + a[2] * (b[0] * c[1] - b[1] * c[0])
        )
    return total / 6.0


def _topology(vertices, triangles, weld_tolerance):
    edge_counts = {}
    degenerate = []
    zero_area = []
    area_floor = max(weld_tolerance * weld_tolerance, 1e-12)
    seen_faces = {}
    duplicate = []
    for position, triangle in enumerate(triangles):
        if len(set(triangle)) < 3:
            degenerate.append(position)
            continue
        area = _triangle_area(vertices, triangle)
        if area <= area_floor:
            zero_area.append(position)
        key = tuple(sorted(triangle))
        if key in seen_faces:
            duplicate.append({"face": position, "duplicateOf": seen_faces[key]})
        else:
            seen_faces[key] = position
        for corner in range(3):
            a = triangle[corner]
            b = triangle[(corner + 1) % 3]
            edge = (a, b) if a < b else (b, a)
            edge_counts[edge] = edge_counts.get(edge, 0) + 1

    boundary = [edge for edge, count in edge_counts.items() if count == 1]
    non_manifold = [edge for edge, count in edge_counts.items() if count > 2]
    used = set()
    for triangle in triangles:
        used.update(triangle)
    euler = len(used) - len(edge_counts) + len(triangles)
    return {
        "vertices": len(vertices),
        "triangles": len(triangles),
        "edges": len(edge_counts),
        "usedVertices": len(used),
        "euler": euler,
        "boundaryEdges": len(boundary),
        "nonManifoldEdges": len(non_manifold),
        "degenerateFaces": len(degenerate),
        "zeroAreaFaces": len(zero_area),
        "duplicateFaces": len(duplicate),
        "closed": bool(triangles) and not boundary and not non_manifold,
        "boundaryExamples": [list(edge) for edge in boundary[:5]],
        "nonManifoldExamples": [list(edge) for edge in non_manifold[:5]],
        "degenerateExamples": degenerate[:5],
        "zeroAreaExamples": zero_area[:5],
        "duplicateExamples": duplicate[:5],
    }


def _scale_of(args):
    """(scale triple, unapplied bool, note) from `scale` (3 numbers, a number, or 16 numbers)."""
    value = args.get("scale")
    if value is None:
        return None, False, "no scale was declared, so nothing was compared against the identity"
    if isinstance(value, bool):
        raise OpsError("BAD_ARGS", "scale must be a number, a 3-list or a 16-list, got %r" % (value,))
    if isinstance(value, (int, float)):
        triple = [float(value)] * 3
    elif isinstance(value, (list, tuple)) and len(value) == 3:
        triple = []
        for item in value:
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                raise OpsError("BAD_ARGS", "scale entries must be numbers, got %r" % (item,))
            triple.append(float(item))
        if min(triple) == 0.0:
            raise OpsError("BAD_ARGS", "a zero scale collapses the mesh, got %r" % (value,))
    elif isinstance(value, (list, tuple)) and len(value) == 16:
        numbers = []
        for item in value:
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                raise OpsError("BAD_ARGS", "matrix scale entries must be numbers, got %r" % (item,))
            numbers.append(float(item))
        # column-major 4x4, as glTF stores it: the basis columns carry the scale.
        triple = [
            math.sqrt(numbers[0] ** 2 + numbers[1] ** 2 + numbers[2] ** 2),
            math.sqrt(numbers[4] ** 2 + numbers[5] ** 2 + numbers[6] ** 2),
            math.sqrt(numbers[8] ** 2 + numbers[9] ** 2 + numbers[10] ** 2),
        ]
    else:
        raise OpsError(
            "BAD_ARGS",
            "scale must be a number, a 3-list or a 16-list, got %s" % (type(value).__name__,),
        )
    applied = all(abs(component - 1.0) <= 1e-6 for component in triple)
    note = "scale %r is identity" % (triple,) if applied else "scale %r is not baked in" % (triple,)
    return triple, not applied, note


@register(
    "ext",
    "ext_mesh_check",
    kind="read",
    args=["path", "mesh", "triangles", "scale", "axis", "unit", "weld"],
    help="Delivery geometry gate: boundary/non-manifold edges, degenerate/duplicate/zero-area faces, winding, scale, unit/axis notes.",
)
def ext_mesh_check(args):
    vertices, triangles, source = _mesh_from_args(args)
    tolerance = _number(args, "weld", DEFAULT_WELD, positive=True)
    axis = (_text(args, "axis") or "z-up").lower().replace("_", "-")
    if axis in ("z", "zup"):
        axis = "z-up"
    elif axis in ("y", "yup"):
        axis = "y-up"
    if axis not in ("z-up", "y-up"):
        raise OpsError("BAD_ARGS", "axis must be 'z-up' or 'y-up', got %r" % (axis,))
    unit = _text(args, "unit") or "unknown"
    scale_triple, scale_unapplied, scale_note = _scale_of(args)

    welded, remap = _weld(vertices, tolerance)
    mapped = [[remap[index] for index in triangle] for triangle in triangles]
    topology = _topology(welded, mapped, tolerance)
    volume = _signed_volume(welded, mapped)

    low = [min(point[axis_index] for point in welded) for axis_index in range(3)]
    high = [max(point[axis_index] for point in welded) for axis_index in range(3)]

    issues = []

    def add(severity, code, message, count=None, examples=None):
        item = {"severity": severity, "code": code, "message": message}
        if count is not None:
            item["count"] = count
        if examples:
            item["examples"] = examples
        issues.append(item)

    if source.get("rejectedFaces"):
        add(
            "error",
            "FACE_INDEX_OUT_OF_RANGE",
            "%d face(s) name a vertex that does not exist and were dropped" % len(source["rejectedFaces"]),
            len(source["rejectedFaces"]),
            source["rejectedFaces"][:3],
        )
    if topology["boundaryEdges"]:
        add(
            "error",
            "BOUNDARY_EDGES",
            "%d edge(s) belong to a single face: the surface is open" % topology["boundaryEdges"],
            topology["boundaryEdges"],
            topology["boundaryExamples"],
        )
    if topology["nonManifoldEdges"]:
        add(
            "error",
            "NON_MANIFOLD_EDGES",
            "%d edge(s) are shared by 3 or more faces" % topology["nonManifoldEdges"],
            topology["nonManifoldEdges"],
            topology["nonManifoldExamples"],
        )
    if topology["degenerateFaces"]:
        add(
            "error",
            "DEGENERATE_FACES",
            "%d face(s) repeat a vertex index" % topology["degenerateFaces"],
            topology["degenerateFaces"],
            topology["degenerateExamples"],
        )
    if topology["zeroAreaFaces"]:
        add(
            "error",
            "ZERO_AREA_TRIANGLES",
            "%d triangle(s) have an area at or below the weld tolerance squared" % topology["zeroAreaFaces"],
            topology["zeroAreaFaces"],
            topology["zeroAreaExamples"],
        )
    if topology["duplicateFaces"]:
        add(
            "error",
            "DUPLICATE_FACES",
            "%d face(s) repeat an earlier face's vertex set" % topology["duplicateFaces"],
            topology["duplicateFaces"],
            topology["duplicateExamples"],
        )
    if scale_unapplied:
        add(
            "warning",
            "UNAPPLIED_SCALE",
            "the object scale %r is not baked into the vertices; apply it before export" % (scale_triple,),
        )
    if topology["closed"] and volume < 0.0:
        add(
            "warning",
            "INVERTED_WINDING",
            "the signed volume is negative (%s), so the normals point inward" % ("%.6g" % volume,),
        )
    add(
        "note",
        "AXIS_CONVENTION",
        "the mesh is declared %s; this check reports the convention and never converts it "
        "(glTF, three.js and Roblox are Y-up, Blender is Z-up)" % axis,
    )
    add("note", "UNIT_CONVENTION", "the mesh is declared in %r; no unit conversion is applied" % (unit,))
    add("note", "SCALE", scale_note)

    blocking = [item["code"] for item in issues if item["severity"] == "error"]
    warnings = [item["code"] for item in issues if item["severity"] == "warning"]
    return {
        "ok": not blocking,
        "source": source,
        "counts": {
            "vertices": topology["vertices"],
            "weldedVertices": len(welded),
            "triangles": topology["triangles"],
            "edges": topology["edges"],
        },
        "bbox": {
            "low": low,
            "high": high,
            "size": [high[index] - low[index] for index in range(3)],
            "diagonal": math.sqrt(sum((high[index] - low[index]) ** 2 for index in range(3))),
        },
        "topology": topology,
        "signedVolume": volume,
        "scale": {"provided": scale_triple is not None, "matrix": scale_triple, "applied": not scale_unapplied},
        "conventions": {
            "axis": axis,
            "unit": unit,
            "converted": False,
            "note": "conventions are reported, never applied; convert before delivery if they differ",
        },
        "issues": issues,
        "verdict": {
            "deliverable": not blocking,
            "blocking": blocking,
            "warnings": warnings,
            "issueCount": len(issues),
        },
        "checked": list(MESH_CHECKED),
        "notChecked": list(MESH_NOT_CHECKED),
        "nonGoals": list(MESH_NON_GOALS),
    }
