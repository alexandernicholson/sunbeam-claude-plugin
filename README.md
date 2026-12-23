# Sunbeam Claude Code Plugin (`v0.8.0`)

Full-stack, zero-dependency, attention-trained context folding and native Claude Code UI via a live `sunbeam-server` (`/v1/fold` & `/v1/spotlight`).

Works **hands-free out of the box** with recall-first flagship defaults (**`balanced`** preset):
1. **Stateful Cross-Call Tool Shaping (`PostToolUse` — `sunbeam_shape.py`):**
   - **Cross-call dedup & re-ask auto-expand:** Tracks seen & hidden lines per session (`flock`-protected `ShapeState`). Collapses repeated lines already in context, and **automatically expands verbatim** if Claude re-requests a previously folded `Read` range or output — so Claude never fights the compressor.
   - **Verbatim spillback artifacts (`0600`):** Spills full non-file outputs (`Bash`, `Grep`, `WebFetch`, external `mcp__*`) locally (`~/.cache/sunbeam-claude-plugin/spills/`, bounded & 24h auto-pruned) and embeds exact `Read(<spill_path>, offset, limit)` pointers in every fold marker.
   - **Domain shapers + zero-latency local compactors:** Automatically detects test/lint runs (`pytest`, `cargo test`, `jest`, `vitest`, `go test`, `ruff`, `mypy`) and pins failure headers, tracebacks, assertions, and summary lines; restores `diff --git` / `@@` hunks and Markdown `#` headers; locally compacts giant JSON dumps (`≥8 KB`) and caps pathological `>400`-char minified lines with zero network latency.
2. **2-Stage Semantic Codebase Finder (`sunbeam_find`) + 5 Spotlight MCP Tools (`.mcp.json`):**
   - **`sunbeam_find`:** Stage 1 scores the entire workspace file + top-level symbol catalog (up to 2,000 files) in ONE fast `effort="low"` `/v1/spotlight` pass (always pinning explicitly named files); Stage 2 localizes exact contiguous line-range heat spans (`L42–L88`) across the top files in parallel (default `effort="med"` for fast L12→L16 cascade, overridable to `high`).
   - Plus `sunbeam_focus_file`, `sunbeam_ask_many` (1–20 batched questions over 1 Prefix-KV prefill), `sunbeam_search_repo` (upgraded to the 2-stage engine), `sunbeam_focus_log`, and `sunbeam_shake_session`, alongside the read-only `agents/sunbeam-scout.md` subagent.
3. **Deterministic `supersedeReads` + Dual-Probe Spotlight Compaction + Two-Stage Proactive `Stop` Hygiene:**
   - **Deterministic `supersedeReads` (`0 ms`, `0` network calls):** Detects stale historical `Read` blocks later mutated by a successful `Edit`/`Write`/`MultiEdit`/`NotebookEdit` or covered by a later `Read` and collapses them instantly before folding or compacting.
   - **Global Dual-Probe Spotlight Compaction:** Scores every historical turn in ONE `effort="low"` `/v1/spotlight` call using two probes (`focus` `1.0` + `state` `0.72` sharing Prefix-KV cache), `0.35` neighbor turn-coherence smoothing, and `0.18` recency blend — then progressively allocates our OMP-parity `≤256k`-char (`~64k`-token) budget across **Tier A (100% verbatim top turns)**, **Tier B (folded mid turns)**, and **Tier C (1-line chronological tangent index)**, reassembled in strict chronological order (with 15-min dual-probe + fold caching and transparent fallback).
   - **Early Lossless Auto-Shake (`auto_shake_proactive`, default ON):** At `200k` tokens on `1M` windows (`100k` on `200k`), proactively shakes bulky tool dumps and superseded reads in-place with **0 turns dropped** whenever `≥25%` & `≥45k` (`1M`) / `≥25k` (`200k`) tokens are reclaimable (`300s` cooldown).
   - **Proactive Auto-Compact & Manual `/compact` Replacement (`replace_manual_compact`, default ON):** Auto-switches in-place (`same_pid`, `~0.5–1.2s`, zero shell wrapper) via `/resume <new-uuid>` in Herdr (`hc`), `tmux`, Kitty, or WezTerm (clipboard `/resume` or optional `/sunbeam:reload install` wrapper elsewhere). Pass `/compact --native` anytime for a 1-shot escape hatch to Claude's native LLM `/compact`.
