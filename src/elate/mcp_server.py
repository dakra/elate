"""MCP stdio server: a thin adapter over the elate session layer.

Every tool returns structured JSON as text content with an "ok" flag.
Error responses ({"ok": false, ...}) embed a compact state snapshot
(window layout, prompt, echo area, screen tail) whenever a session is
available, so the model can see *why* something failed in the same
round-trip.

Tool invocations are transcript-logged into the session's JSONL exactly
like CLI commands, tagged with via="mcp".
"""

from __future__ import annotations

import base64
import contextlib
import functools
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path
from typing import Annotated, Any, Literal

import anyio.to_thread
from mcp.server.fastmcp import FastMCP, Image
from mcp.types import ToolAnnotations
from pydantic import Field

from . import session as S
from .errors import (
    ElateError,
    EvalTimeout,
    RpcError,
    SessionNotFound,
    TransportError,
    WaitTimeout,
)

INSTRUCTIONS = """\
elate spawns disposable, sandboxed Emacs sessions (fresh fake $HOME,
generated init) and lets you drive them like a user would: send keys,
click the mouse, evaluate elisp, observe the rendered screen and the
editor state. Use it to test-drive Emacs packages interactively.

Sessions are TTY (default; tmux-hosted terminal Emacs, text screenshots,
raw-keys escape hatch) or GUI (windowed Emacs; PNG screenshots via
elate_screenshot; no raw channel -- keys/type/mouse go through the
semantic channel).

Workflow: elate_start -> act (elate_keys / elate_type / elate_mouse /
elate_eval) -> elate_wait for the effect -> elate_state to see the full
scene. Prefer elate_wait over polling; prefer elate_state over piecing
together buffer/echo/messages calls. All responses are JSON; responses
with "ok": false carry an "error" and usually a "state" snapshot
explaining the situation.

For repeatable/deterministic checks, prefer a scenario over the
imperative loop: elate_run_script runs a whole JSON scenario (session +
ordered steps + assertions) in one call -- fresh sandbox, pass/fail,
exit-coded -- and is what you commit to a project's CI. Bootstrap one
from a session you drove by hand with the CLI's `export-script`, and run
it across Emacs versions with the CLI's `matrix`. The act->wait->observe
tools above are for exploration; the scenario is the asset.

Sessions persist across MCP reconnects; always elate_stop sessions you
started when you are done (GUI sessions own a visible desktop window).
Clean up stopped ones with elate_purge so heavy parallel runs stay
readable.
"""

server = FastMCP("elate", instructions=INSTRUCTIONS)

_SIZE_RE = re.compile(r"^(\d+)x(\d+)$")

# Annotation shorthands. Everything is local (openWorldHint=False).
_READONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
_MUTATING = ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                            openWorldHint=False)


def _threaded(fn):
    """Run a sync tool body in a worker thread (anyio.to_thread).

    FastMCP calls plain sync tools on the event loop thread, which would
    freeze the whole server (pings included) for the duration of e.g. an
    elate_wait. The wrapper keeps the sync signature visible to FastMCP's
    schema generation (functools.wraps -> __wrapped__) while the actual
    body runs off-loop. abandon_on_cancel lets a cancelled request (or a
    client disconnect) return immediately instead of zombie-ing the server
    until an in-flight wait's deadline; the abandoned worker thread is a
    daemon and dies with the process.
    """
    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        return await anyio.to_thread.run_sync(
            functools.partial(fn, *args, **kwargs), abandon_on_cancel=True
        )
    return wrapper


def _json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _ok(payload: dict[str, Any]) -> str:
    return _json({"ok": True, **payload})


def _fail(exc: Exception, sess: S.Session | None = None) -> str:
    """Structured error; embeds a compact state snapshot when possible.

    Every exception -- not just ElateError -- is converted to the
    {"ok": false, ...} shape so the model always gets the documented
    contract; unexpected ones additionally log their traceback to stderr.
    """
    if isinstance(exc, ElateError):
        message = str(exc)
    else:
        traceback.print_exc(file=sys.stderr)
        message = f"{type(exc).__name__}: {exc}"
    payload: dict[str, Any] = {"ok": False, "error": message}
    if isinstance(exc, RpcError) and exc.backtrace:
        payload["backtrace"] = exc.backtrace
    if isinstance(exc, EvalTimeout) and getattr(exc, "sample", None):
        payload["sample"] = exc.sample
    reason = getattr(exc, "reason", None)
    if reason is not None:  # ScreenshotError, XdndError: machine-readable
        payload["reason"] = reason
    # State dumps are {"state": ..., "screen_tail": ...}; spread them so
    # "state" in the error payload is the actual snapshot (not state.state).
    if isinstance(exc, WaitTimeout):
        payload.update(exc.state)
        if "state_error" in payload and sess is not None and sess.is_alive():
            payload["error"] = f"{message} -- {S.stuck_hint(sess)}"
    elif isinstance(exc, SessionNotFound):
        payload["known_sessions"] = [s["name"] for s in S.list_sessions()]
    elif sess is not None:
        try:
            payload.update(S.state_dump(sess))
        except Exception:  # diagnostics must never mask the real error
            pass
        if isinstance(exc, EvalTimeout) and "state_error" in payload:
            payload["error"] = f"{message} -- {S.stuck_hint(sess)}"
    return _json(payload)


_THEN = (
    "Then wait until Emacs has handled the input (it is idle or waits at a "
    "prompt) and return what it shows under 'then', saving an elate_wait and "
    "an elate_state call: selected buffer and point, windows, prompt, echo "
    "area. 'state': just that; 'screen': plus the screen (GUI: the windows' "
    "visible text); 'buffer' or 'buffer=NAME': plus the text of the selected "
    "or the named buffer. It does not wait for output of a subprocess.")


def _then(sess: S.Session, result: dict[str, Any], then: str | None,
          sent: float, raw: bool = False, timeout: float = 10.0) -> str:
    """The reply of an input tool: RESULT, plus what THEN asks for."""
    if then:
        result = {**result, "then": S.observe(sess, then, sent, raw=raw,
                                              timeout=timeout, via="mcp")}
    return _ok(result)


def _load(session: str, require_alive: bool = True) -> S.Session:
    # Opportunistic TTL sweep (throttled, never raises; only sessions
    # started with a ttl). The targeted session is exempt so it cannot
    # vanish between two of its own tool calls.
    S.maybe_reap_expired(exclude=session)
    sess = S.load_session(session)
    if require_alive:
        sess.require_alive()
    return sess


# ---------------------------------------------------------------------------
# Lifecycle

@server.tool(annotations=ToolAnnotations(readOnlyHint=False,
                                         destructiveHint=False,
                                         openWorldHint=False))
@_threaded
def elate_start(
    name: Annotated[str, Field(description=(
        "Session name (letters, digits, . _ -). Used as the 'session' "
        "argument of every other tool."))],
    ui: Annotated[Literal["tty", "gui"], Field(description=(
        "Session UI. 'tty' (default): tmux-hosted terminal Emacs -- text "
        "screenshots, raw-keys escape hatch, works everywhere. 'gui': a "
        "windowed Emacs on the desktop -- PNG screenshots (elate_screenshot "
        "returns an image), real GUI rendering; input must go through the "
        "semantic channel (no delivery='raw')."))] = "tty",
    headless: Annotated[bool, Field(description=(
        "GUI only: run under a private Xvfb display (Linux/CI). Not "
        "available on macOS."))] = False,
    monitor: Annotated[str | None, Field(description=(
        "GUI only: open the frame on this monitor -- an index ('0' = first) "
        "or a name (exact, else a unique substring). elate_info lists the "
        "monitors under screen.monitors."))] = None,
    position: Annotated[list[int] | None, Field(
        min_length=2, max_length=2, description=(
            "GUI only: [x, y] pixels from the top-left of the monitor's "
            "work area."))] = None,
    background: Annotated[bool | None, Field(description=(
        "GUI only (macOS): give the focus back to the app that had it once "
        "the frame is up. Default: on when $ELATE_GUI_BACKGROUND is "
        "set."))] = None,
    emacs_path: Annotated[str | None, Field(description=(
        "Emacs binary to use (default: 'emacs' on PATH). Use for version-"
        "matrix testing."))] = None,
    config: Annotated[Literal["minimal", "bare", "init-file", "clean-install"],
                      Field(description=(
        "Sandbox config: 'minimal' (default; no startup screen, "
        "debug-on-error, deterministic test settings), 'bare' (emacs -Q "
        "plus the agent only), 'init-file' (load init_file), "
        "'clean-install' (minimal defaults, then INSTALL the load_paths "
        "package(s) for real via package-install-file into a "
        "sandbox-local package-user-dir -- verifies autoload cookies, "
        "Package-Requires, and byte-compilation of the installed copy, "
        "which load-path injection cannot; the sandbox has no package "
        "archives, so a dependency that is not built in fails with a clear "
        "init_error naming it; the response's 'installed' field reports "
        "name/version/install dir/compile warnings)."))] = "minimal",
    init_file: Annotated[str | None, Field(description=(
        "Path to a user init file; implies config='init-file', and is a "
        "loud error combined with config='bare'/'clean-install'. Still "
        "sandboxed (fake $HOME)."))] = None,
    load_paths: Annotated[list[str] | None, Field(description=(
        "Files/directories to put on load-path at startup; .el files are "
        "also loaded. Point this at the package under test. With "
        "config='clean-install' these are the install targets instead "
        "(.el file, package tar, or package directory) and at least one "
        "is required."))] = None,
    requires: Annotated[list[str] | None, Field(description=(
        "Features to (require 'FEATURE) at startup, after load_paths has "
        "wired load-path -- the shorthand for the usual follow-up "
        "\"(require 'x)\" eval_form."))] = None,
    eval_forms: Annotated[list[str] | None, Field(description=(
        "Elisp forms evaluated at startup, inside the generated init -- so "
        "they run BEFORE emacs-startup-hook fires (set vars a package's "
        "auto-launch hook reads here). Order: init_file -> load_paths -> "
        "requires -> eval_files -> profiles -> eval_forms (so eval_forms "
        "can override a profile). Errors are caught as init_error instead "
        "of killing the session."))] = None,
    eval_files: Annotated[list[str] | None, Field(description=(
        "Elisp files loaded at startup (before emacs-startup-hook), like a "
        "reusable eval_forms with no load-path side effects -- put a shared "
        "setup snippet in a file instead of re-pasting it into every "
        "session."))] = None,
    profiles: Annotated[list[str] | None, Field(description=(
        "Named startup snippets resolved from "
        "$XDG_CONFIG_HOME/elate/profiles/NAME.el (a value with a '/' or "
        "ending in '.el' is a literal path); loaded like eval_files. For "
        "reusing the same setup across many sessions."))] = None,
    home_seed: Annotated[str | None, Field(description=(
        "Copy this fixture directory tree into the sandbox's fake $HOME "
        "before Emacs launches, so rc files (.bashrc/.zshrc/.config/...) "
        "are in place before any subprocess the session spawns -- the way "
        "to test shell integration while keeping the sandbox isolated."))]
        = None,
    env: Annotated[dict[str, str] | None, Field(description=(
        "Extra environment variables for the Emacs process and the "
        "subprocesses it spawns (e.g. {\"SHELL\": \"/bin/zsh\"}). Cannot "
        "override the sandbox's HOME/XDG_* isolation vars."))] = None,
    size: Annotated[str, Field(description=(
        "Terminal size as COLSxROWS, e.g. '120x36'."))] = "120x36",
    replace: Annotated[bool, Field(description=(
        "If a session of this name is already running, stop and recreate it "
        "(dead/stopped sessions of that name are always replaced). Without "
        "this, starting over a live session is an error."))] = False,
    owner: Annotated[str | None, Field(description=(
        "Tag the session with an owner (e.g. an agent id). elate_list and "
        "elate_purge can then select by owner, so concurrent agents manage "
        "only their own sessions."))] = None,
    ttl: Annotated[float | None, Field(ge=30, description=(
        "Idle time-to-live in seconds (minimum 30): once the session has "
        "seen no commands for this long, an opportunistic sweep run by any "
        "later elate command stops AND purges it -- so sessions leaked by "
        "a crashed agent clean themselves up. Omit for no deadline."))]
        = None,
    allow_init_error: Annotated[bool, Field(description=(
        "Return ok even when startup code signals. By default a startup "
        "error makes the call fail (ok: false, error, init_error) with the "
        "session left running for inspection -- elate_stop it."))] = False,
) -> str:
    """Start a new sandboxed Emacs session (TTY or GUI).

    Creates a throwaway sandbox (fake $HOME, generated init, private
    emacsclient socket), boots Emacs inside it (tmux-hosted -nw for
    ui='tty'; a desktop window for ui='gui'), and waits for the in-Emacs
    agent to answer. Returns session info incl. emacs_version and the
    sandbox path. If startup elisp signalled an error the call fails
    (ok: false) with the error in "init_error"; the session keeps running
    for inspection (allow_init_error accepts it). Fails if a session of
    that name is already running. After starting, drive
    it with elate_keys/elate_type/elate_mouse/elate_eval, observe with
    elate_state (or elate_screenshot for pixels), and elate_stop it when
    done. 'size' is COLSxROWS characters for both UIs (the GUI frame is
    measured in characters too). "visibility_warning" says that nothing
    the GUI frame draws reaches a screen; a window manager may still move
    the frame later, so check elate_info before measuring animations.
    """
    try:
        m = _SIZE_RE.match(size)
        if not m:
            raise ElateError(f"size must be COLSxROWS, got {size!r}")
        sess = S.start_session(
            name,
            emacs=emacs_path,
            config=config,
            init_file=init_file,
            loads=load_paths or [],
            requires=requires or [],
            evals=eval_forms or [],
            eval_files=eval_files or [],
            profiles=profiles or [],
            home_seed=home_seed,
            env=env or None,
            cols=int(m.group(1)),
            rows=int(m.group(2)),
            ui=ui,
            headless=headless,
            monitor=monitor,
            position=tuple(position) if position else None,
            background=background,
            replace=replace,
            owner=owner,
            ttl=ttl,
        )
        sess.log("mcp-start", name=name, via="mcp")
        # First: it gives a window manager a moment to place the frame before
        # session_info checks whether the frame is visible.
        wm_warning = S.gui_wm_warning(sess)
        info = S.session_info(sess.name)
        # Transient GTK/dbus helpers spawned during GUI startup read as
        # "orphans" seconds after launch; elate_info/elate_list still
        # track real leaks later. Mirrors cmd_start.
        info.pop("orphans", None)
        if wm_warning:
            info["wm_warning"] = wm_warning
        if info.get("init_error") and not allow_init_error:
            return _json({"ok": False,
                          "error": S.init_error_failure(sess, info["init_error"]),
                          **info})
        return _ok(info)
    except Exception as exc:
        return _fail(exc)


