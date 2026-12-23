#!/usr/bin/env python3
"""
Sunbeam Stateful Tool-Result Shaping Engine (pure Python 3 stdlib).

Brings `omp`-grade tool-output shaping to stock Claude Code via `PostToolUse`:
  1. Per-session `ShapeState` (flock-protected JSON in `STATE_DIR`):
       - Tracks normalized hashes of lines already shown to Claude -> collapses repeated unchanged
         runs (`[... N lines already shown earlier ...]`) across calls.
       - Tracks hashes of lines hidden by our cuts + folded file line ranges -> automatically
         detects re-asks (re-reading a folded range or re-running a command targeting hidden lines)
         and passes them through 100% raw so Claude never fights the compressor.
  2. Artifact Spillback (`CACHE_DIR/spills/<session_hash>/`):
       - Saves exact raw verbatim output whenever a non-file tool (`Bash`, `Grep`, `WebFetch`,
         external `mcp__*`) is folded or capped, and emits exact `Read(<spill_path>, offset, limit)`
         pointers so zero lines are ever permanently lost. Cleaned up on `SessionEnd` and `PostCompact`.
  3. Domain-Specific Shapers around `Sunbeam-1`:
       - Test & lint run shaper (`pytest`, `cargo test`, `jest`, `vitest`, `go test`, `rspec`,
         `mypy`, `ruff`, `tsc`, etc.): pins failure blocks (`-2/+6` context), stack traces, diffs,
         summaries, and tail 6 lines 100% verbatim while folding passing noise.
       - Structural header restoration: keeps enclosing `diff --git` / `@@` hunks, Markdown
         `#`/`##`/`###` headings (on Markdown files), and `grep` file headers.
       - Structured JSON dump compactor: collapses repetitive large JSON arrays (`>=20` items)
         with strict size/depth/node caps, preserving schema, head/tail samples, and spill pointer.
       - 400-character long-line cap with exact 1-based spill offsets.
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
MAX_SEEN_HASHES = 6000
MAX_HIDDEN_HASHES = 6000
MAX_FOLDED_FILES = 200
MAX_RANGES_PER_FILE = 24
MAX_SPILL_FILES_PER_SESSION = 40
MAX_SPILL_BYTES_PER_SESSION = 20 * 1024 * 1024
MAX_SPILL_FILE_BYTES = 8 * 1024 * 1024
MAX_JSON_DUMP_BYTES = 2 * 1024 * 1024
MAX_JSON_COMPACT_NODES = 50_000
SPILL_TTL_SECS = 86400.0
STATE_TTL_SECS = 86400.0
DEFAULT_LINE_CAP = 400

_LINE_NUM_PREFIX_RE = re.compile(r"^\s*\d+\s*(?:→|\||:|\t)\s?")
_TRIVIAL_LINE_RE = re.compile(r"^[\s{}\[\](),;:/\\*#=+-]*$")
_TEST_CMD_RE = re.compile(
    r"\b(?:pytest|py\.test|unittest|cargo\s+(?:test|nextest|clippy|check)|"
    r"npm\s+test|pnpm\s+test|yarn\s+test|bun\s+test|jest|vitest|mocha|"
    r"go\s+test|rspec|bundle\s+exec\s+rspec|rails\s+test|"
    r"eslint|ruff|mypy|pyright|tsc|flake8|golangci-lint|ctest|xcodebuild\s+test)\b",
    re.IGNORECASE,
)
_TEST_OUT_SIGN_RE = re.compile(
    r"(?:^=+\s*(?:FAILURES|ERRORS|test session starts|short test summary)\s*=+$|"
    r"^\s*Test Files\s+\d|^\s*Tests\s+\d+\s+(?:failed|passed)|"
    r"\b\d+\s+passed\b[^\n]{0,80}\b\d+\s+(?:failed|error)|"
    r"^test result:\s*(?:ok|FAILED)\.)",
    re.MULTILINE,
)
_FAIL_LINE_RE = re.compile(
    r"\b(?:FAIL(?:ED|URE|S)?|ERRORS?|Error|Errno|Exception|Traceback|AssertionError|"
    r"assert(?:ion)?|Expected|Received|panicked|panic:|Timeout|timed out)\b|"
    r"\berror(?:\[[A-Za-z0-9_-]+\])?:|"
    r"[×✗✕]|^E\s+|^>\s+|^\s+at\s+\S+|\.(?:py|ts|tsx|js|jsx|rs|go|rb|c|cc|cpp|m|mm):\d+"
)
_PURE_WARNING_RE = re.compile(
    r"^\s*(?:warnings? summary|(?:\d+\s+)?warnings?\b|DeprecationWarning|UserWarning|FutureWarning|PendingDeprecationWarning)",
    re.IGNORECASE,
)
_PASS_NOISE_RE = re.compile(
    r"^\s*(?:[✓√✔]|PASS(?:ED)?\b|ok\s+\S|test\s+\S+\s+\.\.\.\s+ok\b|\S+::\S+\s+PASSED\b)"
)
_SUMMARY_LINE_RE = re.compile(
    r"\b\d+\s+(?:passed|failed|skipped|errors?|xfailed|warnings?|tests?)\b|"
    r"Test Files|^\s*Tests\s+\d|Duration|^=+.*=+$|^test result:|exit code",
    re.IGNORECASE,
)
_DIFF_HEADER_RE = re.compile(r"^(?:diff --git |---\s|\+\+\+\s|@@\s)")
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


def _is_structural_line(line: str) -> bool:
    clean = strip_ansi(line)
    return bool(_DIFF_HEADER_RE.match(clean) or _MD_HEADING_RE.match(clean) or clean.startswith("[Sunbeam ·"))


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
    empty: dict[str, Any] = {"seen": [], "hidden": [], "folded_ranges": {}, "ts": time.time()}
    if not session_id:
        return empty
    raw = read_secure(_state_path(session_id), max_bytes=2 * 1024 * 1024, max_age_s=STATE_TTL_SECS)
    if not raw:
        return empty
    try:
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            return empty
        seen = [str(x) for x in (obj.get("seen") or []) if isinstance(x, str)][-MAX_SEEN_HASHES:]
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
        return {"seen": seen, "hidden": hidden, "folded_ranges": fr, "ts": float(obj.get("ts") or time.time())}
    except Exception:
        return empty


def save_shape_state(session_id: str, state: dict[str, Any]) -> bool:
    if not session_id:
        return False
    payload = {
        "seen": list(state.get("seen") or [])[-MAX_SEEN_HASHES:],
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
    range for that file in this session, and clears the folded range so Claude immediately gets raw text.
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
    """
    Returns True if a non-test tool output is a genuine re-ask of previously hidden content:
      - >=45% of meaningful lines (min 10) match previously hidden lines, OR
      - >=90% of meaningful lines match previously seen+hidden lines with >=12 hidden lines
        (exact repeat of a previously folded output).
    """
    hidden_set = set(state.get("hidden") or [])
    if not hidden_set:
        return False
    seen_set = set(state.get("seen") or [])
    meaningful = 0
    hidden_hits = 0
    known_hits = 0
    for ln in lines:
        h = _norm_line_hash(ln)
        if not h:
            continue
        meaningful += 1
        if h in hidden_set:
            hidden_hits += 1
            known_hits += 1
        elif h in seen_set:
            known_hits += 1
    if meaningful < 10 or hidden_hits < 10:
        return False
    if (hidden_hits / meaningful) >= 0.45:
        return True
    return hidden_hits >= 12 and (known_hits / meaningful) >= 0.90


def update_shape_state(
    session_id: str,
    *,
    shown_lines: list[str],
    hidden_lines: list[str],
    folded_file_path: str = "",
    folded_range: tuple[int, int] | None = None,
    cwd: str = "",
    exclude_pass_noise_from_hidden: bool = False,
) -> None:
    """Atomically updates per-session seen/hidden line hashes and folded file ranges under `flock`."""
    if not session_id:
        return
    shown_h = [h for h in (_norm_line_hash(ln) for ln in shown_lines) if h]
    hidden_h: list[str] = []
    for ln in hidden_lines:
        if exclude_pass_noise_from_hidden and _PASS_NOISE_RE.match(strip_ansi(ln)):
            continue
        h = _norm_line_hash(ln)
        if h:
            hidden_h.append(h)
    lock_fd = _acquire_state_lock(session_id)
    if lock_fd is None:
        return
    try:
        st = load_shape_state(session_id)
        if shown_h:
            st["seen"] = _append_bounded_unique(st["seen"], shown_h, MAX_SEEN_HASHES)
        seen_set = set(st["seen"])
        if st["hidden"]:
            st["hidden"] = [h for h in st["hidden"] if h not in seen_set]
        if hidden_h:
            # Never re-insert lines already in `seen` into `hidden` (prevents fold<->raw oscillation!)
            fresh_hidden = [h for h in hidden_h if h not in seen_set]
            if fresh_hidden:
                st["hidden"] = _append_bounded_unique(st["hidden"], fresh_hidden, MAX_HIDDEN_HASHES)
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
    Saves verbatim raw tool output to `SPILL_DIR/<session_hash>/...txt` (`0600`) so hidden
    lines remain 100% recoverable via `Read(<path>, offset, limit)`.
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

    # Prune per-session spill count & total bytes (best-effort)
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


def is_test_or_lint_run(command: str, text: str) -> bool:
    if command and _TEST_CMD_RE.search(command):
        return True
    return bool(_TEST_OUT_SIGN_RE.search(strip_ansi(text[:12000])))


def compute_test_run_pin_mask(lines: list[str]) -> list[bool]:
    """
    Pins failure blocks (-2/+6 context), stack traces, diffs, summaries, and tail 6 lines
    100% verbatim for test/lint runs (ANSI-safe, handles pytest/cargo/jest/go test/mypy/tsc).
    """
    n = len(lines)
    keep = [False] * n
    in_fail = False
    fail_streak = 0
    pinned_fail_blocks = 0
    max_fail_lines = max(24, int(n * 0.35))
    fail_lines_used = 0
    for i, raw_ln in enumerate(lines):
        ln = strip_ansi(raw_ln)
        if re.match(
            r"^=+\s*(?:FAILURES|ERRORS)\s*=+$|^⎯+\s*Failed Tests|^FAIL\s|^\s*FAIL\s|"
            r"^_{3,}\s+\S|^-{4}\s+\S.*stdout\s+-{4}$|^failures:$",
            ln,
        ):
            in_fail = True
            fail_streak = 0
        elif re.match(
            r"^=+\s*(?:short test summary|warnings summary|\d+\s+(?:passed|failed))|^\s*Test Files\s|^\s*Tests\s+\d",
            ln,
        ) or _PASS_NOISE_RE.match(ln):
            in_fail = False
        if in_fail:
            fail_streak += 1
            if fail_streak <= 45 and fail_lines_used < max_fail_lines:
                if not keep[i]:
                    keep[i] = True
                    fail_lines_used += 1
            else:
                in_fail = False
        if _DIFF_HEADER_RE.match(ln) or _SUMMARY_LINE_RE.search(ln):
            keep[i] = True
        if _FAIL_LINE_RE.search(ln) and not _PASS_NOISE_RE.match(ln) and not _PURE_WARNING_RE.match(ln):
            if fail_lines_used < max_fail_lines and pinned_fail_blocks < 16:
                pinned_fail_blocks += 1
                for k in range(max(0, i - 2), min(n, i + 7)):
                    if not keep[k]:
                        keep[k] = True
                        fail_lines_used += 1
    for i in range(max(0, n - 6), n):
        keep[i] = True
    return keep


def _is_markdown_like(file_path: str, lines: list[str]) -> bool:
    if file_path:
        ext = os.path.splitext(file_path)[1].lower()
        if ext:
            return ext in _MD_EXTS
    # Heuristic when no file path: allow Markdown headings only if input doesn't look like Python/Shell/YAML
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
    Ensures every kept line retains its enclosing `diff --git` / `+++` / `---` / `@@` hunk header,
    Markdown `#`/`##`/`###` heading ancestry (on Markdown-like inputs), or `grep` file header.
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


def _cap_single_line(ln: str, max_line_chars: int, spill_path: str, orig_line_no: int | None) -> tuple[str, bool]:
    if max_line_chars < 120 or len(ln) <= max_line_chars or ln.startswith("[Sunbeam ·") or ln.startswith("... ["):
        return ln, False
    keep_head = max(80, max_line_chars - 60)
    extra = len(ln) - keep_head
    if spill_path and orig_line_no is not None:
        return f"{ln[:keep_head]} … [+{extra} chars · Read({spill_path}, offset={orig_line_no}, limit=1)]", True
    if spill_path:
        return f"{ln[:keep_head]} … [+{extra} chars · Read({spill_path})]", True
    return f"{ln[:keep_head]} … [+{extra} chars truncated]", True


def render_masked_lines(
    lines: list[str],
    keep_mask: list[bool],
    *,
    spill_path: str = "",
    start_line: int = 1,
    include_line_numbers: bool = False,
    max_line_chars: int = DEFAULT_LINE_CAP,
) -> tuple[str, list[str], list[str]]:
    """
    Renders `lines` according to `keep_mask`, bridging 1–2 line gaps cleanly, capping >400-char
    lines with exact 1-based raw spill offsets, and emitting counted fold markers for hidden runs >=3.
    Returns `(rendered_text, shown_lines, hidden_lines)`.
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
            disp_ln, _ = _cap_single_line(ln, max_line_chars, spill_path, orig_ln if spill_path else None)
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
            else:
                out.append(f"... [{count} lines folded · lines {s_off}-{s_off + count - 1}] ...")
            i = j
    return "\n".join(out), shown, hidden


