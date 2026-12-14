"""qc_render_* — what this machine can render, and real multi-view frames from one rig.

    qc_render_catalog   which Blender exists here, which engines it accepts, which
                        Cycles devices it enumerates; evidence for every claim
    qc_render_views     render one mesh from N declared views with one camera rig and
                        return the PNG paths, the exact camera per view and a sha256
                        per frame
    qc_render_help      usage and explicit non-goals

Nothing here guesses at a GPU. The catalog is built from a real `--version` call and
a real `-b --python-expr`-style probe script; when Blender is absent the answer is
"absent, here is where I looked", never a fabricated device.

Rendering is a real headless launch. The frames are written only after Blender
returned a PNG of the requested size; a failed or timed-out launch raises
`RENDER_FAILED` and leaves no placeholder image behind. Framing is derived from the
mesh bounding box, so every result carries `approximate: true`: it is a reproducible
own rig, not a match for anybody else's reference camera.

The camera math is reused from `ops/blockoutn.py` (one basis, one ortho formula) and
extended with a perspective branch; the render launch follows the same
`-b --factory-startup -noaudio -P script -- config` pattern.
"""

import hashlib
import math
import os
import shutil
import struct
import subprocess
import tempfile

from . import blockoutn as _bmod
from ._util import state_dir, stamp, write_json
from .errors import OpsError
from .registry import register

FAMILY = "qc_render"
OP_CATALOG = "qc_render_catalog"
OP_VIEWS = "qc_render_views"
OP_HELP = "qc_render_help"

DEFAULT_VIEWS = ["front", "right", "top"]
DEFAULT_RESOLUTION = [512, 512]
DEFAULT_MARGIN = 0.08
DEFAULT_SAMPLES = 16
DEFAULT_TIMEOUT_S = 300
DEFAULT_LENS_MM = 50.0
DEFAULT_SENSOR_MM = 36.0
DEFAULT_SUN_ROTATION_DEG = [50.0, 0.0, 30.0]

# What the contract asks each build to expose, in the order a caller reads it.
DOCUMENTED_ENGINES = ["CYCLES", "BLENDER_EEVEE_NEXT", "BLENDER_WORKBENCH"]

_ENGINE_LABELS = {
    "CYCLES": "Cycles path tracer (CPU)",
    "BLENDER_EEVEE": "EEVEE realtime rasteriser",
    "BLENDER_EEVEE_NEXT": "EEVEE Next realtime rasteriser (the 4.2 name)",
    "BLENDER_WORKBENCH": "Workbench solid shading",
}

_ENGINE_ARG_MAP = {"cycles": "CYCLES", "workbench": "BLENDER_WORKBENCH"}
_ENGINE_REFUSED = {
    "eevee": "EEVEE needs a GL/GPU context; a background Blender on this host has none, so a "
             "headless EEVEE frame would be a lie or a crash",
    "eevee_next": "EEVEE needs a GL/GPU context; a background Blender on this host has none",
    "blender_eevee": "EEVEE needs a GL/GPU context; a background Blender on this host has none",
    "blender_eevee_next": "EEVEE needs a GL/GPU context; a background Blender on this host has none",
}

_VIEW_DIRECTIONS = {
    "front": (0.0, -1.0, 0.0),
    "right": (1.0, 0.0, 0.0),
    "top": (0.0, 0.0, 1.0),
    "iso": (1.0, -1.0, 1.0),
    "left": (-1.0, 0.0, 0.0),
    "back": (0.0, 1.0, 0.0),
    "bottom": (0.0, 0.0, -1.0),
}

NON_GOALS = [
    "no GPU scheduling: the catalog reports the devices Cycles enumerates, it never "
    "selects one, queues work on one, or promises a frame rate",
    "no interactive viewport capture: this family renders from a background Blender; a "
    "window grab belongs to rt_see, which owns that channel",
    "no video and no turntable: one PNG per declared view, with a hash, nothing in motion",
    "no reference-rig matching: framing is derived from the mesh bounds, so `approximate` "
    "is always true and an external reference camera cannot be reproduced here",
    "no network: the catalog reads the local Blender only",
]


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #


def _err(code, message, hint=None, op=None):
    return OpsError(code, message, hint=hint, family=FAMILY, op=op)


def _int_arg(value, what, low, high, default, op=None):
    if value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise _err("BAD_ARGS", "%s must be an integer, got %r" % (what, value), op=op) from exc
    if number < low or number > high:
        raise _err("BAD_ARGS", "%s must be between %d and %d, got %d" % (what, low, high, number), op=op)
    return number


def _num_arg(value, what, low, high, default, op=None):
    if value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise _err("BAD_ARGS", "%s must be a number, got %r" % (what, value), op=op) from exc
    if number < low or number > high:
        raise _err("BAD_ARGS", "%s must be between %g and %g, got %g" % (what, low, high, number), op=op)
    return number


def _ensure_dir(path):
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        raise _err("NO_OUT_DIR", "cannot create %r: %s" % (path, exc),
                   hint="set AMX_STATE to a writable directory, or pass outDir") from exc
    return path


def _write_text(path, text):
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    return path


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _png_size(path):
    """(width, height) read from the IHDR header — no Pillow, no numpy."""
    with open(path, "rb") as handle:
        head = handle.read(24)
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    return struct.unpack(">II", head[16:24])


def _safe_name(value, fallback):
    text = str(value or "").strip() or fallback
    bad = [ch for ch in text if ch in '\\/:*?"<>|']
    if bad:
        raise _err("BAD_ARGS", "name %r contains a path/illegal character %r" % (text, bad[0]),
                   op=OP_VIEWS)
    return text


def _reband(exc, op):
    """Re-brand an OpsError raised inside ops/blockoutn.py with this family."""
    if isinstance(exc, OpsError):
        return OpsError(exc.code, exc.message, hint=exc.hint, family=FAMILY, op=op)
    return exc


# --------------------------------------------------------------------------- #
# Blender discovery
# --------------------------------------------------------------------------- #

