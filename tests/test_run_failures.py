"""What a failed scenario step does to its run: failure modes, group roles,
a stuck or dead Emacs, and what the reports say about it."""

from __future__ import annotations

import functools
import json
import shutil
import signal
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anyio
import pytest

from elate import cli, diagnostics
from elate import compose
from elate import gui
from elate import mcp_server
from elate import script as SC
from elate import session as S
from elate.errors import ClientMissing, ElateError, EvalTimeout, TransportError
from elate.semantic import SemanticChannel

BARE = {"config": "bare", "size": "80x24"}
# Due at once, so Emacs is stuck before it can take the next call.
LOOP = "(run-at-time 0 nil (lambda () (while t)))"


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


def run(steps: list[dict[str, Any]], defaults: dict[str, Any] | None = None,
        **kwargs: Any) -> dict[str, Any]:
    return SC.run_script({"session": BARE, "steps": steps,
                          "defaults": {"timeout": 1, **(defaults or {})}},
                         **kwargs)


def statuses(result: dict[str, Any]) -> list[str]:
    return [r["status"] for r in result["steps"]]


# -- validation and planning (no Emacs) -------------------------------------

@pytest.mark.parametrize("step, message", [
    ({"group": "a", "role": "teardown"}, '"role" must be "setup" or "cleanup"'),
    ({"role": "setup"}, "needs a"),
    ({"group": None, "role": "setup"}, "needs a"),
    ({"eval": "t", "role": "cleanup"}, "needs a"),
])
def test_role_validation(step: dict[str, Any], message: str) -> None:
    with pytest.raises(ElateError, match=message):
        SC.validate_script({"steps": [step]})


def test_on_failure_default_is_validated() -> None:
    SC.validate_script({"defaults": {"on_failure": "next-group"},
                        "steps": [{"eval": "t"}]})
    with pytest.raises(ElateError, match="on_failure must be stop/next-group"):
        SC.validate_script({"defaults": {"on_failure": "skip"},
                            "steps": [{"eval": "t"}]})


def test_plan_sections_and_sticky_roles() -> None:
    plan = SC._plan([
        {"eval": "0"},
        {"group": "a", "role": "setup"}, {"eval": "1"},
        {"group": "a", "eval": "2"},          # the same group goes on
        {"group": "b"}, {"group": "a"},       # a comes back: a new section
        {"group": None}, {"eval": "3"}])
    assert plan == [(None, None, 0), ("a", "setup", 1), ("a", "setup", 1),
                    ("a", "setup", 1), ("b", None, 2), ("a", None, 3),
                    (None, None, 4), (None, None, 4)]


def test_use_step_takes_a_role(tmp_path: Path) -> None:
    out = compose.prepare({
        "templates": {"kill": {"steps": [{"eval": "1"}]}},
        "steps": [{"use": "kill", "group": "bye", "role": "cleanup"}]},
        tmp_path, use_config=False)
    assert out["steps"] == [{"group": "bye", "role": "cleanup"}, {"eval": "1"}]


def test_group_with_unrun_steps_is_not_a_known_failure() -> None:
    assert SC._group_verdict([{"status": "xfail"},
                              {"status": "not-run"}]) == "not-run"
    assert SC._group_verdict([{"status": "ok"}, {"status": "failed"},
                              {"status": "not-run"}]) == "FAIL"


# -- the client channel (no Emacs) ------------------------------------------

def test_refused_connection_means_busy_while_emacs_lives(
        tmp_path: Path) -> None:
    client = tmp_path / "emacsclient"
    client.write_text("#!/bin/sh\necho \"can't connect to x: Connection "
                      "refused\" >&2\nexit 1\n")
    client.chmod(0o755)
    with pytest.raises(EvalTimeout, match="busy or blocked"):
        SemanticChannel(str(client), tmp_path / "s",
                        alive=lambda: True).eval_raw("t")
    for alive in (lambda: False, None):
        with pytest.raises(TransportError, match="Connection refused"):
            SemanticChannel(str(client), tmp_path / "s",
                            alive=alive).eval_raw("t")


def test_missing_client_has_its_own_error(tmp_path: Path) -> None:
    with pytest.raises(ClientMissing, match="emacsclient not found"):
        SemanticChannel(str(tmp_path / "gone"), tmp_path / "s").eval_raw("t")


# -- failure modes ----------------------------------------------------------

