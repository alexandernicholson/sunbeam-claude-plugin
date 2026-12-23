---
description: Instant Sunbeam compaction — creates a lean resumable session fork (runs locally with zero LLM tokens)
argument-hint: "[--keep-turns N | --budget 0.18 | --query <focus> | --keep-history | <session-uuid>]"
disable-model-invocation: true
allowed-tools: Bash
---

Run `PYTHONSAFEPATH=1 python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sunbeam_cli.py" compact` with the user's arguments below.

Safety rules:
- Parse the user's arguments carefully: keep each flag and value as **individually single-quoted** POSIX arguments, keeping the entire multi-word text after `--query` as ONE single-quoted argument (e.g. `'--query' 'preserve auth bug'`). Never execute unquoted shell metacharacters like `;`, `&`, `|`, `$(...)`, or backticks.
- The original session is never modified; Sunbeam always creates a brand-new forked session with a native `compact_boundary` and preserved recent turns.

User arguments: `$ARGUMENTS`

Display the formatted panel verbatim inside a fenced code block so box alignment is preserved, and clearly show the `claude --resume <new-uuid>` command so the user can switch into the compacted session immediately.
