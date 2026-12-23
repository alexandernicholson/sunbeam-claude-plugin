---
description: List or restore SHA-256-verified backups saved before automatic exit shakes (runs locally with zero LLM tokens)
argument-hint: "[--list | <session-uuid>]"
disable-model-invocation: true
allowed-tools: Bash
---

Run `PYTHONSAFEPATH=1 python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sunbeam_cli.py" restore` with the user's arguments below.

Safety rules:
- Parse the user's arguments into discrete tokens and pass each token **individually single-quoted** (never execute unquoted shell metacharacters like `;`, `&`, `|`, `$(...)`, or backticks).

User arguments: `$ARGUMENTS`

Display the formatted output verbatim inside a fenced code block so alignment is preserved.
