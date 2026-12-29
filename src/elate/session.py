"""Session lifecycle, registry, and high-level operations."""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import fnmatch
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import sys
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from . import gui, procs, sandbox, screenshot
from .errors import (
    ClientMissing,
    ElateError,
    EvalTimeout,
    NotRunnable,
    RpcError,
    SessionDead,
    SessionExists,
    SessionNotFound,
    TransportError,
    UsageError,
    WaitTimeout,
    rejecting,
)
from .paths import emacs_binary, sessions_root
from .raw import SESSION as TMUX_SESSION, RawChannel
from .semantic import elisp_string
from .semantic import SemanticChannel
from .transcript import log_event

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
STARTUP_TIMEOUT = 30.0


@dataclass
class Session:
    name: str
    session_dir: str
    emacs: str
    emacsclient: str
    config: str
    cols: int
    rows: int
    created_at: float
    ui: str = "tty"
    tmux_socket: str = ""  # tty sessions only
    status: str = "running"
    stopped_at: float | None = None  # unix time stop_session ran (for purge GC)
    emacs_pid: int | None = None
    emacs_pgid: int | None = None  # gui: process group led by the spawned Emacs
    emacs_identity: str | None = None  # gui: ps start-time+comm at spawn
    emacs_version: str | None = None
    init_file: str | None = None
    loads: list[str] = field(default_factory=list)
    requires: list[str] = field(default_factory=list)
    evals: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)  # extra process env vars
    owner: str | None = None  # who started it (an agent tag; filters stop/purge/list)
    creator_pid: int | None = None  # long-lived agent process that started it
    creator_identity: str | None = None  # ps start-time+comm of that process
    ttl: float | None = None  # opt-in idle TTL (secs); expired sessions get reaped
    headless: bool = False  # gui sessions: running under our own Xvfb
    monitor: str | int | None = None  # gui: --monitor the frame opened on
    position: list[int] | None = None  # gui: --position within that monitor
    background: bool = False  # gui (macOS): hand focus back after boot
    display: str | None = None  # gui sessions: X11 DISPLAY (Linux)
    xvfb_pid: int | None = None  # gui sessions: Xvfb we own (Linux headless)
    xvfb_identity: str | None = None  # ps start-time+comm of that Xvfb

    # -- paths ------------------------------------------------------------

    @property
    def dir(self) -> Path:
        return Path(self.session_dir)

    @property
    def socket_path(self) -> Path:
        return self.dir / "server" / "elate"

    @property
    def registry_path(self) -> Path:
        return self.dir / "session.json"

    @property
    def messages_cursor_path(self) -> Path:
        return self.dir / "messages.cursor"

    def touch_activity(self) -> None:
        """Bump the transcript mtime -- the idle baseline the --ttl reaper
        reads -- without writing a log record. Long-running waiters call
        this each poll so a session mid-wait never looks idle to a
        concurrent process's sweep."""
        try:
            (self.dir / "log" / "transcript.jsonl").touch()
        except OSError:
            pass

    def scratch_dir(self) -> Path:
        """The session's private scratch directory, created on first use.

        The canonical collision-free home for an agent's setup files and
        artifacts (concurrent agents sharing one system scratchpad
        overwrite each other). The Emacs process sees it as
        $ELATE_SCRATCH. Created lazily so sandboxes from older elate
        versions gain one too."""
        scratch = self.dir / "scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        return scratch

    def new_screenshot_path(self) -> Path:
        """Where a picture goes by default; microseconds keep two taken
        within a second apart."""
        return (self.dir / "log" /
                f"screenshot-{datetime.now():%Y%m%d-%H%M%S-%f}.png")

    @property
    def init_error_path(self) -> Path:
        return self.dir / "init-error"

    def init_error(self) -> str | None:
        """Startup error recorded by elate-guard, if any."""
        try:
            return self.init_error_path.read_text(encoding="utf-8").strip() or None
        except OSError:
            return None

    @property
    def gui_log_path(self) -> Path:
        return self.dir / "log" / "emacs-gui.log"

    @property
    def stderr_log_path(self) -> Path:
        """TTY sessions' captured Emacs stderr (GUI uses gui_log_path)."""
        return self.dir / "log" / "emacs-stderr.log"

    @property
    def emacs_log_path(self) -> Path:
        """The log carrying this session's Emacs stderr, by ui."""
        return self.gui_log_path if self.ui == "gui" else self.stderr_log_path

    @property
    def clean_install_path(self) -> Path:
        return self.dir / "clean-install.json"

    def clean_install_info(self) -> list[dict[str, Any]] | None:
        """Install records written by elate-clean-install, if any.

        File-based so it works for dead/stopped sessions too."""
        try:
            data = json.loads(self.clean_install_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        installed = data.get("installed")
        return installed if isinstance(installed, list) else None

    # -- channels ---------------------------------------------------------

    def raw(self) -> RawChannel:
        if self.ui == "gui":
            raise ElateError(
                f"session {self.name!r} is a GUI session: there is no raw "
                "terminal channel. Use semantic delivery instead (keys "
                "default/--events, type, mouse); if Emacs is wedged beyond "
                "the semantic channel, stop the session."
            )
        return RawChannel(self.tmux_socket)

    def tmux_attach_argv(self, read_only: bool = False) -> list[str]:
        """argv for ``tmux attach`` into this session's private server.

        Single source of the attach command (mirrors :meth:`raw` owning the
        socket). Raises for GUI sessions (no tmux) and for a tty session
        with no recorded socket (corrupt registry).
        """
        if self.ui == "gui":
            raise ElateError(
                f"session {self.name!r} is a GUI session: there is no tmux "
                "to attach to. Its Emacs window is already on screen; "
                f"capture it with: elate -s {self.name} screenshot"
            )
        if not self.tmux_socket:
            raise ElateError(
                f"session {self.name!r} has no tmux socket recorded"
            )
        argv = ["tmux", "-S", self.tmux_socket, "attach", "-t", TMUX_SESSION]
        if read_only:
            argv.append("-r")
        return argv

    def semantic(self) -> SemanticChannel:
        return SemanticChannel(self.emacsclient, self.socket_path,
                               alive=self.is_alive)

    # -- registry ---------------------------------------------------------

    def save(self) -> None:
        # Replaced in one step: other elate processes read it at any time.
        tmp = self.dir / f"session.json.{secrets.token_hex(4)}"
        tmp.write_text(
            json.dumps(dataclasses.asdict(self), indent=2) + "\n", encoding="utf-8"
        )
        os.replace(tmp, self.registry_path)

    # -- liveness ---------------------------------------------------------

    def is_alive(self) -> bool:
        if self.status != "running":
            return False
        if self.ui == "gui":
            # Identity-checked: a recycled pid (controller restarted after
            # the Emacs died and was reaped) must not read as "alive".
            return gui.pid_alive(self.emacs_pid, self.emacs_identity, "emacs")
        return self.raw().is_pane_alive()

    def is_busy(self, timeout: float = 1.0) -> bool:
        """Alive but not answering the semantic channel promptly."""
        return self.is_alive() and not self.semantic().ping(timeout=timeout)

    def computed_status(self) -> str:
        """Registry status with liveness folded in.

        A crashed Emacs leaves the stored status at "running"; report
        "dead" instead, matching what `list`/`info` show.
        """
        if self.status == "running" and not self.is_alive():
            return "dead"
        return self.status

    def require_alive(self) -> None:
        if not self.is_alive():
            # Registry status may still say "running" for a crashed Emacs;
            # report the computed status, matching `list`/`info`.
            status = "dead" if self.status == "running" else self.status
            postmortem = (
                f" the GUI process log is {self.gui_log_path}"
                if self.ui == "gui" else
                " a screenshot can still capture the final screen of the"
                " dead pane"
            )
            raise SessionDead(
                f"session {self.name!r} is not running"
                f" (status: {status}); see {self.dir}/log for the transcript;"
                + postmortem
            )

    def log(self, event: str, **data: Any) -> None:
        log_event(self.dir, event, data)


# ---------------------------------------------------------------------------
# Registry

def load_session(name: str) -> Session:
    path = sessions_root() / name / "session.json"
    if not path.is_file():
        raise SessionNotFound(f"no session named {name!r} (looked in {path.parent.parent})")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        known = {f.name for f in dataclasses.fields(Session)}
        return Session(**{k: v for k, v in data.items() if k in known})
    except (json.JSONDecodeError, TypeError) as exc:
        raise ElateError(f"corrupt session registry: {path}: {exc}") from exc


def default_owner() -> str | None:
    """Owner tag for a session started without one: $ELATE_OWNER, else
    one derived from the Claude Code session ($CLAUDE_CODE_SESSION_ID)."""
    tag = os.environ.get("ELATE_OWNER", "").strip()
    if tag:
        return tag
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "").strip()
    return f"claude-{sid[:8]}" if sid else None


def creator_pid() -> int | None:
    """The long-lived agent process a new session is attributed to.

    $ELATE_AGENT_PID, else Claude Code's $CLAUDE_PID; the MCP server sets
    $ELATE_AGENT_PID to its harness. None when neither is known -- the
    short-lived CLI process and its shell are useless as a liveness anchor.
    """
    for var in ("ELATE_AGENT_PID", "CLAUDE_PID"):
        value = os.environ.get(var, "").strip()
        if value.isdigit() and int(value) > 1:
            return int(value)
    return None


def creator_state(sess: Session, lineage: set[int]) -> str:
    """"self" (an ancestor of this process started it), "other" (another
    live agent did), "gone" (its creator exited), or "unknown"."""
    if not sess.creator_pid:
        return "unknown"
    if not gui.pid_alive(sess.creator_pid, sess.creator_identity):
        return "gone"
    return "self" if sess.creator_pid in lineage else "other"


def _free_name() -> str:
    """A session name not currently taken under the sessions root.

    Used when `start` is invoked without an explicit name. Short and
    collision-checked so an agent juggling many parallel sessions need
    not invent unique names itself.
    """
    root = sessions_root()
    for _ in range(100):
        candidate = f"elate-{secrets.token_hex(3)}"
        if not (root / candidate).exists():
            return candidate
    raise ElateError("could not allocate a free session name")


def _stopped_since(sess: Session) -> float:
    """Best-effort unix time a non-running session became inert.

    Prefers the explicit ``stopped_at`` written by :func:`stop_session`;
    a crashed session (no clean stop) has none, so fall back to the
    registry file's mtime, then to ``created_at``.
    """
    if sess.stopped_at:
        return sess.stopped_at
    try:
        return sess.registry_path.stat().st_mtime
    except OSError:
        return sess.created_at


def _last_activity(sess: Session) -> float:
    """Best-effort unix time of the session's last command activity.

    Every command logs to the transcript, so its mtime is the idle
    baseline the --ttl deadline counts from."""
    try:
        return (sess.dir / "log" / "transcript.jsonl").stat().st_mtime
    except OSError:
        return sess.created_at


def _comm_hint(sess: Session) -> str | None:
    """Process-name hint for crash-report globbing (advisory)."""
    if sess.emacs_identity and "|" in sess.emacs_identity:
        return Path(sess.emacs_identity.split("|", 1)[1]).name
    if sess.emacs:
        return Path(sess.emacs).name
    return None


def crash_signal(sess: Session) -> str | None:
    """Fatal signal grepped from the session's own Emacs log (cheap)."""
    from . import crash
    return crash.signal_from_log(sess.emacs_log_path)


def died_during(sess: Session, grace: float = 0.5) -> bool:
    """True if the session is (or becomes within GRACE) not alive.

    A semantic-channel transport error means the emacsclient socket is
    gone; the Emacs is usually already dead, but liveness can lag a hair
    behind (a TTY's tmux pane is marked dead only once tmux reaps its
    child). Poll briefly so a crash mid-eval is reported as a death rather
    than an opaque transport error.

    An already-dead session returns immediately; only the brief tmux-lag
    window costs anything, so GRACE is small -- a transport error that is
    NOT a death (an over-the-argv-limit payload, a missing emacsclient, an
    unparseable reply) waits at most GRACE before the real error surfaces.
    """
    deadline = time.monotonic() + grace
    while True:
        if not sess.is_alive():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def crash_enrichment(sess: Session) -> dict[str, Any]:
    """Best-effort {signal?, crash_report?} for a dead session.

    Combines the signal from the session's own stderr/GUI log with the OS
    crash-report path (macOS .ips / Linux coredumpctl) attributed to its
    pid. Never raises -- diagnostics must not mask the death itself.
    """
    from . import crash
    out: dict[str, Any] = {}
    signal_name = crash_signal(sess)
    try:
        report = crash.find_crash_report(sess.emacs_pid, _comm_hint(sess),
                                         sess.created_at)
    except Exception:
        report = None
    if report:
        out["crash_report"] = report["path"]
        signal_name = signal_name or report.get("signal")
    if signal_name:
        out["signal"] = signal_name
    return out


def death_message(enrich: dict[str, Any]) -> str:
    """Human one-liner for a dead session from a crash_enrichment dict."""
    msg = "session died"
    if enrich.get("signal"):
        msg += f" ({enrich['signal']})"
    if enrich.get("crash_report"):
        msg += f"; crash report: {enrich['crash_report']}"
    return msg


def _orphan_count(sess: Session) -> int:
    """Leaked descendants in a live GUI session's process group (0 for TTY).

    Excludes Emacs itself (the group leader); a non-zero count flags
    subprocesses Emacs spawned and left running.
    """
    if sess.ui != "gui" or not sess.emacs_pgid:
        return 0
    try:
        return gui.count_group(sess.emacs_pgid, sess.created_at,
                               exclude={sess.emacs_pid, sess.emacs_pgid})
    except Exception:
        return 0


def init_error_failure(sess: Session, init_error: str) -> str:
    """The `start` failure message for startup code that signalled."""
    return (
        f"startup code signalled an error: {init_error}\n"
        f"The session {sess.name!r} is still running so you can inspect it "
        f"(elate -s {sess.name} messages / eval); stop it with "
        f"`elate stop {sess.name}`. Start with --allow-init-error to accept "
        "a failing startup.")


def session_processes(sess: Session, include_emacs: bool = False,
                      table: dict[int, procs.Proc] | None = None,
                      ) -> list[procs.Proc]:
    """The processes SESS's Emacs started (see :mod:`elate.procs`).

    The Emacs pid seeds the walk only while the session is alive -- a dead
    session's recorded pid may have been recycled -- so for a dead or
    stopped session only environment-marked leftovers are found. Emacs
    itself is excluded unless INCLUDE_EMACS.
    """
    table = procs.process_table() if table is None else table
    root = sess.emacs_pid if sess.is_alive() else None
    seeds = [root]
    if sess.ui == "gui" and sess.emacs_pgid and root:
        seeds += [p.pid for p in table.values() if p.pgid == sess.emacs_pgid]
    tree = procs.session_tree(seeds, str(sess.dir / "scratch"),
                              sess.created_at, table)
    if not include_emacs:
        tree = [p for p in tree if p.pid != root]
    return tree


def _reap_tree(sess: Session, known: list[procs.Proc]) -> list[dict[str, Any]]:
    """Kill what is left of KNOWN plus anything else still marked as SESS's.

    Called once Emacs is gone: KNOWN is the tree snapshotted while it was
    alive (its children are reparented, and so unreachable by parent pid,
    after it exits). Returns ``[{pid, command}]`` of what was signalled.
    """
    table = procs.process_table()
    survivors = procs.still_alive(known, table)
    extra = procs.session_tree([p.pid for p in survivors],
                               str(sess.dir / "scratch"), sess.created_at,
                               table)
    targets = {p.pid: p for p in survivors + extra
               if p.pid not in (sess.xvfb_pid,)}
    killed = procs.kill_all(list(targets.values()))
    return [{"pid": p.pid, "command": p.command[:200]} for p in killed]


