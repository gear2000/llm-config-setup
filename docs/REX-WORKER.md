# rexw: one worker in a Rex block

`rexw` lets a main agent hand one bounded task to one sub-agent (Claude Code, Codex, Pi or Cursor CLI), running in its own [Rex](https://superlogical.com/rex) block, and get a checked result back. The `rex-worker` skill teaches an agent the loop; this page is for the person setting it up.

## Prerequisites

- **Rex**, installed by your dotfiles, not by this kit. Run `rex --version` and check that it names Superlogical Rex. Debian ships an unrelated Perl tool that is also called `rex`; `rexw submit` refuses it (it checks `rex version --json`).
- Agents that report their own status (OSC 7501): Claude Code 2.1.295+, Codex rust-v0.163.0+, Pi 1.1.0+. Cursor CLI works without it, through process facts.
- `~/.local/bin` on your `PATH`. With at least one harness in `global:`, `just update` copies `rexw.py` into `~/.shared-llm/generated/extensions/common/rexw/` and links `~/.local/bin/rexw` to that copy. The kit only re-points or removes the link recorded in `~/.shared-llm/manifest.json`. It warns and leaves a real file or unrecorded link alone, even if the link points to the generated copy. It never scans the rest of `~/.local/bin`. To skip the deployment, add `extensions/common/rexw` to `exclude:`.
- Do not run `rex skill setup`. It writes `~/.claude/settings.json` and `~/.codex/hooks.json`, which this kit and your dotfiles manage.

## The five commands

Every command prints one JSON object. On error it prints `{"error": "..."}` and exits 1.

| Step | Command | What it does |
| --- | --- | --- |
| 1 | `rexw submit --label L --agent A --cwd DIR --prompt-file F [--result PATH] -- <agent args>` | Starts an event recorder, opens a block below the caller, waits until the agent is ready, then sends the task plus the result-file instructions. |
| 2 | `rexw wait L [--timeout 540]` | Waits for the first non-`working` state since the last message: `idle`, `done`, `blocked` or `exited`. Returns `working` + `timed_out` at the timeout. |
| 3 | `rexw check L` | Reads process facts (CPU, child processes, file changes) and returns `active`, `quiet`, `blocked` or `exited`. |
| 4 | `rexw closeout L` | Always asks "done, waiting on input, or not finished?" and waits for the result file. Returns `answered`, `no_valid_result`, `refused` (worker is blocked) or `unresponsive` (after 3 asks). |
| 5 | `rexw finish L [--keep]` | Validates the result file, compares it with the git diff since submit, stops the recorder and closes the block. |

`rexw ls` lists every worker and whether it is finished.

Model and effort are the agent's own CLI flags, passed after `--`.

## Worked example

```bash
git worktree add ../myrepo-fix-parser -b fix/parser
printf 'Fix the off-by-one in src/parser.py and add a test.\n' > /tmp/task.md

rexw submit --label fix-parser --agent claude --cwd ../myrepo-fix-parser \
  --prompt-file /tmp/task.md -- --model <model-id>
rexw wait fix-parser        # repeat while it returns "working", "timed_out": true
rexw check fix-parser       # "active" -> wait again; "quiet" -> close out
rexw closeout fix-parser    # "answered", "status": "done"
rexw finish fix-parser      # result + diff report; block closed
```

If `wait` returns `blocked`, read `blocked_msg` and answer the worker:

```bash
printf '%s\n' 'yes, use the existing fixture' | rex send -s <session> -b <block_id> --submit
```

## Result file

The worker writes one JSON object with exactly six fields: `status` (`done`, `waiting_on_input` or `not_finished`), `what_was_done`, `what_was_changed` (file paths or commit SHAs), `issues_hit`, `what_was_not_done`, `how_it_was_checked`. The main agent reads it with the git diff. `finish` reports `changed_but_unclaimed` and `claimed_but_unchanged` to point at the gaps.

## State directory

```
${XDG_STATE_HOME:-~/.local/state}/rexw/<label>/
├─ worker.json     session, block id, agent, cwd, result path, start HEAD, recorder pid, close-out count
├─ events.jsonl    every `rex events` line, time-stamped by the recorder
├─ recorder.log    recorder stdout/stderr
├─ result.json     the worker's result file (unless --result moved it)
└─ screen.txt      last screen, captured by `finish` when no valid result exists
```

After a compaction the main agent needs nothing from memory: `rexw ls` plus `worker.json` hold everything.

## Known limits

- Rex cannot read a status on demand; status arrives only as events. The recorder started by `submit` is the only record, so always run `finish`.
- Rex has no heartbeat: a hung worker stays `working`. `check` exists for this.
- `idle` does not mean finished. `closeout` exists for this.
- Cursor CLI does not report status; `wait` and `check` fall back to process facts.
- `rex send` gives no delivery receipt. After you answer a blocked worker, `wait` again and confirm the state moved.
