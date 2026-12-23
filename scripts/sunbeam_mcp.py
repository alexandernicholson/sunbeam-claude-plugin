#!/usr/bin/env python3
"""
Sunbeam Zero-Dependency Stdio MCP Server for Claude Code (pure Python 3 stdlib, JSON-RPC 2.0).

Exposes 5 context-spotlight tools that share the active session's Prefix-KV cache with hooks:
  1. `sunbeam_focus_file`    — Fold a large file to relevant lines + AST skeleton (`/v1/fold`)
  2. `sunbeam_ask_many`      — Batch 1–20 questions on one file in one prefill (`/v1/spotlight`)
  3. `sunbeam_search_repo`   — Attention-rank repository files & exact lines (`/v1/fold`)
  4. `sunbeam_focus_log`     — Isolate root-cause errors & stack traces in huge logs (`/v1/fold`)
  5. `sunbeam_shake_session` — Estimate savings or create a shaken/compacted resumable fork
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import os
import re
import stat
import subprocess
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
    load_cwd_session,
    record_stat,
    redact_secret_text,
    render_low_conf_preview,
    request_error,
    select_hunk_lines_from_scores,
    strip_ansi,
)
from sunbeam_config import VERSION, load_effective_config, parse_bool  # noqa: E402
from sunbeam_shake import compact_session, resolve_transcript_path, shake_session  # noqa: E402

SUPPORTED_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
DEFAULT_PROTOCOL = "2025-03-26"

MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_SLICE_SCAN_BYTES = 32 * 1024 * 1024
MAX_RAW_TEXT_BYTES = 2 * 1024 * 1024
MAX_REPO_FILE_BYTES = 256 * 1024
MAX_REPO_DISCOVERY = 2000
MAX_RPC_LINE_BYTES = 4 * 1024 * 1024
SKIP_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        "target",
        "dist",
        "build",
        ".venv",
        "venv",
        "__pycache__",
        ".next",
        ".nuxt",
        "vendor",
        ".cache",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)
SKIP_FILENAMES = frozenset(
    {
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "Cargo.lock",
        "uv.lock",
        "poetry.lock",
        "composer.lock",
        "Gemfile.lock",
    }
)
_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "where", "when", "what",
        "which", "into", "about", "have", "does", "used", "using", "find", "show", "code",
        "file", "files", "line", "lines", "are", "was", "were", "has", "had", "not", "all",
    }
)
_WORD_RE = re.compile(r"[\w]{2,}", re.UNICODE)
_FOLDED_LINE_RE = re.compile(r"^\s*(\d+)\s*\|\s?(.*)$")
_FALLBACK_SESSION_ID = f"mcp-{hashlib.sha256(f'{os.getcwd()}:{os.getpid()}:{time.time()}'.encode()).hexdigest()[:16]}"

TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "sunbeam_focus_file",
        "description": (
            "Extract the most relevant lines and enclosing code skeleton (imports, class/function signatures) "
            "from a workspace source, config, or documentation file using Sunbeam attention-trained folding. "
            "Warms the server Prefix-KV cache for fast follow-up queries on the same file."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path inside the workspace (relative or absolute)."},
                "query": {"type": "string", "description": "Specific symbol, behavior, error, or question to locate."},
                "budget": {
                    "type": "number",
                    "minimum": 0.05,
                    "maximum": 0.95,
                    "description": "Fraction of lines to retain (default: active Sunbeam config budget).",
                },
                "effort": {
                    "type": "string",
                    "enum": ["low", "med", "high"],
                    "description": "Model depth tier (default: active Sunbeam config effort).",
                },
                "include_dependencies": {
                    "type": "boolean",
                    "default": True,
                    "description": "Preserve enclosing declarations and imports alongside evidence lines.",
                },
                "start_line": {"type": "integer", "minimum": 1, "description": "Optional 1-based start line slice."},
                "end_line": {"type": "integer", "minimum": 1, "description": "Optional 1-based inclusive end line slice."},
            },
            "required": ["path", "query"],
        },
        "annotations": {
            "title": "Focus File with Sunbeam",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
    },
    {
        "name": "sunbeam_ask_many",
        "description": (
            "Answer 1 to 20 targeted questions against a single workspace file in one batched `/v1/spotlight` call. "
            "Prefills the file once into Sunbeam's Prefix-KV cache and scores every question against the cached state."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path inside the workspace."},
                "questions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 20,
                    "description": "List of 1 to 20 targeted questions to answer against the file.",
                },
                "budget": {
                    "type": "number",
                    "minimum": 0.05,
                    "maximum": 0.60,
                    "default": 0.18,
                    "description": "Per-question fraction of lines to retain (default: 0.18).",
                },
                "effort": {
                    "type": "string",
                    "enum": ["low", "med", "high"],
                    "description": "Model depth tier (default: active Sunbeam config effort).",
                },
            },
            "required": ["path", "questions"],
        },
        "annotations": {
            "title": "Ask Multiple Questions on One File",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
    },
    {
        "name": "sunbeam_search_repo",
        "description": (
            "Rank workspace repository files and extract top evidence lines for a code or architecture query "
            "using Sunbeam attention scoring across candidate files."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Code, bug, symbol, or architecture query."},
                "root": {"type": "string", "description": "Directory inside workspace to search (default: workspace root)."},
                "glob": {"type": "string", "description": "Optional filename/path glob filter (e.g. '*.py', 'src/*.rs')."},
                "max_files": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 40,
                    "default": 20,
                    "description": "Maximum candidate files to score (default: 20).",
                },
                "top_k": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 15,
                    "default": 6,
                    "description": "Number of top-ranked files to return (default: 6).",
                },
                "effort": {
                    "type": "string",
                    "enum": ["low", "med", "high"],
                    "description": "Model depth tier (default: active Sunbeam config effort).",
                },
            },
            "required": ["query"],
        },
        "annotations": {
            "title": "Rank Repository Files with Sunbeam",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
    },
    {
        "name": "sunbeam_focus_log",
        "description": (
            "Isolate root-cause errors, failing assertions, stack traces, and summary lines from a large "
            "workspace build, test, or runtime log file (or raw log text) using Sunbeam."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path to a workspace log file (tail-read safely up to 4 MiB)."},
                "text": {"type": "string", "description": "Raw log or command output text (if `path` is omitted)."},
                "query": {
                    "type": "string",
                    "description": "Specific failure or event to locate (default: root-cause errors & stack traces).",
                },
                "tail_lines": {
                    "type": "integer",
                    "minimum": 100,
                    "maximum": 20000,
                    "default": 4000,
                    "description": "Maximum trailing lines to score from `path` (default: 4000).",
                },
                "budget": {
                    "type": "number",
                    "minimum": 0.05,
                    "maximum": 0.60,
                    "default": 0.18,
                    "description": "Fraction of lines to retain (default: 0.18).",
                },
                "effort": {
                    "type": "string",
                    "enum": ["low", "med", "high"],
                    "description": "Model depth tier (default: active Sunbeam config effort).",
                },
            },
        },
        "annotations": {
            "title": "Focus Large Log or Command Output",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
    },
    {
        "name": "sunbeam_shake_session",
        "description": (
            "Estimate reclaimable context tokens in the current Claude Code session, or create a brand-new "
            "resumable forked session with older tool outputs folded (`fork`) or compacted behind a native "
            "`compact_boundary` (`compact`). Never mutates the active live session file."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["estimate", "fork", "compact"],
                    "default": "estimate",
                    "description": "`estimate` (read-only), `fork` (tool-result shake), or `compact` (instant Sunbeam compact).",
                },
                "transcript_path": {
                    "type": "string",
                    "description": "Optional session UUID or JSONL path inside ~/.claude/projects/.",
                },
                "keep_recent_turns": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 30,
                    "description": "Recent human turns to keep 100% verbatim (default: active Sunbeam config).",
                },
                "budget": {
                    "type": "number",
                    "minimum": 0.05,
                    "maximum": 0.50,
                    "description": "Line budget for folded older history (default: active Sunbeam config).",
                },
                "query": {"type": "string", "description": "Optional focus query guiding what to preserve."},
            },
        },
        "annotations": {
            "title": "Estimate, Shake, or Instant-Compact Session",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
    },
]


def _workspace_root() -> Path:
    override = os.environ.get("SUNBEAM_WORKSPACE_ROOT", "").strip()
    return Path(override).expanduser().resolve() if override else Path(os.getcwd()).resolve()


def _resolve_workspace_path(raw_path: str, *, require_file: bool = True) -> Path:
    """Resolves `raw_path` and strictly confines it inside `_workspace_root()` without following symlinks outside."""
    if not raw_path or "\x00" in raw_path:
        raise ValueError("Invalid path.")
    ws = _workspace_root()
    p = Path(raw_path).expanduser()
    if not p.is_absolute():
        candidate = ws / p
    else:
        candidate = p
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"Path not found: {raw_path}") from exc
    except OSError as exc:
        raise ValueError(f"Unreadable path: {raw_path}") from exc

    if resolved != ws and ws not in resolved.parents:
        raise ValueError(
            f"Path escapes workspace root ({ws.name}); refusing to read files outside the workspace."
        )
    if require_file:
        lst = os.lstat(candidate)
        if stat.S_ISLNK(lst.st_mode):
            raise ValueError(f"Symlink file not permitted: {raw_path}")
    return resolved


def _opt_float(args: dict[str, Any], key: str, default: float, lo: float, hi: float) -> float:
    raw = args.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise ValueError(f"`{key}` must be a number between {lo} and {hi}.")
    try:
        v = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"`{key}` must be a number between {lo} and {hi}.") from exc
    if not math.isfinite(v) or not (lo <= v <= hi):
        raise ValueError(f"`{key}` must be a finite number between {lo} and {hi}.")
    return v


def _opt_int(args: dict[str, Any], key: str, default: int | None, lo: int, hi: int) -> int | None:
    raw = args.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise ValueError(f"`{key}` must be an integer between {lo} and {hi}.")
    if isinstance(raw, float) and not math.isfinite(raw):
        raise ValueError(f"`{key}` must be an integer between {lo} and {hi}.")
    try:
        v = int(raw)
        if isinstance(raw, float) and v != raw:
            raise ValueError
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"`{key}` must be an integer between {lo} and {hi}.") from exc
    if not (lo <= v <= hi):
        raise ValueError(f"`{key}` must be an integer between {lo} and {hi}.")
    return v


def _opt_effort(args: dict[str, Any], default: str) -> str:
    raw = args.get("effort")
    if raw is None or raw == "":
        return default
    s = str(raw).strip().lower()
    if s == "medium":
        s = "med"
    if s not in ("low", "med", "high"):
        raise ValueError("`effort` must be one of: low, med, high.")
    return s


def _opt_bool(args: dict[str, Any], key: str, default: bool) -> bool:
    raw = args.get(key)
    if raw is None:
        return default
    return parse_bool(raw)


def _active_session_id() -> str:
    st = load_cwd_session(os.getcwd(), max_age_s=7200.0)
    if st and isinstance(st.get("session_id"), str) and st["session_id"]:
        return st["session_id"]
    return _FALLBACK_SESSION_ID


def _is_binary_bytes(sample: bytes) -> bool:
    return b"\x00" in sample


def _split_lines_lf(text: str) -> list[str]:
    """Consistent line splitting on LF / CRLF only (matches `enumerate(f, 1)` line numbering)."""
    if not text:
        return []
    lines = text.replace("\r\n", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _read_text_file_safe(
    raw_path: str,
    *,
    max_bytes: int = MAX_FILE_BYTES,
    start_line: int | None = None,
    end_line: int | None = None,
) -> tuple[Path, list[str], int]:
    p = _resolve_workspace_path(raw_path, require_file=True)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(p), flags)
    except OSError as exc:
        raise ValueError(f"Cannot open file safely: {raw_path}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Not a regular file: {raw_path}")
        if start_line is None and end_line is None and st.st_size > max_bytes:
            raise ValueError(
                f"File exceeds {max_bytes // (1024 * 1024)} MiB safety cap ({st.st_size / (1024 * 1024):.1f} MiB). "
                "Pass start_line and end_line to slice it."
            )

        if start_line is not None or end_line is not None:
            s_ln = max(1, int(start_line or 1))
            e_ln = int(end_line) if end_line is not None else None
            if e_ln is not None and e_ln < s_ln:
                raise ValueError("end_line must be >= start_line.")
            sliced: list[str] = []
            tot_bytes = 0
            scanned_bytes = 0
            with os.fdopen(fd, "rb") as f:
                fd = -1
                idx = 0
                while True:
                    rem_scan = MAX_SLICE_SCAN_BYTES - scanned_bytes
                    if rem_scan <= 0:
                        raise ValueError("Line slice exceeded 32 MiB scan limit.")
                    raw_ln = f.readline(rem_scan + 1)
                    if not raw_ln:
                        break
                    idx += 1
                    scanned_bytes += len(raw_ln)
                    if scanned_bytes > MAX_SLICE_SCAN_BYTES:
                        raise ValueError("Line slice exceeded 32 MiB scan limit.")
                    if _is_binary_bytes(raw_ln):
                        raise ValueError(f"Binary file not supported: {raw_path}")
                    if idx < s_ln:
                        continue
                    if e_ln is not None and idx > e_ln:
                        break
                    text_ln = raw_ln.decode("utf-8", errors="ignore").rstrip("\r\n")
                    tot_bytes += len(text_ln) + 1
                    if tot_bytes > max_bytes:
                        break
                    sliced.append(text_ln)
            return p, sliced, s_ln

        with os.fdopen(fd, "rb") as f:
            fd = -1
            raw = f.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError(f"File exceeds {max_bytes // (1024 * 1024)} MiB safety cap.")
        if _is_binary_bytes(raw):
            raise ValueError(f"Binary file not supported: {raw_path}")
        return p, _split_lines_lf(raw.decode("utf-8", errors="ignore")), 1
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _number_folded_from_scores(lines: list[str], res: dict[str, Any], start_line: int) -> tuple[str, int] | None:
    """Reconstructs 1-based line-numbered folded text directly from `res["scores"]` when `kept` flags exist."""
    raw_scores = res.get("scores")
    if not isinstance(raw_scores, list) or not raw_scores:
        return None
    kept_indices = sorted(
        {
            int(e["line"])
            for e in raw_scores
            if isinstance(e, dict)
            and e.get("kept") is True
            and isinstance(e.get("line"), int)
            and 0 <= e["line"] < len(lines)
        }
    )
    if not kept_indices:
        return None
    out: list[str] = []
    prev = -1
    for ln in kept_indices:
        gap = ln - prev - 1
        if gap > 0:
            out.append(f"... [{gap} lines omitted] ...")
        out.append(f"{start_line + ln}\u2192{lines[ln]}")
        prev = ln
    tail_gap = len(lines) - 1 - prev
    if tail_gap > 0:
        out.append(f"... [{tail_gap} lines omitted] ...")
    return "\n".join(out), len(kept_indices)


def _rebase_folded_document(folded_doc: str, start_line: int) -> str:
    """Rebases server `  12 | code` lines by `+(start_line - 1)` into `N→code` when `scores` is absent."""
    out: list[str] = []
    offset = start_line - 1
    for ln in folded_doc.splitlines():
        m = _FOLDED_LINE_RE.match(ln)
        if m:
            out.append(f"{int(m.group(1)) + offset}\u2192{m.group(2)}")
        else:
            out.append(ln)
    return "\n".join(out)


def _handle_focus_file(args: dict[str, Any], cfg: dict[str, Any]) -> tuple[str, bool]:
    path_s = str(args.get("path") or "").strip()
    query = str(args.get("query") or "").strip()
    if not path_s or not query:
        return "Both `path` and `query` are required.", True
    try:
        start_arg = _opt_int(args, "start_line", None, 1, 10_000_000)
        end_arg = _opt_int(args, "end_line", None, 1, 10_000_000)
        budget = _opt_float(args, "budget", float(cfg["budget"]), 0.05, 0.95)
        effort = _opt_effort(args, str(cfg["effort"]))
        include_deps = _opt_bool(args, "include_dependencies", True)
        p, lines, start_ln = _read_text_file_safe(path_s, start_line=start_arg, end_line=end_arg)
    except Exception as exc:
        return f"{exc} Fall back to Read(offset, limit).", True

    n_lines = len(lines)
    if n_lines == 0:
        if start_arg is not None or end_arg is not None:
            return f"[Sunbeam · {path_s} · 0 lines in requested range]", False
        return f"[Sunbeam · {path_s} · 0 lines (empty file)]", False
    if n_lines <= 60:
        body = "\n".join(f"{start_ln + i}\u2192{ln}" for i, ln in enumerate(lines))
        return f"[Sunbeam · {path_s} · {n_lines}/{n_lines} lines (small file, returned verbatim)]\n{body}", False

    timeout_s = max(2.0, float(cfg["timeout_ms"]) / 1000.0)
    doc = "\n".join(lines)

    try:
        res = call_sunbeam_fold(
            base_url=str(cfg["url"]),
            document=doc,
            query=f"File: {p.name}\n{redact_secret_text(query)[:1500]}",
            effort=effort,
            budget=budget,
            session_id=_active_session_id(),
            timeout_s=timeout_s,
            api_key=str(cfg.get("api_key") or ""),
            include_dependencies=include_deps,
        )
    except Exception as exc:
        return f"{request_error(exc)} Fall back to Read(file_path={path_s!r}, offset, limit).", True

    tier = str(res.get("abstention_tier") or "hit")
    n_kept = max(0, int(res.get("n_kept") or 0))
    lat_ms = max(0.0, float(res.get("latency_ms") or 0.0))

    if tier == "no_hits" or n_kept == 0:
        body, n_kept = render_low_conf_preview(lines, res, budget, line_numbers=True, start_line=start_ln)
        tier = "preview"
    else:
        numbered = _number_folded_from_scores(lines, res, start_ln)
        if numbered is not None:
            body, n_kept = numbered
        else:
            body = _rebase_folded_document(str(res.get("folded_document") or ""), start_ln)

    comp_pct = max(0.0, round(100.0 * (1.0 - (min(n_kept, n_lines) / max(n_lines, 1))), 1))
    cached = int(res.get("cached_tokens") or 0)
    cache_tag = f" · KV-hit {cached} tok" if cached > 0 else ""
    tier_tag = f" · {tier}" if tier != "hit" else ""
    banner = (
        f"[Sunbeam · {path_s} · {n_kept}/{n_lines} lines (-{comp_pct:.1f}%)"
        f"{tier_tag}{cache_tag} · {effort} · {lat_ms:.0f}ms · Read(offset,limit) to zoom]"
    )
    out = f"{banner}\n{body}"
    est_saved = max(0, (len(doc) - len(out)) // 4)
    record_stat(
        {
            "ts": round(time.time(), 1),
            "event": "mcp_focus_file",
            "tool": "sunbeam_focus_file",
            "n_lines": n_lines,
            "n_kept": n_kept,
            "compression_pct": comp_pct,
            "est_tokens_saved": est_saved,
            "tier": tier,
            "effort": effort,
            "latency_ms": round(lat_ms, 1),
            "tokens_in": int(res.get("tokens_in") or 0),
            "cached_tokens": cached,
        }
    )
    return out, False


def _handle_ask_many(args: dict[str, Any], cfg: dict[str, Any]) -> tuple[str, bool]:
    path_s = str(args.get("path") or "").strip()
    raw_qs = args.get("questions")
    if not path_s or not isinstance(raw_qs, list) or not raw_qs:
        return "Both `path` and a non-empty `questions` array are required.", True
    if len(raw_qs) > 20:
        return "At most 20 questions are supported per `sunbeam_ask_many` call.", True
    if any(not isinstance(q, str) for q in raw_qs):
        return "Every entry in `questions` must be a string.", True
    questions_list = [redact_secret_text(q.strip())[:1500] for q in raw_qs if q.strip()]
    if not questions_list:
        return "Provide at least one non-empty question.", True

    try:
        budget = _opt_float(args, "budget", 0.18, 0.05, 0.60)
        effort = _opt_effort(args, str(cfg["effort"]))
        p, lines, start_ln = _read_text_file_safe(path_s)
    except Exception as exc:
        return f"{exc} Fall back to Read(offset, limit).", True

    n_lines = len(lines)
    if n_lines == 0:
        return f"[Sunbeam · {path_s} · 0 lines (empty file)]", False

    timeout_s = max(4.0, float(cfg["timeout_ms"]) / 1000.0)
    q_map = {f"q{i + 1}": {"probe": f"File: {p.name}\n{q}"} for i, q in enumerate(questions_list)}
    try:
        res = call_sunbeam_spotlight(
            base_url=str(cfg["url"]),
            items=lines,
            questions=q_map,
            effort=effort,
            budget=budget,
            session_id=_active_session_id(),
            timeout_s=timeout_s,
            api_key=str(cfg.get("api_key") or ""),
        )
    except Exception as exc:
        return f"{request_error(exc)} Fall back to sunbeam_focus_file or Read(offset, limit).", True

    answers = res.get("answers") if isinstance(res.get("answers"), dict) else {}
    if not answers:
        return "Sunbeam server returned no spotlight answers; fall back to sunbeam_focus_file or Read(offset, limit).", True
    usage = res.get("usage") if isinstance(res.get("usage"), dict) else {}
    tok_in = int(usage.get("input_tokens") or 0)
    tok_cached = int(usage.get("cached_tokens") or 0)
    cache_pct = (100.0 * tok_cached / tok_in) if tok_in > 0 else 0.0

    sections = [
        f"[Sunbeam Spotlight · {path_s} ({n_lines} lines) · {len(questions_list)} questions · "
        f"{effort} · Prefix-KV cached {tok_cached}/{tok_in} tok ({cache_pct:.0f}%)]"
    ]
    total_kept = 0
    total_lat = 0.0
    for i, q in enumerate(questions_list):
        qid = f"q{i + 1}"
        ans = answers.get(qid) if isinstance(answers.get(qid), dict) else None
        if not ans:
            sections.append(f"\n### Q{i + 1}: {q}\n[No spotlight answer returned by server]")
            continue
        tier = str(ans.get("abstention_tier") or ("no_hits" if ans.get("no_hits") is True else "hit"))
        lat = float(ans.get("latency_ms") or 0.0)
        total_lat += lat
        scores = ans.get("fused_scores") or ans.get("scores") or []
        ev_probs = ans.get("evidence_probs")
        if tier == "no_hits" or ans.get("no_hits") is True:
            sections.append(f"\n### Q{i + 1}: {q}\n[0 relevant lines · no_hits · {lat:.0f}ms]")
            continue
        if not isinstance(scores, list) or not scores:
            sections.append(f"\n### Q{i + 1}: {q}\n[Server omitted per-line scores; use sunbeam_focus_file instead]")
            continue
        snippet, kept = select_hunk_lines_from_scores(
            lines,
            scores,
            ev_probs if isinstance(ev_probs, list) else None,
            budget,
            hunk_radius=2,
            line_numbers=True,
            start_line=start_ln,
        )
        total_kept += kept
        sections.append(f"\n### Q{i + 1}: {q} ({kept}/{n_lines} lines · {tier} · {lat:.0f}ms)\n{snippet}")

    out = "\n".join(sections)
    raw_equiv_chars = len("\n".join(lines)) * len(questions_list)
    est_saved = max(0, (raw_equiv_chars - len(out)) // 4)
    record_stat(
        {
            "ts": round(time.time(), 1),
            "event": "mcp_ask_many",
            "tool": "sunbeam_ask_many",
            "n_lines": n_lines * len(questions_list),
            "n_kept": total_kept,
            "compression_pct": round(100.0 * (1.0 - total_kept / max(1, n_lines * len(questions_list))), 1),
            "est_tokens_saved": est_saved,
            "effort": effort,
            "latency_ms": round(total_lat, 1),
            "tokens_in": tok_in,
            "cached_tokens": tok_cached,
        }
    )
    return out, False


def _discover_repo_files(root: Path, glob_pat: str = "") -> list[Path]:
    root_real = root.resolve()
    cands: list[Path] = []
    used_git = False
    try:
        r = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(root_real), "ls-files", "--cached", "--others", "--exclude-standard"],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if r.returncode == 0 and r.stdout.strip():
            used_git = True
            for rel in r.stdout.splitlines():
                rel = rel.strip()
                if not rel:
                    continue
                cand = root_real / rel
                if cand.is_symlink():
                    continue
                try:
                    p = cand.resolve(strict=True)
                except OSError:
                    continue
                if root_real in p.parents and p.is_file():
                    cands.append(p)
                    if len(cands) >= MAX_REPO_DISCOVERY:
                        break
    except Exception:
        pass

    if not used_git:
        for dirpath, dirnames, filenames in os.walk(root_real, followlinks=False):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
            for fn in filenames:
                p = Path(dirpath) / fn
                if p.is_symlink():
                    continue
                try:
                    pr = p.resolve(strict=True)
                    if root_real in pr.parents and pr.is_file():
                        cands.append(pr)
                except OSError:
                    continue
                if len(cands) >= MAX_REPO_DISCOVERY:
                    break
            if len(cands) >= MAX_REPO_DISCOVERY:
                break

    filtered: list[Path] = []
    for p in cands:
        if p.name in SKIP_FILENAMES or p.name.endswith(".min.js") or p.name.endswith(".min.css"):
            continue
        rel_path = p.relative_to(root_real)
        # Never ingest dotfiles (.env, .npmrc, .git/*) or SKIP_DIRS even if untracked/tracked in git
        if any(part.startswith(".") or part in SKIP_DIRS for part in rel_path.parts):
            continue
        rel = str(rel_path)
        if glob_pat and not (fnmatch.fnmatch(rel, glob_pat) or fnmatch.fnmatch(p.name, glob_pat)):
            continue
        try:
            st = os.lstat(p)
            if not stat.S_ISREG(st.st_mode) or st.st_size == 0 or st.st_size > MAX_REPO_FILE_BYTES:
                continue
        except OSError:
            continue
        filtered.append(p)
    return filtered


def _lexical_rank_candidates(files: list[Path], root_real: Path, query: str, limit: int) -> list[Path]:
    q_toks = {t.lower() for t in _WORD_RE.findall(query) if t.lower() not in _STOPWORDS}
    if not q_toks:
        q_toks = {t.lower() for t in _WORD_RE.findall(query)}
    if not q_toks or len(files) <= limit:
        return files[:limit]
    scored: list[tuple[int, int, Path]] = []
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    for p in files:
        rel_l = str(p.relative_to(root_real)).lower()
        score = sum(4 for t in q_toks if t in rel_l)
        try:
            fd = os.open(str(p), flags)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    continue
                with os.fdopen(fd, "rb") as f:
                    fd = -1
                    sample = f.read(32768)
            finally:
                if fd >= 0:
                    os.close(fd)
            if _is_binary_bytes(sample):
                continue
            txt_l = sample.decode("utf-8", errors="ignore").lower()
            score += sum(1 for t in q_toks if t in txt_l)
            scored.append((score, -st.st_size, p))
        except OSError:
            continue
    scored.sort(key=lambda x: (-x[0], -x[1]))
    return [p for _, _, p in scored[:limit]]


def _handle_search_repo(args: dict[str, Any], cfg: dict[str, Any]) -> tuple[str, bool]:
    query = str(args.get("query") or "").strip()
    if not query:
        return "`query` is required.", True
    root_s = str(args.get("root") or "").strip()
    try:
        root = _resolve_workspace_path(root_s, require_file=False) if root_s else _workspace_root()
        if not root.is_dir():
            return f"Directory not found: {root_s or root}", True
        max_files = _opt_int(args, "max_files", 20, 1, 40) or 20
        top_k = _opt_int(args, "top_k", 6, 1, 15) or 6
        effort = _opt_effort(args, str(cfg["effort"]))
    except Exception as exc:
        return str(exc), True

    glob_pat = str(args.get("glob") or "").strip()
    all_cands = _discover_repo_files(root, glob_pat)
    if not all_cands:
        return f"No searchable text files found under {root.name} (glob={glob_pat or '*'}).", False

    cands = _lexical_rank_candidates(all_cands, root, query, max_files)
    chunks: list[tuple[list[str], list[tuple[str, int, int, list[str]]]]] = []
    cur_lines: list[str] = []
    cur_map: list[tuple[str, int, int, list[str]]] = []
    cur_bytes = 0
    truncated_files = 0
    total_chunk_chars = 0
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)

    for p in cands:
        try:
            fd = os.open(str(p), flags)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_REPO_FILE_BYTES:
                    continue
                with os.fdopen(fd, "rb") as f:
                    fd = -1
                    raw = f.read(MAX_REPO_FILE_BYTES + 1)
            finally:
                if fd >= 0:
                    os.close(fd)
            if len(raw) > MAX_REPO_FILE_BYTES or _is_binary_bytes(raw):
                continue
            flines = _split_lines_lf(raw.decode("utf-8", errors="ignore"))
        except OSError:
            continue
        if not flines:
            continue
        rel = str(p.relative_to(root))
        flines_capped = flines[:400]
        block_bytes = sum(len(x) + 1 for x in flines_capped) + len(rel) + 20
        if cur_lines and (len(cur_lines) + len(flines_capped) + 1 > 3500 or cur_bytes + block_bytes > 200_000):
            chunks.append((cur_lines, cur_map))
            if len(chunks) >= 3:
                break
            cur_lines, cur_map, cur_bytes = [], [], 0
        if len(flines) > 400:
            truncated_files += 1
        start_idx = len(cur_lines) + 1
        cur_lines.append(f"=== FILE: {rel} ===")
        cur_lines.extend(flines_capped)
        cur_map.append((rel, start_idx, start_idx + len(flines_capped), flines_capped))
        cur_bytes += block_bytes
    if cur_lines and len(chunks) < 3:
        chunks.append((cur_lines, cur_map))

    if not chunks:
        return "No readable non-binary files matched.", False

    timeout_s = max(4.0, float(cfg["timeout_ms"]) / 1000.0)
    file_ranks: list[tuple[float, str, list[tuple[int, float, str]]]] = []
    tot_lat = 0.0
    tot_lines = 0
    tot_tokens_in = 0
    tot_cached = 0
    saw_scores = False

    for idx, (clines, cmap) in enumerate(chunks):
        doc_chunk = "\n".join(clines)
        tot_lines += len(clines)
        total_chunk_chars += len(doc_chunk)
        try:
            res = call_sunbeam_fold(
                base_url=str(cfg["url"]),
                document=doc_chunk,
                query=f"Find the most relevant repository files and definitions for:\n{redact_secret_text(query)[:1500]}",
                effort=effort,
                budget=0.15,
                session_id=f"{_active_session_id()}-repo-{idx}",
                timeout_s=timeout_s,
                api_key=str(cfg.get("api_key") or ""),
                include_dependencies=True,
            )
        except Exception as exc:
            return f"{request_error(exc)} Fall back to Grep/Glob.", True

        tot_lat += float(res.get("latency_ms") or 0.0)
        tot_tokens_in += int(res.get("tokens_in") or 0)
        tot_cached += int(res.get("cached_tokens") or 0)
        ev_by_line: dict[int, float] = {}
        raw_scores = res.get("scores")
        if isinstance(raw_scores, list) and raw_scores:
            saw_scores = True
            for e in raw_scores:
                if isinstance(e, dict) and isinstance(e.get("line"), int):
                    ev_by_line[e["line"]] = float(e.get("evidence_prob") or 0.0)
        elif isinstance(res.get("evidence_probs"), list) and res["evidence_probs"]:
            saw_scores = True
            for i, pval in enumerate(res["evidence_probs"]):
                ev_by_line[i] = float(pval or 0.0)

        for rel, s_idx, e_idx, flines_c in cmap:
            header_score = ev_by_line.get(s_idx - 1, 0.0)
            scored_lines = [
                (li - s_idx + 1, ev_by_line.get(li, 0.0), flines_c[li - s_idx])
                for li in range(s_idx, e_idx)
                if flines_c[li - s_idx].strip()
            ]
            scored_lines.sort(key=lambda x: (-x[1], x[0]))
            peak = max(header_score, scored_lines[0][1] if scored_lines else 0.0)
            file_ranks.append((peak, rel, scored_lines[:4]))

    if not saw_scores:
        return "Sunbeam server omitted per-line evidence scores for repo ranking; fall back to Grep/Glob.", True

    file_ranks.sort(key=lambda x: (-x[0], x[1]))
    top = file_ranks[:top_k]

    trunc_note = f" · {truncated_files} capped at 400 ln" if truncated_files else ""
    out_lines = [
        f"[Sunbeam Repo Search · scored {len(file_ranks)}/{len(cands)} candidates "
        f"(of {len(all_cands)} files, {tot_lines} lines{trunc_note}) · {effort} · {tot_lat:.0f}ms]"
    ]
    for rank, (peak, rel, hits) in enumerate(top, 1):
        out_lines.append(f"\n{rank}. `{rel}` (peak evidence={peak:.3f})")
        for lno, prob, txt in hits:
            out_lines.append(f"   L{lno} ({prob:.2f}): {txt[:160]}")

    out = "\n".join(out_lines)
    record_stat(
        {
            "ts": round(time.time(), 1),
            "event": "mcp_search_repo",
            "tool": "sunbeam_search_repo",
            "n_lines": tot_lines,
            "n_kept": sum(len(h) for _, _, h in top),
            "compression_pct": round(100.0 * (1.0 - sum(len(h) for _, _, h in top) / max(1, tot_lines)), 1),
            "est_tokens_saved": max(0, (total_chunk_chars - len(out)) // 4),
            "effort": effort,
            "latency_ms": round(tot_lat, 1),
            "tokens_in": tot_tokens_in,
            "cached_tokens": tot_cached,
        }
    )
    return out, False


def _handle_focus_log(args: dict[str, Any], cfg: dict[str, Any]) -> tuple[str, bool]:
    path_s = str(args.get("path") or "").strip()
    raw_text = args.get("text")
    if bool(path_s) == bool(raw_text):
        return "Provide exactly one of `path` or `text`.", True

    query = redact_secret_text(str(args.get("query") or "").strip())[:1500] or (
        "Find root-cause errors, exceptions, assertion failures, stack traces, panics, exit codes, and summary lines."
    )
    try:
        budget = _opt_float(args, "budget", 0.18, 0.05, 0.60)
        effort = _opt_effort(args, str(cfg["effort"]))
        tail_n = _opt_int(args, "tail_lines", 4000, 100, 20000) or 4000
    except Exception as exc:
        return str(exc), True

    label = path_s or "log_text"
    start_ln = 1
    tail_relative = False
    if path_s:
        try:
            p = _resolve_workspace_path(path_s, require_file=True)
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(p), flags)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    return f"Not a regular file: {path_s}", True
                with os.fdopen(fd, "rb") as f:
                    fd = -1
                    if st.st_size > MAX_FILE_BYTES:
                        tail_relative = True
                        f.seek(st.st_size - MAX_FILE_BYTES)
                        raw = f.read(MAX_FILE_BYTES)
                        nl = raw.find(b"\n")
                        if nl != -1:
                            raw = raw[nl + 1 :]
                    else:
                        raw = f.read(MAX_FILE_BYTES)
            finally:
                if fd >= 0:
                    os.close(fd)
            if _is_binary_bytes(raw[:8192]):
                return f"Binary file not supported: {path_s}", True
            all_lines = _split_lines_lf(raw.decode("utf-8", errors="ignore"))
            if len(all_lines) > tail_n:
                if not tail_relative:
                    start_ln = 1 + (len(all_lines) - tail_n)
                raw_lines = all_lines[-tail_n:]
            else:
                raw_lines = all_lines
            lines = [strip_ansi(ln) for ln in raw_lines]
        except Exception as exc:
            return f"{exc} Fall back to tail/grep.", True
    else:
        txt = str(raw_text)
        if len(txt.encode("utf-8", errors="ignore")) > MAX_RAW_TEXT_BYTES:
            return "Raw `text` exceeds 2 MiB cap; write to a file and pass `path`.", True
        lines = [strip_ansi(ln) for ln in _split_lines_lf(txt)]

    n_lines = len(lines)
    if n_lines == 0:
        return f"[Sunbeam Log · {label} · empty]", False

    doc = "\n".join(lines)
    timeout_s = max(3.0, float(cfg["timeout_ms"]) / 1000.0)
    try:
        res = call_sunbeam_fold(
            base_url=str(cfg["url"]),
            document=doc,
            query=query,
            effort=effort,
            budget=budget,
            session_id=_active_session_id(),
            timeout_s=timeout_s,
            api_key=str(cfg.get("api_key") or ""),
            include_dependencies=True,
        )
    except Exception as exc:
        return f"{request_error(exc)} Fall back to tail/grep.", True

    tier = str(res.get("abstention_tier") or "hit")
    n_kept = max(0, int(res.get("n_kept") or 0))
    lat_ms = max(0.0, float(res.get("latency_ms") or 0.0))

    if tier == "no_hits" or n_kept == 0:
        body, n_kept = render_low_conf_preview(lines, res, budget, line_numbers=True, start_line=start_ln)
        tier = "preview"
    else:
        numbered = _number_folded_from_scores(lines, res, start_ln)
        if numbered is not None:
            body, n_kept = numbered
        else:
            body = _rebase_folded_document(str(res.get("folded_document") or ""), start_ln)

    comp_pct = max(0.0, round(100.0 * (1.0 - (min(n_kept, n_lines) / max(n_lines, 1))), 1))
    tier_tag = f" · {tier}" if tier != "hit" else ""
    rel_tag = " · tail-relative line numbers" if tail_relative else ""
    out = (
        f"[Sunbeam Log · {label} · {n_kept}/{n_lines} lines (-{comp_pct:.1f}%)"
        f"{tier_tag}{rel_tag} · {effort} · {lat_ms:.0f}ms]\n{body}"
    )
    record_stat(
        {
            "ts": round(time.time(), 1),
            "event": "mcp_focus_log",
            "tool": "sunbeam_focus_log",
            "n_lines": n_lines,
            "n_kept": n_kept,
            "compression_pct": comp_pct,
            "est_tokens_saved": max(0, (len(doc) - len(out)) // 4),
            "tier": tier,
            "effort": effort,
            "latency_ms": round(lat_ms, 1),
            "tokens_in": int(res.get("tokens_in") or 0),
            "cached_tokens": int(res.get("cached_tokens") or 0),
        }
    )
    return out, False


def _handle_shake_session(args: dict[str, Any], _cfg: dict[str, Any]) -> tuple[str, bool]:
    mode = str(args.get("mode") or "estimate").strip().lower()
    if mode not in ("estimate", "fork", "compact"):
        return "mode must be one of: estimate, fork, compact.", True
    tp_arg = str(args.get("transcript_path") or "").strip()
    query = str(args.get("query") or "").strip()[:1000]
    try:
        keep_val = _opt_int(args, "keep_recent_turns", None, 0, 30)
        budget_val = (
            _opt_float(args, "budget", 0.22, 0.05, 0.50)
            if args.get("budget") is not None
            else None
        )
        tp = resolve_transcript_path(tp_arg, cwd=os.getcwd())
        if mode == "compact":
            res = compact_session(
                tp,
                keep_recent_turns=keep_val,
                budget=budget_val,
                query=query,
                drop_history=True,
            )
        else:
            res = shake_session(
                tp,
                mode=mode,
                keep_recent_turns=keep_val,
                budget=budget_val,
                query=query,
            )
    except Exception as exc:
        return f"Sunbeam session {mode} failed: {exc}", True
    return json.dumps(res, indent=2), not bool(res.get("ok", True))


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle_rpc_request(req: Any) -> dict[str, Any] | None:
    if not isinstance(req, dict):
        return _rpc_error(None, -32600, "Invalid Request: expected a JSON object")

    has_id = "id" in req
    req_id = req.get("id")
    if has_id:
        if req_id is None or isinstance(req_id, bool) or not isinstance(req_id, (str, int)):
            return _rpc_error(None, -32600, "Invalid Request: `id` must be a string or integer")

    if req.get("jsonrpc") != "2.0":
        return _rpc_error(req_id if has_id else None, -32600, "Invalid Request: `jsonrpc` must be '2.0'")

    method = req.get("method")
    if not isinstance(method, str) or not method:
        return _rpc_error(req_id if has_id else None, -32600, "Invalid Request: missing string `method`")

    # JSON-RPC 2.0 notifications have no `id` member and MUST NOT produce a response
    if not has_id:
        return None

    if "params" in req and req["params"] is not None and not isinstance(req["params"], dict):
        return _rpc_error(req_id, -32602, "Invalid params: expected an object")
    params = req.get("params") if isinstance(req.get("params"), dict) else {}

    if method == "initialize":
        client_ver = str(params.get("protocolVersion") or DEFAULT_PROTOCOL)
        proto = client_ver if client_ver in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "sunbeam", "version": VERSION},
                "instructions": (
                    "Sunbeam attention-trained context folding tools for focusing large files, "
                    "batching multi-question reads over a cached Prefix-KV state, ranking repository files, "
                    "triaging verbose logs, and shaking or compacting long sessions."
                ),
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_SPEC}}

    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}

    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}}

    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or not name:
            return _rpc_error(req_id, -32602, "Invalid params: `name` must be a non-empty string")
        raw_args = params.get("arguments")
        if raw_args is not None and not isinstance(raw_args, dict):
            return _rpc_error(req_id, -32602, "Invalid params: `arguments` must be an object")
        arguments = raw_args if isinstance(raw_args, dict) else {}

        cfg, _ = load_effective_config()
        handlers = {
            "sunbeam_focus_file": _handle_focus_file,
            "sunbeam_ask_many": _handle_ask_many,
            "sunbeam_search_repo": _handle_search_repo,
            "sunbeam_focus_log": _handle_focus_log,
            "sunbeam_shake_session": _handle_shake_session,
        }
        fn = handlers.get(name)
        if fn is None:
            return _rpc_error(req_id, -32602, f"Unknown tool: {name}")
        try:
            text, is_err = fn(arguments, cfg)
        except Exception as exc:
            text, is_err = f"Internal tool error: {request_error(exc)}", True
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": text}],
                "isError": is_err,
            },
        }

    return _rpc_error(req_id, -32601, f"Method not found: {method}")


def _emit(resp: dict[str, Any]) -> bool:
    try:
        sys.stdout.write(json.dumps(resp, separators=(",", ":")) + "\n")
        sys.stdout.flush()
        return True
    except BrokenPipeError:
        return False


def main() -> int:
    buf = sys.stdin.buffer
    while True:
        raw = buf.readline(MAX_RPC_LINE_BYTES + 1)
        if not raw:
            break
        if len(raw) > MAX_RPC_LINE_BYTES:
            # Drain remainder of oversized line
            while not raw.endswith(b"\n"):
                more = buf.readline(65536)
                if not more:
                    break
                raw = more
            if not _emit(_rpc_error(None, -32600, "Invalid Request: message exceeds 4 MiB cap")):
                break
            continue
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            if not _emit(_rpc_error(None, -32700, "Parse error")):
                break
            continue
        resp = handle_rpc_request(req)
        if resp is not None:
            if not _emit(resp):
                break
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