@server.tool(annotations=ToolAnnotations(readOnlyHint=False,
                                         destructiveHint=True,
                                         idempotentHint=True,
                                         openWorldHint=False))
@_threaded
def elate_stop(
    session: Annotated[str, Field(description="Session name to stop.")],
    purge: Annotated[bool, Field(description=(
        "Also delete the sandbox (transcript, logs, scratch) once stopped "
        "-- elate_stop + elate_purge in one call, for a session nobody "
        "will look at again."))] = False,
) -> str:
    """Stop a session: kill its Emacs (and, for TTY sessions, the tmux
    server hosting it); keep the sandbox unless purge is set.

    The transcript and logs stay on disk (path was in elate_start's
    response) unless purge is true. Safe to call on an already-dead
    session. Always stop the sessions you started.
    """
    try:
        return _ok(S.stop_session(session, via="mcp", purge=purge))
    except Exception as exc:
        return _fail(exc)


@server.tool(annotations=ToolAnnotations(readOnlyHint=False,
                                         destructiveHint=False,
                                         openWorldHint=False))
@_threaded
def elate_interrupt(
    session: Annotated[str, Field(description="Session name to interrupt.")],
    signal: Annotated[Literal["auto", "usr2", "int"], Field(description=(
        "GUI only: 'auto' (default) breaks the running code into the Lisp "
        "debugger with SIGUSR2, then unwinds it back to top level once the "
        "semantic channel answers -- the C-g-like recovery (result carries "
        "recovered/depth_after). 'usr2' only enters the debugger, so "
        "elate_debug can show where it was stuck. 'int' sends SIGINT, "
        "which TERMINATES a GUI-only Emacs (no tty frame = quit request, "
        "not C-g) -- a deliberate shutdown, never a recovery. Ignored for "
        "TTY sessions, which always get raw C-g first."))]
        = "auto",
) -> str:
    """Unblock a wedged-but-alive session without killing it.

    The recovery for a session that stopped answering the semantic channel
    (elate_info reports busy) -- e.g. Emacs stuck on a slow synchronous
    call. TTY: raw C-g over tmux (works even when the semantic channel is
    blocked), then SIGUSR2 if Emacs still does not answer (C-g cannot quit
    a timer). GUI (no raw channel): signal Emacs. "recovered" says whether
    Emacs answers afterwards. Prefer this over
    elate_stop when you want to keep the session's accumulated state; for a
    form you already know is slow, raise elate_eval's timeout instead.
    """
    try:
        return _ok(S.interrupt_session(session, sig=signal, via="mcp"))
    except Exception as exc:
        return _fail(exc)


@server.tool(annotations=ToolAnnotations(readOnlyHint=False,
                                         destructiveHint=False,
                                         idempotentHint=True,
                                         openWorldHint=False))
@_threaded
def elate_debug(
    session: Annotated[str, Field(description="Session name.")],
    action: Annotated[Literal["show", "abort"], Field(description=(
        "'show' (default): return the *Backtrace* text plus "
        "recursion-depth / in-debugger, touching nothing. 'abort': throw "
        "back to top level, ending the debugger and restoring the window "
        "layout it saved on entry; the session and its state survive."))]
        = "show",
    timeout: Annotated[float, Field(gt=0, le=120, description=(
        "Seconds before the call is declared blocked (0 < timeout <= "
        "120)."))] = 15.0,
) -> str:
    """Inspect or unwind the Lisp debugger / a recursive edit.

    When code under test signals an error and *Backtrace* pops up, the
    session sits in a recursive edit: it answers the semantic channel and
    looks idle, but every key and eval lands inside the debugger
    (elate_wait condition='idle' refuses to succeed there and points
    here; elate_state reports recursion-depth / in-debugger). 'abort'
    reports depth-after: 0 confirms Emacs is back at top level. This
    complements elate_interrupt, which is for a busy Emacs that is NOT
    answering the semantic channel.
    """
    sess = None
    try:
        sess = _load(session)
        return _ok(S.debug_session(sess, action, timeout=timeout, via="mcp"))
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=ToolAnnotations(readOnlyHint=False,
                                         destructiveHint=True,
                                         idempotentHint=True,
                                         openWorldHint=False))
@_threaded
def elate_purge(
    names: Annotated[list[str] | None, Field(description=(
        "Sessions to purge -- each must be stopped/dead. Naming a running "
        "session is an error."))] = None,
    all_sessions: Annotated[bool, Field(description=(
        "Purge every session that is not running (running ones are skipped "
        "and reported). Use instead of names to clean up everything."))]
        = False,
    stopped_older_than: Annotated[float | None, Field(ge=0, description=(
        "Only purge sessions inert at least this many seconds (by their "
        "idle_for); fresher ones are kept and reported under skipped_recent. "
        "Lets a heavy parallel run GC stale sandboxes without removing "
        "just-stopped ones. Alone it is a selector: every session inert at "
        "least this long is purged."))] = None,
    name_glob: Annotated[str | None, Field(description=(
        "Purge sessions whose name matches this glob (e.g. 'run-*') -- a "
        "bulk selector like all_sessions; running matches are skipped. "
        "Cannot combine with explicit names."))] = None,
    name_prefix: Annotated[str | None, Field(description=(
        "Purge sessions whose name starts with this prefix (e.g. 'run-') -- "
        "a bulk selector. Cannot combine with explicit names."))] = None,
    owner: Annotated[str | None, Field(description=(
        "Purge sessions started with this owner tag -- a bulk selector; "
        "combines with the other filters. Cannot combine with explicit "
        "names."))] = None,
    mine: Annotated[bool, Field(description=(
        "Same as owner set to this agent's default owner tag ($ELATE_OWNER, "
        "else derived from the Claude Code session) -- the tag sessions "
        "get when started without an owner."))] = False,
) -> str:
    """Delete the sandboxes (transcripts included) of stopped/dead sessions.

    The supported cleanup for sessions you elate_stop'd: stopped sandboxes
    are inert but pile up in elate_list otherwise. A running session is
    NEVER purged -- naming one is an error; with all_sessions it is skipped
    and reported. Leftover processes of dead sessions are cleaned up first;
    only directories directly under the sessions root are removed (a
    symlinked session dir is unlinked, not followed). Returns purged /
    skipped_running / skipped_recent / freed_bytes. Pass names,
    all_sessions, a bulk selector, or stopped_older_than alone;
    stopped_older_than also narrows any of the others.
    """
    try:
        names = names or []
        if mine:
            if owner is not None:
                raise ElateError("mine and owner are mutually exclusive")
            owner = S.default_owner()
            if owner is None:
                raise ElateError(
                    "mine needs a default owner: set $ELATE_OWNER (or run "
                    "under Claude Code), or pass owner")
        if (not names and not all_sessions and not name_glob
                and not name_prefix and not owner
                and stopped_older_than is None):
            raise ElateError(
                "elate_purge needs names, all_sessions=true, name_glob, "
                "name_prefix, owner, or stopped_older_than")
        return _ok(S.purge_sessions(names, all_sessions=all_sessions,
                                    stopped_older_than=stopped_older_than,
                                    name_glob=name_glob, name_prefix=name_prefix,
                                    owner=owner))
    except Exception as exc:
        return _fail(exc)


@server.tool(annotations=_READONLY)
@_threaded
def elate_list(
    status: Annotated[Literal["running", "stopped", "all"] | None, Field(
        description="running, stopped (stopped, dead and corrupt ones), or "
        "all. Default: all but cleanly stopped ones, whose number is in "
        "`stopped`.")] = None,
) -> str:
    """List known elate sessions with status (running/dead/stopped).

    Sessions survive MCP reconnects -- use this to rediscover a session
    you started earlier, or to find leftovers to elate_stop. Summary
    fields only; elate_info has the full details (incl. init_error).
    """
    try:
        return _ok(S.select_status(S.list_sessions(), status))
    except Exception as exc:
        return _fail(exc)


@server.tool(annotations=_READONLY)
@_threaded
def elate_info(
    session: Annotated[str, Field(description="Session name.")],
) -> str:
    """Full details for one session, alive or not.

    Returns status, pid, emacs binary + version, config mode, terminal
    size, sandbox path, tmux socket, uptime, and init_error (an error
    signalled by startup elisp -- re-check it after a reconnect, it is
    otherwise only reported in the elate_start response). A GUI session
    also has screen (monitor, scale factor, on_screen: the fraction of the
    frame that lies on a monitor) and, when nothing it draws reaches a
    screen, visibility_warning. Works on dead and stopped sessions too.
    """
    try:
        return _ok(S.session_info(session))
    except Exception as exc:
        return _fail(exc)


@server.tool(annotations=_READONLY)
@_threaded
def elate_ps(
    session: Annotated[str, Field(description="Session name.")],
) -> str:
    """The session's process tree: Emacs, then every process it started.

    Found by parent pid and by the session's environment marker
    ($ELATE_SCRATCH), so daemonized children and survivors of a crashed
    Emacs appear too (flagged detached). These are exactly the processes
    elate_stop kills if they outlive Emacs -- a process not listed here is
    not the session's, even if its name matches. Works on stopped
    sessions (lists leftovers).
    """
    try:
        return _ok(S.session_ps(session))
    except Exception as exc:
        return _fail(exc)


# Not _READONLY: kind='scratch' creates the directory on first use.
@server.tool(annotations=ToolAnnotations(readOnlyHint=False,
                                         destructiveHint=False,
                                         idempotentHint=True,
                                         openWorldHint=False))
@_threaded
def elate_path(
    session: Annotated[str, Field(description="Session name.")],
    kind: Annotated[Literal["scratch", "dir", "home", "log"],
                    Field(description=(
        "Which path: 'scratch' (default) the session's private scratch "
        "directory, created on demand -- the collision-free home for "
        "setup files and artifacts when several agents run concurrently "
        "(in-session elisp sees it as $ELATE_SCRATCH); 'dir' the sandbox "
        "root; 'home' the sandbox's fake $HOME; 'log' the Emacs "
        "stderr/GUI log directory."))] = "scratch",
) -> str:
    """One on-disk path of the session, the private scratch dir by default.

    Write per-session setup files and artifacts under the scratch path
    instead of a shared temp directory -- concurrent sessions never
    collide there, and the files are purged with the sandbox. Works for
    stopped sessions too.
    """
    try:
        sess = S.load_session(session)
        if kind == "scratch":
            path = sess.scratch_dir()
        elif kind == "dir":
            path = sess.dir
        else:
            path = sess.dir / kind
        return _ok({"name": sess.name, "kind": kind, "path": str(path)})
    except Exception as exc:
        return _fail(exc)


# ---------------------------------------------------------------------------
# Input

