# elate scenario scripts

Contents: from a session to a regression test · format and failure
handling · `.eld` s-expression scenarios ·
templates, `use`, `include` · project config `.elate.json` · `requires`
→ SKIP · the `session` block · `params`/`{{var}}` templating and
variants · steps · assertions · golden snapshots · running (retries,
timeout scale, stdin) · after a failure (modes, setup/cleanup groups,
stuck Emacs, reports) · version matrix · transcript export · CI

## From a session to a regression test

Everything you did in a session is in its transcript. Turn it into a
replayable script:

```sh
uvx elate -s s export-script --clean -o scenario.json  # --clean strips transient temp paths
# edit: observations were exported as skipped assertion stubs — fill them in
uvx elate run scenario.json                     # fresh session, steps, exit 0/1
uvx elate run scenario.json --keep-going --format junit   # every check + a CI report
uvx elate matrix scenario.json --emacs emacs30,emacs31 --param shell=/bin/bash,/bin/zsh
```
`elate run` boots a fresh session per run and exits 0/1 — the CI entry
point; by default it stops at the first failure (embedding a state
snapshot) and purges its sandbox on success (failed runs are kept —
`purge --glob 'run-*'` sweeps them). For a regression matrix that reports
what does **not** work: `--on-failure next-group` gives every group a
verdict and `--keep-going` runs every step (see "After a failure"); a step marked
`"expect": "fail"` reports `xfail` (a known break that never gates, and
flips to a run-failing `xpass` if it starts passing); a `{"group": "dw"}`
marker names verdicts (`dw: PASS · u: XFAIL`); `--format junit`/`tap`
emits CI-ready output; and `{{var}}` + `--set` / `matrix --param` drive
one scenario across many shells/configs. When several variables must move
together (a shell + its aliases + its setup snippet), declare a
`"variants"` block of named binding sets: `matrix` runs every variant by
default, `run --variant NAME` picks one. `--keep`/`--keep-on-failure`
keep the session for inspection.

## The format

A scenario script is a **JSON** file (deliberately not YAML: zero extra
dependency, every other elate surface already speaks JSON), or the same
structure as an s-expression `.eld` file (below), describing a
whole interaction — session config, steps, assertions — that `elate run`
executes against a fresh throwaway session and turns into an exit code: 0
passed, 1 failed, 2 rejected before any Emacs ran (a missing file or `--set`
variable, a malformed step, an unknown variant, no such Emacs). `matrix`
exits 2 if that is true of every combo.
That makes a script a regression test and the CI entry point.

```json
{
  "name": "my-pkg smoke test",
  "session": {"ui": "tty", "size": "100x30", "config": "minimal",
              "load": ["./my-pkg.el"]},
  "steps": [
    {"keys": "M-x my-pkg-mode RET"},
    {"wait": "text", "pattern": "My-Pkg", "buffer": "*scratch*", "timeout": 10},
    {"type": "hello"},
    {"assert": {"buffer_contains": "hello"}},
    {"test": "my-pkg-", "load_files": ["./tests/my-pkg-tests.el"],
     "allow_unexpected": true},
    {"assert": {"tests": {"unexpected": 0, "timed-out": false}}},
    {"lint": ["./my-pkg.el"]},
    {"assert": {"eval": "(featurep 'my-pkg)"}}
  ]
}
```

Validation is strict and up front: unknown step/assert/session keys, wrong
value types, bad enum values, out-of-bounds numbers, an option on the wrong
step kind, or an empty `"steps"` list are loud errors **before anything
boots**. Unknown *top-level* keys are ignored (metadata like `"name"`,
`"exported_at"`). Every step additionally accepts `"comment"` (string) and
`"skip": true` (record it but do not run it); a step with only a comment is
recorded as a `comment` annotation (not a skipped or failed step). Three
keys govern failure handling: `"optional": true` lets a step fail without
failing or stopping the run; `"expect": "fail"` (a.k.a. `"xfail": true`)
marks a **known** failure — a failing xfail step is reported `xfail` and
does not gate the run, while one that unexpectedly passes is an `xpass` and
**does** fail the run (drop the stale marker); `"reason"` (string) annotates
why. `"xfail"` may instead be a map `{"nu": "reedline has no C-_"}` keyed by
**variant name** (see Variants below): the step is expected to fail only
under those variants — the matching value lands in the record as the
`reason` — and gates normally everywhere else, keeping the known break and
its why next to the check instead of at the call site. (`optional` and
`expect`/`xfail` are mutually exclusive.) A `"group"` (string) names a test group:
it and every following step belong to it (**sticky**) until another
`"group"` — or `{"group": null}`, which ends the current group — so the run
reports one verdict per group (`dw: PASS · u: XFAIL · cc: FAIL`). A
verb-less `{"group": "dw"}` is a boundary marker; a comment/group marker
runs nothing and takes no other keys but `"role"` (see "After a failure").

