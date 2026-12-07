"""Montage family (``montage_*``) -- tile N images into one labelled contact sheet.

One op, ``montage_montage``: it is the cheap "look at everything at once" tool
that a QC loop needs before it starts diffing pairs.  Pillow does the layout;
NumPy is only touched through :func:`ops.qc._imaging`, so both are imported
lazily and the module stays importable on a bare python.

Honest notes, all reported in the result:

* the per-tile label uses Pillow's *default bitmap font* -- no TrueType file is
  required, which means no arbitrary font dependency, but also a fixed glyph set
  (``labelFont`` in the result says exactly which font was used);
* tiles are always scaled to *fit* their cell with the aspect ratio preserved and
  centred -- they are never stretched, so a montage never distorts a silhouette;
* ``scale`` grows or shrinks the whole cell grid, it does not resample the source
  images beyond the fit step; the per-tile ``scaleFactor`` is reported.
"""

import os

from . import registry
from .errors import OpsError
from .qc import (
    _color,
    _imaging,
    _int,
    _need_path,
    _number,
    _open_rgba,
    _out_path,
    _resample,
)

DEFAULT_TILE_WIDTH = 240
DEFAULT_TILE_HEIGHT = 180
DEFAULT_LABEL_HEIGHT = 18
DEFAULT_PADDING = 8
MAX_TILES = 256


def _paths(args):
    raw = args.get("paths")
    if raw is None:
        single = args.get("path")
        if single is None:
            raise OpsError(
                "MISSING",
                "montage_montage needs 'paths' (a list of images) or 'path' (one image)",
                hint='montage_montage {"paths": ["a.png", "b.png"], "out": "sheet.png"}',
            )
        raw = [single]
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        raise OpsError("BAD_ARGS", "'paths' must be a list of image paths, got %r" % (raw,))
    if not raw:
        raise OpsError(
            "BAD_ARGS",
            "'paths' is empty: a montage of zero images would be a blank lie of a contact sheet",
            hint="pass at least one image path",
        )
    if len(raw) > MAX_TILES:
        raise OpsError(
            "BAD_ARGS",
            "'paths' has %d entries, above the %d-tile limit" % (len(raw), MAX_TILES),
            hint="split the sheet or raise MAX_TILES in ops/montage.py",
        )
    paths = []
    for index, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            raise OpsError(
                "BAD_ARGS",
                "'paths[%d]' must be a non-empty string, got %r" % (index, item),
                hint="allowed: a list of image file paths",
            )
        paths.append(_need_path({"p": item}, "p"))
    return paths


def _labels(args, paths):
    raw = args.get("labels")
    if raw is None:
        return [os.path.basename(item) for item in paths]
    if not isinstance(raw, (list, tuple)):
        raise OpsError(
            "BAD_ARGS",
            "'labels' must be a list of strings, got %r" % (raw,),
            hint="one label per image, in the same order as 'paths'",
        )
    labels = []
    for index, item in enumerate(raw):
        if item is None:
            labels.append(os.path.basename(paths[index]) if index < len(paths) else "")
        elif isinstance(item, str):
            labels.append(item)
        else:
            raise OpsError(
                "BAD_ARGS",
                "'labels[%d]' must be a string, got %r" % (index, item),
                hint="labels are drawn verbatim; use \"\" for an unlabelled tile",
            )
    while len(labels) < len(paths):
        labels.append(os.path.basename(paths[len(labels)]))
    return labels


def _grid(args, count):
    cols = _int(args, "cols", 0, low=0, high=64)
    rows = _int(args, "rows", 0, low=0, high=64)
    if cols <= 0 and rows <= 0:
        cols = max(1, int(count ** 0.5 + 0.999))
        rows = max(1, int(count / float(cols) + 0.999))
    elif cols <= 0:
        cols = max(1, int(count / float(rows) + 0.999))
    elif rows <= 0:
        rows = max(1, int(count / float(cols) + 0.999))
    if cols * rows < count:
        raise OpsError(
            "BAD_ARGS",
            "grid %dx%d has %d cells but there are %d images" % (rows, cols, cols * rows, count),
            hint="raise 'cols' or 'rows', or drop some 'paths'",
        )
    return cols, rows


