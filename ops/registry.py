"""Our own contract catalog: 33 families / 217 ops (names from manifest.py)."""

import difflib

from .errors import OpsError
from .manifest import CONTRACT_COUNTS, CONTRACT_FAMILIES

# suffix -> full op name
_EXPECTED = {}
for _family, _suffixes in CONTRACT_FAMILIES.items():
    for _suffix in _suffixes:
        _full = _suffix if _suffix.startswith(_family + "_") else "%s_%s" % (_family, _suffix)
        _EXPECTED[_full] = _family

_SPECS = {}

# Which phase implements which family (honest coverage reporting).
PHASES = {
    "plan": "P5.0",
    "scene": "P5.1",
    "object": "P5.1",
    "mesh": "P5.1",
    "material": "P5.1",
    "render": "P5.1",
    "camera": "P5.1",
    "collection": "P5.1",
    "shape": "P5.1",
    "sculpt": "P5.1",
    "fix": "P5.1",
    "uv": "P5.1",
    "gate": "P5.2",
    "deliver": "P5.2",
    "audit": "P5.2",
    "img": "P6.1",
    "qc": "P6.2",
    "qc_render": "P6.2",
    "visualreport": "P6.2",
    "face": "P6.2",
    "montage": "P6.2",
    "sweep": "P6.3",
    "shapesolve": "P6.3",
    "vehicle": "P6.3",
    "assembly": "P6.4",
    "clearance": "P6.4",
    "contract": "P6.4",
    "blockout": "P6.5",
    "eval": "P6.6",
    "calib": "P6.6",
    "print": "P6.7",
    "ext": "P6.7",
    "render_guard": "P6.7",
    "human": "P6.8",
    "motion": "P6.8",
    "pipe": "P6.8",
    "gui": "P6.8",
}

# Why a directory op is deliberately NOT implemented. These are shipped with the
# catalog (op=help / rt_plan) instead of living only in a design document, so a
# caller hitting the gap gets the reason rather than a bare NOT_IMPLEMENTED.
NOT_IMPLEMENTED_REASONS = {
    "motion": (
        "motion_* needs a real Blender armature (bone hierarchy plus vertex-bound "
        "weights) and a live viewport session. Inventing joints from a static mesh "
        "would report confident, wrong rig data, so the family stays unimplemented "
        "until the addon exposes a rig reader."
    ),
    "pipe": (
        "pipe_* is the raw IPC pipe to the Blender addon: put/get/run need the "
        "addon socket to be attached and are already covered end-to-end by the "
        "rt_cmd/rt_do tools with their lease. A second, unleased path into the same "
        "socket was refused on purpose."
    ),
    "gui": (
        "gui_* (frame/shading/open) manipulates a live Blender GUI session. This "
        "contract layer never drives an interactive viewport and never fabricates "
        "a frame, so the family is documented as out of scope for headless runs."
    ),
}

# Optional per-op override when only part of a family is missing.
UNIMPLEMENTED_BY_OP = {}


def reason_for(op):
    """Why `op` is not implemented; empty string when it is implemented or unknown."""
    if op in _SPECS:
        return ""
    if op in UNIMPLEMENTED_BY_OP:
        return UNIMPLEMENTED_BY_OP[op]
    return NOT_IMPLEMENTED_REASONS.get(_EXPECTED.get(op, ""), "")


def unimplemented():
    """Directory ops with no handler, each with its reason (may be empty)."""
    return [
        {"op": name, "family": _EXPECTED[name], "reason": reason_for(name)}
        for name in all_names()
        if name not in _SPECS
    ]


def _full_name(family, suffix):
    return suffix if suffix.startswith(family + "_") else "%s_%s" % (family, suffix)


def register(family, suffix, kind="read", args=None, help="", phase=None):
    """Decorator: bind a handler to one contract op name."""

    def wrap(fn):
        name = _full_name(family, suffix)
        if name not in _EXPECTED:
            raise OpsError(
                "CATALOG_MISMATCH",
                "op %s is not part of the 33/217 directory" % name,
                hint="check docs/contract-manifest.json",
            )
        _SPECS[name] = {
            "op": name,
            "family": family,
            "suffix": suffix,
            "kind": kind,
            "args": args,
            "help": help,
            "phase": phase or PHASES.get(family, "P5.3"),
            "handler": fn,
        }
        return fn

    return wrap


