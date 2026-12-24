#!/usr/bin/env python3
"""
Sunbeam Model-First Tool-Result Plumbing (pure Python 3 stdlib).

Keeps PostToolUse 100% model-first (zero heuristic JSON slicing, zero regex test-run bloating,
zero local line-hash dedup) while adding three lossless client-side capabilities around Sunbeam-1:
  1. Per-session Re-Ask Auto-Expand (`ShapeState`, flock-protected JSON in `STATE_DIR`):
       - Tracks folded `Read` line ranges + hashes of hidden lines so if Claude re-requests a
         previously folded range or hidden output, it automatically passes through verbatim.
       - Cleared automatically on `PostCompact` and `SessionEnd`.
  2. Verbatim Artifact Spillback (`CACHE_DIR/spills/<session_hash>/`, mode `0600`):
       - Saves exact line-addressable output whenever a non-file tool (`Bash`, `Grep`, `WebFetch`,
         external `mcp__*`) is folded by Sunbeam-1, embedding `Read(<spill_path>, offset, limit)`
         pointers in every fold marker. Zero orphaned spills; `O_DIRECTORY | O_NOFOLLOW` cleanup.
  3. Minimal Structural Plumbing:
       - Pretty-prints single-line minified JSON (`>=6 KB`, `<=2 MiB`) onto clean lines so
         Sunbeam-1 scores every object/field by attention instead of bypassing on line count.
       - Restores `diff --git` / `@@` hunk headers, Markdown `#` headings (on Markdown files),
         and `Grep` file headers around Sunbeam-selected lines.
       - Caps only pathological single-line blobs (`>2,000` chars, e.g. base64 / minified bundles)
         with exact 1-based spill offsets.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from sunbeam_client import (  # noqa: E402
    CACHE_DIR,
    LOCK_DIR,
    STATE_DIR,
    ensure_secure_dir,
    read_secure,
    session_hash,
    split_lines_lf,
    strip_ansi,
    write_secure,
)

SPILL_DIR = CACHE_DIR / "spills"
MAX_HIDDEN_HASHES = 6000
MAX_FOLDED_FILES = 200
MAX_RANGES_PER_FILE = 24
MAX_SPILL_FILES_PER_SESSION = 40
MAX_SPILL_BYTES_PER_SESSION = 20 * 1024 * 1024
MAX_SPILL_FILE_BYTES = 8 * 1024 * 1024
MAX_JSON_FORMAT_BYTES = 2 * 1024 * 1024
SPILL_TTL_SECS = 86400.0
STATE_TTL_SECS = 86400.0
PATHOLOGICAL_LINE_CAP = 2000

_LINE_NUM_PREFIX_RE = re.compile(r"^\s*\d+\s*(?:→|\||:|\t)\s?")
_TRIVIAL_LINE_RE = re.compile(r"^[\s{}\[\](),;:/\\*#=+-]*$")
_PASS_NOISE_RE = re.compile(
    r"^\s*(?:[✓√✔]|PASS(?:ED)?\b|ok\s+\S|test\s+\S+\s+\.\.\.\s+ok\b|\S+::\S+\s+PASSED\b)"
)
_MD_HEADING_RE = re.compile(r"^(#{1,4})\s+\S")
_MD_EXTS = frozenset({".md", ".mdx", ".markdown", ".rst", ".txt", ".adoc"})
_GREP_FILE_HDR_RE = re.compile(r"^[A-Za-z0-9_./\\-]+\.[A-Za-z0-9_+-]{1,12}$")


def _norm_line_hash(line: str) -> str:
    """Normalizes a line (stripping ANSI, line-number prefixes & whitespace) and returns a 16-hex hash."""
    clean = strip_ansi(line)
    s = _LINE_NUM_PREFIX_RE.sub("", clean).strip()
    if len(s) < 12 or _TRIVIAL_LINE_RE.fullmatch(s):
        return ""
    s = re.sub(r"\s+", " ", s)
    return hashlib.sha256(s.encode("utf-8", errors="ignore")).hexdigest()[:16]


def _state_path(session_id: str) -> Path:
    return STATE_DIR / f"shape_state_{session_hash(session_id)}.json"


def _acquire_state_lock(session_id: str) -> int | None:
    if not session_id or not ensure_secure_dir(LOCK_DIR):
        return None
    lp = LOCK_DIR / f"shape_{session_hash(session_id)}.lock"
    try:
        fd = os.open(str(lp), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
            os.close(fd)
            return None
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd
    except OSError:
        os.close(fd)
        return None


def _release_lock(fd: int | None) -> None:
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


def load_shape_state(session_id: str) -> dict[str, Any]:
    empty: dict[str, Any] = {"hidden": [], "folded_ranges": {}, "ts": time.time()}
    if not session_id:
        return empty
    raw = read_secure(_state_path(session_id), max_bytes=2 * 1024 * 1024, max_age_s=STATE_TTL_SECS)
    if not raw:
        return empty
    try:
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            return empty
        hidden = [str(x) for x in (obj.get("hidden") or []) if isinstance(x, str)][-MAX_HIDDEN_HASHES:]
        fr_raw = obj.get("folded_ranges")
        fr: dict[str, list[list[int]]] = {}
        if isinstance(fr_raw, dict):
            for k, v in list(fr_raw.items())[-MAX_FOLDED_FILES:]:
                if isinstance(k, str) and isinstance(v, list):
                    clean_r = [
                        [int(r[0]), int(r[1])]
                        for r in v[-MAX_RANGES_PER_FILE:]
                        if isinstance(r, list)
                        and len(r) == 2
                        and not isinstance(r[0], bool)
                        and not isinstance(r[1], bool)
                        and int(r[0]) > 0
                        and int(r[1]) >= int(r[0])
                    ]
                    if clean_r:
                        fr[k] = clean_r
        return {"hidden": hidden, "folded_ranges": fr, "ts": float(obj.get("ts") or time.time())}
    except Exception:
        return empty


def save_shape_state(session_id: str, state: dict[str, Any]) -> bool:
    if not session_id:
        return False
    payload = {
        "hidden": list(state.get("hidden") or [])[-MAX_HIDDEN_HASHES:],
        "folded_ranges": dict(list((state.get("folded_ranges") or {}).items())[-MAX_FOLDED_FILES:]),
        "ts": round(time.time(), 1),
    }
    return write_secure(_state_path(session_id), json.dumps(payload, separators=(",", ":")))


def _remove_spill_subdir_secure(parent_fd: int, subdir_name: str) -> None:
    """Safely unlinks regular files inside a user-owned spill subdir using `O_DIRECTORY | O_NOFOLLOW` + `dir_fd`."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    sub_fd = -1
    try:
        sub_fd = os.open(subdir_name, flags, dir_fd=parent_fd)
        st = os.fstat(sub_fd)
        if not stat.S_ISDIR(st.st_mode) or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
            return
        for entry in os.listdir(sub_fd):
            try:
                est = os.lstat(entry, dir_fd=sub_fd)
                if stat.S_ISREG(est.st_mode) and (not hasattr(os, "getuid") or est.st_uid == os.getuid()):
                    os.unlink(entry, dir_fd=sub_fd)
            except OSError:
                continue
    except OSError:
        return
    finally:
        if sub_fd >= 0:
            try:
                os.close(sub_fd)
            except OSError:
                pass
    try:
        os.rmdir(subdir_name, dir_fd=parent_fd)
    except OSError:
        pass


