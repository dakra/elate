"""PNG screenshots of GUI sessions.

macOS: resolve the Emacs window via Quartz (kCGWindowOwnerPID == the
session's Emacs pid) and capture it with `screencapture -l`. Requires
the Screen Recording permission; the permission is probed up front
(CGPreflightScreenCaptureAccess) so we fail with instructions instead
of looping on system prompts.

Linux/X11: ask the session's Emacs for its X window id
(frame-parameter 'outer-window-id) and capture it with ImageMagick
`import`, falling back to `xwd` + `convert`. DISPLAY comes from the
session (Xvfb headless sessions record theirs).
"""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from .errors import ElateError, RpcError, ScreenshotError

if TYPE_CHECKING:  # pragma: no cover
    from .session import Session

PERMISSION_HINT = (
    "grant Screen Recording permission to the application running elate "
    "(your terminal or its parent): System Settings -> Privacy & Security "
    "-> Screen Recording, enable it, then restart that application"
)

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def png_dimensions(path: Path) -> tuple[int, int]:
    """(width, height) of a PNG file; raises ElateError if it is not a PNG."""
    try:
        header = path.open("rb").read(24)
    except OSError as exc:
        raise ElateError(f"cannot read screenshot {path}: {exc}") from exc
    if len(header) < 24 or not header.startswith(PNG_MAGIC):
        raise ElateError(f"{path} is not a PNG file")
    width, height = struct.unpack(">II", header[16:24])
    return width, height


def capture_gui(sess: "Session", out_path: Path,
                size_hint: tuple[float, float] | None = None) -> dict[str, Any]:
    """Capture the session's Emacs window as PNG into OUT_PATH.

    SIZE_HINT (the wanted frame's outer width/height in points) picks the
    matching window when Emacs has several (macOS; X11 captures the
    selected frame's window). Returns {"path", "width", "height",
    "format": "png"}.
    """
    if sys.platform == "darwin":
        _capture_macos(sess, out_path, size_hint)
    elif sys.platform.startswith("linux"):
        _capture_x11(sess, _x11_window_id(sess), out_path)
    else:
        raise ElateError(
            f"GUI screenshots are not supported on {sys.platform} "
            "(macOS and Linux/X11 only)"
        )
    width, height = png_dimensions(out_path)
    if width < 10 or height < 10:
        raise ElateError(
            f"screenshot {out_path} is implausibly small ({width}x{height}); "
            f"the window may be hidden or the capture failed -- on macOS, "
            f"{PERMISSION_HINT}"
        )
    return {"path": str(out_path), "width": width, "height": height,
            "format": "png"}


def grabber(sess: "Session", size_hint: tuple[float, float] | None = None,
            ) -> tuple[Callable[[Path], float], float, bool]:
    """For pictures at given times: (GRAB, LEAD, OVERLAP).

    GRAB captures SESS's window into a path without asking Emacs, and
    returns about when the window looked like that: LEAD seconds after the
    call, or later if the system is busy with other captures. OVERLAP says
    whether several calls may run at once. SIZE_HINT is as in `capture_gui`.
    """
    if sys.platform == "darwin":
        def grab(path: Path) -> float:
            _capture_macos(sess, path, size_hint)
            return time.time() - 0.04
        # `screencapture` fails when some 8 of them run at once.
        return grab, 0.08, False

    window_id = _x11_window_id(sess)

    def grab_x11(path: Path) -> float:
        begin = time.time()
        _capture_x11(sess, window_id, path)
        return begin + 0.01
    return grab_x11, 0.01, True


# ---------------------------------------------------------------------------
# macOS

def screen_recording_allowed() -> bool | None:
    """True/False for the Screen Recording permission; None when unknowable.

    Only meaningful on macOS; uses CGPreflightScreenCaptureAccess, which
    checks without triggering the system permission prompt.
    """
    if sys.platform != "darwin":
        return None
    try:
        import Quartz
    except ImportError:
        return None
    preflight = getattr(Quartz, "CGPreflightScreenCaptureAccess", None)
    if preflight is None:  # pre-10.15 macOS: no permission system
        return True
    return bool(preflight())


