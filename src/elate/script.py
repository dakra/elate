"""Replayable scenario scripts: validate, run, export (Phase 5).

Format: JSON, deliberately not YAML. Rationale: zero new runtime
dependency; AI harnesses and CI both emit/parse JSON natively; and every
other elate surface (--json, the MCP contract, the JSONL transcript)
already speaks it, so one grammar serves the whole tool and the
transcript->script exporter is a near-identity mapping. The affordances
YAML would have added are replaced explicitly: a "comment" key is allowed
on every step (a step with only a comment is recorded as a "comment"
annotation, not a skipped step), "skip": true disables a step without
deleting it (the exporter marks its assertion stubs this way), and
"optional": true lets a step fail without failing or stopping the run;
unknown *top-level* keys are ignored so
scripts can carry metadata ("name", "exported_at", ...). Step keys AND
their value types are validated strictly up front -- a typoed option, a
wrong-typed number/bool, a bad enum value, or an option on the wrong
step kind is a loud error before anything boots, never a silent no-op
or a mid-run crash.

A script:

    {
      "name": "demo",
      "params": {"shell": "/bin/zsh"},
      "session": {"ui": "tty", "size": "100x30", "config": "minimal",
                  "load": ["./my-pkg.el"], "eval": ["(my-setup)"],
                  "env": {"SHELL": "{{shell}}"}},
      "defaults": {"timeout": 8, "min_idle": 0.3},
      "steps": [
        {"keys": "M-x my-mode RET"},
        {"wait": "text", "pattern": "ready", "buffer": "*scratch*"},
        {"assert": {"buffer_contains": "ready"}},
        {"test": "my-", "load_files": ["./tests/my-tests.el"]},
        {"assert": {"tests": {"unexpected": 0}}}
      ]
    }

A "params" block declares {{var}} template defaults; every {{var}} in a
string value is substituted before validation, and `--set NAME=VALUE`
(matrix: `--param`) overrides a default -- so one scenario drives N shells
(an unknown {{var}} is a loud error).

A "variants" block declares NAMED binding sets that move together (a
nushell config needs its shell, its echo alias, and its setup snippet to
change as one), e.g. {"variants": {"bash": {"shell": "/bin/bash"},
"nu": {"shell": "/usr/bin/nu", "setup": "def e ..."}}}. `run --variant
NAME` overlays one set on the params defaults ({{variant}} binds the
active name, "" when none is selected); `matrix` runs every declared
variant by default, crossed with the Emacs axis and any --param axes.
Precedence per variable: params default < variant binding < --set. The
name "variant" is reserved for the implicit binding.

Relative paths in a script (session load/init_file, test load_files,
lint files, screenshot output) resolve against the script file's
directory, so a script can live next to the package it tests and run
from any working directory.

`run_script` runs the steps in order against a fresh throwaway session
(the default -- lint executes compile-time code and lint/test results
depend on session history, so a shared session gives non-reproducible
verdicts) and, by default, stops at the first failure; a failed step
embeds a state snapshot, matching the error convention everywhere else
in elate. ON_FAILURE "continue" runs every step regardless (for a
regression matrix that must report every check, not just the first to
break); "next-group" skips the rest of the failed group only.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import compose, diagnostics, eld, paths
from . import session as S
from .errors import (ClientMissing, ElateError, NotRunnable, WaitTimeout,
                     rejecting)

MAX_STEP_TIMEOUT = 600.0

# What a failed step does to the rest of the run.
ON_FAILURE = ("stop", "next-group", "continue")

# Seconds "cleanup" groups may still start steps after the run's deadline.
CLEANUP_GRACE = 30.0

_SIZE_RE = re.compile(r"^(\d+)x(\d+)$")

VERBS = ("keys", "type", "eval", "wait", "mouse", "focus", "send_events",
         "dnd", "menu", "test", "lint", "screenshot", "resize", "assert")

# Keys allowed on every step besides the verb itself.
#   "optional": a failing step does not fail the run and does not stop it
#   (later steps still run) -- for checks that are allowed to fail.
#   "expect": "fail" (a.k.a. "xfail": true) marks a KNOWN failure: if the
#   step fails it is reported as xfail (non-gating, run continues); if it
#   unexpectedly passes it is an xpass (fails the run -- drop the marker).
#   "xfail" may instead be a map {variant name -> reason}: the step is
#   expected to fail only under those variants (the matching reason lands
#   in the record), and gates normally everywhere else.
#   "reason" annotates why a step is optional/xfail (bool form only; the
#   map form carries its reasons as the values).
#   "group" (sticky) names a test group: the step and every following step
#   belong to it until another "group" appears, so a run reports named
#   verdicts ("dw: PASS, u: XFAIL, cc: FAIL") instead of bare indices. A
#   verb-less {"group": "dw"} step is a pure boundary marker;
#   {"group": null} ends the current group (following steps are ungrouped).
#   "role" (next to "group") marks that group as "setup" (a failure in it
#   ends the run) or "cleanup" (it runs even after the run was ended).
_COMMON_KEYS = {"comment", "skip", "optional", "expect", "xfail", "reason",
                "group", "role"}
_ROLES = ("setup", "cleanup")

# Option keys allowed per verb (mirroring the CLI flags).
_STEP_OPTIONS: dict[str, set[str]] = {
    "keys": {"delivery", "timeout"},
    "type": set(),
    "eval": {"timeout", "buffer"},
    "wait": {"pattern", "pred", "buffer", "timeout", "min_idle"},
    "mouse": {"button", "buffer", "pos", "line", "col", "part", "x", "y",
              "dx", "dy", "to_buffer", "to_pos", "to_line", "to_col",
              "to_part", "to_x", "to_y", "to_dx", "to_dy", "steps",
              "direction", "count", "delivery", "timeout"},
    "focus": {"frame", "set_focus_state", "timeout"},
    "send_events": {"buffer", "frame", "set_focus_state", "timeout"},
    "dnd": {"buffer", "pos", "line", "col", "x", "y", "action", "hover",
            "hover_ms", "timeout", "allow_rejected"},
    "menu": {"item", "timeout"},
    "test": {"load_files", "timeout", "allow_unexpected"},
    "lint": {"timeout", "allow_findings"},
    "screenshot": {"ansi", "region", "window", "points"},
    "resize": set(),
    "assert": set(),
}

# Option keys that only apply to a particular wait kind: an option on
# the wrong kind would be silently ignored at run time, which is exactly
# the quiet failure strict validation exists to prevent.
_WAIT_OPTIONS: dict[str, set[str]] = {
    "idle": {"min_idle"},
    "text": {"pattern", "buffer"},
    "prompt": set(),
    "until": {"pred", "buffer"},
}

# Assertion kinds -> extra option keys each kind accepts.
_ASSERT_KINDS: dict[str, set[str]] = {
    "buffer_contains": {"buffer"},
    "buffer_matches": {"buffer"},
    "state": set(),
    "messages_match": set(),
    "popup": set(),
    "tests": set(),
    "lint_clean": set(),
    "eval": {"timeout", "buffer"},
    "snapshot": set(),  # options live inside the value object, not as siblings
    "pixel": set(),  # {"x", "y", "color", "tolerance", "window"} inside the value
    "redraw": set(),
}

_SNAPSHOT_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SNAPSHOT_OF = ("screen", "faces", "state")
_SNAPSHOT_KEYS = {"name", "of", "buffer", "from", "to", "ansi", "region",
                  "window", "tolerance", "max_diff"}
_PIXEL_KEYS = {"x", "y", "color", "tolerance", "window"}
_REGION_RE = re.compile(r"^\s*-?\d+\s*,\s*-?\d+\s*,\s*\d+\s*,\s*\d+\s*$")


def _check_crop(obj: dict[str, Any], where: str) -> None:
    """"region" ("X,Y,W,H" frame pixels) and "window" (true or a buffer)."""
    region = obj.get("region")
    if region is not None and not (isinstance(region, str)
                                   and _REGION_RE.match(region)):
        raise ElateError(f'{where}: "region" must be "X,Y,W,H" in frame '
                         f"pixels, got {region!r}")
    window = obj.get("window")
    if window is not None and not isinstance(window, (bool, str)):
        raise ElateError(f'{where}: "window" must be true or a buffer name')
    if region is not None and window not in (None, False):
        raise ElateError(f'{where}: "region" and "window" are exclusive')

_SESSION_KEYS = {"ui", "size", "config", "init_file", "load", "require",
                 "eval",
                 "eval_file", "profile", "home_seed", "env",
                 "emacs", "headless", "allow_init_error", "monitor",
                 "position", "background"}

_DEFAULT_TIMEOUTS = {"keys": 15.0, "eval": 15.0, "wait": 10.0,
                     "mouse": 15.0, "focus": 15.0, "send_events": 15.0,
                     "dnd": 15.0, "menu": 10.0, "test": 60.0, "lint": 60.0}


# ---------------------------------------------------------------------------
# Loading & validation

# A {{var}} reference: any single non-space, non-brace token (so kebab-case
# and dotted names like {{my-var}} / {{a.b}} are real references, substituted
# or reported-missing -- never silently left literal). A brace run with
# whitespace inside ({{ not a var }}) is not a reference and stays literal.
_TEMPLATE_RE = re.compile(r"\{\{\s*([^\s{}]+)\s*\}\}")


def _substitute(node: Any, bindings: dict[str, str], missing: set[str]) -> Any:
    """Replace every {{var}} in string values of NODE using BINDINGS.

    Recurses through lists and dict VALUES (keys are never templated); a
    {{var}} with no binding is collected into MISSING (reported at once).
    """
    if isinstance(node, str):
        def repl(m: "re.Match[str]") -> str:
            name = m.group(1)
            if name in bindings:
                return bindings[name]
            missing.add(name)
            return m.group(0)
        return _TEMPLATE_RE.sub(repl, node)
    if isinstance(node, list):
        return [_substitute(x, bindings, missing) for x in node]
    if isinstance(node, dict):
        return {k: _substitute(v, bindings, missing) for k, v in node.items()}
    return node


def template_vars(node: Any) -> set[str]:
    """Every {{var}} name referenced in NODE's string values (recursively)."""
    names: set[str] = set()
    if isinstance(node, str):
        names.update(_TEMPLATE_RE.findall(node))
    elif isinstance(node, list):
        for x in node:
            names |= template_vars(x)
    elif isinstance(node, dict):
        for v in node.values():
            names |= template_vars(v)
    return names


@rejecting()
def declared_variants(raw: Any) -> dict[str, dict[str, str]]:
    """Validate and return the scenario's "variants" block ({} if absent).

    A variant is a NAMED set of {{var}} bindings that co-vary (one shell's
    interpreter + echo alias + setup snippet move together, which
    independent --param axes cannot express). Names are restricted to the
    same charset as session names and capped: they become CLI tokens
    (--variant n1,n2 splits on commas), snapshot-stem components
    (+variant-<name>) and axis values, so no downstream sanitization is
    ever needed.
    """
    if not isinstance(raw, dict):
        return {}
    block = raw.get("variants")
    if block is None:
        return {}
    if not isinstance(block, dict) or not block:
        raise ElateError(
            'script "variants" must be a non-empty object of '
            "name -> {var -> value}")
    for name, bindings in block.items():
        if not (isinstance(name, str) and len(name) <= 32
                and _SANE_NAME_RE.match(name)):
            raise ElateError(
                f"variant name {name!r} must be alphanumeric with ._- "
                "(no commas/spaces; max 32 chars) -- it becomes a CLI "
                "token and a snapshot-stem component")
        if not (isinstance(bindings, dict) and all(
                isinstance(k, str) and (isinstance(v, str) or k == "requires")
                for k, v in bindings.items())):
            raise ElateError(
                f'variant {name!r} must be an object of string -> string '
                '(plus an optional "requires" object)')
        if "variant" in bindings:
            raise ElateError(
                f"variant {name!r} binds 'variant', which is reserved: "
                "{{variant}} is bound implicitly to the active variant name")
    return block


