#!/usr/bin/env python3
"""
Real End-to-End Claude Code CLI Head-to-Head Shootout (`raw` vs `Sunbeam v1.0.0`).

Runs identical multi-file architectural tracing tasks via local `claude -p --output-format json`
with Sunbeam disabled (native Read/Grep/Glob only) vs. Sunbeam v1.0.0 enabled (PostToolUse
dynamic folding + cross-file MCP spotlight tools), comparing:
  - Verifiable ground-truth answer accuracy
  - Total input / cache-read / cache-creation / output tokens & USD cost reported by Claude CLI
  - Number of turns & wall-clock latency

Usage:
  python3 tests/bench_e2e_claude.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

TASK_PROMPT = (
    "Answer concisely with exact file paths, line numbers, and exact numbers from this repository (do not guess; inspect the code):\n"
    "1. In `keep_mask_from_fold_response`, what are the exact default values of `ev_threshold`, `dep_threshold`, `strong_ev_threshold`, `hunk_radius`, and the `max_ev` gate?\n"
    "2. In `_compact_turns_dual_probe`, what are the exact thresholds/fractions for verbatim vs. folded vs. omitted units and the `state` probe weight?\n"
    "3. In `sunbeam_memory.py`, what is `MAX_LINEAGE_DEPTH`, `MEMORY_TTL_SECS`, and which function links a compacted child fork to its parent session?\n"
    "Return a crisp bulleted answer."
)

GROUND_TRUTH_CHECKS: list[tuple[str, tuple[str, ...]]] = [
    ("ev_threshold=0.12", ("0.12",)),
    ("dep_threshold=0.20", ("0.20", "0.2")),
    ("strong_ev=0.25", ("0.25",)),
    ("max_ev=0.45", ("0.45",)),
    ("state_weight=0.72", ("0.72",)),
    ("verbatim=0.35/folded=0.18", ("0.35",)),
    ("MAX_LINEAGE_DEPTH=12", ("12",)),
    ("link_parent_session", ("link_parent_session",)),
]

SUNBEAM_MCP_TOOLS = [
    "mcp__plugin_sunbeam_sunbeam__sunbeam_find",
    "mcp__plugin_sunbeam_sunbeam__sunbeam_diff",
    "mcp__plugin_sunbeam_sunbeam__sunbeam_recall",
    "mcp__plugin_sunbeam_sunbeam__sunbeam_focus_file",
    "mcp__plugin_sunbeam_sunbeam__sunbeam_ask_many",
    "mcp__plugin_sunbeam_sunbeam__sunbeam_search_repo",
    "mcp__plugin_sunbeam_sunbeam__sunbeam_focus_log",
    "mcp__plugin_sunbeam_sunbeam__sunbeam_shake_session",
]


def _run_claude(mode: str, *, model: str = "sonnet") -> dict[str, Any]:
    env = dict(os.environ)
    cmd = [
        "claude",
        "-p",
        TASK_PROMPT,
        "--output-format",
        "json",
        "--permission-mode",
        "bypassPermissions",
        "--no-session-persistence",
        "--model",
        model,
        "--max-turns",
        "12",
    ]
    if mode == "raw":
        env["SUNBEAM_ENABLED"] = "false"
        cmd.extend(["--disallowedTools", ",".join(SUNBEAM_MCP_TOOLS)])
    else:
        env["SUNBEAM_ENABLED"] = "true"
        env["SUNBEAM_MIN_LINES"] = "60"

    t0 = time.monotonic()
    proc = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=240)
    wall_s = time.monotonic() - t0
    if proc.returncode != 0:
        raise RuntimeError(f"claude ({mode}) exited {proc.returncode}: {(proc.stderr or proc.stdout)[:400]}")
    parsed = json.loads(proc.stdout)
    if isinstance(parsed, list):
        data = next((e for e in reversed(parsed) if isinstance(e, dict) and e.get("type") == "result"), {})
    elif isinstance(parsed, dict):
        data = parsed
    else:
        data = {}
    text = str(data.get("result") or "")
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    in_tok = int(usage.get("input_tokens") or 0)
    cr_tok = int(usage.get("cache_read_input_tokens") or 0)
    cc_tok = int(usage.get("cache_creation_input_tokens") or 0)
    out_tok = int(usage.get("output_tokens") or 0)
    tot_ctx_tok = in_tok + cr_tok + cc_tok
    passed = [name for name, alts in GROUND_TRUTH_CHECKS if any(a in text for a in alts)]
    return {
        "mode": mode,
        "accuracy": f"{len(passed)}/{len(GROUND_TRUTH_CHECKS)}",
        "passed_n": len(passed),
        "total_n": len(GROUND_TRUTH_CHECKS),
        "missed": [name for name, _ in GROUND_TRUTH_CHECKS if name not in passed],
        "total_input_tokens": tot_ctx_tok,
        "new_input_tokens": in_tok + cc_tok,
        "cache_read_tokens": cr_tok,
        "output_tokens": out_tok,
        "cost_usd": float(data.get("total_cost_usd") or 0.0),
        "num_turns": int(data.get("num_turns") or 0),
        "wall_s": round(wall_s, 1),
    }


def main() -> int:
    model = sys.argv[1] if len(sys.argv) > 1 else "sonnet"
    print(f"Running real `claude -p` head-to-head shootout (model={model}) on {ROOT.name}...\n")
    raw = _run_claude("raw", model=model)
    sb = _run_claude("sunbeam", model=model)

    tok_delta = 100.0 * (1.0 - sb["total_input_tokens"] / max(1, raw["total_input_tokens"]))
    new_tok_delta = 100.0 * (1.0 - sb["new_input_tokens"] / max(1, raw["new_input_tokens"]))
    cost_delta = 100.0 * (1.0 - sb["cost_usd"] / max(1e-9, raw["cost_usd"]))

    print(f"{'Metric':<28} {'Raw Claude Code':>18} {'Sunbeam v1.0.0':>18} {'Delta':>14}")
    print("-" * 82)
    print(f"{'Ground-Truth Accuracy':<28} {raw['accuracy']:>18} {sb['accuracy']:>18} {'':>14}")
    print(f"{'Total Input Tokens':<28} {raw['total_input_tokens']:>18,} {sb['total_input_tokens']:>18,} {-tok_delta:>+13.1f}%")
    print(f"{'Uncached/Written Tokens':<28} {raw['new_input_tokens']:>18,} {sb['new_input_tokens']:>18,} {-new_tok_delta:>+13.1f}%")
    print(f"{'Output Tokens':<28} {raw['output_tokens']:>18,} {sb['output_tokens']:>18,} {'':>14}")
    print(f"{'Claude API Cost (USD)':<28} {'$' + format(raw['cost_usd'], '.4f'):>18} {'$' + format(sb['cost_usd'], '.4f'):>18} {-cost_delta:>+13.1f}%")
    print(f"{'Turns':<28} {raw['num_turns']:>18} {sb['num_turns']:>18} {'':>14}")
    print(f"{'Wall-Clock Latency':<28} {str(raw['wall_s']) + 's':>18} {str(sb['wall_s']) + 's':>18} {'':>14}")
    print("-" * 82)
    if raw["missed"] or sb["missed"]:
        print(f"Missed (raw): {raw['missed']} | Missed (sunbeam): {sb['missed']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
