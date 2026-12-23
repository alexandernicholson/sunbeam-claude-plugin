#!/usr/bin/env python3
"""
Sunbeam Infinite Lossless Working Memory (pure Python 3 stdlib).

Persists verbatim tool spills and pre-compaction turns in a per-session, content-addressed,
0600-protected memory bank under `CACHE_DIR/memory/`, preserving parent→child lineage across
`/sunbeam:compact` and `/sunbeam:shake` forks as well as recent sessions per workspace `cwd`.

Enables `sunbeam_recall(query, scope="session"|"repo")` to pack archived spills and compacted
history into ONE Sunbeam-1 `/v1/fold` pass and recover exact verbatim lines from hours earlier.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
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
    cwd_hash,
    ensure_secure_dir,
    read_secure,
    session_hash,
    split_lines_lf,
    write_secure,
)

MEMORY_DIR = CACHE_DIR / "memory"
MEMORY_BLOBS_DIR = MEMORY_DIR / "blobs"
MEMORY_SESSIONS_DIR = MEMORY_DIR / "sessions"
MEMORY_CWD_DIR = MEMORY_DIR / "cwd"

MEMORY_TTL_SECS = 7 * 86400.0
MAX_BLOB_BYTES = 2 * 1024 * 1024
MAX_MANIFEST_ENTRIES = 160
MAX_LINEAGE_DEPTH = 12
MAX_CWD_SESSIONS = 12
MAX_PACK_CHARS = 240_000
MAX_ENTRY_CHARS_IN_PACK = 48_000

_HEX_HASH_RE = re.compile(r"^[0-9a-f]{16,64}$")


def _is_valid_hex_hash(val: Any) -> bool:
    return isinstance(val, str) and bool(_HEX_HASH_RE.fullmatch(val))


def _ensure_memory_dirs() -> bool:
    return (
        ensure_secure_dir(MEMORY_DIR)
        and ensure_secure_dir(MEMORY_BLOBS_DIR)
        and ensure_secure_dir(MEMORY_SESSIONS_DIR)
        and ensure_secure_dir(MEMORY_CWD_DIR)
    )


def _acquire_lock(name: str) -> int | None:
    if not ensure_secure_dir(LOCK_DIR):
        return None
    safe = re.sub(r"[^a-zA-Z0-9_.-]", "_", name)[:64] or "mem"
    lp = LOCK_DIR / f"mem_{safe}.lock"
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


def _manifest_path(sid_hash: str) -> Path | None:
    if not _is_valid_hex_hash(sid_hash):
        return None
    return MEMORY_SESSIONS_DIR / f"{sid_hash}.json"


def _cwd_index_path(cwd: str) -> Path:
    return MEMORY_CWD_DIR / f"{cwd_hash(cwd)}.json"


def _blob_path(digest: str) -> Path | None:
    if not _is_valid_hex_hash(digest):
        return None
    return MEMORY_BLOBS_DIR / f"{digest}.txt"


def _write_blob_atomic(text: str, *, keep_tail: bool = False) -> tuple[str, int, int] | None:
    """Stores `text` content-addressed under `MEMORY_BLOBS_DIR/<sha256[:24]>.txt` (0600)."""
    if not text or not _ensure_memory_dirs():
        return None
    raw = text.encode("utf-8", errors="replace")
    if len(raw) > MAX_BLOB_BYTES:
        if keep_tail:
            tail = raw[-MAX_BLOB_BYTES:]
            nl = tail.find(b"\n")
            raw = tail[nl + 1 :] if 0 <= nl < MAX_BLOB_BYTES // 4 else tail
        else:
            cut = raw.rfind(b"\n", 0, MAX_BLOB_BYTES)
            raw = raw[: cut if cut > MAX_BLOB_BYTES // 2 else MAX_BLOB_BYTES]
    digest = hashlib.sha256(raw).hexdigest()[:24]
    dst = _blob_path(digest)
    if dst is None:
        return None
    n_lines = raw.count(b"\n") + (1 if raw else 0)
    try:
        st = os.lstat(dst)
        if stat.S_ISREG(st.st_mode) and (not hasattr(os, "getuid") or st.st_uid == os.getuid()):
            try:
                os.utime(dst, None)
            except OSError:
                pass
            return digest, len(raw), n_lines
    except OSError:
        pass

    tmp_path: Path | None = None
    fd = -1
    try:
        fd, tmp_name = tempfile.mkstemp(dir=str(MEMORY_BLOBS_DIR), prefix=".blob-", suffix=".tmp")
        tmp_path = Path(tmp_name)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            fd = -1
            f.write(raw)
        os.replace(tmp_path, dst)
        return digest, len(raw), n_lines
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
        return None


def _read_manifest_by_hash(sid_hash: str) -> dict[str, Any]:
    empty: dict[str, Any] = {"parents": [], "entries": [], "ts": time.time()}
    mp = _manifest_path(sid_hash)
    if mp is None:
        return empty
    raw = read_secure(mp, max_age_s=MEMORY_TTL_SECS, max_bytes=2 * 1024 * 1024)
    if not raw:
        return empty
    try:
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            return empty
        parents = [p for p in (obj.get("parents") or []) if _is_valid_hex_hash(p)][:MAX_LINEAGE_DEPTH]
        entries = [
            e for e in (obj.get("entries") or [])
            if isinstance(e, dict) and _is_valid_hex_hash(e.get("digest"))
        ][-MAX_MANIFEST_ENTRIES:]
        return {"parents": parents, "entries": entries, "ts": float(obj.get("ts") or time.time())}
    except Exception:
        return empty


def _touch_cwd_index(cwd: str, sid_hash: str) -> None:
    if not cwd or not _is_valid_hex_hash(sid_hash) or not _ensure_memory_dirs():
        return
    ch = cwd_hash(cwd)
    lfd = _acquire_lock(f"cwd_{ch}")
    if lfd is None:
        return
    try:
        p = _cwd_index_path(cwd)
        sessions: list[str] = []
        raw = read_secure(p, max_age_s=MEMORY_TTL_SECS, max_bytes=256 * 1024)
        if raw:
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict) and isinstance(obj.get("sessions"), list):
                    sessions = [s for s in obj["sessions"] if _is_valid_hex_hash(s)]
            except Exception:
                sessions = []
        sessions = [s for s in sessions if s != sid_hash]
        sessions.append(sid_hash)
        sessions = sessions[-MAX_CWD_SESSIONS:]
        write_secure(p, json.dumps({"sessions": sessions, "ts": round(time.time(), 1)}, separators=(",", ":")))
    finally:
        _release_lock(lfd)


def _remove_from_cwd_index(cwd: str, sid_hash: str) -> None:
    if not cwd or not _is_valid_hex_hash(sid_hash) or not _ensure_memory_dirs():
        return
    ch = cwd_hash(cwd)
    lfd = _acquire_lock(f"cwd_{ch}")
    if lfd is None:
        return
    try:
        p = _cwd_index_path(cwd)
        raw = read_secure(p, max_age_s=MEMORY_TTL_SECS, max_bytes=256 * 1024)
        if not raw:
            return
        obj = json.loads(raw)
        if not isinstance(obj, dict) or not isinstance(obj.get("sessions"), list):
            return
        sessions = [s for s in obj["sessions"] if _is_valid_hex_hash(s) and s != sid_hash]
        write_secure(p, json.dumps({"sessions": sessions, "ts": round(time.time(), 1)}, separators=(",", ":")))
    except Exception:
        pass
    finally:
        _release_lock(lfd)


def unlink_session_memory(session_id: str, *, cwd: str = "") -> None:
    """Removes a discarded fork's memory manifest and cwd index entry so unused forks never pollute repo index."""
    if not session_id:
        return
    sh = session_hash(session_id)
    mp = _manifest_path(sh)
    if mp is not None:
        lfd = _acquire_lock(f"sid_{sh}")
        try:
            mp.unlink(missing_ok=True)
        except OSError:
            pass
        finally:
            _release_lock(lfd)
    if cwd:
        _remove_from_cwd_index(cwd, sh)