def _macos_capture_blocker() -> str | None:
    """Why a capture would come back black, when it is not a permission gap.

    Returns "display_asleep" or "locked" when the Mac is in a state that
    makes window capture impossible no matter what permission is granted,
    else None. Best-effort: any probe gap or error returns None and the
    caller falls back to the permission explanation.
    """
    try:
        import Quartz
    except ImportError:
        return None
    # Order matters: a locked screen and an asleep display can both be true
    # at once, and "unlock the Mac" is the more actionable remedy, so the
    # session dictionary is consulted before the sleep probe.
    session = getattr(Quartz, "CGSessionCopyCurrentDictionary", None)
    if session is not None:
        try:
            info = session()
            if info is not None:  # None == no GUI session (daemon/SSH); unknown
                info = dict(info)
                if info.get("CGSSessionScreenIsLocked"):
                    return "locked"
                on_console_key = getattr(Quartz, "kCGSessionOnConsoleKey",
                                         "kCGSSessionOnConsoleKey")
                if info.get(on_console_key) is False:
                    return "locked"  # on, but fast-user-switched away
        except Exception:  # noqa: BLE001 - probe is advisory only
            pass
    asleep = getattr(Quartz, "CGDisplayIsAsleep", None)
    main_display = getattr(Quartz, "CGMainDisplayID", None)
    if asleep is not None and main_display is not None:
        try:
            if asleep(main_display()):
                return "display_asleep"
        except Exception:  # noqa: BLE001 - probe is advisory only
            pass
    return None


def _blocker_message(reason: str) -> str:
    if reason == "display_asleep":
        return ("the display is asleep -- wake the Mac to capture "
                "(this is not a permission problem)")
    return ("the screen is locked -- unlock the Mac to capture "
            "(this is not a permission problem)")


def macos_window_id(pid: int,
                    size_hint: tuple[float, float] | None = None,
                    any_layer: bool = False) -> int | None:
    """CGWindowID of PID's on-screen window closest to SIZE_HINT, else its
    largest one, or None.

    ANY_LAYER includes menus and tooltips, and frames with a `z-group`.
    """
    try:
        import Quartz
    except ImportError as exc:
        raise ElateError(
            "pyobjc-framework-Quartz is required for GUI screenshots on "
            f"macOS (reinstall elate): {exc}"
        ) from exc
    windows = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly
        | Quartz.kCGWindowListExcludeDesktopElements,
        Quartz.kCGNullWindowID,
    )
    best: tuple[float, int] | None = None
    for win in windows or []:
        if win.get("kCGWindowOwnerPID") != pid:
            continue
        if win.get("kCGWindowLayer", 0) != 0 and not any_layer:
            continue
        bounds = win.get("kCGWindowBounds") or {}
        w, h = float(bounds.get("Width", 0)), float(bounds.get("Height", 0))
        # Larger is better: the largest window, or the one nearest the hint.
        score = (-abs(w - size_hint[0]) - abs(h - size_hint[1])
                 if size_hint else w * h)
        number = win.get("kCGWindowNumber")
        if number is not None and (best is None or score > best[0]):
            best = (score, int(number))
    return best[1] if best else None


def macos_hidden_reason(sess: "Session") -> str | None:
    """Why macOS shows no window of SESS's Emacs, or None if it does.

    None as well when that cannot be determined.
    """
    if sys.platform != "darwin" or not sess.emacs_pid:
        return None
    # A locked Mac still lists its windows as on-screen.
    blocker = _macos_capture_blocker()
    if blocker is not None:
        return ("the display is asleep" if blocker == "display_asleep"
                else "the screen is locked")
    try:
        if macos_window_id(sess.emacs_pid, any_layer=True) is None:
            return "macOS shows no window of it; it may be on another Space"
    except ElateError:
        pass
    return None


