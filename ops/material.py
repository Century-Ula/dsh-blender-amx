"""material_* — Principled BSDF helpers built on bpy."""

import os
import tempfile

from ._util import as_list, bpy_module, need_object, scene
from .errors import OpsError
from .registry import register


# Accepted spellings for a texture slot -> the slot we actually wire.
# "Ambient Occlusion" is listed because the reference PBR set names it that way.
_TEXTURE_SLOTS = {
    "basecolor": "baseColor",
    "albedo": "baseColor",
    "diffuse": "baseColor",
    "metallic": "metallic",
    "metalness": "metallic",
    "roughness": "roughness",
    "normal": "normal",
    "ao": "ao",
    "ambientocclusion": "ao",
}

_COLOR_SPACES = {
    "baseColor": "sRGB",
    "metallic": "Non-Color",
    "roughness": "Non-Color",
    "normal": "Non-Color",
    "ao": "Non-Color",
}

_INTERPOLATIONS = ("Linear", "Closest", "Cubic")

# Canonical output spelling: the reference PBR set names the AO map
# "Ambient Occlusion", so reports use that wording rather than "ao".
_SLOT_LABELS = {
    "baseColor": "Base Color",
    "metallic": "Metallic",
    "roughness": "Roughness",
    "normal": "Normal",
    "ao": "Ambient Occlusion",
}


def _material(name):
    material = bpy_module().data.materials.get(str(name))
    if material is None:
        raise OpsError("MATERIAL_NOT_FOUND", "material %r not found" % (name,))
    return material


def _ensure_nodes(material):
    material.use_nodes = True
    tree = material.node_tree
    principled = next((node for node in tree.nodes if node.type == "BSDF_PRINCIPLED"), None)
    if principled is None:
        principled = tree.nodes.new("ShaderNodeBsdfPrincipled")
        output = next((node for node in tree.nodes if node.type == "OUTPUT_MATERIAL"), None) or tree.nodes.new("ShaderNodeOutputMaterial")
        tree.links.new(principled.outputs["BSDF"], output.inputs["Surface"])
    return principled


def _rgba(value, default=(0.8, 0.8, 0.8, 1.0)):
    if not isinstance(value, (list, tuple)) or not value:
        return list(default)
    values = [float(item) for item in value]
    if len(values) == 3:
        values.append(1.0)
    return values[:4]


def _slot_key(raw):
    key = str(raw or "").strip().lower().replace(" ", "").replace("_", "")
    return _TEXTURE_SLOTS.get(key)


def _texture_specs(args):
    """Normalise the optional `textures` mapping, or return {} when absent."""
    raw = args.get("textures")
    if raw in (None, "", {}):
        return {}
    if not isinstance(raw, dict):
        raise OpsError("BAD_ARGS", "textures must be a dict of slot -> image path")
    specs = {}
    for slot, path in raw.items():
        key = _slot_key(slot)
        if key is None:
            raise OpsError(
                "BAD_ARGS",
                "unknown texture slot %r" % (slot,),
                hint="known slots: Base Color, Metallic, Roughness, Ambient Occlusion, Normal",
            )
        if not isinstance(path, str) or not path.strip():
            raise OpsError("BAD_ARGS", "texture slot %r needs an image path" % (slot,))
        specs[key] = path.strip()
    return specs


def _load_image(material, path, interpolation, uv_map, color_space):
    bpy = bpy_module()
    absolute = os.path.abspath(path)
    if not os.path.isfile(absolute):
        raise OpsError("MISSING", "texture image not found: %s" % absolute)
    tree = material.node_tree
    image = bpy.data.images.load(absolute, check_existing=True)
    if image is None or tuple(image.size) == (0, 0):
        raise OpsError("NO_IMAGE", "Blender could not decode %s" % absolute)
    node = tree.nodes.new("ShaderNodeTexImage")
    node.image = image
    node.interpolation = interpolation
    node.extension = "REPEAT"
    node.label = os.path.basename(absolute)
    node.location = (-700, 200 - 220 * len(tree.nodes))
    image.colorspace_settings.name = color_space
    if uv_map:
        uv_node = tree.nodes.new("ShaderNodeUVMap")
        uv_node.uv_map = uv_map
        uv_node.location = (-900, node.location.y)
        tree.links.new(uv_node.outputs["UV"], node.inputs["Vector"])
    return node, image


