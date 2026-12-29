# Changelog

## Unreleased

Feedback from an agent that tested an Emacs fork for a day.

- **`keys` that end at a prompt fail and cancel the prompt**, and the error
  names it. Emacs answers an open prompt when a keyboard macro ends, so
  `keys 'C-x k'` killed the buffer and reported success. Send the answer too
  (`C-x k RET`), or use `--events` to leave the prompt open. The same holds for
  `mouse`, for the MCP tools `elate_keys` and `elate_mouse`, and for scenario
  steps.
- **`popups`, `state` and a GUI `--then screen` return the text that Emacs
  displays**: with overlay strings, such as vertico's candidates, and `display`
  strings, without invisible text. A GUI `--then screen` includes child frames
  and the active minibuffer.
- **The selected completion candidate** of vertico or `*Completions*` is in
  `state` as `minibuffer.completions.selected`, and in the `prompt` of
  `--then`. Record `state` snapshots taken at such a prompt again.
- **`popups` reports where a child frame is**: `frame` has its parent, position,
  size, columns and lines.
- **`--emacs` accepts a macOS app bundle**, and elate finds the `emacsclient`
  that a self-contained `Emacs.app` has in `Contents/MacOS/bin`.
- **`elate screenshot` of a GUI session saves into the session's `log`
  directory** by default, as the MCP tool does; `purge` deletes it. `-o FILE`
  chooses another place.
- **`elate list` only counts cleanly stopped sessions**, as `stopped` in the
  JSON output. `--status all` lists them, and so do `--older-than` and a
  session name. The MCP tool `elate_list` has `status` too.
- SESSIONS.md shows how to load a real configuration with its own
  `user-emacs-directory`, and how to keep it from writing into the real one.
- **`screenshot --at --after` begins the form on time in an idle Emacs.**
  macOS can wake an idle background app about 100 ms late, which elate
  reported as "Emacs was busy". The same holds for the MCP tool
  `elate_screenshot`.
- **`interrupt` and `debug abort` restore `debug-on-quit`.** SIGUSR2, which
  `interrupt` sends to GUI sessions and to terminal sessions that `C-g`
  cannot unblock, turns it on, and Emacs leaves it on: every later `C-g` at a
  prompt would open the debugger. The same holds for the MCP tools
  `elate_interrupt` and `elate_debug`.
- **`wait idle` waits for commands that `send-events` runs right after a focus
  event**, as in `send-events focus-in mouse-1`. Emacs's idle clock runs on
  through a focus event, so `wait idle` returned while the command was still
  running, and idle timers did not start over after it. The same holds for
  `elate_send_events` and `elate_wait`, and for scenario steps.
- **`focus in|out` and focus events in `send-events` wait for a running
  command.** Emacs takes a focus event that arrives while a command runs for
  an undefined key, so it was lost, as in `send-events key:<f9> focus-in` with
  a slow command on `<f9>`. If the command takes longer than `--timeout`, the
  call fails. The same holds for `elate_focus` and `elate_send_events`, and
  for scenario steps.

## 0.18.0

Feedback round from agents that used elate every day on an Emacs build, a
terminal emulator and other packages: starts and scenario runs that hung or
failed without saying why, display bugs that needed hand-written checks, and
too many calls to act and then look.

Fixes from testing a macOS (NS) Emacs build with GUI sessions.

- **macOS's "reopen windows" dialog does not block GUI starts.** macOS asks
  the question after a crash of any app with the same bundle id, and Emacs
  waits in it before it reads its init file, so `start` timed out.
- **Extra top-level frames are titled `elate:<session>` when they are
  created**, so a window-manager rule matching the title catches them. A
  `name` or `title` passed to `make-frame` wins, and `frame-title-format`
  applies from the next redisplay on.
- **`visibility_warning`** in the `start` and `info` results (MCP
  `elate_start`, `elate_info`) says when nothing the GUI frame draws reaches
  a screen: a hidden workspace, another Space, an iconified frame, a locked
  Mac. `info` reports `screen.visible` and `screen.on_screen`, the fraction
  of the frame that lies on a monitor.
- **`minimal` and `clean-install` sessions start with an Emacs whose
  `.el.gz` files are newer than their `.elc`**, such as an Emacs.app copied
  without its timestamps; startup failed with "Recursive load".
- **A GUI Emacs that dies during startup is reported with its signal or
  exit status**, and with the path of the crash report if macOS wrote one.
  For a SIGKILL that may come from an invalid code signature, the error says
  how to repair the binary.
- `signal` names the right signal for macOS crash reports outside the
  SIGNAL namespace, e.g. `SIGKILL (Code Signature Invalid)`.
- `session.json` is replaced in one step, so a command that reads it while
  another one writes it no longer fails with "corrupt session registry".

Starts that hang, stale display, and CPU time, from testing Emacs and
Ghostel with GUI sessions.

- **An Emacs that cannot compile native code no longer hangs at startup.**
  elate advises a few C functions, which needs the compiler; the debugger
  that opened when it failed was out of reach. `start` reports the compiler's
  message as `init_error`, and the session works.
- **A start that times out says what Emacs is doing**: in the Lisp debugger,
  a native dialog or a minibuffer prompt, with the main thread's native
  stack. An error while elate sets up its own socket ends the start at once.
- **`run`, `matrix` and `start` exit with 2 when they are rejected before any
  Emacs is launched** (an unknown template variable, a missing file, a
  malformed step, options that do not fit, no such Emacs) instead of 1, which
  means that something failed. The JSON error stays on stdout.
- A GUI start that fails also stops an Emacs whose launcher script did not
  `exec` it.
- **`redraw-check`** (MCP `elate_redraw_check`, `{"assert": {"redraw":
  true}}`) compares a GUI frame with a full redraw of it and reports stale
  or late display with its bounding box. It uses `gpu-capture-frame` where
  Emacs has it, which also works off screen and on a locked Mac.
- **`cpu --secs N`** (MCP `elate_cpu`): the CPU time of Emacs and its child
  processes while the session is left alone.
- **`profile native`** (macOS): inclusive time per C function on the main
  thread.
- On Linux, `ps` no longer leaves out Emacs, or a process started right
  after it, when the system reports its start time a second early.
- The docs no longer claim that a session has no network; SESSIONS.md says
  what a real config can reach.

The clipboard and short effects, from more GUI tests on macOS.

- **Kill and yank in a GUI session leave the user's clipboard alone.** Every
  kill replaced what the user had copied, and a yank could insert it.
  Sessions start with `select-enable-clipboard` nil; a test that needs the
  real clipboard sets it to t with `--eval` or in its init file.
- **`screenshot --at MS,MS,... [--after FORM]`** (MCP `at`, `after`) takes
  pictures at these times after Emacs begins to evaluate the form, for
  effects too short for a single screenshot. Each picture says when it was
  really taken, which on macOS can be late if they are close together.
- A `screencapture` that hangs is reported as an error, not a traceback.

Scenario runs that fail faster and say why, from about 1,250 calls of agents
working on other packages.

- **`--on-failure stop|next-group|continue`** for `run` and `matrix` (MCP
  `on_failure`; `"on_failure"` in `"defaults"`): `next-group` skips the rest
  of a failed group, so every group gets a verdict without waiting out the
  steps that needed the failed one. `--keep-going` means `continue`, and
  `matrix` has it too.
- **`"role": "setup"` and `"role": "cleanup"`** next to a `"group"`: a
  failed setup ends the run in every mode, a cleanup group runs even after
  the run was ended.
- **A stuck Emacs no longer costs every remaining step its timeout.** elate
  samples it, interrupts it once, and ends the run if it still does not
  answer. The run also ends at once when Emacs died or `emacsclient` is gone;
  a wait for a session without `emacsclient` fails immediately.
