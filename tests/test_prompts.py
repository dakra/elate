"""Prompts and what is drawn around them: keys that end at a prompt, text
that comes from overlays, the selected candidate, child frame geometry."""

from __future__ import annotations

import json
import shutil
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from elate import cli
from elate import eld
from elate import session as S
from elate.errors import RpcError

NAME = "prompts"

SETUP = """
(progn
  (defvar answers nil)
  (defun ask (&rest prompts)
    (setq answers nil)
    (dolist (prompt prompts)
      (push (read-string prompt nil nil "default") answers)))
  (defun ask-one () (interactive) (ask "Name: "))
  (defun ask-two () (interactive) (ask "First: " "Second: "))
  (defun ask-yes () (interactive) (setq answers (list (y-or-n-p "Sure? "))))
  (defun ask-nested () (interactive) (execute-kbd-macro (kbd "<f5>")))
  (defun ask-auto (append)
    (interactive (list t))
    (minibuffer-with-setup-hook
        (lambda ()
          (add-hook 'post-command-hook
                    (lambda ()
                      (when (equal (minibuffer-contents) "ab")
                        (exit-minibuffer)))
                    append t))
      (ask "Auto: ")))
  (defun ask-auto-first () (interactive) (ask-auto nil))
  (keymap-global-set "<f5>" #'ask-one)
  (keymap-global-set "<f6>" #'ask-two)
  (keymap-global-set "<f7>" #'ask-yes)
  (keymap-global-set "<f8>" #'ask-nested)
  (keymap-global-set "<f9>" #'ask-auto)
  (keymap-global-set "<f12>" #'ask-auto-first)
  (defun drawn (string)
    "The text of a window that shows STRING, a buffer with overlays."
    (switch-to-buffer (get-buffer-create "drawn"))
    (fundamental-mode)
    (remove-overlays)
    (erase-buffer)
    (insert string))
  (defun over (beg end &rest props)
    (let ((ov (make-overlay beg end)))
      (while props (overlay-put ov (pop props) (pop props)))
      ov))
  t)
"""


@pytest.fixture(scope="module")
def sess() -> Iterator[S.Session]:
    mp = pytest.MonkeyPatch()
    root = tempfile.mkdtemp(prefix="el-", dir="/tmp")  # short: socket paths
    mp.setenv("ELATE_HOME", root)
    try:
        sess = S.start_session(NAME, config="bare", cols=80, rows=24)
        assert ev(sess, SETUP) == "t"
        yield sess
        S.stop_session(NAME)
    finally:
        mp.undo()
        shutil.rmtree(root, ignore_errors=True)


def ev(sess: S.Session, form: str) -> str:
    data = sess.semantic().eval_form(form)
    assert data["error"] is None, data
    return data["value"]


def keys(sess: S.Session, keys: str, method: str = "macro") -> dict[str, Any]:
    return sess.semantic().rpc("keys", keys, method)


# -- keys that end at a prompt ----------------------------------------------

@pytest.mark.parametrize("seq, prompt", [
    ("<f5>", "Name: "),
    ("<f5> a b", "Name: "),
    ("<f5> a C-x", "Name: "),        # half of a key sequence
    ("<f6> a RET", "Second: "),
    ("<f7>", "Sure? (y or n) "),
    ("<f9> a", "Auto: "),
    ("M-x", "M-x "),
    ("C-x C-f n o p e", "Find file: "),
])
def test_keys_that_end_at_a_prompt_cancel_it(
        sess: S.Session, seq: str, prompt: str) -> None:
    ev(sess, "(progn (switch-to-buffer \"*scratch*\")"
             " (setq answers 'untouched))")
    with pytest.raises(RpcError, match="input ended at the prompt") as exc:
        keys(sess, seq)
    assert f'"{prompt}"' in str(exc.value) and "--events" in str(exc.value)
    assert ev(sess, "(list (member \"default\" (ensure-list answers))"
                    " (minibuffer-depth) (buffer-name (window-buffer)))") \
        == '(nil 0 "*scratch*")'
    leftover = ev(sess, "(list minibuffer-setup-hook minibuffer-exit-hook)")
    assert "elate--keys-ended" not in leftover


def test_keys_that_end_at_a_prompt_kill_no_buffer(sess: S.Session) -> None:
    ev(sess, '(progn (switch-to-buffer "precious") (insert "text")'
             " (set-buffer-modified-p nil))")
    with pytest.raises(RpcError, match="Kill buffer"):
        keys(sess, "C-x k")
    assert ev(sess, '(buffer-live-p (get-buffer "precious"))') == "t"
    keys(sess, "C-x k RET")
    assert ev(sess, '(get-buffer "precious")') == "nil"


