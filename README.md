# Sunbeam Claude Code Plugin (`v1.3.0`)

Full-stack, zero-dependency, unshackled model-first attention-trained context folding, single-pass cross-file codebase spotlight, infinite lossless working memory, and native Claude Code UI via a live `sunbeam-server` (`/v1/fold` & `/v1/spotlight`).

Works **hands-free out of the box** with recall-first flagship defaults (**`balanced`** preset):
1. **Unshackled Model-First `PostToolUse` Folding + Probability-Driven Dynamic Budgeting ([sunbeam_shape.py](scripts/sunbeam_shape.py)):**
   - **Calibrated dynamic budgeting:** Treats `budget` as a smart ceiling rather than a noise-padding floor — when Sunbeam-1 has high-confidence hits (`max(evidence_prob) ≥ 0.45`), keeps only lines above calibrated probability (`evidence_prob ≥ 0.12` or `dependency_prob ≥ 0.20`) plus `±2` hunk context, cutting sparse logs & JSON by **80–95%** while keeping full detail on dense source files.
   - **Zero artificial line-count blind spots:** Compact single-line JSON arrays & paginated API envelopes (`≥6 KB`) are formatted 1 atomic record per line for Sunbeam-1; bulky non-JSON outputs (`≥6 KB` & `≥15` lines, e.g. dense `WebFetch` Markdown / CSV) also go straight to Sunbeam-1 (`timeout_ms = 30000`, `PostToolUse` hook timeout `45s`).
   - **Re-ask auto-expand + verbatim spillback (`0600`):** Auto-expands re-asked `Read` ranges or `≥45%` hidden outputs verbatim, spills folded non-file outputs with exact `Read(<spill_path>, offset, limit)` pointers, preserves 1-based `N→code` `Read` lines + `diff --git`/`@@` headers, and caps only pathological `>2,000`-char non-JSON blobs.
2. **Single-Pass Cross-File Spotlight (`sunbeam_find` & `sunbeam_diff`) + Infinite Lossless Memory (`sunbeam_recall`) + 5 More MCP Tools (`.mcp.json`):**
   - **`sunbeam_find`:** Scales to **50,000-file monorepos**! Stage 1 ranks small/medium repos (`≤1,200` files) by full-file symbol digests and large monorepos (`>1,200` up to `50,000` files) via parallel `2,500`-path `effort="low"` `/v1/spotlight` batches + `rg` lexical union while pinning explicitly named files; Stage 2 packs up to **20–50** priority-tiered candidate files into parallel `72 KB` cross-file `/v1/spotlight` passes (`primary` + `callers/deps`, up to 6,000 lines/file), applies OMP-style **`τ 0.20`** calibrated cutoff, and renders a visual **heat-bar summary tree** (`━━━━━━ 0.97 path`) plus inline `N→code` excerpts.
   - **`sunbeam_diff`:** Hardened cross-file git diff & impact spotlight (`git diff` + full surrounding touched files packed in ONE pass; excludes `.env`/secrets/dotfiles and disables untrusted `.git/config` hooks/ext-diff/textconv) to surface bugs, broken callers, and regressions.
   - **`sunbeam_recall` ([sunbeam_memory.py](scripts/sunbeam_memory.py)):** Infinite lossless working memory over a content-addressed `0600` memory bank of all archived tool spills, shaken tool outputs, and chunked pre-compaction turns — preserving parent→child lineage across chained `/sunbeam:compact` and `/sunbeam:shake` forks (`scope="session"` strictly isolated; opt-in `scope="repo"` across recent workspace sessions).
   - Plus `sunbeam_focus_file`, `sunbeam_ask_many`, `sunbeam_search_repo`, `sunbeam_focus_log`, `sunbeam_shake_session`, and read-only `agents/sunbeam-scout.md` (tools-only — zero skills).