@rejecting()
def render_script(raw: Any, overrides: dict[str, str],
                  variant: str | None = None) -> dict[str, Any]:
    """Apply {{var}} templating to a raw scenario dict; return the result.

    Bindings are the scenario's own "params" block (defaults), overlaid
    with the VARIANT's binding set from the "variants" block, the implicit
    "variant" -> active-name binding (present whenever a variants block is
    declared; "" when none is selected), then OVERRIDES (CLI --set /
    --set-file, matrix --param). The "params" and "variants" blocks are
    consumed (not templated, and dropped from the result). An unknown
    {{var}} or variant name is a loud error before anything boots. Called
    once per matrix combo, so it must not mutate RAW.
    """
    if not isinstance(raw, dict):
        raise ElateError('a script must be a JSON object with a "steps" list')
    variants = declared_variants(raw)
    raw = dict(raw)
    raw.pop("variants", None)
    params = raw.pop("params", None)
    bindings: dict[str, str] = {}
    if params is not None:
        if not (isinstance(params, dict) and all(
                isinstance(k, str) and isinstance(v, str)
                for k, v in params.items())):
            raise ElateError(
                'script "params" must be an object of string -> string')
        if "variant" in params:
            raise ElateError(
                "params key 'variant' is reserved: {{variant}} is bound "
                "implicitly to the active variant name (select one with "
                "--variant)")
        bindings.update(params)
    if variant is not None:
        if not variants:
            raise ElateError(
                f"variant {variant!r} selected but the scenario declares "
                'no "variants" block')
        if variant not in variants:
            raise ElateError(
                f"unknown variant {variant!r}; the scenario declares "
                f"{sorted(variants)}")
        bindings.update({k: v for k, v in variants[variant].items()
                         if k != "requires"})
        raw["requires"] = compose.merge_requires(
            raw.get("requires"), variants[variant].get("requires"))
    if variants:
        bindings["variant"] = variant or ""
    if "variant" in overrides:
        raise ElateError(
            "'variant' cannot be bound directly (--set/--set-file/--param/"
            "params): it is reserved for the active variant name; select a "
            "variant with --variant instead")
    bindings.update(overrides)
    missing: set[str] = set()
    rendered = _substitute(raw, bindings, missing)
    if missing:
        hint = ('"params"/"variants" block' if variants
                else '"params" block')
        raise ElateError(
            f"unknown template variable(s) {sorted(missing)}: define them in "
            f"a {hint}, or pass --set NAME=VALUE (matrix: --param)")
    _check_xfail_variants(rendered, variants)
    return rendered


def _check_xfail_variants(rendered: dict[str, Any],
                          variants: dict[str, dict[str, str]]) -> None:
    """Every map-form "xfail" key must name a declared variant.

    A typo'd key would otherwise make the step silently gate everywhere --
    the exact quiet failure the map exists to prevent. The walk is lenient
    (only dict steps with dict "xfail" values): validate_script owns the
    precise shape errors; this cross-check lives here because only
    render_script still has the "variants" block.
    """
    steps = rendered.get("steps")
    if not isinstance(steps, list):
        return
    for index, step in enumerate(steps, 1):
        if not isinstance(step, dict) or not any(v in step for v in VERBS):
            # A verbless step (comment/group marker) never reaches runtime
            # classification and validate_script rejects any "xfail" on it
            # with the precise message -- don't preempt that with a
            # misleading "needs a variants block" here.
            continue
        xf = step.get("xfail")
        if not isinstance(xf, dict):
            continue
        if not variants:
            raise ElateError(
                f'step {index}: a map-form "xfail" needs a "variants" '
                "block -- its keys are variant names")
        unknown = sorted(k for k in xf if k not in variants)
        if unknown:
            raise ElateError(
                f'step {index}: "xfail" variant(s) {unknown} are not '
                f'declared in "variants" (declared: {sorted(variants)})')


@rejecting()
def load_raw(path: str | Path, use_config: bool = True,
             emacs: str | None = None) -> tuple[Any, Path]:
    """Read a scenario to a raw value + base_dir (no templating/validation).

    PATH "-" reads the scenario from stdin (base_dir: the working
    directory). A ``.eld`` file (or stdin text starting with "(" or ";")
    is an s-expression scenario, read by EMACS (default: emacs on PATH);
    see :mod:`elate.eld`. The project config, includes, and step
    templates are applied (see :mod:`elate.compose`; USE_CONFIG=False
    skips the project config). For callers that render per parameter
    combo (matrix): read once, then `render_script` + `validate_script`
    per combo.
    """
    with eld.reading_with(emacs):
        if str(path) == "-":
            text = sys.stdin.read()
            if eld.looks_like_eld(text):
                raw = eld.loads(text)
            else:
                try:
                    raw = json.loads(text)
                except ValueError as exc:
                    raise ElateError(
                        f"cannot parse the script on stdin: {exc}") from exc
            base = Path.cwd().resolve()
        else:
            p = Path(path).expanduser()
            if not p.is_file():
                raise ElateError(f"script file does not exist: {path}")
            if eld.is_eld(p):
                raw = eld.load(p, name=str(path))
            else:
                try:
                    raw = json.loads(p.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise ElateError(
                        f"cannot read script {path}: {exc}") from exc
            base = p.parent.resolve()
        return compose.prepare(raw, base, use_config=use_config), base


def load_script(path: str | Path,
                overrides: dict[str, str] | None = None,
                variant: str | None = None,
                use_config: bool = True,
                emacs: str | None = None,
                ) -> tuple[dict[str, Any], Path]:
    """Read, template, and validate a scenario file; return (script, base_dir).

    OVERRIDES bind {{var}} templates (over any scenario "params" defaults);
    VARIANT selects one named "variants" binding set (between the two).
    BASE_DIR is the script file's directory: relative paths inside the
    script resolve against it. EMACS reads a ``.eld`` scenario.
    """
    raw, base = load_raw(path, use_config=use_config, emacs=emacs)
    script = render_script(raw, overrides or {}, variant=variant)
    validate_script(script)
    return script, base


@rejecting()
def validate_script(script: Any) -> None:
    """Validate the script shape; raise ElateError with a precise message."""
    if not isinstance(script, dict):
        raise ElateError('a script must be a JSON object with a "steps" list')
    steps = script.get("steps")
    if not isinstance(steps, list):
        raise ElateError('script needs a "steps" list')
    cfg = script.get("session")
    if cfg is not None:
        _validate_session_config(cfg)
    defaults = script.get("defaults")
    if defaults is not None:
        _validate_defaults(defaults)
    if script.get("requires") is not None:
        _validate_requires(script["requires"])
    if script.get("timeout_scale") is not None:
        timeout_scale(config=script)  # raises on a bad value
    if not steps:
        # An empty CI script "passing" vacuously is far more likely a
        # typo (or a truncated export) than intent: be loud.
        raise ElateError(
            'script "steps" is empty -- a script with nothing to run '
            "cannot pass; add steps (or assertions)")
    for index, step in enumerate(steps, 1):
        _validate_step(step, index)


_REQUIRES_KEYS = {"env", "executable", "command"}


def _validate_requires(block: Any) -> None:
    if not isinstance(block, dict):
        raise ElateError('"requires" must be an object of env/executable/command')
    unknown = sorted(set(block) - _REQUIRES_KEYS)
    if unknown:
        raise ElateError(f'"requires": unknown key(s) {unknown}; known: '
                         f"{sorted(_REQUIRES_KEYS)}")
    for key, val in block.items():
        items = val if isinstance(val, list) else [val]
        if not items or not all(isinstance(v, str) and v for v in items):
            raise ElateError(f'"requires" {key!r} must be a non-empty string '
                             "or a list of them")


def unmet_requirement(script: dict[str, Any], base: Path) -> str | None:
    """Why SCRIPT cannot run here (its "requires"), or None when it can.

    env: each variable is set and non-empty; executable: each is on PATH
    (or an executable path); command: each shell command exits 0 within
    30s, run in BASE. Checked before any session boots.
    """
    block = script.get("requires") or {}
    as_list = lambda v: v if isinstance(v, list) else [v]  # noqa: E731
    for var in as_list(block.get("env", [])):
        if not os.environ.get(var):
            return f"environment variable {var} is not set"
    for exe in as_list(block.get("executable", [])):
        # A path names a file relative to the scenario; a bare name is
        # looked up on PATH.
        target = str((base / exe).resolve()) if "/" in exe else exe
        if shutil.which(target) is None:
            return f"executable {exe!r} not found"
    for command in as_list(block.get("command", [])):
        try:
            proc = subprocess.run(["sh", "-c", command], cwd=base,
                                  stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True,
                                  errors="replace", timeout=30)
        except subprocess.TimeoutExpired:
            return f"command `{command}` timed out after 30s"
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout).strip().splitlines()
            detail = f": {tail[-1]}" if tail else ""
            return f"command `{command}` exited {proc.returncode}{detail}"
    return None


def _check_bool(obj: dict[str, Any], key: str, where: str) -> None:
    val = obj.get(key)
    if val is not None and not isinstance(val, bool):
        raise ElateError(f'{where}: "{key}" must be true or false, got {val!r}')


def _check_str(obj: dict[str, Any], key: str, where: str) -> None:
    val = obj.get(key)
    if val is not None and not isinstance(val, str):
        raise ElateError(f'{where}: "{key}" must be a string, got {val!r}')


def _check_xfail(step: dict[str, Any], where: str) -> None:
    """"xfail" is a bool, or a conditional {variant name -> reason} map."""
    val = step.get("xfail")
    if val is None or isinstance(val, bool):
        return
    if not isinstance(val, dict):
        raise ElateError(
            f'{where}: "xfail" must be true/false or an object of '
            f"variant name -> reason, got {val!r}")
    if not val or not all(isinstance(k, str) and k
                          and isinstance(v, str) and v
                          for k, v in val.items()):
        raise ElateError(
            f'{where}: a map-form "xfail" must be a non-empty object of '
            "variant name -> non-empty reason string")
    if step.get("expect") == "fail":
        raise ElateError(
            f'{where}: "expect": "fail" marks the step xfail on EVERY '
            'variant, silently defeating the map-form "xfail" -- drop one')
    if step.get("reason") is not None:
        raise ElateError(
            f'{where}: a map-form "xfail" carries its reasons as the map '
            'values; a sibling "reason" is ambiguous -- drop one')


def _check_group(step: dict[str, Any], where: str) -> None:
    # null is allowed and means "leave the current group"; a present name
    # must be a non-empty string (it labels a test group).
    g = step.get("group")
    if g is not None and not (isinstance(g, str) and g):
        raise ElateError(
            f'{where}: "group" must be a non-empty string, or null to clear '
            f"the current group, got {g!r}")
    if "role" in step:
        if step["role"] not in _ROLES:
            raise ElateError(f'{where}: "role" must be "setup" or "cleanup", '
                             f"got {step['role']!r}")
        if g is None:
            raise ElateError(f'{where}: "role" marks a group; it needs a '
                             '"group" name next to it')


def _check_int(obj: dict[str, Any], key: str, where: str,
               minimum: int | None = None, maximum: int | None = None) -> None:
    val = obj.get(key)
    if val is None:
        return
    if isinstance(val, bool) or not isinstance(val, int):
        raise ElateError(f'{where}: "{key}" must be an integer, got {val!r}')
    if (minimum is not None and val < minimum) or (
            maximum is not None and val > maximum):
        bounds = (f">= {minimum}" if maximum is None
                  else f"between {minimum} and {maximum}")
        raise ElateError(f'{where}: "{key}" must be {bounds}, got {val}')


def _check_number(obj: dict[str, Any], key: str, where: str,
                  minimum: float | None = None,
                  maximum: float | None = None) -> None:
    val = obj.get(key)
    if val is None:
        return
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ElateError(f'{where}: "{key}" must be a number, got {val!r}')
    if (minimum is not None and val < minimum) or (
            maximum is not None and val > maximum):
        bounds = (f">= {minimum:g}" if maximum is None
                  else f"between {minimum:g} and {maximum:g}")
        raise ElateError(f'{where}: "{key}" must be {bounds}, got {val:g}')


def _check_timeout(obj: dict[str, Any], where: str) -> None:
    timeout = obj.get("timeout")
    if timeout is not None and not (
            isinstance(timeout, (int, float)) and not isinstance(timeout, bool)
            and 0 < timeout <= MAX_STEP_TIMEOUT):
        raise ElateError(
            f"{where}: timeout must be a number in (0, {MAX_STEP_TIMEOUT:g}]")


def _check_size(size: Any, what: str) -> None:
    m = _SIZE_RE.match(size) if isinstance(size, str) else None
    if not m:
        raise ElateError(f'{what} must be "COLSxROWS", got {size!r}')
    if int(m.group(1)) < 10 or int(m.group(2)) < 4:
        # Same bounds resize_session enforces; without this, "0x0"
        # reaches tmux and dies with a cryptic boot error.
        raise ElateError(f"{what} {size} is implausible (minimum 10x4)")


_DEFAULTS_KEYS = {"timeout", "min_idle", "keys_delivery", "mouse_delivery",
                  "on_failure"}


def _validate_defaults(defaults: Any) -> None:
    if not isinstance(defaults, dict):
        raise ElateError('script "defaults" must be an object')
    unknown = set(defaults) - _DEFAULTS_KEYS
    if unknown:
        raise ElateError(
            f'unknown "defaults" key(s) {sorted(unknown)}; '
            f"known: {sorted(_DEFAULTS_KEYS)}")
    _check_timeout(defaults, 'script "defaults"')
    _check_number(defaults, "min_idle", 'script "defaults"',
                  minimum=0, maximum=60)
    if defaults.get("keys_delivery", "semantic") not in (
            "semantic", "events", "raw"):
        raise ElateError(
            'script "defaults": keys_delivery must be semantic/events/raw, '
            f"got {defaults['keys_delivery']!r}")
    if defaults.get("mouse_delivery", "macro") not in ("macro", "events"):
        raise ElateError(
            'script "defaults": mouse_delivery must be macro/events, '
            f"got {defaults['mouse_delivery']!r}")
    if defaults.get("on_failure", "stop") not in ON_FAILURE:
        raise ElateError(
            f'script "defaults": on_failure must be {"/".join(ON_FAILURE)}, '
            f"got {defaults['on_failure']!r}")


