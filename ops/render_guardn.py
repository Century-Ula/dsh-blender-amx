"""render_guard_* — a file-backed lease that answers "is a render in flight?".

There is no hidden driver here. The guard is one JSON state file plus one marker
file; every op in this family reads or writes exactly those two, and says out loud
when they are missing, corrupt or stale.

    render_guard_install         write the marker + an idle state, report the live state
    render_guard_render_state    read state: in flight? which op, since when, pid, frames, last error
    render_guard_render_wait     wait (bounded) until the render leaves the in-flight state
    render_guard_render_reset    clear a stale lease; requires confirm=true
    render_guard_selftest        install -> state -> wait -> reset against a synthetic state file

State file (default ``<state_dir>/render_guard/state.json``)::

    {
      "version": 1,
      "guard": "render_guard",
      "updatedAt": "2026-11-28T02:00:00Z",
      "render": {
        "inFlight": true,
        "state": "in_flight",          # or "idle"
        "op": "qc_render_views",       # the op that owns the lease
        "owner": "qc_render_views",
        "since": "2026-11-28T01:59:58Z",
        "sinceEpoch": 1764895198.12,   # so an age can be computed without a clock skew
        "pid": 12345,                  # if known
        "framesWritten": 2,
        "lastError": null
      },
      "history": [{"at": "...", "event": "begin", "op": "qc_render_views", "frames": 0}]
    }

Honesty rules this module is built around:

* A missing state file means "nothing rendered here", not "maybe running". The
  reader reports ``exists: false`` and ``inFlight: false`` instead of guessing.
* A corrupt state file is reported as a problem, and its ``inFlight`` claim is not
  trusted (it cannot be read, so it cannot prove a render is alive).
* A wait that runs out of time returns ``timedOut: true`` and ``ok: false``. It is
  never reported as a finished render.
* A reset needs ``confirm=true``. Without it the op refuses and changes nothing.
* Nothing in this family claims to have rendered. ``framesWritten`` is whatever the
  renderer wrote into the file; this module only reads it back.

``qc_render_views`` updates this file around a real headless launch (begin, end)
and refuses to start while a fresh lease is held by someone else.
"""

import json
import os
import sys
import tempfile
import time

from ._util import state_dir, stamp, store_path, write_json
from .errors import OpsError
from .registry import register

FAMILY = "render_guard"
GUARD_VERSION = 1
STATE_NAME = "state.json"
MARKER_NAME = "install.json"
DEFAULT_STALE_S = 1800.0
MIN_STALE_S = 5.0
MAX_STALE_S = 86400.0
MAX_HISTORY = 50
POLL_DEFAULT_MS = 100
MIN_POLL_MS = 10
MAX_POLL_MS = 5000
MAX_TIMEOUT_MS = 900000

NON_GOALS = [
    "no GPU scheduling or device selection: the guard records that a render is in "
    "flight, it never picks a device, a queue or a priority",
    "no process supervision: it cannot prove the pid is still alive on another host, "
    "and it does not kill anything",
    "no interactive viewport capture and no video: a frame here is a file a renderer "
    "wrote, nothing else",
    "no automatic recovery from a crashed render: a stale lease is cleared by "
    "render_guard_render_reset with confirm=true, by a human decision",
]


# --------------------------------------------------------------------------- #
# paths and errors
# --------------------------------------------------------------------------- #


def _err(code, message, hint=None):
    return OpsError(code, message, hint=hint, family=FAMILY)


def _state_path(explicit=None):
    if explicit:
        return os.path.abspath(str(explicit))
    return store_path(FAMILY, "state")


def _marker_path(explicit_state_path=None):
    if explicit_state_path:
        return os.path.join(os.path.dirname(os.path.abspath(str(explicit_state_path))), MARKER_NAME)
    return store_path(FAMILY, "install")


