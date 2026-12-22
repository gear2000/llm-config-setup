"""Linux socket adapter for one explicitly selected Herdr preview server."""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import signal
import socket
import struct
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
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


def endpoint(path: str | None, session: str | None) -> str:
    if bool(path) == bool(session):
        raise HubError("select exactly one Herdr --socket or --session")
    if session:
        if (
            not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", session)
            or session == "default"
        ):
            raise HubError("select a named non-default session")
        config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        path = str(config / "herdr/sessions" / session / "herdr.sock")
    if not path or not Path(path).is_absolute():
        raise HubError("Herdr socket must be absolute")
    return path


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
    def __init__(self, binary: str, path: str) -> None:
        if (
            not binary
            or not Path(binary).is_absolute()
            or not os.access(binary, os.X_OK)
        ):
            raise HubError("supply the absolute executable --herdr-bin")
        self.binary = binary
        self.path = path
        self.peer: tuple[int, int] | None = None
        pong = self.call("ping")
        if (pong["type"], pong["version"], pong["protocol"]) != (
            "pong",
            VERSION,
            PROTOCOL,
        ):
            raise HubError(f"expected Herdr {VERSION} protocol {PROTOCOL}, got {pong}")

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

    def create(self, anchor: str, cwd: str) -> Target:
        if not re.fullmatch(r"w[0-9A-Za-z]+:p[0-9A-Za-z]+", anchor):
            raise HubError("supply an explicit --pane wN:pN to split")
        pane = self.call(
            "pane.split",
            target_pane_id=anchor,
            direction="down",
            cwd=cwd,
            env={"HISTFILE": "/dev/null"},
            focus=False,
        )["pane"]
        if pane["pane_id"] == anchor:
            raise HubError("split returned the anchor pane")
        with ExitStack() as rollback:
            rollback.callback(self.discard_split, pane["terminal_id"])
            target = self._bootstrap(pane, cwd)
            rollback.pop_all()
            return target

    def discard_split(self, terminal: str) -> None:
        """Undo a fresh split even if shell discovery failed. Never guess by pane ID."""
        panes = self.call("session.snapshot")["snapshot"]["panes"]
        matches = [p for p in panes if p["terminal_id"] == terminal]
        if not terminal or len(matches) > 1:
            raise HubError("cannot identify split terminal for cleanup")
        if matches:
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
        # pane.split has no argv option. Replace the initial shell in place so
        # its PID, process group, cwd and provider environment stay pinned.
        marker = f"hub-{secrets.token_hex(4)}$"
        deadline = time.monotonic() + 5
        # Accept any nonempty prompt only on this new, unfocused split. Require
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
