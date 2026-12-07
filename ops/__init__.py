"""dsh-blender-amx contract layer (33 families / 217 ops).

Public surface used by the addon:

    from ops import plan
    plan(op="catalog")
    plan(op="qc_render_views", args={...}, holder="agent")
"""

from . import dispatch, registry
from .errors import OpsError
from .lease import LEASE, Lease
from .dispatch import call, catalog, help_
from .registry import PHASES, coverage, register


def _load_families():
    """Import every non-underscore module so its @register decorators run."""
    import importlib
    import pkgutil

    package = __name__
    for info in pkgutil.iter_modules(__path__):
        if info.name.startswith("_"):
            continue
        importlib.import_module(package + "." + info.name)


_load_families()

VERSION = "0.1.0"


def plan(op=None, args=None, holder="agent"):
    """Dispatch one contract op or a catalog/help/status request."""
    args = dict(args or {})
    name = (op or "catalog").strip()
    if name in ("catalog", "plan_catalog"):
        return catalog(args.get("family"))
    if name in ("help", "plan_help"):
        return help_(args.get("op") or args.get("family"))
    if name in ("status", "plan_status"):
        return {
            "ok": True,
            "op": "status",
            "coverage": coverage(),
            "lease": LEASE.status(),
            "version": VERSION,
        }
    return call(name, args, holder=holder, force_lease=bool(args.pop("force", False)))


__all__ = [
    "VERSION",
    "OpsError",
    "LEASE",
    "Lease",
    "PHASES",
    "call",
    "catalog",
    "coverage",
    "help_",
    "plan",
    "register",
]
