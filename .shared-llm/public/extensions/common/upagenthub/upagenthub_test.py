from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

import upagenthub as hub
from preview import Target
from runner import Worker, drain, load, save

core = hub.core


@pytest.fixture
def worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Worker:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("UPAGENTHUB_SESSION", "test")
    monkeypatch.delenv("UPAGENTHUB_SOCKET", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    cwd = tmp_path / "work"
    cwd.mkdir()
    target = Target("/socket", 1, 2, "terminal", "w1:p2", 3, 4, str(cwd), "$")
    worker = Worker(
        "test",
        "test",
        target.pane,
        "claude",
        str(cwd),
        str(cwd / "result.json"),
        0,
        0,
        None,
        target=target,
        mode="headless",
        turn=1,
        closeout_token="current",
    )
    directory = hub.directory_for(worker.label)
    directory.mkdir(parents=True)
    (directory / "turn-1.log").touch()
    save(directory, worker)
    return worker


def answer(worker: Worker, token: str = "current") -> None:
    data = {key: [] for key in core.RESULT_LIST_FIELDS}
    Path(worker.result_path).write_text(
        json.dumps(dict(data, status="done", closeout_token=token))
    )


def shell() -> Mock:
    server = Mock()
    server.screen.return_value = "$"
    server.inspect.return_value = dict(foreground_process_group_id=3)
    return server


@pytest.mark.parametrize("agent", ["claude", "cursor"])
@pytest.mark.parametrize(
    "initial,final", [("abc", "def"), ("def", "def"), ("abc", None)]
)
def test_wrong_or_absent_final(
    worker: Worker, agent: str, initial: str, final: str | None
) -> None:
    worker.agent = agent
    worker.session_id = "abc"
    directory = hub.directory_for(worker.label)
    answer(worker)
    events = [dict(type="system", subtype="init", session_id=initial)]
    if final:
        events.append(
            dict(
                type="result",
                session_id=final,
                subtype="success",
                result="private",
                is_error=False,
            )
        )
    log = io.StringIO()
    received = drain(
        directory, worker, io.StringIO("\n".join(map(json.dumps, events))), log
    )
    core.record_exit(worker, received, 0)
    assert "private" not in log.getvalue()
    assert hub.observe(shell(), directory, worker)[0]["state"] == "failed"
    assert worker.session_id == "abc"


@pytest.mark.parametrize(
    "code,expected",
    [(7, "failed"), (124, "timed_out"), (137, "timed_out"), (130, "failed")],
)
def test_exit_beats_result(worker: Worker, code: int, expected: str) -> None:
    answer(worker)
    worker.exit_code = code
    directory = hub.directory_for(worker.label)
    save(directory, worker)
    server = shell()
    out = hub.finish(server, directory, worker, hub.parse(["finish", "test", "--keep"]))
    assert out["exit_code"] == code and out["state"] == expected
    assert not out["result_valid"] and not out["closed"]
    server.close.assert_not_called()


def test_closed_pane_is_not_socket_loss(worker: Worker) -> None:
    server = shell()
    directory = hub.directory_for(worker.label)
    server.inspect.return_value = None
    out = hub.wait(server, directory, 1, 0)
    assert out["state"] == "exited" and out["exit_code"] is None
    server.inspect.side_effect = ConnectionError("socket lost")
    with pytest.raises(ConnectionError):
        hub.wait(server, directory, 1, 0)


def test_wait_timeout_does_not_confirm_start(worker: Worker) -> None:
    directory = hub.directory_for(worker.label)
    server = shell()
    out = hub.wait(server, directory, 0.01, 0)
    assert out["timed_out"] and out["state"] == "working"
    assert not hub.check(server, directory, worker)["alive"]
    with pytest.raises(core.HubError, match="uncertain"):
        hub.start(server, directory, worker, "new", None)
    server.launch.assert_not_called()


def test_closeout_cap_then_late_answer_and_continue(
    worker: Worker, tmp_path: Path
) -> None:
    worker.agent = "pi"
    worker.session_id = "abc"
    worker.session_file = str(tmp_path / "history")
    history = Path(worker.session_file)
    history.write_text('{"type":"session","id":"abc"}\n{"type":"message"}\n')
    worker.exit_code = 0
    directory = hub.directory_for(worker.label)
    save(directory, worker)
    answer(worker, "stale")
    server = shell()

    def respond(target: Target, argv: list[str]) -> None:
        current = load(directory)
        assert "current" not in str(argv)
        (directory / "stdin").unlink()
        current.exit_code = 0
        save(directory, current)

    server.launch.side_effect = respond
    with patch.object(hub, "Preview", return_value=server):
        for count in [1, 2, 3, 3]:
            out = hub.dispatch(hub.parse(["closeout", "test"]))
            assert out["closeout_count"] == count
            assert out["closeout"] == (
                "unresponsive" if count == 3 else "no_valid_result"
            )
            assert load(directory).closeout_token == "current"
        answer(worker)
        assert hub.dispatch(hub.parse(["closeout", "test"]))["closeout"] == "answered"
        assert server.launch.call_count == 3
        task = tmp_path / "task"
        task.write_text("follow up")
        cmd = hub.parse(["continue", "test", "--prompt-file", str(task)])
        assert hub.dispatch(cmd)["turn"] == 5
        assert (
            load(directory).closeout_token != "current"
            and load(directory).closeout_count == 0
        )
        history.write_text('{"type":"session","id":"def"}\n{"type":"message"}\n')
        with pytest.raises(core.HubError, match="mismatched"):
            hub.dispatch(cmd)
        assert server.launch.call_count == 4


def test_stall_needs_three_spaced_checks_and_resets_on_output(worker: Worker) -> None:
    directory = hub.directory_for(worker.label)
    checks = [
        hub.sample(directory, worker, {"1:2": 0.1}, t) for t in (0, 1, 10, 20, 30)
    ]
    assert [c["suspected_stall"] for c in checks] == [False, False, False, False, True]
    (directory / "turn-1.log").write_text("event")
    assert hub.sample(directory, worker, {"1:2": 0.1}, 40)["no_progress_checks"] == 0


def test_submit_and_finish_contract(worker: Worker, tmp_path: Path) -> None:
    server = shell()
    server.create.return_value = worker.target
    prompt = tmp_path / "task"
    prompt.write_text("private task")
    args = hub.parse(
        [
            "submit",
            "task",
            "--agent",
            "codex",
            "--pane",
            "w1:p1",
            "--cwd",
            worker.cwd,
            "--prompt-file",
            str(prompt),
        ]
    )
    out = hub.submit(server, args)
    directory = hub.directory_for(out["label"])
    saved = load(directory)
    assert out["mode"] == "headless" and out["block_id"] == worker.target.pane
    assert out["state"] == "working" and not saved.prompt_sent
    assert (
        Path(out["result_path"])
        == Path(worker.cwd) / ".upagenthub" / saved.label / "result.json"
    )
    assert "private task" not in str(server.launch.call_args)
    assert saved.closeout_token in (directory / "stdin").read_text()
    assert "--dangerously-bypass-approvals-and-sandbox" in core.turn_command(saved)
    saved.exit_code = 0
    saved.prompt_sent = True
    saved.session_id = "abc"
    save(directory, saved)
    answer(saved, saved.closeout_token)
    with patch.object(hub, "Preview", return_value=server):
        cmd = ["finish", saved.label]
        kept = hub.dispatch(hub.parse([*cmd, "--keep"]))
        assert kept["result_valid"] and not kept["closed"]
        assert hub.dispatch(hub.parse(cmd))["closed"]
        assert load(directory).finished
        assert hub.dispatch(hub.parse(cmd))["closed"]
        server.close.assert_called_once()


def test_cursor(worker: Worker) -> None:
    worker.agent = "cursor"
    worker.session_id = "abc"
    assert core.turn_command(worker)[4:] == [
        "cursor-agent",
        "-p",
        "--output-format",
        "stream-json",
        "--resume",
        "abc",
    ]
    events = core.TurnEvents()
    events.consume("cursor", dict(type="system", subtype="init", session_id="abc"))
    events.consume(
        "cursor",
        dict(type="result", subtype="success", session_id="abc", is_error=False),
    )
    assert events.final
    with patch.object(
        subprocess, "run", return_value=Mock(returncode=0, stdout="")
    ) as command:
        with pytest.raises(core.HubError):
            core.verify_session(worker)
        assert command.call_args.args[0] == ["cursor-agent", "export", "abc"]
        with pytest.raises(core.HubError, match="unified"):
            hub.check_cursor()


def test_agy_opt_in_stream_and_resume(worker: Worker, tmp_path: Path) -> None:
    server = shell()
    args = hub.parse(
        [
            "submit",
            "task",
            "--agent",
            "agy",
            "--cwd",
            worker.cwd,
            "--prompt-file",
            "task",
        ]
    )
    with pytest.raises(core.HubError, match="untested"):
        hub.submit(server, args)
    worker.agent = "agy"
    worker.turn = 0
    directory = hub.directory_for(worker.label)
    hub.start(server, directory, worker, "hello", None)
    line = (directory / "stdin").read_text().splitlines()
    assert len(line) == 1 and json.loads(line[0])["event"] == "user"
    assert json.loads(line[0])["message"]["content"].startswith("hello")
    worker.session_id = "abc"
    assert core.turn_command(worker)[4:] == [
        "agy",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--conversation",
        "abc",
    ]
    for status, final in [("WAITING", False), ("SUCCESS", True)]:
        events = core.TurnEvents()
        events.consume(
            "agy",
            dict(event="result", result=dict(conversation_id="abc", status=status)),
        )
        assert events.final is final and events.session_id == "abc"


@pytest.mark.parametrize("scenario", ["force", "detached", "bad-model", "timeout"])
def test_actual_runner(worker: Worker, tmp_path: Path, scenario: str) -> None:
    # Isolate subreaping and signal handlers from pytest itself.
    directory = hub.directory_for(worker.label)
    marker = tmp_path / "late"
    agent = tmp_path / "claude"
    script = {
        "force": "exec sleep 20",
        "detached": f"setsid sh -c 'sleep .5; touch {marker}' &\nsleep .1",
        "bad-model": 'echo \'{"type":"error","message":"bad model"}\'\nexit 1',
        "timeout": "exec sleep 20",
    }[scenario]
    agent.write_text(
        '#!/bin/sh\necho \'{"type":"system","subtype":"init","session_id":"abc"}\'\n'
        + script
        + "\n"
    )
    agent.chmod(0o700)
    worker.limit = 1 if scenario == "timeout" else 10
    save(directory, worker)
    (directory / "stdin").write_text("private")
    code = """import sys,os
from pathlib import Path
from upagenthub import load,save
from runner import execute,birth
d=Path(sys.argv[1]); w=load(d); w.runner=os.getpid(); w.runner_birth=birth(w.runner)
with (d/'turn-1.log').open('w') as log: sys.exit(execute(d,w,log))"""
    proc = subprocess.Popen(
        [sys.executable, "-c", code, str(directory)],
        cwd=Path(hub.__file__).parent,
        start_new_session=True,
    )
    try:
        if scenario == "force":
            deadline = time.monotonic() + 3
            while not load(directory).session_id:
                assert time.monotonic() < deadline
                time.sleep(0.02)
            server = shell()
            server.inspect.side_effect = lambda target: dict(
                foreground_process_group_id=3 if proc.poll() is not None else proc.pid
            )
            server.interrupt.side_effect = lambda target, pid, started: os.kill(
                pid, signal.SIGINT
            )
            out = hub.finish(
                server,
                directory,
                load(directory),
                hub.parse(["finish", "test", "--force"]),
            )
            assert (
                out["forced"]
                and out["closed"]
                and out["survivors"] == []
                and out["reason"] == "interrupted"
            )
        code = proc.wait(timeout=5)
        current = load(directory)
        assert (
            code
            == current.exit_code
            == {"force": 130, "timeout": 124, "bad-model": 1, "detached": 0}[scenario]
        )
        assert not (directory / "stdin").exists() and current.turn_error
        assert not Path(f"/proc/{current.turn_pid}").exists()
        if scenario == "detached":
            time.sleep(0.55)
            assert not marker.exists()
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)
