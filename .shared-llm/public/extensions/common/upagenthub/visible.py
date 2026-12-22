"""Interactive turns: the parent owns the PTY child, the CLI owns delivery."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import secrets
import signal
import subprocess
import threading
import termios
import time
import uuid
from pathlib import Path
from typing import TextIO

import hubcore as core
from preview import Preview, birth
from runner import Worker, check_cursor, cleanup_error, reap, save

QUESTION = (
    core.CLOSEOUT_QUESTION
    + " In what_was_changed list only bare paths or commit SHAs, without descriptions."
)


def prepare(w: Worker) -> None:
    if w.agent == "agy":
        raise core.HubError("interactive mode is not available for agy")
    if not w.turn and w.agent in ("claude", "cursor"):
        w.session_id = str(uuid.uuid4())
    if w.agent == "pi" and not w.session_file:
        core.turn_command(w, "upagenthub")  # allocate the private session path


def command(w: Worker) -> list[str]:
    sid = w.session_id
    if w.agent == "pi":
        if not w.session_file:
            raise core.HubError("missing Pi session file")
        return ["pi", "--session", w.session_file, *w.agent_args]
    if w.agent == "codex":
        argv = ["codex", *(["resume", sid] if sid else [])]
    elif w.agent in ("claude", "cursor"):
        argv = ["claude" if w.agent == "claude" else "cursor-agent"]
        if not sid:
            raise core.HubError("missing native session ID")
        argv.extend(["--session-id" if w.turn == 1 else "--resume", sid])
    else:
        raise core.HubError("interactive mode is not available for this provider")
    return [*argv, *core.BYPASS.get(w.agent, []), *w.agent_args]


def live_file(directory: Path, w: Worker) -> Path:
    return directory / f"turn-{w.turn}.live"


def sync(directory: Path, w: Worker) -> None:
    path = live_file(directory, w)
    if not path.exists():
        return
    data = json.loads(path.read_text())
    w.runner, w.runner_birth = data["runner"], data["runner_birth"]
    w.turn_pid, w.child_birth = data["pid"], data["birth"]
    w.exit_code, w.survivors = data["exit_code"], data["survivors"]
    if not w.session_id and w.agent == "pi" and w.session_file:
        history = Path(w.session_file)
        if history.is_file():
            with history.open() as stream:
                first = stream.readline()
            if first.endswith("\n"):
                header = json.loads(first)
                if header.get("type") == "session":
                    w.session_id = header["id"]


def restore_terminal(fd: int, attrs: list) -> None:
    # A killed TUI can leave raw mode and mouse reports enabled in Bash.
    os.write(fd, b"\x1b[?1049l\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1bc")
    termios.tcsetattr(fd, termios.TCSAFLUSH, attrs)


def run(directory: Path, w: Worker, log: TextIO) -> int:
    """In the foreground group. Never overwrite the CLI's delivery state."""
    server = Preview(w.binary, w.target.socket)
    if not server.inspect(w.target):
        raise core.HubError("terminal gone")
    if w.turn > 1:
        core.verify_session(w, strict=True)
    if w.agent == "cursor":
        check_cursor()
    if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0):
        raise core.HubError("cannot become child subreaper")
    stopping = False

    def stop(_sig: int, _frame: object) -> None:
        nonlocal stopping
        stopping = True

    for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stop)
    attrs = termios.tcgetattr(0)
    proc = subprocess.Popen(command(w), cwd=w.cwd)
    path = live_file(directory, w)
    data = dict(
        runner=w.runner,
        runner_birth=w.runner_birth,
        pid=proc.pid,
        birth=birth(proc.pid, waitable=True),
        exit_code=None,
        survivors=[],
    )

    def publish() -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(path)

    def monitor() -> None:
        try:
            for event in server.events(w.target, 86400):
                kind = event["event"]
                if kind == "snapshot":
                    log.write("ready\n")
                elif kind == "pane_agent_status_changed":
                    log.write(event["data"]["agent_status"] + "\n")
                elif kind in (
                    "events_lost",
                    "pane_moved",
                    "pane_closed",
                    "pane_exited",
                ):
                    log.write("gap\n")
                elif kind == "pane_agent_detected":
                    log.write("detected\n")
        finally:
            if not log.closed:
                log.write("gap\n")

    publish()
    threading.Thread(target=monitor, daemon=True).start()
    while proc.poll() is None:
        if stopping:
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL):
                proc.send_signal(sig)
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    continue
                break
        time.sleep(0.05)
    code = proc.returncode
    data.update(exit_code=128 - code if code < 0 else code, survivors=reap())
    restore_terminal(0, attrs)
    publish()
    return data["exit_code"]


