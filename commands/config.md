---
description: View or configure Sunbeam presets, server URL, folding tools, exit auto-shake, and compaction (runs locally with zero LLM tokens)
argument-hint: "[show | preset <balanced|aggressive|light|compaction-only> | set <key> <value> | on | off | reset]"
disable-model-invocation: true
allowed-tools: Bash
---

Run `PYTHONSAFEPATH=1 python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sunbeam_cli.py" config` with the user's arguments below.

Safety rules:
- Parse the user's arguments into discrete tokens and pass each token **individually single-quoted** (never pass unquoted shell metacharacters like `;`, `&`, `|`, `$(...)`, or backticks).
- If the user asks to configure a key (`api_key`, `api-key`, or `token`), advise them to set `SUNBEAM_API_KEY` in their environment or run `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sunbeam_cli.py" setup` directly in their terminal instead of typing secrets into chat.

User arguments: `$ARGUMENTS`

Display the formatted configuration panel verbatim inside a fenced code block so box alignment is preserved. If no arguments were provided and the user wants to adjust settings, ask which preset or key they want to change and apply it with `sunbeam_cli.py config`.
