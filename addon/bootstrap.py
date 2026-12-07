"""Bootstrap executed by ``blender --python`` to start dsh-Blender-Amx without UI clicks.

The Node engine spawns::

    blender.exe --factory-startup --python <this file>

with ``AMX_PORT`` / ``AMX_TOKEN`` in the environment. Any failure
exits non-zero so the engine's readiness timeout surfaces a real error instead of
hanging.
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

try:
    import amx_addon as core
except Exception as exc:  # pragma: no cover - startup diagnostics only
    print("AMX_BOOT_FAILED import: %s" % exc, file=sys.stderr)
    raise

# Registering the UI classes is optional for headless operation but useful for a
# user who then opens the sidebar; a failed registration must not stop the sever.
try:
    core.register()
except Exception as exc:  # pragma: no cover
    print("AMX_BOOT register skipped: %s" % exc, file=sys.stderr)

try:
    port = int(os.environ.get("AMX_PORT") or core.DEFAULT_PORT)
except ValueError:
    port = core.DEFAULT_PORT

result = core.start_server(port=port, auth_token=os.environ.get("AMX_TOKEN", ""), auto_enable_addon=False)
print("AMX_BOOT " + repr(result))

if not result.get("ok"):
    print("AMX_BOOT_FAILED " + str(result.get("error")), file=sys.stderr)
    sys.exit(3)
