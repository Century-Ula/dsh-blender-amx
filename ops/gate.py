"""Delivery gate family: the last thing that runs before an asset is handed over.

Everything here is deliberately file-based and bpy-free: a gate that needs a live
Blender session cannot run in CI, cannot run the same way twice, and cannot be
trusted when the session itself is what is under suspicion. Files, sizes, hashes
and stored reports are the evidence a gate can actually stand on.

Ops in the contract directory: gate_plan, gate_run, gate_preflight,
gate_checkpoint, gate_deliver, gate_selftest, gate_help.
"""

import hashlib
import os
import shutil
import tempfile

from . import registry
from ._util import read_json, stamp, state_dir, store_path, write_json
from .errors import OpsError

# Formats a DCC hand-off may legitimately use. An unknown extension is a warning,
# not a failure: projects ship .txt sidecars next to the model all the time.
DEFAULT_EXT = [
    ".blend",
    ".fbx",
    ".glb",
    ".gltf",
    ".obj",
    ".stl",
    ".ply",
    ".usd",
    ".usda",
    ".usdc",
    ".abc",
    ".dae",
    ".mtl",
    ".png",
    ".jpg",
    ".jpeg",
    ".exr",
    ".hdr",
    ".mp4",
    ".json",
    ".md",
]

MIN_BYTES = 1024
MAX_FILES = 500

CHECKS = [
    {"id": "exists", "why": "every listed deliverable is a real file"},
    {"id": "nonempty", "why": "zero-byte exports are the most common broken hand-off"},
    {"id": "size", "why": "a sub-kilobyte .fbx is a stub, not a model"},
    {"id": "extension", "why": "formats are reviewed against the allowlist"},
    {"id": "duplicate-name", "why": "two files with one name cannot be placed side by side"},
]


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if str(item).strip()]
    text = str(value).strip()
    return [text] if text else []


def _expand(paths):
    """Expand directories one level deep; keep explicit files as given."""
    out = []
    for entry in paths:
        if os.path.isdir(entry):
            try:
                names = sorted(os.listdir(entry))
            except OSError as exc:
                raise OpsError("BAD_PATH", "cannot list %s: %s" % (entry, exc)) from exc
            out.extend(os.path.join(entry, name) for name in names if os.path.isfile(os.path.join(entry, name)))
        else:
            out.append(entry)
        if len(out) > MAX_FILES:
            raise OpsError(
                "TOO_MANY",
                "gate would inspect more than %d files" % MAX_FILES,
                hint="narrow 'files' to the deliverable itself",
            )
    return out


def _scratch_dir():
    """First writable scratch directory among the state dir, the OS temp dir and the package.

    A hard-coded tempfile.gettempdir() is wrong often enough to matter: sandboxes and
    locked-down Windows accounts deny writes there, and a selftest that cannot create
    its fixtures looks like a gate bug instead of an environment fact.

    The probe writes a plain file into the candidate instead of creating a subdirectory
    first: some sandboxes allow new files next to known ones and deny everything inside
    a directory the process just created.
    """
    candidates = [os.path.join(state_dir(), "tmp"), tempfile.gettempdir(), os.path.dirname(os.path.dirname(os.path.abspath(__file__)))]
    problems = []
    for candidate in candidates:
        try:
            os.makedirs(candidate, exist_ok=True)
        except OSError as exc:
            problems.append("%s: cannot create directory: %s" % (candidate, exc))
            continue
        probe = os.path.join(candidate, "bc-gate-probe-%d.tmp" % os.getpid())
        try:
            with open(probe, "wb") as handle:
                handle.write(b"ok")
        except OSError as exc:
            problems.append("%s: cannot write a file: %s" % (candidate, exc))
            continue
        finally:
            try:
                os.unlink(probe)
            except OSError:
                pass
        return candidate, problems
    raise OpsError(
        "NO_SCRATCH",
        "no writable directory for selftest fixtures",
        hint="set AMX_STATE to a writable directory",
        tried=problems,
    )


def _digest(path):
    sha = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 256), b""):
            sha.update(block)
    return sha.hexdigest()