def list_sessions(creators: bool = True) -> list[dict[str, Any]]:
    """Scan the sessions directory; report each session with live status.

    CREATORS adds creator_state for running sessions (one process-table
    scan); internal sweeps that only need statuses skip it."""
    root = sessions_root()
    out: list[dict[str, Any]] = []
    if not root.is_dir():
        return out
    now = time.time()
    lineage: set[int] | None = None
    for entry in sorted(root.iterdir()):
        if not (entry / "session.json").is_file():
            continue
        try:
            sess = load_session(entry.name)
        except ElateError as exc:
            out.append({"name": entry.name, "alive": False,
                        "status": "corrupt", "error": str(exc)})
            continue
        alive = sess.is_alive()
        status = "running" if alive else ("dead" if sess.status == "running" else sess.status)
        record = {
            "name": sess.name,
            "ui": sess.ui,
            "alive": alive,
            "status": status,
            "emacs_version": sess.emacs_version,
            "uptime": round(now - sess.created_at, 1) if alive else None,
            # Seconds since the session went inert, so heavy parallel
            # runs can tell stale stopped sessions from fresh ones.
            "idle_for": None if alive else round(now - _stopped_since(sess), 1),
            "session_dir": sess.session_dir,
        }
        if sess.owner:
            record["owner"] = sess.owner
        if alive and creators:
            if lineage is None:
                lineage = procs.own_lineage(procs.process_table())
            record["creator_state"] = creator_state(sess, lineage)
            if sess.creator_pid:
                record["creator_pid"] = sess.creator_pid
        if sess.ttl:
            record["ttl"] = sess.ttl
            if alive:
                record["expires_in"] = round(
                    max(0.0, sess.ttl - (now - _last_activity(sess))), 1)
        if status == "dead":
            # Cheap signal only (the session's own log); the full crash-report
            # lookup stays in session_info to keep `list` light.
            signal_name = crash_signal(sess)
            if signal_name:
                record["signal"] = signal_name
        orphans = _orphan_count(sess) if alive else 0
        if orphans:
            record["orphans"] = orphans
        out.append(record)
    return out


def select_status(sessions: list[dict[str, Any]], status: str | None,
                  ) -> dict[str, Any]:
    """The "sessions" with STATUS: "running", "stopped" (all that do not
    run), or "all". None leaves out only those that were stopped, not dead
    or corrupt ones, and adds their number as "stopped"."""
    if status is None:
        kept = [s for s in sessions if s["status"] != "stopped"]
        return {"sessions": kept, "stopped": len(sessions) - len(kept)}
    return {"sessions": [s for s in sessions if status == "all"
                         or (s["status"] == "running") == (status == "running")]}


# ---------------------------------------------------------------------------
# Lifecycle

def find_emacsclient(emacs_path: str) -> str | None:
    """The emacsclient installed with EMACS_PATH, else the one on PATH."""
    directory = Path(emacs_path).parent
    # A self-contained Emacs.app has it in Contents/MacOS/bin.
    for client in (directory / "emacsclient", directory / "bin/emacsclient"):
        if client.is_file():
            return str(client)
    return shutil.which("emacsclient")


def _resolve_emacs(emacs: str | None) -> tuple[str, str]:
    """Resolve the emacs binary (or macOS app bundle) and its emacsclient."""
    emacs_path = emacs or shutil.which("emacs")
    if not emacs_path:
        raise NotRunnable("no emacs binary found (use --emacs PATH)")
    emacs_path = emacs_binary(emacs_path)
    if not shutil.which(emacs_path):
        raise NotRunnable(f"not an executable emacs binary: {emacs_path}")
    client = find_emacsclient(emacs_path)
    if not client:
        raise NotRunnable(f"no emacsclient found next to {emacs_path}, in "
                          "bin/ there, or on PATH")
    return emacs_path, client


def _force_cleanup(sess: Session) -> None:
    """Kill whatever processes a (possibly half-dead) session left behind.

    Pid kills are identity-checked: after a controller restart a stale
    registry pid may have been recycled by an unrelated process, which
    must not be signalled.
    """
    if sess.ui == "gui":
        gui.terminate_pid(sess.emacs_pid, identity=sess.emacs_identity,
                          comm_hint="emacs")
        gui.terminate_pid(sess.xvfb_pid, identity=sess.xvfb_identity,
                          comm_hint="xvfb")
        # SIGKILL any grandchildren still in Emacs's process group: GUI
        # Emacs leads its own group but os.kill above signals only the one
        # pid, so a backgrounded subprocess would otherwise survive (TTY
        # avoids this -- tmux kill-server reaps the whole pane group).
        gui.reap_group(sess.emacs_pgid, sess.created_at)
    else:
        sess.raw().kill_server()
        from . import record as _record  # local: keep module load light

        _record.reap_orphan(sess)
    _reap_tree(sess, [])


def start_session(
    name: str | None = None,
    *,
    emacs: str | None = None,
    config: str = "minimal",
    init_file: str | None = None,
    loads: Sequence[str] = (),
    requires: Sequence[str] = (),
    evals: Sequence[str] = (),
    eval_files: Sequence[str] = (),
    profiles: Sequence[str] = (),
    home_seed: str | None = None,
    env: dict[str, str] | None = None,
    cols: int = 120,
    rows: int = 36,
    ui: str = "tty",
    headless: bool = False,
    replace: bool = False,
    owner: str | None = None,
    ttl: float | None = None,
    monitor: str | int | None = None,
    position: tuple[int, int] | None = None,
    background: bool | None = None,
) -> Session:
    if ttl is not None and ttl < 30:
        raise NotRunnable(
            f"implausible --ttl {ttl:g}s (minimum 30s): the TTL is an idle "
            "deadline after which the session is stopped AND purged")
    if owner is None:
        owner = default_owner()
    if name is None:
        name = _free_name()
    if not _NAME_RE.match(name):
        raise NotRunnable(f"invalid session name: {name!r}")
    if env:
        with rejecting():
            sandbox.validate_env(env)
    if cols < 10 or rows < 4:
        # Same bounds as resize_session; without this, sizes like 0x0
        # reach tmux/the frame code and die with a cryptic boot error.
        raise NotRunnable(f"implausible size {cols}x{rows} (minimum 10x4)")
    if ui not in ("tty", "gui"):
        raise NotRunnable(f"unknown ui {ui!r} (use 'tty' or 'gui')")
    if headless and ui != "gui":
        raise NotRunnable("--headless requires --ui gui")
    if (monitor is not None or position is not None or background) \
            and ui != "gui":
        raise NotRunnable("--monitor/--position/--background require --ui gui")
    if isinstance(monitor, str):
        if not monitor.strip():
            raise NotRunnable("--monitor needs a name or an index")
        if monitor.strip().isdigit():
            monitor = int(monitor)
    if isinstance(monitor, int) and monitor < 0:
        raise NotRunnable(f"--monitor index must be >= 0, got {monitor}")
    if background is None:
        background = ui == "gui" and os.environ.get(
            "ELATE_GUI_BACKGROUND", "") not in ("", "0")
    session_dir = sessions_root() / name

    if (session_dir / "session.json").is_file():
        old = load_session(name)
        if old.is_alive():
            if not replace:
                raise SessionExists(f"session {name!r} is already running")
            # --replace over a LIVE session: stop_session already does the
            # full terminate + reap (kill-emacs / signal escalation /
            # reaping), so it also covers what _force_cleanup would.
            stop_session(name)
        else:
            # Stale/dead/stopped leftover: force-clean surviving processes.
            _force_cleanup(old)
        shutil.rmtree(session_dir)
    elif session_dir.exists():
        shutil.rmtree(session_dir)

    emacs_path, client_path = _resolve_emacs(emacs)
    if init_file:
        # An init file implies config 'init-file' (the documented
        # convenience over the 'minimal' default) -- but it must not
        # silently override an explicitly conflicting mode: 'bare'
        # means "no init", 'clean-install' means "install, don't
        # load-path inject", and a quiet downgrade would fake-pass
        # exactly the checks those modes exist for.
        if config not in ("minimal", "init-file"):
            raise NotRunnable(
                f"an init file conflicts with config {config!r}: an init "
                "file implies config 'init-file'; drop one of the two")
        config = "init-file"
    session_dir.mkdir(parents=True)

    try:
        with rejecting():
            emacs_args = sandbox.build_sandbox(
                session_dir,
                config=config,
                init_file=init_file,
                loads=loads,
                requires=requires,
                evals=evals,
                eval_files=eval_files,
                profiles=profiles,
                home_seed=home_seed,
                ui=ui,
                cols=cols,
                rows=rows,
                monitor=monitor,
                position=position,
            )
        if ui == "tty":
            # tmux options must be in place before the pane is created, so
            # an instantly crashing Emacs still leaves a post-mortem pane.
            tmux_conf = session_dir / "tmux.conf"
            tmux_conf.write_text(
                "set -g status off\nset -g remain-on-exit failed\n",
                encoding="utf-8",
            )
    except ElateError:
        # Nothing registered yet: do not leave an orphan directory behind.
        shutil.rmtree(session_dir, ignore_errors=True)
        raise

    sess = Session(
        name=name,
        session_dir=str(session_dir),
        emacs=emacs_path,
        emacsclient=client_path,
        config=config,
        ui=ui,
        # The tmux socket lives inside the sandbox so equally-named
        # sessions under different sessions roots can never collide.
        tmux_socket=str(session_dir / "tmux.sock") if ui == "tty" else "",
        cols=cols,
        rows=rows,
        created_at=time.time(),
        status="starting",
        init_file=init_file,
        loads=list(loads),
        requires=list(requires),
        evals=list(evals),
        env=dict(env or {}),
        headless=headless,
        owner=owner,
        ttl=ttl,
        creator_pid=creator_pid(),
        monitor=monitor,
        position=list(position) if position is not None else None,
        background=bool(background),
    )
    sess.creator_identity = gui.proc_identity(sess.creator_pid)
    sess.save()
    sess.log("start", emacs=emacs_path, args=emacs_args, config=config,
             ui=ui, size=[cols, rows])

    try:
        if ui == "gui":
            _boot_gui(sess, emacs_args)
        else:
            _boot_tty(sess, emacs_args, tmux_conf)
    except ElateError:
        raise
    except BaseException:
        # Interrupted mid-boot (Ctrl-C, SIGTERM): the half-started Emacs
        # must not outlive the command that started it.
        sess.status = "failed"
        sess.save()
        _force_cleanup(sess)
        raise

    sess.status = "running"
    sess.save()
    init_error = sess.init_error()
    sess.log("started", pid=sess.emacs_pid, version=sess.emacs_version,
             init_error=init_error)
    return sess


def _boot_tty(sess: Session, emacs_args: list[str], tmux_conf: Path) -> None:
    env = sandbox.environment(sess.dir, sess.env, name=sess.name)
    # Quote BOTH sides: keys are validated to POSIX names upstream, but
    # quoting here is defense-in-depth so nothing can inject into the shell
    # command tmux runs even if a bad key ever slips past validation.
    env_prefix = " ".join(
        f"{shlex.quote(k)}={shlex.quote(v)}" for k, v in env.items())
    # Redirect Emacs's stderr to a file (absolute path -- tmux's cwd is the
    # controller's, not the sandbox): module panics / GC warnings / the
    # fatal-signal line move off the pane into a tailable log (`elate logs`,
    # and crash.signal_from_log reads it), and the TUI screenshot stays clean.
    command = "exec env {} {} {} 2> {}".format(
        env_prefix, shlex.quote(sess.emacs),
        " ".join(shlex.quote(a) for a in emacs_args),
        shlex.quote(str(sess.stderr_log_path)),
    )

    raw = sess.raw()
    try:
        raw.new_session(command, sess.cols, sess.rows, config_file=str(tmux_conf))
        _wait_for_agent(sess, raw.is_pane_alive)
        info = sess.semantic().rpc("emacs-info", timeout=10.0)
    except ElateError as exc:
        sess.status = "failed"
        sess.save()
        crash = _crash_report(raw)
        info = raw.pane_info()
        exc = ElateError(f"{exc}" + _startup_diagnosis(
            sess, exc, int(info["pane_pid"] or 0) if info else None))
        stderr_tail = gui.log_tail(sess.stderr_log_path, lines=20)
        sess.log("start-failed", error=str(exc), crash=crash, stderr=stderr_tail)
        raw.kill_server()
        # Keep the underlying cause: e.g. tmux refusing a unix-socket path
        # longer than ~104 bytes is invisible in the (empty) screen capture;
        # a module panic / fatal signal now lands in the stderr log, not the
        # pane, so surface its tail too.
        raise ElateError(
            f"session {sess.name!r} failed to start: {exc}\n"
            f"Last screen:\n{crash}\nstderr tail:\n{stderr_tail}"
        ) from None

    sess.emacs_pid = int(info.get("pid") or 0) or None
    sess.emacs_version = info.get("version")


class _StartupTimeout(ElateError):
    """Emacs is running but its agent never answered."""


def _startup_diagnosis(sess: Session, exc: ElateError, pid: int | None) -> str:
    """What is known about a failed start beyond EXC, as message text.

    PID is the process elate launched, which can be a script around Emacs.
    """
    from . import diagnostics

    text = ""
    init_error = sess.init_error()
    if init_error:
        text += f"\nstartup error: {init_error}"
    if not isinstance(exc, _StartupTimeout) or not pid:
        return text
    tree = procs.session_tree([pid], str(sess.dir / "scratch"),
                              sess.created_at, procs.process_table())
    emacs = [p.pid for p in tree
             if "emacs" in Path(p.command.split(" ")[0]).name.lower()]
    sample = diagnostics.sample_process(emacs[0] if emacs else pid, secs=1)
    if not sample["available"]:
        return text + f"\nno native stack: {sample['reason']}"
    path = sess.dir / "log" / "startup-sample.txt"
    path.write_text(sample["backtrace"] + "\n", encoding="utf-8")
    stack = diagnostics.main_stack(sample)
    text += f"\nEmacs is still running; {diagnostics.blocked_in(stack)}. "
    return (f"{text}Native stack, innermost first: "
            f"{' < '.join(diagnostics.emacs_frames(stack)[:-16:-1])}\n"
            f"(all threads: {path})")


def _exit_reason(sess: Session, returncode: int) -> str:
    """Why a GUI Emacs that exited during startup died, as message text."""
    from . import crash

    enrich = crash_enrichment(sess)
    report = enrich.get("crash_report")
    sig = enrich.get("signal") or crash.exit_signal(returncode)
    text = f" ({sig or f'exit status {returncode}'})"
    if report:
        text += f"; crash report: {report}"
    # Without a report nothing tells this cause of a SIGKILL from others.
    if sys.platform == "darwin" and sig and (
            "Code Signature" in sig or (sig == "SIGKILL" and not report)):
        text += (
            "\nIf the binary was overwritten in place while an old process "
            "still ran it, macOS kills every new launch for an invalid code "
            "signature: stop that process, delete the binary and install it "
            "again")
    return text