def clear_session_spills(session_id: str) -> None:
    if not session_id:
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    parent_fd = -1
    try:
        parent_fd = os.open(str(SPILL_DIR), flags)
        st = os.fstat(parent_fd)
        if not stat.S_ISDIR(st.st_mode) or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
            return
        _remove_spill_subdir_secure(parent_fd, session_hash(session_id))
    except OSError:
        return
    finally:
        if parent_fd >= 0:
            try:
                os.close(parent_fd)
            except OSError:
                pass


def clear_shape_state(session_id: str, *, clear_spills: bool = True) -> None:
    if not session_id:
        return
    try:
        _state_path(session_id).unlink(missing_ok=True)
    except OSError:
        pass
    if clear_spills:
        clear_session_spills(session_id)


def _append_bounded_unique(existing: list[str], new_items: list[str], cap: int) -> list[str]:
    seen_set = set(existing)
    out = list(existing)
    for h in new_items:
        if h and h not in seen_set:
            seen_set.add(h)
            out.append(h)
    return out[-cap:]


def _canon_file_key(file_path: str, cwd: str = "") -> str:
    if not file_path:
        return ""
    p = file_path.strip()
    if cwd and not os.path.isabs(p):
        p = os.path.join(cwd, p)
    try:
        return os.path.realpath(p)
    except OSError:
        return os.path.normpath(p)


