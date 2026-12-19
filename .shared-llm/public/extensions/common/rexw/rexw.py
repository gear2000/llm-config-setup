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
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

AGENT_COMMANDS: dict[str, list[str]] = {
    "claude": ["claude"],
    "codex": ["codex"],
    "pi": ["pi"],
    "cursor": ["cursor-agent"],
}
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
RESULT_FIELDS = ("status", *RESULT_LIST_FIELDS)
CLOSEOUT_QUESTION = "Are you done, waiting on input, or not finished? Write the result file and say which."
CLOSEOUT_CAP = 3
DEFAULT_WAIT_SECONDS = 480  # leave room for process checks and CLI overhead
ACTIVE_CPU_SECONDS = 0.2
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")


class RexwError(Exception):
    """A failure the main agent must see; printed as {"error": ...}, exit 1."""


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
    result_before_send: list[int] | None = None
    last_check_at: float | None = None
    last_check_cpu_seconds: float | None = None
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
    # Lock outside the replaceable worker directory, including the first submit.
    root = worker_dir(args.label).parent
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root.chmod(0o700)  # older installations used the caller's umask
    with (root / f".lock-{args.label}").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RexwError(f"another command is using worker {args.label!r}") from None
        return args.func(args)


def load_worker(label: str) -> Worker:
    path = worker_dir(label) / "worker.json"
    if not path.is_file():
        raise RexwError(f"no worker {label!r}: {path} does not exist")
    return Worker(**json.loads(path.read_text()))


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
    if not isinstance(info, dict) or not any("version" in key for key in info):
        raise RexwError(
            f"`rex version --json` has no version field; not Superlogical Rex: {detail}"
        )
    return info


def rex(*args: str, stdin: str | None = None) -> str:
    proc = subprocess.run(
        [rex_bin(), *args], input=stdin, capture_output=True, text=True
    )
    if proc.returncode != 0:
        raise RexwError(
            f"`rex {' '.join(args)}` exited {proc.returncode}: {proc.stderr.strip()[:500]}"
        )
    return proc.stdout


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
        for item in value.values():
            found = find_key(item, key)
            if found is not None:
                return found
    elif isinstance(value, list):
        for item in value:
            found = find_key(item, key)
            if found is not None:
                return found
    return None


# --- recorder --------------------------------------------------------------------


def record(session: str, out: Path) -> int:
    """Body of `rexw _record`: stamp every `rex events` line into `out`."""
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
                out.with_suffix(".ready").touch()
                ready = True
    return proc.wait()


def recorder_command(session: str, label: str) -> list[str]:
    return [
        sys.executable,
        str(Path(__file__).resolve()),
        "_record",
        "--session",
        session,
        "--out",
        str(events_path(label)),
    ]


def start_recorder(session: str, label: str) -> subprocess.Popen[bytes]:
    with (worker_dir(label) / "recorder.log").open("a") as log:
        return subprocess.Popen(
            recorder_command(session, label),
            stdout=log,
            stderr=log,
            stdin=subprocess.DEVNULL,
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


def recorder_alive(worker: Worker) -> bool:
    try:
        cmdline = Path(f"/proc/{worker.recorder_pid}/cmdline").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        return False
    expected = recorder_command(worker.session, worker.label)
    return cmdline == b"".join(os.fsencode(arg) + b"\0" for arg in expected)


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
    status_events: int = 0


def decode_msg(raw: str) -> tuple[str, bool]:
    """Base64-decode a status msg. Returns (text, is_raw); raw is reported, not dropped."""
    try:
        padded = raw + "=" * (-len(raw) % 4)
        return base64.b64decode(padded, validate=True).decode("utf-8"), False
    except (binascii.Error, UnicodeDecodeError):
        return raw, True


def read_state(label: str, block_id: str, offset: int = 0) -> BlockState:
    """Fold this block's events from byte `offset` of events.jsonl into one BlockState."""
    state = BlockState()
    path = events_path(label)
    if not path.is_file():
        return state
    with path.open("rb") as handle:
        handle.seek(offset)
        data = handle.read()
    # Only complete lines count: a line still being written is read next time.
    complete = data[: data.rfind(b"\n") + 1]
    for number, raw_line in enumerate(complete.splitlines(), 1):
        try:
            stamped = json.loads(raw_line)
        except json.JSONDecodeError as error:
            raise RexwError(
                f"{path} line {number} after byte {offset} is corrupt: {error}"
            ) from None
        apply_event(state, block_id, stamped.get("at"), stamped.get("event"))
    return state


def apply_event(state: BlockState, block_id: str, at: float | None, event: Any) -> None:
    if not isinstance(event, dict) or event.get("type") != "session_event":
        return
    inner = (event.get("payload") or {}).get("event") or {}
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
        state.status_events += 1
    elif name == "program_status_removed":
        ids = body.get("ids") or []
        if not ids or "" in ids or None in ids:
            state.state, state.kind, state.msg = None, None, None
            state.status_at = at
            state.status_events += 1


def log_size(label: str) -> int:
    path = events_path(label)
    return path.stat().st_size if path.is_file() else 0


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


def proc_table() -> dict[int, tuple[int, float]]:
    """pid -> (ppid, cpu seconds) for every readable process in /proc."""
    if not Path("/proc/self/stat").exists():
        raise RexwError("process facts need Linux /proc")
    ticks = os.sysconf("SC_CLK_TCK")
    table: dict[int, tuple[int, float]] = {}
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
        )
    return table


