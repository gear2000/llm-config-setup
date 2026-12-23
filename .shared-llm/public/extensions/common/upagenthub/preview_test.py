from __future__ import annotations

import io
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from preview import VERSION, HubError, Preview, Target, birth, endpoint


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "HERDR_ENV",
        "HERDR_PANE_ID",
        "HERDR_SOCKET_PATH",
        "HERDR_SESSION",
        "UPAGENTHUB_SESSION",
    ):
        monkeypatch.delenv(name, raising=False)


def test_pi_leaves_footer_below_shell_prompt(pane: tuple[Preview, Target]) -> None:
    server, target = pane
    with (
        patch.object(
            server,
            "inspect",
            return_value={"foreground_process_group_id": target.shell},
        ),
        patch.object(
            server, "screen", return_value=f"$\n─────\n{target.cwd} (main)\n↑1 ↓2"
        ) as screen,
    ):
        server.require_shell(target)
        screen.return_value = f"$ pending\n─────\n{target.cwd} (main)\n↑1 ↓2"
        with pytest.raises(HubError):
            server.require_shell(target)


def test_preview_status_event_spelling(pane: tuple[Preview, Target]) -> None:
    server, target = pane
    stream = io.BytesIO(
        b'{"event":"pane.agent_status_changed","data":{"pane_id":"w1:p1","agent_status":"working"}}\n'
    )

    @contextmanager
    def request(method: str, params: dict, timeout: float):
        yield Mock(), stream, {"type": "subscription_started"}

    with (
        patch.object(server, "request", request),
        patch.object(server, "inspect", return_value={"pane_id": target.pane}),
    ):
        events = server.events(target, 1)
        next(events)
        assert next(events)["event"] == "pane_agent_status_changed"
        events.close()