3. **`SubagentStart` Context Handoff + Region-Level Dual-Probe Compaction + Early Lossless Auto-Shake:**
   - **`SubagentStart` Parent Spotlight (`subagent_spotlight`, default ON):** Automatically spotlights the parent session's active files, constraints, errors, and decisions (`effort="med"`, `prompt_cache=False`, 10s dedup cache for parallel subagent fan-out, recovers `Agent`/`Task` prompts from transcript) and injects a crisp verbatim brief so subagents never start blind.
   - **Deterministic `supersedeReads` (`0 ms`, `0` network calls):** Collapses stale historical `Read`s followed by confirmed successful `Edit`/`Write`/`MultiEdit`/`NotebookEdit` or covering unfolded `Read`s before folding or compacting.
   - **True `omp`-Style Native Spotlight Compaction (zero synthetic summary walls, zero model-facing telemetry):** Scores individual message & tool-exchange regions in ONE `effort="med"` `/v1/spotlight` call (`focus` `1.0` + `state` `0.72`, `0.35` coherence floor, `0.18` recency blend), keeps high-scoring turns as **100% untouched native `user`/`assistant`/`tool_use`/`tool_result` JSONL rows**, folds medium blocks in-place, atomically drops omitted tangents, strips pre-tail thinking blocks, enforces strict Anthropic API role-alternation & 1:1 `tool_use`/`tool_result` pairing, and archives verbatim ~32 KB history chunks into `sunbeam_recall`.
   - **Zero Model-Facing Telemetry Pollution:** Strips `[Sunbeam · ...]`, `effort`, `ms`, `-%`, `KV`, and `score 0.xx` metadata from all model-facing surfaces (`PostToolUse`, `shake`, `compact`, `SubagentStart`, `PreCompact` anchor, and MCP tools) while keeping rich user visuals in `/sunbeam:*`, `statusLine`, and TUI.
   - **Early Lossless Auto-Shake (`auto_shake_proactive`, default ON) & Instant In-Place Reload:** Shakes bulky tool dumps at `200k` (`1M`) / `100k` (`200k`) with **0 turns dropped**, auto-compacts at 20% below autocompact window, and switches in-place (`same_pid`, `~0.5–1.2s`, zero shell wrapper) via Herdr (`hc keys`), `tmux`, Kitty, or WezTerm. Pass `/compact --native` anytime for a 1-shot escape hatch.
4. **Native Claude Code UI & Zero-LLM Controls:**
   - **Zero-LLM `/sunbeam:spot` Attention Heatmap X-Ray (`omp spot` parity):** Run `/sunbeam:spot` (or `/sunbeam:spot --rules` / `sunbeam_cli.py spot [file|-] [--query "..."] [--json]`) to render a truecolor 5-stop per-line attention heatmap (`0–9` quantile rank + 3-cell fractional block bar + sparkline minimap + hot/cold %) over any file, stdin stream, or your workspace `CLAUDE.md` / `AGENTS.md` / `.claude/rules/*.md`.
   - **Native `/plugin` `userConfig`** (Keychain-backed `api_key`), **zero-LLM `/sunbeam:*` commands** (`0` LLM turns, `$0`, works at 100% full context), interactive `/sunbeam:menu`, live responsive Starship-compatible `statusLine` (**flashes `☀ compacted 55k→1.3k (-98% · 54k saved)` + tab title `sunbeam -98% (55k→1.3k)` right inside the resumed session with zero model-context pollution**), mouse-enabled `curses` TUI (`sunbeam_cli.py ui`), and `SessionEnd` exit auto-shake with SHA-256 `.jsonl.gz` undo backups + active-session fork-restore (`/sunbeam:restore`).

---

## Installation