A top-level `"defaults"` block sets fallbacks for options every step would
otherwise repeat: `"timeout"` (seconds, the fallback for any verb's step
timeout), `"min_idle"` (the fallback for `wait: "idle"`),
`"on_failure"` (`stop`, `next-group`, `continue`; see "After a failure"), and
`"keys_delivery"` / `"mouse_delivery"` (the default `delivery` of `keys`
steps — `semantic`, `events`, `raw` — and of `mouse` steps — `macro`,
`events`). A step's own option still wins; the defaults just replace the
built-in per-verb baseline. Use `"keys_delivery": "events"` when the code
under test reads keys itself (`read-key`, a `ding`, an echo-area check):
macro delivery runs the whole sequence inside one command, so a bell aborts
the rest and `read-key` sees the next macro key as input.

### S-expression scenarios: `.eld`

A scenario may instead be an **`.eld` file**: one plist, read by Emacs
itself, so forms are written as Lisp instead of escaped JSON strings.
`run`, `matrix`, MCP `elate_run_script`, and `include` accept `.eld`
files; `run -` reads one from stdin when the text starts with `(` or `;`.

```elisp
;; my-pkg smoke test
(:name "my-pkg smoke test"
 :session (:ui "tty" :size "100x30" :load ("./my-pkg.el")
           :eval ((setq my-pkg-verbose t)))
 :params (:word "hello")
 :steps ((:keys "M-x my-pkg-mode RET")
         (:wait "until" :pred (bound-and-true-p my-pkg-mode))
         (:eval (with-current-buffer "*scratch*"
                  (insert "{{word}}")))       ; a form, kept as written
         (:assert (:eval (featurep 'my-pkg)))))
```

| `.eld` | JSON |
|---|---|
| `(:key VALUE ...)` — a list starting with a keyword | object; key names verbatim (`:buffer_contains`, `:with-hyphen`) |
| `(SYMBOL ...)`, `'x`, `` `x ``, `#'f` | a form: its source text as a string, comments inside included |
| `(A B ...)` (not headed by a symbol), `[A B ...]` | array |
| `"s"`, `1`, `2.5` | string, number |
| `t` / `:false` / `nil`, `()`, `:null` | `true` / `false` / `null` |
| `idle`, `:idle` (any other symbol or keyword) | its name, a string (`"idle"`) |
| `#s(hash-table)` | `{}` |