_BLENDER_CANDIDATES = [
    "C:/MS/Blender 5.1/blender.exe",
    "C:/Program Files/Blender Foundation/Blender 4.2/blender.exe",
    "C:/Program Files/Blender Foundation/Blender 4.1/blender.exe",
    "C:/Program Files/Blender Foundation/Blender 3.6/blender.exe",
]


def _find_blender(explicit=None):
    """(absolute path or None, list of places that were searched).

    An explicit path is a contract, not a hint: when the caller names an executable that
    is not there, this reports the absence instead of silently rendering with a different
    Blender.
    """
    candidates = []
    if explicit:
        requested = str(explicit)
        if os.path.isfile(requested):
            return os.path.abspath(requested), [requested]
        return None, [requested]
    env = os.environ.get("AMX_BLENDER") or os.environ.get("BLENDER_EXE")
    if env:
        candidates.append(env)
    candidates.extend(_BLENDER_CANDIDATES)
    found = shutil.which("blender")
    if found:
        candidates.append(found)
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return os.path.abspath(candidate), candidates
    if explicit:
        return None, [str(explicit)]
    return None, candidates


_PROBE_SCRIPT = r'''# generated by ops/qc_rendern.py -- do not edit
import json

import bpy

print("AMX-BLENDER " + bpy.app.version_string)
try:
    enum = [item.identifier for item in bpy.types.RenderSettings.bl_rna.properties["engine"].enum_items]
    print("AMX-ENUM " + json.dumps(enum))
except Exception as exc:  # noqa: BLE001 - the probe reports, it does not crash
    print("AMX-ENUM-ERR " + repr(exc)[:300])

tried = {}
for name in ("CYCLES", "BLENDER_EEVEE_NEXT", "BLENDER_WORKBENCH", "BLENDER_EEVEE"):
    try:
        bpy.context.scene.render.engine = name
        tried[name] = "accepted"
    except Exception as exc:  # noqa: BLE001
        tried[name] = "refused: %s" % str(exc)[:300]
print("AMX-TRY " + json.dumps(tried))

try:
    enum_after = [item.identifier for item in bpy.types.RenderSettings.bl_rna.properties["engine"].enum_items]
    print("AMX-ENUM-AFTER " + json.dumps(enum_after))
except Exception as exc:  # noqa: BLE001
    print("AMX-ENUM-AFTER-ERR " + repr(exc)[:300])

try:
    prefs = bpy.context.preferences.addons["cycles"].preferences
    prefs.get_devices()
    devices = [{"id": str(device.id), "name": str(device.name), "type": str(device.type)}
               for device in prefs.devices]
    print("AMX-DEVICES " + json.dumps(devices))
except Exception as exc:  # noqa: BLE001
    print("AMX-DEVICES-ERR " + repr(exc)[:300])

print("AMX-DONE")
'''


def _blender_version(blender, timeout_s):
    command = [blender, "--version"]
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return {"ok": False, "version": None, "command": command,
                "error": "`blender --version` did not answer within %ss" % timeout_s}
    except OSError as exc:
        return {"ok": False, "version": None, "command": command,
                "error": "cannot launch %r: %s" % (blender, exc)}
    lines = [line.strip() for line in (completed.stdout or "").splitlines() if line.strip()]
    version = None
    for line in lines:
        if line.lower().startswith("blender "):
            version = line.split(None, 1)[1].strip()
            break
    if completed.returncode != 0 or not version:
        tail = "\n".join(((completed.stderr or "") or (completed.stdout or "")).strip().splitlines()[-6:])
        return {"ok": False, "version": version, "command": command,
                "error": "`blender --version` exited %s: %s" % (completed.returncode, tail or "no output")}
    return {"ok": True, "version": version, "command": command,
            "stdoutTail": "\n".join(lines[-3:]), "executable": blender}


def _probe_blender(blender, timeout_s):
    """Run the engine/device probe in a real headless Blender."""
    workdir = tempfile.mkdtemp(prefix="amx-qc-probe-")
    script_path = os.path.join(workdir, "probe.py")
    command = [blender, "-b", "--factory-startup", "-noaudio", "-P", script_path]
    try:
        _write_text(script_path, _PROBE_SCRIPT)
        try:
            completed = subprocess.run(command, cwd=workdir, capture_output=True, text=True,
                                       timeout=timeout_s)
        except subprocess.TimeoutExpired:
            return {"ok": False, "command": command,
                    "error": "the engine/device probe did not finish within %ss" % timeout_s}
        except OSError as exc:
            return {"ok": False, "command": command, "error": "cannot launch %r: %s" % (blender, exc)}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    stdout = completed.stdout or ""
    stderr = completed.stderr or ""
    tail = "\n".join((stdout.strip() or stderr.strip()).splitlines()[-6:])
    if completed.returncode != 0 or "AMX-DONE" not in stdout:
        return {"ok": False, "command": command,
                "error": "the engine/device probe exited %s: %s" % (completed.returncode, tail or "no output")}

    record = {"ok": True, "command": command, "version": None, "enumBefore": [], "enumAfter": [],
              "tried": {}, "devices": [], "devicesError": None, "stdoutTail": tail}
    for line in stdout.splitlines():
        if line.startswith("AMX-BLENDER "):
            record["version"] = line[len("AMX-BLENDER "):].strip()
        elif line.startswith("AMX-ENUM-AFTER "):
            try:
                record["enumAfter"] = [str(item) for item in _json_load(line[len("AMX-ENUM-AFTER "):])]
            except ValueError:
                record["enumAfter"] = []
        elif line.startswith("AMX-ENUM "):
            try:
                record["enumBefore"] = [str(item) for item in _json_load(line[len("AMX-ENUM "):])]
            except ValueError:
                record["enumBefore"] = []
        elif line.startswith("AMX-TRY "):
            try:
                payload = _json_load(line[len("AMX-TRY "):])
                record["tried"] = {str(key): str(value) for key, value in payload.items()}
            except (ValueError, AttributeError):
                record["tried"] = {}
        elif line.startswith("AMX-DEVICES "):
            try:
                record["devices"] = [item for item in _json_load(line[len("AMX-DEVICES "):])
                                     if isinstance(item, dict)]
            except ValueError:
                record["devices"] = []
        elif line.startswith("AMX-DEVICES-ERR "):
            record["devicesError"] = line[len("AMX-DEVICES-ERR "):].strip()
    return record


