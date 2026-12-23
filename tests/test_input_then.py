"""`keys`/`type`/`mouse --then`, the way out of a stuck Emacs in timeout
errors, the basics in the CLI output, and small CLI conveniences."""

from __future__ import annotations

import functools
import json
import shlex
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anyio
import pytest

from elate import cli
from elate import mcp_server
from elate import script as SC
from elate import session as S
from elate.errors import UsageError, WaitTimeout

STUCK = "(run-at-time 0 nil (lambda () (while t)))"


@pytest.fixture(scope="module")
def sess(tmp_path_factory: pytest.TempPathFactory) -> Iterator[S.Session]:
    mp = pytest.MonkeyPatch()
    import shutil
    import tempfile
    root = tempfile.mkdtemp(prefix="el-", dir="/tmp")  # short: socket paths
    mp.setenv("ELATE_HOME", root)
    try:
        yield S.start_session("then", config="bare", cols=80, rows=20)
        S.stop_session("then")
    finally:
        mp.undo()
        shutil.rmtree(root, ignore_errors=True)


def run(capsys: pytest.CaptureFixture[str], *args: str) -> dict[str, Any]:
    assert cli.main(["--json", "-s", "then", *args]) == 0
    return json.loads(capsys.readouterr().out)


def test_parse_then() -> None:
    assert S.parse_then("screen") == ("screen", None)
    assert S.parse_then("buffer=a=b") == ("buffer", "a=b")
    for bad in ("", "buffers", "buffer=", "screen=x"):
        with pytest.raises(UsageError, match="expected state, screen"):
            S.parse_then(bad)


def test_keys_then_shows_the_prompt_and_its_end(
        sess: S.Session, capsys: pytest.CaptureFixture[str]) -> None:
    out = run(capsys, "keys", "M-x", "--events", "--then", "state")
    assert out["command"] == "execute-extended-command"
    assert out["then"]["prompt"] == {"prompt": "M-x ", "contents": ""}
    assert "screen" not in out["then"] and "text" not in out["then"]
    out = run(capsys, "type", "goto-li", "--then", "screen")["then"]
    assert out["prompt"]["contents"] == "goto-li"
    assert out["screen"].splitlines()[-1] == "M-x goto-li"
    assert "\n\n\n" not in out["screen"]
    out = run(capsys, "keys", "C-g", "--events", "--then", "state")["then"]
    assert out["prompt"] is None and out["echo"] == "Quit"


def test_then_buffer(sess: S.Session,
                     capsys: pytest.CaptureFixture[str]) -> None:
    out = run(capsys, "keys", "C-x b n e w RET h i", "--then", "buffer")
    assert out["then"]["text-buffer"] == out["then"]["buffer"] == "new"
    assert out["then"]["text"] == "hi" and out["then"]["column"] == 2
    assert out["then"]["windows"] == ["new"]
    out = run(capsys, "mouse", "click", "--pos", "1", "--then", "buffer=new")
    assert out["then"]["column"] == 0 and out["then"]["text"] == "hi"
    # The keys were sent; a missing buffer must not turn that into an error.
    out = run(capsys, "keys", "x", "--then", "buffer=nope")["then"]
    assert out["text"] is None and "no buffer named" in out["text-error"]
    assert cli.main(["--human", "-s", "then", "keys", "y",
                     "--then", "buffer"]) == 0
    text = capsys.readouterr().out
    assert "buffer: new (1:2)" in text and text.endswith("--- new ---\nxyhi\n")


def test_then_waits_for_slow_input(sess: S.Session) -> None:
    sess.semantic().eval_form(
        "(global-set-key (kbd \"C-c z\") (lambda () (interactive) "
        "(sleep-for 0.6) (switch-to-buffer \"slow\")))")
    t0 = time.monotonic()
    # As raw bytes: the terminal delivers them while Emacs still looks idle.
    sess.raw().send_kbd("C-c z")
    out = S.observe(sess, "state", t0, raw=True)
    assert out["buffer"] == "slow" and time.monotonic() - t0 > 0.6


