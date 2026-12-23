# UpAgent Hub live drill

## Caller isolation (fake provider)

Use the dotfiles-managed `herdr` on `PATH`, version `0.9.5-preview.2026-12-05-47171967debc` or newer. To repeat the check without touching existing sessions:

1. Start with an empty environment, a private HOME, XDG config, runtime, state, cache and data directories, and a disposable Git worktree. Put the test `herdr` and a fake `claude` first on the private `PATH`. Copy no provider credentials. Use `herdr config check` on the kit config.
2. Provision a fresh named server with the [guarded helper](../.shared-llm/public/extensions/common/herdr/lab_session.py). Create a focused caller workspace. Outside Herdr, pass the session explicitly. Inside the caller pane, set no hub overrides. Record the focused pane, terminal, layout, terminal dimensions and shell PID.
3. Run [submit, wait, continue, wait and finish](../.shared-llm/public/extensions/common/upagenthub/README.md) **inside** the caller. The fake writes the requested result and local conversation history, emits matching init and success events, and requires the same ID on resume. Check the file edit and caller snapshot after each turn. Only the worker workspace should disappear on finish.
4. Confirm the caller still accepts commands. Tear down the named session with the helper and verify the private session list matches its initial state.

Passed on the tagged preview (protocol 22): both turns returned `done`, the result validated, and the caller kept its focus, terminal, layout, size and shell. This check did not exercise provider TUIs.

## Earlier real-provider drill

These runs predate the switch from a split to an unfocused workspace. 2026-12-20, Linux x86-64, Herdr `preview-2026-12-05-47171967debc`, protocol 22. The preview ran as `hub-lab` with its own HOME, XDG directories, socket and integrations. Each provider ran alone in a new Git worktree. These results cover the tested builds, not every provider version or terminal layout.

## Results

| Provider | Headless edit and test | Headless follow-up | Visible recall | Closeout and finish |
| --- | --- | --- | --- | --- |
| Claude Code 2.1.353, Haiku 5.5 | Pass | Pass | Match | Valid, TUI exit 0 |
| Codex 0.179.0, GPT-6.3-Astra | Pass | Pass | Match | Valid, TUI exit 130 |
| Pi 1.10.0, GPT-6.3-Astra, low thinking | Pass | Pass | Match | Valid, TUI exit 130 |
| Cursor, unified Grok 2.0.25, Grok 4.7 | Pass with explicit tool permissions | Pass | Match | Valid, TUI exit 0 |
| Antigravity | Not installed | Not run | Not run | Untested |

For each passing run, the two headless processes exited 0 with successful final events and `status: done`. The same label, pane, worktree and native conversation ID covered all three turns. The visible agent answered one fresh closeout question. `finish --keep` validated the result, `ls` showed an open interactive worker with one ask, and `finish` closed it. The child and runner PIDs were gone and all survivor lists were empty. The visible exit is the termination of the TUI **after** the answer. It is not the headless turn's exit code.

## What was checked

1. Start with a committed `color.txt` containing `red` and a `test.sh` that requires `blue`. Ask the agent to replace the color and run `sh test.sh`. Check the seven-field report, test and Git diff. Only `color.txt` should change outside the result directory.
2. Resume headlessly. Ask the agent to choose a random word itself and write the literal only to `word.txt`. Do not repeat it in the follow-up. Generating a hidden value in a shell command made the first Pi attempt impossible to recall, so the repeat specified a literal write.
3. Resume visibly and ask for the word from conversation history without reading the file. Read the pane and compare the answer with `word.txt` **before** asking for closeout. All four matched. Check the new report against both files, including the untracked word file. Both discrepancy lists were empty on the final runs.
4. Stop the private server, delete the lab session, and check for remaining lab processes. Remove the disposable provider profiles.

## Problems found and recovery checks

- Trust, hook review and permission screens held the original prompt. After reviewing the disposable folders and integrations, the operator cleared the dialogs and used `submit --continue` for definitely unsent tasks. Codex reported idle during hook review. A typed, unsent Codex draft also blocked closeout and spent no attempt.
- Cursor returned exit 0 without a successful final event on denied edits. The hub correctly reported failure. The successful run used a trusted test folder and explicit `-- --allow Edit --allow Write --allow 'Bash(sh test.sh)'`. `acceptEdits` alone was insufficient. The hub did not answer a permission prompt or grant these rules automatically.
- An early Claude report mixed descriptions into path claims. The diff flagged the mismatch. The closeout question now asks for bare paths. A clean repeat matched both files.
- The preview emitted a dotted status event name. The adapter now normalizes it. Pi left footer text and terminal modes behind on interrupt. The parent now resets the terminal before the shell returns. A separate plain interactive Pi submit followed by `finish --keep --stop` and headless `continue` succeeded with the original ID and pane.
- A real Pi `--limit 2` run reported `timed_out` and 124. `finish --force` on a working visible Pi interrupted a running sleep, recorded 130 and closed without accepting a report. No late file appeared after the sleep deadline.

The drill used Herdr's socket API and screen reads. It did not test Ovis, remote sockets, or a second simultaneous driver. After the live runs, offline tests covered stricter draft detection, failed launch cleanup, stall sampling and a surviving child after pane loss. Those changes were not rerun against the four live providers.
