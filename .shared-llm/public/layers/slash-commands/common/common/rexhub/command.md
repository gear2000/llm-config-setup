# Run one worker in a Rex block

Hand one bounded task to one sub-agent. Run `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py <subcommand>` inside local Rex, or pass `--session <target>` to `submit`. It reads local `/proc`, so do not use a remote server or forwarded socket.

## Before you submit

- Rex comes from the owner's dotfiles. Tested with Superlogical Rex 1.0.1. Outside Rex use `rex ls` to choose a session, or `rex new workers` to create one. Pass `--session workers` before `--` on the first submit. If `rexhub` reports a missing or wrong `rex` (Debian's Perl tool), stop and report it. Never run `rex skill setup`: it writes `~/.claude/settings.json` and `~/.codex/hooks.json`.
- Interactive status requires Claude Code 2.1.295+, Codex rust-v0.163.0+ or Pi 1.1.0+. Older versions can time out with "prompt NOT sent". The unified `cursor-agent` can report as `grok`. Without status, `wait` uses process activity instead. Inspect the screen before acting on `quiet`.
- Give each editing worker a clean worktree: `git worktree add ../<repo>-<name> -b <branch>`. Write a UTF-8 prompt file. `rexhub` appends the result instructions.
- Choose a short descriptive name like `fix-frontend`. Start with an ASCII letter or digit. Use only ASCII letters, digits, `_ . -`, at most 59 characters.
- `submit` adds four random hex digits. Save the full `label` from its JSON reply, for example `fix-frontend-7f3a`. Use that label for every later command, including `submit --continue <label>`. Run one command at a time per label. `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py ls` lists all workers across sessions, including finished ones.
- Set a deadline for the task. At the deadline or after three consecutive active checks without progress on the task, stop the loop. Inspect the screen and ask the human whether to continue or close. A watcher can keep changing files forever. If the human chooses to close with a dialog open, use `finish <label> --force` in step 5. Do not answer the dialog.

## Choose a mode

Use headless for a bounded task in a trusted worktree. Each turn runs one CLI process under GNU `timeout`. The Rex shell stays open between turns. Use `--mode interactive` for human decisions, login, custom CLI options or Cursor. Cursor is interactive by default and has no headless mode.

Headless has no permission dialog. Claude uses `--permission-mode dontAsk --permission-prompts none` and `--allowedTools` for worktree edits and selected commands (`python3 -m pytest`, `pytest`, `just test`, `npm test`, `sleep`). Codex uses `--approve-for-me`, which sends approval requests to an automatic reviewer under workspace-write. The reviewer can approve commands outside the sandbox. Pi uses its default file and shell tools with `--no-extensions --no-mcp --no-approve`. Pi and Claude test commands are not OS-isolated. Use interactive mode if those permissions do not fit.

## Headless loop (default)

List the commands the task needs in the prompt. For Claude, add one `--allow-tool '<rule>'` before `--` on `submit` for each extra permission. For example, use `--allow-tool 'Bash(npm install)' --allow-tool 'Bash(npm run *)'` for a trusted Node build or `--allow-tool 'Bash(make *)'` for Make. Prefer exact commands when known. The rules apply to later turns too.

```bash
~/.shared-llm/generated/extensions/common/rexhub/rexhub.py submit <name> --agent <claude|codex|pi> --cwd <worktree> --prompt-file <file> --limit 1800 -- --model <model>
~/.shared-llm/generated/extensions/common/rexhub/rexhub.py wait <label>
```

Save `session` (Rex), `block_id`, `state_dir` and `result_path`. `--limit` sets the turn deadline in seconds. Read `state`:

- `working` means only the wait expired. Repeat `wait` (100 seconds maximum). Use `check <label>` for PID, CPU, descendants and log path. Its `verdict` is `active` during a turn, `quiet` between turns and `exited` when the shell or block is gone. Never paste into the shell or resend an uncertain prompt.
- `done` means exit zero, a successful final event and a valid result for this turn. Check `status` for the task outcome. Skip `closeout`.
- `needs_result` means the process succeeded without a valid answer. For a missing or stale file, run `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py closeout <label>` to request it in the same session. Read `state` again. On `closeout: unresponsive`, stop asking. Both `ls` and `check` show `closeout_count` after compaction. Never exceed three asks.
- `failed` or `timed_out` means the turn stopped. Report `exit_code`, `reason` and `tail`. Do not claim success from a file alone. On `exited`, the block is gone or the shell exited.

If the human chooses to close a headless worker early, run `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py finish <label> --force`. Verify `forced` and `closed` before reusing the worktree. Report any `error`. Do not claim completion.

For a new instruction before closing, run `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py continue <label> --prompt-file <file> [--limit <seconds>]`, then wait again. It checks saved history and resumes `session_id` in the same block and cwd. If history is missing, stop. Do not substitute a new session.

Run `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py finish <label> --keep` to check the result and cumulative diff. When finished, run `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py finish <label>` and verify `closed`. After compaction, match ownership as below and run `check` before taking action. The recorder and dialog instructions below apply only to interactive workers.

## Interactive loop