@server.tool(annotations=_MUTATING)
@_threaded
def elate_keys(
    session: Annotated[str, Field(description="Session name.")],
    keys: Annotated[str, Field(description=(
        "Key sequence in Emacs kbd notation, e.g. 'C-x C-f', "
        "'M-x my-mode RET', 'a b RET', 'SPC', '<down>'."))],
    delivery: Annotated[Literal["semantic", "events", "raw"], Field(description=(
        "How to deliver the keys. 'semantic' (default): execute-kbd-macro "
        "inside Emacs -- synchronous and precise. It runs through the command "
        "loop, so the keys obey active keymaps (in evil normal state plain "
        "letters are commands, not text), a sequence that ends at an open "
        "prompt fails and cancels the prompt, and a command "
        "that rings the bell aborts the whole sequence (the error names the "
        "culprit). 'events': queue on unread-command-events -- asynchronous; "
        "USE THIS to open a minibuffer prompt and leave it open, or to "
        "deliver past a command that rings the bell (events is not a macro, "
        "so a bell merely beeps). 'raw': real terminal bytes via tmux -- the "
        "escape hatch that works even when Emacs is busy/wedged (e.g. send "
        "'C-g' raw to unblock); cannot encode every chord (e.g. C-%), and is "
        "TTY-only (GUI sessions have no raw channel)."))] = "semantic",
    timeout: Annotated[float, Field(gt=0, le=120, description=(
        "Seconds before a semantic delivery is declared blocked "
        "(0 < timeout <= 120)."))] = 15.0,
    then: Annotated[str | None, Field(description=_THEN)] = None,
) -> str:
    """Send a key sequence to the session.

    Pass then='state' to see the effect in the same call. Otherwise
    elate_wait (condition='prompt' if you opened one, else 'idle') and then
    elate_state to observe it. If a semantic
    delivery times out, the keys probably left Emacs reading input --
    retry with delivery='events' or 'raw'.

    Keys run through the command loop and obey the focused buffer's
    keymaps, so a buffer that intercepts keys (a terminal emulator in char
    mode, special-mode buffers) can swallow one and your intended command
    never runs. The result's `command` field is what the sequence resolves
    to in the focused buffer (null for an unbound key or a multi-command
    sequence) -- check it to catch a swallowed key. Use elate_eval to run a
    command regardless of bindings.
    """
    sess = None
    try:
        sess = _load(session)
        if then:
            S.parse_then(then)  # reject a bad value before sending anything
        sess.log("keys", keys=keys, channel="raw" if delivery == "raw" else "semantic",
                 method="events" if delivery == "events" else "macro", via="mcp")
        sent = time.monotonic()
        if delivery == "raw":
            sess.raw().send_kbd(keys)
            return _then(sess, {"keys": keys, "channel": "raw"}, then, sent,
                         raw=True, timeout=timeout)
        method = "events" if delivery == "events" else "macro"
        data = sess.semantic().rpc("keys", keys, method, timeout=timeout)
        return _then(sess, {"keys": keys, "channel": "semantic", **data},
                     then, sent, timeout=timeout)
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_MUTATING)
@_threaded
def elate_type(
    session: Annotated[str, Field(description="Session name.")],
    text: Annotated[str, Field(description=(
        "Literal text to type -- no kbd parsing, every character is sent "
        "as-is. Avoid ESC and other control characters: ESC acts as Meta "
        "and an undefined escape sequence can drop the session into the "
        "elisp debugger (use elate_keys for chords/named keys). Newlines "
        "press RET, so auto-indent and minibuffer submission happen as "
        f"if typed. GUI sessions accept at most {S.GUI_TYPE_LIMIT} "
        "characters: GUI typing is per-character through the command "
        "loop, so large text means a long-busy session -- use elate_eval "
        "with insert for bulk text."))],
    then: Annotated[str | None, Field(description=_THEN)] = None,
) -> str:
    """Type literal text into the session as if at the keyboard.

    TTY sessions: raw terminal bytes via tmux (works even when Emacs is
    wedged). GUI sessions: queued on unread-command-events through the
    semantic channel -- same typing semantics, but needs a responsive
    Emacs, is delivered in chunks (each waited on, keeping the session
    observable), and is capped because per-character command-loop
    delivery makes large text slow. Use for filling in prompts or
    buffers with arbitrary text (including text that would be awkward
    in kbd notation). For key chords or named keys use elate_keys. For
    bulk text setup, an elate_eval insert is faster and does not go
    through the command loop.
    """
    sess = None
    try:
        sess = _load(session)
        if then:
            S.parse_then(then)
        sess.log("type", text=text, via="mcp",
                 channel="raw" if sess.ui == "tty" else "events")
        sent = time.monotonic()
        result = S.deliver_type(sess, text)
        return _then(sess, result, then, sent, raw=result["channel"] == "raw")
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_MUTATING)
@_threaded
def elate_send_process(
    session: Annotated[str, Field(description="Session name.")],
    buffer: Annotated[str | None, Field(description=(
        "Buffer whose subprocess to target. Default: the current (selected "
        "window's) buffer. The buffer must have exactly ONE live process -- "
        "none or several is an error naming the candidates (never a silent "
        "pick); disambiguate with process."))] = None,
    text: Annotated[str | None, Field(description=(
        "Literal text to send to the process (e.g. a shell command plus a "
        "trailing newline). Give exactly one of text/char/file."))] = None,
    char: Annotated[str | None, Field(description=(
        "An Emacs kbd string to send instead of literal text: 'C-c' sends "
        "^C (SIGINT to a shell's foreground job), 'RET' a newline, 'TAB' a "
        "tab."))] = None,
    file: Annotated[str | None, Field(description=(
        "Path whose contents to send (read inside Emacs, so it is not bound "
        "by the argv size limit -- use for large payloads)."))] = None,
    process: Annotated[str | None, Field(description=(
        "Target this process by name (get-process), for buffers with "
        "several processes; with buffer, the process must belong to that "
        "buffer."))] = None,
) -> str:
    """Send raw input to a buffer's subprocess (comint/REPL/shell/terminal).

    Writes straight to the process behind the buffer (process-send-string),
    bypassing the command loop. Unlike elate_keys/elate_type -- which drive
    Emacs -- this drives the *subprocess*: interrupt a job with char='C-c',
    feed a REPL, or seed shell input. Errors when the buffer has no live
    process, and when it has several (name one via process). Returns the
    process name, its command line, buffer, and bytes sent -- check the
    echoed process/command when input seems to vanish: a package can also
    write through its own channel (a raw fd), in which case call its send
    function via elate_eval instead.
    """
    sess = None
    try:
        given = [x for x in (text, char, file) if x is not None]
        if len(given) != 1:
            raise ElateError("elate_send_process needs exactly one of "
                             "text/char/file")
        sess = _load(session)
        chan = sess.semantic()
        if file is not None:
            data = chan.rpc("send-process-file", file, buffer, process)
            kind = "file"
        else:
            payload = char if char is not None else text
            b64 = base64.b64encode(payload.encode("utf-8")).decode("ascii")
            data = chan.rpc("send-process", buffer, b64, char is not None,
                            process)
            kind = "char" if char is not None else "text"
        sess.log("send-process", buffer=buffer, process=process, kind=kind,
                 via="mcp")
        return _ok(data)
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_MUTATING)
@_threaded
def elate_mouse(
    session: Annotated[str, Field(description="Session name.")],
    action: Annotated[Literal["click", "double", "drag", "wheel"], Field(
        description=(
            "'click'/'double': press the given button at the target. "
            "'drag': button down at the target, drag event to "
            "to_pos/to_line (selects a region with button 1). 'wheel': "
            "scroll 'count' notches in 'direction' over the target."))],
    button: Annotated[int, Field(ge=1, le=3, description=(
        "Mouse button: 1 (left; follows links/buttons via follow-link), "
        "2 (middle; push-button on widgets), 3 (right/context). Ignored "
        "for wheel."))] = 1,
    buffer: Annotated[str | None, Field(description=(
        "Target the window displaying this buffer (it must be visible "
        "in a window). Default: the selected window."))] = None,
    pos: Annotated[int | None, Field(ge=1, description=(
        "Buffer position to click (must be visible in the window; "
        "out-of-range values clamp to the buffer bounds). Default: the "
        "window's point."))] = None,
    line: Annotated[int | None, Field(ge=1, description=(
        "Buffer line (1-based, counted within the accessible/narrowed "
        "region; clamps to the last line) to click, alternative to "
        "pos."))] = None,
    col: Annotated[int | None, Field(ge=0, description=(
        "Column (0-based; clamps to end of line): with 'line', the "
        "buffer column; with a mode/header/tab line part, the character "
        "offset into that line."))] = None,
    part: Annotated[Literal[
        "text", "mode-line", "header-line", "tab-line", "left-fringe",
        "right-fringe", "left-margin", "right-margin", "outside"],
        Field(description=(
        "Window part to target. 'text' (default): buffer text. "
        "'mode-line' / 'header-line' / 'tab-line': hit at 'col' (default: "
        "the rightmost column whose construct has no keymap of its own, so "
        "the global binding applies: mouse-1 selects the window; the buffer "
        "name / coding system columns run their own maps). 'left-fringe' / "
        "'right-fringe' / 'left-margin' / 'right-margin': at the row of "
        "pos/line (default: point); fringes exist on GUI frames only. "
        "'outside': a frame posn off every window (what a drag that leaves "
        "the frame reports). Caveat: double-click on a real mode line is "
        "faithful Emacs and runs mouse-delete-other-windows -- your window "
        "layout will change."))] = "text",
    x: Annotated[int | None, Field(description=(
        "Pixel x relative to the window's text area (frame-relative with "
        "part='outside'; a cell on a TTY), with y; replaces "
        "pos/line/col."))] = None,
    y: Annotated[int | None, Field(description="Pixel y, with x.")] = None,
    dx: Annotated[int, Field(description=(
        "Pixel offset added to the resolved x (from the glyph's top-left "
        "for text targets)."))] = 0,
    dy: Annotated[int, Field(description=(
        "Pixel offset added to the resolved y, e.g. height-1 from "
        "elate_lines to hit the bottom of a tall row."))] = 0,
    to_buffer: Annotated[str | None, Field(description=(
        "For drag: end in the window showing this buffer (default: the "
        "start window)."))] = None,
    to_pos: Annotated[int | None, Field(ge=1, description=(
        "For drag: end buffer position."))] = None,
    to_line: Annotated[int | None, Field(ge=1, description=(
        "For drag: end line (with to_col)."))] = None,
    to_col: Annotated[int | None, Field(ge=0, description=(
        "For drag: end column."))] = None,
    to_part: Annotated[Literal[
        "text", "mode-line", "header-line", "tab-line", "left-fringe",
        "right-fringe", "left-margin", "right-margin", "outside"],
        Field(description="For drag: end window part (see part).")] = "text",
    to_x: Annotated[int | None, Field(description=(
        "For drag: end pixel x (see x), with to_y."))] = None,
    to_y: Annotated[int | None, Field(description=(
        "For drag: end pixel y, with to_x."))] = None,
    to_dx: Annotated[int, Field(description=(
        "For drag: pixel offset added to the end x."))] = 0,
    to_dy: Annotated[int, Field(description=(
        "For drag: pixel offset added to the end y."))] = 0,
    direction: Annotated[Literal["up", "down"], Field(description=(
        "For wheel: scroll direction ('down' moves text up)."))] = "down",
    count: Annotated[int, Field(ge=1, le=50, description=(
        "For wheel: number of wheel notches."))] = 1,
    steps: Annotated[int, Field(ge=0, le=200, description=(
        "For drag: emit this many mouse-movement events spread along the "
        "path between the down and the drag event, so the down binding's "
        "own tracking scope (a transient drag map, mouse-drag-track) sees "
        "them like real motion. Default 0: down + drag only."))] = 0,
    delivery: Annotated[Literal["macro", "events"], Field(description=(
        "'macro' (default): dispatch synchronously and return when the "
        "triggered command finished. 'events': queue on "
        "unread-command-events -- use when the triggered command itself "
        "reads input (menus, prompts)."))] = "macro",
    timeout: Annotated[float, Field(gt=0, le=120, description=(
        "Seconds before a synchronous dispatch is declared blocked."))] = 15.0,
    then: Annotated[str | None, Field(description=_THEN)] = None,
) -> str:
    """Synthesize a mouse interaction at a buffer position or window part.

    Works for both TTY and GUI sessions and needs no OS permissions: a
    real posn is built at the target inside Emacs and a complete event
    sequence (down + click, drag, or wheel) is dispatched through the
    command loop, so exactly the bindings a human click would trigger
    fire here (buttons, mouse-1 follow-link, mode-line maps, mwheel
    scrolling, region-by-drag). The target must be visible in a window.
    The result reports the resolved posn (buffer, area, pos, frame
    pixel x/y) and, for drag, the same under 'to'.
    Pass then='state' to see the effect in the same call. Caveat (config='bare' only): stock Emacs
    silently ignores a mouse-2 click within 0.35s of a wheel scroll
    (mouse-wheel-inhibit-click-time); the default 'minimal' config
    disables that for deterministic runs.
    """
    sess = None
    try:
        sess = _load(session)
        kwargs = dict(action=action, button=button, buffer=buffer, pos=pos,
                      line=line, col=col, part=part, x=x, y=y, dx=dx, dy=dy,
                      to_buffer=to_buffer, to_pos=to_pos, to_line=to_line,
                      to_col=to_col, to_part=to_part, to_x=to_x, to_y=to_y,
                      to_dx=to_dx, to_dy=to_dy, direction=direction,
                      count=count, steps=steps, delivery=delivery)
        if then:
            S.parse_then(then)
        sent = time.monotonic()
        sess.log("mouse", via="mcp", **kwargs)
        return _then(sess, S.mouse_event(sess, timeout=timeout, **kwargs),
                     then, sent, timeout=timeout)
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_MUTATING)
@_threaded
def elate_focus(
    session: Annotated[str, Field(description="Session name.")],
    direction: Annotated[Literal["in", "out"], Field(description=(
        "'in' injects a focus-in event, 'out' a focus-out event."))],
    frame: Annotated[str | None, Field(description=(
        "Target the frame with this name (its 'name' frame parameter). "
        "Default: the selected frame."))] = None,
    set_focus_state: Annotated[bool, Field(description=(
        "Also make (frame-focus-state) report the injected state. This is a "
        "NON-NATIVE shim (advice on frame-focus-state): an injected event "
        "cannot move the real C-owned focus state, though it always fires "
        "after-focus-change-function and sets the last-focus-update frame "
        "parameter. Enable only if the code under test reads "
        "(frame-focus-state)."))] = False,
    timeout: Annotated[float, Field(gt=0, le=120, description=(
        "Seconds before delivery/drain is declared blocked."))] = 15.0,
) -> str:
    """Inject a window-system focus-in/focus-out event.

    Runs handle-focus-in / handle-focus-out through special-event-map
    exactly as a real window-system focus change would -- firing
    after-focus-change-function and setting the last-focus-update frame
    parameter -- by queueing the (focus-in FRAME) / (focus-out FRAME) event
    on unread-command-events and draining it. Works for TTY and GUI
    sessions. Waits up to TIMEOUT for a running command to finish first.
    For an event ordered against clicks/keys, use elate_send_events. After
    it returns the event has fired; observe with elate_state.
    """
    sess = None
    try:
        sess = _load(session)
        sess.log("focus", via="mcp", direction=direction, frame=frame,
                 set_focus_state=set_focus_state)
        return _ok(S.focus_event(sess, direction, frame=frame,
                                 set_focus_state=set_focus_state,
                                 timeout=timeout))
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_MUTATING)
@_threaded
def elate_send_events(
    session: Annotated[str, Field(description="Session name.")],
    events: Annotated[list[str], Field(description=(
        "Ordered event tokens. Each is one of: 'focus-in' / 'focus-out'; a "
        "mouse event 'down-mouse-N' / 'mouse-N' / 'up-mouse-N' / "
        "'drag-mouse-N' / 'double-mouse-N' / 'wheel-up' / 'wheel-down' / "
        "'mouse-movement' (N=1..3) with an optional location '@LINE,COL' "
        "(1-based line, 0-based col) or '#POS' (1-based buffer position; "
        "default: the window's point) -- a drag-mouse-N starts at the "
        "latest down-mouse location, its own location is the drag end; or "
        "'key:KBD' for a key sequence, e.g. 'key:RET', 'key:C-x'. Examples: "
        "['focus-in', 'down-mouse-1@10,5', 'mouse-1@10,5']; a scripted drag "
        "path ['down-mouse-1@1,0', 'mouse-movement@2,4', "
        "'drag-mouse-1@3,8']."))],
    buffer: Annotated[str | None, Field(description=(
        "Target the window displaying this buffer for mouse events (it must "
        "be visible). Default: the selected window."))] = None,
    frame: Annotated[str | None, Field(description=(
        "Target frame for focus events. Default: the selected frame."))] = None,
    set_focus_state: Annotated[bool, Field(description=(
        "Also make (frame-focus-state) report injected focus (non-native "
        "shim; see elate_focus)."))] = False,
    timeout: Annotated[float, Field(gt=0, le=120, description=(
        "Seconds before delivery/drain of a batch is declared blocked."))] = 15.0,
) -> str:
    """Inject an ordered stream of focus/mouse/key events.

    The events drain through the real command loop in order, so a focus
    event's after-focus-change-function hooks run before a following click's
    command -- the ordering that distinguishes a click-to-refocus from a
    plain click. A focus event only fires at the head of a command-loop
    turn, so any focus events are delivered in separate, drained batches
    automatically; this makes any ordering faithful, including a mouse-down
    dispatched before a focus-in. Lower-level than elate_mouse: each mouse
    token is exactly one event (no implicit down+click pair). Works for TTY
    and GUI sessions; observe the effect afterwards with elate_state.
    """
    sess = None
    try:
        sess = _load(session)
        sess.log("send-events", via="mcp", events=events, buffer=buffer,
                 frame=frame, set_focus_state=set_focus_state)
        return _ok(S.send_events(sess, events, buffer=buffer, frame=frame,
                                 set_focus_state=set_focus_state,
                                 timeout=timeout))
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_MUTATING)
@_threaded
def elate_eval(
    session: Annotated[str, Field(description="Session name.")],
    form: Annotated[str | None, Field(description=(
        "Elisp source: one or more forms, evaluated as (progn ...). "
        "Exactly one of form / file must be given."))] = None,
    file: Annotated[str | None, Field(description=(
        "Path to a file of elisp source to evaluate instead of 'form' -- "
        "verbatim, no escaping concerns. One or more forms, evaluated as "
        "(progn ...) exactly like 'form'."))] = None,
    defun: Annotated[str | None, Field(description=(
        "With 'file': evaluate only this name's top-level definition (the "
        "last (def... NAME) form -- defun, defvar, defcustom, "
        "cl-defmethod, define-minor-mode, ... -- as under load), read by "
        "the Lisp reader "
        "and run under the file's lexical-binding cookie; nothing else in "
        "the file loads. 'value' is then {name, type, line, lexical}."))] = None,
    rev: Annotated[str | None, Field(description=(
        "With 'file': take the file's text from this git revision (git "
        "show REV:FILE) instead of the working tree. With 'defun', swaps "
        "in one definition as it was at REV; call again without 'rev' to "
        "restore the working-tree version. The result carries "
        "source_file/rev/defun."))] = None,
    buffer: Annotated[str | None, Field(description=(
        "Buffer (by name) to evaluate in. Default: the selected window's "
        "buffer, so current-buffer / point / line functions see what is on "
        "screen rather than an arbitrary RPC-time buffer."))] = None,
    timeout: Annotated[float, Field(gt=0, le=600, description=(
        "Hard timeout in seconds (0 < timeout <= 600). A blocking form is "
        "interrupted (or, if truly wedged, reported as busy)."))] = 15.0,
    backtrace: Annotated[bool, Field(description=(
        "On error, also return structured 'frames' (each: function name + "
        "printed args) alongside the rendered 'backtrace' string. Off by "
        "default to keep replies small."))] = False,
    on_timeout: Annotated[Literal["none", "sample"], Field(description=(
        "On timeout with Emacs still busy: 'sample' captures a thread "
        "backtrace of the wedged Emacs (macOS `sample`; Linux eu-stack/gdb) "
        "and attaches it to the error as 'sample'; 'none' (default) does "
        "not."))] = "none",
    json_result: Annotated[bool, Field(description=(
        "Serialize the elisp value to real JSON inside the session, so "
        "'value' is a queryable object rather than a printed sexp string. "
        "Plists/alists of atoms map cleanly (nil -> null, t -> true, "
        "symbols -> their names); a value with no faithful JSON shape "
        "(buffers, markers, circular structures) falls back to the printed "
        "string -- 'value-encoding' says which came back ('json' or "
        "'printed'), check it."))] = False,
) -> str:
    """Evaluate elisp in the session; the precision instrument.

    Returns the printed value (or, with json_result=true, the value as
    real JSON), the *Messages* delta it produced, and on failure "error"
    + a full "backtrace" plus a state snapshot (with backtrace=true, also
    structured "frames"). Values longer than 64 KiB come back with
    truncated=true and the full value-length -- narrow your form instead
    of re-fetching. The form runs in the live interactive Emacs (not
    batch), so UI side effects are real. If a form crashes the session,
    the response carries session_died=true plus the signal and
    crash_report path instead of an opaque transport error.
    """
    sess = None
    try:
        if (form is None) == (file is None):
            raise ElateError("pass exactly one of 'form' or 'file'")
        if file is None and (defun or rev):
            raise ElateError("'defun' and 'rev' need 'file'")
        sess = _load(session)
        meta: dict[str, Any] = {}
        if file is not None:
            form, meta = S.eval_source(sess, file, defun=defun, rev=rev)
        sess.log("eval", form=form, timeout=timeout, buffer=buffer, via="mcp",
                 **{k: v for k, v in meta.items() if v})
        data = sess.semantic().eval_form(form, timeout=timeout,
                                         backtrace=backtrace, buffer=buffer,
                                         json_result=json_result or bool(defun))
        data = {**data, **meta}
        sess.log("eval-result", **data)
        if data.get("error"):
            payload: dict[str, Any] = {"ok": False, **data}
            try:
                payload.update(S.state_dump(sess))
            except Exception:
                pass
            return _json(payload)
        return _ok(data)
    except EvalTimeout as exc:
        if on_timeout == "sample" and sess is not None and sess.is_busy():
            from . import diagnostics
            exc.sample = diagnostics.sample_process(sess.emacs_pid)
        return _fail(exc, sess)
    except TransportError as exc:
        # Socket gone mid-eval: usually the form crashed Emacs. Report the
        # death (signal + crash report) instead of the raw transport error.
        if sess is not None and S.died_during(sess):
            enrich = S.crash_enrichment(sess)
            sess.log("eval-died", **enrich, via="mcp")
            return _json({"ok": False, "session_died": True,
                          "error": S.death_message(enrich), **enrich})
        return _fail(exc, sess)
    except Exception as exc:
        return _fail(exc, sess)