def _inspect(paths, allow_ext=None, min_bytes=MIN_BYTES):
    allow = [item.lower() for item in (allow_ext or DEFAULT_EXT)]
    failures = []
    warnings = []
    files = []
    seen = {}

    for path in _expand(paths):
        if not os.path.exists(path):
            failures.append({"code": "MISSING", "path": path, "detail": "file does not exist"})
            continue
        if os.path.isdir(path):
            failures.append({"code": "IS_DIR", "path": path, "detail": "directories are not deliverables"})
            continue

        base = os.path.basename(path)
        ext = os.path.splitext(path)[1].lower()
        size = os.path.getsize(path)
        absolute = os.path.abspath(path)
        files.append({"path": absolute, "name": base, "extension": ext, "bytes": size})

        if size == 0:
            failures.append({"code": "EMPTY", "path": path, "detail": "zero-byte file"})
        elif min_bytes and size < min_bytes:
            failures.append({"code": "TOO_SMALL", "path": path, "detail": "%d bytes < %d" % (size, min_bytes)})
        if allow and ext not in allow:
            warnings.append({"code": "ODD_EXTENSION", "path": path, "detail": "extension %s not in allowlist" % (ext or "(none)")})
        if base in seen:
            failures.append({"code": "DUPLICATE_NAME", "path": path, "detail": "same basename as %s" % seen[base]})
        else:
            seen[base] = path
        if " " in base:
            warnings.append({"code": "SPACE_IN_NAME", "path": path, "detail": "spaces in a deliverable name travel badly"})

    if not files and not failures:
        failures.append({"code": "NO_FILES", "path": "", "detail": "nothing to gate"})

    return {
        "verdict": "fail" if failures else "pass",
        "checkedAt": stamp(),
        "fileCount": len(files),
        "totalBytes": sum(item["bytes"] for item in files),
        "failures": failures,
        "warnings": warnings,
        "files": files,
    }


def _need_files(args, op):
    files = _as_list(args.get("files"))
    if not files:
        raise OpsError("BAD_ARGS", "%s needs 'files'" % op, hint="a list of deliverable paths or directories")
    return files


@registry.register(
    "gate",
    "plan",
    kind="read",
    args=["files", "allowExt", "minBytes", "checks"],
    help="List the checks gate_preflight will run, without touching any file.",
)
def gate_plan(args):
    requested = _as_list(args.get("checks"))
    known = {check["id"] for check in CHECKS}
    return {
        "checks": [check for check in CHECKS if not requested or check["id"] in requested],
        "skipped": [item for item in requested if item not in known],
        "files": len(_as_list(args.get("files"))),
        "note": "gate_plan inspects nothing; gate_preflight or gate_deliver actually runs the checks.",
    }


@registry.register(
    "gate",
    "preflight",
    kind="read",
    args=["files", "allowExt", "minBytes"],
    help="Run the file checks and return a pass/fail verdict with per-file detail.",
)
def gate_preflight(args):
    files = _need_files(args, "gate_preflight")
    return _inspect(files, args.get("allowExt"), int(args.get("minBytes") or MIN_BYTES))


@registry.register(
    "gate",
    "run",
    kind="read",
    args=["files", "allowExt", "minBytes", "label"],
    help="Preflight plus a stored JSON report other steps can cite.",
)
def gate_run(args):
    files = _need_files(args, "gate_run")
    report = _inspect(files, args.get("allowExt"), int(args.get("minBytes") or MIN_BYTES))
    label = str(args.get("label") or "report")
    report["label"] = label
    path = store_path("gate", "report-" + label)
    write_json(path, report)
    return {"reportPath": path, **report}


@registry.register(
    "gate",
    "checkpoint",
    kind="read",
    args=["label", "report", "note"],
    help="Freeze the current gate state under a label so a later deliver can cite it.",
)
def gate_checkpoint(args):
    label = str(args.get("label") or "checkpoint")
    report = args.get("report")
    if not isinstance(report, dict):
        report = read_json(report or "", None)
    payload = {"label": label, "savedAt": stamp(), "note": str(args.get("note") or ""), "report": report}
    path = store_path("gate", "checkpoint-" + label)
    write_json(path, payload)
    return {"checkpointPath": path, "label": label}