- **Failed steps show** the predicate of `wait until`, their comment and
  group, and which part of an `(and …)` was nil; `run` prints the last screen
  lines of the first failure. A failed run writes `result.json` with the
  state and the whole screen of each failed step to its sandbox.
- **`matrix` reports the verdict of each group** in its human, JSON, and
  JUnit output. JUnit has a testcase per group of each combo (`classname` is
  the combo) for scenarios with groups, so names and counts change there. A
  run whose startup code failed has a failing testcase instead of none.
- **`interrupt` gets a TTY Emacs out of a stuck timer**, which C-g cannot
  quit, and out of the "Auto-save?" prompt that a second C-g opens there. It
  reports with `recovered` whether Emacs answers afterwards, and with
  `in_debugger` whether it sits in the Lisp debugger.
- A live Emacs whose socket takes no more calls is reported as busy, not as
  "Connection refused".
- `screen_tail` leaves out blank lines.

Fewer calls to act and look, and errors that name the next step.

- **`keys`, `type`, and `mouse` take `--then state|screen|buffer[=NAME]`**
  (MCP `then`): wait until Emacs has handled the input, then return the
  selected buffer and point, the windows, the prompt, and the echo area, plus
  the screen or a buffer's text.
- Every timeout of a session whose Emacs is stuck names `interrupt` as the
  way out, not only that of `eval`; `keys C-g` no longer suggests `--events`.
- **The basics are in the CLI's output**, for agents that never load the
  skill: `elate --help` and `elate start --help` begin with them, and the
  result of `start` has them as `next`, with the session's name filled in.
- `list` entries have `alive`, like `info`, and `list --names` prints one
  name per line.
- `screen` is an alias of `screenshot`; `snap` without an action points to
  `screenshot`; `--field`, `--json`, and `--human` after the subcommand get an
  error that shows where they go.

## 0.17.0

Feedback round from an agent that drove elate through a 55-run scenario
× variant GUI matrix while building a browser-in-a-buffer package:
daemons that outlived a stopped session, a failing init that still
reported success, another agent's live sessions shown as leftovers,
elisp escaped inside JSON strings, the same setup copied into every
scenario, a shell loop instead of a matrix, context menus that blocked
the session, colors that could only be eyeballed, and 55 windows opening
on the user's desktop. Each round was reviewed by a separate agent, and
the skill was reorganized around a situation → feature map so the new
features are found.

### Safety and teardown

- **`elate ps NAME`** (MCP `elate_ps`) lists a session's process tree:
  Emacs, its descendants, and every process carrying the session's
  environment marker — so a daemonized server or a survivor of a crashed
  Emacs shows up as `detached`. `info` carries the same list as
  `processes`. Only processes started after the session count.
- **`stop` kills what outlives Emacs** — the tree snapshotted before
  Emacs exits plus anything still marked — and reports it under
  `killed: [{pid, command}]`. Previously a subprocess in its own process
  group (every `make-process` child) survived a GUI stop. On macOS the
  environment of SIP-protected system binaries is unreadable, so a
  daemonized `/bin` tool is found only while its parent chain leads to
  Emacs.
- **`start` exits 1 when startup code signals** (`init_error` in the
  payload, `ok: false`); the session stays up for inspection.
  `--allow-init-error` (MCP `allow_init_error`) restores the old
  warn-and-continue behavior.
- Relative `--eval-file`, `--profile` paths and `--home-seed` resolve
  against the caller's working directory; a relative `--eval-file` used
  to fail inside Emacs, whose `load` searches `load-path`.
- Sessions record the agent process that started them
  (`$ELATE_AGENT_PID`, Claude Code's `$CLAUDE_PID`, or the MCP server's
  harness). `list` and `info` report `creator_state` (`self`, `other`,
  `gone`, `unknown`); the plugin's session-start hook lists sessions of
  another live agent as in use — "do not stop" — instead of as leftovers.
- **Default owner**: `--owner` defaults to `$ELATE_OWNER`, else
  `claude-<session id prefix>` under Claude Code; `list`/`stop`/`purge
  --mine` select by it.
- `run`/`matrix` stop their throwaway session on SIGTERM and SIGHUP as on
  Ctrl-C (exit 128+signal; an ignored SIGHUP, as under `nohup`, stays
  ignored), and a start interrupted mid-boot kills the half-started
  Emacs.
- Stopped sandboxes older than 7 days are purged by the opportunistic
  sweep (`$ELATE_PURGE_AFTER`, e.g. `12h`; `0` disables), at most 50 per
  sweep. Crashed (`dead`) sessions are kept for their post-mortem.
- The outdated-skill notice prints at most once a day per distinct
  notice.

### Scenarios and matrices

- **`matrix` takes several scenario files** — a scenario axis, each
  crossed with its own variants and only the `--param` axes it
  references — and no longer requires `--emacs` (each scenario then runs
  on its own session `emacs`). The summary lists every failing step under
  a failure, the skip reason, the kept sandbox (`log:`), and totals with
  wall time; results carry `status`, `failed_steps`, `session_dir`, and a
  `totals` block. `--format junit` writes a testsuite per scenario.
- **`--jobs N`** (`-j`) runs matrix combos in parallel; combos that open a
  window on the user's display stay serial unless `--parallel-gui`, and
  `--update-snapshots` runs serially. An interrupt stops every session
  the matrix started and cancels the rest; a `wait` whose session is
  stopped under it now fails at once instead of polling to its timeout.
- Matrix results' `axes` carry every axis of the run (`scenario` with
  several files, `variant`, each `--param`), `null` where a combo's
  scenario does not use one.
- **`requires` → SKIP**: a top-level or per-variant `"requires"` block
  (`env`, `executable`, `command`) is checked before anything boots; an
  unmet one makes the run `status: "skip"` with a `skip_reason`, exit 0.
- **`--retries N` → FLAKY** (`run`, `matrix`, MCP `retries`): a failing
  scenario reruns in fresh sessions; one that then passes is `flaky`, with
  every attempt under `attempts` and failed attempts' sandboxes kept.
- **`--timeout-scale F`** (`$ELATE_TIMEOUT_SCALE`, project
  `timeout_scale`, MCP `timeout_scale`) multiplies every step and wait
  timeout.
- **Step templates**: `"templates"` defines parameterized step groups,
  `{"use": NAME, "with": {...}}` expands one, `"include"` reads templates
  from shared files.
- **Project config** `.elate.json` (nearest at or above the scenario; the
  search stops at a `.git` root, at `$HOME`, and at directories other
  users can write to, and ignores configs owned by someone else): shared
  `session`, `defaults`, `requires`, `timeout_scale`, `include`,
  `templates`; `--no-config` or `$ELATE_NO_PROJECT_CONFIG` ignores it.
- `"defaults"` takes `keys_delivery` and `mouse_delivery`.
- `run -` reads the scenario from stdin — with `-s NAME`, a one-call batch
  of steps against a live session.
- **S-expression scenarios (`.eld`)**: a scenario (or an include) may be
  one plist read by Emacs, with forms written as Lisp and kept as their
  source text; `run`, `matrix`, `run -`, and MCP `elate_run_script`
  accept it. **`elate convert`** rewrites a scenario between JSON and
  `.eld`; `export-script -o FILE.eld` (or `--eld`) exports to `.eld`.

### GUI and visuals

- **Native popup menus and dialogs on GUI frames are scriptable**:
  `x-popup-menu`/`x-popup-dialog`, the stock mouse menus Emacs pops from
  C (`context-menu-mode`, `C-down-mouse-3`), and mouse-invoked
  `yes-or-no-p`/`message-box` dialogs are intercepted; `elate menu` (MCP
  `elate_menu`, scenario `{"menu": "choose", "item": ...}`) shows,
  chooses from, or dismisses them, and the caller gets what the real menu
  would have returned. `popups` lists a pending one. A menu opened during
  an elate request (macro-delivered keys, eval) fails at once instead of
  blocking.
