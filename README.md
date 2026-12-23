# Sunbeam Claude Code Plugin (`v0.3.1`)

Full-stack, zero-dependency, attention-trained context folding for **Claude Code** via a live `sunbeam-server` (`/v1/fold` & `/v1/spotlight`).

Works **hands-free out of the box** with recall-first flagship defaults (**`balanced`** preset):
1. **Active MCP Spotlight Tools (`.mcp.json`):** 5 zero-dependency stdlib MCP tools (`sunbeam_focus_file`, `sunbeam_ask_many`, `sunbeam_search_repo`, `sunbeam_focus_log`, `sunbeam_shake_session`) that keep raw files out of context and reuse Sunbeam's Prefix-KV cache across follow-up queries.
2. **Auto-Loaded Skill + Read-Only Scout Subagent:** `skills/sunbeam-context/SKILL.md` guides Claude automatically to use Sunbeam tools first and narrow `Read(offset, limit)` before edits; `agents/sunbeam-scout.md` isolates open-ended repo exploration and log triage in a dedicated read-only subagent.
3. **Adaptive `PostToolUse` Folding (`Read`, `Bash`, `Grep`, `WebFetch`, external `mcp__*`):** Shrinks verbose outputs by **75–85%** using live-turn assistant intent, preserves enclosing AST signatures and **100% upstream Anthropic prompt-cache hits**, bypasses explicit narrow `Read(offset, limit)` zoom-ins, and strictly excludes Sunbeam's own MCP tools.
4. **Compaction Anchor + Instant Sunbeam Compact (`/sunbeam:compact`):** Anchors verbatim evidence across `/compact` (`PreCompact` → `SessionStart[compact]`), or creates an instant **1–3 second** compacted session fork (`compact_boundary` + `isCompactSummary` + preserved recent turns) without waiting for an LLM summary.
5. **Automatic Pre-Resume Transcript Shaking (`SessionEnd` + `/sunbeam:shake` + `/sunbeam:restore`):** When a large session (`≥80k` tokens) exits, a detached background worker safely folds bulky historical `tool_result` outputs (keeping recent turns, human prompts, assistant messages, cryptographic `thinking` signatures, and `Edit`/`Write` diffs 100% verbatim) with an automatic SHA-256-verified `.jsonl.gz` undo backup so your next `claude --resume` starts lean automatically.

---

## Installation

### Option 1 — Claude Code Marketplace (Recommended)
```bash
claude plugin marketplace add alexandernicholson/sunbeam-claude-plugin
claude plugin install sunbeam@sunbeam-marketplace
```
For an existing installation, refresh the marketplace and update to **0.3.1**:
```bash
claude plugin marketplace update sunbeam-marketplace
claude plugin update sunbeam@sunbeam-marketplace
```
Then inside Claude Code, point Sunbeam at your server once (saved persistently at `~/.config/sunbeam-claude-plugin/config.json`, mode `0600`):
```text
/sunbeam:config set url http://127.0.0.1:8091
/sunbeam:status
```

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

---

## Authenticated Endpoints

Use any compatible Sunbeam endpoint, at the host root or under any prefix. Authentication uses only `SUNBEAM_URL` and `SUNBEAM_API_KEY`, or the URL and API key saved by the terminal setup wizard. No hostname or prefix determines authentication.

```bash
export SUNBEAM_URL="https://fold.example.org/context"
printf 'Sunbeam API key: '
read -rs SUNBEAM_API_KEY
printf '\n'
export SUNBEAM_API_KEY
```

Alternatively, run `python3 scripts/sunbeam_cli.py setup` to save both settings without putting a key into shell history. Never paste API keys into chat.

Restart Claude Code and run `/sunbeam:status`. With a key configured, status and config send a no-body `GET {root}/v1/fold` with `Authorization: Bearer …` and require exactly **HTTP 204**. They never submit an inference document, follow redirects, or fetch server metrics; savings come from local plugin history. The status panel shows `Authentication: Bearer · GET /v1/fold · HTTP 204`.

URLs ending in `/v1`, `/v1/fold`, `/v1/spotlight`, or trailing slashes normalize to the same root. Bearer credentials require **HTTPS**, except for literal loopback addresses and `localhost`. Uncredentialed native servers can still use HTTP on a LAN; without a key, status uses `/health` and `/metrics` and displays model details. Changing a saved URL clears its old key, and a different `SUNBEAM_URL` never inherits the saved endpoint's key.

---

## MCP Spotlight Tools & Scout Subagent

Installed and registered automatically via `.mcp.json` (pure Python 3 stdlib, zero external packages):

| MCP Tool | Endpoint | Purpose |
|---|---|---|
| `sunbeam_focus_file` | `/v1/fold` | Fold a large file to query-relevant lines + AST skeleton with 1-based line numbers; warms Prefix-KV cache |
| `sunbeam_ask_many` | `/v1/spotlight` | Answer 1–20 questions against one file in a single batched prefill (reuses cached KV across all questions) |
| `sunbeam_search_repo` | `/v1/fold` | Attention-rank repository files & exact lines for architectural/code queries |
| `sunbeam_focus_log` | `/v1/fold` | Isolate root-cause errors, stack traces, and exit codes in multi-megabyte logs |
| `sunbeam_shake_session` | `/v1/fold` | Estimate reclaimable tokens or create a shaken (`fork`) / instant-compacted (`compact`) session fork |

