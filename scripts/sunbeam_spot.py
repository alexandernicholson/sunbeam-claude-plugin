#!/usr/bin/env python3
"""
Sunbeam Spot — Per-Line Attention Heatmap X-Ray (pure Python 3 stdlib, omp-spot parity).

Scores a file, stdin stream, or workspace `CLAUDE.md` / `AGENTS.md` / `.claude/rules/*.md`
through Sunbeam (`/v1/spotlight` with automatic `/v1/fold` fallback) and renders:
  - 5-stop smooth truecolor RGB heat ramp (`#6e7681 -> #4fb3c8 -> #e5c07b -> #f07050 -> #ff3b3b`)
  - Exact quantile-ranked `0-9` score digit + 3-cell sub-character fractional block bar (`▏..█`)
  - Subtle hot-line background tint on peak lines (`>= 0.85`) in truecolor terminals
  - Whole-file sparkline minimap (`▁▂▃▄▅▆▇█`) + hot (`>=7`) / cold (`<=2`) attention breakdown
"""
from __future__ import annotations

import json
import math
import os
import stat
import sys
import time
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from sunbeam_client import (  # noqa: E402
    call_sunbeam_fold,
    call_sunbeam_spotlight,
    redact_secret_text,
    request_error,
    split_lines_lf,
    strip_ansi,
    strip_control,
)
from sunbeam_config import load_effective_config  # noqa: E402

MAX_SPOT_BYTES = 1024 * 1024  # 1 MiB cap matching `omp spot`
_BAR_WIDTH = 3
_PARTIAL_BLOCKS = ("", "▏", "▎", "▍", "▌", "▋", "▊", "▉")
_BAR_LUT = tuple(
    ("█" * (i >> 3) + _PARTIAL_BLOCKS[i & 7]).ljust(_BAR_WIDTH)
    for i in range(_BAR_WIDTH * 8 + 1)
)
_SPARK_CHARS = "▁▂▃▄▅▆▇█"

# Exact 5-stop RGB palette matching `omp spot`
_HEAT_STOPS: tuple[tuple[float, tuple[int, int, int], str], ...] = (
    (0.00, (0x6E, 0x76, 0x81), "\033[2m"),
    (0.33, (0x4F, 0xB3, 0xC8), "\033[36m"),
    (0.67, (0xE5, 0xC0, 0x7B), "\033[33m"),
    (0.89, (0xF0, 0x70, 0x50), "\033[31m"),
    (1.00, (0xFF, 0x3B, 0x3B), "\033[1;31m"),
)

_OVERALL_IMPORTANCE_PROBE = (
    "Identify the highest-signal instructions, hard constraints, invariants, entry points, "
    "critical rules, error paths, and load-bearing definitions in this document."
)


