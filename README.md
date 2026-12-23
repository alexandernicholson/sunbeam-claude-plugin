# Sunbeam Claude Code Plugin (`v0.9.0`)

Full-stack, zero-dependency, unshackled model-first attention-trained context folding and native Claude Code UI via a live `sunbeam-server` (`/v1/fold` & `/v1/spotlight`).

Works **hands-free out of the box** with recall-first flagship defaults (**`balanced`** preset):
1. **Unshackled Model-First `PostToolUse` Folding + Probability-Driven Dynamic Budgeting ([sunbeam_shape.py](scripts/sunbeam_shape.py)):**
   - **Calibrated dynamic budgeting:** Treats `budget` as a smart ceiling rather than a noise-padding floor — when Sunbeam-1 has high-confidence hits (`max(evidence_prob) ≥ 0.45`), keeps only lines above calibrated probability (`evidence_prob ≥ 0.12` or `dependency_prob ≥ 0.20`) plus `±2` hunk context, cutting sparse logs & JSON by **90–95%** while keeping full detail on dense source files.
   - **Zero artificial line-count blind spots:** Compact single-line JSON arrays & paginated API envelopes (`≥6 KB`) are formatted 1 atomic record per line for Sunbeam-1; bulky non-JSON outputs (`≥6 KB` & `≥15` lines, e.g. dense `WebFetch` Markdown / CSV) also go straight to Sunbeam-1 (`timeout_ms = 30000` default).
   - **Re-ask auto-expand + verbatim spillback (`0600`):** Auto-expands re-asked `Read` ranges or `≥45%` hidden outputs verbatim (cleared on `PostCompact`/`SessionEnd`), spills folded non-file outputs with exact `Read(<spill_path>, offset, limit)` pointers, preserves 1-based `N→code` `Read` lines + `diff --git`/`@@` headers, and caps only pathological `>2,000`-char non-JSON blobs.
2. **Full-File 2-Stage Semantic Finder (`sunbeam_find`) + 5 Spotlight MCP Tools (`.mcp.json`):**
   - **`sunbeam_find`:** Stage 1 scores up to 2,000 workspace files (`rel :: top-level symbols`) in ONE `effort="low"` `/v1/spotlight` pass (pinning explicitly named files); Stage 2 scans **full files up to 6,000 lines / 1 MiB** at configured `effort` (`high` default), sharing your active session's Prefix-KV cache so immediate `sunbeam_focus_file` follow-ups hit warm cache.
   - Plus `sunbeam_focus_file` & `sunbeam_focus_log` (both with dynamic probability budgeting), `sunbeam_ask_many` (1–20 batched questions over 1 Prefix-KV prefill), `sunbeam_search_repo`, `sunbeam_shake_session`, and read-only `agents/sunbeam-scout.md` (tools-only — zero skills).
3. **Deterministic `supersedeReads` + Region-Level Dual-Probe Spotlight Compaction + Early Lossless Auto-Shake:**
   - **Deterministic `supersedeReads` (`0 ms`, `0` network calls):** Collapses stale historical `Read`s followed by confirmed successful `Edit`/`Write`/`MultiEdit`/`NotebookEdit` or covering unfolded `Read`s before folding or compacting.
   - **Region-Level Dual-Probe Spotlight Compaction (zero `2k/3k` pre-chopping):** Preserves up to `64 KB` per message/tool block (no artificial truncation of stack traces or diffs!), scores individual message & tool-exchange regions directly in ONE `effort="med"` `/v1/spotlight` call (`focus` `1.0` + `state` `0.72`, `0.35` coherence floor, `0.18` recency blend; auto-switches to rich 4k-char turns above 60 regions), and allocates our OMP-parity `≤256k`-char (`~64k` tok on `1M`) budget across Tier A (100% verbatim), Tier B (folded), and Tier C (1-line index).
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
For an existing installation, refresh the marketplace and update to **0.9.0**:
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

## Architecture Comparison: `omp` Native Spotlight vs. Sunbeam Claude Code Plugin (`v0.9.0`)

