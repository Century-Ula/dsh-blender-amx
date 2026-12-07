"""render_* — render lock + honest render status (no hidden drivers)."""

import time

from ._util import bpy_module, scene, stamp
from .errors import OpsError
from .registry import register

_LOCK = {"owner": None, "since": None, "ttl": 3600}


@register("render", "lock", kind="write", args=["action", "owner", "force"], help="Take/release the render lock so two agents cannot render the same scene at once.")
def lock(args):
    action = str(args.get("action") or "acquire")
    owner = str(args.get("owner") or "agent")
    if action in ("status", "state"):
        return _status()
    if action in ("release", "unlock"):
        if _LOCK["owner"] is None:
            return {"released": False, "reason": "not locked"}
        if _LOCK["owner"] != owner and not args.get("force"):
            raise OpsError("LEASE_NOT_YOURS", "render lock is held by %r" % _LOCK["owner"])
        held = _LOCK["owner"]
        _LOCK.update({"owner": None, "since": None})
        return {"released": True, "owner": held}
    if _LOCK["owner"] and _LOCK["owner"] != owner and not args.get("force"):
        raise OpsError("LEASE_BUSY", "render lock is held by %r since %s" % (_LOCK["owner"], _LOCK["since"]))
    _LOCK.update({"owner": owner, "since": stamp(), "ttl": int(args.get("ttl") or _LOCK["ttl"])})
    return {"acquired": True, "owner": owner, "since": _LOCK["since"]}


def _status():
    running = False
    try:
        running = bool(bpy_module().app.is_job_running("RENDER"))
    except Exception:
        running = False
    current = scene()
    return {
        "locked": _LOCK["owner"] is not None,
        "owner": _LOCK["owner"],
        "since": _LOCK["since"],
        "running": running,
        "engine": getattr(current.render, "engine", None),
        "resolution": [current.render.resolution_x, current.render.resolution_y, current.render.resolution_percentage],
        "frame": current.frame_current,
    }


@register("render", "status", kind="read", help="Report render lock state, engine, resolution and whether a render job runs.")
def status(args):
    return _status()


@register("render", "help", kind="read", help="Cheat sheet for the render family.")
def help_(args):
    return {
        "family": "render",
        "ops": ["lock", "status", "help"],
        "note": "lock supports action=acquire|release|status; pass owner to identify the holder.",
    }
