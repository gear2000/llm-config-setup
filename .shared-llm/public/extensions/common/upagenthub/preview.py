"""Linux socket adapter for one explicitly selected Herdr preview server."""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import struct
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, BinaryIO

from hubcore import HubError

VERSION = "0.9.5-preview.2026-12-05-47171967debc"
PROTOCOL = 22


def birth(pid: int, *, waitable: bool = False) -> int:
    stat = Path(f"/proc/{pid}/stat").read_bytes()
    fields = stat[stat.rindex(b")") + 2 :].split()
    if fields[0] == b"Z" and not waitable:
        raise ProcessLookupError(f"process {pid} exited")
    return int(fields[19])


def endpoint(session: str | None) -> str:
    """Use Herdr's pane routing, never a guessed default or a focused pane."""
    if os.getenv("HERDR_ENV") == "1":
        if session is not None:
            raise HubError("inside Herdr use the caller's server, omit --session")
        path = os.getenv("HERDR_SOCKET_PATH")
        if path:
            if not Path(path).is_absolute():
                raise HubError("HERDR_SOCKET_PATH must be absolute")
            return path
        session = os.getenv("HERDR_SESSION")
        if not session:
            raise HubError("inside Herdr need HERDR_SOCKET_PATH or HERDR_SESSION")
    if (
        not session
        or session in {"default", ".", ".."}
        or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", session)
    ):
        raise HubError(
            "select a named non-default Herdr session with --session or UPAGENTHUB_SESSION"
        )
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    if not config.is_absolute():
        raise HubError("Herdr config root must be absolute")
    return str(config / "herdr/sessions" / session / "herdr.sock")


def supported(version: str) -> bool:
    if version == VERSION:
        return True
    match = re.fullmatch(
        r"(\d+)\.(\d+)\.(\d+)(?:-preview\.(\d{4}-\d{2}-\d{2})-[0-9a-f]{12})?", version
    )
    if not match:
        return False
    release, minimum = VERSION.split("-preview.")
    base = tuple(map(int, match.groups()[:3]))
    floor = tuple(map(int, release.split(".")))
    if not match[4]:
        # The unqualified release with this base version predates the preview.
        return base > floor
    # Hashes don't order builds on the same day. Require a later date.
    try:
        return base >= floor and date.fromisoformat(match[4]) > date.fromisoformat(
            minimum[:10]
        )
    except ValueError:
        return False


def require_other_pane(pane: str) -> None:
    if os.getenv("HERDR_ENV") == "1" and pane == os.getenv("HERDR_PANE_ID"):
        raise HubError("refusing to operate on the caller pane")


@dataclass
class Target:
    socket: str
    server: int
    server_birth: int
    terminal: str
    pane: str
    shell: int
    shell_birth: int
    cwd: str
    prompt: str


def receive(stream: BinaryIO) -> dict[str, Any]:
    line = stream.readline()
    if not line:
        raise ConnectionError("Herdr disconnected")
    return json.loads(line)


