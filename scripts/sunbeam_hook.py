#!/usr/bin/env python3
"""
Sunbeam Context-Folding Hooks for Claude Code (zero external dependencies — pure Python 3 stdlib).

Highest-ROI lifecycle hooks (all configurable via `/sunbeam:config` or `SUNBEAM_*` env vars):
  1. `UserPromptSubmit` (`prompt`)
     Captures the latest user intent per `session_id` (mode 0600 in temp dir).
  2. `PostToolUse` (`post-tool` on `Bash|Read|Grep`)
     Context-aware & adaptive folding via `POST /v1/fold`:
       - Respects `min_context_tokens` (optionally stays raw in fresh sessions).
       - Automatically tightens budget & min_lines once `transcript_path` exceeds `high_context_tokens`.
       - Preserves exact Claude Code `tool_response` shape (`updatedToolOutput`) & upstream prompt cache!
       - Bypasses explicit narrow `Read(offset, limit)` zoom-ins so Claude can inspect omitted hunks.
  3. `PreCompact` (`pre-compact`) + `SessionStart[compact]` (`post-compact`)
     Sunbeam Compaction Anchor: right before `/compact` or auto-compact, extracts high-signal
     evidence lines from `transcript_path` via Sunbeam `/v1/fold` and re-injects them verbatim
     right after compaction so Claude never loses exact file paths, symbols, line numbers, or errors!
  4. `SessionEnd` (`session-end`)
     Cleans up per-session temporary state files cleanly.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from sunbeam_config import load_effective_config

STATE_DIR = Path(tempfile.gettempdir()) / "sunbeam-claude-plugin"
CACHE_DIR = Path.home() / ".cache" / "sunbeam-claude-plugin"
STATS_FILE = CACHE_DIR / "stats.jsonl"


def _debug(cfg: dict[str, Any], msg: str) -> None:
    if cfg.get("debug"):
        sys.stderr.write(f"[sunbeam-hook] {msg}\n")


def _session_hash(session_id: str) -> str:
    return hashlib.sha256((session_id or "default").encode("utf-8", errors="ignore")).hexdigest()[:24]


def _session_state_path(session_id: str) -> Path:
    return STATE_DIR / f"session_{_session_hash(session_id)}.json"


def _compact_anchor_path(session_id: str) -> Path:
    return STATE_DIR / f"compact_{_session_hash(session_id)}.txt"


def _write_secure(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    os.replace(tmp, path)


def _save_session_prompt(session_id: str, prompt: str) -> None:
    if not prompt or not prompt.strip():
        return
    payload = {"prompt": prompt.strip()[:2000], "ts": time.time()}
    _write_secure(_session_state_path(session_id), json.dumps(payload))


def _load_session_prompt(session_id: str) -> str:
    p = _session_state_path(session_id)
    if not p.is_file():
        return ""
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return str(data.get("prompt") or "").strip()
    except Exception:
        return ""


def _record_stat(rec: dict[str, Any]) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        with STATS_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception:
        pass


def estimate_context_tokens(event: dict[str, Any]) -> int:
    """
    Fast (<0.1ms) approximation of active session context tokens from `transcript_path`
    JSONL size (`~4.5` bytes per effective conversation token after JSON wrapper overhead).
    Returns `0` if `transcript_path` is absent or unreadable.
    """
    tp = event.get("transcript_path")
    if not isinstance(tp, str) or not tp.strip():
        return 0
    try:
        sz = os.path.getsize(tp)
        return max(0, int(sz / 4.5))
    except OSError:
        return 0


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
        if not parts:
            parts.append("Find errors, failures, warnings, stack traces, and key results in this command output.")
    elif tool_name == "Read":
        fp = str(tool_input.get("file_path") or "").strip()
        if fp:
            parts.append(f"File: {fp}")
        if not user_prompt:
            parts.append("Find the core definitions, entrypoints, and logic in this file.")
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


def extract_tool_text(tool_name: str, tool_response: Any) -> tuple[str | None, str]:
    """Extracts `(text, shape_kind)` while preserving Claude Code's native `tool_response` schema."""
    if isinstance(tool_response, str):
        return tool_response, "str"
    if not isinstance(tool_response, dict):
        return None, "unsupported"

    if tool_name == "Bash":
        stdout = tool_response.get("stdout")
        if isinstance(stdout, str) and stdout.strip():
            return stdout, "bash_stdout"
        stderr = tool_response.get("stderr")
        if isinstance(stderr, str) and stderr.strip():
            return stderr, "bash_stderr"
        content = tool_response.get("content")
        if isinstance(content, str) and content.strip():
            return content, "dict_content"
        return None, "unsupported"

    if tool_name == "Read":
        file_obj = tool_response.get("file")
        if isinstance(file_obj, dict) and isinstance(file_obj.get("content"), str):
            return file_obj["content"], "read_file_content"
        content = tool_response.get("content")
        if isinstance(content, str):
            return content, "dict_content"
        return None, "unsupported"

    if tool_name == "Grep":
        content = tool_response.get("content")
        if isinstance(content, str) and content.strip():
            return content, "dict_content"
        return None, "unsupported"

    content = tool_response.get("content")
    if isinstance(content, str):
        return content, "dict_content"
    return None, "unsupported"