- **Region and window screenshots**: `screenshot --region X,Y,W,H`,
  `--window [BUFFER]`, `--points`; every GUI screenshot reports `scale`
  and `units`. **`elate pixel X Y`** (MCP `elate_pixel`) reads a color,
  converted from the display's color profile to sRGB.
- Scenarios: `assert pixel` with a tolerance, crop options on
  `screenshot` steps, and image snapshots with `region`/`window`,
  `tolerance` and `max_diff`; a mismatch writes a `.diff.png`. PNG
  goldens compare by pixels, not bytes. These need the new
  `elate[image]` extra (Pillow).
- **`start --monitor NAME|INDEX --position X,Y`** (MCP `monitor`,
  `position`; scenario session keys) open a GUI frame on a chosen monitor
  and spot; `--background` / `$ELATE_GUI_BACKGROUND` hands the focus back
  after boot (macOS). `info` reports `screen`: monitor, scale factor,
  position, all monitors.
- Docs state what injected focus does and does not change.
- **`pointer warp` to a target on no display** (a frame a tiling window
  manager parked off-screen) fails at once with an error naming the
  off-screen frame, instead of a warp the window system clamps.

### Agent Skill

- **SKILL.md is the core plus a map**: the loop, the traps that bite
  first, and a "Find the right tool" table from situations to features and
  the topic file that covers each. Details live in new topic files
  `INPUT.md` (key delivery, mouse, `send-process`, focus, recovery),
  `INSPECT.md` (waits, eval, JSON output, rendering checks, `trace`,
  tests), `GUI.md` (capture, placement, region/pixel checks, native menus,
  drag-and-drop), and `SESSIONS.md` (startup, sandboxes, several agents),
  next to `SCRIPTING.md`, `RECIPES.md`, and `REFERENCE.md`. AGENTS.md and
  the `emacs-tester` agent point at the same files.

## 0.16.0

Mouse and display-geometry round, from agents regression-testing a
terminal emulator's mouse handling with elate 0.15.0: drags that never
moved, window parts that could not be targeted, clicks pinned to a
row's top edge, a row-height loop every check started with, a stale
restore file in every A/B comparison, and a `*Warnings*` split that
went unnoticed for two tasks. Each round was adversarially reviewed;
that review surfaced the `event-kind` dispatch bug below.

- **Drags now move**: `mouse drag --steps N` (MCP `steps`, scenario
  `steps`) emits N `mouse-movement` events spread along the path between
  the down and the drag event — so transient drag maps and
  `mouse-drag-track` motion handlers run on the real dispatch path
  instead of being called by hand. `send-events` gains `mouse-movement`
  and `drag-mouse-N` tokens for scripting a drag path explicitly (the
  drag event starts at the batch's latest down-mouse location).
- **Mouse targets beyond buffer text**: `mouse --area header-line|
  tab-line|left-fringe|right-fringe|left-margin|right-margin|outside`
  (`--mode-line` stays as the alias of `--area mode-line`; MCP/scenario
  `part`) on click, double, drag and wheel, and `--to-area` /
  `--to-buffer` for a drag end in another window part or window --
  including a frame posn off every window (`outside`), what a drag that
  leaves the frame reports. Pixel control: `--dx`/`--dy` offset the
  resolved point (e.g. the bottom of a tall row), `--x`/`--y` give raw
  pixels relative to the window's text area; both have `--to-` twins.
  Results now carry the resolved posn (`buffer`, `area`, `pos`, frame
  pixel `x`/`y`) and, for drags, the same under `to`. An unbound key at
  the target (Emacs rings the bell, aborting the macro) is reported with
  the target instead of "Keyboard macro terminated by a command ringing
  the bell".
- **`lines`** (CLI, MCP `elate_lines`): per-screen-line display geometry
  of a window — for each visible row its buffer start/end (a wrapped
  buffer line yields several rows), buffer line number, y and visible
  height relative to the text area, hidden pixels at the top/bottom and
  a partial flag; plus window-start/end, vscroll, hscroll, text-area
  size and frame edges, cell size and tab/header/mode line heights.
  Cells on a TTY. Replaces the `window-line-height` loop every
  row-height check used to start with, and feeds `mouse --y`/`--dy`.
- **`eval --file F --defun NAME [--rev REV]`** (MCP `defun`/`rev`):
  evaluate one top-level definition from a file — the last `(def...
  NAME` form, as under `load`, read by the Lisp reader and run under the file's
  lexical-binding cookie, nothing else loading — optionally as it is at
  a git revision (`git show REV:F`); rerun without `--rev` to restore
  the working-tree version. `--rev` alone evaluates the whole file at
  that revision. The old-vs-new comparison every A/B check hand-rolled
  with `git show | extract | load`, without the stale restore file.
- **`state` names layout changes**: `windows-appeared` lists buffers
  newly shown in a window since the previous `state` call (a `*Warnings*`
  split from a stray warning, a popup, a `*Backtrace*`) and `alerts`
  lists visible `*Warnings*`/`*Backtrace*` windows as long as they are
  up; both in full snapshots and (when non-empty) in `--since` deltas,
  and called out in the human output.
- **`stop --purge`** (MCP `elate_stop` `purge`): stop and delete the
  sandbox in one call, also with the bulk selectors.
- **Mode-line clicks dispatch like real ones** (fix): a sandbox Emacs that
  never saw a real click lacks the `event-kind` property on the mouse
  symbols, and `read-key-sequence` keys both the `mode-line` prefix
  expansion and the switch to the clicked buffer's keymaps on it. Every
  synthesized click used to dispatch as a plain `mouse-N` looked up in the
  selected buffer; the agent now seeds the property, so `[mode-line
  mouse-1]` bindings fire and `--buffer` clicks use that buffer's keymaps.
  Visible change: a mode-line click runs the construct's own map at that
  column (buffer name, coding system); the filler columns select the
  window as before. The down event is now sent for mode-line clicks too.

- **`purge --stopped-older-than` works standalone**: the age bound is now
  a selector in its own right — `elate purge --stopped-older-than 1h`
  sweeps every session inert at least that long, exactly the command the
  `elate list` inert-sessions hint suggests (previously it required
  `--all` alongside and the hinted form was rejected). Same for `prune`
  and MCP `elate_purge`'s `stopped_older_than`.

## 0.15.0

Fixes and features from a live GUI/XDND test session's feedback:
observability must not perturb what it observes, a session stuck in the
Lisp debugger must be visible and recoverable instead of silently eating
the test, and the window-system layer below the command loop — real
pointer position, real drag-and-drop — is now drivable first-class
instead of via hand-rolled X clients.

- **`dnd drop`** (CLI + MCP `elate_dnd`, scenario verb `dnd`): synthesize
  a real XDND drag-and-drop onto a buffer. An external X client (the new
  `elate[dnd]` extra, python-xlib) speaks the full protocol — timestamp
  harvest, `XdndSelection` ownership, Enter/Position/Status/Drop,
  selection conversion, Finished — so the drop travels Emacs's C-level
  event dispatch, `special-event-map`, and x-dnd.el exactly like a user
  drag; the layer every terminal/dired/image/org-attach package needs
  tested and previously each author re-implemented by hand (~180 lines
  of protocol code in the field). Targets mirror `mouse` (buffer/line/
  col, or root-absolute pixels); `--hover` asserts drag feedback without
  dropping; a refused drop is data (`status: "rejected"`, exit 0). A
  drop handler that errors is reported, not hidden: Emacs catches
  handler errors and clears XdndFinished's success bit
  (`finished-success: false`, error text in `messages`), and results
  carry `in-debugger` for handlers that park the Lisp debugger instead
  (a missing `XdndFinished` then comes back as a normal result naming
  that finding). X11 GUI sessions only (`--ui gui --headless` on Linux
  is the CI path).

- **`pointer warp|query`** (CLI + MCP `elate_pointer`): move and read
  the REAL window-system pointer. `mouse` synthesizes events through the
  command loop, which is exactly the layer drag-and-drop bypasses:
  `XdndDrop` carries no coordinates, Emacs reads the live pointer at
  drop time — in the field this attributed a drop to whatever window
  the pointer happened to sit over, producing a false negative. Warp
  targets root-absolute pixels or a buffer location (landing mid-glyph);
  both actions reply with the position resolved back to buffer/line/col,
  and a warp the window system ignored (macOS declines targets on
  displays at negative global coordinates; a human moving the physical
  mouse overrides warps) errors instead of reporting the stale position
  as success.

- **`window-info`** (CLI + MCP `elate_window_info`): the window-system
  numbers an external client needs, as real JSON — `outer-window-id` /
  `window-id` as **ints** (`frame-parameter` prints X11 ids as decimal
  strings), frame outer/native edges, per-window absolute pixel edges,
  and the char cell size for line/col-to-pixel math. Replaces a
  frame-parameter + `window-absolute-pixel-edges` + root-tree-walk eval
  scavenger hunt; TTY frames report character cells.

- **Structured `trace read` records**: alongside the raw
  `*trace-output*` text, `read` now returns `records` — `{fn, depth,
  args, ret, error}` per call, captured structurally at trace time
  (never parsed from the text), values clipped per-field, bounded ring,
  drained on read like the text. Asserting on a traced call no longer
  means regexing `N -> (fn args)` lines. Layout-neutrality is
  preserved: capture is advice-only and touches no buffer or window.

The correctness round from the same feedback:

- **`trace on` no longer touches the window layout**: functions are
  traced via `trace-function-background`, so `*trace-output*` is never
  displayed. Popping it split the frame and could redirect
  window-sensitive behavior under test (popups, dnd, terminals) at the
  instrumented moment.

- **`eval --file PATH` / `eval --file -`** (and MCP `elate_eval`'s
  `file` param): evaluate a file of forms — or stdin — in a *running*
  session, verbatim. Ends the shell-quoting surgery (`#'fn`, `'sym`,
  embedded `'`) that argv single-quoting forced on quote-heavy
  snippets; multiple forms behave like the positional argument's
  `(progn ...)`.

- **The Lisp debugger is now first-class state**: `state` (full *and*
  delta), the idle probe, and `info` report `recursion-depth` and
  `in-debugger` — a session parked in the debugger answers the semantic
  channel and previously looked healthy and idle while every key and
  eval landed inside the recursive edit. `wait idle` now fails
  immediately there (instead of succeeding or burning its timeout),
  naming the recovery.

- **New `debug` command** (CLI + MCP `elate_debug`): `debug show`
  returns the `*Backtrace*` text and depth; `debug abort` throws back
  to top level — scheduled from the agent so the reply survives — and
  confirms the depth actually reached. The debugger's saved window
  configuration is restored on exit; the session and its state survive.

- **`interrupt` no longer kills GUI sessions**: SIGINT terminates a
  GUI-only Emacs (no tty frame = quit request, not C-g), which made the
  documented default fatal. The GUI default is now `--signal auto`:
  SIGUSR2 breaks the running code into the debugger (works even in a
  tight elisp loop), then unwinds to top level once the channel
  answers, reporting `recovered`/`depth_after`. `--signal usr2` parks
  in the debugger for `debug show`; `--signal int` remains as an
  explicitly-documented shutdown.

- **`start --require FEATURE`** (repeatable; scenario session key
  `require`, MCP `requires`): `(require 'FEATURE)` after `--load` wires
  load-path — folds away the ubiquitous follow-up eval.

- Papercuts: `--json`/`--human` alongside `--field`/`--raw` warns and
  proceeds instead of erroring; `start` no longer reports `orphans`
  (startup-transient GTK/dbus helpers made it noise — `info`/`list`
  still track real leaks); the `state` JSON shape — notably that
  `windows` is a nested split tree, not a flat list — is documented in
  `state --help` and the skill reference.

## 0.14.0

The update story: installed skill copies and the CLI can no longer drift
apart silently — staleness is detected in both directions, one command
fixes it, and new installs default to the project so the skill only loads
where Emacs work actually happens.

- **`elate install` is project-local by default** (`--global` for
  user-wide): the skill lands in the current project's skills dirs (e.g.
  `.claude/skills/`), so "drive Emacs" guidance stops leaking into every
  unrelated project's agent context. Guard rails: running from `$HOME`
  installs user-global with a notice (project dirs half-collide with
  global ones there), a directory without any project marker (`.git`,
  `.claude`, `AGENTS.md`, …) warns but proceeds. Install also preflights
  `emacs`/`emacsclient`/`tmux` on PATH and warns (non-fatally) about
  what's missing.

