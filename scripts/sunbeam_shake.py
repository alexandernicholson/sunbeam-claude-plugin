#!/usr/bin/env python3
"""
Sunbeam Transcript Shake, Pre-Resume Shrinking & Instant Sunbeam Compact (pure Python 3 stdlib).

Supports two complementary, recall-first context reduction engines for Claude Code 2.1.x JSONL sessions:
  - Mode A (`shake_session`): Surgically folds bulky historical `tool_result` blocks in the active
    `parentUuid` chain using hindsight queries, while keeping the most recent `K` turns, all human
    prompts, all assistant messages (including cryptographic `thinking` signatures), and all `Edit`/
    `Write` diffs 100% verbatim. Supports `estimate`, `fork` (never mutates live session), and
    `in_place` (used only after verified `SessionEnd` PID exit with `flock` + TOCTOU guard
    + `.jsonl.gz` undo backup outside `~/.claude/projects/`).
  - Mode B (`compact_session`): Instant 1–3s Sunbeam Compaction — distills verbatim high-signal
    evidence & modified files from the active transcript via Sunbeam `/v1/fold`, preserves recent
    complete turns verbatim, and writes a native Claude Code `compact_boundary` + `isCompactSummary`
    fork (`<new-uuid>.jsonl`) ready for immediate `claude --resume <new-uuid>`.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import fcntl
import gzip
import hashlib
import json
import math
import os
import re
import stat
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from sunbeam_client import (  # noqa: E402
    BACKUP_DIR,
    LOCK_DIR,
    STATE_DIR,
    call_sunbeam_fold,
    call_sunbeam_spotlight,
    cwd_hash,
    ensure_secure_dir,
    is_already_folded,
    is_bash_file_view,
    load_cwd_session,
    read_secure,
    record_stat,
    redact_secret_text,
    render_low_conf_preview,
    request_error,
    safe_input_summary,
    sanitize_url_for_query,
    session_hash,
    split_lines_lf,
    strip_control,
    write_secure,
)
from sunbeam_config import load_effective_config  # noqa: E402
from sunbeam_memory import link_parent_session, record_memory_artifact  # noqa: E402

CLAUDE_PROJECTS_DIR = Path.home() / ".claude" / "projects"

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_ELIGIBLE_SHAKE_TOOLS = frozenset({"Read", "Bash", "Grep", "WebFetch"})
_TRUE_EXIT_REASONS = frozenset({"prompt_input_exit", "logout", "sigint", "sigterm", "eof"})
_MAX_BACKUP_COUNT = 10
_MAX_TRANSCRIPT_BYTES = 256 * 1024 * 1024
_DEFAULT_FOLD_CACHE_DIR = STATE_DIR / "fold_cache"
_FOLD_CACHE_DIR = _DEFAULT_FOLD_CACHE_DIR
_FOLD_CACHE_TTL_SECS = 900.0
_FOLD_CACHE_MAX_ENTRIES = 64


def _fold_cache_key(
    doc: str,
    query: str,
    budget: float,
    effort: str,
    per_chunk_cap: int,
    *,
    endpoint_url: str = "",
    api_key: str = "",
) -> str:
    h = hashlib.sha256()
    key_tag = hashlib.sha256(api_key.encode("utf-8", errors="ignore")).hexdigest()[:16] if api_key else ""
    fields = (
        endpoint_url,
        key_tag,
        effort,
        f"{budget:.4f}",
        str(per_chunk_cap),
        query,
        doc,
    )
    for f in fields:
        b = f.encode("utf-8", errors="ignore")
        h.update(f"{len(b)}:".encode("ascii"))
        h.update(b)
    return h.hexdigest()[:32]


def _effective_fold_cache_dir() -> Path:
    return _FOLD_CACHE_DIR if _FOLD_CACHE_DIR != _DEFAULT_FOLD_CACHE_DIR else (STATE_DIR / "fold_cache")


def _fold_cache_get(key: str) -> str | None:
    raw = read_secure(_effective_fold_cache_dir() / f"{key}.txt", max_bytes=256 * 1024, max_age_s=_FOLD_CACHE_TTL_SECS)
    return raw if raw else None


def _fold_cache_put(key: str, text: str) -> None:
    cache_dir = _effective_fold_cache_dir()
    if not text or not ensure_secure_dir(cache_dir):
        return
    write_secure(cache_dir / f"{key}.txt", text)
    now = time.time()
    live: list[tuple[float, Path]] = []
    try:
        for p in cache_dir.iterdir():
            if p.suffix != ".txt":
                continue
            try:
                st = os.lstat(p)
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    continue
                if (now - st.st_mtime) > _FOLD_CACHE_TTL_SECS:
                    p.unlink(missing_ok=True)
                else:
                    live.append((st.st_mtime, p))
            except OSError:
                continue
        if len(live) > _FOLD_CACHE_MAX_ENTRIES:
            live.sort(key=lambda pair: pair[0], reverse=True)
            for _, old in live[_FOLD_CACHE_MAX_ENTRIES:]:
                try:
                    old.unlink(missing_ok=True)
                except OSError:
                    pass
    except OSError:
        pass


def _is_valid_uuid(s: str) -> bool:
    return bool(_UUID_RE.fullmatch((s or "").strip()))


def _encode_claude_cwd(cwd: str) -> str:
    try:
        norm = os.path.realpath(cwd)
    except OSError:
        norm = cwd
    return re.sub(r"[^A-Za-z0-9]", "-", norm)


def _validate_transcript_path(path: Path) -> Path:
    if "\x00" in str(path):
        raise ValueError("Invalid transcript path.")
    if path.suffix != ".jsonl":
        raise ValueError("Transcript path must end with .jsonl.")
    proj_root = CLAUDE_PROJECTS_DIR.resolve()
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise FileNotFoundError(f"Transcript not found: {path.name}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError("Transcript must be a regular non-symlink file.")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise ValueError("Transcript is not owned by the current user.")

    resolved = path.resolve()
    if proj_root not in resolved.parents:
        raise ValueError("Transcript path must reside inside Claude Code's projects directory.")
    if any(part.lower() == "subagents" for part in resolved.relative_to(proj_root).parts):
        raise ValueError("Refusing to shake a subagent sidechain transcript.")
    # Standard Claude Code layout is `<CLAUDE_PROJECTS_DIR>/<encoded-project>/<session-uuid>.jsonl`
    if resolved.parent.parent != proj_root:
        raise ValueError("Transcript path must be a direct session file inside a Claude project directory.")
    return resolved


def _read_bytes_and_identity_nofollow(
    path: Path, max_bytes: int = _MAX_TRANSCRIPT_BYTES
) -> tuple[bytes, tuple[int, int, int, int, str]]:
    """Reads bytes AND computes file identity from the exact same `O_NOFOLLOW` fd (zero TOCTOU)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("Transcript is not a regular file.")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise ValueError("Transcript is not owned by the current user.")
        if st.st_size > max_bytes:
            raise ValueError("Transcript exceeds safety size limit.")
        with os.fdopen(fd, "rb") as f:
            fd = -1
            data = f.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("Transcript exceeds safety size limit.")
        tail = data[-4096:] if len(data) > 4096 else data
        ident = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, hashlib.sha256(tail).hexdigest())
        return data, ident
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _read_bytes_nofollow(path: Path, max_bytes: int = _MAX_TRANSCRIPT_BYTES) -> bytes:
    data, _ = _read_bytes_and_identity_nofollow(path, max_bytes=max_bytes)
    return data


def resolve_transcript_path(session_or_path: str = "", cwd: str = "") -> Path:
    """Safely locates a Claude Code session JSONL by UUID, explicit path, or active cwd (never crosses projects)."""
    arg = (session_or_path or "").strip()
    if arg:
        if _is_valid_uuid(arg):
            matches = [
                p
                for p in CLAUDE_PROJECTS_DIR.glob(f"*/{arg}.jsonl")
                if not p.is_symlink() and not any(part.lower() == "subagents" for part in p.parts)
            ]
            if not matches:
                raise FileNotFoundError(f"No Claude Code session found for ID {arg}")
            matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            return _validate_transcript_path(matches[0])
        return _validate_transcript_path(Path(arg).expanduser())

    use_cwd = cwd or os.getcwd()
    state = load_cwd_session(use_cwd, max_age_s=86400.0)
    if state:
        tp = str(state.get("transcript_path") or "").strip()
        if tp:
            p = Path(tp)
            if p.is_file() and not p.is_symlink():
                try:
                    return _validate_transcript_path(p)
                except ValueError:
                    pass
        sid = str(state.get("session_id") or "").strip()
        if _is_valid_uuid(sid):
            try:
                return resolve_transcript_path(sid, use_cwd)
            except FileNotFoundError:
                pass

    proj_dir = CLAUDE_PROJECTS_DIR / _encode_claude_cwd(use_cwd)
    if proj_dir.is_dir() and not proj_dir.is_symlink():
        cands = [p for p in proj_dir.glob("*.jsonl") if p.is_file() and not p.is_symlink()]
        if cands:
            cands.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            return _validate_transcript_path(cands[0])

    raise FileNotFoundError(
        "No Claude Code session found for this directory. Pass an explicit <session-uuid>."
    )


def _file_identity(path: Path) -> tuple[int, int, int, int, str]:
    """Snapshot `(st_dev, st_ino, st_size, st_mtime_ns, tail_sha256)` via `O_NOFOLLOW` for TOCTOU protection."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("Transcript is not a regular file.")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise ValueError("Transcript is not owned by the current user.")
        with os.fdopen(fd, "rb") as f:
            fd = -1
            if st.st_size > 4096:
                f.seek(st.st_size - 4096)
            tail = f.read(4096)
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, hashlib.sha256(tail).hexdigest())
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _acquire_session_lock(session_id: str) -> int | None:
    if not ensure_secure_dir(LOCK_DIR):
        return None
    lock_path = LOCK_DIR / f"{session_hash(session_id)}.lock"
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(lock_path), flags, 0o600)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
            os.close(fd)
            return None
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        os.close(fd)
        return None


def _release_session_lock(fd: int | None) -> None:
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def _parse_jsonl_bytes_strict(raw_bytes: bytes) -> tuple[list[str], list[dict[str, Any]]]:
    raw_text = raw_bytes.decode("utf-8")
    raw_lines = [ln for ln in raw_text.splitlines() if ln.strip()]
    rows: list[dict[str, Any]] = []
    for idx, ln in enumerate(raw_lines):
        obj = json.loads(ln)
        if not isinstance(obj, dict):
            raise ValueError(f"Line {idx + 1} is not a JSON object.")
        rows.append(obj)
    return raw_lines, rows


def _parse_jsonl_strict(path: Path) -> tuple[list[str], list[dict[str, Any]]]:
    """Reads via `O_NOFOLLOW` and parses every non-empty line; aborts if any line is malformed/truncated."""
    return _parse_jsonl_bytes_strict(_read_bytes_nofollow(path))


def _extract_active_chain(rows: list[dict[str, Any]]) -> tuple[list[int], int | None]:
    """
    Resolves the active `parentUuid` chain from the active leaf back to the latest `compact_boundary`
    (or root). Handles stale `last-prompt.leafUuid` safely by checking whether newer non-sidechain
    nodes exist after `last-prompt` or descend from `leafUuid`.
    """
    by_uuid: dict[str, int] = {}
    children_of: dict[str, list[str]] = {}
    leaf_uuid: str | None = None
    leaf_prompt_idx = -1
    last_node_uuid: str | None = None
    last_node_idx = -1

    for i, r in enumerate(rows):
        u = r.get("uuid")
        if isinstance(u, str) and u:
            by_uuid[u] = i
            if r.get("type") in ("user", "assistant", "system", "attachment") and not r.get("isSidechain"):
                last_node_uuid = u
                last_node_idx = i
                pu = r.get("parentUuid")
                if isinstance(pu, str) and pu:
                    children_of.setdefault(pu, []).append(u)
        if r.get("type") == "last-prompt" and isinstance(r.get("leafUuid"), str) and r["leafUuid"]:
            leaf_uuid = r["leafUuid"]
            leaf_prompt_idx = i

    use_leaf = (
        leaf_uuid is not None
        and leaf_uuid in by_uuid
        and not rows[by_uuid[leaf_uuid]].get("isSidechain")
        and leaf_prompt_idx >= last_node_idx
        and not children_of.get(leaf_uuid)
    )
    cur = leaf_uuid if use_leaf else last_node_uuid
    if not cur:
        return [], None

    chain: list[int] = []
    visited: set[str] = set()
    boundary_idx: int | None = None
    while cur and cur in by_uuid and cur not in visited:
        visited.add(cur)
        idx = by_uuid[cur]
        row = rows[idx]
        chain.append(idx)
        if row.get("type") == "system" and row.get("subtype") == "compact_boundary":
            boundary_idx = idx
            break
        pu = row.get("parentUuid")
        cur = pu if isinstance(pu, str) and pu else None

    chain.reverse()
    return chain, boundary_idx


def _extract_usage_tokens(rows: list[dict[str, Any]], active_chain: list[int] | None = None) -> int:
    """
    Returns the latest non-sidechain assistant `message.usage` total tokens.
    When `active_chain` is provided, scans ONLY rows in `active_chain` first so trailing
    side-branch/sub-agent rows never mask the real active context window!
    """
    def _row_usage(r: dict[str, Any]) -> int:
        if r.get("isSidechain"):
            return 0
        msg = r.get("message") if isinstance(r.get("message"), dict) else None
        if not msg:
            return 0
        u = msg.get("usage")
        if isinstance(u, dict):
            try:
                tot = (
                    int(u.get("input_tokens") or 0)
                    + int(u.get("cache_creation_input_tokens") or 0)
                    + int(u.get("cache_read_input_tokens") or 0)
                    + int(u.get("output_tokens") or 0)
                )
            except (TypeError, ValueError):
                return 0
            if tot > 0:
                return tot
        return 0

    if active_chain:
        for r_idx in reversed(active_chain):
            tot = _row_usage(rows[r_idx])
            if tot > 0:
                return tot
    for r in reversed(rows):
        tot = _row_usage(r)
        if tot > 0:
            return tot
    return 0


def _estimate_row_message_chars(row: dict[str, Any]) -> int:
    """
    Estimates actual LLM-visible characters in `row["message"]["content"]` ONLY.
    Excludes duplicate on-disk `toolUseResult` blobs, `thinking` signatures, and JSON envelope keys
    so post-compact token estimates are accurate rather than 2–10x inflated.
    """
    msg = row.get("message")
    if not isinstance(msg, dict):
        return 0
    c = msg.get("content")
    if isinstance(c, str):
        return len(c)
    if not isinstance(c, list):
        return 0
    total = 0
    for blk in c:
        if not isinstance(blk, dict):
            continue
        bt = blk.get("type")
        if bt == "text" and isinstance(blk.get("text"), str):
            total += len(blk["text"])
        elif bt == "thinking" and isinstance(blk.get("thinking"), str):
            total += len(blk["thinking"])
        elif bt == "tool_use":
            total += len(str(blk.get("name") or "")) + len(json.dumps(blk.get("input") or {}, ensure_ascii=False))
        elif bt == "tool_result":
            tc = blk.get("content")
            if isinstance(tc, str):
                total += len(tc)
            elif isinstance(tc, list):
                for sub in tc:
                    if isinstance(sub, dict) and sub.get("type") == "text" and isinstance(sub.get("text"), str):
                        total += len(sub["text"])
                    elif isinstance(sub, dict) and sub.get("type") == "image":
                        total += 4000  # ~1k tokens visual budget instead of raw base64 length
    return total


def _fmt_tok_short(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.0f}k" if n >= 10_000 else f"{n / 1_000:.1f}k"
    return str(max(0, int(n)))


def _write_session_badge(
    new_sid: str,
    *,
    kind: str,
    saved_tokens: int,
    pre_tokens: int = 0,
    post_tokens: int = 0,
) -> None:
    """Stores a temporary visual-only savings badge for the newly resumed fork's statusLine (zero model context!)."""
    if not new_sid or saved_tokens <= 0:
        return
    pct = (100.0 * saved_tokens / pre_tokens) if pre_tokens > 0 else 0.0
    payload = {
        "kind": kind,
        "pre_tokens": int(pre_tokens),
        "post_tokens": int(post_tokens),
        "saved_tokens": int(saved_tokens),
        "pct": round(pct, 1),
        "ts": round(time.time(), 1),
    }
    write_secure(STATE_DIR / f"session_badge_{session_hash(new_sid)}.json", json.dumps(payload))