def _capture_macos(sess: "Session", out_path: Path,
                   size_hint: tuple[float, float] | None = None) -> None:
    if screen_recording_allowed() is False:
        raise ScreenshotError(f"cannot capture the screen: {PERMISSION_HINT}",
                              reason="permission")
    if not sess.emacs_pid:
        raise ElateError(f"session {sess.name!r} has no recorded Emacs pid")
    window_id = macos_window_id(sess.emacs_pid, size_hint)
    if window_id is None:
        # A locked screen / asleep display also hides every on-screen
        # window, so check that before blaming the frame.
        blocker = _macos_capture_blocker()
        if blocker is not None:
            raise ScreenshotError(f"cannot capture: {_blocker_message(blocker)}",
                                  reason=blocker)
        raise ScreenshotError(
            f"no on-screen window found for Emacs pid {sess.emacs_pid} "
            f"(session {sess.name!r}); the frame may be minimized, on "
            "another Space, or the process dead",
            reason="window_gone",
        )
    # -x: no sound, -o: no window shadow, -l: capture window by CGWindowID.
    try:
        proc = subprocess.run(
            ["screencapture", "-x", "-o", "-l", str(window_id), str(out_path)],
            capture_output=True, text=True, timeout=15.0,
        )
    except subprocess.TimeoutExpired as exc:
        raise ElateError("screencapture did not finish within 15s") from exc
    failed = proc.returncode != 0
    empty = not out_path.is_file() or out_path.stat().st_size == 0
    if failed or empty:
        # screencapture reports a generic failure (or silently writes
        # nothing) when the screen is locked or the display is asleep --
        # exactly the case the old "grant permission" hint mis-diagnosed.
        blocker = _macos_capture_blocker()
        if blocker is not None:
            raise ScreenshotError(
                f"screencapture failed: {_blocker_message(blocker)}",
                reason=blocker,
            )
        detail = (f"screencapture failed ({proc.returncode}): "
                  f"{proc.stderr.strip() or 'no output'}") if failed else (
            f"screencapture produced no image at {out_path}")
        raise ScreenshotError(
            f"{detail} -- if this is a permission problem, {PERMISSION_HINT}",
            reason="permission",
        )


# ---------------------------------------------------------------------------
# Linux / X11  (written for CI; cannot be exercised on macOS dev machines)

def _x11_window_id(sess: "Session") -> str:
    try:
        data = sess.semantic().rpc(
            "frame-parameter", "outer-window-id", timeout=10.0)
    except RpcError as exc:
        raise ElateError(
            f"cannot resolve the Emacs X window id: {exc}") from exc
    window_id = data.get("value")
    if not window_id:
        raise ElateError(
            "Emacs reported no outer-window-id; is this really an X11 "
            "GUI frame?"
        )
    return str(window_id)


def _capture_x11(sess: "Session", window_id: str, out_path: Path) -> None:
    env = None
    if sess.display:
        env = {**os.environ, "DISPLAY": sess.display}
    if shutil.which("import"):
        proc = subprocess.run(
            ["import", "-silent", "-window", window_id, str(out_path)],
            capture_output=True, text=True, timeout=15.0, env=env,
        )
        if proc.returncode != 0:
            raise ElateError(
                f"import failed ({proc.returncode}): "
                f"{proc.stderr.strip() or 'no output'}"
            )
        return
    converter = shutil.which("convert") or shutil.which("magick")
    if shutil.which("xwd") and converter:
        xwd = subprocess.run(
            ["xwd", "-silent", "-id", window_id],
            capture_output=True, timeout=15.0, env=env,
        )
        if xwd.returncode != 0:
            raise ElateError(
                f"xwd failed ({xwd.returncode}): "
                f"{xwd.stderr.decode(errors='replace').strip() or 'no output'}"
            )
        conv = subprocess.run(
            [converter, "xwd:-", f"png:{out_path}"],
            input=xwd.stdout, capture_output=True, timeout=15.0,
        )
        if conv.returncode != 0:
            raise ElateError(
                f"convert failed ({conv.returncode}): "
                f"{conv.stderr.decode(errors='replace').strip() or 'no output'}"
            )
        return
    raise ElateError(
        "no X11 screenshot tool found: install ImageMagick ('import', or "
        "'xwd' plus 'convert')"
    )