- **Skill content version + staleness notice**: `SKILL.md` now carries a
  `version:` stamp that bumps only when skill content actually changes
  (a checked-in hash record enforces the bump). `elate start` compares
  the bundled skill against every installed copy (global dirs plus
  project dirs walking up from cwd) and prints a one-line stderr notice
  per direction: an outdated copy says "rerun `elate install`", a copy
  *newer* than the CLI (a cloned repo ahead of a cached `uvx` elate)
  names the exact upgrade command for how elate was installed.

- **`elate update`**: upgrades elate via whatever installed it (Homebrew,
  uvx, `uv tool`, pipx, pip — detected from `sys.prefix`; the pip
  fallback runs through the current interpreter so it cannot target a
  different environment), then reruns `elate install` for every copy it
  finds — global dirs plus the project dirs above cwd — naming each
  copy's harness explicitly, so a harness no longer auto-detected still
  gets its copy refreshed. Symlinked skill dirs are left alone (they
  track a checkout, not a copy). For `uvx`, upgrade and refresh collapse
  into `uvx --refresh elate install`. Prints the plan first; `--dry-run`
  stops there, `--yes` skips the confirmation (and is required when
  stdin is not a terminal). Afterwards it reports what the upgrade
  cannot reach: running sessions keep the old in-Emacs agent until
  restarted, and a registered MCP client needs a restart.

Friction fixes from driving fleets of concurrent agents: input can no
longer silently target the wrong process, any elisp predicate is now a
first-class wait, and sessions carry an owner tag, a private scratch dir,
and an opt-in idle TTL that reaps what a crashed agent leaks.

- **`send-process` never silently picks a process** (`--process NAME`, MCP
  `process`): a buffer with zero or several live processes is now a loud
  error naming the candidates instead of `get-buffer-process`'s silent
  first pick — the worst agent failure mode is input that looks delivered
  and goes nowhere. `--process` targets a process by name (with `--buffer`
  it must belong to that buffer, catching typos), and the result echoes the
  chosen process's name and command line so a wrong write path is visible.
  The error and docs both point at the remaining hole: a package that
  writes through its own raw fd has *no* process as its write path — call
  its send function via `eval`.

- **`wait until '<elisp-pred>'`** (scenario `{"wait": "until", "pred":
  ...}`, MCP `elate_wait(condition="until", pred=...)`): the
  generalization of the fixed waiters — poll any elisp predicate until
  non-nil (a mode change, a marker position, process state) and return its
  value, replacing hand-written eval-poll loops. An elisp error from the
  predicate fails the wait immediately (a typo must not hide until the
  deadline); wrap the form in `ignore-errors` when an error means "not
  yet". `--buffer` evaluates the predicate in a named buffer.