def _boot_gui(sess: Session, emacs_args: list[str]) -> None:
    proc = None
    try:
        if sess.headless:
            # Size the virtual screen to the requested frame (generous
            # cell estimate) so --size is not clamped by the default
            # 1280x800 screen.  [Linux-only; runtime-unverified on macOS.]
            screen = f"{max(1280, sess.cols * 12)}x{max(800, sess.rows * 28)}x24"
            sess.xvfb_pid, sess.display = gui.start_xvfb(sess.dir, screen=screen)
            sess.xvfb_identity = gui.proc_identity(sess.xvfb_pid)
            sess.save()
        front = _focus_owner() if sess.background else None
        proc = gui.spawn_emacs(
            sess.emacs, emacs_args,
            sandbox.environment(sess.dir, sess.env, name=sess.name),
            sess.gui_log_path, display=sess.display,
        )
        sess.emacs_pid = proc.pid
        # start_new_session=True makes the spawned Emacs its own group
        # leader, so its pgid == pid. Descendants inherit the pgid even if
        # a wrapper forks and the agent's reported pid (below) differs, so
        # this is the handle for reaping orphaned grandchildren at teardown.
        sess.emacs_pgid = proc.pid
        sess.emacs_identity = gui.proc_identity(proc.pid)
        sess.save()

        # A wrapper script may exec (keeping the pid) or fork-and-exit
        # (e.g. a launcher that backgrounds the real Emacs): when the
        # spawned process exits during startup, allow a grace window for
        # the socket to appear before declaring the boot dead.  The
        # agent's own emacs-info pid below is authoritative either way.
        exited_at: float | None = None

        def alive() -> bool:
            nonlocal exited_at
            if proc.poll() is None:
                return True
            if exited_at is None:
                exited_at = time.monotonic()
            return time.monotonic() - exited_at < 5.0

        _wait_for_agent(sess, alive)
        info = sess.semantic().rpc("emacs-info", timeout=10.0)
        if front is not None:
            # --background: the new frame may take the focus (on macOS
            # Emacs activates itself while it starts up); give it back.
            _restore_focus(sess, front, {proc.pid,
                                         int(info.get("pid") or 0)})
    except ElateError as exc:
        sess.status = "failed"
        sess.save()
        crash = gui.log_tail(sess.gui_log_path)
        error = str(exc)
        if proc is not None and proc.returncode:
            error += _exit_reason(sess, proc.returncode)
        error += _startup_diagnosis(sess, exc, sess.emacs_pid)
        sess.log("start-failed", error=error, crash=crash)
        _force_cleanup(sess)
        raise ElateError(
            f"session {sess.name!r} failed to start: {error}\n"
            f"GUI process log tail:\n{crash}"
        ) from None

    pid = int(info.get("pid") or 0) or sess.emacs_pid
    sess.emacs_pid = pid  # wrapper forked: the agent's pid is the real one
    # Re-record the identity now that startup is over: an exec-chain
    # launcher (e.g. the emacsformacosx.com binary execs a per-arch
    # child) renames the command between spawn and here while keeping
    # the pid, so the spawn-time comm would mismatch forever after.
    sess.emacs_identity = gui.proc_identity(pid) or sess.emacs_identity
    sess.emacs_version = info.get("version")


def _focus_owner() -> int | None:
    """The frontmost app to hand focus back to, unless it is a session's
    own Emacs (a parallel run's frame must not become the "previous" app)."""
    pid = gui.frontmost_app_pid()
    if pid is None:
        return None
    for entry in list_sessions(creators=False):
        if entry.get("status") != "running" or entry.get("ui") != "gui":
            continue
        try:
            if load_session(entry["name"]).emacs_pid == pid:
                return None
        except ElateError:
            continue
    return pid


def _restore_focus(sess: Session, front: int, ours: set[int]) -> None:
    """Re-activate FRONT whenever one of OURS takes the focus, for ~1.5s."""
    deadline = time.monotonic() + 1.5
    restored = False
    settled = 0
    while time.monotonic() < deadline and settled < 3:
        now = gui.frontmost_app_pid()
        if now in ours:
            restored = gui.activate_app(front) or restored
            settled = 0
        else:
            settled += 1
        time.sleep(0.1)
    sess.log("background", previous=front, restored=restored,
             frontmost=gui.frontmost_app_pid())


def _wait_for_agent(sess: Session, alive, timeout: float = STARTUP_TIMEOUT) -> None:
    """Wait until the agent socket answers; ALIVE() reports process health."""
    deadline = time.monotonic() + timeout
    sem = sess.semantic()
    while time.monotonic() < deadline:
        if sess.socket_path.exists() and sem.ping(timeout=2.0):
            return
        if not alive():
            raise ElateError("Emacs exited during startup")
        time.sleep(0.1)
    raise _StartupTimeout(f"agent did not come up within {timeout:g}s")


def _crash_report(raw: RawChannel) -> str:
    try:
        return raw.capture_pane().rstrip("\n")
    except ElateError:
        return "(no screen capture available)"


def stop_session(name: str, via: str | None = None,
                 purge: bool = False) -> dict[str, Any]:
    """Stop session NAME; with PURGE also delete its sandbox afterwards.

    With PURGE a corrupt registry (unreadable session.json) is purged the
    way ``purge NAME`` would, instead of failing to load.
    """
    try:
        sess = load_session(name)
    except SessionNotFound:
        # Stopping a session that does not exist is a no-op success, so
        # `stop` (and `stop --all`, replace, cleanup loops) is idempotent.
        return {"name": name, "stopped": False, "was_alive": False,
                "reason": "no such session",
                **({"purged": False} if purge else {})}
    except ElateError:
        if not purge:
            raise
        gone = purge_sessions([name])
        return {"name": name, "stopped": False, "was_alive": False,
                "reason": "corrupt registry", "purged": bool(gone["purged"]),
                "freed_bytes": gone["freed_bytes"]}
    was_alive = sess.is_alive()
    # Snapshot the tree while Emacs still parents it: once Emacs exits its
    # children are reparented and only the environment marker finds them.
    tree = session_processes(sess)
    if was_alive:
        try:
            sess.semantic().eval_raw("(kill-emacs)", timeout=3.0)
        except (EvalTimeout, TransportError):
            pass  # fall through to a hard kill
    if sess.ui == "gui":
        # Give kill-emacs a moment, then escalate (TERM -> KILL).  The
        # escalation grace is short: the clean-exit window was already
        # spent here (avoids ~6s of doubled grace on a wedged Emacs).
        # Kills are identity-checked against pid reuse.
        deadline = time.monotonic() + 3.0
        while (time.monotonic() < deadline
               and gui.pid_alive(sess.emacs_pid, sess.emacs_identity, "emacs")):
            time.sleep(0.1)
        gui.terminate_pid(sess.emacs_pid, grace=1.0,
                          identity=sess.emacs_identity, comm_hint="emacs")
        gui.terminate_pid(sess.xvfb_pid, identity=sess.xvfb_identity,
                          comm_hint="xvfb")
        # Reap orphaned grandchildren left in Emacs's process group (see
        # _force_cleanup): killing the one Emacs pid does not take them.
        reaped = gui.reap_group(sess.emacs_pgid, sess.created_at)
    else:
        reaped = []
        sess.raw().kill_server()
        # Killing the tmux server EOFs a healthily attached recorder
        # helper; one attached to a crashed (remain-on-exit) pane is
        # orphaned instead -- reap it so stop never leaves a recorder.
        from . import record as _record  # local: keep module load light

        _record.reap_orphan(sess)
    killed = _reap_tree(sess, tree)
    sess.status = "stopped"
    sess.stopped_at = time.time()
    sess.save()
    sess.log("stop", was_alive=was_alive,
             **({"killed": killed} if killed else {}),
             **({"via": via} if via else {}))
    result = {"name": name, "stopped": True, "was_alive": was_alive}
    if reaped:
        result["reaped"] = reaped
    if killed:
        result["killed"] = killed
    if purge:
        gone = purge_sessions([name])
        result["purged"] = bool(gone["purged"])
        result["freed_bytes"] = gone["freed_bytes"]
    return result


# signal name -> signal, for the GUI interrupt path (TTY uses raw C-g).
# SIGINT is NOT C-g for a GUI-only Emacs: with no frame on the controlling
# tty, Emacs's interrupt_signal handler calls kill-emacs -- a clean,
# forensics-free shutdown. The C-g-like recovery is "auto": SIGUSR2 trips
# the `debug-on-event' default (which interrupts even a tight elisp loop),
# then a `debug abort' unwinds the debugger back to top level.
_INTERRUPT_SIGNALS = {"auto": signal.SIGUSR2, "usr2": signal.SIGUSR2,
                      "int": signal.SIGINT}


def interrupt_session(name: str, sig: str = "auto",
                      via: str | None = None) -> dict[str, Any]:
    """Poke a wedged-but-alive session without killing it.

    TTY: send raw C-g over tmux -- works even when the semantic channel
    is blocked, exactly as `keys C-g --raw` does. Code that C-g cannot
    quit (a timer, anything under `inhibit-quit') is then broken off as
    in a GUI session's `sig="auto"`; `sig` is ignored. GUI: there is no
    raw channel, so signal the Emacs process instead.
    `sig="auto"` (default) is the C-g-like recovery: SIGUSR2 breaks the
    running code into the Lisp debugger, and as soon as the semantic
    channel answers again a scheduled `top-level` unwinds the debugger --
    the reply carries "recovered" and "depth_after" (0 = back at top
    level). `sig="usr2"` sends only the signal, parking Emacs in the
    debugger so a follow-up `debug show` reveals *where* it was stuck.
    `sig="int"` sends SIGINT, which TERMINATES a GUI-only Emacs (no tty
    frame means Emacs treats it as a quit request, not C-g) -- only useful
    as a deliberate shutdown.
    """
    sess = load_session(name)
    sess.require_alive()
    if sess.ui == "gui":
        signum = _INTERRUPT_SIGNALS.get(sig)
        if signum is None:
            raise UsageError(
                f"unknown interrupt signal {sig!r}; use one of: "
                f"{', '.join(_INTERRUPT_SIGNALS)}")
        delivered = gui.signal_pid(sess.emacs_pid, signum,
                                   identity=sess.emacs_identity,
                                   comm_hint="emacs")
        if not delivered:
            raise ElateError(
                f"could not signal Emacs pid {sess.emacs_pid} for session "
                f"{name!r}; it may have just exited")
        how = signum.name  # "SIGINT" / "SIGUSR2"
        sess.log("interrupt", ui=sess.ui, signal=how, mode=sig,
                 **({"via": via} if via else {}))
        result = {"name": name, "ui": sess.ui, "delivered": how}
        if sig == "auto":
            result.update(_recover_from_usr2(sess))
        return result
    sess.raw().send_kbd("C-g")
    sess.log("interrupt", ui=sess.ui, signal="raw-C-g",
             **({"via": via} if via else {}))
    result = {"name": name, "ui": sess.ui, "delivered": "raw-C-g"}
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            probe = sess.semantic().rpc("idle", timeout=1.0)
            if probe.get("in-debugger"):
                result["in_debugger"] = True
            return {**result, "recovered": True,
                    "depth_after": probe.get("recursion-depth")}
        except EvalTimeout:
            pass
        except (TransportError, RpcError):
            return {**result, "recovered": False}
        time.sleep(0.2)
    if any("emergency escape" in line for line in screen_lines(sess)):
        # A second C-g made Emacs ask "Auto-save?" and "Abort?" on the
        # terminal; it reads nothing else until both are answered.
        sess.raw().type_text("n\nn\n")
    if not gui.signal_pid(sess.emacs_pid, signal.SIGUSR2, comm_hint="emacs"):
        return {**result, "recovered": False}
    sess.log("interrupt", ui=sess.ui, signal="SIGUSR2",
             **({"via": via} if via else {}))
    return {**result, "delivered": "raw-C-g + SIGUSR2",
            **_recover_from_usr2(sess)}


def _recover_from_usr2(sess: Session) -> dict[str, Any]:
    """Finish an `interrupt auto`: unwind the debugger SIGUSR2 opened.

    Waits for the semantic channel to answer (the signal must first break
    the running code into the debugger's recursive edit, where server
    filters run again), then schedules the `top-level` throw -- and
    re-checks: if the wedged form finished on its own between the signal
    and the first abort, the debugger entry the SIGUSR2 queued can land
    *after* that abort, so keep aborting until an idle probe confirms
    the debugger is really gone. Best effort: a session that never
    answers (or never leaves the debugger) reports recovered=False and
    is a case for `stop`.
    """
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if not sess.semantic().ping(timeout=1.0):
            time.sleep(0.2)
            continue
        try:
            debug_session(sess, "abort")
            probe = sess.semantic().rpc("idle", timeout=1.0)
        except (EvalTimeout, TransportError, RpcError):
            break
        if not probe.get("in-debugger"):
            return {"recovered": True,
                    "depth_after": probe.get("recursion-depth")}
        time.sleep(0.2)
    return {"recovered": False}


def _dir_size(path: Path) -> int:
    """Total file bytes under path (best effort; 0 on any trouble)."""
    total = 0
    try:
        for p in path.rglob("*"):
            try:
                if p.is_file() and not p.is_symlink():
                    total += p.stat().st_size
            except OSError:
                continue
    except OSError:
        pass
    return total


def purge_sessions(names: Sequence[str] | None = None,
                   all_sessions: bool = False,
                   stopped_older_than: float | None = None,
                   name_glob: str | None = None,
                   name_prefix: str | None = None,
                   owner: str | None = None) -> dict[str, Any]:
    """Delete the sandbox directories of sessions that are not running.

    ``stopped_older_than`` (seconds) restricts the sweep to sessions that
    have been inert at least that long (by their ``idle_for``); fresher
    ones are reported under ``skipped_recent`` and left alone, so a heavy
    parallel run can GC stale sandboxes without touching just-stopped
    ones.  It composes with both explicit names and ``all_sessions``,
    and on its own it is a selector: every non-running session at least
    that old is purged.

    Running sessions are NEVER purged: naming one is a loud error, and
    under ``all_sessions`` they are skipped and reported.  Before the
    sandbox is removed, non-running sessions get the same force-cleanup
    as ``stop`` (identity-checked pid kills, tmux kill-server, recorder
    reaping), so a half-dead tmux server or recorder helper cannot
    outlive its socket directory.  Corrupt registries (unreadable
    session.json) get a best-effort ``tmux -S <dir>/tmux.sock
    kill-server`` instead, then the same removal.

    Only directories directly under :func:`sessions_root` are deleted --
    the registry's stored ``session_dir`` is deliberately not trusted
    with an ``rmtree``.  A session-dir entry that is itself a symlink
    (something elate never creates) is not followed: the link itself is
    removed, the target is preserved, and the report says so.

    Like the rest of elate, purge assumes a single controller: a
    concurrent ``start`` of a name just classified as not-running can
    race the removal (same disposition as the record-start TOCTOU).
    """
    filtered = (name_glob is not None or name_prefix is not None
                or owner is not None)
    if (not names and not all_sessions and not filtered
            and stopped_older_than is None):
        raise ElateError(
            "purge needs explicit session names, --all, --glob, "
            "--name-prefix, --owner, or --stopped-older-than (purge --all "
            "removes every stopped/dead sandbox)")
    if names and filtered:
        raise ElateError(
            "purge: --glob/--name-prefix/--owner select by pattern and "
            "cannot be combined with explicit session names")
    root = sessions_root()
    listing = {s["name"]: s for s in list_sessions(creators=False)}
    if names:
        names = list(dict.fromkeys(names))  # dedupe, keep order
        unknown = [n for n in names if n not in listing]
        if unknown:
            raise SessionNotFound(
                f"no session named {', '.join(repr(n) for n in unknown)} "
                f"(looked in {root})")
        targets = [listing[n] for n in names]
        running = [t["name"] for t in targets if t["status"] == "running"]
        if running:
            raise ElateError(
                f"session(s) still running: {', '.join(running)} -- purge "
                "never removes a running session; stop first "
                "(elate stop NAME)")
    else:
        # --all / --glob / --name-prefix are bulk selectors: a running match
        # is skipped and reported (never a hard error, unlike a named one).
        targets = list(listing.values())
        if name_glob is not None:
            targets = [t for t in targets
                       if fnmatch.fnmatch(t["name"], name_glob)]
        if name_prefix is not None:
            targets = [t for t in targets
                       if t["name"].startswith(name_prefix)]
        if owner is not None:
            # A corrupt registry has no owner field to compare; leave it
            # to the un-filtered selectors rather than guess.
            targets = [t for t in targets if t.get("owner") == owner]
    purged: list[dict[str, Any]] = []
    skipped: list[str] = []
    too_young: list[str] = []
    freed = 0
    for entry in targets:
        if entry["status"] == "running":
            skipped.append(entry["name"])
            continue
        if stopped_older_than is not None:
            idle = entry.get("idle_for")
            if idle is None and entry["status"] == "corrupt":
                # Corrupt registries have no idle_for; fall back to the
                # registry file's mtime so the age filter still applies.
                try:
                    idle = time.time() - (root / entry["name"]
                                          / "session.json").stat().st_mtime
                except OSError:
                    idle = None
            if idle is not None and idle < stopped_older_than:
                too_young.append(entry["name"])
                continue
        path = root / entry["name"]
        if entry["status"] == "corrupt":
            # No loadable registry: kill any tmux server still bound to
            # the sandbox's conventional socket path, best effort.
            sock = path / "tmux.sock"
            if sock.exists():
                try:
                    RawChannel(str(sock)).kill_server()
                except ElateError:
                    pass  # no tmux on PATH etc.: still purge the files
        else:
            try:
                _force_cleanup(load_session(entry["name"]))
            except ElateError:
                pass  # already gone / unreadable mid-scan: still purge
        if path.is_symlink():
            # A hand-made symlinked session dir (elate never creates
            # one): rmtree refuses symlinks, and following the link
            # would escape sessions_root. Remove the link itself; the
            # target -- and everything in it -- is preserved, and the
            # report must not pretend otherwise (no freed bytes).
            try:
                path.unlink()
            except OSError:
                pass
            purged.append({
                "name": entry["name"], "status": entry["status"],
                "note": "session dir was a symlink; removed the link, "
                        "kept the target"})
            continue
        freed += _dir_size(path)
        shutil.rmtree(path, ignore_errors=True)
        purged.append({"name": entry["name"], "status": entry["status"]})
    return {"purged": purged, "skipped_running": skipped,
            "skipped_recent": too_young, "freed_bytes": freed}


