"""Does the frame on screen match what a complete redraw would show?

Three pictures of the selected frame: after a redisplay, after a second
one, and after `redraw-frame'. A difference between the last two is
*stale* display: Emacs left something on screen that it would draw
differently. One between the first two is *late*: a single redisplay was
not enough.

Where Emacs has `gpu-capture-frame', it writes all three itself within
one request, so no timer or process output runs in between and any
difference is a redisplay bug; that also works off screen and on a locked
Mac. Elsewhere the pictures are ordinary screenshots, taken while the
session goes on. *Late* can then be an animation and is only reported, and
the redraw waits until two pictures in a row are the same.

Needs Pillow (the ``elate[image]`` extra).
"""

from __future__ import annotations

import math
import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import image, screenshot
from .errors import ElateError

if TYPE_CHECKING:  # pragma: no cover
    from .session import Session

_MAX_PICTURES = 6  # until two in a row are the same


def check(sess: "Session") -> dict[str, Any]:
    """Compare SESS's frame with a full redraw of it.

    Returns "stale", "late", "failed", "method", and for a difference
    "box" (frame pixels), "differing_pixels", "starts_moved" (the redraw
    or redisplay moved a window's start) and "images"; those are kept in
    the sandbox's log directory.
    """
    if sess.ui != "gui":
        raise ElateError("redraw-check needs a GUI session")
    image._pil()
    out = Path(tempfile.mkdtemp(prefix="redraw-", dir=sess.dir / "log"))
    try:
        result = _capture_in_emacs(sess, out) or _capture_screen(sess, out)
    except BaseException:
        shutil.rmtree(out, ignore_errors=True)
        raise
    if not (result["stale"] or result["late"]):
        shutil.rmtree(out, ignore_errors=True)
    return result


def _capture_in_emacs(sess: "Session", out: Path) -> dict[str, Any] | None:
    paths = [out / f"{name}.png" for name in ("first", "second", "redrawn")]
    data = sess.semantic().rpc("redraw", *map(str, paths), timeout=60.0)
    if not data.get("captured"):
        return None
    result = _compare(paths, data["starts"], out)
    _to_frame_pixels(result, image.frame_geometry(sess), paths[0])
    return {**result, "method": "gpu-capture-frame",
            "failed": result["stale"] or result["late"]}


def _capture_screen(sess: "Session", out: Path) -> dict[str, Any]:
    frame = image.frame_geometry(sess)
    size = image._outer_size(frame)
    pictures: list[Path] = []
    starts: list[Any] = []

    def shoot(name: str, full: bool = False) -> None:
        data = sess.semantic().rpc("redraw-step", full, timeout=30.0)
        pictures.append(out / f"{name}.png")
        starts.append(data["starts"])
        screenshot.capture_gui(sess, pictures[-1], size)
        # Without the title bar: Emacs does not draw it, and it changes
        # with the focus.
        image._crop(pictures[-1], pictures[-1], frame, None, None, False,
                    False)

    def moving() -> bool:
        return _difference(*pictures[-2:]) is not None

    blinking = sess.semantic().rpc("blink-cursor", False)["was"]
    try:
        shoot("first")
        shoot("second")
        while moving() and len(pictures) < _MAX_PICTURES:
            shoot(f"picture-{len(pictures) + 1}")
        at_rest = not moving()
        if at_rest:
            shoot("redrawn", full=True)
            result = _compare(pictures, starts, out)
            if result["stale"]:
                shoot("after")
                at_rest = not moving()
        if not at_rest:
            raise ElateError(
                "the frame keeps changing by itself, so a full redraw cannot "
                "be told from that; stop the animation or timer first")
    finally:
        if blinking:
            sess.semantic().rpc("blink-cursor", True)
    _to_frame_pixels(result, frame, pictures[0])
    return {**result, "method": "screenshot", "failed": result["stale"]}


def _difference(a: Path, b: Path) -> tuple[int, int, int, int] | None:
    """The box (left, top, right, bottom) in which two pictures differ."""
    if a.read_bytes() == b.read_bytes():
        return None
    from PIL import ImageChops

    pil = image._pil()
    with pil.open(a) as x, pil.open(b) as y:
        if x.size != y.size:
            return (0, 0, *x.size)
        return ImageChops.difference(x.convert("RGB"),
                                     y.convert("RGB")).getbbox()


def _compare(pictures: list[Path], starts: list[Any], out: Path,
             ) -> dict[str, Any]:
    """The verdict on PICTURES, of which the last one is the full redraw."""
    late = _difference(*pictures[:2])
    stale = _difference(*pictures[-2:])
    result: dict[str, Any] = {"stale": stale is not None,
                              "late": late is not None}
    if stale or late:
        a, b = (-2, -1) if stale else (0, 1)
        diff = image.compare(pictures[a], pictures[b],
                             diff_out=out / "diff.png")
        result.update(
            box=stale or late, starts_moved=starts[a] != starts[b],
            differing_pixels=diff.get("differing_pixels"),
            images={p.stem: str(p) for p in [*pictures, out / "diff.png"]
                    if p.is_file()})
    return result


def _to_frame_pixels(result: dict[str, Any], frame: dict[str, Any],
                     picture: Path) -> None:
    """Turn RESULT's box from pixels of PICTURE, which shows FRAME's native
    area, into a frame-pixel x/y/w/h."""
    if "box" in result:
        left, _, right, _ = frame["native-edges"]
        scale = screenshot.png_dimensions(picture)[0] / (right - left)
        x0, y0 = (math.floor(v / scale) for v in result["box"][:2])
        x1, y1 = (math.ceil(v / scale) for v in result["box"][2:])
        result["box"] = {"x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0}


def describe(result: dict[str, Any]) -> str:
    """RESULT in words."""
    if not (result["stale"] or result["late"]):
        return "clean: a full redraw changes nothing"
    b = result["box"]
    what = ("stale: a full redraw changes" if result["stale"]
            else "late: a second redisplay changes")
    text = (f"{what} {result['differing_pixels']} pixel(s) in the "
            f"{b['w']}x{b['h']} box at {b['x']},{b['y']}; window starts "
            f"{'moved' if result['starts_moved'] else 'unchanged'}")
    if result["stale"] and result["late"]:
        text += "; the redisplay before was late as well"
    if not result["failed"]:
        text += " (not a failure: an animation looks the same)"
    return text