- **Per-session private scratch directory** (`elate path`, `elate_path`,
  `$ELATE_SCRATCH`/`$ELATE_SESSION`): every sandbox now carries a
  `scratch/` dir — the canonical collision-free home for an agent's setup
  files and artifacts (concurrent agents sharing one system scratchpad
  overwrite each other). `elate -s NAME path` prints the bare path
  (`--kind dir/home/log` for the other sandbox paths; lazily created for
  sandboxes from older versions), in-Emacs code reads `$ELATE_SCRATCH`,
  and `info` reports it as `scratch_dir`. The env vars are reserved like
  the HOME/XDG isolation vars.

- **Owner tags and bulk selectors** (`start --owner`, `list/stop/purge
  --owner`, `stop --glob/--name-prefix`): tag sessions with the agent that
  started them and manage only your own. `stop` gains the same bulk
  selectors `purge` already had; `list` grows an OWNER column (only when
  some session carries a tag) and an `--owner` filter.

- **Opt-in idle TTL with opportunistic reaping** (`start --ttl DUR`): a
  session idle past its TTL — no commands, by transcript mtime; inert
  sessions by their stop time — is stopped *and* purged by a throttled
  sweep that any later elate command (CLI or MCP) runs, so sessions leaked
  by a crashed agent clean themselves up. Only TTL'd sessions are ever
  swept, the session a command targets is exempt, `list` shows the
  remaining time (`ttl: 12m left`), and reaping is reported on stderr.

- **`eval --json-result` / `--raw` / global `--field` — no more
  string-surgery on printed sexps** (MCP `elate_eval(json_result=...)`):
  the envelope was JSON but eval's `value` was a *printed elisp sexp in a
  string*, so agents bolted `python3 -c` parsers onto nearly every probe.
  `--json-result` serializes the value to real JSON inside the session:
  `nil` → `null` (documented rule for elisp's nil/false/empty-list
  ambiguity), `t` → `true`, symbols → names, keyword plists / alists /
  hash tables → objects, other lists and vectors → arrays; a value with
  no faithful JSON shape (buffers, markers, circular structures,
  non-finite floats) falls back to the printed string, flagged by the new
  `value-encoding` field (`"json"`/`"printed"`) — a lossy partial
  conversion is never produced. `eval --raw` prints just the value with
  no envelope, and the global `--field NAME` prints any one result field
  bare (strings unquoted, booleans `true`/`false`, structures as compact
  JSON; unknown field = exit 2 naming the available ones) — with either,
  a failed command prints nothing to stdout, so `$(…)` shell tests
  compare against emptiness, not an error blob. A typical probe drops
  from three process invocations (elate → python → test) to one. (The
  other half of the request already existed: `eval` exits 1 on elisp
  error and `wait` exits 3 on timeout, and JSON output is single-line —
  now promoted in the docs.)

- **Docs**: `trace on/read/off` (shipped in 0.6, invisible in the skill)
  is now in SKILL.md and RECIPES.md as the replacement for hand-rolled
  advice spies; the focus-injection story (`focus`, `send-events`,
  `--set-focus-state`) is promoted into the key-delivery section.

## 0.12.0

One scenario file, one command, out pops the grid: named **variants** make
co-varying bindings a first-class matrix axis, and a known break can be
scoped to exactly the variant where it happens.

- **Variants — named sets of co-varying bindings** (scenario `"variants"`
  block, `run --variant NAME`, `matrix --variant n1,n2`, MCP
  `elate_run_script(variant=...)`): independent `--param` axes cross every
  value with every other, which cannot express "this shell needs its
  interpreter *and* its echo alias *and* its setup snippet to change as one
  unit". A `"variants"` block declares named binding sets; `matrix` runs
  every declared variant by default (crossed with the Emacs axis and any
  `--param` axes; the combo `axes` carry `"variant"`, snapshot stems get
  `+variant-<name>`), and `run --variant` picks one. Precedence per
  variable: `params` default < variant binding < `--set`. `{{variant}}`
  implicitly binds the active name; the name `variant` is reserved. Unknown
  names, never-referenced variant bindings, and `--param` axes colliding
  with a variant-bound variable are all loud errors before anything boots.

- **Conditional xfail — a known break scoped to a variant** (step-level
  `"xfail": {"nu": "reedline has no C-_"}`): the boolean `"xfail"` marks a
  step expected-to-fail *everywhere*; the new map form scopes it to the
  named variant(s), with the reason kept next to the check instead of at
  the call site. Under a matching variant a failure reports `xfail`
  (non-gating) and an unexpected pass reports `xpass` (gating); under any
  other variant — or none — the step gates normally. A map key naming an
  undeclared variant is a loud error. New `examples/shell-variants.json`
  shows variants + conditional xfail end to end.

- **`run`/`matrix --set-file NAME=PATH`**: bind a `{{NAME}}` template
  variable to a file's contents verbatim (exactly one trailing newline
  stripped) — multi-line, quote-heavy values like shell setup snippets
  without fighting shell quoting. On `matrix` the binding is a constant
  across every combo, not an axis. Binding a NAME with both `--set` and
  `--set-file`, repeating a `--set-file` NAME, or colliding with a
  `--param` axis are loud errors. (MCP `elate_run_script` needs no
  equivalent: its `params` object carries multi-line values directly.)

- **Auto-kept failed runs are named after the scenario**: a failing `run`
  keeps its sandbox as `run-<scenario>-<hex>` (e.g. `run-my-scen-3fa2c1`)
  instead of an opaque `run-<hex>`, so the post-mortem in a pile of
  sandboxes is findable and `purge --glob 'run-my-scen-*'` sweeps one
  campaign. Names stay inside the reserved `run-*` namespace (`purge
  --glob 'run-*'` still sweeps everything), and the scenario part shrinks
  or drops automatically when a deep `$ELATE_HOME` would push the Emacs
  server socket path past the OS limit.

## 0.11.0

A scenario run can now report *what does not work* — every check, not just the
first to break — and one scenario file can drive a matrix of shells, configs,
and Emacs versions.

- **Continue-on-failure & optional steps** (`run --keep-going`, step
  `"optional": true`): `--keep-going` runs every step even after a failure (a
  failed run still exits non-zero), so a matrix surfaces every check, not just
  the first. An `"optional"` step may fail without failing or stopping the run.
  A pure-comment step is now a `comment` annotation, not a `skipped` step, so it
  no longer inflates the counts.

- **Known failures — xfail / xpass** (`"expect": "fail"`, a.k.a. `"xfail":
  true`, + optional `"reason"`): a step you know is broken is reported `xfail`
  (non-gating), so you flag it instead of deleting the check to stay green. If it
  unexpectedly passes it becomes `xpass` and fails the run — telling you to drop
  the stale marker.

- **Named groups** (a `{"group": "dw"}` marker or a `"group"` key on a step): a
  run reports one verdict per group (`dw: PASS · u: XFAIL · cc: FAIL`) instead of
  bare step indices, and groups map 1:1 to JUnit test-cases.

- **Machine-readable output** (`run --format {json,human,junit,tap}`): emit a
  JUnit XML testsuite or a TAP 13 stream for CI, alongside the default human
  summary and full JSON.

- **Parameter templating & matrix** (`{{var}}`, a top-level `params` block, `run
  --set NAME=VALUE`, `matrix --param NAME=v1,v2`): fill `{{var}}` holes from a
  scenario default or the CLI, and cross the Emacs-binary axis with any
  parameter axes — one scenario, N shells × M Emacs versions, aggregated into a
  grid that exits 0 only when every combo passes (xfail honored).

