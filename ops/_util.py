"""Small helpers shared by contract families (original implementation)."""

import json
import os
import time

_STATE = None


def state_dir():
    global _STATE
    if _STATE is None:
        base = os.environ.get("AMX_STATE") or os.environ.get("BLENDERCORE_STATE") or os.path.join(os.path.expanduser("~"), ".dsh", "dsh-blender-amx")
        os.makedirs(base, exist_ok=True)
        _STATE = base
    return _STATE


def read_json(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def write_json(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return path


def store_path(family, name):
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in str(name))
    return os.path.join(state_dir(), family, safe + ".json")


def bpy_module():
    import bpy  # imported lazily so the registry works outside Blender

    return bpy


def scene():
    return bpy_module().context.scene


def object_by_name(name):
    if not name:
        return None
    return bpy_module().data.objects.get(str(name))


def need_object(args, key="object"):
    name = args.get(key)
    obj = object_by_name(name)
    if obj is None:
        raise ValueError("object %r not found" % (name,))
    return obj


def stamp():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def as_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]
