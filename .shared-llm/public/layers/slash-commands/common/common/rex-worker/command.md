# Run one worker in a Rex block

Use this skill to hand ONE bounded task to ONE sub-agent in a Rex block and get a checked result back. You run inside Rex; `rexw` is on PATH (deployed by this kit to `~/.local/bin/rexw`). Read the JSON reply. On a non-zero exit, stop and report `error` or the usage message on stderr.

## Prerequisites

- Rex comes from the owner's dotfiles; this kit only checks for it. If `rexw` reports that `rex` is missing or is not Superlogical Rex (Debian's Perl `rex`), stop and report that to the human.
- Never run `rex skill setup`: it writes `~/.claude/settings.json` and `~/.codex/hooks.json`, which this kit and the owner's dotfiles manage.
- Status comes from the agent itself (OSC 7501): Claude Code 2.1.295+, Codex rust-v0.163.0+, Pi 1.1.0+. An older agent never reports `idle`, so `submit` times out with "prompt NOT sent". Cursor CLI reports nothing; `rexw` uses process facts for it.

## Before you submit

- An editing worker gets its own git worktree: `git worktree add ../<repo>-<label> -b <branch>`. Pass that path as `--cwd`. Never share a worktree between two live workers.
- Write the task to a prompt file. Do not add result-file instructions; `rexw submit` appends them.
- Start the label with an ASCII letter or digit. Use only ASCII letters, digits, `_ . -`, at most 64 characters. Run one command at a time per label.

## The loop

1. **Submit.**
   ```bash
   rexw submit --label <label> --agent <claude|codex|pi|cursor> --cwd <worktree> --prompt-file <file> -- <agent CLI args>
   ```
   Model and effort are the agent's own CLI flags, after `--` (for example `-- --model <id>`). `submit` waits until the agent is ready, then sends the task. Note `session`, `block_id`, `state_dir` and `result_path` from the reply.
2. **Wait.** `rexw wait <label>` (default and maximum timeout 480 s). Read `state`:
   - `working` with `timed_out: true` → step 3. A hung worker can stay `working` forever.
   - `idle`, `done` or `quiet` → step 3. None proves completion.
   - `error` → read the screen and note the failure, then step 3.
   - `blocked` → read `blocked_msg` and `blocked_at`. If the message is missing, repeated or unclear, inspect `rex capture -s <session> -b <block_id> --trim`. A new question can repeat the same words. Confirm a new request before answering once: `printf '%s\n' '<answer>' | rex send -s <session> -b <block_id> --submit`. Then `wait` again. If unsure, ask the human.
   - `exited` → go to step 5.
3. **Check.** `rexw check <label>`. Read `verdict`:
   - `active` → back to step 2. Rex has no heartbeat, and process facts show the worker is still busy.
   - `quiet` → step 4.
   - `blocked` → answer as in step 2.
   - `exited` → step 5.
4. **Close out.** Always ask a live, quiet worker, even if the result file exists. `rexw closeout <label>` asks "done, waiting on input, or not finished?" and waits. Check `state` and the nested `wait` before `closeout`:
   - `state: blocked` or `wait.state: blocked` → answer as in step 2, even if a result exists. Do not finish.
   - `exited` → step 5. `refused` means blocked or exited.
   - `wait.timed_out: true` → step 3 before any further ask or cleanup.
   - `answered` → step 5 (`status` says which of the three).
   - `no_valid_result` → read `result_errors`, then run `closeout` again.
   - `unresponsive` → stop asking (cap 3). Go to step 5 and report it.
5. **Finish.** `rexw finish <label>` validates the result file, compares it with the git diff since submit, and closes the block. `--keep` validates but leaves the block and recorder running and the worker unfinished. Run `finish` without it when ready to close.

## Read the result

The worker writes one JSON object with six fields: `status` (`done`, `waiting_on_input` or `not_finished`), `what_was_done`, `what_was_changed`, `issues_hit`, `what_was_not_done`, `how_it_was_checked`.

Read it together with the diff, not instead of it. In the `finish` reply:
- `result_valid: false` → `result_errors` says why; `screen_capture` holds the last screen when the block was still open.
- `diff.changed_but_unclaimed` → files the worker changed but did not report. Read them.
- `diff.claimed_but_unchanged` → claims with no change behind them. Treat them as not done.
- Review every path in `diff.changed`. Run `git -C <worktree> diff <diff.start_head>` for tracked changes. Read untracked files directly, even when claimed. If there was no starting commit, inspect the worktree directly.

## After a compaction

`rexw ls` lists workers across sessions. Before resuming, match the session ID from `rex session inspect --json`, the intended worktree and the block ID. Check `<state_dir>/worker.json` for the result path. Resume only that unfinished worker at step 2. If the match is unclear, ask the human.

## Limits

- Rex cannot read a status on demand. `submit` starts a per-worker event recorder; `finish` stops it. Always run `finish`, even after a failure.
- `rex send` gives no delivery receipt, and a manual `rex send` does not reset what `wait` counts as new. After an answer, confirm the worker moved on (screen or `check`) before you answer again.
