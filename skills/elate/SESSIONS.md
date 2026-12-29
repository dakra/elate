# Sessions: setup, sandboxes, cleanup, several agents

Starting sessions the way the code under test needs, where their files
live, and keeping a shared machine clean. Every flag: REFERENCE.md.

Contents: starting a session · stopping, sandboxes, and disk · several
agents on one machine

## Starting a session

- **Always name sessions** (`--name`), always `elate stop NAME` when done.
  `elate list` shows leftovers; stop them. `start` without `--name`
  auto-generates an `elate-<hex>` name (returned in the result); `start
  --name X --replace` stops and recreates a live `X`. `stop` is idempotent
  (stopping a missing session is a no-op success), and `stop --all` stops
  every running session at once — on a machine other agents share, stop
  only your own instead (see "Several agents" below).
- Most commands need `-s NAME` **before** the subcommand: `elate -s s eval …`.
- The sandbox `$HOME` is fake: create fixture files via `eval`
  (`(with-temp-file "~/f" …)`) so nothing touches the real home. For files a **subprocess** needs at
  spawn (e.g. shell rc files for shell-integration tests), use
  `start --home-seed DIR` — it copies a fixture tree into the fake `$HOME`
  *before* Emacs launches, keeping isolation (don't point `HOME` at a real
  dir).
- Every session has a **private scratch directory** for your setup files
  and artifacts: `elate -s NAME path` prints it (bare path — substitutes
  into shell commands), and in-Emacs code sees it as `$ELATE_SCRATCH`
  (`(getenv "ELATE_SCRATCH")`). Use it instead of a shared temp dir —
  concurrent agents sharing one scratchpad overwrite each other's files;
  the scratch dir is purged with the sandbox.
- Startup forms run **before `emacs-startup-hook`** (set vars an auto-launch
  hook reads): inline `--eval FORM`, or — to reuse the same setup across
  sessions instead of re-pasting it — `--eval-file PATH` (a forms file, no
  `load-path` side effects) and `--profile NAME`
  (`$XDG_CONFIG_HOME/elate/profiles/NAME.el`). Order:
  `--load` → `--eval-file` → `--profile` → `--eval` (so `--eval` overrides a
  profile). Relative paths resolve against your working directory. If any
  startup code signals, `start` **exits 1** with the error in `init_error`;
  the session stays up for inspection (stop it), and `--allow-init-error`
  accepts a failing startup. `init_error` holds the error message only;
  for a backtrace, repeat the failing step in the still-running session —
  `elate -s NAME eval '(load (expand-file-name "my-pkg.el"))'` — since
  eval errors come back with `backtrace` and the *Messages* delta.
- `--load PATH`: a **file** is loaded (and its directory put on
  `load-path`); a **directory** is only added to `load-path` — nothing in
  it is loaded, so `require`/load the feature yourself or pass the `.el`
  files. Use `--config clean-install --load pkg.el` to instead **install**
  the package for real (autoloads, Package-Requires, byte-compilation
  verified; see RECIPES.md).

### The clipboard

GUI sessions start with `select-enable-clipboard` nil, in every config mode:
a kill does not replace what the user copied, and a yank does not insert it.
Code that uses the clipboard itself (`gui-set-selection`,
`clipboard-kill-region`) still reaches the real one, and so does a session
that sets the variable to t, in its init file or with `--eval`. Selecting a
region sets the primary selection (mouse-2 paste), which Emacsen share.

### Loading a real config

Only `$HOME` and the XDG directories are replaced. The network, the package
archives (except in `clean-install`), the environment (`SSH_AUTH_SOCK`, …)
and the user's running programs are within reach, so a real config can act
on them: it can download packages, and a terminal that asks auth-source for
a password reaches a running password manager.
Turn such lookups off before the config loads, in a file of your own:

