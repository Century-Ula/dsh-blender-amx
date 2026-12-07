"""dsh-Blender-Amx addon - original clean-room Blender control surface for DeepSeek Harness.

This file is an independent implementation. It shares no code with, and is not a
derivative of, the ``blender-mcp`` addon (MIT) or the ``dsh-blender-plugin``
runtime (BSD-3-Clause). The TCP protocol, op names, identifiers and ports are
distinct by design:

* transport: newline-delimited JSON envelopes ``{v, id, op, args}`` over
  ``127.0.0.1:9888`` (``AMX_PORT``);
* replies: ``{v, id, ok: true, result}`` or
  ``{v, id, ok: false, error: {code, message}}``;
* identifiers: ``AMX_*`` / ``dsh-blender-amx_*`` / ``blender_*``;
* every ``bpy`` access happens on Blender's main thread. Socket threads only
  read frames and enqueue work; a ``bpy.app.timers`` callback drains the queue.

The addon can be run three ways:

1. interactive: enable the add-on, press "Start server" in the 3D View sidebar
   (``N`` panel -> dsh-Blender-Amx);
2. automated: ``blender --python <bootstrap>`` where the bootstrap calls
   :func:`start_server` (this is what the Node engine does);
3. self-test: ``blender -b --python-expr "import amx_addon as m; m.run_selftest()"``
   which exercises ops inline without a socket (used by ``npm run addon:selftest``).
"""

import base64
import contextlib
import io
import json
import os
import queue
import socket
import sys
import tempfile
import threading
import time
import traceback

import bpy

# Contract layer (33 families / 217 ops) lives in <package>/ops. Import it once so
# both the GUI addon and the headless worker share the same registry.
_PKG_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PKG_ROOT not in sys.path:
    sys.path.insert(0, _PKG_ROOT)
try:
    import ops as contract_ops  # noqa: E402
except Exception:  # pragma: no cover - surfaced through the plan op
    contract_ops = None

bl_info = {
    "name": "dsh-Blender-Amx",
    "author": "dsh-Blender-Amx contributors",
    "version": (0, 1, 0),
    "blender": (4, 0, 0),
    "location": "3D Viewport > Sidebar > dsh-Blender-Amx",
    "description": "Original control surface used by DeepSeek Harness plugins",
    "category": "Development",
}

ADDON_NAME = "dsh-blender-amx"
ADDON_VERSION = "0.1.0"
PROTOCOL_VERSION = 1
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9888
MAX_FRAME_BYTES = 8 * 1024 * 1024
DRAIN_INTERVAL_S = 0.02

_SERVER = None
_SERVER_LOCK = threading.Lock()


def _log(message):
    print("dsh-Blender-Amx: " + str(message))


def _error(code, message):
    return {"ok": False, "error": {"code": code, "message": message}}


def _ok(result):
    return {"ok": True, "result": result}


def blender_info():
    """Static environment facts; safe to call from any thread that reads bpy."""
    return {
        "studio": "blender",
        "addon": ADDON_NAME,
        "addonVersion": ADDON_VERSION,
        "protocol": PROTOCOL_VERSION,
        "version": bpy.app.version_string,
        "versionTuple": list(bpy.app.version),
        "platform": bpy.app.build_platform.decode() if isinstance(bpy.app.build_platform, bytes) else str(bpy.app.build_platform),
        "background": bool(bpy.app.background),
        "file": bpy.data.filepath or None,
    }


def scene_summary():
    scene = bpy.context.scene
    objects = list(bpy.data.objects)
    return {
        "name": scene.name if scene else None,
        "frame": int(scene.frame_current) if scene else None,
        "engine": scene.render.engine if scene else None,
        "objects": len(objects),
        "meshes": len(bpy.data.meshes),
        "materials": len(bpy.data.materials),
        "collections": [c.name for c in bpy.data.collections][:50],
        "objectNames": [o.name for o in objects][:50],
        "mode": (bpy.context.mode if bpy.context else "") or "",
    }