@pytest.mark.parametrize("seq, answers", [
    ("<f5> RET", '("default")'),
    ("<f5> a b RET", '("ab")'),
    ("<f6> a RET b RET", '("b" "a")'),
    ("<f7> y", "(t)"),
    ("<f9> a b", '("ab")'),          # the prompt accepts by itself
    ("<f12> a b", '("ab")'),
    ("<f8>", '("default")'),         # a macro in the code under test
])
def test_answered_prompts_are_left_alone(
        sess: S.Session, seq: str, answers: str) -> None:
    assert keys(sess, seq)["delivered"] == "macro"
    assert ev(sess, "answers") == answers


def test_error_names_the_innermost_prompt(sess: S.Session) -> None:
    ev(sess, "(setq enable-recursive-minibuffers t)")
    try:
        with pytest.raises(RpcError, match='at the prompt "M-x "'):
            keys(sess, "<f5> M-x")
        assert ev(sess, "(minibuffer-depth)") == "0"
    finally:
        ev(sess, "(setq enable-recursive-minibuffers nil)")


def test_keys_that_quit_the_prompt(sess: S.Session) -> None:
    assert keys(sess, "<f5> a C-g")["delivered"] == "macro"
    assert ev(sess, "(list answers (minibuffer-depth))") == "(nil 0)"


def test_keys_in_a_prompt_that_was_open_before(sess: S.Session) -> None:
    keys(sess, "<f5>", "events")
    S.wait_prompt(sess)
    keys(sess, "a b")
    assert S.wait_prompt(sess)["contents"] == "ab"
    keys(sess, "RET", "events")
    S.wait_idle(sess)
    assert ev(sess, "answers") == '("ab")'


def test_a_click_that_ends_at_a_prompt_cancels_it(sess: S.Session) -> None:
    ev(sess, "(progn (drawn \"click\") (setq answers 'untouched)"
             " (local-set-key [mouse-1] #'ask-one))")
    with pytest.raises(RpcError, match="input ended at the prompt"):
        S.mouse_event(sess, action="click", buffer="drawn", line=1, col=1)
    assert ev(sess, "(list answers (minibuffer-depth))") == "(nil 0)"