def _int_arg(value, what, low, high, default):
    if value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise _err("BAD_ARGS", "%s must be an integer, got %r" % (what, value)) from exc
    if number < low or number > high:
        raise _err("BAD_ARGS", "%s must be between %d and %d, got %d" % (what, low, high, number))
    return number


def _float_arg(value, what, low, high, default):
    if value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise _err("BAD_ARGS", "%s must be a number, got %r" % (what, value)) from exc
    if number < low or number > high:
        raise _err("BAD_ARGS", "%s must be between %g and %g, got %g" % (what, low, high, number))
    return number


def _stale_arg(args):
    return _float_arg(args.get("staleAfterS"), "staleAfterS", MIN_STALE_S, MAX_STALE_S, DEFAULT_STALE_S)


# --------------------------------------------------------------------------- #
# state document
# --------------------------------------------------------------------------- #


def _empty_render():
    return {
        "inFlight": False,
        "state": "idle",
        "op": None,
        "owner": None,
        "since": None,
        "sinceEpoch": None,
        "pid": None,
        "framesWritten": 0,
        "lastError": None,
    }


def _normalise(payload):
    """One canonical state document, tolerating a flat or half-written file."""
    document = {"version": GUARD_VERSION, "guard": FAMILY, "updatedAt": None,
                "render": _empty_render(), "history": []}
    if not isinstance(payload, dict):
        return document
    for key in ("version", "updatedAt"):
        if key in payload:
            document[key] = payload[key]
    block = payload.get("render")
    if not isinstance(block, dict):
        # A hand-written or older file may put the fields at the top level.
        block = payload if ("inFlight" in payload or "state" in payload) else {}
    render = _empty_render()
    for key in render:
        if key in block:
            render[key] = block[key]
    render["inFlight"] = bool(render.get("inFlight")) or str(render.get("state")) == "in_flight"
    render["state"] = "in_flight" if render["inFlight"] else "idle"
    try:
        render["framesWritten"] = int(render.get("framesWritten") or 0)
    except (TypeError, ValueError):
        render["framesWritten"] = 0
    document["render"] = render
    history = payload.get("history")
    if isinstance(history, list):
        document["history"] = [item for item in history if isinstance(item, dict)][-MAX_HISTORY:]
    return document


def _read_state(path):
    """(document, exists, problems) — never raises for a missing/corrupt file."""
    if not os.path.isfile(path):
        return _normalise(None), False, []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError) as exc:
        problems = ["state file %r cannot be read as JSON: %s" % (path, exc)]
        problems.append("its in-flight claim is not trusted: an unreadable file cannot prove a render is alive")
        document = _normalise(None)
        document["render"]["lastError"] = "unreadable state file"
        return document, True, problems
    return _normalise(payload), True, []


def _write_state(path, document):
    try:
        write_json(path, document)
    except OSError as exc:
        raise _err(
            "NO_STATE",
            "cannot write the render-guard state to %r: %s" % (path, exc),
            hint="set AMX_STATE to a writable directory",
        ) from exc
    return path


def _push(document, event, **fields):
    entry = {"at": stamp(), "event": event}
    entry.update({key: value for key, value in fields.items() if value is not None})
    history = list(document.get("history") or [])
    history.append(entry)
    document["history"] = history[-MAX_HISTORY:]
    return document


def _age_seconds(render):
    epoch = render.get("sinceEpoch")
    if render.get("inFlight") and isinstance(epoch, (int, float)):
        return round(max(0.0, time.time() - float(epoch)), 3)
    return None