def _validate_session_config(cfg: Any) -> None:
    if not isinstance(cfg, dict):
        raise ElateError('script "session" must be an object')
    unknown = set(cfg) - _SESSION_KEYS
    if unknown:
        raise ElateError(
            f"unknown session config key(s) {sorted(unknown)}; "
            f"known: {sorted(_SESSION_KEYS)}")
    if cfg.get("ui", "tty") not in ("tty", "gui"):
        raise ElateError(f"session ui must be 'tty' or 'gui', got {cfg.get('ui')!r}")
    _check_size(cfg.get("size", "120x36"), "session size")
    for key in ("headless", "allow_init_error", "background"):
        _check_bool(cfg, key, "session config")
    monitor = cfg.get("monitor")
    if monitor is not None and (isinstance(monitor, bool) or not isinstance(
            monitor, (str, int)) or (isinstance(monitor, int) and monitor < 0)
            or (isinstance(monitor, str) and not monitor.strip())):
        raise ElateError('session "monitor" must be a name or an index >= 0')
    position = cfg.get("position")
    if position is not None and not (
            isinstance(position, list) and len(position) == 2
            and all(isinstance(v, int) and not isinstance(v, bool)
                    for v in position)):
        raise ElateError('session "position" must be [x, y] integers')
    if cfg.get("config", "minimal") not in S.sandbox.CONFIG_MODES:
        raise ElateError(
            f"unknown session config mode {cfg.get('config')!r} "
            f"(use {'/'.join(S.sandbox.CONFIG_MODES)})")
    if cfg.get("init_file") is not None and cfg.get("config", "minimal") \
            not in ("minimal", "init-file"):
        # Same rule as `elate start`: an init file implies config
        # 'init-file' and must never silently downgrade an explicitly
        # conflicting bare/clean-install mode.
        raise ElateError(
            f'session "init_file" conflicts with config '
            f"{cfg.get('config')!r}; drop one of the two")
    for key in ("load", "require", "eval", "eval_file", "profile"):
        val = cfg.get(key)
        if val is not None and not (
                isinstance(val, list) and all(isinstance(x, str) for x in val)):
            raise ElateError(f'session "{key}" must be a list of strings')
    for key in ("init_file", "emacs", "home_seed"):
        if cfg.get(key) is not None and not isinstance(cfg[key], str):
            raise ElateError(f'session "{key}" must be a string path')
    env = cfg.get("env")
    if env is not None and not (
            isinstance(env, dict)
            and all(isinstance(k, str) and isinstance(v, str)
                    for k, v in env.items())):
        raise ElateError('session "env" must be an object of string -> string')


def _validate_step(step: Any, index: int) -> None:
    where = f"step {index}"
    if not isinstance(step, dict):
        raise ElateError(f"{where}: each step must be a JSON object")
    verbs = [v for v in VERBS if v in step]
    if len(verbs) > 1:
        raise ElateError(f"{where}: a step takes exactly one action, got {verbs}")
    if not verbs:
        if step.keys() & {"comment", "group", "role"}:
            # A pure comment and/or group-boundary marker: an annotation,
            # recorded with status "comment" (it never runs). It runs
            # nothing, so it takes only these keys -- any other key
            # is almost certainly a mistyped action verb (e.g. "evl" for
            # "eval") that would silently degrade a real step into a no-op
            # marker, so reject it like every other typo.
            unknown = set(step) - {"comment", "group", "role"}
            if unknown:
                raise ElateError(
                    f'{where}: a comment/group marker runs nothing and takes '
                    f'only "comment"/"group"/"role"; unknown key(s) '
                    f"{sorted(unknown)} "
                    "-- did you mistype an action verb?")
            _check_str(step, "comment", where)
            _check_group(step, where)
            return
        raise ElateError(
            f"{where}: no action key (one of: {', '.join(VERBS)}) "
            'and no "comment"/"group"')
    verb = verbs[0]
    allowed = _STEP_OPTIONS[verb] | _COMMON_KEYS | {verb}
    unknown = set(step) - allowed
    if unknown:
        raise ElateError(
            f"{where} ({verb}): unknown key(s) {sorted(unknown)}; "
            f"allowed: {sorted(allowed)}")
    _check_timeout(step, where)
    _check_bool(step, "skip", where)
    _check_bool(step, "optional", where)
    _check_xfail(step, where)
    _check_str(step, "reason", where)
    _check_group(step, where)
    if step.get("expect") is not None and step.get("expect") not in (
            "pass", "fail"):
        raise ElateError(
            f'{where}: "expect" must be "pass" or "fail", '
            f'got {step.get("expect")!r}')
    if step.get("optional") and (
            step.get("xfail") or step.get("expect") == "fail"):
        # Two different failure-handling modes: "allowed to fail" vs
        # "expected to fail". Combining them is a contradiction (and would
        # make an optional xpass -- a gating-looking label on a green run).
        raise ElateError(
            f'{where}: "optional" and "expect"/"xfail" are mutually exclusive '
            "-- a step is either allowed to fail (optional) or expected to "
            "fail (xfail), not both")
    val = step[verb]
    if verb in ("keys", "type", "eval") and not isinstance(val, str):
        raise ElateError(f'{where}: "{verb}" takes a string')
    if verb == "eval":
        _check_str(step, "buffer", where)
    if verb == "keys" and step.get("delivery", "semantic") not in (
            "semantic", "events", "raw"):
        raise ElateError(
            f"{where}: keys delivery must be semantic/events/raw, "
            f"got {step.get('delivery')!r}")
    if verb == "wait":
        if val not in ("idle", "text", "prompt", "until"):
            raise ElateError(
                f'{where}: wait must be "idle", "text", "prompt", or '
                f'"until", got {val!r}')
        stray = (set(step) & {"pattern", "pred", "buffer", "min_idle"}) - _WAIT_OPTIONS[val]
        if stray:
            raise ElateError(
                f'{where}: option(s) {sorted(stray)} do not apply to wait '
                f'"{val}" (allowed: {sorted(_WAIT_OPTIONS[val]) or "none"})')
        if val == "text":
            pattern = step.get("pattern")
            if not isinstance(pattern, str):
                raise ElateError(
                    f'{where}: wait "text" needs a "pattern" (Python regexp)')
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ElateError(
                    f"{where}: invalid regexp {pattern!r}: {exc}") from exc
            _check_str(step, "buffer", where)
        if val == "until":
            if not isinstance(step.get("pred"), str):
                raise ElateError(
                    f'{where}: wait "until" needs a "pred" (an elisp '
                    'predicate form, polled until non-nil)')
            _check_str(step, "buffer", where)
        if val == "idle":
            _check_number(step, "min_idle", where, minimum=0, maximum=60)
    if verb == "mouse":
        if val not in S.MOUSE_ACTIONS:
            raise ElateError(
                f"{where}: mouse action must be one of "
                f"{'/'.join(S.MOUSE_ACTIONS)}, got {val!r}")
        if step.get("delivery", "macro") not in ("macro", "events"):
            raise ElateError(
                f"{where}: mouse delivery must be macro/events, "
                f"got {step.get('delivery')!r}")
        for key in ("part", "to_part"):
            if step.get(key, "text") not in S.MOUSE_PARTS:
                raise ElateError(
                    f"{where}: mouse {key} must be one of "
                    f"{'/'.join(S.MOUSE_PARTS)}, got {step.get(key)!r}")
        if step.get("direction", "down") not in ("up", "down"):
            raise ElateError(
                f"{where}: mouse direction must be up/down, "
                f"got {step.get('direction')!r}")
        _check_str(step, "buffer", where)
        _check_str(step, "to_buffer", where)
        for key in ("x", "y", "dx", "dy", "to_x", "to_y", "to_dx", "to_dy"):
            _check_int(step, key, where)
        _check_int(step, "button", where, 1, 3)
        _check_int(step, "count", where, 1, 50)
        _check_int(step, "steps", where, 0, 200)
        if step.get("steps") and val != "drag":
            raise ElateError(f"{where}: mouse steps only applies to drag")
        for key in ("pos", "line", "to_pos", "to_line"):
            _check_int(step, key, where, minimum=1)
        for key in ("col", "to_col"):
            _check_int(step, key, where, minimum=0)
    if verb == "focus":
        if val not in ("in", "out"):
            raise ElateError(f'{where}: focus must be "in" or "out", got {val!r}')
        _check_str(step, "frame", where)
        _check_bool(step, "set_focus_state", where)
    if verb == "send_events":
        if not (isinstance(val, list) and val
                and all(isinstance(x, str) for x in val)):
            raise ElateError(
                f'{where}: "send_events" takes a non-empty list of event tokens')
        for tok in val:
            try:
                S.parse_event_token(tok)
            except ElateError as exc:
                raise ElateError(f"{where}: {exc}") from exc
        _check_str(step, "buffer", where)
        _check_str(step, "frame", where)
        _check_bool(step, "set_focus_state", where)
    if verb == "dnd":
        if isinstance(val, str):
            uris = [val]
        elif isinstance(val, list) and val \
                and all(isinstance(u, str) for u in val):
            uris = val
        else:
            raise ElateError(
                f'{where}: "dnd" takes a URI string or a non-empty list '
                'of URIs')
        for uri in uris:
            if ":" not in uri:
                raise ElateError(
                    f"{where}: {uri!r} is not a URI (no scheme); local "
                    "files as file:///abs/path")
            if not uri.isascii():
                raise ElateError(
                    f"{where}: {uri!r} is not ASCII; percent-encode it "
                    "(text/uri-list is ASCII by spec)")
        if step.get("action", "copy") not in S.DND_ACTIONS:
            raise ElateError(
                f"{where}: dnd action must be one of "
                f"{'/'.join(S.DND_ACTIONS)}, got {step.get('action')!r}")
        _check_str(step, "buffer", where)
        for key in ("pos", "line"):
            _check_int(step, key, where, minimum=1)
        _check_int(step, "col", where, minimum=0)
        for key in ("x", "y"):
            _check_int(step, key, where)
        _check_int(step, "hover_ms", where, 0, 10000)
        _check_bool(step, "hover", where)
        _check_bool(step, "allow_rejected", where)
    if verb == "test" and not isinstance(val, str):
        raise ElateError(f'{where}: "test" takes an ERT selector string')
    if verb == "test":
        lf = step.get("load_files")
        if lf is not None and not (
                isinstance(lf, list) and all(isinstance(x, str) for x in lf)):
            raise ElateError(f'{where}: "load_files" must be a list of paths')
        _check_bool(step, "allow_unexpected", where)
    if verb == "lint":
        if not (isinstance(val, list) and val
                and all(isinstance(x, str) for x in val)):
            raise ElateError(
                f'{where}: "lint" takes a non-empty list of file paths')
        _check_bool(step, "allow_findings", where)
    if verb == "screenshot":
        if not (val is None or isinstance(val, str)):
            raise ElateError(
                f'{where}: "screenshot" takes an output path or null (inline text)')
        _check_bool(step, "ansi", where)
        _check_bool(step, "points", where)
        _check_crop(step, where)
    if verb == "menu":
        if val not in ("choose", "dismiss"):
            raise ElateError(f'{where}: "menu" must be "choose" or "dismiss", '
                             f"got {val!r}")
        item = step.get("item")
        if val == "choose" and not (isinstance(item, str) or (
                isinstance(item, int) and not isinstance(item, bool))):
            raise ElateError(f'{where}: "menu": "choose" needs an "item" '
                             "(index or label)")
        if val == "dismiss" and "item" in step:
            raise ElateError(f'{where}: "menu": "dismiss" takes no "item"')
    if verb == "resize":
        _check_size(val, f'{where}: "resize" size')
    if verb == "assert":
        _validate_assert(val, where)


