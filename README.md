# Sunbeam Claude Code Plugin (`v0.5.1`)

Full-stack, zero-dependency, attention-trained context folding and native Claude Code UI via a live `sunbeam-server` (`/v1/fold` & `/v1/spotlight`).

Works **hands-free out of the box** with recall-first flagship defaults (**`balanced`** preset):
1. **Native Claude Code UI & Zero-LLM Controls:**
   - **Native `/plugin` `userConfig`:** Configure Server URL, Preset, Effort, Exit-Shake, and **Keychain-backed** `api_key` right inside Claude Code's `/plugin` settings screen.
   - **Zero-LLM `/sunbeam:*` Commands:** `/sunbeam:status`, `/sunbeam:compact`, `/sunbeam:shake`, `/sunbeam:config`, `/sunbeam:restore`, `/sunbeam:reload`, and `/sunbeam:statusline` execute **locally in `UserPromptSubmit`** with **0 LLM turns, $0 cost, and 0 context tokens spent** — even when your context window is 100% full.
   - **Interactive Arrow-Key & Mouse Menu (`/sunbeam:menu`):** Single native `AskUserQuestion` control center inside Claude Code.
   - **Live Responsive `statusLine` (`/sunbeam:statusline install`):** Always-on color footer (`☀ balanced -89% · 122k saved`) that adapts to narrow/medium/wide panes and chains cleanly with existing statusLines (e.g. Starship).
   - **Mouse-Enabled Terminal TUI (`sunbeam_cli.py ui`):** Pure-stdlib `curses` dashboard with click & scroll-wheel support, live `KEY_RESIZE` responsiveness (`40×12` to ultrawide), and light/dark theme colors (`NO_COLOR` compliant).
2. **Active MCP Spotlight Tools (`.mcp.json`):** 5 zero-dependency stdlib MCP tools (`sunbeam_focus_file`, `sunbeam_ask_many`, `sunbeam_search_repo`, `sunbeam_focus_log`, `sunbeam_shake_session`) that keep raw files out of context and reuse Sunbeam's Prefix-KV cache across follow-up queries.
3. **Auto-Loaded Skill + Read-Only Scout Subagent:** `skills/sunbeam-context/SKILL.md` guides Claude automatically to use Sunbeam tools first and narrow `Read(offset, limit)` before edits; `agents/sunbeam-scout.md` isolates open-ended repo exploration and log triage in a dedicated read-only subagent.
4. **Adaptive `PostToolUse` Folding (`Read`, `Bash`, `Grep`, `WebFetch`, external `mcp__*`):** Shrinks verbose outputs by **75–85%** using live-turn assistant intent, preserves enclosing AST signatures and **100% upstream Anthropic prompt-cache hits**, bypasses explicit narrow `Read(offset, limit)` zoom-ins, and strictly excludes Sunbeam's own MCP tools.
5. **Zero-Wrapper Instant Reload + Proactive Auto-Compact (`/sunbeam:compact`, `/sunbeam:shake`, `/sunbeam:restore`, `/compact`):**
   - **Zero-wrapper, zero-restart in-place switching (~0.5–0.8s, same Claude PID):** Auto-detects Herdr (`hc`), `tmux`, Kitty, or WezTerm and switches immediately into compacted/shaken/restored forks via `/resume <new-uuid>` without killing Claude or editing `~/.zshrc`. Outside those terminals, auto-copies `/resume <new-uuid>` to your clipboard (plus optional 1-line `/sunbeam:reload install` shell wrapper).
   - **Manual `/compact` replacement (`replace_manual_compact`, default ON):** Intercepts manual `/compact <focus>` via `PreCompact` (`exit 2`), runs OMP-parity Rich Sunbeam Compact (`≤256k` chars / `~64k` tokens on `1M` windows, `≤128k` chars / `~32k` tokens on `200k` windows, last 3 turns verbatim), and switches in-place. Pass `/compact --native` anytime for a 1-shot escape hatch to Claude's original LLM `/compact` (also fails open automatically if savings `<12%` or server is offline).
   - **3-Tier Proactive Auto-Compact at 20% below autocompact window (`auto_compact_proactive`, default ON):** At clean `Stop` turn boundaries on zero-restart terminals, tries **Tier 1 lossless-conversation Shake** first (0 turns dropped if `≥20%` & `≥40k` tool tokens are reclaimable), escalates to **Tier 2 OMP-parity Rich Sunbeam Compact** (`~64k` tok budget on `1M`), and leaves Claude's native `auto-compact` intact as Tier 3. Adjustable anytime via `/sunbeam:config set auto_compact_below_pct <0..60>` or `auto_compact_tokens <N>`.
   - **15-minute chunk-fold cache:** Re-running compact with tweaked `--keep-turns` reuses unchanged folded chunks in `0 ms`.