def _view(path, stale_after_s=DEFAULT_STALE_S):
    """The reader every op returns: state + derived age/staleness + honest notes."""
    document, exists, problems = _read_state(path)
    render = document["render"]
    age = _age_seconds(render)
    stale = bool(render["inFlight"] and age is not None and age > stale_after_s)
    marker = _marker_path(path)
    installed = os.path.isfile(marker)
    notes = []
    if not exists:
        notes.append(
            "no state file at %r: no render is in flight here and none was ever recorded "
            "(a missing file is not a maybe-running render)" % path
        )
    if exists and not installed:
        notes.append("the marker file is missing: run render_guard_install (the state file is still authoritative)")
    if stale:
        notes.append(
            "the lease is older than %gs: treat it as stale, confirm nothing is rendering, then clear it "
            "with render_guard_render_reset (confirm=true)" % stale_after_s
        )
    if render.get("lastError"):
        notes.append("the last render through this guard reported an error: %s" % render["lastError"])
    return {
        "ok": True,
        "installed": installed,
        "markerPath": marker,
        "statePath": path,
        "exists": exists,
        "updatedAt": document.get("updatedAt"),
        "render": dict(render),
        "inFlight": bool(render["inFlight"]),
        "ageSeconds": age,
        "stale": stale,
        "staleAfterS": float(stale_after_s),
        "history": list(document["history"]),
        "problems": problems,
        "notes": notes,
    }


# --------------------------------------------------------------------------- #
# writer API used by a renderer (qc_render_views) and by the selftest
# --------------------------------------------------------------------------- #


def begin_render(op, owner=None, state_path=None, pid=None, frames_written=0):
    """Claim the lease. Never raises for an unwritable state dir: reports updated=False."""
    path = _state_path(state_path)
    document, exists, _problems = _read_state(path)
    now = time.time()
    document["updatedAt"] = stamp()
    document["render"].update({
        "inFlight": True,
        "state": "in_flight",
        "op": str(op),
        "owner": str(owner or op),
        "since": stamp(),
        "sinceEpoch": round(now, 6),
        "pid": int(pid) if pid is not None else os.getpid(),
        "framesWritten": int(frames_written or 0),
        "lastError": None,
        "lastFinishedAt": None,
    })
    _push(document, "begin", op=str(op), owner=str(owner or op), pid=document["render"]["pid"], existed=exists)
    try:
        return {"updated": True, "statePath": _write_state(path, document), "render": dict(document["render"])}
    except OpsError as exc:
        return {"updated": False, "statePath": path, "error": "%s: %s" % (exc.code, exc.message)}


def record_progress(frames, state_path=None, note=None):
    path = _state_path(state_path)
    document, exists, _problems = _read_state(path)
    if not exists:
        return {"updated": False, "statePath": path, "error": "no state file: begin_render was never called"}
    document["updatedAt"] = stamp()
    document["render"]["framesWritten"] = int(frames or 0)
    _push(document, "progress", frames=int(frames or 0), note=note)
    try:
        return {"updated": True, "statePath": _write_state(path, document), "framesWritten": int(frames or 0)}
    except OpsError as exc:
        return {"updated": False, "statePath": path, "error": "%s: %s" % (exc.code, exc.message)}


def end_render(frames=None, error=None, state_path=None):
    path = _state_path(state_path)
    document, exists, _problems = _read_state(path)
    if not exists:
        return {"updated": False, "statePath": path, "error": "no state file: begin_render was never called"}
    render = document["render"]
    if frames is not None:
        render["framesWritten"] = int(frames or 0)
    render["inFlight"] = False
    render["state"] = "idle"
    render["lastError"] = str(error) if error else None
    render["lastFinishedAt"] = stamp()
    render["sinceEpoch"] = render.get("sinceEpoch")
    document["updatedAt"] = stamp()
    _push(document, "end", op=render.get("op"), frames=render["framesWritten"], error=render["lastError"])
    try:
        return {"updated": True, "statePath": _write_state(path, document), "render": dict(render)}
    except OpsError as exc:
        return {"updated": False, "statePath": path, "error": "%s: %s" % (exc.code, exc.message)}


# --------------------------------------------------------------------------- #
# scratch
# --------------------------------------------------------------------------- #


