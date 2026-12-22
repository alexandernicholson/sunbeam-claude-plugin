# Sunbeam Claude Code Plugin

Attention-trained context folding and compaction anchoring for **Claude Code** via a live `sunbeam-server` `/v1/fold` endpoint.

Works out of the box with flagship defaults (**`balanced`** preset): shrinks verbose `Read`, `Bash`, and `Grep` outputs by **75–85%** while preserving enclosing AST definitions (`def`/`class`/`import`) and **100% upstream Anthropic prompt-cache hits**, automatically tightens under context pressure, and anchors verbatim high-signal evidence across `/compact` and auto-compact.

## Highlights

- **Zero dependencies:** Pure Python 3 standard library — no `npm install` or `pip install`.
- **Adaptive Context-Pressure Folding (`PostToolUse`):**
  - Folds verbose `Read`, `Bash`, and `Grep` outputs (`≥100` lines, `22%` budget at `high` effort by default).
  - Monitors session size via `transcript_path` (`<0.1 ms`) and automatically shifts into tighter adaptive mode (`14%` budget, `≥60` lines) once context passes `160k` tokens (aligned with `omp`'s ~80% high-context band) — delaying lossy auto-compaction without ever mutating earlier turns.
  - Respects explicit narrow `Read(offset, limit)` zoom-ins so Claude can always inspect any omitted hunk.
- **Sunbeam Compaction Anchor (`PreCompact` → `SessionStart[compact]`):**
  - Right before `/compact` or auto-compact, scores your transcript against your active task prompt via Sunbeam `/v1/fold` and re-injects the verbatim top evidence lines (file paths, symbols, line numbers, errors) immediately after compaction.
- **Human-Focused Configuration (`/sunbeam:config` & `setup` wizard):**
  - Clean persistent config at `~/.config/sunbeam-claude-plugin/config.json` (mode `0600`) — no `.zshrc` editing required.
  - One-word presets (`balanced`, `aggressive`, `light`, `compaction-only`), friendly key aliases, instant `/sunbeam:config on|off`, and live `/sunbeam:status` dashboard.
- **Fail-Open Safety:** If `sunbeam-server` is unreachable or times out, Claude Code seamlessly receives unmodified tool output.

## Installation

### Option 1 — Claude Code Marketplace (Recommended)
```bash
claude plugin marketplace add alexandernicholson/sunbeam-claude-plugin
claude plugin install sunbeam@sunbeam-marketplace
```
Then inside Claude Code, point Sunbeam at your server once (saved persistently):
```text
/sunbeam:config set url http://<your-sunbeam-host>:8091
/sunbeam:status
```

### Pantheon gateway

If your organization uses Pantheon, use its Claude Code setup page to install
the plugin. For an existing installation, refresh the marketplace and update:

```bash
claude plugin marketplace update sunbeam-marketplace
claude plugin update sunbeam@sunbeam-marketplace
```

After setting `PANTHEON_API_URL` (ending in `/ai`) and `PANTHEON_API_KEY`
in your shell profile, add:

```bash
export SUNBEAM_URL="${PANTHEON_API_URL}/sunbeam"
export SUNBEAM_API_KEY="$PANTHEON_API_KEY"
```

Restart Claude Code and run `/sunbeam:status`. The authenticated
`GET /ai/sunbeam/v1/fold` probe sends no document and uses no inference
credits. Pantheon does not expose fleet metrics; the savings shown are
from your local plugin history. Never paste API keys into chat.

### Option 2 — Single-Session Test (No Install)
```bash
git clone https://github.com/alexandernicholson/sunbeam-claude-plugin.git
SUNBEAM_URL="http://<your-sunbeam-host>:8091" \
  claude --plugin-dir ./sunbeam-claude-plugin
```

### Option 3 — Interactive Terminal Setup Wizard
```bash
python3 scripts/sunbeam_cli.py setup
```

## Slash Commands

| Command | Description |
|---|---|
| `/sunbeam:status` | Aesthetic live status dashboard (server health, active profile, visual compression meter & tokens saved) |
| `/sunbeam:config` | View & edit persistent settings or switch presets (`balanced`, `aggressive`, `light`, `compaction-only`) |
| `/sunbeam:fold <file> <query>` | Fold any file on demand with Sunbeam |

### Presets

| Preset | Live Folding | Context Trigger / Adaptive | Compaction Anchor |
|---|---|---|---|
| **`balanced`** *(default)* | `22%` budget · `≥100` lines · `high` | Always on · tightens at `160k` tok (`14%` / `≥60` ln) | **On** (`12%`) |
| **`aggressive`** | `15%` budget · `≥60` lines · `high` | Always on · tightens at `64k` tok (`10%` / `≥40` ln) | **On** (`10%`) |
| **`light`** | `28%` budget · `≥140` lines · `high` | Waits until `64k` tok · tightens at `160k` tok (`16%`) | **On** (`12%`) |
| **`compaction-only`** | Off (leaves tool outputs raw) | — | **On** (`14%`) |

### Quick Config Examples
```text
/sunbeam:config preset light
/sunbeam:config set min-context 64k
/sunbeam:config set budget 20
/sunbeam:config set effort low
/sunbeam:config off
/sunbeam:config reset
```

### Environment Variable Overrides
Any setting can still be overridden per session via environment variables (`SUNBEAM_URL`, `SUNBEAM_API_KEY`, `SUNBEAM_EFFORT`, `SUNBEAM_BUDGET`, `SUNBEAM_MIN_LINES`, `SUNBEAM_MIN_CONTEXT_TOKENS`, `SUNBEAM_HIGH_CONTEXT_TOKENS`, `SUNBEAM_HIGH_CONTEXT_BUDGET`, `SUNBEAM_COMPACT_ANCHOR`, `SUNBEAM_TOOLS`, `SUNBEAM_TIMEOUT_MS`, `SUNBEAM_DISABLED`).

## Running Tests

```bash
python3 -m unittest discover -s tests -v
claude plugin validate .
```

## License

Apache-2.0