def _mix_multiply(tree):
    """A RGBA multiply node plus its two colour inputs and result socket."""
    try:
        node = tree.nodes.new("ShaderNodeMixRGB")
        node.blend_type = "MULTIPLY"
        node.inputs["Fac"].default_value = 1.0
        return node, node.inputs["Color1"], node.inputs["Color2"], node.outputs["Color"]
    except RuntimeError:
        node = tree.nodes.new("ShaderNodeMix")
        node.data_type = "RGBA"
        node.blend_type = "MULTIPLY"
        node.inputs[0].default_value = 1.0
        return node, node.inputs[7], node.inputs[8], node.outputs[2]


def _wire_textures(material, principled, specs, uv_map, interpolation, base_color):
    """Attach image maps to a Principled node; returns one row per wired slot."""
    if not specs:
        return []
    tree = material.node_tree
    loaded = {}
    for key in ("baseColor", "metallic", "roughness", "normal", "ao"):
        path = specs.get(key)
        if not path:
            continue
        loaded[key] = _load_image(material, path, interpolation, uv_map, _COLOR_SPACES[key])

    base_source = None
    if "baseColor" in loaded:
        node, _image = loaded["baseColor"]
        tree.links.new(node.outputs["Color"], principled.inputs["Base Color"])
        base_source = node.outputs["Color"]

    if "metallic" in loaded:
        node, _image = loaded["metallic"]
        tree.links.new(node.outputs["Color"], principled.inputs["Metallic"])

    if "roughness" in loaded:
        node, _image = loaded["roughness"]
        tree.links.new(node.outputs["Color"], principled.inputs["Roughness"])

    if "normal" in loaded:
        node, _image = loaded["normal"]
        normal_map = tree.nodes.new("ShaderNodeNormalMap")
        normal_map.space = "TANGENT"
        normal_map.inputs["Strength"].default_value = 1.0
        tree.links.new(node.outputs["Color"], normal_map.inputs["Color"])
        tree.links.new(normal_map.outputs["Normal"], principled.inputs["Normal"])

    if "ao" in loaded:
        node, _image = loaded["ao"]
        _mix, color_a, color_b, result = _mix_multiply(tree)
        if base_source is not None:
            tree.links.new(base_source, color_a)
        else:
            color_a.default_value = list(base_color)
        tree.links.new(node.outputs["Color"], color_b)
        tree.links.new(result, principled.inputs["Base Color"])

    rows = []
    for key, (node, image) in loaded.items():
        absolute = os.path.abspath(str(specs[key]))
        rows.append(
            {
                "slot": _SLOT_LABELS[key],
                "path": absolute,
                "bytes": os.path.getsize(absolute) if os.path.isfile(absolute) else 0,
                "width": int(image.size[0]),
                "height": int(image.size[1]),
                "colorSpace": image.colorspace_settings.name,
                "interpolation": node.interpolation,
            }
        )
    return rows


@register("material", "scan", kind="read", help="List materials with user counts and slot membership.")
def scan(args):
    rows = []
    for material in bpy_module().data.materials:
        users = []
        for obj in scene().objects:
            for index, slot in enumerate(obj.material_slots):
                if slot.material is material:
                    users.append({"object": obj.name, "slot": index})
        rows.append({"name": material.name, "users": material.users, "slots": users, "nodes": bool(material.use_nodes)})
    return {"materials": rows, "count": len(rows)}


@register("material", "build", kind="write", args=["name", "base_color", "roughness", "metallic", "alpha", "emission", "emission_strength", "replace", "textures", "uv_map", "interpolation"], help="Create a Principled BSDF material with sane defaults; optional textures={slot: image path} wires Base Color / Metallic / Roughness / Ambient Occlusion / Normal image maps instead of a flat colour.")
def build(args):
    name = str(args.get("name") or "BC_Material")
    existing = bpy_module().data.materials.get(name)
    if existing is not None and not args.get("replace"):
        raise OpsError("ALREADY_EXISTS", "material %r exists; pass replace=true to rebuild" % name)
    material = existing or bpy_module().data.materials.new(name)
    material.use_nodes = True
    principled = _ensure_nodes(material)
    base = _rgba(args.get("base_color"))
    principled.inputs["Base Color"].default_value = base
    principled.inputs["Roughness"].default_value = float(args.get("roughness", 0.55))
    principled.inputs["Metallic"].default_value = float(args.get("metallic", 0.0))
    principled.inputs["Alpha"].default_value = float(args.get("alpha", base[3] or 1.0))
    if args.get("emission"):
        principled.inputs["Emission Color"].default_value = _rgba(args["emission"], (0, 0, 0, 1))
        principled.inputs["Emission Strength"].default_value = float(args.get("emission_strength", 1.0))
    material.diffuse_color = base

    specs = _texture_specs(args)
    uv_map = str(args.get("uv_map") or args.get("uvMap") or "").strip()
    interpolation = str(args.get("interpolation") or "Linear")
    if interpolation not in _INTERPOLATIONS:
        raise OpsError("BAD_ARGS", "interpolation must be one of %s" % ", ".join(_INTERPOLATIONS))
    textures = _wire_textures(material, principled, specs, uv_map, interpolation, base)
    return {
        "name": material.name,
        "baseColor": base,
        "roughness": float(args.get("roughness", 0.55)),
        "textures": textures,
        "uvMap": uv_map,
        "interpolation": interpolation,
    }