class AmxServer:
    """Threaded TCP front-end; all ``bpy`` work is deferred to the main thread."""

    def __init__(self, host=DEFAULT_HOST, port=DEFAULT_PORT, auth_token=""):
        self.host = host
        self.port = int(port)
        self.auth_token = str(auth_token or "")
        self.running = False
        self._sock = None
        self._accept_thread = None
        self._queue = queue.Queue()
        self._clients = set()
        self._clients_lock = threading.Lock()
        self._kernel = {}
        self._paused = False
        self._paused_reason = ""
        self._started_at = 0.0
        self._served = 0
        self._last_error = None

    # -- lifecycle ---------------------------------------------------------
    def start(self):
        if bpy.app.background:
            return _error(
                "BACKGROUND_UNSUPPORTED",
                "socket server needs Blender's GUI main loop; use run_selftest() under -b instead",
            )
        if self.running:
            return _ok({"already": True, "port": self.port})
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.host, self.port))
            sock.listen(8)
            sock.settimeout(0.5)
        except OSError as exc:
            self._last_error = str(exc)
            return _error("BIND_FAILED", "cannot bind %s:%s - %s" % (self.host, self.port, exc))

        self._sock = sock
        self.running = True
        self._started_at = time.time()
        self._accept_thread = threading.Thread(target=self._accept_loop, name="dsh-blender-amx-accept", daemon=True)
        self._accept_thread.start()
        if not bpy.app.timers.is_registered(self._drain_queue):
            bpy.app.timers.register(self._drain_queue, persistent=True)
        _log("server started on %s:%s (protocol %s)" % (self.host, self.port, PROTOCOL_VERSION))
        return _ok({
            "host": self.host,
            "port": self.port,
            "protocol": PROTOCOL_VERSION,
            "addonVersion": ADDON_VERSION,
            "blender": bpy.app.version_string,
        })

    def stop(self):
        self.running = False
        try:
            if bpy.app.timers.is_registered(self._drain_queue):
                bpy.app.timers.unregister(self._drain_queue)
        except Exception:
            pass
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        with self._clients_lock:
            clients = list(self._clients)
            self._clients.clear()
        for client in clients:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                client.close()
            except Exception:
                pass
        _log("server stopped")
        return _ok({"stopped": True})

    def status(self):
        return {
            "running": self.running,
            "host": self.host,
            "port": self.port,
            "clients": len(self._clients),
            "served": self._served,
            "uptimeMs": int((time.time() - self._started_at) * 1000) if self._started_at else 0,
            "paused": self._paused,
            "background": bool(bpy.app.background),
            "lastError": self._last_error,
            "protocol": PROTOCOL_VERSION,
            "addonVersion": ADDON_VERSION,
        }

    # -- sockets -----------------------------------------------------------
    def _accept_loop(self):
        while self.running and self._sock is not None:
            try:
                conn, _addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            conn.settimeout(0.5)
            with self._clients_lock:
                self._clients.add(conn)
            threading.Thread(target=self._client_loop, args=(conn,), name="dsh-blender-amx-client", daemon=True).start()
        _log("accept loop finished")

    def _client_loop(self, conn):
        buffer = b""
        try:
            while self.running:
                try:
                    chunk = conn.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buffer += chunk
                if len(buffer) > MAX_FRAME_BYTES:
                    self._send(conn, _error("FRAME_TOO_LARGE", "request exceeds %d bytes" % MAX_FRAME_BYTES))
                    break
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    if not line.strip():
                        continue
                    self._on_line(conn, line)
        finally:
            with self._clients_lock:
                self._clients.discard(conn)
            try:
                conn.close()
            except Exception:
                pass

    def _on_line(self, conn, raw):
        try:
            message = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send(conn, _error("BAD_JSON", "frame is not valid UTF-8 JSON"))
            return
        if not isinstance(message, dict):
            self._send(conn, _error("BAD_ENVELOPE", "frame must be a JSON object"))
            return
        request_id = message.get("id")
        op = message.get("op")
        args = message.get("args") or {}
        if not isinstance(op, str) or not op:
            self._send(conn, {"v": PROTOCOL_VERSION, "id": request_id, "ok": False,
                              "error": {"code": "BAD_ENVELOPE", "message": "missing op"}})
            return
        if not isinstance(args, dict):
            self._send(conn, {"v": PROTOCOL_VERSION, "id": request_id, "ok": False,
                              "error": {"code": "BAD_ENVELOPE", "message": "args must be an object"}})
            return
        self._queue.put((str(request_id or ""), op, args, conn))

    def _send(self, conn, payload):
        try:
            data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            conn.sendall(data)
        except Exception:
            pass

    def _drain_queue(self):
        """Main-thread timer: execute queued ops and answer their sockets."""
        try:
            while True:
                try:
                    request_id, op, args, conn = self._queue.get_nowait()
                except queue.Empty:
                    break
                started = time.time()
                try:
                    result = self.dispatch(request_id, op, args)
                except Exception as exc:
                    traceback.print_exc()
                    result = _error("INTERNAL", "%s: %s" % (type(exc).__name__, exc))
                result = dict(result)
                result["v"] = PROTOCOL_VERSION
                result["id"] = request_id
                result["elapsedMs"] = int((time.time() - started) * 1000)
                self._served += 1
                self._send(conn, result)
                if not self.running:
                    break
        except Exception:
            traceback.print_exc()
        return DRAIN_INTERVAL_S

    # -- ops ---------------------------------------------------------------
    OPS = ("hello", "ping", "info", "exec", "capture", "pause", "resume", "status", "list_ops", "plan")

    def dispatch(self, request_id, op, args):
        if op != "hello" and op not in self.OPS:
            return _error("UNKNOWN_OP", "unknown op '%s' (try list_ops)" % op)
        if op == "hello":
            return self._op_hello(args)
        if op == "list_ops":
            return _ok({"ops": list(self.OPS), "protocol": PROTOCOL_VERSION})
        if op == "pause":
            self._paused = True
            self._paused_reason = str(args.get("reason") or "paused by client")
            return _ok({"paused": True, "reason": self._paused_reason})
        if op == "resume":
            self._paused = False
            self._paused_reason = ""
            return _ok({"paused": False})
        if self._paused and op not in ("ping", "info", "status"):
            return _error("PAUSED", "engine is paused: %s" % (self._paused_reason or "paused"))
        handler = {
            "plan": self._op_plan,
            "ping": self._op_ping,
            "info": self._op_info,
            "exec": self._op_exec,
            "capture": self._op_capture,
            "status": self._op_status,
        }.get(op)
        return handler(args) if handler else _error("UNKNOWN_OP", "unhandled op '%s'" % op)

    def _op_hello(self, args):
        token = str(args.get("token") or "")
        if self.auth_token and token != self.auth_token:
            return _error("AUTH_REQUIRED", "handshake token mismatch")
        return _ok({
            "addon": ADDON_NAME,
            "addonVersion": ADDON_VERSION,
            "protocol": PROTOCOL_VERSION,
            "blender": blender_info(),
            "scene": scene_summary(),
            "server": self.status(),
        })

    def _op_ping(self, args):
        return _ok({"pong": True, "echo": args.get("echo")})

    def _op_info(self, args):
        return _ok({"blender": blender_info(), "scene": scene_summary(), "server": self.status()})

    def _op_status(self, args):
        return _ok({"server": self.status(), "kernel": sorted(self._kernel.keys())[:50]})

    def _op_plan(self, args):
        if contract_ops is None:
            return _error("OPS_UNAVAILABLE", "contract layer failed to import (dsh-blender-amx/ops)")
        op = str(args.get("op") or "catalog")
        payload = args.get("args") or {}
        if not isinstance(payload, dict):
            return _error("BAD_ARGS", "plan args must be an object")
        try:
            result = contract_ops.plan(op, payload, holder=str(args.get("holder") or "agent"))
            result.setdefault("opsVersion", contract_ops.VERSION)
            return _ok(result)
        except contract_ops.OpsError as exc:
            return _error(exc.code, exc.message)

    def _op_exec(self, args):
        code = args.get("code")
        if not isinstance(code, str) or not code.strip():
            return _error("BAD_ARGS", "exec needs a non-empty 'code' string")
        persistent = args.get("persistent", True)
        namespace = self._kernel if persistent else {"__name__": "__dsh-blender-amx__"}
        namespace.setdefault("__builtins__", __builtins__)
        namespace.setdefault("bpy", bpy)
        try:
            import mathutils
            namespace.setdefault("mathutils", mathutils)
        except Exception:
            pass
        out, err = io.StringIO(), io.StringIO()
        started = time.time()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                exec(compile(code, "<dsh-blender-amx>", "exec"), namespace)
        except Exception as exc:
            return _ok({
                "ok": False,
                "error": {"code": "EXEC_ERROR", "message": "%s: %s" % (type(exc).__name__, exc),
                          "traceback": traceback.format_exc()[-4000:]},
                "stdout": out.getvalue()[-20000:],
                "stderr": err.getvalue()[-20000:],
                "kernelKeys": sorted(k for k in namespace.keys() if not k.startswith("__"))[:50],
                "executedMs": int((time.time() - started) * 1000),
            })
        return _ok({
            "ok": True,
            "stdout": out.getvalue()[-20000:],
            "stderr": err.getvalue()[-20000:],
            "result": _safe_repr(namespace.get("result")),
            "kernelKeys": sorted(k for k in namespace.keys() if not k.startswith("__"))[:50],
            "persistent": bool(persistent),
            "executedMs": int((time.time() - started) * 1000),
        })

    def _op_capture(self, args):
        max_bytes = int(args.get("maxBytes") or 4 * 1024 * 1024)
        mode = str(args.get("mode") or "auto")
        path = None
        method = None
        if mode in ("auto", "window"):
            path, method = self._capture_window(max_bytes)
        if path is None and mode in ("auto", "render"):
            path, method = self._capture_render(max_bytes)
        if path is None:
            return _error("CAPTURE_FAILED", "neither window screenshot nor render capture succeeded")
        try:
            with open(path, "rb") as handle:
                data = handle.read()
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        if len(data) > max_bytes:
            return _error("CAPTURE_TOO_LARGE", "capture is %d bytes (limit %d)" % (len(data), max_bytes))
        return _ok({
            "method": method,
            "mimeType": "image/png",
            "bytes": len(data),
            "base64": base64.b64encode(data).decode("ascii"),
        })

    def _capture_window(self, max_bytes):
        temp_dir = tempfile.gettempdir()
        path = os.path.join(temp_dir, "dsh-blender-amx-shot-%d.png" % int(time.time() * 1000))
        wm = getattr(bpy.context, "window_manager", None)
        window = wm.windows[0] if wm and len(wm.windows) else None
        if window is None:
            return None, None
        try:
            with bpy.context.temp_override(window=window):
                bpy.ops.screen.screenshot(filepath=path, full=True)
            if os.path.isfile(path) and os.path.getsize(path) <= max_bytes:
                return path, "window"
        except Exception:
            pass
        return None, None

    def _capture_render(self, max_bytes):
        scene = bpy.context.scene
        if scene is None or not hasattr(scene, "render"):
            return None, None
        temp_dir = tempfile.gettempdir()
        path = os.path.join(temp_dir, "dsh-blender-amx-render-%d.png" % int(time.time() * 1000))
        render = scene.render
        previous = {
            "filepath": render.filepath,
            "file_format": render.image_settings.file_format,
            "resolution_percentage": render.resolution_percentage,
        }
        try:
            render.filepath = path
            render.image_settings.file_format = "PNG"
            if render.resolution_percentage > 60:
                render.resolution_percentage = 60
            bpy.ops.render.render(write_still=True)
        finally:
            render.filepath = previous["filepath"]
            render.image_settings.file_format = previous["file_format"]
            render.resolution_percentage = previous["resolution_percentage"]
        if os.path.isfile(path) and 0 < os.path.getsize(path) <= max_bytes:
            return path, "render"
        try:
            os.remove(path)
        except OSError:
            pass
        return None, None