- **Scenario `defaults`** (top-level `{"defaults": {"timeout": 8, "min_idle":
  0.3}}`): set per-verb fallbacks once instead of repeating them on every step.

- **Session-config parity for scenarios**: the `session` block now accepts
  `eval_file`, `profile`, and `home_seed` (like `elate start`), plus a new `env`
  (extra process environment variables, e.g. `{"SHELL": "/bin/zsh"}`), also
  exposed as `start --env` and on MCP. `env` cannot override the sandbox
  HOME/XDG_* isolation, and each key must be a POSIX variable name.

- **`eval` runs in the buffer you see** (`eval --buffer`, and the new default):
  an `eval` / assert-`eval` now runs in the selected window's buffer instead of
  an arbitrary RPC-time one, so `current-buffer` / point / line read what is on
  screen; `--buffer NAME` targets another buffer.

- **Assert comparison/regex operators**: a `state` matcher value may be an
  operator object — `{">": n}` / `{">=":}` / `{"<":}` / `{"<=":}` / `{"!=":}` /
  `{"equals":}` / `{"matches": "regexp"}` — not only a bare equality check.

- **Lifecycle ergonomics**: a successful `run` purges its throwaway sandbox by
  default (`--no-purge` to keep; failed runs are always kept for post-mortem);
  `run --keep` names the kept session from the scenario `"name"` (or `--name`);
  `purge`/`prune` gain `--glob 'run-*'` and `--name-prefix` bulk selectors.

- **Robust TTY failure snapshots**: a failed step's `screen_tail` no longer
  comes back empty when the capture lands mid-redraw (retry + scrollback
  fallback); the fix also covers wait-timeout snapshots.

- **`export-script --clean`**: prune transient temp-path references (a recorded
  `(setenv "HOME" "/tmp/…")` / `(load "/tmp/…")`) so an export replays on another
  machine; transient session `load`/`eval` are dropped (and named in the header
  comment) and a transient `eval` step is marked `skip`.

## 0.10.0

`keys` now tells you whether a keystroke actually reached the command you meant.

- **`command` field on `keys` results** (CLI, `elate_keys`, scenario scripts):
  every semantic `keys` reply now reports what the sequence resolves to in the
  focused buffer (`key-binding`), so you can tell an intended command from one a
  buffer keymap swallowed. Keys run through the command loop and obey the focused
  buffer's keymaps, so a buffer that intercepts keys — a terminal emulator in
  char mode (vterm/eat/term), many special-mode buffers — can forward a
  globally-bound key and the command you meant never runs; `command` makes that
  visible instead of leaving you to infer it from `delivered`. It is `null` for
  an unbound key or a multi-command sequence (no single binding). The CLI's
  human one-liner shows it too (`sent '<f8>' (semantic) -> term-send-raw`). When
  a command must run regardless of buffer bindings, call it directly with
  `eval`. Docs (SKILL/RECIPES/AGENTS) note the swallow case.

## 0.9.0

Crash, hang, and lifecycle handling for heavy parallel / fuzz-testing runs,
plus detection of a tiling window manager resizing a GUI frame.

- **Crash & death reporting**: when a session's Emacs dies, `eval` returns
  `session_died: true` with the fatal `signal` and the OS `crash_report` path
  instead of an opaque transport error; `wait dead` blocks until the session
  exits and returns the same; and `info`/`list` show a dead session's signal
  (rendered `dead (SIGABRT)`). The signal is grepped from the Emacs stderr log
  (so it appears even before the OS writes a report), and the macOS `.ips`
  report is attributed by matching the recorded pid — correct even when several
  sandboxed Emacsen crash in parallel.

- **`eval --on-timeout sample`** (CLI + `elate_eval` `on_timeout`): on a timeout
  with Emacs still busy, capture a thread backtrace of the wedged process
  (macOS `sample`; Linux `eu-stack`/`gdb`) and attach it to the error as
  `sample` — the fastest way to see *where* a hang is stuck.

- **`elate logs`** (alias `stderr`; CLI + `elate_logs`): tail the driven
  Emacs's stderr — native-module panics, GC/native-comp warnings, and the
  fatal-signal line on a crash. TTY sessions now capture Emacs's stderr to a
  file (off the tmux pane, so screenshots stay clean); GUI sessions log
  stdout+stderr. Works on dead and stopped sessions too.

- **GUI orphan reaping**: a GUI session's Emacs leads its own process group, so
  a subprocess it backgrounds is now killed at `stop`/`purge` (filtered by
  start time, so a recycled process group is never touched). `list`/`info` flag
  a live session's leaked descendants as `orphans`.

- **Lifecycle ergonomics for parallel runs**: `stop` is idempotent (stopping a
  missing session is a no-op success) and gains `--all` to stop every running
  session; `start` auto-generates a name when `--name` is omitted and gains
  `--replace` to recreate a live session in place; `list --older-than DUR`
  previews stale sandboxes; `prune` is an alias for `purge`.

- **Window-manager resize detection**: a GUI frame resized out from under the
  requested size (a tiling WM such as AeroSpace/yabai/Amethyst) is reported as
  a `wm_warning` from `start`/`resize`; the frame is titled `elate:<session>`
  so the WM can be configured to float just elate's windows (see the README).

## 0.8.0

- **`elate interrupt`** (CLI + `elate_interrupt`): unblock a wedged-but-alive
  session without killing it — the recovery for a session whose `info` reports
  `busy` (e.g. Emacs blocked on a slow synchronous `call-process`), short of
  stopping and restarting it. A TTY session gets a raw `C-g` over tmux, which
  works even when the semantic channel is blocked. A GUI session — which has
  no raw channel — is signalled instead: `--signal int` (default) sends a
  `C-g`-like SIGINT that unwinds a stuck call back to top level, and
  `--signal usr2` drops Emacs into the Lisp debugger so a follow-up
  observation shows where it was stuck.

- **Screenshot failure reasons**: a failed GUI capture carries a
  machine-readable `reason` in the error JSON — `locked`, `display_asleep`,
  `window_gone`, or `permission`. On macOS a locked screen or asleep display
  is diagnosed by probing the window-server session, so it is reported
  distinctly from a missing Screen Recording grant.

- **`elate list` filtering**: `list [NAME]` shows a single session and
  `--status {running,stopped,all}` filters by liveness, so a busy parallel run
  can query just what it needs rather than every session at once. The table
  footer points at `purge` once inert sessions accumulate.

- **Ergonomics**: a global flag placed after the subcommand (`elate stop -s
  NAME`) suggests the correct order (`elate -s NAME stop`) rather than a bare
  argparse error. The eval-timeout hints point at `interrupt` and `--timeout`,
  and the skill documents driving a program inside a terminal buffer with
  `send-process`.

## 0.7.0

- **`elate install`**: wire elate into AI coding harnesses with one command.
  It copies elate's Agent Skill (the SKILL.md that teaches the CLI) into each
  harness's skills directory — Claude Code (`~/.claude/skills`), Codex CLI
  (`~/.agents/skills`), opencode (`~/.config/opencode/skills`), pi
  (`~/.pi/agent/skills`), and Antigravity (`~/.gemini/skills`), which all read
  the same SKILL.md format. With no argument it auto-detects installed
  harnesses; name them explicitly or pass `all`. `--project` installs into the
  current repo's skills dir; `--dry-run` previews; `--mcp` additionally
  registers the optional MCP server where supported (shells out to
  `claude`/`codex mcp add`; prints a paste-ready snippet for opencode and
  Antigravity; pi has no MCP). The skill now ships **inside the wheel**, so a
  plain `pip install elate` / `uvx` can materialize it without a checkout.