def test_then_is_exported_as_wait_and_check(sess: S.Session) -> None:
    sent = time.monotonic()
    sess.log("keys", keys="C-n", channel="semantic", method="macro")
    S.observe(sess, "state", sent)
    steps = SC.export_script(sess)["steps"][-3:]
    assert steps[0] == {"keys": "C-n"} and steps[1]["wait"] == "idle"
    assert steps[2]["skip"] is True and "assert" in steps[2]


@pytest.mark.parametrize("raw, probes", [(False, 1), (True, 2)])
def test_raw_input_may_still_be_on_its_way(
        sess: S.Session, monkeypatch: pytest.MonkeyPatch, raw: bool,
        probes: int) -> None:
    real = sess.semantic()
    seen = []

    class Channel:
        def rpc(self, name: str, *args: Any, **kwargs: Any) -> Any:
            if name != "idle":
                return real.rpc(name, *args, **kwargs)
            seen.append(name)
            # Idle since long before the input, then since after it.
            return {"idle": 50.0 if len(seen) == 1 else 0.25}

    monkeypatch.setattr(type(sess), "semantic", lambda self: Channel())
    S.observe(sess, "state", time.monotonic() - 0.5, raw=raw)
    assert len(seen) == probes


def test_echo_after_slow_input(sess: S.Session) -> None:
    sess.semantic().eval_form(
        "(global-set-key (kbd \"C-c y\") (lambda () (interactive) "
        "(let ((end (+ 2.8 (float-time)))) (while (< (float-time) end))) "
        "(message \"Answer: 42\")))")
    sent = time.monotonic()
    sess.semantic().rpc("keys", "C-c y", "events")
    time.sleep(0.2)
    assert S.observe(sess, "state", sent)["echo"] == "Answer: 42"


def mcp(tool: Any, **kwargs: Any) -> dict[str, Any]:
    return json.loads(anyio.run(functools.partial(
        tool, session="then", **kwargs)))


def test_mcp_then(sess: S.Session) -> None:
    sess.semantic().eval_form(
        "(progn (switch-to-buffer \"mcp\") (erase-buffer) nil)")
    out = mcp(mcp_server.elate_keys, keys="a b", then="buffer=mcp")
    assert out["ok"] is True and out["then"]["text"] == "ab"
    out = mcp(mcp_server.elate_type, text="cd", then="screen")["then"]
    assert out["buffer"] == "mcp" and "abcd" in out["screen"]
    out = mcp(mcp_server.elate_mouse, action="click", pos=1, then="state")
    assert out["then"]["column"] == 0
    assert "then" not in mcp(mcp_server.elate_keys, keys="C-e")


@pytest.mark.parametrize("tool, args", [
    ("elate_keys", {"keys": "z"}), ("elate_type", {"text": "z"}),
    ("elate_mouse", {"action": "click"})])
def test_mcp_bad_then_sends_and_logs_nothing(
        sess: S.Session, tool: str, args: dict[str, Any]) -> None:
    before = SC.export_script(sess)["steps"]
    out = mcp(getattr(mcp_server, tool), then="nope", **args)
    assert out["ok"] is False and "expected state, screen" in out["error"]
    assert SC.export_script(sess)["steps"] == before


def test_timeouts_name_the_way_out(
        sess: S.Session, capsys: pytest.CaptureFixture[str]) -> None:
    way_out = "elate -s then interrupt"
    sess.semantic().eval_form(STUCK)
    assert cli.main(["-s", "then", "--human", "keys", "C-g",
                     "--timeout", "0.5"]) == 1
    err = capsys.readouterr().err
    assert way_out in err and "reading input" not in err
    assert cli.main(["-s", "then", "--human", "keys", "a",
                     "--timeout", "0.5"]) == 1
    err = capsys.readouterr().err
    assert way_out in err and "--events" in err
    assert cli.main(["-s", "then", "--json", "wait", "idle",
                     "--timeout", "0.5"]) == 3
    assert way_out in json.loads(capsys.readouterr().out)["error"]
    assert "interrupt" in mcp(mcp_server.elate_wait, condition="idle",
                              timeout=0.5)["error"]
    with pytest.raises(WaitTimeout) as exc:
        S.observe(sess, "state", time.monotonic(), timeout=0.5)
    assert "state_error" in exc.value.state
    assert cli.main(["-s", "then", "--human", "interrupt"]) == 0
    assert "unwound to top level" in capsys.readouterr().out
    assert sess.semantic().ping()