def _json_load(text):
    import json

    return json.loads(text)


def _engine_evidence(identifier, tried, enum_after):
    entry = tried.get(identifier) if isinstance(tried, dict) else None
    if entry == "accepted":
        return "available", "Blender accepted scene.render.engine = %r" % identifier
    if entry:
        return "not_configured", "Blender refused scene.render.engine = %r: %s" % (identifier, entry)
    if identifier in (enum_after or []):
        return "available", "this build lists %r in its engine enum" % identifier
    return "not_configured", "this build does not offer %r (engine enum: %s)" % (
        identifier, ", ".join(enum_after or ["<empty>"]))


def _catalog_engines(probe, probed):
    seen = []
    for name in DOCUMENTED_ENGINES:
        if name not in seen:
            seen.append(name)
    for name in (probe.get("enumAfter") or []) if probed else []:
        if name not in seen:
            seen.append(name)
    for name in (probe.get("tried") or {}).keys() if probed else []:
        if name not in seen:
            seen.append(name)
    engines = []
    for identifier in seen:
        if probed:
            status, evidence = _engine_evidence(identifier, probe.get("tried") or {},
                                                probe.get("enumAfter") or [])
        else:
            status = "available" if False else "not_configured"
            evidence = ("not probed (probeEngines=false): re-run with probeEngines=true to test "
                        "scene.render.engine assignment on this Blender")
        engines.append({
            "id": identifier,
            "label": _ENGINE_LABELS.get(identifier, identifier),
            "documented": identifier in DOCUMENTED_ENGINES,
            "status": status,
            "evidence": evidence,
        })
    return engines


# --------------------------------------------------------------------------- #
# camera rig
# --------------------------------------------------------------------------- #


def _frame_view(direction, center, half, resolution, margin, perspective=False,
                lens_mm=DEFAULT_LENS_MM, sensor_mm=DEFAULT_SENSOR_MM):
    """One camera record per view. Ortho math is ops/blockoutn.py's; perspective is new.

    A perspective view keeps one fixed lens (50 mm on a 36 mm sensor) and backs the
    camera off until the bounding sphere fits, so N views of one mesh share one rig.
    """
    base = _bmod._view_frame(direction, center, half, resolution, margin)
    if not perspective:
        return base
    radius = math.sqrt(sum(component * component for component in half))
    half_fov = math.atan((sensor_mm / 2.0) / lens_mm)
    distance = (radius / math.tan(half_fov)) * (1.0 + margin) + max(radius, 1e-6)
    back = [-component for component in base["direction"]]
    location = [round(center[axis] + back[axis] * distance, 6) for axis in range(3)]
    span = 2.0 * distance * math.tan(half_fov)
    width, height = int(resolution[0]), int(resolution[1])
    record = dict(base)
    record.pop("orthoScale", None)
    record.update({
        "type": "PERSP",
        "location": location,
        "lensMm": float(lens_mm),
        "sensorMm": float(sensor_mm),
        "fovDeg": round(math.degrees(2.0 * half_fov), 6),
        "clipStart": round(max(0.01, distance - radius * 3.0), 6),
        "clipEnd": round(distance + radius * 4.0 + span, 6),
        "visibleWidth": round(span if width >= height else span * width / float(height), 6),
        "visibleHeight": round(span * height / float(width) if width >= height else span, 6),
    })
    return record


def _views_arg(args, name, out_dir, op=OP_VIEWS):
    raw = args.get("views")
    if raw is None:
        raw = list(DEFAULT_VIEWS)
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not raw:
        raise _err("BAD_ARGS", "views must be a non-empty list of view names or {name, direction} objects",
                   op=op)
    items = []
    used = set()
    for entry in raw:
        if isinstance(entry, str):
            key = entry.strip().lower()
            if key not in _VIEW_DIRECTIONS:
                raise _err("BAD_ARGS", "unknown view %r" % entry,
                           hint="supported names: %s" % ", ".join(sorted(_VIEW_DIRECTIONS)), op=op)
            label, direction = key, _VIEW_DIRECTIONS[key]
        elif isinstance(entry, dict):
            label = str(entry.get("name") or "view_%d" % (len(items) + 1)).strip()
            direction = entry.get("direction")
            if direction is None:
                if label.lower() in _VIEW_DIRECTIONS:
                    direction = _VIEW_DIRECTIONS[label.lower()]
                else:
                    raise _err("BAD_ARGS", "view %r needs a direction: [x, y, z] pointing from the "
                               "mesh towards the camera" % label, op=op)
            if not isinstance(direction, (list, tuple)) or len(direction) != 3:
                raise _err("BAD_ARGS", "view %r direction must be three numbers, got %r"
                           % (label, direction), op=op)
            try:
                direction = tuple(float(value) for value in direction)
            except (TypeError, ValueError) as exc:
                raise _err("BAD_ARGS", "view %r direction must be three numbers" % label, op=op) from exc
            if all(abs(value) < 1e-12 for value in direction):
                raise _err("BAD_ARGS", "view %r direction must not be the zero vector" % label, op=op)
        else:
            raise _err("BAD_ARGS", "each view must be a name or an object, got %r" % (entry,), op=op)
        label = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in label) or "view"
        unique = label
        suffix = 2
        while unique.lower() in used:
            unique = "%s_%d" % (label, suffix)
            suffix += 1
        used.add(unique.lower())
        items.append({
            "name": unique,
            "direction": direction,
            "path": os.path.join(out_dir, "%s.%s.png" % (name, unique)),
        })
    return items


# --------------------------------------------------------------------------- #
# mesh sources
# --------------------------------------------------------------------------- #


def _bounds_record(verts):
    low, high = _bmod._bounds(verts)
    return {
        "min": [round(value, 6) for value in low],
        "max": [round(value, 6) for value in high],
        "size": [round(high[axis] - low[axis], 6) for axis in range(3)],
        "center": [round((high[axis] + low[axis]) / 2.0, 6) for axis in range(3)],
    }