def identity(w: Worker, session: dict | None) -> bool:
    if not session:
        return True  # exact foreground child was launched with the pinned native key
    if session["kind"] == "path":
        return w.agent == "pi" and session["value"] == w.session_file
    return session["kind"] == "id" and session["value"] == w.session_id


def empty_input(agent: str, screen: str) -> bool:
    if re.search(
        r"trust (?:this|the|project)|allow this|sign in to|login required|confirm (?:access|you)|accept (?:the )?terms",
        screen,
        re.I,
    ):
        return False
    lines = screen.rstrip().splitlines()[-9:]
    if agent == "cursor":
        return any(
            re.fullmatch(r"\s*│\s*❯\s*│\s*", line)
            and lines[i + 1].strip().startswith("╰─")
            for i, line in enumerate(lines[:-1])
        )
    if agent == "pi":
        bars = [i for i, line in enumerate(lines) if line.strip().startswith("────")]
        return len(bars) >= 2 and not any(
            line.strip() for line in lines[bars[-2] + 1 : bars[-1]]
        )
    for i in reversed(range(len(lines))):
        match = re.match(r"^\s*[❯›>]\s*(.*)$", lines[i])
        if match:
            if i + 1 >= len(lines) or not lines[i + 1].strip().startswith("────"):
                return False
            return not match[1].strip() or (
                agent == "codex" and match[1].strip() == "Ask Codex to do anything"
            )
    return False


def journal(directory: Path, w: Worker) -> list[str]:
    path = directory / f"turn-{w.turn}.log"
    if not path.exists():
        return []
    with path.open() as stream:
        stream.seek(w.event_offset)
        return stream.read().splitlines()


def classify(w: Worker, status: str, seq: int, events: list[str]) -> str:
    if status == "blocked":
        return "blocked"
    if status in ("idle", "done"):
        if w.delivery == "unsent":
            return "idle"
        if seq > w.baseline and (w.work_seq > w.baseline or "working" in events):
            return "idle"
    return "working"


def valid_window(w: Worker, events: list[str], seq: int) -> bool:
    return bool(
        w.closeout_token
        and w.work_seq > w.baseline
        and seq == w.work_seq + 1
        and events in (["working", "idle"], ["working", "done"])
    )


