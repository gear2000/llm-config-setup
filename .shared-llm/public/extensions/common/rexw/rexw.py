#!/usr/bin/env python3
"""rexw: run one sub-agent worker in a Rex block and get a trustworthy result back.

The main agent drives five steps, one subcommand each:

    submit -> wait -> check -> closeout -> finish

Commands print one JSON object. Argument errors print usage to stderr.

Rex facts this module relies on (Rex CLI and events reference):
- Status arrives only as `terminal.program_status_changed` events on
  `rex events -s SESSION --json`; there is no way to read a status on demand and no
  replay on subscribe. `submit` therefore starts a recorder (`rexw _record`) BEFORE
  the block exists; it stamps every event line into `events.jsonl`, and every later
  step reads state from that log. `rex events` has no block filter, so filtering by
  block id happens here, in Python.
- There is no heartbeat: a hung agent stays `working`. `check` reads process facts.
- `idle` does not mean done; `closeout` always asks.

State per worker: ${XDG_STATE_HOME:-~/.local/state}/rexw/<label>/
"""

from __future__ import annotations

import argparse
import base64
import binascii
import ctypes
import fcntl
import json
import math
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

AGENT_COMMANDS = dict(claude="claude", codex="codex", pi="pi", cursor="cursor-agent")
# Cursor CLI has no evidence of program status (OSC 7501) support.
STATUSLESS_AGENTS = frozenset({"cursor"})
RESULT_STATUSES = ("done", "waiting_on_input", "not_finished")
RESULT_LIST_FIELDS = (
    "what_was_done",
    "what_was_changed",
    "issues_hit",
    "what_was_not_done",
    "how_it_was_checked",
)
RESULT_FIELDS = ("status", *RESULT_LIST_FIELDS, "closeout_token")
CLOSEOUT_QUESTION = "Are you done, waiting on input, or not finished? Write the result file and say which."
CLOSEOUT_CAP = 3
DEFAULT_WAIT_SECONDS = 480  # leave room for process checks and CLI overhead
ACTIVE_CPU_SECONDS = 0.2
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")


class RexwError(Exception):
    """A failure the main agent must see; printed as {"error": ...}, exit 1."""


class TargetMissing(RexwError):
    """Rex status 3: the target is missing or ambiguous."""


@dataclass
class Worker:
    label: str
    session: str
    block_id: str
    agent: str
    cwd: str
    result_path: str
    recorder_pid: int
    created_at: float
    start_head: str | None
    closeout_count: int = 0
    last_send_offset: int = 0
    recorder_start: int = 0
    prompt_sent: bool = False
    closeout_token: str | None = None
    last_check_at: float | None = None
    last_cpu: dict[str, float] = field(default_factory=dict)
    active_until: float = 0
    preexisting: list[str] = field(default_factory=list)
    finished: bool = False
    agent_args: list[str] = field(default_factory=list)


# --- state files -----------------------------------------------------------------


def state_root() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "rexw"


def worker_dir(label: str) -> Path:
    if not LABEL_RE.fullmatch(label):
        raise RexwError(f"label {label!r} must match {LABEL_RE.pattern}")
    return state_root() / label