def _scratch_dir():
    """First writable directory among the state dir, the OS temp dir and the package.

    Same probing strategy as ops/gate.py::_scratch_dir: a hard-coded temp dir is
    wrong often enough that a selftest which cannot write there looks like a bug
    instead of an environment fact. The probe writes one plain file per candidate
    and removes it again; no subdirectory is created, because some sandboxes allow
    a new file next to known ones and deny everything inside a fresh directory.
    """
    candidates = [
        os.path.join(state_dir(), "tmp"),
        tempfile.gettempdir(),
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    ]
    problems = []
    for candidate in candidates:
        try:
            os.makedirs(candidate, exist_ok=True)
        except OSError as exc:
            problems.append("%s: cannot create directory: %s" % (candidate, exc))
            continue
        probe = os.path.join(candidate, "bc-rg-probe-%d.tmp" % os.getpid())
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
    raise _err(
        "NO_SCRATCH",
        "no writable directory for the render-guard selftest",
        hint="set AMX_STATE to a writable directory",
    )


# --------------------------------------------------------------------------- #
# ops
# --------------------------------------------------------------------------- #


@register(
    FAMILY,
    "install",
    kind="write",
    args=["statePath", "staleAfterS"],
    help="Install the render guard (marker + idle state) and report the live state plus the exact commands to check or clear it.",
)
def install(args):
    path = _state_path(args.get("statePath"))
    stale_after_s = _stale_arg(args)
    marker = _marker_path(path)
    already = os.path.isfile(marker) and os.path.isfile(path)

    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        document, exists, problems = _read_state(path)
        if not exists:
            document = _normalise(None)
            document["updatedAt"] = stamp()
            _push(document, "install", statePath=path)
            _write_state(path, document)
    except OSError as exc:
        raise _err("NO_STATE", "cannot create the render-guard directory: %s" % exc,
                   hint="set AMX_STATE to a writable directory") from exc

    marker_payload = {
        "guard": FAMILY,
        "version": GUARD_VERSION,
        "installedAt": stamp(),
        "statePath": path,
        "ops": ["render_guard_install", "render_guard_render_state", "render_guard_render_wait",
                "render_guard_render_reset", "render_guard_selftest"],
        "note": ("the state file is the single source of truth; this marker only records that the "
                 "guard was installed here"),
    }
    try:
        write_json(marker, marker_payload)
    except OSError as exc:
        raise _err("NO_STATE", "cannot write the guard marker %r: %s" % (marker, exc),
                   hint="set AMX_STATE to a writable directory") from exc

    view = _view(path, stale_after_s)
    commands = [
        {
            "purpose": "read the guard state from a plain python (no Blender needed)",
            "command": 'cd "%s" && "%s" -c "import ops, json; print(json.dumps(ops.plan(\'render_guard_render_state\')[\'result\'], indent=2))"'
                       % (os.path.dirname(os.path.dirname(os.path.abspath(__file__))), sys.executable),
        },
        {
            "purpose": "clear a stale lease, but only after confirming nothing is really rendering",
            "command": 'cd "%s" && "%s" -c "import ops, json; print(json.dumps(ops.plan(\'render_guard_render_reset\', {\'confirm\': True, \'reason\': \'stale lease\'})[\'result\'], indent=2))"'
                       % (os.path.dirname(os.path.dirname(os.path.abspath(__file__))), sys.executable),
        },
    ]
    notes = ["a fresh install writes an idle state only when no state file exists",
             "install never claims a render is running: inFlight below is read back from the state file"]
    if view["inFlight"]:
        notes.append("a render was already in flight when install ran; that lease was left untouched")
    if problems:
        notes.extend(problems)

    return {
        "ok": True,
        "installed": not already,
        "alreadyInstalled": bool(already),
        "markerPath": marker,
        "statePath": path,
        "createdState": not exists,
        "inFlight": view["inFlight"],
        "render": view["render"],
        "stale": view["stale"],
        "staleAfterS": stale_after_s,
        "commands": commands,
        "wired": {"qc_render_views": True, "other_ops": False},
        "notes": notes,
    }


