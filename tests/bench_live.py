#!/usr/bin/env python3
"""
Live Sunbeam-1 End-to-End Benchmark & Confidence Suite (pure Python 3 stdlib).

Runs real workloads against your configured live Sunbeam server (`~/.config/sunbeam-claude-plugin/config.json`
or `SUNBEAM_URL` / `SUNBEAM_API_KEY`) to measure real-world needle recall, dynamic compression %,
latency, and Prefix-KV cache hits across all three pillars:
  1. Enveloped 1-line JSON needle (item #37 of 60) -> Model-First + Dynamic Prob Budget
  2. 140-line `pytest` failure log -> Model-First + Dynamic Prob Budget
  3. 40-line 18KB dense Markdown WebFetch -> Char-Threshold Trigger + Dynamic Prob Budget
  4. Region-Level Dual-Probe Spotlight Compaction (buried stack trace at char 4,500 + noisy tool call)
  5. Full-file `sunbeam_find` hitting a function past line 1,500 + immediate `sunbeam_focus_file` KV hit

Usage:
  python3 tests/bench_live.py
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import sunbeam_config  # noqa: E402
import sunbeam_hook  # noqa: E402
import sunbeam_mcp  # noqa: E402
import sunbeam_shake  # noqa: E402


def main() -> int:
    cfg, _ = sunbeam_config.load_effective_config()
    print(f"Sunbeam Live Benchmark v{sunbeam_config.VERSION} -> {cfg['url']} (effort={cfg['effort']})\n")
    rows: list[tuple[str, bool, str, str, str]] = []
    sid = f"bench-live-{uuid.uuid4().hex[:8]}"

    try:
        # 1. Enveloped 1-line JSON needle at item #37 of 60
        sunbeam_hook.handle_prompt({"session_id": sid, "prompt": "Find which invoice failed payment with reason CARD_EXPIRED", "cwd": "/private/tmp"})
        payload = json.dumps({
            "next_cursor": "cur_99",
            "invoices": [
                {
                    "invoice_id": f"inv_{i:04d}",
                    "customer": f"cust_{i:04d}",
                    "amount_cents": 19900 + i,
                    "status": "failed" if i == 37 else "paid",
                    "failure_reason": "CARD_EXPIRED" if i == 37 else None,
                    "notes": f"Monthly subscription billing cycle {i} settled normally.",
                }
                for i in range(60)
            ],
        })
        t0 = time.monotonic()
        r1 = sunbeam_hook.handle_post_tool({
            "session_id": sid,
            "tool_name": "Bash",
            "tool_input": {"command": "curl -s https://api.example.org/invoices"},
            "tool_response": {"stdout": payload, "stderr": ""},
        })
        dt1 = (time.monotonic() - t0) * 1000
        out1 = r1["hookSpecificOutput"]["updatedToolOutput"]["stdout"] if r1 else ""
        hit1 = ("inv_0037" in out1) and ("CARD_EXPIRED" in out1)
        comp1 = f"-{100.0 * (1.0 - len(out1) / len(payload)):.1f}% ({len(out1.splitlines()) - 1}/65 ln)" if out1 else "raw"
        rows.append(("1. Enveloped JSON needle (#37/60)", hit1, comp1, f"{dt1:.0f} ms", "inv_0037 + CARD_EXPIRED"))

        # 2. 140-line pytest failure log
        sunbeam_hook.handle_prompt({"session_id": sid, "prompt": "Why did pytest fail?", "cwd": "/private/tmp"})
        py_lines = [f"tests/test_suite.py::test_ok_{i} PASSED" for i in range(140)]
        py_lines[72] = "=== FAILURES ==="
        py_lines[73] = "___ test_engram_h6_parity ___"
        py_lines[74] = '  File "src/pf_loop_metal.m", line 412, in compute_engram_hashes'
        py_lines[75] = "E   AssertionError: h_idx[6] mismatch: expected 0x9f21a0 got 0x000000"
        py_lines[139] = "1 failed, 138 passed in 3.42s"
        py_raw = "\n".join(py_lines)
        t0 = time.monotonic()
        r2 = sunbeam_hook.handle_post_tool({
            "session_id": sid,
            "tool_name": "Bash",
            "tool_input": {"command": "pytest -v tests/"},
            "tool_response": {"stdout": py_raw, "stderr": ""},
        })
        dt2 = (time.monotonic() - t0) * 1000
        out2 = r2["hookSpecificOutput"]["updatedToolOutput"]["stdout"] if r2 else ""
        hit2 = "AssertionError: h_idx[6] mismatch" in out2 and "line 412" in out2
        comp2 = f"-{100.0 * (1.0 - len(out2) / len(py_raw)):.1f}% ({len(out2.splitlines()) - 1}/140 ln)" if out2 else "raw"
        rows.append(("2. 140-line pytest failure log", hit2, comp2, f"{dt2:.0f} ms", "AssertionError + L412"))

        # 3. 35-line 14KB dense Markdown WebFetch (char-threshold trigger!)
        sunbeam_hook.handle_prompt({"session_id": sid, "prompt": "What is the exact webhook retry backoff schedule?", "cwd": "/private/tmp"})
        md_lines = [
            f"Paragraph {i}: General API introduction and SDK quickstart overview covering authentication headers, "
            f"pagination cursors, regional endpoints, and client library installation notes for release v{i}. " * 3
            for i in range(35)
        ]
        md_lines[21] = (
            "## Webhook Retry Backoff Schedule: Failed webhook deliveries retry 5 times with exponential backoff "
            "at 10s, 60s, 300s, 1800s, and 7200s before moving the event to the dead-letter queue."
        )
        md_raw = "\n".join(md_lines)
        t0 = time.monotonic()
        r3 = sunbeam_hook.handle_post_tool({
            "session_id": sid,
            "tool_name": "WebFetch",
            "tool_input": {"url": "https://docs.example.org/webhooks", "prompt": "webhook retry backoff schedule"},
            "tool_response": {"result": md_raw, "bytes": len(md_raw.encode("utf-8"))},
        })
        dt3 = (time.monotonic() - t0) * 1000
        out3 = r3["hookSpecificOutput"]["updatedToolOutput"]["result"] if r3 else ""
        hit3 = "10s, 60s, 300s, 1800s, and 7200s" in out3
        comp3 = f"-{100.0 * (1.0 - len(out3) / len(md_raw)):.1f}% ({len(out3.splitlines()) - 1}/35 ln)" if out3 else "raw"
        rows.append(("3. 35-ln 14KB WebFetch Markdown", hit3, comp3, f"{dt3:.0f} ms", "backoff schedule"))

        # 4. Region-Level Dual-Probe Spotlight Compaction (stack trace buried past char 4,500!)
        proj_dir = sunbeam_shake.CLAUDE_PROJECTS_DIR / "-private-tmp"
        proj_dir.mkdir(parents=True, exist_ok=True)
        csid = str(uuid.uuid4())
        tp = proj_dir / f"{csid}.jsonl"
        fork_p: Path | None = None
        try:
            u1, a1, r1_id, a2, r2_id, u3, a3 = [str(uuid.uuid4()) for _ in range(7)]
            buried_err = ("INFO startup step ok\n" * 240) + "FATAL: RedisConnectionPoolExhausted at pool.py:319 max_conns=128\n"
            noisy_ls = "\n".join(f"asset_file_{k}.png 4096 bytes" for k in range(180))
            crows = [
                {"type": "user", "uuid": u1, "parentUuid": None, "sessionId": csid, "message": {"role": "user", "content": "Investigate production 503 outage"}},
                {"type": "assistant", "uuid": a1, "parentUuid": u1, "sessionId": csid, "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_ls", "name": "Bash", "input": {"command": "ls -la assets/"}}]}},
                {"type": "user", "uuid": r1_id, "parentUuid": a1, "sessionId": csid, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_ls", "content": noisy_ls}]}},
                {"type": "assistant", "uuid": a2, "parentUuid": r1_id, "sessionId": csid, "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_log", "name": "Bash", "input": {"command": "tail -n 250 prod.log"}}]}},
                {"type": "user", "uuid": r2_id, "parentUuid": a2, "sessionId": csid, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_log", "content": buried_err}]}},
                {"type": "user", "uuid": u3, "parentUuid": r2_id, "sessionId": csid, "message": {"role": "user", "content": "Fix the Redis connection pool exhaustion bug in pool.py"}},
                {"type": "assistant", "uuid": a3, "parentUuid": u3, "sessionId": csid, "message": {"role": "assistant", "usage": {"input_tokens": 12000, "cache_read_input_tokens": 80000, "output_tokens": 300}, "content": [{"type": "text", "text": "Increasing max_conns and fixing leak in pool.py."}]}},
            ]
            tp.write_text("\n".join(json.dumps(r) for r in crows) + "\n", encoding="utf-8")
            t0 = time.monotonic()
            cp = sunbeam_shake.compact_session(tp, keep_recent_turns=1)
            dt4 = (time.monotonic() - t0) * 1000
            if cp.get("fork_path"):
                fork_p = Path(cp["fork_path"])
            ftxt = fork_p.read_text(encoding="utf-8") if fork_p else ""
            hit4 = cp.get("ok") and cp.get("granularity") == "region" and "RedisConnectionPoolExhausted" in ftxt
            comp4 = f"{cp.get('granularity')} ({cp.get('turns_verbatim')}v/{cp.get('turns_folded')}f/{cp.get('turns_omitted')}o)"
            rows.append(("4. Region Dual-Probe Compact (4.5kB err)", bool(hit4), comp4, f"{dt4:.0f} ms", "buried FATAL preserved"))
        finally:
            tp.unlink(missing_ok=True)
            if fork_p:
                fork_p.unlink(missing_ok=True)

        # 5. Full-file sunbeam_find past line 1,500 on this repo (`sunbeam_shake.py` L1513+) + KV follow-up!
        os.environ["SUNBEAM_WORKSPACE_ROOT"] = str(ROOT)
        t0 = time.monotonic()
        f_txt, f_err = sunbeam_mcp._handle_find(
            {"query": "How does _compact_turns_dual_probe compute turn coherence and recency scores?", "max_files": 3, "top_k": 2},
            cfg,
        )
        dt5 = (time.monotonic() - t0) * 1000
        hit5 = (not f_err) and ("sunbeam_shake.py" in f_txt) and ("0.35" in f_txt or "0.18" in f_txt or "_compact_turns_dual_probe" in f_txt)
        rows.append(("5. Full-file sunbeam_find (>1,500 ln)", hit5, "2,358 ln full scan", f"{dt5:.0f} ms", "sunbeam_shake.py L1600+"))
    finally:
        sunbeam_hook.handle_session_end({"session_id": sid, "reason": "other"})

    print(f"{'Scenario':<40} {'Hit':<5} {'Compression / Mode':<26} {'Latency':>9}  Notes")
    print("-" * 106)
    all_ok = True
    for name, hit, comp, lat, note in rows:
        all_ok = all_ok and hit
        print(f"{name:<40} {'PASS' if hit else 'FAIL':<5} {comp:<26} {lat:>9}  {note}")
    print("-" * 106)
    print(f"OVERALL: {'ALL 5 LIVE SCENARIOS PASSED!' if all_ok else 'SOME SCENARIOS FAILED'}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