4. **Native Claude Code UI & Zero-LLM Controls:**
   - **Native `/plugin` `userConfig`** (Keychain-backed `api_key`), **zero-LLM `/sunbeam:*` commands** (`0` LLM turns, `$0`, works at 100% full context), interactive `/sunbeam:menu`, live responsive Starship-compatible `statusLine`, mouse-enabled `curses` TUI (`sunbeam_cli.py ui`), and `SessionEnd` exit auto-shake with SHA-256 `.jsonl.gz` undo backups + active-session fork-restore (`/sunbeam:restore`).

---

## Installation

### Option 1 — Claude Code Marketplace (Recommended)
```bash
claude plugin marketplace add alexandernicholson/sunbeam-claude-plugin
claude plugin install sunbeam@sunbeam-marketplace
```
For an existing installation, refresh the marketplace and update to **0.8.0**:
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
| `sunbeam_find` | `/v1/spotlight` + `/v1/fold` | **2-stage semantic finder:** L12 full-tree file+symbol rank (pins named files) → parallel L16/L20 exact `Lstart–Lend` heat spans |
| `sunbeam_focus_file` | `/v1/fold` | Fold a large file to query-relevant lines + AST skeleton with 1-based line numbers; warms Prefix-KV cache |
| `sunbeam_ask_many` | `/v1/spotlight` | Answer 1–20 questions against one file in a single batched prefill (reuses cached KV across all questions) |
| `sunbeam_search_repo` | `/v1/spotlight` + `/v1/fold` | Attention-rank repository files & exact lines (powered by the same 2-stage semantic engine) |
| `sunbeam_focus_log` | `/v1/fold` | Isolate root-cause errors, stack traces, and exit codes in multi-megabyte logs |
| `sunbeam_shake_session` | `/v1/spotlight` + `/v1/fold` | Estimate reclaimable tokens (incl. `supersedeReads`) or create a shaken (`fork`) / dual-probe compacted (`compact`) session fork |

Claude also gets the read-only **`sunbeam-scout`** subagent (`agents/sunbeam-scout.md`) automatically (tools-only — zero prompt/skill bloat).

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
Any setting can be overridden per session via `SUNBEAM_*` environment variables (`SUNBEAM_URL`, `SUNBEAM_API_KEY`, `SUNBEAM_EFFORT`, `SUNBEAM_BUDGET`, `SUNBEAM_MIN_LINES`, `SUNBEAM_MIN_CONTEXT_TOKENS`, `SUNBEAM_HIGH_CONTEXT_TOKENS`, `SUNBEAM_HIGH_CONTEXT_BUDGET`, `SUNBEAM_HIGH_CONTEXT_MIN_LINES`, `SUNBEAM_STATEFUL_SHAPING`, `SUNBEAM_COMPACT_ANCHOR`, `SUNBEAM_COMPACT_BUDGET`, `SUNBEAM_COMPACT_MAX_CHARS`, `SUNBEAM_COMPACT_KEEP_RECENT_TURNS`, `SUNBEAM_SHAKE_ON_EXIT`, `SUNBEAM_SHAKE_MIN_CONTEXT_TOKENS`, `SUNBEAM_SHAKE_BUDGET`, `SUNBEAM_SHAKE_MIN_LINES`, `SUNBEAM_SHAKE_MIN_CHARS`, `SUNBEAM_SHAKE_KEEP_RECENT_TURNS`, `SUNBEAM_SHAKE_CONCURRENCY`, `SUNBEAM_TOOLS`, `SUNBEAM_TIMEOUT_MS`, `SUNBEAM_AUTO_RELOAD`, `SUNBEAM_REPLACE_MANUAL_COMPACT`, `SUNBEAM_AUTO_SHAKE_PROACTIVE`, `SUNBEAM_AUTO_SHAKE_TOKENS`, `SUNBEAM_AUTO_COMPACT_PROACTIVE`, `SUNBEAM_AUTO_COMPACT_BELOW_PCT`, `SUNBEAM_AUTO_COMPACT_WINDOW_TOKENS`, `SUNBEAM_AUTO_COMPACT_TOKENS`, `SUNBEAM_COPY_RESUME_CMD`, `SUNBEAM_DEBUG`, `SUNBEAM_DISABLED`, `SUNBEAM_CONFIG_PATH`, `SUNBEAM_WORKSPACE_ROOT`).

