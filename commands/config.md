---
description: View or configure Sunbeam presets, server URL, context thresholds, and compaction anchor
argument-hint: "[show | preset <balanced|aggressive|light|compaction-only> | set <key> <value> | on | off | reset]"
allowed-tools: Bash
---

Run the Sunbeam configuration interface with the user's arguments and display the formatted configuration panel verbatim inside a code block so alignment is preserved:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sunbeam_cli.py" config $ARGUMENTS
```

If the user called `/sunbeam:config` with no arguments and wants to change settings interactively, ask them which preset or setting they'd like to adjust (e.g., server URL, preset, budget, context threshold, or compaction anchor) and apply it with `sunbeam_cli.py config ...`.
