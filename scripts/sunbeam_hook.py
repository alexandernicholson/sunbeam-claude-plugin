#!/usr/bin/env python3
"""
Sunbeam Context-Folding Hooks for Claude Code (zero external dependencies — pure Python 3 stdlib).

Highest-ROI lifecycle hooks (all configurable via `/sunbeam:config` or `SUNBEAM_*` env vars):
  1. `UserPromptSubmit` (`prompt`)
     Captures the latest user intent per `session_id` in a per-user 0700 state directory.
  2. `PostToolUse` (`post-tool` on `Bash|Read|Grep`)
     Context-aware & adaptive folding via `POST /v1/fold`:
       - Measures active context tokens from `transcript_path` (latest assistant `message.usage`,
         falling back to file size only if absent — accurate across `/compact` & base64 images!).
       - Tightens budget & min_lines automatically once context crosses `high_context_tokens`.
       - Folds `Bash` `stdout` and `stderr` independently, preserves `Read`/`Grep` schemas,
         bypasses explicit `Read(offset, limit)` zoom-ins, and preserves 100% prompt-cache hits.
  3. `PreCompact` (`pre-compact`) + `SessionStart[compact]` (`post-compact`)
     Sunbeam Compaction Anchor: tail-reads the transcript right before compaction, folds verbatim
     high-signal evidence lines via Sunbeam `/v1/fold`, and re-injects them right after compaction.
  4. `SessionEnd` (`session-end`)
     Cleans up per-session temporary state files cleanly.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from sunbeam_config import load_effective_config, normalize_base_url, request_headers

CACHE_DIR = Path.home() / ".cache" / "sunbeam-claude-plugin"
STATE_DIR = CACHE_DIR / "state"
STATS_FILE = CACHE_DIR / "stats.jsonl"

MAX_FOLD_RESP_BYTES = 4 * 1024 * 1024
MAX_TRANSCRIPT_TAIL_BYTES = 4 * 1024 * 1024
MAX_USAGE_TAIL_BYTES = 256 * 1024
ANCHOR_TTL_SECS = 900  # 15 minutes
STATS_MAX_LINES = 2500
STATS_KEEP_LINES = 2000


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevents cross-origin 3xx redirects from leaking Authorization / x-session-id headers."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect blocked ({msg})", headers, fp)


_HTTP_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def request_error(exc: Exception) -> str:
    """Fixed diagnostics: never render remote bodies, reason phrases, URLs or credentials."""
    if isinstance(exc, urllib.error.HTTPError):
        code = exc.code
        # Older Python releases skip the response wrapper when there is no body.
        if exc.fp is not None:
            exc.close()
        errors = {
            401: "HTTP 401: Check SUNBEAM_API_KEY or the saved API key.",
            403: "HTTP 403: Ask your administrator to grant Sunbeam access.",
            404: "HTTP 404: Check SUNBEAM_URL and its endpoint prefix.",
            405: "HTTP 405: Check SUNBEAM_URL points to the Sunbeam endpoint.",
            429: "HTTP 429: Rate limit reached. Wait before trying again.",
        }
        if 300 <= code < 400:
            return "Redirect blocked. Set SUNBEAM_URL to the final endpoint directly."
        return errors.get(code, "Sunbeam request failed. Check the endpoint and server availability.")
    return "Sunbeam request failed. Check SUNBEAM_URL, credentials, and network connectivity."


def _debug(cfg: dict[str, Any], msg: str) -> None:
    if cfg.get("debug"):
        sys.stderr.write(f"[sunbeam-hook] {msg}\n")


def _session_hash(session_id: str) -> str:
    return hashlib.sha256((session_id or "default").encode("utf-8", errors="ignore")).hexdigest()[:24]


def _ensure_secure_dir(path: Path) -> bool:
    """Ensures `path` is a real directory owned by the current user with `0700` permissions."""
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return False
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return False
        if (st.st_mode & 0o077) != 0:
            os.chmod(path, 0o700)
            st = os.lstat(path)
            if (st.st_mode & 0o077) != 0:
                return False
        return True
    except OSError:
        return False


def _session_state_path(session_id: str) -> Path:
    return STATE_DIR / f"session_{_session_hash(session_id)}.json"


def _compact_anchor_path(session_id: str) -> Path:
    return STATE_DIR / f"compact_{_session_hash(session_id)}.txt"


def _write_secure(path: Path, text: str) -> bool:
    if not _ensure_secure_dir(path.parent):
        return False
    tmp: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
        tmp = Path(tmp_name)
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
        return True
    except OSError:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return False


def _read_secure(path: Path, max_age_s: float | None = None) -> str | None:
    if not _ensure_secure_dir(path.parent):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return None
        if max_age_s is not None and (time.time() - st.st_mtime) > max_age_s:
            return None
        with os.fdopen(fd, "r", encoding="utf-8", errors="ignore") as f:
            fd = -1
            return f.read()
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _save_session_prompt(session_id: str, prompt: str) -> None:
    if not prompt or not prompt.strip() or not session_id:
        return
    payload = {"prompt": prompt.strip()[:2000], "ts": time.time()}
    _write_secure(_session_state_path(session_id), json.dumps(payload))


def _load_session_prompt(session_id: str) -> str:
    if not session_id:
        return ""
    raw = _read_secure(_session_state_path(session_id))
    if not raw:
        return ""
    try:
        data = json.loads(raw)
        return str(data.get("prompt") or "").strip() if isinstance(data, dict) else ""
    except Exception:
        return ""


def _record_stat(rec: dict[str, Any]) -> None:
    try:
        if not _ensure_secure_dir(CACHE_DIR):
            return
        fd = os.open(str(STATS_FILE), os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.write(fd, (json.dumps(rec) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        # Lightweight rotation so stats.jsonl stays bounded
        try:
            if STATS_FILE.stat().st_size > 400_000:
                lines = STATS_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()
                if len(lines) > STATS_MAX_LINES:
                    _write_secure(STATS_FILE, "\n".join(lines[-STATS_KEEP_LINES:]) + "\n")
        except OSError:
            pass
    except OSError:
        pass


def _tail_lines(path: Path, max_bytes: int) -> list[str]:
    """Reads up to the last `max_bytes` of a file in binary mode without loading giant transcripts."""
    try:
        sz = path.stat().st_size
        with path.open("rb") as f:
            if sz > max_bytes:
                f.seek(sz - max_bytes)
                raw = f.read(max_bytes)
                nl = raw.find(b"\n")
                if nl != -1:
                    raw = raw[nl + 1 :]
            else:
                raw = f.read()
        return raw.decode("utf-8", errors="ignore").splitlines()
    except OSError:
        return []


def estimate_context_tokens(event: dict[str, Any]) -> int:
    """
    Accurate active-context token count from `transcript_path`:
      1. Tail-scans the last 256 KB for the most recent assistant entry containing `message.usage`
         and sums `input_tokens + cache_creation_input_tokens + cache_read_input_tokens + output_tokens`.
         This stays exact across `/compact` (append-only JSONL) and base64 image screenshots!
      2. Falls back to `file_size / 4.5` only when no `usage` entry exists yet.
    """
    tp = event.get("transcript_path")
    if not isinstance(tp, str) or not tp.strip():
        return 0
    p = Path(tp)
    if not p.is_file():
        return 0

    for ln in reversed(_tail_lines(p, MAX_USAGE_TAIL_BYTES)):
        if '"usage"' not in ln:
            continue
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
        usage = msg.get("usage")
        if isinstance(usage, dict):
            tot = (
                int(usage.get("input_tokens") or 0)
                + int(usage.get("cache_creation_input_tokens") or 0)
                + int(usage.get("cache_read_input_tokens") or 0)
                + int(usage.get("output_tokens") or 0)
            )
            if tot > 0:
                return tot

    try:
        return max(0, int(p.stat().st_size / 4.5))
    except OSError:
        return 0


_FILE_VIEW_CMDS = frozenset({"cat", "nl", "bat", "batcat", "head", "tail", "less", "more"})
_SHELL_META_RE = re.compile(r"[|;&><`]|(?:\$\()")


def _is_bash_file_view(cmd: str) -> bool:
    """Returns True when a Bash command is simply viewing a file (e.g. `cat CMakeLists.txt`)."""
    s = (cmd or "").strip()
    if not s or _SHELL_META_RE.search(s):
        return False
    try:
        toks = shlex.split(s)
    except ValueError:
        toks = s.split()
    if len(toks) < 2:
        return False
    exe = os.path.basename(toks[0])
    if exe in _FILE_VIEW_CMDS:
        return True
    if exe == "sed" and any(t == "-n" or (t.startswith("-") and "n" in t[1:] and not t.startswith("--")) for t in toks[1:]):
        return True
    return False


def _render_low_conf_preview(lines: list[str], res: dict[str, Any], budget: float) -> tuple[str, int]:
    """
    Renders a compact structural preview when Sunbeam returns `no_hits` on an explicit file view
    (`Read` or `Bash(cat ...)`), preventing wasted retry turns while still compressing ~85%+.
    """
    n_lines = len(lines)
    k = max(12, min(45, int(round(n_lines * min(max(budget, 0.08), 0.15)))))
    if k >= n_lines:
        return "\n".join(lines), n_lines

    kept: set[int] = set(range(min(4, n_lines)))
    kept.update(range(max(0, n_lines - 3), n_lines))

    raw_scores = res.get("scores")
    ranked: list[int] = []
    if isinstance(raw_scores, list) and raw_scores:
        scored_rows: list[tuple[float, float, int]] = []
        for entry in raw_scores:
            if not isinstance(entry, dict):
                continue
            ln = entry.get("line")
            if not isinstance(ln, int) or not (0 <= ln < n_lines):
                continue
            ev = float(entry.get("evidence_prob") or 0.0)
            dep = float(entry.get("dependency_prob") or 0.0)
            sc = float(entry.get("score") or -10.0)
            scored_rows.append((max(ev, dep), sc, ln))
        scored_rows.sort(key=lambda r: (-r[0], -r[1], r[2]))
        ranked = [r[2] for r in scored_rows]

    if not ranked:
        ev_probs = res.get("evidence_probs")
        dep_probs = res.get("dependency_probs")
        if isinstance(ev_probs, list) and len(ev_probs) == n_lines:
            scored_rows = [
                (
                    max(
                        float(ev_probs[i] or 0.0),
                        float(dep_probs[i] or 0.0) if isinstance(dep_probs, list) and i < len(dep_probs) else 0.0,
                    ),
                    0.0,
                    i,
                )
                for i in range(n_lines)
            ]
            scored_rows.sort(key=lambda r: (-r[0], r[2]))
            ranked = [r[2] for r in scored_rows]

    if ranked:
        for ln in ranked:
            if len(kept) >= k:
                break
            if lines[ln].strip():
                kept.add(ln)
    else:
        # Evenly spaced fallback if server omitted per-line scores
        rem = max(1, k - len(kept))
        step = max(1, n_lines // (rem + 1))
        for idx in range(step, n_lines, step):
            if len(kept) >= k:
                break
            kept.add(idx)

    sorted_kept = sorted(kept)
    out: list[str] = []
    prev = -1
    for ln in sorted_kept:
        gap = ln - prev - 1
        if gap > 0:
            out.append(f"... [{gap} lines omitted] ...")
        out.append(lines[ln])
        prev = ln
    tail_gap = n_lines - 1 - prev
    if tail_gap > 0:
        out.append(f"... [{tail_gap} lines omitted] ...")
    return "\n".join(out), len(sorted_kept)


def build_query(tool_name: str, tool_input: dict[str, Any], user_prompt: str) -> str:
    parts: list[str] = []
    if user_prompt:
        parts.append(user_prompt[:1200])
    if tool_name == "Bash":
        cmd = str(tool_input.get("command") or "").strip()
        desc = str(tool_input.get("description") or "").strip()
        if desc:
            parts.append(f"Command purpose: {desc[:300]}")
        if cmd:
            parts.append(f"Command: {cmd[:400]}")
        if _is_bash_file_view(cmd):
            parts.append("Find the core definitions, build targets, configuration, entrypoints, and logic in this file.")
        elif not parts:
            parts.append("Find errors, failures, warnings, stack traces, and key results in this command output.")
    elif tool_name == "Read":
        fp = str(tool_input.get("file_path") or "").strip()
        if fp:
            parts.append(f"File: {fp}")
        if not user_prompt or len(user_prompt.strip()) < 40:
            parts.append("Find the core definitions, build targets, configuration, entrypoints, and logic in this file.")
    elif tool_name == "Grep":
        pat = str(tool_input.get("pattern") or "").strip()
        path = str(tool_input.get("path") or "").strip()
        if pat:
            parts.append(f"Search pattern: {pat[:200]}")
        if path:
            parts.append(f"Path: {path[:200]}")
        if not parts:
            parts.append("Find the most relevant matching code definitions and call sites.")
    return "\n".join(parts).strip() or "Find all relevant lines."


def call_sunbeam_fold(
    base_url: str,
    document: str,
    query: str,
    effort: str,
    budget: float,
    session_id: str,
    timeout_s: float,
    api_key: str = "",
) -> dict[str, Any]:
    root = normalize_base_url(base_url)
    headers = request_headers(root, api_key)
    url = f"{root}/v1/fold"
    payload = {
        "document": document,
        "query": query,
        "effort": effort,
        "budget": budget,
        "include_dependencies": True,
        "session_id": session_id or None,
    }
    headers["Content-Type"] = "application/json"
    if session_id:
        headers["x-session-id"] = session_id

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with _HTTP_OPENER.open(req, timeout=timeout_s) as resp:
        raw = resp.read(MAX_FOLD_RESP_BYTES + 1)
        if len(raw) > MAX_FOLD_RESP_BYTES:
            raise ValueError("Sunbeam response exceeded 4 MiB safety cap")
        return json.loads(raw.decode("utf-8"))


def extract_transcript_lines(transcript_path: str, max_chars: int = 120_000) -> tuple[str, str]:
    """
    Tail-reads the last 4 MB of a Claude Code JSONL transcript, extracts user goals,
    assistant decisions, and tool results (skipping `isMeta`, `thinking`, and `image` blocks),
    and returns `(plain_text_doc, latest_real_user_prompt)`.
    """
    p = Path(transcript_path)
    if not p.is_file():
        return "", ""

    tail = _tail_lines(p, MAX_TRANSCRIPT_TAIL_BYTES)
    selected: list[str] = []
    total = 0
    latest_user = ""

    for ln in reversed(tail):
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        if not isinstance(obj, dict) or obj.get("isMeta"):
            continue
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
        role = str(msg.get("role") or obj.get("type") or "").lower()
        if role not in ("user", "assistant", "tool_result"):
            continue

        content = msg.get("content")
        text_parts: list[str] = []
        tool_parts: list[str] = []
        has_tool_result = role == "tool_result"

        if isinstance(content, str):
            text_parts.append(content)
        elif isinstance(content, list):
            for item in content:
                if not isinstance(item, dict):
                    continue
                itype = str(item.get("type") or "")
                if itype == "text" and isinstance(item.get("text"), str):
                    text_parts.append(item["text"])
                elif itype == "tool_use":
                    tname = item.get("name", "tool")
                    targs = item.get("input")
                    if isinstance(targs, dict):
                        summary = ", ".join(f"{k}={str(v)[:120]}" for k, v in list(targs.items())[:4])
                        tool_parts.append(f"[Tool {tname}: {summary}]")
                elif itype == "tool_result":
                    has_tool_result = True
                    tc = item.get("content")
                    if isinstance(tc, str):
                        tool_parts.append(tc[:6000])
                    elif isinstance(tc, list):
                        for sub in tc:
                            if isinstance(sub, dict) and sub.get("type") == "text" and isinstance(sub.get("text"), str):
                                tool_parts.append(sub["text"][:6000])

        clean_text = "\n".join(x for x in text_parts if x and x.strip()).strip()
        clean_tools = "\n".join(x for x in tool_parts if x and x.strip()).strip()
        combined = "\n".join(x for x in (clean_text, clean_tools) if x).strip()
        if not combined:
            continue

        # Only capture true human user prompts (never tool_result wrappers or system reminders!)
        if role == "user" and not has_tool_result and not latest_user and clean_text:
            if not clean_text.startswith(("<system-reminder>", "<local-command-")):
                latest_user = clean_text[:1200]

        label = "TOOL_RESULT" if has_tool_result else role.upper()
        block = f"## [{label}]\n{combined[:8000]}"
        if total + len(block) > max_chars and selected:
            if latest_user:
                break
            continue
        selected.append(block)
        total += len(block)

    selected.reverse()
    return "\n\n".join(selected), latest_user


def _fold_single_stream(
    cfg: dict[str, Any],
    tool_name: str,
    raw_text: str,
    query: str,
    budget: float,
    min_lines: int,
    pressure_mode: bool,
    session_id: str,
    allow_empty_abstention: bool = True,
) -> tuple[str, int] | None:
    """Folds one text stream if >= `min_lines` and folding strictly shrinks it. Returns `(folded_text, n_kept)`."""
    lines = raw_text.splitlines()
    n_lines = len(lines)
    if n_lines < min_lines:
        return None

    effort = str(cfg["effort"])
    timeout_s = max(1.0, float(cfg["timeout_ms"]) / 1000.0)
    try:
        res = call_sunbeam_fold(
            base_url=str(cfg["url"]),
            document=raw_text,
            query=query,
            effort=effort,
            budget=budget,
            session_id=session_id,
            timeout_s=timeout_s,
            api_key=str(cfg.get("api_key") or ""),
        )
    except Exception as exc:
        _debug(cfg, f"fail-open: {request_error(exc)}")
        return None

    if not isinstance(res, dict):
        return None
    folded = res.get("folded_document")
    if not isinstance(folded, str) or not folded:
        return None

    n_kept = max(0, int(res.get("n_kept") or 0))
    tier = str(res.get("abstention_tier") or "hit")
    lat_ms = max(0.0, float(res.get("latency_ms") or 0.0))
    pressure_tag = " · adaptive" if pressure_mode else ""

    if (tier == "no_hits" or n_kept == 0) and not allow_empty_abstention:
        # Explicit file read (`Read` or `Bash(cat ...)`): return compact top-scored preview
        # instead of wiping all lines to 0/N (which triggers wasted retry turns!).
        folded, n_kept = _render_low_conf_preview(lines, res, budget)
        tier = "preview"

    comp_pct = max(0.0, round(100.0 * (1.0 - (min(n_kept, n_lines) / max(n_lines, 1))), 1))

    if tier == "no_hits":
        hint = (
            "Re-run Read with offset/limit if you need raw lines."
            if tool_name == "Read"
            else "Narrow the command/pattern if you need specific lines."
        )
        folded_text = f"[Sunbeam · {tool_name} · 0/{n_lines} relevant lines · {effort} · {lat_ms:.0f}ms · {hint}]"
    else:
        zoom_hint = " · Read(offset,limit) to zoom" if (tool_name == "Read" or not allow_empty_abstention) else ""
        tier_tag = f" · {tier}" if tier != "hit" else ""
        banner = (
            f"[Sunbeam · {tool_name} · {n_kept}/{n_lines} lines (-{comp_pct:.1f}%)"
            f"{tier_tag}{pressure_tag} · {effort} · {lat_ms:.0f}ms{zoom_hint}]"
        )
        folded_text = f"{banner}\n{folded}"

    if len(folded_text) >= len(raw_text):
        _debug(cfg, f"skip non-shrinking fold ({len(folded_text)} >= {len(raw_text)} chars)")
        return None

    est_tokens_saved = max(0, int((len(raw_text) - len(folded_text)) / 4))
    _record_stat({
        "ts": round(time.time(), 1),
        "event": "post_tool",
        "tool": tool_name,
        "n_lines": n_lines,
        "n_kept": n_kept,
        "compression_pct": comp_pct,
        "est_tokens_saved": est_tokens_saved,
        "pressure_mode": pressure_mode,
        "tier": tier,
        "effort": effort,
        "latency_ms": round(lat_ms, 1),
        "tokens_in": int(res.get("tokens_in") or 0),
        "cached_tokens": int(res.get("cached_tokens") or 0),
    })
    return folded_text, len(folded_text.splitlines())


def handle_prompt(event: dict[str, Any]) -> None:
    session_id = str(event.get("session_id") or "")
    prompt = str(event.get("prompt") or "")
    _save_session_prompt(session_id, prompt)


def handle_post_tool(event: dict[str, Any]) -> dict[str, Any] | None:
    cfg, _ = load_effective_config()
    if not cfg.get("enabled", True):
        return None

    tool_name = str(event.get("tool_name") or "")
    allowed_tools = cfg.get("tools") or []
    if not isinstance(allowed_tools, list) or tool_name not in allowed_tools:
        return None

    tool_input = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    tool_response = event.get("tool_response")

    ctx_tokens = estimate_context_tokens(event)
    min_ctx = int(cfg.get("min_context_tokens", 0))
    if min_ctx > 0 and ctx_tokens < min_ctx:
        _debug(cfg, f"skip below min_context_tokens ({ctx_tokens} < {min_ctx})")
        return None

    high_ctx = int(cfg.get("high_context_tokens", 0))
    pressure_mode = high_ctx > 0 and ctx_tokens >= high_ctx
    min_lines = int(cfg["high_context_min_lines"] if pressure_mode else cfg["min_lines"])
    budget = float(cfg["high_context_budget"] if pressure_mode else cfg["budget"])

    # Bypass explicit Read(offset, limit) zoom-ins so Claude can always inspect omitted ranges cleanly!
    if tool_name == "Read":
        req_limit = tool_input.get("limit")
        req_offset = tool_input.get("offset")
        is_int_limit = isinstance(req_limit, int) and not isinstance(req_limit, bool) and req_limit > 0
        is_int_offset = isinstance(req_offset, int) and not isinstance(req_offset, bool) and req_offset > 0
        if (is_int_offset and (not is_int_limit or req_limit <= 300)) or (is_int_limit and req_limit <= max(min_lines, 150)):
            _debug(cfg, f"skip explicit Read zoom-in (offset={req_offset}, limit={req_limit})")
            return None

    session_id = str(event.get("session_id") or "")
    user_prompt = _load_session_prompt(session_id)
    query = build_query(tool_name, tool_input, user_prompt)
    is_file_view = tool_name == "Read" or (
        tool_name == "Bash" and _is_bash_file_view(str(tool_input.get("command") or ""))
    )
    allow_empty_abstention = not is_file_view

    # String tool_response
    if isinstance(tool_response, str):
        r = _fold_single_stream(
            cfg, tool_name, tool_response, query, budget, min_lines, pressure_mode, session_id,
            allow_empty_abstention=allow_empty_abstention,
        )
        if r is None:
            return None
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": r[0]}}

    if not isinstance(tool_response, dict):
        return None

    updated = dict(tool_response)
    changed = False

    if tool_name == "Bash":
        # Fold stdout AND stderr independently so a 1-line stdout never masks a 200-line stderr!
        for field in ("stdout", "stderr"):
            val = updated.get(field)
            if isinstance(val, str) and val.strip():
                r = _fold_single_stream(
                    cfg, tool_name, val, query, budget, min_lines, pressure_mode, session_id,
                    allow_empty_abstention=(True if field == "stderr" else allow_empty_abstention),
                )
                if r is not None:
                    updated[field] = r[0]
                    changed = True
        if not changed and isinstance(updated.get("content"), str):
            r = _fold_single_stream(
                cfg, tool_name, updated["content"], query, budget, min_lines, pressure_mode, session_id,
                allow_empty_abstention=allow_empty_abstention,
            )
            if r is not None:
                updated["content"] = r[0]
                changed = True

    elif tool_name == "Read":
        rtype = updated.get("type")
        if rtype not in (None, "text"):
            return None
        file_obj = updated.get("file")
        if isinstance(file_obj, dict) and isinstance(file_obj.get("content"), str):
            r = _fold_single_stream(
                cfg, tool_name, file_obj["content"], query, budget, min_lines, pressure_mode, session_id,
                allow_empty_abstention=False,
            )
            if r is not None:
                fcopy = dict(file_obj)
                fcopy["content"] = r[0]
                if isinstance(fcopy.get("numLines"), int):
                    fcopy["numLines"] = r[1]
                updated["file"] = fcopy
                changed = True
        elif isinstance(updated.get("content"), str):
            r = _fold_single_stream(
                cfg, tool_name, updated["content"], query, budget, min_lines, pressure_mode, session_id,
                allow_empty_abstention=False,
            )
            if r is not None:
                updated["content"] = r[0]
                changed = True

    elif tool_name == "Grep":
        mode = updated.get("mode")
        if mode not in (None, "content"):
            return None
        if isinstance(updated.get("content"), str):
            r = _fold_single_stream(cfg, tool_name, updated["content"], query, budget, min_lines, pressure_mode, session_id)
            if r is not None:
                updated["content"] = r[0]
                changed = True

    if not changed:
        return None
    return {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "updatedToolOutput": updated,
        }
    }


def handle_pre_compact(event: dict[str, Any]) -> None:
    """Distills verbatim high-signal evidence lines from `transcript_path` before compaction."""
    cfg, _ = load_effective_config()
    if not cfg.get("enabled", True) or not cfg.get("compact_anchor", True):
        return
    session_id = str(event.get("session_id") or "")
    if not session_id:
        return
    # Always remove any stale prior anchor before computing a fresh one
    try:
        _compact_anchor_path(session_id).unlink(missing_ok=True)
    except OSError:
        pass

    tp = event.get("transcript_path")
    if not isinstance(tp, str) or not tp.strip():
        return
    doc, latest_user = extract_transcript_lines(tp)
    if not doc or (len(doc.splitlines()) < 20 and len(doc) < 3000):
        return

    user_prompt = _load_session_prompt(session_id) or latest_user
    custom_inst = str(event.get("custom_instructions") or "").strip()
    q_parts = [p for p in (custom_inst, user_prompt) if p]
    q_parts.append(
        "Preserve exact file paths, function/class definitions, key decisions, errors, stack traces, and active edits."
    )
    query = "\n".join(q_parts)

    timeout_s = max(5.0, min(18.0, float(cfg.get("timeout_ms", 12000)) / 1000.0))
    try:
        res = call_sunbeam_fold(
            base_url=str(cfg["url"]),
            document=doc,
            query=query,
            effort=str(cfg["effort"]),
            budget=float(cfg.get("compact_budget", 0.12)),
            session_id=session_id,
            timeout_s=timeout_s,
            api_key=str(cfg.get("api_key") or ""),
        )
    except Exception as exc:
        _debug(cfg, f"pre-compact fail-open: {request_error(exc)}")
        return

    if not isinstance(res, dict):
        return
    folded = res.get("folded_document")
    if not isinstance(folded, str) or not folded.strip():
        return
    max_chars = int(cfg.get("compact_max_chars", 14000))
    if len(folded) > max_chars:
        cut = folded.rfind("\n", 0, max_chars)
        folded = folded[: cut if cut > max_chars // 2 else max_chars] + "\n... [anchor truncated to compact_max_chars] ..."

    n_lines = max(1, int(res.get("n_lines") or len(doc.splitlines())))
    n_kept = max(0, int(res.get("n_kept") or len(folded.splitlines())))
    lat_ms = max(0.0, float(res.get("latency_ms") or 0.0))
    anchor_text = (
        f"[Sunbeam Compaction Anchor · preserved {n_kept}/{n_lines} verbatim evidence lines · {lat_ms:.0f}ms]\n"
        f"{folded}\n"
        f"[/Sunbeam Compaction Anchor]\n"
    )
    if _write_secure(_compact_anchor_path(session_id), anchor_text):
        _record_stat({
            "ts": round(time.time(), 1),
            "event": "pre_compact",
            "tool": "Compaction",
            "n_lines": n_lines,
            "n_kept": n_kept,
            "compression_pct": max(0.0, round(100.0 * (1.0 - (min(n_kept, n_lines) / n_lines)), 1)),
            "est_tokens_saved": 0,
            "tier": str(res.get("abstention_tier") or "hit"),
            "effort": str(cfg["effort"]),
            "latency_ms": round(lat_ms, 1),
            "tokens_in": int(res.get("tokens_in") or 0),
            "cached_tokens": int(res.get("cached_tokens") or 0),
        })


def handle_post_compact(event: dict[str, Any]) -> str | None:
    """Re-injects the verbatim Sunbeam Compaction Anchor after `/compact` or auto-compact."""
    cfg, _ = load_effective_config()
    if not cfg.get("enabled", True) or not cfg.get("compact_anchor", True):
        return None
    session_id = str(event.get("session_id") or "")
    if not session_id:
        return None
    p = _compact_anchor_path(session_id)
    text = _read_secure(p, max_age_s=ANCHOR_TTL_SECS)
    try:
        p.unlink(missing_ok=True)
    except OSError:
        pass
    return text if (text and text.strip()) else None


def handle_session_end(event: dict[str, Any]) -> None:
    session_id = str(event.get("session_id") or "")
    if not session_id:
        return
    for p in (_session_state_path(session_id), _compact_anchor_path(session_id)):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


def main() -> int:
    try:
        mode = sys.argv[1] if len(sys.argv) > 1 else "post-tool"
        raw = sys.stdin.read()
        if not raw.strip():
            return 0
        event = json.loads(raw)
        if not isinstance(event, dict):
            return 0

        if mode == "prompt":
            handle_prompt(event)
        elif mode == "post-tool":
            out = handle_post_tool(event)
            if out is not None:
                sys.stdout.write(json.dumps(out))
        elif mode == "pre-compact":
            handle_pre_compact(event)
        elif mode == "post-compact":
            anchor = handle_post_compact(event)
            if anchor:
                sys.stdout.write(anchor)
        elif mode == "session-end":
            handle_session_end(event)
    except Exception:
        # Strict fail-open guarantee: hooks must NEVER break a Claude Code turn
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
