# Run one worker in a Herdr preview pane

Use a dedicated trusted worktree and a deadline. Claude skips permissions and Codex bypasses approvals and its sandbox. A worktree is not a security boundary. Do not broaden permissions on retry. Give the worker a UTF-8 task file with test instructions. The hub adds the result contract.

Use the dotfiles-managed `herdr` on `PATH` (override: `UPAGENTHUB_HERDR_BIN`). Server `ping` must report `0.9.5-preview.2026-12-05-47171967debc` or newer, protocol 22 or higher. Inside Herdr, keep the caller's environment and omit `--session`. Outside, require the owner's explicit non-default `UPAGENTHUB_SESSION` or `--session NAME`. Never guess. Stop on a routing, version or ownership error.

The hub creates an unfocused workspace. Do not split, resize, focus or close the caller's pane.

## Start and observe

```bash
~/.shared-llm/generated/extensions/common/upagenthub/upagenthub.py submit <name> --agent <claude|codex|pi|cursor> --cwd <worktree> --prompt-file <task> --limit 1800
~/.shared-llm/generated/extensions/common/upagenthub/upagenthub.py wait <label>
~/.shared-llm/generated/extensions/common/upagenthub/upagenthub.py check <label>
```

Save the full returned `label` including its suffix, `session`, `block_id` (worker pane), `session_id` (native conversation) and `result_path`. Run one command per label at a time. Keep `.upagenthub/` out of commits. For recovery, use `~/.shared-llm/generated/extensions/common/upagenthub/upagenthub.py ls`, match the assignment and check the worker before acting.

- `working` with `timed_out: true` means the caller stopped waiting. Wait again within the deadline. On `suspected_stall`, inspect the pane and ask the owner. Do not send another task.
- Headless `done` requires a successful exit, final provider event and current result. Read `status` for the actual outcome. On `needs_result`, ask for a missing or stale file with the closeout command below. Do not use a report to override `failed`, `timed_out`, `exited` or `unknown`.
- For a new instruction after exit, use `~/.shared-llm/generated/extensions/common/upagenthub/upagenthub.py continue <label> --prompt-file <next>`. Never substitute the latest session if history verification fails.

## Hand off visibly

Use `--mode interactive` on submit or resume a completed headless turn:

```bash
~/.shared-llm/generated/extensions/common/upagenthub/upagenthub.py continue <label> --mode interactive --prompt-file <next>
```

On `blocked` or `prompt_sent: false`, read the worker pane on the same server without changing focus. Ask the owner to handle trust, login or permission dialogs. Only after `delivery: unsent` and confirmed readiness use `submit --continue <label>` to send the saved task. Never replay `sending` or `unknown`. While the human types, suspend automation. After they hand back control, check identity and wait for rest. A visible `idle` is not completion.

## Verify and finish

```bash
~/.shared-llm/generated/extensions/common/upagenthub/upagenthub.py closeout <label>
~/.shared-llm/generated/extensions/common/upagenthub/upagenthub.py finish <label> --keep
~/.shared-llm/generated/extensions/common/upagenthub/upagenthub.py finish <label>
```

Ask a visible worker at verified rest even if it already wrote a file. Check for a late answer before asking again. A new question uses a fresh token. Stop at `unresponsive` or three asks. Never ask through a dialog or event gap.

Before closing, require `result_valid`, read `result.status`, inspect `diff.changed` including untracked files, and explain `preexisting`, `changed_but_unclaimed` and `claimed_but_unchanged`. Without a Git baseline inspect the worktree directly. Do not publish tokens or screen captures.

`finish --keep` leaves the worker open. Use `finish <label> --keep --stop` to stop a quiet visible agent and retain the shell for headless `continue`. Plain `finish` closes the pane. Only with owner approval use `finish <label> --force` to interrupt a busy worker. Verify `closed`, report errors or survivors and never call forced cleanup success.