def dispatch(args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "ls":
        return cmd_ls(args)
    server = os.environ.get("REX_SERVER")
    if server and not server.startswith(("/", "unix:/")):
        raise RexwError(
            "rexw needs local /proc; REX_SERVER must be a local Unix socket or unset"
        )
    # Lock outside the replaceable worker directory, including the first submit.
    root = worker_dir(args.label).parent
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root.chmod(0o700)  # older installations used the caller's umask
    with (root / f".lock-{args.label}").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RexwError(f"another command is using worker {args.label!r}") from None
        args.lock_fd = lock.fileno()
        return args.func(args)


def load_worker(label: str) -> Worker:
    path = worker_dir(label) / "worker.json"
    if not path.is_file():
        raise RexwError(f"no worker {label!r}: {path} does not exist")
    data = json.loads(path.read_text())
    for obsolete in ("result_before_send", "last_check_cpu_seconds"):
        data.pop(obsolete, None)
    return Worker(**data)


def recover_block(worker: Worker) -> None:
    # rex run writes its reply directly here, even if submit dies mid-command.
    receipt = worker_dir(worker.label) / "run.json"
    if worker.block_id:
        return
    if receipt.is_file() and receipt.stat().st_size:
        worker.block_id = created_block(receipt.read_text())
        return
    # The server can create the block before the run client writes its reply.
    for _, _, payload in session_events(worker.label):
        if payload.get("session_id") != worker.session:
            continue
        event = payload.get("event") or {}
        block = event.get("payload") or {}
        if event.get("type") == "block_created" and block.get("label") == worker.label:
            worker.block_id = block["block_id"]
            return


def save_worker(worker: Worker) -> None:
    path = worker_dir(worker.label) / "worker.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(asdict(worker), indent=2) + "\n")
    os.replace(tmp, path)


def events_path(label: str) -> Path:
    return worker_dir(label) / "events.jsonl"


# --- rex invocation --------------------------------------------------------------


def rex_bin() -> str:
    found = shutil.which("rex")
    if found is None:
        raise RexwError(
            "rex not found on PATH; install Superlogical Rex (the owner's dotfiles do this)"
        )
    return found


def check_rex() -> dict[str, Any]:
    """Fail loud unless `rex` is Superlogical's Rex.

    Debian ships an unrelated Perl tool also named `rex`. The Rex CLI reference
    documents `rex version --json`; the Perl tool does not print a JSON object there.
    """
    rex = rex_bin()
    proc = subprocess.run([rex, "version", "--json"], capture_output=True, text=True)
    detail = (proc.stdout + proc.stderr).strip()[:300]
    if proc.returncode != 0:
        raise RexwError(
            f"`rex version --json` failed; {rex} is not Superlogical Rex: {detail}"
        )
    try:
        info = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise RexwError(
            f"`rex version --json` did not print JSON; {rex} is not Superlogical Rex: {detail}"
        ) from None
    if not isinstance(info, dict) or not any(
        key.split("_")[-1] == "version" for key in info
    ):
        raise RexwError(
            f"`rex version --json` has no version field; not Superlogical Rex: {detail}"
        )
    return info


def rex(
    *args: str, stdin: str | None = None, launch: tuple[Path, int] | None = None
) -> str:
    if launch:
        receipt, lock_fd = launch
        # Hold the label lock until the creation reply is on disk, even on SIGKILL.
        with (
            receipt.open("w") as output,
            subprocess.Popen(
                [rex_bin(), *args],
                stdout=output,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
                pass_fds=(lock_fd,),
            ) as child,
        ):
            _, stderr = child.communicate()
        if child.returncode:
            raise RexwError(f"rex run exited {child.returncode}: {stderr[:500]}")
        return receipt.read_text()
    proc = subprocess.run(
        [rex_bin(), *args], input=stdin, capture_output=True, text=True
    )
    if proc.returncode != 0:
        error = TargetMissing if proc.returncode == 3 else RexwError
        raise error(
            f"`rex {' '.join(args)}` exited {proc.returncode}: {proc.stderr.strip()[:500]}"
        )
    return proc.stdout


def created_block(reply: str) -> str:
    block = find_key(json.loads(reply), "block_id")
    if not isinstance(block, str) or not block:
        raise RexwError(f"`rex run --json` reply has no block_id: {reply[:300]}")
    return block


def session_id(target: str | None) -> str:
    # Without an explicit target, inspect resolves REX_BLOCK before REX_SESSION.
    reply = rex("session", "inspect", *([target] if target else []), "--json")
    session = find_key(json.loads(reply), "session_id")
    if not isinstance(session, str) or not session:
        raise RexwError("`rex session inspect --json` returned no session_id")
    return session


def find_key(value: Any, key: str) -> Any:
    """Depth-first search for `key` in nested JSON (Rex's reply shapes are not documented)."""
    if isinstance(value, dict):
        if key in value:
            return value[key]
        value = value.values()
    elif not isinstance(value, list):
        return None
    for item in value:
        found = find_key(item, key)
        if found is not None:
            return found
    return None


# --- recorder --------------------------------------------------------------------


def record(session: str, out: Path) -> int:
    """Body of `rexw _record`: stamp every `rex events` line into `out`."""
    # EOF before registration means submit died. Do not leave an orphan.
    if sys.stdin.buffer.read(1) != b"1":
        return 1
    parent = os.getpid()

    def die_with_recorder() -> None:
        # Linux PR_SET_PDEATHSIG. Also cover parent death before prctl ran.
        if (
            ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0)
            or os.getppid() != parent
        ):
            os._exit(1)

    proc = subprocess.Popen(
        [rex_bin(), "events", "-s", session, "--json"],
        preexec_fn=die_with_recorder,
        stdout=subprocess.PIPE,
        text=True,
    )

    def stop(_signum: int, _frame: object) -> None:
        proc.terminate()
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    assert proc.stdout is not None
    ready = False
    with out.open("a", encoding="utf-8") as sink:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                event = {"unparsed": line}
            sink.write(json.dumps({"at": time.time(), "event": event}) + "\n")
            sink.flush()
            if (
                not ready
                and event.get("type") == "session_event"
                and event["payload"].get("session_id") == session
            ):
                out.with_suffix(".ready").write_text(str(proc.pid))
                ready = True
    out.with_suffix(".ready").unlink(missing_ok=True)
    proc.terminate()
    return proc.wait()


def start_recorder(session: str, label: str) -> subprocess.Popen[bytes]:
    command = [sys.executable, str(Path(__file__).resolve()), "_record"]
    with (worker_dir(label) / "recorder.log").open("a") as log:
        return subprocess.Popen(
            [*command, "--session", session, "--out", str(events_path(label))],
            stdout=log,
            stderr=log,
            stdin=subprocess.PIPE,
            start_new_session=True,
        )


