---
description: Fold a specific file on demand with Sunbeam for a given query
argument-hint: <file-path> <query>
allowed-tools: Bash
---

Use Sunbeam to extract only the relevant lines and enclosing AST dependencies from the requested file:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sunbeam_cli.py" fold $ARGUMENTS
```