- **`focus in` / `focus out`** (CLI + `elate_focus`): inject a `focus-in` /
  `focus-out` event. It runs `handle-focus-in` / `handle-focus-out` through
  `special-event-map` exactly as a real window-system focus change would --
  firing `after-focus-change-function` and setting the `last-focus-update`
  frame parameter. Works in TTY and GUI sessions. `--frame NAME` targets a
  named frame.
- **`send-events`** (CLI + `elate_send_events`): inject an ordered stream of
  focus / mouse / key tokens that drains through the command loop in order,
  so a focus event's hooks run before a following click's command. Tokens:
  `focus-in`/`focus-out`, `down-mouse-N`/`mouse-N`/`up-mouse-N`/
  `double-mouse-N`/`wheel-up`/`wheel-down` (N=1..3, optional `@LINE,COL` or
  `#POS`), and `key:KBD`. A focus event only fires at the head of a
  command-loop turn, so focus tokens are auto-split into separate, drained
  batches -- making any ordering faithful, including a mouse-down dispatched
  *before* a focus-in. Lower-level than `mouse`: each mouse token is exactly
  one event (no implicit down+click pair).
- **`--set-focus-state`** (on both): also make `(frame-focus-state)` report
  the injected focus. A non-native shim (advice on `frame-focus-state`
  deriving from `last-focus-update`), since an injected event cannot move the
  C-owned focus state. Enable only when the code under test reads
  `(frame-focus-state)`.
- **Scenario scripts** gain `focus` and `send_events` verbs; see
  `examples/focus-ordering.json` for a self-contained, runnable demo of the
  focus-vs-click ordering case.

## 0.6.1

- **Packaging fix:** the sdist now ships a default-deny `only-include`
  allowlist (`[tool.hatch.build.targets.sdist]`). Hatchling's default sdist
  includes everything not matched by `.gitignore` and does not read
  `.git/info/exclude`, so untracked-but-uncommitted files were being swept into
  the published tarball. The 0.6.0 sdist is withdrawn; install 0.6.1.

## 0.6.0

- **The plugin ships no `.mcp.json`.** Drive elate through the CLI -- the
  full feature set, and what the skill teaches. Register the MCP server
  explicitly when you want typed tools for a shell-less harness or inline
  GUI screenshots: `claude mcp add elate -- uvx elate mcp`. Keeping it
  opt-in keeps the plugin's tools out of every turn's context until you ask
  for them, and avoids a second project-scope `elate` server when you open
  the repo in Claude Code.
- **`attach`** (CLI-only): hand a TTY session off to a human -- `elate attach
  NAME` exec's into the session's tmux so a person can drive Emacs directly,
  then detach with `C-b d` (the session keeps running). `--read-only` watches
  without sending input; `--print-command` prints the tmux command without
  attaching. GUI sessions point at their visible window; a non-interactive
  stdio is a usage error (exit 2) rather than an exec into nothing.
- **`state --since TOKEN`** (CLI and `elate_state`): a delta observation. Every
  `state` result now carries an opaque `token`; pass it back as `--since` to get
  only what changed -- buffers added/removed/modified, point and selected-buffer
  movement, new *Messages* lines, minibuffer open/close/prompt -- much cheaper
  than a full snapshot, with `"changed": false` meaning your last action did
  nothing observable. The token is self-describing (no server-side state); an
  unknown or since-restarted-session token degrades to a full snapshot.
- **`trace`** (CLI `trace`; MCP `elate_trace`): `trace on FUNC...` wraps
  `trace-function` around functions; drive the session, then `trace read`
  returns the call/args/return log and clears it (so each read sees only new
  calls), `trace off [FUNC...]` untraces. Surfaces internals you cannot see on
  screen -- why an advice fires twice, what args a hook receives.
- **`eval --backtrace`** (and `elate_eval(backtrace=true)`): on error, return
  structured `frames` (each frame's function + printed args) alongside the
  rendered backtrace string -- off by default to keep replies small.
- **Golden snapshots** in the scenario layer: a new `snapshot` assertion
  compares the current render against a committed golden and fails with a diff
  on mismatch. `of: screen` (text/PNG), `of: faces` (the deterministic choice:
  text + face/property runs + overlays), or `of: state`. Goldens are
  version-keyed under `<scenario-dir>/__snapshots__/<stem>/<name>@<major>.<ext>`,
  so `matrix` gets one per Emacs ("renders identically on 29/30/31, diff when
  not"). Create/refresh with `elate run --update-snapshots` (also on `matrix`
  and `elate_run_script(update_snapshots=true)`); a missing golden in compare
  mode is a hard failure (CI never passes on an absent golden).

## 0.5.0

- **JSON by default for non-interactive use.** The CLI now emits JSON
  automatically when stdout is not a TTY (a pipe or an agent), and the human
  table on a terminal -- so programmatic callers get structured output
  without remembering `--json`. Force either mode with the global `--json` /
  `--human`.
- **The declarative layer is now surfaced where agents work.** The MCP server
  instructions point at `elate_run_script` (and the CLI's `export-script` /
  `matrix`), the `elate --help` epilog points at `run`/`export-script`/
  `matrix`, and `AGENTS.md` covers `matrix` -- the scenario workflow was easy
  to miss from the imperative loop.
- **`faces-at` addressing:** `--pos N` (an absolute buffer position, natural
  from elisp) in addition to `LINE:COL`, and `--run K` to dump K adjacent
  cells in one call (e.g. compare a typed cell against the dimmed suggestion
  beside it). Mirrored on `elate_faces_at` (`pos` / `run`).
- **`send-process`** (CLI `send-process`; MCP `elate_send_process`): write raw
  input straight to a buffer's subprocess (`process-send-string`), bypassing
  the command loop -- `--char C-c` interrupts a job, text/`--file` feeds a
  shell/REPL. `keys`/`type` drive Emacs; this drives the process.
- **keys through the command loop, documented and tamed.** Semantic `keys`
  obey the active keymaps (in evil normal state plain letters are commands,
  not text); a command that rings the bell aborts a `--semantic` macro -- the
  error now names the culprit command/key/point instead of the opaque
  "terminated by a command ringing the bell". New `keys --no-abort-on-bell`
  delivers past a spurious bell via the events path (asynchronous; the
  bell-tolerant `delivery="events"` was already on `elate_keys`).
- **Stopped-session GC:** `purge --stopped-older-than DUR` (MCP `elate_purge`
  `stopped_older_than`) GCs only sessions inert long enough, and `elate list`
  now shows each stopped session's idle age -- so heavy parallel runs can
  clean up stale sandboxes without touching just-stopped ones.
- **Invocation ergonomics (docs):** `uv tool install elate` to put `elate` on
  `PATH`, and a note that after `claude plugin update` the CLI is the live
  path while the MCP server stays on the old version until the client
  restarts.

## 0.4.0

- `wait stable` (CLI `wait stable --buffer B --quiet-ms N`; MCP `elate_wait`
  `condition="stable"`, `quiet_ms`): wait until a buffer's text has not
  changed for `quiet_ms` ms. Tracks `buffer-chars-modified-tick`, so it
  settles on comint/REPL, compilation, terminal (vterm & friends), and
  async-LSP output -- the "did the output stop?" question that `wait idle`
  (command-loop idle) cannot answer.
- `elate_faces_at` MCP tool (the CLI `faces-at` had no MCP counterpart), and
  both now return `property-values`: every text property at the point paired
  with its clipped printed value, so a package's own props (a flag `t` vs a
  number) are checkable without repeated `get-text-property` evals.
- `start --home-seed DIR` (MCP `elate_start` `home_seed`): copy a fixture
  tree into the sandbox's fake `$HOME` before Emacs launches, so rc files
  are in place before any subprocess the session spawns -- shell-integration
  testing that keeps the sandbox isolated.