# ---------------------------------------------------------------------------
# Testing & lint

@server.tool(annotations=_MUTATING)
@_threaded
def elate_test(
    session: Annotated[str, Field(description="Session name.")],
    selector: Annotated[str, Field(description=(
        "ERT selector: 't' (all tests, default), a test name, a name "
        "regexp (e.g. 'my-pkg-'), '(tag NAME)', '(not \"slow\")', "
        "':failed', ':new', or any compound selector."))] = "t",
    load_files: Annotated[list[str] | None, Field(description=(
        "Elisp test files to load (by path) before the run. Tests must "
        "be loaded -- via this, elate_start load_paths, or elate_eval -- "
        "before a selector can match them. A load error fails the call "
        "with a backtrace."))] = None,
    timeout: Annotated[float, Field(gt=0, le=600, description=(
        "In-Emacs timeout for the whole run in seconds (0 < timeout <= "
        "600). A test stuck in a timer-servicing wait is interrupted; "
        "the response then carries timed-out=true, the partial results, "
        "and the interrupted test (its name in 'interrupted', its entry "
        "in 'tests' with status 'aborted')."))] = 60.0,
) -> str:
    """Run ERT tests interactively inside the live session.

    Unlike batch ERT, tests run in the real interactive Emacs (live
    redisplay, real window/frame state, working minibuffer), so UI bugs
    that `emacs --batch' cannot see are caught. Results are structural
    (collected from ERT's result objects, never scraped from the *ert*
    buffer): counts (total/passed/failed/errors/skipped/unexpected,
    duration) plus per-test name, status, duration, captured *Messages*
    output, and -- for failures/errors -- the condition and a trimmed
    backtrace. Test failures are data, not tool errors: the response
    stays ok=true; check "unexpected" (and "timed-out") to judge the
    run. A test that signals quit (keyboard-quit, or a raw C-g hitting
    its body) is recorded with status "quit" and the run simply moves
    on -- no prompt, no hang. ok=false means infrastructure trouble
    (load error, dead session, hard timeout).
    """
    sess = None
    try:
        sess = _load(session)
        sess.log("test", selector=selector, load_files=load_files,
                 timeout=timeout, via="mcp")
        data = S.run_ert(sess, selector=selector,
                         load_files=load_files or [], timeout=timeout)
        sess.log("test-result", total=data.get("total"),
                 unexpected=data.get("unexpected"),
                 timed_out=data.get("timed-out"))
        return _ok(data)
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_MUTATING)
@_threaded
def elate_lint(
    session: Annotated[str, Field(description="Session name.")],
    files: Annotated[list[str], Field(description=(
        "Elisp files to lint, as paths (the agent reads them in-session; "
        "file contents never travel over the transport)."))],
    timeout: Annotated[float, Field(gt=0, le=120, description=(
        "Per-file in-Emacs timeout in seconds (0 < timeout <= 120); a "
        "lint whose compile-time code hangs is interrupted and reported "
        "as a clean error, leaving no residue."))] = 60.0,
    package_lint: Annotated[bool, Field(description=(
        "ALSO run package-lint (off by default; additive -- items are "
        "tagged tool='package-lint'). package-lint is an external "
        "package installed into the sandbox elpa/ on first use. Without "
        "'archive_dir' it refreshes the standard archives (GNU + nongnu "
        "+ MELPA) over the NETWORK, which is non-deterministic (archive "
        "contents move over time); prefer 'archive_dir' for reproducible "
        "results. A setup failure (offline, package-lint not in the "
        "archive, an indexless archive) aborts the lint with a clear "
        "error and a state snapshot -- the session and channel "
        "survive."))] = False,
    archive_dir: Annotated[str | None, Field(description=(
        "For package_lint=true: a local directory holding an "
        "archive-contents index, used directly as a package archive (a "
        "plain path, not a file:// URL). This is the OFFLINE, "
        "REPRODUCIBLE path (the recommended way to run package-lint, and "
        "the answer to its archive non-determinism); without it the "
        "network archives are refreshed live. Ignored unless "
        "package_lint is true."))] = None,
) -> str:
    """Lint elisp files inside the session: byte-compile + checkdoc.

    WARNING: byte-compilation runs IN the live session, so each file's
    compile-time code (eval-when-compile, macro expansion, top-level
    requires) is EXECUTED there and can mutate session state -- that is
    inherent to in-session linting against the session's load-path (it
    is also why the package under test resolves). Lint untrusted code
    in a throwaway session you stop afterwards. Results can likewise
    depend on session history (functions defined by an earlier load or
    by an earlier lint's eval-when-compile/require code silence
    undefined-function warnings a fresh session would emit).

    Returns "items": a list of {file, tool, line, col, severity,
    message} ('tool' is byte-compile, checkdoc, or -- with
    package_lint=true -- package-lint; line/col may be null for
    file-level findings), plus "clean" (true when there are none). The
    byte-compilation writes its .elc into the sandbox and deletes it --
    never next to the source. native-comp warnings are not collected;
    "notes" explains the omissions and the package-lint
    network/archive tradeoff.
    """
    sess = None
    try:
        sess = _load(session)
        sess.log("lint", files=files, timeout=timeout,
                 package_lint=package_lint, archive_dir=archive_dir,
                 via="mcp")
        data = S.lint_files(sess, files, timeout=timeout,
                            package_lint=package_lint, archive_dir=archive_dir)
        sess.log("lint-result", files=len(data["files"]),
                 items=len(data["items"]))
        return _ok(data)
    except Exception as exc:
        return _fail(exc, sess)