### Option 1 — Claude Code Marketplace (Recommended)
```bash
claude plugin marketplace add alexandernicholson/sunbeam-claude-plugin
claude plugin install sunbeam@sunbeam-marketplace
```
For an existing installation, refresh the marketplace and update to **1.0.0**:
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
| `sunbeam_find` | `/v1/spotlight` (+ `/v1/fold` fallback) | **Single-pass cross-file finder:** L12 full-tree catalog rank → packs candidate files alphabetically into ONE cross-file `/v1/spotlight` pass (`primary` + `deps`, warm Prefix-KV on follow-ups) |
| `sunbeam_diff` | `/v1/spotlight` (+ `/v1/fold` fallback) | **Cross-file git diff & impact spotlight:** packs `git diff` + full touched files in ONE pass (secrets/dotfiles excluded) to catch bugs, broken callers & regressions |
| `sunbeam_recall` | `/v1/fold` | **Infinite lossless working memory:** recovers exact verbatim lines from archived tool spills & pre-compaction turns across chained compaction/shake forks (`scope="session"` or `"repo"`) |
| `sunbeam_focus_file` | `/v1/fold` | Fold a large file to query-relevant lines + AST skeleton with 1-based line numbers; warms Prefix-KV cache |
| `sunbeam_ask_many` | `/v1/spotlight` | Answer 1–20 questions against one file in a single batched prefill (reuses cached KV across all questions) |
| `sunbeam_search_repo` | `/v1/spotlight` + `/v1/fold` | Attention-rank repository files & exact lines (powered by the same single-pass cross-file engine) |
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
Any setting can be overridden per session via `SUNBEAM_*` environment variables (`SUNBEAM_URL`, `SUNBEAM_API_KEY`, `SUNBEAM_EFFORT`, `SUNBEAM_BUDGET`, `SUNBEAM_MIN_LINES`, `SUNBEAM_MIN_CONTEXT_TOKENS`, `SUNBEAM_HIGH_CONTEXT_TOKENS`, `SUNBEAM_HIGH_CONTEXT_BUDGET`, `SUNBEAM_HIGH_CONTEXT_MIN_LINES`, `SUNBEAM_STATEFUL_SHAPING`, `SUNBEAM_SUBAGENT_SPOTLIGHT`, `SUNBEAM_COMPACT_ANCHOR`, `SUNBEAM_COMPACT_BUDGET`, `SUNBEAM_COMPACT_MAX_CHARS`, `SUNBEAM_COMPACT_KEEP_RECENT_TURNS`, `SUNBEAM_SHAKE_ON_EXIT`, `SUNBEAM_SHAKE_MIN_CONTEXT_TOKENS`, `SUNBEAM_SHAKE_BUDGET`, `SUNBEAM_SHAKE_MIN_LINES`, `SUNBEAM_SHAKE_MIN_CHARS`, `SUNBEAM_SHAKE_KEEP_RECENT_TURNS`, `SUNBEAM_SHAKE_CONCURRENCY`, `SUNBEAM_TOOLS`, `SUNBEAM_TIMEOUT_MS`, `SUNBEAM_AUTO_RELOAD`, `SUNBEAM_REPLACE_MANUAL_COMPACT`, `SUNBEAM_AUTO_SHAKE_PROACTIVE`, `SUNBEAM_AUTO_SHAKE_TOKENS`, `SUNBEAM_AUTO_COMPACT_PROACTIVE`, `SUNBEAM_AUTO_COMPACT_BELOW_PCT`, `SUNBEAM_AUTO_COMPACT_WINDOW_TOKENS`, `SUNBEAM_AUTO_COMPACT_TOKENS`, `SUNBEAM_COPY_RESUME_CMD`, `SUNBEAM_DEBUG`, `SUNBEAM_DISABLED`, `SUNBEAM_CONFIG_PATH`, `SUNBEAM_WORKSPACE_ROOT`).

---

## Architecture Comparison: `omp` Native Spotlight vs. Sunbeam Claude Code Plugin (`v1.0.0`)