def check_and_consume_read_reask(
    session_id: str,
    file_path: str,
    start_line: int,
    end_line: int,
    *,
    cwd: str = "",
) -> bool:
    """
    Returns True if `Read(file_path, start_line..end_line)` substantially overlaps a previously folded
    range for that file in this session, and clears that range so Claude immediately gets raw text.
    """
    if not session_id or not file_path:
        return False
    key = _canon_file_key(file_path, cwd=cwd)
    lock_fd = _acquire_state_lock(session_id)
    if lock_fd is None:
        return False
    try:
        st = load_shape_state(session_id)
        ranges = st["folded_ranges"].get(key)
        if not ranges:
            return False
        s_ln = max(1, int(start_line))
        e_ln = max(s_ln, int(end_line))
        req_len = e_ln - s_ln + 1
        min_overlap = min(20, max(1, int(req_len * 0.30)))
        remaining: list[list[int]] = []
        hit = False
        for r0, r1 in ranges:
            ov = min(e_ln, r1) - max(s_ln, r0) + 1
            contained = (s_ln >= r0 and e_ln <= r1) or (r0 >= s_ln and r1 <= e_ln)
            if ov >= min_overlap or (ov > 0 and contained):
                hit = True
            else:
                remaining.append([r0, r1])
        if hit:
            if remaining:
                st["folded_ranges"][key] = remaining
            else:
                st["folded_ranges"].pop(key, None)
            save_shape_state(session_id, st)
        return hit
    finally:
        _release_lock(lock_fd)


def is_content_reask(state: dict[str, Any], lines: list[str]) -> bool:
    """Returns True if >=45% of meaningful lines (min 10) match previously hidden lines (re-ask)."""
    hidden_set = set(state.get("hidden") or [])
    if not hidden_set:
        return False
    meaningful = 0
    hidden_hits = 0
    for ln in lines:
        h = _norm_line_hash(ln)
        if not h:
            continue
        meaningful += 1
        if h in hidden_set:
            hidden_hits += 1
    return meaningful >= 10 and hidden_hits >= 10 and (hidden_hits / meaningful) >= 0.45


def update_shape_state(
    session_id: str,
    *,
    shown_lines: list[str],
    hidden_lines: list[str],
    folded_file_path: str = "",
    folded_range: tuple[int, int] | None = None,
    cwd: str = "",
) -> None:
    """Atomically updates per-session hidden line hashes and folded file ranges under `flock`."""
    if not session_id:
        return
    shown_set = {h for h in (_norm_line_hash(ln) for ln in shown_lines) if h}
    hidden_h: list[str] = []
    for ln in hidden_lines:
        # Never treat passing test noise as hidden re-ask targets (so test re-runs stay folded cleanly)
        if _PASS_NOISE_RE.match(strip_ansi(ln)):
            continue
        h = _norm_line_hash(ln)
        if h and h not in shown_set:
            hidden_h.append(h)
    lock_fd = _acquire_state_lock(session_id)
    if lock_fd is None:
        return
    try:
        st = load_shape_state(session_id)
        if shown_set and st["hidden"]:
            st["hidden"] = [h for h in st["hidden"] if h not in shown_set]
        if hidden_h:
            st["hidden"] = _append_bounded_unique(st["hidden"], hidden_h, MAX_HIDDEN_HASHES)
        if folded_file_path and folded_range is not None:
            key = _canon_file_key(folded_file_path, cwd=cwd)
            r0, r1 = max(1, int(folded_range[0])), max(1, int(folded_range[1]))
            if r1 >= r0:
                cur = list(st["folded_ranges"].get(key) or [])
                cur.append([r0, r1])
                st["folded_ranges"][key] = cur[-MAX_RANGES_PER_FILE:]
        save_shape_state(session_id, st)
    finally:
        _release_lock(lock_fd)