def _safe_repr(value, limit=4000):
    if value is None:
        return None
    try:
        text = repr(value)
    except Exception:
        text = "<unreprable %s>" % type(value).__name__
    return text[:limit]


# -- add-on UI -------------------------------------------------------------

class AMX_AddonPreferences(bpy.types.AddonPreferences):
    bl_idname = __name__.rsplit(".", 1)[0]

    port: bpy.props.IntProperty(name="Port", default=DEFAULT_PORT, min=1024, max=65535)
    auth_token: bpy.props.StringProperty(name="Handshake token", default="", subtype="PASSWORD")

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "port")
        layout.prop(self, "auth_token")
        layout.label(text="Used by DeepSeek Harness; bind address is always 127.0.0.1.")


def _prefs():
    addon_key = __name__.rsplit(".", 1)[0]
    try:
        addon = bpy.context.preferences.addons.get(addon_key)
        return addon.preferences if addon else None
    except Exception:
        return None


class AMX_OT_ServerStart(bpy.types.Operator):
    bl_idname = "dsh-blender-amx.server_start"
    bl_label = "Start dsh-Blender-Amx server"
    bl_description = "Listen on 127.0.0.1 for a DeepSeek Harness plugin client"

    def execute(self, context):
        prefs = _prefs()
        global _SERVER
        with _SERVER_LOCK:
            if _SERVER is None:
                _SERVER = AmxServer(port=int(prefs.port) if prefs else DEFAULT_PORT,
                                            auth_token=prefs.auth_token if prefs else "")
        result = _SERVER.start()
        if result.get("ok"):
            self.report({"INFO"}, "dsh-Blender-Amx listening on %s:%s" % (_SERVER.host, _SERVER.port))
        else:
            self.report({"ERROR"}, result["error"]["message"])
        return {"FINISHED"}