Gotchas: a list of strings is an array, but a list headed by a symbol is
a form — write `:require ("my-pkg")`, not `(my-pkg)`; a list that starts
with any keyword (`:false`, `:null` included) is an object, and one that
starts with `t`/`nil` is no form, so write such arrays as vectors
(`[:idle :busy]`, `[t nil]`); `:pred t` is the boolean, `:pred "t"` the
form; `?a` outside a form is the number 97; comments outside forms are
not part of the scenario. `{{var}}` templating works inside forms
(`(setq n {{n}})` reads `{{n}}` as a symbol and the text is substituted
before the form runs); outside a form, quote a placeholder with spaces
(`"{{ n }}"`). Reading needs an `emacs` (PATH's, or `--emacs`); syntax
errors name the line (`s.eld:12: duplicate key :steps`). The project
config stays `.elate.json`.

`elate convert FILE [-o OUT] [--to eld|json]` rewrites a scenario in the
other format, to stdout or OUT (`eval`/`pred` strings become bare forms
when they read back as the same text; the result is checked by reading
it back; includes and templates are converted as written).
`export-script -o FILE.eld` (or `--eld`) exports to `.eld`.

### Reusable steps: `templates`, `use`, `include`

A `"templates"` block defines parameterized step groups; a `use` step
expands one in place:

```json
{"templates": {
   "press-and-wait": {"params": {"key": null, "pred": "t"},
                      "steps": [{"keys": "{{key}}"},
                                {"wait": "until", "pred": "{{pred}}"}]}},
 "steps": [
   {"use": "press-and-wait", "with": {"key": "C-c C-o",
                                      "pred": "(my-hints-visible-p)"}},
   {"use": "press-and-wait", "with": {"key": "q"}, "group": "close"}]}
```

`params` maps each parameter to a default (`null` = required) or is a list
of required names; `with` binds them (an unknown or missing parameter is an
error). Other `{{var}}`s in a template are left for the scenario's own
templating, so templates compose with `params`/`variants`. A `use` step
takes only `use`, `with`, `comment`, `group`, and `role` (the group starts
at the first expanded step); templates may `use` other templates. Paths inside
template steps resolve against the scenario, like its own steps.
`"include": ["lib/steps.json"]` reads templates from shared files (paths
relative to the including file; an include file holds `templates` and may
`include` more). Precedence, lowest first: project-config templates, its
includes, the scenario's includes, the scenario's own templates.

### Project config: `.elate.json`

The nearest `.elate.json` in the scenario's directory or above it supplies
project-wide defaults, so every scenario stops repeating its setup. The
search stops at a repository root (a directory with `.git`) and at
`$HOME`, and never enters a directory other users can write to (`/tmp`) —
a config's session code runs as you, so one owned by someone else is
ignored:

```json
{"session": {"ui": "gui", "eval_file": ["lib/test-helpers.el"],
             "env": {"MY_PKG_DEBUG": "1"}},
 "defaults": {"timeout": 15},
 "timeout_scale": 1.5,
 "include": ["lib/steps.json"],
 "requires": {"executable": "my-server"}}
```

The scenario's own values win; list options (`load`, `require`, `eval`,
`eval_file`, `profile`) are concatenated config-first and `env` is merged.
Relative paths in the config (session paths, includes, `requires`
executables) resolve against the config's directory, and its `requires`
commands run there. A scenario may set `"timeout_scale"` itself too.
`run`/`matrix --no-config` (or `ELATE_NO_PROJECT_CONFIG=1`) ignore it.

### Preconditions: `requires` → SKIP

`"requires"` (top level, or inside a variant) names what a run needs:
`{"env": "REMOTE_HOST", "executable": ["ssh"], "command": "ssh -o
BatchMode=yes {{host}} true"}` — each key takes a string or a list;
`command` must exit 0 within 30s (run with `sh -c` in the scenario's
directory). When one is unmet, nothing boots: the run's `status` is
`"skip"` with a `skip_reason`, it exits 0, and `matrix` reports `SKIP`
next to `pass`/`FAIL`/`FLAKY`. A variant's `requires` adds to the
top-level one:

```json
{"variants": {"local":  {"host": "localhost"},
              "remote": {"host": "build1",
                         "requires": {"env": "SSH_AUTH_SOCK"}}}}
```

Relative paths (session `load`/`init_file`, test `load_files`, `lint`
files, `screenshot` output) resolve against the **script file's
directory**, so scripts can live next to the package they test and run
from any cwd.

## The `session` block (all keys optional)

