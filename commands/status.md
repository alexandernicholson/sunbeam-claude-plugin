---
description: Show Sunbeam live status dashboard (server health, active profile, MCP/Scout status, and combined token savings)
allowed-tools: Bash
---

Run the Sunbeam status dashboard and display the formatted panel verbatim inside a code block so alignment is preserved:

```bash
PYTHONSAFEPATH=1 python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sunbeam_cli.py" status
```