1. **Submit.**
   ```bash
   ~/.shared-llm/generated/extensions/common/rexhub/rexhub.py submit <name> --mode interactive --agent <claude|codex|pi|cursor> --cwd <worktree> --prompt-file <file> -- <agent CLI args>
   ```
   Pass model and effort after `--`. Save `session`, `block_id`, `state_dir` and `result_path` from the reply. The default is `.rexhub/<label>/result.json` under the worker's `--cwd`. Keep `.rexhub/` out of commits. Never finish a label just because submit failed. Follow the ownership check below.

   On `state: blocked` with `prompt_sent: false`, read `blocked_msg` and inspect `rex capture -s <session> -b <block_id> --trim`. Codex can report `startup/trust` with no message. For login, ask the human. For a trust dialog, verify the folder and your authority before answering with `rex send` as in step 2 or `rex send-key -s <session> -b <block_id> <key>`. Then run `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py submit --continue <label>`. It waits for `idle` and sends the saved task in the same block. If still blocked, check the screen before answering again. Start step 2 only when `prompt_sent: true`.
2. **Wait.** `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py wait <label>` and the wait inside `closeout` default to 100 seconds. `rexhub` accepts `--timeout` up to 480 seconds. Raise the shell tool's timeout for longer waits. Allow at least 20 seconds extra. Claude Code Bash defaults to 120 seconds and allows up to 600 seconds. Read `state`:
   - `working` with `timed_out: true` → call `wait` again. The worker is still running. Check the deadline and use step 3 periodically to catch a hung worker.
   - `idle`, `done` or `quiet` → step 3. None proves completion. Track any background jobs separately. Detached jobs can outlive `finish`.
   - `error` → read the screen and note the failure, then step 3.
   - `blocked` → read `blocked_msg` and `blocked_at`. Inspect `rex capture -s <session> -b <block_id> --trim` before granting permission. Codex can omit the message. Pi can report just a title with `kind: question`. For a menu, use `rex send-key` on the confirmed choice. For a free-text answer, run `rex send -s <session> -b <block_id> '<answer>' && rex send-key -s <session> -b <block_id> enter`. Wait again. Manual input has no receipt and does not reset `wait`. Confirm the worker moved on before answering again. If unsure, ask the human. If the worker needed permission to write its result, a fresh answer with the current token still counts.
   - `exited` → step 5. An external block close can leave `exit_code: null`.
3. **Check.** `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py check <label>`. Read `verdict`:
   - `active` → check progress and the deadline, then step 2. Never send `closeout` while `working`, even if CPU and files are idle. A test may be waiting for I/O.
   - `quiet` → step 4 unless you already have an answer. After a timeout or a question, run `finish <label> --keep` before asking again. A late valid answer goes to step 5. If blocked, return to step 2.
   - `blocked` → answer as in step 2.
   - `exited` → step 5.
4. **Close out.** Always ask a live, quiet worker once, even if a file exists. `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py closeout <label>` asks whether it is done, waiting on input or not finished. Each new question invalidates the previous token. Read `state` and `wait.state` first:
   - `state: blocked` or `wait.state: blocked` → answer as in step 2, even if a result exists. Do not finish.
   - `refused` with `state: working` → step 2. No question was sent.
   - `exited` → step 5.
   - `answered` with `wait.timed_out: true` → keep the answer and go to step 3. Once quiet, do not ask again. Go to step 5.
   - Other `answered` → step 5. Read `status` for the outcome.
   - `no_valid_result` → read `result_errors`. Return to step 3. Retry only when quiet and `finish <label> --keep` still has no valid answer.
   - `unresponsive` → stop asking (cap 3). If still working, check activity before closing. When quiet or exited, go to step 5 and report it.
5. **Finish.** For a live worker, run `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py finish <label> --keep` first. It leaves the block and recorder open. If clear, run `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py finish <label>` to validate, compare the diff and close. Check `state` on both calls. `blocked` leaves the worker open even without `--keep`. Answer as in step 2 unless the human chose to close. Only then use `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py finish <label> --force` to interrupt and close despite the dialog. Report `forced`, `closed` and any `error`. Do not claim completion. On `unknown`, report `error`, send no input and do not claim success. Plain `finish` still attempts cleanup. Check `closed`.

## Read the result

The JSON file has seven fields: `status` (`done`, `waiting_on_input` or `not_finished`), `what_was_done`, `what_was_changed`, `issues_hit`, `what_was_not_done`, `how_it_was_checked` and the latest `closeout_token`.

- `result_valid: false` → report `result_errors`. Inspect `screen_capture` if available. Do not claim success.
- `finish` excludes the worker's `.rexhub/` directory from the diff and claim checks. Review every path in `diff.changed`. Run `git -C <worktree> diff <diff.start_head>` for tracked changes. Read untracked files directly, even when claimed. Without a starting commit, inspect the worktree directly.
- Investigate `changed_but_unclaimed` and `claimed_but_unchanged`. Verify `preexisting` paths separately. A diff against HEAD cannot attribute earlier edits to this worker.

## Errors and compaction

On a nonzero exit, stop and report `error` or stderr, including usage or missing JSON. If `check` reports `recorder_alive: false`, `rexhub` still reads current status from Rex. It cannot verify an answer across missing events. Follow the loop. The next question starts a new recorder and uses a fresh token. The three-attempt limit still applies.

Before recovery or cleanup, match the session ID from `rex session inspect [target] --json`, worktree and block ID against `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py ls` and your assignment. Never close another session's worker. If ownership is unclear, including after a failed submit, ask the human.

For your own unfinished interactive worker, check `<state_dir>/worker.json`. If `prompt_sent: false` and `pending_prompt` is not null, resume the startup dialog in step 1. With no pending prompt and no confirmed send, use `finish` only for cleanup. If the task was sent, check `result_path` and `closeout_count`. If already asked, use `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py finish <label> --keep` to recover a valid answer before resuming at step 3. If never asked, resume at step 2. Preserve the original deadline and stop asking at three attempts.
