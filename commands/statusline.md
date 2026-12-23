---
description: Install, uninstall, or preview Sunbeam's live responsive Claude Code statusLine
argument-hint: "[install | uninstall | preview]"
disable-model-invocation: true
allowed-tools: Bash
---

Run `PYTHONSAFEPATH=1 python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sunbeam_cli.py" statusline` with the user's arguments below (`install`, `uninstall`, or `preview`).

Safety rule: pass each argument as an individually single-quoted POSIX token.

User arguments: `$ARGUMENTS`

Display the output verbatim inside a fenced code block.
