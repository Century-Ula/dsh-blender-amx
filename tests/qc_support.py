"""Shared helpers for the contract-layer cases.

`tests/contract_qc.py` imports this module and also auto-discovers every
`tests/cases_*.py` file. A cases module only has to expose:

    CHECKS = [("some_name", some_function), ...]

and may import `Skip`, `call`, `want`, `img_fixture`, `drop`, `scratch_dir`
from here. Keeping the helpers in one place is what lets several families be
written in parallel without touching the runner.
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ops import plan  # noqa: E402


class Skip(Exception):
    """Raised when the environment, not the code, makes a check unrunnable."""


def call(op, args):
    out = plan(op, args, "test")
    return out["result"] if isinstance(out, dict) and "result" in out else out


def want(condition, message):
    if not condition:
        raise AssertionError(message)


def drop(path):
    if not path:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def scratch_dir(prefix="bc-qc-"):
    """A writable directory, or Skip when this environment refuses temp writes."""
    import tempfile

    try:
        return tempfile.mkdtemp(prefix=prefix)
    except OSError as exc:
        raise Skip("this environment denies temp writes (%s)" % exc) from exc


def img_fixture(size=(100, 50), color=(255, 255, 255), name="fixture.png"):
    """A solid PNG in the temp dir (Skip whenPillow/PIL is absent)."""
    try:
        from PIL import Image
    except Exception as exc:  # noqa: BLE001 - the environment, not the code
        raise Skip("Pillow is not importable: %s" % exc) from exc

    directory = scratch_dir("bc-qc-img-")
    path = os.path.join(directory, name)
    try:
        image = Image.new("RGB", size, color)
        image.save(path, format="PNG")
        image.close()
    except OSError as exc:
        raise Skip("this environment denies temp writes (%s)" % exc) from exc
    return path


def rect_fixture(size=(200, 150), background=(255, 255, 255), rect=(60, 45, 139, 104), fill=(30, 30, 30)):
    """A PNG with one filled rectangle: (left, top, right, bottom)."""
    try:
        from PIL import Image, ImageDraw
    except Exception as exc:  # noqa: BLE001 - the environment, not the code
        raise Skip("Pillow is not importable: %s" % exc) from exc

    directory = scratch_dir("bc-qc-rect-")
    path = os.path.join(directory, "rect.png")
    try:
        image = Image.new("RGB", size, background)
        ImageDraw.Draw(image).rectangle(list(rect), fill=fill)
        image.save(path, format="PNG")
        image.close()
    except OSError as exc:
        raise Skip("this environment denies temp writes (%s)" % exc) from exc
    return path


def obj_fixture(name="fixture.obj", verts=None, faces=None):
    """A minimal Wavefront OBJ on disk (two triangles by default)."""
    verts = verts or [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)]
    faces = faces or [(1, 2, 3), (1, 3, 4)]
    directory = scratch_dir("bc-qc-obj-")
    path = os.path.join(directory, name)
    lines = ["# generated fixture"]
    lines += ["v %r %r %r" % (float(x), float(y), float(z)) for x, y, z in verts]
    lines += ["f %s" % " ".join(str(i) for i in face) for face in faces]
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    except OSError as exc:
        raise Skip("this environment denies temp writes (%s)" % exc) from exc
    return path
