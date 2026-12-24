# UpAgent Hub on Herdr preview

Use only in a trusted local worktree. Claude skips permission prompts. Codex bypasses approvals and its sandbox. Headless Pi runs with `--no-extensions --no-mcp --no-approve`. Visible Pi uses the normal TUI with the saved session file. A separate worktree does not restrict what a worker can access.

The hub needs Linux with `/proc` and pidfds, `/bin/bash`, `/usr/bin/env`, GNU `timeout` (found as `gnutimeout`, `gtimeout` or `timeout`; see [RexHub](../../../../../docs/REXHUB.md#prerequisites)), Python 3.10+, and an existing preview server with a normal interactive shell. Use the same provider profile in the pane and the caller. Do not type into the worker shell. While a person drives the visible agent, stop automation. Never run two writers on the conversation.

The kit deploys the CLI and its modules for any global harness. Dotfiles supply `herdr` on `PATH`. The server must report `0.9.5-preview.2026-12-05-47171967debc` or newer and protocol 22 or higher on `ping`. Protocol alone is not enough. To test another executable, set `UPAGENTHUB_HERDR_BIN` or pass `--herdr-bin` with its absolute path.

- **Inside Herdr** (`HERDR_ENV=1`), use the commands below as written. The caller's `HERDR_SOCKET_PATH` takes precedence over `HERDR_SESSION`. A hub session default cannot redirect the caller. Omit `--session`.
- **Outside Herdr**, export `UPAGENTHUB_SESSION` or pass `--session NAME` on each server command. Use a running, named, non-default session and the same XDG config root as the server. `ls` reads local records only.

The hub never starts a server, scans for a target or uses focus to choose a pane. The former `--socket` and `--pane` options are no longer used.

```bash
hub=~/.shared-llm/generated/extensions/common/upagenthub/upagenthub.py
"$hub" submit parser --agent pi --cwd "$PWD" --prompt-file task.md
# Use the returned label, including its suffix. block_id is the new pane ID.
"$hub" wait "$label"
"$hub" check "$label"
"$hub" finish "$label" --keep
"$hub" continue "$label" --prompt-file follow-up.md
"$hub" wait "$label"
"$hub" finish "$label"
"$hub" ls
```

Each worker gets a new, unfocused workspace on the selected server. This leaves the caller's pane and layout intact. Each connection must belong to the chosen executable, user and server process. A moved pane must still have the same terminal and shell.

Herdr starts the configured shell in the new workspace. Leave the new pane unfocused during startup. The hub waits for a foreground shell and a stable, nonempty screen. The prompt can end in any character. The hub then replaces the shell in place with interactive Bash without profiles or rc files. The worker keeps the same shell PID and exported environment, but its prompt stays fixed across Git changes.

If setup fails, the hub closes only the new worker pane by terminal ID and removes the empty directories it created. It preserves caller-owned directories, results and any runner receipts. Once the fixed prompt appears, a changed prompt or pending input blocks launch and normal close. With owner approval, `finish "$label" --force` can discard pending shell input without executing it, including on panes created before this fix. It still checks the server, terminal, shell, worktree and foreground process.

`--agent` accepts `claude`, `codex`, `pi`, or `cursor` (unified Grok 2.0.25). `agy` also requires `--enable-agy` and is **untested**. Pass model options after `--`. Cursor can also take explicit `--permission-mode acceptEdits` or `--allow` rules for Edit, Write and named Bash commands. Grant only the tools the owner authorized. Both modes reuse the original options. See [the live drill](../../../../../docs/UPAGENTHUB-DRILL.md) for build-specific results.

## Visible handoff

```bash
"$hub" continue "$label" --mode interactive --prompt-file follow-up.md
"$hub" wait "$label" --timeout 100
"$hub" check "$label"
"$hub" closeout "$label"
"$hub" finish "$label" --keep
"$hub" finish "$label"
```

You can also add `--mode interactive` to a new submit. Visible mode supports Claude, Codex, Pi and Cursor. A continuation needs the previous process to have exited and the owned shell to be ready. It checks saved history, uses the exact ID or Pi session file, and reuses the worker pane without taking focus. Switch to its workspace manually to interact. Missing history is an error, never a reason to open the latest conversation.

The parent waits for the TUI and records its exit separately. The hub checks the foreground process, agent, reported session when present, event subscription and empty editor. A trust screen or unclear identity leaves `prompt_sent: false`. Inspect the pane before taking action. After the owner clears a dialog, `"$hub" submit --continue "$label"` delivers the original task only if `delivery` is `unsent`. Do not replay `sending` or `unknown`. A failed acknowledgement does not prove nondelivery.

Interactive `wait` defaults to 100 seconds and allows 480. `--ready-timeout` bounds startup checks. `--limit` is a headless process limit, not a TUI deadline. Wait for fresh work then `idle`. A live `blocked` agent needs a person. `check` samples a working turn for progress, as in headless mode. A quiet sample or a stall warning is not task success. After personal input, check the conversation and return control before issuing another command.

At rest, ask `closeout` even if a report already exists. The initial visible token is empty. Each ask uses a new token, at most three times. The hub checks for a late valid answer before sending. A permission dialog, extra turn, lost event stream or changed conversation invalidates an answer. If the outcome is unclear, inspect the pane and check again before asking another question. A forced stop is never success.

`finish --keep` leaves the TUI open. `finish --keep --stop` interrupts a quiet TUI but retains the pane. After this or a manual TUI exit, `continue` defaults back to headless if history and shell identity still verify. Plain `finish` stops a quiet TUI and closes the pane. `finish --force` interrupts even while busy. Reusing a closed pane, sending another automated assignment into a running TUI, and visible Antigravity are not supported.

## Headless turns

- `wait` waits up to 100 seconds per call. `working` with `timed_out: true` means wait again. The process limit is separate (`--limit`, default 1800 seconds). Codes 124 and 137 are timeout indicators, not proof of the cause. An interrupt reports 130. Pane loss without a recorded exit gives `exited` with `exit_code: null`. A socket error gives `unknown`, not an exit.
- `check` compares CPU, descendants, progress log growth and worktree timestamps. After a baseline and three unchanged samples at least ten seconds apart, `suspected_stall` asks for inspection. It never sends another prompt.
- `done` requires exit zero, matching provider evidence and a valid seven-field result for this instruction. Read `status` for the worker's own answer. On `needs_result`, `closeout "$label"` can ask once per call for a missing or stale result. It reuses the token and stops at three asks. `continue` verifies saved history, starts a new instruction and changes the token.
- `finish --keep` checks the report against the cumulative Git diff. Plain `finish` closes a settled worker. Use `finish --force` only with owner approval to interrupt a live runner. The runner reaps detached children. Check for cleanup errors before reusing the worktree.

State is private under `${XDG_STATE_HOME:-~/.local/state}/upagenthub/<label>/`. Keep `.upagenthub/<label>/result.json` out of commits. Do not publish state, provider history, screen captures or closeout tokens.