def _is_human_prompt_row(row: dict[str, Any]) -> str | None:
    """Returns cleaned human prompt text if `row` is a real human turn (not meta/tool_result/summary)."""
    if row.get("type") != "user" or row.get("isMeta") or row.get("isCompactSummary") or row.get("isSidechain"):
        return None
    msg = row.get("message")
    if not isinstance(msg, dict):
        return None
    c = msg.get("content")
    if isinstance(c, str):
        s = c.strip()
        if not s or s.startswith(("<system-reminder>", "<local-command-", "<command-name>")):
            return None
        return s
    if isinstance(c, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
            return None
        parts = [
            str(b.get("text") or "").strip()
            for b in c
            if isinstance(b, dict) and b.get("type") == "text"
        ]
        joined = "\n".join(p for p in parts if p and not p.startswith(("<system-reminder>", "<local-command-")))
        return joined or None
    return None


def _assistant_text(row: dict[str, Any]) -> str:
    if row.get("type") != "assistant":
        return ""
    msg = row.get("message")
    if not isinstance(msg, dict):
        return ""
    c = msg.get("content")
    if isinstance(c, str):
        return c.strip()
    if isinstance(c, list):
        parts = [
            str(b.get("text") or "").strip()
            for b in c
            if isinstance(b, dict) and b.get("type") == "text"
        ]
        return "\n".join(p for p in parts if p)
    return ""


def _tool_input_summary(tool_name: str, tool_input: dict[str, Any]) -> str:
    parts = [f"Tool: {tool_name}"]
    if tool_name == "Bash":
        desc = redact_secret_text(str(tool_input.get("description") or "").strip())
        cmd_raw = str(tool_input.get("command") or "").strip()
        cmd = redact_secret_text(cmd_raw)
        if desc:
            parts.append(f"Command purpose: {desc[:250]}")
        if cmd:
            parts.append(f"Command: {cmd[:300]}")
        if is_bash_file_view(cmd_raw):
            parts.append("Find the core definitions, build targets, configuration, entrypoints, and logic in this file.")
    elif tool_name == "Read":
        fp = str(tool_input.get("file_path") or "").strip()
        if fp:
            parts.append(f"File: {fp}")
        parts.append("Find the core definitions, build targets, configuration, entrypoints, and logic in this file.")
    elif tool_name == "Grep":
        pat = redact_secret_text(str(tool_input.get("pattern") or "").strip())
        path = str(tool_input.get("path") or "").strip()
        if pat:
            parts.append(f"Search pattern: {pat[:200]}")
        if path:
            parts.append(f"Path: {path[:200]}")
    elif tool_name == "WebFetch":
        url = sanitize_url_for_query(str(tool_input.get("url") or ""))
        pr = redact_secret_text(str(tool_input.get("prompt") or "").strip())
        if url:
            parts.append(f"URL: {url}")
        if pr:
            parts.append(f"Focus: {pr[:300]}")
    else:
        summary = safe_input_summary(tool_input)
        if summary:
            parts.append("Args: " + summary)
    return "\n".join(parts)


def _is_tool_eligible_for_shake(tool_name: str) -> bool:
    if not tool_name:
        return False
    if tool_name.startswith(("mcp__sunbeam__", "mcp__plugin_sunbeam_")):
        return False
    return tool_name in _ELIGIBLE_SHAKE_TOOLS or tool_name.startswith("mcp__")


def _extract_text_segments(content: Any) -> tuple[bool, list[tuple[int | None, str]]]:
    """
    Returns `(is_eligible_text_only, [(block_index_or_None, text), ...])`.
    Rejects any `tool_result` containing `image`, `document`, or `tool_reference` blocks.
    """
    if isinstance(content, str):
        return True, [(None, content)]
    if isinstance(content, list):
        segs: list[tuple[int | None, str]] = []
        for idx, blk in enumerate(content):
            if not isinstance(blk, dict):
                return False, []
            btype = blk.get("type")
            if btype in ("image", "document", "tool_reference"):
                return False, []
            if btype == "text" and isinstance(blk.get("text"), str):
                segs.append((idx, blk["text"]))
        return bool(segs), segs
    return False, []


def _is_narrow_read(tool_name: str, tool_input: dict[str, Any], min_lines: int) -> bool:
    if tool_name != "Read":
        return False
    req_limit = tool_input.get("limit")
    req_offset = tool_input.get("offset")
    is_int_limit = isinstance(req_limit, int) and not isinstance(req_limit, bool) and req_limit > 0
    is_int_offset = isinstance(req_offset, int) and not isinstance(req_offset, bool) and req_offset > 0
    return (is_int_offset and (not is_int_limit or req_limit <= 300)) or (
        is_int_limit and req_limit <= max(min_lines, 150)
    )


_MUTATING_FILE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})


def _canon_file_path(raw: str, cwd: str = "") -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if cwd and not os.path.isabs(s):
        s = os.path.join(cwd, s)
    try:
        return os.path.normpath(s)
    except Exception:
        return s


def _read_line_range(tool_input: dict[str, Any]) -> tuple[int, int | None]:
    """Returns `(start_line, end_line_or_None)` for a `Read` tool_use (None = unbounded)."""
    off = tool_input.get("offset")
    lim = tool_input.get("limit")
    start = off if (isinstance(off, int) and not isinstance(off, bool) and off > 0) else 1
    if isinstance(lim, int) and not isinstance(lim, bool) and lim > 0:
        return start, start + lim - 1
    return start, None


def _find_superseded_read_ids(
    rows: list[dict[str, Any]],
    active_chain: list[int],
) -> dict[str, str]:
    """
    Deterministic `supersedeReads`: identifies historical `Read` tool_use IDs whose contents are
    provably stale because a later *confirmed successful* `Edit`/`Write`/`MultiEdit`/`NotebookEdit`
    modified the same file OR a later *confirmed successful, unfolded* `Read` covered the earlier
    range of the same file. Never lets interrupted/errored tool calls or PDF `pages` reads supersede.
    """
    # tid -> (is_folded, actual_line_count) ONLY for confirmed non-error tool_results!
    ok_results: dict[str, tuple[bool, int]] = {}
    for r_idx in active_chain:
        r = rows[r_idx]
        if r.get("type") != "user" or r.get("isSidechain"):
            continue
        msg = r.get("message")
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
            continue
        for blk in msg["content"]:
            if not isinstance(blk, dict) or blk.get("type") != "tool_result":
                continue
            tid = str(blk.get("tool_use_id") or "")
            if not tid or blk.get("is_error"):
                continue
            ok_t, segs = _extract_text_segments(blk.get("content"))
            txt = "\n".join(s for _, s in segs) if ok_t else ""
            ok_results[tid] = (is_already_folded(txt), len(txt.splitlines()))

    # canon_path -> list of (tid, start_line, end_line_or_None)
    live_reads: dict[str, list[tuple[str, int, int | None]]] = {}
    superseded: dict[str, str] = {}

    for r_idx in active_chain:
        r = rows[r_idx]
        if r.get("type") != "assistant" or r.get("isSidechain"):
            continue
        row_cwd = str(r.get("cwd") or "")
        msg = r.get("message")
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
            continue
        for blk in msg["content"]:
            if not isinstance(blk, dict) or blk.get("type") != "tool_use":
                continue
            tid = str(blk.get("id") or "")
            tname = str(blk.get("name") or "")
            if not tid or tid not in ok_results:
                continue
            tin = blk.get("input") if isinstance(blk.get("input"), dict) else {}
            if tname in _MUTATING_FILE_TOOLS:
                fp = _canon_file_path(str(tin.get("file_path") or tin.get("notebook_path") or ""), cwd=row_cwd)
                if fp and fp in live_reads:
                    for old_tid, _, _ in live_reads[fp]:
                        superseded[old_tid] = "edited later"
                    live_reads[fp] = []
            elif tname == "Read":
                if tin.get("pages"):
                    continue  # PDF page ranges are independent of line ranges
                fp = _canon_file_path(str(tin.get("file_path") or ""), cwd=row_cwd)
                if not fp:
                    continue
                s_ln, e_ln = _read_line_range(tin)
                later_folded, later_n_lines = ok_results[tid]
                actual_e = e_ln if e_ln is not None else (s_ln + max(1, later_n_lines) - 1)
                prev_list = live_reads.get(fp)
                if prev_list and not later_folded:
                    still_live: list[tuple[str, int, int | None]] = []
                    for old_tid, o_s, o_e in prev_list:
                        old_actual_e = o_e if o_e is not None else (o_s + max(1, ok_results.get(old_tid, (False, 1))[1]) - 1)
                        if s_ln <= o_s and actual_e >= old_actual_e:
                            superseded[old_tid] = "re-read later"
                        else:
                            still_live.append((old_tid, o_s, o_e))
                    live_reads[fp] = still_live
                live_reads.setdefault(fp, []).append((tid, s_ln, e_ln))
    return superseded


def _collect_shake_candidates(
    rows: list[dict[str, Any]],
    active_chain: list[int],
    *,
    keep_recent_turns: int,
    min_lines: int,
    min_chars: int,
    override_query: str = "",
) -> tuple[list[dict[str, Any]], str]:
    """Identifies all eligible historical `tool_result` segments in `active_chain` with hindsight queries."""
    superseded_ids = _find_superseded_read_ids(rows, active_chain)
    tool_uses: dict[str, tuple[str, dict[str, Any], int]] = {}
    human_turn_positions: list[tuple[int, str]] = []
    for pos, r_idx in enumerate(active_chain):
        r = rows[r_idx]
        hp = _is_human_prompt_row(r)
        if hp:
            human_turn_positions.append((pos, hp))
        if r.get("type") == "assistant" and isinstance(r.get("message"), dict):
            c = r["message"].get("content")
            if isinstance(c, list):
                for blk in c:
                    if isinstance(blk, dict) and blk.get("type") == "tool_use":
                        tid = str(blk.get("id") or "")
                        tname = str(blk.get("name") or "")
                        tinput = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                        if tid:
                            tool_uses[tid] = (tname, tinput, pos)

    active_goal = override_query.strip() or (human_turn_positions[-1][1] if human_turn_positions else "")

    # Strictly respect `keep_recent_turns`: never fold inside turns the user asked to preserve!
    if keep_recent_turns <= 0:
        cutoff_pos = len(active_chain)
    elif len(human_turn_positions) > keep_recent_turns:
        cutoff_pos = human_turn_positions[-keep_recent_turns][0]
    else:
        cutoff_pos = 0

    turn_idx_for_pos: list[int] = []
    cur_turn = -1
    ht_idx = 0
    for pos in range(len(active_chain)):
        while ht_idx < len(human_turn_positions) and human_turn_positions[ht_idx][0] <= pos:
            cur_turn = ht_idx
            ht_idx += 1
        turn_idx_for_pos.append(cur_turn)

    total_turns = len(human_turn_positions)
    candidates: list[dict[str, Any]] = []

    for pos in range(cutoff_pos):
        r_idx = active_chain[pos]
        r = rows[r_idx]
        if r.get("type") != "user" or r.get("isMeta") or r.get("isSidechain") or r.get("isCompactSummary"):
            continue
        msg = r.get("message")
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
            continue

        prev_asst = ""
        for back in range(pos - 1, max(-1, pos - 6), -1):
            t = _assistant_text(rows[active_chain[back]])
            if t:
                prev_asst = t[-350:]
                break
        next_asst = ""
        for fwd in range(pos + 1, min(len(active_chain), pos + 6)):
            t = _assistant_text(rows[active_chain[fwd]])
            if t:
                next_asst = t[:450]
                break

        t_idx = turn_idx_for_pos[pos]
        turn_prompt = human_turn_positions[t_idx][1] if 0 <= t_idx < total_turns else ""
        turns_ago = (total_turns - 1 - t_idx) if 0 <= t_idx < total_turns else 99

        for blk_idx, blk in enumerate(msg["content"]):
            if not isinstance(blk, dict) or blk.get("type") != "tool_result":
                continue
            tid = str(blk.get("tool_use_id") or "")
            tu = tool_uses.get(tid)
            if not tu:
                continue
            tool_name, tool_input, _ = tu
            if not _is_tool_eligible_for_shake(tool_name):
                continue
            is_error = bool(blk.get("is_error"))
            ok_text, segs = _extract_text_segments(blk.get("content"))
            if not ok_text:
                continue

            sup_reason = superseded_ids.get(tid, "") if (tool_name == "Read" and not is_error) else ""
            if not sup_reason and _is_narrow_read(tool_name, tool_input, min_lines) and turns_ago < keep_recent_turns + 2:
                continue

            for sub_idx, raw_text in segs:
                if is_already_folded(raw_text):
                    continue
                n_lines = len(raw_text.splitlines())
                n_chars = len(raw_text)
                if sup_reason:
                    if n_chars < 600:
                        continue
                else:
                    if is_error and n_lines < max(120, min_lines * 2) and n_chars < max(6000, min_chars * 2):
                        continue
                    if n_lines < min_lines and n_chars < min_chars:
                        continue

                q_parts: list[str] = []
                if active_goal:
                    q_parts.append(f"Current task: {redact_secret_text(active_goal)[:600]}")
                if turn_prompt and turn_prompt != active_goal:
                    q_parts.append(f"Original request: {redact_secret_text(turn_prompt)[:400]}")
                q_parts.append(_tool_input_summary(tool_name, tool_input))
                if prev_asst:
                    q_parts.append(f"Intent: {redact_secret_text(prev_asst)}")
                if next_asst:
                    q_parts.append(f"Follow-up findings: {redact_secret_text(next_asst)}")
                if is_error:
                    q_parts.append("Preserve every error message, exit code, failing assertion, file/line, and stack trace.")
                query = "\n".join(q_parts)[:2400]

                is_file_view = (
                    tool_name in ("Read", "WebFetch")
                    or tool_name.startswith("mcp__")
                    or (tool_name == "Bash" and is_bash_file_view(str(tool_input.get("command") or "")))
                )
                candidates.append(
                    {
                        "row_idx": r_idx,
                        "blk_idx": blk_idx,
                        "sub_idx": sub_idx,
                        "tool_name": tool_name,
                        "file_path": str(tool_input.get("file_path") or ""),
                        "superseded_reason": sup_reason,
                        "is_error": is_error,
                        "is_file_view": is_file_view,
                        "raw_text": raw_text,
                        "n_lines": n_lines,
                        "n_chars": n_chars,
                        "query": query,
                    }
                )
    return candidates, active_goal


