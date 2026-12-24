"""Per-session sandbox builder.

Each session directory contains:

    home/    fake $HOME (+ XDG dirs) so nothing touches the real config
    init/    --init-directory target with a generated init.el
    server/  server.el socket dir (mode 0700)
    log/     JSONL transcript

Config modes:
    bare           -Q plus the agent only
    minimal        sensible deterministic test defaults + package under test
    init-file      user-supplied init file loaded inside the sandbox
    clean-install  minimal defaults + the package under test installed FOR
                   REAL via package-install-file into a sandbox-local
                   package-user-dir (autoloads, Package-Requires, and
                   byte-compilation exercised like a user install)
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path
from typing import Sequence

from .errors import ElateError
from .paths import agent_el_path
from .semantic import elisp_string

CONFIG_MODES = ("minimal", "bare", "init-file", "clean-install")

_MINIMAL_DEFAULTS = """\
;; Deterministic, test-friendly defaults.
;; With `load-prefer-newer' on, an Emacs whose own .el.gz files are newer
;; than their .elc needs jka-compr to load any of them, itself included.
(require 'jka-compr)
(setq inhibit-startup-screen t
      inhibit-startup-echo-area-message (user-login-name)
      initial-scratch-message nil
      debug-on-error t
      make-backup-files nil
      auto-save-default nil
      create-lockfiles nil
      use-dialog-box nil
      use-short-answers t
      ring-bell-function #'ignore
      confirm-kill-emacs nil
      confirm-kill-processes nil
      enable-recursive-minibuffers t
      load-prefer-newer t
      ;; Emacs silently turns a mouse-2 click arriving within 0.35s of a
      ;; wheel scroll into `ignore' (anti-accidental-paste).  Time-based
      ;; input dropping makes automated runs flaky: disable it.
      mouse-wheel-inhibit-click-time nil)