def tree_facts(pid: int) -> tuple[bool, float, int]:
    """(alive, cpu seconds of pid plus descendants, descendant count)."""
    table = proc_table()
    if pid not in table:
        return False, 0.0, 0
    children: dict[int, list[int]] = {}
    for child, (parent, _cpu) in table.items():
        children.setdefault(parent, []).append(child)
    cpu, count, stack = 0.0, -1, [pid]
    while stack:
        current = stack.pop()
        cpu += table[current][1]
        count += 1
        stack.extend(children.get(current, []))
    return True, cpu, count


def newest_mtime(root: Path) -> float | None:
    newest: float | None = None
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name != ".git"]
        for name in filenames:
            try:
                mtime = os.lstat(os.path.join(dirpath, name)).st_mtime
            except FileNotFoundError:
                continue  # deleted between listing and stat
            newest = mtime if newest is None or mtime > newest else newest
    return newest


def check_worker(worker: Worker) -> dict[str, Any]:
    """Process facts plus a verdict: active | quiet | blocked | exited. Updates the baseline."""
    state = read_state(worker.label, worker.block_id)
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
    if worker.finished or state.exited or state.closed:
        facts.update(alive=False, verdict="exited", exit_code=state.exit_code)
        return facts
    alive, cpu, descendants = tree_facts(block_pid(worker))
    mtime = newest_mtime(Path(worker.cwd))
    since = worker.last_check_at
    cpu_delta = (
        None
        if worker.last_check_cpu_seconds is None
        else round(cpu - worker.last_check_cpu_seconds, 3)
    )
    files_changed = since is not None and mtime is not None and mtime > since
    facts.update(
        alive=alive,
        window_seconds=None if since is None else round(now - since, 1),
        cpu_seconds=round(cpu, 3),
        cpu_delta_seconds=cpu_delta,
        descendants=descendants,
        newest_mtime=mtime,
        files_changed_since_last_check=files_changed,
    )
    worker.last_check_at, worker.last_check_cpu_seconds = now, cpu
    save_worker(worker)
    if not alive:
        facts["verdict"] = "exited"
    elif state.state == "blocked":
        facts["verdict"] = "blocked"
    elif cpu_delta is None or cpu_delta >= ACTIVE_CPU_SECONDS or files_changed:
        facts["verdict"] = "active"  # no baseline yet counts as active, never quiet
    else:
        facts["verdict"] = "quiet"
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
        since = read_state(worker.label, worker.block_id, worker.last_send_offset)
        if worker.finished or since.exited or since.closed:
            return {"state": "exited", "timed_out": False, "exit_code": since.exit_code}
        if since.state == "blocked":
            return {
                "state": "blocked",
                "timed_out": False,
                "blocked_kind": since.kind,
                "blocked_msg": since.msg,
                "blocked_at": since.status_at,
            }
        if since.state in ("idle", "done", "error"):
            return {"state": since.state, "timed_out": False}
        if not recorder_alive(worker):
            raise RexwError(
                f"recorder pid {worker.recorder_pid} is gone; events are no longer recorded"
            )
        step = poll
        if worker.agent in STATUSLESS_AGENTS:
            until_sample = quiet_window - (time.time() - (worker.last_check_at or 0.0))
            if until_sample <= 0:
                facts = check_worker(worker)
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