def _interp_rgb(t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    idx = 1
    while idx < len(_HEAT_STOPS) - 1 and t > _HEAT_STOPS[idx][0]:
        idx += 1
    t0, c0, _ = _HEAT_STOPS[idx - 1]
    t1, c1, _ = _HEAT_STOPS[idx]
    u = (t - t0) / max(1e-9, t1 - t0)
    return (
        int(round(c0[0] + (c1[0] - c0[0]) * u)),
        int(round(c0[1] + (c1[1] - c0[1]) * u)),
        int(round(c0[2] + (c1[2] - c0[2]) * u)),
    )


def _detect_color_level(color_mode: str) -> int:
    """Returns 0 (none), 1 (basic ANSI 16-color), or 2 (24-bit truecolor)."""
    if color_mode == "never" or os.environ.get("NO_COLOR") or os.environ.get("TERM", "").lower() == "dumb":
        return 0
    if color_mode == "always":
        ct = os.environ.get("COLORTERM", "").lower()
        return 2 if ct in ("truecolor", "24bit") or os.environ.get("TERM_PROGRAM") else 1
    if not sys.stdout.isatty():
        return 0
    ct = os.environ.get("COLORTERM", "").lower()
    if ct in ("truecolor", "24bit") or os.environ.get("TERM_PROGRAM") in ("ghostty", "iTerm.app", "WezTerm", "kitty", "vscode"):
        return 2
    return 1


def heat_ranks(scores: list[float | None]) -> list[float | None]:
    """Mid-rank quantile normalization onto [0.0, 1.0] across non-blank scored lines (exact `omp` Ast)."""
    valid = [(sc, i) for i, sc in enumerate(scores) if sc is not None and math.isfinite(sc)]
    if not valid:
        return [None] * len(scores)
    valid.sort(key=lambda x: x[0])
    out: list[float | None] = [None] * len(scores)
    n = len(valid)
    i = 0
    while i < n:
        j = i
        while j + 1 < n and valid[j + 1][0] == valid[i][0]:
            j += 1
        q = ((i + j) / 2.0 / (n - 1)) if n > 1 else 1.0
        for k in range(i, j + 1):
            out[valid[k][1]] = q
        i = j + 1
    return out


def encode_heat_string(ranks: list[float | None]) -> str:
    """Compact 1-char-per-line heat string (`0`..`9`, `-` for blank) matching `omp spot --json`."""
    return "".join("-" if r is None else str(min(9, max(0, int(round(r * 9.0))))) for r in ranks).rstrip("-")


def _paint(text: str, q: float | None, level: int, *, bg_hot: bool = False) -> str:
    if level <= 0:
        return text
    if q is None:
        return f"\033[2m{text}\033[0m"
    if level >= 2:
        r, g, b = _interp_rgb(q)
        bg = "\033[48;2;72;24;24m" if (bg_hot and q >= 0.85) else ""
        return f"{bg}\033[38;2;{r};{g};{b}m{text}\033[0m"
    code = _HEAT_STOPS[0][2]
    for at, _rgb, ansi in _HEAT_STOPS:
        if q >= at:
            code = ansi
    return f"{code}{text}\033[0m"


def render_minimap(ranks: list[float | None], width: int, level: int) -> str:
    if not ranks or width <= 0:
        return ""
    n_bins = min(width, len(ranks))
    bins: list[float | None] = []
    lo, hi = 1.0, 0.0
    for b in range(n_bins):
        s = int(b * len(ranks) / n_bins)
        e = max(s + 1, int((b + 1) * len(ranks) / n_bins))
        vals = [r for r in ranks[s:e] if r is not None]
        if not vals:
            bins.append(None)
        else:
            avg = sum(vals) / len(vals)
            lo = min(lo, avg)
            hi = max(hi, avg)
            bins.append(avg)
    out: list[str] = []
    for v in bins:
        if v is None:
            out.append(" ")
            continue
        norm = ((v - lo) / (hi - lo)) if hi > lo else v
        ch = _SPARK_CHARS[min(len(_SPARK_CHARS) - 1, max(0, int(round(norm * (len(_SPARK_CHARS) - 1)))))]
        out.append(_paint(ch, norm, level))
    return "".join(out)


def discover_rules_files(cwd: str = "") -> list[Path]:
    """Discovers loaded Claude Code instruction/rule files (`CLAUDE.md`, `AGENTS.md`, `.claude/rules/*.md`)."""
    root = Path(cwd or os.getcwd()).resolve()
    found: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        try:
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                return
            rp = p.resolve()
            if rp not in seen and st.st_size > 0:
                seen.add(rp)
                found.append(rp)
        except OSError:
            pass

    for name in ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md"):
        _add(root / name)
        _add(root / ".claude" / name)
    rules_dir = root / ".claude" / "rules"
    if rules_dir.is_dir() and not rules_dir.is_symlink():
        for p in sorted(rules_dir.rglob("*.md")):
            _add(p)
    _add(Path.home() / ".claude" / "CLAUDE.md")
    return found


def _read_text_limited(path: Path, max_bytes: int = MAX_SPOT_BYTES) -> tuple[str, bool]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Not a regular file: {path}")
        with os.fdopen(fd, "rb") as f:
            fd = -1
            raw = f.read(max_bytes + 1)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if b"\x00" in raw[:8192]:
        raise ValueError(f"Binary file not supported: {path}")
    truncated = len(raw) > max_bytes
    if truncated:
        raw = raw[:max_bytes]
    return raw.decode("utf-8", errors="ignore"), truncated


def score_lines_with_sunbeam(
    lines: list[str],
    *,
    name: str,
    query: str = "",
    effort: str = "",
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Scores every non-blank line via Sunbeam `/v1/spotlight` (preferred, single-pass exact scores)
    with automatic fallback to `/v1/fold`. Returns raw scores aligned 1:1 with `lines` (`None` on blank lines).
    """
    eff_cfg = cfg if cfg is not None else load_effective_config()[0]
    use_effort = effort or str(eff_cfg.get("effort") or "med")
    if use_effort not in ("low", "med", "high"):
        use_effort = "med"
    timeout_s = max(15.0, min(120.0, float(eff_cfg.get("timeout_ms", 30000)) / 1000.0 * 2.0))
    clean_q = redact_secret_text(query.strip())[:1500]
    probe = f"read {name}\n{clean_q}" if clean_q else f"read {name}\n{_OVERALL_IMPORTANCE_PROBE}"

    nonblank_idx = [i for i, ln in enumerate(lines) if ln.strip()]
    if not nonblank_idx:
        return {"scores": [None] * len(lines), "latency_ms": 0.0, "tokens_in": 0, "effort": use_effort, "endpoint": "none"}

    nonblank_items = [lines[i] for i in nonblank_idx]
    t0 = time.monotonic()
    raw_nb_scores: list[float] | None = None
    tokens_in = 0
    endpoint = "spotlight"

    try:
        res = call_sunbeam_spotlight(
            base_url=str(eff_cfg["url"]),
            items=nonblank_items,
            questions={"line": {"probe": probe}},
            effort=use_effort,
            budget=0.25,
            session_id="sunbeam-spot",
            timeout_s=timeout_s,
            api_key=str(eff_cfg.get("api_key") or ""),
        )
        ans = (res.get("answers") or {}).get("line") if isinstance(res, dict) else None
        if isinstance(ans, dict):
            # Prefer calibrated `[0, 1]` probabilities (`scores`), then `evidence_probs`, then raw logits (`fused_scores`)
            for k in ("scores", "evidence_probs", "fused_scores"):
                arr = ans.get(k)
                if isinstance(arr, list) and len(arr) == len(nonblank_items) and all(isinstance(v, (int, float)) for v in arr):
                    raw_nb_scores = [float(v) if math.isfinite(float(v)) else 0.0 for v in arr]
                    break
        usage = res.get("usage") if isinstance(res, dict) and isinstance(res.get("usage"), dict) else {}
        tokens_in = int(usage.get("input_tokens") or 0)
    except Exception:
        raw_nb_scores = None

    if raw_nb_scores is None:
        endpoint = "fold"
        try:
            res_f = call_sunbeam_fold(
                base_url=str(eff_cfg["url"]),
                document="\n".join(nonblank_items),
                query=probe,
                effort=use_effort,
                budget=0.25,
                session_id="sunbeam-spot",
                timeout_s=timeout_s,
                api_key=str(eff_cfg.get("api_key") or ""),
                prompt_cache=False,
            )
        except Exception as exc:
            raise RuntimeError(request_error(exc)) from exc
        if isinstance(res_f, dict):
            tokens_in = int(res_f.get("tokens_in") or 0)
            for k in ("probs", "scores", "evidence_probs"):
                arr = res_f.get(k)
                if isinstance(arr, list) and len(arr) == len(nonblank_items) and all(isinstance(v, (int, float)) for v in arr):
                    raw_nb_scores = [float(v) if math.isfinite(float(v)) else 0.0 for v in arr]
                    break
            if raw_nb_scores is None:
                ev = res_f.get("evidence_probs")
                dp = res_f.get("dependency_probs")
                if isinstance(ev, list) and len(ev) == len(nonblank_items):
                    raw_nb_scores = [
                        max(float(ev[i]), float(dp[i]) if isinstance(dp, list) and i < len(dp) else 0.0)
                        for i in range(len(nonblank_items))
                    ]
                else:
                    # Fallback binary mask from folded_document lines
                    kept_set = set(split_lines_lf(str(res_f.get("folded_document") or "")))
                    raw_nb_scores = [1.0 if ln in kept_set else 0.1 for ln in nonblank_items]

    if raw_nb_scores is None:
        raise RuntimeError("Sunbeam server did not return per-line attention scores.")

    aligned: list[float | None] = [None] * len(lines)
    for pos, sc in zip(nonblank_idx, raw_nb_scores):
        aligned[pos] = float(sc) if math.isfinite(float(sc)) else 0.0
    return {
        "scores": aligned,
        "latency_ms": round((time.monotonic() - t0) * 1000.0, 1),
        "tokens_in": tokens_in,
        "effort": use_effort,
        "endpoint": endpoint,
    }


def render_spot_heatmap(
    lines: list[str],
    scores: list[float | None],
    *,
    name: str,
    query: str = "",
    latency_ms: float = 0.0,
    tokens_in: int = 0,
    width: int = 100,
    color_mode: str = "auto",
    hot_only: bool = False,
    min_digit: int = 6,
    truncated: bool = False,
) -> str:
    """Renders the omp-style per-line attention heatmap + sparkline minimap + hot/cold summary."""
    level = _detect_color_level(color_mode)
    ranks = heat_ranks(scores)
    dim = "\033[2m" if level > 0 else ""
    rst = "\033[0m" if level > 0 else ""

    nonblank_ranks = [r for r in ranks if r is not None]
    n_nb = len(nonblank_ranks)
    hot_n = sum(1 for r in nonblank_ranks if int(round(r * 9.0)) >= 7)
    cold_n = sum(1 for r in nonblank_ranks if int(round(r * 9.0)) <= 2)
    hot_pct = (100.0 * hot_n / n_nb) if n_nb else 0.0
    cold_pct = (100.0 * cold_n / n_nb) if n_nb else 0.0

    q_note = f' · query "{query[:48]}"' if query else " · overall importance"
    tok_s = f" · {tokens_in:,} tok" if tokens_in > 0 else ""
    trunc_s = " · first 1 MiB" if truncated else ""
    header = (
        f"{dim}spot {name} · {len(lines)} lines ({n_nb} nonblank){q_note}{tok_s}{trunc_s} · "
        f"{latency_ms:.0f}ms · hot≥7: {hot_n} ({hot_pct:.0f}%) · cold≤2: {cold_n} ({cold_pct:.0f}%){rst}"
    )

    out_lines = [header]
    mm = render_minimap(ranks, min(max(20, width - 2), 96), level)
    if mm:
        out_lines.append(mm)

    # Determine visible indices (full file vs hot-only with ±1 context line)
    if hot_only:
        vis = [False] * len(lines)
        for i, r in enumerate(ranks):
            if r is not None and int(round(r * 9.0)) >= min_digit:
                for d in (-1, 0, 1):
                    if 0 <= i + d < len(lines):
                        vis[i + d] = True
        if not any(vis):
            # Show top 12 lines if nothing crossed min_digit
            top_i = sorted((i for i, r in enumerate(ranks) if r is not None), key=lambda i: -(ranks[i] or 0.0))[:12]
            for i in top_i:
                vis[i] = True
    else:
        vis = [True] * len(lines)

    num_w = max(2, len(str(len(lines))))
    text_cap = max(24, width - num_w - _BAR_WIDTH - 6)
    sep = f"{dim}│{rst}"
    omitted_run = 0

    for i, raw_ln in enumerate(lines):
        if not vis[i]:
            omitted_run += 1
            continue
        if omitted_run > 0:
            out_lines.append(f"{dim}{' ' * num_w}   {' ' * _BAR_WIDTH} │ ... ({omitted_run} cooler lines omitted) ...{rst}")
            omitted_run = 0
        q = ranks[i]
        ln_clean = strip_control(strip_ansi(raw_ln)).replace("\t", "  ")
        if len(ln_clean) > text_cap:
            ln_clean = ln_clean[: max(1, text_cap - 1)] + "…"
        lno_s = f"{dim}{str(i + 1).rjust(num_w)}{rst}"
        if q is None:
            gutter = f"{dim}· {_BAR_LUT[0]}{rst}"
            body = ln_clean
        else:
            digit = min(9, max(0, int(round(q * 9.0))))
            bar_idx = 1 + int(round(q * (len(_BAR_LUT) - 2)))
            bar = _BAR_LUT[min(len(_BAR_LUT) - 1, max(1, bar_idx))]
            gutter = f"{_paint(str(digit), q, level)} {_paint(bar, q, level)}"
            body = _paint(ln_clean, q, level, bg_hot=True) if ln_clean else ""
        out_lines.append(f"{lno_s} {gutter} {sep} {body}" if body else f"{lno_s} {gutter} {sep}")

    if omitted_run > 0:
        out_lines.append(f"{dim}{' ' * num_w}   {' ' * _BAR_WIDTH} │ ... ({omitted_run} cooler lines omitted) ...{rst}")

    return "\n".join(out_lines)


def render_spot_command(
    args: list[str],
    *,
    cwd: str = "",
    stdin_text: str | None = None,
    width: int | None = None,
    color_mode: str = "auto",
    chat_mode: bool = False,
) -> tuple[str, int]:
    """Parses `spot [PATH|-] [--rules] [--query ...] [--name ...] [--hot-only] [--all] [--json] [--effort ...]`."""
    path_arg = ""
    query = ""
    name_arg = ""
    effort = ""
    rules_mode = False
    as_json = False
    hot_only_flag: bool | None = None

    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--rules":
            rules_mode = True
            i += 1
        elif tok == "--json":
            as_json = True
            i += 1
        elif tok == "--hot-only":
            hot_only_flag = True
            i += 1
        elif tok == "--all":
            hot_only_flag = False
            i += 1
        elif tok == "--no-color":
            color_mode = "never"
            i += 1
        elif tok in ("--query", "-q") and i + 1 < len(args):
            query = args[i + 1]
            i += 2
        elif tok.startswith("--query="):
            query = tok.split("=", 1)[1]
            i += 1
        elif tok == "--name" and i + 1 < len(args):
            name_arg = args[i + 1]
            i += 2
        elif tok.startswith("--name="):
            name_arg = tok.split("=", 1)[1]
            i += 1
        elif tok == "--effort" and i + 1 < len(args):
            effort = args[i + 1].strip().lower()
            i += 2
        elif tok.startswith("--effort="):
            effort = tok.split("=", 1)[1].strip().lower()
            i += 1
        elif tok in ("-h", "--help"):
            return (
                "Usage: sunbeam spot [PATH | - | --rules] [--query \"...\"] [--name LABEL] "
                "[--hot-only | --all] [--effort low|med|high] [--json] [--no-color]",
                0,
            )
        elif tok.startswith("--"):
            return f"Unknown option for spot: {tok}", 2
        else:
            if not path_arg:
                path_arg = tok
            else:
                query = f"{query} {tok}".strip() if query else tok
            i += 1

    base_dir = Path(cwd or os.getcwd()).resolve()
    truncated = False

    if rules_mode or (chat_mode and not path_arg):
        rule_files = discover_rules_files(str(base_dir))
        if not rule_files:
            return "No CLAUDE.md, AGENTS.md, or .claude/rules/*.md files found in this workspace.", 1
        parts: list[str] = []
        for rf in rule_files:
            try:
                rel = str(rf.relative_to(base_dir))
            except ValueError:
                rel = str(rf)
            try:
                txt, tr = _read_text_limited(rf, max_bytes=MAX_SPOT_BYTES // max(1, len(rule_files)))
                truncated = truncated or tr
            except Exception:
                continue
            parts.append(f"=== {rel} ===\n{txt}")
        raw_text = "\n\n".join(parts)
        label = name_arg or f"workspace rules ({len(rule_files)} files)"
    elif path_arg and path_arg != "-":
        target = Path(path_arg).expanduser()
        if not target.is_absolute():
            target = (base_dir / target).resolve()
        else:
            target = target.resolve()
        # In chat_mode, stay inside workspace or ~/.claude to prevent unintended file reads
        if chat_mode:
            home_claude = (Path.home() / ".claude").resolve()
            if not (target == base_dir or base_dir in target.parents or target == home_claude or home_claude in target.parents):
                return f"Refusing to read path outside workspace in chat mode: {path_arg}", 1
        try:
            raw_text, truncated = _read_text_limited(target)
        except Exception as exc:
            return f"Error reading {path_arg}: {exc}", 1
        label = name_arg or path_arg
    else:
        if stdin_text is not None:
            raw_text = stdin_text
        elif not sys.stdin.isatty():
            raw_bytes = sys.stdin.buffer.read(MAX_SPOT_BYTES + 1)
            if b"\x00" in raw_bytes[:8192]:
                return "Error: stdin contains binary data.", 1
            truncated = len(raw_bytes) > MAX_SPOT_BYTES
            raw_text = raw_bytes[:MAX_SPOT_BYTES].decode("utf-8", errors="ignore")
        else:
            return "Error: pass a file path, `--rules`, or pipe text on stdin.", 2
        label = name_arg or "stdin"

    lines = split_lines_lf(raw_text)
    if not lines:
        return f"Error: {label} is empty.", 1

    try:
        scored = score_lines_with_sunbeam(lines, name=label, query=query, effort=effort)
    except Exception as exc:
        return f"Sunbeam spot failed: {exc}", 1

    ranks = heat_ranks(scored["scores"])
    if as_json:
        payload = {
            "path": path_arg or ("--rules" if rules_mode else "-"),
            "name": label,
            "query": query,
            "lines": len(lines),
            "truncated": truncated,
            "scores": scored["scores"],
            "ranks": ranks,
            "heat": encode_heat_string(ranks),
            "usage": {
                "ms": scored["latency_ms"],
                "input_tokens": scored["tokens_in"],
                "effort": scored["effort"],
                "endpoint": scored["endpoint"],
            },
        }
        return json.dumps(payload, indent=2), 0

    eff_width = width or 100
    use_hot_only = hot_only_flag if hot_only_flag is not None else (chat_mode and len(lines) > 80)
    rendered = render_spot_heatmap(
        lines,
        scored["scores"],
        name=label,
        query=query,
        latency_ms=float(scored["latency_ms"]),
        tokens_in=int(scored["tokens_in"]),
        width=eff_width,
        color_mode=color_mode,
        hot_only=use_hot_only,
        truncated=truncated,
    )
    return rendered, 0


def main() -> int:
    try:
        cols = os.get_terminal_size().columns
    except OSError:
        cols = 100
    text, rc = render_spot_command(sys.argv[1:], width=cols, color_mode="auto")
    if rc == 0:
        print(text)
    else:
        sys.stderr.write(text + "\n")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
