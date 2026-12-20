# rexhub: one worker in a Rex block

`rexhub` lets a main agent hand one bounded task to one sub-agent (Claude Code, Codex, Pi or Cursor CLI), running in its own [Rex](https://superlogical.com/rex) block, and get a checked result back. The `rexhub` skill teaches an agent the loop; this page is for the person setting it up.

## Prerequisites

- **Superlogical Rex**, installed by your dotfiles, not by this kit. Tested with Rex 1.0.1, API revision 31. Check `rex version --json` for `rex_version`. Debian ships an unrelated Perl tool named `rex`.
- Run inside a **local Rex session** or pass `--session <target>` to `submit`. `rexhub` compares Rex PIDs with local `/proc`. Leave `REX_SERVER` unset or use a local Unix socket path such as `unix:///run/rex/server.sock`. Host labels, network addresses and `-S` are unsupported. Do not use a forwarded socket.
- Headless mode needs Bash and GNU `timeout`. Tested with Claude Code 2.1.353, Codex 0.179.0 and Pi 1.10.0.
- Interactive agents that report their own status (OSC 7501): Claude Code 2.1.295+, Codex rust-v0.163.0+, Pi 1.1.0+. `cursor-agent` varies by build. Check `cursor-agent --version`.
- Linux with `/proc`. List at least one harness under `global:` in `~/.shared-llm.yaml` and run `just update`. With `global: []`, a destination can get the skill but not the executable. To skip the copy, add `extensions/common/rexhub` to `exclude:`.
- Do not run `rex skill setup`. It writes `~/.claude/settings.json` and `~/.codex/hooks.json`, which this kit and your dotfiles manage.

Run `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py <subcommand>` directly. The kit does not put `rexhub` on `PATH`.

## Choose a mode

Commands return one JSON object. Runtime errors include `error` and exit 1. Argument errors print usage on stderr and exit 2. Write the prompt as UTF-8. Set a deadline before submitting.

Choose a short descriptive name for `submit <name>` or `submit --label <name>`. Start with an ASCII letter or digit and use only ASCII letters, digits, `.`, `_` and `-` (59 characters maximum). `submit` adds four random hex digits, so you can reuse a name without losing earlier workers. Use the full `label` from the JSON reply, such as `fix-parser-7f3a`, for every later command, including `submit --continue`. Run one command per label at a time. `rexhub ls` lists all workers, including finished ones.

Use the default **headless** mode for a task that can run unattended in a trusted worktree. The block holds a plain shell. Each turn starts one CLI process with the prompt on stdin. `rexhub` waits for its exit, not Rex activity. Use `--mode interactive` when you need to see and answer dialogs, use custom CLI options or supervise permissions. Cursor only supports interactive mode and defaults to it.

## Headless turns

Run this inside Rex. Outside Rex, choose a local session with `rex ls` or create one with `rex new workers`. Add `--session workers` before `--` on submit.

```bash
worker=~/.shared-llm/generated/extensions/common/rexhub/rexhub.py
git worktree add ../myrepo-fix-parser -b fix/parser
printf 'Fix the off-by-one in src/parser.py and add a test.\n' > /tmp/task.md
reply=$("$worker" submit fix-parser --agent claude --cwd ../myrepo-fix-parser \
  --prompt-file /tmp/task.md --limit 1800 -- --model claude-haiku-5-5)
label=$(jq -er '.label' <<<"$reply")
"$worker" wait "$label"
"$worker" finish "$label" --keep

# Optional follow-up before closing. Wait for the first turn to exit first.
printf 'Does the fix cover an empty input? Add that test if needed.\n' > /tmp/next.md
"$worker" continue "$label" --prompt-file /tmp/next.md
"$worker" wait "$label"
"$worker" finish "$label"
```

`submit --mode headless` makes the default explicit. `--limit` sets the process limit in seconds, initially 1800. `continue` inherits it unless you supply a new one. GNU `timeout` sends TERM at the deadline and KILL ten seconds later if necessary. `check` reports the timeout PID, CPU seconds, descendant count, exit code and log path. Its `verdict` is `active` when it sees a live turn process, `quiet` when it sees none and `exited` when the block or shell is gone. Low CPU use does not end a turn.

Read `state` from `wait` or `check`:

- `working`: the turn is still pending. `wait` returns after at most 100 seconds even for a larger `--timeout`. If `timed_out: true` accompanies `working`, repeat `wait`. The turn deadline has not fired.
- `done`: the process exited zero, the agent reported success and the result has the current token. Check `status` for the task outcome. `done` can still mean the agent needs input. Skip `closeout`.
- `needs_result`: read `result_errors`. For a missing or stale result, run `closeout <label>`. It resumes the same session and requests the file with the latest token. It waits like `wait`. If the answer is already valid it sends nothing. The third unanswered ask returns `closeout: unresponsive`. Stop asking. Both `ls` and `check` show `closeout_count`.
- `failed` or `timed_out`: inspect `exit_code`, `reason`, `tail` and the log. Codes 124 and 137 mean the turn timed out. Ctrl+C in the block stops the turn with `reason: interrupted` and exit code 130. A file alone cannot establish success. The shell stays open for a new instruction. `exited` means the block or shell ended before the turn reported its exit.

`session` names the Rex session. `session_id` is the agent conversation. `continue` checks saved history first, then uses `claude --resume ID`, `codex exec resume ID` or `pi --session FILE` in the same block and directory. Pi also needs a matching ID in the file. An ID alone is not proof of saved history. If delivery is uncertain or history is missing, inspect the block and log. Never paste a prompt into the headless shell or automatically resend it. `submit --continue` is only for interactive startup.

`finish --keep` checks the file and compares all changes since submit. Plain `finish` closes the block after the turn. If the human chooses to stop early, use `finish <label> --force`. It signals the `timeout` process group and waits for it to disappear. If the runner or block is already gone without a recorded exit, `finish` can still close the worker with `exit_code: null`. Check `forced`, `closed` and any `error` before reusing the worktree. Track detached jobs separately. Use `ls` to match the label, block, session and worktree before recovering a worker.

### Headless permissions

Use trusted worktrees only. CLI print mode can skip folder trust dialogs. After `--`, pass `--model NAME`, Claude `--effort LEVEL`, Codex `-m NAME` or `-c model_reasoning_effort=LEVEL`, or Pi `--provider NAME` and `--thinking LEVEL`. Other CLI options require interactive mode.

- Claude runs `-p --output-format stream-json --verbose --permission-mode dontAsk --permission-prompts none`. `--allowedTools` adds `Edit(./**)`, `Write(./**)`, `Bash(python3 -m pytest *)`, `Bash(pytest *)`, `Bash(just test)`, `Bash(npm test *)` and `Bash(sleep *)`. List the required commands in the prompt and run them separately. To allow extra commands, repeat `--allow-tool` before `--` on `submit`, for example `--allow-tool 'Bash(npm install)' --allow-tool 'Bash(npm run *)'` or `--allow-tool 'Bash(make *)'`. These rules apply to all turns of this headless Claude worker. Prefer an exact command like `Bash(npm run build)` over a wildcard. Other calls that would prompt are denied. These rules are not an OS sandbox.
- Codex runs `exec --json --approve-for-me`. This selects workspace-write and routes approval requests to an automatic reviewer. On a sandbox denial the agent can request approval for the specific command. The reviewer can authorize execution outside the sandbox. Use interactive mode if a person must decide.
- Pi runs `-p --mode json --no-extensions --no-mcp --no-approve` with its default read, bash, edit and write tools. `--no-approve` ignores project-local configuration. It does not sandbox shell commands.

## Interactive commands

`NAME` is the name you choose. `L` is the full `label` returned by `submit`.

| Step | Command | What it does |
| --- | --- | --- |
| 1 | `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py submit NAME --mode interactive --agent A --cwd DIR --prompt-file F [--result PATH] [--session S] -- <agent args>` | Confirms event delivery, then opens a block below the caller or the selected session's focused block. Waits for `idle` (a settle delay for Cursor without status). Checks again before sending the task and result instructions. On `blocked`, saves the task and returns `prompt_sent: false`. Answer the startup dialog, then run `submit --continue L`. |
| 2 | `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py wait L [--timeout 100]` | On `working` with `timed_out: true`, call `wait` again. On `idle`, `done` or `quiet`, run `check`. On `error`, inspect the screen first, then `check`. Answer `blocked` once. On `exited`, run `finish`. Clearing a status does not end the wait. |
| 3 | `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py check L` | Reads current status and process facts (CPU, child processes, file changes). Returns `active`, `quiet`, `blocked` or `exited`. A worker reporting `working` stays `active` even while waiting for I/O. |
| 4 | `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py closeout L [--timeout 100]` | Always ask a live, quiet worker, even if a result exists. Check `state` and `wait.state` first. If `blocked`, answer instead of closing. If `exited`, finish. `working` also returns `refused` before sending. Wait again. On `answered`, keep the answer even if `wait.timed_out` is true. In that case run `check` and finish once quiet, without asking again. After `no_valid_result`, wait for quiet and check `finish L --keep` for a late answer before retrying. Stop asking at `unresponsive` (3 asks). |
| 5 | `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py finish L [--keep or --force]` | Validates the result, compares it with the git diff since submit and closes the block and recorder. `--keep` only validates and reports. On `blocked`, the block and recorder stay open. If the human chooses to stop at the deadline, `--force` interrupts and closes even with a dialog open. Check `forced`, `closed` and `error`. |

`~/.shared-llm/generated/extensions/common/rexhub/rexhub.py ls` lists workers across sessions. Never close a label because `submit` failed. Match the session ID, block ID and worktree to your assignment before resuming or closing. If unsure, ask the owner. If `prompt_sent: false`, check `pending_prompt` in `worker.json`. A saved prompt means you can resume startup. Otherwise use `finish` only for cleanup, not `wait` or `closeout`. If you already asked for closeout before losing context, recover the answer with `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py finish L --keep` and check activity before closing. Do not invalidate a valid answer by asking again.

Model and effort are the agent's own CLI flags, passed after `--`.

By default each command has a 110-second limit. `submit` allows 15 seconds for the event subscription and 80 for readiness. `wait` and the wait inside `closeout` default to 100 seconds. A timed-out `wait` does not stop the worker. Call `wait` again. For a longer `--timeout` (up to 480 seconds), raise the shell tool's timeout too. Allow at least 20 seconds extra for checks and command overhead. Claude Code Bash defaults to 120 seconds and allows up to 600 seconds.

### Interactive example

Run this inside local Rex. Outside Rex, use `rex ls` to choose a session or `rex new workers` to create one. Add `--session workers` before `--` on the initial submit. Later commands use the saved session ID.

```bash
git worktree add ../myrepo-fix-parser -b fix/parser
printf 'Fix the off-by-one in src/parser.py and add a test.\n' > /tmp/task.md

worker=~/.shared-llm/generated/extensions/common/rexhub/rexhub.py
reply=$("$worker" submit fix-parser --mode interactive --agent claude \
  --cwd ../myrepo-fix-parser --prompt-file /tmp/task.md -- --model claude-haiku-5-5)
echo "$reply"  # check for a startup dialog before waiting
label=$(jq -er '.label' <<<"$reply")
"$worker" wait "$label"           # repeat on timeout
"$worker" check "$label"          # active: wait again
"$worker" closeout "$label"       # once quiet
"$worker" finish "$label" --keep  # check for a late question
"$worker" finish "$label"         # report and close
```

If any command reports `blocked`, check `blocked_at` and `blocked_msg`. Inspect `rex capture -s <session> -b <block_id> --trim` before granting permission. Codex 0.179.0 reports `kind: permission` without a message for both `startup/trust` and shell approvals. Pi dialogs can show just the title and use `kind: question`. Identical text can belong to a new question.

For a confirmed free-text prompt, send the answer and then press Enter. Rex 1.0.1 has no `send --submit`. The worker tool uses bracketed paste for multiline tasks and a separate Enter key.

```bash
rex send -s <session> -b <block_id> 'yes, use the existing fixture' &&
  rex send-key -s <session> -b <block_id> enter
```

For a startup dialog (`prompt_sent: false`), ask the human to handle login. Verify the folder and your authority before granting trust. Use `rex send` as above or `rex send-key -s <session> -b <block_id> <key>` for a key prompt. Then run `~/.shared-llm/generated/extensions/common/rexhub/rexhub.py submit --continue "$label"`. It reads the same block's status, waits for `idle` and sends the original task. If still blocked, check the screen before answering again. Proceed to `wait` only after `prompt_sent: true`.

Codex can briefly report `idle` on paste before Enter. `wait` ignores that initial Codex `idle` until it sees `working` for the turn. If the worker needs permission to write its result during closeout, answer and wait for it to settle. Run `finish L --keep` before asking again. A file written after the request with the latest token counts. A pending question or a question newer than the file prevents acceptance. Once quiet, retry `closeout` only if the answer is invalid. A retry after a timeout or permission prompt recognizes a valid reply without spending another attempt.

## Result file

The worker writes one JSON object with exactly seven fields: `status` (`done`, `waiting_on_input` or `not_finished`), `what_was_done`, `what_was_changed` (file paths or commit SHAs), `issues_hit`, `what_was_not_done`, `how_it_was_checked` and `closeout_token`. The five lists contain strings. Headless tasks receive a fresh token on submit and each new instruction. A recovery question reuses that token. In interactive mode the worker starts with an empty token. It must finish its checks before rewriting the file with the random token from the latest question. A later permission prompt, even for a read-back, invalidates that answer. No token means no valid answer, even on exit. Each question reserves one of three attempts before sending. An interrupted send can consume an attempt.

The default is `.rexhub/<label>/result.json` inside the worker's `--cwd`. Keep `.rexhub/` out of commits. `finish` excludes that directory from the Git baseline, changed paths and both mismatch lists. To override the default, give each worker a private `--result` path outside the `rexhub` state tree. `submit` rejects an existing file. `submit` resolves relative paths against `--cwd` and returns the absolute `result_path`.

Check `changed_but_unclaimed` and `claimed_but_unchanged`. `diff.preexisting` lists paths already dirty at submit. Do not credit those changes without separate evidence. Review all of `diff.changed`, including claimed untracked files. Read those directly because `git diff` omits them. Merge claims use the first parent. Without a starting commit, `finish` reports no diff comparison.

## State directory

```
${XDG_STATE_HOME:-~/.local/state}/rexhub/<label>/
├─ worker.json     assignment, pending prompt during startup dialogs, delivery, Git baseline, recorder PID, count and token
├─ turn-N.log      headless progress, diagnostics and answer, also shown in the block
├─ events.jsonl    interactive only: every `rex events` line, time-stamped by the recorder
├─ events.ready    recorder saw a live event for this session
├─ recorder.log    recorder stdout/stderr
└─ screen.txt      last screen, captured by `finish` when no valid result exists
```

The state root and worker directories are owner-only. The headless runner unlinks its private stdin file before starting the agent. It omits user and system message bodies from logs. Native session history still contains prompts. Treat logs and agent replies as private.

In interactive mode plain `finish` attempts to stop the agent, close the block and stop the recorder even when validation, Git or capture fails. Check `error` and `closed` before treating cleanup as complete.

## Interactive limits

- `rexhub` reads current status from the root record of `rex block call program_status` and exit codes from `rex block call process`. The named Codex trust dialog matters only before the first send when no root exists. The recorder distinguishes a new turn from a stale prompt and catches intervening questions. If it dies, `check` reports `recorder_alive: false`. Current state is still available, but a reply across a gap cannot be verified. Once quiet, ask again within the original cap. The next send starts a new recorder.
- Rex has no heartbeat. A hung worker stays `working`. Run `check` periodically during repeated waits. At the task deadline or after three consecutive active checks without task progress, stop and ask the human. A file watcher can keep a worker looking active.
- Claude, Codex and Pi can report `done` while a background job still runs. `check` can then report `quiet`. It samples the terminal child's process tree and worktree, not detached processes. Track required jobs separately. `finish` closes the block but does not stop detached jobs.
- On an external block close, Rex 1.0.1 can send only `block_closed`. An `exited` result with `exit_code: null` means no exit code was observed.
- With `--agent cursor`, the unified Grok Build 2.0.25 reports status as `grok`. `wait` honors `working` even when CPU use is low. With no status it samples process activity instead. Inspect the screen before acting on `quiet`.
- `rex send` gives no delivery receipt. After you answer a blocked worker, confirm the state moved before sending more input.