---

## Architecture Comparison: `omp` Native Spotlight vs. Sunbeam Claude Code Plugin (`v0.8.0`)

Both [`omp`](https://github.com/can1357/oh-my-pi) (`v19.8+`) and `sunbeam-claude-plugin` (`v0.8.0`) run against the exact same Sunbeam `/v1/fold` & `/v1/spotlight` model server. While `omp` owns its native harness and `sunbeam-claude-plugin` operates cleanly over Claude Code's public hooks, MCP, and JSONL session boundaries, **`v0.8.0` closes every major capability gap across all three pillars**:

### 1. Tool Results

| Dimension | `omp` (`spotlight/shape/*`, `spotlight/index.ts`) | `sunbeam-claude-plugin v0.8.0` (`sunbeam_hook.py`, `sunbeam_shape.py`) |
|---|---|---|
| **Interception point** | Native tool pipeline (`read`, `bash`, `eval` shape themselves; all other non-error tools shaped via `shapeCalledTool`) | Claude Code `PostToolUse` hook (`Read`, `Bash`, `Grep`, `WebFetch`, external `mcp__*`) + 6 proactive MCP tools |
| **Query / intent signal** | Injects explicit `i` (intent) parameter into tool schemas + system prompt (`SPOTLIGHT_INTENT_GUIDANCE`) | Automatically inferred from `UserPromptSubmit` + live current-turn assistant text (`extract_live_turn_context`) + tool arguments (zero schema changes required) |
| **Domain-specific shaping** | AST outlines, Markdown/doc folding, test/lint failure+summary extractor, JSON dump compaction, diff/heading preservation, 400-char line cap | Server `/v1/fold` with AST enclosing signatures (`include_dependencies`) **fused with** client-side test/lint failure+summary pinning (`pytest`/`cargo`/`jest`/`go test`/`ruff`/`mypy`), `diff --git`/`@@` + Markdown `#` + grep header restoration, zero-latency JSON dump compactor (`≥8 KB`), 400-char line cap, independent `stdout`/`stderr` folding, and adaptive high-context tightening |
| **Cross-call dedup & recovery** | Stateful `ShapeState` collapses already-seen lines, re-ask auto-expands, spills full text to `local://` artifacts | **`flock`-protected `ShapeState`** collapses repeated already-seen lines across calls, **auto-expands verbatim on re-ask** (overlapping `Read` range or `≥45%` previously hidden content), and **spills full non-file outputs (`0600`, bounded & 24h auto-pruned)** with `Read(<spill_path>, offset, limit)` pointers in every fold marker + narrow `Read(offset, limit)` zoom bypass |
| **Experimentation & fallback** | Built-in `holdout` / `scoreFree` A/B shares and rule-based fallback | Strict fail-open passthrough on server timeout/error (`timeout_ms = 12000`) |

### 2. File Ranking

| Dimension | `omp` (`tools/jfind/cascade.ts`, `tools/jfind/index.ts`) | `sunbeam-claude-plugin v0.8.0` (`sunbeam_find`, `sunbeam_search_repo`, `sunbeam_ask_many`, `sunbeam-scout`) |
|---|---|---|
| **Discovery & catalog** | Workspace lexical keyword scan over eligible files | `git ls-files` (or `os.walk`, up to **2,000 files**, skipping dotfiles/binaries/`node_modules`) + fast 4 KB top-level symbol/export digest (`rel_path :: sym1, sym2, ...`) |
| **Stage 1: Full-tree ranking** | Single-request Spotlight filename ranking across candidate tree; explicitly named files skip ranking | **Single-request `effort="low"` (L12) `/v1/spotlight`** ranking across the full workspace file+symbol catalog (batched at 500/req), **always pinning explicitly named files** (graceful lexical fallback if `/v1/spotlight` unavailable) |
| **Stage 2: Passage localization** | Byte-bounded window sketching → full-passage verification returning top 3 heat ranges per hit | **Parallel `effort="med"`/`"high"` (L16/L20) localization** across Stage-1 winners (`max_workers=3`) merging kept lines into exact **contiguous `Lstart–Lend` heat spans** with enclosing AST signatures; follow up with `sunbeam_ask_many` (1–20 batched questions in 1 Prefix-KV prefill) or `sunbeam-scout` |

### 3. Compaction

| Dimension | `omp` (`session/compaction/spotlight.ts`, `shake.ts`, `registry.ts`) | `sunbeam-claude-plugin v0.8.0` (`sunbeam_hook.py`, `sunbeam_shake.py`, `sunbeam_reload.py`) |
|---|---|---|
| **Method ladder** | Native in-place `methodOrder`: `remote → snapcompact → handoff → spotlight → shake → smolscan → soft` (plus `idleMethodOrder`) | **Two-stage proactive ladder:** Stage 0 **Early Lossless Auto-Shake** at `200k` tok (`1M`) / `100k` (`200k`) (`0` turns dropped) → Stage 1 lossless Shake → Stage 2 **Global Dual-Probe Spotlight Compact** → Stage 3 Claude native LLM `/compact` + Compaction Anchor |
| **How history is updated** | Mutates live session history in-place inside `omp` | Writes a clean fork (`<new-uuid>.jsonl`, original untouched) and **auto-switches in-place (`same_pid`, ~0.5–1.2s, zero restart, zero shell wrapper)** via `/resume <new-uuid>` in Herdr (`hc`), `tmux`, Kitty, or WezTerm |
| **Dead-read elimination** | `supersedeReads = true` drops earlier reads superseded by later edits/reads | **Deterministic `supersedeReads` (`0 ms`, `0` network calls):** collapses historical `Read` blocks later mutated by successful `Edit`/`Write`/`MultiEdit`/`NotebookEdit` or covered by a later `Read` (ignores errored edits!) in both Shake and Compact |
| **Scoring & granularity** | Dual-probe Spotlight ranking (`followup + 0.72 × state`), `0.35` turn-coherence floor, `0.18` recency blend | **Global Dual-Probe Spotlight Turn Ranking** (`focus` `1.0` + `state` `0.72` in ONE `effort="low"` `/v1/spotlight` call with 100% Prefix-KV reuse, `0.35` neighbor coherence floor, `0.18` recency blend, edit/prior-summary preservation) + progressive Tier A **100% verbatim** (up to 55% of budget) / Tier B folded / Tier C 1-line chronological tangent index (with 15-min dual-probe + fold cache and seamless chunk-fold fallback) |
| **Target budget & triggers** | `spotlightTargetTokens = 64,000`, `keepRecentTokens = 20,000`, `thresholdPercent = 80%`, `idleThresholdTokens = 200,000` | OMP-parity **`≤256k` chars (`~64k` tok)** on `1M` (`≤128k` chars / `~32k` tok on `200k`), last **3 turns** verbatim. Triggers early lossless auto-shake at **`200k` / `100k`**, proactive auto-compact at **20% below autocompact window**, replaces manual `/compact` (`/compact --native` escape hatch), and auto-shakes on `SessionEnd` (`≥80k` tok) with SHA-256 `.jsonl.gz` undo backups + active-session fork-restore |

---

## Running Tests & Validation

```bash
python3 -m unittest discover -s tests -v
claude plugin validate .
```

## License

Apache-2.0
