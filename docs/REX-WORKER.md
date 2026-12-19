# rexw: one worker in a Rex block

`rexw` lets a main agent hand one bounded task to one sub-agent (Claude Code, Codex, Pi or Cursor CLI), running in its own [Rex](https://superlogical.com/rex) block, and get a checked result back. The `rex-worker` skill teaches an agent the loop; this page is for the person setting it up.

## Prerequisites

- **Rex**, installed by your dotfiles, not by this kit. Run `rex --version` and check that it names Superlogical Rex. Debian ships an unrelated Perl tool that is also called `rex`; the worker tool rejects it by checking `rex version --json`.
- Run inside a **local Rex session** or pass `--session <target>` to `submit`. `rexw` compares Rex PIDs with local `/proc`. Leave `REX_SERVER` unset or use a local Unix socket path such as `unix:///run/rex/server.sock`. Host labels, network addresses and `-S` are unsupported. Do not use a forwarded socket.
- Agents that report their own status (OSC 7501): Claude Code 2.1.295+, Codex rust-v0.163.0+, Pi 1.1.0+. Cursor CLI works without it, through process facts.
- Linux with `/proc` and pidfd support. List at least one harness under `global:` in `~/.shared-llm.yaml` and run `just update`. With `global: []`, a destination can get the skill but not the executable. To skip the copy, add `extensions/common/rexw` to `exclude:`.
- Do not run `rex skill setup`. It writes `~/.claude/settings.json` and `~/.codex/hooks.json`, which this kit and your dotfiles manage.

Run `~/.shared-llm/generated/extensions/common/rexw/rexw.py <subcommand>` directly. The kit does not put `rexw` on `PATH`. On upgrade it removes the old `~/.local/bin/rexw` link only if the manifest records it and the link still names that exact absolute path.

## The five commands

Commands return one JSON object. Runtime errors include `error` and exit 1. Argument errors print usage on stderr and exit 2. Start each label with an ASCII letter or digit and use only ASCII letters, digits, `.`, `_` and `-` (64 characters maximum). Use a fresh label across all sessions and run only one command per label at a time. Write the prompt as UTF-8. Set a deadline before submitting.

| Step | Command | What it does |
| --- | --- | --- |
| 1 | `~/.shared-llm/generated/extensions/common/rexw/rexw.py submit --label L --agent A --cwd DIR --prompt-file F [--result PATH] [--session S] -- <agent args>` | Confirms event delivery, then opens a block below the caller or the selected session's focused block. Waits for `idle` (a settle delay for Cursor without status). Checks again before sending the task and result instructions. On `error` or `blocked`, reports the problem without sending. |
| 2 | `~/.shared-llm/generated/extensions/common/rexw/rexw.py wait L [--timeout 480]` | On `idle`, `done`, `quiet` or `working` with `timed_out: true`, run `check`. On `error`, inspect the screen first, then `check`. Answer `blocked` once. On `exited`, run `finish`. Clearing a status does not end the wait. |
| 3 | `~/.shared-llm/generated/extensions/common/rexw/rexw.py check L` | Reads process facts (CPU, child processes, file changes) and returns `active`, `quiet`, `blocked` or `exited`. |
| 4 | `~/.shared-llm/generated/extensions/common/rexw/rexw.py closeout L` | Always ask a live, quiet worker, even if a result exists. Check `state` and `wait.state` first. If `blocked`, answer instead of closing. If `exited`, finish. Both can return `refused`. On `answered`, keep the answer even if `wait.timed_out` is true. In that case run `check` and finish once quiet, without asking again. Retry `no_valid_result` only when quiet. Stop asking at `unresponsive` (3 asks). |
| 5 | `~/.shared-llm/generated/extensions/common/rexw/rexw.py finish L [--keep]` | Validates the result, compares it with the git diff since submit and closes the block and recorder. `--keep` only validates and reports. Both forms recheck for a question before returning or closing. On `blocked`, the block and recorder stay open. |

`~/.shared-llm/generated/extensions/common/rexw/rexw.py ls` lists workers across sessions. Never close a label because `submit` failed. Match the session ID, block ID and worktree to your assignment before resuming or closing. If unsure, ask the owner. `prompt_sent: false` means delivery is unconfirmed. Use `finish` only for cleanup, not `wait` or `closeout`. If you already asked for closeout before losing context, recover the answer with `~/.shared-llm/generated/extensions/common/rexw/rexw.py finish L --keep` and check activity before closing. Do not invalidate a valid answer by asking again.

Model and effort are the agent's own CLI flags, passed after `--`.

## Worked example

Run this inside local Rex with a fresh label. Outside Rex add `--session <target>` before `--`.

```bash
git worktree add ../myrepo-fix-parser -b fix/parser
printf 'Fix the off-by-one in src/parser.py and add a test.\n' > /tmp/task.md

~/.shared-llm/generated/extensions/common/rexw/rexw.py submit --label fix-parser \
  --agent claude --cwd ../myrepo-fix-parser --prompt-file /tmp/task.md -- --model <model-id>
~/.shared-llm/generated/extensions/common/rexw/rexw.py wait fix-parser        # check on timeout
~/.shared-llm/generated/extensions/common/rexw/rexw.py check fix-parser       # active: wait again
~/.shared-llm/generated/extensions/common/rexw/rexw.py closeout fix-parser    # once quiet
~/.shared-llm/generated/extensions/common/rexw/rexw.py finish fix-parser --keep  # check for a late question
~/.shared-llm/generated/extensions/common/rexw/rexw.py finish fix-parser         # report and close
```

If `wait`, `check`, `closeout` or `finish` reports `blocked`, read `blocked_msg`. Check `blocked_at` and inspect `rex capture -s <session> -b <block_id> --trim` if the message is missing or repeated. Identical text can belong to a new question. Answer only a confirmed pending request:

```bash
printf '%s\n' 'yes, use the existing fixture' | rex send -s <session> -b <block_id> --submit
```

After a block during closeout, confirm the worker moved on and ask again once quiet, within the cap. If the worker exits instead, the earlier reply does not count.

## Result file

The worker writes one JSON object with exactly seven fields: `status` (`done`, `waiting_on_input` or `not_finished`), `what_was_done`, `what_was_changed` (file paths or commit SHAs), `issues_hit`, `what_was_not_done`, `how_it_was_checked` and `closeout_token`. The five lists contain strings. The worker must rewrite the file with the random token from the latest question. No token means no valid answer, even on exit. Each question reserves one of three attempts before sending. An interrupted send can consume an attempt.

Use the default path or give each worker a private `--result` path outside the `rexw` state tree. `submit` resolves relative paths against the worker's `--cwd`. It sends and saves the same absolute `result_path`. Check `changed_but_unclaimed` and `claimed_but_unchanged`. `diff.preexisting` lists paths already dirty at submit. Do not credit those changes without separate evidence. Review all of `diff.changed`, including claimed untracked files. Read those directly because `git diff` omits them. Merge claims use the first parent. Without a starting commit, `finish` reports no diff comparison.

## State directory

```
${XDG_STATE_HOME:-~/.local/state}/rexw/<label>/
├─ worker.json     assignment, prompt delivery, Git baseline, recorder PID and start time, count and token
├─ run.json        block creation reply for recovery if submit dies
├─ events.jsonl    every `rex events` line, time-stamped by the recorder
├─ events.ready    recorder saw a live event for this session
├─ recorder.log    recorder stdout/stderr
├─ result.json     the worker's result file (unless --result moved it)
└─ screen.txt      last screen, captured by `finish` when no valid result exists
```

The state root and worker directories are owner-only. Plain `finish` attempts to stop the agent, close the block and stop the recorder even when validation, Git or capture fails. Check `error` and `closed` before treating cleanup as complete.

## Known limits

- Rex cannot read status on demand or replay missed events. Before `rex run`, `submit` uses read-only `rex api call -s SESSION session.view` calls to trigger client attachment events. It waits for the recorder to see a session event. If the recorder or stream dies, `wait`, `check`, `closeout` and `finish` report an error. Both forms of `finish` return `state: unknown` and `result_valid: false`. Stop sending input. Plain `finish` still attempts to close the block. Use it only for your own worker.
- Rex has no heartbeat. A hung worker stays `working`. Run `check` after a timeout. At the task deadline or after three consecutive active checks without task progress, stop and ask the human. A file watcher can keep a worker looking active. Both `wait` and `closeout` accept positive timeouts up to 480 seconds. A 530-second command limit also covers process checks and file scans.
- `idle` does not mean finished. `closeout` exists for this.
- Cursor CLI does not report status; `wait` and `check` fall back to process facts.
- `rex send` gives no delivery receipt. After you answer a blocked worker, `wait` again and confirm the state moved.