class AMX_OT_ServerStop(bpy.types.Operator):
    bl_idname = "dsh-blender-amx.server_stop"
    bl_label = "Stop dsh-Blender-Amx server"

    def execute(self, context):
        global _SERVER
        if _SERVER is not None:
            _SERVER.stop()
            _SERVER = None
        self.report({"INFO"}, "dsh-Blender-Amx stopped")
        return {"FINISHED"}


class AMX_PT_Panel(bpy.types.Panel):
    bl_label = "dsh-Blender-Amx"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "dsh-Blender-Amx"

    def draw(self, context):
        layout = self.layout
        server = _SERVER
        if server is None or not server.running:
            layout.label(text="Server: stopped", icon="CANCEL")
            layout.operator("dsh-blender-amx.server_start", icon="PLAY")
            return
        status = server.status()
        layout.label(text="Server: listening", icon="CHECKMARK")
        layout.label(text="%s:%s" % (status["host"], status["port"]))
        layout.label(text="clients: %d  served: %d" % (status["clients"], status["served"]))
        layout.operator("dsh-blender-amx.server_stop", icon="CANCEL")


_CLASSES = (
    AMX_AddonPreferences,
    AMX_OT_ServerStart,
    AMX_OT_ServerStop,
    AMX_PT_Panel,
)