def _font(ImageFont, size):
    """Pillow's default font, at a size when this Pillow supports it."""
    if size and size > 0:
        try:
            return ImageFont.load_default(size=int(size)), "pillow-default@%dpx" % int(size)
        except TypeError:
            pass
        except Exception:  # pragma: no cover - font backend differences
            pass
    try:
        return ImageFont.load_default(), "pillow-default(bitmap)"
    except Exception as exc:  # pragma: no cover
        raise OpsError(
            "NO_FONT",
            "Pillow could not load its built-in font: %s" % exc,
            hint="labels are optional; pass labels=[] to skip them",
        )


@registry.register(
    "montage",
    "montage",
    kind="write",
    args=[
        "paths", "path", "out", "cols", "rows", "tileWidth", "tileHeight", "labels",
        "labelHeight", "labelSize", "background", "padding", "border", "scale",
    ],
    help="Tile N images into one contact sheet (PNG/JPEG by extension) with a per-tile label strip; aspect ratio is preserved, and the result reports the grid, every tile slot and the font used",
)
def montage_montage(args):
    np, Image, ImageDraw, ImageFont = _imaging()
    paths = _paths(args)
    labels = _labels(args, paths)

    scale = _number(args, "scale", 1.0, low=0.1, high=4.0)
    tile_w = max(8, int(round(_int(args, "tileWidth", DEFAULT_TILE_WIDTH, low=8, high=4096) * scale)))
    tile_h = max(8, int(round(_int(args, "tileHeight", DEFAULT_TILE_HEIGHT, low=8, high=4096) * scale)))
    label_h = max(0, int(round(_int(args, "labelHeight", DEFAULT_LABEL_HEIGHT, low=0, high=512) * scale)))
    padding = max(0, int(round(_int(args, "padding", DEFAULT_PADDING, low=0, high=256) * scale)))
    border = _int(args, "border", 1, low=0, high=64)
    label_size = _int(args, "labelSize", 0, low=0, high=200)
    background = _color(args.get("background")) or (255, 255, 255)

    cols, rows = _grid(args, len(paths))
    cell_w = tile_w + 2 * padding
    cell_h = tile_h + label_h + 2 * padding
    sheet_w = cols * cell_w
    sheet_h = rows * cell_h
    if sheet_w * sheet_h > 64 * 1024 * 1024:
        raise OpsError(
            "SIZE_MISMATCH",
            "contact sheet would be %dx%d = %d px, above the 64 MPx limit" % (sheet_w, sheet_h, sheet_w * sheet_h),
            hint="lower 'cols'/'rows', 'tileWidth'/'tileHeight', or 'scale'",
        )

    out_path = _out_path(args, source=paths[0])
    root, ext = os.path.splitext(out_path)
    if not ext:
        out_path = out_path + ".png"
        ext = ".png"
    ext = ext.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"):
        raise OpsError(
            "BAD_ARGS",
            "cannot write a contact sheet as %r" % ext,
            hint="use .png (default), .jpg, .webp, .bmp or .tif",
        )

    sheet = Image.new("RGB", (sheet_w, sheet_h), background)
    draw = ImageDraw.Draw(sheet)
    font, font_note = _font(ImageFont, label_size) if label_h else (None, "labels-disabled")

    tiles = []
    try:
        for index, path in enumerate(paths):
            row = index // cols
            col = index % cols
            x0 = col * cell_w
            y0 = row * cell_h
            if border:
                draw.rectangle(
                    [x0, y0, x0 + cell_w - 1, y0 + cell_h - 1],
                    outline=(128, 128, 128),
                    width=border,
                )
            rgba = _open_rgba(path)
            box_w = max(1, cell_w - 2 * padding)
            box_h = max(1, cell_h - label_h - 2 * padding)
            factor = min(box_w / float(rgba.shape[1]), box_h / float(rgba.shape[0]))
            target_w = max(1, int(round(rgba.shape[1] * factor)))
            target_h = max(1, int(round(rgba.shape[0] * factor)))
            tile_img = Image.fromarray(rgba, mode="RGBA")
            if (target_w, target_h) != (rgba.shape[1], rgba.shape[0]):
                tile_img = tile_img.resize((target_w, target_h), _resample(Image, "LANCZOS"))
            offset_x = x0 + padding + (box_w - target_w) // 2
            offset_y = y0 + padding + (box_h - target_h) // 2
            sheet.paste(tile_img, (offset_x, offset_y), tile_img)
            label = labels[index]
            if font is not None and label:
                text_y = y0 + cell_h - padding - label_h + max(0, (label_h - label_size) // 2 if label_size else 0)
                draw.text((x0 + padding, text_y), label, fill=(32, 32, 32), font=font)
            tiles.append({
                "index": index,
                "path": path,
                "label": label,
                "slot": {"row": row, "col": col},
                "source": {"w": int(rgba.shape[1]), "h": int(rgba.shape[0])},
                "size": {"w": target_w, "h": target_h},
                "scaleFactor": round(float(factor), 6),
            })

        try:
            sheet.save(out_path)
        except (OSError, ValueError) as exc:
            raise OpsError(
                "WRITE_FAILED",
                "could not write %s: %s" % (out_path, exc),
                hint="check that the directory exists and is writable",
            )
    finally:
        sheet.close()

    used = [{"index": item["index"], "path": item["path"], "label": item["label"]} for item in tiles]
    return {
        "out": out_path,
        "count": len(tiles),
        "grid": {"rows": rows, "cols": cols},
        "cell": {"w": cell_w, "h": cell_h},
        "tile": {"w": tile_w, "h": tile_h, "labelHeight": label_h},
        "size": {"w": sheet_w, "h": sheet_h},
        "padding": padding,
        "border": border,
        "scale": scale,
        "background": list(background),
        "labelFont": font_note,
        "tiles": tiles,
        "used": {
            "images": used,
            "layout": "row-major, aspect preserved, centred in each cell",
            "font": font_note,
        },
        "notes": [
            "tiles are scaled to fit their cell; no image is stretched, so silhouettes stay comparable",
            "labels use Pillow's built-in font (%s), not a bundled TrueType face" % font_note,
            "the sheet has no colour management: sources are pasted as-is over 'background'",
        ],
    }


@registry.register(
    "montage",
    "help",
    kind="read",
    args=[],
    help="Usage for the montage family: argument reference, layout rules, and the explicit non-goals (no collage templates, no per-tile metrics, no PDF)",
)
def montage_help(args):
    lines = [
        "montage family -- tile N images into one labelled contact sheet.",
        "",
        "USAGE",
        '  montage_montage {"paths": ["a.png", "b.png", "c.png"], "out": "sheet.png"}',
        '  montage_montage {"paths": [...], "out": "sheet.png", "cols": 4, "tileWidth": 320,',
        '                   "tileHeight": 240, "labels": ["A", "B"], "border": 1}',
        "  montage_help {}",
        "",
        "ARGS",
        "  paths        list of image paths (or 'path' for a single image); 1..%d tiles" % MAX_TILES,
        "  out          required output file; extension picks the format (.png default)",
        "  cols / rows  grid shape; default cols = ceil(sqrt(n)), rows = ceil(n / cols)",
        "  tileWidth    image cell width inside the padding (default %d)" % DEFAULT_TILE_WIDTH,
        "  tileHeight   image cell height inside the padding (default %d)" % DEFAULT_TILE_HEIGHT,
        "  labels       one string per tile, in 'paths' order; default is the file basename",
        "  labelHeight  label strip height in px below each image (default %d, 0 disables)" % DEFAULT_LABEL_HEIGHT,
        "  labelSize    font pixel size; 0 keeps Pillow's bitmap default",
        "  padding      gap between the cell border and the image (default %d)" % DEFAULT_PADDING,
        "  border       cell outline width in px (0 = none)",
        "  background   sheet background colour, e.g. \"#ffffff\"",
        "  scale        multiplies tile/label/padding sizes (0.1..4.0, default 1.0)",
        "",
        "LAYOUT RULES",
        "  - row-major order: tile 0 is top-left",
        "  - every tile is scaled to FIT its cell with the aspect ratio preserved, then centred",
        "  - a tile whose grid slot does not exist is an error, never silently dropped",
        "  - the result lists every tile with its slot, source size and scale factor",
        "",
        "NOT IMPLEMENTED (raises NOT_IMPLEMENTED / BAD_ARGS with a hint)",
        "  - PDF or multi-page contact sheets: use visualreport_report for a document",
        "  - collage templates, drop shadows, per-tile metric annotations: this op only tiles",
        "  - a bundled TrueType font: the label font is Pillow's built-in glyph set",
        "  - zero images: rejected, an empty sheet would misrepresent the input",
    ]
    return {"text": "\n".join(lines)}
