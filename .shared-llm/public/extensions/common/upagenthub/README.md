# UpAgent Hub: headless workers on Herdr preview

Use only in a trusted local worktree. Claude skips permission prompts. Codex bypasses approvals and its sandbox. Pi runs with `--no-extensions --no-mcp --no-approve`. A separate worktree does not restrict what a worker can access.

This is separate from UpAgent on stable Herdr. It needs Linux with `/proc` and pidfds, GNU `timeout`, Python 3.10+, and an existing preview server with a normal interactive shell. Use the same provider profile in the pane and the caller. Do not type into the worker shell or run another writer on its conversation.

The kit deploys the CLI and its modules together for any global harness. As with Rexhub, it does not change `PATH`. Set the absolute binary and either the absolute API socket or a named session. For `--session`, the caller must use the server's XDG config root. The hub does not use `HERDR_*`, choose a focused pane, start a server or install integrations.

```bash
hub=~/.shared-llm/generated/extensions/common/upagenthub/upagenthub.py
export UPAGENTHUB_HERDR_BIN=/absolute/path/to/preview/herdr
export UPAGENTHUB_SOCKET=/absolute/path/to/preview/herdr.sock
# Instead of the socket: UPAGENTHUB_SESSION, or --session on each command.
# --herdr-bin and --socket also work after the command name.

"$hub" submit parser --pane w1:p1 --agent pi --cwd "$PWD" --prompt-file task.md
# Use the returned label, including its suffix. block_id is the new pane ID.
"$hub" wait "$label"
"$hub" check "$label"
"$hub" finish "$label" --keep
"$hub" continue "$label" --prompt-file follow-up.md
"$hub" wait "$label"
"$hub" finish "$label"
"$hub" ls
```

`--pane` or `UPAGENTHUB_PANE` identifies the pane to split. `ping` must report `0.9.5-preview.2026-12-05-47171967debc` and protocol 22. Stable 0.9.5 also speaks protocol 22 and is refused. Each connection must belong to the chosen executable, user and server process. A moved pane must still have the same terminal and shell. The hub refuses input and close if the shell prompt has changed or contains text.

`--agent` accepts `claude`, `codex`, `pi`, or `cursor` (unified Grok 2.0.25). `agy` also requires `--enable-agy` and is **untested**. Pass model options after `--`. No interactive mode is available yet.

- `wait` waits up to 100 seconds per call. `working` with `timed_out: true` means wait again. The process limit is separate (`--limit`, default 1800 seconds). Codes 124 and 137 are timeout indicators, not proof of the cause. An interrupt reports 130. Pane loss without a recorded exit gives `exited` with `exit_code: null`. A socket error gives `unknown`, not an exit.
- `check` compares CPU, descendants, progress log growth and worktree timestamps. After a baseline and three unchanged samples at least ten seconds apart, `suspected_stall` asks for inspection. It never sends another prompt.
- `done` requires exit zero, matching provider evidence and a valid seven-field result for this instruction. Read `status` for the worker's own answer. On `needs_result`, `closeout "$label"` can ask once per call for a missing or stale result. It reuses the token and stops at three asks. `continue` verifies saved history, starts a new instruction and changes the token.
- `finish --keep` checks the report against the cumulative Git diff. Plain `finish` closes a settled worker. Use `finish --force` only with owner approval to interrupt a live runner. The runner reaps detached children. Check for cleanup errors before reusing the worktree.

State is private under `${XDG_STATE_HOME:-~/.local/state}/upagenthub/<label>/`. Keep `.upagenthub/<label>/result.json` out of commits. Do not publish state, provider history, screen captures or closeout tokens.
