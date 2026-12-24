"""redraw-check, cpu and `profile native`."""

from __future__ import annotations

import functools
import json
import os
import shutil
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

from _gui_probe import GUI_UNAVAILABLE_REASON
from elate import (cli, image, mcp_server, procs, redraw, screenshot,
                   session as S)
from elate import script as SC
from elate.errors import ElateError

Image = pytest.importorskip("PIL.Image")

NO_GUI = GUI_UNAVAILABLE_REASON or (
    None if shutil.which("emacs") else "needs emacs")


@pytest.fixture(scope="module")
def elate_home() -> Iterator[str]:
    root = tempfile.mkdtemp(prefix="el-", dir="/tmp")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ELATE_HOME", root)
        yield root
        for s in S.list_sessions():
            if s["status"] == "running":
                S.stop_session(s["name"])
    shutil.rmtree(root, ignore_errors=True)


# -- the verdict, from made-up pictures ---------------------------------------

class FakeSession:
    ui = "gui"

    def __init__(self, tmp_path: Path) -> None:
        (tmp_path / "log").mkdir()
        self.dir = tmp_path
        self.calls: list[tuple[Any, ...]] = []

    def semantic(self) -> "FakeSession":
        return self

    def rpc(self, fn: str, *args: Any, timeout: float = 0) -> dict[str, Any]:
        self.calls.append((fn, *args))
        return {"redraw": {"captured": False}, "blink-cursor": {"was": True},
                "redraw-step": {"starts": [[1, 0, 0]]}}[fn]


FRAME = {"outer-edges": [0, 0, 50, 60], "native-edges": [0, 10, 50, 60]}


def verdict(stale: bool, late: bool) -> dict[str, Any]:
    return {"stale": stale, "late": late, "failed": stale}


@pytest.mark.parametrize("shots,expected", [
    ("aa" "a", verdict(stale=False, late=False)),
    ("aa" "bb", verdict(stale=True, late=False)),
    ("abb" "b", verdict(stale=False, late=True)),
    ("abcdd" "d", verdict(stale=False, late=True)),
    # An unrelated change at first must not hide the leftovers.
    ("abb" "cc", verdict(stale=True, late=True)),
    # Still changing after the redraw, or never at rest before it.
    ("aa" "bc", None),
    ("abcdef", None),
])
def test_screenshots_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                             shots: str, expected: dict[str, Any] | None) -> None:
    pending = iter(shots)

    def capture(sess: Any, path: Path, size: Any = None) -> None:
        # A 2x capture of the outer frame with one block per shot's letter.
        img = Image.new("RGB", (100, 120), "white")
        img.paste((ord(next(pending)), 0, 0), (20, 40, 30, 50))
        img.save(path)

    monkeypatch.setattr(screenshot, "capture_gui", capture)
    monkeypatch.setattr(image, "frame_geometry", lambda sess: FRAME)
    sess = FakeSession(tmp_path)
    if expected is None:
        with pytest.raises(ElateError, match="keeps changing by itself"):
            redraw.check(sess)
    else:
        got = redraw.check(sess)
        assert {k: got[k] for k in expected} == expected
        assert got["method"] == "screenshot"
        if got["stale"] or got["late"]:
            assert got["box"] == {"x": 10, "y": 10, "w": 5, "h": 5}
            assert got["differing_pixels"] == 100
            assert all(Path(p).is_file() for p in got["images"].values())
    redraws = sess.calls.count(("redraw-step", True))
    assert redraws == (0 if shots == "abcdef" else 1)
    kept = bool(expected and (expected["stale"] or expected["late"]))
    assert bool(list((tmp_path / "log").iterdir())) is kept
    assert sess.calls[1] == ("blink-cursor", False)
    assert sess.calls[-1] == ("blink-cursor", True)


# -- real frames --------------------------------------------------------------

SETUP = """(progn
  (switch-to-buffer "t") (erase-buffer)
  (setq buffer-display-table (make-display-table) cursor-type nil)
  (dotimes (i 15) (insert (format "row %d aaaa bbbb\\n" i)))
  (goto-char (point-min)) (redisplay t) t)"""