- `start --eval-file PATH` and `start --profile NAME` (MCP `eval_files` /
  `profiles`): reusable startup snippets that run before `emacs-startup-hook`
  (a forms file with no `load-path` side effects, or a named file from
  `$XDG_CONFIG_HOME/elate/profiles/`), instead of re-pasting the same forms
  into every session. Startup order is `--load` -> `--eval-file` ->
  `--profile` -> `--eval`, and that ordering guarantee is now documented.
- `elate_purge` MCP tool: the CLI-only `purge` now has its MCP counterpart,
  so an MCP agent can clean up its own stopped sessions (same safety: a
  running session is never purged).
- `wait idle` now reads as "idle Ns since last activity" and its docs note a
  large idle value is healthy (Emacs waiting for input), not a hang.

## 0.3.0

- `elate lint --package-lint [--archive-dir DIR]` (MCP: `elate_lint`'s
  `package_lint` / `archive_dir`): opt-in package-lint pass, additive on
  top of the default byte-compile + checkdoc. Items are tagged
  `tool: "package-lint"`. package-lint is installed into a sandbox-local
  `elpa/`; `--archive-dir` points at a local package archive directory
  (a plain path containing `archive-contents`, not a `file://` URL) for
  an offline, reproducible run -- without it the standard archives are
  refreshed live (network, non-deterministic). A missing/empty/offline
  archive fails with a clear structured error; the session and the
  semantic channel survive. The default lint stays offline, deterministic,
  and residue-free; the package-lint path may leave sandbox-contained
  install/native-comp artifacts.
- `elate --version` now derives from the installed distribution metadata.
  The published 0.2.0 wheel mistakenly reported `elate 0.1.0` (a hardcoded
  `__version__` the release bump missed); functionality was unaffected. The
  version-sync test now covers the runtime string.

## 0.2.0

- `elate purge`: delete the sandboxes of stopped/dead sessions (the
  transcripts included) — by name or `--all`; a running session is never
  purged. Leftover processes of dead sessions are cleaned up first.
  Containment-first: only entries directly under the sessions root are
  removed, and a hand-made symlinked session dir is unlinked without
  following (the target survives; the report says so).
- Plugin: `emacs-tester` subagent (`elate:emacs-tester`) — preloaded
  with the skill, for delegating long interactive Emacs test-drives out
  of the main context; returns findings, not transcripts.
- Plugin: leftover-session hooks — SessionEnd warns about elate
  sessions still running when a Claude Code session ends, SessionStart
  injects the same fact as context at the next session start (silent
  and instant for everyone else).
- CI on GitHub Actions: Linux Emacs matrix (29.4 → snapshot), a
  dedicated Xvfb GUI job, macOS full suite, build + wheel smoke test
  (publishing stays manual).
- `skills/elate/`: an Agent Skill teaching harnesses to drive the elate
  CLI (act → wait → observe loop, key delivery, scenario scripts), with
  generated-from-the-CLI `REFERENCE.md` (CI fails on drift), `RECIPES.md`,
  and `SCRIPTING.md`; `AGENTS.md` for harnesses without skill support.
- Claude Code plugin + self-hosted marketplace (`.claude-plugin/`,
  `.mcp.json`): two-command install delivering the skill as
  `/elate:elate` plus the MCP server (`uvx elate mcp`) auto-registered.
- Harness docs: README "Using elate from AI harnesses" with per-harness
  MCP registration (Claude Code, Claude Desktop, Codex CLI, Cursor, Zed,
  Gemini CLI — the same `uvx elate mcp` everywhere) and pinned-install
  guidance (`elate--v{version}` tags, `@ref`/`#ref` forms); release flow
  tags via `claude plugin tag`; CI runs `claude plugin validate --strict`
  over both manifests plus an end-to-end local marketplace-install check.

## 0.1.0

- Sandboxed sessions: fresh fake `$HOME` + XDG dirs, generated init
  (`--init-directory`), per-session server.el socket, dedicated tmux
  server with its socket inside the sandbox.
- Config modes `minimal` (deterministic test defaults), `bare` (`-Q`),
  `init-file`; `--load` / `--eval` startup hooks with errors captured
  to `init_error` instead of wedging the session.
- Two channels: semantic (`emacsclient --eval` against the in-Emacs
  agent; base64-JSON replies) and raw (tmux keys/capture-pane — works
  even when Emacs is wedged; crashed panes stay for post-mortem
  screenshots).
- CLI with `--json` everywhere: `start/stop/list/info`, `keys` (kbd
  notation; macro, queued-events, or raw delivery), `type`, `eval`
  (printed value, *Messages* delta, error + full backtrace, hard
  timeouts), `buffer`, `messages` (cursor-based delta), `echo`,
  `screenshot` (text/ANSI), `describe`, `wait idle|text|prompt`
  (timeouts embed a state snapshot; exit 3).
- `elate mcp`: stdio server, tools 1:1 with the CLI, every response
  structured JSON with an `ok` flag; errors embed a compact state
  snapshot so the model sees why.
- `elate_state`: the one-call scene snapshot (window layout tree with
  visible text, buffer/modes/point/region, minibuffer prompt + input +
  completion candidates, echo area, pending input, *Messages* tail).
- Non-Unicode payloads sanitized centrally (`elate--encode`); tool
  bodies run off the event loop (`_threaded`); timeouts schema-bounded.
- `--ui gui`: windowed Emacs (macOS native; Linux X11 with `--headless`
  Xvfb), PNG screenshots (`screencapture` / `import`/`xwd`), live
  `resize`, frame geometry pinning.
- Semantic mouse for both UIs (`mouse` / `elate_mouse`): synthesized
  posn-based click/double/drag/wheel through the command loop — real
  bindings fire, no OS permissions needed.
- Robustness: server.el request handling shielded from the debugger
  (dead-client replies can no longer wedge the channel), E2BIG argv
  errors converted to actionable messages, identity-checked pid
  handling against reuse, GUI `type` chunked + capped.
- `test` / `elate_test`: interactive ERT runs (selector support) with
  structural per-test results (status, duration, captured messages,
  condition, trimmed backtrace); in-Emacs run timeout with partial
  results; quits are recorded, never prompt.
- `lint` / `elate_lint`: byte-compile + checkdoc as structured items;
  in-session by design (and loudly documented as executing
  compile-time code — lint untrusted code in a throwaway session).
- `buffer --props`: run-length-encoded face/text-property runs +
  overlay dumps; `faces-at` point queries; `popups` capture
  (which-key, transient, hydra/lv, corfu, company,
  completion-preview, child frames).
- JSON scenario scripts: strict up-front validation, steps mirroring
  the CLI verbs plus assertions; `elate run` executes them in a fresh
  throwaway session (exit 0/1, first failure stops the run, failed
  steps embed state); `elate_run_script` over MCP.
- `export-script`: transcript → editable scenario; `record`: asciicast
  v2 via tmux pipe-pane; `snap`: detached periodic frame series;
  `matrix`: one script across several Emacs binaries.
- `profile` / `elate_profile`: Emacs's native profiler with structured
  reports — top functions (self/total + percentages) and a
  depth-limited unified calltree; one-shot `profile run FORM`.
- `bench` / `elate_bench`: `benchmark-run-compiled` wrapper with
  interpreted fallback; elapsed/mean, GC stats, `memory-use-counts`
  allocation deltas.
- `--config clean-install`: install the package under test for real
  (`package-install-file` into a sandbox-local elpa/) — verifies
  autoload cookies, `Package-Requires` (missing deps fail with a clear
  offline error), and byte-compilation of the installed copy; install
  results exposed via `info`/`state`.
- Recipes in the README backed by tested scripts in `examples/`
  (transient menu, font-lock verification, driving dired,
  clean-install).