@registry.register(
    "gate",
    "deliver",
    kind="write",
    args=["files", "allowExt", "minBytes", "label"],
    help="Write the delivery record (sha256 + sizes). Refuses when preflight fails.",
)
def gate_deliver(args):
    files = _need_files(args, "gate_deliver")
    verdict = _inspect(files, args.get("allowExt"), int(args.get("minBytes") or MIN_BYTES))
    if verdict["failures"]:
        raise OpsError(
            "GATE_FAILED",
            "%d check(s) failed; nothing was recorded as delivered" % len(verdict["failures"]),
            hint="run gate_preflight to see them without writing a record",
            failures=verdict["failures"][:20],
        )
    for item in verdict["files"]:
        item["sha256"] = _digest(item["path"])
    label = str(args.get("label") or "delivery")
    record = {
        "label": label,
        "deliveredAt": verdict["checkedAt"],
        "fileCount": verdict["fileCount"],
        "totalBytes": verdict["totalBytes"],
        "warnings": verdict["warnings"],
        "files": verdict["files"],
    }
    path = store_path("deliver", "record-" + label)
    write_json(path, record)
    return {"recordPath": path, **record}


@registry.register(
    "gate",
    "selftest",
    kind="read",
    args=[],
    help="Prove the gate accepts a good set and rejects each failure mode.",
)
def gate_selftest(_args):
    root, scratch_problems = _scratch_dir()
    stamp = "bc-selftest-%d" % os.getpid()
    created = []
    cases = []

    def make(name, size=MIN_BYTES + 1, fill=b"0"):
        path = os.path.join(root, "%s-%s" % (stamp, name))
        with open(path, "wb") as handle:
            handle.write(fill * size)
        created.append(path)
        return path

    def case(name, paths, expected, **kwargs):
        observed = _inspect(paths, kwargs.get("allow_ext"), kwargs.get("min_bytes", MIN_BYTES))["verdict"]
        cases.append({"name": name, "verdict": observed, "expected": expected, "ok": observed == expected})

    sub = None
    try:
        good = make("good.fbx")
        case("good-set", [good], "pass")

        empty = os.path.join(root, "%s-empty.glb" % stamp)
        open(empty, "wb").close()
        created.append(empty)
        case("empty-file", [empty], "fail")

        case("missing-file", [os.path.join(root, "%s-not-here.obj" % stamp)], "fail")

        # Two files that share a basename, in two directories. Creating a subdirectory is
        # not always allowed (sandboxes deny writes inside freshly created dirs), so a
        # refusal is reported as a skip instead of masquerading as a gate failure.
        duplicate_name = "%s-dup.obj" % stamp
        try:
            sub = os.path.join(root, "%s-sub" % stamp)
            os.makedirs(sub, exist_ok=True)
            first = os.path.join(root, duplicate_name)
            second = os.path.join(sub, duplicate_name)
            for path in (first, second):
                with open(path, "wb") as handle:
                    handle.write(b"1" * (MIN_BYTES + 1))
                created.append(path)
            case("duplicate-name", [first, second], "fail")
        except OSError as exc:
            cases.append(
                {
                    "name": "duplicate-name",
                    "verdict": "skipped",
                    "expected": "fail",
                    "ok": True,
                    "skipped": True,
                    "reason": "cannot create a second directory: %s" % exc,
                }
            )

        odd = make("notes.xyz")
        case("odd-extension-warns", [odd], "pass")

        case("tiny-file", [good], "fail", min_bytes=MIN_BYTES * 4)
    finally:
        for path in created:
            try:
                os.unlink(path)
            except OSError:
                pass
        if sub:
            shutil.rmtree(sub, ignore_errors=True)

    return {"ok": all(item["ok"] for item in cases), "cases": cases, "scratch": root, "scratchProblems": scratch_problems}


@registry.register("gate", "help", kind="read", args=[], help="How the delivery gate is meant to be used.")
def gate_help(_args):
    return {
        "text": (
            "delivery gate\n"
            "  gate_plan        list the checks, touch nothing\n"
            "  gate_preflight   run the checks, report pass/fail (no side effects)\n"
            "  gate_run         preflight + a stored report you can cite later\n"
            "  gate_checkpoint  freeze state under a label\n"
            "  gate_deliver     preflight must pass, then write the sha256 delivery record\n"
            "\n"
            "File-based on purpose: it works with Blender closed and it is reproducible.\n"
            "Geometry checks belong to the audit family; the gate refuses to record a\n"
            "delivery when a listed file is missing, empty, tiny or duplicated.\n"
        )
    }
