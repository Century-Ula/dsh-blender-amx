"""material_* — Principled BSDF helpers built on bpy."""

from ._util import as_list, bpy_module, need_object, scene
from .errors import OpsError
from .registry import register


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


@register("material", "build", kind="write", args=["name", "base_color", "roughness", "metallic", "alpha", "emission", "emission_strength", "replace"], help="Create a Principled BSDF material with sane defaults.")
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
    return {"name": material.name, "baseColor": base, "roughness": float(args.get("roughness", 0.55))}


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
    name = str(args.get("name") or "BC_Selftest")
    material = bpy_module().data.materials.get(name) or bpy_module().data.materials.new(name)
    material.use_nodes = True
    principled = _ensure_nodes(material)
    checks = {
        "nodes": bool(material.node_tree and material.node_tree.nodes),
        "principled": principled.type == "BSDF_PRINCIPLED",
        "baseColor": bool(principled.inputs.get("Base Color")),
    }
    bpy_module().data.materials.remove(material, do_unlink=True)
    return {"checks": checks, "ok": all(checks.values())}


@register("material", "help", kind="read", help="Cheat sheet for the material family.")
def help_(args):
    return {
        "family": "material",
        "ops": ["scan", "build", "apply", "bake", "selftest", "help"],
        "note": "build creates a Principled BSDF; apply assigns it to every slot of the target objects.",
    }
