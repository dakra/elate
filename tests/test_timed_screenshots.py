"""`screenshot --at MS,... [--after FORM]`, and what a GUI session does with
the user's clipboard."""

from __future__ import annotations

import functools
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anyio
import pytest

from _gui_probe import GUI_UNAVAILABLE_REASON
from elate import cli, image, mcp_server, sandbox, screenshot as shot, session as S
from elate import script as SC
from elate.errors import EvalTimeout, UsageError
from elate.semantic import SemanticChannel

Image = pytest.importorskip("PIL.Image")

MAC = sys.platform == "darwin"
NO_GUI = GUI_UNAVAILABLE_REASON or (
    None if shutil.which("emacs") else "needs emacs")
CAN_CAPTURE = (shot.screen_recording_allowed() is not False
               and shot._macos_capture_blocker() is None)
needs_capture = pytest.mark.skipif(
    not CAN_CAPTURE, reason="the screen cannot be captured")


@pytest.fixture(scope="module")
def sess() -> Iterator[S.Session]:
    if NO_GUI:
        pytest.skip(NO_GUI)
    root = tempfile.mkdtemp(prefix="el-", dir="/tmp")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ELATE_HOME", root)
        sess = S.start_session("timed", ui="gui", cols=60, rows=20,
                               background=MAC)
        if CAN_CAPTURE:
            # macOS can take seconds to show the first changes of a window,
            # and the second one can be late although the first one shows.
            deadline = time.time() + 20
            for want in ("blue", "red"):
                sess.semantic().eval_form(
                    f"(set-face-background 'default \"{want}\")")
                while color(image.gui_screenshot(sess, Path(root, "first.png"))
                            ["path"]) != want and time.time() < deadline:
                    time.sleep(0.2)
        yield sess
        S.stop_session("timed")
    shutil.rmtree(root, ignore_errors=True)


def run(capsys: pytest.CaptureFixture[str], *args: str,
        ) -> tuple[int, dict[str, Any]]:
    code = cli.main(["--json", "-s", "timed", "screenshot", *args])
    out = capsys.readouterr()
    return code, json.loads(out.out or "null") or {"stderr": out.err}


def lateness(sess: S.Session, ahead: float) -> float:
    """How late a form begins that is to begin AHEAD seconds from now."""
    at = time.time() + ahead
    return sess.semantic().eval_form("7", at=at)["started"] - at