@register(
    FAMILY,
    "render_state",
    kind="read",
    args=["statePath", "staleAfterS"],
    help="Read the guard state: in flight? which op owns it, since when, pid if known, frames written, last error.",
)
def render_state(args):
    path = _state_path(args.get("statePath"))
    return _view(path, _stale_arg(args))


@register(
    FAMILY,
    "render_wait",
    kind="read",
    args=["statePath", "timeoutMs", "pollMs", "staleAfterS"],
    help="Wait (bounded by timeoutMs) for the render to leave the in-flight state and report every transition observed.",
)
def render_wait(args):
    path = _state_path(args.get("statePath"))
    stale_after_s = _stale_arg(args)
    timeout_ms = _int_arg(args.get("timeoutMs"), "timeoutMs", 0, MAX_TIMEOUT_MS, 10000)
    poll_ms = _int_arg(args.get("pollMs"), "pollMs", MIN_POLL_MS, MAX_POLL_MS, POLL_DEFAULT_MS)
    started = time.monotonic()
    deadline = started + (timeout_ms / 1000.0)
    transitions = []
    last_signature = None
    polls = 0
    view = None
    while True:
        polls += 1
        view = _view(path, stale_after_s)
        render = view["render"]
        signature = (render["inFlight"], render.get("op"), render["framesWritten"], render.get("lastError"))
        if signature != last_signature:
            transitions.append({
                "atMs": int(round((time.monotonic() - started) * 1000)),
                "at": stamp(),
                "inFlight": render["inFlight"],
                "state": render["state"],
                "op": render.get("op"),
                "framesWritten": render["framesWritten"],
                "lastError": render.get("lastError"),
            })
            last_signature = signature
        if not render["inFlight"]:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            break
        time.sleep(min(poll_ms / 1000.0, remaining))
    waited_ms = int(round((time.monotonic() - started) * 1000))
    left_in_flight = not view["render"]["inFlight"]
    timed_out = not left_in_flight
    return {
        "ok": not timed_out,
        "timedOut": timed_out,
        "completed": left_in_flight,
        "stillInFlight": timed_out,
        "timeoutMs": timeout_ms,
        "pollMs": poll_ms,
        "waitedMs": waited_ms,
        "polls": polls,
        "transitions": transitions,
        "final": view,
        "notes": (
            ["the render left the in-flight state after %d ms" % waited_ms]
            if left_in_flight
            else ["the wait hit its %d ms bound while a render is still in flight: this is a timeout, "
                  "not a finished render" % timeout_ms]
        ),
    }


@register(
    FAMILY,
    "render_reset",
    kind="write",
    args=["confirm", "statePath", "reason"],
    help="Clear a stale or stuck guard lease. Requires confirm=true; returns exactly what was cleared.",
)
def render_reset(args):
    confirm = args.get("confirm")
    if not (confirm is True or str(confirm).strip().lower() in ("true", "yes", "1", "reset")):
        raise _err(
            "BAD_ARGS",
            "reset clears the guard lease, which would hide a render that is really running",
            hint="pass confirm=true once you have confirmed nothing is rendering",
        )
    path = _state_path(args.get("statePath"))
    reason = str(args.get("reason") or "").strip() or None
    document, exists, problems = _read_state(path)
    render = document["render"]
    cleared = {
        "inFlight": bool(render["inFlight"]),
        "op": render.get("op"),
        "owner": render.get("owner"),
        "since": render.get("since"),
        "pid": render.get("pid"),
        "framesWritten": render.get("framesWritten"),
        "lastError": render.get("lastError"),
        "ageSeconds": _age_seconds(render),
    }
    document["render"].update({
        "inFlight": False,
        "state": "idle",
        "lastError": None,
        "lastFinishedAt": stamp(),
    })
    document["updatedAt"] = stamp()
    _push(document, "reset", op=render.get("op"), reason=reason, wasInFlight=cleared["inFlight"])
    _write_state(path, document)
    notes = []
    if not exists:
        notes.append("there was no state file at %r; the reset created an idle one" % path)
    elif not cleared["inFlight"]:
        notes.append("nothing was in flight: the lease was already idle, the reset only recorded the request")
    if problems:
        notes.extend(problems)
    return {
        "ok": True,
        "reset": True,
        "statePath": path,
        "cleared": cleared,
        "reason": reason,
        "render": dict(document["render"]),
        "notes": notes,
    }