Both [`omp`](https://github.com/can1357/oh-my-pi) (`v19.8+`) and `sunbeam-claude-plugin` (`v1.0.0`) run against the exact same Sunbeam `/v1/fold` & `/v1/spotlight` model server. While `omp` owns its native harness and `sunbeam-claude-plugin` operates cleanly over Claude Code's public hooks, MCP, and JSONL session boundaries, **`v1.0.0` pushes past parity with single-pass cross-file attention, infinite lossless session recall, and `SubagentStart` context handoff**:

### 1. Tool Results

| Dimension | `omp` (`spotlight/shape/*`, `spotlight/index.ts`) | `sunbeam-claude-plugin v1.0.0` (`sunbeam_hook.py`, `sunbeam_shape.py`, `sunbeam_memory.py`) |
|---|---|---|
| **Interception point** | Native tool pipeline (`read`, `bash`, `eval` shape themselves; all other non-error tools shaped via `shapeCalledTool`) | Claude Code `PostToolUse` + `SubagentStart` hooks (`Read`, `Bash`, `Grep`, `WebFetch`, external `mcp__*`) + 8 proactive MCP tools (zero skills) |
| **Query / intent signal** | Injects explicit `i` (intent) parameter into tool schemas + system prompt (`SPOTLIGHT_INTENT_GUIDANCE`) | Automatically inferred from `UserPromptSubmit` + live current-turn assistant text (`extract_live_turn_context`) + tool arguments (zero schema changes required) |
| **Shaping & budgeting** | Multi-layer client heuristics (AST outlines, test-run regex extractor, local JSON dump compactor, 400-char line cap) | **Unshackled model-first + dynamic probability budgeting:** treats `budget` as a ceiling rather than a noise-padding floor (`evidence_prob ≥ 0.12` / `dependency_prob ≥ 0.20` + `±2` hunk context), formats compact `≥6 KB` JSON 1 record per line for Sunbeam-1, folds bulky low-line outputs (`≥6 KB`, `≥15` lines), preserves 1-based `N→code` `Read` lines & `diff --git`/`@@` headers, and caps only pathological `>2,000`-char non-JSON blobs |
| **Recovery, re-ask & memory** | Stateful `ShapeState` collapses already-seen lines, re-ask auto-expands, spills full text to `local://` artifacts | **`flock`-protected `ShapeState`** auto-expands verbatim on re-ask + **verbatim spillback (`0600`)** with exact `Read(<spill_path>, offset, limit)` pointers + **infinite lossless memory bank (`sunbeam_recall`)** indexing every folded spill & compacted turn across chained forks |
| **Subagent handoff** | Native subagent spawning | **`SubagentStart` Parent Spotlight:** automatically injects a verbatim `effort="med"` brief of active parent files, constraints & decisions into spawned subagents (`prompt_cache=False`, 10s dedup cache) |

### 2. File Ranking & Cross-File Analysis

| Dimension | `omp` (`tools/jfind/cascade.ts`, `tools/jfind/index.ts`) | `sunbeam-claude-plugin v1.1.0` (`sunbeam_find`, `sunbeam_diff`, `sunbeam_search_repo`, `sunbeam_ask_many`, `sunbeam-scout`) |
|---|---|---|
| **Discovery & catalog** | Workspace lexical keyword scan over eligible files | Zero-stat `git ls-files` (or `os.walk`, up to **50,000 files**, skipping binaries/dotfiles/secrets/`node_modules`); full-file 256 KB symbol digests on `≤1,200`-file repos, fast pure POSIX paths on `>1,200`-file monorepos |
| **Stage 1: Full-tree ranking** | Parallel Spotlight filename ranking across 15,000+ paths + lexical scan; explicitly named files skip ranking | **Adaptive 50K-file `effort="low"` (L12) `/v1/spotlight`:** full-file symbol digests (`≤1,200` files) OR parallel `2,500`-path batches + `rg` lexical union (`>1,200` files), **always pinning explicitly named files** |
| **Stage 2: Cross-file localization** | Per-file window sketching → full-passage verification returning top 3 heat ranges (`τ 0.20`, 20 files read, heat-bar tree) | **Priority-tiered parallel cross-file `/v1/spotlight` (`primary` + `callers/deps`, default 20 / max 50 files, `72 KB`/pass)** with OMP-style **heat-bar summary tree** (`━━━━━━ 0.97`), **`τ 0.20`** cutoff, AND inline `N→code` excerpts; plus **`sunbeam_diff`** packing `git diff` + full touched files in ONE pass |

### 3. Compaction & Lossless Recall

| Dimension | `omp` (`session/compaction/spotlight.ts`, `shake.ts`, `registry.ts`) | `sunbeam-claude-plugin v1.0.0` (`sunbeam_hook.py`, `sunbeam_shake.py`, `sunbeam_memory.py`, `sunbeam_reload.py`) |
|---|---|---|
| **Method ladder** | Native in-place `methodOrder`: `remote → snapcompact → handoff → spotlight → shake → smolscan → soft` (plus `idleMethodOrder`) | **Two-stage proactive ladder:** Stage 0 **Early Lossless Auto-Shake** at `200k` tok (`1M`) / `100k` (`200k`) (`0` turns dropped) → Stage 1 lossless Shake → Stage 2 **Region-Level Dual-Probe Spotlight Compact** → Stage 3 Claude native LLM `/compact` + Compaction Anchor |
| **How history is updated** | Mutates live session history in-place inside `omp` | Writes a clean fork (`<new-uuid>.jsonl`, original untouched), **archives verbatim ~32 KB pre-compaction chunks & links parent→child lineage in `sunbeam_memory`**, and **auto-switches in-place (`same_pid`, ~0.5–1.2s)** via Herdr (`hc`), `tmux`, Kitty, or WezTerm |
| **Post-compaction recovery** | Compacted text is gone from active context | **`sunbeam_recall(query)`** scans all archived spills & pre-compaction turns across chained forks in ONE `/v1/fold` pass and recovers **exact verbatim lines** from hours earlier |
| **Dead-read elimination** | `supersedeReads = true` drops earlier reads superseded by later edits/reads | **Deterministic `supersedeReads` (`0 ms`, `0` network calls):** collapses historical `Read` blocks later mutated by confirmed successful `Edit`/`Write`/`MultiEdit`/`NotebookEdit` or covered by a later unfolded `Read` in both Shake and Compact |
| **Scoring & granularity** | Dual-probe Spotlight ranking (`followup + 0.72 × state`), `0.35` turn-coherence floor, `0.18` recency blend; region → turn auto-switch | **Region-Level Dual-Probe Spotlight** (zero `2k/3k` pre-chopping, up to `64 KB`/block; scores real message & tool regions directly at `effort="med"` up to 60 regions / 400k chars, auto-switching to rich 4k-char turns on marathon sessions) with `focus` `1.0` + `state` `0.72`, `0.35` coherence floor, `0.18` recency blend, and progressive Tier A verbatim / Tier B folded / Tier C 1-line index (with 15-min caching) |
| **Target budget & triggers** | `spotlightTargetTokens = 64,000`, `keepRecentTokens = 20,000`, `thresholdPercent = 80%`, `idleThresholdTokens = 200,000` | OMP-parity **`≤256k` chars (`~64k` tok)** on `1M` (`≤128k` chars / `~32k` tok on `200k`), last **3 turns** verbatim. Triggers early lossless auto-shake at **`200k` / `100k`**, proactive auto-compact at **20% below autocompact window**, replaces manual `/compact` (`/compact --native` escape hatch), and auto-shakes on `SessionEnd` (`≥80k` tok) with SHA-256 `.jsonl.gz` undo backups + active-session fork-restore |

---

## Running Tests, Live Benchmarks & Validation

```bash
python3 -m unittest discover -s tests -v
python3 tests/bench_live.py         # 8-scenario live recall, cross-file KV & recall benchmark
python3 tests/bench_e2e_claude.py   # Real `claude -p` head-to-head shootout (Raw vs. Sunbeam v1.0.0)
claude plugin validate .
```

### Real `claude -p` Head-to-Head Shootout (`sonnet`, 3-file architectural trace on this repo)

| Metric | Raw Claude Code | **Sunbeam `v1.0.0`** | Delta |
| :--- | :---: | :---: | :---: |
| **Ground-Truth Accuracy** | `8/8` | **`8/8`** | `0%` loss |
| **Total Input Tokens** | `144,963` | **`96,766`** | **`-33.2%`** |
| **Uncached / Written Tokens** | `23,322` | **`14,981`** | **`-35.8%`** |
| **Claude API Cost (USD)** | `$0.1257` | **`$0.0883`** | **`-29.8%`** |
| **Wall-Clock Latency** | `24.3 s` | **`19.2 s`** | **`-21.0%` faster** |

## License

Apache-2.0
