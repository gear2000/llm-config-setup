#!/usr/bin/env python3
"""rexhub: run one sub-agent worker in a Rex block and get a trustworthy result back.

Headless: submit -> wait -> [continue or closeout -> wait] -> finish.
Interactive: submit -> wait -> check -> closeout -> finish.

Commands print one JSON object. Argument errors print usage to stderr.

Interactive Rex facts (Rex CLI and events reference):
- `rex block call program_status` shows current records, not whether a question
  came after a result or idle came after a send. `submit` records session events
  before creating the block. Rex does not replay missed events.
- There is no heartbeat: a hung agent stays `working`. `check` reads process facts.
- `idle` does not mean done; `closeout` always asks.

State per worker: ${XDG_STATE_HOME:-~/.local/state}/rexhub/<label>/
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

AGENT_COMMANDS = dict(claude="claude", codex="codex", pi="pi", cursor="cursor-agent")
# Older Cursor CLIs lack status. The unified cursor-agent reports as grok.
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
CLOSEOUT_QUESTION = (
    "Are you done, waiting on input, or not finished? Write the result file "
    "as your last tool call, then say which. Do all checks before writing it."
)
CLOSEOUT_CAP = 3
DEFAULT_WAIT_SECONDS = 100
MAX_WAIT_SECONDS = 480
SUBSCRIPTION_SECONDS = 15
ACTIVE_CPU_SECONDS = 0.2
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")


class RexhubError(Exception):
    """A failure the main agent must see; printed as {"error": ...}, exit 1."""


class CommandTimeout(Exception):
    """Stop the entire command, including any remaining cleanup calls."""


class TargetMissing(RexhubError):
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
    pending_prompt: str | None = None
    prompt_sent: bool = False
    closeout_token: str | None = None
    last_check_at: float | None = None
    last_cpu: dict[str, float] = field(default_factory=dict)
    active_until: float = 0
    preexisting: list[str] = field(default_factory=list)
    finished: bool = False
    agent_args: list[str] = field(default_factory=list)
    allow_tool: list[str] = field(default_factory=list)
    mode: str = "interactive"  # workers created before headless support
    limit: int = 1800
    turn: int = 0
    turn_pid: int | None = None
    exit_code: int | None = None
    session_id: str | None = None
    session_file: str | None = None
    turn_error: str | None = None


# --- state files -----------------------------------------------------------------


def state_root() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "rexhub"


def worker_dir(label: str) -> Path:
    if not LABEL_RE.fullmatch(label):
        raise RexhubError(f"label {label!r} must match {LABEL_RE.pattern}")
    return state_root() / label


def dispatch(args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "ls":
        return cmd_ls(args)
    server = os.environ.get("REX_SERVER")
    if server and not server.startswith(("/", "unix:/")):
        raise RexhubError(
            "rexhub needs local /proc; REX_SERVER must be a local Unix socket or unset"
        )
    return args.func(args)


def load_worker(label: str) -> Worker:
    path = worker_dir(label) / "worker.json"
    if not path.is_file():
        raise RexhubError(f"no worker {label!r}: {path} does not exist")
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
        raise RexhubError(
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
        raise RexhubError(
            f"`rex version --json` failed; {rex} is not Superlogical Rex: {detail}"
        )
    try:
        info = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise RexhubError(
            f"`rex version --json` did not print JSON; {rex} is not Superlogical Rex: {detail}"
        ) from None
    if not isinstance(info, dict) or not info.get("rex_version"):
        raise RexhubError(
            f"`rex version --json` has no version field; not Superlogical Rex: {detail}"
        )
    return info


def rex(*args: str, stdin: str | None = None) -> str:
    proc = subprocess.run(
        [rex_bin(), *args], input=stdin, capture_output=True, text=True
    )
    if proc.returncode != 0:
        error = TargetMissing if proc.returncode == 3 else RexhubError
        raise error(
            f"`rex {' '.join(args)}` exited {proc.returncode}: {proc.stderr.strip()[:500]}"
        )
    return proc.stdout


def created_block(reply: str) -> str:
    match json.loads(reply):
        case {"block_ids": [str(block)]} if block:
            return block
    raise RexhubError(f"expected one block in `rex run --json` block_ids: {reply[:300]}")


def session_id(target: str | None) -> str:
    # Without an explicit target, inspect resolves REX_BLOCK before REX_SESSION.
    reply = rex("session", "inspect", *([target] if target else []), "--json")
    session = json.loads(reply).get("session_id")
    if not isinstance(session, str) or not session:
        raise RexhubError("`rex session inspect --json` returned no session_id")
    return session


# --- recorder --------------------------------------------------------------------


def record(session: str, out: Path) -> int:
    """Body of `rexhub _record`: stamp every `rex events` line into `out`."""
    proc = subprocess.Popen(
        [rex_bin(), "events", "-s", session, "--json"],
        stdout=subprocess.PIPE,
        text=True,
    )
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
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )


def await_subscription(proc: subprocess.Popen[bytes], label: str) -> None:
    # Rex 1.0.1 delivers the subscriber's own client_connected event.
    deadline = time.monotonic() + SUBSCRIPTION_SECONDS
    while not events_path(label).with_suffix(".ready").exists():
        if proc.poll() is not None or time.monotonic() >= deadline:
            raise RexhubError(
                f"no Rex event subscription for {label}; check recorder.log"
            )
        time.sleep(0.1)


def process_args(pid: int) -> list[bytes]:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except (FileNotFoundError, ProcessLookupError):
        return []  # already gone


def recorder_alive(worker: Worker) -> bool:
    return b"_record" in process_args(worker.recorder_pid)


def stream_alive(worker: Worker) -> bool:
    ready = events_path(worker.label).with_suffix(".ready")
    try:
        child = ready.read_text()
    except FileNotFoundError:
        return False  # events client exited
    return recorder_alive(worker) and b"events" in process_args(int(child))


def subscribe(worker: Worker) -> None:
    events_path(worker.label).with_suffix(".ready").unlink(missing_ok=True)
    recorder = start_recorder(worker.session, worker.label)
    worker.recorder_pid = recorder.pid
    save_worker(worker)
    await_subscription(recorder, worker.label)
    if not stream_alive(worker):
        raise RexhubError("Rex event stream disconnected before send")


def stop_recorder(worker: Worker) -> bool:
    # The events client can outlive its recorder in the same process group.
    args = process_args(worker.recorder_pid)
    if any(args) and b"_record" not in args:
        return False
    try:
        os.killpg(worker.recorder_pid, signal.SIGTERM)
    except ProcessLookupError:
        return False  # group already gone
    return True


# --- current status and turn history ---------------------------------------------


@dataclass
class BlockState:
    state: str | None = None
    pid: int | None = None
    kind: str | None = None
    msg: str | None = None
    status_at: float | None = None  # stamp of the last status event
    exited: bool = False
    exit_code: int | None = None
    closed: bool = False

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


def reports(worker: Worker) -> Iterator[tuple[float, str]]:
    """Root transitions since send, for turn boundaries and intervening questions."""
    with events_path(worker.label).open("rb") as handle:
        handle.seek(worker.last_send_offset)
        for line in handle:
            if not line.endswith(b"\n"):
                break  # still being written
            stamped = json.loads(line)
            inner = stamped["event"].get("payload", {}).get("event", {})
            payload = inner.get("payload", {})
            if (
                payload.get("block_id") == worker.block_id
                and payload.get("name") == "program_status_changed"
            ):
                body = payload["payload"]
                if not body.get("id"):
                    yield stamped["at"], body["record"]["state"]


def read_state(worker: Worker) -> BlockState:
    if worker.finished or not worker.block_id:
        return BlockState(closed=True)
    target = ("-s", worker.session, "-b", worker.block_id)
    try:
        process = json.loads(rex("block", "call", "process", *target))
        if last := process.get("last_exit"):
            return BlockState(exited=True, exit_code=last["exit_code"])
        if worker.mode == "headless":
            # When _turn exits, bash takes the terminal back.
            shell = process["child"]["pid"]
            idle = process["foreground"]["pid"] == shell
            return BlockState(pid=shell, state="idle" if idle else "working")
        records = json.loads(rex("block", "call", "program_status", *target))["records"]
    except TargetMissing:
        return BlockState(closed=True)  # saved full IDs, not ambiguous labels
    # Sample the whole terminal tree, not just the current foreground job.
    pid = (process.get("child") or process.get("foreground") or {}).get("pid")
    if not isinstance(pid, int):
        raise RexhubError(f"`rex block call process` reply has no pid: {process}")
    by_id = {r.get("id", ""): r for r in records}
    root = by_id.get("")
    if not root and not worker.prompt_sent and worker.agent == "codex":
        # A startup dialog, never an agent status or a post-send question.
        trust = by_id.get("startup/trust", {})
        if trust.get("app") == "codex" and trust.get("state") == "blocked":
            root = trust
    if not root:
        return BlockState(pid=pid)
    return BlockState(
        pid=pid,
        state=root["state"],
        kind=root.get("kind"),
        msg=root.get("msg"),
        status_at=datetime.fromisoformat(root["updated_at"]).timestamp(),
    )


def live_state(worker: Worker) -> BlockState:
    if worker.finished:
        return BlockState(closed=True)
    if not worker.prompt_sent:
        raise RexhubError("submit incomplete: task delivery unconfirmed")
    return read_state(worker)


# --- process facts ---------------------------------------------------------------


def proc_table() -> dict[int, tuple[int, float, int]]:
    """pid -> (ppid, cpu seconds, start ticks) for each readable process."""
    if not Path("/proc/self/stat").exists():
        raise RexhubError("process facts need Linux /proc")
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
        assert state.pid is not None
        cpu = tree_facts(state.pid)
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
        "recorder_alive": stream_alive(worker),
        "blocked_at": state.status_at if state.state == "blocked" else None,
    }
    if state.exited or state.closed:
        return {**facts, **state.interruption(), "alive": False, "verdict": "exited"}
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
        facts.update(state="exited", verdict="exited")
    elif (
        state.state == "working"
        or cpu.keys() != previous.keys()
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


def wait_settled(worker: Worker, args: argparse.Namespace) -> dict[str, Any]:
    headless = worker.mode == "headless"
    limit = DEFAULT_WAIT_SECONDS if headless else MAX_WAIT_SECONDS
    deadline = time.monotonic() + min(args.timeout, limit)
    while True:
        if headless:
            facts, step = turn_facts(load_worker(worker.label)), args.poll
        else:
            facts, step = interactive_poll(worker, args.poll, args.quiet_window)
        if facts["state"] != "working":
            return {"timed_out": False, **facts}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {**facts, "timed_out": True, "next": "wait"}
        time.sleep(min(step, remaining))


def interactive_poll(
    worker: Worker, step: float, quiet_window: float
) -> tuple[dict[str, Any], float]:
    """Exclude pre-send idle when history is available."""
    since = live_state(worker)
    if interrupted := since.interruption():
        return interrupted, step
    if since.state in ("idle", "done", "error"):
        # Codex goes from done to idle on paste, before Enter starts the turn.
        paste = worker.agent == "codex" and since.state == "idle"
        expected = "working" if paste else since.state
        if not stream_alive(worker) or any(s == expected for _, s in reports(worker)):
            return {"state": since.state}, step
    if worker.agent in STATUSLESS_AGENTS and since.state is None:
        until_sample = quiet_window - (time.time() - (worker.last_check_at or 0.0))
        if until_sample <= 0:
            facts = check_worker(worker, quiet_window)
            if facts["verdict"] == "blocked":
                return facts, step
            if facts["verdict"] != "active":
                return {"state": facts["verdict"], "by": "process_facts"}, step
            until_sample = quiet_window
        step = min(step, until_sample)
    return {"state": "working"}, step


def send_offset(worker: Worker) -> int:
    if not stream_alive(worker):
        stop_recorder(worker)
        worker.closeout_token = None  # missed questions cannot be recovered
        subscribe(worker)
    return events_path(worker.label).stat().st_size


def send_text(worker: Worker, text: str) -> None:
    target = ("-s", worker.session, "-b", worker.block_id)
    # Send multiline instructions as one bracketed paste, then press Enter.
    rex("send", *target, stdin=f"\x1b[200~{text}\x1b[201~")
    rex("send-key", *target, "enter")


# --- result file -----------------------------------------------------------------


def result_instructions(result_path: str, token: str = "") -> str:
    shape: dict[str, Any] = {
        "status": "done | waiting_on_input | not_finished",
        "closeout_token": token,
    }
    token_rule = (
        "Use the exact closeout_token below for this turn. Write the file last, then say which status.\n"
        if token
        else 'Use "" for closeout_token until I send a closeout question. Then copy its token exactly.\n'
    )
    shape.update({name: ["..."] for name in RESULT_LIST_FIELDS})
    return (
        "\n\n---\nWhen you stop, ALWAYS write a JSON result file to this exact path:\n"
        f"{result_path}\n"
        "Do not commit the result file. Rewrite it for EVERY closeout question.\n"
        f"{token_rule}"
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


def validate_result(
    worker: Worker, state: BlockState
) -> tuple[dict[str, Any] | None, list[str]]:
    path = Path(worker.result_path)
    if not path.is_file():
        return None, ["missing"]
    if worker.mode == "interactive":
        if not stream_alive(worker) and not worker.finished:
            return None, ["recorder disconnected; need a fresh answer"]
        written = path.stat().st_mtime
        if state.state == "blocked" or any(
            at > written and status == "blocked" for at, status in reports(worker)
        ):
            return None, ["blocked after result; need a fresh answer"]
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
        raise RexhubError(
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
        raise RexhubError(f"cannot read git HEAD in {cwd}: {head.stderr.strip()}")
    return head.stdout.strip()


def changed_files(cwd: str, start_head: str) -> set[str]:
    """Repo-root-relative paths changed since start_head: commits, tree, untracked."""
    paths = (":/", ":(exclude).rexhub")
    tracked = git(cwd, "diff", "--name-only", "-z", start_head, "--", *paths).stdout
    untracked = git(
        cwd, "ls-files", "-z", "--others", "--exclude-standard", "--full-name", *paths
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
    results = Path(cwd) / ".rexhub"
    return {p for p in covered if not (top / p).is_relative_to(results)}, empty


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


# --- one process per headless turn ------------------------------------------------


def turn_limit(value: str) -> int:
    seconds = int(value)
    if seconds <= 0:
        raise argparse.ArgumentTypeError("limit must be positive")
    return seconds


def check_options(worker: Worker) -> None:
    # Keep the prompt, session, tools, output protocol and permissions under rexhub control.
    allowed = {
        "claude": {"--model", "--effort"},
        "codex": {"--model", "-m"},
        "pi": {"--model", "--provider", "--thinking"},
    }[worker.agent]
    args = iter(worker.agent_args)
    for name in args:
        value = next(args, "")
        if (
            worker.agent == "codex"
            and name == "-c"
            and re.fullmatch(r'model_reasoning_effort="?[a-z]+"?', value)
        ):
            continue
        if name not in allowed or not value or value.startswith("-"):
            raise RexhubError(
                f"unsupported headless option {name!r}; pass only model and effort options"
            )


def turn_command(worker: Worker) -> list[str]:
    args = worker.agent_args
    sid = worker.session_id
    if worker.agent == "claude":
        command = ["claude", "-p", "--output-format", "stream-json", "--verbose"]
        command += ["--permission-mode", "dontAsk", "--permission-prompts", "none"]
        command += ["--allowedTools", "Edit(./**)", "Write(./**)"]
        command += ["Bash(python3 -m pytest *)", "Bash(pytest *)", "Bash(just test)"]
        command += ["Bash(npm test *)", "Bash(sleep *)", *worker.allow_tool, *args]
        if sid:
            command += ["--resume", sid]
    elif worker.agent == "codex":
        # --approve-for-me leaves retries to the model. Granular lets Codex
        # request review itself when the sandbox cannot start a command.
        command = ["codex", "exec", "--json", "--sandbox", "workspace-write"]
        command += ["-c", 'approvals_reviewer="auto_review"']
        command += [
            "-c",
            "approval_policy={granular={sandbox_approval=true,rules=true,"
            "skill_approval=true,request_permissions=true,mcp_elicitations=true}}",
        ]
        command += [*args, *(["resume", sid] if sid else []), "-"]
    else:
        if not worker.session_file:
            home = Path(os.getenv("PI_CODING_AGENT_DIR", Path.home() / ".pi/agent"))
            sessions = (
                Path(os.getenv("PI_CODING_AGENT_SESSION_DIR", home / "sessions"))
                / "rexhub"
            )
            sessions.mkdir(mode=0o700, parents=True, exist_ok=True)
            worker.session_file = str(
                sessions.resolve() / f"{secrets.token_hex(16)}.jsonl"
            )
        command = [
            "pi",
            "-p",
            "--mode",
            "json",
            "--no-extensions",
            "--no-mcp",
            "--no-approve",
            "--session",
            worker.session_file,
            *args,
        ]
    return ["timeout", "--signal=TERM", "--kill-after=10s", str(worker.limit), *command]


def verify_session(worker: Worker) -> None:
    sid = worker.session_id
    if not sid or not re.fullmatch(r"[0-9a-fA-F-]+", sid):
        raise RexhubError("no saved session ID; prompt NOT sent")
    if worker.agent == "pi":
        paths = [Path(worker.session_file or "")]
    elif worker.agent == "claude":
        home = Path(os.getenv("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))
        paths = (home / "projects").glob(f"*/{sid}.jsonl")
    else:
        home = Path(os.getenv("CODEX_HOME", Path.home() / ".codex"))
        paths = (home / "sessions").glob(f"*/*/*/*-{sid}.jsonl")
    for path in paths:
        if not path.is_file() or not path.stat().st_size:
            continue
        with path.open() as stream:
            first = json.loads(next(stream))
            if worker.agent == "pi" and (
                first.get("type") != "session" or first.get("id") != sid
            ):
                break
            if worker.agent == "codex" and first.get("payload", {}).get("id") != sid:
                break
            if any(
                json.loads(line).get("type") in ("user", "message", "response_item")
                for line in stream
            ):
                return
    raise RexhubError(
        f"missing or mismatched {worker.agent} history for {sid}; prompt NOT sent"
    )


@dataclass
class TurnEvents:
    session_id: str | None = None
    final: bool = False
    error: str | None = None
    stopped: bool = False

    def consume(self, agent: str, event: dict[str, Any]) -> str:
        """Return progress without user messages, system prompts or tool payloads."""
        kind = event.get("type", "")
        if kind in ("turn.failed", "error"):
            self.error = str(event.get("error") or event.get("message") or kind)
            return self.error
        if agent == "claude":
            if kind == "system" and event.get("subtype") == "init":
                self.session_id = event.get("session_id")
            if (
                kind == "result"
                and not event.get("parent_tool_use_id")
                and event.get("session_id") == self.session_id
            ):
                if event.get("is_error") or event.get("subtype") != "success":
                    self.error = str(
                        event.get("result")
                        or event.get("errors")
                        or event.get("subtype")
                    )
                    return self.error
                # Empty task-notification results are not the root answer.
                if str(event.get("result") or "").strip():
                    self.final = True
                    return event["result"]
            if kind == "assistant":
                return " ".join(
                    part["name"]
                    for part in event["message"]["content"]
                    if part["type"] == "tool_use"
                )
        elif agent == "codex":
            if kind == "thread.started":
                self.session_id = event.get("thread_id")
            if kind == "turn.completed":
                self.final = True
            if kind.startswith("item."):
                item = event["item"]
                return (
                    item.get("text")
                    or f"{kind} {item['type']} {item.get('status', '')}"
                )
        else:
            if kind == "session":
                self.session_id = event.get("id")
            if kind == "turn_end":
                message = event["message"]
                self.stopped = (
                    message.get("role") == "assistant"
                    and message.get("stopReason") == "stop"
                )
                if message.get("stopReason") in ("error", "aborted"):
                    self.error = message.get("errorMessage") or message["stopReason"]
                    return self.error
                if self.stopped:
                    return " ".join(
                        p["text"] for p in message["content"] if p["type"] == "text"
                    )
            if kind == "agent_settled":
                self.final = self.stopped and not event.get("aborted")
            if kind.startswith("message_"):
                return ""
        return kind


def turn_log(worker: Worker) -> Path:
    return worker_dir(worker.label) / f"turn-{worker.turn}.log"


def signal_turn(pid: int, sig: int) -> bool:
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        return False  # timeout and its group are gone
    return True


def run_turn(worker: Worker) -> int:
    """Inside the block. Only this process writes worker.json until exit."""
    source = worker_dir(worker.label) / "stdin"
    events = TurnEvents()
    with source.open() as prompt, turn_log(worker).open("w", buffering=1) as log:
        source.unlink()
        private = [
            line.strip()
            for line in prompt
            if line.strip() and line.strip() not in "{}[],"
        ]
        prompt.seek(0)
        proc = subprocess.Popen(
            turn_command(worker),
            cwd=worker.cwd,
            stdin=prompt,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
        worker.turn_pid = proc.pid
        worker.prompt_sent = True
        save_worker(worker)
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    text = line.strip()  # CLI diagnostics
                else:
                    if not isinstance(event, dict):
                        continue
                    text = events.consume(worker.agent, event)
                if text:
                    for secret in private:
                        text = text.replace(secret, "[redacted]")
                    print(text, file=log)
                    print(text, flush=True)
        except KeyboardInterrupt:
            worker.turn_error = "interrupted"
            signal_turn(proc.pid, signal.SIGTERM)
        finally:
            proc.stdout.close()
            code = proc.wait()
    worker.exit_code = 128 - code if code < 0 else code
    sid = events.session_id
    if sid and worker.session_id in (None, sid):
        worker.session_id = sid
    if worker.turn_error:
        worker.exit_code = 130
    elif not sid or sid != worker.session_id:
        worker.turn_error = "missing or changed session ID"
    elif events.error or not events.final:
        worker.turn_error = (
            "agent error" if events.error else "missing successful final event"
        )
    save_worker(worker)
    print(
        f"turn {worker.turn} exited {worker.exit_code}: {worker.turn_error or 'complete'}"
    )
    return worker.exit_code


def start_turn(
    worker: Worker, prompt: str, limit: int | None, *, closeout: bool = False
) -> dict[str, Any]:
    directory = worker_dir(worker.label).absolute()
    if worker.turn:
        if worker.exit_code is None:
            raise RexhubError("turn still running or delivery uncertain; prompt NOT sent")
        state = read_state(worker)
        if state.interruption():
            raise RexhubError("worker block has exited; prompt NOT sent")
        verify_session(worker)
    worker.turn += 1
    worker.limit = limit or worker.limit
    worker.turn_pid = worker.exit_code = worker.turn_error = None
    worker.prompt_sent = False
    worker.closeout_count = worker.closeout_count + 1 if closeout else 0
    if not closeout:
        worker.closeout_token = secrets.token_hex(16)
    if worker.agent == "claude":
        prompt += "\nUse Write or Edit for files. Run each test command by itself, not combined with other shell commands."
    if worker.agent == "codex":
        prompt += (
            "\nUse apply_patch for the result file. If missing, create it with Add File."
            " Otherwise use Update File in place, not Delete File."
        )
    (directory / "stdin").write_text(
        prompt + result_instructions(worker.result_path, worker.closeout_token),
        encoding="utf-8",
    )
    save_worker(worker)
    command = shlex.join(
        [sys.executable, str(Path(__file__).resolve()), "_turn", str(directory)]
    )
    rex("send", "-s", worker.session, "-b", worker.block_id, stdin=command + "\n")
    return dict(
        label=worker.label,
        session=worker.session,
        block_id=worker.block_id,
        mode=worker.mode,
        result_path=worker.result_path,
        state_dir=str(directory),
        turn=worker.turn,
        session_id=worker.session_id,
        log=str(turn_log(worker)),
        limit=worker.limit,
        state="working",
    )


def cmd_continue(args: argparse.Namespace) -> dict[str, Any]:
    worker = load_worker(args.label)
    if worker.mode != "headless":
        raise RexhubError("continue requires a headless worker")
    return start_turn(
        worker, Path(args.prompt_file).read_text(encoding="utf-8"), args.limit
    )


def turn_facts(
    worker: Worker,
    state: BlockState | None = None,
    validation: tuple[dict[str, Any] | None, list[str]] | None = None,
) -> dict[str, Any]:
    pid = worker.turn_pid
    if worker.exit_code is None:
        state = state or read_state(worker)
        if state.state == "idle" and pid and not signal_turn(pid, 0):
            worker = load_worker(worker.label)  # recheck after the Rex call
            if worker.exit_code is None:
                worker.turn_error = "runner exited without an exit code"
    code = worker.exit_code
    facts = dict(
        label=worker.label,
        turn=worker.turn,
        session_id=worker.session_id,
        pid=pid,
        exit_code=code,
        log=str(turn_log(worker)),
        timed_out=False,
    )
    if code is None and not worker.turn_error:
        assert state is not None
        return {**facts, **(state.interruption() or {"state": "working"})}
    if code or worker.turn_error:
        expired = code in (124, 137)
        with turn_log(worker).open() as log:
            tail = "".join(deque(log, maxlen=5))[-1500:]
        return {
            **facts,
            "state": "timed_out" if expired else "failed",
            "timed_out": expired,
            "reason": f"turn exceeded {worker.limit}s"
            if expired
            else worker.turn_error or f"exit {code}",
            "tail": tail,
        }
    result, errors = validation or validate_result(worker, BlockState())
    if not result:
        return {**facts, "state": "needs_result", "result_errors": errors}
    return {**facts, "state": "done", "status": result["status"]}


def stop_turn(worker: Worker) -> Worker:
    # Rex's foreground group is _turn. GNU timeout leads a separate group and
    # escalates TERM to KILL after 10s. Let _turn reap it and save the exit.
    pid = worker.turn_pid
    if not pid:
        raise RexhubError("turn PID not yet known; check before retrying finish --force")
    deadline = time.monotonic() + 15
    sig = signal.SIGTERM
    while time.monotonic() < deadline:
        if not signal_turn(pid, sig):
            state = read_state(worker)
            worker = load_worker(worker.label)
            if worker.exit_code is not None or state.state != "working":
                return worker
        sig = 0  # probe only
        time.sleep(0.1)
    raise RexhubError(f"cannot confirm turn {pid} stopped; block left open")


# --- subcommands -----------------------------------------------------------------


def candidate_label(name: str) -> str:
    return f"{name}-{secrets.token_hex(2)}"


def cmd_submit(args: argparse.Namespace) -> dict[str, Any]:
    check_rex()
    if args.resume:
        worker = load_worker(args.resume)
        if worker.finished or worker.prompt_sent or worker.pending_prompt is None:
            raise RexhubError(f"no pending startup dialog for {args.resume!r}")
        return deliver(worker, worker.pending_prompt, args)
    if not (
        args.session or os.environ.get("REX_SESSION") or os.environ.get("REX_BLOCK")
    ):
        raise RexhubError(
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
        raise RexhubError(f"--cwd {cwd} is not a directory")
    if not Path(args.prompt_file).is_file():
        raise RexhubError(f"--prompt-file {args.prompt_file} does not exist")
    prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    start_head = git_head(cwd)
    custom_result = (Path(cwd) / args.result).resolve() if args.result else None
    if custom_result:
        if custom_result.is_relative_to(state_root().resolve()):
            raise RexhubError("--result must be outside rexhub state")
        if custom_result.exists():
            raise RexhubError(f"--result {custom_result} already exists")
    state_root().mkdir(mode=0o700, parents=True, exist_ok=True)
    for _ in range(100):
        label = candidate_label(args.label)
        directory = worker_dir(label)
        result = custom_result or Path(cwd) / ".rexhub" / label / "result.json"
        if not custom_result and os.path.lexists(result.parent):
            continue  # results can outlive the state directory
        try:
            directory.mkdir(mode=0o700)  # claim this label across concurrent submits
        except FileExistsError:
            continue
        break
    else:
        raise RexhubError(f"could not allocate a unique label for {args.label!r}")
    if not custom_result:
        result.parent.mkdir(mode=0o700, parents=True)
    agent_args = args.agent_args
    if agent_args[:1] == ["--"]:
        agent_args = agent_args[1:]
    run_args = ["run", "-s", session, "--label", label, "--split", "below"]
    run_args += ["--focus=false", "--keep-open", "--json", "-c", cwd]
    if anchor:
        run_args += ["-b", anchor]
    worker = Worker(
        label=label,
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
        allow_tool=args.allow_tool,
        mode=args.mode or ("interactive" if args.agent == "cursor" else "headless"),
    )
    if worker.mode == "headless":
        if args.agent == "cursor":
            raise RexhubError("cursor requires --mode interactive")
        check_options(worker)
        run_args += ["--env", "HISTFILE=/dev/null", "--", "bash"]
        run_args += ["--noprofile", "--norc", "--noediting", "-i"]
        worker.block_id = created_block(rex(*run_args))
        return start_turn(worker, prompt, args.limit)
    subscribe(worker)
    run_args += ["--", AGENT_COMMANDS[args.agent], *agent_args]
    worker.block_id = created_block(rex(*run_args))
    save_worker(worker)
    return deliver(worker, prompt, args)


def deliver(worker: Worker, prompt: str, args: argparse.Namespace) -> dict[str, Any]:
    out = {
        "label": worker.label,
        "session": worker.session,
        "block_id": worker.block_id,
        "result_path": worker.result_path,
        "state_dir": str(worker_dir(worker.label)),
    }
    ready = wait_ready(worker, args.ready_timeout, args.settle, args.poll)
    state = startup_state(worker)
    if state.state == "blocked":
        worker.pending_prompt = prompt
        save_worker(worker)
        return {**out, **state.interruption(), "prompt_sent": False}
    settled = (
        worker.agent in STATUSLESS_AGENTS and not args.resume and state.state is None
    )
    if state.state != "idle" and not settled:
        raise RexhubError(f"{worker.agent} not ready ({state.state}); prompt NOT sent")
    if worker.pending_prompt is not None:
        worker.pending_prompt = None
        save_worker(worker)
    worker.last_send_offset = send_offset(worker)
    send_text(worker, prompt.rstrip("\n") + result_instructions(worker.result_path))
    worker.prompt_sent = True
    assert state.pid is not None
    worker.last_cpu = tree_facts(state.pid)
    worker.last_check_at = time.time()
    save_worker(worker)
    return {**out, "ready": state.state or ready, "prompt_sent": True}


def startup_state(worker: Worker) -> BlockState:
    state = read_state(worker)
    if state.exited or state.closed:
        raise RexhubError(f"{state.interruption()}; prompt NOT sent")
    if state.state == "error":
        raise RexhubError(f"{worker.agent} startup error: {state.msg}; prompt NOT sent")
    return state


def wait_ready(worker: Worker, timeout: float, settle: float, poll: float) -> str:
    """Never send the task as a startup argument: wait for the agent to be ready first."""
    if worker.agent in STATUSLESS_AGENTS and worker.pending_prompt is None:
        time.sleep(settle)
        return "settled (status-less agent)"
    deadline = time.time() + timeout
    while True:
        state = startup_state(worker)
        if state.state in ("idle", "blocked"):
            return state.state
        if time.time() >= deadline:
            raise RexhubError(
                f"{worker.agent} did not report ready within {timeout}s; prompt NOT sent"
            )
        time.sleep(poll)


def cmd_wait(args: argparse.Namespace) -> dict[str, Any]:
    worker = load_worker(args.label)
    return {"label": worker.label, **wait_settled(worker, args)}


def cmd_check(args: argparse.Namespace) -> dict[str, Any]:
    worker = load_worker(args.label)
    if worker.mode == "headless":
        state = read_state(worker)
        facts = turn_facts(worker, state)
        running = facts["state"] == "working"
        cpu = tree_facts(worker.turn_pid) if running and worker.turn_pid else {}
        verdict = "active" if cpu else "quiet"
        facts.update(
            alive=bool(cpu),
            cpu_seconds=round(sum(cpu.values()), 3),
            descendants=max(0, len(cpu) - 1),
            verdict="exited" if state.interruption() else verdict,
        )
    else:
        facts = check_worker(worker)
    return dict(label=worker.label, closeout_count=worker.closeout_count) | facts


def cmd_closeout(args: argparse.Namespace) -> dict[str, Any]:
    worker = load_worker(args.label)
    out: dict[str, Any] = {
        "label": worker.label,
        "closeout_count": worker.closeout_count,
    }
    if worker.mode == "headless":
        facts = turn_facts(worker)
        if facts["state"] == "done":
            return {**out, **facts, "closeout": "answered"}
        if facts["state"] != "needs_result" or not any(
            e in ("missing", "missing or stale closeout_token")
            for e in facts["result_errors"]
        ):
            return {**out, **facts, "closeout": "refused"}
        if worker.closeout_count < CLOSEOUT_CAP:
            start_turn(worker, CLOSEOUT_QUESTION, None, closeout=True)
            facts = wait_settled(worker, args)
            out.update(closeout_count=worker.closeout_count, wait=facts)
            if facts["state"] == "done":
                return {**out, **facts, "closeout": "answered"}
        return {**out, **facts, "closeout": unanswered(worker)}
    state = live_state(worker)
    if interrupted := state.interruption():
        return {**out, "closeout": "refused", **interrupted}
    if state.state == "working":
        return {**out, "closeout": "refused", "state": "working"}
    if worker.closeout_token:
        # A late reply still belongs to the last question.
        result, _ = validate_result(worker, state)
        if result is not None:
            return {**out, "closeout": "answered", "status": result["status"]}
    if worker.closeout_count < CLOSEOUT_CAP:
        previous = worker
        worker = replace(
            previous,
            closeout_count=previous.closeout_count + 1,
            closeout_token=secrets.token_hex(16),
            last_send_offset=send_offset(previous),
            last_check_at=None,
            last_cpu={},
            active_until=0,
        )
        save_worker(worker)  # reserve an attempt before sending
        try:
            send_text(
                worker, f"{CLOSEOUT_QUESTION}\ncloseout_token: {worker.closeout_token}"
            )
        except (RexhubError, OSError):
            save_worker(previous)
            raise
        settled = wait_settled(worker, args)
        out.update(closeout_count=worker.closeout_count, wait=settled)
        if settled["state"] in ("blocked", "exited"):
            return {**out, "closeout": "refused", **settled}
    state = live_state(worker)
    if interrupted := state.interruption():
        return {**out, "closeout": "refused", **interrupted}
    result, errors = validate_result(worker, state)
    if result is not None:
        return {**out, "closeout": "answered", "status": result["status"]}
    return {**out, "closeout": unanswered(worker), "result_errors": errors}


def unanswered(worker: Worker) -> str:
    return (
        "unresponsive" if worker.closeout_count >= CLOSEOUT_CAP else "no_valid_result"
    )


COMMAND_ERRORS = (
    RexhubError,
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
        closed=worker.finished or not worker.block_id,
    )
    target = ("-s", worker.session, "-b", worker.block_id)

    headless = worker.mode == "headless"
    if headless and args.force and not worker.finished and worker.exit_code is None:
        worker = stop_turn(worker)
    with report_errors(out):
        out["state"] = "unknown"
        state = read_state(worker)
        out["closed"] |= state.closed
        del out["state"]
        out.update(state.interruption())
        if headless and worker.exit_code is None and not out.get("state"):
            facts = turn_facts(worker, state)
            if facts["state"] == "working":
                return out | facts
            worker = load_worker(worker.label)
        result, errors = validate_result(worker, state)
        out.update(result_valid=result is not None, result=result, result_errors=errors)
        if headless:
            out.update(turn_facts(worker, state, (result, errors)))
    with report_errors(out):
        out["diff"] = diff_report(worker, out["result"])
    if not out["result_valid"] and not out["closed"]:
        with report_errors(out):
            screen = worker_dir(worker.label) / "screen.txt"
            screen.write_text(rex("capture", *target, "--trim"))
            out["screen_capture"] = str(screen)
    if (
        args.keep
        or worker.finished
        or (out.get("state") == "blocked" and not args.force)
    ):
        return out
    if args.force:
        out["forced"] = True
    if not out["closed"]:
        if not headless and out.get("state") not in ("exited", "unknown"):
            with report_errors(out):
                rex("send-key", *target, "ctrl+c")
        with report_errors(out):
            rex("block", "close", "-s", worker.session, worker.block_id)
            out["closed"] = True
    with report_errors(out):
        if worker.mode == "interactive":
            if not stream_alive(worker):
                worker.closeout_token = None
            out["recorder_stopped"] = stop_recorder(worker)
        worker.finished = out["closed"]
        save_worker(worker)
    return out


def cmd_ls(_args: argparse.Namespace) -> dict[str, Any]:
    fields = "label agent session cwd finished prompt_sent block_id mode closeout_count".split()
    workers = []
    for path in sorted(state_root().glob("*/worker.json")):
        worker = load_worker(path.parent.name)
        workers.append({name: getattr(worker, name) for name in fields})
    return {"workers": workers}


def interval(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError("interval must be finite and nonnegative")
    return seconds


def wait_timeout(value: str) -> float:
    seconds = float(value)
    if not 0 < seconds <= MAX_WAIT_SECONDS:
        raise argparse.ArgumentTypeError(
            f"timeout must be positive and at most {MAX_WAIT_SECONDS}s"
        )
    return seconds


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rexhub", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    submit = sub.add_parser("submit", help="start a worker and send it the task")
    mode = submit.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--label", metavar="NAME", help="short name (or submit NAME); returns NAME-xxxx"
    )
    mode.add_argument(
        "--continue", dest="resume", metavar="LABEL", help="resume startup"
    )
    submit.add_argument("--agent", choices=sorted(AGENT_COMMANDS))
    submit.add_argument(
        "--mode",
        choices=("headless", "interactive"),
        help="default: headless except Cursor",
    )
    submit.add_argument(
        "--limit", type=turn_limit, help="headless turn seconds (default 1800)"
    )
    submit.add_argument(
        "--allow-tool",
        action="append",
        default=[],
        metavar="RULE",
        help="append a headless Claude --allowedTools rule (repeatable)",
    )
    submit.add_argument("--cwd")
    submit.add_argument("--prompt-file")
    submit.add_argument("--result")
    submit.add_argument("--session")
    submit.add_argument("--ready-timeout", type=interval, default=80.0)
    submit.add_argument(
        "--settle", type=interval, default=10.0, help="status-less agents only"
    )
    submit.add_argument("--poll", type=interval, default=1.0)
    submit.add_argument("agent_args", nargs=argparse.REMAINDER)
    submit.set_defaults(func=cmd_submit)

    follow = sub.add_parser("continue", help="resume the same headless session")
    follow.add_argument("label")
    follow.add_argument("--prompt-file", required=True)
    follow.add_argument("--limit", type=turn_limit, help="new turn limit in seconds")
    follow.set_defaults(func=cmd_continue)

    turn = sub.add_parser("_turn", help=argparse.SUPPRESS)
    turn.add_argument("directory", type=Path)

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
    mode = finish.add_mutually_exclusive_group()
    mode.add_argument(
        "--keep", action="store_true", help="validate only; leave the block open"
    )
    mode.add_argument(
        "--force", action="store_true", help="interrupt and close even when blocked"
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
    # Normalize the leading name before REMAINDER collects the agent's arguments.
    if argv is None:
        argv = sys.argv[1:]
    if len(argv) >= 2 and argv[0] == "submit" and not argv[1].startswith("-"):
        argv = ["submit", "--label", *argv[1:]]
    args = parser.parse_args(argv)
    if args.command == "_turn":
        os.environ["XDG_STATE_HOME"] = str(args.directory.parent.parent)
        return run_turn(load_worker(args.directory.name))
    if args.command == "_record":
        return record(args.session, Path(args.out))

    if args.command == "submit":
        if args.allow_tool and (
            args.agent != "claude"
            or args.mode == "interactive"
            or any(rule.startswith("-") for rule in args.allow_tool)
        ):
            parser.error(
                "--allow-tool requires a headless Claude tool rule, not a flag"
            )
        task = (args.agent, args.cwd, args.prompt_file)
        if args.resume and any(
            (*task, args.result, args.session, args.agent_args, args.mode, args.limit)
        ):
            parser.error("--continue uses the original task and block")
        if not args.resume and not all(task):
            parser.error("--label requires --agent, --cwd and --prompt-file")

    def overdue(_signum: int, _frame: object) -> None:
        raise CommandTimeout(f"{args.command} exceeded its time budget")

    previous = signal.signal(signal.SIGALRM, overdue)
    signal.alarm(math.ceil(getattr(args, "timeout", DEFAULT_WAIT_SECONDS)) + 10)
    try:
        payload = dispatch(args)
    except (*COMMAND_ERRORS, CommandTimeout) as error:
        payload = {"error": str(error)}
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    print(json.dumps(payload))
    return int("error" in payload)


if __name__ == "__main__":
    sys.exit(main())