| key | type | default | notes |
|---|---|---|---|
| `ui` | `"tty"` \| `"gui"` | `"tty"` | |
| `size` | `"COLSxROWS"` | `"120x36"` | minimum `10x4` |
| `config` | `"minimal"` \| `"bare"` \| `"init-file"` \| `"clean-install"` | `"minimal"` | |
| `init_file` | string path | — | only with config `minimal`/`init-file` (implies `init-file`); conflicts loudly with `bare`/`clean-install` |
| `load` | list of strings | — | files/dirs for load-path; with `clean-install`: packages to install |
| `require` | list of strings | — | features to `(require 'FEATURE)` after `load` wires load-path |
| `eval` | list of strings | — | startup forms |
| `eval_file` | list of strings | — | elisp files loaded at startup (like `eval`, no load-path effect) |
| `profile` | list of strings | — | named snippets from `$XDG_CONFIG_HOME/elate/profiles/NAME.el` (or a `.el` path) |
| `home_seed` | string path | — | fixture tree copied into the sandbox `$HOME` before launch (rc files for shell tests) |
| `env` | object (string→string) | — | extra process env vars (e.g. `{"SHELL": "/bin/zsh"}`); cannot override `HOME`/`XDG_*` |
| `emacs` | string path | — | binary override (also: `run --emacs`, `matrix`) |
| `headless` | bool | false | GUI under a private Xvfb (Linux) |
| `monitor` | string name \| int index | — | GUI: open the frame on this monitor (see `elate info` → `screen.monitors`) |
| `position` | `[x, y]` ints | — | GUI: frame position within the monitor's work area |
| `background` | bool | `$ELATE_GUI_BACKGROUND` | GUI (macOS): hand the focus back after the frame is up |
| `allow_init_error` | bool | false | see init_error contract below |

**init_error contract**: a fresh session whose startup `load`/`eval`
signalled an error **fails the run before any step executes** (the package
under test may not even be loaded) — unless `"allow_init_error": true`.

## Templating: `params` + `{{var}}`

A top-level `"params"` block declares template variables with defaults;
every `{{var}}` in a string value (anywhere in the scenario) is substituted
**before** validation. `elate run --set NAME=VALUE` (repeatable) overrides a
default, and `matrix --param NAME=v1,v2` turns one into an axis — so a
single scenario drives many shells/configs. For multi-line or quote-heavy
values (a shell setup snippet full of `;`, `$`, and quotes), `--set-file
NAME=PATH` (run and matrix) binds the file's contents verbatim, minus
exactly one trailing newline — no shell quoting in the way; binding the
same NAME with both `--set` and `--set-file` is an error. (The MCP
`elate_run_script` tool needs no file indirection: its `params` object
carries multi-line values directly.) An unknown `{{var}}` (no
default, no `--set`) is a loud error before anything boots. The `params`
block is consumed (it is not itself templated and never reaches the run).
Only **string** values are templated, so numeric fields (`timeout`,
`min_idle`) can't be parameterized — a substituted `"{{t}}"` stays a
string and fails number validation.

```json
{"params": {"shell": "/bin/zsh"},
 "session": {"env": {"SHELL": "{{shell}}"}},
 "steps": [{"send_process": "{{shell}} --version\n"}]}
```

### Variants: named sets of co-varying bindings

Independent `--param` axes cross every value with every other — wrong when
several variables must move **together** (nushell needs its shell path *and*
its echo alias *and* a setup snippet as one unit). A top-level `"variants"`
block declares named binding sets:

```json
{"params": {"setup": ""},
 "variants": {
   "bash": {"shell": "/bin/bash", "echo": "echo"},
   "nu":   {"shell": "/usr/bin/nu", "echo": "e",
            "setup": "def e [...rest] { print ($rest | str join ' ') }"}},
 "steps": [{"send_process": "{{setup}}\n"}]}
```

- `elate run scenario.json --variant nu` overlays one set on the `params`
  defaults. Precedence per variable: `params` default < variant binding <
  `--set`.
- `elate matrix scenario.json` runs **every declared variant** (crossed with
  the Emacs axis and any `--param` axes); `--variant nu,fish` filters. The
  per-combo `axes` carry `"variant": "nu"`, and snapshot stems get
  `+variant-nu`, so per-variant goldens never collide.
- `{{variant}}` implicitly binds the active variant name (`""` when the
  scenario declares variants but none is selected). The name `variant` is
  reserved — it cannot be bound by `params`, a variant, `--set`, or
  `--param`.
- A step's `"xfail"` may be a map keyed by variant name (see the failure
  handling section above): `{"assert": {...}, "xfail": {"nu": "reedline has
  no C-_"}}` is a known break scoped to the `nu` variant and a normal
  gating check everywhere else.
