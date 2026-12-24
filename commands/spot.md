---
description: Render a per-line Sunbeam attention heatmap for a file or your workspace CLAUDE.md/AGENTS.md rules
argument-hint: "[file | --rules] [--query \"...\"] [--hot-only | --all]"
allowed-tools: Bash
---

Run `PYTHONSAFEPATH=1 python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sunbeam_cli.py" spot $ARGUMENTS` (handled locally in zero LLM turns when invoked as `/sunbeam:spot`).

Examples:
- `/sunbeam:spot` or `/sunbeam:spot --rules` — X-ray your workspace `CLAUDE.md`, `AGENTS.md`, and `.claude/rules/*.md`
- `/sunbeam:spot src/auth.py` — overall importance heatmap of a file
- `/sunbeam:spot src/auth.py --query "JWT expiry check"` — goal-directed attention heatmap

User arguments: `$ARGUMENTS`
