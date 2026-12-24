#!/usr/bin/env python3
"""
Sunbeam Zero-Dependency Stdio MCP Server for Claude Code (pure Python 3 stdlib, JSON-RPC 2.0).

Exposes 8 context-spotlight tools that share the active session's Prefix-KV cache with hooks:
  1. `sunbeam_find`          — 2-stage cross-file semantic spotlight: L12 full-tree rank → 1-pass multi-file KV pack
  2. `sunbeam_diff`          — Single-pass cross-file git diff + touched-files impact & bug spotlight
  3. `sunbeam_recall`        — Infinite lossless working memory over all archived spills & compacted turns
  4. `sunbeam_focus_file`    — Fold a large file to relevant lines + AST skeleton (`/v1/fold`)
  5. `sunbeam_ask_many`      — Batch 1–20 questions on one file in one prefill (`/v1/spotlight`)
  6. `sunbeam_search_repo`   — Attention-rank repository files & exact lines (powered by cross-file cascade)
  7. `sunbeam_focus_log`     — Isolate root-cause errors & stack traces in huge logs (`/v1/fold`)
  8. `sunbeam_shake_session` — Estimate savings or create a shaken/compacted resumable fork
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import fnmatch
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.error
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
    split_lines_lf,
    strip_ansi,
)
from sunbeam_config import VERSION, load_effective_config, parse_bool  # noqa: E402
from sunbeam_memory import load_memory_pack  # noqa: E402
from sunbeam_shake import compact_session, resolve_transcript_path, shake_session  # noqa: E402
from sunbeam_shape import (  # noqa: E402
    PATHOLOGICAL_LINE_CAP,
    keep_mask_from_fold_response,
    render_masked_lines,
    restore_structural_headers,
)

SUPPORTED_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
DEFAULT_PROTOCOL = "2025-03-26"

MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_SLICE_SCAN_BYTES = 32 * 1024 * 1024
MAX_RAW_TEXT_BYTES = 2 * 1024 * 1024
MAX_REPO_FILE_BYTES = 2 * 1024 * 1024
MAX_FIND_FILE_LINES = 6000
MAX_CROSS_FILE_PACK_CHARS = 72_000
MAX_DIFF_BYTES = 512 * 1024
MAX_REPO_DISCOVERY = 50_000
LARGE_REPO_DIGEST_CUTOFF = 1_200
STAGE1_PATH_BATCH_SIZE = 2_500
DEFAULT_FIND_THRESHOLD = 0.20
_GIT_REF_RE = re.compile(r"^[A-Za-z0-9_./~^@{}:-]{1,128}$")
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
        "cargo.lock",
        "uv.lock",
        "poetry.lock",
        "composer.lock",
        "gemfile.lock",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "credentials.json",
        "secrets.yaml",
        "secrets.yml",
        "secrets.json",
    }
)
SKIP_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keystore", ".jks")
_STOPWORDS = frozenset(
    {
        "is", "in", "on", "at", "to", "of", "or", "by", "an", "as", "be", "do", "if", "it",
        "no", "so", "up", "we", "my", "how", "why", "can", "the", "and", "for", "with", "that",
        "this", "from", "where", "when", "what", "which", "into", "about", "have", "does",
        "used", "using", "find", "show", "code", "file", "files", "line", "lines", "are",
        "was", "were", "has", "had", "not", "all", "also", "check", "implemented", "logic",
    }
)
_WORD_RE = re.compile(r"[\w]{2,}", re.UNICODE)
_FOLDED_LINE_RE = re.compile(r"^\s*(\d+)\s*\|\s?(.*)$")
_SYMBOL_DEF_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?|pub(?:\([^)]*\))?\s+|async\s+|static\s+|virtual\s+)*"
    r"(?:def|class|function|const|let|interface|type|enum|fn|struct|trait|impl|mod|func)\s+"
    r"([A-Za-z_][A-Za-z0-9_]{1,48})\b"
)
_FALLBACK_SESSION_ID = f"mcp-{hashlib.sha256(f'{os.getcwd()}:{os.getpid()}:{time.time()}'.encode()).hexdigest()[:16]}"

TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "sunbeam_find",
        "description": (
            "Primary cross-file semantic codebase finder — use BEFORE broad Grep/Glob sweeps when locating "
            "features, call chains, bugs, architecture, or symbols across small repos or 50,000-file monorepos. "
            "Stage 1 ranks up to 50,000 workspace files via parallel L12 /v1/spotlight filename/symbol passes + "
            "ripgrep lexical union while pinning explicitly named files; Stage 2 packs up to 20–50 candidate files "
            "alphabetically into cross-file /v1/spotlight passes (primary + callers/deps, ~90K tok/pass), filters "
            "noise below threshold τ (default 0.20), and returns an OMP-style heat-bar summary tree plus inline excerpts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Semantic question, bug symptom, concept, or symbol to locate."},
                "root": {"type": "string", "description": "Directory inside workspace to search (default: workspace root)."},
                "glob": {"type": "string", "description": "Optional filename/path glob filter (e.g. '*.py', 'src/**/*.ts')."},
                "max_files": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 20,
                    "description": "Maximum Stage-1 candidate files to pack into cross-file Stage 2 (default: 20, max: 50).",
                },
                "top_k": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 25,
                    "default": 8,
                    "description": "Number of top-ranked files with heat spans to return (default: 8, max: 25).",
                },
                "threshold": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 0.95,
                    "default": 0.20,
                    "description": "Minimum calibrated evidence probability τ to include a hit (default: 0.20, matching omp).",
                },
                "effort": {
                    "type": "string",
                    "enum": ["low", "med", "high"],
                    "description": "Stage-2 localization depth tier (default: active Sunbeam config effort).",
                },
            },
            "required": ["query"],
        },
        "annotations": {
            "title": "Single-Pass Cross-File Codebase Finder",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
    },
    {
        "name": "sunbeam_diff",
        "description": (
            "Cross-file git diff & impact spotlight. Packs the active git diff (working tree, staged, or "
            "a ref/range like `HEAD~1..HEAD` or `main...HEAD`) together with the full surrounding touched "
            "files into ONE single-pass /v1/spotlight call to surface bugs, broken callers, unhandled edge "
            "cases, regressions, and exact lines needing review."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Review focus (default: bugs, broken callers, edge cases, security risks, and regressions).",
                },
                "ref": {
                    "type": "string",
                    "description": "Optional git ref/range (e.g. 'HEAD', 'main...HEAD', 'HEAD~2..HEAD') or 'staged'. Omit for unstaged + staged working diff.",
                },
                "root": {"type": "string", "description": "Directory inside workspace (default: workspace root)."},
                "include_files": {
                    "type": "boolean",
                    "default": True,
                    "description": "Also pack full surrounding touched files for cross-file caller/context attention (default: true).",
                },
                "effort": {
                    "type": "string",
                    "enum": ["low", "med", "high"],
                    "description": "Model depth tier (default: active Sunbeam config effort).",
                },
            },
        },
        "annotations": {
            "title": "Cross-File Git Diff & Impact Spotlight",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
    },
    {
        "name": "sunbeam_recall",
        "description": (
            "Infinite lossless working memory recall. Searches all archived verbatim tool spills and "
            "pre-compaction/shaken turns across this session's entire compaction lineage (or recent "
            "sessions in this repo when scope='repo') in ONE Sunbeam-1 /v1/fold pass and returns the "
            "exact verbatim lines dropped earlier — even from hours ago across multiple compactions."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "What to recover verbatim from earlier tool outputs or compacted turns (error code, symbol, decision, output).",
                },
                "scope": {
                    "type": "string",
                    "enum": ["session", "repo"],
                    "default": "session",
                    "description": "'session' (current session + compaction lineage, default) or 'repo' (recent sessions in this workspace).",
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 8000,
                    "maximum": 400000,
                    "default": 240000,
                    "description": "Maximum archived characters to pack into the single-pass recall scan (default: 240000).",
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
            "title": "Recall Verbatim History & Spills",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
    },
    {
        "name": "sunbeam_focus_file",
        "description": (
            "Use INSTEAD of raw full-file Read on large files (>150 lines) when looking for specific logic, "
            "symbols, or config. Extracts query-relevant lines + enclosing AST signatures with exact 1-based "
            "line numbers and warms the Prefix-KV cache. Follow up with narrow Read(path, offset, limit) "
            "before calling Edit."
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
            "Use when you have 2–20 questions about one large file instead of multiple Read/Grep calls. "
            "Prefills the file ONCE into Sunbeam's Prefix-KV cache via /v1/spotlight and returns exact "
            "line-numbered evidence hunks for every question in a single pass."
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
                    "maximum": 50,
                    "default": 20,
                    "description": "Maximum Stage-1 candidate files to deep-localize (default: 20, max: 50).",
                },
                "top_k": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 25,
                    "default": 8,
                    "description": "Number of top-ranked files to return (default: 8, max: 25).",
                },
                "threshold": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 0.95,
                    "default": 0.20,
                    "description": "Minimum calibrated evidence probability τ to include a hit (default: 0.20).",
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
    ws_root = str(_workspace_root())
    st = load_cwd_session(ws_root, max_age_s=86400.0)
    if st and isinstance(st.get("session_id"), str) and st["session_id"]:
        return st["session_id"]
    cwd = os.getcwd()
    if cwd != ws_root:
        st2 = load_cwd_session(cwd, max_age_s=86400.0)
        if st2 and isinstance(st2.get("session_id"), str) and st2["session_id"]:
            return st2["session_id"]
    return _FALLBACK_SESSION_ID


def _is_binary_bytes(sample: bytes) -> bool:
    return b"\x00" in sample


def _split_lines_lf(text: str) -> list[str]:
    return split_lines_lf(text)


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
        k_mask = keep_mask_from_fold_response(lines, res, budget, dynamic_prob=True)
        if k_mask is not None:
            k_mask = restore_structural_headers(lines, k_mask, file_path=path_s, tool_name="Read")
            body, shown_l, _ = render_masked_lines(
                lines, k_mask, start_line=start_ln, include_line_numbers=True, max_line_chars=PATHOLOGICAL_LINE_CAP
            )
            n_kept = len(shown_l)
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


def _match_glob(rel_posix: str, name: str, glob_pat: str) -> bool:
    """Matches POSIX relative path or filename against glob, including `**` zero-segment semantics."""
    if not glob_pat:
        return True
    pat = glob_pat.replace("\\", "/")
    if fnmatch.fnmatch(rel_posix, pat) or fnmatch.fnmatch(name, pat):
        return True
    if "/**/" in pat:
        # `src/**/*.ts` must also match `src/app.ts`!
        collapsed = pat
        while "/**/" in collapsed:
            collapsed = collapsed.replace("/**/", "/", 1)
            if fnmatch.fnmatch(rel_posix, collapsed):
                return True
    if pat.startswith("**/") and fnmatch.fnmatch(rel_posix, pat[3:]):
        return True
    return False


_BINARY_EXTS = frozenset(
    {
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".svg", ".bmp", ".tiff", ".psd",
        ".pdf", ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar", ".zst",
        ".wasm", ".so", ".dylib", ".dll", ".exe", ".bin", ".o", ".a", ".pyc", ".pyo",
        ".class", ".jar", ".war", ".ear", ".whl", ".egg",
        ".mp3", ".mp4", ".mov", ".avi", ".wav", ".flac", ".ogg", ".webm",
        ".ttf", ".otf", ".woff", ".woff2", ".eot",
        ".sqlite", ".sqlite3", ".db", ".mdb", ".parquet", ".arrow", ".pt", ".pth", ".safetensors", ".onnx",
    }
)


def _is_eligible_rel_path(rel_posix: str, glob_pat: str) -> bool:
    """Fast pure-string path eligibility check for 50,000-file monorepos (zero disk syscalls!)."""
    if not rel_posix or rel_posix.startswith("/") or rel_posix.startswith("../") or "/../" in rel_posix or rel_posix == "..":
        return False
    parts = rel_posix.split("/")
    if any(not part or part.startswith(".") or part in SKIP_DIRS for part in parts):
        return False
    name = parts[-1]
    name_l = name.lower()
    if name_l in SKIP_FILENAMES or name_l.endswith((".min.js", ".min.css") + SKIP_SECRET_SUFFIXES):
        return False
    dot = name_l.rfind(".")
    if dot > 0 and name_l[dot:] in _BINARY_EXTS:
        return False
    if glob_pat and not _match_glob(rel_posix, name, glob_pat):
        return False
    return True


def _is_eligible_repo_file(p: Path, root_real: Path, glob_pat: str) -> bool:
    try:
        rel_path = p.relative_to(root_real)
    except ValueError:
        return False
    if not _is_eligible_rel_path(rel_path.as_posix(), glob_pat):
        return False
    try:
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode) or st.st_size == 0 or st.st_size > MAX_REPO_FILE_BYTES:
            return False
    except OSError:
        return False
    return True


def _discover_repo_files(root: Path, glob_pat: str = "") -> list[Path]:
    root_real = root.resolve()
    filtered: list[Path] = []
    used_git = False
    try:
        r = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(root_real), "ls-files", "--cached", "--others", "--exclude-standard"],
            capture_output=True,
            text=True,
            timeout=5.0,
        )
        if r.returncode == 0 and r.stdout.strip():
            used_git = True
            for rel in r.stdout.splitlines():
                rel = rel.strip().replace("\\", "/")
                if not _is_eligible_rel_path(rel, glob_pat):
                    continue
                filtered.append(root_real / rel)
                if len(filtered) >= MAX_REPO_DISCOVERY:
                    break
    except Exception:
        pass

    if not used_git:
        for dirpath, dirnames, filenames in os.walk(root_real, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
            rel_dir = Path(dirpath).relative_to(root_real).as_posix()
            for fn in sorted(filenames):
                rel = fn if rel_dir == "." else f"{rel_dir}/{fn}"
                if not _is_eligible_rel_path(rel, glob_pat):
                    continue
                p = Path(dirpath) / fn
                if p.is_symlink():
                    continue
                filtered.append(p)
                if len(filtered) >= MAX_REPO_DISCOVERY:
                    break
            if len(filtered) >= MAX_REPO_DISCOVERY:
                break
    # Canonical POSIX-sorted order keeps Stage-1 Prefix-KV cache 100% invariant across queries!
    filtered.sort(key=lambda p: p.relative_to(root_real).as_posix())
    return filtered


def _lexical_rank_candidates(files: list[Path], root_real: Path, query: str, limit: int) -> list[Path]:
    q_toks = {t.lower() for t in _WORD_RE.findall(query) if len(t) >= 3 and t.lower() not in _STOPWORDS}
    if not q_toks:
        q_toks = {t.lower() for t in _WORD_RE.findall(query) if t.lower() not in _STOPWORDS}
    if not q_toks:
        q_toks = {t.lower() for t in _WORD_RE.findall(query)}
    if not q_toks or len(files) <= limit:
        return files[:limit]
    scored: list[tuple[int, int, Path]] = []
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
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


def _extract_file_symbol_digest(p: Path, root_real: Path) -> str | None:
    """
    Full-file `O_NOFOLLOW | O_NONBLOCK` symbol scan (up to 256 KB) producing a query-invariant
    `rel_path :: pub_sym1, ..., _priv_sym1` digest so Stage-1 Prefix-KV caches hit 100% across queries!
    """
    rel = p.relative_to(root_real).as_posix()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(p), flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_REPO_FILE_BYTES:
                return None
            with os.fdopen(fd, "rb") as f:
                fd = -1
                sample = f.read(256 * 1024)
        finally:
            if fd >= 0:
                os.close(fd)
    except OSError:
        return None
    if _is_binary_bytes(sample[:8192]):
        return None
    pub_syms: list[str] = []
    priv_syms: list[str] = []
    seen: set[str] = set()
    for ln in sample.decode("utf-8", errors="ignore").splitlines():
        m = _SYMBOL_DEF_RE.match(ln)
        if m:
            sym = m.group(1)
            if sym not in seen:
                seen.add(sym)
                if sym.startswith("_"):
                    priv_syms.append(sym)
                else:
                    pub_syms.append(sym)
    syms = (pub_syms + priv_syms)[:40]
    if syms:
        return f"{rel} :: {', '.join(syms)}"[:600]
    return rel[:240]


def _find_explicitly_named_files(files: list[Path], root_real: Path, query: str) -> list[Path]:
    """
    Identifies files explicitly named by path or basename in `query` so Stage 1 NEVER drops them.
    Prioritizes exact relative-path pins ahead of bare basenames and ignores ambiguous basenames (>3 matches).
    """
    q_low = query[:4000].lower()
    rel_pins: list[Path] = []
    name_groups: dict[str, list[Path]] = {}
    for p in files:
        rel = p.relative_to(root_real).as_posix().lower()
        name = p.name.lower()
        if rel in q_low and re.search(rf"(?<![a-z0-9_./\\-]){re.escape(rel)}(?![a-z0-9_./\\-])", q_low):
            rel_pins.append(p)
            continue
        if len(name) >= 4 and ("." in name or name in ("makefile", "dockerfile", "cmakelists.txt")):
            if name in q_low and re.search(rf"(?<![a-z0-9_./\\-]){re.escape(name)}(?![a-z0-9_./\\-])", q_low):
                name_groups.setdefault(name, []).append(p)
    out = list(rel_pins)
    seen = set(out)
    for matches in name_groups.values():
        if len(matches) <= 3:
            for p in matches:
                if p not in seen:
                    seen.add(p)
                    out.append(p)
    return out


def _rg_lexical_seeds(root_real: Path, query: str, allowed_rels: set[str], limit: int) -> list[Path]:
    """
    Fast parallel lexical seed scan (mirrors `omp` `lexical scan`) using ripgrep when available,
    falling back to pure path-token matching on 50,000-file repos so files with non-obvious names
    that literally contain target identifiers are ALWAYS unioned into Stage 2!
    """
    q_toks = [t for t in _WORD_RE.findall(query) if len(t) >= 4 and t.lower() not in _STOPWORDS]
    # Prioritize rarer/longer identifier tokens (snake_case, CamelCase, >= 5 chars)
    q_toks.sort(key=lambda t: (-("_" in t or any(c.isupper() for c in t[1:])), -len(t), t.lower()))
    q_toks = list(dict.fromkeys(q_toks))[:6]
    if not q_toks or limit <= 0:
        return []

    rg_bin = shutil.which("rg")
    if rg_bin:
        pat = "|".join(re.escape(t) for t in q_toks)
        try:
            r = subprocess.run(
                [rg_bin, "--files-with-matches", "--ignore-case", "--max-filesize", "1M", "--no-messages", "-e", pat, "."],
                cwd=str(root_real),
                capture_output=True,
                text=True,
                timeout=2.5,
            )
            if r.returncode == 0 and r.stdout.strip():
                hits: list[tuple[int, str]] = []
                low_toks = [t.lower() for t in q_toks]
                for ln in r.stdout.splitlines():
                    rel = ln.strip().lstrip("./").replace("\\", "/")
                    if rel in allowed_rels:
                        rel_l = rel.lower()
                        p_score = sum(2 for t in low_toks if t in rel_l)
                        hits.append((p_score, rel))
                hits.sort(key=lambda x: (-x[0], x[1]))
                return [root_real / rel for _, rel in hits[:limit]]
        except Exception:
            pass

    # Pure-Python path-token fallback (instant even at 50,000 files!)
    low_toks = [t.lower() for t in q_toks]
    scored = []
    for rel in allowed_rels:
        rel_l = rel.lower()
        sc = sum(1 for t in low_toks if t in rel_l)
        if sc > 0:
            scored.append((sc, rel))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [root_real / rel for _, rel in scored[:limit]]


def _render_heat_gauge(score: float) -> str:
    """Renders OMP-exact 6-segment Unicode heat bar (`━━━━━━` .. `──────`)."""
    clamped = max(0.0, min(1.0, float(score)))
    filled = max(0, min(6, int(round(clamped * 6.0))))
    return ("\u2501" * filled) + ("\u2500" * (6 - filled))


def _stage1_spotlight_rank_files(
    files: list[Path],
    root_real: Path,
    query: str,
    cfg: dict[str, Any],
    limit: int,
    timeout_s: float,
    deadline: float,
) -> tuple[list[tuple[Path, float, bool]], str, float, int, int, int]:
    """
    Stage 1 of `sunbeam_find` (up to 50,000 workspace files!):
      - Small/Medium repos (`<= 1,200` files): scores rich `rel :: top symbols` digests in batched
        `effort="low"` `/v1/spotlight` passes (warm Prefix-KV cache!).
      - Large monorepos (`> 1,200` files, e.g. 15,000+ Rails/Rust monorepos): scores pure canonical
        relative file paths in parallel `2,500`-path chunks (`ThreadPoolExecutor(max_workers=4)`)
        AND unions fast `rg` lexical seeds (matching `omp` `jfind` cascade!), while always pinning
        explicitly named files.
    Returns `(candidates, mode, stage1_lat_ms, stage1_tokens_in, stage1_cached_tokens, n_ranked)`.
    """
    pinned_order = _find_explicitly_named_files(files, root_real, query)
    pinned_set = set(pinned_order)
    large_repo = len(files) > LARGE_REPO_DIGEST_CUTOFF

    catalog_all: list[tuple[Path, str]] = []
    catalog_by_path: dict[Path, str] = {}
    if large_repo:
        for p in files:
            rel = p.relative_to(root_real).as_posix()
            catalog_by_path[p] = rel
            catalog_all.append((p, rel))
    else:
        for p in files:
            dig = _extract_file_symbol_digest(p, root_real)
            if dig is not None:
                catalog_by_path[p] = dig
                catalog_all.append((p, dig))

    if not catalog_by_path:
        return [], "empty", 0.0, 0, 0, 0

    n_catalog = len(catalog_all)
    pinned_items: list[tuple[Path, float, bool]] = [(p, 1.0, True) for p in pinned_order if p in catalog_by_path]
    unpinned_paths = [p for p, _ in catalog_all if p not in pinned_set]

    if not unpinned_paths or len(pinned_items) >= limit:
        return pinned_items[:limit], "pinned_only", 0.0, 0, 0, n_catalog

    need = max(1, limit - len(pinned_items))
    if len(unpinned_paths) <= need:
        return pinned_items + [(p, 0.5, False) for p in unpinned_paths], "all_fit", 0.0, 0, 0, n_catalog

    batch_size = STAGE1_PATH_BATCH_SIZE if large_repo else 600
    scored_unpinned: list[tuple[Path, float, bool]] = []
    stage1_lat = 0.0
    stage1_tin = 0
    stage1_tc = 0
    probe = (
        f"Rank which repository files are most likely to contain code, definitions, config, or tests for:\n"
        f"{redact_secret_text(query)[:1200]}"
    )

    chunks = [
        (b_idx // batch_size, catalog_all[b_idx : b_idx + batch_size])
        for b_idx in range(0, len(catalog_all), batch_size)
    ]
    sess_base = _active_session_id()

    def _score_one_chunk(chunk_idx: int, chunk: list[tuple[Path, str]]) -> tuple[list[tuple[Path, float, bool]], float, int, int, bool]:
        rem = deadline - time.monotonic()
        if rem <= 4.0:
            return [], 0.0, 0, 0, False
        items = [d for _, d in chunk]
        try:
            sp = call_sunbeam_spotlight(
                base_url=str(cfg["url"]),
                items=items,
                questions={"rank": {"probe": probe}},
                effort="low",
                budget=min(0.40, max(0.04, need / max(1, len(items)))),
                session_id=f"{sess_base}-find-s1-{chunk_idx}",
                timeout_s=min(timeout_s, 18.0, rem),
                api_key=str(cfg.get("api_key") or ""),
            )
            ans = (sp.get("answers") or {}).get("rank") if isinstance(sp, dict) else None
            arr = None
            lat_c = 0.0
            if isinstance(ans, dict):
                for key in ("evidence_probs", "fused_scores", "scores"):
                    v = ans.get(key)
                    if isinstance(v, list) and len(v) == len(chunk):
                        arr = v
                        break
                lat_c = float(ans.get("latency_ms") or 0.0)
            usage = sp.get("usage") if isinstance(sp, dict) and isinstance(sp.get("usage"), dict) else {}
            tin_c = int(usage.get("input_tokens") or 0)
            tc_c = int(usage.get("cached_tokens") or 0)
            if arr is None:
                return [], lat_c, tin_c, tc_c, False
            out_c: list[tuple[Path, float, bool]] = []
            for (p, _), sc in zip(chunk, arr):
                if p in pinned_set:
                    continue
                try:
                    fv = float(sc)
                    if not math.isfinite(fv):
                        fv = 0.0
                except (TypeError, ValueError):
                    fv = 0.0
                out_c.append((p, fv, False))
            return out_c, lat_c, tin_c, tc_c, True
        except Exception:
            return [], 0.0, 0, 0, False

    # Parallel lexical seed scan (on large repos, runs concurrently with Spotlight filename batches!)
    allowed_rels = {p.relative_to(root_real).as_posix() for p in unpinned_paths}
    lex_seed_paths: list[Path] = []
    if len(chunks) == 1:
        out_c, lat_c, tin_c, tc_c, _ = _score_one_chunk(chunks[0][0], chunks[0][1])
        scored_unpinned.extend(out_c)
        stage1_lat += lat_c
        stage1_tin += tin_c
        stage1_tc += tc_c
    else:
        max_w = min(4, len(chunks) + (1 if large_repo else 0))
        with ThreadPoolExecutor(max_workers=max_w) as pool:
            futs = [pool.submit(_score_one_chunk, c_idx, ch) for c_idx, ch in chunks]
            lex_fut = pool.submit(_rg_lexical_seeds, root_real, query, allowed_rels, max(6, need // 2)) if large_repo else None
            for fut in as_completed(futs):
                out_c, lat_c, tin_c, tc_c, _ = fut.result()
                scored_unpinned.extend(out_c)
                stage1_lat += lat_c
                stage1_tin += tin_c
                stage1_tc += tc_c
            if lex_fut is not None:
                try:
                    lex_seed_paths = lex_fut.result()
                except Exception:
                    lex_seed_paths = []

    if scored_unpinned:
        scored_unpinned.sort(key=lambda x: (-x[1], str(x[0])))
        # Reserve up to 35% of unpinned Stage-2 slots for strong lexical matches not already in top Spotlight
        if lex_seed_paths:
            lex_cap = max(3, min(len(lex_seed_paths), need // 3))
            spot_take = max(1, need - lex_cap)
            chosen: list[tuple[Path, float, bool]] = list(pinned_items)
            chosen_set = {p for p, _, _ in chosen}
            score_lookup = {p: sc for p, sc, _ in scored_unpinned}
            for item in scored_unpinned:
                if len(chosen) >= len(pinned_items) + spot_take:
                    break
                if item[0] not in chosen_set:
                    chosen.append(item)
                    chosen_set.add(item[0])
            for lp in lex_seed_paths:
                if len(chosen) >= limit:
                    break
                if lp not in chosen_set:
                    chosen.append((lp, max(0.25, score_lookup.get(lp, 0.25)), False))
                    chosen_set.add(lp)
            for item in scored_unpinned:
                if len(chosen) >= limit:
                    break
                if item[0] not in chosen_set:
                    chosen.append(item)
                    chosen_set.add(item[0])
            return chosen[:limit], "spotlight_l12_paths+rg", stage1_lat, stage1_tin, stage1_tc, n_catalog
        return (pinned_items + scored_unpinned[:need])[:limit], "spotlight_l12", stage1_lat, stage1_tin, stage1_tc, n_catalog

    if large_repo:
        lex = lex_seed_paths or _rg_lexical_seeds(root_real, query, allowed_rels, need)
        if len(lex) < need:
            lex_set = set(lex)
            lex.extend(p for p in unpinned_paths if p not in lex_set)
        return (pinned_items + [(p, 0.5, False) for p in lex[:need]])[:limit], "lexical_fallback", stage1_lat, stage1_tin, stage1_tc, n_catalog

    lex = _lexical_rank_candidates(unpinned_paths, root_real, query, need)
    return (pinned_items + [(p, 0.5, False) for p in lex])[:limit], "lexical_fallback", stage1_lat, stage1_tin, stage1_tc, n_catalog


def _merge_heat_spans(
    lines: list[str],
    ev_by_line: dict[int, float],
    kept_lines: set[int],
    *,
    max_spans: int = 3,
    max_lines: int = 28,
) -> tuple[float, list[tuple[int, int, float, list[tuple[int, str]]]]]:
    """Merges kept/high-scoring lines within gap <= 3 into contiguous 1-based `Lstart-Lend` heat spans."""
    n = len(lines)
    if n == 0:
        return 0.0, []
    peak_all = max((ev_by_line.get(i, 0.0) for i in range(n) if lines[i].strip()), default=0.0)
    chosen = sorted(i for i in kept_lines if 0 <= i < n and lines[i].strip())
    if not chosen:
        ranked = sorted(
            ((ev_by_line.get(i, 0.0), i) for i in range(n) if lines[i].strip()),
            key=lambda x: (-x[0], x[1]),
        )
        chosen = sorted(i for _, i in ranked[: min(8, len(ranked))])
    if not chosen:
        return peak_all, []

    groups: list[list[int]] = [[chosen[0]]]
    for idx in chosen[1:]:
        if idx - groups[-1][-1] <= 3:
            groups[-1].append(idx)
        else:
            groups.append([idx])

    span_objs: list[tuple[float, int, int, list[int]]] = []
    for g in groups:
        s_i, e_i = g[0], g[-1]
        p_sc = max(ev_by_line.get(i, 0.0) for i in g)
        # Fill tiny 1-2 line gaps inside a heat span for clean reading
        span_indices = list(range(s_i, e_i + 1))
        span_objs.append((p_sc, s_i + 1, e_i + 1, span_indices))

    span_objs.sort(key=lambda x: (-x[0], x[1]))
    selected = sorted(span_objs[:max_spans], key=lambda x: x[1])

    out_spans: list[tuple[int, int, float, list[tuple[int, str]]]] = []
    used_lines = 0
    for p_sc, s1, e1, idxs in selected:
        rem = max_lines - used_lines
        if rem <= 0:
            break
        take = idxs[:rem]
        used_lines += len(take)
        out_spans.append((take[0] + 1, take[-1] + 1, p_sc, [(i + 1, lines[i]) for i in take]))
    return peak_all, out_spans


def _read_repo_file_lines(p: Path, root_real: Path | None = None) -> tuple[list[str], bool]:
    """Safely reads a workspace text file (`O_NOFOLLOW | O_NONBLOCK` + root-jail check) up to `MAX_FIND_FILE_LINES`."""
    if p.is_symlink():
        return [], False
    if root_real is not None:
        try:
            pr = p.resolve(strict=True)
            if root_real not in pr.parents:
                return [], False
        except OSError:
            return [], False
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = -1
    try:
        fd = os.open(str(p), flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_REPO_FILE_BYTES:
            return [], False
        with os.fdopen(fd, "rb") as f:
            fd = -1
            raw = f.read(MAX_REPO_FILE_BYTES + 1)
    except OSError:
        return [], False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(raw) > MAX_REPO_FILE_BYTES or _is_binary_bytes(raw):
        return [], False
    flines = _split_lines_lf(raw.decode("utf-8", errors="ignore"))
    if not flines:
        return [], False
    was_capped = len(flines) > MAX_FIND_FILE_LINES
    return flines[:MAX_FIND_FILE_LINES], was_capped


def _extract_spotlight_ev_array(ans: Any, expected_len: int) -> tuple[list[float] | None, bool]:
    """Returns `(scores, is_calibrated_prob)` from a `/v1/spotlight` answer dict."""
    if not isinstance(ans, dict):
        return None, False
    for key in ("evidence_probs", "fused_scores", "scores"):
        arr = ans.get(key)
        if isinstance(arr, list) and len(arr) == expected_len:
            out: list[float] = []
            for v in arr:
                try:
                    fv = float(v or 0.0)
                    out.append(fv if math.isfinite(fv) else 0.0)
                except (TypeError, ValueError):
                    out.append(0.0)
            return out, (key == "evidence_probs")
    return None, False


def _is_spotlight_unsupported_err(exc: Exception) -> bool:
    """True ONLY when `/v1/spotlight` is unsupported (HTTP 404/405), never on timeouts/auth/5xx."""
    return isinstance(exc, urllib.error.HTTPError) and exc.code in (404, 405)


def _score_cross_file_pack(
    entries: list[dict[str, Any]],
    *,
    primary_probe: str,
    deps_probe: str,
    cfg: dict[str, Any],
    effort: str,
    sess_id: str,
    deadline: float,
    budget: float = 0.14,
) -> tuple[
    list[tuple[bool, float, float, str, list[tuple[int, int, float, list[tuple[int, str]]]], bool]],
    int,
    int,
    float,
    int,
    int,
    list[str],
    int,
    int,
]:
    """
    Single-Pass Cross-File Spotlight:
      Sorts `entries` alphabetically by `rel` (deterministic Prefix-KV cache order!), packs them
      into chunks of `<= MAX_CROSS_FILE_PACK_CHARS` (`=== FILE: rel ===`), and scores each chunk
      in ONE `/v1/spotlight` call (primary + cross-file deps) with graceful `/v1/fold` fallback.
    """
    # Priority-tiered chunking: pack highest-ranked Stage-1 / pinned files into Chunk 0 FIRST so
    # top candidates NEVER get skipped under deadline pressure, then sort alphabetically *within*
    # each chunk so overlapping file sets still hit Prefix-KV cache!
    prioritized = sorted(entries, key=lambda e: (not bool(e.get("is_pin")), -float(e.get("s1_sc") or 0.0), str(e["rel"])))
    chunks: list[list[dict[str, Any]]] = []
    cur_chunk: list[dict[str, Any]] = []
    cur_chars = 0
    for e in prioritized:
        el = e["lines"]
        echars = sum(len(x) + 1 for x in el) + len(e["rel"]) + 48
        if cur_chunk and (cur_chars + echars) > MAX_CROSS_FILE_PACK_CHARS:
            cur_chunk.sort(key=lambda item: str(item["rel"]))
            chunks.append(cur_chunk)
            cur_chunk = []
            cur_chars = 0
        cur_chunk.append(e)
        cur_chars += echars
    if cur_chunk:
        cur_chunk.sort(key=lambda item: str(item["rel"]))
        chunks.append(cur_chunk)

    ranked: list[tuple[bool, float, float, str, list[tuple[int, int, float, list[tuple[int, str]]]], bool]] = []
    tot_lines = 0
    tot_chars = 0
    tot_lat = 0.0
    tot_tin = 0
    tot_tc = 0
    errors: list[str] = []
    timed_out_n = 0
    n_passes = 0

    def _run_one_pack(ch_idx: int, ch: list[dict[str, Any]]):
        rem = deadline - time.monotonic()
        if rem <= 4.0:
            return [], 0, 0, 0.0, 0, 0, [], len(ch), 0

        pack_lines: list[str] = []
        sections: list[tuple[dict[str, Any], int, int]] = []
        for e in ch:
            rel = str(e["rel"])
            el: list[str] = e["lines"]
            pack_lines.append(f"=== FILE: {rel} ({len(el)} lines) ===")
            b_start = len(pack_lines)
            pack_lines.extend(el)
            b_end = len(pack_lines)
            sections.append((e, b_start, b_end))
            pack_lines.append("")

        pack_doc = "\n".join(pack_lines)
        n_pack = len(pack_lines)
        c_lines = sum(len(e["lines"]) for e in ch)
        c_chars = len(pack_doc)
        c_lat = 0.0
        c_tin = 0
        c_tc = 0
        c_errs: list[str] = []
        c_passes = 0
        call_timeout = min(90.0, max(3.0, rem))
        ch_sess = sess_id if len(chunks) == 1 else f"{sess_id}-p{ch_idx}"

        ev_combined: list[float] | None = None
        srv_kept_global: set[int] = set()
        used_spotlight = False
        is_calibrated = False
        need_fold_fallback = False

        # Try single-pass multi-question `/v1/spotlight` FIRST (prefills chunk ONCE into Prefix-KV!)
        try:
            sp = call_sunbeam_spotlight(
                base_url=str(cfg["url"]),
                items=pack_lines,
                questions={
                    "primary": {"probe": primary_probe},
                    "deps": {"probe": deps_probe},
                },
                effort=effort,
                budget=budget,
                session_id=ch_sess,
                timeout_s=call_timeout,
                api_key=str(cfg.get("api_key") or ""),
                include_dependencies=True,
                fallback_to_fold=False,
            )
            answers = sp.get("answers") if isinstance(sp, dict) else None
            if isinstance(answers, dict):
                p_arr, p_cal = _extract_spotlight_ev_array(answers.get("primary"), n_pack)
                d_arr, _ = _extract_spotlight_ev_array(answers.get("deps"), n_pack)
                if p_arr is not None:
                    used_spotlight = True
                    is_calibrated = p_cal
                    c_passes += 1
                    ev_combined = (
                        [max(p_arr[i], 0.72 * d_arr[i]) for i in range(n_pack)]
                        if d_arr is not None
                        else p_arr
                    )
                    usage = sp.get("usage") if isinstance(sp.get("usage"), dict) else {}
                    c_tin += int(usage.get("input_tokens") or 0)
                    c_tc += int(usage.get("cached_tokens") or 0)
                    for ans_v in answers.values():
                        if isinstance(ans_v, dict):
                            c_lat += float(ans_v.get("latency_ms") or 0.0)
                else:
                    need_fold_fallback = True
            else:
                need_fold_fallback = True
        except Exception as exc:
            if _is_spotlight_unsupported_err(exc):
                if isinstance(exc, urllib.error.HTTPError) and exc.fp is not None:
                    exc.fp.close()
                need_fold_fallback = True
            else:
                c_errs.append(request_error(exc))
                return [], c_lines, c_chars, c_lat, c_tin, c_tc, c_errs, 0, c_passes

        if ev_combined is None and need_fold_fallback:
            try:
                rem2 = deadline - time.monotonic()
                if rem2 <= 4.0:
                    return [], c_lines, c_chars, c_lat, c_tin, c_tc, c_errs, len(ch), c_passes
                res = call_sunbeam_fold(
                    base_url=str(cfg["url"]),
                    document=pack_doc,
                    query=primary_probe,
                    effort=effort,
                    budget=budget,
                    session_id=ch_sess,
                    timeout_s=min(90.0, max(3.0, rem2)),
                    api_key=str(cfg.get("api_key") or ""),
                    include_dependencies=True,
                )
            except Exception as exc:
                c_errs.append(request_error(exc))
                return [], c_lines, c_chars, c_lat, c_tin, c_tc, c_errs, 0, c_passes

            c_passes += 1
            c_lat += float(res.get("latency_ms") or 0.0)
            c_tin += int(res.get("tokens_in") or 0)
            c_tc += int(res.get("cached_tokens") or 0)
            ev_map_tmp = [0.0] * n_pack
            raw_scores = res.get("scores")
            got_any = False
            if isinstance(raw_scores, list) and raw_scores:
                for sc_e in raw_scores:
                    if (
                        isinstance(sc_e, dict)
                        and isinstance(sc_e.get("line"), int)
                        and not isinstance(sc_e.get("line"), bool)
                        and 0 <= sc_e["line"] < n_pack
                    ):
                        lidx = sc_e["line"]
                        try:
                            fv = float(sc_e.get("evidence_prob") or sc_e.get("score") or 0.0)
                            if not math.isfinite(fv):
                                fv = 0.0
                        except (TypeError, ValueError):
                            fv = 0.0
                        ev_map_tmp[lidx] = fv
                        if sc_e.get("kept") is True:
                            srv_kept_global.add(lidx)
                        got_any = True
            elif isinstance(res.get("evidence_probs"), list) and len(res["evidence_probs"]) == n_pack:
                for i, pval in enumerate(res["evidence_probs"]):
                    try:
                        fv = float(pval or 0.0)
                        ev_map_tmp[i] = fv if math.isfinite(fv) else 0.0
                    except (TypeError, ValueError):
                        ev_map_tmp[i] = 0.0
                got_any = True
            if not got_any:
                c_errs.append("missing_scores")
                return [], c_lines, c_chars, c_lat, c_tin, c_tc, c_errs, 0, c_passes
            ev_combined = ev_map_tmp

        if ev_combined is None:
            return [], c_lines, c_chars, c_lat, c_tin, c_tc, c_errs, 0, c_passes

        c_ranked = []
        for e, b_start, b_end in sections:
            el = e["lines"]
            n_f = len(el)
            ev_by_line = {i: ev_combined[b_start + i] for i in range(n_f)}
            kept_set: set[int] = set()
            if used_spotlight and is_calibrated:
                for i, fv in ev_by_line.items():
                    if fv >= 0.14:
                        kept_set.add(i)
                    if fv >= 0.25:
                        for d in (-2, -1, 1, 2):
                            nb = i + d
                            if 0 <= nb < n_f:
                                kept_set.add(nb)
            elif used_spotlight:
                k_top = max(4, min(20, int(round(n_f * budget))))
                for i in sorted(ev_by_line.keys(), key=lambda idx: (-ev_by_line[idx], idx))[:k_top]:
                    kept_set.add(i)
            else:
                for i in range(n_f):
                    gidx = b_start + i
                    if gidx in srv_kept_global or ev_by_line[i] >= 0.18:
                        kept_set.add(i)
            peak, spans = _merge_heat_spans(el, ev_by_line, kept_set)
            c_ranked.append((bool(e["is_pin"]), peak, float(e["s1_sc"]), str(e["rel"]), spans, bool(e["was_capped"])))
        return c_ranked, c_lines, c_chars, c_lat, c_tin, c_tc, c_errs, 0, c_passes

    if len(chunks) == 1:
        results_pack = [_run_one_pack(0, chunks[0])]
    else:
        with ThreadPoolExecutor(max_workers=min(3, len(chunks))) as pool:
            futs = [pool.submit(_run_one_pack, ci, ch) for ci, ch in enumerate(chunks)]
            results_pack = [f.result() for f in futs]

    for c_ranked, c_lines, c_chars, c_lat, c_tin, c_tc, c_errs, c_to, c_passes in results_pack:
        ranked.extend(c_ranked)
        tot_lines += c_lines
        tot_chars += c_chars
        tot_lat += c_lat
        tot_tin += c_tin
        tot_tc += c_tc
        errors.extend(c_errs)
        timed_out_n += c_to
        n_passes += c_passes

    return ranked, tot_lines, tot_chars, tot_lat, tot_tin, tot_tc, errors, timed_out_n, n_passes


def _handle_find(args: dict[str, Any], cfg: dict[str, Any], *, tool_label: str = "sunbeam_find") -> tuple[str, bool]:
    query = str(args.get("query") or "").strip()
    if not query:
        return "`query` is required.", True
    root_s = str(args.get("root") or "").strip()
    default_max = 20
    cap_max = 50
    default_effort = str(cfg["effort"])
    try:
        root = _resolve_workspace_path(root_s, require_file=False) if root_s else _workspace_root()
        if not root.is_dir():
            return f"Directory not found: {root_s or root}", True
        max_files = _opt_int(args, "max_files", default_max, 1, cap_max) or default_max
        top_k = _opt_int(args, "top_k", 8, 1, 25) or 8
        threshold = _opt_float(args, "threshold", DEFAULT_FIND_THRESHOLD, 0.0, 0.95)
        effort = _opt_effort(args, default_effort)
    except Exception as exc:
        return str(exc), True

    root_real = root.resolve()
    glob_pat = str(args.get("glob") or "").strip()
    all_cands = _discover_repo_files(root_real, glob_pat)
    if not all_cands:
        return f"No searchable text files found under {root_real.name} (glob={glob_pat or '*'}).", False

    t0 = time.monotonic()
    timeout_s = max(30.0, float(cfg["timeout_ms"]) / 1000.0)
    deadline = t0 + max(150.0, min(240.0, timeout_s * 5.0))
    stage1_cands, s1_mode, s1_lat, s1_tin, s1_tc, n_ranked = _stage1_spotlight_rank_files(
        all_cands, root_real, query, cfg, max_files, timeout_s, deadline
    )
    if not stage1_cands:
        return "No readable non-binary files matched.", False

    # Stage 2: Single-Pass Cross-File Spotlight (canonical alphabetical pack → warm Prefix-KV cache!)
    loaded_entries: list[dict[str, Any]] = []
    for p, s1_sc, is_pin in stage1_cands:
        rel = p.relative_to(root_real).as_posix()
        flines, was_capped = _read_repo_file_lines(p, root_real=root_real)
        if flines:
            loaded_entries.append(
                {
                    "rel": rel,
                    "lines": flines,
                    "is_pin": is_pin,
                    "s1_sc": s1_sc,
                    "was_capped": was_capped,
                }
            )
    if not loaded_entries:
        return "No readable non-binary files matched.", False

    lines_by_rel = {e["rel"]: len(e["lines"]) for e in loaded_entries}
    clean_q = redact_secret_text(query)[:1500]
    primary_probe = f"Find the most relevant definitions, logic, and evidence lines for:\n{clean_q}"
    deps_probe = f"Find callers, callees, imported symbols, config keys, and cross-file dependencies for:\n{clean_q}"
    sess_id = _active_session_id()

    ranked, tot_lines, tot_chars, s2_lat, s2_tin, s2_tc, errors, timed_out_n, n_passes = _score_cross_file_pack(
        loaded_entries,
        primary_probe=primary_probe,
        deps_probe=deps_probe,
        cfg=cfg,
        effort=effort,
        sess_id=sess_id,
        deadline=deadline,
        budget=0.14,
    )
    tot_lat = s1_lat + s2_lat
    tot_tin = s1_tin + s2_tin
    tot_tc = s1_tc + s2_tc

    saw_any_scores = any(spans or peak > 0.0 for _, peak, _, _, spans, _ in ranked)
    if not saw_any_scores and errors:
        first_err = errors[0]
        if first_err == "missing_scores":
            return "Sunbeam server omitted per-line evidence scores for repo ranking; fall back to Grep/Glob.", True
        return f"{first_err} Fall back to Grep/Glob.", True

    ranked.sort(key=lambda x: (not x[0], -x[1], -x[2], x[3]))
    # Apply OMP-style calibrated threshold cutoff τ (default 0.20), always keeping explicitly pinned files!
    above_tau = [item for item in ranked if item[0] or item[1] >= threshold]
    top = above_tau[:top_k]
    wall_ms = (time.monotonic() - t0) * 1000.0
    to_note = f" · {timed_out_n} skipped at deadline" if timed_out_n else ""
    kv_note = f" · KV {tot_tc / 1000.0:.1f}K" if tot_tc >= 1000 else (f" · KV {tot_tc}" if tot_tc > 0 else "")
    tok_note = f" · {tot_tin / 1000.0:.1f}K tok" if tot_tin >= 1000 else (f" · {tot_tin} tok" if tot_tin > 0 else "")
    pass_note = f"{n_passes} cross-file pass" if n_passes == 1 else f"{n_passes} cross-file passes"
    q_preview = query.replace("\n", " ").strip()
    if len(q_preview) > 84:
        q_preview = q_preview[:81] + "..."

    # OMP-style heat-bar summary header + tree!
    hit_lbl = "1 hit" if len(top) == 1 else f"{len(top)} hits"
    out_lines = [
        f"🔍 Sunbeam Find: \"{q_preview}\" · {hit_lbl} · {len(loaded_entries)} files read · "
        f"{n_ranked:,} ranked ({s1_mode} · {pass_note}{to_note}) · τ {threshold:.2f}{tok_note}{kv_note} · "
        f"{effort} · {wall_ms / 1000.0:.1f}s"
    ]
    if not top:
        best_peak = ranked[0][1] if ranked else 0.0
        out_lines.append(
            f"⚠ No relevant passages found above τ {threshold:.2f} (strongest peak={best_peak:.2f}). "
            f"Retry with lower `threshold` (e.g. 0.10) or narrower `glob`."
        )
        out = "\n".join(out_lines)
        record_stat(
            {
                "ts": round(time.time(), 1),
                "event": f"mcp_{tool_label.replace('sunbeam_', '')}",
                "tool": tool_label,
                "n_lines": tot_lines,
                "n_kept": 0,
                "compression_pct": 100.0,
                "est_tokens_saved": max(0, (tot_chars - len(out)) // 4),
                "effort": effort,
                "latency_ms": round(wall_ms, 1),
                "tokens_in": tot_tin,
                "cached_tokens": tot_tc,
            }
        )
        return out, False

    for idx_t, (is_pin, peak, _s1_sc, rel, spans, was_capped) in enumerate(top):
        is_last = idx_t == len(top) - 1
        branch = "└─" if is_last else "├─"
        cont = "  " if is_last else "│ "
        gauge = _render_heat_gauge(peak)
        n_judged = lines_by_rel.get(rel, 0)
        part_tag = ", partial" if was_capped else ""
        pin_tag = " · pinned" if is_pin else ""
        out_lines.append(f"{branch} {gauge} {peak:.2f} {rel} ({n_judged} lines judged{part_tag}{pin_tag})")
        for sp_i, (s_ln, e_ln, sp_peak, sp_lines) in enumerate(spans):
            sp_branch = "└─" if sp_i == len(spans) - 1 else "├─"
            first_code = next((txt.strip() for _, txt in sp_lines if txt.strip()), "")[:96]
            out_lines.append(f"{cont}   {sp_branch} :{s_ln}-{e_ln} {sp_peak:.2f} {first_code}")

    # Inline numbered code excerpts for immediate Claude consumption (zero extra Read calls needed!)
    kept_total = 0
    for rank_i, (is_pin, peak, _s1_sc, rel, spans, was_capped) in enumerate(top, 1):
        pin_tag = " · pinned" if is_pin else ""
        cap_tag = f" · first {MAX_FIND_FILE_LINES} lines scanned" if was_capped else ""
        range_tags = ", ".join(f"L{s}–L{e}" for s, e, _, _ in spans) or "no hits"
        out_lines.append(f"\n{rank_i}. `{rel}` [{range_tags} · peak={peak:.2f}{pin_tag}{cap_tag}]")
        for s_ln, e_ln, sp_peak, sp_lines in spans:
            if len(spans) > 1:
                out_lines.append(f"   --- L{s_ln}–L{e_ln} (peak={sp_peak:.2f}) ---")
            for lno, txt in sp_lines:
                kept_total += 1
                out_lines.append(f"   {lno}\u2192{txt[:180]}")

    out = "\n".join(out_lines)
    record_stat(
        {
            "ts": round(time.time(), 1),
            "event": f"mcp_{tool_label.replace('sunbeam_', '')}",
            "tool": tool_label,
            "n_lines": tot_lines,
            "n_kept": kept_total,
            "compression_pct": round(100.0 * (1.0 - kept_total / max(1, tot_lines)), 1),
            "est_tokens_saved": max(0, (tot_chars - len(out)) // 4),
            "effort": effort,
            "latency_ms": round(wall_ms, 1),
            "tokens_in": tot_tin,
            "cached_tokens": tot_tc,
        }
    )
    return out, False


def _is_safe_diff_rel(rel: str) -> bool:
    """Rejects dotfiles, secret filenames, secret suffixes, and lockfiles from diff/context exfiltration."""
    norm = rel.strip().replace("\\", "/")
    if not norm or norm.startswith("/") or ".." in norm.split("/"):
        return False
    parts = [p for p in norm.split("/") if p]
    if any(p.startswith(".") or p in SKIP_DIRS for p in parts):
        return False
    name_l = parts[-1].lower()
    if name_l in SKIP_FILENAMES or name_l.endswith((".min.js", ".min.css") + SKIP_SECRET_SUFFIXES):
        return False
    return True


def _run_git_bounded(cmd: list[str], *, max_bytes: int, timeout_s: float = 15.0) -> tuple[int, bytes, str]:
    """Runs git and caps stdout strictly at `max_bytes` via streaming reads (zero OOM on huge diffs)."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    chunks: list[bytes] = []
    got = 0
    truncated = False
    deadline = time.monotonic() + timeout_s
    try:
        assert proc.stdout is not None
        while True:
            if time.monotonic() > deadline:
                proc.kill()
                proc.wait(timeout=2.0)
                raise subprocess.TimeoutExpired(cmd, timeout_s)
            buf = proc.stdout.read(min(65536, max(1, max_bytes - got + 1)))
            if not buf:
                break
            chunks.append(buf)
            got += len(buf)
            if got > max_bytes:
                truncated = True
                proc.kill()
                break
        _, err_b = proc.communicate(timeout=max(1.0, deadline - time.monotonic()))
        out_b = b"".join(chunks)[:max_bytes]
        rc = 0 if truncated else proc.returncode
        return rc, out_b, (err_b or b"").decode("utf-8", errors="ignore")
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except Exception:
            pass
        raise