# ---------------------------------------------------------------------------
# Profiler & benchmark (Phase 6)

@server.tool(annotations=_MUTATING)
@_threaded
def elate_profile(
    session: Annotated[str, Field(description="Session name.")],
    action: Annotated[Literal["start", "stop", "report", "run", "native"], Field(
        description=(
            "'run' (recommended): start -> evaluate 'form' -> stop -> "
            "report, one structured result. 'start'/'stop' bracket a "
            "manual window (e.g. around keys/mouse interactions); "
            "'report' renders what was collected -- it works while "
            "profiling and after stop. 'native' (macOS) samples the C side "
            "instead: inclusive time per C function on the main thread "
            "over the next 'secs' seconds."))],
    mode: Annotated[Literal["cpu", "mem", "both"], Field(description=(
        "What to sample (for start/run): 'cpu' (default; periodic SIGPROF "
        "samples), 'mem' (a sample at every allocation, counts are "
        "bytes), or 'both'."))] = "cpu",
    form: Annotated[str | None, Field(description=(
        "For action='run': the elisp to profile, evaluated like "
        "elate_eval. Its value/error/backtrace come back under 'eval'; "
        "a form that signalled keeps ok=true (check eval.error) -- the "
        "profile up to the error is still reported."))] = None,
    depth: Annotated[int, Field(ge=1, le=20, description=(
        "Calltree depth limit for report/run (default 6). The tree is "
        "also capped in total nodes; truncation is flagged per "
        "node ('children-truncated') and per tree ('tree-truncated')."))] = 6,
    timeout: Annotated[float, Field(gt=0, le=600, description=(
        "For action='run': eval timeout in seconds (0 < timeout <= "
        "600)."))] = 15.0,
    secs: Annotated[int, Field(ge=1, le=60, description=(
        "For action='native': how long to sample."))] = 5,
) -> str:
    """Profile elisp with Emacs's native sampling profiler.

    Reports are structured, not the profiler-report UI buffer: per mode
    ('cpu' in samples, 'mem' in bytes) you get 'total', a 'functions'
    list (name, self/total counts and percentages, sorted by self
    time), and a depth-limited 'tree' (profiler.el's unified calltree)
    with truncation flags. 'start' resets earlier logs and runs a GC
    first (pre-existing garbage is never charged to the window), so a
    profile covers exactly one start..stop window; report after stop
    keeps working until the next start. IMPORTANT: profiles are
    session-history dependent -- every piece of code the session runs
    (including elate's own request servicing) lands in the samples, so
    profile in a fresh throwaway session for authoritative numbers,
    the same advice as elate_lint.
    """
    sess = None
    try:
        sess = _load(session)
        if action == "run":
            if not form:
                raise ElateError("action='run' needs a 'form' to profile")
            sess.log("profile", action="run", mode=mode, form=form,
                     timeout=timeout, depth=depth, via="mcp")
            return _ok(S.profile_run(sess, form, mode=mode,
                                     timeout=timeout, depth=depth))
        if form is not None:
            raise ElateError(
                f"action='{action}' takes no 'form' (only 'run' does)")
        if action == "native":
            sess.log("profile", action="native", secs=secs, via="mcp")
            return _ok(S.profile_native(sess, secs))
        sess.log("profile", action=action, mode=mode, via="mcp")
        if action == "start":
            return _ok(S.profile_start(sess, mode))
        if action == "stop":
            return _ok(S.profile_stop(sess))
        return _ok(S.profile_report(sess, depth=depth))
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_MUTATING)
@_threaded
def elate_bench(
    session: Annotated[str, Field(description="Session name.")],
    form: Annotated[str, Field(description=(
        "Elisp to benchmark: one or more forms, wrapped in a lambda and "
        "byte-compiled before timing (the benchmark-run-compiled "
        "mechanism); when compilation fails the interpreted closure is "
        "timed instead and 'compiled'/'compile-error' say so."))],
    repetitions: Annotated[int, Field(ge=1, le=1_000_000, description=(
        "How many times to call the form (default 1). Use enough "
        "repetitions that 'elapsed' is well above timer resolution; "
        "'mean' is elapsed/repetitions."))] = 1,
    timeout: Annotated[float, Field(gt=0, le=600, description=(
        "In-Emacs timeout for the whole run in seconds (0 < timeout <= "
        "600); like eval it fires at timer-servicing points, a tight "
        "loop falls to the hard subprocess timeout just above it."))] = 60.0,
) -> str:
    """Benchmark an elisp form: elapsed/mean time, GC and allocation cost.

    Returns 'elapsed' (total seconds), 'mean' (per repetition), GC
    activity during the run ('gc-runs', 'gc-elapsed', plus
    gcs-done/gc-elapsed deltas), and 'memory-deltas': the
    memory-use-counts deltas (conses, floats, vector-cells, symbols,
    string-chars, intervals, strings allocated) -- the allocation
    profile of the form. Errors signalled by the form come back with a
    backtrace, like elate_eval. IMPORTANT: numbers depend on session
    history (loaded code, GC state) -- benchmark in a fresh throwaway
    session for authoritative results, the same advice as elate_lint.
    """
    sess = None
    try:
        sess = _load(session)
        sess.log("bench", form=form, repetitions=repetitions,
                 timeout=timeout, via="mcp")
        data = S.bench_form(sess, form, repetitions=repetitions,
                            timeout=timeout)
        if data.get("error"):
            payload: dict[str, Any] = {"ok": False, **data}
            try:
                payload.update(S.state_dump(sess))
            except Exception:
                pass
            return _json(payload)
        return _ok(data)
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_MUTATING)
@_threaded
def elate_trace(
    session: Annotated[str, Field(description="Session name.")],
    action: Annotated[Literal["on", "off", "read"], Field(description=(
        "'on': start tracing the named functions (functions required). "
        "'off': untrace the named functions, or ALL of them when none "
        "named. 'read': return the accumulated call/arg/return log and "
        "(unless keep=true) clear it, so the next read sees only new "
        "calls. Typical flow: trace on -> drive the session "
        "(elate_keys/elate_eval) -> trace read."))],
    functions: Annotated[list[str] | None, Field(description=(
        "Function names. Required for action='on'; for 'off' the functions "
        "to untrace (omit to untrace everything); ignored for 'read'."))]
        = None,
    keep: Annotated[bool, Field(description=(
        "For action='read': keep the log instead of clearing it."))] = False,
    timeout: Annotated[float, Field(gt=0, le=120, description=(
        "Seconds before the call is declared blocked (0 < timeout <= "
        "120)."))] = 15.0,
) -> str:
    """Trace elisp functions: log each call's args and return value.

    'on' wraps trace-function-background around the named functions;
    drive the session, then 'read' returns the *trace-output* log (and
    clears it unless keep=true, so each read sees only new calls). The
    log buffer is never displayed, so tracing does not disturb the
    window layout under test. 'off' untraces the named functions or all
    of them. Surfaces internals you cannot see on screen -- why an
    advice fires twice, what args a hook receives.
    'read' results carry, besides the raw 'output' text, structured
    per-call records: 'records' is a list of {fn, depth, args:
    [printed...], ret, error} in call-completion order (a nested call
    precedes its caller; depth 1 = outermost) -- assert on records, not
    on regexed text.
    Tracing a macro or an undefined function is an error; already-traced
    functions are reported under 'already', not re-armed.
    """
    sess = None
    try:
        sess = _load(session)
        sess.log("trace", action=action, functions=functions, keep=keep,
                 via="mcp")
        data = S.trace_functions(sess, action, functions=functions,
                                 keep=keep, timeout=timeout)
        return _ok(data)
    except Exception as exc:
        return _fail(exc, sess)


# ---------------------------------------------------------------------------
# Scenario scripts & recording (Phase 5)

