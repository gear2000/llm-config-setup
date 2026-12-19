# pyright: reportMissingImports=false
"""Offline tests for rexw. A fake `rex` on PATH emits canned event lines."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import select
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path
from threading import Thread
from typing import Any

import pytest

_spec = importlib.util.spec_from_file_location(
    "rexw_tested", Path(__file__).with_name("rexw.py")
)
assert _spec and _spec.loader
rexw = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = rexw
_spec.loader.exec_module(rexw)

BLOCK = "block:01a1-test"
SESSION = "session:01a1-test"

FAKE_REX = textwrap.dedent(
    """\
    #!{python}
    import json, os, sys, time
    from pathlib import Path

    base = Path(os.environ["FAKE_REX_DIR"])
    scenario = json.loads((base / "scenario.json").read_text())
    feed = base / "feed.jsonl"
    argv = sys.argv[1:]
    stdin = None if sys.stdin.isatty() or argv[:1] != ["send"] else sys.stdin.read()
    with (base / "calls.jsonl").open("a") as calls:
        calls.write(json.dumps({{"argv": argv, "stdin": stdin}}) + "\\n")

    def emit(events):
        with feed.open("a") as sink:
            for event in events:
                sink.write(json.dumps(event) + "\\n")

    if argv[:1] == ["version"]:
        sys.stdout.write(scenario.get("version_stdout", '{{"version": "1.0.0", "api_version": "1"}}'))
        sys.exit(scenario.get("version_rc", 0))
    if argv[:2] == ["session", "inspect"]:
        print(json.dumps({{"session_id": scenario.get("session_id", "session:01a1-test")}}))
        sys.exit(0)
    if argv[:2] == ["api", "call"] and argv[2:] == ["-s", scenario.get("session_id", "session:01a1-test"), "session.view"]:
        if (base / "subscribed").exists():
            emit([{{"type": "session_event", "payload": {{"session_id": argv[3], "event": {{"type": "client_connected"}}}}}}])
        sys.exit(0)
    if argv[:1] == ["events"]:
        time.sleep(scenario.get("connect_delay", 0))
        offset = feed.stat().st_size if feed.exists() else 0
        (base / "subscribed").write_text(str(os.getpid()))
        while True:
            if feed.exists():
                data = feed.read_bytes()
                end = data.rfind(b"\\n") + 1
                if end > offset:
                    sys.stdout.write(data[offset:end].decode())
                    sys.stdout.flush()
                    offset = end
            time.sleep(0.02)
    if argv[:1] == ["run"]:
        print(json.dumps({{"block": {{"block_id": scenario["block_id"]}}}}))
        emit(scenario.get("on_run", []))
        sys.exit(0)
    if argv[:1] == ["send"]:
        sends = scenario.get("on_send", [])
        done = sum(1 for line in (base / "calls.jsonl").read_text().splitlines()
                   if json.loads(line)["argv"][:1] == ["send"])
        step = sends[done - 1] if done - 1 < len(sends) else {{}}
        if step.get("rc"):
            sys.exit(step["rc"])
        if step.get("write_result") is not None:
            Path(step["result_path"]).write_text(json.dumps(step["write_result"]))
        emit(step.get("events", []))
        sys.exit(0)
    if argv[:3] == ["block", "call", "process"]:
        print(json.dumps({{"process": {{"pid": scenario["pid"], "name": "agent"}}}}))
        sys.exit(0)
    if argv[:1] == ["capture"]:
        print("last screen of the worker")
        sys.exit(0)
    if argv[:2] == ["block", "close"]:
        sys.exit(scenario.get("close_rc", 0))
    if argv[:1] == ["send-key"]:
        sys.exit(0)
    sys.stderr.write("fake rex: unknown command %r\\n" % argv)
    sys.exit(2)
    """
)


def ev_block(name: str, payload: dict[str, Any], block: str = BLOCK) -> dict[str, Any]:
    return {
        "type": "session_event",
        "payload": {
            "session_id": SESSION,
            "event": {
                "type": "block_event",
                "payload": {
                    "block_id": block,
                    "creator_name": "com.superlogical.terminal",
                    "name": name,
                    "payload": payload,
                },
            },
        },
    }


def status(
    state: str, kind: str | None = None, msg: str | None = None
) -> dict[str, Any]:
    record: dict[str, Any] = {"state": state, "app": "agent"}
    if kind:
        record["kind"] = kind
    if msg:
        record["msg"] = base64.b64encode(msg.encode()).decode()
    return ev_block("program_status_changed", {"record": record, "reason": "report"})


def exited(code: int = 0) -> dict[str, Any]:
    return ev_block("child_exited", {"exit_code": code})


GOOD_RESULT = {
    "status": "done",
    "what_was_done": ["edited b.txt"],
    "what_was_changed": ["b.txt"],
    "issues_hit": [],
    "what_was_not_done": [],
    "how_it_was_checked": ["read it back"],
}


class Harness:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp = tmp_path
        self.fake = tmp_path / "fake"
        self.fake.mkdir()
        bindir = tmp_path / "bin"
        bindir.mkdir()
        script = bindir / "rex"
        script.write_text(FAKE_REX.format(python=sys.executable))
        script.chmod(0o755)
        self.bindir = bindir
        self.state = tmp_path / "state"
        monkeypatch.setenv("FAKE_REX_DIR", str(self.fake))
        monkeypatch.setenv("XDG_STATE_HOME", str(self.state))
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.delenv("REX_BLOCK", raising=False)
        monkeypatch.setenv("REX_SESSION", SESSION)
        self.repo = tmp_path / "repo"
        self.repo.mkdir()
        self._git("init", "-q")
        self._git("config", "user.email", "t@example.com")
        self._git("config", "user.name", "t")
        (self.repo / "a.txt").write_text("a\n")
        (self.repo / "b.txt").write_text("b\n")
        self._git("add", ".")
        self._git("commit", "-qm", "init")
        old = time.time() - 3600
        for name in ("a.txt", "b.txt"):
            os.utime(self.repo / name, (old, old))
        self.prompt = tmp_path / "prompt.md"
        self.prompt.write_text("Do the task.\n")
        self.result = tmp_path / "result.json"
        self.procs: list[subprocess.Popen[bytes]] = []

    def _git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def spawn(self, code: str) -> int:
        proc = subprocess.Popen([sys.executable, "-c", code])
        self.procs.append(proc)
        return proc.pid

    def scenario(self, **values: Any) -> None:
        values.setdefault("block_id", BLOCK)
        if "pid" not in values:
            values["pid"] = self.spawn("import time; time.sleep(600)")
        for step in values.get("on_send", []):
            step.setdefault("result_path", str(self.result))
        (self.fake / "scenario.json").write_text(json.dumps(values))

    def run(
        self, *argv: str, capsys: pytest.CaptureFixture[str]
    ) -> tuple[int, dict[str, Any]]:
        code = rexw.main(list(argv))
        out = capsys.readouterr().out.strip().splitlines()
        assert len(out) == 1, out
        return code, json.loads(out[0])

    def submit(
        self, capsys: pytest.CaptureFixture[str], *extra: str, agent: str = "claude"
    ) -> dict[str, Any]:
        code, out = self.run(
            "submit",
            "--label",
            "w1",
            "--agent",
            agent,
            "--cwd",
            str(self.repo),
            "--prompt-file",
            str(self.prompt),
            "--result",
            str(self.result),
            "--ready-timeout",
            "5",
            "--poll",
            "0.05",
            "--settle",
            "0.1",
            *extra,
            capsys=capsys,
        )
        assert code == 0, out
        return out

    def calls(self) -> list[dict[str, Any]]:
        path = self.fake / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def sends(self) -> list[str]:
        return [c["stdin"] for c in self.calls() if c["argv"][:1] == ["send"]]

    def feed(self, *events: dict[str, Any]) -> None:
        with (self.fake / "feed.jsonl").open("a") as sink:
            for event in events:
                sink.write(json.dumps(event) + "\n")

    def settle_feed(self) -> None:
        """Wait until the recorder has stamped every fed line."""
        feed = self.fake / "feed.jsonl"
        want = len(feed.read_text().splitlines()) if feed.exists() else 0
        log = self.state / "rexw" / "w1" / "events.jsonl"
        deadline = time.time() + 5
        while time.time() < deadline:
            if log.exists() and len(log.read_text().splitlines()) >= want:
                return
            time.sleep(0.02)
        raise AssertionError("recorder did not catch up")

    def cleanup(self) -> None:
        for path in (
            (self.state / "rexw").glob("*/worker.json")
            if (self.state / "rexw").is_dir()
            else []
        ):
            worker = rexw.load_worker(path.parent.name)
            if rexw.recorder_alive(worker):
                os.killpg(worker.recorder_pid, signal.SIGKILL)
        for proc in self.procs:
            proc.kill()
            proc.wait()


@pytest.fixture
def h(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    harness = Harness(tmp_path, monkeypatch)
    yield harness
    harness.cleanup()


# --- rex presence ----------------------------------------------------------------


def test_submit_rex_missing(
    h: Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Arrange
    empty = h.tmp / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    # Act
    code, out = h.run(
        "submit",
        "--label",
        "w1",
        "--agent",
        "claude",
        "--cwd",
        str(h.repo),
        "--prompt-file",
        str(h.prompt),
        capsys=capsys,
    )
    # Assert
    assert code == 1
    assert "rex not found on PATH" in out["error"]


def test_submit_wrong_rex(h: Harness, capsys: pytest.CaptureFixture[str]) -> None:
    # Arrange: Debian's Perl Rex prints a plain version line, not JSON
    h.scenario(version_stdout="(R)?ex 1.14.3\n")
    # Act
    code, out = h.run(
        "submit",
        "--label",
        "w1",
        "--agent",
        "claude",
        "--cwd",
        str(h.repo),
        "--prompt-file",
        str(h.prompt),
        capsys=capsys,
    )
    # Assert
    assert code == 1
    assert "not Superlogical Rex" in out["error"]
    assert not any(c["argv"][:1] == ["run"] for c in h.calls())


# --- submit ----------------------------------------------------------------------


def test_submit_sends_prompt_after_ready_with_result_instructions(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange
    h.scenario(connect_delay=0.2, on_run=[status("working"), status("idle")])
    # Act
    out = h.submit(capsys)
    # Assert
    assert out["ready"] == "idle" and out["block_id"] == BLOCK
    argvs = [c["argv"] for c in h.calls()]
    run_index = next(i for i, a in enumerate(argvs) if a[:1] == ["run"])
    send_index = next(i for i, a in enumerate(argvs) if a[:1] == ["send"])
    assert run_index < send_index
    assert argvs[send_index] == ["send", "-s", SESSION, "-b", BLOCK, "--submit"]
    run = argvs[run_index]
    assert run[run.index("--") + 1 :] == ["claude"]  # no startup prompt argument
    assert "--keep-open" in run and "--focus=false" in run
    (prompt,) = h.sends()
    assert prompt.startswith("Do the task.")
    assert str(h.result) in prompt
    for name in rexw.RESULT_FIELDS:
        assert name in prompt
    worker = json.loads((h.state / "rexw" / "w1" / "worker.json").read_text())
    assert worker["start_head"] == h._git("rev-parse", "HEAD").strip()
    assert worker["recorder_pid"] > 0


def test_submit_never_sends_prompt_without_ready(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # done can be the last report before exit. It is not an input prompt.
    h.scenario(on_run=[status("working"), status("done")])
    # Act
    code, out = h.run(
        "submit",
        "--label",
        "w1",
        "--agent",
        "claude",
        "--cwd",
        str(h.repo),
        "--prompt-file",
        str(h.prompt),
        "--ready-timeout",
        "0.5",
        "--poll",
        "0.05",
        capsys=capsys,
    )
    # Assert
    assert code == 1
    assert "prompt NOT sent" in out["error"]
    assert h.sends() == []


def test_submit_passes_agent_args(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange
    h.scenario(on_run=[status("idle")])
    # Act
    h.submit(capsys, "--", "--model", "x")
    # Assert
    run = next(c["argv"] for c in h.calls() if c["argv"][:1] == ["run"])
    assert run[run.index("--") + 1 :] == ["claude", "--model", "x"]


# --- wait ------------------------------------------------------------------------


def test_wait_returns_on_idle(h: Harness, capsys: pytest.CaptureFixture[str]) -> None:
    # Arrange
    h.scenario(
        on_run=[status("idle")],
        on_send=[{"events": [status("working"), status("idle")]}],
    )
    h.submit(capsys)
    # Act
    code, out = h.run("wait", "w1", "--timeout", "5", "--poll", "0.05", capsys=capsys)
    # Assert
    assert code == 0
    assert out == {"label": "w1", "state": "idle", "timed_out": False}


def test_wait_returns_on_blocked(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange
    h.scenario(
        on_run=[status("idle")],
        on_send=[
            {
                "events": [
                    status("working"),
                    status("blocked", "question", "Which file?"),
                ]
            }
        ],
    )
    h.submit(capsys)
    # Act
    _code, out = h.run("wait", "w1", "--timeout", "5", "--poll", "0.05", capsys=capsys)
    # Assert
    assert out["state"] == "blocked"
    assert out["blocked_kind"] == "question" and out["blocked_msg"] == "Which file?"


def test_wait_returns_on_child_exit(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange
    h.scenario(
        on_run=[status("idle")], on_send=[{"events": [status("working"), exited(2)]}]
    )
    h.submit(capsys)
    # Act
    _code, out = h.run("wait", "w1", "--timeout", "5", "--poll", "0.05", capsys=capsys)
    # Assert
    assert out["state"] == "exited" and out["exit_code"] == 2


def test_wait_times_out_while_working_and_ignores_ready_idle(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Clearing a root status does not mean the agent stopped.
    h.scenario(
        on_run=[status("idle")],
        on_send=[
            {
                "events": [
                    status("working"),
                    ev_block("program_status_removed", {"ids": [""]}),
                ]
            }
        ],
    )
    h.submit(capsys)
    # Act
    _code, out = h.run(
        "wait", "w1", "--timeout", "0.5", "--poll", "0.05", capsys=capsys
    )
    # Assert
    assert out == {
        "label": "w1",
        "state": "working",
        "timed_out": True,
        "next": "check",
    }


def test_wait_does_not_return_on_stale_ready_idle(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: nothing reported yet since the prompt; only the ready idle exists
    h.scenario(on_run=[status("idle")], on_send=[{"events": []}])
    h.submit(capsys)
    # Act
    _code, out = h.run(
        "wait", "w1", "--timeout", "0.5", "--poll", "0.05", capsys=capsys
    )
    # Assert
    assert out == {
        "label": "w1",
        "state": "working",
        "timed_out": True,
        "next": "check",
    }


def test_wait_ignores_other_blocks(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange
    h.scenario(on_run=[status("idle")], on_send=[{"events": [status("working")]}])
    h.submit(capsys)
    other = ev_block(
        "program_status_changed", {"record": {"state": "idle"}}, block="block:other"
    )
    h.feed(
        other,
        ev_block(
            "program_status_changed", {"id": "child", "record": {"state": "idle"}}
        ),
    )
    h.settle_feed()
    # Act
    _code, out = h.run(
        "wait", "w1", "--timeout", "0.5", "--poll", "0.05", capsys=capsys
    )
    # Assert
    assert out["timed_out"] is True


# --- check -----------------------------------------------------------------------


def test_check_active_when_cpu_moves(
    h: Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only the child burns CPU. Wall time cannot guarantee CPU progress on a busy host.
    table = {100: (1, 0.1), 101: (100, 0.0)}
    monkeypatch.setattr(rexw, "proc_table", lambda: table)
    h.scenario(
        pid=100, on_run=[status("idle")], on_send=[{"events": [status("working")]}]
    )
    h.submit(capsys)
    table[101] = (100, 0.5)
    # Act
    _code, out = h.run("check", "w1", capsys=capsys)
    # Assert
    assert out["verdict"] == "active"
    assert out["alive"] is True and out["cpu_delta_seconds"] >= rexw.ACTIVE_CPU_SECONDS
    assert out["recorder_alive"] is True and out["descendants"] == 1


def test_check_quiet_while_status_says_working(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: a hung agent stays `working` forever; process facts tell the truth
    h.scenario(on_run=[status("idle")], on_send=[{"events": [status("working")]}])
    h.submit(capsys)
    h.settle_feed()
    # Act
    _code, out = h.run("check", "w1", capsys=capsys)
    # Assert
    assert out["verdict"] == "quiet"
    assert out["state"] == "working"
    assert out["descendants"] == 0
    assert out["files_changed_since_last_check"] is False
    assert out["seconds_since_status"] is not None


def test_check_active_when_files_change(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange
    h.scenario(on_run=[status("idle")])
    h.submit(capsys)
    time.sleep(0.05)
    (h.repo / "new.txt").write_text("x\n")
    # Act
    _code, out = h.run("check", "w1", capsys=capsys)
    # Assert
    assert out["verdict"] == "active" and out["files_changed_since_last_check"] is True


def test_check_blocked(h: Harness, capsys: pytest.CaptureFixture[str]) -> None:
    # Arrange
    h.scenario(
        on_run=[status("idle")],
        on_send=[{"events": [status("blocked", "permission", "Run rm?")]}],
    )
    h.submit(capsys)
    h.settle_feed()
    # Act
    _code, out = h.run("check", "w1", capsys=capsys)
    # Assert
    assert out["verdict"] == "blocked"
    assert out["blocked_kind"] == "permission" and out["blocked_msg"] == "Run rm?"


def test_check_exited(h: Harness, capsys: pytest.CaptureFixture[str]) -> None:
    # Arrange
    h.scenario(on_run=[status("idle")], on_send=[{"events": [exited(0)]}])
    h.submit(capsys)
    h.settle_feed()
    # Act
    _code, out = h.run("check", "w1", capsys=capsys)
    # Assert
    assert out["verdict"] == "exited" and out["alive"] is False


def test_check_exited_when_process_gone(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange
    h.scenario(on_run=[status("idle")])
    h.submit(capsys)
    for proc in h.procs:
        proc.kill()
        proc.wait()
    # Act
    _code, out = h.run("check", "w1", capsys=capsys)
    # Assert
    assert out["verdict"] == "exited" and out["alive"] is False


# --- closeout --------------------------------------------------------------------


def test_closeout_refuses_when_blocked(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange
    h.scenario(
        on_run=[status("idle")],
        on_send=[{"events": [status("blocked", "question", "Which branch?")]}],
    )
    h.submit(capsys)
    h.settle_feed()
    # Act
    _code, out = h.run(
        "closeout", "w1", "--timeout", "1", "--poll", "0.05", capsys=capsys
    )
    # Assert
    assert out["closeout"] == "refused"
    assert out["blocked_msg"] == "Which branch?"
    assert len(h.sends()) == 1  # only the prompt; no question was sent


def test_closeout_answered_reads_result_status(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: the result file already exists, but the question is still asked
    h.result.write_text(json.dumps({**GOOD_RESULT, "status": "not_finished"}))
    h.scenario(
        on_run=[status("idle")],
        on_send=[
            {"events": [status("working"), status("idle")]},
            {
                "events": [status("working"), status("idle")],
                "write_result": GOOD_RESULT,
            },
        ],
    )
    h.submit(capsys)
    # Act
    _code, out = h.run(
        "closeout", "w1", "--timeout", "5", "--poll", "0.05", capsys=capsys
    )
    # Assert
    assert out["closeout"] == "answered" and out["status"] == "done"
    assert h.sends()[1] == rexw.CLOSEOUT_QUESTION
    assert [c["argv"] for c in h.calls() if c["argv"][0] == "send"] == [
        ["send", "-s", SESSION, "-b", BLOCK, "--submit"]
    ] * 2
    assert out["closeout_count"] == 1


def test_closeout_retries_to_cap_then_unresponsive(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: the worker goes idle after each ask but never writes the file
    quiet = {"events": [status("working"), status("idle")]}
    h.scenario(on_run=[status("idle")], on_send=[quiet, quiet, quiet, quiet])
    h.submit(capsys)
    # Act
    outs = [
        h.run("closeout", "w1", "--timeout", "5", "--poll", "0.05", capsys=capsys)[1]
        for _ in range(4)
    ]
    # Assert
    assert [o["closeout"] for o in outs] == [
        "no_valid_result",
        "no_valid_result",
        "unresponsive",
        "unresponsive",
    ]
    assert outs[0]["result_errors"] == ["missing"]
    assert h.sends()[1:] == [rexw.CLOSEOUT_QUESTION] * 3  # capped at 3 asks
    h.result.write_text(json.dumps(GOOD_RESULT))
    assert h.run("closeout", "w1", capsys=capsys)[1]["closeout"] == "answered"
    assert len(h.sends()) == 4


# --- finish ----------------------------------------------------------------------


def _change_repo(h: Harness) -> str:
    (h.repo / "b.txt").write_text("changed\n")
    (h.repo / "two words.txt").write_text("c\n")
    h._git("add", "two words.txt")
    h._git("commit", "-qm", "add c")
    return h._git("rev-parse", "HEAD").strip()


def test_finish_validates_good_file_and_closes(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange
    h.scenario(on_run=[status("idle")])
    h.submit(capsys)
    sha = _change_repo(h)
    h.result.write_text(
        json.dumps({**GOOD_RESULT, "what_was_changed": ["b.txt", sha[:10]]})
    )
    # Act
    code, out = h.run("finish", "w1", capsys=capsys)
    # Assert
    assert code == 0
    assert out["result_valid"] is True and out["result_errors"] == []
    assert out["diff"]["changed"] == ["b.txt", "two words.txt"]
    assert out["diff"]["claimed_but_unchanged"] == []
    assert out["diff"]["changed_but_unclaimed"] == []
    argvs = [c["argv"] for c in h.calls()]
    assert ["send-key", "-s", SESSION, "-b", BLOCK, "ctrl+c"] in argvs
    assert ["block", "close", "-s", SESSION, BLOCK] in argvs
    assert out["recorder_stopped"] is True and out["closed"] is True
    worker = rexw.load_worker("w1")
    deadline = time.time() + 5
    while rexw.recorder_alive(worker) and time.time() < deadline:
        time.sleep(0.05)
    assert not rexw.recorder_alive(worker)


def test_finish_rejects_bad_file(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange
    h.scenario(on_run=[status("idle")])
    h.submit(capsys)
    bad = {**GOOD_RESULT, "status": "finished", "extra": 1, "issues_hit": "none"}
    del bad["how_it_was_checked"]
    h.result.write_text(json.dumps(bad))
    # Act
    _code, out = h.run("finish", "w1", "--keep", capsys=capsys)
    # Assert
    assert out["result_valid"] is False
    errors = " | ".join(out["result_errors"])
    assert "missing fields: ['how_it_was_checked']" in errors
    assert "unexpected fields: ['extra']" in errors
    assert "status must be one of" in errors
    assert "issues_hit must be a list of strings" in errors
    assert Path(out["screen_capture"]).read_text().startswith("last screen")
    assert out["closed"] is False
    assert not any(c["argv"][:2] == ["block", "close"] for c in h.calls())
    h.feed(status("error"))
    h.settle_feed()
    assert h.run("wait", "w1", "--timeout", "0.1", capsys=capsys)[1]["state"] == "error"


def test_finish_reports_both_diff_mismatches(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: worker claims a.txt (untouched) and omits b.txt (changed)
    h.scenario(on_run=[status("idle")])
    h.submit(capsys)
    (h.repo / "b.txt").write_text("changed\n")
    (h.repo / "untracked.txt").write_text("u\n")
    h.result.write_text(
        json.dumps({**GOOD_RESULT, "what_was_changed": ["a.txt", "untracked.txt"]})
    )
    # Act
    _code, out = h.run("finish", "w1", capsys=capsys)
    # Assert
    assert out["result_valid"] is True
    assert out["diff"]["claimed_but_unchanged"] == ["a.txt"]
    assert out["diff"]["changed_but_unclaimed"] == ["b.txt"]


def test_finish_missing_result_file(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange
    h.scenario(on_run=[status("idle")])
    h.submit(capsys)
    (h.repo / "b.txt").write_text("changed\n")
    # Act
    code, out = h.run("finish", "w1", capsys=capsys)
    # Assert
    assert code == 0  # reported, not fatal
    assert out["result_valid"] is False and out["result_errors"] == ["missing"]
    assert out["diff"]["changed"] == ["b.txt"]
    assert "claimed_but_unchanged" not in out["diff"]
    assert Path(out["screen_capture"]).is_file()
    assert out["closed"] is True


# --- cursor (no status events) ---------------------------------------------------


def test_cursor_falls_back_to_quiet_by_process_facts(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: Cursor emits no program status at all
    h.scenario()
    out = h.submit(capsys, agent="cursor")
    assert out["ready"] == "settled (status-less agent)"
    assert len(h.sends()) == 1
    # Act
    _code, waited = h.run(
        "wait", "w1", "--timeout", "5", "--quiet-window", "0.3", capsys=capsys
    )
    _code, checked = h.run("check", "w1", capsys=capsys)
    # Assert
    assert waited["state"] == "quiet" and waited["by"] == "process_facts"
    assert checked["verdict"] == "quiet" and checked["state"] is None


def test_cursor_exit_does_not_wait_for_sample(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.scenario()
    h.submit(capsys, agent="cursor")
    h.feed(exited(9))
    h.settle_feed()
    out = h.run("wait", "w1", "--timeout", "0.1", capsys=capsys)[1]
    assert out["state"] == "exited" and out["exit_code"] == 9


def test_cursor_closeout_needs_new_window(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.scenario()
    h.submit(capsys, agent="cursor")
    worker = rexw.load_worker("w1")
    worker.last_check_at -= 120
    rexw.save_worker(worker)
    out = h.run("closeout", "w1", "--timeout", "0.1", capsys=capsys)[1]
    assert out["wait"]["timed_out"]


def test_cursor_full_window_includes_later_activity(
    h: Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    h.scenario()
    h.submit(capsys, agent="cursor")
    now = rexw.load_worker("w1").last_check_at
    start = now

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(rexw.time, "time", lambda: now)
    monkeypatch.setattr(rexw.time, "monotonic", lambda: now)
    monkeypatch.setattr(rexw.time, "sleep", advance)
    monkeypatch.setattr(rexw, "block_pid", lambda worker: 1)
    monkeypatch.setattr(
        rexw, "tree_facts", lambda pid: (True, float(now >= start + 30), 0)
    )
    out = h.run("wait", "w1", "--timeout", "130", capsys=capsys)[1]
    assert out["state"] == "quiet" and now - start == 120


@pytest.mark.parametrize("command", ["wait", "closeout"])
def test_wait_bounds(command: str) -> None:
    parser = rexw.build_parser()
    assert 0 < parser.parse_args([command, "w1"]).timeout < 540
    for value in ("540", "800", "nan", "inf", "-1"):
        with pytest.raises(SystemExit):
            parser.parse_args([command, "w1", "--timeout", value])


def test_check_after_timeout(h: Harness, capsys: pytest.CaptureFixture[str]) -> None:
    h.scenario(on_run=[status("idle")], on_send=[{"events": [status("working")]}])
    h.submit(capsys)
    h.settle_feed()
    out = h.run("wait", "w1", "--timeout", "0.1", capsys=capsys)[1]
    assert out["timed_out"] and out["next"] == "check"
    assert h.run("check", "w1", capsys=capsys)[1]["verdict"] == "quiet"


def test_closeout_rejects_previous_result(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.result.write_text(json.dumps(GOOD_RESULT))
    h.scenario(on_run=[status("idle")], on_send=[{}, {"events": [status("working")]}])
    h.submit(capsys)
    out = h.run("closeout", "w1", "--timeout", "0.1", capsys=capsys)[1]
    finish = h.run("finish", "w1", capsys=capsys)[1]
    assert out["wait"]["timed_out"] and out["closeout"] == "no_valid_result"
    assert not finish["result_valid"] and finish["result_errors"]
    assert json.loads(h.result.read_text()) == GOOD_RESULT


def test_closeout_waits_for_later_write(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.scenario(on_run=[status("idle")], on_send=[{}, {"events": [status("working")]}])
    h.submit(capsys)
    h.result.write_text(json.dumps({**GOOD_RESULT, "status": "not_finished"}))

    def answer() -> None:
        deadline = time.monotonic() + 3
        while len(h.sends()) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.2)
        h.result.write_text(json.dumps(GOOD_RESULT))
        h.feed(status("idle"))

    reply = Thread(target=answer)
    reply.start()
    out = h.run("closeout", "w1", "--timeout", "3", "--poll", "0.05", capsys=capsys)[1]
    reply.join()
    assert out["closeout"] == "answered" and out["status"] == "done"
    assert out["wait"]["state"] == "idle"


def test_blocked_during_closeout_wins_over_result(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.scenario(
        on_run=[status("idle")],
        on_send=[
            {},
            {"write_result": GOOD_RESULT, "events": [status("blocked", "question")]},
        ],
    )
    h.submit(capsys)
    out = h.run("closeout", "w1", "--timeout", "2", "--poll", "0.05", capsys=capsys)[1]
    assert out["wait"]["state"] == "blocked" and out["closeout"] == "refused"
    assert out["blocked_msg"] is None


def test_closeout_and_wait_preserve_exit(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.scenario(on_run=[status("idle")], on_send=[{"events": [exited(7)]}])
    h.submit(capsys)
    h.settle_feed()
    for cmd in ("closeout", "wait"):
        out = h.run(cmd, "w1", "--timeout", "0.1", capsys=capsys)[1]
        assert out["state"] == "exited" and out["exit_code"] == 7
    assert len(h.sends()) == 1


def test_failed_send_preserves_wait(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.scenario(
        on_run=[status("idle")], on_send=[{"events": [status("idle")]}, {"rc": 2}]
    )
    h.submit(capsys)
    h.settle_feed()
    assert h.run("closeout", "w1", capsys=capsys)[0] == 1
    assert h.run("wait", "w1", "--timeout", "0.1", capsys=capsys)[1]["state"] == "idle"
    assert rexw.load_worker("w1").closeout_count == 0
    h.run("finish", "w1", capsys=capsys)
    assert (
        h.run("wait", "w1", "--timeout", "0.1", capsys=capsys)[1]["state"] == "exited"
    )


def test_cross_session_and_resume(
    h: Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REX_BLOCK", "block:in-A")
    h.scenario(on_run=[status("idle")])
    h.submit(capsys)
    second_idle = status("idle")
    second_idle["payload"]["session_id"] = "session:B"
    h.scenario(session_id="session:B", on_run=[second_idle])
    h.submit(
        capsys,
        "--label",
        "w2",
        "--session",
        "other",
        "--result",
        str(h.tmp / "other.json"),
    )
    a, b = [c["argv"] for c in h.calls() if c["argv"][0] == "run"]
    assert "block:in-A" in a and "-b" not in b
    assert b[b.index("-s") + 1] == "session:B"
    workers = h.run("ls", capsys=capsys)[1]["workers"]
    assert [(w["label"], w["session"]) for w in workers] == [
        ("w1", SESSION),
        ("w2", "session:B"),
    ]
    h.run("finish", "w2", capsys=capsys)
    assert ["block", "close", "-s", "session:B", BLOCK] in [
        c["argv"] for c in h.calls()
    ]


def test_fresh_git_repo(h: Harness, capsys: pytest.CaptureFixture[str]) -> None:
    h.repo = h.tmp / "new"
    h.repo.mkdir()
    h._git("init", "-q")
    h.scenario(on_run=[status("idle")])
    h.submit(capsys)
    out = h.run("finish", "w1", capsys=capsys)[1]
    assert out["closed"] and "no diff" in out["diff"]["git"]


def test_cleanup_error_keeps_report(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.scenario(on_run=[status("idle")], close_rc=3)
    h.submit(capsys)
    code, out = h.run("finish", "w1", capsys=capsys)
    assert code == 1 and "exited 3" in out["error"]
    assert out["result_errors"] == ["missing"] and out["diff"]["changed"] == []
    assert Path(out["screen_capture"]).exists() and not out["closed"]
    assert not rexw.load_worker("w1").finished


def test_invalid_utf8_result(h: Harness, capsys: pytest.CaptureFixture[str]) -> None:
    h.scenario(on_run=[status("idle")])
    h.submit(capsys)
    h.result.write_bytes(b"\xff")
    out = h.run("finish", "w1", capsys=capsys)[1]
    assert not out["result_valid"] and out["result_errors"] and out["closed"]


def test_private_state(h: Harness, capsys: pytest.CaptureFixture[str]) -> None:
    h.scenario(on_run=[status("idle")])
    old = os.umask(0o022)
    try:
        out = h.submit(capsys)
        h.run("finish", "w1", capsys=capsys)
    finally:
        os.umask(old)
    directory = Path(out["state_dir"])
    for path in (directory.parent, directory):
        assert path.stat().st_mode & 0o077 == 0


def test_reused_recorder_pid(h: Harness, capsys: pytest.CaptureFixture[str]) -> None:
    h.scenario(on_run=[status("idle")])
    h.submit(capsys)
    other = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", "audio_recording"],
        start_new_session=True,
    )
    h.procs.append(other)
    worker = rexw.load_worker("w1")
    real_pid = worker.recorder_pid
    worker.recorder_pid = other.pid
    rexw.save_worker(worker)
    try:
        out = h.run("finish", "w1", capsys=capsys)[1]
        assert not out["recorder_stopped"] and other.poll() is None
    finally:
        os.killpg(real_pid, signal.SIGKILL)


def test_events_dies_with_recorder(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.scenario(on_run=[status("idle")])
    h.submit(capsys)
    group = rexw.load_worker("w1").recorder_pid
    child = int((h.fake / "subscribed").read_text())
    fd = os.pidfd_open(child)
    try:
        os.kill(group, signal.SIGKILL)
        h.run("finish", "w1", capsys=capsys)
        if not select.select([fd], [], [], 2)[0]:
            signal.pidfd_send_signal(fd, signal.SIGKILL)
            pytest.fail("rex events outlived its recorder")
    finally:
        os.close(fd)


def test_non_utf8_process_name(h: Harness) -> None:
    marker = h.tmp / "ready"
    pid = h.spawn(
        f"from pathlib import Path; import time; Path('/proc/self/comm').write_bytes(b'bad\\xff'); Path({str(marker)!r}).touch(); time.sleep(60)"
    )
    deadline = time.monotonic() + 3
    while not marker.exists():
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert pid in rexw.proc_table()


@pytest.mark.parametrize("command", ["submit", "closeout"])
def test_overlapping_label_commands(
    h: Harness,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    h.scenario(on_run=[status("idle")])
    if command == "closeout":
        h.submit(capsys)
        worker = rexw.load_worker("w1")
        worker.closeout_count = 2
        rexw.save_worker(worker)
        other = ["closeout", "w1", "--timeout", "0.1"]
    else:
        other = [
            "submit",
            "--label",
            "w1",
            "--agent",
            "cursor",
            "--settle",
            "0",
            "--cwd",
            str(h.repo),
            "--prompt-file",
            str(h.prompt),
        ]
    original = rexw.rex
    overlap = []

    def race(*args: str, stdin: str | None = None) -> str:
        if args[0] == ("run" if command == "submit" else "send"):
            second = subprocess.run(
                [sys.executable, rexw.__file__, *other],
                capture_output=True,
                text=True,
                timeout=5,
            )
            overlap.append(second.returncode)
            if not second.returncode and command == "submit":
                os.killpg(rexw.load_worker("w1").recorder_pid, signal.SIGKILL)
        return original(*args, stdin=stdin)

    monkeypatch.setattr(rexw, "rex", race)
    if command == "submit":
        h.submit(capsys, agent="cursor")
    else:
        h.run(*other, capsys=capsys)
    assert overlap == [1]
    assert len(h.sends()) == (1 if command == "submit" else 2)


@pytest.mark.parametrize(
    "instruction",
    [
        "Never run `rex skill setup`",
        "`idle`, `done` or `quiet` → step 3",
        "`error` → read the screen",
        "`timed_out: true` → step 3",
        "`wait.state: blocked`",
        "match the session ID",
        "untracked files",
    ],
)
def test_skill_routes(instruction: str) -> None:
    skill = (
        Path(__file__).resolve().parents[3]
        / "layers/slash-commands/common/common/rex-worker/command.md"
    )
    assert instruction in skill.read_text()


# --- helpers ---------------------------------------------------------------------


def test_decode_msg_reports_raw_value() -> None:
    assert rexw.decode_msg("SGk") == ("Hi", False)
    assert rexw.decode_msg("not base64!") == ("not base64!", True)


def test_unknown_worker_fails_loud(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = h.run("check", "nope", capsys=capsys)
    assert code == 1 and "no worker 'nope'" in out["error"]


def test_corrupt_event_log_fails_loud(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange
    h.scenario(on_run=[status("idle")])
    h.submit(capsys)
    with (h.state / "rexw" / "w1" / "events.jsonl").open("a") as log:
        log.write("{not json\n")
    # Act
    code, out = h.run("check", "w1", capsys=capsys)
    # Assert
    assert code == 1 and "is corrupt" in out["error"]