class Preview:
    def __init__(self, binary: str | None, path: str) -> None:
        executable = shutil.which(binary if binary is not None else "herdr")
        if not executable or not Path(executable).is_absolute():
            raise HubError(
                f"need Herdr {VERSION} or newer on PATH or set UPAGENTHUB_HERDR_BIN to its absolute path"
            )
        self.binary = executable
        self.path = path
        self.peer: tuple[int, int] | None = None
        pong = self.call("ping")
        protocol = pong.get("protocol")
        if (
            pong.get("type") != "pong"
            or not supported(str(pong.get("version")))
            or not isinstance(protocol, int)
            or protocol < PROTOCOL
        ):
            raise HubError(
                f"need Herdr {VERSION} or newer (protocol >= {PROTOCOL}); server ping returned {pong}"
            )

    @contextmanager
    def request(
        self, method: str, params: dict[str, Any], timeout: float
    ) -> Iterator[tuple[socket.socket, BinaryIO, dict]]:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(timeout)
            sock.connect(self.path)
            pid, uid, _ = struct.unpack(
                "3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )
            if uid != os.getuid() or not os.path.samefile(
                self.binary, f"/proc/{pid}/exe"
            ):
                raise HubError("wrong Herdr executable or owner")
            identity = pid, birth(pid)
            if self.peer is not None and self.peer != identity:
                raise HubError("Herdr server changed")
            self.peer = identity
            body = {"id": "hub", "method": method, "params": params}
            sock.sendall(json.dumps(body).encode() + b"\n")
            with sock.makefile("rb") as stream:
                reply = receive(stream)
                if (
                    method == "agent.wait"
                    and reply.get("id") == "hub"
                    and reply.get("error", {}).get("code") == "timeout"
                ):
                    yield sock, stream, {"type": "timeout"}
                    return
                if reply.get("id") != "hub" or "result" not in reply:
                    raise HubError(
                        f"{method}: {reply.get('error', 'unexpected response')}"
                    )
                yield sock, stream, reply["result"]

    def call(self, method: str, *, timeout: float = 3, **params: Any) -> dict:
        with self.request(method, params, timeout) as (_, _, result):
            return result

    def create(self, cwd: str) -> Target:
        # Splitting even with focus=False resizes the caller's terminal.
        pane = self.call(
            "workspace.create",
            cwd=cwd,
            env={"HISTFILE": "/dev/null"},
            focus=False,
        )["root_pane"]
        require_other_pane(pane["pane_id"])
        with ExitStack() as rollback:
            rollback.callback(self.discard_worker, pane["terminal_id"])
            target = self._bootstrap(pane, cwd)
            rollback.pop_all()
            return target

    def discard_worker(self, terminal: str) -> None:
        """Undo creation even if shell discovery failed. Never guess by pane ID."""
        panes = self.call("session.snapshot")["snapshot"]["panes"]
        matches = [p for p in panes if p["terminal_id"] == terminal]
        if not terminal or len(matches) > 1:
            raise HubError("cannot identify worker terminal for cleanup")
        if matches:
            require_other_pane(matches[0]["pane_id"])
            self.call("pane.close", pane_id=matches[0]["pane_id"])

    def _bootstrap(self, pane: dict, cwd: str) -> Target:
        pane_id = pane["pane_id"]
        pid = self.process(pane_id)["shell_pid"]
        assert self.peer is not None
        target = Target(
            self.path,
            *self.peer,
            pane["terminal_id"],
            pane_id,
            pid,
            birth(pid),
            cwd,
            "",
        )
        # Replace the initial shell in place so
        # its PID, process group, cwd and provider environment stay pinned.
        marker = f"hub-{secrets.token_hex(4)}$"
        deadline = time.monotonic() + 5
        # Accept any nonempty prompt only on this new, unfocused pane. Require
        # two settled foreground samples; launch checks the last line again.
        previous = ""
        while time.monotonic() < deadline:
            info = self.inspect(target)
            if not info or info.get("focused") or info.get("agent"):
                raise HubError("new pane closed or taken over during startup")
            screen = (
                self.screen(target)
                if info["foreground_process_group_id"] == pid
                else ""
            )
            if screen.strip() and screen == previous:
                target.prompt = screen.rstrip().splitlines()[-1]
                break
            previous = screen
            time.sleep(0.2)
        else:
            raise HubError(f"pane {pane_id}: initial shell prompt did not settle")
        self.launch(
            target,
            [
                "exec",
                "/usr/bin/env",
                "-u",
                "PROMPT_COMMAND",
                "HISTFILE=/dev/null",
                f"PS1={marker} ",
                "/bin/bash",
                "--noprofile",
                "--norc",
                "--noediting",
                "-i",
            ],
        )
        target.prompt = marker
        while time.monotonic() < deadline:
            lines = self.screen(target).rstrip().splitlines()
            if lines and lines[-1] == marker:
                self.require_shell(target)
                return target
            time.sleep(0.05)
        raise HubError(f"pane {pane_id}: cannot verify an empty shell prompt")

    def process(self, pane: str) -> dict:
        return self.call("pane.process_info", pane_id=pane)["process_info"]

    def inspect(self, target: Target) -> dict | None:
        if self.path != target.socket or self.peer != (
            target.server,
            target.server_birth,
        ):
            raise HubError("wrong Herdr server for worker")
        snapshot = self.call("session.snapshot")["snapshot"]
        panes = snapshot["panes"]
        matches = [p for p in panes if p["terminal_id"] == target.terminal]
        if not matches and not any(p["pane_id"] == target.pane for p in panes):
            return None
        if len(matches) != 1:
            raise HubError("wrong or ambiguous terminal")
        pane = matches[0]
        info = self.process(pane["pane_id"])
        if (
            info["shell_pid"] != target.shell
            or birth(target.shell) != target.shell_birth
        ):
            raise HubError("wrong shell process")
        if os.readlink(f"/proc/{target.shell}/cwd") != target.cwd:
            raise HubError("shell changed worktree")
        target.pane = pane["pane_id"]  # a move may change the pane ID
        return {**pane, **info}

    def screen(self, target: Target) -> str:
        if not self.inspect(target):
            raise HubError("pane closed")
        return self.call("pane.read", pane_id=target.pane, source="visible")["read"][
            "text"
        ]

    def require_foreground_shell(self, target: Target) -> None:
        info = self.inspect(target)
        require_other_pane(target.pane)
        if not info or info["foreground_process_group_id"] != target.shell:
            raise HubError("owned shell is not in the foreground")

    def require_shell(self, target: Target) -> None:
        self.require_foreground_shell(target)
        lines = self.screen(target).rstrip().splitlines()
        # Pi restores the cursor above its last three footer rows on exit.
        if (
            len(lines) >= 4
            and lines[-3].startswith("────")
            and lines[-2].startswith(target.cwd)
            and lines[-1].startswith("↑")
        ):
            lines = lines[:-3]
        if not lines or not target.prompt or lines[-1] != target.prompt:
            raise HubError("shell input is not empty or prompt changed")

    def launch(self, target: Target, argv: list[str]) -> None:
        command = shlex.join(argv)
        if not command.isprintable():
            raise HubError("unsafe runner path")
        self.require_shell(target)
        self.call("pane.send_input", pane_id=target.pane, text=command, keys=["Enter"])

    def interrupt(self, target: Target, runner: int, started: int) -> None:
        fd = os.pidfd_open(runner)
        try:
            info = self.inspect(target)
            require_other_pane(target.pane)
            if (
                not info
                or info["foreground_process_group_id"] != runner
                or birth(runner) != started
            ):
                raise HubError("wrong foreground runner; not interrupting")
            signal.pidfd_send_signal(fd, signal.SIGINT)
        finally:
            os.close(fd)

    def close(self, target: Target, *, force: bool = False) -> None:
        if force:
            # Discard a draft without sending any keys. Never bypass ownership.
            self.require_foreground_shell(target)
        else:
            self.require_shell(target)
        self.call("pane.close", pane_id=target.pane)

    def wait_agent(self, target: Target, seconds: float) -> dict:
        if not self.inspect(target) or not 0 < seconds <= 100:
            raise HubError("agent wait needs a live pane and a bounded timeout")
        return self.call(
            "agent.wait",
            target=target.pane,
            timeout_ms=max(1, int(seconds * 1000)),
            timeout=seconds + 1,
        )

    def events(self, target: Target, seconds: float) -> Iterator[dict]:
        """A fresh snapshot starts each stream. Never replay across a gap."""
        deadline = time.monotonic() + seconds
        while (remaining := deadline - time.monotonic()) > 0:
            if not self.inspect(target):
                raise HubError("pane closed")
            subscriptions = [
                {"type": "pane.agent_status_changed", "pane_id": target.pane}
            ]
            subscriptions.extend(
                {"type": f"pane.{name}"}
                for name in ("agent_detected", "moved", "exited", "closed")
            )
            try:
                with self.request(
                    "events.subscribe", {"subscriptions": subscriptions}, remaining
                ) as (sock, stream, reply):
                    if reply["type"] != "subscription_started":
                        raise HubError("subscription not acknowledged")
                    yield {"event": "snapshot", "data": self.inspect(target)}
                    while (left := deadline - time.monotonic()) > 0:
                        sock.settimeout(left)
                        event = receive(stream)
                        event["event"] = event["event"].replace(".", "_")
                        if event["event"] == "events_lost":
                            yield event
                            break
                        data = event["data"]
                        if target.pane in (
                            data.get("pane_id"),
                            data.get("previous_pane_id"),
                        ):
                            yield event
                            if event["event"] == "pane_moved":
                                break
            except TimeoutError:
                if time.monotonic() < deadline:
                    raise
                return
            except ConnectionError as error:
                yield {"event": "events_lost", "reason": str(error)}