@server.tool(annotations=_MUTATING)
@_threaded
def elate_run_script(
    script: Annotated[str, Field(description=(
        "Path to a scenario file, JSON or s-expression .eld (see the "
        "README's 'Scenario scripts' section): {\"name\": ..., "
        "\"session\": {ui, size, "
        "config, load, eval}, \"steps\": [...]}. Steps mirror the other "
        "tools (keys/type/eval/wait/mouse/focus/send_events/test/lint/"
        "screenshot/resize) "
        "plus \"assert\" steps (buffer_contains, buffer_matches, state, "
        "messages_match, popup, tests, lint_clean, eval). Pass a file "
        "path -- the server reads the file; relative paths inside the "
        "script resolve against the script's directory. NOTE: a "
        "\"screenshot\" step with an output path creates/overwrites the "
        "file wherever that path points."))],
    keep_on_failure: Annotated[bool, Field(description=(
        "Keep the fresh session running when the script fails, so you "
        "can inspect it (elate_state / elate_screenshot) -- then "
        "elate_stop it yourself; the response's 'session' field has its "
        "name. Cleanup groups still run first. On success the session is "
        "always torn down."))] = False,
    keep_going: Annotated[bool, Field(description=(
        "Same as on_failure='continue'."))] = False,
    on_failure: Annotated[
        Literal["stop", "next-group", "continue"] | None,
        Field(description=(
            "What a failed step does: 'stop' the run, skip to the "
            "'next-group' (every group still gets a verdict), or 'continue' "
            "with every step. Default: the \"on_failure\" of the scenario's "
            "or project config's \"defaults\", else 'stop'. Skipped steps "
            "are reported as not-run, and the run fails in every mode. A "
            "group with \"role\": \"cleanup\" runs even after a stop; a "
            "failure in one with \"role\": \"setup\" always ends the run. "
            "A step with \"optional\": true never gates."))] = None,
    no_purge: Annotated[bool, Field(description=(
        "On success, keep the throwaway sandbox on disk (stopped) instead of "
        "removing it. By default a successful run purges its sandbox; a "
        "FAILED run is always kept (with keep_on_failure it stays running)."))]
        = False,
    timeout: Annotated[float, Field(gt=0, le=600, description=(
        "Overall wall-clock budget for the whole run in seconds "
        "(0 < timeout <= 600). Steps not started by the deadline fail; "
        "each step additionally honors its own timeout."))] = 300.0,
    emacs: Annotated[str | None, Field(description=(
        "Override the script's emacs binary: an absolute path or a bare "
        "PATH name. Call once per installed Emacs to version-matrix a "
        "script (the CLI's 'matrix' verb wraps exactly this)."))] = None,
    update_snapshots: Annotated[bool, Field(description=(
        "For 'snapshot' assert steps: write/overwrite the golden artifacts "
        "instead of comparing (the run still executes every step). This "
        "writes files under the scenario's __snapshots__ directory in the "
        "repo -- review the diff and commit deliberately."))] = False,
    snapshot_dir: Annotated[str | None, Field(description=(
        "Base directory for golden snapshots; resolved against the "
        "scenario's directory. Default: <scenario-dir>/__snapshots__."))]
        = None,
    params: Annotated[dict[str, str] | None, Field(description=(
        "Bind {{var}} template variables in the scenario (overriding any "
        "scenario \"params\" defaults), e.g. {\"shell\": \"/bin/zsh\"} so one "
        "scenario file drives many configs. Multi-line values pass through "
        "verbatim (no shell in between), so there is no separate file-"
        "binding argument like the CLI's --set-file."))] = None,
    variant: Annotated[str | None, Field(description=(
        "Select one entry of the scenario's \"variants\" block (a NAMED set "
        "of co-varying {{var}} bindings): it overlays the \"params\" "
        "defaults, and {{variant}} binds the name. Mirrors `elate run "
        "--variant`; running every variant crossed with Emacs binaries is "
        "the CLI-only `matrix` verb -- call this once per variant "
        "instead."))] = None,
    retries: Annotated[int, Field(ge=0, le=10, description=(
        "Rerun a failing scenario up to this many more times in fresh "
        "sessions; one that then passes reports status 'flaky' (every "
        "attempt listed under 'attempts', failed attempts' sandboxes "
        "kept). All attempts share the 'timeout' budget."))] = 0,
    timeout_scale: Annotated[float | None, Field(ge=0.1, le=20, description=(
        "Multiply every step and wait timeout by this factor (loaded "
        "machines, CI). Default: $ELATE_TIMEOUT_SCALE, else the project "
        "config's timeout_scale, else 1."))] = None,
) -> str:
    """Execute a whole scenario script in one call: fresh session, steps,
    assertions, teardown.

    The script runs in a fresh throwaway session built from its
    "session" config (deliberate: lint executes compile-time code and
    lint/test results depend on session history, so only a fresh session
    gives reproducible verdicts), executes the steps in order, and (by
    default) stops at the first failure -- on_failure changes that.
    Script failures are data, not tool errors: the
    response stays ok=true -- judge the run by "success" and the
    per-step "steps" list (a failed step embeds the error and a state
    snapshot; later steps are recorded as not-run). "result_file" of a
    failed run also holds the whole screen of each failed step. A run whose session
    startup eval signalled an error fails with no steps run (set
    "allow_init_error": true in the script's "session" block to run
    anyway). ok=false means the script could not run at all
    (unreadable/invalid script file, session boot failure). Use this
    instead of many single-step calls when a scenario is already written
    down -- one round-trip runs it all. "status" is pass / fail / flaky /
    skip -- skip when the script's (or the selected variant's) "requires"
    is unmet; nothing boots then and "skip_reason" says why.
    """
    try:
        from . import script as SC

        if script.strip() == "-":
            # stdin is this server's JSON-RPC transport.
            raise ElateError("script must be a file path ('-' is CLI-only)")
        sc, base = SC.load_script(script, params or {}, variant=variant,
                                  emacs=emacs)
        sdir = (base / snapshot_dir) if snapshot_dir else None
        stem = Path(script).stem + (f"+variant-{variant}" if variant else "")
        result = SC.run_scenario(sc, base_dir=base, emacs=emacs,
                               retries=retries, scale=timeout_scale,
                               keep_on_failure=keep_on_failure,
                               on_failure=on_failure or (
                                   "continue" if keep_going else None),
                               purge=not no_purge,
                               deadline=time.monotonic() + timeout,
                               origin="mcp",
                               update_snapshots=update_snapshots,
                               snapshot_dir=sdir,
                               snapshot_stem=stem,
                               variant=variant)
        return _ok(result)
    except Exception as exc:
        return _fail(exc)


@server.tool(annotations=_MUTATING)
@_threaded
def elate_record(
    session: Annotated[str, Field(description="Session name.")],
    action: Annotated[Literal["start", "stop", "status"], Field(description=(
        "'start': begin recording the session's terminal output. "
        "'stop': finish the recording and report the file, event count, "
        "and duration. 'status': inspect the active recording without "
        "changing it."))],
    output: Annotated[str | None, Field(description=(
        "For 'start': the .cast output path -- the file is created or "
        "OVERWRITTEN wherever this points (default: "
        "<session>/log/<name>-<time>.cast; the default response always "
        "tells you the path)."))] = None,
) -> str:
    """Record a TTY session's terminal output as an asciicast v2 file.

    Captures everything the session's tmux pane outputs (keystrokes'
    effects, redisplay, colors) with timestamps; the first event replays
    the screen as it looked at start, so playback begins from the
    correct picture. Play the file with `asciinema play`, render a GIF
    with `agg` -- useful as a package demo generator. One recording per
    session at a time; recording survives this MCP connection (it is
    attached to the tmux pane) until 'stop'. If the session's Emacs dies
    mid-recording, 'status' reports stale=true and 'stop' finalizes the
    cast with everything up to the crash. TTY sessions only: GUI
    sessions have no terminal byte stream (use elate_screenshot, or the
    CLI's 'snap' series, instead).
    """
    sess = None
    try:
        from . import record as R

        sess = _load(session, require_alive=False)
        if action == "start":
            return _ok(R.start_recording(sess, output=output))
        if output is not None:
            raise ElateError("'output' applies to action='start' only")
        if action == "stop":
            return _ok(R.stop_recording(sess))
        return _ok(R.recording_status(sess))
    except Exception as exc:
        return _fail(exc, sess)


# ---------------------------------------------------------------------------
# Observation