def collapse_already_seen(
    lines: list[str],
    seen_hashes: set[str],
    *,
    min_run: int = 6,
) -> tuple[list[str], int, list[str]]:
    """
    Collapses contiguous runs (`>= min_run`) of lines whose normalized hashes are already in
    `seen_hashes` into a single marker, while never collapsing structural headers or omission markers
    and never erasing 100% of content.
    Returns `(new_lines, collapsed_line_count, collapsed_lines)`.
    """
    if not seen_hashes or len(lines) < min_run:
        return lines, 0, []
    n = len(lines)
    is_seen = [False] * n
    for i, ln in enumerate(lines):
        if ln.lstrip().startswith("... [") or _is_structural_line(ln):
            continue
        h = _norm_line_hash(ln)
        if h and h in seen_hashes:
            is_seen[i] = True

    out: list[str] = []
    collapsed = 0
    collapsed_lines: list[str] = []
    i = 0
    while i < n:
        if not is_seen[i]:
            out.append(lines[i])
            i += 1
            continue
        j = i
        while j < n and is_seen[j]:
            j += 1
        run_len = j - i
        if run_len >= min_run:
            out.append(f"... [{run_len} unchanged lines already shown earlier] ...")
            collapsed += run_len
            collapsed_lines.extend(lines[i:j])
        else:
            out.extend(lines[i:j])
        i = j
    if collapsed > 0 and not any(ln.strip() and not ln.lstrip().startswith("... [") for ln in out):
        return lines, 0, []
    return out, collapsed, collapsed_lines