def await_subscription(proc: subprocess.Popen[bytes], session: str, label: str) -> None:
    # A session.view call attaches a client, producing session events even on a
    # quiet server. Only a delivered event proves the live stream is connected.
    deadline = time.monotonic() + 15
    while not events_path(label).with_suffix(".ready").exists():
        if proc.poll() is not None or time.monotonic() >= deadline:
            raise RexwError(
                f"no Rex event subscription for {label}; check recorder.log"
            )
        rex("api", "call", "-s", session, "session.view")
        time.sleep(0.1)


def process_start(pid: int) -> int | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        return None  # already gone
    fields = stat[stat.rfind(b")") + 2 :].split()
    return None if fields[0] == b"Z" else int(fields[19])


def recorder_alive(worker: Worker) -> bool:
    return process_start(worker.recorder_pid) == worker.recorder_start


def require_stream(worker: Worker) -> None:
    ready = events_path(worker.label).with_suffix(".ready")
    try:
        child = ready.read_text()
    except FileNotFoundError:
        child = ""
    if not child or not recorder_alive(worker) or process_start(int(child)) is None:
        raise RexwError(
            "state unknown: recorder or Rex event stream disconnected; do not send input"
        )


def stop_recorder(worker: Worker) -> bool:
    # Pin the process before checking identity. Never signal a recycled group.
    try:
        fd = os.pidfd_open(worker.recorder_pid)
    except ProcessLookupError:
        return False
    try:
        if not recorder_alive(worker):
            return False
        signal.pidfd_send_signal(fd, signal.SIGTERM)
        return True
    except ProcessLookupError:
        return False  # it exited between the identity check and signal
    finally:
        os.close(fd)


# --- reading the event log -------------------------------------------------------


@dataclass
class BlockState:
    state: str | None = None  # root program status; None = no record seen
    kind: str | None = None
    msg: str | None = None
    msg_raw: bool = False
    status_at: float | None = None  # stamp of the last status event
    exited: bool = False
    exit_code: int | None = None
    closed: bool = False
    blocked_seen: bool = False
    offset: int = 0

    def interruption(self) -> dict[str, Any]:
        if self.exited or self.closed:
            return {"state": "exited", "exit_code": self.exit_code}
        if self.state == "blocked":
            return dict(
                state="blocked",
                blocked_kind=self.kind,
                blocked_msg=self.msg,
                blocked_at=self.status_at,
            )
        return {}


def decode_msg(raw: str) -> tuple[str, bool]:
    """Base64-decode a status msg. Returns (text, is_raw); raw is reported, not dropped."""
    try:
        padded = raw + "=" * (-len(raw) % 4)
        return base64.b64decode(padded, validate=True).decode("utf-8"), False
    except (binascii.Error, UnicodeDecodeError):
        return raw, True


def session_events(
    label: str, offset: int = 0
) -> Iterator[tuple[int, float | None, dict[str, Any]]]:
    """Yield the end offset and timestamp of each complete line, plus any session payload."""
    path = events_path(label)
    if not path.is_file():
        return
    with path.open("rb") as handle:
        handle.seek(offset)
        for number, line in enumerate(handle, 1):
            if not line.endswith(b"\n"):
                break  # still being written
            try:
                stamped = json.loads(line)
            except json.JSONDecodeError as error:
                raise RexwError(
                    f"{path} line {number} after byte {offset} is corrupt: {error}"
                ) from None
            event = stamped.get("event")
            session = isinstance(event, dict) and event.get("type") == "session_event"
            payload = event.get("payload") if session else None
            yield handle.tell(), stamped.get("at"), payload or {}


def read_state(label: str, block_id: str, offset: int = 0) -> BlockState:
    state = BlockState(offset=offset)
    for state.offset, at, payload in session_events(label, offset):
        apply_event(state, block_id, at, payload.get("event") or {})
    return state


def apply_event(state: BlockState, block_id: str, at: float | None, inner: Any) -> None:
    payload = inner.get("payload") or {}
    if payload.get("block_id") != block_id:
        return
    if inner.get("type") == "block_closed":
        state.closed = True
        return
    if inner.get("type") != "block_event":
        return
    name = payload.get("name")
    body = payload.get("payload") or {}
    if name == "child_exited":
        state.exited = True
        state.exit_code = body.get("exit_code")
    elif name == "program_status_changed":
        if body.get("id"):
            return  # only the root record says what the agent itself is doing
        record = body.get("record") or {}
        state.state = record.get("state")
        state.kind = record.get("kind") if state.state == "blocked" else None
        msg = record.get("msg")
        state.msg, state.msg_raw = (
            decode_msg(msg) if isinstance(msg, str) else (None, False)
        )
        state.status_at = at
        state.blocked_seen |= state.state == "blocked"
    elif name == "program_status_removed":
        ids = body.get("ids") or []
        if not ids or "" in ids or None in ids:
            state.state, state.kind, state.msg = None, None, None
            state.status_at = at