def all_names():
    return sorted(_EXPECTED)


def implemented_names():
    return sorted(_SPECS)


def resolve(op):
    if not isinstance(op, str) or not op.strip():
        raise OpsError("BAD_OP", "op must be a non-empty string")
    name = op.strip()
    if name in _SPECS:
        return _SPECS[name]
    if name in _EXPECTED:
        family = _EXPECTED[name]
        return {
            "op": name,
            "family": family,
            "suffix": name[len(family) + 1:],
            "kind": "read",
            "args": None,
            "help": "",
            "phase": PHASES.get(family, "P5.3"),
            "handler": None,
        }
    suggestion = did_you_mean(name)
    hint = "did you mean %r?" % suggestion if suggestion else "op=%r is not in the catalog" % name
    raise OpsError("UNKNOWN_OP", "unknown op: %s" % name, hint=hint, suggestion=suggestion)


def did_you_mean(name, limit=3):
    matches = difflib.get_close_matches(name, all_names(), n=limit, cutoff=0.5)
    return matches[0] if matches else None


def coverage():
    per_family = {}
    for name, family in _EXPECTED.items():
        bucket = per_family.setdefault(family, {"family": family, "total": 0, "implemented": 0, "phase": PHASES.get(family, "P5.3")})
        bucket["total"] += 1
        if name in _SPECS:
            bucket["implemented"] += 1
    families = [per_family[key] for key in sorted(per_family)]
    return {
        "contract": dict(CONTRACT_COUNTS),
        "total": sum(item["total"] for item in families),
        "implemented": sum(item["implemented"] for item in families),
        "families": families,
        "unimplemented": unimplemented(),
    }


def catalog_text(family=None):
    snap = coverage()
    lines = [
        "dsh-blender-amx contract catalog: %d families / %d ops (implemented %d)."
        % (snap["contract"]["families"], snap["total"], snap["implemented"]),
        "Read-only ops skip the lease; write ops need it. Use op=help for one family/op.",
        "",
    ]
    for item in snap["families"]:
        if family and item["family"] != family:
            continue
        names = [name for name in all_names() if _EXPECTED[name] == item["family"]]
        marks = []
        for name in names:
            done = name in _SPECS
            marks.append(("✓" if done else "·") + name)
        lines.append("· %s（%s）：%d/%d 已实现 · 批次 %s" % (item["family"], item["family"] + "_*", item["implemented"], item["total"], item["phase"]))
        lines.append("    " + " ".join(marks))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def help_text(target):
    if not target:
        return catalog_text()
    target = str(target).strip()
    if target in CONTRACT_FAMILIES:
        names = [name for name in all_names() if _EXPECTED[name] == target]
        lines = ["family %s — %d ops (batch %s)" % (target, len(names), PHASES.get(target, "P5.3"))]
        for name in names:
            spec = _SPECS.get(name)
            lines.append("  %s %s" % ("✓" if spec else "·", name))
            if spec and spec["help"]:
                lines.append("      " + spec["help"])
        missing = [name for name in names if name not in _SPECS]
        if missing:
            reason = NOT_IMPLEMENTED_REASONS.get(target) or (
                "no handler registered yet; see docs/ROADMAP.md"
            )
            lines.append("  NOT IMPLEMENTED (%d): %s" % (len(missing), reason))
        return "\n".join(lines) + "\n"
    spec = resolve(target)
    lines = [
        "op %s" % spec["op"],
        "family: %s" % spec["family"],
        "kind: %s" % spec["kind"],
        "batch: %s" % spec["phase"],
        "implemented: %s" % ("yes" if spec["handler"] else "no"),
    ]
    if spec["help"]:
        lines.append("help: " + spec["help"])
    if spec["args"] is not None:
        lines.append("args: " + ", ".join(spec["args"]) if isinstance(spec["args"], (list, tuple)) else "args: any")
    if not spec["handler"]:
        reason = reason_for(spec["op"])
        if reason:
            lines.append("reason: " + reason)
    return "\n".join(lines) + "\n"