def cap_long_lines(
    text: str,
    *,
    max_line_chars: int = DEFAULT_LINE_CAP,
    spill_path: str = "",
    raw_offsets: bool = True,
) -> tuple[str, int]:
    """
    Caps pathological single lines (`> max_line_chars`) while leaving normal lines and banners untouched.
    Only emits `offset=N` when `raw_offsets=True` (1:1 alignment with `spill_path`).
    Returns `(capped_text, num_capped_lines)`.
    """
    if max_line_chars < 120 or not text:
        return text, 0
    out: list[str] = []
    capped = 0
    for idx, ln in enumerate(split_lines_lf(text), start=1):
        new_ln, did = _cap_single_line(ln, max_line_chars, spill_path, idx if raw_offsets else None)
        out.append(new_ln)
        if did:
            capped += 1
    return "\n".join(out), capped


def compact_json_dump(raw_text: str, *, spill_path: str = "", min_chars: int = 8000, min_items: int = 20) -> str | None:
    """
    Losslessly compacts massive structured JSON arrays/objects (`min_chars <= len <= 2 MiB`)
    keeping schema, first 3 items, last 2 items, and a pointer to `spill_path`, with strict
    depth (`<=6`) and visited-node (`<=50k`) safety bounds.
    """
    s = raw_text.strip()
    if len(s) < min_chars or len(s) > MAX_JSON_DUMP_BYTES or not s or s[0] not in "[{":
        return None
    try:
        parsed = json.loads(s)
    except Exception:
        return None

    nodes = 0

    def _compact_node(node: Any, depth: int = 0) -> Any:
        nonlocal nodes
        nodes += 1
        if nodes > MAX_JSON_COMPACT_NODES or depth > 6:
            if isinstance(node, list):
                return f"... [{len(node)} nested JSON items · Read({spill_path})]" if spill_path else f"... [{len(node)} nested JSON items]"
            if isinstance(node, dict):
                return f"... [nested JSON object with {len(node)} keys]"
            if isinstance(node, str) and len(node) > 400:
                return node[:320] + f" … [+{len(node) - 320} chars]"
            return node
        if isinstance(node, list) and len(node) >= min_items:
            omitted = len(node) - 5
            marker = (
                f"... [{omitted} omitted JSON items · Read({spill_path})]"
                if spill_path
                else f"... [{omitted} omitted JSON items]"
            )
            return [_compact_node(x, depth + 1) for x in node[:3]] + [marker] + [_compact_node(x, depth + 1) for x in node[-2:]]
        if isinstance(node, list):
            return [_compact_node(x, depth + 1) for x in node]
        if isinstance(node, dict):
            if len(node) > 60:
                items = list(node.items())
                trimmed = {k: _compact_node(v, depth + 1) for k, v in items[:20]}
                trimmed["__sunbeam_omitted_keys__"] = f"{len(items) - 20} more keys"
                return trimmed
            return {k: _compact_node(v, depth + 1) for k, v in node.items()}
        if isinstance(node, str) and len(node) > 600:
            return node[:400] + f" … [+{len(node) - 400} chars]"
        return node

    try:
        compacted = _compact_node(parsed)
        out = json.dumps(compacted, indent=2, ensure_ascii=False)
    except (RecursionError, ValueError, TypeError):
        return None
    if len(out) >= int(len(raw_text) * 0.65):
        return None
    return out