def live_state(worker: Worker) -> BlockState:
    if worker.finished:
        return BlockState(closed=True)
    if not worker.prompt_sent:
        raise RexwError("submit incomplete: task delivery unconfirmed; cleanup only")
    state = read_state(worker.label, worker.block_id, worker.last_send_offset)
    require_stream(worker)
    return state


# --- process facts ---------------------------------------------------------------


def block_pid(worker: Worker) -> int:
    reply = rex("block", "call", "process", "-s", worker.session, "-b", worker.block_id)
    try:
        info = json.loads(reply)
    except json.JSONDecodeError:
        raise RexwError(
            f"`rex block call process` did not print JSON: {reply[:300]}"
        ) from None
    pid = find_key(info, "pid")
    if not isinstance(pid, int):
        raise RexwError(f"`rex block call process` reply has no pid: {reply[:300]}")
    return pid


def proc_table() -> dict[int, tuple[int, float, int]]:
    """pid -> (ppid, cpu seconds, start ticks) for each readable process."""
    if not Path("/proc/self/stat").exists():
        raise RexwError("process facts need Linux /proc")
    ticks = os.sysconf("SC_CLK_TCK")
    table: dict[int, tuple[int, float, int]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_bytes()
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue  # the process exited mid-scan or is not ours to read
        fields = stat[stat.rfind(b")") + 2 :].split()
        table[int(entry.name)] = (
            int(fields[1]),
            (int(fields[11]) + int(fields[12])) / ticks,
            int(fields[19]),
        )
    return table


def tree_facts(pid: int) -> dict[str, float]:
    table = proc_table()
    children: dict[int, list[int]] = {}
    for child, (parent, _, _) in table.items():
        children.setdefault(parent, []).append(child)
    cpu: dict[str, float] = {}
    stack = [pid] if pid in table else []
    while stack:
        current = stack.pop()
        _, seconds, start = table[current]
        cpu[f"{current}:{start}"] = seconds
        stack.extend(children.get(current, []))
    return cpu


def newest_mtime(root: Path) -> float | None:
    newest: float | None = None
    excluded = str(state_root().resolve())
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            name
            for name in dirnames
            if name != ".git" and os.path.join(dirpath, name) != excluded
        ]
        for name in filenames:
            try:
                mtime = os.lstat(os.path.join(dirpath, name)).st_mtime
            except FileNotFoundError:
                continue  # deleted between listing and stat
            newest = mtime if newest is None or mtime > newest else newest
    return newest


def check_worker(worker: Worker, quiet_window: float = 0) -> dict[str, Any]:
    """Process facts plus a verdict: active | quiet | blocked | exited. Updates the baseline."""
    state = live_state(worker)
    if not state.interruption():
        cpu = tree_facts(block_pid(worker))
        mtime = newest_mtime(Path(worker.cwd))
        state = live_state(worker)  # the scan can outlast the process or stream
    now = time.time()
    facts: dict[str, Any] = {
        "state": state.state,
        "blocked_kind": state.kind,
        "blocked_msg": state.msg if state.state == "blocked" else None,
        "seconds_since_status": None
        if state.status_at is None
        else round(now - state.status_at, 1),
        "recorder_alive": recorder_alive(worker),
        "blocked_at": state.status_at if state.state == "blocked" else None,
    }
    if state.msg_raw:
        facts["blocked_msg_encoding"] = "raw (not valid base64)"
    if state.exited or state.closed:
        facts.update(alive=False, verdict="exited", exit_code=state.exit_code)
        return facts
    if state.state == "blocked":
        return {**facts, "verdict": "blocked"}
    since = worker.last_check_at
    previous = worker.last_cpu
    cpu_delta = round(
        sum(max(0, seconds - previous.get(key, 0)) for key, seconds in cpu.items()), 3
    )
    files_changed = since is not None and mtime is not None and mtime > since
    facts.update(
        alive=bool(cpu),
        window_seconds=None if since is None else round(now - since, 1),
        cpu_seconds=round(sum(cpu.values()), 3),
        cpu_delta_seconds=cpu_delta if since is not None else None,
        descendants=max(0, len(cpu) - 1),
        newest_mtime=mtime,
        files_changed_since_last_check=files_changed,
    )
    if not cpu:
        facts["verdict"] = "exited"
    elif (
        cpu.keys() != previous.keys()
        or cpu_delta >= ACTIVE_CPU_SECONDS
        or files_changed
    ):
        facts["verdict"] = "active"
        worker.active_until = now + quiet_window
    elif now < worker.active_until:
        # Don't replace a full busy sample with a short follow-up.
        return {**facts, "verdict": "active"}
    else:
        facts["verdict"] = "quiet"
    worker.last_check_at, worker.last_cpu = now, cpu
    save_worker(worker)
    return facts


# --- waiting ---------------------------------------------------------------------