def _source(args, op=OP_VIEWS):
    """(mesh, source record) from a `parts` blockout spec, an OBJ `path`, or a `.blend` (`blend` or path ending in .blend)."""
    has_parts = args.get("parts") not in (None, [], {})
    has_path = args.get("path") not in (None, "")
    blend = args.get("blend")
    implied_blend = False
    path_text = str(args.get("path") or "")
    if not blend and has_path and path_text.lower().endswith(".blend"):
        blend = path_text
        implied_blend = True
    if blend and not implied_blend and (has_parts or has_path):
        raise _err("BAD_ARGS", "pass 'blend' (a .blend file) or 'parts'/'path', not together", op=op)
    if has_parts and has_path:
        raise _err("BAD_ARGS", "pass either 'parts' (a blockout spec) or 'path' (an .obj), not both",
                   op=op)
    if blend:
        if isinstance(blend, (list, tuple)):
            raise _err("BAD_ARGS", "blend must be a single .blend path", op=op)
        blend_path = os.path.abspath(str(blend))
        if not os.path.isfile(blend_path):
            raise _err("MISSING", "no such .blend: %r" % blend_path,
                       hint="pass an existing .blend saved from Blender", op=op)
        mesh = {"verts": [], "faces": [], "bounds": None}
        source = {
            "kind": "blend",
            "path": blend_path,
            "bytes": os.path.getsize(blend_path),
            "sha256": _sha256_file(blend_path),
            "units": "as authored in the .blend",
            "up": "as authored in the .blend",
        }
        return mesh, source
    if not has_parts and not has_path:
        raise _err("BAD_ARGS", "no geometry: pass 'parts' (a blockout spec), 'path' (an .obj or .blend file), or 'blend' (.blend)",
                   hint='parts: [{"id": "body", "prim": "box", "size": [10, 10, 10]}] or '
                        'path: "C:/tmp/model.obj" or blend: "C:/tmp/asset.blend"', op=op)
    if has_parts:
        try:
            spec = _bmod._normalise_spec({"parts": args.get("parts")})
            mesh = _bmod._build_mesh(spec)
        except OpsError as exc:
            raise _reband(exc, op) from exc
        source = {
            "kind": "parts",
            "specHash": spec["hash"],
            "parts": len(mesh["parts"]),
            "vertices": len(mesh["verts"]),
            "faces": len(mesh["faces"]),
            "units": "mm",
            "up": "Z",
        }
        return mesh, source

    path = os.path.abspath(str(args.get("path")))
    if not os.path.isfile(path):
        raise _err("MISSING", "no such OBJ: %r" % path,
                   hint="pass an existing Wavefront .obj; the parts spec is the other accepted source",
                   op=op)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read()
    except OSError as exc:
        raise _err("MISSING", "cannot read %r: %s" % (path, exc), op=op) from exc
    verts, faces = _bmod._parse_obj(text)
    if not verts:
        raise _err("BAD_ARGS", "the OBJ has no 'v' lines: %r" % path, op=op)
    if not faces:
        raise _err("BAD_ARGS", "the OBJ has no 'f' lines: %r" % path, op=op)
    for face in faces:
        for index in face:
            if index < 1 or index > len(verts):
                raise _err("BAD_ARGS", "the OBJ face %r references vertex %d of %d"
                           % (list(face), index, len(verts)), op=op)
    mesh = {"verts": verts, "faces": faces, "bounds": _bounds_record(verts)}
    source = {
        "kind": "obj",
        "path": path,
        "vertices": len(verts),
        "faces": len(faces),
        "bytes": os.path.getsize(path),
        "sha256": _sha256_file(path),
        "units": "unknown",
        "up": "as authored (this op does not re-orient an OBJ)",
    }
    return mesh, source


_BOUNDS_SCRIPT = r'''# generated by ops/qc_rendern.py -- do not edit
import json
import sys

import bpy

path = sys.argv[sys.argv.index("--") + 1]
bpy.ops.wm.open_mainfile(filepath=path)
scene = bpy.context.scene
depsgraph = bpy.context.evaluated_depsgraph_get()
low = [float("inf")] * 3
high = [float("-inf")] * 3
vertices = 0
objects = []
for obj in scene.objects:
    if obj.type != "MESH" or obj.hide_render:
        continue
    evaluated = obj.evaluated_get(depsgraph)
    try:
        mesh = evaluated.to_mesh()
    except Exception:
        continue
    if mesh is not None and len(mesh.vertices):
        matrix = evaluated.matrix_world
        for vertex in mesh.vertices:
            co = matrix @ vertex.co
            for axis in range(3):
                if co[axis] < low[axis]:
                    low[axis] = float(co[axis])
                if co[axis] > high[axis]:
                    high[axis] = float(co[axis])
        vertices += len(mesh.vertices)
        objects.append(obj.name)
    evaluated.to_mesh_clear()
record = {"ok": vertices > 0 and low[0] != float("inf"), "min": low, "max": high,
          "vertices": vertices, "objects": objects,
          "blender": bpy.app.version_string, "scene": scene.name}
print("AMX-BOUNDS " + json.dumps(record))
print("AMX-DONE")
'''


def _blend_bounds(blender, blend_path, timeout_s, op=OP_VIEWS):
    """(bounds, probe) of a .blend scene, measured in a real headless Blender."""
    workdir = tempfile.mkdtemp(prefix="amx-qc-blend-")
    script_path = os.path.join(workdir, "bounds.py")
    command = [blender, "-b", "--factory-startup", "-noaudio", "-P", script_path, "--", blend_path]
    try:
        _write_text(script_path, _BOUNDS_SCRIPT)
        try:
            completed = subprocess.run(command, cwd=workdir, capture_output=True, text=True, timeout=timeout_s)
        except subprocess.TimeoutExpired as exc:
            raise _err("RENDER_FAILED", "the .blend probe did not finish within %ss" % timeout_s,
                       hint="raise timeoutS or inspect the file; %s" % " ".join(command), op=op) from exc
        except OSError as exc:
            raise _err("RENDER_FAILED", "cannot launch Blender at %r: %s" % (blender, exc), op=op) from exc
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    stdout = completed.stdout or ""
    record = None
    for line in stdout.splitlines():
        if line.startswith("AMX-BOUNDS "):
            try:
                record = _json_load(line[len("AMX-BOUNDS "):])
            except ValueError:
                record = None
    if completed.returncode != 0 or "AMX-DONE" not in stdout or not record or not record.get("ok"):
        tail = "\n".join(((completed.stderr or "") or stdout).strip().splitlines()[-8:])
        raise _err("RENDER_FAILED", "cannot read mesh bounds from %r" % blend_path,
                   hint=(tail or "no output captured") + " | command: %s" % " ".join(command), op=op)
    low = [float(value) for value in record["min"]]
    high = [float(value) for value in record["max"]]
    bounds = {
        "min": [round(value, 6) for value in low],
        "max": [round(value, 6) for value in high],
        "size": [round(high[axis] - low[axis], 6) for axis in range(3)],
        "center": [round((high[axis] + low[axis]) / 2.0, 6) for axis in range(3)],
    }
    probe = {"blender": blender, "blenderVersion": record.get("blender"), "scene": record.get("scene"),
             "vertices": record.get("vertices"), "objects": record.get("objects")}
    return bounds, probe