def result_stamp(path: Path) -> list[int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None  # no previous result to exclude
    return [stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size]


def send_text(worker: Worker, text: str, offset: int) -> None:
    before = result_stamp(Path(worker.result_path))
    rex("send", "-s", worker.session, "-b", worker.block_id, "--submit", stdin=text)
    worker.last_send_offset = offset
    worker.result_before_send = before
    worker.last_check_at = worker.last_check_cpu_seconds = None
    save_worker(worker)


# --- result file -----------------------------------------------------------------


def result_instructions(result_path: str) -> str:
    shape = {"status": "done | waiting_on_input | not_finished"}
    shape.update({name: ["..."] for name in RESULT_LIST_FIELDS})
    return (
        "\n\n---\nWhen you stop, ALWAYS write a JSON result file to this exact path:\n"
        f"{result_path}\n"
        "It must be one JSON object with exactly these six fields and nothing else:\n"
        f"{json.dumps(shape, indent=2)}\n"
        "- status: one of done, waiting_on_input, not_finished\n"
        "- what_was_done: list of strings\n"
        "- what_was_changed: list of file paths or commit SHAs\n"
        "- issues_hit, what_was_not_done, how_it_was_checked: lists of strings\n"
    )


def validate_result(worker: Worker) -> tuple[dict[str, Any] | None, list[str]]:
    """Reject even a well-formed answer if it predates the last question."""
    path = Path(worker.result_path)
    if not path.is_file():
        return None, ["missing"]
    if result_stamp(path) == worker.result_before_send:
        return None, ["result unchanged since last send"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        return None, [f"not valid JSON: {error}"]
    if not isinstance(data, dict):
        return None, ["must be a JSON object"]
    errors: list[str] = []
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
    tracked = git(cwd, "diff", "--name-only", start_head).stdout.splitlines()
    porcelain = git(
        cwd, "status", "--porcelain", "--untracked-files=all"
    ).stdout.splitlines()
    untracked = [line[3:] for line in porcelain if line.startswith("?? ")]
    return {path for path in tracked + untracked if path}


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
            files = git(
                cwd, "diff-tree", "--no-commit-id", "--name-only", "-r", claim
            ).stdout.splitlines()
            covered.update(files)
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
    session = session_id(args.session)
    cwd = str(Path(args.cwd).resolve())
    if not Path(cwd).is_dir():
        raise RexwError(f"--cwd {cwd} is not a directory")
    if not Path(args.prompt_file).is_file():
        raise RexwError(f"--prompt-file {args.prompt_file} does not exist")
    prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    directory = worker_dir(args.label)
    if (directory / "worker.json").exists() and not load_worker(args.label).finished:
        raise RexwError(
            f"worker {args.label!r} is still open; run `rexw finish {args.label}` first"
        )
    start_head = git_head(cwd)
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(mode=0o700)
    result_path = (
        str(Path(args.result).resolve())
        if args.result
        else str(directory / "result.json")
    )
    agent_args = list(args.agent_args)
    if agent_args[:1] == ["--"]:
        agent_args = agent_args[1:]

    previous_result = result_stamp(Path(result_path))
    run_args = [
        "run",
        "-s",
        session,
        "--label",
        args.label,
        "--split",
        "below",
        "--focus=false",
        "--keep-open",
        "--json",
        "-c",
        cwd,
    ]
    if os.environ.get("REX_BLOCK") and not args.session:
        run_args += ["-b", os.environ["REX_BLOCK"]]
    recorder = start_recorder(session, args.label)
    try:
        await_subscription(recorder, session, args.label)
        created = rex(*run_args, "--", *AGENT_COMMANDS[args.agent], *agent_args)
        block_id = find_key(json.loads(created), "block_id")
        if not isinstance(block_id, str):
            raise RexwError(f"`rex run --json` reply has no block_id: {created[:300]}")
    except (RexwError, ValueError, OSError):
        recorder.terminate()
        recorder.wait()
        raise
    worker = Worker(
        label=args.label,
        session=session,
        block_id=block_id,
        agent=args.agent,
        cwd=cwd,
        result_path=result_path,
        recorder_pid=recorder.pid,
        created_at=time.time(),
        start_head=start_head,
        result_before_send=previous_result,
        agent_args=agent_args,
    )
    save_worker(worker)  # from here on `rexw finish` can clean up

    ready = wait_ready(worker, args.ready_timeout, args.settle, args.poll)
    send_text(
        worker,
        prompt.rstrip("\n") + result_instructions(result_path),
        log_size(worker.label),
    )
    # Process baseline so the first `check` has a CPU delta.
    _alive, cpu, _count = tree_facts(block_pid(worker))
    worker.last_check_at, worker.last_check_cpu_seconds = time.time(), cpu
    save_worker(worker)
    return {
        "label": worker.label,
        "session": session,
        "block_id": block_id,
        "result_path": result_path,
        "ready": ready,
        "prompt_sent": True,
        "state_dir": str(directory),
    }


def wait_ready(worker: Worker, timeout: float, settle: float, poll: float) -> str:
    """Never send the task as a startup argument: wait for the agent to be ready first."""
    if worker.agent in STATUSLESS_AGENTS:
        time.sleep(settle)
        state = read_state(worker.label, worker.block_id)
        if state.exited or state.closed:
            raise RexwError(
                f"{worker.agent} exited before the prompt was sent (exit {state.exit_code})"
            )
        return "settled (status-less agent)"
    deadline = time.time() + timeout
    while True:
        state = read_state(worker.label, worker.block_id)
        if state.exited or state.closed:
            raise RexwError(
                f"{worker.agent} exited before it reported ready (exit {state.exit_code})"
            )
        if state.state == "idle":
            return state.state
        if state.state == "blocked":
            raise RexwError(
                f"{worker.agent} is blocked at startup ({state.kind}: {state.msg}); "
                f"answer it in block {worker.block_id}, then `rexw finish {worker.label}`"
            )
        if time.time() >= deadline:
            raise RexwError(
                f"{worker.agent} did not report ready within {timeout}s; prompt NOT sent. "
                f"Run `rexw finish {worker.label}` to close the block"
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
    # Take the offset first so no intervening exit can be skipped by the wait.
    offset = log_size(worker.label)
    state = read_state(worker.label, worker.block_id)
    if worker.finished or state.exited or state.closed:
        return {
            **out,
            "closeout": "refused",
            "state": "exited",
            "exit_code": state.exit_code,
        }
    if state.state == "blocked":
        return {
            **out,
            "closeout": "refused",
            "state": "blocked",
            "blocked_kind": state.kind,
            "blocked_msg": state.msg,
            "blocked_at": state.status_at,
        }
    if worker.closeout_count < CLOSEOUT_CAP:
        worker.closeout_count += 1  # persisted only if send succeeds
        send_text(worker, CLOSEOUT_QUESTION, offset)
        settled = wait_settled(worker, args.timeout, args.poll, args.quiet_window)
        out.update(closeout_count=worker.closeout_count, wait=settled)
        if settled["state"] in ("blocked", "exited"):
            return {**out, "closeout": "refused", **settled}
    result, errors = validate_result(worker)
    if result is not None:
        return {**out, "closeout": "answered", "status": result["status"]}
    if worker.closeout_count >= CLOSEOUT_CAP:
        return {**out, "closeout": "unresponsive", "result_errors": errors}
    return {**out, "closeout": "no_valid_result", "result_errors": errors}


def cmd_finish(args: argparse.Namespace) -> dict[str, Any]:
    worker = load_worker(args.label)
    result, errors = validate_result(worker)
    out: dict[str, Any] = {
        "label": worker.label,
        "result_path": worker.result_path,
        "result_valid": result is not None,
        "result_errors": errors,
        "result": result,
        "diff": diff_report(worker, result),
    }
    try:
        finish_worker(worker, args.keep, out)
    except (RexwError, OSError) as error:
        out.update(error=str(error))
    return out


def finish_worker(worker: Worker, keep: bool, out: dict[str, Any]) -> None:
    state = read_state(worker.label, worker.block_id)
    out["closed"] = worker.finished or state.closed
    if not out["result_valid"] and not out["closed"]:
        screen = worker_dir(worker.label) / "screen.txt"
        screen.write_text(
            rex("capture", "-s", worker.session, "-b", worker.block_id, "--trim")
        )
        out["screen_capture"] = str(screen)
    if keep or worker.finished:
        return
    if not state.closed:
        if not state.exited:
            rex("send-key", "-s", worker.session, "-b", worker.block_id, "ctrl+c")
        rex("block", "close", "-s", worker.session, worker.block_id)
        out["closed"] = True
    out["recorder_stopped"] = stop_recorder(worker)
    worker.finished = True
    save_worker(worker)


def cmd_ls(_args: argparse.Namespace) -> dict[str, Any]:
    root = state_root()
    workers = []
    for path in sorted(root.glob("*/worker.json")) if root.is_dir() else []:
        worker = Worker(**json.loads(path.read_text()))
        workers.append(
            {
                "label": worker.label,
                "agent": worker.agent,
                "session": worker.session,
                "cwd": worker.cwd,
                "finished": worker.finished,
                "block_id": worker.block_id,
            }
        )
    return {"workers": workers}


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
    submit.add_argument("--ready-timeout", type=float, default=120.0)
    submit.add_argument(
        "--settle", type=float, default=10.0, help="status-less agents only"
    )
    submit.add_argument("--poll", type=float, default=1.0)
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
        command.add_argument("--poll", type=float, default=2.0)
        command.add_argument(
            "--quiet-window",
            type=float,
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
    args = build_parser().parse_args(argv)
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
    except (RexwError, OSError, json.JSONDecodeError) as error:
        payload = {"error": str(error)}
    finally:
        if bounded:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)
    print(json.dumps(payload))
    return int("error" in payload)


if __name__ == "__main__":
    sys.exit(main())