# Redisplay does not notice a display table that changes in place.
STALE = "(progn (aset buffer-display-table ?b (vector ?X)) t)"
# The text changes between the first picture and the second redisplay.
LATE = """(progn (setq elate-test-count 0)
  (advice-add 'elate--redisplay :before
    (lambda (&rest _)
      (when (= (setq elate-test-count (1+ elate-test-count)) 2)
        (with-current-buffer "t"
          (save-excursion (goto-char (point-max)) (insert "late")))))
    '((name . late))) t)"""


@pytest.fixture(scope="module", params=["gpu-capture-frame", "screenshot"])
def frame(request: pytest.FixtureRequest, elate_home: str) -> Iterator[Any]:
    if NO_GUI:
        pytest.skip(NO_GUI)
    if request.param == "screenshot" and (
            screenshot.screen_recording_allowed() is False
            or screenshot._macos_capture_blocker()):
        pytest.skip("the screen cannot be captured")
    name = "rd" + request.param[:3]
    # An Emacs with gpu-capture-frame cannot capture with the GPU off.
    env = {"EMACS_GPU_DISABLE": "1"} if request.param == "screenshot" else {}
    sess = S.start_session(name, ui="gui", cols=80, rows=24, env=env,
                           background=sys.platform == "darwin")
    try:
        form = "(and (fboundp 'gpu-capture-frame) t)"
        if request.param != "screenshot" and (
                sess.semantic().eval_form(form)["value"] != "t"):
            pytest.skip("an Emacs without gpu-capture-frame")
        yield SimpleNamespace(sess=sess, name=name, method=request.param)
    finally:
        S.stop_session(name, purge=True)


def evaluate(sess: S.Session, form: str) -> None:
    got = sess.semantic().eval_form(form)
    assert got.get("value") == "t", got


def test_redraw_check_on_a_real_frame(
        frame: Any, capsys: pytest.CaptureFixture[str]) -> None:
    evaluate(frame.sess, SETUP)
    clean = redraw.check(frame.sess)
    assert (clean["stale"], clean["late"], clean["method"]) == (
        False, False, frame.method), clean

    evaluate(frame.sess, STALE)
    assert cli.main(["--json", "-s", frame.name, "redraw-check"]) == 1
    got = json.loads(capsys.readouterr().out)
    assert got["ok"] is False and got["stale"] and not got["late"]
    assert got["starts_moved"] is False
    # The b's: four characters in the right half of "row N aaaa bbbb".
    char = frame.sess.semantic().eval_form("(frame-char-width)")["value"]
    assert 10 * int(char) <= got["box"]["x"] <= 13 * int(char)
    assert got["box"]["w"] <= 6 * int(char)
    assert Path(got["images"]["diff"]).is_file()
    # The redraw repaired it.
    assert cli.main(["--json", "-s", frame.name, "redraw-check"]) == 0