def test_no_implicit_target(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERDR_SOCKET_PATH", "/inherited")
    monkeypatch.setenv("HERDR_SESSION", "unrelated")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/config")
    for name in (None, "", "default", "..", "../b", "a" * 65):
        with pytest.raises(HubError, match="--session"):
            endpoint(name)
    assert endpoint("lab.1") == "/config/herdr/sessions/lab.1/herdr.sock"


def test_caller_server_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/config")
    with pytest.raises(HubError, match="HERDR_SOCKET_PATH"):
        endpoint(None)
    monkeypatch.setenv("HERDR_SESSION", "caller")
    assert endpoint(None) == "/config/herdr/sessions/caller/herdr.sock"
    monkeypatch.setenv("HERDR_SOCKET_PATH", "/caller.sock")
    assert endpoint(None) == "/caller.sock"
    with pytest.raises(HubError, match="omit --session"):
        endpoint("other")
    monkeypatch.setenv("HERDR_SOCKET_PATH", "relative")
    with pytest.raises(HubError, match="absolute"):
        endpoint(None)


@pytest.mark.parametrize(
    "version,protocol",
    [
        ("0.9.5", 22),
        ("0.9.5-preview.2026-12-04-47171967debc", 22),
        ("unknown", 22),
        (VERSION, 21),
    ],
)
def test_reject_unsupported_ping(version: str, protocol: int) -> None:
    with patch.object(
        Preview,
        "call",
        return_value=dict(type="pong", version=version, protocol=protocol),
    ) as rpc:
        with pytest.raises(HubError, match=f"{VERSION} or newer"):
            Preview(sys.executable, "/test")
        rpc.assert_called_once_with("ping")


@pytest.mark.parametrize(
    "version", [VERSION, "0.9.5-preview.2026-12-06-123456789abc", "0.10.0"]
)
def test_path_binary_and_override(
    version: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(HubError, match="UPAGENTHUB_HERDR_BIN"):
        Preview(None, "/test")
    binary = tmp_path / "herdr"
    binary.symlink_to(sys.executable)
    with patch.object(
        Preview, "call", return_value=dict(type="pong", version=version, protocol=22)
    ):
        assert Preview(None, "/test").binary == str(binary)
        assert Preview(sys.executable, "/test").binary == sys.executable


@pytest.fixture
def pane() -> tuple[Preview, Target]:
    server = Preview.__new__(Preview)
    server.path = "/test"
    server.peer = (1, 2)
    target = Target(
        "/test",
        1,
        2,
        "terminal",
        "w1:p1",
        os.getpid(),
        birth(os.getpid()),
        os.getcwd(),
        "$",
    )
    return server, target


@pytest.mark.parametrize(
    "attr", ["socket", "terminal", "server_birth", "shell_birth", "cwd"]
)
def test_wrong_target_refuses_mutation(pane: tuple[Preview, Target], attr: str) -> None:
    server, target = pane
    snapshot = {"panes": [dict(pane_id=target.pane, terminal_id=target.terminal)]}
    setattr(target, attr, "wrong")
    with patch.object(
        server,
        "call",
        return_value={"snapshot": snapshot, "process_info": {"shell_pid": os.getpid()}},
    ) as rpc:
        with pytest.raises(HubError):
            server.launch(target, ["false"])
        with pytest.raises(HubError):
            server.close(target)
        with pytest.raises(HubError):
            server.close(target, force=True)
        assert all(
            c.args[0] in ("session.snapshot", "pane.process_info")
            for c in rpc.call_args_list
        )


@pytest.mark.parametrize("takeover", ["focus", "draft"])
def test_bootstrap_rechecks_ownership_and_input_before_exec(
    pane: tuple[Preview, Target], takeover: str
) -> None:
    server, target = pane
    split = dict(pane_id=target.pane, terminal_id=target.terminal)
    info = dict(shell_pid=target.shell, foreground_process_group_id=target.shell)
    reads = 0
    closed = []

    def rpc(method: str, **params: object) -> dict:
        nonlocal reads
        if method == "workspace.create":
            assert params["focus"] is False
            return {"root_pane": split}
        if method == "session.snapshot":
            return {"snapshot": {"panes": [split]}}
        if method == "pane.process_info":
            return {
                "process_info": info | {"focused": takeover == "focus" and reads > 0}
            }
        if method == "pane.read":
            reads += 1
            text = "repo λ draft" if takeover == "draft" and reads >= 3 else "repo λ"
            return {"read": {"text": text}}
        assert method == "pane.close", "must not send input after takeover"
        closed.append(params["pane_id"])
        return {}

    with (
        patch.object(server, "call", side_effect=rpc),
        pytest.raises(HubError, match="taken over|not empty"),
    ):
        server.create(target.cwd)
    assert closed == [target.pane]


def test_rollback_never_closes_a_replacement_terminal(
    pane: tuple[Preview, Target],
) -> None:
    server, target = pane
    snapshot = {"panes": [dict(pane_id=target.pane, terminal_id="replacement")]}
    with patch.object(server, "call", return_value={"snapshot": snapshot}) as rpc:
        server.discard_worker(target.terminal)
        rpc.assert_called_once_with("session.snapshot")


def test_no_caller_cleanup(
    pane: tuple[Preview, Target], monkeypatch: pytest.MonkeyPatch
) -> None:
    server, target = pane
    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv("HERDR_PANE_ID", target.pane)
    caller = dict(pane_id=target.pane, terminal_id=target.terminal)
    with patch.object(
        server,
        "call",
        return_value={"root_pane": caller, "snapshot": {"panes": [caller]}},
    ) as rpc:
        with pytest.raises(HubError, match="caller"):
            server.create(target.cwd)
        with pytest.raises(HubError, match="caller"):
            server.discard_worker(target.terminal)
        assert [c.args[0] for c in rpc.call_args_list] == [
            "workspace.create",
            "session.snapshot",
        ]


def test_force_never_closes_over_another_foreground_job(
    pane: tuple[Preview, Target],
) -> None:
    server, target = pane
    with (
        patch.object(
            server,
            "inspect",
            return_value={"foreground_process_group_id": target.shell + 1},
        ),
        patch.object(server, "call") as rpc,
    ):
        with pytest.raises(HubError, match="foreground"):
            server.close(target, force=True)
        rpc.assert_not_called()


def test_subscription_gap_restarts_before_snapshot(
    pane: tuple[Preview, Target],
) -> None:
    server, target = pane
    replies = iter(
        [
            b"",
            b'{"event":"events_lost"}\n',
            b'{"event":"pane_closed","data":{"pane_id":"other"}}\n{"event":"pane_closed","data":{"pane_id":"w1:p1"}}\n',
        ]
    )

    @contextmanager
    def request(method: str, params: dict, timeout: float):
        assert method == "events.subscribe" and 0 < timeout <= 1
        yield Mock(), io.BytesIO(next(replies)), {"type": "subscription_started"}

    with (
        patch.object(server, "request", request),
        patch.object(server, "inspect", return_value={"pane_id": target.pane}),
    ):
        events = server.events(target, 1)
        assert [next(events)["event"] for _ in range(6)] == [
            "snapshot",
            "events_lost",
            "snapshot",
            "events_lost",
            "snapshot",
            "pane_closed",
        ]
        events.close()
