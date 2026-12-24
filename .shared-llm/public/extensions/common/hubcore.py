"""Terminal-independent worker state, provider turns and result contract."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import secrets
import shutil
import subprocess
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

# Workers run unattended in their own worktree: no permission dialogs, no sandbox.
BYPASS = dict(
    claude=["--dangerously-skip-permissions"],
    codex=["--dangerously-bypass-approvals-and-sandbox"],
)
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
ACTIVE_CPU_SECONDS = 0.2
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")


class HubError(Exception):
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
    pending_prompt: str | None = None
    prompt_sent: bool = False
    closeout_token: str | None = None
    last_check_at: float | None = None
    last_cpu: dict[str, float] = field(default_factory=dict)
    active_until: float = 0
    preexisting: list[str] = field(default_factory=list)
    finished: bool = False
    agent_args: list[str] = field(default_factory=list)
    allow_tool: list[str] = field(
        default_factory=list
    )  # read from old worker.json only
    mode: str = "interactive"  # workers created before headless support
    limit: int = 1800
    turn: int = 0
    turn_pid: int | None = None
    exit_code: int | None = None
    session_id: str | None = None
    session_file: str | None = None
    turn_error: str | None = None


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


# --- process facts ---------------------------------------------------------------


def proc_table() -> dict[int, tuple[int, float, int]]:
    """pid -> (ppid, cpu seconds, start ticks) for each readable process."""
    if not Path("/proc/self/stat").exists():
        raise HubError("process facts need Linux /proc")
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


def tree_facts(pid: int, table: dict[int, tuple[int, float, int]]) -> dict[str, float]:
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


def newest_mtime(root: Path, state: Path) -> float | None:
    newest: float | None = None
    excluded = str(state.resolve())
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
        raise HubError(f"`git {' '.join(args)}` failed in {cwd}: {proc.stderr.strip()}")
    return proc


def git_head(cwd: str) -> str | None:
    if git(cwd, "rev-parse", "--is-inside-work-tree", check=False).returncode != 0:
        return None
    head = git(cwd, "rev-parse", "--verify", "--quiet", "HEAD", check=False)
    if head.returncode == 1:  # unborn branch
        return None
    if head.returncode:
        raise HubError(f"cannot read git HEAD in {cwd}: {head.stderr.strip()}")
    return head.stdout.strip()


def changed_files(cwd: str, start_head: str, result_dir: str = ".rexhub") -> set[str]:
    """Repo-root-relative paths changed since start_head: commits, tree, untracked."""
    paths = (":/", f":(exclude){result_dir}")
    tracked = git(cwd, "diff", "--name-only", "-z", start_head, "--", *paths).stdout
    untracked = git(
        cwd, "ls-files", "-z", "--others", "--exclude-standard", "--full-name", *paths
    ).stdout
    return set((tracked + untracked).split("\0")) - {""}


def claimed_files(
    cwd: str, start_head: str, claims: list[str], result_dir: str = ".rexhub"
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
    results = Path(cwd) / result_dir
    return {p for p in covered if not (top / p).is_relative_to(results)}, empty


def diff_report(
    worker: Worker, result: dict[str, Any] | None, result_dir: str = ".rexhub"
) -> dict[str, Any]:
    if worker.start_head is None:
        return {"git": "no git HEAD at submit; no diff comparison"}
    changed = changed_files(worker.cwd, worker.start_head, result_dir)
    report: dict[str, Any] = {
        "start_head": worker.start_head,
        "changed": sorted(changed),
        "preexisting": worker.preexisting,
    }
    if result is not None:
        covered, empty = claimed_files(
            worker.cwd, worker.start_head, result["what_was_changed"], result_dir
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
    # Keep prompts, sessions, tools, output and permissions under hub control.
    allowed = {
        "claude": {"--model", "--effort"},
        "codex": {"--model", "-m"},
        "pi": {"--model", "--provider", "--thinking"},
        "cursor": {"--model"},
        "agy": set(),
    }[worker.agent]
    args = iter(worker.agent_args)
    for name in args:
        value = next(args, "")
        if worker.agent == "cursor" and (
            (name == "--permission-mode" and value == "acceptEdits")
            or (
                name == "--allow"
                and re.fullmatch(r"Edit|Write|Bash\([A-Za-z0-9_./ -]+\)", value)
            )
        ):
            continue
        if (
            worker.agent == "codex"
            and name == "-c"
            and re.fullmatch(r'model_reasoning_effort="?[a-z]+"?', value)
        ):
            continue
        if name not in allowed or not value or value.startswith("-"):
            raise HubError(
                f"unsupported headless option {name!r}; pass only model and effort options"
            )


@cache
def gnu_timeout() -> str:
    """Return a GNU coreutils `timeout`.

    uutils `timeout` (Ubuntu's default since 25.10) exits 124 when the hub stops a
    turn with TERM, which reads as a deadline. GNU exits 143.
    """
    for name in ("gnutimeout", "gtimeout", "timeout"):
        path = shutil.which(name)
        if not path:
            continue
        try:
            version = subprocess.run(
                [path, "--version"], capture_output=True, text=True, timeout=5
            ).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        if "GNU coreutils" in version.partition("\n")[0]:
            return path
    raise HubError(
        "GNU timeout not found on PATH (tried gnutimeout, gtimeout, timeout). "
        "Ubuntu: install gnu-coreutils for gnutimeout. macOS: brew install coreutils."
    )


def turn_command(worker: Worker, hub: str = "rexhub") -> list[str]:
    args = worker.agent_args
    sid = worker.session_id
    if worker.agent == "claude":
        command = ["claude", "-p", "--output-format", "stream-json", "--verbose"]
        command += [*BYPASS["claude"], *args]
        if sid:
            command += ["--resume", sid]
    elif worker.agent == "codex":
        command = ["codex", "exec", "--json", *BYPASS["codex"]]
        command += [*args, *(["resume", sid] if sid else []), "-"]
    elif worker.agent == "cursor":
        command = ["cursor-agent", "-p", "--output-format", "stream-json", *args]
        if sid:
            command += ["--resume", sid]
    elif worker.agent == "agy":
        command = [
            "agy",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
        ]
        if sid:
            command += ["--conversation", sid]
    else:
        if not worker.session_file:
            home = Path(os.getenv("PI_CODING_AGENT_DIR", Path.home() / ".pi/agent"))
            sessions = (
                Path(os.getenv("PI_CODING_AGENT_SESSION_DIR", home / "sessions")) / hub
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
    return [gnu_timeout(), "--signal=TERM", "--kill-after=10s", str(worker.limit), *command]


def verify_session(worker: Worker, *, strict: bool = False) -> None:
    sid = worker.session_id
    pattern = (
        r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}"
        if worker.agent in ("agy", "cursor")
        else r"[0-9a-fA-F-]+"
    )
    if not sid or not re.fullmatch(pattern, sid):
        raise HubError("no saved session ID; prompt NOT sent")
    if worker.agent in ("cursor", "agy"):
        command = (
            ["cursor-agent", "export", sid]
            if worker.agent == "cursor"
            else ["agy", "conversations", "list", "--limit", "0"]
        )
        history = subprocess.run(
            command, cwd=worker.cwd, capture_output=True, text=True, timeout=10
        )
        if history.returncode == 0:
            if worker.agent == "cursor" and history.stdout.strip():
                return
            if worker.agent == "agy" and any(
                sid in line.split() and not re.search(r"\b(open|active)\b", line, re.I)
                for line in history.stdout.splitlines()
            ):
                return
        raise HubError(f"cannot verify {worker.agent} history; prompt NOT sent")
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
            if strict:
                if first.get("cwd", worker.cwd) != worker.cwd:
                    continue
                if worker.agent == "codex" and (
                    first.get("type") != "session_meta"
                    or first["payload"].get("cwd", worker.cwd) != worker.cwd
                ):
                    continue
                if worker.agent == "claude" and first.get("sessionId", sid) != sid:
                    continue
            for line in stream:
                entry = json.loads(line)
                if not strict and entry.get("type") in (
                    "user",
                    "message",
                    "response_item",
                ):
                    return
                if (
                    strict
                    and worker.agent == "claude"
                    and entry.get("type") == "user"
                    and entry.get("sessionId") == sid
                    and entry.get("cwd", worker.cwd) == worker.cwd
                ):
                    return
                if strict and worker.agent == "pi" and entry.get("type") == "message":
                    return
                if (
                    strict
                    and worker.agent == "codex"
                    and entry.get("type") == "response_item"
                    and entry.get("payload", {}).get("type") == "message"
                ):
                    return
    raise HubError(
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
        if agent == "agy":
            if event.get("event") == "result":
                result = event["result"]
                self.session_id = result.get("conversation_id")
                self.final = result.get("status") == "SUCCESS"
                if not self.final:
                    self.error = "unsuccessful conversation"
            return event.get("event", "")
        if agent in ("claude", "cursor"):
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
                if agent == "cursor":
                    self.final = event.get("is_error") is False
                    return kind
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


def record_exit(worker: Worker, events: TurnEvents, code: int) -> None:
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


def prepare_turn(worker: Worker, prompt: str, limit: int | None, closeout: bool) -> str:
    gnu_timeout()  # fail before the turn state changes
    worker.turn += 1
    worker.limit = limit or worker.limit
    worker.turn_pid = worker.exit_code = worker.turn_error = None
    worker.prompt_sent = False
    worker.closeout_count = worker.closeout_count + 1 if closeout else 0
    if not closeout:
        worker.closeout_token = secrets.token_hex(16)
    if worker.agent == "claude":
        prompt += "\nUse Write or Edit for files."
    if worker.agent == "codex":
        prompt += (
            "\nUse apply_patch for the result file. If missing, create it with Add File."
            " Otherwise use Update File in place, not Delete File."
        )
    return prompt + result_instructions(worker.result_path, worker.closeout_token)


def submission(worker: Worker, directory: Path) -> dict[str, Any]:
    return dict(
        label=worker.label,
        session=worker.session,
        block_id=worker.block_id,
        mode=worker.mode,
        result_path=worker.result_path,
        state_dir=str(directory),
        turn=worker.turn,
        session_id=worker.session_id,
        log=str(directory / f"turn-{worker.turn}.log"),
        limit=worker.limit,
        state="working",
    )


def turn_facts(
    worker: Worker,
    state: BlockState | None,
    log_path: Path,
    validation: tuple[dict[str, Any] | None, list[str]] | None = None,
) -> dict[str, Any]:
    code = worker.exit_code
    facts = dict(
        label=worker.label,
        turn=worker.turn,
        session_id=worker.session_id,
        pid=worker.turn_pid,
        exit_code=code,
        log=str(log_path),
        timed_out=False,
    )
    if code is None and not worker.turn_error:
        assert state is not None
        return {**facts, **(state.interruption() or {"state": "working"})}
    if code or worker.turn_error:
        expired = code in (124, 137)
        with log_path.open() as log:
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
    result, errors = validation or validate_result(worker)
    if not result:
        return {**facts, "state": "needs_result", "result_errors": errors}
    return {**facts, "state": "done", "status": result["status"]}


def closeout(
    worker: Worker, facts: dict[str, Any], ask: Callable[[], dict[str, Any]]
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "label": worker.label,
        "closeout_count": worker.closeout_count,
    }
    if facts["state"] == "done":
        return {**out, **facts, "closeout": "answered"}
    if facts["state"] != "needs_result" or not any(
        e in ("missing", "missing or stale closeout_token")
        for e in facts["result_errors"]
    ):
        return {**out, **facts, "closeout": "refused"}
    if worker.closeout_count < CLOSEOUT_CAP:
        facts = ask()
        out.update(closeout_count=worker.closeout_count, wait=facts)
        if facts["state"] == "done":
            return {**out, **facts, "closeout": "answered"}
    return {**out, **facts, "closeout": unanswered(worker)}


def unanswered(worker: Worker) -> str:
    return (
        "unresponsive" if worker.closeout_count >= CLOSEOUT_CAP else "no_valid_result"
    )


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