def register():
    for cls in _CLASSES:
        bpy.utils.register_class(cls)


def unregister():
    global _SERVER
    if _SERVER is not None:
        _SERVER.stop()
        _SERVER = None
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)


# -- automation entry points ----------------------------------------------

def start_server(host=DEFAULT_HOST, port=None, auth_token="", auto_enable_addon=True):
    """Start the server from a bootstrap script (also usable in the Python console)."""
    if port is None:
        try:
            port = int(os.environ.get("AMX_PORT") or DEFAULT_PORT)
        except ValueError:
            port = DEFAULT_PORT
    if auto_enable_addon:
        _enable_self()
    global _SERVER
    with _SERVER_LOCK:
        if _SERVER is None:
            _SERVER = AmxServer(host=host, port=port, auth_token=auth_token or os.environ.get("AMX_TOKEN", ""))
        else:
            _SERVER.host, _SERVER.port = host, int(port)
    return _SERVER.start()


def stop_server():
    global _SERVER
    if _SERVER is not None:
        result = _SERVER.stop()
        _SERVER = None
        return result
    return _ok({"stopped": False})


def server_status():
    return _SERVER.status() if _SERVER is not None else {"running": False}


def _enable_self():
    addon_key = __name__.rsplit(".", 1)[0]
    try:
        if addon_key not in bpy.context.preferences.addons:
            bpy.ops.preferences.addon_enable(module=addon_key)
    except Exception as exc:
        _log("could not enable add-on automatically: %s" % exc)


def run_selftest():
    """Inline self-test for ``blender -b``; prints one JSON document."""
    report = {"ok": True, "checks": []}

    def check(name, condition, detail=None):
        report["checks"].append({"name": name, "ok": bool(condition), "detail": detail})
        if not condition:
            report["ok"] = False

    server = AmxServer(port=0)
    check("hello", server._op_hello({"token": ""})["ok"], blender_info())
    check("ping", server._op_ping({"echo": 1})["result"]["pong"] is True)
    check("info-objects", server._op_info({})["result"]["scene"]["objects"] >= 0)
    exec_result = server._op_exec({"code": "blender_marker = 41 + 1", "persistent": True})["result"]
    check("exec", exec_result["ok"] and "blender_marker" in exec_result["kernelKeys"], exec_result["kernelKeys"])
    read_back = server._op_exec({"code": "result = blender_marker", "persistent": True})["result"]
    check("kernel-persists", read_back["result"] == "42", read_back["result"])
    failing = server._op_exec({"code": "1/0", "persistent": False})["result"]
    check("exec-error-is-reported", failing["ok"] is False and failing["error"]["code"] == "EXEC_ERROR")
    capture = server._op_capture({"mode": "render", "maxBytes": 4 * 1024 * 1024})["result"]
    check("capture", capture["bytes"] > 100 and capture["method"] == "render", capture.get("bytes"))
    listed = server.dispatch("x", "list_ops", {})
    check("list-ops", listed["ok"] and "exec" in listed["result"]["ops"], listed.get("result", {}).get("ops"))
    server._paused = True
    blocked = server.dispatch("x", "exec", {"code": "result = 1"})
    check("pause-gate", blocked["ok"] is False and blocked["error"]["code"] == "PAUSED")
    server._paused = False
    report["blender"] = blender_info()
    print("AMX_SELFTEST " + json.dumps(report, ensure_ascii=False))
    return report


if __name__ == "__main__":
    register()