def inspect(
    server: Preview, directory: Path, w: Worker, *, force: bool = False
) -> dict:
    sync(directory, w)
    info = None if w.finished else server.inspect(w.target)
    out = dict(
        label=w.label,
        session_id=w.session_id,
        turn=w.turn,
        pid=w.turn_pid,
        exit_code=w.exit_code,
        prompt_sent=None if w.delivery in ("unknown", "sending") else w.prompt_sent,
        delivery=w.delivery,
        closeout_count=w.closeout_count,
        timed_out=False,
    )
    if (
        not info
        or w.exit_code is not None
        or (force and info["foreground_process_group_id"] == w.target.shell)
    ):
        return out | {"state": "exited"}
    if not w.turn_pid:
        if "launch failed" in journal(directory, w):
            return out | {
                "state": "exited",
                "reason": "launch failed; inspect the pane",
            }
        return out | {"state": "starting"}
    if (
        info["foreground_process_group_id"] != w.runner
        or birth(w.runner) != w.runner_birth
        or birth(w.turn_pid) != w.child_birth
        or os.getpgid(w.turn_pid) != w.runner
    ):
        raise core.HubError("visible foreground process changed")
    if not info.get("agent"):
        return out | {"state": "starting"}
    agent = server.call("agent.get", target=w.target.pane)["agent"]
    names = {"cursor": {"grok", "cursor", "cursor-agent"}}.get(w.agent, {w.agent})
    if agent["terminal_id"] != w.target.terminal or agent.get("agent") not in names:
        return out | {"state": "unknown", "reason": "unexpected agent"}
    ref = agent.get("agent_session")
    if w.turn == 1 and not w.session_id and ref and ref["kind"] == "id":
        w.session_id = out["session_id"] = ref["value"]
    if (ref and ref.get("agent") not in names) or not identity(w, ref):
        return out | {"state": "unknown", "reason": "native session mismatch"}
    seq = agent["state_change_seq"]
    events = journal(directory, w)
    status = agent["agent_status"]
    state = classify(w, status, seq, events)
    if state == "idle" and (
        (w.agent == "codex" and not w.session_id)
        or agent.get("launch_pending")
        or not empty_input(w.agent, server.screen(w.target))
    ):
        state = "blocked"
    return out | dict(
        state=state,
        agent_status=status,
        seq=seq,
        window_valid=valid_window(w, events, seq),
    )


def send(server: Preview, directory: Path, w: Worker, text: str, seq: int) -> dict:
    log = directory / f"turn-{w.turn}.log"
    history = log.read_bytes()
    if not history.endswith(b"\n") or b"ready\n" not in history.rsplit(b"gap\n", 1)[-1]:
        raise core.HubError("event subscription not ready; prompt NOT sent")
    w.event_offset = len(history)
    w.baseline, w.work_seq = seq, 0
    w.delivery, w.prompt_sent = "sending", False
    save(directory, w)  # a disconnect after this point is never safe to replay
    try:
        reply = server.call(
            "agent.prompt",
            target=w.target.pane,
            text=text,
            wait=dict(until=["working", "blocked"], timeout_ms=6000),
            timeout=8,
        )
    except (OSError, core.HubError) as error:
        w.delivery = "unknown"
        w.closeout_token = None
        save(directory, w)
        return dict(
            state="unknown", delivery="unknown", prompt_sent=None, reason=str(error)
        )
    agent = reply["agent"]
    if agent["agent_status"] == "working" and agent["state_change_seq"] > seq:
        w.work_seq = agent["state_change_seq"]
    w.delivery, w.prompt_sent = "sent", True
    save(directory, w)
    return inspect(server, directory, w)


def deliver(server: Preview, directory: Path, w: Worker, timeout: float) -> dict:
    if (
        w.mode != "interactive"
        or w.finished
        or w.delivery != "unsent"
        or w.prompt_sent
        or w.pending_prompt is None
    ):
        raise core.HubError("no definitely unsent prompt")
    deadline = time.monotonic() + timeout
    while True:
        facts = inspect(server, directory, w)
        if facts["state"] == "idle" and "ready" in journal(directory, w):
            break
        if facts["state"] in ("unknown", "exited") or time.monotonic() >= deadline:
            return facts
        time.sleep(0.2)
    server.call("agent.focus", target=w.target.pane)
    time.sleep(0.35)
    fresh = inspect(server, directory, w)
    if fresh["state"] != "idle" or fresh["seq"] != facts["seq"]:
        return fresh
    text, w.pending_prompt = w.pending_prompt, None
    return send(server, directory, w, text, fresh["seq"])