@register("material", "apply", kind="write", args=["material", "object", "objects"], help="Assign one material to one or more objects.")
def assign(args):
    material = _material(args.get("material"))
    targets = as_list(args.get("objects")) or as_list(args.get("object"))
    if not targets:
        raise OpsError("BAD_ARGS", "pass 'object' or 'objects'")
    applied = []
    for name in targets:
        obj = need_object({"object": name})
        if not obj.data or not hasattr(obj.data, "materials"):
            raise OpsError("NOT_MESH", "%r has no material slots" % name)
        if len(obj.material_slots) == 0:
            obj.data.materials.append(material)
        else:
            for index in range(len(obj.material_slots)):
                obj.material_slots[index].material = material
        applied.append({"object": obj.name, "slots": len(obj.material_slots)})
    return {"material": material.name, "applied": applied}


@register("material", "bake", kind="write", args=["object", "material", "bake_type"], help="Diffuse bake is not wired yet; reports the gap honestly instead of pretending.")
def bake(args):
    return {
        "supported": False,
        "reason": "bake needs a configured image node and Cycles/EEVEE render settings",
        "hint": "use render_lock + a custom render script for now; bake lands in P5.2",
        "object": args.get("object"),
        "material": args.get("material"),
    }


@register("material", "selftest", kind="write", args=["name"], help="Build a throwaway material and confirm its Principled inputs.")
def selftest(args):
    bpy = bpy_module()
    name = str(args.get("name") or "BC_Selftest")
    material = bpy.data.materials.get(name) or bpy.data.materials.new(name)
    material.use_nodes = True
    principled = _ensure_nodes(material)
    checks = {
        "nodes": bool(material.node_tree and material.node_tree.nodes),
        "principled": principled.type == "BSDF_PRINCIPLED",
        "baseColor": bool(principled.inputs.get("Base Color")),
    }

    # Texture wiring: write a tiny PNG, wire it, assert the nodes and links.
    temporary = os.path.join(tempfile.gettempdir(), "bc_material_selftest.png")
    image = bpy.data.images.get("BC_Selftest_Tex") or bpy.data.images.new("BC_Selftest_Tex", 4, 4, alpha=True)
    image.filepath_raw = temporary
    image.file_format = "PNG"
    image.save()
    textured = build(
        {
            "name": name + "_Tex",
            "replace": True,
            "textures": {"Base Color": temporary, "Normal": temporary, "Ambient Occlusion": temporary},
            "uv_map": "UVMap",
            "interpolation": "Closest",
        }
    )
    tree = bpy.data.materials[name + "_Tex"].node_tree
    textured_principled = next(node for node in tree.nodes if node.type == "BSDF_PRINCIPLED")
    checks["textureNodes"] = sum(1 for node in tree.nodes if node.type == "TEX_IMAGE") == 3
    checks["baseColorLinked"] = textured_principled.inputs["Base Color"].is_linked
    checks["normalMapLinked"] = bool(
        textured_principled.inputs["Normal"].is_linked
        and any(node.type == "NORMAL_MAP" for node in tree.nodes)
    )
    checks["texturesReported"] = len(textured.get("textures") or []) == 3
    checks["uvMapReported"] = textured.get("uvMap") == "UVMap"

    bpy.data.materials.remove(bpy.data.materials[name + "_Tex"], do_unlink=True)
    bpy.data.materials.remove(material, do_unlink=True)
    bpy.data.images.remove(image, do_unlink=True)
    return {"checks": checks, "ok": all(checks.values())}


@register("material", "help", kind="read", help="Cheat sheet for the material family.")
def help_(args):
    return {
        "family": "material",
        "ops": ["scan", "build", "apply", "bake", "selftest", "help"],
        "note": "build creates a Principled BSDF and can wire image maps via textures={slot: path}; apply assigns it to every slot of the target objects.",
        "textureSlots": ["Base Color", "Metallic", "Roughness", "Ambient Occlusion", "Normal"],
    }
