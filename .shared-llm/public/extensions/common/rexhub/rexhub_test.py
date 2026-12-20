# pyright: reportMissingImports=false
"""Offline tests for rexhub. A fake `rex` on PATH emits canned event lines."""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path
from threading import Thread
from typing import Any
from unittest.mock import patch

import pytest

_spec = importlib.util.spec_from_file_location(
    "rexhub_tested", Path(__file__).with_name("rexhub.py")
)
assert _spec and _spec.loader
rexhub = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = rexhub
_spec.loader.exec_module(rexhub)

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

    def session_event(kind, payload):
        event = {{"type": kind, "payload": payload}}
        emit([{{"type": "session_event", "payload": {{"session_id": argv[2], "event": event}}}}])

    if argv[:1] == ["version"]:
        sys.stdout.write(scenario.get("version_stdout", json.dumps({{
            "rex_version": "1.0.1", "platform": "linux_amd64", "commit": "a" * 40,
            "built_at": "2026-12-03T16:21:45Z", "dirty": False, "api_revision": 31,
        }})))
        sys.exit(scenario.get("version_rc", 0))
    if argv[:2] == ["session", "inspect"]:
        if "block:closed" in argv:
            sys.exit(3)
        print(json.dumps({{"session_id": scenario.get("session_id", "session:01a1-test")}}))
        sys.exit(0)
    if argv[:1] == ["events"]:
        time.sleep(scenario.get("connect_delay", 0))
        offset = feed.stat().st_size if feed.exists() else 0
        (base / "subscribed").write_text(str(os.getpid()))
        session_event("client_connected", {{"client_id": "client:test"}})
        while True:
            if feed.exists():
                data = feed.read_bytes()
                end = data.rfind(b"\\n") + 1
                if end > offset:
                    sys.stdout.write(data[offset:end].decode())
                    sys.stdout.flush()
                    offset = end
                    if scenario.get("disconnect"):
                        sys.exit(0)
            time.sleep(0.02)
    if argv[:1] == ["run"]:
        block = scenario["block_id"]
        print(json.dumps({{"anchor_id": "block:anchor", "block_ids": [block],
                          "split_ids": ["split:test"], "revision": 2}}))
        session_event("block_created", {{"block_id": block}})
        emit(scenario.get("on_run", []))
        sys.exit(0)
    if argv[:1] == ["send"]:
        if "--submit" in argv:
            sys.exit("Error: unknown flag: --submit")
        if " _turn " in stdin:
            import shlex, subprocess
            sys.exit(subprocess.run(shlex.split(stdin), capture_output=True).returncode not in (0, 1, 124, 137))
        assert stdin.startswith("\\x1b[200~") and stdin.endswith("\\x1b[201~")
        if "closeout_token: " in stdin and "on_paste" in scenario:
            emit(scenario["on_paste"])
            time.sleep(0.1)
        sys.exit(0)
    if argv[:1] == ["send-key"] and argv[-1] == "enter":
        stdin = json.loads((base / "calls.jsonl").read_text().splitlines()[-2])["stdin"][6:-6]
        sends = scenario.get("on_send", [])
        done = sum(1 for line in (base / "calls.jsonl").read_text().splitlines()
                   if json.loads(line)["argv"][:1] == ["send"])
        step = sends[done - 1] if done - 1 < len(sends) else {{}}
        if step.get("rc"):
            sys.exit(step["rc"])
        if step.get("write_result") is not None:
            result = step["write_result"]
            if "closeout_token: " in stdin:
                result["closeout_token"] = stdin.split("closeout_token: ")[-1].strip()
            Path(step["result_path"]).write_text(json.dumps(result))
        emit(step.get("events", []))
        sys.exit(0)
    if argv[:2] == ["block", "call"]:
        records = {{}}
        last = scenario.get("last_exit")
        for line in feed.read_text().splitlines():
            event = json.loads(line)["payload"]["event"]
            payload = event["payload"]
            if payload.get("block_id") != argv[-1]:
                continue
            if event["type"] == "block_closed":
                sys.exit(3)
            body = payload.get("payload", {{}})
            if payload.get("name") == "program_status_changed":
                records[body["id"]] = body["record"]
            elif payload.get("name") == "program_status_removed":
                for key in body["ids"]:
                    records.pop(key, None)
            elif payload.get("name") == "child_exited":
                last = body
        if argv[2] == "program_status":
            print(json.dumps({{"records": list(records.values())}}))
            sys.exit(0)
        assert argv[2] == "process"
        child = {{"pid": scenario["pid"], "name": "agent", "cwd": "/tmp"}}
        reply = {{"last_exit": last, "home": "/home/user"}}
        if last is None:
            reply.update(foreground=scenario.get("foreground", child), child=child)
        print(json.dumps(reply))
        sys.exit(0)
    if argv[:1] == ["capture"]:
        print("last screen of the worker")
        sys.exit(scenario.get("capture_rc", 0))
    if argv[:2] == ["block", "close"]:
        sys.exit(scenario.get("close_rc", 0))
    if argv[:1] == ["send-key"]:
        sys.exit(scenario.get("interrupt_rc", 0))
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
    state: str,
    kind: str | None = None,
    msg: str | None = None,
    *,
    app: str = "agent",
    status_id: str = "",
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "state": state,
        "app": app,
        "effective_app": app,
        "updated_at": "2026-12-03T16:21:45.123456789Z",
        "owner": {"pid": 123, "name": "agent"},
    }
    if status_id:
        record["id"] = status_id
    if kind:
        record["kind"] = kind
    if msg:
        record["msg"] = msg
    return ev_block(
        "program_status_changed",
        {"id": status_id, "record": record, "reason": "report"},
    )