def record_memory_artifact(
    session_id: str,
    *,
    kind: str,
    label: str,
    text: str,
    cwd: str = "",
    tool_name: str = "",
    spill_path: str = "",
    keep_tail: bool = False,
) -> str:
    """
    Records a verbatim artifact (folded tool output, compacted turns, shaken tool outputs)
    into the session's lossless memory bank. Preserves original chronological slot on duplicate
    digests so `sunbeam_recall` keeps a stable Prefix-KV cache prefix.
    """
    if not session_id or not text or len(text.strip()) < 80:
        return ""
    stored = _write_blob_atomic(text, keep_tail=keep_tail)
    if stored is None:
        return ""
    digest, n_bytes, n_lines = stored
    sh = session_hash(session_id)
    mp = _manifest_path(sh)
    if mp is None:
        return digest
    lfd = _acquire_lock(f"sid_{sh}")
    if lfd is None:
        return digest
    try:
        m = _read_manifest_by_hash(sh)
        entries: list[dict[str, Any]] = list(m["entries"])
        safe_label = re.sub(r"\s+", " ", (label or kind or "artifact").strip())[:160]
        # Preserve existing chronological slot on duplicate digest (keeps Prefix-KV prefix invariant!)
        existing_idx = next((i for i, e in enumerate(entries) if e.get("digest") == digest), None)
        if existing_idx is not None:
            if spill_path and not entries[existing_idx].get("spill_path"):
                entries[existing_idx]["spill_path"] = spill_path[:512]
        else:
            entry: dict[str, Any] = {
                "ts": round(time.time(), 1),
                "kind": str(kind or "artifact")[:32],
                "tool": str(tool_name or "")[:40],
                "label": safe_label,
                "digest": digest,
                "bytes": n_bytes,
                "lines": n_lines,
            }
            if spill_path:
                entry["spill_path"] = spill_path[:512]
            entries.append(entry)
        m["entries"] = entries[-MAX_MANIFEST_ENTRIES:]
        m["ts"] = round(time.time(), 1)
        write_secure(mp, json.dumps(m, separators=(",", ":")))
    finally:
        _release_lock(lfd)
    if cwd:
        _touch_cwd_index(cwd, sh)
    return digest


