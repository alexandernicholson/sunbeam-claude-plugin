# Sunbeam Claude Code Plugin

Attention-trained context folding and compaction anchoring for **Claude Code** via a live `sunbeam-server` `/v1/fold` endpoint.

Works out of the box with flagship defaults (**`balanced`** preset): shrinks verbose `Read`, `Bash`, and `Grep` outputs by **75–85%** while preserving enclosing AST definitions (`def`/`class`/`import`) and **100% upstream Anthropic prompt-cache hits**, automatically tightens under context pressure, and anchors verbatim high-signal evidence across `/compact` and auto-compact.

## Highlights

- **Zero dependencies:** Pure Python 3 standard library — no `npm install` or `pip install`.
- **Adaptive Context-Pressure Folding (`PostToolUse`):**
  - Folds verbose `Read`, `Bash`, and `Grep` outputs (`≥100` lines, `22%` budget at `high` effort by default).
  - Monitors session size via `transcript_path` (`<0.1 ms`) and automatically shifts into tighter adaptive mode (`14%` budget, `≥60` lines) once context passes `160k` tokens — delaying lossy auto-compaction without ever mutating earlier turns.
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
/sunbeam:config set url http://127.0.0.1:8091
/sunbeam:status
```

### Authenticated endpoints

Use any compatible Sunbeam endpoint, at the host root or under any prefix.
Authentication uses only `SUNBEAM_URL` and `SUNBEAM_API_KEY`, or the URL and
API key saved by the terminal setup wizard. No hostname or prefix determines
authentication.

For an existing installation, refresh the marketplace and update to **0.2.2**:

```bash
claude plugin marketplace update sunbeam-marketplace
claude plugin update sunbeam@sunbeam-marketplace
```

For example, set the URL and enter the key privately in your terminal:

```bash
export SUNBEAM_URL="https://fold.example.org/context"
printf 'Sunbeam API key: '
read -rs SUNBEAM_API_KEY
printf '\n'
export SUNBEAM_API_KEY
```

Alternatively, run `python3 scripts/sunbeam_cli.py setup` to save both settings
without putting a key into shell history. Never paste API keys into chat.

Restart Claude Code and run `/sunbeam:status`. With a key configured, status
and config send a no-body `GET {root}/v1/fold` with `Authorization: Bearer …`
and require exactly **HTTP 204**. They never submit an inference document,
follow redirects, or fetch server metrics; savings come from local plugin
history. The status panel shows `Authentication: Bearer · GET /v1/fold · HTTP 204`.

URLs ending in `/v1`, `/v1/fold`, `/v1/spotlight`, or trailing slashes normalize
to the same root. For example, `https://fold.example.org/context/v1/fold`
uses `https://fold.example.org/context` as its root; `https://fold.example.org`
works equally well without a prefix.

Bearer credentials require **HTTPS**, except for actual loopback addresses
and `localhost`. Uncredentialed native servers can still use HTTP on a LAN;
without a key, status uses `/health` and `/metrics` and displays model details.
Changing a saved URL clears its old key. A different `SUNBEAM_URL` never
inherits the saved endpoint's key: explicitly provide `SUNBEAM_API_KEY` for
the new endpoint.

If status reports HTTP 401, check the configured key; for 403, request access
from your administrator; for 429, wait before retrying. Redirects, HTTP 404/405,
or a response other than 204 mean you should check the final URL and prefix.
Keys and remote error details are never printed.

### Option 2 — Single-Session Test (No Install)
```bash
git clone https://github.com/alexandernicholson/sunbeam-claude-plugin.git
SUNBEAM_URL="http://127.0.0.1:8091" \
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
