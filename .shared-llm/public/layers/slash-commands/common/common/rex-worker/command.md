# Run one worker in a Rex block

Use this skill to hand ONE bounded task to ONE sub-agent in a Rex block and get a checked result back. You run inside Rex; `rexw` is on PATH (deployed by this kit to `~/.local/bin/rexw`). Every `rexw` call prints one JSON object; a non-zero exit prints `{"error": ...}`: stop and report it, do not work around it.

## Prerequisites

- Rex comes from the owner's dotfiles; this kit only checks for it. If `rexw` reports that `rex` is missing or is not Superlogical Rex (Debian's Perl `rex`), stop and report that to the human.
- Never run `rex skill setup`: it writes `~/.claude/settings.json` and `~/.codex/hooks.json`, which this kit and the owner's dotfiles manage.
- Status comes from the agent itself (OSC 7501): Claude Code 2.1.295+, Codex rust-v0.163.0+, Pi 1.1.0+. An older agent never reports `idle`, so `submit` times out with "prompt NOT sent". Cursor CLI reports nothing; `rexw` uses process facts for it.

## Before you submit

- An editing worker gets its own git worktree: `git worktree add ../<repo>-<label> -b <branch>`. Pass that path as `--cwd`. Never share a worktree between two live workers.
- Write the task to a prompt file. Do not add result-file instructions; `rexw submit` appends them.
- Pick a label: letters, digits, `_ . -`, at most 64 characters.

## The loop

1. **Submit.**
   ```bash
   rexw submit --label <label> --agent <claude|codex|pi|cursor> --cwd <worktree> --prompt-file <file> -- <agent CLI args>
   ```
   Model and effort are the agent's own CLI flags, after `--` (for example `-- --model <id>`). `submit` waits until the agent is ready, then sends the task. Note `state_dir` and `result_path` from the reply.
2. **Wait.** `rexw wait <label>` (default 540 s). Keep each call under 9 minutes; a Claude Code Bash call is capped at 10. Read `state`:
   - `working` with `timed_out: true` → call `wait` again.
   - `idle` or `done` → go to step 3. `idle` does NOT mean finished.
   - `blocked` → read `blocked_msg` (already decoded) and answer it ONCE: `printf '%s\n' '<answer>' | rex send -s <session> -b <block_id> --submit`. Then `wait` again.
   - `blocked` with the SAME `blocked_msg` you just answered → the old event is still the latest one, not a new question. Look at the screen with `rex capture -s <session> -b <block_id> --trim` or run `rexw check <label>`; send a new answer only for a new question.
   - `exited` → go to step 5.
3. **Check.** `rexw check <label>`. Read `verdict`:
   - `active` → back to step 2. Rex has no heartbeat, and process facts show the worker is still busy.
   - `quiet` → step 4.
   - `blocked` → answer as in step 2.
   - `exited` → step 5.
4. **Close out. Always**, even if the result file already exists. `rexw closeout <label>` asks "done, waiting on input, or not finished?" and waits. Read `closeout`:
   - `answered` → step 5 (`status` says which of the three).
   - `no_valid_result` → read `result_errors`, then run `closeout` again.
   - `refused` → the worker is blocked; answer `blocked_msg` once with `rex send` as in step 2, then `wait` again.
   - `unresponsive` → stop asking (cap 3). Go to step 5 and report it.
5. **Finish.** `rexw finish <label>` validates the result file, compares it with the git diff since submit, and closes the block. Add `--keep` to validate without closing.

## Read the result

The worker writes one JSON object with six fields: `status` (`done`, `waiting_on_input` or `not_finished`), `what_was_done`, `what_was_changed`, `issues_hit`, `what_was_not_done`, `how_it_was_checked`.

Read it together with the diff, not instead of it. In the `finish` reply:
- `result_valid: false` → `result_errors` says why; `screen_capture` holds the last screen when the block was still open.
- `diff.changed_but_unclaimed` → files the worker changed but did not report. Read them.
- `diff.claimed_but_unchanged` → claims with no change behind them. Treat them as not done.
- Then run `git -C <worktree> diff <diff.start_head>` and judge the work yourself.

## After a compaction

Nothing needs remembering. `rexw ls` lists every worker and whether it is finished. `<state_dir>/worker.json` (default `~/.local/state/rexw/<label>/worker.json`) holds the session, block id, cwd and result path. Continue the loop from step 2 for any worker with `finished: false`.

## Limits

- Rex cannot read a status on demand. `submit` starts a per-worker event recorder; `finish` stops it. Always run `finish`, even after a failure.
- `rex send` gives no delivery receipt, and a manual `rex send` does not reset what `wait` counts as new. After an answer, confirm the worker moved on (screen or `check`) before you answer again.
