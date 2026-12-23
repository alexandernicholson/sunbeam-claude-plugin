---
description: Estimate reclaimable tokens or shake bulky historical tool outputs into a lean fork (runs locally with zero LLM tokens)
argument-hint: "[--estimate | --keep-turns N | --budget 0.22 | --query <focus> | <session-uuid>]"
disable-model-invocation: true
allowed-tools: Bash
---

Run `PYTHONSAFEPATH=1 python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sunbeam_cli.py" shake` with the user's arguments below.

Safety rules:
- Parse the user's arguments carefully: keep each flag and value as **individually single-quoted** POSIX arguments, keeping the entire multi-word text after `--query` as ONE single-quoted argument (e.g. `'--query' 'preserve auth bug'`). Never execute unquoted shell metacharacters like `;`, `&`, `|`, `$(...)`, or backticks.
- Never pass `--in-place` for the currently active live session — always use the default safe fork mode (`--fork`) or `--estimate` inside an active Claude Code chat.

User arguments: `$ARGUMENTS`

Display the formatted panel verbatim inside a fenced code block so box alignment is preserved, and highlight the `claude --resume <new-uuid>` command when a fork is created.
