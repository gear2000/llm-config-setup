# rexw: one worker in a Rex block

`rexw` lets a main agent hand one bounded task to one sub-agent (Claude Code, Codex, Pi or Cursor CLI), running in its own [Rex](https://superlogical.com/rex) block, and get a checked result back. The `rex-worker` skill teaches an agent the loop; this page is for the person setting it up.

## Prerequisites

- **Rex**, installed by your dotfiles, not by this kit. Run `rex --version` and check that it names Superlogical Rex. Debian ships an unrelated Perl tool that is also called `rex`; `rexw submit` refuses it (it checks `rex version --json`).
- Agents that report their own status (OSC 7501): Claude Code 2.1.295+, Codex rust-v0.163.0+, Pi 1.1.0+. Cursor CLI works without it, through process facts.
- Linux with `/proc` and pidfd support, and `~/.local/bin` on your `PATH`. List at least one harness under `global:` in `~/.shared-llm.yaml`; with `global: []` a destination can get the skill but not the command. The global step of `just update` copies `rexw.py` into `~/.shared-llm/generated/extensions/common/rexw/` and links `~/.local/bin/rexw` to that copy. The kit only re-points or removes the link recorded in `~/.shared-llm/manifest.json`. It warns and leaves a real file or unrecorded link alone, even if the link points to the generated copy. It never scans the rest of `~/.local/bin`. To skip the deployment, add `extensions/common/rexw` to `exclude:`.
- Do not run `rex skill setup`. It writes `~/.claude/settings.json` and `~/.codex/hooks.json`, which this kit and your dotfiles manage.

## The five commands

Commands return one JSON object. Runtime errors include `error` and exit 1. Argument errors print usage on stderr and exit 2. Start each label with an ASCII letter or digit and use only ASCII letters, digits, `.`, `_` and `-` (64 characters maximum). Run only one command per label at a time.

| Step | Command | What it does |
| --- | --- | --- |
| 1 | `rexw submit --label L --agent A --cwd DIR --prompt-file F [--result PATH] [--session S] -- <agent args>` | Confirms event delivery, then opens a block below the caller or the selected session's focused block. Waits for `idle` (a settle delay for Cursor), then sends the task and result instructions. |
| 2 | `rexw wait L [--timeout 480]` | On `idle`, `done`, `quiet` or `working` with `timed_out: true`, run `check`. On `error`, inspect the screen first, then `check`. Answer `blocked` once. On `exited`, run `finish`. Clearing a status does not end the wait. |
| 3 | `rexw check L` | Reads process facts (CPU, child processes, file changes) and returns `active`, `quiet`, `blocked` or `exited`. |
| 4 | `rexw closeout L` | Always ask a live, quiet worker, even if a result exists. Check `state` and `wait.state` first. If `blocked`, answer instead of closing. If `exited`, finish. Both can return `refused`. On timeout, run `check`. Otherwise finish on `answered`, ask again on `no_valid_result`, or stop asking and finish on `unresponsive` (3 asks). |
| 5 | `rexw finish L [--keep]` | Validates the result, compares it with the git diff since submit and closes the block and recorder. `--keep` only validates and reports. The worker stays unfinished and recording until you run `finish` without `--keep`. |

`rexw ls` lists every worker across sessions. Match the session ID, block ID and worktree before resuming an unfinished worker. `submit` resolves session labels to IDs so a rename does not change the target.

Model and effort are the agent's own CLI flags, passed after `--`.

## Worked example

```bash
git worktree add ../myrepo-fix-parser -b fix/parser
printf 'Fix the off-by-one in src/parser.py and add a test.\n' > /tmp/task.md

rexw submit --label fix-parser --agent claude --cwd ../myrepo-fix-parser \
  --prompt-file /tmp/task.md -- --model <model-id>
rexw wait fix-parser        # on timeout, check even if still working
rexw check fix-parser       # "active" -> wait again; "quiet" -> close out
rexw closeout fix-parser    # "answered", "status": "done"
rexw finish fix-parser      # result + diff report; block closed
```

If `wait`, `check` or `closeout` reports `blocked`, read `blocked_msg`. Check `blocked_at` and inspect `rex capture -s <session> -b <block_id> --trim` if the message is missing or repeated. Identical text can belong to a new question. Answer only a confirmed pending request:

```bash
printf '%s\n' 'yes, use the existing fixture' | rex send -s <session> -b <block_id> --submit
```

## Result file

The worker writes one JSON object with exactly six fields: `status` (`done`, `waiting_on_input` or `not_finished`), `what_was_done`, `what_was_changed` (file paths or commit SHAs), `issues_hit`, `what_was_not_done`, `how_it_was_checked`. Use a separate path per worker. An unchanged file from before the last send is not a reply. The worker must rewrite the file when asked. `finish` reports `changed_but_unclaimed` and `claimed_but_unchanged` to point at gaps. Review all of `diff.changed`, including claimed untracked files. Read those directly because `git diff` omits them. Without a starting commit, `finish` reports no diff comparison.

## State directory

```
${XDG_STATE_HOME:-~/.local/state}/rexw/<label>/
├─ worker.json     session, block id, agent, cwd, result path, start HEAD, recorder pid, close-out count
├─ events.jsonl    every `rex events` line, time-stamped by the recorder
├─ events.ready    recorder saw a live event for this session
├─ recorder.log    recorder stdout/stderr
├─ result.json     the worker's result file (unless --result moved it)
└─ screen.txt      last screen, captured by `finish` when no valid result exists
```

The state root and worker directories are owner-only. If you use `--result` outside them, choose a private directory. After compaction, compare `rexw ls` with `rex session inspect --json` and the assignment. If you cannot identify the worker, ask before sending input or closing anything.

## Known limits

- Rex cannot read status on demand or replay missed events. Before `rex run`, `submit` uses read-only `rex api call -s SESSION session.view` calls to trigger client attachment events. It waits for the recorder to see a session event. Always run `finish` to stop recording.
- Rex has no heartbeat. A hung worker stays `working`. Run `check` after a timeout. Both `wait` and `closeout` accept positive timeouts up to 480 seconds. A 530-second command limit also covers process checks and file scans.
- `idle` does not mean finished. `closeout` exists for this.
- Cursor CLI does not report status; `wait` and `check` fall back to process facts.
- `rex send` gives no delivery receipt. After you answer a blocked worker, `wait` again and confirm the state moved.