def rebuild_tool_response(tool_response: Any, shape_kind: str, new_text: str) -> Any:
    if shape_kind == "str":
        return new_text
    if not isinstance(tool_response, dict):
        return new_text
    updated = dict(tool_response)
    if shape_kind == "bash_stdout":
        updated["stdout"] = new_text
    elif shape_kind == "bash_stderr":
        updated["stderr"] = new_text
    elif shape_kind == "read_file_content":
        file_copy = dict(updated["file"])
        file_copy["content"] = new_text
        updated["file"] = file_copy
    elif shape_kind == "dict_content":
        updated["content"] = new_text
    return updated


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
    url = base_url.rstrip("/")
    if not url.endswith("/v1/fold") and not url.endswith("/v1/spotlight"):
        url = f"{url}/v1/fold"
    payload = {
        "document": document,
        "query": query,
        "effort": effort,
        "budget": budget,
        "include_dependencies": True,
        "session_id": session_id or None,
    }
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "sunbeam-claude-plugin/0.2.0",
    }
    if session_id:
        headers["x-session-id"] = session_id
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8"))


def extract_transcript_lines(transcript_path: str, max_chars: int = 120_000) -> tuple[str, str]:
    """
    Reads a Claude Code JSONL transcript and builds a clean, compact plain-text document
    of user goals, assistant decisions, and tool outputs (skipping thinking blocks & binary/base64),
    plus the latest user prompt as fallback query.
    """
    p = Path(transcript_path)
    if not p.is_file():
        return "", ""

    blocks: list[str] = []
    latest_user = ""
    try:
        raw_lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return "", ""

    for ln in raw_lines:
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
        role = str(msg.get("role") or obj.get("type") or "").lower()
        if role not in ("user", "assistant", "tool_result"):
            continue
        content = msg.get("content")
        parts: list[str] = []
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for item in content:
                if not isinstance(item, dict):
                    continue
                itype = str(item.get("type") or "")
                if itype == "text" and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif itype == "tool_use":
                    tname = item.get("name", "tool")
                    targs = item.get("input")
                    if isinstance(targs, dict):
                        summary = ", ".join(f"{k}={str(v)[:120]}" for k, v in list(targs.items())[:4])
                        parts.append(f"[Tool {tname}: {summary}]")
                elif itype == "tool_result":
                    tc = item.get("content")
                    if isinstance(tc, str):
                        parts.append(tc[:6000])
                    elif isinstance(tc, list):
                        for sub in tc:
                            if isinstance(sub, dict) and sub.get("type") == "text" and isinstance(sub.get("text"), str):
                                parts.append(sub["text"][:6000])
        joined = "\n".join(x for x in parts if x and x.strip()).strip()
        if not joined:
            continue
        if role == "user" and not joined.startswith("[Tool "):
            latest_user = joined[:1200]
        header = f"## [{role.upper()}]"
        blocks.append(f"{header}\n{joined[:8000]}")

    # Keep the most recent tail up to `max_chars` so Sunbeam focuses on active session context
    selected: list[str] = []
    total = 0
    for b in reversed(blocks):
        if total + len(b) > max_chars and selected:
            break
        selected.append(b)
        total += len(b)
    selected.reverse()
    return "\n\n".join(selected), latest_user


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
    if tool_name not in allowed_tools:
        return None

    tool_input = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    tool_response = event.get("tool_response")

    # Context-aware gating & adaptive pressure via `transcript_path` (<0.1ms stat!)
    ctx_tokens = estimate_context_tokens(event)
    min_ctx = int(cfg.get("min_context_tokens", 0))
    if min_ctx > 0 and ctx_tokens > 0 and ctx_tokens < min_ctx:
        _debug(cfg, f"skip below min_context_tokens ({ctx_tokens} < {min_ctx})")
        return None

    high_ctx = int(cfg.get("high_context_tokens", 0))
    pressure_mode = high_ctx > 0 and ctx_tokens >= high_ctx
    min_lines = int(cfg["high_context_min_lines"] if pressure_mode else cfg["min_lines"])
    budget = float(cfg["high_context_budget"] if pressure_mode else cfg["budget"])

    # Respect explicit narrow Read(offset, limit) calls so Claude can always zoom into omitted hunks!
    if tool_name == "Read":
        req_limit = tool_input.get("limit")
        if isinstance(req_limit, int) and 0 < req_limit <= min_lines:
            _debug(cfg, f"skip explicit narrow Read(limit={req_limit})")
            return None

    raw_text, shape_kind = extract_tool_text(tool_name, tool_response)
    if not raw_text or shape_kind == "unsupported":
        return None

    lines = raw_text.splitlines()
    n_lines = len(lines)
    if n_lines < min_lines:
        _debug(cfg, f"skip short {tool_name} ({n_lines} < {min_lines} lines)")
        return None

    session_id = str(event.get("session_id") or "")
    user_prompt = _load_session_prompt(session_id)
    query = build_query(tool_name, tool_input, user_prompt)

    base_url = str(cfg["url"])
    effort = str(cfg["effort"])
    timeout_s = max(1.0, float(cfg["timeout_ms"]) / 1000.0)
    api_key = str(cfg.get("api_key") or "")

    try:
        res = call_sunbeam_fold(
            base_url=base_url,
            document=raw_text,
            query=query,
            effort=effort,
            budget=budget,
            session_id=session_id,
            timeout_s=timeout_s,
            api_key=api_key,
        )
    except Exception as exc:
        _debug(cfg, f"fail-open on Sunbeam error ({type(exc).__name__}: {exc})")
        return None

    folded = res.get("folded_document")
    if not isinstance(folded, str) or not folded:
        return None

    n_kept = int(res.get("n_kept", 0))
    tier = str(res.get("abstention_tier") or "hit")
    lat_ms = float(res.get("latency_ms", 0.0))
    comp_pct = round(100.0 * (1.0 - (n_kept / max(n_lines, 1))), 1)
    pressure_tag = " · adaptive" if pressure_mode else ""

    if tier == "no_hits":
        hint = (
            "Re-run Read with offset/limit if you need raw lines."
            if tool_name == "Read"
            else "Narrow the command/pattern if you need specific lines."
        )
        folded_text = f"[Sunbeam · {tool_name} · 0/{n_lines} relevant lines · {effort} · {lat_ms:.0f}ms · {hint}]"
    else:
        zoom_hint = " · Read(offset,limit) to zoom" if tool_name == "Read" else ""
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
        "tokens_in": int(res.get("tokens_in", 0)),
        "cached_tokens": int(res.get("cached_tokens", 0)),
    })

    updated = rebuild_tool_response(tool_response, shape_kind, folded_text)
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
    tp = event.get("transcript_path")
    if not isinstance(tp, str) or not tp.strip():
        return
    session_id = str(event.get("session_id") or "")
    doc, latest_user = extract_transcript_lines(tp)
    if not doc or len(doc.splitlines()) < 40:
        return

    user_prompt = _load_session_prompt(session_id) or latest_user
    custom_inst = str(event.get("custom_instructions") or "").strip()
    q_parts = [p for p in (custom_inst, user_prompt) if p]
    q_parts.append(
        "Preserve exact file paths, function/class definitions, key decisions, errors, stack traces, and active edits."
    )
    query = "\n".join(q_parts)

    timeout_s = max(5.0, float(cfg.get("timeout_ms", 12000)) / 1000.0)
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
        _debug(cfg, f"pre-compact fail-open ({type(exc).__name__}: {exc})")
        return

    folded = res.get("folded_document")
    if not isinstance(folded, str) or not folded.strip():
        return
    max_chars = int(cfg.get("compact_max_chars", 14000))
    if len(folded) > max_chars:
        folded = folded[:max_chars] + "\n... [anchor truncated to compact_max_chars] ..."

    n_lines = int(res.get("n_lines", len(doc.splitlines())))
    n_kept = int(res.get("n_kept", len(folded.splitlines())))
    lat_ms = float(res.get("latency_ms", 0.0))
    anchor_text = (
        f"[Sunbeam Compaction Anchor · preserved {n_kept}/{n_lines} verbatim evidence lines · {lat_ms:.0f}ms]\n"
        f"{folded}\n"
        f"[/Sunbeam Compaction Anchor]\n"
    )
    _write_secure(_compact_anchor_path(session_id), anchor_text)
    _record_stat({
        "ts": round(time.time(), 1),
        "event": "pre_compact",
        "tool": "Compaction",
        "n_lines": n_lines,
        "n_kept": n_kept,
        "compression_pct": round(100.0 * (1.0 - (n_kept / max(n_lines, 1))), 1),
        "est_tokens_saved": 0,
        "tier": str(res.get("abstention_tier") or "hit"),
        "effort": str(cfg["effort"]),
        "latency_ms": round(lat_ms, 1),
        "tokens_in": int(res.get("tokens_in", 0)),
        "cached_tokens": int(res.get("cached_tokens", 0)),
    })