def link_parent_session(child_session_id: str, parent_session_id: str, *, cwd: str = "") -> bool:
    """Links a compacted/shaken child fork to its parent's memory bank lineage."""
    if not child_session_id or not parent_session_id or child_session_id == parent_session_id:
        return False
    if not _ensure_memory_dirs():
        return False
    child_h = session_hash(child_session_id)
    parent_h = session_hash(parent_session_id)
    mp = _manifest_path(child_h)
    if mp is None or not _is_valid_hex_hash(parent_h):
        return False
    lfd = _acquire_lock(f"sid_{child_h}")
    if lfd is None:
        return False
    try:
        m = _read_manifest_by_hash(child_h)
        parents = [p for p in m["parents"] if p != parent_h]
        parents.insert(0, parent_h)
        m["parents"] = parents[:MAX_LINEAGE_DEPTH]
        m["ts"] = round(time.time(), 1)
        ok = write_secure(mp, json.dumps(m, separators=(",", ":")))
    finally:
        _release_lock(lfd)
    if cwd:
        # Touch parent first, then child so child remains newest in the repo CWD index!
        _touch_cwd_index(cwd, parent_h)
        _touch_cwd_index(cwd, child_h)
    return ok


def _collect_session_hashes(session_id: str, *, scope: str = "session", cwd: str = "") -> list[str]:
    """Returns ordered validated session hashes to scan (newest/closest first, cycle-safe BFS across lineage)."""
    ordered: list[str] = []
    seen: set[str] = set()

    def _walk_lineage(start_h: str) -> None:
        if not _is_valid_hex_hash(start_h):
            return
        queue = [start_h]
        depth = 0
        while queue and depth < MAX_LINEAGE_DEPTH:
            nxt: list[str] = []
            for h in queue:
                if not _is_valid_hex_hash(h) or h in seen:
                    continue
                seen.add(h)
                ordered.append(h)
                m = _read_manifest_by_hash(h)
                for p in m.get("parents") or []:
                    if _is_valid_hex_hash(p) and p not in seen:
                        nxt.append(p)
            queue = nxt
            depth += 1

    if session_id:
        _walk_lineage(session_hash(session_id))

    if scope == "repo" and cwd:
        raw = read_secure(_cwd_index_path(cwd), max_age_s=MEMORY_TTL_SECS, max_bytes=256 * 1024)
        if raw:
            try:
                obj = json.loads(raw)
                sids = obj.get("sessions") if isinstance(obj, dict) else None
                if isinstance(sids, list):
                    for sh in reversed(sids):
                        if _is_valid_hex_hash(sh):
                            _walk_lineage(sh)
            except Exception:
                pass
    return ordered