def _filter_secret_diff_hunks(diff_text: str) -> tuple[str, int]:
    """Strips diff sections belonging to dotfiles, secret files, or lockfiles before remote transmission."""
    lines = _split_lines_lf(diff_text)
    out: list[str] = []
    keep_cur = True
    skipped = 0
    for ln in lines:
        if ln.startswith("diff --git "):
            # Format: `diff --git a/path b/path`
            m = re.match(r"^diff --git a/(.+?) b/(.+)$", ln)
            if m:
                a_rel, b_rel = m.group(1), m.group(2)
                keep_cur = _is_safe_diff_rel(a_rel) and _is_safe_diff_rel(b_rel)
            else:
                keep_cur = False
            if not keep_cur:
                skipped += 1
        if keep_cur:
            out.append(ln)
    return "\n".join(out).strip(), skipped


def _handle_diff(args: dict[str, Any], cfg: dict[str, Any]) -> tuple[str, bool]:
    """Single-Pass Cross-File Git Diff & Impact Spotlight (`git diff` + full touched files in ONE pass)."""
    root_s = str(args.get("root") or "").strip()
    ref_s = str(args.get("ref") or "").strip()
    query = str(args.get("query") or "").strip() or (
        "Find bugs, broken callers, unhandled edge cases, missing tests, security risks, and behavioral regressions caused by this diff."
    )
    try:
        root = _resolve_workspace_path(root_s, require_file=False) if root_s else _workspace_root()
        if not root.is_dir():
            return f"Directory not found: {root_s or root}", True
        include_files = parse_bool(args["include_files"]) if "include_files" in args and args["include_files"] is not None else True
        effort = _opt_effort(args, str(cfg["effort"]))
    except Exception as exc:
        return str(exc), True

    # Hardened git invocation: blocks untrusted `.git/config` fsmonitor/ext-diff/textconv RCE
    # and uses `--relative -- .` so subdir `root` scopes both diff and `--name-only` accurately!
    git_base = [
        "git",
        "-c", "core.fsmonitor=false",
        "-c", "core.pager=cat",
        "-c", "core.quotePath=false",
        "-c", "diff.external=",
        "-c", "diff.noprefix=false",
        "-c", "diff.mnemonicPrefix=false",
        "-C", str(root),
    ]
    diff_flags = ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "--relative", "--unified=3"]
    names_flags = ["diff", "--no-ext-diff", "--no-textconv", "--relative", "--name-only"]
    if ref_s:
        if ref_s.lower() in ("staged", "cached", "--staged", "--cached"):
            diff_cmd = [*git_base, *diff_flags, "--cached", "--", "."]
            names_cmd = [*git_base, *names_flags, "--cached", "--", "."]
        else:
            if ref_s.startswith("-") or not _GIT_REF_RE.fullmatch(ref_s):
                return f"Invalid git ref: {ref_s!r}", True
            diff_cmd = [*git_base, *diff_flags, ref_s, "--", "."]
            names_cmd = [*git_base, *names_flags, ref_s, "--", "."]
    else:
        diff_cmd = [*git_base, *diff_flags, "HEAD", "--", "."]
        names_cmd = [*git_base, *names_flags, "HEAD", "--", "."]

    t0 = time.monotonic()
    try:
        rc, diff_bytes, err_msg = _run_git_bounded(diff_cmd, max_bytes=MAX_DIFF_BYTES, timeout_s=15.0)
        unborn_fallback = False
        if rc != 0 and not ref_s:
            # Unborn repo (no HEAD commit yet): merge staged + unstaged diffs safely
            unborn_fallback = True
            rc1, b1, err1 = _run_git_bounded([*git_base, *diff_flags, "--cached", "--", "."], max_bytes=MAX_DIFF_BYTES // 2, timeout_s=15.0)
            rc2, b2, err2 = _run_git_bounded([*git_base, *diff_flags, "--", "."], max_bytes=MAX_DIFF_BYTES // 2, timeout_s=15.0)
            if rc1 != 0 and rc2 != 0:
                return f"git diff failed: {(err1 or err2).strip()[:300] or 'not a git repository'}", True
            diff_bytes = b"\n".join(x for x in (b1.strip(), b2.strip()) if x)
            rc = 0
        if rc != 0:
            return f"git diff failed: {err_msg.strip()[:300] or 'not a git repository'}", True

        raw_diff_text = diff_bytes.decode("utf-8", errors="ignore").strip()
        diff_text, skipped_secrets = _filter_secret_diff_hunks(raw_diff_text)
        if not diff_text:
            note = f" ({skipped_secrets} secret/dotfile diff section(s) excluded)" if skipped_secrets else ""
            return f"No searchable git diff changes found ({ref_s or 'HEAD'}){note}.", False

        if unborn_fallback:
            _, nb1, _ = _run_git_bounded([*git_base, *names_flags, "--cached", "--", "."], max_bytes=65536, timeout_s=10.0)
            _, nb2, _ = _run_git_bounded([*git_base, *names_flags, "--", "."], max_bytes=65536, timeout_s=10.0)
            changed_rels = [
                ln.strip()
                for ln in (nb1 + b"\n" + nb2).decode("utf-8", errors="ignore").splitlines()
                if ln.strip() and _is_safe_diff_rel(ln.strip())
            ]
        else:
            _, nb, _ = _run_git_bounded(names_cmd, max_bytes=65536, timeout_s=10.0)
            changed_rels = [
                ln.strip()
                for ln in nb.decode("utf-8", errors="ignore").splitlines()
                if ln.strip() and _is_safe_diff_rel(ln.strip())
            ]
    except subprocess.TimeoutExpired:
        return "git diff timed out.", True
    except OSError as exc:
        return f"git unavailable: {exc}", True

    # Keep `<git-diff>` + touched context files inside ONE single cross-file pack chunk (`<= 180k chars`)!
    diff_cap_chars = min(len(diff_text), MAX_CROSS_FILE_PACK_CHARS // 2 if include_files else MAX_CROSS_FILE_PACK_CHARS - 2000)
    if len(diff_text) > diff_cap_chars:
        cut = diff_text.rfind("\n", 0, diff_cap_chars)
        diff_text = diff_text[: cut if cut > diff_cap_chars // 2 else diff_cap_chars]
    diff_lines = _split_lines_lf(diff_text)
    pack_entries: list[dict[str, Any]] = [
        {
            "rel": f"<git-diff:{ref_s or 'HEAD'}>",
            "lines": diff_lines[:MAX_FIND_FILE_LINES],
            "is_pin": True,
            "s1_sc": 1.0,
            "was_capped": len(diff_lines) > MAX_FIND_FILE_LINES,
        }
    ]

    omitted_files: list[str] = []
    if include_files and changed_rels:
        rem_chars = max(0, MAX_CROSS_FILE_PACK_CHARS - len(diff_text) - 2500)
        for rel in sorted(dict.fromkeys(changed_rels))[:12]:
            try:
                p = _resolve_workspace_path(str(root / rel), require_file=True)
            except Exception:
                continue
            if not _is_eligible_repo_file(p, root.resolve(), ""):
                continue
            flines, was_capped = _read_repo_file_lines(p)
            if not flines:
                continue
            fchars = sum(len(x) + 1 for x in flines) + len(rel) + 48
            if fchars > rem_chars:
                omitted_files.append(rel)
                continue
            rem_chars -= fchars
            pack_entries.append(
                {
                    "rel": p.relative_to(root.resolve()).as_posix() if root.resolve() in p.parents else rel,
                    "lines": flines,
                    "is_pin": False,
                    "s1_sc": 0.85,
                    "was_capped": was_capped,
                }
            )

    timeout_s = max(30.0, float(cfg["timeout_ms"]) / 1000.0)
    deadline = t0 + max(150.0, min(240.0, timeout_s * 5.0))
    clean_q = redact_secret_text(query)[:1500]
    primary_probe = f"Review this git diff and surrounding files carefully:\n{clean_q}"
    deps_probe = (
        f"Identify broken callers, signature/schema mismatches, missing error handling, and impacted code paths for:\n{clean_q}"
    )

    ranked, tot_lines, tot_chars, _lat, tot_tin, tot_tc, errors, _to_n, n_passes = _score_cross_file_pack(
        pack_entries,
        primary_probe=primary_probe,
        deps_probe=deps_probe,
        cfg=cfg,
        effort=effort,
        sess_id=_active_session_id(),
        deadline=deadline,
        budget=0.18,
    )
    if not any(spans or peak > 0.0 for _, peak, _, _, spans, _ in ranked) and errors:
        return f"Sunbeam diff failed: {errors[0]}", True

    ranked.sort(key=lambda x: (not x[0], -x[1], x[3]))
    wall_ms = (time.monotonic() - t0) * 1000.0
    kv_note = f" · KV {tot_tc:,} tok" if tot_tc > 0 else ""
    omit_note = f" · {len(omitted_files)} large file(s) omitted from context pack" if omitted_files else ""
    out_lines = [
        f"[Sunbeam Diff · {ref_s or 'HEAD'} · {len(changed_rels)} changed file(s) · {len(pack_entries)} packed in {n_passes} pass(es){omit_note} "
        f"· {effort} · {wall_ms:.0f}ms{kv_note}]"
    ]
    kept_total = 0
    for rank_i, (is_pin, peak, _s1, rel, spans, was_capped) in enumerate(ranked[:8], 1):
        tag = " · diff" if is_pin else " · context file"
        range_tags = ", ".join(f"L{s}–L{e}" for s, e, _, _ in spans) or "no hits"
        out_lines.append(f"\n{rank_i}. `{rel}` [{range_tags} · peak={peak:.2f}{tag}]")
        for s_ln, e_ln, sp_peak, sp_lines in spans:
            if len(spans) > 1:
                out_lines.append(f"   --- L{s_ln}–L{e_ln} (peak={sp_peak:.2f}) ---")
            for lno, txt in sp_lines:
                kept_total += 1
                out_lines.append(f"   {lno}\u2192{txt[:180]}")

    out = "\n".join(out_lines)
    record_stat(
        {
            "ts": round(time.time(), 1),
            "event": "mcp_diff",
            "tool": "sunbeam_diff",
            "n_lines": tot_lines,
            "n_kept": kept_total,
            "compression_pct": round(100.0 * (1.0 - kept_total / max(1, tot_lines)), 1),
            "est_tokens_saved": max(0, (tot_chars - len(out)) // 4),
            "effort": effort,
            "latency_ms": round(wall_ms, 1),
            "tokens_in": tot_tin,
            "cached_tokens": tot_tc,
        }
    )
    return out, False


def _handle_recall(args: dict[str, Any], cfg: dict[str, Any]) -> tuple[str, bool]:
    """Infinite Lossless Working Memory: single-pass Sunbeam-1 recall across archived spills & compacted turns."""
    query = str(args.get("query") or "").strip()
    if not query:
        return "`query` is required.", True
    scope = str(args.get("scope") or "session").strip().lower()
    if scope not in ("session", "repo"):
        return "scope must be 'session' or 'repo'.", True
    try:
        max_chars = _opt_int(args, "max_chars", 240_000, 8_000, 400_000) or 240_000
        effort = _opt_effort(args, str(cfg["effort"]))
    except Exception as exc:
        return str(exc), True

    sess_id = _active_session_id()
    cwd = str(_workspace_root())
    pack_doc, sections, total_avail = load_memory_pack(sess_id, scope=scope, cwd=cwd, max_chars=max_chars)
    if not pack_doc or not sections:
        hint = " Pass `scope='repo'` to search recent sessions in this workspace." if scope == "session" else ""
        return (
            f"No archived tool spills or pre-compaction turns found for scope='{scope}'.{hint}"
        ), False

    pack_lines = _split_lines_lf(pack_doc)
    t0 = time.monotonic()
    timeout_s = max(45.0, min(120.0, float(cfg["timeout_ms"]) / 1000.0 * 2.5))
    clean_q = redact_secret_text(query)[:1500]
    try:
        res = call_sunbeam_fold(
            base_url=str(cfg["url"]),
            document=pack_doc,
            query=f"Recover the exact verbatim lines from archived session memory answering:\n{clean_q}",
            effort=effort,
            budget=0.18,
            session_id=sess_id,
            timeout_s=timeout_s,
            api_key=str(cfg.get("api_key") or ""),
            include_dependencies=True,
        )
    except Exception as exc:
        return request_error(exc), True

    wall_ms = (time.monotonic() - t0) * 1000.0
    lat_ms = float(res.get("latency_ms") or wall_ms)
    tc = int(res.get("cached_tokens") or 0)
    tin = int(res.get("tokens_in") or 0)
    tier = str(res.get("abstention_tier") or "hit")
    srv_n_kept = max(0, int(res.get("n_kept") or 0))
    kv_note = f" · KV {tc:,} tok" if tc > 0 else ""

    # Short-circuit misses cleanly so we NEVER flood context with 18% irrelevant memory dumps!
    if tier == "no_hits" or srv_n_kept == 0:
        out = (
            f"[Sunbeam Recall · {scope} · 0/{len(sections)} archived artifacts matched "
            f"({total_avail} total) · 0/{len(pack_lines)} lines · {effort} · {lat_ms:.0f}ms{kv_note}]\n"
            f"No matching lines found in archived memory for: {clean_q[:200]}"
        )
        return out, False

    # Use hunk_radius=0 globally so hits NEVER bleed across `=== MEMORY ... ===` boundaries;
    # apply ±2 hunk context strictly INSIDE each matched section's [b0, b1] bounds!
    k_mask = keep_mask_from_fold_response(
        pack_lines,
        res,
        0.18,
        dynamic_prob=True,
        hunk_radius=0,
        preserve_json_envelope=False,
    )

    out_parts: list[str] = []
    kept_total = 0
    matched_sections = 0
    if k_mask is not None:
        for sec in sections:
            b0 = sec["body_start_line"]
            b1 = sec["end_line"]
            raw_hits = [i for i in range(b0, b1 + 1) if i < len(k_mask) and k_mask[i]]
            if not raw_hits:
                continue
            matched_sections += 1
            sec_len = b1 - b0 + 1
            sec_mask = [False] * sec_len
            for gi in raw_hits:
                li = gi - b0
                for d in (-2, -1, 0, 1, 2):
                    nb = li + d
                    if 0 <= nb < sec_len:
                        sec_mask[nb] = True

            e = sec["entry"]
            hdr = pack_lines[sec["header_line"]]
            was_trimmed = bool(sec.get("trimmed"))
            raw_spill = str(e.get("spill_path") or "")
            # Only emit `Read(path, offset, limit)` pointers when untrimmed AND the file still exists!
            valid_spill = ""
            if not was_trimmed:
                if raw_spill and os.path.isfile(raw_spill):
                    valid_spill = raw_spill
                elif sec.get("blob_path") and os.path.isfile(str(sec["blob_path"])):
                    valid_spill = str(sec["blob_path"])
            sp_note = f"  (source: {valid_spill})" if valid_spill else ""
            out_parts.append(f"\n{hdr}{sp_note}")
            sec_lines = pack_lines[b0 : b1 + 1]
            rendered, shown, _ = render_masked_lines(
                sec_lines,
                sec_mask,
                spill_path=valid_spill,
                start_line=1,
                include_line_numbers=True,
                max_line_chars=PATHOLOGICAL_LINE_CAP,
            )
            kept_total += len(shown)
            out_parts.append(rendered)
    else:
        folded_doc = str(res.get("folded_document") or "").strip()
        if folded_doc:
            out_parts.append(folded_doc)
            kept_total = len(_split_lines_lf(folded_doc))
            matched_sections = len(sections)

    header = (
        f"[Sunbeam Recall · {scope} · {matched_sections}/{len(sections)} archived artifacts matched "
        f"({total_avail} total) · {kept_total}/{len(pack_lines)} lines · {effort} · {lat_ms:.0f}ms{kv_note}]"
    )
    if not out_parts:
        out = f"{header}\nNo matching lines found in archived memory for: {clean_q[:200]}"
    else:
        out = header + "\n" + "\n".join(out_parts)

    record_stat(
        {
            "ts": round(time.time(), 1),
            "event": "mcp_recall",
            "tool": "sunbeam_recall",
            "n_lines": len(pack_lines),
            "n_kept": kept_total,
            "compression_pct": round(100.0 * (1.0 - kept_total / max(1, len(pack_lines))), 1),
            "est_tokens_saved": max(0, (len(pack_doc) - len(out)) // 4),
            "effort": effort,
            "latency_ms": round(wall_ms, 1),
            "tokens_in": tin,
            "cached_tokens": tc,
        }
    )
    return out, False


def _handle_search_repo(args: dict[str, Any], cfg: dict[str, Any]) -> tuple[str, bool]:
    return _handle_find(args, cfg, tool_label="sunbeam_search_repo")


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
        k_mask = keep_mask_from_fold_response(lines, res, budget, dynamic_prob=True)
        if k_mask is not None:
            body, shown_l, _ = render_masked_lines(
                lines, k_mask, start_line=start_ln, include_line_numbers=True, max_line_chars=PATHOLOGICAL_LINE_CAP
            )
            n_kept = len(shown_l)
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
                    "Sunbeam attention-trained context tools: prefer `sunbeam_find` for cross-file semantic repo discovery "
                    "(packs candidate files in ONE Prefix-KV pass), `sunbeam_diff` for cross-file git diff & bug review, "
                    "`sunbeam_recall` to recover exact verbatim lines from earlier folded tool outputs or compacted turns, "
                    "`sunbeam_focus_file` / `sunbeam_ask_many` for large files (>150 lines), and `sunbeam_focus_log` for "
                    "huge build/test logs. After locating exact line ranges, use narrow `Read(path, offset, limit)` "
                    "(which bypasses folding) before editing. Always fail open to native Read/Grep/Glob if offline."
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
            "sunbeam_find": _handle_find,
            "sunbeam_diff": _handle_diff,
            "sunbeam_recall": _handle_recall,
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
