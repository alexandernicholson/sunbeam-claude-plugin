#!/usr/bin/env python3
"""CLI helper for /sunbeam:status and /sunbeam:fold slash commands (pure Python 3 stdlib)."""
from __future__ import annotations

import json
import os
import statistics
import sys
import urllib.request
from pathlib import Path

from sunbeam_hook import STATS_FILE, call_sunbeam_fold


def cmd_status() -> int:
    base_url = os.environ.get("SUNBEAM_URL", "http://127.0.0.1:8091").strip().rstrip("/")
    effort = os.environ.get("SUNBEAM_EFFORT", "high")
    budget = os.environ.get("SUNBEAM_BUDGET", "0.25")
    min_lines = os.environ.get("SUNBEAM_MIN_LINES", "120")
    disabled = os.environ.get("SUNBEAM_DISABLED", "0")
    print(f"Sunbeam URL     : {base_url}")
    print(f"Config          : effort={effort} budget={budget} min_lines={min_lines} disabled={disabled}")

    for path in ("/health", "/metrics"):
        try:
            with urllib.request.urlopen(f"{base_url}{path}", timeout=3.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            print(f"{path:16s}: {json.dumps(data)}")
        except Exception as exc:
            print(f"{path:16s}: UNREACHABLE ({type(exc).__name__}: {exc})")

    if STATS_FILE.is_file():
        rows = []
        for ln in STATS_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            if ln.strip():
                try:
                    rows.append(json.loads(ln))
                except Exception:
                    pass
        if rows:
            comps = [float(r.get("compression_pct", 0.0)) for r in rows]
            lats = [float(r.get("latency_ms", 0.0)) for r in rows]
            tot_in = sum(int(r.get("n_lines", 0)) for r in rows)
            tot_kept = sum(int(r.get("n_kept", 0)) for r in rows)
            print(
                f"Local stats     : folded={len(rows)} outputs | lines={tot_kept}/{tot_in} kept "
                f"(avg -{statistics.mean(comps):.1f}%) | median_lat={statistics.median(lats):.1f}ms"
            )
    else:
        print("Local stats     : no folded tool outputs recorded yet")
    return 0


def cmd_fold(file_path: str, query: str) -> int:
    p = Path(file_path)
    if not p.is_file():
        sys.stderr.write(f"File not found: {file_path}\n")
        return 1
    doc = p.read_text(encoding="utf-8", errors="ignore")
    base_url = os.environ.get("SUNBEAM_URL", "http://127.0.0.1:8091").strip()
    effort = os.environ.get("SUNBEAM_EFFORT", "high").strip().lower()
    budget = float(os.environ.get("SUNBEAM_BUDGET", "0.25"))
    timeout_s = float(os.environ.get("SUNBEAM_TIMEOUT_MS", "10000")) / 1000.0
    api_key = os.environ.get("SUNBEAM_API_KEY", "").strip()

    res = call_sunbeam_fold(
        base_url=base_url,
        document=doc,
        query=query,
        effort=effort,
        budget=budget,
        session_id="cli-fold",
        timeout_s=timeout_s,
        api_key=api_key,
    )
    print(
        f"[Sunbeam folded {file_path}: kept {res.get('n_kept')}/{res.get('n_lines')} lines, "
        f"tier={res.get('abstention_tier')}, {res.get('latency_ms', 0):.1f}ms]"
    )
    print(res.get("folded_document", ""))
    return 0


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] == "status":
        return cmd_status()
    if sys.argv[1] == "fold" and len(sys.argv) >= 4:
        return cmd_fold(sys.argv[2], " ".join(sys.argv[3:]))
    sys.stderr.write("Usage: sunbeam_cli.py status | fold <file_path> <query>\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