# ---------------------------------------------------------------------------
# TTL reaping

# Minimum seconds between opportunistic sweeps: every CLI invocation and MCP
# tool call offers to sweep, so without a throttle a busy multi-agent run
# would pay a full registry scan per command.
REAP_THROTTLE = 60.0

# Stopped/dead sandboxes older than this are purged by the same sweep.
# $ELATE_PURGE_AFTER overrides it (30m, 12h, 7d, bare seconds; 0 = never).
DEFAULT_PURGE_AFTER = 7 * 86400.0
STALE_PURGE_BATCH = 50  # per sweep, so a backlog never stalls one command
_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)([smhd]?)$")
_DURATION_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def purge_after() -> float | None:
    """Age (secs) past which inert sandboxes are auto-purged, None = never.

    An unparsable $ELATE_PURGE_AFTER disables auto-purge rather than
    guessing: deleting sandboxes needs an unambiguous go-ahead."""
    raw = os.environ.get("ELATE_PURGE_AFTER")
    if raw is None:
        return DEFAULT_PURGE_AFTER
    m = _DURATION_RE.match(raw.strip())
    if not m:
        return None
    value = float(m.group(1)) * _DURATION_UNITS[m.group(2)]
    return value or None


def reap_expired(exclude: str | None = None) -> list[dict[str, Any]]:
    """Stop and purge every session whose opt-in --ttl has expired.

    A session with a TTL is reaped once idle longer than that TTL --
    running sessions by their last command activity (transcript mtime),
    inert ones by the time they went inert -- so sessions leaked by a
    crashed agent disappear instead of accumulating. Sessions without a
    TTL are never touched. EXCLUDE names the session the current command
    targets: it must not vanish between two of its owner's own calls.
    Best-effort: a session that cannot be reaped is skipped, never fatal.
    """
    reaped: list[dict[str, Any]] = []
    now = time.time()
    stale_after = purge_after()
    stale: dict[str, dict[str, Any]] = {}
    for entry in list_sessions(creators=False):
        name = entry["name"]
        if name == exclude or entry["status"] == "corrupt":
            continue
        try:
            sess = load_session(name)
        except ElateError:
            continue
        if not sess.ttl:
            # Only sandboxes elate itself put to rest: a "dead" session
            # (crashed, or a probe that failed) keeps its post-mortem.
            if (stale_after is not None and len(stale) < STALE_PURGE_BATCH
                    and entry["status"] in ("stopped", "failed")):
                inert = now - _stopped_since(sess)
                if inert >= stale_after:
                    stale[name] = {"name": name, "stale": True,
                                   "idle": round(inert, 1),
                                   "owner": sess.owner}
            continue
        idle = now - (_last_activity(sess) if entry["status"] == "running"
                      else _stopped_since(sess))
        if idle < sess.ttl:
            continue
        if entry["status"] == "running":
            # The transcript is written at command *start*, so a long
            # in-flight eval leaves the mtime stale while Emacs works.
            # A busy Emacs is not idle -- skip it (and skip when liveness
            # cannot be probed at all: reaping needs positive evidence).
            try:
                if sess.is_busy():
                    continue
            except ElateError:
                continue
        try:
            stop_session(name, via="ttl")
            purge_sessions([name])
        except ElateError:
            continue
        reaped.append({"name": name, "ttl": sess.ttl, "idle": round(idle, 1),
                       "owner": sess.owner})
    if stale:
        try:
            gone = purge_sessions(list(stale))
            reaped += [stale[p["name"]] for p in gone["purged"]
                       if p["name"] in stale]
        except ElateError:
            pass
    return reaped


def maybe_reap_expired(exclude: str | None = None) -> list[dict[str, Any]]:
    """Throttled :func:`reap_expired`, cheap enough to run on every command.

    At most one sweep per :data:`REAP_THROTTLE` seconds (tracked in a
    marker file under the sessions root), so opportunistic reaping adds
    no measurable cost to a busy run. Never raises."""
    root = sessions_root()
    marker = root / ".last-reap"
    try:
        if time.time() - marker.stat().st_mtime < REAP_THROTTLE:
            return []
    except OSError:
        pass
    try:
        root.mkdir(parents=True, exist_ok=True)
        marker.touch()
        return reap_expired(exclude=exclude)
    except Exception:
        return []


def session_info(name: str) -> dict[str, Any]:
    sess = load_session(name)
    alive = sess.is_alive()
    busy = False
    debug_probe: dict[str, Any] = {}
    if alive:
        # One idle-probe RPC doubles as the busy check (unanswered = busy)
        # and surfaces a session parked in the Lisp debugger -- which
        # answers promptly and would otherwise read as a healthy session.
        try:
            probe = sess.semantic().rpc("idle", timeout=1.0)
            if probe.get("in-debugger") is not None:
                debug_probe = {
                    "in_debugger": bool(probe.get("in-debugger")),
                    "recursion_depth": probe.get("recursion-depth"),
                }
        except (EvalTimeout, TransportError, RpcError):
            busy = True
    status = "running" if alive else ("dead" if sess.status == "running" else sess.status)
    table = procs.process_table()
    info = {
        "name": sess.name,
        "ui": sess.ui,
        "alive": alive,
        "busy": busy,
        **debug_probe,
        "status": status,
        "pid": sess.emacs_pid,
        "emacs": sess.emacs,
        "emacs_version": sess.emacs_version,
        "config": sess.config,
        "uptime": round(time.time() - sess.created_at, 1) if alive else None,
        "size": [sess.cols, sess.rows],
        "session_dir": sess.session_dir,
        "scratch_dir": str(sess.dir / "scratch"),
        "owner": sess.owner,
        "creator_pid": sess.creator_pid,
        **({"creator_state": creator_state(sess, procs.own_lineage(table))}
           if alive else {}),
        "ttl": sess.ttl,
        "tmux_socket": sess.tmux_socket or None,
        "socket_path": str(sess.socket_path),
        "init_error": sess.init_error(),
        **({"headless": True, "display": sess.display}
           if sess.ui == "gui" and sess.headless else {}),
        **({"screen": _display_info(sess)}
           if sess.ui == "gui" and alive and not busy else {}),
        **({"package_user_dir": str(sess.dir / "elpa"),
            "installed": sess.clean_install_info()}
           if sess.config == "clean-install" else {}),
    }
    if status == "dead":
        # Keep the stable status:"dead"; add signal/crash_report alongside.
        info.update(crash_enrichment(sess))
    orphans = _orphan_count(sess) if alive else 0
    if orphans:
        info["orphans"] = orphans
    info["processes"] = [p.as_dict()
                         for p in session_processes(sess, table=table)]
    hidden = _visibility_warning(sess, info.get("screen"))
    if hidden:
        info["visibility_warning"] = hidden
    return info


def native_menu(sess: Session, action: str = "show",
                item: str | int | None = None,
                timeout: float = 10.0) -> dict[str, Any]:
    """Show, choose from, or dismiss an intercepted native menu/dialog.

    choose/dismiss first wait up to TIMEOUT for a menu to be pending: the
    key or click that opens one is usually delivered asynchronously
    (events), so it may not have run yet. ITEM is an index or a label.
    """
    if action not in ("show", "choose", "dismiss"):
        raise UsageError(f"menu action must be show/choose/dismiss, got "
                         f"{action!r}")
    if action == "choose" and item is None:
        raise UsageError("menu choose needs an item (index or label)")
    sess.log("menu", action=action, item=item)
    sem = sess.semantic()
    if action == "show":
        return sem.rpc("native-menu", "show", timeout=timeout)

    def pending() -> dict[str, Any] | None:
        data = sem.rpc("native-menu", "show", timeout=5.0)
        return data if data.get("menu") else None

    _wait_loop(sess, timeout, "a native menu or dialog", pending)
    if isinstance(item, str) and item.strip().isdigit():
        item = int(item)
    args = [action] + ([item] if action == "choose" else [])
    result = sem.rpc("native-menu", *args, timeout=timeout)

    def closed() -> dict[str, Any] | None:
        data = sem.rpc("native-menu", "show", timeout=5.0)
        return None if data.get("menu") else data

    # The answer is read by the menu's caller on its next poll; return only
    # once it has resumed, so a following step sees the menu's effect.
    _wait_loop(sess, timeout, "the answered menu to close", closed)
    return result


def _display_info(sess: Session) -> dict[str, Any] | None:
    """The GUI frame's monitor and scale factor (best effort)."""
    try:
        data = sess.semantic().rpc("display-info", timeout=3.0)
    except (EvalTimeout, TransportError, RpcError):
        return None
    return {k.replace("-", "_"): v for k, v in data.items()}


def _visibility_warning(sess: Session,
                        screen: dict[str, Any] | None) -> str | None:
    """A warning when nothing SESS's GUI frame draws reaches a screen.

    SCREEN is `_display_info`. A frame merely covered by other windows is
    not detected.
    """
    # A TTY frame, or the agent of a session an older elate started.
    if not screen or "on_screen" not in screen:
        return None
    if not screen["visible"]:
        why = "it is iconified or invisible"
    elif screen["on_screen"] < 0.05:
        # Emacs and macOS both still call such a frame visible.
        why = ("it lies outside every monitor -- a window manager parks the "
               "windows of a hidden workspace there")
    else:
        why = screenshot.macos_hidden_reason(sess)
        if why is None:
            return None
    return (f"the GUI frame is not visible on screen: {why}. Animations and "
            "frame timings may record nothing.")


def session_ps(name: str) -> dict[str, Any]:
    """SESS's process tree: Emacs first, then what it started, by start time.

    Each entry carries ``depth`` (0 for Emacs and for processes no longer
    below it) and ``detached`` (reparented away from the tree -- a
    daemonized child, or a survivor of a dead Emacs).
    """
    sess = load_session(name)
    alive = sess.is_alive()
    tree = session_processes(sess, include_emacs=True)
    by_pid = {p.pid: p for p in tree}
    depth: dict[int, int] = {}

    def depth_of(pid: int) -> int:
        if pid not in depth:
            parent = by_pid[pid].ppid
            depth[pid] = 0
            depth[pid] = depth_of(parent) + 1 if parent in by_pid else 0
        return depth[pid]

    entries = []
    for p in tree:
        entry = p.as_dict()
        entry["depth"] = depth_of(p.pid)
        if alive and p.pid == sess.emacs_pid:
            entry["emacs"] = True
        elif entry["depth"] == 0:
            entry["detached"] = True
        entries.append(entry)
    return {"name": sess.name, "alive": alive,
            "emacs_pid": sess.emacs_pid if alive else None,
            "processes": entries,
            "count": sum(1 for e in entries if not e.get("emacs"))}


# ---------------------------------------------------------------------------
# Messages cursor (persisted per session)

def messages_delta(sess: Session, timeout: float = 10.0) -> dict[str, Any]:
    """Everything in *Messages* since the last call, advancing the cursor."""
    cursor: int | None = None
    try:
        cursor = int(sess.messages_cursor_path.read_text().strip())
    except (OSError, ValueError):
        cursor = None
    data = sess.semantic().rpc("messages", cursor, timeout=timeout)
    new_cursor = data.get("cursor")
    if isinstance(new_cursor, int):
        sess.messages_cursor_path.write_text(str(new_cursor))
    return data


# ---------------------------------------------------------------------------
# Testing & lint (Phase 4)

# Slack between the agent's in-Emacs with-timeout (which interrupts a
# timer-servicing test/compile and returns a clean result/error) and our
# hard subprocess timeout (the backstop for code stuck in a tight elisp
# loop). Shared by the ERT and lint RPCs.
ERT_RPC_SLACK = 10.0

LINT_NOTES = [
    "byte-compilation runs IN the live session: the file's compile-time "
    "code (eval-when-compile, macro expansion, top-level requires) is "
    "executed and can mutate session state -- lint untrusted code in a "
    "throwaway session",
    "lint results can depend on session history: functions defined by "
    "an earlier load, or by an earlier lint's compile-time code "
    "(eval-when-compile, requires), silence undefined-function warnings "
    "a fresh session would emit (plain defmacro/defun in a linted file "
    "do NOT leak; their definitions stay compile-local)",
    "native-comp warnings are not collected (native compilation is "
    "asynchronous; its warnings would race the lint run)",
    "package-lint is available opt-in via --package-lint (it is NOT in "
    "the default lint): it needs a package archive index, which the "
    "hermetic sandbox does not carry, and it is an external package "
    "installed into the sandbox elpa/ on demand",
    "--package-lint without --archive-dir refreshes the standard "
    "archives (GNU + nongnu + MELPA) over the NETWORK, which is "
    "non-deterministic -- archive contents move over time, so the same "
    "file can lint differently on different days",
    "--archive-dir DIR points package-lint at a local directory holding "
    "an archive-contents index, used directly as a package archive (a "
    "plain path, not a file:// URL): offline and reproducible, the "
    "recommended path for CI and for stable lint verdicts",
    "--package-lint installs into a sandbox-local elpa/ and may leave "
    "package-install / native-comp artifacts (e.g. an "
    "*Async-native-compile-log* buffer, eln-cache) in the session -- "
    "all contained to the sandbox, unlike the residue-free default lint",
]


