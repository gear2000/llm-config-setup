from __future__ import annotations

import json
import os
import pty
import termios
import tty
from pathlib import Path
from unittest.mock import Mock

import pytest

import upagenthub as hub
import visible
from preview import Target, birth
from runner import Worker


@pytest.fixture
def worker(tmp_path: Path) -> Worker:
    cwd = str(tmp_path)
    target = Target("/socket", 1, 2, "terminal", "w1:p2", 3, 4, cwd, "$")
    return Worker(
        tmp_path.name,
        "lab",
        target.pane,
        "claude",
        cwd,
        str(tmp_path / "result.json"),
        0,
        0,
        None,
        mode="interactive",
        turn=2,
        target=target,
        session_id="abc",
    )


def test_interactive_start_and_delivery_do_not_focus(
    worker: Worker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker.turn = 0
    worker.mode = "headless"
    server = Mock(binary="/bin/herdr")
    (tmp_path / "turn-1.log").write_text("ready\n")
    idle = dict(state="idle", seq=1)
    monkeypatch.setattr(visible, "inspect", lambda *args: idle)
    monkeypatch.setattr(visible, "send", Mock(return_value=idle))
    hub.start(server, tmp_path, worker, "hello", None, mode="interactive")
    visible.send.assert_called_once()
    server.call.assert_not_called()


def test_wait_rereads_after_bounded_agent_wait(
    worker: Worker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = Mock()
    states = iter([dict(state="working", agent_status="working"), dict(state="idle")])
    monkeypatch.setattr(visible, "inspect", lambda *args: next(states))
    assert visible.wait(server, tmp_path, worker, 2, 0.1)["state"] == "idle"
    server.wait_agent.assert_called_once_with(worker.target, 0.1)


def test_preflight_failure_leaves_an_unsent_closable_shell(
    worker: Worker, tmp_path: Path
) -> None:
    server = Mock()
    server.inspect.return_value = {"foreground_process_group_id": worker.target.shell}
    (tmp_path / "turn-2.log").write_text("launch failed\n")
    facts = visible.inspect(server, tmp_path, worker)
    assert facts["state"] == "exited" and facts["prompt_sent"] is False
    assert facts["exit_code"] is None
    out = visible.finish(server, tmp_path, worker, hub.parse(["finish", worker.label]))
    assert out["closed"] and not out["result_valid"]
    server.interrupt.assert_not_called()


def test_lost_pane_does_not_hide_a_live_child(worker: Worker, tmp_path: Path) -> None:
    server = Mock()
    server.inspect.return_value = None
    worker.turn_pid = os.getpid()
    worker.child_birth = birth(worker.turn_pid)
    out = visible.finish(
        server, tmp_path, worker, hub.parse(["finish", worker.label, "--force"])
    )
    assert out["survivors"] == [worker.turn_pid] and not out["closed"]
    assert not worker.finished and not out["result_valid"]
    server.interrupt.assert_not_called()


def test_visible_check_samples_only_working_turns(
    worker: Worker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facts = {"state": "working"}
    monkeypatch.setattr(visible, "inspect", lambda *args: facts.copy())
    worker.turn_pid, worker.child_birth, worker.runner = 42, 7, 40
    monkeypatch.setattr(hub.core, "proc_table", lambda: {42: (40, 0.0, 7)})
    monkeypatch.setattr(hub.core, "tree_facts", lambda *args: {"42": 0.0})
    monkeypatch.setattr(hub.core, "newest_mtime", lambda *args: 1.0)
    clock = Mock(side_effect=[1, 12, 23, 34])
    monkeypatch.setattr(hub, "time", Mock(time=clock))
    (tmp_path / "turn-2.log").touch()
    for stall in (False, False, False, True):
        assert hub.check(Mock(), tmp_path, worker)["suspected_stall"] is stall
    facts["state"] = "blocked"
    out = hub.check(Mock(), tmp_path, worker)
    assert out["verdict"] == "blocked" and not out["suspected_stall"]


def test_do_not_send_into_a_multiline_draft() -> None:
    assert not visible.empty_input("claude", "────\n❯\n  human input\n────")
    assert not visible.empty_input("cursor", "│ ❯     │\n│ draft │\n╰─────╯")


def test_no_closeout_without_full_status_history(worker: Worker) -> None:
    worker.closeout_token = "answer"
    worker.work_seq = 4
    for events in ([], ["idle"], ["working"], ["working", "unknown", "idle"]):
        assert not visible.valid_window(worker, events, 5)


def test_interrupted_delivery_is_not_replayed(tmp_path: Path, worker: Worker) -> None:
    server = Mock()
    server.call.side_effect = ConnectionError("missing ack")
    (tmp_path / "turn-2.log").write_text("ready\n")
    facts = visible.send(server, tmp_path, worker, "question", 1)
    saved = hub.load(tmp_path)
    assert facts["prompt_sent"] is None and saved.delivery == "unknown"
    with pytest.raises(hub.core.HubError):
        visible.deliver(server, tmp_path, saved, 0.1)
    assert server.call.call_count == 1


def test_gap_before_send_holds_delivery(tmp_path: Path, worker: Worker) -> None:
    server = Mock()
    (tmp_path / "turn-2.log").write_text("ready\ngap\n")
    with pytest.raises(hub.core.HubError, match="subscription"):
        visible.send(server, tmp_path, worker, "question", 1)
    server.call.assert_not_called()


def test_interactive_cap_and_fresh_tokens(
    worker: Worker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker.delivery = "sent"
    worker.prompt_sent = True
    idle = dict(state="idle", seq=3, window_valid=False)
    monkeypatch.setattr(visible, "inspect", lambda *args: idle)
    monkeypatch.setattr(visible, "wait", lambda *args: idle)
    monkeypatch.setattr(hub.core, "verify_session", lambda *args, **kw: None)
    tokens = []

    def sent(server, directory, w, text, seq):
        assert w.closeout_token in text
        tokens.append(w.closeout_token)
        return idle

    monkeypatch.setattr(visible, "send", sent)
    args = hub.parse(["closeout", "worker"])
    for count in (1, 2, 3, 3):
        facts = visible.closeout(Mock(), tmp_path, worker, args)
        assert worker.closeout_count == count
        assert (facts["closeout"] == "unresponsive") == (count == 3)
    assert len(set(tokens)) == 3


def test_stale_idle_and_cancelled_dialog_do_not_complete(worker: Worker) -> None:
    worker.baseline = 10
    worker.delivery = "sent"
    for seq in [10, 11]:
        assert visible.classify(worker, "idle", seq, ["blocked", "idle"]) == "working"
    assert visible.classify(worker, "done", 12, ["working", "idle"]) == "idle"
    assert visible.classify(worker, "blocked", 12, ["working"]) == "blocked"


@pytest.mark.parametrize(
    "screen",
    [
        "Do you trust this folder?\n❯ 1. Yes",
        "Allow this command?\n❯ Yes",
        "❯ my half-typed text",
    ],
)
def test_trust_and_human_drafts_are_not_ready(screen: str) -> None:
    assert not visible.empty_input("claude", screen)


@pytest.mark.parametrize("delivery", ["sending", "sent", "unknown"])
def test_never_send_twice(tmp_path: Path, worker: Worker, delivery: str) -> None:
    server = Mock()
    worker.delivery = delivery
    with pytest.raises(hub.core.HubError, match="unsent"):
        visible.deliver(server, tmp_path, worker, 1)
    server.call.assert_not_called()


@pytest.mark.parametrize(
    "events",
    [
        ["working", "idle", "gap"],
        ["working", "blocked", "idle"],
        ["working", "idle", "working", "idle"],
    ],
)
def test_gap_question_or_human_turn_invalidates_answer(
    worker: Worker, events: list[str]
) -> None:
    worker.closeout_token = "current"
    worker.baseline = 10
    worker.work_seq = 11
    assert not visible.valid_window(worker, events, 12)
    assert not visible.valid_window(worker, ["working", "idle"], 14)
    assert visible.valid_window(worker, ["working", "idle"], 12)


def test_pi_restart_keeps_original_file_and_refuses_changed_header(
    tmp_path: Path, worker: Worker
) -> None:
    worker.agent = "pi"
    history = tmp_path / "original.jsonl"
    worker.session_file = str(history)
    assert visible.command(worker)[:3] == ["pi", "--session", str(history)]
    history.write_text(
        json.dumps(dict(type="session", id="def")) + '\n{"type":"message"}\n'
    )
    with pytest.raises(hub.core.HubError, match="mismatched"):
        hub.core.verify_session(worker, strict=True)
    assert not visible.identity(worker, {"kind": "path", "value": "/another.jsonl"})


def test_cursor_boxed_editor_and_trust_screen() -> None:
    assert visible.empty_input("cursor", "  │ ❯       │\n  ╰─────╯")
    assert not visible.empty_input("cursor", "  │ ❯ draft │\n  ╰─────╯")
    assert not visible.empty_input(
        "cursor", "Do you trust the contents of this directory?\n  │ ❯       │"
    )


def test_codex_placeholder_is_not_a_draft_or_review_dialog() -> None:
    assert visible.empty_input("codex", "────\n› Ask Codex to do anything\n────")
    assert not visible.empty_input(
        "codex", "────\n› Ask Codex to do anything else\n────"
    )
    assert not visible.empty_input("codex", "Hooks need review\n› 1. Review hooks")


def test_cursor_explicit_edit_authority_survives_handoff(worker: Worker) -> None:
    worker.agent = "cursor"
    worker.agent_args = [
        "--permission-mode",
        "acceptEdits",
        "--allow",
        "Bash(sh test.sh)",
    ]
    hub.core.check_options(worker)
    assert hub.core.turn_command(worker)[8:12] == worker.agent_args
    assert visible.command(worker)[3:] == worker.agent_args
    worker.agent_args = ["--allow", "Write", "--allow", "Edit"]
    hub.core.check_options(worker)
    assert visible.command(worker)[3:] == worker.agent_args
    worker.agent_args = ["--permission-mode", "bypassPermissions"]
    with pytest.raises(hub.core.HubError):
        hub.core.check_options(worker)


def test_closeout_requests_bare_paths() -> None:
    assert "bare paths" in visible.QUESTION


def test_tui_raw_mode_and_mouse_reports_are_reset_before_shell_return() -> None:
    master, slave = pty.openpty()
    try:
        initial = termios.tcgetattr(slave)
        tty.setraw(slave)
        visible.restore_terminal(slave, initial)
        assert termios.tcgetattr(slave) == initial
        assert b"\x1bc" in os.read(master, 256)
    finally:
        os.close(master)
        os.close(slave)


def test_visible_resume_preserves_permission_and_model(worker: Worker) -> None:
    worker.agent_args = ["--model", "model"]
    for agent, prefix in [
        ("claude", ["claude", "--resume", "abc"]),
        ("codex", ["codex", "resume", "abc"]),
        ("cursor", ["cursor-agent", "--resume", "abc"]),
    ]:
        worker.agent = agent
        assert visible.command(worker) == [
            *prefix,
            *hub.core.BYPASS.get(agent, []),
            *worker.agent_args,
        ]
