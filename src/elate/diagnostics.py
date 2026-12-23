"""Best-effort thread-backtrace sampling of a process.

Used by ``eval --on-timeout sample`` and by a startup that times out to
capture *where* an Emacs that does not answer the semantic channel is
stuck, and by ``profile native``. Sampling needs no special
privileges for a process the caller owns. Every entry point is
best-effort and never raises: a missing sampler or a failed run comes
back as ``{"available": False, "reason": ...}``.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from typing import Any


def sample_process(pid: int | None, secs: int = 2) -> dict[str, Any]:
    """Sample PID's threads for SECS seconds; return a backtrace dict.

    macOS uses ``sample`` (always present); Linux uses ``eu-stack`` or
    ``gdb`` when one is on PATH. Returns
    ``{"available": True, "tool": ..., "backtrace": ...}`` on success, or
    ``{"available": False, "reason": ...}`` otherwise. Never raises.
    """
    if not pid or pid <= 0:
        return {"available": False, "reason": "no pid to sample"}
    if sys.platform == "darwin":
        return _sample_macos(pid, secs)
    return _sample_linux(pid, secs)


def _run(cmd: list[str], timeout: float) -> tuple[int, str, str] | None:
    """Run CMD; return (returncode, stdout, stderr) or None on failure."""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.returncode, proc.stdout, proc.stderr


def _sample_macos(pid: int, secs: int) -> dict[str, Any]:
    if not shutil.which("sample"):
        return {"available": False, "reason": "sample not found"}
    # -mayDie: tolerate the target exiting mid-sample (it is, after all,
    # a process we suspect is wedged or dying).
    result = _run(["sample", str(pid), str(secs), "-mayDie"],
                  timeout=secs + 15.0)
    if result is None:
        return {"available": False, "reason": "sample failed or timed out"}
    rc, out, err = result
    out = out.strip()
    if rc != 0 and not out:
        return {"available": False,
                "reason": (err.strip() or f"sample exited {rc}")}
    return {"available": True, "tool": "sample", "backtrace": out}


def _sample_linux(pid: int, secs: int) -> dict[str, Any]:
    if shutil.which("eu-stack"):
        cmd, tool = ["eu-stack", "-p", str(pid)], "eu-stack"
    elif shutil.which("gdb"):
        cmd = ["gdb", "-batch", "-p", str(pid),
               "-ex", "thread apply all bt"]
        tool = "gdb"
    else:
        return {"available": False,
                "reason": "no sampler available (install elfutils' "
                          "eu-stack, or gdb)"}
    result = _run(cmd, timeout=secs + 15.0)
    if result is None:
        return {"available": False, "reason": f"{tool} failed or timed out"}
    rc, out, err = result
    out = out.strip()
    if rc != 0 and not out:
        return {"available": False, "reason": (err.strip() or f"{tool} exited {rc}")}
    return {"available": True, "tool": tool, "backtrace": out}


# ---------------------------------------------------------------------------
# Reading samples

_THREAD_RE = re.compile(r"^    (\d+) Thread_(.*)")
_NODE_RE = re.compile(r"^    ([+ !:|]*)(\d+) (.+?)  \(in ([^)]+)\)")
_FRAME_RE = re.compile(r"^#\d+\s+(?:0x[0-9a-fA-F]+\s+)?(?:in )?(?!0x)([\w.@$]+)")


def main_thread(text: str) -> tuple[int, list[tuple[int, int, str, str]]]:
    """The main thread's call tree in the output of macOS's ``sample``.

    Returns (samples, nodes); a node is (depth, count, function, image),
    in the pre-order of the output.
    """
    total, nodes, inside = 0, [], False
    for line in text.splitlines():
        thread = _THREAD_RE.match(line)
        if thread:
            # "Main Thread" when it served several dispatch queues.
            inside = "main-thread" in line or ": Main Thread " in line
            if inside:
                total = int(thread[1])
        elif line.startswith("Total number"):
            break
        elif inside and (node := _NODE_RE.match(line)):
            nodes.append((len(node[1]), int(node[2]), node[3], node[4]))
    return total, nodes


def inclusive(nodes: list[tuple[int, int, str, str]],
              ) -> list[tuple[str, str, int]]:
    """(function, image, samples) with everything it called, most first.

    A recursive function counts once per stack.
    """
    counts: dict[tuple[str, str], int] = {}
    stack: list[tuple[int, tuple[str, str]]] = []
    for depth, count, name, image in nodes:
        while stack and stack[-1][0] >= depth:
            stack.pop()
        key = (name, image)
        if all(key != outer for _, outer in stack):
            counts[key] = counts.get(key, 0) + count
        stack.append((depth, key))
    return sorted(((*key, n) for key, n in counts.items()),
                  key=lambda row: -row[2])


def main_stack(sample: dict[str, Any]) -> list[tuple[str, str]]:
    """The main thread's (busiest) stack as (function, image), outermost
    first; only ``sample`` tells the image."""
    text = sample.get("backtrace") or ""
    if sample.get("tool") != "sample":
        if sample.get("tool") == "gdb":  # the main thread comes last
            text = text[max(0, text.rfind("\nThread 1 ")):]
        names: list[tuple[str, str]] = []
        for line in text.splitlines():
            frame = _FRAME_RE.match(line)
            if frame and line.startswith("#0") and names:
                break
            if frame:
                names.append((frame[1], ""))
        return names[::-1]
    nodes = main_thread(text)[1]
    path, lo, hi = [], 0, len(nodes)
    while lo < hi:
        siblings = [i for i in range(lo, hi) if nodes[i][0] == nodes[lo][0]]
        best = max(siblings, key=lambda i: nodes[i][1])
        path.append(nodes[best][2:])
        hi = next((i for i in siblings if i > best), hi)
        lo = best + 1
    return path


def emacs_frames(stack: list[tuple[str, str]]) -> list[str]:
    """STACK's function names without the system's frames at its inner end."""
    own = next((image for name, image in stack if name == "main"), "")
    last = max((i for i, (_, image) in enumerate(stack) if image == own),
               default=len(stack) - 1)
    return [name for name, _ in stack[:last + 1]]


def blocked_in(stack: list[tuple[str, str]]) -> str:
    """What an Emacs with this main-thread STACK is doing, in words."""
    names = [name for name, _ in stack]
    if "call_debugger" in names:
        return "it is in the Lisp debugger"
    if any("runModal" in name for name in names):
        return "it shows a native dialog"
    if "read_minibuf" in names or "Fread_from_minibuffer" in names:
        return "it waits at a minibuffer prompt"
    return "it is busy or blocked"
