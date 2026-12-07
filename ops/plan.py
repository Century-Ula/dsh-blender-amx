"""plan_* — a small dependency-graph planner for modelling steps (pure data)."""

import itertools

from ._util import read_json, stamp, store_path, write_json
from .errors import OpsError
from .registry import register

_INDEX = "plan_index.json"


def _index_path():
    return store_path("plan", "index")


def _load_index():
    return read_json(_index_path(), {"plans": {}}) or {"plans": {}}


def _save_index(index):
    write_json(_index_path(), index)


def _steps(args):
    steps = args.get("steps")
    if not isinstance(steps, list) or not steps:
        raise OpsError("BAD_ARGS", "plan needs a non-empty 'steps' array")
    for step in steps:
        if not isinstance(step, dict) or not step.get("id"):
            raise OpsError("BAD_ARGS", "every step needs an 'id'")
    return steps


def _edges(steps):
    ids = {step["id"] for step in steps}
    edges = []
    for step in steps:
        for dep in step.get("after") or []:
            if dep not in ids:
                raise OpsError("PLAN_BAD_REF", "step %s depends on unknown %s" % (step["id"], dep))
            edges.append((dep, step["id"]))
    return edges


def _validate(steps):
    ids = {step["id"] for step in steps}
    edges = _edges(steps)
    problems = []
    seen = {step["id"] for step in steps if step.get("id")}
    order = _topo(ids, edges)
    if order is None:
        problems.append({"code": "CYCLE", "message": "dependency cycle detected"})
    for step in steps:
        if step.get("needs") == "object":
            target = step.get("object")
            if not target:
                problems.append({"code": "MISSING_TARGET", "step": step["id"], "message": "step needs an object but has none"})
    return {"ok": not problems, "steps": len(steps), "edges": len(edges), "problems": problems, "unknown": sorted(ids - seen)}


def _topo(ids, edges):
    indegree = {node: 0 for node in ids}
    graph = {node: [] for node in ids}
    for source, target in edges:
        graph[source].append(target)
        indegree[target] += 1
    ready = sorted(node for node, deg in indegree.items() if deg == 0)
    order = []
    while ready:
        node = ready.pop(0)
        order.append(node)
        for nxt in graph[node]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                ready.append(nxt)
                ready.sort()
    return order if len(order) == len(ids) else None


@register("plan", "load", kind="read", args=["steps", "name", "file"], help="Store a step graph under a name (or read it from a JSON file).")
def load(args):
    steps = args.get("steps")
    if not steps and args.get("file"):
        payload = read_json(args["file"])
        steps = (payload or {}).get("steps") if isinstance(payload, dict) else payload
    steps = _steps({"steps": steps})
    name = str(args.get("name") or "plan-%d" % int(__import__("time").time()))
    index = _load_index()
    index["plans"][name] = {"name": name, "steps": steps, "savedAt": stamp()}
    _save_index(index)
    return {"saved": name, "steps": len(steps), "file": _index_path()}


@register("plan", "validate", kind="read", args=["steps", "name"], help="Check a stored (or supplied) step graph for cycles and missing references.")
def validate(args):
    if args.get("steps"):
        steps = _steps(args)
    elif args.get("name"):
        entry = _load_index()["plans"].get(args["name"])
        if not entry:
            raise OpsError("PLAN_NOT_FOUND", "no stored plan named %r" % args["name"])
        steps = entry["steps"]
    else:
        raise OpsError("BAD_ARGS", "pass 'steps' or 'name'")
    return _validate(steps)


@register("plan", "order", kind="read", args=["steps", "name"], help="Topological order for a step graph.")
def order(args):
    if args.get("steps"):
        steps = _steps(args)
    else:
        entry = _load_index()["plans"].get(args.get("name"))
        if not entry:
            raise OpsError("PLAN_NOT_FOUND", "no stored plan named %r" % args.get("name"))
        steps = entry["steps"]
    ids = {step["id"] for step in steps}
    ordered = _topo(ids, _edges(steps))
    if ordered is None:
        raise OpsError("CYCLE", "dependency cycle detected; run plan_validate for details")
    return {"order": ordered}


@register("plan", "build", kind="read", args=["name", "steps", "name2"], help="Compile steps into an ordered batch plan (dry run, no bpy changes).")
def build(args):
    if args.get("steps"):
        steps = _steps(args)
    else:
        entry = _load_index()["plans"].get(args.get("name"))
        if not entry:
            raise OpsError("PLAN_NOT_FOUND", "no stored plan named %r" % args.get("name"))
        steps = entry["steps"]
    report = _validate(steps)
    if not report["ok"]:
        raise OpsError("PLAN_INVALID", "plan has problems", detail=report["problems"])
    by_id = {step["id"]: step for step in steps}
    ordered = _topo({step["id"] for step in steps}, _edges(steps))
    return {"batch": [by_id[step_id] for step_id in ordered], "steps": len(steps)}


@register("plan", "graph", kind="read", args=["name", "steps"], help="Emit a simple node/edge graph (no Graphviz dependency).")
def graph(args):
    if args.get("steps"):
        steps = _steps(args)
    else:
        entry = _load_index()["plans"].get(args.get("name"))
        if not entry:
            raise OpsError("PLAN_NOT_FOUND", "no stored plan named %r" % args.get("name"))
        steps = entry["steps"]
    nodes = [{"id": step["id"], "label": step.get("label") or step["id"]} for step in steps]
    edges = [{"from": source, "to": target} for source, target in _edges(steps)]
    return {"nodes": nodes, "edges": edges}


@register("plan", "status", kind="read", args=[], help="List stored plans and their sizes.")
def status(args):
    index = _load_index()
    plans = [
        {"name": name, "steps": len(entry.get("steps") or []), "savedAt": entry.get("savedAt")}
        for name, entry in sorted(index["plans"].items())
    ]
    return {"plans": plans, "count": len(plans), "file": _index_path()}


@register("plan", "diag", kind="read", args=["name", "steps"], help="Detailed diagnostics for one stored plan.")
def diag(args):
    entry = _load_index()["plans"].get(args.get("name"))
    if args.get("steps"):
        steps = _steps(args)
        name = "<inline>"
    elif entry:
        steps = entry["steps"]
        name = args["name"]
    else:
        raise OpsError("PLAN_NOT_FOUND", "no stored plan named %r" % args.get("name"))
    report = _validate(steps)
    report["name"] = name
    report["ids"] = [step["id"] for step in steps]
    return report


@register("plan", "help", kind="read", args=[], help="Cheat sheet for the plan family.")
def help_(args):
    return {
        "family": "plan",
        "ops": ["load", "validate", "order", "build", "graph", "status", "diag", "help"],
        "note": "Steps are plain dicts: {id, label?, after?: [id], needs?: object, object?: name}. Nothing here touches bpy.",
    }
