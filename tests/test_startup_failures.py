"""Starts that fail or hang before the agent answers, and runs that cannot run."""

from __future__ import annotations

import functools
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Iterator

import pytest

from _gui_probe import GUI_UNAVAILABLE_REASON
from elate import cli, diagnostics, procs, session as S
from elate.errors import ElateError

EMACS = shutil.which("emacs")
needs_emacs = pytest.mark.skipif(
    not EMACS or not shutil.which("tmux"), reason="needs emacs and tmux")
needs_gui = pytest.mark.skipif(GUI_UNAVAILABLE_REASON is not None,
                               reason=str(GUI_UNAVAILABLE_REASON))
needs_sampler = pytest.mark.skipif(
    sys.platform != "darwin"
    and not (shutil.which("eu-stack") or shutil.which("gdb")),
    reason="needs a native sampler")


@pytest.fixture
def elate_home(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    # Short root: session names must fit the unix-socket limit.
    root = Path(tempfile.mkdtemp(prefix="el-", dir="/tmp"))
    monkeypatch.setenv("ELATE_HOME", str(root))
    try:
        yield root
    finally:
        for s in S.list_sessions():
            if s["status"] == "running":
                S.stop_session(s["name"])
        shutil.rmtree(root, ignore_errors=True)


def launcher(tmp_path: Path, prelude: str) -> str:
    """An Emacs that evaluates PRELUDE before elate's generated init file."""
    first = tmp_path / "prelude.el"
    first.write_text(f";;; -*- lexical-binding: t; -*-\n{prelude}\n")
    script = tmp_path / "emacs-with-prelude"
    script.write_text(f"""#!/bin/sh
for arg; do [ "$last" = --init-directory ] && dir=$arg; last=$arg; done
cat '{first}' "$dir/init.el" > "$dir/new.el" && mv "$dir/new.el" "$dir/init.el"
exec '{EMACS}' "$@"
""")
    script.chmod(0o755)
    return str(script)


def give_up_after(monkeypatch: pytest.MonkeyPatch, secs: float) -> None:
    monkeypatch.setattr(S, "_wait_for_agent",
                        functools.partial(S._wait_for_agent, timeout=secs))


@needs_emacs
def test_start_survives_a_broken_native_compiler(
        elate_home: str, tmp_path: Path) -> None:
    native = subprocess.run(
        [EMACS, "-Q", "--batch", "--eval",
         "(princ (and (fboundp 'native-comp-available-p)"
         " (native-comp-available-p)))"], capture_output=True, text=True)
    if native.stdout != "t":
        pytest.skip("Emacs without native compilation")
    sess = S.start_session("brokencomp", emacs=launcher(tmp_path, """
(with-eval-after-load 'comp
  (advice-add 'comp-trampoline-compile :override
              (lambda (&rest _) (error "no libemutls_w"))))"""))
    try:
        assert "no libemutls_w" in (sess.init_error() or "")
        got = sess.semantic().eval_form(
            "(list (and (advice--p (symbol-function 'yes-or-no-p)) t)"
            " (and (advice--p (symbol-function 'x-popup-menu)) t)"
            " (recursion-depth))")
        assert got["value"] == "(t t 0)"
    finally:
        S.stop_session("brokencomp", purge=True)


@needs_emacs
@pytest.mark.parametrize("config", ["minimal", "bare"])
def test_start_reports_why_the_agent_failed(
        elate_home: str, tmp_path: Path, config: str) -> None:
    # A file where the socket directory belongs.
    script = tmp_path / "emacs-without-server-dir"
    script.write_text(f"""#!/bin/sh
rmdir "$ELATE_SCRATCH/../server" && touch "$ELATE_SCRATCH/../server"
exec '{EMACS}' "$@"
""")
    script.chmod(0o755)
    began = time.monotonic()
    with pytest.raises(ElateError) as exc:
        S.start_session("noagent", emacs=str(script), config=config)
    assert time.monotonic() - began < S.STARTUP_TIMEOUT / 2
    assert "Emacs exited during startup" in str(exc.value)
    assert "startup error: " in str(exc.value)
    assert "server" in str(exc.value).split("startup error: ")[1]


@needs_emacs
@needs_sampler
@pytest.mark.parametrize("ui", ["tty", pytest.param("gui", marks=needs_gui)])
@pytest.mark.parametrize("prelude,doing", [
    ("(let ((debug-on-error t)) (error \"early\"))",
     "it is in the Lisp debugger"),
    ("(read-string \"Name: \")", "it waits at a minibuffer prompt"),
    ("(while t)", "it is busy or blocked"),
])
def test_start_timeout_says_what_emacs_is_doing(
        elate_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        ui: str, prelude: str, doing: str) -> None:
    give_up_after(monkeypatch, 3.0)
    with pytest.raises(ElateError) as exc:
        S.start_session("hang", emacs=launcher(tmp_path, prelude), ui=ui)
    text = str(exc.value)
    assert "agent did not come up within 3s" in text
    assert "Native stack, innermost first: " in text
    if sys.platform == "darwin":  # a stripped Linux build has no names
        assert doing in text
        innermost = text.split("innermost first: ")[1].split(" < ")[0]
        assert not innermost.lstrip("_").startswith(("mach_msg", "select"))
    sample = S.load_session("hang").dir / "log" / "startup-sample.txt"
    assert str(sample) in text and sample.stat().st_size > 0


@needs_emacs
@needs_gui
def test_a_failed_gui_start_stops_an_emacs_its_launcher_did_not_exec(
        elate_home: str, tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch) -> None:
    give_up_after(monkeypatch, 3.0)
    script = Path(launcher(tmp_path, "(while t (sleep-for 1))"))
    script.write_text(script.read_text().replace("\nexec '", "\n'"))
    with pytest.raises(ElateError, match="did not come up"):
        S.start_session("forked", emacs=str(script), ui="gui")
    try:
        scratch = str(S.load_session("forked").dir / "scratch")
        left = procs.session_tree([], scratch, 0.0)
        assert [p.command for p in left] == []
    finally:
        S.stop_session("forked", purge=True)


# -- reading samples ----------------------------------------------------------

SAMPLE = """Analysis of sampling Emacs (pid 1) every 1 millisecond
Call graph:
    100 Thread_1   DispatchQueue_1: com.apple.main-thread  (serial)
    + 100 start  (in dyld) + 1  [0x1]
    +   100 main  (in Emacs) + 2  [0x2]
    +     70 eval_sub  (in Emacs) + 3  [0x3]
    +     ! 60 funcall_general  (in Emacs) + 4  [0x4]
    +     ! : 50 eval_sub  (in Emacs) + 5  [0x5]
    +     ! 10 Fassq  (in Emacs) + 6  [0x6]
    +     30 redisplay_internal  (in Emacs) + 7  [0x7]
    100 Thread_2
      100 eval_sub  (in Emacs) + 8  [0x8]

Total number in stack (recursive counted multiple, when >=5):
        5       eval_sub  (in Emacs) + 0  [0x3]
"""


@pytest.mark.parametrize("label", [
    "Thread_1   DispatchQueue_1: com.apple.main-thread  (serial)",
    "Thread_1: Main Thread   DispatchQueue_<multiple>"])
def test_sample_inclusive_time_counts_recursion_once(label: str) -> None:
    total, nodes = diagnostics.main_thread(SAMPLE.replace(
        "Thread_1   DispatchQueue_1: com.apple.main-thread  (serial)", label))
    assert total == 100
    counts = {name: n for name, _, n in diagnostics.inclusive(nodes)}
    assert counts == {"start": 100, "main": 100, "eval_sub": 70,
                      "funcall_general": 60, "redisplay_internal": 30,
                      "Fassq": 10}


@pytest.mark.parametrize("tool,text,stack", [
    ("sample", SAMPLE,
     ["start", "main", "eval_sub", "funcall_general", "eval_sub"]),
    ("eu-stack", "PID 7 - process\nTID 7:\n#0  0x00007f01 pselect64\n"
     "#1  0x0000aa01 call_debugger\n#2  0x0000aa02\n#3  0x0000aa03 main\n"
     "TID 8:\n#0  0x00007f02 poll\n", ["main", "call_debugger", "pselect64"]),
    ("gdb", "\nThread 2 (Thread 0x1 (LWP 8)):\n#0  0x01 in poll () from x\n"
     "\nThread 1 (Thread 0x2 (LWP 7)):\n#0  pselect () at y.c:1\n"
     "#1  0x02 in read_minibuf (a=1) at z.c:2\n", ["read_minibuf", "pselect"]),
])
def test_main_stack(tool: str, text: str, stack: list[str]) -> None:
    got = diagnostics.main_stack({"tool": tool, "backtrace": text})
    assert [name for name, _ in got] == stack


def test_emacs_frames_end_at_the_last_one_of_emacs() -> None:
    stack = [("start", "dyld"), ("main", "Emacs"), ("run", "AppKit"),
             ("read_char", "Emacs"), ("CFRunLoopRun", "CoreFoundation"),
             ("mach_msg", "libsystem_kernel.dylib")]
    assert diagnostics.emacs_frames(stack) == [
        "start", "main", "run", "read_char"]
    assert diagnostics.emacs_frames([("main", ""), ("poll", "")]) == [
        "main", "poll"]


# -- scenarios that cannot run ------------------------------------------------

@pytest.mark.parametrize("command", ["run", "matrix"])
@pytest.mark.parametrize("text,error", [
    ('{"steps": [{"eval": "{{repo}}"}]}', "unknown template variable"),
    ('{"steps": []}', "empty"),
    ('{"steps": [{"evl": "1"}]}', "no action key"),
    ("{bad", "cannot read script"),
    (None, "does not exist"),
    ('{"session": {"load": ["./nope.el"]}, "steps": [{"eval": "t"}]}',
     "does not exist"),
    ('{"session": {"init_file": "./nope.el"}, "steps": [{"eval": "t"}]}',
     "does not exist"),
    ('{"session": {"config": "clean-install"}, "steps": [{"eval": "t"}]}',
     "needs --load"),
    ('{"session": {"env": {"HOME": "/"}}, "steps": [{"eval": "t"}]}', "HOME"),
])
def test_a_scenario_that_cannot_run_exits_2(
        elate_home: str, tmp_path: Path, capsys: pytest.CaptureFixture[str],
        command: str, text: str | None, error: str) -> None:
    path = tmp_path / "s.json"
    if text is not None:
        path.write_text(text)
    assert cli.main(["--json", command, str(path)]) == 2
    out = json.loads(capsys.readouterr().out)
    assert error in json.dumps(out)
    assert False in (out.get("ok"), out.get("success"))


@pytest.mark.parametrize("args", [
    ["run", "{}", "--variant", "nope"],
    ["run", "{}", "--name", "x"],
    ["run", "{}", "--keep", "--name", "run-x"],
    ["run", "{}", "--emacs", "/nonexistent/emacs"],
    ["start", "--emacs", "/nonexistent/emacs"],
    ["start", "--load", "{}.nope"],
    ["start", "--headless"],
    ["matrix", "{}", "--param", "unused=1"],
    ["matrix", "{}", "--emacs", "/nonexistent/emacs"],
])
def test_options_that_do_not_fit_the_scenario_exit_2(
        elate_home: str, tmp_path: Path, capsys: pytest.CaptureFixture[str],
        args: list[str]) -> None:
    path = tmp_path / "s.json"
    path.write_text('{"steps": [{"eval": "t"}]}')
    assert cli.main(["--json", *(a.replace("{}", str(path)) for a in args)]) == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False


@needs_emacs
def test_matrix_exits_1_once_something_ran(
        elate_home: str, tmp_path: Path) -> None:
    path = tmp_path / "s.json"
    path.write_text('{"steps": [{"assert": {"snapshot": "{{n}}"}}]}')
    # "a b" is no snapshot name; "ab" is, but has no golden file.
    assert cli.main(["--json", "matrix", str(path), "--param", "n=a b"]) == 2
    assert cli.main(["--json", "matrix", str(path), "--param", "n=a b,ab"]) == 1