def handle_post_compact(event: dict[str, Any]) -> str | None:
    """Re-injects the verbatim Sunbeam Compaction Anchor after `/compact` or auto-compact."""
    cfg, _ = load_effective_config()
    if not cfg.get("enabled", True) or not cfg.get("compact_anchor", True):
        return None
    session_id = str(event.get("session_id") or "")
    p = _compact_anchor_path(session_id)
    if not p.is_file():
        return None
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        p.unlink()
    except OSError:
        pass
    return text if text.strip() else None


def handle_session_end(event: dict[str, Any]) -> None:
    session_id = str(event.get("session_id") or "")
    for p in (_session_state_path(session_id), _compact_anchor_path(session_id)):
        try:
            if p.is_file():
                p.unlink()
        except OSError:
            pass


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "post-tool"
    raw = sys.stdin.read()
    if not raw.strip():
        return 0
    try:
        event = json.loads(raw)
    except Exception:
        return 0

    if mode == "prompt":
        handle_prompt(event)
        return 0
    if mode == "post-tool":
        out = handle_post_tool(event)
        if out is not None:
            sys.stdout.write(json.dumps(out))
        return 0
    if mode == "pre-compact":
        handle_pre_compact(event)
        return 0
    if mode == "post-compact":
        anchor = handle_post_compact(event)
        if anchor:
            sys.stdout.write(anchor)
        return 0
    if mode == "session-end":
        handle_session_end(event)
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