@pytest.mark.skipif(sys.platform != "darwin", reason="needs a title bar")
def test_redraw_check_ignores_the_title_bar(
        frame: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    if frame.method != "screenshot":
        pytest.skip("gpu-capture-frame leaves the title bar out")
    real, shades = screenshot.capture_gui, iter(range(0, 250, 20))

    def capture(sess: S.Session, path: Path, *args: Any) -> None:
        real(sess, path, *args)
        with Image.open(path) as img:
            img.load()
        img.paste((next(shades),) * 3 + (255,), (40, 10, 200, 20))
        img.save(path)
    monkeypatch.setattr(screenshot, "capture_gui", capture)
    got = redraw.check(frame.sess)
    assert not got["stale"] and not got["late"], got


def test_redraw_check_refuses_a_frame_emacs_does_not_draw(frame: Any) -> None:
    evaluate(frame.sess, "(progn (make-frame-invisible nil t) t)")
    try:
        with pytest.raises(ElateError, match="iconified or invisible"):
            redraw.check(frame.sess)
    finally:
        evaluate(frame.sess, "(progn (make-frame-visible) t)")


def test_a_frame_the_gpu_does_not_draw_is_left_to_screenshots(
        frame: Any, tmp_path: Path) -> None:
    if frame.method == "screenshot":
        pytest.skip("covered by every other test")
    evaluate(frame.sess, "(progn (advice-add 'gpu-capture-frame :override"
                         " #'ignore) t)")
    try:
        got = frame.sess.semantic().rpc(
            "redraw", *(str(tmp_path / n) for n in "abc"))
    finally:
        evaluate(frame.sess, "(progn (advice-remove 'gpu-capture-frame"
                             " #'ignore) t)")
    assert got == {"captured": False}


def test_redraw_check_through_mcp(frame: Any) -> None:
    evaluate(frame.sess, SETUP)
    evaluate(frame.sess, STALE)
    out = json.loads(anyio.run(mcp_server.elate_redraw_check, frame.name))
    assert out["ok"] is False and out["stale"], out
    assert out["summary"].startswith("stale: a full redraw changes")


def test_redraw_assertion_in_a_scenario(frame: Any, tmp_path: Path) -> None:
    script = {"steps": [{"eval": SETUP}, {"assert": {"redraw": True}},
                        {"eval": STALE}, {"assert": {"redraw": True}}]}
    result = SC.run_scenario(script, base_dir=tmp_path, session=frame.sess)
    assert [s["status"] for s in result["steps"]] == [
        "ok", "ok", "ok", "failed"]
    assert "a full redraw changes" in result["steps"][3]["error"]


def test_late_display_fails_only_without_timers_in_between(frame: Any) -> None:
    evaluate(frame.sess, SETUP)
    evaluate(frame.sess, LATE)
    try:
        got = redraw.check(frame.sess)
    finally:
        evaluate(frame.sess, "(progn (advice-remove 'elate--redisplay 'late) t)")
    assert got["late"] and not got["stale"], got
    assert got["failed"] is (frame.method == "gpu-capture-frame")


# -- cpu and the native profile -----------------------------------------------

BUSY = """(progn (setq busy (run-at-time 0 0.02 (lambda ()
  (let ((end (+ (float-time) 0.01))) (while (< (float-time) end)))))) t)"""


@pytest.fixture(scope="module")
def tty(elate_home: str) -> Iterator[S.Session]:
    if not shutil.which("emacs") or not shutil.which("tmux"):
        pytest.skip("needs emacs and tmux")
    yield S.start_session("rdtty")
    S.stop_session("rdtty", purge=True)


def test_cpu_counts_timers_and_child_processes(
        tty: S.Session, capsys: pytest.CaptureFixture[str]) -> None:
    idle = S.cpu_usage(tty, 1.0)
    evaluate(tty, BUSY)
    evaluate(tty, "(progn (start-process \"spin\" nil \"sh\" \"-c\""
                  " \"while :; do :; done\") t)")
    try:
        assert cli.main(["--json", "-s", "rdtty", "cpu", "--secs", "1"]) == 0
        busy = json.loads(capsys.readouterr().out)
    finally:
        evaluate(tty, "(progn (cancel-timer busy)"
                      " (delete-process \"spin\") t)")
    assert idle["emacs_cpu_seconds"] < 0.15
    assert busy["emacs_cpu_seconds"] > idle["emacs_cpu_seconds"] + 0.1
    child = [p for p in busy["processes"] if "while :" in p["command"]]
    assert child and child[0]["cpu_seconds"] > 0.3 and not child[0]["emacs"]
    assert busy["total_cpu_seconds"] > busy["emacs_cpu_seconds"] + 0.3


def test_cpu_counts_children_that_end_meanwhile(tty: S.Session) -> None:
    spin = "i=0; while [ $i -lt 40000 ]; do i=$((i+1)); done"
    # The pause after each run keeps Emacs responsive on a slow machine.
    evaluate(tty, "(progn (defun brief ()"
                  f" (call-process \"sh\" nil nil nil \"-c\" \"{spin}\")"
                  " (setq brief (run-at-time 0.1 nil #'brief))) (brief) t)")
    try:
        got = json.loads(anyio.run(mcp_server.elate_cpu, "rdtty", 1.0))
    finally:
        evaluate(tty, "(progn (cancel-timer brief) t)")
    emacs = next(p for p in got["processes"] if p["emacs"])
    assert emacs["ended_children_cpu_seconds"] > 0.05, got
    assert got["total_cpu_seconds"] > got["emacs_cpu_seconds"] + 0.05


def test_cpu_counts_only_what_was_used_meanwhile(
        tty: S.Session, monkeypatch: pytest.MonkeyPatch) -> None:
    emacs, ended, foreign = tty.emacs_pid, -2, -3
    table = {pid: procs.Proc(pid, ppid, 1, 0.0, "x") for pid, ppid in [
        (emacs, 1), (ended, emacs), (foreign, emacs)]}
    trees = iter([[emacs, ended, foreign], [emacs, foreign]])
    # The ended child used 3 s before the start and 1 s after it.
    used = {emacs: iter([(1.0, 5.0), (1.5, 9.0)]),
            ended: iter([(3.0, 0.0), None]), foreign: iter([None, None])}
    monkeypatch.setattr(S, "session_processes", lambda *_, **__: [
        table[pid] for pid in next(trees)])
    monkeypatch.setattr(S.procs, "cpu_seconds", lambda pid: next(used[pid]))
    got = S.cpu_usage(tty, 0.01)
    assert got["emacs_cpu_seconds"] == 0.5
    assert got["processes"][0]["ended_children_cpu_seconds"] == 1.0
    assert got["total_cpu_seconds"] == 1.5
    assert [p["pid"] for p in got["unreadable"]] == [foreign]


def test_a_measured_session_is_not_idle(
        tty: S.Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(S, "_TOUCH_EVERY", 0.05)
    log = tty.dir / "log" / "transcript.jsonl"
    with S._kept_active(tty):
        os.utime(log, (1.0, 1.0))
        time.sleep(0.3)
        assert time.time() - S._last_activity(tty) < 5
    os.utime(log, (1.0, 1.0))
    time.sleep(0.2)
    assert S._last_activity(tty) == 1.0


def test_values_out_of_range_are_usage_errors(tty: S.Session) -> None:
    for args in (["cpu"], ["profile", "native"]):
        assert cli.main(["-s", "rdtty", *args, "--secs", "0"]) == 2


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS's sample")
def test_profile_native(tty: S.Session,
                        capsys: pytest.CaptureFixture[str]) -> None:
    evaluate(tty, BUSY)
    try:
        assert cli.main(["--json", "-s", "rdtty", "profile", "native",
                         "--secs", "1"]) == 0
        again = json.loads(anyio.run(functools.partial(
            mcp_server.elate_profile, "rdtty", "native", secs=1)))
    finally:
        evaluate(tty, "(progn (cancel-timer busy) t)")
    got = json.loads(capsys.readouterr().out)
    assert again["ok"] and again["samples"] > 100 and again["functions"]
    percent = {f["name"]: f["percent"] for f in got["functions"]}
    assert percent["main"] == 100.0
    assert 10 < percent["timer_check"] < 100
    assert Path(got["file"]).stat().st_size > 1000


@pytest.mark.parametrize("args,error", [
    (["profile", "native", "(foo)"], "takes no form"),
    (["profile", "native", "--mem"], "takes no --cpu/--mem"),
    (["profile", "report", "--secs", "3"], "applies to 'profile native'"),
])
def test_profile_options_that_do_not_apply(
        tty: S.Session, capsys: pytest.CaptureFixture[str],
        args: list[str], error: str) -> None:
    assert cli.main(["--json", "-s", "rdtty", *args]) == 1
    assert error in json.loads(capsys.readouterr().out)["error"]
