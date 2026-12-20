#!/usr/bin/env python3
"""Run one worker in a dedicated Herdr preview pane."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import secrets
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hubcore as core
import visible
from preview import Preview, endpoint
from runner import Worker, check_cursor, cleanup_error, load, run, save

RESULT_DIR = ".upagenthub"
SAMPLE_SECONDS = 10


def root() -> Path:
    base = os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state"
    return Path(base).resolve() / "upagenthub"


def directory_for(label: str) -> Path:
    if not core.LABEL_RE.fullmatch(label):
        raise core.HubError("invalid worker label")
    return root() / label


def _remove_empty(path: Path) -> None:
    if not any(path.iterdir()):
        path.rmdir()


def _reserve(path: Path, rollback: ExitStack) -> None:
    if not path.parent.exists():
        path.parent.mkdir(mode=0o700, parents=True)
        rollback.callback(_remove_empty, path.parent)
    path.mkdir(mode=0o700)
    rollback.callback(_remove_empty, path)


def _undo_submit(server: Preview, terminal: str, directory: Path) -> None:
    server.discard_split(terminal)
    # Don't erase a runner's receipts if launch succeeded but the reply was lost.
    if not (directory / "turn-1.log").exists():
        for name in ("stdin", "worker.tmp", "worker.json", "lock"):
            (directory / name).unlink(missing_ok=True)


def submit(server: Preview, args: argparse.Namespace) -> dict:
    cwd = args.cwd.resolve(strict=True)
    if not cwd.is_dir():
        raise core.HubError("--cwd must be a directory")
    if args.agent == "agy" and args.mode == "interactive":
        raise core.HubError("agy supports only headless mode")
    if args.agent == "agy" and not args.enable_agy:
        raise core.HubError("agy is untested; pass --enable-agy to opt in")
    if args.agent == "cursor":
        check_cursor()
    text = args.prompt_file.read_text()
    head = core.git_head(str(cwd))
    baseline = sorted(core.changed_files(str(cwd), head, RESULT_DIR)) if head else []
    options = args.agent_args
    if options[:1] == ["--"]:
        options = options[1:]
    label = f"{args.label}-{secrets.token_hex(2)}"
    directory = directory_for(label)
    result = (
        (cwd / args.result).resolve()
        if args.result
        else cwd / RESULT_DIR / label / "result.json"
    )
    if result.resolve().is_relative_to(root()) or os.path.lexists(result):
        raise core.HubError("result must be new and outside hub state")
    with ExitStack() as rollback:
        _reserve(directory, rollback)
        if not args.result:
            _reserve(result.parent, rollback)
        target = server.create(args.pane, str(cwd))
        rollback.callback(_undo_submit, server, target.terminal, directory)
        worker = Worker(
            label,
            args.session or server.path,
            target.pane,
            args.agent,
            str(cwd),
            str(result),
            0,
            time.time(),
            head,
            mode="headless",
            preexisting=baseline,
            agent_args=options,
            target=target,
        )
        core.check_options(worker)
        with (directory / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            out = start(
                server,
                directory,
                worker,
                text,
                args.limit,
                mode=args.mode,
                ready=args.ready_timeout,
            )
        rollback.pop_all()
        return out


def start(
    server: Preview,
    directory: Path,
    worker: Worker,
    text: str,
    limit: int | None,
    *,
    closeout: bool = False,
    mode: str = "headless",
    ready: float = 15,
) -> dict:
    if worker.mode == "interactive":
        visible.sync(directory, worker)
    if (
        worker.finished
        or worker.survivors
        or (worker.turn and worker.exit_code is None)
    ):
        raise core.HubError(
            "finished, still running or delivery uncertain; prompt NOT sent"
        )
    server.require_shell(worker.target)
    if worker.turn:
        if worker.agent == "cursor":
            check_cursor()
        core.verify_session(worker, strict=True)
    worker.mode = mode
    if mode == "interactive":
        visible.prepare(worker)
        worker.binary = server.binary
        worker.delivery = "unsent"
        worker.prompt_sent = False
        worker.event_offset = worker.baseline = worker.work_seq = 0
        worker.closeout_count = 0
        worker.closeout_token = None
        worker.exit_code = worker.turn_pid = worker.turn_error = None
        worker.pending_prompt = text + core.result_instructions(worker.result_path)
        worker.turn += 1
        server.call("pane.focus", pane_id=worker.target.pane)
    else:
        worker.pending_prompt = None
        text = core.prepare_turn(worker, text, limit, closeout)
    worker.runner = worker.runner_birth = worker.child_birth = 0
    worker.block_id = worker.target.pane
    if worker.agent == "agy":
        text = json.dumps({"event": "user", "message": {"content": text}}) + "\n"
    if mode == "headless":
        with (directory / "stdin").open("x") as prompt:
            prompt.write(text)
    save(directory, worker)
    server.launch(
        worker.target,
        [
            sys.executable,
            str(Path(__file__).resolve()),
            "_turn",
            str(directory),
            str(worker.turn),
        ],
    )
    out = core.submission(worker, directory)
    if mode == "interactive":
        out.update(visible.deliver(server, directory, worker, ready))
    return out


def observe(
    server: Preview, directory: Path, worker: Worker, *, include_result: bool = False
) -> tuple[dict, dict | None]:
    info = None if worker.finished else server.inspect(worker.target)
    state = core.BlockState(closed=info is None)
    if info:
        group = info["foreground_process_group_id"]
        if group == worker.target.shell and worker.runner and worker.exit_code is None:
            latest = load(directory)
            if latest.turn == worker.turn and latest.exit_code is not None:
                worker = latest
            else:
                state.exited = True
        elif group != worker.target.shell:
            if worker.runner and group != worker.runner:
                raise core.HubError("unexpected foreground process")
            if worker.exit_code is not None:
                return {
                    "state": "working",
                    "label": worker.label,
                    "turn": worker.turn,
                }, info
            if info.get("agent_status") == "blocked":
                state.state = "blocked"
    validation = None
    if worker.exit_code == 0 and not worker.turn_error:
        validation = core.validate_result(worker)
    facts = core.turn_facts(
        worker, state, directory / f"turn-{worker.turn}.log", validation
    )
    if include_result and validation:
        result, errors = validation
        facts.update(
            result_valid=result is not None, result=result, result_errors=errors
        )
    return facts, info


def wait(server: Preview, directory: Path, timeout: float, poll: float) -> dict:
    deadline = time.monotonic() + min(timeout, core.DEFAULT_WAIT_SECONDS)
    while True:
        facts, _ = observe(server, directory, load(directory))
        if facts["state"] != "working":
            return facts
        left = deadline - time.monotonic()
        if left <= 0:
            return {**facts, "timed_out": True, "next": "wait"}
        time.sleep(min(max(0.05, poll), left))


def sample(directory: Path, worker: Worker, cpu: dict[str, float], now: float) -> dict:
    path = directory / f"turn-{worker.turn}.sample"
    previous = json.loads(path.read_text()) if path.exists() else {}
    log = directory / f"turn-{worker.turn}.log"
    size = log.stat().st_size
    mtime = core.newest_mtime(Path(worker.cwd), root())
    old = previous.get("cpu", {})
    delta = sum(max(0, v - old.get(k, 0)) for k, v in cpu.items())
    progress = (
        cpu.keys() != old.keys()
        or delta >= core.ACTIVE_CPU_SECONDS
        or size != previous.get("size")
        or mtime != previous.get("mtime")
    )
    quiet = previous.get("quiet", 0)
    if progress or now - previous["at"] >= SAMPLE_SECONDS:
        quiet = 0 if progress else quiet + 1
        path.write_text(
            json.dumps(dict(at=now, cpu=cpu, size=size, mtime=mtime, quiet=quiet))
        )
    return dict(
        verdict="active" if progress else "quiet",
        cpu_delta_seconds=round(delta, 3),
        newest_mtime=mtime,
        log_bytes=size,
        no_progress_checks=quiet,
        suspected_stall=quiet >= 3,
    )


def check(server: Preview, directory: Path, worker: Worker) -> dict:
    interactive = worker.mode == "interactive"
    if interactive:
        facts = visible.inspect(server, directory, worker)
        verdict = {"idle": "quiet", "working": "active"}.get(
            facts["state"], facts["state"]
        )
    else:
        facts, info = observe(server, directory, worker)
        verdict = "quiet" if info else "exited"
    running = facts["state"] == "working"
    cpu = {}
    if running and worker.turn_pid:
        table = core.proc_table()
        child = table.get(worker.turn_pid)
        if child and child[2] == worker.child_birth and child[0] == worker.runner:
            cpu = core.tree_facts(worker.turn_pid, table)
    if facts["state"] in ("blocked", "exited"):
        verdict = facts["state"]
    if not running:
        (directory / f"turn-{worker.turn}.sample").unlink(missing_ok=True)
    facts.update(
        alive=bool(worker.turn_pid and facts["state"] != "exited")
        if interactive
        else bool(cpu),
        descendants=max(0, len(cpu) - 1),
        cpu_seconds=round(sum(cpu.values()), 3),
        verdict=verdict,
        suspected_stall=False,
        closeout_count=worker.closeout_count,
    )
    if cpu:
        facts.update(sample(directory, worker, cpu, time.time()))
    return facts


def finish(
    server: Preview, directory: Path, worker: Worker, args: argparse.Namespace
) -> dict:
    facts, info = observe(server, directory, worker, include_result=True)
    forced = args.force and not worker.finished
    if (
        forced
        and info
        and info["foreground_process_group_id"] == worker.target.shell
        and facts["state"] in ("working", "blocked")
    ):
        # Launch was never confirmed. Close the owned shell without sending input.
        facts.update(state="exited", exit_code=None)
    if (
        forced
        and info
        and worker.exit_code is None
        and facts["state"] in ("working", "blocked")
    ):
        if not worker.runner or not worker.prompt_sent:
            raise core.HubError("no confirmed runner to interrupt")
        server.interrupt(worker.target, worker.runner, worker.runner_birth)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            time.sleep(0.1)
            worker = load(directory)
            facts, info = observe(server, directory, worker, include_result=True)
            if facts["state"] not in ("working", "blocked"):
                break
        else:
            raise core.HubError("cannot confirm stop; pane left open")
    out = (
        dict(
            label=worker.label,
            result_path=worker.result_path,
            closed=not info,
            result_valid=False,
            result=None,
            result_errors=[],
        )
        | facts
    )
    if facts["state"] in ("working", "blocked"):
        return out
    worker = load(directory)
    if forced:
        out.update(forced=True, survivors=list(worker.survivors))
    if error := cleanup_error(worker):
        return out | error
    out["diff"] = core.diff_report(worker, out["result"], RESULT_DIR)
    if not out["result_valid"] and info and not forced:
        screen = directory / "screen.txt"
        screen.write_text(server.screen(worker.target))
        out["screen_capture"] = str(screen)
    if not args.keep and not worker.finished:
        if info:
            server.close(worker.target, force=forced)
        worker.finished = out["closed"] = True
        save(directory, worker)
    return out


def dispatch(args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "ls":
        fields = "label agent session cwd finished prompt_sent block_id mode closeout_count".split()
        return {
            "workers": [
                {key: getattr(w, key) for key in fields}
                for w in (load(p.parent) for p in sorted(root().glob("*/worker.json")))
            ]
        }
    server = Preview(args.herdr_bin, endpoint(args.socket, args.session))
    if args.command == "submit" and not args.resume:
        return submit(server, args)
    directory = directory_for(args.label)
    if args.command == "wait":
        worker = load(directory)
        if worker.mode == "interactive":
            return visible.wait(server, directory, worker, args.timeout, args.poll)
        return wait(server, directory, args.timeout, args.poll)
    with (directory / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        worker = load(directory)
        if args.command == "continue":
            return start(
                server,
                directory,
                worker,
                args.prompt_file.read_text(),
                args.limit,
                mode=args.mode,
                ready=args.ready_timeout,
            )
        if args.command == "submit":
            return visible.deliver(server, directory, worker, args.ready_timeout)
        if args.command == "check":
            return check(server, directory, worker)
        if worker.mode == "interactive":
            if args.command == "finish":
                return visible.finish(server, directory, worker, args)
            return visible.closeout(server, directory, worker, args)
        if args.command == "finish":
            if args.stop:
                raise core.HubError("--keep --stop requires a visible worker")
            return finish(server, directory, worker, args)
        facts, _ = observe(server, directory, worker)

        def ask() -> dict:
            start(
                server, directory, worker, core.CLOSEOUT_QUESTION, None, closeout=True
            )
            return wait(server, directory, args.timeout, args.poll)

        return core.closeout(worker, facts, ask)


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="upagenthub", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("ls")
    for name in ("submit", "wait", "check", "continue", "closeout", "finish"):
        cmd = commands.add_parser(name)
        cmd.add_argument("--herdr-bin", default=os.getenv("UPAGENTHUB_HERDR_BIN"))
        target = cmd.add_mutually_exclusive_group()
        target.add_argument("--socket")
        target.add_argument("--session")
        if name == "submit":
            labels = cmd.add_mutually_exclusive_group(required=True)
            labels.add_argument("--label")
            labels.add_argument("--continue", dest="resume")
            cmd.add_argument("--pane", default=os.getenv("UPAGENTHUB_PANE", ""))
            cmd.add_argument(
                "--agent",
                choices=("claude", "codex", "pi", "cursor", "agy"),
            )
            cmd.add_argument(
                "--enable-agy",
                action="store_true",
                help="opt in to untested Antigravity",
            )
            cmd.add_argument("--result")
            cmd.add_argument("--cwd", type=Path)
            cmd.add_argument("agent_args", nargs=argparse.REMAINDER)
        else:
            cmd.add_argument("label")
        if name in ("submit", "continue"):
            cmd.add_argument("--limit", type=core.turn_limit)
            cmd.add_argument(
                "--mode", choices=("headless", "interactive"), default="headless"
            )
            cmd.add_argument("--ready-timeout", type=core.wait_timeout, default=15)
            cmd.add_argument("--prompt-file", type=Path, required=name == "continue")
        if name in ("wait", "closeout"):
            cmd.add_argument(
                "--timeout", type=core.wait_timeout, default=core.DEFAULT_WAIT_SECONDS
            )
            cmd.add_argument("--poll", type=core.interval, default=2.0)
        if name == "finish":
            flags = cmd.add_mutually_exclusive_group()
            flags.add_argument("--keep", action="store_true")
            flags.add_argument("--force", action="store_true")
            cmd.add_argument(
                "--stop",
                action="store_true",
                help="stop a quiet visible agent but keep its shell",
            )
    if len(argv) >= 2 and argv[0] == "submit" and not argv[1].startswith("-"):
        argv = ["submit", "--label", *argv[1:]]
    args = parser.parse_args(argv)
    if args.command == "submit":
        if args.resume:
            if any(
                (
                    args.agent,
                    args.cwd,
                    args.prompt_file,
                    args.result,
                    args.limit,
                    args.agent_args,
                )
            ):
                parser.error("--continue only delivers the original unsent task")
            args.label = args.resume
        elif not all((args.agent, args.cwd, args.prompt_file)):
            parser.error("submit requires --agent, --cwd and --prompt-file")
    if args.command == "finish" and args.stop and not args.keep:
        parser.error("--stop requires --keep")
    if args.command != "ls" and not (args.socket or args.session):
        args.socket = os.getenv("UPAGENTHUB_SOCKET")
        args.session = os.getenv("UPAGENTHUB_SESSION")
    return args


def main(argv: list[str]) -> int:
    os.umask(0o077)
    if argv[:1] == ["_turn"]:
        return run(Path(argv[1]), int(argv[2]))
    args = parse(argv)
    try:
        payload = dispatch(args)
    except (
        core.HubError,
        OSError,
        ValueError,
        KeyError,
        subprocess.TimeoutExpired,
    ) as error:
        payload = {"error": str(error), "state": "unknown"}
    print(json.dumps(payload))
    return int("error" in payload)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
