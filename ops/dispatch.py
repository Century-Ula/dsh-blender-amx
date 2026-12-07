"""Execute one contract op with validation, lease and a uniform envelope."""

import time
import traceback

from .errors import OpsError
from .lease import LEASE
from . import registry


def _check_args(spec, args):
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise OpsError("BAD_ARGS", "args must be an object", op=spec["op"], family=spec["family"])
    allowed = spec.get("args")
    if isinstance(allowed, (list, tuple, set)):
        unknown = [key for key in args if key not in allowed]
        if unknown:
            raise OpsError(
                "BAD_ARGS",
                "unrecognised argument(s): %s" % ", ".join(sorted(unknown)),
                hint="allowed: %s" % ", ".join(sorted(allowed)),
                op=spec["op"],
                family=spec["family"],
            )
    return args


def call(op, args=None, holder="agent", force_lease=False):
    started = time.time()
    spec = registry.resolve(op)
    if spec["handler"] is None:
        raise OpsError(
            "NOT_IMPLEMENTED",
            "op %s is in the catalog but not implemented in this build" % spec["op"],
            hint="batch %s; see op=\"catalog\" for coverage" % spec["phase"],
            op=spec["op"],
            family=spec["family"],
            batch=spec["phase"],
        )
    payload = _check_args(spec, args)
    if spec["kind"] == "write":
        LEASE.acquire(holder, scope=spec["family"], force=force_lease)
    try:
        result = spec["handler"](payload)
    except OpsError:
        raise
    except Exception as exc:  # noqa: BLE001 - converted to the wire envelope
        raise OpsError(
            "OP_FAILED",
            "%s: %s" % (type(exc).__name__, exc),
            hint="traceback is in the addon log",
            op=spec["op"],
            family=spec["family"],
            traceback=traceback.format_exc()[-1500:],
        )
    duration = int((time.time() - started) * 1000)
    return {
        "ok": True,
        "op": spec["op"],
        "family": spec["family"],
        "result": result,
        "meta": {"durationMs": duration, "kind": spec["kind"], "batch": spec["phase"], "lease": LEASE.status()},
    }


def catalog(family=None):
    return {"ok": True, "op": "catalog", "text": registry.catalog_text(family), "coverage": registry.coverage()}


def help_(target=None):
    return {"ok": True, "op": "help", "text": registry.help_text(target)}