def test_list_names_and_alive(sess: S.Session,
                              capsys: pytest.CaptureFixture[str]) -> None:
    (Path(sess.session_dir).parent / "broken").mkdir()
    (Path(sess.session_dir).parent / "broken" / "session.json").write_text("{")
    assert {s["name"]: s["alive"] for s in S.list_sessions()} == {
        "then": True, "broken": False}
    assert cli.main(["list", "--names"]) == 0         # piped: still bare
    assert capsys.readouterr().out == "broken\nthen\n"
    assert cli.main(["list", "--names", "--status", "running"]) == 0
    assert capsys.readouterr().out == "then\n"
    assert cli.main(["--json", "list", "nope", "--names"]) == 0
    assert json.loads(capsys.readouterr().out)["names"] == []
    assert cli.main(["list", "nope", "--names"]) == 0
    assert capsys.readouterr().out == ""


def test_screen_is_screenshot(sess: S.Session,
                              capsys: pytest.CaptureFixture[str]) -> None:
    assert run(capsys, "screen") == run(capsys, "screenshot")


@pytest.mark.parametrize("argv, hint", [
    (["state", "--human"], "`elate --human <command>`"),
    (["info", "x", "--field", "pid"], "`elate --field NAME <command>`"),
    (["state", "--field=pid", "-s", "x"],
     "`elate --field NAME -s NAME <command>`"),
    (["snap"], "`elate -s NAME screenshot`"),
])
def test_usage_errors_point_the_way(
        argv: list[str], hint: str,
        capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 2 and hint in capsys.readouterr().err


def test_help_starts_with_the_basics(
        capsys: pytest.CaptureFixture[str]) -> None:
    for argv in (["--help"], ["start", "--help"]):
        with pytest.raises(SystemExit):
            cli.main(argv)
        lines = capsys.readouterr().out.splitlines()
        head = "\n".join(lines[:10])          # what a plain `head` shows
        for word in ("wait until", "eval --raw", "interrupt",
                     "stop NAME --purge", "elate skill", "usage: elate"):
            assert word in head
        assert all(len(line) < 80 for line in lines[:8])
    with pytest.raises(SystemExit):
        cli.main(["stop", "--help"])
    assert capsys.readouterr().out.startswith("usage: elate stop")


def test_the_basics_are_valid_commands() -> None:
    for command, _purpose in cli._basics("s"):
        args = cli.build_parser().parse_args(shlex.split(command)[1:])
        assert "s" in (args.session, getattr(args, "name", None))


def test_start_says_what_is_next(
        sess: S.Session, capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch) -> None:
    start = ["start", "--name", "nxt", "--config", "bare", "--replace"]
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("ELATE_OWNER", raising=False)
    assert cli.main(["--json", *start]) == 0
    hints = json.loads(capsys.readouterr().out)["next"]
    assert hints[0].startswith("elate -s nxt wait until ")
    assert any(h.startswith("elate stop nxt --purge") for h in hints)
    assert cli.main(["--human", *start]) == 0      # a person: only the facts
    assert "next:" not in capsys.readouterr().out
    monkeypatch.setenv("ELATE_OWNER", "agent7")
    assert cli.main(["--human", *start]) == 0
    assert "next:\n  elate -s nxt wait until" in capsys.readouterr().out
    # Startup code that failed comes first: no hints on how to go on.
    assert cli.main(["--json", *start, "--eval", "(error \"no\")"]) == 1
    assert "next" not in json.loads(capsys.readouterr().out)
    S.stop_session("nxt")
    S.purge_sessions(["nxt"])


def test_run_result_has_no_next(sess: S.Session, tmp_path: Path) -> None:
    del sess  # for its ELATE_HOME
    result = SC.run_script({"session": {"config": "bare"},
                            "steps": [{"eval": "1"}]})
    assert result["passed"] and "next" not in json.dumps(result)