def color(path: str) -> str:
    with Image.open(path) as img:
        r, _g, b = image.to_srgb(img).convert("RGB").getpixel(
            (img.width // 2, img.height * 3 // 4))
    return "red" if r > 150 > b else "blue" if b > 150 > r else "other"


# -- timed pictures -----------------------------------------------------------

@needs_capture
def test_pictures_follow_the_form(sess: S.Session, tmp_path: Path,
                                  capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run(capsys, "-o", str(tmp_path / "s.png"),
                    "--at", "1000,3000", "--after", """
      (set-face-background 'default "#0000ff")
      (run-at-time 2 nil (lambda ()
                           (set-face-background 'default "#ff0000")))
      'started""")
    assert code == 0 and out["value"] == "started", out
    first, second = out["pictures"]
    assert first["path"].endswith("/s-1000ms.png")
    assert second["path"].endswith("/s-3000ms.png")
    assert [color(p["path"]) for p in (first, second)] == ["blue", "red"], out
    for picture in (first, second):
        assert picture["taken_ms"] > picture["at_ms"] - 100
        assert picture["scale"] >= 1


@needs_capture
def test_pictures_are_taken_while_the_form_runs(
        sess: S.Session, tmp_path: Path,
        capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run(capsys, "-o", str(tmp_path / "s.png"), "--at", "1000",
                    "--region", "0,100,100,50", "--after", """
      (set-face-background 'default "#ff0000") (redisplay) (sleep-for 2.5)
      (set-face-background 'default "#0000ff") (redisplay)""")
    assert code == 0, out
    [picture] = out["pictures"]
    assert color(picture["path"]) == "red", out
    assert picture["height"] == 50 * picture["scale"]


@needs_capture
@pytest.mark.skipif(not MAC, reason="child frames are windows on macOS")
def test_a_child_frame_is_in_the_picture(
        sess: S.Session, tmp_path: Path,
        capsys: pytest.CaptureFixture[str]) -> None:
    sess.semantic().eval_form("(set-face-background 'default \"#0000ff\")")
    code, out = run(capsys, "-o", str(tmp_path / "s.png"),
                    "--at", "1000,3000", "--after", """
      (let ((child (make-frame `((parent-frame . ,(selected-frame))
                                 (minibuffer . nil) (undecorated . t)
                                 (left . 0) (top . 0.5)
                                 (width . 60) (height . 9)
                                 (background-color . "#ff0000")))))
        (run-at-time 2 nil #'delete-frame child) t)""")
    assert code == 0, out
    assert [color(p["path"]) for p in out["pictures"]] == ["red", "blue"], out


@needs_capture
def test_a_failing_form_keeps_its_pictures(
        sess: S.Session, tmp_path: Path,
        capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run(capsys, "-o", str(tmp_path / "s.png"), "--at", "0",
                    "--after", '(error "boom")')
    assert code == 1 and out["ok"] is False and out["error"] == "boom"
    assert Path(out["pictures"][0]["path"]).is_file()
    assert cli.main(["--human", "-s", "timed", "screenshot", "-o",
                     str(tmp_path / "s.png"), "--at", "0",
                     "--after", '(message "note") 5']) == 0
    assert capsys.readouterr().out.endswith("value: 5\nmessages:\nnote\n")


@needs_capture
def test_a_stuck_form_keeps_its_pictures(
        sess: S.Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    def stuck(*_: Any, **__: Any) -> None:
        raise EvalTimeout("timed out")
    monkeypatch.setattr(SemanticChannel, "eval_form", stuck)
    code, out = run(capsys, "-o", str(tmp_path / "s.png"), "--at", "0",
                    "--after", "(while t)")
    assert code == 1 and "elate -s timed interrupt" in out["error"]
    assert Path(out["pictures"][0]["path"]).is_file()


@needs_capture
@pytest.mark.parametrize("form", [
    "(sleep-for 1.5) (kill-emacs)", "(run-at-time 1.5 nil #'kill-emacs)"])
def test_an_emacs_that_dies_keeps_its_pictures(
        sess: S.Session, tmp_path: Path, form: str) -> None:
    dies = S.start_session("dies", ui="gui", background=MAC)
    try:
        out = image.gui_series(dies, tmp_path / "s.png", [0, 3000], after=form)
        assert out["session_died"] and "session died" in out["error"], out
        assert Path(out["pictures"][0]["path"]).is_file()
        assert "error" in out["pictures"][1]
    finally:
        S.stop_session("dies")


@needs_capture
@pytest.mark.skipif(not MAC, reason="macOS capture")
def test_a_window_that_goes_away_costs_only_its_pictures(
        sess: S.Session, tmp_path: Path,
        capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run(capsys, "-o", str(tmp_path / "s.png"),
                    "--at", "0,1000,2500", "--after", """
      (run-at-time 0.4 nil #'make-frame-invisible nil t)
      (run-at-time 1.4 nil #'make-frame-visible) 'done""")
    assert code == 1 and out["value"] == "done"
    assert out["error"].startswith("1 of 3 pictures failed: no on-screen")
    assert ["path" in p for p in out["pictures"]] == [True, False, True]


@needs_capture
def test_a_wrong_crop_fails_before_the_form_runs(
        sess: S.Session, tmp_path: Path,
        capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run(capsys, "-o", str(tmp_path / "s.png"), "--at", "0",
                    "--region", "0,0,9000,50", "--after", "(setq elate-ran t)")
    assert code == 1 and "outside the frame" in out["error"]
    assert sess.semantic().eval_form("(boundp 'elate-ran)")["value"] == "nil"


@needs_capture
def test_a_late_start_is_an_error(
        sess: S.Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(image, "_eval_at", lambda _s, _f, start, *_: {
        "value": "1", "started": start + 1})
    code, out = run(capsys, "-o", str(tmp_path / "s.png"), "--at", "0",
                    "--after", "1")
    assert code == 1 and "1000 ms late" in out["error"]
    assert out["pictures"][0]["taken_ms"] < -500


@pytest.mark.skipif(not MAC, reason="macOS's taskpolicy")
def test_a_background_emacs_begins_the_form_in_time(sess: S.Session) -> None:
    pid = str(sess.emacs_pid)
    late: list[float] = []

    def median() -> float:
        for _ in range(3):
            late.append(lateness(sess, 0.4))
        return sorted(late[-3:])[1]
    subprocess.run(["taskpolicy", "-b", "-p", pid], check=True)
    try:
        # A busy machine delays a background process as well.
        assert any(0 <= median() < 0.01 for _ in range(4)), late
    finally:
        subprocess.run(["taskpolicy", "-B", "-p", pid], check=True)


def test_constant_process_output_does_not_delay_the_form(
        sess: S.Session) -> None:
    pid = sess.semantic().eval_form("""(process-id (make-process
      :name "elate-yes" :command '("yes") :noquery t :filter (lambda (&rest _)
        (let ((end (+ (float-time) 0.002))) (while (< (float-time) end))))))
      """)["value"]
    try:
        assert 0 <= lateness(sess, 1.0) < 0.2
    finally:
        os.kill(int(pid), signal.SIGKILL)


@needs_capture
def test_without_a_form_the_times_count_from_now(
        sess: S.Session, tmp_path: Path,
        capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run(capsys, "-o", str(tmp_path / "s.png"), "--at", "0,300")
    assert code == 0 and "value" not in out
    assert out["pictures"][1]["taken_ms"] >= 250


@needs_capture
def test_a_replay_evaluates_the_form(sess: S.Session, tmp_path: Path,
                                     capsys: pytest.CaptureFixture[str],
                                     ) -> None:
    run(capsys, "-o", str(tmp_path / "s.png"), "--at", "0", "--after",
        "(setq elate-test-replayed t)")
    form, picture = SC.export_script(sess)["steps"][-2:]
    assert form["eval"] == "(setq elate-test-replayed t)"
    assert picture["screenshot"].endswith("/s-0ms.png") and picture["skip"]


@needs_capture
def test_same_picture_as_a_single_screenshot(
        sess: S.Session, tmp_path: Path,
        capsys: pytest.CaptureFixture[str]) -> None:
    sess.semantic().eval_form("(blink-cursor-mode -1)")
    run(capsys, "-o", str(tmp_path / "one.png"))
    run(capsys, "-o", str(tmp_path / "timed.png"), "--at", "0")
    assert image.compare(tmp_path / "timed-0ms.png", tmp_path / "one.png",
                         tolerance=2)["match"]


@needs_capture
def test_close_pictures_are_in_order(sess: S.Session, tmp_path: Path) -> None:
    out = image.gui_series(sess, tmp_path / "s.png", list(range(0, 480, 40)))
    assert out["ok"], out
    taken = [p["taken_ms"] for p in out["pictures"]]
    assert taken == sorted(taken)


@needs_capture
@pytest.mark.parametrize("error", [
    subprocess.TimeoutExpired("screencapture", 15), KeyError("race")])
def test_a_failed_capture_costs_only_its_picture(
        sess: S.Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        error: Exception) -> None:
    name = "_capture_macos" if MAC else "_capture_x11"
    real = getattr(shot, name)

    def capture(*args: Any) -> None:
        if any(str(a).endswith("s-100ms.png") for a in args):
            raise error
        real(*args)
    monkeypatch.setattr(shot, name, capture)
    out = image.gui_series(sess, tmp_path / "s.png", [0, 100, 200], after="7")
    assert not out["ok"] and out["value"] == "7"
    assert ["path" in p for p in out["pictures"]] == [True, False, True]
    assert type(error).__name__ in out["error"]


@needs_capture
@pytest.mark.skipif(not MAC, reason="X11 asks Emacs for the window")
def test_pictures_of_a_busy_emacs(sess: S.Session, tmp_path: Path) -> None:
    sess.semantic().eval_form("""(run-at-time 0.1 nil (lambda ()
      (let ((end (+ (float-time) 8))) (while (< (float-time) end)))))""")
    time.sleep(0.5)
    begin = time.time()
    try:
        out = image.gui_series(sess, tmp_path / "s.png", [0, 300])
        assert out["ok"] and time.time() - begin < 7
    finally:
        S.wait_idle(sess, timeout=20)


@needs_capture
def test_a_form_waits_for_a_busy_emacs(sess: S.Session, tmp_path: Path) -> None:
    sess.semantic().eval_form("""(run-at-time 0.1 nil (lambda ()
      (let ((end (+ (float-time) 2))) (while (< (float-time) end)))))""")
    time.sleep(0.3)
    out = image.gui_series(sess, tmp_path / "s.png", [0], after="7")
    assert out["ok"] and out["value"] == "7", out


@needs_capture
def test_a_form_that_cannot_be_sent_is_an_error(sess: S.Session,
                                                tmp_path: Path) -> None:
    out = image.gui_series(sess, tmp_path / "s.png", [0], after='"\udcff"')
    assert not out["ok"] and "UnicodeEncodeError" in out["error"]


@needs_capture
def test_a_resized_frame_keeps_the_scale(sess: S.Session,
                                         tmp_path: Path) -> None:
    out = image.gui_series(sess, tmp_path / "s.png", [0, 1200], after="""
      (run-at-time 0.5 nil #'set-frame-size nil 50 15)""")
    assert out["ok"] and out["pictures"][1]["scale"] >= 1, out
    sess.semantic().eval_form("(set-frame-size nil 60 20)")


@needs_capture
def test_mcp_returns_every_picture(sess: S.Session) -> None:
    text, *pictures = anyio.run(functools.partial(
        mcp_server.elate_screenshot, "timed", at=[0, 200], after="(+ 1 2)"))
    out = json.loads(text)
    assert out["ok"] and out["value"] == "3", out
    assert [str(p.path) for p in pictures] == [
        p["path"] for p in out["pictures"]]
    text, *pictures = anyio.run(functools.partial(
        mcp_server.elate_screenshot, "timed", at=[0], after='(error "boom")'))
    out = json.loads(text)
    assert out["error"] == "boom" and "state" in out and len(pictures) == 1
    log = (sess.dir / "log" / "transcript.jsonl").read_text().splitlines()
    assert [e.get("via") for e in map(json.loads, log) if e["event"] in (
        "eval", "eval-result", "screenshot")][-3:] == ["mcp"] * 3
    assert "after needs at" in anyio.run(functools.partial(
        mcp_server.elate_screenshot, "timed", after="t"))


@pytest.mark.parametrize("times", ["", "x", "5,3", "5,5", "-1", "60001",
                                   ",".join(map(str, range(21)))])
def test_bad_times(times: str) -> None:
    with pytest.raises(UsageError):
        image.gui_series(None, Path("s.png"),  # type: ignore[arg-type]
                         image.parse_times(times))


def test_after_needs_at(sess: S.Session,
                        capsys: pytest.CaptureFixture[str]) -> None:
    assert run(capsys, "--after", "t")[0] == 2


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_times_are_for_gui_sessions(sess: S.Session,
                                    capsys: pytest.CaptureFixture[str]) -> None:
    S.start_session("tty")
    try:
        assert cli.main(["-s", "tty", "screenshot", "--at", "0"]) == 1
        assert "GUI screenshots only" in capsys.readouterr().out
    finally:
        S.stop_session("tty")


# -- the user's clipboard -----------------------------------------------------

@pytest.mark.parametrize("config", ["minimal", "bare", "init-file"])
def test_the_users_code_can_enable_the_clipboard(tmp_path: Path,
                                                 config: str) -> None:
    init = tmp_path / "my-init.el"
    init.write_text("")
    args = sandbox.build_sandbox(
        tmp_path / "s", ui="gui", config=config, evals=["(inline-marker)"],
        init_file=str(init) if config == "init-file" else None)
    startup = (" ".join(args) if config == "bare"
               else (tmp_path / "s/init/init.el").read_text())
    off = startup.index("(setq select-enable-clipboard nil)")
    assert off < startup.index("(inline-marker)")
    if config == "init-file":
        assert off < startup.index("my-init.el")


def test_kill_and_yank_leave_the_clipboard_alone(sess: S.Session) -> None:
    reply = sess.semantic().eval_form("""
      (let (sent)
        (cl-letf (((symbol-function 'gui-set-selection)
                   (lambda (&rest args) (push args sent)))
                  ((symbol-function 'gui-get-selection)
                   (lambda (&rest _) "copied by the user")))
          (kill-new "killed in the test")
          (list sent (current-kill 0))))""", json_result=True)
    assert reply["value"] == [None, "killed in the test"], reply