def wait(
    server: Preview, directory: Path, w: Worker, timeout: float, poll: float
) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        facts = inspect(server, directory, w)
        if facts["state"] not in ("working", "starting"):
            return facts
        left = deadline - time.monotonic()
        if left <= 0:
            return facts | {"timed_out": True, "next": "wait"}
        step = min(left, max(0.05, poll), 100)
        if facts.get("agent_status") == "working":
            server.wait_agent(
                w.target, step
            )  # wakeup only; always reread identity and sequence
        else:
            time.sleep(step)


def answer(
    server: Preview, directory: Path, w: Worker, facts: dict
) -> tuple[dict | None, list[str]]:
    if facts["state"] != "idle" or not facts.get("window_valid"):
        return None, ["no uninterrupted closeout at verified rest"]
    core.verify_session(w, strict=True)
    result = core.validate_result(w)
    current = inspect(server, directory, w)
    if (
        current["state"] != "idle"
        or not current.get("window_valid")
        or current["seq"] != facts["seq"]
    ):
        return None, ["activity or event gap during validation"]
    return result


def closeout(
    server: Preview, directory: Path, w: Worker, args: argparse.Namespace
) -> dict:
    facts = inspect(server, directory, w)
    if facts["state"] != "idle" or w.delivery != "sent":
        return facts | {"closeout": "refused"}
    result, errors = answer(server, directory, w, facts)
    if result:
        return facts | dict(closeout="answered", status=result["status"])
    if w.closeout_count < core.CLOSEOUT_CAP:
        core.verify_session(w, strict=True)
        fresh = inspect(server, directory, w)
        if fresh["state"] != "idle" or facts["seq"] != fresh["seq"]:
            return fresh | {"closeout": "refused"}
        w.closeout_token = secrets.token_hex(16)
        w.closeout_count += 1
        sent = send(
            server,
            directory,
            w,
            QUESTION + "\ncloseout_token: " + w.closeout_token,
            fresh["seq"],
        )
        if sent["state"] == "unknown":
            return sent | {"closeout": "refused"}
        facts = wait(server, directory, w, args.timeout, args.poll)
        result, errors = answer(server, directory, w, facts)
        if result:
            return facts | dict(closeout="answered", status=result["status"])
    return facts | dict(closeout=core.unanswered(w), result_errors=errors)


def finish(
    server: Preview, directory: Path, w: Worker, args: argparse.Namespace
) -> dict:
    facts = inspect(server, directory, w, force=args.force)
    result, errors = (
        answer(server, directory, w, facts)
        if not args.force
        else (None, ["forced stop"])
    )
    out = facts | dict(
        result_path=w.result_path,
        result_valid=result is not None,
        result=result,
        result_errors=errors,
        closed=w.finished,
        diff=core.diff_report(w, result, ".upagenthub"),
    )
    if w.finished or (args.keep and not args.stop):
        return out
    if facts["state"] not in ("idle", "exited") and not args.force:
        return out
    if args.force:
        out["forced"] = True
        if facts["state"] == "unknown":
            raise core.HubError("identity unclear; refusing to interrupt")
    if facts["state"] != "exited" and w.exit_code is None and server.inspect(w.target):
        if not w.runner:
            raise core.HubError("runner not confirmed")
        fresh = inspect(server, directory, w)
        if not args.force and (
            fresh["state"] != "idle" or fresh["seq"] != facts["seq"]
        ):
            raise core.HubError("new activity before stop")
        server.interrupt(w.target, w.runner, w.runner_birth)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            time.sleep(0.1)
            sync(directory, w)
            info = server.inspect(w.target)
            if w.exit_code is not None and (
                not info or info["foreground_process_group_id"] == w.target.shell
            ):
                break
        else:
            raise core.HubError("visible process stop unconfirmed")
    out.update(exit_code=w.exit_code, survivors=w.survivors)
    if error := cleanup_error(w):
        return out | error
    if args.force:
        out.update(state="exited", interrupted=facts["state"] != "exited")
    if not args.keep:
        if server.inspect(w.target):
            server.close(w.target, force=args.force)
        w.finished = out["closed"] = True
    save(directory, w)
    return out
