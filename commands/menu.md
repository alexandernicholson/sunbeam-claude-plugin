---
description: Interactive mouse & arrow-key Sunbeam control center inside Claude Code
allowed-tools: AskUserQuestion, Bash
---

Present Claude Code's native interactive selector using `AskUserQuestion` so the user can control Sunbeam with arrow keys or mouse clicks (zero flag memorization):

Ask one question: **"Sunbeam Control Center — what would you like to do?"** with these exact 4 options:
1. `Instant Compact session (fast fork, keeps recent turns)`
2. `Shake older tool outputs (estimate & shrink history)`
3. `Switch preset (balanced / aggressive / light / compaction-only)`
4. `Toggle Sunbeam, Instant Reload, or live StatusLine`

After the user selects an option:
- **Instant Compact:** run `PYTHONSAFEPATH=1 python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sunbeam_cli.py" compact` and display the box verbatim (copies `/resume <id>` to clipboard — Paste + Enter switches in-place; or run `/sunbeam:compact` directly for automatic zero-LLM in-place reload).
- **Shake:** run `PYTHONSAFEPATH=1 python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sunbeam_cli.py" shake --estimate`, show the reclaimable estimate, and ask with `AskUserQuestion` (2 options: `Create shaken fork now`, `Keep current session`) whether to run `sunbeam_cli.py shake`.
- **Switch preset:** ask with `AskUserQuestion` (exact 4 options: `balanced (Recommended)`, `aggressive`, `light`, `compaction-only`), then pass ONLY the bare preset slug (`balanced`, `aggressive`, `light`, or `compaction-only`) via `PYTHONSAFEPATH=1 python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sunbeam_cli.py" config preset '<slug>'`.
- **Toggle / Reload / StatusLine:** ask with `AskUserQuestion` (exact 4 options: `Inspect Instant Reload backend (/sunbeam:reload)`, `Install live StatusLine (wraps existing)`, `Uninstall StatusLine`, `Toggle Sunbeam On/Off`), then execute the matching `sunbeam_cli.py` subcommand (`reload status`, `statusline install`, `statusline uninstall`, or `config on`/`off`).

Always pass user values as individually single-quoted POSIX arguments and display formatted boxes verbatim inside fenced code blocks.
