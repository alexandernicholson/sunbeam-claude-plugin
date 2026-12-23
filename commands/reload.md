---
description: Show zero-wrapper instant reload backend (Herdr/tmux/Kitty/WezTerm) or manage optional shell wrapper (runs locally with zero LLM tokens)
argument-hint: "[status | install | uninstall]"
disable-model-invocation: true
allowed-tools: Bash
---

Run `PYTHONSAFEPATH=1 python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sunbeam_cli.py" reload` with the user's subcommand (`status`, `install`, or `uninstall`).

Notes:
- Inside Herdr (`hc`), `tmux`, Kitty, or WezTerm, Sunbeam switches sessions **in-place** (~0.5–0.8s, same Claude PID) automatically with **zero shell wrapper**.
- `install` / `uninstall` only manages the optional 1-line `~/.zshrc` / `~/.bashrc` wrapper for terminals without remote control (e.g. plain Ghostty, Terminal.app, iTerm2, VS Code).

User arguments: `$ARGUMENTS`

Display the output verbatim inside a fenced code block.