def keep_mask_from_fold_response(lines: list[str], res: dict[str, Any], budget: float) -> list[bool] | None:
    """
    Builds a boolean `keep_mask` aligned 1:1 with `lines` from `/v1/fold` `kept_indices` or
    `scores`/`line_scores` (supporting both dict rows and float arrays, guarding `bool` & `NaN`).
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
            any_kept = False
            for e in scores:
                if (
                    isinstance(e, dict)
                    and e.get("kept") is True
                    and isinstance(e.get("line"), int)
                    and not isinstance(e.get("line"), bool)
                ):
                    lidx = e["line"]
                    if 0 <= lidx < n:
                        mask[lidx] = True
                        any_kept = True
            if any_kept:
                return mask
            scored_pairs: list[tuple[float, int]] = []
            for e in scores:
                if (
                    isinstance(e, dict)
                    and isinstance(e.get("line"), int)
                    and not isinstance(e.get("line"), bool)
                    and 0 <= e["line"] < n
                ):
                    val = e.get("evidence_prob") if e.get("evidence_prob") is not None else e.get("score")
                    try:
                        fv = float(val or 0.0)
                        if not math.isfinite(fv):
                            fv = 0.0
                    except (TypeError, ValueError):
                        fv = 0.0
                    scored_pairs.append((fv, e["line"]))
            if scored_pairs:
                k = max(1, min(n, int(round(n * max(0.05, min(0.95, float(budget)))))))
                scored_pairs.sort(key=lambda x: (-x[0], x[1]))
                for _, idx in scored_pairs[:k]:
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