```sh
conf=~/.emacs.d dir=$PWD/conf-copy
mkdir "$dir" && ln -s "$conf"/* "$dir"
rm "$dir/var" && mkdir "$dir/var"    # an empty one for the config to write to
cat > "$dir/elate.el" <<'EOF'
(advice-add 'auth-source-search :override #'ignore)
(setq user-emacs-directory (file-name-directory load-file-name)
      package-user-dir (expand-file-name "elpa" user-emacs-directory)
      package-alist nil                ; read it again, from there
      native-comp-jit-compilation nil)
(load (expand-file-name "early-init" user-emacs-directory) t)
(when package-enable-at-startup (package-activate-all))
(load (expand-file-name "init" user-emacs-directory))
EOF
uvx elate start --name real --init-file "$dir/elate.el"
```
- Writes through the other links still reach the real directory. Replace
  every file and directory that the config writes to (`custom.el`, `recentf`,
  `eln-cache`, …) the way `var` is replaced here.
- Remove the directory with `rm -r`; that deletes the links, not their targets.
- `early-init.el` runs late here, as part of the init file, so settings that
  Emacs reads before that (such as the size of the first frame) differ.
- `--eval` is too late for the lookups: it runs after the init file.

### A start that fails

- Emacs gives up early: the error names the cause (`startup error`, the
  signal, a crash report).
- `agent did not come up within 30s`: Emacs runs but hangs. The error says
  whether it is in the Lisp debugger, a native dialog or a minibuffer
  prompt, and lists the main thread's C functions; `startup-sample.txt` in
  the sandbox's `log` directory has all threads.
- `Emacs cannot compile native code`: the session works, but advice on C
  functions does not reach natively compiled callers. Repair the compiler,
  or accept that with `--allow-init-error`.

## Stopping, sandboxes, and disk

```sh
uvx elate list            # anything still running?
uvx elate stop NAME       # stop every session you started
```
`elate stop` ends Emacs and whatever it started that outlives it
(reported under `killed`); `elate ps NAME` lists that tree — a process it
does not list is not the session's, even if `pgrep` matches its name. A
crashed TTY Emacs keeps a dead pane for post-mortem `screenshot`. A stopped session's
sandbox dir stays behind on purpose (transcripts outlive the Emacs). `elate
list` only counts these sessions; `elate list --status all` shows them with
their idle age.
Stopped sandboxes are inert; when the transcripts are no longer needed,
`elate purge NAME…` (or `elate purge --all`; `prune` is the same command)
deletes them — purge never touches a running session; `elate stop NAME
--purge` does both for a session nobody will look at again. `elate run` purges
its own throwaway sandbox on success, so only failed runs pile up — named
`run-<scenario>-<hex>` after the scenario file, so a post-mortem is
findable: sweep them by pattern with `elate purge --glob 'run-*'` (or a
targeted `--glob 'run-my-scen-*'`, or `--name-prefix run-`). During a
long parallel run, GC only the stale ones with `elate
purge --stopped-older-than 1h`, and preview which they are with
`elate list --older-than 1h`. Stopped sandboxes older than 7 days are
purged automatically (`ELATE_PURGE_AFTER=12h` tunes it, `0` disables;
crashed sessions are kept).
Sandboxes live under `~/.cache/elate/sessions/<name>`
(`$ELATE_HOME` overrides the base).

## Several agents on one machine

Tag sessions with an owner and manage only your own. `--owner NAME` sets
it; without it, sessions get `$ELATE_OWNER`, else (under Claude Code) a
tag derived from the current conversation, which `--mine` selects:

```sh
uvx elate start --name rx-a --ttl 30m
uvx elate list --mine                 # just mine (or --owner NAME)
uvx elate list --mine --names         # bare names, one per line
uvx elate stop --mine                 # stop all of mine (also: --glob/--name-prefix)
uvx elate purge --mine                # delete my stopped sandboxes
```

`list` marks each running session's `creator_state`: `self` (yours),
`other` (another live agent's — never stop it), `gone`/`unknown` (leftover).
The Claude Code tag is per conversation, so sessions leaked by an earlier
conversation are not `--mine`: they show `creator_state: gone`, and you
stop those by name. For cleanup that must work across conversations (a CI
wrapper, a crash-prone loop), set a stable `$ELATE_OWNER` or `--owner`.

`--ttl DUR` is the crash insurance: a session idle (no commands) past its
TTL is stopped *and* purged by an opportunistic sweep that any later elate
command runs — so sessions leaked by a crashed agent reap themselves. Only
TTL'd sessions are ever swept; the session a command targets is exempt.