@register(
    FAMILY,
    "selftest",
    kind="write",
    args=[],
    help="Exercise install -> state -> wait -> reset against synthetic state files in scratch; no Blender needed.",
)
def selftest(_args):
    cases = []

    def case(name, ok, detail):
        cases.append({"name": name, "ok": bool(ok), "detail": str(detail)})

    candidate, problems = _scratch_dir()
    prefix = os.path.join(candidate, "bc-render-guard-%d" % os.getpid())
    state_path = prefix + "-state.json"
    idle_path = prefix + "-missing.json"
    created = []

    def write_synthetic(path, in_flight, frames=0, since_epoch=None, op="fixture_render", error=None):
        document = _normalise(None)
        document["updatedAt"] = stamp()
        document["render"].update({
            "inFlight": bool(in_flight),
            "state": "in_flight" if in_flight else "idle",
            "op": op if in_flight else None,
            "owner": op if in_flight else None,
            "since": stamp() if in_flight else None,
            "sinceEpoch": since_epoch if since_epoch is not None else (
                round(time.time(), 6) if in_flight else None),
            "pid": os.getpid() if in_flight else None,
            "framesWritten": int(frames),
            "lastError": error,
        })
        _write_state(path, document)
        created.append(path)
        return path

    try:
        # 1. a missing state file is honestly idle, not "maybe running"
        missing = render_state({"statePath": idle_path})
        case(
            "missing-state-is-idle",
            missing["exists"] is False and missing["inFlight"] is False and missing["problems"] == [],
            "exists=%r inFlight=%r" % (missing["exists"], missing["inFlight"]),
        )

        # 2. install writes the marker and an idle state
        installed = install({"statePath": state_path, "staleAfterS": 30})
        created.append(state_path)
        created.append(installed["markerPath"])
        case(
            "install-writes-marker-and-idle-state",
            installed["installed"] is True
            and os.path.isfile(installed["markerPath"])
            and os.path.isfile(state_path)
            and installed["inFlight"] is False
            and installed["render"]["state"] == "idle",
            "marker=%r inFlight=%r" % (os.path.isfile(installed["markerPath"]), installed["inFlight"]),
        )

        # 3. the reader understands a synthetic in-flight lease
        write_synthetic(state_path, True, frames=3)
        live = render_state({"statePath": state_path, "staleAfterS": 30})
        case(
            "state-reads-in-flight-lease",
            live["inFlight"] is True
            and live["render"]["op"] == "fixture_render"
            and live["render"]["pid"] == os.getpid()
            and live["render"]["framesWritten"] == 3
            and live["exists"] is True,
            "op=%r pid=%r frames=%r" % (live["render"]["op"], live["render"]["pid"],
                                        live["render"]["framesWritten"]),
        )

        # 4. a bounded wait says so instead of pretending the render finished
        timed = render_wait({"statePath": state_path, "timeoutMs": 300, "pollMs": 50})
        case(
            "wait-times-out-while-in-flight",
            timed["timedOut"] is True and timed["ok"] is False and timed["completed"] is False
            and timed["stillInFlight"] is True and len(timed["transitions"]) >= 1,
            "timedOut=%r waitedMs=%r transitions=%d" % (timed["timedOut"], timed["waitedMs"],
                                                        len(timed["transitions"])),
        )

        # 5. a stale lease is reported as stale
        stale = render_state({"statePath": write_synthetic(state_path, True, frames=1,
                                                           since_epoch=time.time() - 3600),
                              "staleAfterS": 5})
        case(
            "stale-lease-is-reported",
            stale["inFlight"] is True and stale["stale"] is True and (stale["ageSeconds"] or 0) > 5,
            "stale=%r ageSeconds=%r" % (stale["stale"], stale["ageSeconds"]),
        )

        # 6. reset refuses without confirm and changes nothing
        write_synthetic(state_path, True, frames=2)
        refused = None
        try:
            render_reset({"statePath": state_path})
        except OpsError as exc:
            refused = exc
        after_refusal = render_state({"statePath": state_path})
        case(
            "reset-refuses-without-confirm",
            refused is not None and refused.code == "BAD_ARGS"
            and after_refusal["inFlight"] is True,
            "code=%r stillInFlight=%r" % (refused.code if refused else None, after_refusal["inFlight"]),
        )

        # 7. reset with confirm clears exactly the lease that was there
        cleared = render_reset({"statePath": state_path, "confirm": True, "reason": "selftest"})
        after = render_state({"statePath": state_path})
        case(
            "reset-clears-the-lease",
            cleared["reset"] is True
            and cleared["cleared"]["inFlight"] is True
            and cleared["cleared"]["op"] == "fixture_render"
            and cleared["cleared"]["framesWritten"] == 2
            and after["inFlight"] is False
            and any(item.get("event") == "reset" for item in after["history"]),
            "cleared=%r nowInFlight=%r" % (cleared["cleared"]["op"], after["inFlight"]),
        )

        # 8. once idle, a wait returns immediately without a timeout
        quick = render_wait({"statePath": state_path, "timeoutMs": 500, "pollMs": 50})
        case(
            "wait-returns-once-idle",
            quick["timedOut"] is False and quick["ok"] is True and quick["completed"] is True,
            "timedOut=%r waitedMs=%r" % (quick["timedOut"], quick["waitedMs"]),
        )

        # 9. begin/end is what qc_render_views uses; prove the pair round-trips
        write_synthetic(state_path, False)
        begun = begin_render("qc_render_views", owner="selftest", state_path=state_path)
        mid = render_state({"statePath": state_path})
        ended = end_render(frames=2, state_path=state_path)
        final = render_state({"statePath": state_path})
        case(
            "begin-end-roundtrip",
            begun.get("updated") is True and mid["inFlight"] is True
            and ended.get("updated") is True and final["inFlight"] is False
            and final["render"]["framesWritten"] == 2,
            "begin=%r midInFlight=%r end=%r frames=%r" % (begun.get("updated"), mid["inFlight"],
                                                         ended.get("updated"),
                                                         final["render"]["framesWritten"]),
        )

        # 10. a failed render leaves its error visible instead of a silent idle
        begin_render("qc_render_views", owner="selftest", state_path=state_path)
        end_render(frames=0, error="RENDER_FAILED: headless Blender exited 1", state_path=state_path)
        failed = render_state({"statePath": state_path})
        case(
            "failed-render-keeps-its-error",
            failed["inFlight"] is False and "RENDER_FAILED" in (failed["render"]["lastError"] or ""),
            "lastError=%r" % (failed["render"]["lastError"],),
        )
    finally:
        for path in created:
            try:
                os.unlink(path)
            except OSError:
                pass

    failed_cases = [item for item in cases if not item["ok"]]
    return {
        "ok": not failed_cases,
        "cases": cases,
        "passed": len([item for item in cases if item["ok"]]),
        "failed": len(failed_cases),
        "scratch": candidate,
        "scratchProblems": problems,
        "stateFile": state_path,
        "notes": [
            "every case runs against synthetic state files in scratch; no Blender and no real render",
            "the state file format is the interface: render_state tolerates a flat or half-written file and says so",
        ],
        "nonGoals": list(NON_GOALS),
    }