def wait_settled(
    worker: Worker, timeout: float, poll: float, quiet_window: float
) -> dict[str, Any]:
    """Wait for the first non-working state recorded since the last send, or exit.

    Status agents: only events after `last_send_offset` count, so the `idle` that
    signalled readiness never ends a wait early. Status-less agents (Cursor): wait
    until `check` says quiet, sampling once per `quiet_window` seconds so an agent
    waiting on its model is not mistaken for a quiet one after a short poll.
    """
    deadline = time.monotonic() + timeout
    while True:
        since = live_state(worker)
        if interrupted := since.interruption():
            return {**interrupted, "timed_out": False}
        if since.state in ("idle", "done", "error"):
            return {"state": since.state, "timed_out": False}
        step = poll
        if worker.agent in STATUSLESS_AGENTS:
            until_sample = quiet_window - (time.time() - (worker.last_check_at or 0.0))
            if until_sample <= 0:
                facts = check_worker(worker, quiet_window)
                if facts["verdict"] == "blocked":
                    return {**facts, "timed_out": False}
                if facts["verdict"] != "active":
                    return {
                        "state": facts["verdict"],
                        "timed_out": False,
                        "by": "process_facts",
                    }
                until_sample = quiet_window
            step = min(step, until_sample)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"state": "working", "timed_out": True, "next": "check"}
        time.sleep(min(step, remaining))


def send_text(worker: Worker, text: str) -> None:
    require_stream(worker)
    rex("send", "-s", worker.session, "-b", worker.block_id, "--submit", stdin=text)


# --- result file -----------------------------------------------------------------


def result_instructions(result_path: str) -> str:
    shape: dict[str, Any] = {
        "status": "done | waiting_on_input | not_finished",
        "closeout_token": "",
    }
    shape.update({name: ["..."] for name in RESULT_LIST_FIELDS})
    return (
        "\n\n---\nWhen you stop, ALWAYS write a JSON result file to this exact path:\n"
        f"{result_path}\n"
        "Rewrite it for EVERY closeout question. Copy the latest closeout_token value exactly.\n"
        "Use one JSON object with exactly these seven fields:\n"
        f"{json.dumps(shape, indent=2)}\n"
        "- status: one of done, waiting_on_input, not_finished\n"
        "- what_was_done: list of strings\n"
        "- what_was_changed: list of file paths or commit SHAs\n"
        "- issues_hit, what_was_not_done, how_it_was_checked: lists of strings\n"
    )


def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate JSON field")
    return data


def validate_result(worker: Worker) -> tuple[dict[str, Any] | None, list[str]]:
    path = Path(worker.result_path)
    if not path.is_file():
        return None, ["missing"]
    try:
        data = json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields
        )
    except (ValueError, RecursionError) as error:
        return None, [f"not valid JSON: {error}"]
    if not isinstance(data, dict):
        return None, ["must be a JSON object"]
    errors: list[str] = []
    if not worker.closeout_token or data.get("closeout_token") != worker.closeout_token:
        errors.append("missing or stale closeout_token")
    missing = [name for name in RESULT_FIELDS if name not in data]
    extra = sorted(set(data) - set(RESULT_FIELDS))
    if missing:
        errors.append(f"missing fields: {missing}")
    if extra:
        errors.append(f"unexpected fields: {extra}")
    if "status" in data and data["status"] not in RESULT_STATUSES:
        errors.append(
            f"status must be one of {list(RESULT_STATUSES)}, got {data['status']!r}"
        )
    for name in RESULT_LIST_FIELDS:
        value = data.get(name)
        if name in data and not (
            isinstance(value, list) and all(isinstance(i, str) for i in value)
        ):
            errors.append(f"{name} must be a list of strings")
    return (None if errors else data), errors


# --- git -------------------------------------------------------------------------