(menu-bar-mode -1)
(blink-cursor-mode -1)
(when (display-graphic-p)
  (setq use-file-dialog nil)
  (when (fboundp 'tool-bar-mode) (tool-bar-mode -1))
  (when (fboundp 'scroll-bar-mode) (scroll-bar-mode -1)))
"""


def _frame_geometry_forms(cols: int, rows: int,
                          title: str | None = None) -> list[str]:
    """Elisp pinning the initial GUI frame to COLS x ROWS characters.

    With TITLE, also set frame-title-format so a tiling window manager can
    recognize elate's frame (and be told to float it) -- see the README
    section on tiling window managers.
    """
    geometry = f"'((width . {cols}) (height . {rows}))"
    forms = [
        f"(setq initial-frame-alist (append {geometry} initial-frame-alist))",
        f"(setq default-frame-alist (append {geometry} default-frame-alist))",
    ]
    if title:
        forms.append(f"(setq frame-title-format {elisp_string(title)})")
    return forms


# The clipboard is not part of the sandbox: without this, a kill in a GUI
# session replaces what the user copied, and a yank inserts it.
_NO_CLIPBOARD_FORM = "(setq select-enable-clipboard nil)"


# After a crash of an app with the same bundle id, macOS asks at launch
# whether to reopen its windows, and Emacs waits in that dialog before it
# reads any Lisp. The argument (a Cocoa user default) suppresses the
# question. Emacs itself rejects it as an unknown option unless
# `command-switch-alist' handles it, and stops processing the command line
# there -- so it goes last. The form goes after the user's startup code,
# which may set that variable.
_MACOS_NO_REOPEN_ARGS = ["-ApplePersistenceIgnoreState", "YES"]
_MACOS_NO_REOPEN_FORM = (
    "(push '(\"-ApplePersistenceIgnoreState\" . "
    "(lambda (_) (pop command-line-args-left))) command-switch-alist)")


def _agent_form(session_dir: Path) -> str:
    """Elisp that loads the agent and opens the session's socket.

    An error here would leave Emacs in a debugger nothing can reach yet:
    record it for the controller and exit instead.
    """
    # One line: it can be a command-line argument, and `ps` is read by line.
    return (
        "(condition-case err (let ((debug-on-error nil)) "
        f"(load {elisp_string(str(agent_el_path()))} nil t) "
        "(elate-agent-init)) (error "
        "(write-region (concat (error-message-string err) \"\\n\") nil "
        f"{elisp_string(str(session_dir / 'init-error'))} 'append 'silent) "
        "(kill-emacs 1)))")


def create_dirs(session_dir: Path) -> dict[str, Path]:
    """Create the sandbox directory tree; return the named subdirs."""
    dirs = {
        "home": session_dir / "home",
        "init": session_dir / "init",
        "server": session_dir / "server",
        "log": session_dir / "log",
        "scratch": session_dir / "scratch",
    }
    for d in dirs.values():
        d.mkdir(parents=True, exist_ok=True)
    dirs["server"].chmod(0o700)
    # XDG dirs inside the fake home.
    for sub in (".config", ".local/share", ".local/state", ".cache"):
        (dirs["home"] / sub).mkdir(parents=True, exist_ok=True)
    return dirs


def _load_forms(loads: Sequence[str]) -> list[str]:
    """Elisp forms that put the package under test on `load-path` and load it."""
    forms: list[str] = []
    for entry in loads:
        path = Path(entry).expanduser().resolve()
        if not path.exists():
            raise ElateError(f"--load path does not exist: {entry}")
        if path.is_dir():
            forms.append(f"(add-to-list 'load-path {elisp_string(str(path))})")
        else:
            forms.append(f"(add-to-list 'load-path {elisp_string(str(path.parent))})")
            forms.append(f"(load {elisp_string(str(path))} nil t)")
    return forms


_FEATURE_RE = re.compile(r"^[A-Za-z0-9+_./-]+$")


def _require_forms(requires: Sequence[str]) -> list[str]:
    """Elisp `(require 'FEATURE)` forms for the --require arguments."""
    forms: list[str] = []
    for feature in requires:
        if not _FEATURE_RE.match(feature):
            raise ElateError(
                f"--require expects a feature name (a lisp symbol), "
                f"got {feature!r}")
        forms.append(f"(require '{feature})")
    return forms


def _validated_eval_file(entry: str) -> Path:
    """Resolved path of an --eval-file argument; error if it is not a file."""
    path = Path(entry).expanduser().resolve()
    if not path.is_file():
        raise ElateError(f"--eval-file does not exist: {entry}")
    return path


def profiles_dir() -> Path:
    """Directory holding named --profile snippets (the real config home)."""
    config_home = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(config_home) / "elate" / "profiles"


def _resolve_profile(name: str) -> Path:
    """File for a --profile NAME: a literal .el path, else <profiles>/NAME.el."""
    if "/" in name or name.endswith(".el"):
        path = Path(name).expanduser().resolve()
    else:
        path = profiles_dir() / f"{name}.el"
    if not path.is_file():
        raise ElateError(
            f"--profile {name!r} not found at {path} -- create that file, "
            "or pass a path to a .el file")
    return path


def _eval_file_forms(paths: Sequence[Path]) -> list[str]:
    """`load' forms for plain elisp files run at startup.

    Unlike `--load', these do NOT add anything to `load-path' -- a profile
    is a settings snippet, not a package -- and run before
    `emacs-startup-hook' like every other startup form.
    """
    return [f"(load {elisp_string(str(p))} nil t)" for p in paths]


# clean-install: install for real instead of load-path injection.  The
# package archives are emptied so nothing can touch the network -- a
# dependency that is not built in fails the install with a clear,
# structured init-error (elate-clean-install pre-checks Package-Requires
# and names every missing dependency).
_CLEAN_INSTALL_PRELUDE = """\
;; clean-install: a real package install into a sandbox-local elpa/.
(require 'package)
(setq package-user-dir (expand-file-name "elpa" elate-session-dir)
      package-archives nil
      ;; package.el saves `package-selected-packages' via Custom after
      ;; init; without an explicit custom-file that save would rewrite
      ;; this generated init.el.
      custom-file (expand-file-name "custom.el" elate-session-dir))
(package-initialize)"""


def _install_forms(loads: Sequence[str]) -> list[str]:
    """Elisp forms that package-install the package(s) under test."""
    forms: list[str] = [_CLEAN_INSTALL_PRELUDE]
    seen: set[str] = set()
    for entry in loads:
        path = Path(entry).expanduser().resolve()
        if not path.exists():
            raise ElateError(f"--load path does not exist: {entry}")
        # Dedup on the real path (matrix-style): the same package via
        # different spellings must not install twice and show up twice
        # in info's "installed".
        key = os.path.realpath(path)
        if key in seen:
            continue
        seen.add(key)
        forms.append(f"(elate-clean-install {elisp_string(str(path))})")
    return forms


def build_sandbox(
    session_dir: Path,
    *,
    config: str = "minimal",
    init_file: str | None = None,
    loads: Sequence[str] = (),
    requires: Sequence[str] = (),
    evals: Sequence[str] = (),
    eval_files: Sequence[str] = (),
    profiles: Sequence[str] = (),
    home_seed: str | None = None,
    ui: str = "tty",
    cols: int = 120,
    rows: int = 36,
    monitor: str | int | None = None,
    position: tuple[int, int] | None = None,
) -> list[str]:
    """Build the sandbox and return the Emacs argument vector (sans binary).

    TTY sessions get -nw; GUI sessions get a windowed Emacs whose initial
    frame is pinned to COLS x ROWS characters. The agent is loaded and
    initialized in every mode.
    """
    if config not in CONFIG_MODES:
        raise ElateError(f"unknown config mode: {config}")
    if config == "init-file" and not init_file:
        raise ElateError("config mode 'init-file' requires --init-file PATH")
    if config == "clean-install" and not loads:
        raise ElateError(
            "config mode 'clean-install' needs --load PATH(s) pointing at "
            "the package to install (an .el file, a package tar, or a "
            "package directory)")
    if init_file:
        if config not in ("minimal", "init-file"):
            # Mirrors start_session: never silently downgrade an
            # explicitly conflicting mode (bare / clean-install).
            raise ElateError(
                f"an init file conflicts with config {config!r}: an init "
                "file implies config 'init-file'; drop one of the two")
        config = "init-file"
        init_path = Path(init_file).expanduser().resolve()
        if not init_path.is_file():
            raise ElateError(f"--init-file does not exist: {init_file}")
    if home_seed is not None:
        seed_path = Path(home_seed).expanduser().resolve()
        if not seed_path.is_dir():
            raise ElateError(
                f"--home-seed must be an existing directory: {home_seed}")

    dirs = create_dirs(session_dir)
    if home_seed is not None:
        # Merge the fixture tree INTO the fake $HOME *before* Emacs launches,
        # so rc files (.bashrc/.zshrc/.config/...) are in place before any
        # shell or other subprocess the session spawns (e.g. a package that
        # auto-launches one on emacs-startup-hook). This keeps the sandbox's
        # isolation, unlike pointing HOME at a real directory. The
        # pre-created XDG dirs survive the merge; fixture files win.
        shutil.copytree(seed_path, dirs["home"], dirs_exist_ok=True,
                        symlinks=True)
    # Reusable startup snippets: --eval-file (a forms file) then --profile (a
    # named forms file), both loaded like inline --eval but before the inline
    # evals, so an inline --eval can override a profile. Resolved up front so
    # a missing file fails before Emacs is launched.
    startup_files = ([_validated_eval_file(p) for p in eval_files]
                     + [_resolve_profile(n) for n in profiles])
    set_session_dir = f"(setq elate-session-dir {elisp_string(str(session_dir))})"

    ui_args = ["-nw"] if ui == "tty" else []
    # GUI placement (--monitor/--position): set up before the initial frame
    # is shown; inside elate-guard so an unknown monitor is an init error.
    placement = None
    if ui == "gui" and (monitor is not None or position is not None):
        x, y = position or (0, 0)
        target = ("nil" if monitor is None else str(monitor)
                  if isinstance(monitor, int) else elisp_string(monitor))
        placement = f"(elate-guard (elate-place-initial-frame {target} {x} {y}))"
    # GUI frames are titled "elate:<session>" so a tiling window manager
    # can be configured to float just elate's windows (see the README).
    frame_title = f"elate:{session_dir.name}"
    macos_gui = ui == "gui" and sys.platform == "darwin"

    if config == "bare":
        # User forms run inside elate-guard so a failing form is recorded
        # in <session>/init-error (surfaced by `elate start`) instead of
        # silently dropping the session into the debugger.
        args = [*ui_args, "-Q", "--eval", set_session_dir,
                "--eval", _agent_form(session_dir)]
        if placement:
            args += ["--eval", placement]
        if ui == "gui":
            # Command-line --eval runs before frame-notice-user-settings
            # applies the user frame settings, so the alists set here
            # shape the initial frame exactly like an init file would.
            for form in [*_frame_geometry_forms(cols, rows, frame_title),
                         _NO_CLIPBOARD_FORM]:
                args += ["--eval", form]
        for form in _load_forms(loads):
            args += ["--eval", f"(elate-guard {form})"]
        for form in _require_forms(requires):
            args += ["--eval", f"(elate-guard {form})"]
        for form in _eval_file_forms(startup_files):
            args += ["--eval", f"(elate-guard {form})"]
        for form in evals:
            args += ["--eval", f"(elate-guard {form})"]
        if macos_gui:
            args += ["--eval", _MACOS_NO_REOPEN_FORM, *_MACOS_NO_REOPEN_ARGS]
        return args

    # minimal / init-file: generate init/init.el and use --init-directory.
    lines = [
        ";;; init.el --- generated by elate -- do not edit  -*- lexical-binding: t; -*-",
        set_session_dir,
    ]
    if ui == "gui":
        lines += [*_frame_geometry_forms(cols, rows, frame_title),
                  _NO_CLIPBOARD_FORM]
    if config in ("minimal", "clean-install"):
        lines.append(_MINIMAL_DEFAULTS)
    # Agent first, so the semantic channel is up even if user code errors.
    lines.append(_agent_form(session_dir))
    if placement:
        lines.append(placement)
    # User-supplied startup code runs inside elate-guard: errors land in
    # <session>/init-error for `elate start` to report, instead of leaving
    # the session in the debugger with a green "started" message.
    user_lines: list[str] = []
    if config == "init-file":
        user_lines.append(f"(load {elisp_string(str(init_path))} nil t)")
    if config == "clean-install":
        user_lines += _install_forms(loads)
    else:
        user_lines += _load_forms(loads)
    user_lines += _require_forms(requires)
    user_lines += _eval_file_forms(startup_files)
    user_lines += list(evals)
    if user_lines:
        lines.append("(elate-guard\n " + "\n ".join(user_lines) + ")")
    if macos_gui:
        lines.append(_MACOS_NO_REOPEN_FORM)
    (dirs["init"] / "init.el").write_text("\n".join(lines) + "\n", encoding="utf-8")

    return [*ui_args, "--init-directory", str(dirs["init"]),
            *(_MACOS_NO_REOPEN_ARGS if macos_gui else [])]


# Env vars environment() sets to isolate the sandbox; user env must not
# override them (that would break $HOME isolation / home_seed).
RESERVED_ENV = frozenset(
    {"HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
     "XDG_CACHE_HOME", "ELATE_SCRATCH", "ELATE_SESSION"})

# A POSIX environment-variable name. Enforced because the tty boot builds a
# shell `env NAME=value ...` prefix: an unconstrained NAME (e.g. containing
# `$(...)`, `;`, spaces) would break the launch or -- worse -- inject a
# command that runs on the HOST, outside the sandbox.
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def validate_env(env: dict[str, str]) -> None:
    """Reject env that would break sandbox isolation or the shell launch.

    The single choke point for user env (every entry point -- CLI
    `--env`, a scenario `session.env`, MCP -- funnels through here via
    `start_session`).
    """
    reserved = sorted(set(env) & RESERVED_ENV)
    if reserved:
        raise ElateError(
            f"env cannot override the sandbox isolation vars {reserved}; "
            "drop them (or use home_seed to seed $HOME)")
    for key in env:
        if not _ENV_NAME_RE.match(key):
            raise ElateError(
                f"invalid env var name {key!r}: must match "
                "[A-Za-z_][A-Za-z0-9_]* (a POSIX shell variable name)")


def environment(session_dir: Path,
                extra: dict[str, str] | None = None,
                name: str | None = None) -> dict[str, str]:
    """Environment overrides isolating the session from the real $HOME.

    EXTRA carries user-supplied vars (session "env"); they are added but
    can never override the isolation vars above (validated loudly upstream,
    and defended here). $ELATE_SCRATCH points eval'd code at the session's
    private scratch directory, and $ELATE_SESSION (when NAME is given)
    carries the session's own name -- so in-session code has a canonical
    collision-free place for artifacts without being told one.
    """
    home = session_dir / "home"
    env = {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "ELATE_SCRATCH": str(session_dir / "scratch"),
    }
    if name:
        env["ELATE_SESSION"] = name
    for k, v in (extra or {}).items():
        env.setdefault(k, v)  # isolation vars win
    return env