def exited(code: int = 0) -> dict[str, Any]:
    body: dict[str, Any] = {"exit_code": code}
    if code:
        body["error"] = f"exit status {code}"
    return ev_block("child_exited", body)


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
        monkeypatch.delenv("REX_SERVER", raising=False)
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
        code = rexhub.main(list(argv))
        out = capsys.readouterr().out.strip().splitlines()
        assert len(out) == 1, out
        return code, json.loads(out[0])

    def submit(
        self, capsys: pytest.CaptureFixture[str], *extra: str, agent: str = "claude"
    ) -> dict[str, Any]:
        code, out = self.run(
            *self.submit_args(agent),
            "--result",
            str(self.result),
            "--ready-timeout",
            "5",
            "--poll",
            "0.05",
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
        return [c["stdin"][6:-6] for c in self.calls() if c["argv"][:1] == ["send"]]

    def answer(self, **fields: Any) -> None:
        token = self.sends()[-1].split("closeout_token: ")[-1].strip()
        self.result.write_text(
            json.dumps({**GOOD_RESULT, **fields, "closeout_token": token})
        )

    def submit_args(
        self, agent: str = "cursor", *, interactive: bool = True
    ) -> list[str]:
        return [
            "submit",
            "--label",
            "w1",
            *(["--mode", "interactive", "--settle", "0.1"] if interactive else []),
            "--agent",
            agent,
            "--cwd",
            str(self.repo),
            "--prompt-file",
            str(self.prompt),
        ]

    def feed(self, *events: dict[str, Any]) -> None:
        with (self.fake / "feed.jsonl").open("a") as sink:
            for event in events:
                sink.write(json.dumps(event) + "\n")

    def settle_feed(self) -> None:
        """Wait until the recorder has stamped every fed line."""
        feed = self.fake / "feed.jsonl"
        want = len(feed.read_text().splitlines()) if feed.exists() else 0
        log = self.state / "rexhub" / "w1" / "events.jsonl"
        deadline = time.time() + 5
        while time.time() < deadline:
            if log.exists() and len(log.read_text().splitlines()) >= want:
                return
            time.sleep(0.02)
        raise AssertionError("recorder did not catch up")

    def cleanup(self) -> None:
        for path in (
            (self.state / "rexhub").glob("*/worker.json")
            if (self.state / "rexhub").is_dir()
            else []
        ):
            worker = rexhub.load_worker(path.parent.name)
            if rexhub.recorder_alive(worker):
                os.killpg(worker.recorder_pid, signal.SIGKILL)
        for proc in self.procs:
            proc.kill()
            proc.wait()


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    harness = Harness(tmp_path, monkeypatch)
    yield harness
    harness.cleanup()


@pytest.fixture
def h(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> Harness:
    # Keep fixed labels for lifecycle tests. Submit tests below use real suffixes.
    monkeypatch.setattr(rexhub, "candidate_label", lambda name: name)
    return harness


# --- headless turns --------------------------------------------------------------


@pytest.mark.parametrize(
    "agent,events",
    [
        (
            "claude",
            [
                {"type": "system", "subtype": "init", "session_id": "abc"},
                {
                    "type": "result",
                    "session_id": "abc",
                    "is_error": False,
                    "subtype": "success",
                    "result": "done",
                    "stop_reason": "end_turn",
                },
            ],
        ),
        (
            "codex",
            [
                {"type": "thread.started", "thread_id": "abc"},
                {"type": "turn.started"},
                {
                    "type": "item.completed",
                    "item": {
                        "id": "item_1",
                        "type": "command_execution",
                        "command": "/bin/bash -lc 'head -1 sample.txt'",
                        "aggregated_output": "hello\n",
                        "exit_code": 0,
                        "status": "completed",
                    },
                },
                {"type": "turn.completed", "usage": {"input_tokens": 123}},
            ],
        ),
        (
            "pi",
            [
                {"type": "session", "version": 3, "id": "abc"},
                {
                    "type": "message_end",
                    "message": {
                        "role": "user",
                        "content": [{"type": "text", "text": "private task"}],
                    },
                },
                {
                    "type": "turn_end",
                    "message": {
                        "role": "assistant",
                        "stopReason": "stop",
                        "content": [{"type": "text", "text": "done"}],
                    },
                },
                {
                    "type": "agent_end",
                    "messages": [{"role": "user", "content": "private task"}],
                },
                {"type": "agent_settled", "aborted": False},
            ],
        ),
    ],
)
def test_headless_turns(
    h: Harness,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
    events: list[dict[str, Any]],
) -> None:
    h.scenario(on_run=[status("working")])
    h.prompt.write_text("private task")
    for var in ("PI_CODING_AGENT_SESSION_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        monkeypatch.setenv(var, str(h.tmp))
    script = h.bindir / agent
    script.write_text(f"""#!{sys.executable}
import json, re, sys
from pathlib import Path
assert Path.cwd() == Path({str(h.repo)!r})
text = sys.stdin.read()
assert "private task" not in str(sys.argv)
with open({str(h.tmp / "cli")!r}, "a") as log:
    print(json.dumps(sys.argv), file=log)
for event in {events!r}:
    print(json.dumps(event))
result = {GOOD_RESULT!r}
result["closeout_token"] = re.search(r'"closeout_token": "([a-f0-9]+)"', text)[1]
Path({str(h.result)!r}).write_text(json.dumps(result))
""")
    script.chmod(0o755)
    rules = ["Bash(npm install)", "Bash(npm run *)"] if agent == "claude" else []
    extra = [arg for rule in rules for arg in ("--allow-tool", rule)]
    code, submitted = h.run(
        *h.submit_args(agent, interactive=False),
        "--result",
        str(h.result),
        *extra,
        capsys=capsys,
    )
    assert code == 0 and submitted["mode"] == "headless"
    assert "private task" not in str(h.calls()) + Path(submitted["log"]).read_text()
    first = rexhub.load_worker("w1")
    assert first.exit_code == 0 and first.session_id == "abc"
    assert h.run("wait", "w1", capsys=capsys)[1]["state"] == "done"
    assert h.run("closeout", "w1", capsys=capsys)[1]["closeout_count"] == 0
    follow = ("continue", "w1", "--prompt-file", str(h.prompt))
    assert h.run(*follow, capsys=capsys)[0] == 1  # ID arrived before history
    if agent == "pi":
        history = Path(first.session_file)
        history.write_text('{"type":"session","id":"def"}\n{"type":"message"}\n')
        assert h.run(*follow, capsys=capsys)[0] == 1
        header = {"type": "session", "id": "abc"}
        resume = ["--session", first.session_file]
    elif agent == "codex":
        history = h.tmp / "sessions/2026/01/01/rollout-abc.jsonl"
        header = {"type": "session_meta", "payload": {"id": "abc"}}
        resume = ["resume", "abc"]
    else:
        history = h.tmp / "projects/project/abc.jsonl"
        header = {"type": "session-owner", "sessionId": "abc"}
        resume = ["--resume", "abc"]
    history.parent.mkdir(parents=True, exist_ok=True)
    history.write_text(json.dumps(header) + "\n")
    assert h.run(*follow, capsys=capsys)[0] == 1
    entry = {"pi": "message", "codex": "response_item", "claude": "user"}[agent]
    with history.open("a") as stream:
        print(json.dumps({"type": entry}), file=stream)
    assert h.run(*follow, capsys=capsys)[1]["block_id"] == BLOCK
    second = rexhub.load_worker("w1")
    assert second.turn == 2 and second.closeout_token != first.closeout_token
    h.result.write_text(
        json.dumps({**GOOD_RESULT, "closeout_token": first.closeout_token})
    )
    check = h.run("check", "w1", capsys=capsys)[1]
    assert check["state"] == "needs_result" and check["verdict"] == "quiet"
    assert h.run("closeout", "w1", capsys=capsys)[1]["closeout"] == "answered"
    assert rexhub.load_worker("w1").closeout_token == second.closeout_token
    calls = [json.loads(line) for line in (h.tmp / "cli").read_text().splitlines()]
    assert len(calls) == 3 and calls[1] == calls[2]
    if agent == "claude":
        for call in calls:
            assert call[call.index("--permission-mode") + 1] == "dontAsk"
            assert call[call.index("Bash(sleep *)") + 1 :][:2] == rules
    elif agent == "codex":
        assert "command_execution completed" in Path(submitted["log"]).read_text()
        for call in calls:
            assert call[1:5] == ["exec", "--json", "--sandbox", "workspace-write"]
            assert call[5:7] == ["-c", 'approvals_reviewer="auto_review"']
            assert call[7] == "-c" and call[8].startswith("approval_policy={granular={")
            assert "sandbox_approval=true" in call[8] and "--approve-for-me" not in call
    index = calls[1].index(resume[0])
    assert calls[1][index : index + 2] == resume
    assert not any(
        "program_status" in c["argv"] or "events" in c["argv"] for c in h.calls()
    )
    with patch.object(rexhub, "validate_result", wraps=rexhub.validate_result) as validate:
        finish = h.run("finish", "w1", capsys=capsys)[1]
        validate.assert_called_once()
    assert finish["closed"] and finish["result_valid"] and finish["state"] == "done"
    assert h.run("check", "w1", capsys=capsys)[1]["verdict"] == "exited"


def test_headless_closeout_cap(
    h: Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    h.scenario()
    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", str(h.tmp))
    script = h.bindir / "pi"
    script.write_text(f"""#!{sys.executable}
import sys
from pathlib import Path
header = '{{"type":"session","version":3,"id":"abc"}}'
Path(sys.argv[sys.argv.index("--session") + 1]).write_text(header + '\\n{{"type":"message"}}\\n')
print(header)
print('{{"type":"turn_end","message":{{"role":"assistant","stopReason":"stop","content":[]}}}}')
print('{{"type":"agent_settled","aborted":false}}')
""")
    script.chmod(0o755)
    assert h.run(*h.submit_args("pi", interactive=False), capsys=capsys)[0] == 0
    for count, expected in [
        (1, "no_valid_result"),
        (2, "no_valid_result"),
        (3, "unresponsive"),
        (3, "unresponsive"),
    ]:
        out = h.run("closeout", "w1", capsys=capsys)[1]
        assert out["state"] == "needs_result" and out["closeout"] == expected
        assert out["closeout_count"] == count and out["turn"] == count + 1
        assert h.run("ls", capsys=capsys)[1]["workers"][0]["closeout_count"] == count
        assert h.run("check", "w1", capsys=capsys)[1]["closeout_count"] == count
    assert len(h.sends()) == 4


def pending_turn(h: Harness, agent: str = "claude") -> rexhub.Worker:
    worker = rexhub.Worker(
        "w1",
        SESSION,
        BLOCK,
        agent,
        str(h.repo),
        str(h.result),
        0,
        0,
        None,
        mode="headless",
        turn=1,
    )
    rexhub.worker_dir("w1").mkdir(parents=True)
    rexhub.save_worker(worker)
    return worker


def test_no_send_during_pending_turn(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.scenario(on_run=[status("idle")])
    h.feed(status("idle"))
    pending_turn(h, "pi")
    wait = h.run("wait", "w1", "--timeout", "0.01", capsys=capsys)[1]
    assert wait["state"] == "working" and wait["timed_out"]
    check = h.run("check", "w1", capsys=capsys)[1]
    assert not check["alive"] and check["verdict"] != "active"
    assert (
        h.run("continue", "w1", "--prompt-file", str(h.prompt), capsys=capsys)[0] == 1
    )
    assert h.run("closeout", "w1", capsys=capsys)[1]["closeout"] == "refused"
    before = len(h.calls())
    assert not h.run("finish", "w1", capsys=capsys)[1]["closed"]
    assert len(h.calls()) == before + 1 and not h.sends()
    assert h.run("finish", "w1", "--force", capsys=capsys)[0] == 1
    assert not rexhub.load_worker("w1").finished


@pytest.mark.parametrize("interrupt", [False, True])
def test_reap_headless_group_before_close(
    h: Harness,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    interrupt: bool,
) -> None:
    h.feed(status("working"))
    worker = pending_turn(h)
    directory = rexhub.worker_dir("w1")
    (directory / "stdin").write_text("timer drill")
    agent = h.bindir / "claude"
    agent.write_text(
        '#!/bin/sh\necho \'{"type":"system","subtype":"init","session_id":"abc"}\'\nexec sleep 12\n'
    )
    agent.chmod(0o755)
    runner = subprocess.Popen(
        [sys.executable, rexhub.__file__, "_turn", str(directory)],
        stdout=subprocess.DEVNULL,
    )
    h.procs.append(runner)
    h.scenario(pid=os.getpid(), foreground={"pid": runner.pid, "name": "python3"})
    deadline = time.monotonic() + 5
    log = rexhub.turn_log(worker)
    while not log.exists() or not log.stat().st_size:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    check = h.run("check", "w1", capsys=capsys)[1]
    assert check["verdict"] == "active" and check["descendants"] == 1
    assert rexhub.load_worker("w1").allow_tool == []
    pid = check["pid"]
    assert os.getpgid(pid) == pid
    original = rexhub.rex

    def observed(*args: str) -> str:
        if args[:2] == ("block", "close"):
            with pytest.raises(ProcessLookupError):
                os.killpg(pid, 0)
        return original(*args)

    monkeypatch.setattr(rexhub, "rex", observed)
    if interrupt:
        runner.send_signal(signal.SIGINT)
        runner.wait(timeout=3)
        h.scenario(pid=os.getpid())  # Rex returns the shell to the foreground.
        wait = h.run("wait", "w1", "--timeout", "1", capsys=capsys)[1]
        assert wait["state"] == "failed" and wait["reason"] == "interrupted"
        assert wait["session_id"] == "abc" and not wait["timed_out"]
        check = h.run("check", "w1", capsys=capsys)[1]
        assert not check["alive"] and check["verdict"] == "quiet"
    code, out = h.run("finish", "w1", "--force", capsys=capsys)
    assert code == 0 and out["forced"] and out["closed"] and not out["result_valid"]
    assert runner.wait(timeout=2) == out["exit_code"] == (130 if interrupt else 143)
    assert rexhub.load_worker("w1").finished


@pytest.mark.parametrize("closed", [False, True])
def test_missing_runner_exit(
    h: Harness, capsys: pytest.CaptureFixture[str], closed: bool
) -> None:
    h.scenario()
    event = exited()
    event["payload"]["event"] = {"type": "block_closed", "payload": {"block_id": BLOCK}}
    h.feed(event if closed else status("idle"))
    worker = pending_turn(h)
    with subprocess.Popen(["true"], start_new_session=True) as gone:
        worker.turn_pid = gone.pid
    worker.prompt_sent = True
    rexhub.turn_log(worker).touch()
    rexhub.save_worker(worker)
    check = h.run("check", "w1", capsys=capsys)[1]
    assert not check["alive"] and check["verdict"] != "active"
    wait = h.run("wait", "w1", "--timeout", "1", capsys=capsys)[1]
    assert wait["state"] == ("exited" if closed else "failed")
    code, out = h.run("finish", "w1", "--force", capsys=capsys)
    assert code == 0 and out["forced"] and out["closed"] and out["exit_code"] is None
    assert rexhub.load_worker("w1").finished
    closes = [c for c in h.calls() if c["argv"][:2] == ["block", "close"]]
    assert len(closes) == int(not closed)


def test_notification_or_child_is_not_root_result() -> None:
    events = rexhub.TurnEvents(session_id="abc")
    event = dict(
        type="result", session_id="abc", is_error=False, subtype="success", result="ok"
    )
    for changes in (
        {"result": ""},
        {"parent_tool_use_id": "child"},
        {"session_id": "other"},
    ):
        events.consume("claude", {**event, **changes})
        assert not events.final
    events.consume("claude", event)
    assert events.final


@pytest.mark.parametrize(
    "agent,event",
    [
        (
            "claude",
            {
                "type": "result",
                "session_id": "abc",
                "subtype": "success",
                "is_error": True,
                "result": "bad model",
            },
        ),
        ("codex", {"type": "turn.failed", "error": {"message": "bad model"}}),
        (
            "pi",
            {
                "type": "turn_end",
                "message": {
                    "role": "assistant",
                    "stopReason": "error",
                    "errorMessage": "bad model",
                },
            },
        ),
    ],
)
def test_error_events(agent: str, event: dict[str, Any]) -> None:
    events = rexhub.TurnEvents(session_id="abc")
    events.consume(agent, event)
    assert events.error and "bad model" in events.error and not events.final


@pytest.mark.parametrize(
    "code,error,state",
    [
        (124, None, "timed_out"),
        (137, None, "timed_out"),
        (1, None, "failed"),
        (0, "no final", "failed"),
    ],
)
def test_exit_overrides_file(
    h: Harness, code: int, error: str | None, state: str
) -> None:
    worker = rexhub.Worker(
        "w1",
        SESSION,
        BLOCK,
        "pi",
        str(h.repo),
        str(h.result),
        0,
        0,
        None,
        mode="headless",
        turn=1,
        exit_code=code,
        turn_error=error,
        closeout_token="ok",
    )
    h.result.write_text(json.dumps({**GOOD_RESULT, "closeout_token": "ok"}))
    log = rexhub.turn_log(worker)
    log.parent.mkdir(parents=True)
    log.write_text("diagnostic")
    facts = rexhub.turn_facts(worker)
    assert (
        facts["state"] == state
        and facts["exit_code"] == code
        and facts["tail"] == "diagnostic"
    )


# --- rex presence ----------------------------------------------------------------


def test_submit_rex_missing(
    h: Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Arrange
    empty = h.tmp / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    # Act
    code, out = h.run(*h.submit_args("claude", interactive=False), capsys=capsys)
    # Assert
    assert code == 1
    assert "rex not found on PATH" in out["error"]


def test_submit_wrong_rex(h: Harness, capsys: pytest.CaptureFixture[str]) -> None:
    # Arrange: Debian's Perl Rex prints a plain version line, not JSON
    h.scenario(version_stdout="(R)?ex 1.14.3\n")
    # Act
    code, out = h.run(*h.submit_args("claude", interactive=False), capsys=capsys)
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
    assert argvs[send_index] == ["send", "-s", SESSION, "-b", BLOCK]
    assert argvs[send_index + 1] == ["send-key", "-s", SESSION, "-b", BLOCK, "enter"]
    run = argvs[run_index]
    assert run[run.index("--") + 1 :] == ["claude"]  # no startup prompt argument
    assert "--keep-open" in run and "--focus=false" in run
    assert run[run.index("-c") + 1] == str(h.repo)
    (prompt,) = h.sends()
    assert prompt.startswith("Do the task.")
    assert 'Use "" for closeout_token until' in prompt
    assert str(h.result) in prompt
    for name in rexhub.RESULT_FIELDS:
        assert name in prompt
    worker = json.loads((h.state / "rexhub" / "w1" / "worker.json").read_text())
    assert worker["start_head"] == h._git("rev-parse", "HEAD").strip()
    assert worker["recorder_pid"] > 0


def test_submit_never_sends_prompt_without_ready(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # done can be the last report before exit. It is not an input prompt.
    h.scenario(on_run=[status("working"), status("done")])
    # Act
    code, out = h.run(
        *h.submit_args("claude"),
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


@pytest.mark.parametrize(
    "agent,executable",
    [
        ("claude", "claude"),
        ("codex", "codex"),
        ("pi", "pi"),
        ("cursor", "cursor-agent"),
    ],
)
def test_submit_passes_agent_args(
    h: Harness, capsys: pytest.CaptureFixture[str], agent: str, executable: str
) -> None:
    h.scenario(on_run=[status("idle")])
    h.submit(capsys, "--", "--model", "x", agent=agent)
    run = next(c["argv"] for c in h.calls() if c["argv"][:1] == ["run"])
    assert "--json" in run[: run.index("--")]
    assert run[run.index("--") + 1 :] == [executable, "--model", "x"]


@pytest.mark.parametrize("mode", ["explicit", "default", "relative-state"])
def test_worker_result_path(
    h: Harness,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    monkeypatch.chdir(h.tmp)
    args = h.submit_args()
    if mode == "explicit":
        args += ["--result", "result.json"]
        expected = h.repo / "result.json"
    else:
        if mode == "relative-state":
            monkeypatch.setenv("XDG_STATE_HOME", "state")
        expected = h.repo / ".rexhub/w1/result.json"
    h.scenario()
    code, out = h.run(*args, capsys=capsys)
    assert code == 0 and out["result_path"] == str(expected)
    assert str(expected) in h.sends()[0].splitlines()
    h.run("closeout", "w1", "--timeout", "0.05", capsys=capsys)
    h.result = expected
    h.answer()
    assert h.run("finish", "w1", capsys=capsys)[1]["result_valid"]


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_startup_block_resumes_original_task_once(
    h: Harness, capsys: pytest.CaptureFixture[str], agent: str
) -> None:
    msg = None if agent == "codex" else "trust this folder"
    key = "startup/trust" if agent == "codex" else ""
    event = status("blocked", "permission", msg, app=agent, status_id=key)
    h.scenario(on_run=[event])
    code, out = h.run(*h.submit_args(agent), "--ready-timeout", "1", capsys=capsys)
    assert code == 0 and out["state"] == "blocked" and not out["prompt_sent"]
    assert out["blocked_msg"] == msg and out["block_id"] == BLOCK
    assert out["session"] == SESSION and not h.sends()
    h.prompt.unlink()
    resume = ("submit", "--continue", "w1", "--poll", "0.05", "--ready-timeout", "2")
    assert h.run(*resume, capsys=capsys)[1]["state"] == "blocked"
    assert not h.sends()
    if agent == "codex":
        h.feed(ev_block("program_status_removed", {"ids": [key], "reason": "clear"}))
    else:
        h.feed(status("working"))
    h.settle_feed()

    def ready() -> None:
        time.sleep(0.2)
        h.feed(status("idle"))

    thread = Thread(target=ready)
    thread.start()
    code, sent = h.run(*resume, capsys=capsys)
    thread.join()
    assert code == 0 and sent["prompt_sent"] and sent["ready"] == "idle"
    assert h.run(*resume, capsys=capsys)[0] == 1
    assert len([c for c in h.calls() if c["argv"][0] == "run"]) == 1
    (task,) = h.sends()
    assert task.startswith("Do the task.") and out["result_path"] in task
    assert h.run("wait", "w1", "--timeout", "0.05", capsys=capsys)[1]["timed_out"]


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


@pytest.mark.parametrize("kind", ["question", "permission"])
def test_blocked_during_turn(
    h: Harness, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    h.scenario(
        on_run=[status("idle")],
        on_send=[
            {"events": [status("working"), status("blocked", kind, "Which file?")]}
        ],
    )
    h.submit(capsys)
    for command in ("wait", "check", "closeout"):
        code, out = h.run(command, "w1", capsys=capsys)
        assert code == 0 and out["state"] == "blocked"
        assert out["blocked_kind"] == kind and out["blocked_msg"] == "Which file?"
        if command == "check":
            assert out["verdict"] == "blocked"
    assert out["closeout"] == "refused" and len(h.sends()) == 1


def test_wait_times_out_while_working_and_ignores_ready_idle(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Clearing a root status does not mean the agent stopped.
    h.scenario(
        on_run=[status("idle")],
        on_send=[
            {
                "events": [
                    status("blocked", "question"),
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
        "next": "wait",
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
        "next": "wait",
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
        status("idle", status_id="child"),
        status("blocked", "permission", app="codex", status_id="startup/trust"),
    )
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
    table = {100: (1, 0.1, 1), 101: (100, 0.0, 2)}
    monkeypatch.setattr(rexhub, "proc_table", lambda: table)
    h.scenario(
        pid=100, on_run=[status("idle")], on_send=[{"events": [status("working")]}]
    )
    h.submit(capsys)
    table[101] = (100, 0.5, 2)
    # Act
    _code, out = h.run("check", "w1", capsys=capsys)
    # Assert
    assert out["verdict"] == "active"
    assert out["alive"] is True and out["cpu_delta_seconds"] >= rexhub.ACTIVE_CPU_SECONDS
    assert out["recorder_alive"] is True and out["descendants"] == 1


def test_working_prevents_quiet_and_closeout(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # An I/O-bound worker looks quiet even though its turn is not over.
    h.scenario(on_run=[status("idle")], on_send=[{"events": [status("working")]}])
    h.submit(capsys)
    # Act
    _code, out = h.run("check", "w1", capsys=capsys)
    # Assert
    assert out["verdict"] == "active"
    assert out["state"] == "working"
    reply = h.run("closeout", "w1", capsys=capsys)[1]
    assert reply["closeout"] == "refused" and reply["state"] == "working"
    assert len(h.sends()) == 1 and reply["closeout_count"] == 0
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


def test_closeout_answered_reads_result_status(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: the worker writes a result before the question is asked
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
    h.result.write_text(json.dumps({**GOOD_RESULT, "status": "not_finished"}))
    # Act
    _code, out = h.run(
        "closeout", "w1", "--timeout", "5", "--poll", "0.05", capsys=capsys
    )
    # Assert
    assert out["closeout"] == "answered" and out["status"] == "done"
    assert "Are you done, waiting on input, or not finished?" in h.sends()[1]
    assert "closeout_token: " in h.sends()[1]
    assert [c["argv"] for c in h.calls() if c["argv"][0] == "send-key"] == [
        ["send-key", "-s", SESSION, "-b", BLOCK, "enter"]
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
    assert h.run("ls", capsys=capsys)[1]["workers"][0]["closeout_count"] == 3
    assert h.run("check", "w1", capsys=capsys)[1]["closeout_count"] == 3
    questions = h.sends()[1:]
    assert len(questions) == len(set(questions)) == 3
    assert all("Write the result file" in q for q in questions)
    h.answer()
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
    h.run("closeout", "w1", "--timeout", "0.05", capsys=capsys)
    h.answer(what_was_changed=["b.txt", sha[:10]])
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
    worker = rexhub.load_worker("w1")
    deadline = time.time() + 5
    while rexhub.recorder_alive(worker) and time.time() < deadline:
        time.sleep(0.05)
    assert not rexhub.recorder_alive(worker)


def test_finish_rejects_bad_file(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange
    h.scenario(on_run=[status("idle")])
    h.submit(capsys)
    bad = {
        **GOOD_RESULT,
        "status": "finished",
        "extra": 1,
        "issues_hit": "none",
        "closeout_token": "wrong",
    }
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
    (h.repo / "two words.txt").write_text("u\n")
    (h.repo / "café.txt").write_text("u\n")
    h._git("add", "café.txt")
    h.run("closeout", "w1", "--timeout", "0.05", capsys=capsys)
    h.answer(what_was_changed=["a.txt", "two words.txt", "café.txt"])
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


# --- cursor ----------------------------------------------------------------------


def test_cursor_working_takes_precedence_over_quiet_process(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.scenario(
        on_run=[status("idle", app="grok")],
        on_send=[{"events": [status("working", msg="Thinking", app="grok")]}],
    )
    h.submit(capsys, agent="cursor")
    out = h.run(
        "wait", "w1", "--timeout", "0.2", "--quiet-window", "0.05", capsys=capsys
    )[1]
    assert out["state"] == "working" and out["timed_out"]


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
    out = h.run("wait", "w1", "--timeout", "0.1", capsys=capsys)[1]
    assert out["state"] == "exited" and out["exit_code"] == 9


def test_cursor_closeout_needs_new_window(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.scenario()
    h.submit(capsys, agent="cursor")
    worker = rexhub.load_worker("w1")
    worker.last_check_at -= 120
    rexhub.save_worker(worker)
    out = h.run("closeout", "w1", "--timeout", "0.1", capsys=capsys)[1]
    assert out["wait"]["timed_out"]


def test_cursor_full_window_includes_later_activity(
    h: Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    h.scenario()
    h.submit(capsys, agent="cursor")
    now = rexhub.load_worker("w1").last_check_at
    start = now

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(rexhub.time, "time", lambda: now)
    monkeypatch.setattr(rexhub.time, "monotonic", lambda: now)
    monkeypatch.setattr(rexhub.time, "sleep", advance)
    monkeypatch.setattr(
        rexhub, "tree_facts", lambda pid: {"1:1": float(now >= start + 30)}
    )
    out = h.run("wait", "w1", capsys=capsys)[1]
    assert out["timed_out"] and now - start == 100
    check = h.run("check", "w1", capsys=capsys)[1]
    assert check["verdict"] == "active" and check["cpu_delta_seconds"] == 0
    out = h.run("wait", "w1", capsys=capsys)[1]
    assert out["state"] == "quiet" and now - start == 120


@pytest.mark.parametrize("command", ["wait", "closeout"])
def test_wait_bounds(command: str) -> None:
    parser = rexhub.build_parser()
    assert 0 < parser.parse_args([command, "w1"]).timeout <= 100
    assert parser.parse_args([command, "w1", "--timeout", "480"]).timeout == 480
    for value in ("540", "800", "nan", "inf", "-1"):
        with pytest.raises(SystemExit):
            parser.parse_args([command, "w1", "--timeout", value])


@pytest.mark.parametrize(
    "command", ["submit", "wait", "closeout", "check", "finish", "ls"]
)
def test_default_command_budget(
    h: Harness,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    def budget(args: Any) -> dict[str, int]:
        return {"alarm": signal.alarm(0), "ready": getattr(args, "ready_timeout", 0)}

    monkeypatch.setattr(rexhub, "dispatch", budget)
    args = h.submit_args() if command == "submit" else [command]
    if command not in ("submit", "ls"):
        args.append("w1")
    code, out = h.run(*args, capsys=capsys)
    assert code == 0 and 0 < out["alarm"] <= 110
    if command == "submit":
        assert out["ready"] + 15 < out["alarm"]
    if command in ("wait", "closeout"):
        _, out = h.run(*args, "--timeout", "480", capsys=capsys)
        assert 480 < out["alarm"] < 600


def test_check_after_timeout(h: Harness, capsys: pytest.CaptureFixture[str]) -> None:
    h.scenario(on_run=[status("idle")], on_send=[{"events": [status("working")]}])
    h.submit(capsys)
    h.settle_feed()
    out = h.run("wait", "w1", "--timeout", "0.1", capsys=capsys)[1]
    assert out["timed_out"] and out["next"] == "wait"
    assert h.run("check", "w1", capsys=capsys)[1]["verdict"] == "active"
    h.feed(status("idle"))
    h.settle_feed()
    assert h.run("wait", "w1", capsys=capsys)[1]["state"] == "idle"


def test_closeout_rejects_previous_result(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.scenario(on_run=[status("idle")], on_send=[{}, {"events": [status("working")]}])
    h.submit(capsys)
    h.result.write_text(json.dumps(GOOD_RESULT))
    out = h.run("closeout", "w1", "--timeout", "0.1", capsys=capsys)[1]
    finish = h.run("finish", "w1", capsys=capsys)[1]
    assert out["wait"]["timed_out"] and out["closeout"] == "no_valid_result"
    assert not finish["result_valid"] and finish["result_errors"]
    assert json.loads(h.result.read_text()) == GOOD_RESULT


def test_codex_paste_idle_does_not_end_closeout(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.scenario(
        on_run=[status("idle", app="codex")],
        on_paste=[status("idle", app="codex")],
        on_send=[{"events": [status("done", app="codex")]}, {}],
    )
    h.submit(capsys, agent="codex")
    h.settle_feed()
    out = h.run("closeout", "w1", "--timeout", "0.1", capsys=capsys)[1]
    assert out["wait"]["timed_out"]
    assert "last tool call" in h.sends()[-1]
    h.feed(status("working"), status("idle"))
    h.settle_feed()
    assert h.run("wait", "w1", "--timeout", "0.1", capsys=capsys)[1]["state"] == "idle"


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
        h.answer()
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


def test_permission_before_write_preserves_closeout(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.scenario(
        on_run=[status("idle")],
        on_send=[{}, {"events": [status("blocked", "permission", "Write result?")]}],
    )
    h.submit(capsys)
    out = h.run("closeout", "w1", "--timeout", "2", "--poll", "0.05", capsys=capsys)[1]
    assert out["state"] == "blocked" and out["blocked_msg"] == "Write result?"
    h.feed(status("working"))
    h.answer()
    h.feed(status("idle"))
    h.settle_feed()
    assert h.run("wait", "w1", capsys=capsys)[1]["state"] == "idle"
    _, reply = h.run("closeout", "w1", "--timeout", "0.1", capsys=capsys)
    assert reply["closeout"] == "answered" and reply["closeout_count"] == 1
    for flags in (["--keep"], []):
        code, out = h.run("finish", "w1", *flags, capsys=capsys)
        assert code == 0 and out["result_valid"] and out["result"]["status"] == "done"
    assert len(h.sends()) == 2


def test_finish_excludes_worker_results_from_both_sides_of_diff(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    sub = h.repo / "sub"
    (sub / ".rexhub").mkdir(parents=True)
    (sub / ".rexhub/old").touch()
    h.scenario(on_run=[status("idle")])
    code, out = h.run(*h.submit_args("pi"), "--cwd", str(sub), capsys=capsys)
    assert code == 0
    h.result = Path(out["result_path"])
    (sub / "edit").touch()
    h.run("closeout", "w1", "--timeout", "0.05", capsys=capsys)
    h.answer(what_was_changed=["edit", str(h.result), ".rexhub/other"])
    h._git("add", "sub/.rexhub/old")
    diff = h.run("finish", "w1", capsys=capsys)[1]["diff"]
    assert diff["preexisting"] == [] and diff["changed"] == ["sub/edit"]
    assert diff["changed_but_unclaimed"] == diff["claimed_but_unchanged"] == []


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
    assert rexhub.load_worker("w1").closeout_count == 0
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
    calls = [c["argv"] for c in h.calls()]
    assert ["session", "inspect", "other", "--json"] in calls
    assert ["events", "-s", "session:B", "--json"] in calls
    workers = h.run("ls", capsys=capsys)[1]["workers"]
    assert [(w["label"], w["session"]) for w in workers] == [
        ("w1", SESSION),
        ("w2", "session:B"),
    ]
    assert workers[1]["cwd"] == str(h.repo) and workers[1]["block_id"] == BLOCK
    assert not workers[1]["finished"]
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
    assert not rexhub.load_worker("w1").finished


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
    worker = rexhub.load_worker("w1")
    real_pid = worker.recorder_pid
    worker.recorder_pid = other.pid
    rexhub.save_worker(worker)
    try:
        out = h.run("finish", "w1", capsys=capsys)[1]
        assert not out["recorder_stopped"] and other.poll() is None
    finally:
        os.killpg(real_pid, signal.SIGKILL)


def test_non_utf8_process_name(h: Harness) -> None:
    marker = h.tmp / "ready"
    pid = h.spawn(
        f"from pathlib import Path; import time; Path('/proc/self/comm').write_bytes(b'bad\\xff'); Path({str(marker)!r}).touch(); time.sleep(60)"
    )
    deadline = time.monotonic() + 3
    while not marker.exists():
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert pid in rexhub.proc_table()


@pytest.mark.parametrize(
    "instruction",
    [
        "Never run `rex skill setup`",
        "`idle`, `done` or `quiet` → step 3",
        "`error` → read the screen",
        "`timed_out: true` → call `wait` again",
        "submit --continue <label>",
        "600 seconds",
        "480 seconds",
        "close a headless worker early",
        "finish <label> --force",
        "--allow-tool 'Bash(npm install)'",
        "Never send `closeout` while `working`",
        "After a timeout or a question, run `finish <label> --keep` before asking again",
        ".rexhub/<label>/result.json",
        "`wait.state: blocked` → answer as in step 2",
        "Never finish a label just because submit failed",
        "`answered` with `wait.timed_out: true`",
        "do not ask again",
        "three consecutive active checks without progress",
        "closeout_token",
        "UTF-8",
        "match the session ID",
        "untracked files",
    ],
)
def test_skill_routes(instruction: str) -> None:
    skill = (
        Path(__file__).resolve().parents[3]
        / "layers/slash-commands/common/common/rexhub/command.md"
    )
    assert instruction in skill.read_text()


# --- interrupted commands and stale observations ---------------------------------


def test_late_answer_after_timeout_keeps_original_token(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.scenario(on_run=[status("idle")])
    h.submit(capsys)
    h.result.write_text(json.dumps(GOOD_RESULT))
    out = h.run("closeout", "w1", "--timeout", "0.05", capsys=capsys)[1]
    assert out["closeout"] == "no_valid_result" and out["wait"]["timed_out"]
    assert not h.run("finish", "w1", "--keep", capsys=capsys)[1]["result_valid"]
    h.answer()
    h.feed(status("done"))
    assert h.run("finish", "w1", "--keep", capsys=capsys)[1]["result_valid"]
    assert h.run("closeout", "w1", capsys=capsys)[1]["closeout"] == "answered"
    assert len(h.sends()) == 2


@pytest.mark.parametrize("answer", ["done", "not_finished", "waiting_on_input"])
def test_answered_timeout_then_late_question(
    h: Harness, capsys: pytest.CaptureFixture[str], answer: str
) -> None:
    h.scenario(
        on_run=[status("idle")],
        on_send=[{}, {"write_result": {**GOOD_RESULT, "status": answer}}],
    )
    h.submit(capsys)
    out = h.run("closeout", "w1", "--timeout", "0.05", capsys=capsys)[1]
    assert out["closeout"] == "answered" and out["wait"]["timed_out"]
    assert h.run("finish", "w1", "--keep", capsys=capsys)[1]["result_valid"]
    h.feed(status("blocked", "question", "Proceed?"))
    h.settle_feed()
    out = h.run("finish", "w1", "--keep", capsys=capsys)[1]
    assert out["state"] == "blocked" and out["blocked_msg"] == "Proceed?"
    h.feed(exited())  # after a manual answer, with no new closeout
    h.settle_feed()
    out = h.run("finish", "w1", capsys=capsys)[1]
    assert not out["result_valid"] and out["closed"]


def test_finish_reports_question_even_without_keep(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.scenario(
        on_run=[status("idle")],
        on_send=[{}, {"write_result": GOOD_RESULT, "events": [status("idle")]}],
    )
    h.submit(capsys)
    assert (
        h.run("closeout", "w1", "--timeout", "2", "--poll", "0.05", capsys=capsys)[1][
            "closeout"
        ]
        == "answered"
    )
    assert h.run("finish", "w1", "--keep", capsys=capsys)[1]["result_valid"]
    h.feed(status("blocked", "question", "Which file?"))
    h.settle_feed()
    out = h.run("finish", "w1", capsys=capsys)[1]
    assert out["state"] == "blocked" and out["blocked_msg"] == "Which file?"
    assert not out["closed"] and not out["result_valid"]
    for call in h.calls():
        assert call["argv"][-1] != "ctrl+c" and call["argv"][:2] != ["block", "close"]
    assert h.run("check", "w1", capsys=capsys)[1]["verdict"] == "blocked"
    code, out = h.run("finish", "w1", "--force", capsys=capsys)
    assert code == 0 and out["forced"] and out["closed"] and out["recorder_stopped"]
    assert out["state"] == "blocked" and not out["result_valid"]
    assert [c["argv"] for c in h.calls()[-2:]] == [
        ["send-key", "-s", SESSION, "-b", BLOCK, "ctrl+c"],
        ["block", "close", "-s", SESSION, BLOCK],
    ]
    with pytest.raises(SystemExit):
        rexhub.build_parser().parse_args(["finish", "w1", "--force", "--keep"])


@pytest.mark.parametrize("target", ["recorder", "stream"])
def test_finish_lost_stream(
    h: Harness, capsys: pytest.CaptureFixture[str], target: str
) -> None:
    h.scenario(
        on_run=[status("idle")],
        on_send=[{}, {"write_result": GOOD_RESULT, "events": [status("idle")]}],
    )
    h.submit(capsys)
    _, answer = h.run(
        "closeout", "w1", "--timeout", "2", "--poll", "0.05", capsys=capsys
    )
    assert answer["closeout"] == "answered"
    if target == "stream":
        h.feed(status("blocked", "question", "Stale?"))
        h.settle_feed()
    disconnect(h, target)
    h.feed(status("done"))
    for flags in (["--keep"], []):
        code, out = h.run("finish", "w1", *flags, capsys=capsys)
        assert code == 0 and "recorder disconnected" in out["result_errors"][0]
        assert not out["result_valid"] and out["result"] is None
        assert "blocked_msg" not in out and out["closed"] == (not flags)
    assert not h.run("finish", "w1", capsys=capsys)[1]["result_valid"]


def disconnect(h: Harness, target: str) -> None:
    worker = rexhub.load_worker("w1")
    pid = (
        worker.recorder_pid
        if target == "recorder"
        else int((h.fake / "subscribed").read_text())
    )
    os.kill(pid, signal.SIGKILL)
    deadline = time.monotonic() + 3
    while rexhub.recorder_alive(worker):
        assert time.monotonic() < deadline
        time.sleep(0.01)


@pytest.mark.parametrize("target", ["recorder", "stream"])
def test_disconnect_uses_current_root_and_resubscribes_for_closeout(
    h: Harness, capsys: pytest.CaptureFixture[str], target: str
) -> None:
    h.scenario(
        on_run=[status("idle")],
        on_send=[{}, {"events": [status("done")], "write_result": GOOD_RESULT}],
    )
    h.submit(capsys)
    disconnect(h, target)
    h.feed(status("blocked", "question", "SGk"), status("idle", status_id="child"))
    for command in ("wait", "check", "closeout"):
        code, out = h.run(command, "w1", capsys=capsys)
        assert code == 0 and out["state"] == "blocked" and out["blocked_msg"] == "SGk"
    assert len(h.sends()) == 1 and rexhub.load_worker("w1").closeout_count == 0
    h.feed(status("done"))
    assert h.run("wait", "w1", capsys=capsys)[1]["state"] == "done"
    assert (
        h.run("closeout", "w1", "--timeout", "2", capsys=capsys)[1]["closeout"]
        == "answered"
    )
    assert h.run("finish", "w1", capsys=capsys)[1]["result_valid"]


def test_stream_dies_after_subscribing(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.scenario(disconnect=True)
    assert h.run(*h.submit_args(), capsys=capsys)[0] == 1
    assert not h.sends()


def test_different_interpreter_path(
    h: Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    h.scenario(on_run=[status("idle")])
    h.submit(capsys)
    alias = h.tmp / "python"
    alias.symlink_to(sys.executable)
    monkeypatch.setattr(sys, "executable", str(alias))
    assert h.run("wait", "w1", "--timeout", "0.05", capsys=capsys)[0] == 0
    assert h.run("finish", "w1", capsys=capsys)[1]["recorder_stopped"]


def test_failed_initial_send_is_cleanup_only(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.scenario(on_run=[status("idle")], on_send=[{"rc": 2}])
    assert h.run(*h.submit_args(), capsys=capsys)[0] == 1
    for command in ("wait", "check", "closeout"):
        assert h.run(command, "w1", capsys=capsys)[0] == 1
    assert len(h.sends()) == 1
    assert h.run("finish", "w1", capsys=capsys)[1]["closed"]


@pytest.mark.parametrize(
    "agent,event,reason",
    [
        ("cursor", exited(7), "7"),
        ("cursor", status("blocked", "permission"), "blocked"),
        ("pi", status("blocked", "question"), "blocked"),
        ("pi", status("error"), "error"),
        ("pi", status("working"), "working"),
        ("pi", ev_block("program_status_removed", {"ids": [""]}), "prompt NOT sent"),
    ],
)
def test_event_between_ready_and_send(
    h: Harness,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    event: dict[str, Any],
    reason: str,
    agent: str,
) -> None:
    h.scenario(on_run=[status("idle")])
    original = rexhub.wait_ready

    def inject(*args: Any) -> str:
        ready = original(*args)
        h.feed(event)
        return ready

    monkeypatch.setattr(rexhub, "wait_ready", inject)
    code, out = h.run(*h.submit_args(agent), "--poll", "0.05", capsys=capsys)
    assert not h.sends()
    if reason == "blocked":
        assert code == 0 and out["state"] == "blocked" and not out["prompt_sent"]
    else:
        assert code == 1 and reason in out["error"]


@pytest.mark.parametrize("agent", ["cursor", "claude"])
def test_submit_reports_startup_error(
    h: Harness, capsys: pytest.CaptureFixture[str], agent: str
) -> None:
    h.scenario(on_run=[status("error", msg="Startup failed")])
    code, out = h.run(
        *h.submit_args(agent),
        "--settle",
        "0.2",
        "--ready-timeout",
        "1",
        "--poll",
        "0.05",
        capsys=capsys,
    )
    assert code == 1 and not h.sends() and "Startup failed" in out["error"]


def test_count_saved_before_send(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.scenario(on_run=[status("idle")])
    h.submit(capsys)
    worker = rexhub.load_worker("w1")
    worker.closeout_count = 2
    rexhub.save_worker(worker)
    (rexhub.worker_dir("w1") / "worker.json.tmp").mkdir()
    assert h.run("closeout", "w1", "--timeout", "0.05", capsys=capsys)[0] == 1
    assert len(h.sends()) == 1 and rexhub.load_worker("w1").closeout_count == 2


@pytest.mark.parametrize(
    "problem", ["git", "integer", "duplicate", "element", "capture", "interrupt", "log"]
)
def test_finish_always_attempts_cleanup(
    h: Harness, capsys: pytest.CaptureFixture[str], problem: str
) -> None:
    h.scenario(
        on_run=[status("idle")],
        capture_rc=int(problem == "capture"),
        interrupt_rc=int(problem == "interrupt"),
    )
    h.submit(capsys)
    h.run("closeout", "w1", "--timeout", "0.05", capsys=capsys)
    if problem == "git":
        h.answer()
        h.repo.rename(h.tmp / "moved")
    elif problem == "integer":
        h.result.write_text('{"status":' + "9" * 5000 + "}")
    elif problem == "duplicate":
        h.answer()
        h.result.write_text('{"status":"waiting_on_input",' + h.result.read_text()[1:])
    elif problem == "element":
        h.answer(issues_hit=[False])
    elif problem == "log":
        h.answer()
        with rexhub.events_path("w1").open("a") as log:
            log.write("{bad\n")
    code, out = h.run("finish", "w1", capsys=capsys)
    assert out["closed"] and out["recorder_stopped"] and rexhub.load_worker("w1").finished
    assert out["result_valid"] == (problem == "git")
    if problem in ("git", "log", "capture", "interrupt"):
        assert code == 1 and out["error"]


@pytest.mark.parametrize("problem", ["state", "remote", "encoding", "version"])
def test_submit_preflight(
    h: Harness,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
) -> None:
    h.scenario(
        **({"version_stdout": '{"conversion":null}'} if problem == "version" else {})
    )
    args = h.submit_args()
    if problem == "remote":
        monkeypatch.setenv("REX_SERVER", "studio")
    elif problem == "state":
        args += ["--result", str(rexhub.worker_dir("w1") / "worker.json")]
    elif problem == "encoding":
        h.prompt.write_bytes(b"\xff")
    code, out = h.run(*args, capsys=capsys)
    assert code == 1 and out["error"]
    assert not any(c["argv"][0] in ("events", "run") for c in h.calls())


@pytest.mark.parametrize("finished", [False, True])
def test_submit_preserves_previous_worker(
    harness: Harness, capsys: pytest.CaptureFixture[str], finished: bool
) -> None:
    h = harness
    h.scenario(on_run=[status("idle")])
    args = h.submit_args()
    args.remove("--label")
    rexhub.worker_dir("w1-cafe").mkdir(parents=True)
    orphan = h.repo / ".rexhub/w1-beef/result.json"
    orphan.parent.mkdir(parents=True)
    orphan.write_text("old result")
    suffixes = ["abcd", "abcd", "cafe", "beef", "1234"]
    with patch.object(rexhub.secrets, "token_hex", side_effect=suffixes) as token:
        code, first = h.run(*args, capsys=capsys)
        assert code == 0 and first["label"] == "w1-abcd"
        run = next(c["argv"] for c in h.calls() if c["argv"][0] == "run")
        assert run[run.index("--label") + 1] == first["label"]
        token.assert_called_once_with(2)
        result = Path(first["result_path"])
        assert result == h.repo / ".rexhub/w1-abcd/result.json"
        result.write_text(json.dumps(GOOD_RESULT))
        if finished:
            assert h.run("finish", first["label"], capsys=capsys)[1]["closed"]
        state = Path(first["state_dir"]) / "worker.json"
        saved = state.read_bytes()
        code, second = h.run(*h.submit_args(), capsys=capsys)
    assert code == 0 and second["label"] == "w1-1234"
    assert second["result_path"] != first["result_path"]
    assert state.read_bytes() == saved and json.loads(result.read_text()) == GOOD_RESULT
    assert orphan.read_text() == "old result"
    workers = h.run("ls", capsys=capsys)[1]["workers"]
    assert {w["label"] for w in workers} == {first["label"], second["label"]}


def test_submit_rejects_existing_explicit_result(
    harness: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    harness.scenario()
    harness.result.write_text("old result")
    code, out = harness.run(
        *harness.submit_args(), "--result", str(harness.result), capsys=capsys
    )
    assert code == 1 and "already exists" in out["error"]
    assert harness.result.read_text() == "old result" and not harness.sends()


def test_state_under_cwd_does_not_count_as_activity(
    h: Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    h.state = h.repo / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(h.state))
    h.scenario(on_run=[status("idle")])
    h.submit(capsys)
    h.feed(status("done"))
    h.settle_feed()
    for _ in range(2):
        assert h.run("check", "w1", capsys=capsys)[1]["verdict"] == "quiet"


def test_replaced_child_is_activity(
    h: Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    table = {100: (1, 0.1, 1), 101: (100, 5.0, 2)}
    monkeypatch.setattr(rexhub, "proc_table", lambda: table)
    h.scenario(pid=100, foreground={"pid": 101}, on_run=[status("idle")])
    h.submit(capsys)
    assert set(rexhub.load_worker("w1").last_cpu) == {"100:1", "101:2"}
    table[101] = (100, 0.01, 3)
    out = h.run("check", "w1", capsys=capsys)[1]
    assert out["verdict"] == "active" and out["cpu_delta_seconds"] >= 0


def test_real_user_ticks_are_counted(h: Harness) -> None:
    marker = h.tmp / "busy"
    pid = h.spawn(
        f"import os,time,pathlib\nwhile os.times().user < 0.3: sum(range(10000))\npathlib.Path({str(marker)!r}).touch()\ntime.sleep(30)"
    )
    deadline = time.monotonic() + 10
    while not marker.exists():
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert rexhub.proc_table()[pid][1] >= 0.29


def test_stale_anchor_falls_back_to_session(
    h: Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REX_BLOCK", "block:closed")
    monkeypatch.setenv("REX_SERVER", "unix:///run/rex/server.sock")
    h.scenario(on_run=[status("idle")])
    h.submit(capsys)
    run = next(c["argv"] for c in h.calls() if c["argv"][0] == "run")
    assert "-b" not in run and run[run.index("-s") + 1] == SESSION


def test_invalid_intervals_and_flags(h: Harness) -> None:
    for args in (
        h.submit_args() + ["--poll", "-1"],
        ["closeout", "w1", "--poll", "-1"],
        ["-S", "studio", *h.submit_args()],
        [*h.submit_args("claude"), "--allow-tool", "Bash(make *)"],
        [*h.submit_args("pi", interactive=False), "--allow-tool", "Bash(make *)"],
        [*h.submit_args("claude", interactive=False), "--allow-tool=--verbose"],
    ):
        with pytest.raises(SystemExit) as error:
            rexhub.main(args)
        assert error.value.code == 2
    assert not h.calls()


def test_block_close_without_exit(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    h.scenario(on_run=[status("idle")], on_send=[{"events": [status("working")]}])
    h.submit(capsys)
    event = exited()
    event["payload"]["event"] = {"type": "block_closed", "payload": {"block_id": BLOCK}}
    h.feed(event)
    assert (
        h.run("wait", "w1", "--timeout", "0.05", capsys=capsys)[1]["state"] == "exited"
    )
    before = h.calls()
    check = h.run("check", "w1", capsys=capsys)[1]
    assert check["state"] == check["verdict"] == "exited" and not check["alive"]
    assert h.run("finish", "w1", capsys=capsys)[1]["closed"]
    assert all(
        c["argv"][:3] == ["block", "call", "process"] for c in h.calls()[len(before) :]
    )


def test_git_merge_and_preexisting_changes(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    branch = h._git("branch", "--show-current").strip()
    (h.repo / "dirty").touch()
    h.scenario(on_run=[status("idle")])
    h.submit(capsys)
    h._git("switch", "-qc", "side")
    (h.repo / "a.txt").write_text("changed")
    h._git("commit", "-qam", "side")
    h._git("switch", "-q", branch)
    h._git("merge", "--no-ff", "-qm", "merge", "side")
    h.run("closeout", "w1", "--timeout", "0.05", capsys=capsys)
    h.answer(what_was_changed=[h._git("rev-parse", "HEAD").strip()])
    diff = h.run("finish", "w1", capsys=capsys)[1]["diff"]
    assert diff["preexisting"] == ["dirty"]
    assert diff["changed_but_unclaimed"] == ["dirty"]


# --- helpers ---------------------------------------------------------------------


@pytest.mark.parametrize("exit_code", [0, 7, -1])
def test_last_exit_without_event(
    h: Harness, capsys: pytest.CaptureFixture[str], exit_code: int
) -> None:
    h.scenario(on_run=[status("idle")], on_send=[{"events": [status("working")]}])
    h.submit(capsys)
    h.scenario(last_exit={"exit_code": exit_code})
    for command in ("check", "wait", "closeout", "finish"):
        code, out = h.run(command, "w1", capsys=capsys)
        assert code == 0 and out["state"] == "exited" and out["exit_code"] == exit_code
        if command == "check":
            assert out["verdict"] == "exited" and not out["alive"]
        if command == "closeout":
            assert out["closeout"] == "refused"
    assert len(h.sends()) == 1 and out["closed"]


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
    with (h.state / "rexhub" / "w1" / "events.jsonl").open("a") as log:
        log.write("{not json\n")
    # Act
    code, out = h.run("wait", "w1", "--timeout", "0.1", capsys=capsys)
    # Assert
    assert code == 1 and out["error"]