def git(cwd: str, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise RexwError(
            f"`git {' '.join(args)}` failed in {cwd}: {proc.stderr.strip()}"
        )
    return proc


def git_head(cwd: str) -> str | None:
    if git(cwd, "rev-parse", "--is-inside-work-tree", check=False).returncode != 0:
        return None
    head = git(cwd, "rev-parse", "--verify", "--quiet", "HEAD", check=False)
    if head.returncode == 1:  # unborn branch
        return None
    if head.returncode:
        raise RexwError(f"cannot read git HEAD in {cwd}: {head.stderr.strip()}")
    return head.stdout.strip()


def changed_files(cwd: str, start_head: str) -> set[str]:
    """Repo-root-relative paths changed since start_head: commits, tree, untracked."""
    tracked = git(cwd, "diff", "--name-only", "-z", start_head).stdout
    untracked = git(
        cwd, "ls-files", "-z", "--others", "--exclude-standard", "--full-name", ":/"
    ).stdout
    return set((tracked + untracked).split("\0")) - {""}


def claimed_files(
    cwd: str, start_head: str, claims: list[str]
) -> tuple[set[str], list[str]]:
    """(files the claims cover, claims that name nothing new)."""
    top = Path(git(cwd, "rev-parse", "--show-toplevel").stdout.strip())
    covered: set[str] = set()
    empty: list[str] = []
    for claim in claims:
        if (
            SHA_RE.match(claim)
            and git(
                cwd,
                "rev-parse",
                "--verify",
                "--quiet",
                f"{claim}^{{commit}}",
                check=False,
            ).returncode
            == 0
        ):
            new = (
                git(
                    cwd, "merge-base", "--is-ancestor", start_head, claim, check=False
                ).returncode
                == 0
            )
            same = git(cwd, "rev-parse", claim).stdout.strip() == start_head
            if not new or same:
                empty.append(claim)
                continue
            files = git(cwd, "diff", "--name-only", "-z", f"{claim}^1", claim).stdout
            covered.update(filter(None, files.split("\0")))
            continue
        path = Path(claim) if Path(claim).is_absolute() else Path(cwd) / claim
        covered.add(os.path.relpath(os.path.abspath(path), top))
    return covered, empty


def diff_report(worker: Worker, result: dict[str, Any] | None) -> dict[str, Any]:
    if worker.start_head is None:
        return {"git": "no git HEAD at submit; no diff comparison"}
    changed = changed_files(worker.cwd, worker.start_head)
    report: dict[str, Any] = {
        "start_head": worker.start_head,
        "changed": sorted(changed),
        "preexisting": worker.preexisting,
    }
    if result is not None:
        covered, empty = claimed_files(
            worker.cwd, worker.start_head, result["what_was_changed"]
        )
        report["claimed_but_unchanged"] = sorted((covered - changed) | set(empty))
        report["changed_but_unclaimed"] = sorted(changed - covered)
    return report


# --- subcommands -----------------------------------------------------------------


def cmd_submit(args: argparse.Namespace) -> dict[str, Any]:
    check_rex()
    if not (
        args.session or os.environ.get("REX_SESSION") or os.environ.get("REX_BLOCK")
    ):
        raise RexwError(
            "no Rex session: pass --session or run inside Rex (REX_SESSION/REX_BLOCK)"
        )
    anchor = None if args.session else os.environ.get("REX_BLOCK")
    try:
        session = session_id(args.session or anchor)
    except TargetMissing:
        if not anchor:
            raise
        anchor = None  # stale REX_BLOCK: use Rex's normal session fallback
        session = session_id(None)
    cwd = str(Path(args.cwd).resolve())
    if not Path(cwd).is_dir():
        raise RexwError(f"--cwd {cwd} is not a directory")
    if not Path(args.prompt_file).is_file():
        raise RexwError(f"--prompt-file {args.prompt_file} does not exist")
    prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    directory = worker_dir(args.label)
    if (directory / "worker.json").exists() and not load_worker(args.label).finished:
        raise RexwError(f"worker {args.label!r} is already open; choose another label")
    start_head = git_head(cwd)
    result = (Path(cwd) / directory).resolve() / "result.json"
    if args.result:
        result = (Path(cwd) / args.result).resolve()
        if result.is_relative_to(state_root().resolve()):
            raise RexwError("--result must be outside rexw state")
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(mode=0o700)
    if not args.result and not directory.is_absolute():
        result.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    agent_args = args.agent_args
    if agent_args[:1] == ["--"]:
        agent_args = agent_args[1:]
    run_args = ["run", "-s", session, "--label", args.label, "--split", "below"]
    run_args += ["--focus=false", "--keep-open", "--json", "-c", cwd]
    if anchor:
        run_args += ["-b", anchor]
    worker = Worker(
        label=args.label,
        session=session,
        block_id="",
        agent=args.agent,
        cwd=cwd,
        result_path=str(result),
        recorder_pid=0,
        created_at=time.time(),
        start_head=start_head,
        preexisting=sorted(changed_files(cwd, start_head)) if start_head else [],
        agent_args=agent_args,
    )
    recorder = start_recorder(session, args.label)
    assert recorder.stdin is not None
    with recorder.stdin as gate:
        worker.recorder_pid = recorder.pid
        worker.recorder_start = process_start(recorder.pid) or 0
        save_worker(worker)
        gate.write(b"1")
    await_subscription(recorder, session, args.label)
    require_stream(worker)
    run_args += ["--", AGENT_COMMANDS[args.agent], *agent_args]
    created = rex(*run_args, launch=(directory / "run.json", args.lock_fd))
    worker.block_id = created_block(created)
    save_worker(worker)
    ready = wait_ready(worker, args.ready_timeout, args.settle, args.poll)
    state = startup_state(worker)
    settled = worker.agent in STATUSLESS_AGENTS and state.state is None
    if state.state != "idle" and not settled:
        raise RexwError(f"{worker.agent} not ready ({state.state}); prompt NOT sent")
    worker.last_send_offset = state.offset
    send_text(worker, prompt.rstrip("\n") + result_instructions(worker.result_path))
    worker.prompt_sent = True
    worker.last_cpu = tree_facts(block_pid(worker))
    worker.last_check_at = time.time()
    save_worker(worker)
    return {
        "label": worker.label,
        "session": session,
        "block_id": worker.block_id,
        "result_path": worker.result_path,
        "ready": ready,
        "prompt_sent": True,
        "state_dir": str(directory),
    }


def startup_state(worker: Worker) -> BlockState:
    state = read_state(worker.label, worker.block_id)
    if interrupted := state.interruption():
        raise RexwError(f"{interrupted}; prompt NOT sent")
    if state.state == "error":
        raise RexwError(f"{worker.agent} startup error: {state.msg}; prompt NOT sent")
    return state


def wait_ready(worker: Worker, timeout: float, settle: float, poll: float) -> str:
    """Never send the task as a startup argument: wait for the agent to be ready first."""
    if worker.agent in STATUSLESS_AGENTS:
        time.sleep(settle)
        return "settled (status-less agent)"
    deadline = time.time() + timeout
    while True:
        require_stream(worker)
        state = startup_state(worker)
        if state.state == "idle":
            return state.state
        if time.time() >= deadline:
            raise RexwError(
                f"{worker.agent} did not report ready within {timeout}s; prompt NOT sent"
            )
        time.sleep(poll)


def cmd_wait(args: argparse.Namespace) -> dict[str, Any]:
    worker = load_worker(args.label)
    return {
        "label": worker.label,
        **wait_settled(worker, args.timeout, args.poll, args.quiet_window),
    }


def cmd_check(args: argparse.Namespace) -> dict[str, Any]:
    worker = load_worker(args.label)
    return {"label": worker.label, **check_worker(worker)}


def cmd_closeout(args: argparse.Namespace) -> dict[str, Any]:
    worker = load_worker(args.label)
    out: dict[str, Any] = {
        "label": worker.label,
        "closeout_count": worker.closeout_count,
    }
    state = live_state(worker)
    if interrupted := state.interruption():
        return {**out, "closeout": "refused", **interrupted}
    if worker.closeout_count < CLOSEOUT_CAP:
        previous = worker
        worker = replace(
            previous,
            closeout_count=previous.closeout_count + 1,
            closeout_token=secrets.token_hex(16),
            last_send_offset=state.offset,
            last_check_at=None,
            last_cpu={},
            active_until=0,
        )
        save_worker(worker)  # reserve before sending, even if the caller dies
        try:
            if interrupted := live_state(worker).interruption():
                save_worker(previous)
                return {**out, "closeout": "refused", **interrupted}
            send_text(
                worker, f"{CLOSEOUT_QUESTION}\ncloseout_token: {worker.closeout_token}"
            )
        except (RexwError, OSError):
            save_worker(previous)
            raise
        settled = wait_settled(worker, args.timeout, args.poll, args.quiet_window)
        out.update(closeout_count=worker.closeout_count, wait=settled)
        if settled["state"] in ("blocked", "exited"):
            return {**out, "closeout": "refused", **settled}
    result, errors = validate_result(worker)
    state = live_state(worker)
    if interrupted := state.interruption():
        return {**out, "closeout": "refused", **interrupted}
    if state.blocked_seen:
        result, errors = None, ["blocked after closeout; need a new question"]
    if result is not None:
        return {**out, "closeout": "answered", "status": result["status"]}
    if worker.closeout_count >= CLOSEOUT_CAP:
        return {**out, "closeout": "unresponsive", "result_errors": errors}
    return {**out, "closeout": "no_valid_result", "result_errors": errors}


COMMAND_ERRORS = (
    RexwError,
    OSError,
    ValueError,
    RecursionError,
    AttributeError,
    TypeError,
    OverflowError,
)


@contextmanager
def report_errors(out: dict[str, Any]) -> Iterator[None]:
    try:
        yield
    except COMMAND_ERRORS as error:
        out["error"] = "; ".join(filter(None, (out.get("error"), str(error))))


def cmd_finish(args: argparse.Namespace) -> dict[str, Any]:
    worker = load_worker(args.label)
    out: dict[str, Any] = dict(
        label=worker.label,
        result_path=worker.result_path,
        result_valid=False,
        result=None,
        result_errors=[],
        closed=worker.finished,
    )
    with report_errors(out):
        recover_block(worker)
        out["closed"] |= not worker.block_id
    target = ("-s", worker.session, "-b", worker.block_id)

    def invalidate(reason: str) -> None:
        out.update(result_valid=False, result=None, result_errors=[reason])

    def observe() -> BlockState:
        state = read_state(worker.label, worker.block_id, worker.last_send_offset)
        out["closed"] |= state.closed
        if state.blocked_seen and worker.closeout_token:
            invalidate("blocked after closeout; need a new question")
        return state

    state = BlockState()
    try:
        with report_errors(out):
            state = observe()
            if not out["result_errors"]:
                result, errors = validate_result(worker)
                out.update(
                    result_valid=result is not None, result=result, result_errors=errors
                )
        with report_errors(out):
            out["diff"] = diff_report(worker, out["result"])
        if worker.block_id and not out["result_valid"] and not out["closed"]:
            with report_errors(out):
                screen = worker_dir(worker.label) / "screen.txt"
                screen.write_text(rex("capture", *target, "--trim"))
                out["screen_capture"] = str(screen)
    finally:
        # Git and screen capture can take long enough for a new question to arrive.
        with report_errors(out):
            state = observe()
            if worker.block_id and not worker.finished:
                try:
                    require_stream(worker)
                except RexwError as error:
                    out["state"] = "unknown"
                    invalidate(str(error))
                    raise
            out.update(state.interruption())
        if not args.keep and not worker.finished and out.get("state") != "blocked":
            if worker.block_id and not out["closed"]:
                if not state.exited and out.get("state") != "unknown":
                    with report_errors(out):
                        rex("send-key", *target, "ctrl+c")
                with report_errors(out):
                    rex("block", "close", "-s", worker.session, worker.block_id)
                    out["closed"] = True
            with report_errors(out):
                out["recorder_stopped"] = stop_recorder(worker)
                worker.finished = out["closed"]
                save_worker(worker)
    return out


def cmd_ls(_args: argparse.Namespace) -> dict[str, Any]:
    fields = ("label", "agent", "session", "cwd", "finished", "prompt_sent", "block_id")
    workers = []
    for path in sorted(state_root().glob("*/worker.json")):
        worker = load_worker(path.parent.name)
        recover_block(worker)
        workers.append({name: getattr(worker, name) for name in fields})
    return {"workers": workers}


def interval(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError("interval must be finite and nonnegative")
    return seconds


def wait_timeout(value: str) -> float:
    seconds = float(value)
    if not 0 < seconds <= DEFAULT_WAIT_SECONDS:
        raise argparse.ArgumentTypeError(
            f"timeout must be positive and at most {DEFAULT_WAIT_SECONDS}s"
        )
    return seconds


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rexw", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    submit = sub.add_parser("submit", help="start a worker and send it the task")
    submit.add_argument("--label", required=True)
    submit.add_argument("--agent", required=True, choices=sorted(AGENT_COMMANDS))
    submit.add_argument("--cwd", required=True)
    submit.add_argument("--prompt-file", required=True)
    submit.add_argument("--result")
    submit.add_argument("--session")
    submit.add_argument("--ready-timeout", type=interval, default=120.0)
    submit.add_argument(
        "--settle", type=interval, default=10.0, help="status-less agents only"
    )
    submit.add_argument("--poll", type=interval, default=1.0)
    submit.add_argument("agent_args", nargs=argparse.REMAINDER)
    submit.set_defaults(func=cmd_submit)

    for name, func, text in (
        ("wait", cmd_wait, "wait until the worker is not working"),
        ("closeout", cmd_closeout, "ask the close-out question once"),
    ):
        command = sub.add_parser(name, help=text)
        command.add_argument("label")
        command.add_argument(
            "--timeout", type=wait_timeout, default=DEFAULT_WAIT_SECONDS
        )
        command.add_argument("--poll", type=interval, default=2.0)
        command.add_argument(
            "--quiet-window",
            type=interval,
            default=60.0,
            help="status-less agents: seconds between process samples",
        )
        command.set_defaults(func=func)

    check = sub.add_parser("check", help="process facts and a verdict")
    check.add_argument("label")
    check.set_defaults(func=cmd_check)

    finish = sub.add_parser(
        "finish", help="validate the result, compare the diff, close"
    )
    finish.add_argument("label")
    finish.add_argument(
        "--keep", action="store_true", help="validate only; leave the block open"
    )
    finish.set_defaults(func=cmd_finish)

    ls = sub.add_parser("ls", help="list workers")
    ls.set_defaults(func=cmd_ls)

    recorder = sub.add_parser("_record", help=argparse.SUPPRESS)
    recorder.add_argument("--session", required=True)
    recorder.add_argument("--out", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    tokens = sys.argv[1:] if argv is None else argv
    for option in tokens:
        if option == "--":
            break
        if option.startswith("-S") or option.split("=")[0] == "--server":
            parser.error(
                "-S/--server unsupported: rexw needs a local Rex server and /proc"
            )
    args = parser.parse_args(tokens)
    if args.command == "_record":
        return record(args.session, Path(args.out))

    def overdue(_signum: int, _frame: object) -> None:
        raise RexwError(
            f"{args.command} exceeded its time budget; run rexw check {args.label}"
        )

    bounded = args.command in ("wait", "closeout")
    if bounded:
        previous = signal.signal(signal.SIGALRM, overdue)
        signal.alarm(530)  # include Rex calls and file scans
    try:
        payload = dispatch(args)
    except COMMAND_ERRORS as error:
        payload = {"error": str(error)}
    finally:
        if bounded:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)
    print(json.dumps(payload))
    return int("error" in payload)


if __name__ == "__main__":
    sys.exit(main())
