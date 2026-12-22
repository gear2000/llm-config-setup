"""One foreground parent per turn. Only this parent publishes the child exit."""

from __future__ import annotations

import ctypes
import json
import os
import re
import signal
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TextIO

import hubcore as core
from preview import Target, birth


@dataclass(kw_only=True)
class Worker(core.Worker):
    target: Target
    runner: int = 0
    runner_birth: int = 0
    child_birth: int = 0
    survivors: tuple[int, ...] = ()
    binary: str = ""
    delivery: str = "unsent"
    baseline: int = 0
    work_seq: int = 0
    event_offset: int = 0


def load(directory: Path) -> Worker:
    data = json.loads((directory / "worker.json").read_text())
    data["target"] = Target(**data["target"])
    worker = Worker(**data)
    if worker.label != directory.name or worker.cwd != worker.target.cwd:
        raise core.HubError("worker identity mismatch")
    return worker


def save(directory: Path, worker: Worker) -> None:
    tmp = directory / "worker.tmp"
    tmp.write_text(json.dumps(asdict(worker), indent=2) + "\n")
    tmp.replace(directory / "worker.json")


def cleanup_error(worker: Worker) -> dict | None:
    if worker.exit_code is None and worker.turn_pid:
        try:
            live = birth(worker.turn_pid) == worker.child_birth
        except (FileNotFoundError, ProcessLookupError):
            live = False  # child already gone
        if live:
            return {
                "error": "child still running after runner loss",
                "survivors": [worker.turn_pid],
            }
    if worker.survivors:
        return {"error": "cleanup incomplete", "survivors": list(worker.survivors)}
    return None


def check_cursor() -> None:
    build = subprocess.run(
        ["cursor-agent", "--version"], text=True, capture_output=True, timeout=10
    )
    if build.returncode or not re.fullmatch(
        r"grok 2\.0\.25 \(.*\) \[unified\]", build.stdout.strip()
    ):
        raise core.HubError("headless Cursor requires unified grok 2.0.25")


def drain(
    directory: Path, worker: Worker, stream: TextIO, log: TextIO
) -> core.TurnEvents:
    events = core.TurnEvents()
    for line in stream:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            print("non-JSON diagnostic", file=log)
            continue
        if not isinstance(event, dict):
            continue
        previous = events.session_id
        try:
            events.consume(worker.agent, event)
        except (KeyError, TypeError, AttributeError):
            events.error = "malformed provider event"
            print(events.error, file=log)
            continue
        sid = events.session_id
        if (previous and sid != previous) or (
            sid and worker.session_id not in (None, sid)
        ):
            events.error = "session changed"
        if sid and not worker.session_id:
            if not isinstance(sid, str) or not re.fullmatch(
                r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", sid
            ):
                events.error = "invalid session ID"
            else:
                worker.session_id = sid
                save(directory, worker)
        if events.final and not sid:
            events.error = "final before session"
        # Do not log free text, CLI diagnostics, tool bodies or the task itself.
        kind = event.get("type", event.get("event"))
        safe = (
            kind
            if kind
            in (
                "session",
                "system",
                "turn_end",
                "turn.completed",
                "agent_settled",
                "thread.started",
                "result",
                "error",
                "turn.failed",
            )
            else "progress"
        )
        print(safe, file=log)
        if safe != "progress":
            print(safe, flush=True)
    return events


def reap() -> list[int]:
    """After timeout exits, only this runner's adopted children can remain."""
    children = Path(f"/proc/self/task/{os.getpid()}/children")
    deadline = time.monotonic() + 3
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return []
        if pid:
            continue
        live = [int(child) for child in children.read_text().split()]
        if time.monotonic() >= deadline:
            return live
        for child in live:
            # No other thread reaps children, so their PIDs cannot be reused here.
            os.kill(child, signal.SIGKILL)
        time.sleep(0.01)


def execute(directory: Path, worker: Worker, log: TextIO) -> int:
    # Linux PR_SET_CHILD_SUBREAPER: even setsid/double-fork jobs come back here.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "cannot become child subreaper")
    stopped = 0

    def stop(sig: int, _frame: object) -> None:
        nonlocal stopped
        stopped = sig

    for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stop)
    source = directory / "stdin"
    with source.open() as prompt:
        source.unlink()
        proc = subprocess.Popen(
            core.turn_command(worker, "upagenthub"),
            cwd=worker.cwd,
            stdin=prompt,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
    worker.turn_pid = proc.pid
    worker.child_birth = birth(proc.pid, waitable=True)
    worker.prompt_sent = True
    save(directory, worker)
    assert proc.stdout is not None
    with proc.stdout, ThreadPoolExecutor(max_workers=1) as reader:
        future = reader.submit(drain, directory, worker, proc.stdout, log)
        sent = False
        while proc.poll() is None:
            if not sent and (stopped or (future.done() and future.exception())):
                if os.getpgid(proc.pid) == proc.pid:
                    os.killpg(proc.pid, signal.SIGTERM)
                    sent = True
            time.sleep(0.05)
        worker.survivors = tuple(reap())
        events = future.result(timeout=3)
    if stopped == signal.SIGHUP:
        return 129  # lost pane, no trustworthy exit receipt
    if stopped:
        worker.turn_error = "interrupted"
    core.record_exit(worker, events, proc.returncode)
    if worker.survivors:
        worker.turn_error = f"surviving processes: {worker.survivors}"
    if worker.agent == "pi" and worker.exit_code == 0 and not worker.turn_error:
        try:
            core.verify_session(worker, strict=True)
        except (core.HubError, OSError, ValueError) as error:
            worker.turn_error = str(error)
    save(directory, worker)
    print(
        f"turn {worker.turn} exited {worker.exit_code}: {worker.turn_error or 'complete'}"
    )
    return worker.exit_code


def run(directory: Path, turn: int) -> int:
    worker = load(directory)
    target = worker.target
    if (
        worker.turn != turn
        or worker.runner
        or worker.finished
        or os.getppid() != target.shell
        or birth(target.shell) != target.shell_birth
        or os.getcwd() != worker.cwd
        or os.tcgetpgrp(0) != os.getpid()
    ):
        raise core.HubError("stale turn or wrong runner terminal")
    worker.runner = os.getpid()
    worker.runner_birth = birth(worker.runner)
    with (directory / f"turn-{turn}.log").open("x", buffering=1) as log:
        if worker.mode == "interactive":
            import visible

            try:
                return visible.run(directory, worker, log)
            except (core.HubError, OSError, ValueError, subprocess.TimeoutExpired):
                if not visible.live_file(directory, worker).exists():
                    print("launch failed", file=log)
                raise
        save(directory, worker)
        # The pane and caller may have different PATHs or provider profiles.
        try:
            if worker.agent == "cursor":
                check_cursor()
            if turn > 1:
                core.verify_session(worker, strict=True)
        except (core.HubError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            worker.turn_error = str(error)
            (directory / "stdin").unlink()
            save(directory, worker)
            print("provider preflight failed", file=log)
            return 1
        return execute(directory, worker, log)