Both [`omp`](https://github.com/can1357/oh-my-pi) (`v19.8+`) and `sunbeam-claude-plugin` (`v0.9.0`) run against the exact same Sunbeam `/v1/fold` & `/v1/spotlight` model server. While `omp` owns its native harness and `sunbeam-claude-plugin` operates cleanly over Claude Code's public hooks, MCP, and JSONL session boundaries, **`v0.9.0` unleashes Sunbeam-1 directly across all three pillars (tools-only, zero skills, zero artificial limits)**:

### 1. Tool Results

| Dimension | `omp` (`spotlight/shape/*`, `spotlight/index.ts`) | `sunbeam-claude-plugin v0.9.0` (`sunbeam_hook.py`, `sunbeam_shape.py`) |
|---|---|---|
| **Interception point** | Native tool pipeline (`read`, `bash`, `eval` shape themselves; all other non-error tools shaped via `shapeCalledTool`) | Claude Code `PostToolUse` hook (`Read`, `Bash`, `Grep`, `WebFetch`, external `mcp__*`) + 6 proactive MCP tools (zero skills) |
| **Query / intent signal** | Injects explicit `i` (intent) parameter into tool schemas + system prompt (`SPOTLIGHT_INTENT_GUIDANCE`) | Automatically inferred from `UserPromptSubmit` + live current-turn assistant text (`extract_live_turn_context`) + tool arguments (zero schema changes required) |
| **Shaping & budgeting** | Multi-layer client heuristics (AST outlines, test-run regex extractor, local JSON dump compactor, 400-char line cap) | **Unshackled model-first + dynamic probability budgeting:** treats `budget` as a ceiling rather than a noise-padding floor (`evidence_prob ≥ 0.12` / `dependency_prob ≥ 0.20` + `±2` hunk context), formats compact `≥6 KB` JSON 1 record per line for Sunbeam-1, folds bulky low-line outputs (`≥6 KB`, `≥15` lines), preserves 1-based `N→code` `Read` lines & `diff --git`/`@@` headers, and caps only pathological `>2,000`-char non-JSON blobs |
| **Recovery & re-ask** | Stateful `ShapeState` collapses already-seen lines, re-ask auto-expands, spills full text to `local://` artifacts | **`flock`-protected `ShapeState`** auto-expands verbatim on re-ask (overlapping `Read` range or `≥45%` hidden output, cleared on `PostCompact`/`SessionEnd`) + **verbatim spillback (`0600`, bounded & auto-cleaned)** with exact `Read(<spill_path>, offset, limit)` pointers in every fold marker + narrow `Read(offset, limit)` zoom bypass |
| **Experimentation & fallback** | Built-in `holdout` / `scoreFree` A/B shares and rule-based fallback | Strict fail-open passthrough on server timeout/error (`timeout_ms = 30000`) |

### 2. File Ranking

| Dimension | `omp` (`tools/jfind/cascade.ts`, `tools/jfind/index.ts`) | `sunbeam-claude-plugin v0.9.0` (`sunbeam_find`, `sunbeam_search_repo`, `sunbeam_ask_many`, `sunbeam-scout`) |
|---|---|---|
| **Discovery & catalog** | Workspace lexical keyword scan over eligible files | `git ls-files` (or `os.walk`, up to **2,000 files**, skipping dotfiles/secrets/binaries/`node_modules`, supporting `**` globs) + fast 4 KB top-level symbol/export digest (`rel_path :: sym1, sym2, ...`) |
| **Stage 1: Full-tree ranking** | Single-request Spotlight filename ranking across candidate tree; explicitly named files skip ranking | **Single-request `effort="low"` (L12) `/v1/spotlight`** ranking across the full workspace file+symbol catalog (batched at 500/req), **always pinning explicitly named files** (graceful lexical fallback if `/v1/spotlight` unavailable) |
| **Stage 2: Passage localization** | Byte-bounded window sketching → full-passage verification returning top 3 heat ranges per hit | **Full-file localization (up to 6,000 lines / 1 MiB, zero 1,200-line blind spot)** at configured `effort` (`high` default), merging kept lines into exact **contiguous `Lstart–Lend` heat spans** and sharing your session's Prefix-KV cache with `sunbeam_focus_file` / `sunbeam_ask_many` |

### 3. Compaction

| Dimension | `omp` (`session/compaction/spotlight.ts`, `shake.ts`, `registry.ts`) | `sunbeam-claude-plugin v0.9.0` (`sunbeam_hook.py`, `sunbeam_shake.py`, `sunbeam_reload.py`) |
|---|---|---|
| **Method ladder** | Native in-place `methodOrder`: `remote → snapcompact → handoff → spotlight → shake → smolscan → soft` (plus `idleMethodOrder`) | **Two-stage proactive ladder:** Stage 0 **Early Lossless Auto-Shake** at `200k` tok (`1M`) / `100k` (`200k`) (`0` turns dropped) → Stage 1 lossless Shake → Stage 2 **Region-Level Dual-Probe Spotlight Compact** → Stage 3 Claude native LLM `/compact` + Compaction Anchor |
| **How history is updated** | Mutates live session history in-place inside `omp` | Writes a clean fork (`<new-uuid>.jsonl`, original untouched) and **auto-switches in-place (`same_pid`, ~0.5–1.2s, zero restart, zero shell wrapper)** via `/resume <new-uuid>` in Herdr (`hc`), `tmux`, Kitty, or WezTerm |
| **Dead-read elimination** | `supersedeReads = true` drops earlier reads superseded by later edits/reads | **Deterministic `supersedeReads` (`0 ms`, `0` network calls):** collapses historical `Read` blocks later mutated by confirmed successful `Edit`/`Write`/`MultiEdit`/`NotebookEdit` or covered by a later unfolded `Read` in both Shake and Compact |
| **Scoring & granularity** | Dual-probe Spotlight ranking (`followup + 0.72 × state`), `0.35` turn-coherence floor, `0.18` recency blend; region → turn auto-switch | **Region-Level Dual-Probe Spotlight** (zero `2k/3k` pre-chopping, up to `64 KB`/block; scores real message & tool regions directly at `effort="med"` up to 60 regions / 400k chars, auto-switching to rich 4k-char turns on marathon sessions) with `focus` `1.0` + `state` `0.72`, `0.35` coherence floor, `0.18` recency blend, and progressive Tier A verbatim / Tier B folded / Tier C 1-line index (with 15-min caching) |
| **Target budget & triggers** | `spotlightTargetTokens = 64,000`, `keepRecentTokens = 20,000`, `thresholdPercent = 80%`, `idleThresholdTokens = 200,000` | OMP-parity **`≤256k` chars (`~64k` tok)** on `1M` (`≤128k` chars / `~32k` tok on `200k`), last **3 turns** verbatim. Triggers early lossless auto-shake at **`200k` / `100k`**, proactive auto-compact at **20% below autocompact window**, replaces manual `/compact` (`/compact --native` escape hatch), and auto-shakes on `SessionEnd` (`≥80k` tok) with SHA-256 `.jsonl.gz` undo backups + active-session fork-restore |

---

## Running Tests, Live Benchmark & Validation

```bash
python3 -m unittest discover -s tests -v
python3 tests/bench_live.py   # Live E2E recall, dynamic compression & latency against your configured Sunbeam server
claude plugin validate .
```

## License

Apache-2.0