6. **Automatic Pre-Resume Transcript Shaking (`SessionEnd` + `/sunbeam:shake` + `/sunbeam:restore`):** When a large session (`≥80k` tokens) exits, a detached background worker safely folds bulky historical `tool_result` outputs (keeping recent turns, human prompts, assistant messages, cryptographic `thinking` signatures, and `Edit`/`Write` diffs 100% verbatim) with an automatic SHA-256-verified `.jsonl.gz` undo backup so your next `claude --resume` starts lean automatically.

---

## Installation

### Option 1 — Claude Code Marketplace (Recommended)
```bash
claude plugin marketplace add alexandernicholson/sunbeam-claude-plugin
claude plugin install sunbeam@sunbeam-marketplace
```
For an existing installation, refresh the marketplace and update to **0.5.1**:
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

| Command | Execution | Description |
|---|---|---|
| `/sunbeam:menu` | Native `AskUserQuestion` | Interactive arrow-key & mouse control center inside Claude Code |
| `/sunbeam:status` | **Zero-LLM local** | Live responsive status dashboard (server health, profile, combined savings) |
| `/sunbeam:compact` | **Zero-LLM local** | Instant Sunbeam compaction fork (`compact_boundary` + verbatim evidence + last turns) |
| `/sunbeam:shake` | **Zero-LLM local** | Estimate reclaimable tokens (`--estimate`) or shake older tool outputs into a lean fork |
| `/sunbeam:config` | **Zero-LLM local** | View & edit persistent settings or switch presets (`balanced`, `aggressive`, `light`, `compaction-only`) |
| `/sunbeam:statusline` | **Zero-LLM local** | Install, uninstall, or preview the live responsive Claude Code footer bar |
| `/sunbeam:reload` | **Zero-LLM local** | Inspect zero-wrapper reload backend (`hc`/`tmux`/`kitty`/`wezterm`) or install/uninstall optional shell wrapper |
| `/sunbeam:restore` | **Zero-LLM local** | List or restore SHA-256-verified `.jsonl.gz` backups (fork-restores active sessions safely + auto-reloads) |
| `/sunbeam:fold <file> <query>` | Local CLI | Fold any file on demand |
| `python3 scripts/sunbeam_cli.py ui` | Full TTY TUI | Mouse-enabled, responsive `curses` dashboard (`1-4`/click tabs, live toggles, backups) |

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
| **`balanced`** *(default)* | `25%` budget · `≥100` lines · `high` · `Read, Bash, Grep, WebFetch, MCP` | `≥160k` tok → `16%` (`≥60` ln) | **On** (`18%`, `≤256k` chars / `~64k` tok on 1M, keep 3 turns) | **On** (`≥80k` tok → `22%`, keep 3 turns) |
| **`aggressive`** | `15%` budget · `≥60` lines · `high` · all 5 tools | `≥64k` tok → `10%` (`≥40` ln) | **On** (`12%`, `≤128k` chars / `~32k` tok, keep 2 turns) | **On** (`≥48k` tok → `14%`, keep 2 turns) |
| **`light`** | `30%` budget · `≥140` lines · `high` · waits until `64k` tok | `≥160k` tok → `18%` (`≥80` ln) | **On** (`18%`, `≤256k` chars, keep 4 turns) | Off |
| **`compaction-only`** | Off (leaves tool outputs raw) | — | **On** (`18%`, `≤256k` chars, keep 3 turns) | Off |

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
Any setting can be overridden per session via `SUNBEAM_*` environment variables (`SUNBEAM_URL`, `SUNBEAM_API_KEY`, `SUNBEAM_EFFORT`, `SUNBEAM_BUDGET`, `SUNBEAM_MIN_LINES`, `SUNBEAM_MIN_CONTEXT_TOKENS`, `SUNBEAM_HIGH_CONTEXT_TOKENS`, `SUNBEAM_HIGH_CONTEXT_BUDGET`, `SUNBEAM_HIGH_CONTEXT_MIN_LINES`, `SUNBEAM_COMPACT_ANCHOR`, `SUNBEAM_COMPACT_BUDGET`, `SUNBEAM_COMPACT_MAX_CHARS`, `SUNBEAM_COMPACT_KEEP_RECENT_TURNS`, `SUNBEAM_SHAKE_ON_EXIT`, `SUNBEAM_SHAKE_MIN_CONTEXT_TOKENS`, `SUNBEAM_SHAKE_BUDGET`, `SUNBEAM_SHAKE_MIN_LINES`, `SUNBEAM_SHAKE_MIN_CHARS`, `SUNBEAM_SHAKE_KEEP_RECENT_TURNS`, `SUNBEAM_SHAKE_CONCURRENCY`, `SUNBEAM_TOOLS`, `SUNBEAM_TIMEOUT_MS`, `SUNBEAM_AUTO_RELOAD`, `SUNBEAM_REPLACE_MANUAL_COMPACT`, `SUNBEAM_AUTO_COMPACT_PROACTIVE`, `SUNBEAM_AUTO_COMPACT_BELOW_PCT`, `SUNBEAM_AUTO_COMPACT_WINDOW_TOKENS`, `SUNBEAM_AUTO_COMPACT_TOKENS`, `SUNBEAM_COPY_RESUME_CMD`, `SUNBEAM_DEBUG`, `SUNBEAM_DISABLED`, `SUNBEAM_CONFIG_PATH`, `SUNBEAM_WORKSPACE_ROOT`).