def test_cli_reports_the_cancelled_prompt(
        sess: S.Session, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--json", "-s", NAME, "keys", "<f5>",
                     "--then", "state"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and "Name: " in out["error"]


# -- displayed text ---------------------------------------------------------

@pytest.mark.parametrize("form, text", [
    ('(drawn "plain\\n")', "plain\n"),
    # an empty overlay, strings on both sides, as in vertico
    ('(progn (drawn "ab") (over 1 1 \'before-string "1/2 ")'
     ' (over 3 3 \'after-string "\\ncand1\\ncand2"))', "1/2 ab\ncand1\ncand2"),
    ('(progn (drawn "abcd") (over 2 4 \'before-string "<" \'after-string ">"))',
     "a<bc>d"),
    # both ends at one place: after-strings first, then by priority
    ('(progn (drawn "ab") (over 1 2 \'after-string "A")'
     ' (over 1 2 \'after-string "B" \'priority 5)'
     ' (over 2 3 \'before-string "C") (over 2 3 \'before-string "D"'
     " 'priority 5))", "aBACDb"),
    ('(progn (drawn "abcd") (over 2 4 \'display "XYZ"))', "aXYZd"),
    ('(drawn (concat "a" (propertize "bc" \'display "x") "d"))', "axd"),
    ('(drawn (concat "a" (propertize " " \'display \'(space :width 3)) "d"))',
     "a d"),
    ('(drawn (concat "a" (propertize "bc" \'invisible t) "d"))', "ad"),
    ('(progn (drawn "abcd") (add-to-invisibility-spec \'(fold . t))'
     " (over 2 4 'invisible 'fold))", "a...d"),
    # text under a display property that does not replace it
    ('(drawn (concat "x" (propertize "_{" \'invisible t \'display \'(raise -1))'
     ' (propertize "ab" \'display \'(raise -1))))', "xab"),
    ('(progn (drawn (propertize "abcd" \'display \'(raise 1)))'
     ' (over 3 3 \'after-string "!"))', "ab!cd"),
    # a display string shows even where the text is invisible
    ('(drawn (concat "a" (propertize "bc" \'display "X" \'invisible t) "d"))',
     "aXd"),
    # a fold right after other hidden text keeps its ellipsis
    ('(progn (drawn (concat "a" (propertize "bc" \'invisible t) "de"))'
     " (add-to-invisibility-spec '(fold . t)) (over 4 6 'invisible 'fold))",
     "a..."),
    # an overlay that hides its text shows its strings after the ellipsis
    ('(progn (drawn "abcd") (add-to-invisibility-spec \'(fold . t))'
     " (over 2 4 'invisible 'fold 'before-string \"<P\" 'after-string \"Q>\"))",
     "a...<PQ>d"),
    # a replaced overlay inside another one
    ('(progn (drawn "abcdef") (over 2 6 \'display "[N]")'
     ' (over 3 4 \'display "[O]" \'priority 1))', "a[N]f"),
    # a hidden overlay hides the strings of the ones inside it
    ('(progn (drawn "abcdef") (over 2 6 \'invisible t)'
     ' (over 3 4 \'before-string "no" \'after-string "no"))', "af"),
    # a fringe bitmap or margin text is not part of the text
    ('(progn (drawn "ab") (over 1 1 \'before-string'
     " (propertize \"!\" 'display '(left-fringe question-mark)))"
     " (over 2 2 'before-string"
     " (propertize \"!\" 'display '((margin left-margin) \"M\"))))", "ab"),
    # an overlay for another window
    ('(progn (drawn "ab") (over 1 1 \'before-string "no"'
     " 'window (minibuffer-window)))", "ab"),
])
def test_window_text_is_what_is_displayed(
        sess: S.Session, form: str, text: str) -> None:
    ev(sess, f"(progn (delete-other-windows) {form} t)")
    assert sess.semantic().rpc("screen") == {
        "windows": [{"buffer": "drawn", "text": text}]}
    assert sess.semantic().rpc("state")["windows"]["text"] == text


def test_text_of_a_huge_window_is_cut(sess: S.Session) -> None:
    ev(sess, '(progn (drawn (make-string 300000 ?x)) (setq truncate-lines t)'
             ' (goto-char 1) (redisplay t))')
    start = time.monotonic()
    text = sess.semantic().rpc("screen")["windows"][0]["text"]
    assert text.endswith("...[truncated]") and len(text) < 40_000
    assert time.monotonic() - start < 5


def test_many_overlays_and_properties_take_little_time(
        sess: S.Session) -> None:
    ev(sess, "(progn (drawn \"\") (dotimes (i 20000)"
             "  (insert (propertize \"ab\" 'face (if (cl-evenp i) 'bold 'italic)"
             "           'invisible t)))"
             ' (insert "end")'
             " (dotimes (i 10000) (over (+ 1 (* 4 i)) (+ 3 (* 4 i)) 'x i))"
             " (goto-char 1) (redisplay t) t)")
    start = time.monotonic()
    assert sess.semantic().rpc("screen")["windows"][0]["text"] == "end"
    assert time.monotonic() - start < 2


def test_screen_has_the_minibuffer_and_its_candidates(sess: S.Session) -> None:
    ev(sess, '(drawn "behind")')
    keys(sess, "<f5>", "events")
    S.wait_prompt(sess)
    ev(sess, "(with-current-buffer (window-buffer (active-minibuffer-window))"
             " (over (point-max) (point-max) 'after-string"
             ' "\\ncand1\\ncand2") t)')
    wins = sess.semantic().rpc("screen")["windows"]
    assert [w["buffer"] for w in wins][0] == "drawn"
    assert wins[-1]["buffer"].startswith(" *Minibuf-")
    assert wins[-1]["text"] == "Name: \ncand1\ncand2"
    keys(sess, "C-g", "events")
    S.wait_idle(sess)


# -- the selected candidate -------------------------------------------------

def completing(sess: S.Session, setup: str) -> dict[str, Any]:
    """The minibuffer of a completing-read with SETUP run in it."""
    ev(sess, "(progn (run-at-time 0 nil (lambda ()"
             f" (minibuffer-with-setup-hook (lambda () {setup})"
             ' (completing-read "Pick: " \'("one" "two" "three"))))) t)')
    S.wait_prompt(sess)
    S.wait_idle(sess)
    try:
        return S.observe(sess, "state", time.monotonic())["prompt"], \
            sess.semantic().rpc("state")["minibuffer"]["completions"]
    finally:
        keys(sess, "C-g", "events")
        S.wait_idle(sess)


def test_no_selected_candidate(sess: S.Session) -> None:
    prompt, comp = completing(sess, "nil")
    assert prompt == {"prompt": "Pick: ", "contents": ""}
    assert comp == {"candidates": ["one", "two", "three"],
                    "truncated": False}


def test_selected_candidate_of_vertico(sess: S.Session) -> None:
    ev(sess, "(progn (defvar-local vertico--index -1)"
             " (defun vertico--candidate ()"
             ' (nth vertico--index \'("three" "two" "one"))) t)')
    try:
        prompt, comp = completing(sess, "(setq vertico--index 1)")
        assert prompt["selected"] == comp["selected"] == "two"
        # the prompt line itself is selected
        prompt, comp = completing(sess, "(setq vertico--index -1)")
        assert "selected" not in prompt and "selected" not in comp
    finally:
        ev(sess, "(progn (fmakunbound 'vertico--candidate)"
                 " (makunbound 'vertico--index) t)")


def test_selected_candidate_in_the_completions_buffer(sess: S.Session) -> None:
    prompt, comp = completing(
        sess, "(minibuffer-completion-help) (minibuffer-next-completion 2)")
    assert comp["selected"] in comp["candidates"]
    assert prompt["selected"] == comp["selected"]


# -- child frames -----------------------------------------------------------

def test_child_frame_text_and_geometry(
        sess: S.Session, capsys: pytest.CaptureFixture[str]) -> None:
    if ev(sess, "(< emacs-major-version 31)") == "t":
        pytest.skip("no child frames on a TTY before Emacs 31")
    ev(sess,
        '(progn (drawn "behind") (with-current-buffer (get-buffer-create "pop")'
        ' (insert "abc") (over 4 4 \'after-string "\\ncand1"))'
        " (setq pop-frame (make-frame `((parent-frame . ,(selected-frame))"
        " (minibuffer . nil) (undecorated . t) (width . 30) (height . 4)"
        " (left . 5) (top . 3))))"
        ' (set-window-buffer (frame-root-window pop-frame) "pop")'
        " (make-frame-visible pop-frame) t)")
    try:
        [pop] = sess.semantic().rpc("popups")["popups"]
        assert pop["text"] == "abc\ncand1"
        frame = pop["frame"]
        assert frame["parent"] == json.loads(
            ev(sess, "(frame-parameter (frame-parent pop-frame) 'name)"))
        assert (frame["units"], frame["position"]) == ("chars", [5, 3])
        assert (frame["cols"], frame["lines"]) == (30, 4)
        assert frame["size"] == [30, 4]
        assert {w["buffer"]: w["text"] for w in
                sess.semantic().rpc("screen")["windows"]} == {
            "drawn": "behind", "pop": "abc\ncand1"}
        assert cli.main(["--human", "-s", NAME, "popups"]) == 0
        assert "30x4 characters, 30x4 chars at 5,3" in capsys.readouterr().out
        ev(sess, "(progn (make-frame-invisible pop-frame) t)")
        assert sess.semantic().rpc("popups")["popups"] == []
        assert len(sess.semantic().rpc("screen")["windows"]) == 1
    finally:
        ev(sess, "(progn (delete-frame pop-frame) t)")


# -- finding Emacs and emacsclient ------------------------------------------

def executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def test_app_bundle_and_its_emacsclient(tmp_path: Path) -> None:
    app = tmp_path / "Emacs.app"
    emacs = executable(app / "Contents/MacOS/Emacs")
    bundled = executable(app / "Contents/MacOS/bin/emacsclient")
    for given in (app, emacs):
        assert S._resolve_emacs(str(given)) == (str(emacs), str(bundled))
        args = cli.build_parser().parse_args(
            ["matrix", "--emacs", str(given), "x.json"])
        assert cli._resolve_binaries(args) == [str(emacs)]
        with eld.reading_with(str(given)):
            assert eld._reader() == str(emacs)
    beside = executable(app / "Contents/MacOS/emacsclient")
    assert S._resolve_emacs(str(app)) == (str(emacs), str(beside))


def test_emacsclient_falls_back_to_path(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    emacs = executable(tmp_path / "Emacs.app/Contents/MacOS/Emacs")
    client = executable(tmp_path / "bin/emacsclient")
    monkeypatch.setenv("PATH", str(client.parent))
    assert S._resolve_emacs(str(emacs)) == (str(emacs), str(client))
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(S.NotRunnable, match="no emacsclient found"):
        S._resolve_emacs(str(emacs))
    with pytest.raises(S.NotRunnable, match="not an executable"):
        S._resolve_emacs(str(tmp_path / "Other.app"))