def run_ert(
    sess: Session,
    selector: str = "t",
    load_files: Sequence[str] = (),
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Run ERT tests in the session, interactively, with structured results.

    LOAD_FILES are loaded (by path -- contents never travel over the argv
    transport) before the run; a load error surfaces as an RpcError with
    backtrace. SELECTOR is ERT selector syntax as a string ("t", a test
    name, a name regexp, "(tag foo)", ":failed", ...). TIMEOUT arms the
    agent's in-Emacs with-timeout for the whole run; the subprocess
    timeout sits ERT_RPC_SLACK above it as the hard backstop.
    """
    sem = sess.semantic()
    loaded: list[str] = []
    for entry in load_files:
        path = Path(entry).expanduser().resolve()
        if not path.is_file():
            raise ElateError(f"test file does not exist: {entry}")
        data = sem.rpc("load-file", str(path), timeout=60.0)
        loaded.append(data.get("loaded") or str(path))
    b64 = base64.b64encode((selector or "t").encode("utf-8")).decode("ascii")
    data = sem.rpc("ert", b64, round(float(timeout), 3),
                   timeout=timeout + ERT_RPC_SLACK)
    if loaded:
        data = {"loaded": loaded, **data}
    return data


def lint_files(
    sess: Session,
    files: Sequence[str],
    timeout: float = 60.0,
    package_lint: bool = False,
    archive_dir: str | None = None,
) -> dict[str, Any]:
    """Byte-compile + checkdoc each of FILES inside the session.

    Paths only ever cross the transport (never contents). Items are
    {file, tool, line, col, severity, message}; "clean" is true when
    there are none. The .elc is compiled into the sandbox's lint/ dir
    and deleted -- never written next to the source.

    WARNING: byte-compilation runs in the live session, so each file's
    compile-time code (eval-when-compile, macro expansion, top-level
    requires) is EXECUTED there -- inherent to in-session linting. Lint
    untrusted code in a throwaway session. TIMEOUT arms the agent's
    in-Emacs with-timeout per file (fires while the compile services
    timers); the subprocess timeout sits ERT_RPC_SLACK above it as the
    hard backstop for tight-loop compiles.

    PACKAGE_LINT (opt-in) additionally runs package-lint, appending
    items tagged tool "package-lint". It is installed into the sandbox
    elpa/ on first use: ARCHIVE_DIR, when given, is a local directory
    holding an archive-contents index used directly as a package
    archive (a plain path, not a file:// URL) -- offline + reproducible,
    the recommended/CI path; without it the standard archives (GNU +
    nongnu + MELPA) are refreshed over the network (non-deterministic).
    Setup failures (offline, package-lint not in the archive, an
    indexless archive) abort the lint with a clear RpcError carrying a
    state snapshot; the session and the semantic channel survive. The
    setup runs once per session and is cached (idempotent once
    package-lint is loadable). Unlike the residue-free default lint,
    the install may leave package-install / native-comp artifacts (an
    *Async-native-compile-log* buffer, eln-cache) in the session --
    all contained to the sandbox.
    """
    if not files:
        raise ElateError("lint needs at least one file")
    if archive_dir is not None and not package_lint:
        raise ElateError("--archive-dir applies to --package-lint only")
    if archive_dir is not None:
        adir = Path(archive_dir).expanduser().resolve()
        if not adir.is_dir():
            raise ElateError(f"--archive-dir is not a directory: {archive_dir}")
        archive_dir = str(adir)
    sem = sess.semantic()
    items: list[dict[str, Any]] = []
    checked: list[str] = []
    for entry in files:
        path = Path(entry).expanduser().resolve()
        if not path.is_file():
            raise ElateError(f"lint file does not exist: {entry}")
        data = sem.rpc("lint", str(path), round(float(timeout), 3),
                       package_lint, archive_dir,
                       timeout=timeout + ERT_RPC_SLACK)
        checked.append(data.get("file") or str(path))
        items.extend(data.get("items") or [])
    return {"files": checked, "items": items, "clean": not items,
            "notes": LINT_NOTES}


# ---------------------------------------------------------------------------
# Profiler & benchmark (Phase 6)

_TOUCH_EVERY = 5.0


@contextlib.contextmanager
def _kept_active(sess: Session) -> Iterator[None]:
    """Keep SESS from looking idle to the --ttl reaper during the body."""
    done = threading.Event()

    def touch() -> None:
        while not done.wait(_TOUCH_EVERY):
            sess.touch_activity()

    sess.touch_activity()
    threading.Thread(target=touch, daemon=True).start()
    try:
        yield
    finally:
        done.set()


def cpu_usage(sess: Session, secs: float) -> dict[str, Any]:
    """CPU time SESS uses during the next SECS seconds, per process.

    Nothing is sent to the session meanwhile. "ended_children_cpu_seconds"
    is what a process's children used that ended in that time (known once
    it has waited for them). "unreadable" lists processes of other users.
    """
    known = session_processes(sess, include_emacs=True)
    began = time.monotonic()
    before = {p.pid: procs.cpu_seconds(p.pid) for p in known}
    with _kept_active(sess):
        time.sleep(secs)
    after = {p.pid: procs.cpu_seconds(p.pid) for p in known}
    elapsed = time.monotonic() - began
    now = {p.pid: p for p in session_processes(sess, include_emacs=True)}
    if sess.emacs_pid not in now:
        raise SessionDead(f"session {sess.name!r} ended while measuring")
    # What a child had used before the start is in its parent's count too.
    earlier: dict[int, float] = {}
    for p in known:
        if p.pid not in now and before[p.pid]:
            earlier[p.ppid] = earlier.get(p.ppid, 0.0) + sum(before[p.pid])
    rows, unreadable = [], []
    for p in now.values():
        used = after[p.pid] if p.pid in after else procs.cpu_seconds(p.pid)
        if used is None:
            unreadable.append({"pid": p.pid, "command": p.command[:200]})
            continue
        own, ended = before.get(p.pid) or (0.0, 0.0)
        own = used[0] - own
        ended = max(0.0, used[1] - ended - earlier.get(p.pid, 0.0))
        rows.append({"pid": p.pid, "emacs": p.pid == sess.emacs_pid,
                     "cpu_seconds": round(own, 4),
                     "ended_children_cpu_seconds": round(ended, 4),
                     "percent": round(100 * own / elapsed, 2),
                     "command": p.command[:200]})
    return {"secs": round(elapsed, 3),
            "emacs_cpu_seconds": next(r["cpu_seconds"] for r in rows
                                      if r["emacs"]),
            "total_cpu_seconds": round(sum(
                r["cpu_seconds"] + r["ended_children_cpu_seconds"]
                for r in rows), 4),
            "processes": sorted(rows, key=lambda r: -r["cpu_seconds"]),
            "unreadable": unreadable}


NATIVE_PROFILE_FUNCTIONS = 60


def profile_native(sess: Session, secs: int) -> dict[str, Any]:
    """Time per C function on SESS's main thread over SECS seconds (macOS).

    Inclusive: a function's samples contain those of everything it called.
    The complete output of ``sample`` stays in the sandbox ("file").
    """
    from . import diagnostics

    if sys.platform != "darwin":
        raise ElateError("profile native needs macOS's `sample`; on Linux "
                         f"try `perf record -g -p {sess.emacs_pid}`")
    with _kept_active(sess):
        sample = diagnostics.sample_process(sess.emacs_pid, secs)
    if not sample["available"]:
        raise ElateError(f"cannot sample Emacs: {sample['reason']}")
    fd, path = tempfile.mkstemp(prefix="native-profile-", suffix=".txt",
                                dir=sess.dir / "log")
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(sample["backtrace"] + "\n")
    total, nodes = diagnostics.main_thread(sample["backtrace"])
    if not nodes:
        raise ElateError(f"no main thread in the output of `sample`: {path}")
    rows = diagnostics.inclusive(nodes)
    return {"mode": "native", "secs": secs, "samples": total,
            "functions": [{"name": name, "image": image, "samples": n,
                           "percent": round(100 * n / total, 1)}
                          for name, image, n in rows[:NATIVE_PROFILE_FUNCTIONS]],
            "functions-truncated": len(rows) > NATIVE_PROFILE_FUNCTIONS,
            "file": path}


# CLI/MCP spelling -> profiler.el mode symbol.
PROFILE_MODES = {"cpu": "cpu", "mem": "mem", "both": "cpu+mem"}
# Mirrors the agent's elate--profiler-max-depth: json-serialize caps
# nesting at ~50 levels and each tree level costs two, so depths past
# ~20 made deep-recursion reports fail to encode.
PROFILE_MAX_DEPTH = 20
BENCH_MAX_REPETITIONS = 1_000_000

PROFILE_NOTE = (
    "profiles and benchmarks depend on session history (loaded code, "
    "GC state, elate's own RPC servicing is sampled too) -- use a fresh "
    "session for authoritative numbers, like lint")


def _check_profile_mode(mode: str) -> str:
    if mode not in PROFILE_MODES:
        raise ElateError(
            f"unknown profile mode {mode!r} (use {'/'.join(PROFILE_MODES)})")
    return PROFILE_MODES[mode]


def _check_profile_depth(depth: int) -> int:
    if not isinstance(depth, int) or not 1 <= depth <= PROFILE_MAX_DEPTH:
        raise ElateError(
            f"profile depth must be between 1 and {PROFILE_MAX_DEPTH}, "
            f"got {depth!r}")
    return depth


def profile_start(sess: Session, mode: str = "cpu") -> dict[str, Any]:
    """Start Emacs's native profiler ('cpu, 'mem, or 'cpu+mem).

    Starting resets previously collected logs and runs a GC first (so
    pre-existing garbage is never charged to the window); a profile
    covers exactly one start..stop window. Errors if already running.
    """
    return sess.semantic().rpc("profiler", "start", _check_profile_mode(mode))


def profile_stop(sess: Session) -> dict[str, Any]:
    """Stop the profiler(s); collected logs are kept for `profile report`."""
    return sess.semantic().rpc("profiler", "stop")


def profile_report(sess: Session, depth: int = 6,
                   timeout: float = 30.0) -> dict[str, Any]:
    """Structured report over the collected profiler logs.

    Returns a "cpu" and/or "mem" section: total samples/bytes, a
    top-function list (self/total counts + percentages), and a
    depth-limited calltree (profiler.el's own unified tree) with
    truncation flags. Works while profiling and after `profile stop`.
    """
    data = sess.semantic().rpc("profiler", "report", None,
                               _check_profile_depth(depth), timeout=timeout)
    return {**data, "note": PROFILE_NOTE}


def profile_run(
    sess: Session,
    form: str,
    mode: str = "cpu",
    timeout: float = 15.0,
    depth: int = 6,
) -> dict[str, Any]:
    """One-shot profile: start, eval FORM, stop, report, in one result.

    FORM runs under the normal eval discipline (in-Emacs with-timeout +
    hard subprocess timeout, error + backtrace capture); its outcome is
    under "eval". If Emacs wedges during the eval, the profiler is
    stopped best-effort and the timeout propagates.
    """
    _check_profile_depth(depth)
    sem = sess.semantic()
    started = profile_start(sess, mode)
    try:
        ev = sem.eval_form(form, timeout=timeout)
    except ElateError as exc:
        # Busy/wedged Emacs: don't leave the sampler running forever.
        try:
            sem.rpc("profiler", "stop", timeout=5.0)
        except ElateError:
            # The best-effort stop also failed (Emacs still busy): the
            # sampler is likely STILL RUNNING -- say so in the error,
            # with the way out, instead of leaving it to be discovered
            # via the next start's "already running".
            raise type(exc)(
                f"{exc} -- note: the profiler is likely still running; "
                f"once Emacs is responsive (raw C-g can unblock a TTY "
                f"session), run: elate -s {sess.name} profile stop"
            ) from exc
        raise
    profile_stop(sess)
    report = profile_report(sess, depth=depth)
    return {"mode": mode,
            "sampling-interval": started.get("sampling-interval"),
            "eval": ev, **report}


def bench_form(
    sess: Session,
    form: str,
    repetitions: int = 1,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Benchmark FORM via the benchmark-run-compiled mechanism.

    The form is wrapped in a lambda and byte-compiled (interpreted
    fallback when compilation fails; "compiled"/"compile-error" report
    which path ran), then timed over REPETITIONS calls with
    benchmark-call: elapsed/mean seconds, GC runs + GC seconds, plus
    memory-use-counts and gcs-done/gc-elapsed deltas as allocation
    context. The in-Emacs timeout follows the eval discipline (fires at
    timer-servicing points; tight loops fall to the subprocess timeout,
    which sits ERT_RPC_SLACK above).
    """
    if not isinstance(repetitions, int) or not 1 <= repetitions <= BENCH_MAX_REPETITIONS:
        raise ElateError(
            f"bench repetitions must be between 1 and "
            f"{BENCH_MAX_REPETITIONS}, got {repetitions!r}")
    b64 = base64.b64encode(form.encode("utf-8")).decode("ascii")
    data = sess.semantic().rpc("bench", b64, repetitions,
                               round(float(timeout), 3),
                               timeout=timeout + ERT_RPC_SLACK)
    return {**data, "note": PROFILE_NOTE}


def trace_functions(
    sess: Session,
    action: str,
    functions: Sequence[str] | None = None,
    keep: bool = False,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Drive `trace-function` over the session.

    ACTION is "on" (trace each name; needs >=1), "off" (untrace the named
    functions, or all when none given), or "read" (return the accumulated
    *trace-output* log and, unless KEEP, clear it). Function names travel
    as one whitespace-joined string (elisp splits them).
    """
    names = " ".join(functions or [])
    if action == "on" and not names.strip():
        raise ElateError("trace on needs at least one function name")
    return sess.semantic().rpc("trace", action, names, keep, timeout=timeout)


def debug_session(sess: Session, action: str = "show",
                  timeout: float = 15.0,
                  via: str | None = None) -> dict[str, Any]:
    """Inspect ("show") or unwind ("abort") the Lisp debugger / a recursive edit.

    "show" returns the *Backtrace* text plus recursion-depth/in-debugger.
    "abort" has the agent schedule a `top-level` throw (it cannot throw
    directly from the server filter), then confirms: poll the idle probe
    briefly and report the depth actually reached as "depth-after"
    (None when Emacs stopped answering before confirmation).
    """
    if action not in ("show", "abort"):
        raise UsageError(f"unknown debug action {action!r}; use show/abort")
    sess.log("debug", action=action, **({"via": via} if via else {}))
    data = sess.semantic().rpc("debug", action, timeout=timeout)
    if action == "abort" and not data.get("scheduled"):
        # Nothing was thrown (depth 0); the current depth is already final.
        data["depth-after"] = data.get("recursion-depth")
        sess.log("debug-result", **data)
    elif action == "abort":
        depth_after = None
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                depth_after = sess.semantic().rpc(
                    "idle", timeout=1.0).get("recursion-depth")
            except (EvalTimeout, TransportError, RpcError):
                break
            if depth_after == 0:
                break
            time.sleep(0.1)
        data["depth-after"] = depth_after
        sess.log("debug-result", **data)
    return data


# ---------------------------------------------------------------------------
# Waiters

def state_dump(sess: Session, compact: bool = True) -> dict[str, Any]:
    """Best-effort state snapshot for timeout/error diagnostics.

    With COMPACT (the default), the bulky per-window visible text is
    dropped from the snapshot -- diagnostics need the prompt/echo/buffer
    facts, not a second copy of the screen.
    """
    dump: dict[str, Any] = {}
    try:
        state = sess.semantic().rpc("state", None, True, timeout=2.0)
        if compact:
            state = _compact_state(state)
        dump["state"] = state
    except ElateError as exc:
        dump["state_error"] = f"{exc} (Emacs busy?)"
    if sess.ui == "tty":
        try:
            dump["screen_tail"] = _screen_tail(sess)
        except ElateError:
            pass
    return dump


def _screen_tail(sess: Session, lines: int = 12) -> list[str]:
    """Last LINES non-blank lines of the tmux pane, robust to a redraw race.

    A capture taken while Emacs is mid-repaint comes back all-blank, which
    is exactly why a failed step used to embed an empty screen_tail. Retry
    briefly to catch the repaint, then fall back to the scrollback history
    so a frame that momentarily cleared still yields the recent content.
    """
    raw = sess.raw()
    for attempt in range(3):
        screen = [ln for ln in raw.capture_pane().splitlines() if ln.strip()]
        if screen:
            return screen[-lines:]
        if attempt < 2:
            time.sleep(0.05)
    hist = raw.capture_pane(start=-lines * 4).rstrip("\n").splitlines()
    return [ln for ln in hist if ln.strip()][-lines:]


def screen_lines(sess: Session) -> list[str]:
    """The whole screen of a TTY session; for a GUI session the visible
    text of each window under its buffer name, the selected window last.
    Child frames and an active minibuffer are included."""
    if sess.ui == "tty":
        return sess.raw().capture_pane().rstrip("\n").splitlines()
    out: list[str] = []
    for win in sess.semantic().rpc("screen", timeout=2.0)["windows"]:
        out += [f"--- {win['buffer']} ---", *win["text"].splitlines()]
    return out


def _window_leaves(node: Any) -> list[dict[str, Any]]:
    """The windows of a `state' layout tree, in layout order."""
    if not isinstance(node, dict):
        return []
    if "children" not in node:
        return [node]
    return [leaf for child in node["children"] for leaf in _window_leaves(child)]


def _compact_state(state: dict[str, Any]) -> dict[str, Any]:
    """STATE with per-window visible text replaced by a size marker."""

    def strip(node: Any) -> Any:
        if isinstance(node, dict):
            node = dict(node)
            if "text" in node and "buffer" in node:  # a window leaf
                node["text"] = f"({len(node.pop('text') or '')} chars elided)"
            if isinstance(node.get("children"), list):
                node["children"] = [strip(c) for c in node["children"]]
            return node
        return node

    out = dict(state)
    if "windows" in out:
        out["windows"] = strip(out["windows"])
    return out


def stuck_hint(sess: Session) -> str:
    """How to get a stuck Emacs back, for the end of an error message."""
    return (f"Emacs is still busy; unwedge it with `elate -s {sess.name} "
            "interrupt` (MCP: elate_interrupt)")


def _still_running(sess: Session) -> bool:
    """Whether SESS is still running, re-reading its registry (another
    process or thread may have stopped it since SESS was loaded)."""
    try:
        return load_session(sess.name).is_alive()
    except ElateError:
        return False


def _wait_loop(sess: Session, timeout: float, what: str, probe) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_err: str | None = None
    while time.monotonic() < deadline:
        # A session mid-wait is active, not idle: keep the --ttl baseline
        # fresh so a concurrent process's sweep cannot reap it mid-command.
        sess.touch_activity()
        try:
            result = probe()
        except ClientMissing:
            raise  # no later probe can get through either
        except (EvalTimeout, TransportError, RpcError) as exc:
            # Busy Emacs, or a condition that cannot hold *yet* (e.g. the
            # waited-for buffer does not exist): keep polling until the
            # deadline; the timeout dump carries the last probe error.
            # A session stopped or dead meanwhile can never satisfy it.
            if isinstance(exc, TransportError) and not _still_running(sess):
                raise SessionDead(
                    f"session {sess.name!r} stopped while waiting for "
                    f"{what}") from None
            last_err = str(exc)
            result = None
        if result is not None:
            return result
        time.sleep(0.1)
    dump = state_dump(sess)
    if last_err:
        dump["last_probe_error"] = last_err
    raise WaitTimeout(f"timed out after {timeout:g}s waiting for {what}", state=dump)


def wait_idle(sess: Session, min_idle: float = 0.2, timeout: float = 10.0) -> dict[str, Any]:
    """Wait until Emacs answers promptly, has no pending input, and has
    been idle for at least MIN_IDLE seconds.

    An Emacs parked in the Lisp debugger answers the semantic channel and
    reads as idle by every timing measure, yet everything sent to it lands
    in a stuck recursive edit -- so that case fails immediately (no
    timeout burned) with the recovery command in the message.
    """
    def probe() -> dict[str, Any] | None:
        data = sess.semantic().rpc("idle", timeout=2.0)
        if data.get("in-debugger"):
            raise ElateError(
                "Emacs is sitting in the Lisp debugger (recursive edit "
                f"depth {data.get('recursion-depth')}) -- not idle, and it "
                "will never become idle by waiting. Inspect it with "
                f"`elate -s {sess.name} debug show` (MCP: elate_debug); "
                f"unwind it with `elate -s {sess.name} debug abort`")
        idle = data.get("idle")
        if (
            not data.get("input-pending")
            and not data.get("unread")
            and isinstance(idle, (int, float))
            and idle >= min_idle
        ):
            return data
        return None

    return _wait_loop(sess, timeout, f"idle >= {min_idle:g}s", probe)


def parse_then(spec: str) -> tuple[str, str | None]:
    """(view, buffer name) of a "then" argument (see :func:`observe`)."""
    view, sep, name = spec.partition("=")
    if view not in ("state", "screen", "buffer") or (
            sep and (view != "buffer" or not name)):
        raise UsageError("expected state, screen, buffer, or buffer=NAME, "
                         f"got {spec!r}")
    return view, name or None


def observe(sess: Session, then: str, sent: float, raw: bool = False,
            timeout: float = 10.0, via: str | None = None) -> dict[str, Any]:
    """Wait until Emacs has handled the input delivered since SENT (a
    time.monotonic() instant), then return a compact view of the result.

    Handled means idle again, which includes waiting at a prompt, or
    parked in the debugger; an Emacs that stays busy raises WaitTimeout.
    With RAW the input came as terminal bytes, which may still be on
    their way while Emacs looks idle. The view has the selected window's
    buffer with point, the windows' buffers, the prompt (with the selected
    completion candidate, if any), and the echo area; THEN (see
    :func:`parse_then`) adds the "screen" (see :func:`screen_lines`; empty
    lines in a row become one) or a buffer's "text".
    """
    view, name = parse_then(then)
    tag = {"via": via} if via else {}
    sess.log("wait", condition="idle", timeout=timeout, **tag)
    deadline = time.monotonic() + timeout

    def handled() -> dict[str, Any] | None:
        # The whole budget: a probe that gives up early leaves a message in
        # the echo area this is about to report.
        data = sess.semantic().rpc(
            "idle", timeout=max(0.5, deadline - time.monotonic()))
        idle = data.get("idle")
        if data.get("in-debugger"):
            return data
        if (data.get("input-pending") or data.get("unread")
                or not isinstance(idle, (int, float)) or idle < 0.2):
            return None
        waited = time.monotonic() - sent
        return None if raw and idle > waited and waited < 1.0 else data

    _wait_loop(sess, timeout, "Emacs to be idle after the input", handled)
    state = sess.semantic().rpc("state", None, True)
    prompt = state.get("minibuffer")
    selected = ((prompt or {}).get("completions") or {}).get("selected")
    out: dict[str, Any] = {
        **{k: state.get(k) for k in ("buffer", "line", "column")},
        "windows": [w.get("buffer") for w in _window_leaves(state.get("windows"))],
        "prompt": {**{k: prompt.get(k) for k in ("prompt", "contents")},
                   **({"selected": selected} if selected else {})}
        if prompt else None,
        "echo": state.get("echo"),
        **{k: state[k] for k in ("popups", "in-debugger") if state.get(k)},
    }
    if view == "screen":
        sess.log("screenshot", ansi=False, output=None, **tag)
        screen = "\n".join(ln.rstrip() for ln in screen_lines(sess))
        out["screen"] = re.sub(r"\n{3,}", "\n\n", screen).strip("\n")
    elif view == "buffer":
        sess.log("buffer", name=name, **tag)
        try:
            data = sess.semantic().rpc("buffer", name)
            out.update({"text-buffer": data.get("name"),
                        "text": data.get("text") or ""})
        except RpcError as exc:  # say, the input did not create it
            out.update({"text-buffer": name, "text": None,
                        "text-error": str(exc)})
    else:
        sess.log("state", buffer=state.get("buffer"), **tag)
    return out


def wait_text(
    sess: Session,
    regexp: str,
    buffer: str | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Wait until REGEXP (Python regex syntax) matches BUFFER (default: current).

    A buffer that does not exist yet counts as "no match yet" and is
    polled until the deadline.
    """
    try:
        pattern = re.compile(regexp, re.MULTILINE)
    except re.error as exc:
        raise ElateError(f"invalid regexp {regexp!r}: {exc}") from exc

    def probe() -> dict[str, Any] | None:
        data = sess.semantic().rpc("buffer", buffer, timeout=3.0)
        m = pattern.search(data.get("text") or "")
        if m:
            return {"matched": m.group(0), "buffer": data.get("name"),
                    "start": m.start(), "end": m.end()}
        return None

    where = f"/{regexp}/ in buffer {buffer or '(current)'}"
    return _wait_loop(sess, timeout, where, probe)


def wait_stable(
    sess: Session,
    buffer: str | None = None,
    quiet_ms: int = 300,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Wait until BUFFER's text has not changed for QUIET_MS milliseconds.

    Tracks `buffer-chars-modified-tick' (bumped by every text change,
    process-filter output included), so it settles on comint/REPL,
    compilation, terminal (vterm & friends), and async-LSP output, and on
    timer/overlay churn -- the "did the output stop?" question that
    `wait idle' (command-loop idle) cannot answer. A buffer that does not
    exist yet counts as "not stable yet" and is polled until the deadline;
    a buffer that never stops changing (a live clock) times out with a
    state snapshot.
    """
    quiet = max(0.0, quiet_ms / 1000.0)
    poll = max(min(quiet / 3.0, 0.1), 0.02)
    deadline = time.monotonic() + timeout
    last_tick: Any = None
    quiet_since: float | None = None
    seen = False
    ticks = 0
    live_process = False
    last_err: str | None = None
    while time.monotonic() < deadline:
        sess.touch_activity()  # mid-wait is active, not --ttl idle
        now = time.monotonic()
        try:
            data: dict[str, Any] | None = sess.semantic().rpc(
                "buffer-tick", buffer, timeout=2.0)
        except ClientMissing:
            raise
        except (EvalTimeout, TransportError, RpcError) as exc:
            last_err = str(exc)
            data = None
        if data is not None and data.get("exists") is True:
            seen = True
            live_process = bool(data.get("live-process"))
            tick = data.get("tick")
            if tick != last_tick:
                last_tick = tick
                quiet_since = now
                ticks += 1
            elif quiet_since is not None and (now - quiet_since) >= quiet:
                return {"buffer": data.get("name"), "quiet_ms": quiet_ms,
                        "ticks_seen": ticks,
                        "stable_for_ms": round((now - quiet_since) * 1000),
                        "live_process": live_process}
        else:
            # Not created yet (or it vanished): restart the quiet timer.
            quiet_since = None
            last_tick = None
        time.sleep(poll)
    dump = state_dump(sess)
    if last_err:
        dump["last_probe_error"] = last_err
    detail = f"buffer {buffer or '(current)'} unchanged for {quiet_ms}ms"
    if not seen:
        detail += " (buffer never appeared)"
    raise WaitTimeout(f"timed out after {timeout:g}s waiting for {detail}",
                      state=dump)


def wait_prompt(sess: Session, timeout: float = 10.0) -> dict[str, Any]:
    """Wait until a minibuffer prompt is active; return its description."""
    def probe() -> dict[str, Any] | None:
        data = sess.semantic().rpc("state", None, True, timeout=2.0)
        mb = data.get("minibuffer")
        if mb:
            return {"prompt": mb.get("prompt"), "contents": mb.get("contents"),
                    "depth": mb.get("depth")}
        return None

    return _wait_loop(sess, timeout, "an active minibuffer prompt", probe)


def and_parts(sess: Session, form: str,
              buffer: str | None = None) -> list[dict[str, str]]:
    """The parts of the `and' FORM with their printed values, up to the
    first nil one; [] for any other form, or when Emacs does not answer.

    This evaluates the parts, side effects included."""
    if "(and" not in form:
        return []
    b64 = base64.b64encode(form.encode("utf-8")).decode("ascii")
    try:
        return sess.semantic().rpc("and-parts", b64, 4.0, buffer,
                                   timeout=5.0).get("parts") or []
    except ElateError:
        return []


def explain_parts(parts: list[dict[str, str]]) -> str:
    """:func:`and_parts` as lines to append to an error message."""
    if not parts:
        return ""
    lines = [f"  {p['form']} => {p['value']}" for p in parts]
    last = parts[-1]["value"]
    if last != "nil" and not last.startswith(("error: ", "(timed out)")):
        lines.append("  (no part is nil any more)")
    return "\n" + "\n".join(lines)


def wait_until(
    sess: Session,
    form: str,
    buffer: str | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Wait until elisp FORM evaluates to non-nil; return its printed value.

    The generalization of the fixed waiters: any condition expressible as
    an elisp predicate (a mode change, a marker position, process state).
    FORM is re-evaluated every poll, in BUFFER when given (else the
    selected window's buffer, like eval). An elisp *error* from the
    predicate fails the wait immediately instead of being polled past --
    polling through errors would hide a typo (a void-function) until the
    deadline; a predicate for which an error means "not yet" (say, a
    buffer that does not exist yet) must absorb it itself:
    (ignore-errors ...) or (and (get-buffer "X") ...).
    When an `and' form times out, its parts are evaluated once more and
    the error names the nil one (see :func:`and_parts`).
    """
    deadline = time.monotonic() + timeout

    def probe() -> dict[str, Any] | None:
        # A legitimately slow predicate gets the remaining wait budget per
        # probe (a fixed short eval timeout would abort it every poll and
        # make the wait unwinnable regardless of --timeout).
        remaining = max(1.0, deadline - time.monotonic())
        data = sess.semantic().eval_form(form, timeout=max(3.0, remaining),
                                         buffer=buffer)
        err = data.get("error")
        if err:
            if "elate: eval timed out" in err:
                # The predicate outran the budget; the outer loop's own
                # deadline turns this into a normal WaitTimeout. (Advising
                # ignore-errors here would be unfollowable: it cannot
                # catch with-timeout's throw.)
                return None
            raise ElateError(
                f"wait until: the predicate errored: {err} -- "
                "wrap the form in ignore-errors if an error just means "
                "\"not yet\"")
        if data.get("value") != "nil":
            return {"value": data.get("value"), "form": form}
        return None

    try:
        return _wait_loop(sess, timeout, f"non-nil {form}", probe)
    except WaitTimeout as exc:
        parts = [] if "state_error" in exc.state \
            else and_parts(sess, form, buffer)
        if not parts:
            raise
        raise WaitTimeout(f"{exc}{explain_parts(parts)}",
                          state={**exc.state, "parts": parts}) from None


def wait_dead(sess: Session, timeout: float = 10.0) -> dict[str, Any]:
    """Wait until the session's Emacs is no longer alive.

    Polls liveness directly (no RPC, unlike the other waiters -- a dying
    Emacs cannot answer the semantic channel), and on death returns
    {died, signal?, crash_report?}. Times out (exit 3) if the session is
    still alive at the deadline, like the other waiters.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not sess.is_alive():
            return {"died": True, **crash_enrichment(sess)}
        time.sleep(0.1)
    dump = state_dump(sess)
    raise WaitTimeout(
        f"timed out after {timeout:g}s waiting for the session to die",
        state=dump)


# ---------------------------------------------------------------------------
# Input helpers

# GUI typing replays every character through the command loop; the cost is
# superlinear in the queue length (measured: 1k chars = 0.3s, 30k > 180s),
# and while the queue drains the session is busy and unobservable. Hence a
# hard cap, and chunked delivery (waiting for each chunk to be consumed)
# below it, so the semantic channel stays responsive throughout.
GUI_TYPE_LIMIT = 10000
_GUI_TYPE_CHUNK = 500
_GUI_TYPE_DRAIN_TIMEOUT = 30.0


def _wait_type_drained(sess: Session, timeout: float) -> None:
    """Wait until the queued (unread) input events have been consumed."""
    def probe() -> dict[str, Any] | None:
        data = sess.semantic().rpc("idle", timeout=2.0)
        return data if not data.get("unread") else None

    _wait_loop(sess, timeout, "queued type input to be consumed", probe)


def deliver_type(sess: Session, text: str) -> dict[str, Any]:
    """Type TEXT into the session, picking the channel by ui.

    TTY: raw terminal bytes via tmux (works even when Emacs is wedged).
    GUI: queued on unread-command-events via the semantic channel --
    behaves like typing (command loop, auto-indent, minibuffer submit on
    newline) but requires a responsive Emacs. GUI text is capped at
    GUI_TYPE_LIMIT characters and delivered in chunks, waiting for each
    chunk to drain, so the session never accumulates a minutes-long
    input backlog.
    """
    if sess.ui == "gui":
        if len(text) > GUI_TYPE_LIMIT:
            raise ElateError(
                f"GUI type is limited to {GUI_TYPE_LIMIT} characters "
                f"(got {len(text)}): GUI typing replays every character "
                "through the command loop, so large text leaves the session "
                "busy and uninterruptible for minutes. For bulk text, eval "
                "an insert instead, e.g. (with-current-buffer ... (insert ...))"
            )
        chunks = [text[i:i + _GUI_TYPE_CHUNK]
                  for i in range(0, len(text), _GUI_TYPE_CHUNK)] or [""]
        data: dict[str, Any] = {}
        queued = 0
        for i, chunk in enumerate(chunks):
            if i:  # the previous chunk must be consumed before queueing more
                _wait_type_drained(sess, _GUI_TYPE_DRAIN_TIMEOUT)
            b64 = base64.b64encode(chunk.encode("utf-8")).decode("ascii")
            data = sess.semantic().rpc("type", b64)
            queued += int(data.get("queued") or 0)
        return {"typed": text, "channel": "events", **data,
                "queued": queued, "chunks": len(chunks)}
    sess.raw().type_text(text)
    return {"typed": text, "channel": "raw"}


MOUSE_ACTIONS = ("click", "double", "drag", "wheel")
MOUSE_PARTS = ("text", "mode-line", "header-line", "tab-line", "left-fringe",
               "right-fringe", "left-margin", "right-margin", "outside")


def mouse_event(
    sess: Session,
    *,
    action: str,
    button: int = 1,
    buffer: str | None = None,
    pos: int | None = None,
    line: int | None = None,
    col: int | None = None,
    part: str = "text",
    x: int | None = None,
    y: int | None = None,
    dx: int = 0,
    dy: int = 0,
    to_buffer: str | None = None,
    to_pos: int | None = None,
    to_line: int | None = None,
    to_col: int | None = None,
    to_part: str = "text",
    to_x: int | None = None,
    to_y: int | None = None,
    to_dx: int = 0,
    to_dy: int = 0,
    direction: str = "down",
    count: int = 1,
    steps: int = 0,
    delivery: str = "macro",
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Synthesize a mouse event inside the session's Emacs.

    Works for both TTY and GUI sessions and needs no OS permissions: the
    agent builds a real posn (posn-at-point / posn-at-x-y) at the target
    and dispatches a complete event sequence through the command loop, so
    the bindings that would fire for a human click fire here too.

    Targets: a window part (PART: 'text' (default), 'mode-line',
    'header-line', 'tab-line', 'left-fringe', 'right-fringe',
    'left-margin', 'right-margin', or 'outside' = a frame posn off every
    window) and a location in it -- a buffer position (pos) or line/col
    for text and the row of a fringe/margin target, col = character
    offset into a mode/header/tab line (default: its right edge) -- or
    instead X/Y, pixels relative to the window's text area (to the frame
    for 'outside'); DX/DY are pixel offsets applied last (e.g. the
    bottom of a tall row). Each optionally in the window showing BUFFER
    (default: selected window). Actions: click/double (button 1-3), drag
    (destination: the TO_* mirror of the target spec, TO_BUFFER for
    another window; STEPS mouse-movement events along the path between
    the down and the drag event, seen by the down binding's tracking
    scope like real motion), wheel (direction up/down, count notches).
    """
    if action not in MOUSE_ACTIONS:
        raise ElateError(
            f"unknown mouse action {action!r} (use {'/'.join(MOUSE_ACTIONS)})")
    if button not in (1, 2, 3):
        raise ElateError(f"mouse button must be 1, 2, or 3, got {button}")
    for label, value in (("part", part), ("to_part", to_part)):
        if value not in MOUSE_PARTS:
            raise ElateError(f"unknown mouse {label} {value!r} "
                             f"(use {'/'.join(MOUSE_PARTS)})")
    if direction not in ("up", "down"):
        raise ElateError(f"wheel direction must be 'up' or 'down', got {direction!r}")
    if delivery not in ("macro", "events"):
        raise ElateError(f"unknown mouse delivery {delivery!r} (macro/events)")
    if not 1 <= count <= 50:
        raise ElateError(f"count must be between 1 and 50, got {count}")
    if not 0 <= steps <= 200:
        raise ElateError(f"steps must be between 0 and 200, got {steps}")
    if steps and action != "drag":
        raise ElateError("steps only applies to drag")
    # Mirror the MCP schema bounds so CLI callers get a friendly error
    # instead of a raw elisp wholenump complaint.
    for label, value, minimum in (("pos", pos, 1), ("line", line, 1),
                                  ("col", col, 0), ("to_pos", to_pos, 1),
                                  ("to_line", to_line, 1), ("to_col", to_col, 0)):
        if value is not None and value < minimum:
            raise ElateError(f"mouse {label} must be >= {minimum}, got {value}")
    for label, xv, yv, pv, lv, partv in (
            ("", x, y, pos, line, part),
            ("to_", to_x, to_y, to_pos, to_line, to_part)):
        if (xv is None) != (yv is None):
            raise ElateError(f"mouse {label}x and {label}y go together")
        if xv is not None and (pv is not None or lv is not None):
            raise ElateError(
                f"mouse {label}x/{label}y replace {label}pos/{label}line")
        if xv is not None and partv not in ("text", "outside"):
            raise ElateError(
                f"mouse {label}x/{label}y replace {label}part "
                f"(pixels pick the part); use 'outside' for frame pixels")
    if action == "drag" and not any(v is not None for v in (
            to_pos, to_line, to_x, to_buffer)) and to_part == "text":
        raise ElateError("mouse drag needs a destination: to_pos, "
                         "to_line/to_col, to_x/to_y, to_buffer or to_part")
    if action != "drag" and (to_buffer or to_part != "text" or any(
            v is not None for v in (to_pos, to_line, to_col, to_x, to_y))):
        raise ElateError("to_* only applies to drag")
    payload = {
        "action": action,
        "button": button,
        "direction": direction,
        "count": count,
        "steps": steps,
        "delivery": delivery,
        "target": {"buffer": buffer, "pos": pos, "line": line, "col": col,
                   "part": part, "x": x, "y": y, "dx": dx, "dy": dy},
        "to": {"buffer": to_buffer, "pos": to_pos, "line": to_line,
               "col": to_col, "part": to_part, "x": to_x, "y": to_y,
               "dx": to_dx, "dy": to_dy},
    }
    b64 = base64.b64encode(
        json.dumps(payload).encode("utf-8")).decode("ascii")
    return sess.semantic().rpc("mouse", b64, timeout=timeout)


def window_info(sess: Session, timeout: float = 15.0,
                via: str | None = None) -> dict[str, Any]:
    """Per-frame window-system ids and pixel geometry, as real JSON.

    Complements `state`: `state` carries buffer content and character
    sizes, this carries what an external window-system client needs —
    X11 window ids as ints (never the decimal strings frame-parameter
    prints), absolute pixel edges per window, and the char cell size for
    line/col-to-pixel math. TTY frames report character-cell edges
    (units "chars") with null ids.
    """
    sess.log("window-info", **({"via": via} if via else {}))
    return sess.semantic().rpc("window-info", timeout=timeout)


EVAL_SOURCE_CAP = 512 * 1024  # bytes of elisp source; travels base64 in argv


def _read_source(file: str, rev: str | None) -> str:
    """The text of FILE, from the working tree or from git revision REV."""
    path = Path(file)
    if rev is None:
        try:
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ElateError(f"cannot read --file {file}: {exc}") from exc
    import subprocess
    try:
        proc = subprocess.run(
            ["git", "-C", str(path.resolve().parent), "show",
             f"{rev}:./{path.name}"],
            capture_output=True, check=False)
    except OSError as exc:
        raise ElateError(f"cannot run git for --rev {rev}: {exc}") from exc
    if proc.returncode:
        raise ElateError(f"git show {rev}:{file}: "
                         f"{proc.stderr.decode(errors='replace').strip() or 'failed'}")
    try:
        return proc.stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ElateError(f"git show {rev}:{file}: not UTF-8: {exc}") from exc


def eval_source(sess: Session, file: str, *, defun: str | None = None,
                rev: str | None = None) -> tuple[str, dict[str, Any]]:
    """Elisp source for ``eval --file FILE [--rev REV] [--defun NAME]``.

    Returns the form to evaluate and the metadata to merge into the
    result (``source_file``, ``rev``, ``defun``). Without DEFUN the file's
    text (from the working tree, or from git revision REV) is the form.
    With DEFUN only NAME's top-level definition runs, extracted inside
    Emacs by the Lisp reader from a file on disk: FILE itself, or a copy
    of the REV text written to the session's scratch dir.
    """
    meta: dict[str, Any] = {"source_file": file, "rev": rev, "defun": defun}
    if defun is None:
        source = _read_source(file, rev)
        if len(source.encode("utf-8")) > EVAL_SOURCE_CAP:
            raise ElateError(
                f"--file {file}: source exceeds the eval channel's "
                f"{EVAL_SOURCE_CAP // 1024} KiB cap (it travels over argv); "
                "eval a (load \"/path/to/file.el\") form instead")
        return source, meta
    if rev is None:
        src = Path(file).resolve()
        if not src.is_file():
            raise ElateError(f"cannot read --file {file}: not a file")
    else:
        text = _read_source(file, rev)
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", rev)
        src = sess.scratch_dir() / f"rev-{safe}-{Path(file).name}"
        src.write_text(text, encoding="utf-8")
        meta["source_path"] = str(src)
    form = f"(elate--eval-defun {elisp_string(str(src))} {elisp_string(defun)})"
    return form, meta


def window_lines(sess: Session, buffer: str | None = None,
                 timeout: float = 15.0, via: str | None = None) -> dict[str, Any]:
    """Per-screen-line display geometry of one window, as real JSON.

    Every visible screen line (a wrapped buffer line yields several) with
    its buffer start/end positions, absolute buffer line number, y and
    visible height relative to the text area (below any tab/header
    line), hidden pixels at the top/bottom and a partial flag; plus the
    window's start/end, vscroll, hscroll,
    text-area size and edges, char cell size and tab/header/mode line
    heights. Pixels are character cells on a TTY frame. BUFFER picks the
    window showing it (default: the selected window).
    """
    sess.log("lines", buffer=buffer, **({"via": via} if via else {}))
    return sess.semantic().rpc("lines", buffer, timeout=timeout)


POINTER_ACTIONS = ("warp", "query")


def pointer_action(
    sess: Session,
    action: str,
    *,
    x: int | None = None,
    y: int | None = None,
    buffer: str | None = None,
    pos: int | None = None,
    line: int | None = None,
    col: int | None = None,
    timeout: float = 15.0,
    via: str | None = None,
) -> dict[str, Any]:
    """Move ("warp") or read ("query") the real window-system pointer.

    Unlike `mouse_event`, which synthesizes events through the command
    loop, this drives the actual pointer — the thing code below the
    command loop (drag-and-drop ClientMessage handling in particular)
    reads. GUI sessions only.

    Warp targets are root-absolute pixels (x + y) or a buffer location
    (buffer, and pos or line/col; buffer defaults to the selected
    window's). Both actions reply with the resulting position, resolved
    to buffer/line/col when the pointer sits over one of the session's
    frames.
    """
    if action not in POINTER_ACTIONS:
        raise UsageError(
            f"unknown pointer action {action!r} (use {'/'.join(POINTER_ACTIONS)})")
    if sess.ui != "gui":
        raise UsageError(
            "pointer needs a GUI session; a TTY frame has no system pointer")
    targeting = {"x": x, "y": y, "buffer": buffer, "pos": pos,
                 "line": line, "col": col}
    given = {k for k, v in targeting.items() if v is not None}
    if action == "query":
        if given:
            raise UsageError(
                f"pointer query takes no target ({', '.join(sorted(given))} given)")
        sess.log("pointer", action=action,
                 **({"via": via} if via else {}))
        return sess.semantic().rpc("pointer", action, timeout=timeout)
    if (x is None) != (y is None):
        raise UsageError("pointer warp needs both --x and --y, or neither")
    if x is not None and given & {"buffer", "pos", "line", "col"}:
        raise UsageError(
            "pointer warp targets either --x/--y or a buffer location, not both")
    if x is None and not given:
        raise UsageError(
            "pointer warp needs a target: --x/--y or --buffer/--pos/--line/--col")
    if col is not None and line is None and pos is None:
        raise UsageError(
            "pointer warp --col needs --line (or --pos); a bare column has "
            "no row to land on")
    for label, value, minimum in (("pos", pos, 1), ("line", line, 1),
                                  ("col", col, 0)):
        if value is not None and value < minimum:
            raise ElateError(f"pointer {label} must be >= {minimum}, got {value}")
    b64 = base64.b64encode(
        json.dumps(targeting).encode("utf-8")).decode("ascii")
    sess.log("pointer", action=action,
             **{k: v for k, v in targeting.items() if v is not None},
             **({"via": via} if via else {}))
    return sess.semantic().rpc("pointer", action, b64, timeout=timeout)


DND_ACTIONS = ("copy", "move")


def _dnd_target_frame(info: dict[str, Any], buffer: str | None,
                      x: int | None, y: int | None) -> dict[str, Any]:
    """The window-info frame an XDND exchange should address."""
    frames = info.get("frames") or []
    if buffer is not None:
        for frame in frames:
            if any(w.get("buffer") == buffer
                   for w in frame.get("windows") or []):
                return frame
        raise ElateError(
            f"buffer {buffer!r} is not displayed in any window; show it "
            f"first, e.g. eval (pop-to-buffer {buffer!r})")
    if x is not None and y is not None:
        for frame in frames:
            left, top, right, bottom = frame.get("outer-edges") or (0, 0, 0, 0)
            if left <= x < right and top <= y < bottom:
                return frame
    for frame in frames:
        if frame.get("selected"):
            return frame
    raise ElateError("session has no frames")  # unreachable on a live session


def dnd_drop(
    sess: Session,
    *,
    uris: Sequence[str],
    buffer: str | None = None,
    pos: int | None = None,
    line: int | None = None,
    col: int | None = None,
    x: int | None = None,
    y: int | None = None,
    action: str = "copy",
    hover: bool = False,
    hover_ms: int = 500,
    timeout: float = 15.0,
    via: str | None = None,
) -> dict[str, Any]:
    """Synthesize a real XDND drag-and-drop onto the session's frame.

    An external X client (see :mod:`elate.xdnd`) speaks the full XDND
    protocol at the frame, so the drop exercises Emacs's C-level event
    dispatch, special-event-map, and x-dnd.el -- the exact layers that
    in-process event synthesis (`mouse_event`) bypasses. The pointer is
    warped to the target first: XdndDrop carries no coordinates, Emacs
    reads the live pointer position at drop time.

    X11 GUI sessions only. Targets mirror `pointer_action` warp:
    root-absolute x/y or a buffer location. A rejected drop is a result
    (status "rejected"), not an error. Every result carries the
    post-protocol "in-debugger" flag; a missing XdndFinished paired with
    in-debugger=true is returned as a normal result (the drop handler
    errored -- that is the finding, not a harness failure).
    """
    from . import xdnd

    if sess.ui != "gui":
        raise UsageError(
            "dnd needs a GUI session; XDND does not exist on a TTY")
    if action not in DND_ACTIONS:
        raise UsageError(
            f"unknown dnd action {action!r} (use {'/'.join(DND_ACTIONS)})")
    uris = list(uris)
    if not uris:
        raise UsageError("dnd drop needs at least one URI")
    for uri in uris:
        if not urllib.parse.urlsplit(uri).scheme:
            raise UsageError(
                f"{uri!r} is not a URI (no scheme); for a local file use "
                "file:// -- in Python: Path(p).resolve().as_uri()")
        if not uri.isascii():
            # text/uri-list is ASCII by spec; as_uri() percent-encodes.
            raise UsageError(
                f"{uri!r} is not ASCII; percent-encode it -- in Python: "
                "Path(p).resolve().as_uri()")
    if (x is None) != (y is None):
        raise UsageError("dnd drop needs both --x and --y, or neither")
    if x is not None and any(v is not None for v in (buffer, pos, line, col)):
        raise UsageError(
            "dnd drop targets either --x/--y or a buffer location, not both")
    if not 0 <= hover_ms <= 10000:
        raise UsageError(f"hover-ms must be 0..10000, got {hover_ms}")

    info = window_info(sess, timeout=timeout)
    frame = _dnd_target_frame(info, buffer, x, y)
    if frame.get("window-system") != "x":
        raise UsageError(
            "XDND is X11-only; this frame's window-system is "
            f"{frame.get('window-system') or 'tty'} (ns/pgtk drops are a "
            "future port)")
    target_window = frame.get("outer-window-id")
    if not target_window:
        raise ElateError("frame has no outer-window-id; cannot address it")
    display = sess.display or os.environ.get("DISPLAY")
    if not display:
        raise ElateError(
            "no DISPLAY to reach the session's X server: headless sessions "
            "record theirs in session.json; for a non-headless GUI session "
            "run where DISPLAY is set")

    # Warp first, then trust the warp's own report of where the pointer
    # actually sits: the live position (what Emacs reads at drop time)
    # and the XdndPosition coordinates must agree.
    landed = pointer_action(sess, "warp", x=x, y=y, buffer=buffer, pos=pos,
                            line=line, col=col, timeout=timeout, via=via)
    px, py = landed.get("x"), landed.get("y")
    if px is None or py is None:
        raise ElateError("pointer warp did not report a position")
    if px < 0 or py < 0:
        # XdndPosition packs coords as two unsigned 16-bit halves; a frame
        # on a monitor left of/above the X11 origin would wrap.
        raise ElateError(
            f"drop target sits at negative root coordinates ({px}, {py}), "
            "which XdndPosition cannot encode; move the frame onto a "
            "monitor at or right/below the origin")

    sess.log("dnd", action="drop", uris=uris,
             **{k: v for k, v in (("buffer", buffer), ("pos", pos),
                                  ("line", line), ("col", col),
                                  ("x", x), ("y", y)) if v is not None},
             landed_buffer=landed.get("buffer"), landed_x=px, landed_y=py,
             dnd_action=action, hover=hover,
             **({"hover_ms": hover_ms} if hover and hover_ms != 500 else {}),
             **({"via": via} if via else {}))

    def _idle_probe() -> dict[str, Any]:
        try:
            return sess.semantic().rpc("idle", timeout=5.0)
        except (EvalTimeout, TransportError, RpcError):
            return {}

    try:
        res = xdnd.xdnd_drop(display, int(target_window), int(px), int(py),
                             uris, action=action, hover=hover,
                             hover_ms=hover_ms, timeout=timeout)
    except xdnd.XdndError as exc:
        if exc.reason != "finished-timeout":
            raise
        probe = _idle_probe()
        if not probe.get("in-debugger"):
            raise
        # Emacs never sends XdndFinished when the drop handler threw it
        # into the debugger: that is the caller's finding, not a harness
        # failure. Inspect with `debug show`, unwind with `debug abort`.
        data = {
            "target-window": int(target_window),
            "xdnd-version": exc.xdnd_version,
            "display": display, "buffer": landed.get("buffer"),
            "x": px, "y": py, "uris": uris, "action": action,
            "status": "accepted", "dropped": True, "finished": False,
            "finished-success": None, "finished-action": None,
            "served-selection": exc.served_selection,
            "hover": False, "in-debugger": True,
            "recursion-depth": probe.get("recursion-depth"),
        }
        sess.log("dnd-result", **{k: v for k, v in data.items()
                                  if k != "uris"})
        return data

    probe = _idle_probe()
    data = {
        "target-window": res.target_window,
        "xdnd-version": res.xdnd_version,
        "display": display,
        "buffer": landed.get("buffer"),
        "x": res.x, "y": res.y,
        "uris": uris, "action": action,
        "status": res.status,
        "dropped": res.dropped,
        "finished": res.finished,
        "finished-success": res.finished_success,
        "finished-action": res.finished_action,
        "served-selection": res.served_selection,
        "hover": hover,
        "in-debugger": bool(probe.get("in-debugger")),
    }
    sess.log("dnd-result", **{k: v for k, v in data.items()
                              if k not in ("uris",)})
    return data


# --- Focus and ordered-event injection ------------------------------------
#
# send_events delivers an ordered stream of focus / mouse / key events
# through the same unread-command-events queue the mouse and type channels
# use, so they drain through the real command loop (and, for focus,
# special-event-map) in order. Two empirical constraints shape it:
#   * A focus event only fires at the HEAD of the queue and if Emacs is
#     waiting for input; otherwise it counts as an undefined key. So a mixed
#     sequence is split into per-turn batches (each focus event leading its
#     batch) and we wait for that before each.
#   * focus has no synchronous (execute-kbd-macro) delivery -- it rings the
#     bell -- so delivery is always via unread-command-events + a drain.

_MOUSE_EVENT_RE = re.compile(
    r"^(?P<event>down-mouse|up-mouse|drag-mouse|double-mouse|mouse)"
    r"-(?P<button>[1-3])$")
_WHEEL_RE = re.compile(r"^(?:wheel-up|wheel-down)$")
_MOVE_RE = re.compile(r"^mouse-movement$")
_LOC_RE = re.compile(r"^(?:@(?P<line>\d+),(?P<col>\d+)|#(?P<pos>\d+))$")


def _parse_event_loc(text: str) -> dict[str, int | None]:
    m = _LOC_RE.match(text)
    if not m:
        raise ElateError(
            f"bad event location {text!r}; use @LINE,COL (1-based line, "
            "0-based col) or #POS (1-based buffer position)")
    if m.group("pos") is not None:
        return {"pos": int(m.group("pos")), "line": None, "col": None}
    return {"pos": None, "line": int(m.group("line")),
            "col": int(m.group("col"))}


def parse_event_token(tok: str) -> dict[str, Any]:
    """One send-events token -> a spec dict for elate--event-from-spec.

    Tokens: focus-in / focus-out; down-mouse-N / mouse-N / up-mouse-N /
    drag-mouse-N / double-mouse-N / wheel-up / wheel-down (N=1..3) /
    mouse-movement, each with an optional @LINE,COL or #POS location
    (default: the window's point); key:KBD (e.g. key:RET, key:C-x) for an
    Emacs key sequence. A drag-mouse-N event starts at the batch's latest
    down-mouse location (its own location is the drag end); a focus token
    starts a new batch.
    """
    if tok.startswith("key:"):
        keys = tok[len("key:"):]
        if not keys:
            raise ElateError("empty key token; use key:KBD, e.g. key:RET")
        return {"type": "key", "keys": keys}
    if tok in ("focus-in", "focus-out"):
        return {"type": "focus", "dir": tok[len("focus-"):]}
    base, loc = tok, None
    cut = min((i for i in (tok.find("@"), tok.find("#")) if i >= 0), default=-1)
    if cut >= 0:
        base, loc = tok[:cut], _parse_event_loc(tok[cut:])
    mm = _MOUSE_EVENT_RE.match(base)
    if mm:
        return {"type": "mouse", "event": mm.group("event"),
                "button": int(mm.group("button")), "loc": loc}
    if _WHEEL_RE.match(base):
        return {"type": "mouse", "event": base, "button": 1, "loc": loc}
    if _MOVE_RE.match(base):
        return {"type": "mouse", "event": "mouse-movement", "button": 1,
                "loc": loc}
    raise ElateError(
        f"unknown event token {tok!r}; expected focus-in/focus-out, "
        "down-mouse-N/mouse-N/up-mouse-N/drag-mouse-N/double-mouse-N/"
        "wheel-up/wheel-down/mouse-movement (N=1..3, optional @LINE,COL or "
        "#POS), or key:KBD")


def _split_event_batches(specs: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Split SPECS into per-command-loop-turn batches.

    A focus event only fires at the head of unread-command-events, so each
    focus event starts a new batch; leading non-focus events form a batch
    of their own. Events after a focus event ride the same turn (they run
    as ordinary commands once the focus event has been dispatched).
    """
    batches: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    for s in specs:
        if s["type"] == "focus" and cur:
            batches.append(cur)
            cur = []
        cur.append(s)
    if cur:
        batches.append(cur)
    return batches


def _wait_reading_input(sess: Session, timeout: float) -> None:
    """Wait until Emacs waits for input: at top level, at a prompt, or in a
    command that reads a key without a time limit. While a command runs,
    Emacs takes a focus event for an undefined key."""
    deadline = time.monotonic() + timeout

    def probe() -> dict[str, Any] | None:
        # The whole budget: a probe that gives up early leaves a message in
        # the echo area.
        data = sess.semantic().rpc(
            "idle", timeout=max(0.5, deadline - time.monotonic()))
        reading = not data.get("unread") and data.get("idle") is not None
        return data if reading else None

    _wait_loop(sess, timeout, "Emacs to finish the running command", probe)


def send_events(
    sess: Session,
    tokens: Sequence[str],
    *,
    buffer: str | None = None,
    frame: str | None = None,
    set_focus_state: bool = False,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Inject an ordered stream of focus/mouse/key events into the session.

    TOKENS is a sequence of send-events tokens (see parse_event_token). The
    events drain through the command loop in order; focus events run
    handle-focus-in/out via special-event-map (firing
    after-focus-change-function and setting the last-focus-update frame
    parameter). With SET_FOCUS_STATE, a non-native shim also makes
    (frame-focus-state) report the injected state.

    Works for TTY and GUI sessions. The sequence is split into per-turn
    batches around focus events, and each focus event waits (up to TIMEOUT)
    until Emacs has finished what runs before it, so any ordering is
    faithful -- including a mouse-down dispatched before a focus-in.
    """
    specs = [parse_event_token(t) for t in tokens]
    if not specs:
        raise ElateError("send-events needs at least one event token")
    batches = _split_event_batches(specs)
    queued = 0
    data: dict[str, Any] = {}
    for batch in batches:
        if batch[0]["type"] == "focus":
            _wait_reading_input(sess, timeout)
        payload = {"events": batch, "buffer": buffer, "frame": frame,
                   "set_focus_state": set_focus_state}
        b64 = base64.b64encode(
            json.dumps(payload).encode("utf-8")).decode("ascii")
        data = sess.semantic().rpc("send-events", b64, timeout=timeout)
        queued += int(data.get("queued") or 0)
    # Settle so Emacs has read the whole sequence when this returns.
    _wait_type_drained(sess, timeout)
    return {**data, "queued": queued, "specs": len(specs),
            "batches": len(batches)}


def focus_event(
    sess: Session,
    direction: str,
    *,
    frame: str | None = None,
    set_focus_state: bool = False,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Inject a single focus-in / focus-out event (a send_events of one token)."""
    if direction not in ("in", "out"):
        raise ElateError(
            f"focus direction must be 'in' or 'out', got {direction!r}")
    data = send_events(sess, [f"focus-{direction}"], frame=frame,
                       set_focus_state=set_focus_state, timeout=timeout)
    return {**data, "focus": direction}


def _wm_resize_warning(want_cols: int, want_rows: int,
                       got_cols: int, got_rows: int, tol: int = 2) -> str | None:
    """A warning when a window manager overrode a requested GUI frame size.

    A tiling/managing window manager (AeroSpace, yabai, Amethyst, ...)
    resizes the frame out from under us; the gap between the size elate
    asked for and the settled size is the tell. Small deltas (cell
    rounding, minimum frame sizes) are ignored.
    """
    if abs(got_cols - want_cols) <= tol and abs(got_rows - want_rows) <= tol:
        return None
    return (f"window manager resized the GUI frame: requested "
            f"{want_cols}x{want_rows}, got {got_cols}x{got_rows} characters. "
            "A tiling window manager is likely managing elate's frame -- "
            "float the \"elate:<session>\" window in your WM config (see "
            "\"GUI sessions under tiling window managers\" in the README) to "
            "keep the size you set.")


def gui_wm_warning(sess: Session) -> str | None:
    """Best-effort warning if the WM resized this live GUI frame.

    Returns None for TTY sessions, dead sessions, or any probe failure --
    purely advisory, never raises.
    """
    if sess.ui != "gui" or not sess.is_alive():
        return None
    try:
        data = sess.semantic().rpc("frame-size")
    except (EvalTimeout, TransportError, RpcError):
        return None
    return _wm_resize_warning(sess.cols, sess.rows,
                              data.get("width", sess.cols),
                              data.get("height", sess.rows))


def resize_session(sess: Session, cols: int, rows: int) -> dict[str, Any]:
    """Resize the live session to COLS x ROWS characters."""
    if cols < 10 or rows < 4:
        raise ElateError(f"implausible size {cols}x{rows}")
    sess.require_alive()
    if sess.ui == "gui":
        data = sess.semantic().rpc("resize", cols, rows)
        # The resize RPC reports the settled size, so a WM that fought the
        # resize is visible right here.
        warning = _wm_resize_warning(cols, rows, data.get("width", cols),
                                     data.get("height", rows))
        if warning:
            data["wm_warning"] = warning
    else:
        sess.raw().resize(cols, rows)
        data = {}
    sess.cols, sess.rows = cols, rows
    sess.save()
    sess.log("resize", cols=cols, rows=rows)
    return {"cols": cols, "rows": rows, **data}