GROUPS = [
    {"group": "connect", "role": "setup", "eval": "(setq zz-n 0)"},
    {"group": "one", "assert": {"eval": "nil"}},
    {"eval": "(setq zz-n (+ zz-n 1))"},
    {"group": "two", "eval": "(setq zz-n (+ zz-n 10))"},
    {"group": "bye", "role": "cleanup", "assert": {"eval": "nil"}},
    {"eval": "zz-n"},
]


@pytest.mark.parametrize("mode, expected, count", [
    ("stop", ["ok", "failed", "not-run", "not-run", "failed", "ok"], "0"),
    ("next-group", ["ok", "failed", "not-run", "ok", "failed", "ok"], "10"),
    ("continue", ["ok", "failed", "ok", "ok", "failed", "ok"], "11"),
])
def test_failure_modes(elate_home: Path, mode: str, expected: list[str],
                       count: str) -> None:
    # The scenario's default is another mode: the argument wins.
    out = run(GROUPS, {"on_failure": "continue" if mode == "stop" else "stop"},
              on_failure=mode)
    assert statuses(out) == expected and out["success"] is False
    assert out["steps"][-1]["result"]["value"] == count
    if mode != "continue":
        assert out["steps"][2]["reason"] == "step 2 failed"
    verdicts = {g["name"]: g["status"] for g in out["groups"]}
    assert verdicts == {"connect": "PASS", "one": "FAIL", "bye": "FAIL",
                        "two": "not-run" if mode == "stop" else "PASS"}


def test_failed_setup_ends_the_run_in_every_mode(elate_home: Path) -> None:
    out = run([{"group": "connect", "role": "setup"},
               {"assert": {"eval": "nil"}}, {"eval": "1"},
               {"group": "one", "eval": "1"},
               {"group": "bye", "role": "cleanup"}, {"eval": "1"}],
              {"on_failure": "continue"})
    assert statuses(out) == ["comment", "failed", "not-run", "not-run",
                             "comment", "ok"]
    assert out["steps"][3]["reason"] == "setup step 2 failed"