# --------------------------------------------------------------------------- #
# render launch
# --------------------------------------------------------------------------- #

_BLENDER_SCRIPT = r'''# generated by ops/qc_rendern.py -- do not edit
import json
import math
import os
import sys

import bpy
from mathutils import Euler, Vector

args = sys.argv[sys.argv.index("--") + 1:]
with open(args[0], "r", encoding="utf-8") as handle:
    cfg = json.load(handle)

if cfg.get("blend"):
    # Render the scene as authored: its own materials, world and lights are kept.
    bpy.ops.wm.open_mainfile(filepath=cfg["blend"])
    scene = bpy.context.scene
else:
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene

    mesh = bpy.data.meshes.new("qc-render")
    mesh.from_pydata([tuple(vertex) for vertex in cfg["verts"]], [], [tuple(face) for face in cfg["faces"]])
    mesh.validate(verbose=False)
    mesh.update()
    obj = bpy.data.objects.new("qc-render", mesh)
    scene.collection.objects.link(obj)

    material = bpy.data.materials.new("qc-render-mass")
    material.use_nodes = True
    tree = material.node_tree
    for node in list(tree.nodes):
        tree.nodes.remove(node)
    output = tree.nodes.new("ShaderNodeOutputMaterial")
    bsdf = tree.nodes.new("ShaderNodeBsdfDiffuse")
    bsdf.inputs["Color"].default_value = (0.80, 0.80, 0.80, 1.0)
    tree.links.new(bsdf.outputs["BSDF"], output.inputs["Surface"])
    obj.data.materials.append(material)

    world = bpy.data.worlds.new("qc-render-world")
    world.use_nodes = True
    background = world.node_tree.nodes.get("Background")
    if background is not None:
        background.inputs["Color"].default_value = (0.15, 0.15, 0.15, 1.0)
        background.inputs["Strength"].default_value = 1.0
    scene.world = world

    sun_data = bpy.data.lights.new("qc-render-sun", type="SUN")
    sun_data.energy = 3.0
    sun_data.angle = 0.0
    sun = bpy.data.objects.new("qc-render-sun", sun_data)
    scene.collection.objects.link(sun)
    sun.rotation_euler = Euler([math.radians(angle) for angle in cfg["sunRotationDeg"]], "XYZ")

scene.render.engine = cfg["engine"]
scene.render.resolution_x = int(cfg["resolution"][0])
scene.render.resolution_y = int(cfg["resolution"][1])
scene.render.resolution_percentage = 100
scene.render.image_settings.file_format = "PNG"
scene.render.image_settings.color_mode = "RGB"
scene.render.film_transparent = False
scene.view_settings.view_transform = "Standard"
try:
    scene.view_settings.look = "None"
except Exception:  # noqa: BLE001 - older/newer builds spell the look differently
    pass
if scene.render.engine == "CYCLES":
    scene.cycles.device = "CPU"
    scene.cycles.samples = int(cfg["samples"])
    scene.cycles.use_denoising = False
    scene.cycles.seed = 0
else:
    shading = scene.display.shading
    shading.light = "STUDIO"
    shading.color_type = "SINGLE"
    shading.single_color = (0.8, 0.8, 0.8)
    scene.display.render_aa = "OFF"

camera_data = bpy.data.cameras.new("qc-render-cam")
camera_data.sensor_fit = "AUTO"
camera = bpy.data.objects.new("qc-render-cam", camera_data)
scene.collection.objects.link(camera)
scene.camera = camera

for view in cfg["views"]:
    if view["type"] == "PERSP":
        camera_data.type = "PERSP"
        camera_data.lens = float(view["lensMm"])
        camera_data.sensor_width = float(view["sensorMm"])
    else:
        camera_data.type = "ORTHO"
        camera_data.ortho_scale = float(view["orthoScale"])
    camera_data.clip_start = float(view["clipStart"])
    camera_data.clip_end = float(view["clipEnd"])
    camera.location = Vector(view["location"])
    camera.rotation_euler = Euler([math.radians(angle) for angle in view["rotationEulerDeg"]], "XYZ")
    scene.render.filepath = view["path"]
    bpy.ops.render.render(write_still=True)
    good = os.path.exists(view["path"]) and os.path.getsize(view["path"]) > 0
    print("AMX-VIEW %s %s %s" % (view["name"], view["path"], "ok" if good else "missing"))
    sys.stdout.flush()
    if not good:
        sys.exit(3)

print("AMX-ENGINE %s" % scene.render.engine)
print("AMX-CAMERA %s" % camera_data.type)
print("AMX-BLENDER %s" % bpy.app.version_string)
print("AMX-DONE")
'''


