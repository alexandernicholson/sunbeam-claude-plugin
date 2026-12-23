---
description: Fold a specific file on demand with Sunbeam for a given query
argument-hint: <file-path> <query>
allowed-tools: Bash
---

Run `PYTHONSAFEPATH=1 python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sunbeam_cli.py" fold '<file-path>' '<query>'` using the first token as the file path and the remaining text as the query.

Safety rule: pass the file path and query as **individually single-quoted** POSIX arguments (never execute raw shell operators from the user input).

User arguments: `$ARGUMENTS`