def _save_backup(src_path: Path, session_id: str, orig_bytes: bytes, meta: dict[str, Any]) -> Path | None:
    sdir = BACKUP_DIR / session_hash(session_id)
    if not ensure_secure_dir(sdir):
        return None
    ts_ns = time.time_ns()
    ts = int(ts_ns // 1_000_000_000)
    gz_path = sdir / f"{ts_ns}.jsonl.gz"
    tmp_gz: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(dir=str(sdir), prefix=".bak-", suffix=".gz")
        tmp_gz = Path(tmp_name)
        os.chmod(tmp_gz, 0o600)
        with os.fdopen(fd, "wb") as raw_f:
            with gzip.GzipFile(fileobj=raw_f, mode="wb", compresslevel=5) as gz:
                gz.write(orig_bytes)
        os.replace(tmp_gz, gz_path)
    except OSError:
        if tmp_gz is not None:
            try:
                tmp_gz.unlink(missing_ok=True)
            except OSError:
                pass
        return None

    manifest = {
        "session_id": session_id,
        "original_path": str(src_path),
        "backup_file": gz_path.name,
        "sha256_orig": hashlib.sha256(orig_bytes).hexdigest(),
        "bytes_before": len(orig_bytes),
        "ts": ts,
        **meta,
    }
    if not write_secure(sdir / "manifest.json", json.dumps(manifest, indent=2) + "\n"):
        try:
            gz_path.unlink(missing_ok=True)
        except OSError:
            pass
        return None

    try:
        gzs = sorted(
            [p for p in sdir.glob("*.jsonl.gz") if not p.is_symlink()],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in gzs[2:]:
            old.unlink(missing_ok=True)
        all_dirs = sorted(
            [d for d in BACKUP_DIR.iterdir() if not d.is_symlink() and d.is_dir()],
            key=lambda d: d.stat().st_mtime,
            reverse=True,
        )
        for old_d in all_dirs[_MAX_BACKUP_COUNT:]:
            for f in old_d.iterdir():
                if not f.is_symlink():
                    f.unlink(missing_ok=True)
            old_d.rmdir()
    except OSError:
        pass
    return gz_path


def _mirror_tool_use_result(row: dict[str, Any], raw_text: str, folded_text: str, tool_name: str) -> None:
    """Mirrors folded text into `user.toolUseResult` ONLY on exact equality for Read/Bash/Grep/WebFetch."""
    tur = row.get("toolUseResult")
    if isinstance(tur, str):
        if tur == raw_text:
            row["toolUseResult"] = folded_text
        return
    if not isinstance(tur, dict):
        return
    if tool_name == "Bash":
        for field in ("stdout", "stderr", "content"):
            if tur.get(field) == raw_text:
                tur[field] = folded_text
    elif tool_name == "Read":
        fobj = tur.get("file")
        if isinstance(fobj, dict) and fobj.get("content") == raw_text:
            fobj["content"] = folded_text
            if isinstance(fobj.get("numLines"), int):
                fobj["numLines"] = len(folded_text.splitlines())
        elif tur.get("content") == raw_text:
            tur["content"] = folded_text
    elif tool_name == "Grep":
        if tur.get("content") == raw_text:
            tur["content"] = folded_text
            if isinstance(tur.get("numLines"), int):
                tur["numLines"] = len(folded_text.splitlines())
    elif tool_name == "WebFetch":
        if tur.get("result") == raw_text:
            tur["result"] = folded_text
            if isinstance(tur.get("bytes"), int):
                tur["bytes"] = len(folded_text.encode("utf-8"))


def _fsync_dir(dir_path: Path) -> None:
    try:
        dfd = os.open(str(dir_path), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def _write_jsonl_atomic(target: Path, lines: list[str]) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".sunbeam-tmp-", suffix=".jsonl")
    tmp = Path(tmp_name)
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
        _fsync_dir(target.parent)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def shake_session(
    transcript_path: Path,
    *,
    mode: str = "estimate",
    keep_recent_turns: int | None = None,
    budget: float | None = None,
    query: str = "",
    timeout_total_s: float = 60.0,
) -> dict[str, Any]:
    """
    Mode A Tool-Result Shake:
      - `mode="estimate"`: read-only scan returning reclaimable token estimate.
      - `mode="fork"`: folds older bulky `tool_result`s into a brand-new sibling `<uuid>.jsonl`.
      - `mode="in_place"`: folds older bulky `tool_result`s in-place with `flock` + TOCTOU guard
        + `.jsonl.gz` undo backup (ONLY for exited sessions!).
    """
    if mode not in ("estimate", "fork", "in_place"):
        raise ValueError(f"Unsupported shake mode: {mode}")

    path = _validate_transcript_path(transcript_path)
    orig_sid = path.stem
    cfg, _ = load_effective_config()
    eff_keep = int(cfg["shake_keep_recent_turns"] if keep_recent_turns is None else keep_recent_turns)
    eff_budget = float(cfg["shake_budget"] if budget is None else budget)
    min_lines = int(cfg["shake_min_lines"])
    min_chars = int(cfg["shake_min_chars"])
    effort = str(cfg["effort"])
    concurrency = max(1, min(8, int(cfg["shake_concurrency"])))

    lock_fd: int | None = None
    if mode == "in_place":
        lock_fd = _acquire_session_lock(orig_sid)
        if lock_fd is None:
            return {"ok": False, "skipped": "locked", "reason": "Another Sunbeam shake is active for this session."}

    try:
        orig_bytes_initial, orig_id = _read_bytes_and_identity_nofollow(path)
        raw_lines, rows = _parse_jsonl_bytes_strict(orig_bytes_initial)
        active_chain, _ = _extract_active_chain(rows)
        active_tokens = _extract_usage_tokens(rows, active_chain=active_chain)

        cands, active_goal = _collect_shake_candidates(
            rows,
            active_chain,
            keep_recent_turns=eff_keep,
            min_lines=min_lines,
            min_chars=min_chars,
            override_query=query,
        )

        sup_cands = [c for c in cands if c.get("superseded_reason")]
        fold_cands = [c for c in cands if not c.get("superseded_reason")]
        cand_chars = sum(c["n_chars"] for c in cands)
        sup_savable_chars = sum(max(0, c["n_chars"] - 120) for c in sup_cands)
        fold_savable_chars = sum(c["n_chars"] for c in fold_cands) * (1.0 - eff_budget)
        est_savable_tokens = int((sup_savable_chars + fold_savable_chars) / 4.0)
        if mode == "estimate":
            return {
                "ok": True,
                "mode": "estimate",
                "session_id": orig_sid,
                "transcript_path": str(path),
                "active_tokens": active_tokens,
                "eligible_blocks": len(cands),
                "superseded_blocks": len(sup_cands),
                "eligible_chars": cand_chars,
                "est_tokens_savable": est_savable_tokens,
                "keep_recent_turns": eff_keep,
                "budget": eff_budget,
                "active_goal": active_goal[:140],
            }

        if not cands:
            return {
                "ok": True,
                "mode": mode,
                "session_id": orig_sid,
                "folded_blocks": 0,
                "superseded_blocks": 0,
                "est_tokens_saved": 0,
                "message": "No bulky historical tool outputs to shake (session is already lean).",
            }

        t_start = time.monotonic()
        deadline = t_start + max(10.0, float(timeout_total_s))
        req_timeout = max(20.0, min(30.0, float(cfg["timeout_ms"]) / 1000.0))
        fold_sid = f"shake-{orig_sid}"

        def _fold_one(c: dict[str, Any]) -> tuple[dict[str, Any], str | None, int, float, str]:
            rem = deadline - time.monotonic()
            if rem <= 1.0:
                return c, None, 0, 0.0, "Shake deadline reached."
            use_budget = max(eff_budget, 0.35) if c["is_error"] else eff_budget
            try:
                res = call_sunbeam_fold(
                    base_url=str(cfg["url"]),
                    document=c["raw_text"],
                    query=c["query"],
                    effort=effort,
                    budget=use_budget,
                    session_id=fold_sid,
                    timeout_s=min(req_timeout, rem),
                    api_key=str(cfg.get("api_key") or ""),
                    prompt_cache=False,
                )
            except Exception as exc:
                return c, None, 0, 0.0, request_error(exc)
            if not isinstance(res, dict):
                return c, None, 0, 0.0, "Sunbeam returned an invalid response."
            folded = res.get("folded_document")
            if not isinstance(folded, str) or not folded:
                return c, None, 0, 0.0, ""
            tier = str(res.get("abstention_tier") or "hit")
            n_kept = max(0, int(res.get("n_kept") or 0))
            lat_ms = max(0.0, float(res.get("latency_ms") or 0.0))
            n_lines = c["n_lines"]

            if (tier == "no_hits" or n_kept == 0) and c["is_file_view"]:
                folded, n_kept = render_low_conf_preview(c["raw_text"].splitlines(), res, use_budget)
                tier = "preview"

            if tier == "no_hits":
                out_text = (
                    f"[no matching lines in {n_lines}-line {c['tool_name']} output "
                    f"— call sunbeam_recall(query) to inspect]"
                )
            else:
                omitted_n = max(1, n_lines - n_kept)
                out_text = f"{folded}\n[... {omitted_n} lines omitted — call sunbeam_recall(query) to recover]"

            if len(out_text) >= int(len(c["raw_text"]) * 0.90):
                return c, None, 0, lat_ms, ""
            return c, out_text, n_kept, lat_ms, ""

        results: list[tuple[dict[str, Any], str | None, int, float, str]] = []
        # Deterministic 0ms collapse for superseded reads (0 network calls!)
        for c in sup_cands:
            fp_disp = strip_control(os.path.basename(c.get("file_path") or ""))[:120] or "file"
            out_text = (
                f"[superseded Read({fp_disp}) ({c['superseded_reason']}) "
                f"— call sunbeam_recall(query) to recover]"
            )
            if len(out_text) < int(len(c["raw_text"]) * 0.90):
                results.append((c, out_text, 0, 0.0, ""))

        if fold_cands:
            with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
                futs = [pool.submit(_fold_one, c) for c in fold_cands]
                for fut in concurrent.futures.as_completed(futs):
                    try:
                        results.append(fut.result())
                    except Exception as exc:
                        results.append(({}, None, 0, 0.0, request_error(exc)))

        modified_rows: dict[int, dict[str, Any]] = {}
        folded_count = 0
        superseded_count = 0
        error_count = 0
        first_error = ""
        chars_saved = 0
        lines_in_tot = 0
        lines_kept_tot = 0

        for c, out_text, n_kept, _, err_msg in results:
            if err_msg:
                error_count += 1
                if not first_error:
                    first_error = err_msg
            if out_text is None or not c:
                continue
            r_idx = c["row_idx"]
            row = modified_rows.setdefault(r_idx, json.loads(raw_lines[r_idx]))
            blk = row["message"]["content"][c["blk_idx"]]
            if c["sub_idx"] is None:
                blk["content"] = out_text
            else:
                blk["content"][c["sub_idx"]]["text"] = out_text
            _mirror_tool_use_result(row, c["raw_text"], out_text, c["tool_name"])
            folded_count += 1
            if c.get("superseded_reason"):
                superseded_count += 1
            chars_saved += max(0, len(c["raw_text"]) - len(out_text))
            lines_in_tot += c["n_lines"]
            lines_kept_tot += n_kept

        if folded_count == 0:
            if error_count > 0:
                return {
                    "ok": False,
                    "mode": mode,
                    "session_id": orig_sid,
                    "folded_blocks": 0,
                    "est_tokens_saved": 0,
                    "error": first_error,
                    "reason": first_error,
                }
            return {
                "ok": True,
                "mode": mode,
                "session_id": orig_sid,
                "folded_blocks": 0,
                "est_tokens_saved": 0,
                "message": "Sunbeam could not shrink any historical blocks by >=10%.",
            }

        est_tokens_saved = chars_saved // 4
        elapsed_ms = round((time.monotonic() - t_start) * 1000.0, 1)

        if mode == "fork":
            new_sid = str(uuid.uuid4())
            out_lines: list[str] = []
            for idx, orig_ln in enumerate(raw_lines):
                d = modified_rows[idx] if idx in modified_rows else json.loads(orig_ln)
                if "sessionId" in d:
                    d["sessionId"] = new_sid
                if "session_id" in d:
                    d["session_id"] = new_sid
                out_lines.append(json.dumps(d, ensure_ascii=False, separators=(",", ":")))
            out_lines.append(
                json.dumps(
                    {
                        "type": "custom-title",
                        "customTitle": f"sunbeam shake -{_fmt_tok_short(est_tokens_saved)}",
                        "sessionId": new_sid,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
            fork_path = path.parent / f"{new_sid}.jsonl"
            _write_jsonl_atomic(fork_path, out_lines)
            _write_session_badge(new_sid, kind="shake", saved_tokens=est_tokens_saved)
            sh_cwd = next((str(r.get("cwd") or "") for r in rows if isinstance(r, dict) and r.get("cwd")), "")
            # Archive actually-folded shaken tool outputs (uses real `results` + `raw_text` keys!)
            try:
                for c, out_text, *_rest in results:
                    if out_text is None or not isinstance(c, dict):
                        continue
                    raw_c = str(c.get("raw_text") or "")
                    if len(raw_c) >= 400:
                        c_lbl = str(c.get("file_path") or c.get("tool_name") or "tool")
                        record_memory_artifact(
                            orig_sid,
                            kind="shaken_tool",
                            label=c_lbl,
                            text=raw_c,
                            cwd=sh_cwd,
                            tool_name=str(c.get("tool_name") or ""),
                        )
            except Exception:
                pass
            # Always link child fork lineage in its own try block so archival errors never sever recall!
            try:
                link_parent_session(new_sid, orig_sid, cwd=sh_cwd)
            except Exception:
                pass
            record_stat(
                {
                    "ts": round(time.time(), 1),
                    "event": "shake_fork",
                    "folded_blocks": folded_count,
                    "n_lines": lines_in_tot,
                    "n_kept": lines_kept_tot,
                    "est_tokens_saved": est_tokens_saved,
                    "latency_ms": elapsed_ms,
                }
            )
            return {
                "ok": True,
                "mode": "fork",
                "session_id": orig_sid,
                "new_session_id": new_sid,
                "fork_path": str(fork_path),
                "folded_blocks": folded_count,
                "superseded_blocks": superseded_count,
                "est_tokens_saved": est_tokens_saved,
                "elapsed_ms": elapsed_ms,
                "resume_cmd": f"claude --resume {new_sid}",
            }

        orig_bytes, cur_id = _read_bytes_and_identity_nofollow(path)
        if cur_id != orig_id:
            return {
                "ok": False,
                "skipped": "modified",
                "reason": "Session file changed during shake (likely resumed); aborted safely.",
            }
        bak = _save_backup(
            path,
            orig_sid,
            orig_bytes,
            {"n_shaken": folded_count, "est_tokens_saved": est_tokens_saved},
        )
        if bak is None:
            return {
                "ok": False,
                "skipped": "backup_failed",
                "reason": "Could not write verified undo backup; aborted in-place shake safely.",
            }
        out_lines = [
            json.dumps(modified_rows[i], ensure_ascii=False, separators=(",", ":"))
            if i in modified_rows
            else raw_lines[i]
            for i in range(len(raw_lines))
        ]
        if _file_identity(path) != orig_id:
            return {
                "ok": False,
                "skipped": "modified",
                "reason": "Session file changed right before commit; aborted safely.",
            }
        _write_jsonl_atomic(path, out_lines)
        # Also archive pre-shaken tool outputs on in-place exit-shake so `sunbeam_recall` stays lossless!
        try:
            sh_cwd = next((str(r.get("cwd") or "") for r in rows if isinstance(r, dict) and r.get("cwd")), "")
            for c, out_text, *_rest in results:
                if out_text is None or not isinstance(c, dict):
                    continue
                raw_c = str(c.get("raw_text") or "")
                if len(raw_c) >= 400:
                    c_lbl = str(c.get("file_path") or c.get("tool_name") or "tool")
                    record_memory_artifact(
                        orig_sid,
                        kind="shaken_tool",
                        label=c_lbl,
                        text=raw_c,
                        cwd=sh_cwd,
                        tool_name=str(c.get("tool_name") or ""),
                    )
        except Exception:
            pass
        record_stat(
            {
                "ts": round(time.time(), 1),
                "event": "shake_in_place",
                "folded_blocks": folded_count,
                "n_lines": lines_in_tot,
                "n_kept": lines_kept_tot,
                "est_tokens_saved": est_tokens_saved,
                "latency_ms": elapsed_ms,
            }
        )
        return {
            "ok": True,
            "mode": "in_place",
            "session_id": orig_sid,
            "folded_blocks": folded_count,
            "superseded_blocks": superseded_count,
            "est_tokens_saved": est_tokens_saved,
            "elapsed_ms": elapsed_ms,
            "backup_path": str(bak) if bak else "",
        }
    finally:
        _release_session_lock(lock_fd)


def _split_lines_into_chunks(text: str, max_chunk_chars: int = 100_000) -> list[str]:
    """Splits text strictly on line boundaries so lines/code symbols are never chopped mid-line."""
    if len(text) <= max_chunk_chars:
        return [text]
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for ln in text.splitlines():
        ln_len = len(ln) + 1
        if cur and cur_len + ln_len > max_chunk_chars:
            chunks.append("\n".join(cur))
            cur = [ln]
            cur_len = ln_len
        else:
            cur.append(ln)
            cur_len += ln_len
    if cur:
        chunks.append("\n".join(cur))
    return chunks


def _trim_to_line_boundary(text: str, max_chars: int) -> str:
    """Truncates `text` to `<= max_chars` cleanly on a line boundary whenever possible."""
    if len(text) <= max_chars:
        return text
    cut = text.rfind("\n", 0, max_chars)
    if cut > max_chars // 2:
        return text[:cut]
    return text[:max_chars]


def _cap_compact_blob_lines(text: str, max_line_chars: int = 4000, *, block_cap: int | None = None) -> str:
    """
    Pretty-prints valid compact single-line JSON on the unclipped string first (so JSON fields
    are scored, never truncated mid-object), optionally slices to `block_cap` on a line boundary,
    then caps only genuinely unbreakable single-line blobs (>4,000 chars/line, e.g. base64/minified JS).
    """
    if len(text) > max_line_chars:
        try:
            from sunbeam_shape import format_json_for_model  # noqa: E402

            pretty = format_json_for_model(text, min_chars=max_line_chars)
            if pretty is not None:
                text = pretty
        except Exception:
            pass
    if block_cap is not None and len(text) > block_cap:
        text = _trim_to_line_boundary(text, block_cap)
    if len(text) <= max_line_chars:
        return text
    out: list[str] = []
    head_n = max(200, int(max_line_chars * 0.75))
    tail_n = max(100, max_line_chars - head_n)
    for ln in split_lines_lf(text):
        if len(ln) > max_line_chars:
            omitted_c = len(ln) - head_n - tail_n
            out.append(f"{ln[:head_n]} … [+{omitted_c} chars omitted] … {ln[-tail_n:]}")
        else:
            out.append(ln)
    return "\n".join(out)


def _extract_pre_tail_turns(
    rows: list[dict[str, Any]],
    active_chain: list[int],
    keep_recent_turns: int,
    *,
    summary_cap: int = 64000,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str, str, list[str], list[int], int, int]:
    """
    Splits `active_chain` into:
      - `turns`: chronological pre-tail turns (with zero artificial 2k/3k pre-chopping!)
      - `regions`: fine-grained message & tool-exchange regions inside `pre_chain` so Dual-Probe
        Spotlight can score real stack traces, code edits, and tool outputs directly!
      - `flat_doc`, `latest_goal`, `touched_files`, `tail_chain`, `actual_keep`, `superseded_count`
    """
    human_positions: list[tuple[int, str]] = []
    tool_uses: dict[str, tuple[str, dict[str, Any]]] = {}
    touched_files: list[str] = []
    seen_files: set[str] = set()

    for pos, r_idx in enumerate(active_chain):
        r = rows[r_idx]
        hp = _is_human_prompt_row(r)
        if hp:
            human_positions.append((pos, hp))
        if r.get("type") == "assistant" and isinstance(r.get("message"), dict):
            c = r["message"].get("content")
            if isinstance(c, list):
                for blk in c:
                    if isinstance(blk, dict) and blk.get("type") == "tool_use":
                        tid = str(blk.get("id") or "")
                        tname = str(blk.get("name") or "")
                        tin = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                        if tid:
                            tool_uses[tid] = (tname, tin)
                        if tname in _MUTATING_FILE_TOOLS:
                            fp = str(tin.get("file_path") or tin.get("notebook_path") or "").strip()
                            if fp and fp not in seen_files:
                                seen_files.add(fp)
                                touched_files.append(fp)

    if keep_recent_turns <= 0:
        actual_keep = 0
        tail_start_pos = len(active_chain)
    elif len(human_positions) >= 2:
        actual_keep = min(keep_recent_turns, len(human_positions) - 1)
        tail_start_pos = human_positions[-actual_keep][0]
    else:
        actual_keep = 0
        tail_start_pos = len(active_chain)

    latest_goal = human_positions[-1][1] if human_positions else ""
    pre_chain = active_chain[:tail_start_pos]
    tail_chain = active_chain[tail_start_pos:]
    superseded_ids = _find_superseded_read_ids(rows, active_chain)
    superseded_count = 0

    turns: list[dict[str, Any]] = []
    regions: list[dict[str, Any]] = []
    cur_lines: list[str] = []
    cur_row_indices: list[int] = []
    cur_raw_chars = 0
    cur_title = ""
    cur_tools: list[str] = []
    cur_has_edit = False
    cur_has_error = False
    cur_is_summary = False
    msg_region_lines: list[str] = []
    msg_region_text_refs: list[tuple[int, int | None]] = []
    msg_region_raw_chars = 0
    msg_region_has_edit = False
    msg_region_is_summary = False

    def _flush_msg_region() -> None:
        nonlocal msg_region_lines, msg_region_text_refs, msg_region_raw_chars, msg_region_has_edit, msg_region_is_summary
        if not msg_region_lines:
            return
        full_t = "\n".join(msg_region_lines)
        t_num = len(turns) + 1
        title_s = (cur_title or ("Prior compact summary" if msg_region_is_summary else f"Turn {t_num} messages")).replace("\n", " ")[:120]
        regions.append(
            {
                "idx": len(regions),
                "turn_num": t_num,
                "kind": "summary" if msg_region_is_summary else "message",
                "title": title_s,
                "full_text": full_t,
                "raw_chars": max(len(full_t), msg_region_raw_chars),
                "item_text": full_t[:12_000],
                "text_refs": list(msg_region_text_refs),
                "has_edit": msg_region_has_edit,
                "is_error": False,
                "is_prior_summary": msg_region_is_summary,
            }
        )
        msg_region_lines = []
        msg_region_text_refs = []
        msg_region_raw_chars = 0
        msg_region_has_edit = False
        msg_region_is_summary = False

    def _flush_turn() -> None:
        nonlocal cur_lines, cur_row_indices, cur_raw_chars, cur_title, cur_tools, cur_has_edit, cur_has_error, cur_is_summary
        _flush_msg_region()
        if not cur_lines and not cur_row_indices:
            return
        idx = len(turns)
        full_text = "\n".join(cur_lines)
        title = (cur_title or ("Prior compact summary" if cur_is_summary else f"Turn {idx + 1}")).replace("\n", " ")[:120]
        tools_s = ", ".join(cur_tools[:12])
        header = f"Turn {idx + 1}: {title}" + (f" | Tools: {tools_s}" if tools_s else "")
        # Rich 4,000-char turn item (head + tail of real content) for massive >60-region sessions
        if len(full_text) <= 3800:
            rich_digest = f"{header}\n{full_text}"
        else:
            rich_digest = f"{header}\n{full_text[:2000]}\n...\n{full_text[-1600:]}"
        turns.append(
            {
                "idx": idx,
                "turn_num": idx + 1,
                "kind": "summary" if cur_is_summary else "turn",
                "title": title,
                "full_text": full_text,
                "raw_chars": max(len(full_text), cur_raw_chars),
                "digest": rich_digest[:4000],
                "item_text": rich_digest[:4000],
                "row_indices": list(cur_row_indices),
                "has_edit": cur_has_edit,
                "is_error": cur_has_error,
                "is_prior_summary": cur_is_summary,
            }
        )
        cur_lines = []
        cur_row_indices = []
        cur_raw_chars = 0
        cur_title = ""
        cur_tools = []
        cur_has_edit = False
        cur_has_error = False
        cur_is_summary = False

    # Keep track of pending tool_use call lines by id so tool_use + tool_result stay paired in 1 region!
    pending_tool_hdr: dict[str, tuple[str, str, str, bool]] = {}

    for r_idx in pre_chain:
        r = rows[r_idx]
        rtype = r.get("type")
        if r.get("isSidechain"):
            continue
        if rtype == "system" and r.get("subtype") == "compact_boundary":
            continue
        hp = _is_human_prompt_row(r) if rtype == "user" else ""
        if hp and (cur_lines or cur_row_indices):
            _flush_turn()
        if rtype in ("user", "assistant", "attachment", "system"):
            cur_row_indices.append(r_idx)
        if rtype not in ("user", "assistant") or r.get("isMeta"):
            continue
        if hp:
            cur_title = hp[:160]
        if r.get("isCompactSummary"):
            cur_is_summary = True
            msg_region_is_summary = True

        msg = r.get("message")
        if not isinstance(msg, dict):
            continue
        c = msg.get("content")
        role = str(msg.get("role") or rtype).upper()
        # No artificial 2k/3k pre-chopping: preserve up to 64k chars per block so Sunbeam sees full traces/diffs!
        block_cap = max(summary_cap, 64_000)
        if isinstance(c, str) and c.strip():
            raw_c_s = c.strip()
            txt = _cap_compact_blob_lines(raw_c_s, block_cap=block_cap)
            ln_s = f"[{role}] {txt}"
            cur_lines.append(ln_s)
            cur_raw_chars += len(raw_c_s)
            msg_region_lines.append(ln_s)
            msg_region_raw_chars += len(raw_c_s)
            msg_region_text_refs.append((r_idx, None))
        elif isinstance(c, list):
            for b_idx, blk in enumerate(c):
                if not isinstance(blk, dict):
                    continue
                bt = blk.get("type")
                if bt == "text" and isinstance(blk.get("text"), str) and blk["text"].strip():
                    raw_b_s = blk["text"].strip()
                    txt = _cap_compact_blob_lines(raw_b_s, block_cap=block_cap)
                    ln_s = f"[{role}] {txt}"
                    cur_lines.append(ln_s)
                    cur_raw_chars += len(raw_b_s)
                    msg_region_lines.append(ln_s)
                    msg_region_raw_chars += len(raw_b_s)
                    msg_region_text_refs.append((r_idx, b_idx))
                elif bt == "tool_use":
                    tid = str(blk.get("id") or "")
                    tname = str(blk.get("name") or "")
                    tin = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                    is_ed = tname in _MUTATING_FILE_TOOLS
                    if is_ed:
                        cur_has_edit = True
                        msg_region_has_edit = True
                    fp = strip_control(str(tin.get("file_path") or tin.get("notebook_path") or "")).strip()
                    if fp:
                        short_tag = f"{tname}({strip_control(os.path.basename(fp))[:60]})"
                    elif tname == "Bash" and tin.get("command"):
                        short_tag = f"Bash({strip_control(redact_secret_text(str(tin['command'])))[:50]})"
                    elif tname == "Grep" and tin.get("pattern"):
                        short_tag = f"Grep({strip_control(redact_secret_text(str(tin['pattern'])))[:40]})"
                    else:
                        short_tag = tname
                    if short_tag and short_tag not in cur_tools:
                        cur_tools.append(short_tag)
                    tu_line = f"[TOOL_USE {tname}] {_tool_input_summary(tname, tin).replace(chr(10), ' | ')[:600]}"
                    cur_lines.append(tu_line)
                    if tid:
                        pending_tool_hdr[tid] = (short_tag, tu_line, tname, is_ed)
                    else:
                        msg_region_lines.append(tu_line)
                elif bt == "tool_result":
                    tid = str(blk.get("tool_use_id") or "")
                    sup_reason = superseded_ids.get(tid, "")
                    hdr_info = pending_tool_hdr.pop(tid, None)
                    if sup_reason and not blk.get("is_error"):
                        tu = tool_uses.get(tid)
                        fp = strip_control(os.path.basename(str((tu[1] if tu else {}).get("file_path") or "")))[:120] or "file"
                        sup_line = f"[TOOL_RESULT] (superseded Read({fp}) omitted: {sup_reason})"
                        cur_lines.append(sup_line)
                        msg_region_lines.append(sup_line)
                        superseded_count += 1
                        continue
                    ok_t, segs = _extract_text_segments(blk.get("content"))
                    if ok_t:
                        joined = "\n".join(s for _, s in segs).strip()
                        if joined:
                            if blk.get("is_error"):
                                cur_has_error = True
                            tr_txt = _cap_compact_blob_lines(joined, block_cap=block_cap)
                            tr_line = f"[TOOL_RESULT] {tr_txt}"
                            cur_lines.append(tr_line)
                            cur_raw_chars += len(joined)
                            # Large tool_results (>=600 chars) become their own independent scorable region!
                            if len(tr_txt) >= 600:
                                _flush_msg_region()
                                tag_s = hdr_info[0] if hdr_info else "Tool"
                                tname_s = hdr_info[2] if hdr_info else "Tool"
                                full_reg = f"{hdr_info[1]}\n{tr_line}" if hdr_info else tr_line
                                regions.append(
                                    {
                                        "idx": len(regions),
                                        "turn_num": len(turns) + 1,
                                        "kind": "tool",
                                        "title": f"{tag_s}"[:120],
                                        "tool_tag": tag_s,
                                        "tool_name": tname_s,
                                        "tool_use_id": tid,
                                        "is_error": bool(blk.get("is_error")),
                                        "row_idx": r_idx,
                                        "blk_idx": b_idx,
                                        "raw_text": joined,
                                        "raw_chars": len(joined),
                                        "full_text": full_reg,
                                        "item_text": full_reg[:12_000],
                                        "has_edit": bool(hdr_info[3]) if hdr_info else False,
                                        "is_prior_summary": False,
                                    }
                                )
                            else:
                                if hdr_info:
                                    msg_region_lines.append(hdr_info[1])
                                msg_region_lines.append(tr_line)
                                msg_region_raw_chars += len(joined)

    _flush_turn()
    flat_doc = "\n".join(t["full_text"] for t in turns)
    return turns, regions, flat_doc, latest_goal, touched_files, tail_chain, actual_keep, superseded_count


def _extract_active_transcript_for_compact(
    rows: list[dict[str, Any]],
    active_chain: list[int],
    keep_recent_turns: int,
    *,
    summary_cap: int = 64000,
) -> tuple[str, str, list[str], list[int], int]:
    """Backwards-compatible wrapper returning flat pre-tail transcript + metadata."""
    _, _, flat_doc, latest_goal, touched_files, tail_chain, actual_keep, _ = _extract_pre_tail_turns(
        rows, active_chain, keep_recent_turns, summary_cap=summary_cap
    )
    return flat_doc, latest_goal, touched_files, tail_chain, actual_keep


def _extract_probe_scores(ans: Any, n_items: int) -> list[float] | None:
    if not isinstance(ans, dict):
        return None
    for key in ("fused_scores", "scores", "evidence_probs"):
        arr = ans.get(key)
        if isinstance(arr, list) and len(arr) == n_items:
            out: list[float] = []
            for v in arr:
                try:
                    fv = float(v)
                    if not math.isfinite(fv):
                        fv = 0.0
                except (TypeError, ValueError):
                    fv = 0.0
                out.append(max(0.0, min(1.0, fv)))
            return out
    return None


def _rank_units_dual_probe(
    turns: list[dict[str, Any]],
    *,
    regions: list[dict[str, Any]] | None = None,
    cfg: dict[str, Any],
    orig_sid: str,
    focus_query: str,
    touched_files: list[str],
    effort: str,
    max_chars: int,
    req_timeout: float,
    deadline: float,
) -> dict[str, Any] | None:
    """
    Region-Aware Global Dual-Probe Spotlight Ranking (matching `omp` `session/compaction/spotlight.ts`):
      - Scores individual message & tool regions (`2 <= len(regions) <= 60`, `<= 400k` chars) or
        rich 4k-char turns in ONE `effort="med"` `/v1/spotlight` call (`focus` 1.0 + `state` 0.72).
      - Applies `0.35` neighbor coherence floor + `0.18` recency blend + `+0.08` edit boost.
      - Returns internal shedding tiers (`verbatim` | `fold` | `omit`) used strictly to prune real
        native JSONL messages in-place — zero synthetic summary walls or score headers!
    """
    use_regions = (
        regions is not None
        and 2 <= len(regions) <= 60
        and sum(len(r["item_text"]) for r in regions) <= 400_000
    )
    units = regions if use_regions else turns
    granularity = "region" if use_regions else "turn"
    n_units = len(units)
    if n_units < 2:
        return None
    rem = deadline - time.monotonic()
    if rem <= 5.0:
        return None

    state_probe = redact_secret_text(
        "Project state, modified files, architectural decisions, invariants, and unresolved bugs.\n"
        + ("Modified files: " + ", ".join(touched_files[:20]) if touched_files else "Track all enduring architecture and decisions.")
    )
    rank_effort = "med" if effort in ("med", "high") else "low"
    items = [u["item_text"] for u in units]
    sp_ckey = _fold_cache_key(
        "\n".join(items),
        focus_query[:1200] + "\n---\n" + state_probe[:1200],
        0.45,
        rank_effort,
        n_units,
        endpoint_url=str(cfg["url"]) + f"#dual_spotlight_{granularity}",
        api_key=str(cfg.get("api_key") or ""),
    )
    sp_cached = _fold_cache_get(sp_ckey)
    sp_res: Any = None
    if sp_cached is not None:
        if sp_cached == "__unsupported__":
            return None
        try:
            sp_res = json.loads(sp_cached)
        except Exception:
            sp_res = None

    if sp_res is None:
        try:
            sp_res = call_sunbeam_spotlight(
                base_url=str(cfg["url"]),
                items=items,
                questions={
                    "focus": {"probe": focus_query[:1200]},
                    "state": {"probe": state_probe[:1200]},
                },
                effort=rank_effort,
                budget=0.45,
                session_id=f"compact-rank-{orig_sid}",
                timeout_s=min(req_timeout, max(10.0, rem * 0.45)),
                api_key=str(cfg.get("api_key") or ""),
            )
        except Exception:
            return None
        if not isinstance(sp_res, dict) or not isinstance(sp_res.get("answers"), dict):
            if isinstance(sp_res, dict) and "folded_document" in sp_res:
                _fold_cache_put(sp_ckey, "__unsupported__")
            return None
        try:
            _fold_cache_put(sp_ckey, json.dumps({"answers": sp_res["answers"]}, separators=(",", ":")))
        except Exception:
            pass

    answers = sp_res.get("answers") if isinstance(sp_res, dict) and isinstance(sp_res.get("answers"), dict) else None
    if not answers:
        return None
    s_focus = _extract_probe_scores(answers.get("focus"), n_units)
    s_state = _extract_probe_scores(answers.get("state"), n_units)
    if s_focus is None and s_state is None:
        return None
    if s_focus is None:
        s_focus = list(s_state or [0.5] * n_units)
    if s_state is None:
        s_state = list(s_focus)

    raw_scores: list[float] = []
    for i in range(n_units):
        sc = max(s_focus[i], 0.72 * s_state[i])
        if units[i]["is_prior_summary"]:
            sc = max(sc, 0.85)
        raw_scores.append(sc)

    # Neighbor coherence floor (0.35) + recency blend (0.18) + edit/error boosts
    final_scores: list[float] = []
    for i in range(n_units):
        nbr = 0.0
        if i > 0:
            nbr = max(nbr, raw_scores[i - 1])
        if i + 1 < n_units:
            nbr = max(nbr, raw_scores[i + 1])
        coh = max(raw_scores[i], 0.35 * nbr)
        rec = (i + 1) / float(n_units)
        edit_bonus = 0.08 if units[i]["has_edit"] else 0.0
        err_bonus = 0.10 if units[i].get("is_error") else 0.0
        final_scores.append(min(1.0, 0.82 * coh + 0.18 * rec + edit_bonus + err_bonus))

    # Progressive global budget allocation using TRUE native `raw_chars` (never fooled by capped digest!)
    overhead_reserve = min(max_chars // 4, n_units * 180)
    avail_chars = max(800, max_chars - overhead_reserve)
    verbatim_budget = int(avail_chars * 0.55)
    per_unit_verb_cap = min(verbatim_budget, max(2000, int(avail_chars * 0.35)))

    ranked_indices = sorted(range(n_units), key=lambda i: (-final_scores[i], -i))
    tiers: list[str] = ["omit"] * n_units
    verbatim_used = 0
    fold_indices: list[int] = []
    verbatim_count = 0

    for rank_pos, idx in enumerate(ranked_indices):
        sc = final_scores[idx]
        u_len = max(len(units[idx]["full_text"]), int(units[idx].get("raw_chars") or 0))
        is_protected = bool(units[idx]["is_prior_summary"] or units[idx]["has_edit"] or units[idx].get("is_error"))
        want_verbatim = units[idx]["is_prior_summary"] or sc >= 0.42 or rank_pos < 2
        if want_verbatim and u_len <= per_unit_verb_cap:
            if verbatim_used + u_len <= verbatim_budget or (verbatim_count == 0 and u_len <= avail_chars):
                tiers[idx] = "verbatim"
                verbatim_used += u_len
                verbatim_count += 1
                continue
        if (want_verbatim or is_protected or sc >= 0.22 or rank_pos < 3) and (len(fold_indices) < 24 or is_protected):
            tiers[idx] = "fold"
            fold_indices.append(idx)
        else:
            tiers[idx] = "omit"

    rem_for_fold = max(0, avail_chars - verbatim_used)
    if rem_for_fold < 800:
        kept_fold: list[int] = []
        for idx in fold_indices:
            if units[idx]["is_prior_summary"] or units[idx]["has_edit"] or units[idx].get("is_error"):
                kept_fold.append(idx)
            else:
                tiers[idx] = "omit"
        fold_indices = kept_fold

    fold_budget_total = max(800, avail_chars - verbatim_used)
    per_fold_cap = max(800, fold_budget_total // max(1, len(fold_indices)))
    return {
        "granularity": granularity,
        "tiers": tiers,
        "scores": final_scores,
        "per_fold_cap": per_fold_cap,
        "fold_budget_total": fold_budget_total,
        "stats": {
            "ranking_mode": "dual_probe_spotlight",
            "granularity": granularity,
            "turns_verbatim": sum(1 for x in tiers if x == "verbatim"),
            "turns_folded": sum(1 for x in tiers if x == "fold"),
            "turns_omitted": sum(1 for x in tiers if x == "omit"),
        },
    }


def _fold_text_for_native_compact(
    text: str,
    *,
    cfg: dict[str, Any],
    orig_sid: str,
    job_tag: str,
    focus_query: str,
    eff_budget: float,
    effort: str,
    cap_chars: int,
    req_timeout: float,
    deadline: float,
    raise_on_error: bool = False,
) -> tuple[str, int, int]:
    """Folds a bulky message or tool_result block via Sunbeam `/v1/fold` (15-min cache) for native pruning."""
    orig_n_lines = max(1, len(split_lines_lf(text)))
    text = _cap_compact_blob_lines(text, max_line_chars=4000)
    if len(text) <= min(550, cap_chars):
        return text, orig_n_lines, orig_n_lines
    sub_chunks = _split_lines_into_chunks(text, max_chunk_chars=24_000)
    if len(sub_chunks) > 8:
        sub_chunks = [sub_chunks[0], *sub_chunks[-7:]]
    sub_cap = max(350, cap_chars // len(sub_chunks))
    sub_out: list[str] = []
    kept_tot = 0
    for s_idx, ch in enumerate(sub_chunks):
        ckey = _fold_cache_key(
            ch,
            focus_query,
            eff_budget,
            effort,
            sub_cap,
            endpoint_url=str(cfg["url"]),
            api_key=str(cfg.get("api_key") or ""),
        )
        cached = _fold_cache_get(ckey)
        if cached is not None:
            snip = _trim_to_line_boundary(cached, sub_cap)
            sub_out.append(snip)
            kept_tot += max(1, len(split_lines_lf(snip)))
            continue
        rem_t = deadline - time.monotonic()
        if rem_t <= 2.0:
            if raise_on_error:
                raise RuntimeError("Sunbeam compact timed out before folding transcript blocks.")
            snip = _trim_to_line_boundary(ch, sub_cap)
            sub_out.append(snip)
            kept_tot += max(1, len(split_lines_lf(snip)))
            continue
        try:
            res = call_sunbeam_fold(
                base_url=str(cfg["url"]),
                document=ch,
                query=focus_query,
                effort=effort,
                budget=eff_budget,
                session_id=f"compact-n-{orig_sid}-{job_tag}-{s_idx}",
                timeout_s=min(req_timeout, rem_t),
                api_key=str(cfg.get("api_key") or ""),
                prompt_cache=False,
            )
        except Exception as exc:
            if raise_on_error:
                raise RuntimeError(request_error(exc)) from exc
            snip = _trim_to_line_boundary(ch, min(sub_cap, 2000))
            sub_out.append(snip)
            kept_tot += max(1, len(split_lines_lf(snip)))
            continue
        if not isinstance(res, dict):
            if raise_on_error:
                raise RuntimeError("Sunbeam returned an invalid response during compact.")
            snip = _trim_to_line_boundary(ch, min(sub_cap, 2000))
            sub_out.append(snip)
            kept_tot += max(1, len(split_lines_lf(snip)))
            continue
        fd = str(res.get("folded_document") or "").strip()
        if fd and res.get("abstention_tier") != "no_hits":
            out_snip = _trim_to_line_boundary(fd, sub_cap)
        else:
            prev_txt, _ = render_low_conf_preview(split_lines_lf(ch), res, eff_budget)
            out_snip = _trim_to_line_boundary(prev_txt, sub_cap)
        _fold_cache_put(ckey, out_snip)
        sub_out.append(out_snip)
        kept_tot += max(1, len(split_lines_lf(out_snip)))
    joined_out = _trim_to_line_boundary("\n".join(sub_out), cap_chars)
    return joined_out, min(kept_tot, orig_n_lines), orig_n_lines


def _replace_row_text_block(row: dict[str, Any], blk_idx: int | None, new_text: str) -> None:
    msg = row.get("message")
    if not isinstance(msg, dict):
        return
    c = msg.get("content")
    if blk_idx is None:
        if isinstance(c, str):
            msg["content"] = new_text
        return
    if not isinstance(c, list) or not (0 <= blk_idx < len(c)):
        return
    blk = c[blk_idx]
    if not isinstance(blk, dict):
        return
    bt = blk.get("type")
    if bt == "text":
        blk["text"] = new_text
    elif bt == "tool_result":
        if isinstance(blk.get("content"), str):
            blk["content"] = new_text
        elif isinstance(blk.get("content"), list):
            # Replace text segments while preserving any non-text (e.g. image) blocks cleanly
            non_text = [sb for sb in blk["content"] if not (isinstance(sb, dict) and sb.get("type") == "text")]
            if non_text:
                blk["content"] = [{"type": "text", "text": new_text}, *non_text]
            else:
                blk["content"] = new_text


def _get_row_text_block(row: dict[str, Any], blk_idx: int | None) -> str:
    msg = row.get("message")
    if not isinstance(msg, dict):
        return ""
    c = msg.get("content")
    if blk_idx is None:
        return c if isinstance(c, str) else ""
    if not isinstance(c, list) or not (0 <= blk_idx < len(c)):
        return ""
    blk = c[blk_idx]
    if not isinstance(blk, dict):
        return ""
    bt = blk.get("type")
    if bt == "text":
        return str(blk.get("text") or "")
    if bt == "tool_result":
        ok_t, segs = _extract_text_segments(blk.get("content"))
        return "\n".join(s for _, s in segs) if ok_t else ""
    return ""


def _strip_pre_tail_thinking(row: dict[str, Any]) -> bool:
    """
    Strips `thinking` / `redacted_thinking` blocks from older pre-tail assistant messages
    (matching `omp` `includeThinking` shedding). Returns False if the row became completely empty.
    """
    if row.get("type") != "assistant":
        return True
    msg = row.get("message")
    if not isinstance(msg, dict):
        return True
    c = msg.get("content")
    if isinstance(c, list):
        kept = [b for b in c if not (isinstance(b, dict) and b.get("type") in ("thinking", "redacted_thinking"))]
        if not kept:
            return False
        msg["content"] = kept
    return True


def _build_native_pruned_pre_tail(
    rows: list[dict[str, Any]],
    turns: list[dict[str, Any]],
    regions: list[dict[str, Any]],
    *,
    tail_chain: list[int],
    tool_uses: dict[str, tuple[str, dict[str, Any]]],
    rank_res: dict[str, Any] | None,
    cfg: dict[str, Any],
    orig_sid: str,
    focus_query: str,
    eff_budget: float,
    effort: str,
    max_chars: int,
    req_timeout: float,
    deadline: float,
) -> list[dict[str, Any]]:
    """
    True `omp`-style native Spotlight pruning:
      - Keeps high-scoring turns/regions as completely untouched native `user`/`assistant`/`tool_use`/`tool_result`
        JSONL rows (zero `[Sunbeam Verbatim Evidence]` walls, zero `score 0.xx` tags!).
      - Atomically drops wholly-omitted turns so `tool_use` <-> `tool_result` pairing never breaks.
      - Folds medium-scoring bulky tool outputs / prose blocks in-place via `/v1/fold`.
      - Elides low-scoring bulky blocks inside partially-kept turns with a crisp 1-line `sunbeam_recall` pointer.
      - Deterministically collapses superseded `Read`s (0 ms) and strips pre-tail `thinking` blocks.
    """
    if not turns:
        return []

    granularity = rank_res["granularity"] if rank_res else "chunk"
    tiers: list[str] = rank_res["tiers"] if rank_res else []
    per_fold_cap = int(rank_res["per_fold_cap"]) if rank_res else max(1200, max_chars // max(1, len(turns) * 2))

    # 1. Decide which turns to keep vs drop atomically (never drop turns with edits or prior summaries!)
    dropped_turn_nums: set[int] = set()
    if granularity == "turn":
        for t_idx, t in enumerate(turns):
            if (
                t_idx < len(tiers)
                and tiers[t_idx] == "omit"
                and not t.get("has_edit")
                and not t.get("is_prior_summary")
            ):
                dropped_turn_nums.add(int(t["turn_num"]))
    elif granularity == "region":
        regs_by_turn: dict[int, list[int]] = {}
        for r_i, reg in enumerate(regions):
            regs_by_turn.setdefault(int(reg.get("turn_num") or 0), []).append(r_i)
        for t in turns:
            t_num = int(t["turn_num"])
            r_idxs = regs_by_turn.get(t_num, [])
            if (
                r_idxs
                and all(tiers[ri] == "omit" and not regions[ri].get("is_error") for ri in r_idxs)
                and not t.get("has_edit")
                and not t.get("is_prior_summary")
            ):
                dropped_turn_nums.add(t_num)

    # 2. Deep-copy rows of kept turns into working map keyed by original row index
    kept_row_order: list[int] = []
    work_rows: dict[int, dict[str, Any]] = {}
    kept_turn_nums: set[int] = set()
    for t in turns:
        t_num = int(t["turn_num"])
        if t_num in dropped_turn_nums:
            continue
        kept_turn_nums.add(t_num)
        for r_idx in t.get("row_indices", []):
            if r_idx not in work_rows:
                work_rows[r_idx] = json.loads(json.dumps(rows[r_idx]))
                kept_row_order.append(r_idx)

    # 3. Deterministic 0ms pass on kept rows: recompute superseded Reads strictly against surviving rows!
    superseded_ids = _find_superseded_read_ids(rows, [*kept_row_order, *tail_chain])
    superseded_coords: set[tuple[int, int]] = set()
    for r_idx in kept_row_order:
        row = work_rows[r_idx]
        msg = row.get("message")
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
            continue
        for b_idx, blk in enumerate(msg["content"]):
            if not isinstance(blk, dict) or blk.get("type") != "tool_result" or blk.get("is_error"):
                continue
            tid = str(blk.get("tool_use_id") or "")
            sup_reason = superseded_ids.get(tid, "")
            if not sup_reason:
                continue
            raw_t = _get_row_text_block(row, b_idx)
            if len(raw_t) < 200 or is_already_folded(raw_t):
                continue
            tu = tool_uses.get(tid)
            tname = tu[0] if tu else "Read"
            fp = strip_control(os.path.basename(str((tu[1] if tu else {}).get("file_path") or "")))[:120] or "file"
            elided = f"[superseded Read({fp}) ({sup_reason}) — call sunbeam_recall(query) to recover]"
            _replace_row_text_block(row, b_idx, elided)
            _mirror_tool_use_result(row, raw_t, elided, tname)
            superseded_coords.add((r_idx, b_idx))

    # 4. Collect fold jobs & apply inline elisions for partially-kept turns
    # Job tuple: (row_idx, blk_idx, raw_text, is_tool_result, tool_tag, tool_name, cap_chars, is_error)
    fold_jobs: list[tuple[int, int | None, str, bool, str, str, int, bool]] = []
    seen_job_coords: set[tuple[int, int | None]] = set()
    fold_budget_total = int(rank_res.get("fold_budget_total") or max_chars) if rank_res else max_chars

    def _add_fold_job(
        r_idx: int,
        b_idx: int | None,
        raw_t: str,
        *,
        is_tr: bool,
        tool_tag: str = "",
        tool_name: str = "",
        cap: int = 2000,
        is_error: bool = False,
    ) -> None:
        if r_idx not in work_rows:
            return
        if is_tr and b_idx is not None and (r_idx, b_idx) in superseded_coords:
            return
        # Protect mutating file edit tool_results verbatim (just like shake_session!)
        if is_tr and tool_name in _MUTATING_FILE_TOOLS:
            return
        if (r_idx, b_idx) in seen_job_coords or len(raw_t) < 600 or is_already_folded(raw_t):
            return
        seen_job_coords.add((r_idx, b_idx))
        fold_jobs.append((r_idx, b_idx, raw_t, is_tr, tool_tag, tool_name, cap, is_error))

    if granularity == "region":
        for r_i, reg in enumerate(regions):
            t_num = int(reg.get("turn_num") or 0)
            if t_num not in kept_turn_nums:
                continue
            tier = tiers[r_i]
            if tier == "verbatim":
                continue
            if reg.get("kind") == "tool":
                r_idx = int(reg["row_idx"])
                b_idx = int(reg["blk_idx"])
                if r_idx not in work_rows or (r_idx, b_idx) in superseded_coords:
                    continue
                raw_t = _get_row_text_block(work_rows[r_idx], b_idx)
                if is_already_folded(raw_t):
                    continue
                tag_s = str(reg.get("tool_tag") or reg.get("title") or "Tool")
                tname_s = str(reg.get("tool_name") or "Tool")
                if tname_s in _MUTATING_FILE_TOOLS:
                    continue
                is_err = bool(reg.get("is_error"))
                # Never silently omit error tool_results; fold them so stack traces survive!
                eff_tier = "fold" if (tier == "omit" and is_err) else tier
                if eff_tier == "omit":
                    elided = f"[omitted {tag_s} — call sunbeam_recall(query) to recover]"
                    _replace_row_text_block(work_rows[r_idx], b_idx, elided)
                    _mirror_tool_use_result(work_rows[r_idx], raw_t, elided, tname_s)
                elif eff_tier == "fold":
                    _add_fold_job(
                        r_idx, b_idx, raw_t, is_tr=True, tool_tag=tag_s, tool_name=tname_s, cap=per_fold_cap, is_error=is_err
                    )
            else:
                refs = reg.get("text_refs") or []
                eff_tier = "fold" if (tier == "omit" and reg.get("is_prior_summary")) else tier
                for r_idx, b_idx in refs:
                    if r_idx not in work_rows:
                        continue
                    row_ref = work_rows[r_idx]
                    raw_t = _get_row_text_block(row_ref, b_idx)
                    if is_already_folded(raw_t):
                        continue
                    # Never wipe detailed human user prompts or prior compact summaries inside kept turns!
                    if _is_human_prompt_row(row_ref) or row_ref.get("isCompactSummary"):
                        if eff_tier == "fold" and len(raw_t) >= 2400:
                            _add_fold_job(r_idx, b_idx, raw_t, is_tr=False, cap=per_fold_cap)
                        continue
                    if eff_tier == "omit":
                        if len(raw_t) >= 400:
                            _replace_row_text_block(
                                row_ref,
                                b_idx,
                                "[omitted earlier message — call sunbeam_recall(query) to recover]",
                            )
                    elif eff_tier == "fold":
                        _add_fold_job(r_idx, b_idx, raw_t, is_tr=False, cap=per_fold_cap)
    else:
        # Both `turn` mode (on tier=="fold" turns) and `/v1/fold`-only fallback (all kept turns)
        target_turns: list[dict[str, Any]] = []
        if granularity == "turn":
            for t_idx, t in enumerate(turns):
                if t_idx < len(tiers) and tiers[t_idx] == "fold":
                    target_turns.append(t)
        else:
            target_turns = [t for t in turns if int(t["turn_num"]) in kept_turn_nums]

        # Collect every bulky block (>=600 chars) inside target turns
        for t in target_turns:
            for r_idx in t.get("row_indices", []):
                if r_idx not in work_rows:
                    continue
                row = work_rows[r_idx]
                msg = row.get("message")
                if not isinstance(msg, dict):
                    continue
                c = msg.get("content")
                if isinstance(c, str) and len(c) >= 600:
                    _add_fold_job(r_idx, None, c, is_tr=False, cap=per_fold_cap)
                elif isinstance(c, list):
                    for b_idx, blk in enumerate(c):
                        if not isinstance(blk, dict):
                            continue
                        bt = blk.get("type")
                        if bt == "text":
                            raw_t = str(blk.get("text") or "")
                            if len(raw_t) >= 600:
                                _add_fold_job(r_idx, b_idx, raw_t, is_tr=False, cap=per_fold_cap)
                        elif bt == "tool_result":
                            if (r_idx, b_idx) in superseded_coords:
                                continue
                            raw_t = _get_row_text_block(row, b_idx)
                            if len(raw_t) >= 600:
                                tid = str(blk.get("tool_use_id") or "")
                                tu = tool_uses.get(tid)
                                tname_s = tu[0] if tu else "Tool"
                                fp = strip_control(os.path.basename(str((tu[1] if tu else {}).get("file_path") or "")))[:60]
                                tag_s = f"{tname_s}({fp})" if fp else tname_s
                                _add_fold_job(
                                    r_idx, b_idx, raw_t, is_tr=True, tool_tag=tag_s, tool_name=tname_s,
                                    cap=per_fold_cap, is_error=bool(blk.get("is_error")),
                                )

    # Cap total fold jobs on marathon sessions (keep top 24 largest/error blocks, elide low-priority overflow)
    # and rebalance per-job caps against `fold_budget_total` across ALL modes!
    if len(fold_jobs) > 24:
        fold_jobs.sort(key=lambda j: (not j[7], -len(j[2])))
        overflow = fold_jobs[24:]
        fold_jobs = fold_jobs[:24]
        for r_idx, b_idx, raw_t, is_tr, tag_s, tname_s, _cap, _is_err in overflow:
            if is_tr and b_idx is not None:
                elided = f"[omitted {tag_s} — call sunbeam_recall(query) to recover]"
                _replace_row_text_block(work_rows[r_idx], b_idx, elided)
                _mirror_tool_use_result(work_rows[r_idx], raw_t, elided, tname_s)
    if fold_jobs:
        fair_cap = max(800, fold_budget_total // len(fold_jobs))
        fold_jobs = [(*j[:6], min(j[6], fair_cap), j[7]) for j in fold_jobs]

    # 5. Execute fold jobs in parallel (bounded concurrency=2, newest first)
    if fold_jobs:
        fold_succeeded = 0
        first_fold_err = ""

        def _run_job(j_idx: int) -> tuple[int, str, int, int, str]:
            _r_idx, _b_idx, raw_t, _is_tr, _tag, _tname, cap, is_err = fold_jobs[j_idx]
            job_budget = max(eff_budget, 0.35) if is_err else eff_budget
            job_q = (
                "Preserve exact error messages, stack traces, assertion failures, and line numbers.\n" + focus_query
                if is_err
                else focus_query
            )
            try:
                folded, n_kept, n_lines = _fold_text_for_native_compact(
                    raw_t,
                    cfg=cfg,
                    orig_sid=orig_sid,
                    job_tag=str(j_idx),
                    focus_query=job_q,
                    eff_budget=job_budget,
                    effort=effort,
                    cap_chars=cap,
                    req_timeout=req_timeout,
                    deadline=deadline,
                    raise_on_error=True,
                )
                return j_idx, folded, n_kept, n_lines, ""
            except Exception as exc:
                return j_idx, "", 0, 0, str(exc)

        order = list(range(len(fold_jobs) - 1, -1, -1))
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(2, len(fold_jobs))) as pool:
            futs = [pool.submit(_run_job, ji) for ji in order]
            for fut in concurrent.futures.as_completed(futs):
                ji, folded, n_kept, n_lines, err_msg = fut.result()
                if err_msg:
                    if not first_fold_err:
                        first_fold_err = err_msg
                    continue
                fold_succeeded += 1
                r_idx, b_idx, raw_t, is_tr, tag_s, tname_s, _cap, _is_err = fold_jobs[ji]
                if is_tr:
                    omitted_n = max(0, n_lines - n_kept)
                    if omitted_n > 0:
                        out_txt = f"{folded}\n[... {omitted_n} lines omitted — call sunbeam_recall(query) to recover]"
                    else:
                        out_txt = f"{folded}\n[capped 1 long line(s)]"
                    if len(out_txt) >= int(len(raw_t) * 0.95):
                        continue
                    _replace_row_text_block(work_rows[r_idx], b_idx, out_txt)
                    _mirror_tool_use_result(work_rows[r_idx], raw_t, out_txt, tname_s)
                else:
                    if len(folded) >= int(len(raw_t) * 0.95):
                        continue
                    _replace_row_text_block(work_rows[r_idx], b_idx, folded)

        # Only fail open when server was unreachable / 0 fold jobs succeeded (partial progress still commits!)
        if rank_res is None and fold_succeeded == 0 and first_fold_err:
            raise RuntimeError(first_fold_err)

    # 6. Cap any surviving pathological single-line blobs (>4,000 chars/line) even on verbatim pre-tail rows,
    #    strip pre-tail thinking blocks, and emit clean native row list
    pruned_rows: list[dict[str, Any]] = []
    for r_idx in kept_row_order:
        row = work_rows[r_idx]
        msg = row.get("message")
        if isinstance(msg, dict):
            c = msg.get("content")
            if isinstance(c, str) and len(c) > 4000 and any(len(ln) > 4000 for ln in split_lines_lf(c)):
                msg["content"] = _cap_compact_blob_lines(c, max_line_chars=4000)
            elif isinstance(c, list):
                for b_idx, blk in enumerate(c):
                    if not isinstance(blk, dict):
                        continue
                    bt = blk.get("type")
                    if bt in ("text", "tool_result"):
                        raw_b = _get_row_text_block(row, b_idx)
                        if len(raw_b) > 4000 and any(len(ln) > 4000 for ln in split_lines_lf(raw_b)):
                            capped_b = _cap_compact_blob_lines(raw_b, max_line_chars=4000)
                            if len(capped_b) < len(raw_b):
                                _replace_row_text_block(row, b_idx, capped_b)
                                if bt == "tool_result":
                                    tid = str(blk.get("tool_use_id") or "")
                                    tu = tool_uses.get(tid)
                                    _mirror_tool_use_result(row, raw_b, capped_b, tu[0] if tu else "Tool")
        if not _strip_pre_tail_thinking(row):
            continue
        pruned_rows.append(row)

    return pruned_rows


def _content_as_blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    if isinstance(content, str) and content:
        return [{"type": "text", "text": content}]
    return []


def _sanitize_combined_native_chain(combined_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Enforces strict Anthropic Messages API invariants across the ENTIRE combined
    `[*pruned_pre_rows, *tail_rows_raw]` sequence before writing the forked JSONL:
      1. Drops any leading `assistant` conversation rows (even past leading `system`/`attachment` rows)
         so the first API message role is always `user`.
      2. Enforces exact 1:1 `tool_use.id <-> tool_result.tool_use_id` pairing across pre-tail AND tail
         (stripping orphaned halves and any message row whose content becomes empty).
      3. Coalesces consecutive same-role (`user -> user` or `assistant -> assistant`) conversation rows
         so role alternation is strictly valid even after atomic turn drops or thinking-row removal.
    """
    rows_out = list(combined_rows)

    # 1) First conversation message (`user` or `assistant`) MUST be `user`!
    while True:
        first_conv_i = next((i for i, r in enumerate(rows_out) if r.get("type") in ("user", "assistant")), None)
        if first_conv_i is None or rows_out[first_conv_i].get("type") == "user":
            break
        rows_out.pop(first_conv_i)

    # 2) Iteratively enforce 1:1 `tool_use` <-> `tool_result` pairing across the full combined chain
    for _ in range(4):
        tu_ids: set[str] = set()
        tr_ids: set[str] = set()
        for row in rows_out:
            msg = row.get("message")
            if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
                continue
            for blk in msg["content"]:
                if not isinstance(blk, dict):
                    continue
                if blk.get("type") == "tool_use" and blk.get("id"):
                    tu_ids.add(str(blk["id"]))
                elif blk.get("type") == "tool_result" and blk.get("tool_use_id"):
                    tr_ids.add(str(blk["tool_use_id"]))
        if tu_ids == tr_ids:
            break
        valid_ids = tu_ids & tr_ids
        cleaned: list[dict[str, Any]] = []
        for row in rows_out:
            msg = row.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("content"), list):
                new_c = [
                    blk
                    for blk in msg["content"]
                    if not (
                        isinstance(blk, dict)
                        and (
                            (blk.get("type") == "tool_use" and str(blk.get("id") or "") not in valid_ids)
                            or (blk.get("type") == "tool_result" and str(blk.get("tool_use_id") or "") not in valid_ids)
                        )
                    )
                ]
                if not new_c:
                    continue
                msg["content"] = new_c
            cleaned.append(row)
        rows_out = cleaned
        # Re-check leading assistant after any row removals
        while True:
            first_conv_i = next((i for i, r in enumerate(rows_out) if r.get("type") in ("user", "assistant")), None)
            if first_conv_i is None or rows_out[first_conv_i].get("type") == "user":
                break
            rows_out.pop(first_conv_i)

    # 3) Coalesce adjacent same-role (`user`/`assistant`) conversation rows cleanly
    merged: list[dict[str, Any]] = []
    last_conv_idx: int | None = None
    uuid_alias: dict[str, str] = {}
    for row in rows_out:
        rtype = row.get("type")
        if rtype in ("user", "assistant") and last_conv_idx is not None and merged[last_conv_idx].get("type") == rtype:
            prev_row = merged[last_conv_idx]
            prev_msg = prev_row.get("message")
            cur_msg = row.get("message")
            if isinstance(prev_msg, dict) and isinstance(cur_msg, dict):
                prev_blks = _content_as_blocks(prev_msg.get("content"))
                cur_blks = _content_as_blocks(cur_msg.get("content"))
                if rtype == "user":
                    # Anthropic requires `tool_result` blocks before `text` blocks in a `user` message!
                    tr_blks = [b for b in (*prev_blks, *cur_blks) if b.get("type") == "tool_result"]
                    other_blks = [b for b in (*prev_blks, *cur_blks) if b.get("type") != "tool_result"]
                    prev_msg["content"] = tr_blks + other_blks
                else:
                    prev_msg["content"] = prev_blks + cur_blks
                if not row.get("isCompactSummary"):
                    prev_row.pop("isCompactSummary", None)
                    prev_row.pop("isVisibleInTranscriptOnly", None)
                if not row.get("isMeta"):
                    prev_row.pop("isMeta", None)
                old_u = str(row.get("uuid") or "")
                kept_u = str(prev_row.get("uuid") or "")
                if old_u and kept_u:
                    uuid_alias[old_u] = kept_u
                if isinstance(row.get("sourceToolAssistantUUID"), str) and not prev_row.get("sourceToolAssistantUUID"):
                    prev_row["sourceToolAssistantUUID"] = row["sourceToolAssistantUUID"]
                continue
        merged.append(row)
        if rtype in ("user", "assistant"):
            last_conv_idx = len(merged) - 1

    # Remap any `sourceToolAssistantUUID` that pointed at a coalesced assistant UUID
    if uuid_alias:
        for row in merged:
            stau = row.get("sourceToolAssistantUUID")
            if isinstance(stau, str) and stau in uuid_alias:
                row["sourceToolAssistantUUID"] = uuid_alias[stau]

    return merged


def compact_session(
    transcript_path: Path,
    *,
    keep_recent_turns: int | None = None,
    budget: float | None = None,
    query: str = "",
    drop_history: bool = True,
    timeout_total_s: float = 120.0,
) -> dict[str, Any]:
    """
    Mode B Instant Sunbeam Compact (True `omp`-style native Spotlight message pruning):
      - Always creates a brand-new forked session `<new_uuid>.jsonl` (original untouched!).
      - Ranks pre-tail regions/turns with Dual-Probe Spotlight (`focus` + `state`), then prunes
        the REAL native `user`/`assistant`/`tool_use`/`tool_result` JSONL rows in-place:
          * High-scoring turns & tool outputs stay 100% untouched verbatim in native message form.
          * Medium-scoring bulky blocks are folded in-place via `/v1/fold`.
          * Low-scoring tangents are atomically dropped or elided with a 1-line `sunbeam_recall` note.
          * Zero synthetic `[Sunbeam Verbatim Evidence]` walls or debug score headers!
      - Anchors a native `system:compact_boundary` (accurate `postTokens`) and chains clean
        fresh-UUID copies of the kept pruned history + verbatim preserved recent turns.
    """
    path = _validate_transcript_path(transcript_path)
    orig_sid = path.stem
    cfg, _ = load_effective_config()
    eff_keep = int(cfg["compact_keep_recent_turns"] if keep_recent_turns is None else keep_recent_turns)
    eff_budget = float(cfg["compact_budget"] if budget is None else budget)
    cfg_max_chars = int(cfg["compact_max_chars"])
    # Scale verbatim compact budget cleanly by context window (OMP parity: 256k chars / ~64k tok on 1M,
    # capped at 128k chars / ~32k tok on <=250k windows unless user lowered compact_max_chars further).
    try:
        from sunbeam_reload import _infer_context_window_from_transcript, load_context_window_hint  # noqa: E402

        ctx_w = load_context_window_hint(session_id=orig_sid) or _infer_context_window_from_transcript(str(path)) or 200_000
    except Exception:
        ctx_w = 200_000
    window_cap_chars = 256_000 if ctx_w >= 500_000 else min(128_000, max(32_000, int(ctx_w * 0.16) * 4))
    max_chars = min(cfg_max_chars, window_cap_chars) if cfg_max_chars == 256_000 else cfg_max_chars
    effort = str(cfg["effort"])
    req_timeout = max(45.0, min(90.0, float(cfg["timeout_ms"]) / 1000.0 * 2.0))

    t_start = time.monotonic()
    deadline = t_start + max(15.0, float(timeout_total_s))
    _, rows = _parse_jsonl_strict(path)
    active_chain, _ = _extract_active_chain(rows)
    if not active_chain:
        raise ValueError("Session transcript contains no active conversation turns.")

    chain_msg_tokens = max(1, sum(_estimate_row_message_chars(rows[i]) for i in active_chain) // 4)
    usage_tokens = _extract_usage_tokens(rows, active_chain=active_chain)
    pre_tokens = max(usage_tokens, chain_msg_tokens)
    turns, regions, doc_text, latest_goal, touched_files, tail_chain, actual_keep, superseded_reads = _extract_pre_tail_turns(
        rows, active_chain, eff_keep, summary_cap=max(max_chars, 64_000)
    )
    tool_uses: dict[str, tuple[str, dict[str, Any]]] = {}
    for r_idx in active_chain:
        r = rows[r_idx]
        if r.get("type") == "assistant" and isinstance(r.get("message"), dict):
            c = r["message"].get("content")
            if isinstance(c, list):
                for blk in c:
                    if isinstance(blk, dict) and blk.get("type") == "tool_use" and blk.get("id"):
                        tool_uses[str(blk["id"])] = (
                            str(blk.get("name") or ""),
                            blk.get("input") if isinstance(blk.get("input"), dict) else {},
                        )

    focus_query = redact_secret_text(
        f"Preserve all critical code edits, file paths, errors, architectural decisions, "
        f"and verbatim evidence needed to continue:\n{(query.strip() or latest_goal)[:1000]}"
    )

    rank_res: dict[str, Any] | None = None
    rank_stats: dict[str, Any] = {
        "ranking_mode": "chunk_fold",
        "granularity": "chunk",
        "turns_verbatim": 0,
        "turns_folded": 0,
        "turns_omitted": 0,
    }
    if len(turns) >= 2 or len(regions) >= 2:
        rank_res = _rank_units_dual_probe(
            turns,
            regions=regions,
            cfg=cfg,
            orig_sid=orig_sid,
            focus_query=focus_query,
            touched_files=touched_files,
            effort=effort,
            max_chars=max_chars,
            req_timeout=req_timeout,
            deadline=deadline,
        )
        if rank_res is not None:
            rank_stats = rank_res["stats"]

    pruned_pre_rows = _build_native_pruned_pre_tail(
        rows,
        turns,
        regions,
        tail_chain=tail_chain,
        tool_uses=tool_uses,
        rank_res=rank_res,
        cfg=cfg,
        orig_sid=orig_sid,
        focus_query=focus_query,
        eff_budget=eff_budget,
        effort=effort,
        max_chars=max_chars,
        req_timeout=req_timeout,
        deadline=deadline,
    )

    # Gather non-sidechain metadata from source session; anchor logicalParentUuid to active leaf
    meta: dict[str, Any] = {}
    meta_rows: list[dict[str, Any]] = []
    last_orig_uuid: str | None = str(rows[active_chain[-1]].get("uuid") or "") or None
    for r in rows:
        rtype = r.get("type")
        if r.get("uuid") and rtype in ("user", "assistant", "system") and not r.get("isSidechain"):
            for k in ("cwd", "entrypoint", "gitBranch", "slug", "version"):
                if r.get(k) is not None:
                    meta[k] = r[k]
        if rtype in ("mode", "permission-mode", "atis-latch", "tools-used", "cost-state", "ai-title", "custom-title"):
            meta_rows.append(dict(r))

    new_sid = str(uuid.uuid4())
    boundary_uuid = str(uuid.uuid4())
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    out_rows: list[dict[str, Any]] = []
    if drop_history:
        latest_by_type: dict[str, dict[str, Any]] = {}
        for mr in meta_rows:
            latest_by_type[str(mr.get("type"))] = mr
        for mr in latest_by_type.values():
            if "sessionId" in mr:
                mr["sessionId"] = new_sid
            if "session_id" in mr:
                mr["session_id"] = new_sid
            if mr.get("type") == "ai-title" and isinstance(mr.get("aiTitle"), str):
                if "Sunbeam" not in mr["aiTitle"]:
                    mr["aiTitle"] = f"{mr['aiTitle']} · Sunbeam"
            out_rows.append(mr)
    else:
        for r in rows:
            if str(r.get("type", "")).startswith("api-request") or r.get("type") == "last-prompt":
                continue
            rc = dict(r)
            if "sessionId" in rc:
                rc["sessionId"] = new_sid
            if "session_id" in rc:
                rc["session_id"] = new_sid
            out_rows.append(rc)

    base_meta = {
        "isSidechain": False,
        "cwd": meta.get("cwd", os.getcwd()),
        "entrypoint": meta.get("entrypoint", "cli"),
        "gitBranch": meta.get("gitBranch", ""),
        "slug": meta.get("slug", "sunbeam-compact"),
        "sessionId": new_sid,
        "timestamp": now_iso,
        "userType": "external",
        "version": meta.get("version", "2.1.356"),
    }

    tail_rows_raw: list[dict[str, Any]] = []
    for r_idx in tail_chain:
        r = rows[r_idx]
        rtype = r.get("type")
        if r.get("isSidechain"):
            continue
        if rtype not in ("user", "assistant", "attachment", "system"):
            continue
        if rtype == "system" and r.get("subtype") == "compact_boundary":
            continue
        tail_rows_raw.append(json.loads(json.dumps(r)))

    combined_native_rows = _sanitize_combined_native_chain([*pruned_pre_rows, *tail_rows_raw])
    post_tokens = max(200, sum(_estimate_row_message_chars(r) for r in combined_native_rows) // 4)
    elapsed_ms = int(round((time.monotonic() - t_start) * 1000.0))

    boundary = {
        **base_meta,
        "type": "system",
        "subtype": "compact_boundary",
        "uuid": boundary_uuid,
        "parentUuid": None,
        "logicalParentUuid": None if drop_history else last_orig_uuid,
        "content": "Conversation compacted",
        "level": "info",
        "compactMetadata": {
            "trigger": "manual",
            "preTokens": pre_tokens,
            "postTokens": post_tokens,
            "cumulativeDroppedTokens": max(0, pre_tokens - post_tokens),
            "durationMs": elapsed_ms,
            "preCompactDiscoveredTools": [],
            "preCompactArtifactReadVersions": [],
            "preCompactOrganizationsCoverStart": False,
        },
    }
    out_rows.append(boundary)

    # Chain fresh-UUID native rows: pruned pre-tail turns followed seamlessly by untouched recent turns!
    prev_uuid = boundary_uuid
    uuid_remap: dict[str, str] = {}
    for rc in combined_native_rows:
        old_u = str(rc.get("uuid") or "")
        new_u = str(uuid.uuid4())
        if old_u:
            uuid_remap[old_u] = new_u
        rc["uuid"] = new_u
        rc["parentUuid"] = prev_uuid
        if "logicalParentUuid" in rc:
            lpu = rc.get("logicalParentUuid")
            rc["logicalParentUuid"] = uuid_remap.get(lpu) if isinstance(lpu, str) else None
        if "sessionId" in rc:
            rc["sessionId"] = new_sid
        if "session_id" in rc:
            rc["session_id"] = new_sid
        # Strip stale pre-compact usage stamps so post-compact token estimators don't see old pre-compact counts!
        if isinstance(rc.get("message"), dict) and "usage" in rc["message"]:
            rc["message"].pop("usage", None)
        if "usage" in rc:
            rc.pop("usage", None)
        if isinstance(rc.get("sourceToolAssistantUUID"), str):
            mapped = uuid_remap.get(rc["sourceToolAssistantUUID"])
            if mapped:
                rc["sourceToolAssistantUUID"] = mapped
            elif drop_history:
                rc.pop("sourceToolAssistantUUID", None)
        out_rows.append(rc)
        prev_uuid = new_u

    est_saved = max(0, pre_tokens - post_tokens)
    save_pct = (100.0 * est_saved / pre_tokens) if pre_tokens > 0 else 0.0
    compact_title = (
        f"sunbeam -{save_pct:.0f}% ({_fmt_tok_short(pre_tokens)}→{_fmt_tok_short(post_tokens)})"
        if est_saved > 0
        else f"sunbeam-compact-{new_sid[:8]}"
    )
    out_rows.append(
        {
            "type": "custom-title",
            "customTitle": compact_title,
            "sessionId": new_sid,
        }
    )
    out_rows.append(
        {
            "type": "last-prompt",
            "leafUuid": prev_uuid,
            "sessionId": new_sid,
            "lastPrompt": (latest_goal or "Sunbeam compact")[:500],
        }
    )

    fork_path = path.parent / f"{new_sid}.jsonl"
    _write_jsonl_atomic(fork_path, [json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in out_rows])
    _write_session_badge(
        new_sid,
        kind="compact",
        saved_tokens=est_saved,
        pre_tokens=pre_tokens,
        post_tokens=post_tokens,
    )

    # Archive verbatim pre-compaction history in ~32 KB turn-aligned chunks (never middle-truncated!)
    # and link fork lineage in its own try block so `sunbeam_recall` is 100% lossless across compactions.
    cmp_cwd = str(meta.get("cwd") or "")
    try:
        if doc_text and doc_text.strip():
            hist_chunks = _split_lines_into_chunks(doc_text, max_chunk_chars=32_000)
            n_hc = len(hist_chunks)
            for ci, hc in enumerate(hist_chunks, 1):
                part_tag = f" part {ci}/{n_hc}" if n_hc > 1 else ""
                record_memory_artifact(
                    orig_sid,
                    kind="compacted_history",
                    label=f"Pre-compact history ({len(turns)} turns{part_tag} · {latest_goal[:70]})",
                    text=hc,
                    cwd=cmp_cwd,
                    tool_name="compact",
                    keep_tail=True,
                )
    except Exception:
        pass
    try:
        link_parent_session(new_sid, orig_sid, cwd=cmp_cwd)
    except Exception:
        pass

    record_stat(
        {
            "ts": round(time.time(), 1),
            "event": "sunbeam_compact",
            "pre_tokens": pre_tokens,
            "post_tokens": post_tokens,
            "est_tokens_saved": est_saved,
            "latency_ms": float(elapsed_ms),
        }
    )
    return {
        "ok": True,
        "mode": "compact",
        "session_id": orig_sid,
        "new_session_id": new_sid,
        "fork_path": str(fork_path),
        "pre_tokens": pre_tokens,
        "chain_msg_tokens": chain_msg_tokens,
        "post_tokens": post_tokens,
        "est_tokens_saved": est_saved,
        "preserved_turns": actual_keep,
        "touched_files": len(touched_files),
        "superseded_reads": superseded_reads,
        "ranking_mode": rank_stats["ranking_mode"],
        "granularity": rank_stats.get("granularity", "chunk"),
        "turns_verbatim": rank_stats["turns_verbatim"],
        "turns_folded": rank_stats["turns_folded"],
        "turns_omitted": rank_stats["turns_omitted"],
        "elapsed_ms": elapsed_ms,
        "resume_cmd": f"claude --resume {new_sid}",
    }


def list_backups() -> list[dict[str, Any]]:
    if not BACKUP_DIR.is_dir() or BACKUP_DIR.is_symlink():
        return []
    items: list[dict[str, Any]] = []
    for d in BACKUP_DIR.iterdir():
        if d.is_symlink() or not d.is_dir():
            continue
        raw = read_secure(d / "manifest.json", max_bytes=64 * 1024)
        if not raw:
            continue
        try:
            m = json.loads(raw)
            if isinstance(m, dict):
                items.append(m)
        except Exception:
            pass
    items.sort(key=lambda x: int(x.get("ts") or 0), reverse=True)
    return items


def restore_session(session_id: str, *, force: bool = False, as_fork: bool = False) -> dict[str, Any]:
    """
    Restores an in-place shaken session from its SHA-256-verified `.jsonl.gz` backup.
    When `as_fork=True` (used for restoring the currently active live session safely),
    unpacks into a brand-new fork UUID with rewritten `sessionId` so Claude Code can switch
    into it immediately via `/resume <new_sid>` with zero live-file mutation!
    """
    session_id = (session_id or "").strip().lower()
    if not _is_valid_uuid(session_id):
        raise ValueError("Specify a valid 36-character session UUID to restore.")
    sdir = BACKUP_DIR / session_hash(session_id)
    raw_manifest = read_secure(sdir / "manifest.json", max_bytes=64 * 1024)
    if not raw_manifest:
        raise FileNotFoundError(f"No Sunbeam backup found for session {session_id}.")
    manifest = json.loads(raw_manifest)
    if not isinstance(manifest, dict):
        raise RuntimeError("Backup manifest is malformed.")
    if manifest.get("session_id") != session_id:
        raise RuntimeError("Backup manifest session ID mismatch.")
    bak_name = str(manifest.get("backup_file") or "")
    if not bak_name or Path(bak_name).name != bak_name or not bak_name.endswith(".jsonl.gz"):
        raise RuntimeError("Backup manifest contains an invalid backup filename.")
    gz_path = (sdir / bak_name).resolve()
    if gz_path.parent != sdir.resolve():
        raise RuntimeError("Backup path escapes session backup directory.")

    lock_fd = _acquire_session_lock(session_id)
    if lock_fd is None:
        raise RuntimeError("Session is currently locked by an active Sunbeam operation.")
    try:
        target = _validate_transcript_path(Path(str(manifest.get("original_path") or "")))
        if target.stem != session_id:
            raise RuntimeError("Backup target filename does not match requested session ID.")
        if not as_fork and not force and (time.time() - os.lstat(target).st_mtime) < 30.0:
            raise RuntimeError("Session was modified <30s ago (looks active). Close Claude Code first or pass --force.")

        expected_size = int(manifest.get("bytes_before") or 0)
        max_uncompressed = min(max(expected_size, 0) + 4096, _MAX_TRANSCRIPT_BYTES)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(gz_path), flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise RuntimeError("Backup file is not a regular file.")
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                raise RuntimeError("Backup file is not owned by the current user.")
            with os.fdopen(fd, "rb") as raw_f:
                fd = -1
                with gzip.GzipFile(fileobj=raw_f, mode="rb") as gz:
                    orig_bytes = gz.read(max_uncompressed + 1)
            if len(orig_bytes) > max_uncompressed:
                raise RuntimeError("Backup exceeded expected uncompressed size limit.")
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

        actual_sha = hashlib.sha256(orig_bytes).hexdigest()
        if actual_sha != manifest.get("sha256_orig"):
            raise RuntimeError("Backup SHA-256 verification failed; refusing to restore.")
        lines = orig_bytes.decode("utf-8").splitlines()
        parsed_rows: list[dict[str, Any]] = []
        for ln in lines:
            if ln.strip():
                obj = json.loads(ln)
                if not isinstance(obj, dict):
                    raise RuntimeError("Backup contains non-object JSONL row.")
                parsed_rows.append(obj)

        if as_fork:
            new_sid = str(uuid.uuid4())
            out_lines: list[str] = []
            for row in parsed_rows:
                rc = dict(row)
                if "sessionId" in rc:
                    rc["sessionId"] = new_sid
                if "session_id" in rc:
                    rc["session_id"] = new_sid
                out_lines.append(json.dumps(rc, ensure_ascii=False, separators=(",", ":")))
            out_lines.append(
                json.dumps(
                    {
                        "type": "custom-title",
                        "customTitle": f"sunbeam-restore-{new_sid[:8]}",
                        "sessionId": new_sid,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
            fork_path = target.parent / f"{new_sid}.jsonl"
            _write_jsonl_atomic(fork_path, out_lines)
            return {
                "ok": True,
                "session_id": session_id,
                "new_session_id": new_sid,
                "as_fork": True,
                "restored_path": str(fork_path),
                "bytes": len(orig_bytes),
                "resume_cmd": f"claude --resume {new_sid}",
            }

        _write_jsonl_atomic(target, lines)
        return {
            "ok": True,
            "session_id": session_id,
            "new_session_id": session_id,
            "as_fork": False,
            "restored_path": str(target),
            "bytes": len(orig_bytes),
            "resume_cmd": f"claude --resume {session_id}",
        }
    finally:
        _release_session_lock(lock_fd)


def _pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _run_detached_exit_worker(args: argparse.Namespace) -> int:
    """Background worker spawned by `SessionEnd` — waits for verified Claude PID exit, then shakes in-place."""
    reason = str(args.reason or "").strip().lower()
    if reason not in _TRUE_EXIT_REASONS:
        return 0
    wait_pid = int(args.wait_pid or 0)
    if wait_pid <= 1:
        return 0
    tp = Path(args.transcript)
    if not tp.is_file() or tp.is_symlink():
        return 0

    deadline = time.monotonic() + 30.0
    while _pid_alive(wait_pid) and time.monotonic() < deadline:
        time.sleep(0.5)
    if _pid_alive(wait_pid):
        return 0

    # Settle window + validated idle mtime check to prevent racing a rapid resume
    time.sleep(2.0)
    try:
        validated_tp = _validate_transcript_path(tp)
        if (time.time() - os.lstat(validated_tp).st_mtime) < 2.0:
            return 0
        res = shake_session(validated_tp, mode="in_place", timeout_total_s=25.0)
        if res.get("ok") and int(res.get("folded_blocks") or 0) > 0 and args.cwd:
            write_secure(
                STATE_DIR / f"last_shake_{cwd_hash(args.cwd)}.json",
                json.dumps(
                    {
                        "session_id": res["session_id"],
                        "mode": "in_place",
                        "folded_blocks": res["folded_blocks"],
                        "est_tokens_saved": res["est_tokens_saved"],
                        "ts": time.time(),
                    }
                ),
            )
    except Exception:
        return 0
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="Sunbeam Transcript Shake & Instant Compact")
    sub = p.add_subparsers(dest="cmd", required=True)

    ew = sub.add_parser("exit-worker")
    ew.add_argument("--transcript", required=True)
    ew.add_argument("--wait-pid", type=int, default=0)
    ew.add_argument("--reason", default="")
    ew.add_argument("--cwd", default="")

    sh = sub.add_parser("shake")
    sh.add_argument("session", nargs="?", default="")
    sh.add_argument("--mode", choices=["estimate", "fork", "in_place"], default="fork")
    sh.add_argument("--keep-turns", type=int, default=None)
    sh.add_argument("--budget", type=float, default=None)
    sh.add_argument("--query", default="")

    cp = sub.add_parser("compact")
    cp.add_argument("session", nargs="?", default="")
    cp.add_argument("--keep-turns", type=int, default=None)
    cp.add_argument("--budget", type=float, default=None)
    cp.add_argument("--query", default="")
    cp.add_argument("--keep-history", action="store_true")

    args = p.parse_args()
    if args.cmd == "exit-worker":
        return _run_detached_exit_worker(args)
    if args.cmd == "shake":
        tp = resolve_transcript_path(args.session)
        print(
            json.dumps(
                shake_session(
                    tp,
                    mode=args.mode,
                    keep_recent_turns=args.keep_turns,
                    budget=args.budget,
                    query=args.query,
                ),
                indent=2,
            )
        )
        return 0
    if args.cmd == "compact":
        tp = resolve_transcript_path(args.session)
        print(
            json.dumps(
                compact_session(
                    tp,
                    keep_recent_turns=args.keep_turns,
                    budget=args.budget,
                    query=args.query,
                    drop_history=not args.keep_history,
                ),
                indent=2,
            )
        )
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