def save_spill_artifact(session_id: str, tool_name: str, raw_text: str) -> str:
    """
    Saves exact line-addressable tool output to `SPILL_DIR/<session_hash>/...txt` (`0600`)
    so hidden lines remain 100% recoverable via `Read(<path>, offset, limit)`.
    """
    if not session_id or not raw_text:
        return ""
    if not ensure_secure_dir(SPILL_DIR):
        return ""
    sdir = SPILL_DIR / session_hash(session_id)
    if not ensure_secure_dir(sdir):
        return ""

    safe_tool = re.sub(r"[^a-zA-Z0-9_-]", "_", tool_name or "tool")[:24] or "tool"
    raw_bytes = raw_text.encode("utf-8", errors="replace")
    if len(raw_bytes) > MAX_SPILL_FILE_BYTES:
        cut = raw_bytes.rfind(b"\n", 0, MAX_SPILL_FILE_BYTES)
        raw_bytes = raw_bytes[: cut if cut > MAX_SPILL_FILE_BYTES // 2 else MAX_SPILL_FILE_BYTES]
    digest = hashlib.sha256(raw_bytes).hexdigest()[:10]
    fname = f"{int(time.time() * 1000)}_{safe_tool}_{digest}.txt"
    dst = sdir / fname

    tmp_path: Path | None = None
    fd = -1
    try:
        fd, tmp_name = tempfile.mkstemp(dir=str(sdir), prefix=".spill-", suffix=".tmp")
        tmp_path = Path(tmp_name)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            fd = -1
            f.write(raw_bytes)
        os.replace(tmp_path, dst)
    except OSError:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return ""

    try:
        entries: list[tuple[float, int, Path]] = []
        now = time.time()
        for p in sdir.iterdir():
            if p.suffix != ".txt":
                continue
            try:
                st = os.lstat(p)
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    continue
                if (now - st.st_mtime) > SPILL_TTL_SECS:
                    p.unlink(missing_ok=True)
                else:
                    entries.append((st.st_mtime, st.st_size, p))
            except OSError:
                continue
        entries.sort(key=lambda x: x[0], reverse=True)
        tot_b = 0
        for idx, (_, sz, p) in enumerate(entries):
            tot_b += sz
            if idx >= MAX_SPILL_FILES_PER_SESSION or tot_b > MAX_SPILL_BYTES_PER_SESSION:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
    except OSError:
        pass
    return str(dst)


def unlink_spill_artifact(spill_path: str) -> None:
    """Safely unlinks an unused/orphaned spill file if it resides inside `SPILL_DIR`."""
    if not spill_path:
        return
    try:
        p = Path(spill_path)
        root = SPILL_DIR.resolve()
        if root not in p.resolve().parents:
            return
        st = os.lstat(p)
        if stat.S_ISREG(st.st_mode) and (not hasattr(os, "getuid") or st.st_uid == os.getuid()):
            p.unlink(missing_ok=True)
    except OSError:
        pass


def prune_expired_spills() -> None:
    """Opportunistically cleans up expired session spill directories older than 24h using `O_DIRECTORY | O_NOFOLLOW`."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    parent_fd = -1
    now = time.time()
    try:
        parent_fd = os.open(str(SPILL_DIR), flags)
        st_root = os.fstat(parent_fd)
        if not stat.S_ISDIR(st_root.st_mode) or (hasattr(os, "getuid") and st_root.st_uid != os.getuid()):
            return
        for name in os.listdir(parent_fd):
            try:
                st = os.lstat(name, dir_fd=parent_fd)
                if not stat.S_ISDIR(st.st_mode) or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
                    continue
                if (now - st.st_mtime) > SPILL_TTL_SECS:
                    _remove_spill_subdir_secure(parent_fd, name)
            except OSError:
                continue
    except OSError:
        pass
    finally:
        if parent_fd >= 0:
            try:
                os.close(parent_fd)
            except OSError:
                pass


def _format_json_array_one_per_line(arr: list[Any], indent: str = "") -> list[str]:
    """Renders each JSON array element as 1 atomic line (unless huge >1600 chars) for line-level attention."""
    out = [f"{indent}["]
    n = len(arr)
    for i, item in enumerate(arr):
        comma = "," if i + 1 < n else ""
        compact = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
        if len(compact) <= 1600:
            out.append(f"{indent}  {compact}{comma}")
        else:
            pretty = json.dumps(item, indent=2, ensure_ascii=False)
            p_lines = split_lines_lf(pretty)
            for j, pl in enumerate(p_lines):
                suf = comma if j + 1 == len(p_lines) else ""
                out.append(f"{indent}  {pl}{suf}")
    out.append(f"{indent}]")
    return out


def format_json_for_model(raw_text: str, *, min_chars: int = 6000) -> str | None:
    """
    Formats compact/single-line JSON (`min_chars <= len <= 2 MiB`) so Sunbeam-1 `/v1/fold` can
    score every record and field by attention instead of bypassing on line count:
      - Top-level arrays (`[...]`): 1 compact JSON object per line (atomic record-level scoring!).
      - Enveloped API objects (`{"items": [...], "meta": ...}`): 1 compact JSON object per line
        for every large list field (`>= 12` items), preserving sibling envelope keys.
      - General objects: `indent=2`.
    """
    s = raw_text.strip()
    if len(s) < min_chars or len(s) > MAX_JSON_FORMAT_BYTES or not s or s[0] not in "[{":
        return None
    try:
        parsed = json.loads(s)
        if isinstance(parsed, list) and len(parsed) >= 12:
            if len(parsed) > 20_000 and all(not isinstance(x, (dict, list)) for x in parsed[:64]):
                return None
            formatted = "\n".join(_format_json_array_one_per_line(parsed))
        elif isinstance(parsed, dict) and any(isinstance(v, list) and len(v) >= 12 for v in parsed.values()):
            lines_out = ["{"]
            items = list(parsed.items())
            for idx, (k, v) in enumerate(items):
                comma = "," if idx + 1 < len(items) else ""
                k_json = json.dumps(k, ensure_ascii=False)
                is_huge_prim_list = (
                    isinstance(v, list)
                    and len(v) > 20_000
                    and all(not isinstance(x, (dict, list)) for x in v[:64])
                )
                if isinstance(v, list) and len(v) >= 12 and not is_huge_prim_list:
                    arr_lines = _format_json_array_one_per_line(v, indent="  ")
                    lines_out.append(f"  {k_json}: {arr_lines[0].lstrip()}")
                    lines_out.extend(arr_lines[1:-1])
                    lines_out.append(f"{arr_lines[-1]}{comma}")
                else:
                    v_compact = json.dumps(v, ensure_ascii=False, separators=(",", ":"))
                    if len(v_compact) > 1600 and isinstance(v, (dict, list)) and not is_huge_prim_list:
                        p_lines = split_lines_lf(json.dumps(v, indent=2, ensure_ascii=False))
                        lines_out.append(f"  {k_json}: {p_lines[0]}")
                        for j, pl in enumerate(p_lines[1:], 1):
                            suf = comma if j + 1 == len(p_lines) else ""
                            lines_out.append(f"  {pl}{suf}")
                    else:
                        lines_out.append(f"  {k_json}: {v_compact}{comma}")
            lines_out.append("}")
            formatted = "\n".join(lines_out)
        else:
            formatted = json.dumps(parsed, indent=2, ensure_ascii=False)
    except (ValueError, TypeError, RecursionError):
        return None
    if len(formatted) > min(8 * 1024 * 1024, max(len(s) * 4, 256 * 1024)):
        return None
    return formatted if len(split_lines_lf(formatted)) >= 14 else None


def _is_markdown_like(file_path: str, lines: list[str]) -> bool:
    if file_path:
        ext = os.path.splitext(file_path)[1].lower()
        if ext:
            return ext in _MD_EXTS
    code_markers = sum(
        1 for ln in lines[:80]
        if re.match(r"^\s*(?:def |class |import |from |#!/|export |function |pub fn |const )", ln)
    )
    return code_markers == 0


def restore_structural_headers(
    lines: list[str],
    keep_mask: list[bool],
    *,
    file_path: str = "",
    tool_name: str = "",
) -> list[bool]:
    """
    Ensures every Sunbeam-selected line retains its enclosing `diff --git` / `+++` / `---` / `@@`
    hunk header, Markdown `#` heading ancestry (on Markdown files), or `Grep` file header.
    """
    out = list(keep_mask)
    cur_diff_file: list[int] = []
    cur_hunk: int = -1
    md_stack: dict[int, int] = {}
    cur_grep_hdr: int = -1
    allow_md = _is_markdown_like(file_path, lines)
    is_grep = tool_name == "Grep"

    for i, raw_ln in enumerate(lines):
        ln = strip_ansi(raw_ln)
        if ln.startswith("diff --git "):
            cur_diff_file = [i]
            cur_hunk = -1
        elif cur_diff_file and cur_hunk < 0 and (ln.startswith("--- ") or ln.startswith("+++ ")):
            if len(cur_diff_file) < 3:
                cur_diff_file.append(i)
        elif ln.startswith("@@ "):
            cur_hunk = i

        if allow_md:
            m_md = _MD_HEADING_RE.match(ln)
            if m_md:
                lvl = len(m_md.group(1))
                md_stack[lvl] = i
                for deeper in [k for k in md_stack if k > lvl]:
                    md_stack.pop(deeper, None)

        if is_grep and _GREP_FILE_HDR_RE.match(ln.strip()):
            cur_grep_hdr = i

        if out[i]:
            for idx in cur_diff_file:
                out[idx] = True
            if cur_hunk >= 0:
                out[cur_hunk] = True
            for idx in md_stack.values():
                out[idx] = True
            if cur_grep_hdr >= 0:
                out[cur_grep_hdr] = True
    return out


def _cap_pathological_line(ln: str, max_line_chars: int, spill_path: str, orig_line_no: int | None) -> tuple[str, bool]:
    if (
        max_line_chars < 400
        or len(ln) <= max_line_chars
        or ln.startswith(("[Sunbeam ·", "[showing ", "[... ", "[omitted ", "[superseded ", "[capped ", "... ["))
    ):
        return ln, False
    keep_head = max(200, max_line_chars - 120)
    extra = len(ln) - keep_head
    if spill_path and orig_line_no is not None:
        return f"{ln[:keep_head]} … [+{extra} chars · Read({spill_path}, offset={orig_line_no}, limit=1)]", True
    if spill_path:
        return f"{ln[:keep_head]} … [+{extra} chars · Read({spill_path})]", True
    return f"{ln[:keep_head]} … [+{extra} chars truncated]", True


def cap_long_lines(
    text: str,
    *,
    max_line_chars: int = PATHOLOGICAL_LINE_CAP,
    spill_path: str = "",
    raw_offsets: bool = True,
) -> tuple[str, int]:
    """Caps only truly pathological single-line blobs (`> max_line_chars`, default 2000 chars)."""
    if max_line_chars < 400 or not text:
        return text, 0
    out: list[str] = []
    capped = 0
    for idx, ln in enumerate(split_lines_lf(text), start=1):
        new_ln, did = _cap_pathological_line(ln, max_line_chars, spill_path, idx if raw_offsets else None)
        out.append(new_ln)
        if did:
            capped += 1
    return "\n".join(out), capped


def render_masked_lines(
    lines: list[str],
    keep_mask: list[bool],
    *,
    spill_path: str = "",
    start_line: int = 1,
    include_line_numbers: bool = False,
    max_line_chars: int = PATHOLOGICAL_LINE_CAP,
) -> tuple[str, list[str], list[str]]:
    """
    Renders Sunbeam-selected `lines` according to `keep_mask`, bridging 1–2 line gaps cleanly,
    capping only pathological >2000-char lines with exact 1-based spill offsets, and emitting
    counted fold markers pointing to `spill_path` when present.
    """
    n = len(lines)
    mask = list(keep_mask)
    i = 0
    while i < n:
        if mask[i]:
            i += 1
            continue
        j = i
        while j < n and not mask[j]:
            j += 1
        if (j - i) <= 2:
            for k in range(i, j):
                mask[k] = True
        i = j

    out: list[str] = []
    shown: list[str] = []
    hidden: list[str] = []
    i = 0
    while i < n:
        if mask[i]:
            ln = lines[i]
            shown.append(ln)
            orig_ln = start_line + i
            disp_ln, _ = _cap_pathological_line(ln, max_line_chars, spill_path, orig_ln if spill_path else None)
            out.append(f"{orig_ln}\u2192{disp_ln}" if include_line_numbers else disp_ln)
            i += 1
        else:
            j = i
            while j < n and not mask[j]:
                hidden.append(lines[j])
                j += 1
            count = j - i
            s_off = start_line + i
            if spill_path:
                out.append(f"... [{count} lines folded · Read({spill_path}, offset={s_off}, limit={count})] ...")
            elif include_line_numbers:
                out.append(f"... [{count} lines folded · lines {s_off}-{s_off + count - 1}] ...")
            else:
                out.append(f"... [{count} lines folded] ...")
            i = j
    return "\n".join(out), shown, hidden


def keep_mask_from_fold_response(
    lines: list[str],
    res: dict[str, Any],
    budget: float,
    *,
    dynamic_prob: bool = True,
    ev_threshold: float = 0.12,
    dep_threshold: float = 0.20,
    strong_ev_threshold: float = 0.25,
    hunk_radius: int = 2,
    preserve_json_envelope: bool = True,
) -> list[bool] | None:
    """
    Builds a boolean `keep_mask` aligned 1:1 with `lines` from `/v1/fold` `scores`/`kept_indices`.

    When `dynamic_prob=True` and calibrated per-line `evidence_prob` scores are present with a
    clear high-confidence hit (`max_ev >= 0.45`), treats `budget` as a CEILING rather than a
    fixed padding floor: keeps lines where `evidence_prob >= 0.12` or `dependency_prob >= 0.20`
    plus a `±2` hunk radius around strong hits (`evidence_prob >= 0.25`), preventing Sunbeam-1's
    calibrated signal from being padded with `p = 0.002` noise lines!
    """
    n = len(lines)
    if n == 0 or not isinstance(res, dict):
        return None
    mask = [False] * n
    kept_idx = res.get("kept_indices")
    if isinstance(kept_idx, list) and kept_idx:
        any_set = False
        for idx in kept_idx:
            if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < n:
                mask[idx] = True
                any_set = True
        if any_set:
            return mask

    scores = res.get("line_scores") or res.get("scores")
    if isinstance(scores, list) and scores:
        if isinstance(scores[0], dict):
            ev_map: dict[int, float] = {}
            dep_map: dict[int, float] = {}
            srv_kept: set[int] = set()
            has_ev_field = False
            for e in scores:
                if not isinstance(e, dict):
                    continue
                lidx = e.get("line")
                if not isinstance(lidx, int) or isinstance(lidx, bool) or not (0 <= lidx < n):
                    continue
                if e.get("kept") is True:
                    srv_kept.add(lidx)
                raw_ev = e.get("evidence_prob")
                if raw_ev is not None:
                    has_ev_field = True
                    try:
                        fv = float(raw_ev)
                        ev_map[lidx] = fv if math.isfinite(fv) else 0.0
                    except (TypeError, ValueError):
                        ev_map[lidx] = 0.0
                else:
                    raw_sc = e.get("score")
                    try:
                        fv = float(raw_sc or 0.0)
                        ev_map[lidx] = fv if math.isfinite(fv) else 0.0
                    except (TypeError, ValueError):
                        ev_map[lidx] = 0.0
                raw_dep = e.get("dependency_prob")
                if raw_dep is not None:
                    try:
                        dv = float(raw_dep)
                        dep_map[lidx] = dv if math.isfinite(dv) else 0.0
                    except (TypeError, ValueError):
                        dep_map[lidx] = 0.0

            # Probability-driven dynamic budgeting when Sunbeam-1 has clear calibrated hits!
            max_ev = max(ev_map.values(), default=0.0) if has_ev_field else 0.0
            if dynamic_prob and has_ev_field and max_ev >= 0.45:
                selected: set[int] = set()
                for idx, ev in ev_map.items():
                    dep = dep_map.get(idx, 0.0)
                    if ev >= ev_threshold or dep >= dep_threshold:
                        selected.add(idx)
                    if ev >= strong_ev_threshold:
                        for d in range(-hunk_radius, hunk_radius + 1):
                            nb = idx + d
                            if 0 <= nb < n:
                                selected.add(nb)
                # Preserve opening structural envelope (e.g. JSON `{` / `"key": [` or top header)
                if preserve_json_envelope:
                    for head_i in range(min(3, n)):
                        h_ln = lines[head_i].strip()
                        if h_ln in ("{", "[") or h_ln.endswith(("{", "[")) or dep_map.get(head_i, 0.0) >= 0.05:
                            selected.add(head_i)
                    if n > 1 and lines[-1].strip() in ("}", "]", "},", "],"):
                        selected.add(n - 1)

                ceil_k = max(8, min(n, int(round(n * max(0.05, min(0.95, float(budget)))))))
                if len(selected) > ceil_k:
                    ranked_sel = sorted(
                        selected,
                        key=lambda i: (
                            -max(ev_map.get(i, 0.0), 0.85 * dep_map.get(i, 0.0)),
                            -(1 if i in srv_kept else 0),
                            i,
                        ),
                    )[:ceil_k]
                    selected = set(ranked_sel)

                if len(selected) >= min(3, n):
                    for idx in selected:
                        mask[idx] = True
                    return mask

            if srv_kept:
                for idx in srv_kept:
                    mask[idx] = True
                return mask
            if ev_map:
                k = max(1, min(n, int(round(n * max(0.05, min(0.95, float(budget)))))))
                top_idx = sorted(ev_map.keys(), key=lambda i: (-ev_map[i], i))[:k]
                for idx in top_idx:
                    mask[idx] = True
                return mask
            return None
        if len(scores) == n:
            float_scores: list[float] = []
            for v in scores:
                try:
                    fv = float(v or 0.0)
                    if not math.isfinite(fv):
                        fv = 0.0
                except (TypeError, ValueError):
                    fv = 0.0
                float_scores.append(fv)
            k = max(1, min(n, int(round(n * max(0.05, min(0.95, float(budget)))))))
            top_idx = sorted(range(n), key=lambda i: (-float_scores[i], i))[:k]
            for idx in top_idx:
                mask[idx] = True
            return mask
    return None