def _splice_body_line_aligned(body: str, max_chars: int, digest: str) -> tuple[str, bool]:
    """Head+tail splices `body` strictly on newline boundaries when exceeding `max_chars`."""
    if len(body) <= max_chars:
        return body, False
    head_lim = max(1000, max_chars // 3)
    tail_lim = max(1000, max_chars - head_lim - 96)
    h_cut = body.rfind("\n", 0, head_lim)
    head = body[: h_cut if h_cut > head_lim // 2 else head_lim]
    t_start = max(len(head), len(body) - tail_lim)
    t_nl = body.find("\n", t_start)
    tail = body[t_nl + 1 :] if 0 <= t_nl < len(body) - 100 else body[t_start:]
    return f"{head}\n... [middle omitted in pack · blob {digest}] ...\n{tail}", True


def load_memory_pack(
    session_id: str,
    *,
    scope: str = "session",
    cwd: str = "",
    max_chars: int = MAX_PACK_CHARS,
    kinds: set[str] | None = None,
) -> tuple[str, list[dict[str, Any]], int]:
    """
    Packs archived verbatim artifacts across the session lineage (or repo) into a single
    line-indexed document for one-shot Sunbeam-1 `/v1/fold` recall.

    Returns `(packed_doc, section_map, total_entries_available)` where each `section_map` item is:
      `{"start_line", "end_line", "header_line", "body_start_line", "entry", "trimmed", "blob_path"}`
    """
    sid_hashes = _collect_session_hashes(session_id, scope=scope, cwd=cwd)
    if not sid_hashes:
        return "", [], 0

    all_entries: list[dict[str, Any]] = []
    seen_digests: set[str] = set()
    for sh in sid_hashes:
        m = _read_manifest_by_hash(sh)
        for e in reversed(m.get("entries") or []):
            dig = str(e.get("digest") or "")
            if not _is_valid_hex_hash(dig) or dig in seen_digests:
                continue
            if kinds and str(e.get("kind") or "") not in kinds:
                continue
            seen_digests.add(dig)
            all_entries.append(e)

    # Sort newest first to select what fits within `cap`, then render chronologically (oldest → newest)
    all_entries.sort(key=lambda e: float(e.get("ts") or 0.0), reverse=True)
    if not all_entries:
        return "", [], 0

    cap = max(8_000, min(600_000, int(max_chars)))
    chosen: list[tuple[dict[str, Any], list[str], bool, str]] = []
    used_chars = 0
    live_avail = 0
    n_entries = len(all_entries)

    for idx_e, e in enumerate(all_entries):
        dig = str(e.get("digest") or "")
        bp = _blob_path(dig)
        if bp is None:
            continue
        body = read_secure(bp, max_age_s=MEMORY_TTL_SECS, max_bytes=MAX_BLOB_BYTES)
        if not body:
            continue
        live_avail += 1
        rem_headroom = cap - used_chars - 280
        if rem_headroom < 1200:
            if chosen:
                continue
            rem_headroom = max(2000, cap - 280)
        # Allow large entries to use remaining headroom when few entries exist instead of blindly chopping at 48 KB
        remaining_items = max(1, n_entries - idx_e)
        fair_share = max(MAX_ENTRY_CHARS_IN_PACK, rem_headroom // min(remaining_items, 4))
        entry_cap = min(rem_headroom, fair_share)
        body_out, was_trimmed = _splice_body_line_aligned(body, entry_cap, dig)
        hdr_est = len(str(e.get("label") or "")) + len(str(e.get("kind") or "")) + len(str(e.get("tool") or "")) + 72
        need = len(body_out) + hdr_est
        if used_chars + need > cap and chosen:
            continue
        chosen.append((e, split_lines_lf(body_out), was_trimmed, str(bp)))
        used_chars += need
        if used_chars >= cap:
            break

    if not chosen:
        return "", [], 0

    # Reverse first so equal-ts chunks (e.g. part 1/N..N/N) sort in true chronological order (oldest → newest)!
    chosen.reverse()
    chosen.sort(key=lambda tup: float(tup[0].get("ts") or 0.0))

    doc_lines: list[str] = []
    sections: list[dict[str, Any]] = []
    for e, blines, was_trimmed, bp_str in chosen:
        hdr_idx = len(doc_lines)
        ts_val = float(e.get("ts") or 0.0)
        ts_str = time.strftime("%H:%M:%S", time.localtime(ts_val)) if ts_val > 0 else "00:00:00"
        kind = str(e.get("kind") or "memory")
        tool = str(e.get("tool") or "")
        label = str(e.get("label") or "")
        tag = f"{kind}:{tool}" if tool else kind
        hdr = f"=== MEMORY [{tag}] {ts_str} · {label} ({len(blines)} lines) ==="
        doc_lines.append(hdr)
        body_start = len(doc_lines)
        doc_lines.extend(blines)
        end_idx = len(doc_lines) - 1
        sections.append(
            {
                "header_line": hdr_idx,
                "body_start_line": body_start,
                "start_line": hdr_idx,
                "end_line": end_idx,
                "entry": e,
                "trimmed": was_trimmed,
                "blob_path": bp_str,
            }
        )
        doc_lines.append("")

    return "\n".join(doc_lines), sections, live_avail


def prune_expired_memory() -> None:
    """Opportunistically deletes expired memory manifests/indexes and unreferenced blobs (>7 days)."""
    if not _ensure_memory_dirs():
        return
    now = time.time()
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)

    # 1) Prune expired manifests & cwd indexes, collecting digests referenced by live manifests
    live_digests: set[str] = set()
    for d, collect_refs in ((MEMORY_SESSIONS_DIR, True), (MEMORY_CWD_DIR, False)):
        dfd = -1
        try:
            dfd = os.open(str(d), flags)
            st_d = os.fstat(dfd)
            if not stat.S_ISDIR(st_d.st_mode) or (hasattr(os, "getuid") and st_d.st_uid != os.getuid()):
                continue
            for name in os.listdir(dfd):
                try:
                    st = os.lstat(name, dir_fd=dfd)
                    if not stat.S_ISREG(st.st_mode) or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
                        continue
                    if (now - st.st_mtime) > MEMORY_TTL_SECS:
                        os.unlink(name, dir_fd=dfd)
                    elif collect_refs and name.endswith(".json"):
                        sh = name[:-5]
                        m = _read_manifest_by_hash(sh)
                        for e in m.get("entries") or []:
                            dig = e.get("digest")
                            if _is_valid_hex_hash(dig):
                                live_digests.add(dig)
                except OSError:
                    continue
        except OSError:
            continue
        finally:
            if dfd >= 0:
                try:
                    os.close(dfd)
                except OSError:
                    pass

    # 2) Prune expired blobs ONLY when no live manifest still references them
    dfd = -1
    try:
        dfd = os.open(str(MEMORY_BLOBS_DIR), flags)
        st_d = os.fstat(dfd)
        if stat.S_ISDIR(st_d.st_mode) and (not hasattr(os, "getuid") or st_d.st_uid == os.getuid()):
            for name in os.listdir(dfd):
                try:
                    st = os.lstat(name, dir_fd=dfd)
                    if not stat.S_ISREG(st.st_mode) or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
                        continue
                    dig = name[:-4] if name.endswith(".txt") else ""
                    if (now - st.st_mtime) > MEMORY_TTL_SECS and dig not in live_digests:
                        os.unlink(name, dir_fd=dfd)
                except OSError:
                    continue
    except OSError:
        pass
    finally:
        if dfd >= 0:
            try:
                os.close(dfd)
            except OSError:
                pass