@server.tool(annotations=_READONLY)
@_threaded
def elate_state(
    session: Annotated[str, Field(description="Session name.")],
    since: Annotated[str | None, Field(description=(
        "Opaque token from a prior elate_state result. When given, return "
        "only what changed since then -- buffers added/removed/modified, "
        "point and selected-buffer movement, new *Messages* lines, and "
        "minibuffer open/close/prompt changes -- as a compact 'delta' "
        "(much cheaper than a full snapshot; 'changed':false means your "
        "last action did nothing observable). Every result carries a fresh "
        "'token' for the next call; an unknown/stale token degrades to a "
        "full snapshot with since_status='unknown'."))] = None,
) -> str:
    """Full scene snapshot in one round-trip -- the main observation tool.

    Returns: current buffer (name, major/minor modes, point line:column,
    mark/region, narrowing); the window layout tree ("windows": leaves are
    windows with buffer, size, point, mode-line string, and the visible
    text between window-start and window-end; inner nodes have split:
    'vertical' = stacked top-to-bottom, 'horizontal' = side by side);
    echo-area contents; the active minibuffer (prompt, current input,
    completion candidates when a completion session is active, depth);
    input-pending/unread flags; last-command; recursion-depth and
    in-debugger (true = the Lisp debugger is eating all input -- unwind
    with elate_debug); "popups" (the kinds of popup currently visible --
    which-key/transient/child frames/...; non-empty means elate_popups
    has something to show you); "windows-appeared" (buffers newly shown
    in a window since the previous elate_state call on this session;
    error snapshots and wait polling do not count -- a *Warnings* split
    from a stray warning, a popup, a *Backtrace* -- so a layout that
    changed under you is named, not silently measured); "alerts"
    (visible *Warnings*/*Backtrace* windows, listed as long as they are
    up; read them with elate_buffer); and the last ~10 lines of
    *Messages* as messages-tail. "windows" is a nested tree, not a flat list: recurse
    until nodes have no 'children'. Call this after every
    action whose effect you need to see. Visible text is capped per
    window; use elate_buffer for full buffer contents.
    """
    sess = None
    try:
        sess = _load(session)
        data = sess.semantic().rpc("state", since)
        sess.log("state", buffer=data.get("buffer"), via="mcp",
                 since=bool(since), mode=data.get("mode"))
        return _ok(data)
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_READONLY)
@_threaded
def elate_window_info(
    session: Annotated[str, Field(description="Session name.")],
    timeout: Annotated[float, Field(gt=0, le=120, description=(
        "Seconds before the call is declared blocked (0 < timeout <= "
        "120)."))] = 15.0,
) -> str:
    """Window-system ids and pixel geometry per frame, as real JSON.

    Per frame (selected first): name, selected, graphic, window-system
    ('x'/'ns'/'pgtk'/... or null), units ('pixels' on GUI frames,
    'chars' on TTY), outer-window-id and window-id as INTEGERS (null off
    X11 -- unlike frame-parameter, which prints X11 ids as decimal
    strings), outer-edges and native-edges as [left, top, right,
    bottom], char-width/char-height (the cell size for line/col-to-pixel
    math), and windows: [{buffer, selected, edges, body-edges}] with
    root-absolute pixel edges on GUI frames. Complements elate_state,
    which has buffer content and character-cell layout but no
    window-system numbers. The numbers an external X11 client (drops,
    warps, screenshots) needs.
    """
    sess = None
    try:
        sess = _load(session)
        data = S.window_info(sess, timeout=timeout, via="mcp")
        return _ok(data)
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_READONLY)
@_threaded
def elate_lines(
    session: Annotated[str, Field(description="Session name.")],
    buffer: Annotated[str | None, Field(description=(
        "The window showing this buffer (it must be visible). Default: "
        "the selected window."))] = None,
    timeout: Annotated[float, Field(gt=0, le=120, description=(
        "Seconds before the call is declared blocked."))] = 15.0,
) -> str:
    """Per-screen-line display geometry of one window, as real JSON.

    'lines': every visible screen line (a wrapped buffer line yields
    several; rows a multi-line display string owns are skipped) with
    index, start/end buffer positions (the line covers start..end; end
    is where the next screen line starts), line (absolute buffer line
    number, ignores narrowing), y and height relative to the window's
    text area -- below any tab/header line, the frame of elate_mouse
    x/y (y is negative when vscroll hides part of the first row; height
    is the visible part), clipped-top/clipped-bottom hidden pixels and
    partial.
    Window fields: start/end (window-start/window-end), vscroll (pixels),
    hscroll (columns), body-width/body-height, text-area (frame pixel
    edges), char-width/char-height, tab-line-height/header-line-height/
    mode-line-height. A pixel is a character cell on a TTY frame (units
    'chars'). Reflects the last redisplay ('lines' is empty when the
    window has not been redisplayed since its buffer changed). The input
    for pixel-precise
    elate_mouse calls (y/dy) -- tall rows, partly visible top lines,
    vscroll states -- and for any display or scrolling check.
    """
    sess = None
    try:
        sess = _load(session)
        return _ok(S.window_lines(sess, buffer=buffer, timeout=timeout,
                                  via="mcp"))
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_MUTATING)
@_threaded
def elate_pointer(
    session: Annotated[str, Field(description="Session name.")],
    action: Annotated[Literal["warp", "query"], Field(description=(
        "'warp': move the pointer to x/y (root-absolute pixels) or to a "
        "buffer location, then report where it landed. 'query': report "
        "the current position without moving anything."))],
    x: Annotated[int | None, Field(description=(
        "Warp: root-absolute pixel x (pairs with y; excludes buffer "
        "targeting)."))] = None,
    y: Annotated[int | None, Field(description=(
        "Warp: root-absolute pixel y (pairs with x)."))] = None,
    buffer: Annotated[str | None, Field(description=(
        "Warp: buffer whose window to target (default: selected window; "
        "searched across all frames)."))] = None,
    pos: Annotated[int | None, Field(ge=1, description=(
        "Warp: absolute buffer position."))] = None,
    line: Annotated[int | None, Field(ge=1, description=(
        "Warp: buffer line (1-based)."))] = None,
    col: Annotated[int | None, Field(ge=0, description=(
        "Warp: column on the line (0-based)."))] = None,
    timeout: Annotated[float, Field(gt=0, le=120, description=(
        "Seconds before the call is declared blocked (0 < timeout <= "
        "120)."))] = 15.0,
) -> str:
    """Move (warp) or read (query) the REAL window-system pointer.

    GUI sessions only. Unlike elate_mouse, which synthesizes events
    through the command loop, this drives the actual pointer -- the
    thing code dispatched below the command loop reads (drag-and-drop
    ClientMessages in particular: XdndDrop carries no coordinates, Emacs
    uses the live pointer position at drop time). For clicking, dragging
    or scrolling through key/mouse bindings use elate_mouse instead.
    Buffer-location warps land mid-glyph. Both actions return {x, y,
    frame, buffer, pos, line, col, area}, root-absolute, with nulls when
    the pointer is not over one of the session's frames.
    """
    sess = None
    try:
        sess = _load(session)
        data = S.pointer_action(sess, action, x=x, y=y, buffer=buffer,
                                pos=pos, line=line, col=col,
                                timeout=timeout, via="mcp")
        return _ok(data)
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_MUTATING)
@_threaded
def elate_dnd(
    session: Annotated[str, Field(description="Session name.")],
    uris: Annotated[list[str], Field(min_length=1, description=(
        "URIs to drop as text/uri-list. Local files as file:// URIs "
        "(absolute paths)."))],
    buffer: Annotated[str | None, Field(description=(
        "Buffer whose window to drop on (default: selected window)."))]
        = None,
    pos: Annotated[int | None, Field(ge=1, description=(
        "Absolute buffer position to drop at."))] = None,
    line: Annotated[int | None, Field(ge=1, description=(
        "Buffer line to drop at (1-based)."))] = None,
    col: Annotated[int | None, Field(ge=0, description=(
        "Column on the line (0-based)."))] = None,
    x: Annotated[int | None, Field(description=(
        "Root-absolute pixel x (pairs with y; excludes buffer "
        "targeting)."))] = None,
    y: Annotated[int | None, Field(description=(
        "Root-absolute pixel y (pairs with x)."))] = None,
    action: Annotated[Literal["copy", "move"], Field(description=(
        "XDND action to propose."))] = "copy",
    hover: Annotated[bool, Field(description=(
        "Enter + Position only, no drop -- assert drag feedback; dwells "
        "hover_ms, then sends XdndLeave (a follow-up real drop is "
        "fine)."))] = False,
    hover_ms: Annotated[int, Field(ge=0, le=10000, description=(
        "Hover dwell in milliseconds before XdndLeave."))] = 500,
    timeout: Annotated[float, Field(gt=0, le=120, description=(
        "Seconds for the whole exchange (0 < timeout <= 120)."))] = 15.0,
) -> str:
    """Synthesize a REAL XDND drag-and-drop onto the session's frame.

    An external X client speaks the full XDND protocol (Enter/Position/
    Status/Drop, selection conversion, Finished), so the drop exercises
    Emacs's C-level event dispatch, special-event-map, and x-dnd.el --
    the layers elate_mouse's command-loop synthesis bypasses. The
    pointer is warped to the target first (XdndDrop carries no
    coordinates; Emacs reads the live pointer position at drop time).
    X11 GUI sessions only -- start with ui='gui', headless=true on Linux
    (the CI-friendly Xvfb path); needs python-xlib (pip install
    'elate[dnd]'). A drop the target refuses is a normal result with
    status='rejected', not an error. A drop handler that errors is
    reported, not hidden: Emacs catches handler errors and answers
    XdndFinished with its success bit clear -- 'finished-success': false
    (error text in elate_messages); results also carry 'in-debugger' for
    handlers that park Emacs in the Lisp debugger (then a missing
    XdndFinished is returned as a normal result -- that IS the finding;
    inspect with elate_debug show, unwind with elate_debug abort). After
    a drop, elate_wait condition='stable' on the target buffer is the
    settle primitive.
    """
    sess = None
    try:
        sess = _load(session)
        data = S.dnd_drop(sess, uris=uris, buffer=buffer, pos=pos, line=line,
                          col=col, x=x, y=y, action=action, hover=hover,
                          hover_ms=hover_ms, timeout=timeout, via="mcp")
        return _ok(data)
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_READONLY, structured_output=False)
@_threaded
def elate_screenshot(
    session: Annotated[str, Field(description="Session name.")],
    ansi: Annotated[bool, Field(description=(
        "TTY only: include ANSI color escape sequences (verify "
        "faces/themes rendered in the terminal)."))] = False,
    region: Annotated[str | None, Field(description=(
        "GUI only: crop to 'X,Y,W,H' in frame pixels (logical pixels from "
        "the frame's top-left, as window-pixel-edges reports). Needs the "
        "elate[image] extra."))] = None,
    window: Annotated[bool, Field(description=(
        "GUI only: crop to the body of the window showing 'buffer' (else "
        "the selected window). Needs elate[image]."))] = False,
    buffer: Annotated[str | None, Field(description=(
        "With window: the buffer whose window to crop to."))] = None,
    points: Annotated[bool, Field(description=(
        "GUI only: scale the PNG to points instead of device pixels "
        "(a Retina capture is 2x). Needs elate[image]."))] = False,
    at: Annotated[list[int] | None, Field(max_length=20, description=(
        "GUI only: one picture at each of these times, in ms after the "
        "start (increasing, at most 60000), for effects too short to catch "
        "otherwise."))] = None,
    after: Annotated[str | None, Field(description=(
        "With at: the start is when Emacs begins to evaluate this form "
        "(default: now). Its time limit is 10 s after the last picture."))] = None,
) -> str | list[str | Image]:
    """Capture the rendered screen (what a human would see).

    TTY sessions: the screen as text in the JSON response ("screen"),
    optionally ANSI-colored; works even after Emacs crashed (the dead
    pane is kept for post-mortem capture), making this the right tool to
    inspect a session that died. GUI sessions: a PNG of the Emacs window,
    returned as actual image content alongside a JSON text block with
    the saved path, pixel dimensions, "scale" (device pixels per frame
    pixel) and "units"; region/window crop it. With at, "pictures" lists
    them, each with "taken_ms", about when it was really taken, and the
    form's "value" or "error" is included. Needs a live session, and
    on macOS the Screen Recording permission (a missing permission comes
    back as an actionable error). For structured facts prefer
    elate_state; use the screenshot to check actual rendering, faces,
    layout glitches, or a wedged Emacs.
    """
    sess = None
    try:
        sess = _load(session, require_alive=False)
        if sess.ui == "gui":
            from . import image

            if ansi:
                raise ElateError("ansi applies to TTY text screenshots only")
            sess.require_alive()
            out = sess.new_screenshot_path()
            crop: dict[str, Any] = {
                "region": image.parse_region(region) if region else None,
                "window": window, "buffer": buffer, "points": points}
            if at is not None:
                result = image.gui_series(sess, out, at, after=after,
                                          via="mcp", **crop)
                if not result["ok"]:
                    with contextlib.suppress(Exception):
                        result.update(S.state_dump(sess))
                return [_ok(result), *(Image(path=p["path"])
                                       for p in result["pictures"]
                                       if "path" in p)]
            if after is not None:
                raise ElateError("after needs at")
            result = image.gui_screenshot(sess, out, **crop)
            sess.log("screenshot", via="mcp", output=result["path"],
                     width=result["width"], height=result["height"])
            return [_ok(result), Image(path=result["path"])]
        if (region or window or buffer or points or at is not None
                or after is not None):
            raise ElateError("region/window/buffer/points/at/after apply to "
                             "GUI screenshots only")
        if sess.raw().pane_info() is None:
            raise ElateError(
                f"session {session!r} has no tmux pane left to capture "
                f"(status: {sess.computed_status()})"
            )
        screen = sess.raw().capture_pane(ansi=ansi)
        sess.log("screenshot", ansi=ansi, via="mcp")
        return _ok({"screen": screen, "ansi": ansi})
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_MUTATING)
@_threaded
def elate_menu(
    session: Annotated[str, Field(description="Session name.")],
    action: Annotated[Literal["show", "choose", "dismiss"], Field(description=(
        "'show': the pending native menu/dialog (or null). 'choose': pick "
        "'item'. 'dismiss': close it without a choice."))] = "show",
    item: Annotated[str | int | None, Field(description=(
        "For choose: the item's index, full label ('Edit > Copy'), or its "
        "last label component when unique."))] = None,
    timeout: Annotated[float, Field(gt=0, le=600, description=(
        "choose/dismiss: seconds to wait for a menu to open."))] = 10.0,
) -> str:
    """Drive a native popup menu (x-popup-menu) or dialog (x-popup-dialog).

    These run their own event loop that nothing outside Emacs can drive,
    so the session intercepts them on GUI frames: the code that opened one
    waits until you choose an item or dismiss it, then gets exactly what
    the real menu would have returned. Open the menu with asynchronous
    delivery (elate_keys delivery='events', elate_send_events for a
    click); one opened during a macro-delivered key or an eval fails at
    once, since it could never be answered.
    """
    sess = None
    try:
        if action != "choose" and item is not None:
            raise ElateError(f"menu {action} takes no item")
        sess = _load(session)
        return _ok(S.native_menu(sess, action, item, timeout=timeout))
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_READONLY)
@_threaded
def elate_pixel(
    session: Annotated[str, Field(description="Session name (GUI).")],
    x: Annotated[int, Field(description="X in frame pixels.")],
    y: Annotated[int, Field(description="Y in frame pixels.")],
    window: Annotated[bool, Field(description=(
        "Make x/y relative to the body of the window showing 'buffer' "
        "(else the selected window)."))] = False,
    buffer: Annotated[str | None, Field(description=(
        "With window: the buffer whose window x/y refer to."))] = None,
) -> str:
    """Read the color of one pixel of a GUI frame ("rgb": "#rrggbb").

    Coordinates are frame pixels (logical, from the frame's top-left). The
    capture is converted to sRGB, so a drawn color reads back within a few
    units. Needs the elate[image] extra.
    """
    sess = None
    try:
        from . import image

        sess = _load(session)
        if sess.ui != "gui":
            raise ElateError("pixel needs a GUI session")
        data = image.pixel(sess, x, y, buffer=buffer,
                           window=window or buffer is not None)
        sess.log("pixel", x=x, y=y, rgb=data["rgb"], via="mcp")
        return _ok(data)
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_READONLY)
@_threaded
def elate_redraw_check(
    session: Annotated[str, Field(description="Session name (GUI).")],
) -> str:
    """Find stale display: compare the frame with a full redraw of it.

    Pictures the selected frame after a redisplay, after a second one, and
    after redraw-frame. "stale" (the redraw changed something) makes
    ok=false. "late" (the second redisplay did) does so where Emacs has
    gpu-capture-frame, which takes all three without letting timers run
    and works off screen and on a locked Mac; with ordinary screenshots
    ("method") it can be an animation and is only reported, and a change
    right before the redraw can look stale. A difference
    comes with "box" (frame pixels), "starts_moved" and "images". Needs
    the elate[image] extra.
    """
    sess = None
    try:
        from . import redraw

        sess = _load(session)
        data = redraw.check(sess)
        sess.log("redraw-check", stale=data["stale"], late=data["late"],
                 via="mcp")
        return _ok({**data, "summary": redraw.describe(data),
                    "ok": not data["failed"]})
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_READONLY)
@_threaded
def elate_cpu(
    session: Annotated[str, Field(description="Session name.")],
    secs: Annotated[float, Field(gt=0, le=600, description=(
        "How long to measure."))] = 5.0,
) -> str:
    """CPU time the session uses while left alone, per process.

    Measures Emacs and every process it started over the next 'secs'
    seconds without sending the session anything: what its timers and
    process output cost. Compare "emacs_cpu_seconds" between two versions,
    or "total_cpu_seconds", which includes child processes and what those
    used that ended meanwhile. "unreadable" lists processes of other users.
    """
    sess = None
    try:
        sess = _load(session)
        sess.log("cpu", secs=secs, via="mcp")
        return _ok(S.cpu_usage(sess, secs))
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_READONLY)
@_threaded
def elate_buffer(
    session: Annotated[str, Field(description="Session name.")],
    buffer: Annotated[str | None, Field(description=(
        "Buffer name, e.g. '*scratch*' or '*Messages*'. Default: the "
        "current (selected window's) buffer."))] = None,
    from_line: Annotated[int | None, Field(description=(
        "First line to include (1-based, inclusive)."))] = None,
    to_line: Annotated[int | None, Field(description=(
        "Last line to include (1-based, inclusive)."))] = None,
    props: Annotated[bool, Field(description=(
        "Also return run-length-encoded face/text-property runs and the "
        "overlays for the range. Each run: start/end/line/text plus face "
        "(named faces, face lists, and anonymous plist faces), "
        "display/invisible/field values, and button/keymap presence. "
        "Each overlay: start/end plus face, invisible, display, "
        "before-string, after-string, priority. font-lock is ensured on "
        "the range first. Use this to verify font-lock, themes, and "
        "overlay-based UI (hl-line, company, ...). For a single position "
        "query, pass from_line=to_line."))] = False,
) -> str:
    """Read a buffer's text (full or a line range), plus total-lines.

    Reads the real buffer contents regardless of what is visible on
    screen. For big buffers pass from_line/to_line and use total-lines to
    page. With props=true, additionally dumps faces/text properties
    (run-length encoded) and overlays -- the way to check rendering
    facts structurally instead of eyeballing a screenshot. Errors if the
    buffer does not exist (elate_wait with condition='text' polls a
    not-yet-existing buffer instead).
    """
    sess = None
    try:
        sess = _load(session)
        data = sess.semantic().rpc("buffer", buffer, from_line, to_line,
                                   True if props else None)
        sess.log("buffer", name=buffer, from_line=from_line, to_line=to_line,
                 props=bool(props), bytes=len(data.get("text") or ""),
                 via="mcp")
        return _ok(data)
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_READONLY)
@_threaded
def elate_faces_at(
    session: Annotated[str, Field(description="Session name.")],
    line: Annotated[int | None, Field(ge=1, description=(
        "1-based line number (pair with col). Omit when using pos."))] = None,
    col: Annotated[int | None, Field(ge=0, description=(
        "0-based column, clamped to the line (pair with line)."))] = None,
    pos: Annotated[int | None, Field(ge=1, description=(
        "Absolute buffer position instead of line+col -- convenient when "
        "you already hold a position. Give line+col OR pos, not both."))] = None,
    run: Annotated[int, Field(ge=1, le=500, description=(
        "Return this many consecutive cells from the position in one call "
        "(default 1). >1 returns {buffer, start, count, cells:[...]} -- e.g. "
        "to compare a typed cell against the suggestion cell beside it."))] = 1,
    buffer: Annotated[str | None, Field(description=(
        "Buffer to inspect. Default: the current (selected window's) "
        "buffer."))] = None,
) -> str:
    """Faces, text properties (with values), and overlays at a position.

    The point-query companion to elate_buffer's props dump: returns the
    char, the text-property face, char-face (face after overlays resolve --
    what the user actually sees), display/invisible/field, button/keymap
    presence, the overlays at the position, and -- key for verifying a
    package's own text properties -- "properties" (every property name) plus
    "property-values" (each name paired with its clipped printed value, so a
    flag t reads differently from a number or a symbol). Use this instead of
    repeated elate_eval (get-text-property ...) calls. font-lock is ensured
    first. Address by line+col or by pos; set run>1 to dump a run of
    adjacent cells in one call.
    """
    sess = None
    try:
        sess = _load(session)
        chan = sess.semantic()
        if pos is not None and (line is not None or col is not None):
            raise ElateError("give line+col or pos, not both")
        if pos is not None:
            start = pos
            if run == 1:
                data = chan.rpc("faces-at-pos", pos, buffer)
                sess.log("faces-at", pos=pos, buffer=buffer, via="mcp")
                return _ok(data)
        elif line is not None and col is not None:
            data = chan.rpc("faces-at", line, col, buffer)
            if run == 1:
                sess.log("faces-at", line=line, col=col, buffer=buffer, via="mcp")
                return _ok(data)
            start = data["pos"]  # resolve line:col to a position for the range
        else:
            raise ElateError("elate_faces_at needs line+col or pos")
        data = chan.rpc("faces-range", start, run, buffer)
        sess.log("faces-range", start=start, count=run, buffer=buffer, via="mcp")
        return _ok(data)
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_READONLY)
@_threaded
def elate_popups(
    session: Annotated[str, Field(description="Session name.")],
) -> str:
    """Capture currently visible popups as text.

    Detects the common popup mechanisms -- which-key, transient, hydra's
    lv window, corfu/company completion popups, completion-preview, and
    any child frame (posframe & friends) -- and returns
    {"popups": [{kind, buffer?, text, frame?}]}; an empty list means no
    popup is showing. A child frame's `frame` has its parent, position
    (relative to the parent), size (both in `units`: pixels, or chars on a
    TTY), cols and lines. Mechanisms not installed in the session simply
    never match.
    elate_state's "popups" field lists the active kinds, so you know
    when calling this is worthwhile.
    """
    sess = None
    try:
        sess = _load(session)
        data = sess.semantic().rpc("popups")
        sess.log("popups", via="mcp",
                 kinds=[p.get("kind") for p in data.get("popups") or []])
        return _ok(data)
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_READONLY)
@_threaded
def elate_messages(
    session: Annotated[str, Field(description="Session name.")],
) -> str:
    """New *Messages* output since the last elate_messages call (cursor-based).

    The cursor is persisted per session and shared with the CLI: each call
    returns only what arrived since the previous call and advances the
    cursor, so calling twice in a row returns nothing new the second time.
    The first call returns the whole backlog. For just the last few lines
    without consuming the cursor, use elate_state's messages-tail.
    """
    sess = None
    try:
        sess = _load(session)
        data = S.messages_delta(sess)
        sess.log("messages", cursor=data.get("cursor"),
                 bytes=len(data.get("text") or ""), via="mcp")
        return _ok(data)
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_READONLY)
@_threaded
def elate_echo(
    session: Annotated[str, Field(description="Session name.")],
) -> str:
    """Current echo area message and active minibuffer (prompt + input).

    A cheap targeted read; elate_state returns the same fields plus the
    full scene.
    """
    sess = None
    try:
        sess = _load(session)
        data = sess.semantic().rpc("echo")
        result = {"echo": data.get("echo"), "minibuffer": data.get("minibuffer")}
        sess.log("echo", echo=result["echo"], minibuffer=result["minibuffer"],
                 via="mcp")
        return _ok(result)
    except Exception as exc:
        return _fail(exc, sess)