def _validate_assert(spec: Any, where: str) -> None:
    if not isinstance(spec, dict):
        raise ElateError(f'{where}: "assert" takes an object')
    kinds = [k for k in _ASSERT_KINDS if k in spec]
    if len(kinds) != 1:
        raise ElateError(
            f"{where}: an assertion takes exactly one of "
            f"{', '.join(_ASSERT_KINDS)}; got {kinds or 'none of them'}")
    kind = kinds[0]
    unknown = set(spec) - (_ASSERT_KINDS[kind] | {kind})
    if unknown:
        raise ElateError(
            f"{where} (assert {kind}): unknown key(s) {sorted(unknown)}")
    val = spec[kind]
    if kind in ("buffer_contains", "buffer_matches",
                "messages_match", "eval") and not isinstance(val, str):
        raise ElateError(f'{where}: assert "{kind}" takes a string')
    if kind in ("buffer_contains", "buffer_matches"):
        _check_str(spec, "buffer", f"{where} (assert {kind})")
    if kind == "eval":
        _check_timeout(spec, f"{where} (assert eval)")
        _check_str(spec, "buffer", f"{where} (assert eval)")
    if kind in ("buffer_matches", "messages_match"):
        try:
            re.compile(val)
        except re.error as exc:
            raise ElateError(f"{where}: invalid regexp {val!r}: {exc}") from exc
    if kind == "state":
        if not (isinstance(val, dict) and val):
            raise ElateError(
                f'{where}: assert "state" takes a non-empty object of '
                'state-field (dotted paths ok) -> expected value')
        for path, expected in val.items():
            if _is_operator_spec(expected):
                _validate_state_ops(expected, f"{where} (assert state {path})")
            elif isinstance(expected, dict) and (set(expected) & _STATE_OPS):
                # A dict mixing operators with other keys is almost certainly
                # a typo (it would otherwise silently become an always-failing
                # equality check against the dict).
                raise ElateError(
                    f"{where} (assert state {path}): an operator object's keys "
                    "must all be operators; got non-operator key(s) "
                    f"{sorted(set(expected) - _STATE_OPS)}")
    if kind == "popup" and not (val is True or isinstance(val, str)):
        raise ElateError(
            f'{where}: assert "popup" takes a popup kind string, '
            "or true for any popup")
    if kind == "tests" and not (isinstance(val, dict) and val):
        raise ElateError(
            f'{where}: assert "tests" takes a non-empty object of '
            'count-field -> expected value, e.g. {{"unexpected": 0}}')
    if kind == "lint_clean" and not isinstance(val, bool):
        raise ElateError(f'{where}: assert "lint_clean" takes true or false')
    if kind == "snapshot":
        _validate_snapshot(val, where)
    if kind == "pixel":
        _validate_pixel(val, where)
    if kind == "redraw" and val is not True:
        raise ElateError(f'{where}: assert "redraw" takes true')


def _validate_pixel(val: Any, where: str) -> None:
    w = f"{where} (assert pixel)"
    if not isinstance(val, dict):
        raise ElateError(f'{w}: takes an object {{"x", "y", "color"}}')
    unknown = set(val) - _PIXEL_KEYS
    if unknown:
        raise ElateError(f"{w}: unknown key(s) {sorted(unknown)}; known: "
                         f"{sorted(_PIXEL_KEYS)}")
    for key in ("x", "y"):
        v = val.get(key)
        if isinstance(v, bool) or not isinstance(v, int):
            raise ElateError(f'{w}: "{key}" must be an integer')
    color = val.get("color")
    if not (isinstance(color, str)
            and re.match(r"^#?[0-9A-Fa-f]{6}$", color)):
        raise ElateError(f'{w}: "color" must be "#rrggbb"')
    _check_number(val, "tolerance", w, minimum=0, maximum=255)
    window = val.get("window")
    if window is not None and not isinstance(window, (bool, str)):
        raise ElateError(f'{w}: "window" must be true or a buffer name')


def _validate_snapshot(val: Any, where: str) -> None:
    """Validate a snapshot assert value (a name string, or an options object)."""
    if isinstance(val, str):
        name, obj = val, {}
    elif isinstance(val, dict):
        name, obj = val.get("name"), val
    else:
        raise ElateError(
            f'{where}: assert "snapshot" takes a name string or an object '
            'with at least "name"')
    if not (isinstance(name, str) and _SNAPSHOT_NAME_RE.match(name)):
        raise ElateError(
            f'{where}: snapshot "name" must be a string matching '
            "[A-Za-z0-9._-]+ (it becomes a filename)")
    if not obj:
        return
    unknown = set(obj) - _SNAPSHOT_KEYS
    if unknown:
        raise ElateError(
            f"{where} (assert snapshot): unknown key(s) {sorted(unknown)}")
    of = obj.get("of", "screen")
    if of not in _SNAPSHOT_OF:
        raise ElateError(
            f'{where}: snapshot "of" must be one of {list(_SNAPSHOT_OF)}')
    if of != "faces" and ({"buffer", "from", "to"} & set(obj)):
        raise ElateError(
            f'{where}: snapshot "buffer"/"from"/"to" apply only to of="faces"')
    if of != "screen" and "ansi" in obj:
        raise ElateError(
            f'{where}: snapshot "ansi" applies only to of="screen"')
    if of != "screen" and ({"region", "window", "tolerance", "max_diff"}
                           & set(obj)):
        raise ElateError(
            f'{where}: snapshot "region"/"window"/"tolerance"/"max_diff" '
            'apply only to of="screen" (GUI)')
    _check_crop(obj, f"{where} (assert snapshot)")
    _check_number(obj, "tolerance", f"{where} (assert snapshot)",
                  minimum=0, maximum=255)
    _check_number(obj, "max_diff", f"{where} (assert snapshot)", minimum=0)
    if "buffer" in obj and not isinstance(obj["buffer"], str):
        raise ElateError(f'{where}: snapshot "buffer" must be a string')
    if "ansi" in obj and not isinstance(obj["ansi"], bool):
        raise ElateError(f'{where}: snapshot "ansi" must be true or false')
    for k in ("from", "to"):
        if k in obj and not (isinstance(obj[k], int)
                             and not isinstance(obj[k], bool) and obj[k] >= 1):
            raise ElateError(f'{where}: snapshot "{k}" must be an integer >= 1')
    if "from" in obj and "to" in obj and obj["from"] > obj["to"]:
        raise ElateError(f'{where}: snapshot "from" must be <= "to"')


# ---------------------------------------------------------------------------
# Running