- Loud, never silent: an unknown `--variant` name is always an error, a
  map-form `"xfail"` key must name a declared variant, and `matrix`
  additionally rejects a variant binding a variable no template references
  and a `--param` axis colliding with a variant-bound variable — all before
  anything boots.

## Steps — exactly one verb per step

Timeouts are numbers in `(0, 600]` seconds.

| verb | value | options (type, default) |
|---|---|---|
| `keys` | kbd string | `delivery`: `"semantic"`(default)/`"events"`/`"raw"`; `timeout` (15) |
| `type` | literal string | — |
| `eval` | elisp form string | `timeout` (15); `buffer` (name; default: the **selected window's buffer**, so `current-buffer`/point/line see what is on screen) |
| `wait` | `"idle"` \| `"text"` \| `"prompt"` \| `"until"` | idle: `min_idle` (number 0–60, default 0.2); text: `pattern` (required, **Python** regexp), `buffer` (string); until: `pred` (required, an elisp predicate polled until non-nil; an elisp error fails the wait — wrap in `ignore-errors` if an error means "not yet"), `buffer`; all: `timeout` (10). Options on the wrong wait kind are rejected. |
| `mouse` | `"click"` \| `"double"` \| `"drag"` \| `"wheel"` | `button` (int 1–3, 1); `buffer`; `pos`/`line`/`to_pos`/`to_line` (int >= 1); `col`/`to_col` (int >= 0); `part`/`to_part`: `"text"`(default), `"mode-line"`, `"header-line"`, `"tab-line"`, `"left-fringe"`, `"right-fringe"`, `"left-margin"`, `"right-margin"`, `"outside"`; `x`/`y`, `to_x`/`to_y` (int pairs: pixels relative to the window's text area, replacing pos/line/col); `dx`/`dy`, `to_dx`/`to_dy` (int pixel offsets, 0); `to_buffer` (drag end in another window); `steps` (int 0–200, 0; drag only: mouse-movement events along the path); `direction`: `"down"`(default)/`"up"`; `count` (int 1–50, 1); `delivery`: `"macro"`(default)/`"events"`; `timeout` (15) |
| `focus` | `"in"` \| `"out"` | `frame` (string); `set_focus_state` (bool); `timeout` (15) |
| `send_events` | non-empty list of event tokens | `buffer`; `frame` (string); `set_focus_state` (bool); `timeout` (15). Tokens: `focus-in`/`focus-out`, `down-mouse-N`/`mouse-N`/`up-mouse-N`/`drag-mouse-N`/`double-mouse-N`/`wheel-up`/`wheel-down`/`mouse-movement` (N=1–3, optional `@LINE,COL` [1-based line, 0-based col] or `#POS`; a `drag-mouse-N` starts at the batch's latest `down-mouse` location), `key:KBD`. Focus tokens are auto-split into separate drained batches (a focus event only fires at the head of a command-loop turn). |
| `dnd` | URI string, or non-empty list of URIs | `buffer`; `pos`/`line` (int >= 1); `col` (int >= 0); `x`/`y` (root-absolute pixels, pair only); `action`: `"copy"`(default)/`"move"`; `hover` (bool: Enter+Position only, no drop); `hover_ms` (int 0–10000, 500); `allow_rejected` (bool); `timeout` (15). Real XDND from an external X client — X11 GUI sessions only, needs the `elate[dnd]` extra. |
| `menu` | `"choose"` \| `"dismiss"` | `item` (choose: index, full label `"Edit > Copy"`, or a unique last label component); `timeout` (10: how long to wait for a native menu/dialog to open). Answers an intercepted native menu or dialog on a GUI frame; open it with asynchronous delivery (`keys` `"delivery": "events"`, `send_events`) — one opened during a macro-delivered key fails at once. |
| `test` | ERT selector string (`"t"` = all) | `load_files` (list of paths); `timeout` (60); `allow_unexpected` (bool) |
| `lint` | non-empty list of file paths | `timeout` (60); `allow_findings` (bool) |
| `screenshot` | output path, or `null` to embed text | `ansi` (bool, TTY only); GUI only, need `elate[image]`: `region` (`"X,Y,W,H"` frame pixels), `window` (`true` = the selected window's body, or a buffer name), `points` (bool: scale to points instead of device pixels) |
| `resize` | `"COLSxROWS"` (min `10x4`) | — |
| `assert` | assertion object (below) | — |

Failure semantics:
- An `eval` step fails on an elisp error (backtrace in the step record).
- A `dnd` step fails when the target rejects the drop **unless**
  `allow_rejected` (or `hover`), and always fails when the drop handler
  errors into the Lisp debugger.
- A `test` step fails on unexpected results or timeout **unless**
  `allow_unexpected` — set it when you'd rather assert exact counts.
- A `lint` step fails on any finding **unless** `allow_findings`.
- The run stops at the **first failure**; the failed step embeds a state
  snapshot; later steps are recorded `"not-run"`.

## Assertions — exactly one kind per `assert` step

| kind | value | extra options |
|---|---|---|
| `buffer_contains` | substring | `buffer` (default: current) |
| `buffer_matches` | Python regexp (multiline) | `buffer` |
| `state` | non-empty object of state-field → expected; dotted paths work (`"region.size"`). A value is a bare equality check, **or** an operator object — `{">": n}`/`{">=":}`/`{"<":}`/`{"<=":}` (numeric), `{"!=":}`/`{"equals":}`, `{"matches": "regexp"}` (Python regexp on the stringified value); all operators in the object must hold | — |
| `messages_match` | Python regexp over `*Messages*` | — |
| `popup` | popup kind string, or `true` for any | — |
| `tests` | non-empty object of count-field → expected (`{"unexpected": 0, "timed-out": false}`), checked against the **last `test` step** | — |
| `lint_clean` | `true`/`false`, checked against the **last `lint` step** | — |
| `eval` | elisp form; passes when it evaluates without error to non-`nil` (the catch-all) | `timeout` (10); `buffer` (name; default: the selected window's buffer) |
| `snapshot` | a name string, or `{"name", "of"}` — compare the current render against a committed golden (see below) | — |
| `pixel` | `{"x", "y", "color": "#rrggbb"}` plus `tolerance` (max per-channel difference, 0–255, default 0) and `window` (`true` or a buffer: x/y relative to that window's body) — GUI only, needs `elate[image]`; captures are converted to sRGB, so a tolerance of ~4 absorbs rounding | — |
| `redraw` | `true` — a full redraw changes nothing on the frame (see "Stale display" in GUI.md); GUI only, needs `elate[image]` | — |

`tests`/`lint_clean` need a preceding `test`/`lint` step in the same run.

To assert a **buffer-local or package variable** that is not in the state
snapshot (e.g. `evil-state`), use the `eval` matcher — it runs in the
selected window's buffer, so buffer-local values read correctly:
`{"assert": {"eval": "(eq evil-state 'insert)"}}`. Note the regexp split:
`eval` runs **elisp**, while `buffer_matches`/`messages_match` and the
`state` `matches` operator take **Python** regexps (as does `wait text`).

## Golden snapshots

A `snapshot` assert compares the current render against a stored golden and
fails with a diff on mismatch — regression-testing for rendering, especially
across Emacs versions with `matrix`.

```json
{"assert": {"snapshot": "font-lock-render"}}
{"assert": {"snapshot": {"name": "fl", "of": "faces", "buffer": "demo.el"}}}
```

- A bare string is sugar for `{"name": <s>, "of": "screen"}`. `name` must match
  `[A-Za-z0-9._-]+` (it becomes a filename).
- **`of`** picks what is captured:
  - `screen` (default) — the text screenshot (TTY) or a PNG (GUI). Pin
    `session.size`; precede with `wait idle` so redisplay has settled. `ansi:
    true` (TTY only) includes colour escapes.
  - `faces` — buffer text + run-length face/property runs + overlays over
    `buffer`/`from`/`to`. **The deterministic choice** (geometry- and
    clock-independent; font-lock is ensured) — prefer it for theme/font-lock
    regressions.
  - `state` — a normalized scene snapshot (volatile fields, the absolute
    buffer file path, and per-window visible text stripped). Use over
    in-memory buffers; for file-visiting buffers prefer `faces`.
- Goldens live at
  `<scenario-dir>/__snapshots__/<scenario-stem>/<name>@<major-emacs-version>.<ext>`
  — version-keyed, so `matrix` gets one golden per Emacs and "renders
  identically on 29/30/31, diff when not" just works. Commit them.
- **Create/update** goldens with `elate run --update-snapshots scenario.json`
  (or `elate matrix --update-snapshots ...`); the run still executes every
  step. Review the diff and commit deliberately.
- In compare mode a **missing golden is a hard failure** (CI never passes on an
  absent golden) — mint it with `--update-snapshots` first. `--snapshot-dir
  DIR` overrides the base location.
- GUI `of: screen` PNG goldens are brittle (fonts/AA/HiDPI/Xvfb) — prefer
  `faces`/`state` for GUI sessions.

GUI image snapshots take crop and tolerance options:
`{"assert": {"snapshot": {"name": "hints", "window": true, "tolerance": 8,
"max_diff": 0.002}}}` — `region` (`"X,Y,W,H"`) or `window` (`true` or a
buffer) crops; `tolerance` is the per-channel difference a pixel may have;
`max_diff` is how many pixels may differ (a count, or a fraction when
< 1). PNG goldens compare by pixels (with `elate[image]`), so a
re-encoded but identical image matches; a mismatch writes
`<name>@<ver>.actual.png` and `<name>@<ver>.diff.png` (differing pixels in
red) next to the golden.

## Running

```sh
elate run scenario.json                  # fresh session, teardown, exit 0/1
elate --json run scenario.json           # per-step records, timings, snapshots
                                         # (--json is global: BEFORE the subcommand)
elate run scenario.json --keep           # keep the session afterwards
elate run scenario.json --keep-on-failure
elate run scenario.json --emacs /opt/emacs-29/bin/emacs
elate -s existing run scenario.json      # against an existing session:
                                         # session block ignored, no teardown
elate run scenario.json --retries 2      # FAIL then PASS => FLAKY, logs kept
elate run scenario.json --timeout-scale 2   # loaded machine / CI
```

`run -` reads the scenario from stdin (relative paths then resolve against
the working directory) — with `-s NAME` that batches inline steps against
a live session in one call, instead of a chain of separate commands with
`sleep`s between them:

```sh
elate -s demo run - <<'JSON'
{"steps": [{"keys": "C-c C-o"},
           {"wait": "until", "pred": "(my-hints-visible-p)"},
           {"eval": "(my-hint-count)"},
           {"screenshot": "hints.png"}]}
JSON
```

The result's `status` is `pass`, `fail`, `skip` (unmet `requires`), or
`flaky` (failed, then passed on a `--retries` attempt — every attempt is
listed under `attempts` and each failed attempt's sandbox stays on disk;
`--keep-on-failure` keeps only the last attempt running, and `--keep`
cannot combine with `--retries`).
`--timeout-scale F` (or `$ELATE_TIMEOUT_SCALE`, or the project config's
`timeout_scale`) multiplies every step and wait timeout. Ctrl-C, SIGTERM,
and SIGHUP stop the run's throwaway session before elate exits
(128+signal).

Fresh sessions per run are the default **on purpose**: lint executes
compile-time code and lint/test results depend on session history, so only
a throwaway session gives reproducible verdicts. `--emacs` with `-s` is a
loud error (an existing session already runs its own binary).

## After a failure

`--on-failure MODE` (`run`, `matrix`; MCP `on_failure`) says what a failed
step does to the steps after it:

| mode | effect |
|---|---|
| `stop` (default) | ends the run |
| `next-group` | skips to the next group, so every group gets a verdict without waiting out the steps that needed the failed one |
| `continue` (= `--keep-going`) | runs every step |

Set `"on_failure"` in `"defaults"` (scenario or `.elate.json`) to make a
mode the default; the option wins. Steps that did not run are reported as
`not-run` with a `reason`, and a run with a failure fails in every mode.

A group can have a role, next to its name:

```json
{"steps": [
  {"group": "connect", "role": "setup"},
  {"eval": "(my-connect)"},
  {"group": "list"},
  {"assert": {"eval": "(my-list-p)"}},
  {"group": "bye", "role": "cleanup"},
  {"eval": "(my-delete-remote-session)"}]}
```

- `"setup"`: a failure in it ends the run in every mode.
- `"cleanup"`: runs even after the run was ended, each step regardless of
  failures before it, and for up to 30 s after the run's deadline (the MCP
  tool's `timeout`). It does not run after Ctrl-C, after failed startup code
  (no step ran), or when Emacs is gone.
- `--keep-on-failure` keeps the session as the cleanup groups leave it. To
  look at it as the failure left it, set `"skip": true` on their steps.
- The name alone gives no role: a group called `cleanup` without
  `"role": "cleanup"` is an ordinary group.

**A stuck Emacs.** When a step fails (other than an `optional` or `xfail`
one) and Emacs does not answer, elate samples the process into the sandbox
(the step's `unresponsive.sample`) and, if steps are left to run, interrupts
it once like `elate interrupt`. If that helps, the run goes on in its mode;
if not, or if Emacs died or `emacsclient` is gone, the run ends there and
its `error` says why.

**What a failure shows.** The step's predicate, comment, and group; for a
failed `wait until` or `eval` assertion of the form `(and A B C)`, the value
of each part up to the nil one (`parts` in JSON) — the parts are evaluated
once more for this, side effects included, unless an assertion took over
2 s; and for the first failure the last lines of the screen. A failed run
also writes `result.json` to its sandbox (`result_file`): the whole result,
with the state and the complete `screen` of each failed step, readable after
the session is gone.

## Version matrix

```sh
elate matrix --emacs /opt/e29/bin/emacs,/opt/e30/bin/emacs scenario.json
elate matrix --emacs-glob '/opt/emacs-*/bin/emacs' scenario.json
elate matrix --emacs emacs scenario.json   # bare names resolve via PATH
elate matrix tests/*.json                  # scenario x variant, own emacs
elate matrix -j 4 --retries 1 tests/*.json --format junit > junit.xml
```

One fresh session per combo; duplicate binaries (symlink/relative/PATH
spellings) run once; one broken combo records a failure but does not abort
the rest. Without `--emacs`, each scenario runs on its own session `emacs`
(else PATH's). Several scenario files form a scenario axis, each crossed
with its variants and only the `--param` axes it references. The summary
has one line per combo (`pass`/`FAIL`/`SKIP`/`FLAKY`), every failing step
quoted under a failure, the group verdicts, the skip reason, the failed
combo's `result.json` (`result:`), and totals with wall time.
`--on-failure`/`--keep-going` work as in `run`. `--format junit` writes a
testsuite per scenario with a testcase per combo, or per group of each combo
(the combo is its `classname`) if the scenario has groups.
`--jobs N` runs N combos at once — TTY and headless ones; combos that open
a window on your display stay serial unless `--parallel-gui`. Exit 0 unless
a combo FAILed.

## Transcript export

```sh
elate -s NAME export-script -o scenario.json   # stopped sessions work too
elate -s NAME export-script -o scenario.eld    # as an s-expression scenario
```

Best-effort starting point, not a faithful recorder: inputs become steps in
transcript order; observations (`state`/`buffer`/`messages`/`popups`/…)
become assertion stubs with `"skip": true` for you to edit into real
assertions; transcript-clipped values export skipped with a comment.
Timing and out-of-band changes are not captured; the emacs binary is
deliberately not pinned (that is `--emacs`/`matrix`'s job).

## CI pattern (GitHub Actions)

```yaml
jobs:
  scenario:
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      matrix:
        emacs_version: ["29.4", "30.1", "snapshot"]
    steps:
      # In production CI, pin third-party actions to commit SHAs.
      - uses: actions/checkout@v6
      - uses: purcell/setup-emacs@master
        with:
          version: ${{ matrix.emacs_version }}
      - run: sudo apt-get update && sudo apt-get install -y tmux
      - uses: astral-sh/setup-uv@v8
      - run: uvx elate --json run scenario.json
```

TTY sessions need only tmux. Export a UTF-8 locale (`LANG=C.UTF-8`) if
steps type non-ASCII text. On failure the `--json` output embeds the
failing step's state snapshot; `--keep-on-failure` plus
`elate -s NAME screenshot` captures more before teardown.
