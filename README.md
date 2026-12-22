# Sunbeam Claude Code Plugin

Attention-trained line-scoring and context-folding for **Claude Code** via a live [`sunbeam-server`](https://github.com/alexandernicholson) `/v1/fold` endpoint.

Automatically folds verbose `Read`, `Bash`, and `Grep` tool outputs at tool-return time—before they enter Claude's conversation history—shrinking noisy context by **70–85%** while preserving enclosing AST definitions (`def`/`class`/`import`), exact line continuity, and **100% upstream LLM prompt-cache hits** (earlier turns are never mutated).

## Features

- **Zero dependencies:** Pure Python 3 standard library (`urllib`, `json`, `hashlib`) — no `npm install` or `pip install`.
- **Intent-aware folding:** Captures your latest prompt via `UserPromptSubmit` so `PostToolUse` folds `Read`, `Bash`, and `Grep` results directly for your active task.
- **Shape-preserving `updatedToolOutput`:** Preserves Claude Code's native `tool_response` schema across `Bash`, `Read`, and `Grep`.
- **Zoom-in friendly:** Automatically bypasses explicit narrow `Read(offset, limit)` calls (`limit <= SUNBEAM_MIN_LINES`) so Claude can always inspect any omitted hunk cleanly.
- **Two-tier abstention:** Honors Sunbeam's calibrated `no_hits` and `dep_skeleton` abstention tiers.
- **Fail-open safety:** If `sunbeam-server` is unreachable, times out, or `SUNBEAM_DISABLED=1`, the hook silently returns unmodified output.
- **PrefixLM KV-cache reuse:** Forwards `x-session-id` so `sunbeam-server` reuses cached document KV states across queries.
- **Slash commands:** `/sunbeam:status` (server health + local compression savings) and `/sunbeam:fold <file> <query>`.

## Installation

### Option 1 — Install via Claude Code Marketplace (Recommended)
```bash
claude plugin marketplace add alexandernicholson/sunbeam-claude-plugin
claude plugin install sunbeam@sunbeam-marketplace
```

### Option 2 — Load Directly for a Single Session
```bash
git clone https://github.com/alexandernicholson/sunbeam-claude-plugin.git
SUNBEAM_URL="http://<your-sunbeam-host>:8091" \
  claude --plugin-dir ./sunbeam-claude-plugin
```

## Configuration (Environment Variables)

| Variable | Default | Description |
|---|---|---|
| `SUNBEAM_URL` | `http://127.0.0.1:8091` | Base URL of `sunbeam-server` (supports `/v1/fold` or base URL) |
| `SUNBEAM_EFFORT` | `high` | Matryoshka exit depth: `low` (`L12`), `med`, or `high` (`L16`) |
| `SUNBEAM_BUDGET` | `0.25` | Fraction of lines to retain (`0.05`–`0.95`) |
| `SUNBEAM_MIN_LINES` | `120` | Minimum output line count before folding triggers |
| `SUNBEAM_TIMEOUT_MS` | `10000` | HTTP request timeout in milliseconds (fail-open on timeout) |
| `SUNBEAM_API_KEY` | *(empty)* | Optional Bearer token if your server requires auth |
| `SUNBEAM_DISABLED` | `0` | Set to `1` to temporarily bypass folding |
| `SUNBEAM_DEBUG` | `0` | Set to `1` to print hook diagnostics to stderr |

## Running Tests

```bash
python3 -m unittest discover -s tests -v
claude plugin validate .
```

## License

Apache-2.0