# ---------------------------------------------------------------------------
# Synchronization

@server.tool(annotations=_READONLY)
@_threaded
def elate_wait(
    session: Annotated[str, Field(description="Session name.")],
    condition: Annotated[Literal["idle", "text", "prompt", "stable", "until",
                                 "dead"],
                         Field(description=(
        "'stable': BUFFER's text stopped changing for quiet_ms ms -- the "
        "right wait for subprocess/REPL output (comint, compilation, "
        "terminal, async LSP); this is usually what you want, not 'idle'. "
        "'idle': Emacs command loop has been idle >= min_idle s with no "
        "pending input -- use after keys/eval to let UI effects settle (it "
        "says nothing about whether buffer OUTPUT finished; fails "
        "immediately, not by timeout, when Emacs is parked in the Lisp "
        "debugger -- recover with elate_debug action='abort'). 'text': a "
        "pattern appeared in a buffer -- use to await known output. "
        "'prompt': a minibuffer prompt became active -- use after keys "
        "that should ask a question. 'until': the elisp predicate in "
        "'pred' returned non-nil -- the generalization for conditions "
        "that are neither text nor quiescence (a mode change, a marker "
        "position, process state); no eval-poll loops needed. 'dead': the "
        "session's Emacs exited -- returns died=true with the signal and "
        "crash_report; use to confirm an expected crash."))],
    pattern: Annotated[str | None, Field(description=(
        "For condition='text': a PYTHON regular expression (not elisp "
        "syntax) matched against the buffer text."))] = None,
    pred: Annotated[str | None, Field(description=(
        "For condition='until': an elisp predicate form, re-evaluated "
        "every poll until it returns non-nil (its printed value is "
        "returned). An elisp error fails the wait immediately -- wrap the "
        "form in ignore-errors if an error just means \"not yet\"."))] = None,
    buffer: Annotated[str | None, Field(description=(
        "For condition='text' (buffer to search) or 'stable' (buffer to "
        "watch); default: current. May not exist yet -- it is polled until "
        "the deadline. For 'until': the buffer the predicate evaluates "
        "in (must exist)."))] = None,
    timeout: Annotated[float, Field(gt=0, le=120, description=(
        "Overall deadline in seconds (0 < timeout <= 120). Prefer several "
        "short waits over one long one."))] = 10.0,
    min_idle: Annotated[float, Field(ge=0, le=60, description=(
        "For condition='idle': minimum idle time in seconds."))] = 0.2,
    quiet_ms: Annotated[int, Field(ge=50, le=10000, description=(
        "For condition='stable': the buffer must be unchanged for this many "
        "milliseconds to count as settled (default 300)."))] = 300,
) -> str:
    """Wait for a condition instead of sleep-and-poll.

    Returns what matched (settled buffer + edits seen / idle time / matched
    text + position / prompt string + current input). On timeout, ok=false
    with a "state" snapshot embedded so you can see what Emacs was doing
    instead -- read it before retrying.
    """
    sess = None
    try:
        # 'dead' waits for the opposite of liveness, so it must not require
        # a live session up front.
        sess = _load(session, require_alive=(condition != "dead"))
        # min_idle/quiet_ms must be logged or the transcript->script
        # exporter would silently lose them from replayed waits.
        sess.log("wait", condition=condition, pattern=pattern, pred=pred,
                 buffer=buffer, min_idle=min_idle, quiet_ms=quiet_ms,
                 timeout=timeout, via="mcp")
        if condition == "dead":
            data = S.wait_dead(sess, timeout=timeout)
        elif condition == "idle":
            data = S.wait_idle(sess, min_idle=min_idle, timeout=timeout)
        elif condition == "text":
            if not pattern:
                raise ElateError("condition='text' needs a pattern")
            data = S.wait_text(sess, pattern, buffer=buffer, timeout=timeout)
        elif condition == "stable":
            data = S.wait_stable(sess, buffer=buffer, quiet_ms=quiet_ms,
                                 timeout=timeout)
        elif condition == "until":
            if not pred:
                raise ElateError("condition='until' needs a pred (an elisp "
                                 "predicate form)")
            data = S.wait_until(sess, pred, buffer=buffer, timeout=timeout)
        else:
            data = S.wait_prompt(sess, timeout=timeout)
        return _ok(data)
    except Exception as exc:
        return _fail(exc, sess)


# ---------------------------------------------------------------------------
# Docs / bindings

@server.tool(annotations=_READONLY)
@_threaded
def elate_describe(
    session: Annotated[str, Field(description="Session name.")],
    kind: Annotated[Literal["key", "function", "variable", "mode"], Field(
        description=(
            "'key': resolve a key sequence to its command in the current "
            "context (like describe-key). 'function'/'variable'/'mode': "
            "look up a symbol."))],
    name: Annotated[str, Field(description=(
        "For 'key': a kbd string like 'C-x C-f'. Otherwise the symbol "
        "name, e.g. 'find-file', 'fill-column', 'org-mode'."))],
) -> str:
    """Structured docs/binding lookup inside the session's Emacs.

    Key lookups return the bound command (or 'prefix keymap'), its
    docstring, arglist, file of definition, and the keys it is on.
    Functions/variables/modes return docstring + definition file;
    functions also obsolescence info, and autoloaded=true with
    arglist=null when the definition is not loaded yet; variables also
    their current (buffer-local) value; modes whether they are enabled in
    the current buffer (enabled=null means the mode's state could not be
    determined -- not 'disabled'). Unknown symbols return defined=false
    rather than an error. Resolution happens in the live session, so it
    sees the package under test.
    """
    sess = None
    try:
        sess = _load(session)
        data = sess.semantic().rpc("describe", kind, name)
        sess.log("describe", kind=kind, name=name, via="mcp")
        return _ok(data)
    except Exception as exc:
        return _fail(exc, sess)


@server.tool(annotations=_READONLY)
@_threaded
def elate_logs(
    session: Annotated[str, Field(description="Session name.")],
    lines: Annotated[int, Field(ge=1, le=1000, description=(
        "Number of trailing lines to show (default 40)."))] = 40,
) -> str:
    """Tail the driven Emacs's stderr/stdout log.

    Surfaces what does not reach the screen: native-module panics, GC and
    native-comp warnings, and the fatal-signal line a crash prints. TTY
    sessions capture Emacs's stderr to a file (kept off the pane, so
    screenshots stay clean); GUI sessions log stdout+stderr together.
    Works on dead and stopped sessions too -- the log outlives the Emacs,
    so this is the right tool to read why a session crashed (pair it with
    elate_info's signal/crash_report).
    """
    sess = None
    try:
        from . import gui

        sess = _load(session, require_alive=False)
        text = gui.log_tail(sess.emacs_log_path, lines=lines)
        sess.log("logs", lines=lines, ui=sess.ui, via="mcp")
        return _ok({"path": str(sess.emacs_log_path), "ui": sess.ui,
                    "lines": lines, "log": text})
    except Exception as exc:
        return _fail(exc, sess)


def run_stdio() -> None:
    """Run the MCP server over stdio (blocking until the client hangs up)."""
    if S.creator_pid() is None:
        harness = _harness_pid()
        if harness:
            # The sessions this server starts belong to its harness (see
            # session.creator_pid).
            os.environ["ELATE_AGENT_PID"] = str(harness)
    server.run("stdio")


# Launchers between a harness and this server (`uvx elate mcp`,
# `uv run`, a python shim): the harness is the first ancestor that is
# none of these.
_LAUNCHERS = {"uv", "uvx", "pipx", "python", "python3", "elate", "sh",
              "bash", "zsh", "env"}


def _harness_pid() -> int | None:
    from . import procs

    table = procs.process_table()
    pid = os.getppid()
    seen: set[int] = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        proc = table.get(pid)
        if proc is None:
            return None
        exe = proc.command.split(None, 1)[0] if proc.command else ""
        name = os.path.basename(exe)
        if not (name in _LAUNCHERS or name.startswith("python3.")):
            return pid
        pid = proc.ppid
    return None