---

## Architecture Comparison: `omp` Native Spotlight vs. Sunbeam Claude Code Plugin

Both [`omp`](https://github.com/can1357/oh-my-pi) (`v19.8+`) and `sunbeam-claude-plugin` (`v0.5.1`) can run against the same Sunbeam `/v1/fold` & `/v1/spotlight` model server. Because `omp` owns its entire agent harness while this plugin operates through Claude Code's public hook, MCP, and JSONL session boundaries, each layer is engineered differently:

### 1. Tool Results

| Dimension | `omp` (`spotlight/shape/*`, `spotlight/index.ts`) | `sunbeam-claude-plugin` (`sunbeam_hook.py`, `sunbeam_mcp.py`) |
|---|---|---|
| **Interception point** | Native tool pipeline (`read`, `bash`, `eval` shape themselves; all other non-error tools shaped via `shapeCalledTool`) | Claude Code `PostToolUse` hook (`Read`, `Bash`, `Grep`, `WebFetch`, external `mcp__*`) + 5 proactive MCP tools (`sunbeam_focus_file`, `sunbeam_ask_many`, `sunbeam_focus_log`, etc.) |
| **Query / intent signal** | Injects an explicit `i` (intent) parameter into tool schemas + system prompt (`SPOTLIGHT_INTENT_GUIDANCE`) so the model states its exact reason per call | Automatically inferred from `UserPromptSubmit` + live current-turn assistant text (`extract_live_turn_context`) + tool arguments (CC plugins cannot alter built-in tool schemas) |
| **Domain-specific shaping** | Multi-layer client pipeline around Spotlight scores: AST outlines (`outline.ts`), Markdown/doc folding (`docs.ts`), test/lint failure+summary extractor (`test-runs.ts`), lossless dump compaction (`dumps.ts`), diff/commit/table/heading preservation (`window.ts`), 400-char line cap | Server-driven `/v1/fold` attention scoring with AST enclosing-signature preservation (`include_dependencies`), independent `Bash` `stdout`/`stderr` folding, low-confidence preview fallback (never drops `Read`/file views to 0 lines), and adaptive high-context tightening (`≥160k` tok → `16%` budget / `≥60` lines) |
| **Cross-call dedup & recovery** | Stateful `ShapeState` collapses already-seen lines across calls, tracks `hidden`/`folded` spans so re-asking auto-expands whole, and spills full text to `local://` artifacts retrievable via `read local://…` | Stateless per-call `PostToolUse` folding (`is_already_folded` guard) sharing Prefix-KV cache across hook & MCP calls; explicit zoom-in via narrow `Read(offset, limit)` bypass (passes raw) |
| **Experimentation & fallback** | Built-in `holdout` / `scoreFree` A/B shares and deterministic rule-based fallback when Spotlight is unavailable | Strict fail-open passthrough on server timeout/error (`timeout_ms = 12000`) |

### 2. File Ranking

| Dimension | `omp` (`tools/jfind/cascade.ts`, `tools/jfind/index.ts`) | `sunbeam-claude-plugin` (`sunbeam_search_repo` + `sunbeam_ask_many` + `sunbeam-scout`) |
|---|---|---|
| **Discovery & lexical prior** | Workspace lexical keyword scan over eligible files (`query` + `grep_keywords`) | `git ls-files` (or `os.walk` fallback, up to 1,500 files, skipping dotfiles/binaries/`node_modules`) + lexical path (`4×`) and 32 KiB content (`1×`) pre-ranking to top `max_files` (`≤40`) |
| **Filename ranking** | Single-request Spotlight filename ranking across the full candidate tree (falls back to judge LLM name batches if Spotlight fails); explicitly named files skip filename ranking & sketches | Combined lexical pre-filter + batched `/v1/fold` attention scoring across concatenated file slices (`≤400` lines/file) |
| **Passage / line localization** | 4-stage cascade: lexical → filename rank → byte-bounded window sketching → full-passage verification (`verifyJudge`), returning top 3 heat ranges per hit | 2-stage pipeline returning top `top_k` (`≤15`) ranked files with exact 1-based line numbers and verbatim lines; follow up with `sunbeam_focus_file` or `sunbeam_ask_many` (1–20 batched questions over one cached Prefix-KV prefill via `/v1/spotlight`), or delegate multi-step exploration to `sunbeam-scout` |

### 3. Compaction

| Dimension | `omp` (`session/compaction/spotlight.ts`, `shake.ts`, `registry.ts`) | `sunbeam-claude-plugin` (`sunbeam_hook.py`, `sunbeam_shake.py`, `sunbeam_reload.py`) |
|---|---|---|
| **Method ladder** | Native in-place `methodOrder`: `remote → snapcompact → handoff → spotlight → shake → smolscan → soft` (plus `idleMethodOrder: [spotlight, shake]`) | 3-tier ladder: **Tier 1** lossless-conversation `shake_session` (0 turns dropped if `≥20%` & `≥40k` tool tokens reclaimable) → **Tier 2** Rich Sunbeam Instant Compact (`compact_boundary` + verbatim evidence) → **Tier 3** Claude Code native LLM `/compact` + Compaction Anchor |
| **How history is updated** | Mutates live session history **in-place** inside `omp`'s own message store | Writes a clean fork (`<new-uuid>.jsonl`, original untouched) and auto-switches **in-place (`same_pid`, ~0.5–1.2s, zero restart, zero shell wrapper)** via `/resume <new-uuid>` in Herdr (`hc`), `tmux`, Kitty, or WezTerm (clipboard `/resume` or optional `~/.zshrc` wrapper elsewhere) |
| **Scoring & granularity** | Dual-probe Spotlight ranking (`followup + 0.72 × active-state continuity`), `0.35` turn-coherence floor, `0.18` recency blend; auto-switches region → turn granularity on large sessions (`≥3` turns & `≥40` regions, up to `680k` chars/request); degrades to algorithmic `planProgressiveShake` if offline | Tier 1 shakes bulky historical `Read`/`Bash`/`Grep`/`WebFetch` `tool_result`s using hindsight queries (keeping prompts, assistant messages, `thinking` signatures, and `Edit`/`Write` diffs 100% verbatim). Tier 2 collapses pre-tail turns behind `compact_boundary` across up to 16 × `20k`-char chunks (`320k` chars scanned, 15-min chunk-fold cache) |
| **Target budget & triggers** | `spotlightTargetTokens = 64,000`, `keepRecentTokens = 20,000`; triggers at `thresholdPercent = 80%`, plus warm-prefix-aware idle/cold-resume compaction (`idleThresholdTokens = 200,000`) | OMP-parity **`≤256k` chars (`~64k` tokens)** on `1M` windows (`≤128k` chars / `~32k` tok on `200k`), keeping last **3 turns** verbatim. Triggers proactively at `Stop` (**20% below autocompact window**, configurable), replaces manual `/compact` via `PreCompact` `exit 2` (`/compact --native` 1-shot escape hatch; `≥12%` fail-open floor), and auto-shakes on `SessionEnd` (`≥80k` tok) with SHA-256 `.jsonl.gz` undo backups + active-session fork-restore (`/sunbeam:restore`) |

---

## Running Tests & Validation

```bash
python3 -m unittest discover -s tests -v
claude plugin validate .
```

## License

Apache-2.0