def _run_blender(blender, workdir, verts, faces, plan, resolution, engine, samples,
                 timeout_s, name, op=OP_VIEWS, blend=None):
    """Launch headless Blender for real. Returns the launch record; raises otherwise."""
    config_path = os.path.join(workdir, "qc-render.json")
    script_path = os.path.join(workdir, "qc-render.py")
    config = {
        "name": name,
        "verts": [list(vertex) for vertex in verts],
        "faces": [list(face) for face in faces],
        "views": plan,
        "resolution": list(resolution),
        "engine": engine,
        "samples": samples,
        "sunRotationDeg": list(DEFAULT_SUN_ROTATION_DEG),
    }
    if blend:
        config["blend"] = blend
    try:
        write_json(config_path, config)
        _write_text(script_path, _BLENDER_SCRIPT)
    except OSError as exc:
        raise _err("NO_SCRATCH", "cannot write the Blender work files: %s" % exc,
                   hint="set AMX_STATE to a writable directory", op=op) from exc
    command = [blender, "-b", "--factory-startup", "-noaudio", "-P", script_path, "--", config_path]
    try:
        completed = subprocess.run(command, cwd=workdir, capture_output=True, text=True,
                                   timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        raise _err("RENDER_FAILED", "headless Blender did not finish within %ss" % timeout_s,
                   hint="raise timeoutS or lower the resolution; command: %s" % " ".join(command),
                   op=op) from exc
    except OSError as exc:
        raise _err("RENDER_FAILED", "cannot launch Blender at %r: %s" % (blender, exc),
                   hint="check AMX_BLENDER", op=op) from exc

    stdout = completed.stdout or ""
    stderr = completed.stderr or ""
    tail = "\n".join((stderr.strip() or stdout.strip()).splitlines()[-12:])
    if completed.returncode != 0 or "AMX-DONE" not in stdout:
        raise _err(
            "RENDER_FAILED",
            "headless Blender exited %s without finishing the render" % completed.returncode,
            hint=(tail or "no output captured") + " | command: %s" % " ".join(command),
            op=op,
        )
    used_engine = engine
    version = ""
    camera_type = None
    for line in stdout.splitlines():
        if line.startswith("AMX-ENGINE "):
            used_engine = line[len("AMX-ENGINE "):].strip()
        elif line.startswith("AMX-BLENDER "):
            version = line[len("AMX-BLENDER "):].strip()
        elif line.startswith("AMX-CAMERA "):
            camera_type = line[len("AMX-CAMERA "):].strip()
    return {
        "blender": blender,
        "blenderVersion": version,
        "engine": used_engine,
        "engineRequested": engine,
        "cameraType": camera_type,
        "command": command,
        "stdoutTail": "\n".join(stdout.strip().splitlines()[-4:]),
    }


def _verify_images(plan, resolution, op=OP_VIEWS):
    """Every frame must be a real PNG of the requested size, with a sha256."""
    records = []
    for index, item in enumerate(plan):
        path = item["path"]
        if not os.path.isfile(path):
            raise _err("RENDER_FAILED", "Blender reported success but %r is missing" % path,
                       hint="the render was not written; no placeholder is produced", op=op)
        try:
            width, height = _png_size(path)
        except (OSError, ValueError) as exc:
            raise _err("RENDER_FAILED", "rendered file %r is not a readable PNG: %s" % (path, exc),
                       op=op) from exc
        if [width, height] != list(resolution):
            raise _err("RENDER_FAILED", "rendered file %r is %dx%d, expected %dx%d"
                       % (path, width, height, resolution[0], resolution[1]), op=op)
        camera = {key: value for key, value in item.items() if key not in ("path", "name", "direction")}
        records.append({
            "name": item["name"],
            "index": index,
            "path": path,
            "width": width,
            "height": height,
            "bytes": os.path.getsize(path),
            "sha256": _sha256_file(path),
            "camera": camera,
        })
    return records


# --------------------------------------------------------------------------- #
# ops
# --------------------------------------------------------------------------- #


@register(
    FAMILY,
    "catalog",
    kind="read",
    args=["blender", "probeEngines", "timeoutS"],
    help="Which Blender this machine has, which engines it accepts and which Cycles devices it enumerates, each with evidence.",
)
def catalog(args):
    explicit = args.get("blender")
    raw_probe = args.get("probeEngines")
    probe_engines = True if raw_probe is None else bool(raw_probe)
    timeout_s = _int_arg(args.get("timeoutS"), "timeoutS", 5, 600, 120, op=OP_CATALOG)

    blender, searched = _find_blender(explicit)
    if blender is None:
        absence = ("the requested blender path does not exist: %r" % explicit) if explicit else (
            "no blender executable among the searched paths and none on PATH")
        engines = _catalog_engines({}, False)
        for engine in engines:
            engine["status"] = "not_configured"
            engine["evidence"] = "%s; searched: %s" % (absence, ", ".join(searched))
        return {
            "ok": True,
            "network": "none",
            "blender": {
                "available": False,
                "path": None,
                "version": None,
                "searched": searched,
                "requested": explicit,
                "evidence": absence,
            },
            "engines": engines,
            "devices": [],
            "devicesProbe": {"ok": False, "error": "no Blender to ask"},
            "notes": ["nothing here can render: no engine and no device is claimed",
                      "set AMX_BLENDER to a blender executable and re-run this catalog"],
        }

    version_record = _blender_version(blender, timeout_s)
    record = {
        "ok": True,
        "network": "none",
        "blender": {
            "available": True,
            "path": blender,
            "version": version_record.get("version"),
            "searched": searched,
            "command": version_record.get("command"),
            "evidence": version_record.get("error") or ("`blender --version` reported %r"
                                                       % version_record.get("version")),
        },
        "engines": _catalog_engines({}, False),
        "devices": [],
        "devicesProbe": {"ok": False, "error": "not probed (probeEngines=false)"},
        "notes": [],
    }
    if not probe_engines:
        record["notes"].append(
            "engine availability was not probed: pass probeEngines=true for a real scene.render.engine "
            "assignment test and the Cycles device list")
        return record

    probe = _probe_blender(blender, timeout_s)
    record["probe"] = {
        "ok": bool(probe.get("ok")),
        "command": probe.get("command"),
        "error": probe.get("error"),
        "stdoutTail": probe.get("stdoutTail"),
    }
    if not probe.get("ok"):
        for engine in record["engines"]:
            engine["status"] = "not_configured"
            engine["evidence"] = "the engine probe failed: %s" % (probe.get("error") or "unknown error")
        record["devicesProbe"] = {"ok": False, "error": probe.get("error") or "probe failed"}
        record["notes"].append("the engine/device probe did not complete; no engine and no device is claimed")
        return record

    if probe.get("version"):
        record["blender"]["version"] = probe["version"]
    record["engines"] = _catalog_engines(probe, True)
    devices = []
    for device in probe.get("devices") or []:
        devices.append({
            "id": device.get("id"),
            "name": device.get("name"),
            "type": device.get("type"),
            "status": "available",
            "evidence": "Cycles enumerated this %s device in a real headless Blender" % device.get("type"),
        })
    record["devices"] = devices
    record["devicesProbe"] = {
        "ok": not probe.get("devicesError"),
        "error": probe.get("devicesError"),
        "count": len(devices),
    }
    if probe.get("devicesError"):
        record["notes"].append("Cycles device enumeration failed: %s" % probe["devicesError"])
    if not devices:
        record["notes"].append("Cycles enumerated no device: no render device is claimed")
    available = [engine["id"] for engine in record["engines"] if engine["status"] == "available"]
    if available:
        record["notes"].append("engines this build accepted: %s" % ", ".join(available))
    return record


@register(
    FAMILY,
    "views",
    kind="write",
    args=["name", "parts", "path", "views", "resolution", "margin", "engine", "samples",
          "timeoutS", "outDir", "blender", "perspective", "guardStatePath", "blend"],
    help="Render one mesh (or the mesh objects of a .blend scene via blend/path ending .blend) from N declared views with one camera rig; return PNG paths, per-view camera data and a sha256 per frame.",
)
def views(args):
    name = _safe_name(args.get("name"), "qc_render")
    mesh, source = _source(args)
    resolution_raw = args.get("resolution")
    if resolution_raw is None:
        resolution = list(DEFAULT_RESOLUTION)
    elif isinstance(resolution_raw, int):
        resolution = [int(resolution_raw), int(resolution_raw)]
    elif isinstance(resolution_raw, (list, tuple)) and len(resolution_raw) == 2:
        resolution = [int(resolution_raw[0]), int(resolution_raw[1])]
    else:
        raise _err("BAD_ARGS", "resolution must be [width, height] or a single int, got %r"
                   % (resolution_raw,), op=OP_VIEWS)
    if resolution[0] < 16 or resolution[1] < 16 or resolution[0] > 8192 or resolution[1] > 8192:
        raise _err("BAD_ARGS", "resolution must be within 16..8192 per axis, got %dx%d"
                   % (resolution[0], resolution[1]), op=OP_VIEWS)
    margin = _num_arg(args.get("margin"), "margin", 0.0, 1.0, DEFAULT_MARGIN, op=OP_VIEWS)
    samples = _int_arg(args.get("samples"), "samples", 1, 512, DEFAULT_SAMPLES, op=OP_VIEWS)
    timeout_s = _int_arg(args.get("timeoutS"), "timeoutS", 5, 3600, DEFAULT_TIMEOUT_S, op=OP_VIEWS)
    perspective = bool(args.get("perspective"))

    engine_key = str(args.get("engine") or "cycles").strip().lower()
    if engine_key in _ENGINE_REFUSED:
        raise _err("NOT_IMPLEMENTED", _ENGINE_REFUSED[engine_key],
                   hint="use engine=cycles (headless-safe) or engine=workbench; "
                        "qc_render_catalog lists what this build accepts", op=OP_VIEWS)
    if engine_key not in _ENGINE_ARG_MAP:
        raise _err("BAD_ARGS", "engine must be 'cycles' or 'workbench', got %r" % engine_key,
                   hint="cycles is the honest default: it renders headless without a GL context",
                   op=OP_VIEWS)
    engine = _ENGINE_ARG_MAP[engine_key]

    out_dir = args.get("outDir")
    if out_dir:
        out_dir = _ensure_dir(os.path.abspath(str(out_dir)))
    else:
        out_dir = _ensure_dir(os.path.join(state_dir(), "qc_render"))

    blender, searched = _find_blender(args.get("blender"))
    if blender is None:
        raise _err(
            "RENDER_FAILED",
            "headless Blender is not installed here, so no view can be rendered",
            hint="set AMX_BLENDER to a blender executable; searched: %s" % ", ".join(searched),
            op=OP_VIEWS,
        )

    blend_info = None
    if source["kind"] == "blend":
        bounds, blend_info = _blend_bounds(blender, source["path"], timeout_s)
        mesh = {"verts": [], "faces": [], "bounds": bounds}
        source["vertices"] = blend_info.get("vertices")
        source["objects"] = blend_info.get("objects")
        source["scene"] = blend_info.get("scene")
        source["blenderVersion"] = blend_info.get("blenderVersion")

    plan_spec = _views_arg(args, name, out_dir)
    views_plan = []
    for item in plan_spec:
        frame = _frame_view(item["direction"], tuple(mesh["bounds"]["center"]),
                            tuple(mesh["bounds"]["size"][axis] / 2.0 for axis in range(3)),
                            resolution, margin, perspective=perspective)
        frame["name"] = item["name"]
        frame["path"] = item["path"]
        views_plan.append(frame)

    # ---- guard: one render at a time, and the state file says which one
    from . import render_guardn as guardmod

    guard_target = args.get("guardStatePath")
    guard_args = {"statePath": guard_target} if guard_target else {}
    before = guardmod.render_state(guard_args)
    if before["inFlight"] and not before["stale"]:
        raise _err(
            "RENDER_IN_FLIGHT",
            "another render already owns the guard lease (%r since %s, pid %r)"
            % (before["render"].get("op"), before["render"].get("since"), before["render"].get("pid")),
            hint="wait with render_guard_render_wait, or clear a dead lease with "
                 "render_guard_render_reset (confirm=true)",
            op=OP_VIEWS,
        )
    stale_taken = bool(before["inFlight"] and before["stale"])
    begun = guardmod.begin_render(OP_VIEWS, owner=OP_VIEWS, state_path=guard_target)

    workdir = tempfile.mkdtemp(prefix="amx-qc-render-")
    records = []
    failure = None
    render = None
    try:
        render = _run_blender(blender, workdir, mesh["verts"], mesh["faces"], views_plan,
                              resolution, engine, samples, timeout_s, name,
                              blend=source["path"] if source["kind"] == "blend" else None)
        records = _verify_images(views_plan, resolution)
    except OpsError as exc:
        failure = "%s: %s" % (exc.code, exc.message)
        for item in views_plan:
            if os.path.isfile(item["path"]):
                try:
                    os.unlink(item["path"])
                except OSError:
                    pass
        raise
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
        finished = guardmod.end_render(frames=len(records), error=failure, state_path=guard_target)

    approximations = [
        "framing is derived from the mesh bounding box (ortho: bbox-fit with a %g margin; perspective: "
        "bounding-sphere fit at a %.0f mm lens on a %.0f mm sensor), so it does not reproduce any external "
        "reference camera rig: approximate is true" % (margin, DEFAULT_LENS_MM, DEFAULT_SENSOR_MM),
        "pixels come from a headless Blender with one sun and one flat 0.8 diffuse material; reproducible at a "
        "fixed seed/sample count but not bit-identical across Blender builds or CPUs",
        "the guard lease records that this op ran; it cannot prove the process is still alive from another host",
    ]
    if blend_info is not None:
        approximations[1] = ("pixels come from a headless Blender rendering the .blend as authored (its own materials, "
                             "world and lights); reproducible at a fixed seed/sample count but not bit-identical across "
                             "Blender builds or CPUs")
    render_block = {
        "blender": render["blender"],
        "blenderVersion": render["blenderVersion"],
        "engine": render["engine"],
        "samples": samples,
        "denoise": False,
        "seed": 0,
        "viewTransform": "Standard",
        "command": render["command"],
    }
    if blend_info is not None:
        render_block.update({
            "authoredInBlend": True,
            "world": "as authored in the .blend",
            "lights": "as authored in the .blend",
            "material": "as authored in the .blend",
        })
    else:
        render_block.update({
            "world": {"color": [0.15, 0.15, 0.15], "strength": 1.0},
            "lights": [{"type": "SUN", "energy": 3.0, "angle": 0.0,
                        "rotationEulerDeg": list(DEFAULT_SUN_ROTATION_DEG)}],
            "material": {"type": "diffuse", "color": [0.8, 0.8, 0.8]},
        })
    payload = {
        "kind": "qc-render-views",
        "version": 1,
        "name": name,
        "createdAt": stamp(),
        "source": source,
        "outDir": out_dir,
        "resolution": resolution,
        "margin": margin,
        "engine": {"requested": engine_key, "used": render["engine"]},
        "cameraType": "PERSP" if perspective else "ORTHO",
        "rig": {
            "views": [item["name"] for item in views_plan],
            "oneRig": True,
            "cameraCount": 1,
            "note": "one camera object is re-posed per view; N views of one mesh share one rig",
        },
        "views": records,
        "render": render_block,
        "approximate": True,
        "approximationNote": ("no reference camera rig was supplied; the rig above is this op's own "
                              "bbox-fit rig, so these frames are approximate by construction"),
        "approximations": approximations,
        "guard": {
            "statePath": finished.get("statePath"),
            "begun": bool(begun.get("updated")),
            "finished": bool(finished.get("updated")),
            "staleLeaseTaken": stale_taken,
            "framesWritten": len(records),
        },
    }
    sidecar_path = os.path.join(out_dir, name + ".qc-render.json")
    try:
        write_json(sidecar_path, payload)
    except OSError:
        sidecar_path = None
    return {
        "ok": True,
        "name": name,
        "source": source,
        "outDir": out_dir,
        "resolution": resolution,
        "engine": payload["engine"],
        "cameraType": payload["cameraType"],
        "views": records,
        "rig": payload["rig"],
        "render": payload["render"],
        "approximate": True,
        "approximationNote": payload["approximationNote"],
        "approximations": approximations,
        "guard": payload["guard"],
        "sidecar": sidecar_path,
    }


@register(FAMILY, "help", kind="read", args=[], help="How qc_render_* is meant to be used, and what it refuses to do.")
def help_(_args):
    lines = [
        "qc_render_* - what this machine renders, and real multi-view frames from one rig (no numpy, no Pillow)",
        "",
        "  qc_render_catalog  {\"probeEngines\": true, \"blender\": \"C:/.../blender.exe\", \"timeoutS\": 120}",
        "                     -> blender{available,path,version,searched}, engines[{id,status,evidence}],",
        "                        devices[{id,name,type}] from a real headless Blender",
        "  qc_render_views    {\"parts\": [{\"id\": \"body\", \"prim\": \"box\", \"size\": [10, 10, 10]}],",
        "                      \"views\": [\"front\", \"right\", \"top\"], \"resolution\": [512, 512]}",
        "                     or {\"path\": \"C:/tmp/model.obj\", ...}",
        "                     -> one PNG per view + <name>.qc-render.json with the exact camera and a sha256 per frame",
        "  qc_render_help     this text",
        "",
        "Accepted by qc_render_views: name, parts, path, views (names or {name, direction}),",
        "resolution, margin, engine (cycles|workbench), samples, timeoutS, outDir, blender,",
        "perspective, guardStatePath.",
        "",
        "A frame exists only when a real headless Blender returned a PNG of the requested size.",
        "A failed, refused or timed-out launch raises RENDER_FAILED and leaves no placeholder.",
        "Framing is bbox-fit, so every result carries approximate=true.",
        "engine=eevee raises NOT_IMPLEMENTED: a background Blender here has no GL context.",
        "",
        "Non-goals:",
    ]
    lines.extend("  - " + item for item in NON_GOALS)
    lines.append("")
    lines.append("Nothing in this family schedules a GPU, captures an interactive viewport, encodes video,")
    lines.append("or matches an external reference camera. Those are stated gaps, not silent fallbacks.")
    return {
        "text": "\n".join(lines),
        "operations": ["catalog", "views", "help"],
        "nonGoals": list(NON_GOALS),
        "approximations": [
            "framing is bounding-box fit, never a match for an external reference camera",
            "Cycles/Workbench pixel output is reproducible only at a fixed seed and sample count",
        ],
    }