Claude also gets the read-only **`sunbeam-scout`** subagent (`agents/sunbeam-scout.md`) and the **`sunbeam-context`** skill (`skills/sunbeam-context/SKILL.md`) automatically.

---

## Slash Commands & CLI

| Command | Description |
|---|---|
| `/sunbeam:status` | Live 80-col dashboard (server health, active profile, MCP/Scout status, combined Hook + MCP + Shake savings) |
| `/sunbeam:config` | View & edit persistent settings or switch presets (`balanced`, `aggressive`, `light`, `compaction-only`) |
| `/sunbeam:compact` | Instant **1–3s** Sunbeam compaction fork (`compact_boundary` + verbatim evidence + last turns intact) |
| `/sunbeam:shake` | Estimate reclaimable tokens (`--estimate`) or shake bulky historical tool outputs into a lean fork |
| `/sunbeam:restore` | List or restore SHA-256-verified `.jsonl.gz` backups created before automatic exit-shakes |
| `/sunbeam:fold <file> <query>` | Fold any file on demand |

### Pre-Resume Terminal Wrapper
Shrink any large saved session **before** Claude Code loads it into memory:
```bash
# Shake bulky historical tool outputs into a lean fork and resume immediately:
python3 scripts/sunbeam_cli.py resume <session-uuid>

# Or instant-compact behind a native compact_boundary before resuming:
python3 scripts/sunbeam_cli.py resume --compact <session-uuid>
```

---

## Presets (Recall-First Defaults)

| Preset | Live Folding (`PostToolUse`) | Adaptive Pressure | Compaction Anchor & Fork | Auto Exit-Shake |
|---|---|---|---|---|
| **`balanced`** *(default)* | `25%` budget · `≥100` lines · `high` · `Read, Bash, Grep, WebFetch, MCP` | `≥160k` tok → `16%` (`≥60` ln) | **On** (`18%`, `≤18k` chars, keep 2 turns) | **On** (`≥80k` tok → `22%`, keep 3 turns) |
| **`aggressive`** | `15%` budget · `≥60` lines · `high` · all 5 tools | `≥64k` tok → `10%` (`≥40` ln) | **On** (`12%`, `≤12k` chars, keep 1 turn) | **On** (`≥48k` tok → `14%`, keep 2 turns) |
| **`light`** | `30%` budget · `≥140` lines · `high` · waits until `64k` tok | `≥160k` tok → `18%` (`≥80` ln) | **On** (`18%`, `≤18k` chars, keep 3 turns) | Off |
| **`compaction-only`** | Off (leaves tool outputs raw) | — | **On** (`18%`, `≤18k` chars, keep 2 turns) | Off |

### Quick Config Examples
```text
/sunbeam:config preset aggressive
/sunbeam:config set budget 25
/sunbeam:config set shake-on-exit off
/sunbeam:config set shake-min-context 100k
/sunbeam:config set tools Read,Bash,Grep,WebFetch,MCP
/sunbeam:config on | off | reset
```

### Environment Variable Overrides
Any setting can be overridden per session via `SUNBEAM_*` environment variables (`SUNBEAM_URL`, `SUNBEAM_API_KEY`, `SUNBEAM_EFFORT`, `SUNBEAM_BUDGET`, `SUNBEAM_MIN_LINES`, `SUNBEAM_MIN_CONTEXT_TOKENS`, `SUNBEAM_HIGH_CONTEXT_TOKENS`, `SUNBEAM_HIGH_CONTEXT_BUDGET`, `SUNBEAM_HIGH_CONTEXT_MIN_LINES`, `SUNBEAM_COMPACT_ANCHOR`, `SUNBEAM_COMPACT_BUDGET`, `SUNBEAM_COMPACT_MAX_CHARS`, `SUNBEAM_COMPACT_KEEP_RECENT_TURNS`, `SUNBEAM_SHAKE_ON_EXIT`, `SUNBEAM_SHAKE_MIN_CONTEXT_TOKENS`, `SUNBEAM_SHAKE_BUDGET`, `SUNBEAM_SHAKE_MIN_LINES`, `SUNBEAM_SHAKE_MIN_CHARS`, `SUNBEAM_SHAKE_KEEP_RECENT_TURNS`, `SUNBEAM_SHAKE_CONCURRENCY`, `SUNBEAM_TOOLS`, `SUNBEAM_TIMEOUT_MS`, `SUNBEAM_DEBUG`, `SUNBEAM_DISABLED`, `SUNBEAM_CONFIG_PATH`, `SUNBEAM_WORKSPACE_ROOT`).

---

## Running Tests & Validation

```bash
python3 -m unittest discover -s tests -v
claude plugin validate .
```

## License

Apache-2.0