def test_cleanup_runs_after_the_deadline(
        elate_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    steps = [{"eval": "1"}, {"group": "bye", "role": "cleanup", "eval": "2"},
             {"eval": "3"}]
    out = run(steps, deadline=time.monotonic() - 1)
    assert statuses(out) == ["failed", "ok", "ok"]
    monkeypatch.setattr(SC, "CLEANUP_GRACE", 0.0)
    out = run(steps, deadline=time.monotonic() - 1)
    assert statuses(out) == ["failed", "failed", "not-run"]


# -- a stuck, dead, or unreachable Emacs ------------------------------------

def test_run_goes_on_after_an_interrupt(elate_home: Path) -> None:
    out = run([{"eval": LOOP}, {"wait": "idle"}, {"eval": "(+ 1 2)"}],
              on_failure="continue")
    assert statuses(out) == ["ok", "failed", "ok"]
    assert out["steps"][1]["unresponsive"]["recovered"] is True
    assert out["steps"][2]["result"]["value"] == "3"
    assert "error" not in out


def test_run_ends_when_emacs_stays_stuck(
        elate_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(S, "interrupt_session", lambda name, **kw: (
        calls.append(name) or {"delivered": "raw-C-g", "recovered": False}))
    monkeypatch.setattr(diagnostics, "sample_process", lambda pid, secs=2: {
        "available": True, "tool": "fake", "backtrace": f"stack of {pid}"})
    t0 = time.monotonic()
    out = run([{"eval": LOOP}, {"wait": "idle"},
               *[{"wait": "idle", "timeout": 30}] * 3,
               {"group": "bye", "role": "cleanup", "eval": "1"}],
              on_failure="continue")
    assert time.monotonic() - t0 < 25
    assert statuses(out) == ["ok", "failed"] + ["not-run"] * 4
    assert out["success"] is False and len(calls) == 1
    assert out["error"].startswith("run ended at step 2: Emacs does not answer")
    assert "does not answer" in out["steps"][-1]["reason"]
    sample = Path(out["steps"][1]["unresponsive"]["sample"])
    assert sample.read_text().startswith("stack of ")


def test_no_interrupt_when_nothing_is_left_to_run(
        elate_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupt(*_a: Any, **_k: Any) -> None:
        raise AssertionError("interrupted a session kept for a look")
    monkeypatch.setattr(S, "interrupt_session", interrupt)
    out = run([{"eval": LOOP}, {"wait": "idle"}, {"eval": "1"}])
    assert statuses(out) == ["ok", "failed", "not-run"]
    assert "recovered" not in out["steps"][1]["unresponsive"]
    assert "error" not in out


def test_run_ends_when_emacs_dies(elate_home: Path) -> None:
    out = run([{"eval": "(kill-emacs)"}, {"wait": "idle"},
               {"group": "bye", "role": "cleanup", "eval": "1"}],
              on_failure="continue")
    assert statuses(out) == ["failed", "not-run", "not-run"]
    assert "session died" in out["steps"][0]["error"]
    assert out["error"] == "run ended at step 1: session died"


@pytest.mark.parametrize("mark", [{"optional": True}, {"xfail": True}])
def test_slow_emacs_is_left_alone_by_a_failure_that_does_not_count(
        elate_home: Path, mark: dict[str, Any]) -> None:
    busy = ("(run-at-time 0 nil (lambda () (let ((end (+ 7 (float-time)))) "
            "(while (< (float-time) end))) (setq zz-done t)))")
    out = run([{"eval": busy}, {"wait": "idle", "timeout": 0.5, **mark},
               {"wait": "until", "pred": "(bound-and-true-p zz-done)",
                "timeout": 20}])
    assert statuses(out) == ["ok", "xfail" if "xfail" in mark else "failed",
                             "ok"]
    assert "unresponsive" not in out["steps"][1] and out["success"] is True


@pytest.mark.parametrize("later, success", [
    ({"eval": "1", "skip": True}, True),
    ({"eval": "1", "optional": True}, True),
    ({"eval": "1"}, False),
])
def test_emacs_that_dies_in_an_optional_step(
        elate_home: Path, later: dict[str, Any], success: bool) -> None:
    out = run([{"eval": "(kill-emacs)", "optional": True}, later])
    assert out["success"] is success
    assert out["steps"][0]["status"] == "failed"


def test_slow_assertion_is_evaluated_once(elate_home: Path) -> None:
    out = run([{"eval": "(setq zz-n 0)"},
               {"assert": {"eval": "(and (progn (sleep-for 2.2) "
                                   "(setq zz-n (1+ zz-n))) nil)",
                           "timeout": 10}},
               {"eval": "zz-n"}], on_failure="continue")
    assert statuses(out) == ["ok", "failed", "ok"]
    assert "parts" not in out["steps"][1] and "state" in out["steps"][1]
    assert out["steps"][2]["result"]["value"] == "1"


def test_missing_emacsclient_ends_the_run_at_once(
        elate_home: Path, tmp_path: Path) -> None:
    emacs = shutil.which("emacs")
    assert emacs
    client = Path(emacs).parent / "emacsclient"
    if not client.exists():
        pytest.skip("emacsclient is not next to emacs")
    (tmp_path / "emacs").symlink_to(emacs)
    # Not a copy: some builds find their libraries relative to the binary.
    (tmp_path / "emacsclient").symlink_to(client)
    t0 = time.monotonic()
    out = run([{"eval": f'(delete-file "{tmp_path}/emacsclient")'},
               {"wait": "until", "pred": "t", "timeout": 60},
               {"wait": "idle", "timeout": 60}],
              on_failure="continue", emacs=str(tmp_path / "emacs"))
    assert time.monotonic() - t0 < 30
    assert statuses(out) == ["ok", "failed", "not-run"]
    assert "emacsclient not found" in out["error"]


def test_interrupt_reports_whether_emacs_answers(elate_home: Path) -> None:
    sess = S.start_session("poke", config="bare", cols=80, rows=24)
    assert S.interrupt_session("poke") == {
        "name": "poke", "ui": "tty", "delivered": "raw-C-g",
        "recovered": True, "depth_after": 0}
    # C-g cannot quit a timer; SIGUSR2 breaks it off.
    sess.semantic().eval_form(LOOP)
    time.sleep(0.3)
    assert not sess.semantic().ping(timeout=0.5)
    out = S.interrupt_session("poke")
    assert out["delivered"] == "raw-C-g + SIGUSR2"
    assert out["recovered"] is True and out["depth_after"] == 0


@pytest.mark.parametrize("own", ["nil", "t"])
def test_interrupt_leaves_debug_on_quit_alone(elate_home: Path,
                                              own: str) -> None:
    # SIGUSR2 turns it on; C-g at a prompt then opens the debugger.
    sess = S.start_session("poke", config="bare", cols=80, rows=24)
    sem = sess.semantic()
    value = "(default-toplevel-value 'debug-on-quit)"
    sem.eval_form(f"(set-default-toplevel-value 'debug-on-quit {own})")
    assert sem.eval_form(value)["value"] == own
    # A GUI session gets the signal even if Emacs is not stuck; the first one
    # does not open the debugger then.
    assert gui.signal_pid(sess.emacs_pid, signal.SIGUSR2, comm_hint="emacs")
    assert S._recover_from_usr2(sess) == {"recovered": True, "depth_after": 0}
    assert sem.eval_form(value)["value"] == own
    for _ in range(2):
        sem.eval_form(LOOP)
        time.sleep(0.3)
        out = S.interrupt_session("poke")
        assert out["delivered"] == "raw-C-g + SIGUSR2"
        assert out["recovered"] is True
        assert sem.eval_form(value)["value"] == own
    sem.rpc("keys", "M-x", "events")
    S.wait_prompt(sess, timeout=5)
    sem.rpc("keys", "C-g", "events")
    S.wait_until(sess, "(/= (recursion-depth) 1)", timeout=5)
    assert sem.rpc("idle")["in-debugger"] is (own == "t")


def test_debug_abort_after_the_signal_alone(elate_home: Path) -> None:
    # What `interrupt --signal usr2` does to a GUI session.
    sess = S.start_session("poke", config="bare", cols=80, rows=24)
    sem = sess.semantic()
    sem.eval_form(LOOP)
    time.sleep(0.3)
    assert gui.signal_pid(sess.emacs_pid, signal.SIGUSR2, comm_hint="emacs")
    S.wait_until(sess, "(> (recursion-depth) 0)", timeout=5)
    assert S.debug_session(sess, "show")["in-debugger"] is True
    assert S.debug_session(sess, "abort")["depth-after"] == 0
    assert sem.eval_form(
        "(default-toplevel-value 'debug-on-quit)")["value"] == "nil"


def test_debug_abort_after_a_startup_error(elate_home: Path) -> None:
    # The session never was at the top level before the abort.
    sess = S.start_session(
        "poke", config="bare", cols=80, rows=24,
        evals=["(setq debug-on-quit t debug-on-error t)",
               "(run-at-time 0 nil (lambda () (car 1)))"])
    sem = sess.semantic()
    S.wait_until(sess, "(> (recursion-depth) 0)", timeout=5)
    assert S.debug_session(sess, "abort")["depth-after"] == 0
    assert sem.eval_form(
        "(default-toplevel-value 'debug-on-quit)")["value"] == "t"


def test_interrupt_after_a_raw_quit(elate_home: Path) -> None:
    # The second C-g makes Emacs ask "Auto-save?" on the terminal.
    sess = S.start_session("poke", config="bare", cols=80, rows=24)
    sess.semantic().eval_form(LOOP)
    time.sleep(0.3)
    sess.raw().send_kbd("C-g")
    time.sleep(0.3)
    assert S.interrupt_session("poke")["recovered"] is True
    assert sess.semantic().eval_form("(+ 1 2)")["value"] == "3"
    sess.raw().type_text("typed")
    S.wait_text(sess, "typed", timeout=5)


def test_interrupt_in_the_debugger(
        elate_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sess = S.start_session("poke", config="bare", cols=80, rows=24)
    sess.semantic().eval_form("(run-at-time 0 nil (lambda () (debug)))")
    time.sleep(0.5)
    assert cli.main(["--human", "-s", "poke", "interrupt"]) == 0
    text = capsys.readouterr().out
    assert "sits in the Lisp debugger" in text and "debug abort" in text
    assert "left the debugger" not in text
    assert S.interrupt_session("poke")["in_debugger"] is True


# -- what the reports say ---------------------------------------------------

def test_and_parts(elate_home: Path) -> None:
    sess = S.start_session("parts", config="bare", cols=80, rows=24)

    def parts(form: str) -> list[tuple[str, str]]:
        return [(p["form"], p["value"]) for p in S.and_parts(sess, form)]

    sess.semantic().eval_form("(setq zz-calls 0)")
    assert parts("(and 1 (progn (setq zz-calls (1+ zz-calls)) nil) (error \"x\"))") \
        == [("1", "1"), ("(progn (setq zz-calls (1+ zz-calls)) nil)", "nil")]
    assert sess.semantic().eval_form("zz-calls")["value"] == "1"
    assert parts("; why\n(and t (car 1)) ; tail")[1][1].startswith("error: ")
    assert parts("(or nil (and nil))") == [] == parts("(and t) (and nil)")
    assert "no part is nil" in S.explain_parts(S.and_parts(sess, "(and 1 2)"))
    assert "no part" not in S.explain_parts(S.and_parts(sess, "(and (car 1))"))
    with pytest.raises(S.WaitTimeout) as exc:
        S.wait_until(sess, '(and t (get-buffer "nope"))', timeout=0.3)
    assert str(exc.value).endswith('\n  t => t\n  (get-buffer "nope") => nil')


def test_reports_of_a_failed_run(
        elate_home: Path, tmp_path: Path,
        capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "s.json"
    path.write_text(json.dumps({
        "session": BARE, "defaults": {"on_failure": "next-group"}, "steps": [
            {"eval": '(progn (switch-to-buffer "w") (insert "on screen") 1)'},
            {"group": "one", "wait": "until", "timeout": 0.3,
             "pred": '(and t\n  (get-buffer "nope"))',
             "comment": "nope shows up"},
            {"eval": "1"},
            {"group": "two", "assert": {"eval": "(= 1 2)"}}]}))
    assert cli.main(["--human", "run", str(path)]) == 1
    text = capsys.readouterr().out
    assert '[2/4] wait until (and t (get-buffer "nope")) ... FAIL' in text
    assert "group one: nope shows up" in text
    assert '(get-buffer "nope") => nil' in text
    assert text.count("screen:") == 1 and "| on screen" in text
    assert "--keep-on-failure" in text
    saved = Path(text.split("each failed step: ")[1].splitlines()[0])
    data = json.loads(saved.read_text())
    assert "on screen" in data["steps"][1]["screen"]
    assert data["steps"][1]["state"]["buffer"] == "w"

    assert cli.main(["matrix", str(path), "--format", "junit"]) == 1
    suite = ET.fromstring(capsys.readouterr().out).find("testsuite")
    cases = {c.attrib["name"].split(":", 1)[-1].strip(): c for c in suite}
    assert suite.attrib["tests"] == "3" and suite.attrib["failures"] == "2"
    assert len({c.attrib["classname"] for c in suite}) == 1
    failure = cases["one"].find("failure")
    assert "nope shows up" in failure.text and "=> nil" in failure.text
    assert cases["one"].find("system-err") is not None

    assert cli.main(["--json", "matrix", str(path), "--keep-going"]) == 1
    entry = json.loads(capsys.readouterr().out)["results"][0]
    assert [g["status"] for g in entry["groups"]] == ["FAIL", "FAIL"]
    assert entry["groups"][0]["passed"] == 1      # --keep-going ran it
    assert Path(entry["result_file"]).is_file()
    line = cli._matrix_line(entry, "x")
    assert 'nil: (get-buffer "nope")' in line and "one: FAIL" in line


@pytest.mark.parametrize("options, ran", [
    ({}, ["failed", "not-run", "not-run"]),
    ({"on_failure": "next-group"}, ["failed", "not-run", "ok"]),
    ({"keep_going": True}, ["failed", "ok", "ok"]),
])
def test_mcp_run_script_failure_modes(
        elate_home: Path, tmp_path: Path, options: dict[str, Any],
        ran: list[str]) -> None:
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"session": BARE, "steps": [
        {"group": "one", "assert": {"eval": "nil"}}, {"eval": "1"},
        {"group": "two", "eval": "2"}]}))
    out = json.loads(anyio.run(functools.partial(
        mcp_server.elate_run_script, str(path), **options)))
    assert out["ok"] is True and out["success"] is False
    assert statuses(out) == ran


def test_junit_of_a_failed_startup_is_not_green(
        elate_home: Path, tmp_path: Path,
        capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "s.json"
    path.write_text(json.dumps({
        "session": {**BARE, "eval": ['(error "broken setup")']},
        "steps": [{"group": "bye", "role": "cleanup", "eval": "1"}]}))
    assert cli.main(["run", str(path), "--format", "junit"]) == 1
    suite = ET.fromstring(capsys.readouterr().out)
    assert suite.attrib["failures"] == "1"
    assert "broken setup" in suite.find("testcase/failure").attrib["message"]
