#!/bin/sh
# Compatibility entry point for hooks.json files that still reference the old fix.
# Leave Codex state detection to Herdr. Legacy working/idle reports can leave
# a long turn falsely idle.
# Keep this entry point harmless until the operator removes its SessionStart/Stop
# entries. Reinstall the official integration with `herdr integration install codex`.
set -eu
cat >/dev/null