class _StepFailure(ElateError):
    """A step ran but did not pass (assertion failed, elisp error, ...)."""

    def __init__(self, message: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.detail = detail or {}


def run_script(
    script: dict[str, Any],
    *,
    base_dir: Path | None = None,
    session: S.Session | None = None,
    emacs: str | None = None,
    keep: bool = False,
    keep_on_failure: bool = False,
    on_failure: str | None = None,
    keep_as_name: str | None = None,
    purge: bool = False,
    deadline: float | None = None,
    on_step: Callable[[dict[str, Any]], None] | None = None,
    origin: str | None = None,
    update_snapshots: bool = False,
    snapshot_dir: Path | None = None,
    snapshot_stem: str | None = None,
    variant: str | None = None,
    timeout_scale: float = 1.0,
    on_session: Callable[[S.Session], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Execute SCRIPT; return the structured run result.

    With SESSION the steps run against that existing session (its config
    block is ignored, nothing is ever torn down); otherwise a fresh
    throwaway session is created from the script's "session" config
    (EMACS overrides its binary) and stopped afterwards unless KEEP, or
    KEEP_ON_FAILURE and the run failed. A fresh session whose startup
    code signalled an error FAILS the run without executing any step
    (the package under test may not even be loaded) unless the script's
    session config sets "allow_init_error": true. Steps run in order, and
    a failed step's record embeds a state snapshot. ON_FAILURE (default:
    the script's "on_failure" default, else "stop") says what a failure
    does: "stop" ends the run, "next-group" skips to the next group,
    "continue" runs every step; skipped steps are recorded as not-run,
    with the reason, and the run fails in every mode. A step whose own
    action fails under "optional": true never gates or stops the run. A
    failure in a group with the role "setup" ends the run in every mode;
    a group with the role "cleanup" runs even after the run was ended,
    each of its steps regardless of failures before it.
    When a step fails because Emacs does not answer, its process is
    sampled and, if steps are left to run, interrupted; a run whose Emacs
    stays stuck, died, or lost its emacsclient ends right there, cleanup
    included. A failed run is saved with each failed step's whole screen
    as result.json in the sandbox ("result_file").
    DEADLINE is a time.monotonic() instant: it is a hard wall -- a step
    not started by then fails, gates, and stops the run regardless of
    ON_FAILURE or "optional" (a blown global budget is not a step
    outcome); cleanup groups get CLEANUP_GRACE seconds more. ON_STEP is called with each step record as it completes (for
    streaming output). ORIGIN tags the transcript's run-script events
    (e.g. "mcp") for forensics. VARIANT names the "variants" entry the
    script was rendered with: it tags the result and is what a map-form
    "xfail" (variant name -> reason) matches against. TIMEOUT_SCALE
    multiplies every step timeout. ON_SESSION is called with a fresh
    session as soon as it is up (a parallel matrix tracks them so an
    interrupt can stop them); SHOULD_STOP, polled before each step, ends
    the run like a blown DEADLINE when it returns true.
    """
    validate_script(script)
    if session is not None and emacs:
        # Loud, never silent: an existing session already runs its own
        # binary; an override cannot retroactively apply to it.
        raise ElateError(
            "an emacs override cannot apply to an existing session; "
            "run the script in a fresh session instead")
    mode = on_failure or (script.get("defaults") or {}).get("on_failure") \
        or "stop"
    if mode not in ON_FAILURE:
        raise ElateError(f"on_failure must be {'/'.join(ON_FAILURE)}, "
                         f"got {mode!r}")
    base = Path(base_dir) if base_dir is not None else Path.cwd()
    t_start = time.monotonic()
    fresh = session is None
    if fresh:
        # The scenario stem in the throwaway name makes an auto-kept
        # failure findable (`run-evil-ghostel-3fa2c1`, sweepable via
        # `purge --glob 'run-evil-ghostel-*'`) instead of an opaque hex.
        run_hint = snapshot_stem or _safe_stem(script.get("name"))
        sess = _start_for(script, base, emacs, keep_as_name, run_hint)
        if on_session is not None:
            on_session(sess)
    else:
        sess = session
        sess.require_alive()

    result: dict[str, Any] = {
        "name": script.get("name"),
        **({"variant": variant} if variant else {}),
        "session": sess.name,
        "session_dir": sess.session_dir,
        "fresh_session": fresh,
        "emacs": sess.emacs,
        "emacs_version": sess.emacs_version,
    }
    gate_failed = False  # a real, non-optional failure occurred (fails the run)
    halted: str | None = None   # why only cleanup groups still run
    blocked: str | None = None  # why nothing runs any more
    if fresh:
        init_error = sess.init_error()
        if init_error:
            result["init_error"] = init_error
            if not (script.get("session") or {}).get("allow_init_error"):
                # CI contract: a run whose declared setup failed must not
                # pass -- the package under test may not even be loaded.
                result["error"] = (
                    "session startup code signalled an error (no step was "
                    f"run): {init_error} -- fix the session config, or set "
                    '"allow_init_error": true in the script\'s "session" '
                    "block to run regardless")
                _embed_state(result, sess)
                gate_failed = True
                blocked = "the session's startup code failed"
    steps = script.get("steps") or []
    sess.log("run-script", name=script.get("name"), steps=len(steps),
             **({"origin": origin} if origin else {}))

    ctx: dict[str, Any] = {"_defaults": {**(script.get("defaults") or {}),
                                         "_scale": timeout_scale}}
    snap_root = (Path(snapshot_dir) if snapshot_dir is not None
                 else base / "__snapshots__")
    ctx["_snapshot"] = {
        "dir": snap_root,
        "stem": snapshot_stem or _safe_stem(script.get("name")) or "scenario",
        "update": update_snapshots,
        "emacs_version": sess.emacs_version,
    }
    plan = _plan(steps)
    skipped: tuple[int, str] | None = None  # section to skip, and why
    screens: dict[int, list[str]] = {}
    records: list[dict[str, Any]] = []

    def not_run_reason(at: int) -> str | None:
        """Why the step at index AT does not run, or None if it does."""
        _, role, section = plan[at - 1]
        if blocked or role == "cleanup":
            return blocked
        return halted or (skipped[1] if skipped and skipped[0] == section
                          else None)

    try:
        for index, step in enumerate(steps, 1):
            verb = next((v for v in VERBS if v in step), None)
            group, role, section = plan[index - 1]
            rec: dict[str, Any] = {"index": index, "verb": verb,
                                   "summary": _summary(step, verb)}
            if group is not None:
                rec["group"] = group
            if verb is not None and step.get("comment"):
                rec["comment"] = step["comment"]
            reason = not_run_reason(index)
            if reason is not None:
                rec["status"] = "not-run"
                rec["reason"] = reason
            elif verb is None:
                # A pure comment/annotation: it never ran and never can
                # fail, so it is not a "skipped" step (which would inflate
                # the skipped count and the pass/fail math) -- record it
                # distinctly.
                rec["status"] = "comment"
            elif step.get("skip"):
                rec["status"] = "skipped"
            elif deadline is not None and time.monotonic() > deadline + (
                    CLEANUP_GRACE if role == "cleanup" else 0):
                rec["status"] = "failed"
                rec["error"] = ("script deadline exceeded before this step; "
                                "raise the run timeout or split the script")
                gate_failed = True
                # Every later step would also be past the wall.
                halted = "the run's deadline had passed"
                if role == "cleanup":
                    blocked = halted
            elif should_stop is not None and should_stop():
                rec["status"] = "failed"
                rec["error"] = "run cancelled before this step"
                gate_failed = True
                blocked = "the run was cancelled"
            else:
                t0 = time.monotonic()
                internal = False  # controller bug: never waived (see below)
                failure: Exception | None = None
                try:
                    rec["result"] = _exec_step(sess, step, verb, base, ctx)
                    rec["status"] = "ok"
                except _StepFailure as exc:
                    rec["status"] = "failed"
                    rec["error"] = str(exc)
                    detail = dict(exc.detail or {})
                    if "parts" in detail:
                        rec["parts"] = detail.pop("parts")
                    if detail:
                        rec["detail"] = detail
                    failure = exc
                    _embed_state(rec, sess)
                except WaitTimeout as exc:
                    failure = exc
                    rec["status"] = "failed"
                    rec["error"] = str(exc)
                    rec.update(exc.state)  # state/screen_tail as siblings
                except ElateError as exc:
                    failure = exc
                    rec["status"] = "failed"
                    rec["error"] = str(exc)
                    if not isinstance(exc, ClientMissing):
                        _embed_state(rec, sess)
                except Exception as exc:
                    failure = exc
                    # Safety net: a controller-side bug must surface as a
                    # failed step (records kept, structured output, exit 1)
                    # -- never as a raw traceback that discards the run, and
                    # never masked by "optional"/xfail (it is an elate bug,
                    # not a test outcome).
                    traceback.print_exc(file=sys.stderr)
                    rec["status"] = "failed"
                    rec["error"] = f"internal error: {type(exc).__name__}: {exc}"
                    _embed_state(rec, sess)
                    internal = True
                rec["duration"] = round(time.monotonic() - t0, 3)
                if failure is not None and (sess.ui == "tty"
                                            or "state" in rec):
                    try:
                        screens[index] = S.screen_lines(sess)
                    except ElateError:
                        pass
                    if screens.get(index):
                        rec.setdefault("screen_tail", [
                            ln for ln in screens[index] if ln.strip()][-12:])
                xf = step.get("xfail")
                if isinstance(xf, dict):
                    # Conditional form: expected to fail only under the
                    # named variant(s), with the matching value as the
                    # reason. No active variant -> a normal gating step.
                    xfail = variant is not None and variant in xf
                    xfail_reason = xf.get(variant) if xfail else None
                else:
                    xfail = bool(xf) or step.get("expect") == "fail"
                    xfail_reason = step.get("reason")
                stops = internal
                if internal:
                    gate_failed = True
                elif xfail and rec["status"] in ("ok", "failed"):
                    # A known failure: a failed xfail step is expected
                    # (non-gating, never stops the run -- that is the whole
                    # point of marking it); a passing one is an xpass, which
                    # fails the run so the stale marker gets noticed.
                    rec["status"] = "xfail" if rec["status"] == "failed" \
                        else "xpass"
                    if xfail_reason:
                        rec["reason"] = xfail_reason
                    if rec["status"] == "xpass" and not step.get("optional"):
                        gate_failed = True
                elif rec["status"] == "failed":
                    if step.get("optional"):
                        rec["optional"] = True  # reported, but never gates
                    else:
                        gate_failed = stops = True
                if stops and (mode == "stop" or role == "setup"):
                    halted = halted or (
                        f"{'setup ' if role == 'setup' else ''}step {index} "
                        "failed")
                elif stops and mode == "next-group":
                    skipped = (section, f"step {index} failed")
                if isinstance(failure, ClientMissing):
                    blocked = str(failure)
                # A failure that does not count leaves Emacs alone: it may
                # just be slow, and an interrupt would kill its work.
                elif stops and "state_error" in rec and not (
                        should_stop is not None and should_stop()):
                    blocked = _check_stuck(sess, rec, interrupt=any(
                        not_run_reason(at) is None and not later.get("skip")
                        and any(v in later for v in VERBS)
                        for at, later in enumerate(steps[index:], index + 1)))
                if blocked and any(v in later and not later.get("skip")
                                   for later in steps[index:] for v in VERBS):
                    gate_failed = True
                    result["error"] = f"run ended at step {index}: {blocked}"
            records.append(rec)
            if on_step is not None:
                try:
                    on_step(rec)
                except Exception:
                    pass  # a broken progress printer must not fail the run
    finally:
        success = not gate_failed
        kept = True if not fresh else (keep or (not success and keep_on_failure))
        if fresh and not kept:
            try:
                S.stop_session(sess.name)
            except ElateError as exc:
                result["teardown_error"] = str(exc)

    counts = {status: sum(1 for r in records if r["status"] == status)
              for status in ("ok", "failed", "xfail", "xpass", "skipped",
                             "not-run", "comment")}
    # An optional step that fails is still "failed" status, but it did not
    # gate the run; break it out so the summary can read "PASS ... 1
    # optional-failed" without contradiction.
    optional_failed = sum(1 for r in records
                          if r["status"] == "failed" and r.get("optional"))
    result.update({
        "success": success,
        "kept": kept,
        "passed": counts["ok"],
        "failed": counts["failed"],
        "optional_failed": optional_failed,
        "xfail": counts["xfail"],
        "xpass": counts["xpass"],
        "skipped": counts["skipped"],
        "not_run": counts["not-run"],
        "comment": counts["comment"],
        "duration": round(time.monotonic() - t_start, 3),
        "groups": _aggregate_groups(records),
        "steps": records,
    })
    if not success:
        saved = {**result, "steps": [
            {**r, "screen": screens[r["index"]]} if r["index"] in screens
            else r for r in records]}
        path = sess.dir / "result.json"
        try:
            path.write_text(json.dumps(saved, indent=1, ensure_ascii=False,
                                       default=str) + "\n", encoding="utf-8")
            result["result_file"] = str(path)
        except (OSError, ValueError):
            pass  # the run's own outcome matters more
    sess.log("run-script-result", success=success, **counts)
    # Purge the throwaway sandbox LAST -- after the final transcript write,
    # which would otherwise recreate the directory we just removed. Only on a
    # clean successful teardown; a FAILED run is left on disk for post-mortem,
    # and `purge --glob 'run-*'` can sweep it later.
    if (fresh and not kept and purge and success
            and "teardown_error" not in result):
        try:
            S.purge_sessions([sess.name])
            result["purged"] = True
        except ElateError as exc:
            result["teardown_error"] = str(exc)
    return result


def run_scenario(script: dict[str, Any], *, base_dir: Path | None = None,
                 retries: int = 0, scale: float | None = None,
                 session: S.Session | None = None,
                 **kwargs: Any) -> dict[str, Any]:
    """:func:`run_script` under the run policy; the result gains "status".

    status is "pass", "fail", "skip" (the script's "requires" is unmet:
    nothing boots, "skip_reason" says why, and it does not fail the run),
    or "flaky" (failed, then passed on one of up to RETRIES fresh
    attempts; every attempt is listed under "attempts" and each failed
    attempt's sandbox is kept). SCALE multiplies every step timeout (see
    :func:`timeout_scale`, which supplies the default).
    """
    base = Path(base_dir) if base_dir is not None else Path.cwd()
    if retries and session is not None:
        raise ElateError("retries need fresh sessions; they cannot apply to "
                         "an existing session (-s NAME)")
    if retries and kwargs.get("keep"):
        raise ElateError("retries cannot keep a session (--keep): each "
                         "attempt needs a fresh one")
    factor = timeout_scale(scale, script)
    reason = unmet_requirement(script, base)
    if reason is not None:
        return {"name": script.get("name"),
                **({"variant": kwargs["variant"]} if kwargs.get("variant")
                   else {}),
                "status": "skip", "success": True, "skip_reason": reason,
                "passed": 0, "failed": 0, "xfail": 0, "xpass": 0,
                "skipped": 0, "not_run": len(script.get("steps") or []),
                "duration": 0.0, "groups": [], "steps": []}
    attempts: list[dict[str, Any]] = []
    deadline = kwargs.get("deadline")
    should_stop = kwargs.get("should_stop")
    keep_on_failure = kwargs.pop("keep_on_failure", False)
    while True:
        final = len(attempts) >= retries
        # Only the last attempt may stay running on failure; earlier
        # failed attempts are stopped (their sandboxes stay on disk).
        result = run_script(script, base_dir=base, session=session,
                            timeout_scale=factor,
                            keep_on_failure=keep_on_failure and final,
                            **kwargs)
        attempts.append({
            "attempt": len(attempts) + 1,
            "success": result["success"],
            "duration": result["duration"],
            "session_dir": result.get("session_dir"),
            "failed_step": first_failed_step(result),
            **({"error": result["error"]} if result.get("error") else {}),
        })
        if result["success"] or len(attempts) > retries:
            break
        if ((deadline is not None and time.monotonic() >= deadline)
                or (should_stop is not None and should_stop())):
            break  # no budget left for another attempt
    if len(attempts) > 1:
        result["attempts"] = attempts
    if factor != 1.0:
        result["timeout_scale"] = factor
    result["status"] = ("fail" if not result["success"]
                        else "flaky" if len(attempts) > 1 else "pass")
    return result


def first_failed_step(result: dict[str, Any]) -> str | None:
    """Summary of the step that failed RESULT (a gating failure or xpass)."""
    return next((r["summary"] for r in result.get("steps") or []
                 if (r["status"] == "failed" and not r.get("optional"))
                 or r["status"] == "xpass"), None)


def failed_steps(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Every gating failure of RESULT: index, summary, and the group,
    comment, error, and `and' parts it has."""
    return [{"index": r["index"], "summary": r["summary"],
             **{k: r[k] for k in ("group", "comment", "error", "parts")
                if r.get(k)}}
            for r in result.get("steps") or []
            if (r["status"] == "failed" and not r.get("optional"))
            or r["status"] == "xpass"]


_SANE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _run_session_name(prefer: str | None,
                      run_hint: str | None = None) -> str:
    """A kept run's session name: PREFER (sanitized) if usable, else
    run-[<hint>-]<hex>.

    So `run --keep` on a scenario named "evil-ghostel" keeps a session you
    can find by name, while a throwaway carries the scenario stem
    (RUN_HINT) inside the reserved "run-" namespace -- an auto-kept
    FAILURE is then identifiable (`run-evil-ghostel-3fa2c1`) and still
    swept by `purge --glob 'run-*'`. Names are capped (they become
    directories), and a PREFER cannot squat the reserved namespace.
    """
    if prefer:
        cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(prefer)).strip("-._")[:64]
        if cleaned.startswith("run-"):
            raise NotRunnable(
                f"a kept session name cannot start with 'run-' (reserved for "
                f"throwaway run sessions, swept by purge --glob 'run-*'): "
                f"{cleaned!r}")
        if cleaned and _SANE_NAME_RE.match(cleaned):
            return cleaned
    if run_hint:
        # The name is a component of the Emacs server socket path
        # (<sessions-root>/<name>/server/elate), and sun_path is capped at
        # ~104 bytes on macOS: budget the hint against what the sessions
        # root leaves over (target <= 100 total, the legacy 14-char name's
        # worst case), so a deep ELATE_HOME degrades to a shorter hint --
        # or the legacy opaque name -- instead of an Emacs that dies with
        # "Service name too long". Matrix stems carry '+'
        # ("groups+variant-nu"): sanitize to the session-name charset.
        budget = 100 - len(str(paths.sessions_root())) - len("/server/elate")
        cap = min(40, budget - len("run--") - 6 - 1)  # fixed name parts + "/"
        if cap >= 2:
            hint = re.sub(r"[^A-Za-z0-9._-]+", "-",
                          str(run_hint)).strip("-._")[:cap].rstrip("-._")
            if hint:
                return f"run-{hint}-{uuid.uuid4().hex[:6]}"
    return f"run-{uuid.uuid4().hex[:10]}"


def _start_for(script: dict[str, Any], base: Path,
               emacs_override: str | None,
               prefer_name: str | None = None,
               run_hint: str | None = None) -> S.Session:
    cfg = script.get("session") or {}
    m = _SIZE_RE.match(cfg.get("size") or "120x36")
    assert m is not None  # validated
    return S.start_session(
        _run_session_name(prefer_name, run_hint),
        emacs=emacs_override or cfg.get("emacs"),
        config=cfg.get("config", "minimal"),
        init_file=_resolve(cfg.get("init_file"), base),
        loads=[_resolve(p, base) for p in cfg.get("load") or []],
        requires=list(cfg.get("require") or []),
        evals=list(cfg.get("eval") or []),
        eval_files=[_resolve(p, base) for p in cfg.get("eval_file") or []],
        profiles=list(cfg.get("profile") or []),
        home_seed=_resolve(cfg.get("home_seed"), base),
        env=cfg.get("env") or None,
        cols=int(m.group(1)),
        rows=int(m.group(2)),
        ui=cfg.get("ui", "tty"),
        headless=bool(cfg.get("headless")),
        monitor=cfg.get("monitor"),
        position=tuple(cfg["position"]) if cfg.get("position") else None,
        background=cfg.get("background"),
    )


def _resolve(path: str | None, base: Path) -> str | None:
    """Resolve PATH against the script's directory (absolute stays as-is)."""
    if path is None:
        return None
    p = Path(path).expanduser()
    return str(p) if p.is_absolute() else str((base / p).resolve())


def _plan(steps: list[dict[str, Any]],
          ) -> list[tuple[str | None, str | None, int]]:
    """Each step's (group, role, section).

    A "group" is sticky, and its "role" with it. A section is one
    uninterrupted stretch of a group (or of ungrouped steps): the unit
    ON_FAILURE "next-group" skips.
    """
    out: list[tuple[str | None, str | None, int]] = []
    group = role = None
    section = 0
    for step in steps:
        if "group" in step and (step["group"] != group
                                or step.get("role", role) != role):
            group, role = step["group"], step.get("role")
            section += 1
        out.append((group, role, section))
    return out


def _check_stuck(sess: S.Session, rec: dict[str, Any],
                 interrupt: bool) -> str | None:
    """Look into the failed step REC whose state snapshot got no answer.

    An Emacs that stays silent is sampled (into the sandbox) and, with
    INTERRUPT, interrupted once; REC's "unresponsive" tells what was
    done. Return why no later step can run, or None if they can.
    """
    if sess.semantic().ping(timeout=1.0):
        return None
    if S.died_during(sess):
        died = S.death_message(S.crash_enrichment(sess))
        rec["error"] = f"{rec.get('error')}\n{died}"
        return died
    info: dict[str, Any] = {}
    sample = diagnostics.sample_process(sess.emacs_pid, secs=1)
    if sample.get("available"):
        path = sess.dir / "log" / f"sample-step-{rec['index']}.txt"
        try:
            path.write_text(sample["backtrace"] + "\n", encoding="utf-8")
            info["sample"] = str(path)
        except OSError:
            pass
    else:
        info["no_sample"] = sample.get("reason")
    rec["unresponsive"] = info
    if not interrupt:
        return None
    try:
        info.update({k: v for k, v in S.interrupt_session(
            sess.name, via="script").items() if k in ("delivered", "recovered")})
    except ElateError as exc:
        info.update(recovered=False, interrupt_error=str(exc))
    if info.get("recovered"):
        return None
    return "Emacs does not answer, and an interrupt did not help"


def _group_verdict(members: list[dict[str, Any]]) -> str:
    """One label for a group of step records (annotations excluded).

    Precedence is severity-first so the label names the worst thing that
    happened: a real failure, then an xpass (also gating), then steps
    that did not run, then a known xfail, then an optional-only failure,
    then pass/skip.
    """
    statuses = [m["status"] for m in members]
    if any(m["status"] == "failed" and not m.get("optional") for m in members):
        return "FAIL"
    if "xpass" in statuses:
        return "XPASS"
    if "not-run" in statuses:
        return "not-run"
    if "xfail" in statuses:
        return "XFAIL"
    if "failed" in statuses:          # optional-only (non-optional caught above)
        return "OPT-FAIL"
    if "ok" in statuses:
        return "PASS"
    return "SKIP"                     # only skipped/comment members


def _aggregate_groups(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Roll step records into named group verdicts (one entry per name).

    All records sharing a "group" name aggregate into a single entry, in
    first-seen order -- so names are unique (a name that recurs after an
    intervening group still yields one entry, which maps cleanly to a
    single JUnit test-case). A group with only comment/marker members (no
    real step) is dropped; comment records count toward membership but not
    the verdict.
    """
    order: list[str] = []
    by_name: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        name = rec.get("group")
        if name is None:
            continue
        if name not in by_name:
            by_name[name] = []
            order.append(name)
        by_name[name].append(rec)
    groups: list[dict[str, Any]] = []
    for name in order:
        members = by_name[name]
        real = [m for m in members if m["status"] != "comment"]
        if not real:
            continue  # a group that never held a runnable step is not reported
        groups.append({
            "name": name,
            "status": _group_verdict(real),
            "steps": [m["index"] for m in members],
            "passed": sum(1 for m in real if m["status"] == "ok"),
            "failed": sum(1 for m in real if m["status"] == "failed"),
            # optional failures are counted but broken out (they do not gate),
            # mirroring the top-level result so JUnit can tell them apart.
            "optional_failed": sum(1 for m in real
                                   if m["status"] == "failed" and m.get("optional")),
            "xfail": sum(1 for m in real if m["status"] == "xfail"),
            "xpass": sum(1 for m in real if m["status"] == "xpass"),
            "skipped": sum(1 for m in real if m["status"] == "skipped"),
            "not_run": sum(1 for m in real if m["status"] == "not-run"),
            "duration": round(sum(m.get("duration") or 0 for m in real), 3),
        })
    return groups


def _embed_state(rec: dict[str, Any], sess: S.Session) -> None:
    try:
        rec.update(S.state_dump(sess))
    except Exception:
        pass  # diagnostics must never mask the step's own error


def _clip(text: str, limit: int = 60) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _summary(step: dict[str, Any], verb: str | None) -> str:
    if verb is None:
        if step.get("comment"):
            return f"# {_clip(str(step['comment']))}"
        if step.get("group"):
            return f"# group: {step['group']}"
        if "group" in step:                 # {"group": null}: end the group
            return "# end group"
        return "#"
    val = step[verb]
    if verb == "assert" and isinstance(val, dict):
        kind = next((k for k in _ASSERT_KINDS if k in val), "?")
        return f"assert {kind} {_clip(json.dumps(val.get(kind), ensure_ascii=False))}"
    if verb == "wait":
        extra = f" /{step.get('pattern')}/" if step.get("pattern") else ""
        if step.get("pred"):
            extra = f" {_clip(' '.join(str(step['pred']).split()))}"
        return f"wait {val}{extra}"
    if verb == "lint" and isinstance(val, list):
        return f"lint {', '.join(Path(f).name for f in val)}"
    if verb == "screenshot":
        return f"screenshot {val or '(inline)'}"
    return f"{verb} {_clip(json.dumps(val, ensure_ascii=False))}"


def _step_timeout(step: dict[str, Any], verb: str,
                  defaults: dict[str, Any]) -> float:
    """A step's timeout: its own, else the scenario default, else the
    builtin -- times the run's timeout scale (see :func:`timeout_scale`)."""
    return float(step.get("timeout",
                          defaults.get("timeout", _DEFAULT_TIMEOUTS[verb]))) \
        * float(defaults.get("_scale", 1.0))


@rejecting()
def timeout_scale(explicit: float | None = None,
                  config: dict[str, Any] | None = None) -> float:
    """The factor every step and wait timeout is multiplied by.

    EXPLICIT (--timeout-scale) wins, then $ELATE_TIMEOUT_SCALE, then the
    scenario's (or its project config's) "timeout_scale", else 1. For
    loaded machines and CI.
    """
    raw: Any = explicit
    where = "--timeout-scale"
    if raw is None and os.environ.get("ELATE_TIMEOUT_SCALE"):
        raw, where = os.environ["ELATE_TIMEOUT_SCALE"], "$ELATE_TIMEOUT_SCALE"
    if raw is None and config and config.get("timeout_scale") is not None:
        raw, where = config["timeout_scale"], '"timeout_scale"'
    if raw is None:
        return 1.0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ElateError(f"{where} must be a number, got {raw!r}") from None
    if not 0.1 <= value <= 20:
        raise ElateError(f"{where} must be between 0.1 and 20, got {value:g}")
    return value


def _exec_step(sess: S.Session, step: dict[str, Any], verb: str,
               base: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    defaults = ctx.get("_defaults") or {}
    if verb == "keys":
        delivery = step.get("delivery",
                            defaults.get("keys_delivery", "semantic"))
        timeout = _step_timeout(step, verb, defaults)
        sess.log("keys", keys=step["keys"],
                 channel="raw" if delivery == "raw" else "semantic",
                 method="events" if delivery == "events" else "macro",
                 via="script")
        if delivery == "raw":
            sess.raw().send_kbd(step["keys"])
            return {"keys": step["keys"], "channel": "raw"}
        method = "events" if delivery == "events" else "macro"
        data = sess.semantic().rpc("keys", step["keys"], method, timeout=timeout)
        return {"keys": step["keys"], "channel": "semantic", **data}

    if verb == "type":
        sess.log("type", text=step["type"],
                 channel="raw" if sess.ui == "tty" else "events", via="script")
        return S.deliver_type(sess, step["type"])

    if verb == "eval":
        timeout = _step_timeout(step, verb, defaults)
        sess.log("eval", form=step["eval"], timeout=timeout,
                 buffer=step.get("buffer"), via="script")
        data = sess.semantic().eval_form(step["eval"], timeout=timeout,
                                         buffer=step.get("buffer"))
        sess.log("eval-result", **data)
        if data.get("error"):
            raise _StepFailure(
                f"elisp error: {data['error']}",
                {k: data.get(k) for k in ("backtrace", "messages") if data.get(k)})
        return data

    if verb == "wait":
        cond = step["wait"]
        timeout = _step_timeout(step, verb, defaults)
        sess.log("wait", condition=cond, pattern=step.get("pattern"),
                 pred=step.get("pred"), buffer=step.get("buffer"),
                 min_idle=step.get("min_idle"), timeout=timeout, via="script")
        if cond == "idle":
            return S.wait_idle(
                sess,
                min_idle=float(step.get("min_idle",
                                        defaults.get("min_idle", 0.2))),
                timeout=timeout)
        if cond == "text":
            return S.wait_text(sess, step["pattern"],
                               buffer=step.get("buffer"), timeout=timeout)
        if cond == "until":
            return S.wait_until(sess, step["pred"],
                                buffer=step.get("buffer"), timeout=timeout)
        return S.wait_prompt(sess, timeout=timeout)

    if verb == "mouse":
        kwargs = dict(
            action=step["mouse"], button=int(step.get("button", 1)),
            buffer=step.get("buffer"), pos=step.get("pos"),
            line=step.get("line"), col=step.get("col"),
            part=step.get("part", "text"), x=step.get("x"), y=step.get("y"),
            dx=int(step.get("dx", 0)), dy=int(step.get("dy", 0)),
            to_buffer=step.get("to_buffer"), to_pos=step.get("to_pos"),
            to_line=step.get("to_line"), to_col=step.get("to_col"),
            to_part=step.get("to_part", "text"), to_x=step.get("to_x"),
            to_y=step.get("to_y"), to_dx=int(step.get("to_dx", 0)),
            to_dy=int(step.get("to_dy", 0)),
            direction=step.get("direction", "down"),
            count=int(step.get("count", 1)),
            steps=int(step.get("steps", 0)),
            delivery=step.get("delivery",
                              defaults.get("mouse_delivery", "macro")),
        )
        sess.log("mouse", via="script", **kwargs)
        return S.mouse_event(
            sess, timeout=_step_timeout(step, verb, defaults), **kwargs)

    if verb == "focus":
        timeout = _step_timeout(step, verb, defaults)
        set_state = bool(step.get("set_focus_state"))
        sess.log("focus", direction=step["focus"], frame=step.get("frame"),
                 set_focus_state=set_state, via="script")
        return S.focus_event(sess, step["focus"], frame=step.get("frame"),
                             set_focus_state=set_state, timeout=timeout)

    if verb == "send_events":
        timeout = _step_timeout(step, verb, defaults)
        set_state = bool(step.get("set_focus_state"))
        sess.log("send-events", events=step["send_events"],
                 buffer=step.get("buffer"), frame=step.get("frame"),
                 set_focus_state=set_state, via="script")
        return S.send_events(sess, step["send_events"], buffer=step.get("buffer"),
                             frame=step.get("frame"), set_focus_state=set_state,
                             timeout=timeout)

    if verb == "dnd":
        val = step["dnd"]
        uris = [val] if isinstance(val, str) else list(val)
        data = S.dnd_drop(
            sess, uris=uris, buffer=step.get("buffer"), pos=step.get("pos"),
            line=step.get("line"), col=step.get("col"), x=step.get("x"),
            y=step.get("y"), action=step.get("action", "copy"),
            hover=bool(step.get("hover")),
            hover_ms=int(step.get("hover_ms", 500)),
            timeout=_step_timeout(step, verb, defaults), via="script")
        if data.get("in-debugger"):
            raise _StepFailure(
                "the drop handler errored into the Lisp debugger "
                "(inspect with `debug show`, unwind with `debug abort`)",
                {"dnd": data})
        if data.get("finished") and data.get("finished-success") is False:
            raise _StepFailure(
                "the drop handler errored (Emacs caught it and answered "
                "XdndFinished unsuccessfully; error text in *Messages*)",
                {"dnd": data})
        if (data.get("status") == "rejected" and not step.get("hover")
                and not step.get("allow_rejected")):
            raise _StepFailure(
                'target rejected the drop (set "allow_rejected": true to '
                "assert on the status instead)", {"dnd": data})
        return data

    if verb == "test":
        timeout = _step_timeout(step, verb, defaults)
        load_files = [_resolve(p, base) for p in step.get("load_files") or []]
        sess.log("test", selector=step["test"], load_files=load_files,
                 timeout=timeout, via="script")
        data = S.run_ert(sess, selector=step["test"] or "t",
                         load_files=load_files, timeout=timeout)
        sess.log("test-result", total=data.get("total"),
                 unexpected=data.get("unexpected"),
                 timed_out=data.get("timed-out"))
        ctx["last_test"] = data
        if ((data.get("unexpected") or 0) or data.get("timed-out")) \
                and not step.get("allow_unexpected"):
            raise _StepFailure(
                f"{data.get('unexpected', 0)} unexpected test result(s)"
                + (", run timed out" if data.get("timed-out") else "")
                + ' (set "allow_unexpected": true to assert on counts instead)',
                {"tests": data})
        return data

    if verb == "lint":
        timeout = _step_timeout(step, verb, defaults)
        files = [_resolve(p, base) for p in step["lint"]]
        sess.log("lint", files=files, timeout=timeout, via="script")
        data = S.lint_files(sess, files, timeout=timeout)
        sess.log("lint-result", files=len(data["files"]),
                 items=len(data["items"]))
        ctx["last_lint"] = data
        if not data["clean"] and not step.get("allow_findings"):
            raise _StepFailure(
                f"{len(data['items'])} lint finding(s) "
                '(set "allow_findings": true to assert with lint_clean instead)',
                {"lint": data})
        return data

    if verb == "screenshot":
        return _screenshot_step(sess, step, base)

    if verb == "menu":
        return S.native_menu(sess, step["menu"], step.get("item"),
                             timeout=_step_timeout(step, verb, defaults))

    if verb == "resize":
        m = _SIZE_RE.match(step["resize"])
        assert m is not None  # validated
        return S.resize_session(sess, int(m.group(1)), int(m.group(2)))

    # assert
    return _eval_assert(sess, step["assert"], ctx)


def _screenshot_step(sess: S.Session, step: dict[str, Any],
                     base: Path) -> dict[str, Any]:
    out = step.get("screenshot")
    ansi = bool(step.get("ansi"))
    if sess.ui == "gui":
        from . import screenshot as shot

        if ansi:
            raise ElateError('"ansi" applies to TTY text screenshots only')
        from . import image

        if out:
            path = Path(_resolve(out, base))
        else:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            path = sess.dir / "log" / f"screenshot-{stamp}.png"
        window = step.get("window")
        result = image.gui_screenshot(
            sess, path,
            region=image.parse_region(step["region"]) if step.get("region")
            else None,
            window=bool(window), buffer=window if isinstance(window, str)
            else None,
            points=bool(step.get("points")))
        sess.log("screenshot", output=result["path"], via="script")
        return result
    if sess.raw().pane_info() is None:
        raise ElateError("no tmux pane left to capture")
    screen = sess.raw().capture_pane(ansi=ansi)
    sess.log("screenshot", ansi=ansi, output=out, via="script")
    if out:
        path = Path(_resolve(out, base))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(screen, encoding="utf-8")
        return {"written": str(path), "ansi": ansi}
    return {"screen": screen, "ansi": ansi}


# Comparison/regex operators for `assert state` values. A value that is a
# dict whose keys are ALL operators is an operator spec (all must hold);
# any other value -- including a plain dict -- is a bare equality check, so
# existing scenarios and dict-valued fields keep working.
_STATE_OPS = {">", ">=", "<", "<=", "!=", "equals", "matches"}
_STATE_NUM_OPS = {">", ">=", "<", "<="}


def _is_operator_spec(expected: Any) -> bool:
    return (isinstance(expected, dict) and bool(expected)
            and all(k in _STATE_OPS for k in expected))


def _validate_state_ops(spec: dict[str, Any], where: str) -> None:
    for op, operand in spec.items():
        if op == "matches":
            if not isinstance(operand, str):
                raise ElateError(f'{where}: "matches" takes a Python regexp string')
            try:
                re.compile(operand)
            except re.error as exc:
                raise ElateError(
                    f"{where}: invalid regexp {operand!r}: {exc}") from exc
        elif op in _STATE_NUM_OPS and (
                isinstance(operand, bool) or not isinstance(operand, (int, float))):
            raise ElateError(f'{where}: "{op}" takes a number, got {operand!r}')


def _apply_state_op(actual: Any, op: str, operand: Any) -> bool:
    # Operators require a present, non-null value: a missing/typo'd path
    # (_dig -> None) or a genuinely null field fails EVERY operator (to
    # assert null, use a bare value: {"mark": null}). Without this, a
    # typo'd field would silently PASS `!=` (None != anything is true).
    if actual is None:
        return False
    if op == "equals":
        return actual == operand
    if op == "!=":
        return actual != operand
    if op == "matches":
        return re.search(str(operand), str(actual)) is not None
    # Numeric comparisons: a non-number actual simply fails (never crashes).
    if (isinstance(actual, bool) or isinstance(operand, bool)
            or not isinstance(actual, (int, float))
            or not isinstance(operand, (int, float))):
        return False
    if op == ">":
        return actual > operand
    if op == ">=":
        return actual >= operand
    if op == "<":
        return actual < operand
    return actual <= operand  # op == "<="


def _state_match(actual: Any, expected: Any) -> bool:
    """True if ACTUAL satisfies EXPECTED (a bare value, or an operator spec)."""
    if _is_operator_spec(expected):
        return all(_apply_state_op(actual, op, v) for op, v in expected.items())
    return actual == expected


def _dig(data: Any, path: str) -> Any:
    """Look up a dotted PATH ("minibuffer.prompt") in nested dicts."""
    cur = data
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _eval_assert(sess: S.Session, spec: dict[str, Any],
                 ctx: dict[str, Any]) -> dict[str, Any]:
    kind = next(k for k in _ASSERT_KINDS if k in spec)
    val = spec[kind]

    if kind in ("buffer_contains", "buffer_matches"):
        data = sess.semantic().rpc("buffer", spec.get("buffer"))
        text = data.get("text") or ""
        if kind == "buffer_contains":
            ok = val in text
        else:
            ok = re.search(val, text, re.MULTILINE) is not None
        if not ok:
            raise _StepFailure(
                f"buffer {data.get('name')!r} does not "
                + ("contain" if kind == "buffer_contains" else "match")
                + f" {val!r}",
                {"buffer": data.get("name"), "buffer_tail": text[-400:]})
        return {"buffer": data.get("name"), "matched": val}

    if kind == "state":
        state = sess.semantic().rpc("state", None, True)
        mismatches = {}
        for path, expected in val.items():
            actual = _dig(state, path)
            if not _state_match(actual, expected):
                mismatches[path] = {"expected": expected, "actual": actual}
        if mismatches:
            raise _StepFailure(f"state mismatch on {sorted(mismatches)}",
                               {"mismatches": mismatches})
        return {"checked": sorted(val)}

    if kind == "messages_match":
        data = sess.semantic().rpc("buffer", "*Messages*")
        text = data.get("text") or ""
        m = re.search(val, text, re.MULTILINE)
        if not m:
            raise _StepFailure(f"*Messages* does not match {val!r}",
                               {"messages_tail": text[-400:]})
        return {"matched": m.group(0)}

    if kind == "popup":
        data = sess.semantic().rpc("popups")
        kinds = [p.get("kind") for p in data.get("popups") or []]
        ok = bool(kinds) if val is True else val in kinds
        if not ok:
            raise _StepFailure(
                "expected popup "
                + ("(any)" if val is True else repr(val))
                + f", visible: {kinds or 'none'}",
                {"popups": kinds})
        return {"popups": kinds}

    if kind == "tests":
        last = ctx.get("last_test")
        if last is None:
            raise _StepFailure('assert "tests" needs a preceding test step')
        mismatches = {k: {"expected": v, "actual": last.get(k)}
                      for k, v in val.items() if last.get(k) != v}
        if mismatches:
            raise _StepFailure(f"test counts mismatch on {sorted(mismatches)}",
                               {"mismatches": mismatches})
        return {"checked": sorted(val)}

    if kind == "lint_clean":
        last = ctx.get("last_lint")
        if last is None:
            raise _StepFailure('assert "lint_clean" needs a preceding lint step')
        if bool(last.get("clean")) != val:
            raise _StepFailure(
                f"lint clean={last.get('clean')}, expected clean={val}",
                {"items": last.get("items")})
        return {"clean": last.get("clean")}

    if kind == "snapshot":
        return _eval_snapshot(sess, val, ctx)

    if kind == "pixel":
        from . import image
        if sess.ui != "gui":
            raise _StepFailure('assert "pixel" needs a GUI session')
        window = val.get("window")
        got = image.pixel(sess, val["x"], val["y"],
                          buffer=window if isinstance(window, str) else None,
                          window=bool(window))
        want = image.parse_color(val["color"])
        tolerance = int(val.get("tolerance", 0))
        off = max(abs(a - b) for a, b in zip(got["rgba"][:3], want))
        if off > tolerance:
            raise _StepFailure(
                f"pixel {val['x']},{val['y']} is {got['rgb']}, expected "
                f"{val['color']} (channel difference {off} > tolerance "
                f"{tolerance})", {"pixel": got})
        return {"pixel": got, "difference": off}

    if kind == "redraw":
        from . import redraw
        if sess.ui != "gui":
            raise _StepFailure('assert "redraw" needs a GUI session')
        got = redraw.check(sess)
        if got["failed"]:
            raise _StepFailure(redraw.describe(got), {"redraw": got})
        return {"redraw": got}

    # kind == "eval": passes when the form evaluates without error to non-nil
    defaults = ctx.get("_defaults") or {}
    timeout = float(spec.get("timeout", defaults.get("timeout", 10.0))) \
        * float(defaults.get("_scale", 1.0))
    began = time.monotonic()
    data = sess.semantic().eval_form(val, timeout=timeout,
                                     buffer=spec.get("buffer"))
    slow = time.monotonic() - began > 2.0
    if data.get("error"):
        raise _StepFailure(f"assertion form signalled: {data['error']}",
                           {"backtrace": data.get("backtrace")})
    if data.get("value") == "nil":
        # Not worth a second wait, which could end in a timeout itself.
        parts = [] if slow else S.and_parts(sess, val, spec.get("buffer"))
        raise _StepFailure(
            f"assertion form returned nil: {val}{S.explain_parts(parts)}",
            {"parts": parts} if parts else None)
    return {"value": data.get("value")}


# ---------------------------------------------------------------------------
# Golden snapshots

def _safe_stem(name: Any) -> str | None:
    """A scenario name reduced to the golden-filename charset, or None."""
    if not isinstance(name, str) or not name.strip():
        return None
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-") or None


_STATE_VOLATILE = {"idle", "last-command", "echo", "input-pending", "unread",
                   "messages-tail", "popups", "token", "mode", "since-status",
                   "minibuffer-depth",
                   # absolute path inside the per-run sandbox $HOME -- machine-
                   # and run-specific, so it would make an of:state golden
                   # non-portable for any file-visiting buffer.
                   "file"}


def _canon_json(obj: Any) -> str:
    return json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _normalize_faces(data: dict[str, Any]) -> dict[str, Any]:
    """Deterministic projection of a buffer --props result for a golden."""
    return {k: data[k] for k in ("text", "props", "overlays") if k in data}


def _strip_window_text(node: Any) -> Any:
    """Drop geometry/scroll-dependent fields from a window-layout tree."""
    drop = {"text", "text-truncated", "mode-line", "start-line", "end-line",
            "width", "height"}
    if isinstance(node, dict):
        return {k: _strip_window_text(v) for k, v in node.items()
                if k not in drop}
    if isinstance(node, list):
        return [_strip_window_text(n) for n in node]
    return node


def _normalize_state(data: dict[str, Any]) -> dict[str, Any]:
    """Deterministic projection of a state snapshot for a golden."""
    out = {k: v for k, v in data.items() if k not in _STATE_VOLATILE}
    if "windows" in out:
        out["windows"] = _strip_window_text(out["windows"])
    return out


def _capture_snapshot(sess: S.Session, of: str,
                      spec: dict[str, Any]) -> tuple[Any, str]:
    """Capture the current render for OF; return (payload, file-extension).

    Payload is str for text goldens (screen TTY, faces/state JSON) and
    bytes for a GUI PNG.
    """
    if of == "screen":
        if sess.ui == "gui":
            from . import image
            path = sess.dir / "log" / "snapshot-capture.png"
            path.parent.mkdir(parents=True, exist_ok=True)
            window = spec.get("window")
            image.gui_screenshot(
                sess, path,
                region=image.parse_region(spec["region"])
                if spec.get("region") else None,
                window=bool(window),
                buffer=window if isinstance(window, str) else None)
            return path.read_bytes(), ".png"
        if {"region", "window", "tolerance", "max_diff"} & set(spec):
            raise _StepFailure('snapshot "region"/"window"/"tolerance"/'
                               '"max_diff" need a GUI session')
        if sess.raw().pane_info() is None:
            raise _StepFailure("no tmux pane left to snapshot")
        screen = sess.raw().capture_pane(ansi=bool(spec.get("ansi")))
        return screen.rstrip("\n") + "\n", ".txt"
    if of == "faces":
        data = sess.semantic().rpc("buffer", spec.get("buffer"),
                                   spec.get("from"), spec.get("to"), True)
        return _canon_json(_normalize_faces(data)), ".faces.json"
    data = sess.semantic().rpc("state", None, True)
    return _canon_json(_normalize_state(data)), ".state.json"


def _eval_snapshot(sess: S.Session, val: Any,
                   ctx: dict[str, Any]) -> dict[str, Any]:
    sopts = ctx.get("_snapshot") or {}
    snap_dir = sopts.get("dir")
    if snap_dir is None:
        raise _StepFailure(
            "snapshot assertions need a snapshot directory (run via "
            "`elate run`/`elate matrix`)")
    spec = {"name": val} if isinstance(val, str) else dict(val)
    name = spec["name"]
    of = spec.get("of", "screen")
    verkey = str(sopts.get("emacs_version") or "0").split(".")[0]
    payload, ext = _capture_snapshot(sess, of, spec)
    path = Path(snap_dir) / sopts.get("stem", "scenario") / f"{name}@{verkey}{ext}"

    if sopts.get("update"):
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(payload, bytes):
            path.write_bytes(payload)
        else:
            path.write_text(payload, encoding="utf-8")
        return {"snapshot": name, "of": of, "path": str(path), "updated": True}

    if not path.exists():
        raise _StepFailure(
            f"no golden snapshot {name!r} for emacs {verkey} at {path}; "
            "create it with `elate run --update-snapshots`",
            {"snapshot": name, "of": of, "path": str(path)})

    if path.suffix == ".png":
        golden = path.read_bytes()
        diff_path = path.with_name(path.stem + ".diff.png")
        if golden == payload:
            diff_path.unlink(missing_ok=True)
            return {"snapshot": name, "of": of, "status": "match"}
        actual_path = path.with_name(path.stem + ".actual.png")
        try:
            actual_path.write_bytes(payload)
        except OSError:
            actual_path = None
        details: dict[str, Any] = {
            "snapshot": name, "golden_bytes": len(golden),
            "actual_bytes": len(payload),
            "actual_written": str(actual_path) if actual_path else None}
        tolerant = "tolerance" in spec or "max_diff" in spec
        if actual_path is not None:
            from . import image
            try:
                verdict = image.compare(
                    actual_path, path, tolerance=int(spec.get("tolerance", 0)),
                    max_diff=float(spec.get("max_diff", 0)),
                    diff_out=diff_path)
            except ElateError:
                if tolerant:
                    raise  # tolerance needs Pillow: say so
                verdict = None
            except Exception as exc:  # noqa: BLE001 - e.g. an unreadable golden
                raise _StepFailure(
                    f"snapshot {name!r}: cannot compare images: {exc}",
                    details) from None
            if verdict is not None:
                if verdict["match"]:
                    actual_path.unlink(missing_ok=True)
                    diff_path.unlink(missing_ok=True)
                    return {"snapshot": name, "of": of, "status": "match",
                            "differing_pixels": verdict["differing_pixels"]}
                details.update({k: v for k, v in verdict.items()
                                if k != "match"})
        raise _StepFailure(
            f"snapshot {name!r} (of {of}) differs from golden", details)

    golden = path.read_text(encoding="utf-8")
    if golden == payload:
        return {"snapshot": name, "of": of, "status": "match"}
    diff = list(difflib.unified_diff(
        golden.splitlines(), payload.splitlines(),
        fromfile="golden", tofile="actual", lineterm=""))
    clipped = diff[:200]
    text = "\n".join(clipped)
    if len(diff) > 200:
        text += f"\n... ({len(diff) - 200} more diff lines)"
    raise _StepFailure(f"snapshot {name!r} (of {of}) differs from golden",
                       {"snapshot": name, "diff": text})


# ---------------------------------------------------------------------------
# Transcript -> script export

# A transient temp-path reference: an absolute path LITERAL that starts at
# a temp root (right after a quote or "(" -- so it is a path, not prose),
# or a $TMPDIR var. Anchored on purpose: a DURABLE path that merely
# contains a temp-looking component (~/proj/tmp/x) or a form that just
# mentions "/tmp/" must NOT be mistaken for transient and dropped.
_TRANSIENT_PATH_RE = re.compile(
    r'''["'(](?:/private)?(?:/tmp|/var/folders|/dev/shm)/|\$\{?TMPDIR\b''')


def _is_transient(text: str) -> bool:
    return bool(_TRANSIENT_PATH_RE.search(text))


def export_script(sess: S.Session, clean: bool = False) -> dict[str, Any]:
    """Convert the session's JSONL transcript into a scenario script.

    Best-effort, not a faithful recorder: inputs (keys/type/eval/mouse/
    wait/test/lint/resize) become steps in transcript order; observations
    (state/buffer/messages/echo/popups/screenshot) become *skipped*
    assertion stubs to be edited into real assertions. Values the
    transcript clipped are exported skipped too, with a comment. The
    emacs binary is deliberately not pinned (use `elate run --emacs` or
    `elate matrix`).

    With CLEAN, transient temp-path references are pruned: session
    `load`/`eval` entries under a temp root are dropped, and an `eval`
    step referencing one is marked "skip" with a comment (it would error
    on a straight replay elsewhere).
    """
    transcript = sess.dir / "log" / "transcript.jsonl"
    if not transcript.is_file():
        raise ElateError(
            f"session {sess.name!r} has no transcript at {transcript}")
    steps: list[dict[str, Any]] = []
    for line in transcript.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        step = _event_step(event)
        if step is None:
            continue
        if _was_clipped(step):
            step["skip"] = True
            note = "value was clipped in the transcript -- restore it by hand"
            step["comment"] = (f"{step['comment']}; {note}"
                               if step.get("comment") else note)
        if clean and isinstance(step.get("eval"), str) \
                and _is_transient(step["eval"]):
            step["skip"] = True
            note = "references a transient temp path -- edit or drop before replay"
            step["comment"] = (f"{step['comment']}; {note}"
                               if step.get("comment") else note)
        steps.append(step)
    comment = ("Best-effort export, not a faithful recording: inputs "
               "became steps in transcript order; observations became "
               "skipped assertion stubs. Edit the stubs into real "
               'assertions and drop their "skip": true.')
    if clean:
        # Name the dropped session entries so the pruning is never silent.
        pruned = [x for x in [*sess.loads, *sess.evals] if _is_transient(x)]
        comment += " (--clean) transient temp-path eval steps were skipped."
        if pruned:
            comment += (" Pruned transient session load/eval: "
                        + "; ".join(pruned) + ".")
    return {
        "name": f"exported from session {sess.name}",
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "comment": comment,
        "session": _session_config(sess, clean),
        "steps": steps,
    }


def _session_config(sess: S.Session, clean: bool = False) -> dict[str, Any]:
    cfg: dict[str, Any] = {"ui": sess.ui, "size": f"{sess.cols}x{sess.rows}",
                           "config": sess.config}
    if sess.init_file:
        cfg["init_file"] = sess.init_file
    loads = [x for x in sess.loads if not (clean and _is_transient(x))]
    if loads:
        cfg["load"] = loads
    if sess.requires:
        cfg["require"] = list(sess.requires)
    evals = [x for x in sess.evals if not (clean and _is_transient(x))]
    if evals:
        cfg["eval"] = evals
    if sess.headless:
        cfg["headless"] = True
    return cfg


def _was_clipped(obj: Any) -> bool:
    # Substring heuristic: a legitimate payload containing the clip
    # marker exports as a skipped step too. Accepted -- a false
    # "skipped, restore by hand" beats replaying truncated garbage.
    if isinstance(obj, str):
        return "...[clipped, " in obj
    if isinstance(obj, dict):
        return any(_was_clipped(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_was_clipped(v) for v in obj)
    return False


def _stub(spec: dict[str, Any], what: str) -> dict[str, Any]:
    return {"assert": spec, "skip": True,
            "comment": f"observation stub: {what} -- edit, then drop \"skip\""}


def _event_step(e: dict[str, Any]) -> dict[str, Any] | None:  # noqa: C901
    ev = e.get("event")
    if ev == "keys" and isinstance(e.get("keys"), str):
        step: dict[str, Any] = {"keys": e["keys"]}
        if e.get("channel") == "raw":
            step["delivery"] = "raw"
        elif e.get("method") == "events":
            step["delivery"] = "events"
        return step
    if ev == "type" and isinstance(e.get("text"), str):
        return {"type": e["text"]}
    if ev == "eval" and isinstance(e.get("form"), str):
        step = {"eval": e["form"]}
        t = e.get("timeout")
        if isinstance(t, (int, float)) and t != _DEFAULT_TIMEOUTS["eval"]:
            step["timeout"] = t
        return step
    if ev == "wait" and isinstance(e.get("condition"), str):
        cond = e["condition"]
        if cond not in ("idle", "text", "prompt", "until"):
            return None
        step = {"wait": cond}
        args = e.get("args") or []  # CLI logs positionals; MCP logs fields
        if cond == "until":
            pred = e.get("pred")
            if pred is None and args:
                pred = args[0]
            if not isinstance(pred, str):
                return None
            step["pred"] = pred
            if e.get("buffer"):
                step["buffer"] = e["buffer"]
        if cond == "text":
            pattern = e.get("pattern")
            if pattern is None and args:
                pattern = args[0]
            if not isinstance(pattern, str):
                return None
            step["pattern"] = pattern
            # buffer applies to text waits only (validation rejects it
            # elsewhere); dropping it would silently retarget the wait
            # at replay's current buffer.
            if e.get("buffer"):
                step["buffer"] = e["buffer"]
        elif cond == "idle":
            min_idle = e.get("min_idle")  # MCP/script shape
            if min_idle is None and args:  # CLI shape: positional
                try:
                    min_idle = float(args[0])
                except (TypeError, ValueError):
                    min_idle = None
            if isinstance(min_idle, (int, float)) and min_idle != 0.2:
                step["min_idle"] = min_idle
        t = e.get("timeout")
        if isinstance(t, (int, float)) and t != _DEFAULT_TIMEOUTS["wait"]:
            step["timeout"] = t
        return step
    if ev == "dnd" and isinstance(e.get("uris"), list) and e["uris"]:
        step = {"dnd": e["uris"]}
        for key in ("buffer", "pos", "line", "col", "x", "y"):
            if e.get(key) is not None:
                step[key] = e[key]
        if e.get("dnd_action") not in (None, "copy"):
            step["action"] = e["dnd_action"]
        if e.get("hover"):
            step["hover"] = True
            if isinstance(e.get("hover_ms"), int):
                step["hover_ms"] = e["hover_ms"]
        return step
    if ev == "mouse" and isinstance(e.get("action"), str) \
            and e["action"] in S.MOUSE_ACTIONS:
        step = {"mouse": e["action"]}
        for key in ("buffer", "pos", "line", "col", "x", "y",
                    "to_buffer", "to_pos", "to_line", "to_col", "to_x", "to_y"):
            if e.get(key) is not None:
                step[key] = e[key]
        for key in ("dx", "dy", "to_dx", "to_dy"):
            if e.get(key):
                step[key] = e[key]
        if e.get("button") not in (None, 1):
            step["button"] = e["button"]
        for key in ("part", "to_part"):
            if e.get(key) not in (None, "text"):
                step[key] = e[key]
        if e["action"] == "drag" and e.get("steps"):
            step["steps"] = e["steps"]
        if e["action"] == "wheel":
            if e.get("direction"):
                step["direction"] = e["direction"]
            if e.get("count") not in (None, 1):
                step["count"] = e["count"]
        if e.get("delivery") == "events":
            step["delivery"] = "events"
        return step
    if ev == "test":
        step = {"test": e.get("selector") or "t"}
        if e.get("load_files"):
            step["load_files"] = list(e["load_files"])
        t = e.get("timeout")
        if isinstance(t, (int, float)) and t != _DEFAULT_TIMEOUTS["test"]:
            step["timeout"] = t
        return step
    if ev == "lint" and isinstance(e.get("files"), list) and e["files"]:
        step = {"lint": list(e["files"])}
        t = e.get("timeout")
        if isinstance(t, (int, float)) and t != _DEFAULT_TIMEOUTS["lint"]:
            step["timeout"] = t
        return step
    if ev == "resize" and e.get("cols") and e.get("rows"):
        return {"resize": f"{e['cols']}x{e['rows']}"}
    if ev == "screenshot":
        return {"screenshot": e.get("output"), "ansi": bool(e.get("ansi")),
                "skip": True,
                "comment": "observation: a screenshot was taken here"}
    # Observations -> skipped assertion stubs.
    if ev == "state":
        return _stub({"state": {"buffer": e.get("buffer") or ""}},
                     "state was inspected here")
    if ev == "buffer":
        spec: dict[str, Any] = {"buffer_contains": ""}
        if e.get("name"):
            spec["buffer"] = e["name"]
        return _stub(spec, "buffer contents were read here")
    if ev == "messages":
        return _stub({"messages_match": ""},
                     "the *Messages* delta was read here")
    if ev == "echo":
        return _stub({"state": {"echo": e.get("echo")}},
                     "the echo area was read here")
    if ev == "popups":
        kinds = e.get("kinds") or []
        return _stub({"popup": kinds[0] if kinds else True},
                     "popups were captured here")
    return None
