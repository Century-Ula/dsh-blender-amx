"""dsh-Blender-Amx headless worker.

Launched by the host engine as::

    blender -b --factory-startup --python headless_worker.py

It speaks the same line-delimited JSON protocol as the GUI add-on, but over
stdin/stdout instead of a socket: one JSON request per line in, one JSON
response per line out. A background Blender session cannot host the socket
server (no event loop / UI thread), so this worker is the headless transport:
the host engine owns process lifetime, the worker owns the persistent kernel.

Requests: { v, id, op, args }   Responses: { v, id, ok, result | error }
Ops: hello / ping / info / exec / capture / status / list_ops.

The dispatch table is the add-on's own (``amx_addon.AmxServer``)
so GUI and headless runs share exactly one implementation of exec/capture and
its pause gate, error envelope and kernel semantics.
"""

import json
import os
import sys
import traceback

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

try:
    import amx_addon as addon
except Exception as exc:  # pragma: no cover - startup failure path
    sys.stderr.write("AMX_WORKER_FATAL import add-on failed: %s: %s\n" % (type(exc).__name__, exc))
    sys.exit(3)


_PROTO_FD = None


def _setup_protocol_fd():
    """Keep the JSON channel on a private duplicate of stdout.

    Blender's own C-level output (render progress, warnings) writes to fd 1, so
    sharing fd 1 with the protocol corrupts frames. Duplicating stdout first and
    then pointing fd 1 at the worker log keeps both: protocol frames go to the
    duplicate, Blender chatter goes to the log.
    """
    global _PROTO_FD
    _PROTO_FD = os.dup(1)
    log_path = os.environ.get("AMX_WORKER_LOG")
    if log_path:
        try:
            fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
            os.dup2(fd, 1)
            os.close(fd)
        except OSError:
            pass


def _emit(payload):
    data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    os.write(_PROTO_FD, data)


def main():
    _setup_protocol_fd()
    try:
        server = addon.AmxServer(port=0)
    except Exception as exc:  # pragma: no cover
        sys.stderr.write("AMX_WORKER_FATAL server init failed: %s: %s\n" % (type(exc).__name__, exc))
        return 3

    _emit({"v": 1, "event": "ready", "blender": addon.blender_info()})

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except Exception:
            _emit({"v": 1, "id": None, "ok": False, "error": {"code": "BAD_JSON", "message": "worker received invalid JSON"}})
            continue
        if not isinstance(request, dict):
            continue
        request_id = request.get("id")
        op = request.get("op")
        args = request.get("args") or {}
        try:
            response = server.dispatch(request_id, op, args)
        except Exception as exc:
            response = {"ok": False, "error": {
                "code": "WORKER_ERROR",
                "message": "%s: %s" % (type(exc).__name__, exc),
                "traceback": traceback.format_exc()[-4000:],
            }}
        response = dict(response)
        response["v"] = 1
        response["id"] = request_id
        _emit(response)
    return 0


if __name__ == "__main__":
    sys.exit(main())
