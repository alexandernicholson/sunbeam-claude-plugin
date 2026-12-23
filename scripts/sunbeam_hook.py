#!/usr/bin/env python3
"""
Sunbeam Context-Folding Hooks for Claude Code (zero external dependencies — pure Python 3 stdlib).

Lifecycle hooks (all configurable via `/sunbeam:config` or `SUNBEAM_*` env vars):
  1. `UserPromptSubmit` (`prompt`)
     Captures the latest user intent per `session_id` and bridges `(cwd -> session_id, transcript_path)`
     so Sunbeam MCP tools share the exact same Prefix-KV cache namespace.
  2. `PostToolUse` (`post-tool` on `Bash|Read|Grep|WebFetch|mcp__.*`)
     Context-aware & adaptive folding via `POST /v1/fold`:
       - Strictly excludes Sunbeam's own MCP tools (`mcp__sunbeam__*`, `mcp__plugin_sunbeam_*`).
       - Measures active context tokens from `transcript_path` (latest assistant `message.usage`).
       - Enriches the folding query with live-turn assistant intent from the tail of `transcript_path`
         (strictly bounded to the current human turn).
       - Tightens budget & min_lines automatically once context crosses `high_context_tokens`.
       - Folds `Bash` `stdout`/`stderr` independently, preserves `Read`/`Grep`/`WebFetch`/`MCP`
         schemas, bypasses explicit `Read(offset, limit)` zoom-ins, and preserves 100% prompt-cache hits.
  3. `PreCompact` (`pre-compact`) + `SessionStart[compact]` (`post-compact`)
     Sunbeam Compaction Anchor: tail-reads the transcript right before compaction, folds verbatim
     high-signal evidence lines via Sunbeam `/v1/fold`, and re-injects them right after compaction.
  4. `SessionEnd` (`session-end`)
     Cleans up temporary per-session state and — when `shake_on_exit` is enabled, `reason` is an
     allowlisted exit reason, and active context exceeds `shake_min_context_tokens` — spawns a
     detached `sunbeam_shake.py exit-worker` targeting the verified ancestor Claude Code PID.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import sunbeam_client  # noqa: E402
from sunbeam_client import (  # noqa: E402
    _HTTP_OPENER,
    CACHE_DIR,
    MAX_FOLD_RESP_BYTES,
    STATE_DIR,
    STATS_FILE,
    STATS_KEEP_LINES,
    STATS_MAX_LINES,
    call_sunbeam_fold,
    ensure_secure_dir,
    is_already_folded,
    is_bash_file_view,
    read_secure,
    record_stat,
    redact_secret_text,
    render_low_conf_preview,
    request_error,
    safe_input_summary,
    sanitize_url_for_query,
    save_cwd_session,
    session_hash,
    tail_lines,
    write_secure,
)
from sunbeam_config import load_effective_config  # noqa: E402

MAX_TRANSCRIPT_TAIL_BYTES = 4 * 1024 * 1024
MAX_USAGE_TAIL_BYTES = 256 * 1024
MAX_LIVE_TURN_TAIL_BYTES = 64 * 1024
ANCHOR_TTL_SECS = 900  # 15 minutes

_SUNBEAM_SELF_MCP_PREFIXES = ("mcp__sunbeam__", "mcp__plugin_sunbeam_")
_TRUE_EXIT_REASONS = frozenset({"prompt_input_exit", "logout", "sigint", "sigterm", "eof"})
MAX_STDIN_EVENT_BYTES = 16 * 1024 * 1024


def _debug(cfg: dict[str, Any], msg: str) -> None:
    if cfg.get("debug"):
        sys.stderr.write(f"[sunbeam-hook] {msg}\n")


def _session_hash(session_id: str) -> str:
    return session_hash(session_id)


def _ensure_secure_dir(path: Path) -> bool:
    return ensure_secure_dir(path)


def _session_state_path(session_id: str) -> Path:
    return STATE_DIR / f"session_{_session_hash(session_id)}.json"


def _compact_anchor_path(session_id: str) -> Path:
    return STATE_DIR / f"compact_{_session_hash(session_id)}.txt"


def _write_secure(path: Path, text: str) -> bool:
    return write_secure(path, text)


def _read_secure(path: Path, max_age_s: float | None = None) -> str | None:
    return read_secure(path, max_age_s=max_age_s)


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
    record_stat(rec, stats_file=STATS_FILE)


def _tail_lines(path: Path, max_bytes: int) -> list[str]:
    return tail_lines(path, max_bytes)


def _is_bash_file_view(cmd: str) -> bool:
    return is_bash_file_view(cmd)


def _render_low_conf_preview(lines: list[str], res: dict[str, Any], budget: float) -> tuple[str, int]:
    return render_low_conf_preview(lines, res, budget)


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
            try:
                tot = (
                    int(usage.get("input_tokens") or 0)
                    + int(usage.get("cache_creation_input_tokens") or 0)
                    + int(usage.get("cache_read_input_tokens") or 0)
                    + int(usage.get("output_tokens") or 0)
                )
            except (TypeError, ValueError):
                continue
            if tot > 0:
                return tot

    try:
        return max(0, int(p.stat().st_size / 4.5))
    except OSError:
        return 0


def extract_live_turn_context(transcript_path: str) -> tuple[str, str]:
    """
    Fast tail-scan (last 64 KiB) of `transcript_path` returning `(recent_assistant_intent, fallback_user_prompt)`.
    Stops scanning immediately upon hitting the latest real human prompt so stale assistant text
    from an earlier turn is NEVER mixed into the current turn's query!
    """
    if not transcript_path:
        return "", ""
    p = Path(transcript_path)
    if not p.is_file():
        return "", ""

    recent_assistant = ""
    recent_user = ""
    for ln in reversed(_tail_lines(p, MAX_LIVE_TURN_TAIL_BYTES)):
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        if not isinstance(obj, dict) or obj.get("isMeta") or obj.get("isSidechain"):
            continue
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
        role = str(msg.get("role") or obj.get("type") or "").lower()
        content = msg.get("content")

        if role == "assistant" and not recent_assistant:
            parts: list[str] = []
            if isinstance(content, str):
                parts.append(content.strip())
            elif isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                        t = item["text"].strip()
                        if t:
                            parts.append(t)
            joined = "\n".join(parts).strip()
            if joined:
                recent_assistant = joined[-400:]

        elif role == "user" and not obj.get("isCompactSummary"):
            has_tr = isinstance(content, list) and any(
                isinstance(it, dict) and it.get("type") == "tool_result" for it in content
            )
            if not has_tr:
                text = ""
                if isinstance(content, str):
                    text = content.strip()
                elif isinstance(content, list):
                    text = "\n".join(
                        str(it.get("text") or "").strip()
                        for it in content
                        if isinstance(it, dict) and it.get("type") == "text"
                    ).strip()
                if text and not text.startswith(("<system-reminder>", "<local-command-", "<command-name>")):
                    recent_user = text[:1000]
                    # Stop at the current human turn boundary so prior-turn assistant text never leaks in!
                    break

    return recent_assistant, recent_user


def build_query(
    tool_name: str,
    tool_input: dict[str, Any],
    user_prompt: str,
    assistant_intent: str = "",
) -> str:
    parts: list[str] = []
    if user_prompt:
        parts.append(redact_secret_text(user_prompt)[:1000])
    if assistant_intent:
        parts.append(f"Current step: {redact_secret_text(assistant_intent)[:400]}")

    if tool_name == "Bash":
        cmd = redact_secret_text(str(tool_input.get("command") or "").strip())
        desc = redact_secret_text(str(tool_input.get("description") or "").strip())
        if desc:
            parts.append(f"Command purpose: {desc[:300]}")
        if cmd:
            parts.append(f"Command: {cmd[:400]}")
        if _is_bash_file_view(str(tool_input.get("command") or "")):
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
        pat = redact_secret_text(str(tool_input.get("pattern") or "").strip())
        path = str(tool_input.get("path") or "").strip()
        if pat:
            parts.append(f"Search pattern: {pat[:200]}")
        if path:
            parts.append(f"Path: {path[:200]}")
        if not parts:
            parts.append("Find the most relevant matching code definitions and call sites.")
    elif tool_name == "WebFetch":
        url = sanitize_url_for_query(str(tool_input.get("url") or ""))
        prompt = redact_secret_text(str(tool_input.get("prompt") or "").strip())
        if url:
            parts.append(f"URL: {url}")
        if prompt:
            parts.append(f"Page focus: {prompt[:400]}")
        if not parts:
            parts.append("Extract the primary technical documentation, code examples, API signatures, and key facts.")
    elif tool_name.startswith("mcp__"):
        parts.append(f"MCP tool: {tool_name}")
        summary = safe_input_summary(tool_input)
        if summary:
            parts.append(f"Arguments: {summary}")
        if len(parts) == 1:
            parts.append("Extract the most relevant records, fields, code snippets, and errors from this tool response.")
    return "\n".join(parts).strip()[:1800] or "Find all relevant lines."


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
                        summary = safe_input_summary(targs, max_items=4)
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
    if is_already_folded(raw_text):
        return None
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


def _is_tool_enabled(tool_name: str, allowed_tools: list[str]) -> bool:
    if not tool_name or tool_name.startswith(_SUNBEAM_SELF_MCP_PREFIXES):
        return False
    if tool_name in allowed_tools:
        return True
    if tool_name.startswith("mcp__") and "MCP" in allowed_tools:
        return True
    return False


def _fold_mcp_content_list(
    blocks: list[Any],
    cfg: dict[str, Any],
    tool_name: str,
    query: str,
    budget: float,
    min_lines: int,
    pressure_mode: bool,
    session_id: str,
) -> tuple[list[Any], bool]:
    """Folds only `type=='text'` items in an MCP content list, leaving binary/image/resource items untouched."""
    out_blocks: list[Any] = []
    changed = False
    for blk in blocks:
        if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
            r = _fold_single_stream(
                cfg, tool_name, blk["text"], query, budget, min_lines, pressure_mode, session_id,
                allow_empty_abstention=False,
            )
            if r is not None:
                bcopy = dict(blk)
                bcopy["text"] = r[0]
                out_blocks.append(bcopy)
                changed = True
                continue
        out_blocks.append(blk)
    return out_blocks, changed


_LOCAL_SLASH_PREFIXES = (
    "/sunbeam:status",
    "/sunbeam:config",
    "/sunbeam:compact",
    "/sunbeam:shake",
    "/sunbeam:restore",
    "/sunbeam:statusline",
)


def _split_local_args(rest: str, *, allow_multiword_query: bool = False) -> list[str]:
    """Splits local slash-command args cleanly, keeping unquoted multi-word `--query ...` intact."""
    if not rest:
        return []
    if "\x00" in rest:
        raise ValueError("Invalid NUL character in command arguments.")
    toks = shlex.split(rest)
    if not allow_multiword_query or "--query" not in toks:
        return toks
    # Merge unquoted words following `--query` up to the next `--flag` token so `--query fix auth bug` works!
    out: list[str] = []
    i = 0
    while i < len(toks):
        tok = toks[i]
        if tok == "--query" and i + 1 < len(toks):
            q_words: list[str] = []
            j = i + 1
            while j < len(toks) and not toks[j].startswith("-"):
                q_words.append(toks[j])
                j += 1
            out.append("--query")
            if q_words:
                out.append(" ".join(q_words))
            i = j
        else:
            out.append(tok)
            i += 1
    return out


def _try_local_slash_command(event: dict[str, Any]) -> dict[str, Any] | None:
    """
    Executes `/sunbeam:{status,config,compact,shake,restore,statusline}` 100% locally in Python
    via `UserPromptSubmit` (`continue: false`) — ZERO LLM API calls, ZERO tokens burned,
    ZERO Bash tool-call noise, and works even at 100% full context using exact `transcript_path`!
    Always fails CLOSED (never forwards raw slash-command args to the remote LLM on error).
    """
    prompt = str(event.get("prompt") or "").strip()
    if not prompt or len(prompt) > 4096 or "\n" in prompt or "\r" in prompt:
        return None
    parts = prompt.split(None, 1)
    head = parts[0].lower()
    if head not in _LOCAL_SLASH_PREFIXES:
        return None

    sub = head.split(":", 1)[1]
    rest = parts[1].strip() if len(parts) > 1 else ""
    try:
        args = _split_local_args(rest, allow_multiword_query=(sub in ("compact", "shake")))
    except ValueError:
        return {
            "continue": False,
            "stopReason": "\nError: invalid or unmatched quote in command arguments.",
        }

    try:
        # Lazy import so normal non-slash prompts pay zero CLI/shake import overhead (<2ms)!
        import sunbeam_cli  # noqa: E402

        cwd = str(event.get("cwd") or "")
        tp = str(event.get("transcript_path") or "")
        sid = str(event.get("session_id") or "")
        box_w = sunbeam_cli.get_panel_width(gutter=8)
        if sub == "status":
            text, _ = sunbeam_cli.render_status(width=box_w, color_mode="never", cwd=cwd)
        elif sub == "config":
            text, _ = sunbeam_cli.render_config(args, width=box_w, color_mode="never", forbid_secret_chat=True)
        elif sub == "compact":
            text, _ = sunbeam_cli.render_compact(args, default_transcript=tp, cwd=cwd, width=box_w, color_mode="never")
        elif sub == "shake":
            text, _ = sunbeam_cli.render_shake(
                args, default_transcript=tp, cwd=cwd, forbid_in_place=True, width=box_w, color_mode="never"
            )
        elif sub == "restore":
            text, _ = sunbeam_cli.render_restore(
                args, width=box_w, color_mode="never", forbid_session_id=sid, forbid_force=True
            )
        elif sub == "statusline":
            text, _ = sunbeam_cli.render_statusline_cmd(args, width=box_w, color_mode="never")
        else:
            return None
        return {"continue": False, "stopReason": f"\n{text}"}
    except Exception:
        return {
            "continue": False,
            "stopReason": f"\nSunbeam command `/sunbeam:{sub}` encountered an internal error.",
        }


def handle_prompt(event: dict[str, Any]) -> dict[str, Any] | None:
    session_id = str(event.get("session_id") or "")
    prompt = str(event.get("prompt") or "")
    cwd = str(event.get("cwd") or "")
    tp = str(event.get("transcript_path") or "")
    if cwd and session_id:
        save_cwd_session(cwd, session_id, tp, state_dir=STATE_DIR)

    # Zero-LLM-turn local execution for /sunbeam:* commands (don't overwrite saved task prompt!)
    local_resp = _try_local_slash_command(event)
    if local_resp is not None:
        return local_resp

    _save_session_prompt(session_id, prompt)
    return None


def handle_post_tool(event: dict[str, Any]) -> dict[str, Any] | None:
    cfg, _ = load_effective_config()
    if not cfg.get("enabled", True):
        return None

    tool_name = str(event.get("tool_name") or "")
    allowed_tools = cfg.get("tools") or []
    if not isinstance(allowed_tools, list) or not _is_tool_enabled(tool_name, allowed_tools):
        return None

    session_id = str(event.get("session_id") or "")
    cwd = str(event.get("cwd") or "")
    tp = str(event.get("transcript_path") or "")
    if cwd and session_id:
        save_cwd_session(cwd, session_id, tp, state_dir=STATE_DIR)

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

    if tool_name == "Read":
        req_limit = tool_input.get("limit")
        req_offset = tool_input.get("offset")
        is_int_limit = isinstance(req_limit, int) and not isinstance(req_limit, bool) and req_limit > 0
        is_int_offset = isinstance(req_offset, int) and not isinstance(req_offset, bool) and req_offset > 0
        if (is_int_offset and (not is_int_limit or req_limit <= 300)) or (is_int_limit and req_limit <= max(min_lines, 150)):
            _debug(cfg, f"skip explicit Read zoom-in (offset={req_offset}, limit={req_limit})")
            return None

    user_prompt = _load_session_prompt(session_id)
    assistant_intent, fallback_user = extract_live_turn_context(tp)
    if not user_prompt and fallback_user:
        user_prompt = fallback_user
    query = build_query(tool_name, tool_input, user_prompt, assistant_intent=assistant_intent)
    is_file_view = (
        tool_name in ("Read", "WebFetch")
        or tool_name.startswith("mcp__")
        or (tool_name == "Bash" and _is_bash_file_view(str(tool_input.get("command") or "")))
    )
    allow_empty_abstention = not is_file_view

    if isinstance(tool_response, str):
        r = _fold_single_stream(
            cfg, tool_name, tool_response, query, budget, min_lines, pressure_mode, session_id,
            allow_empty_abstention=allow_empty_abstention,
        )
        if r is None:
            return None
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": r[0]}}

    if isinstance(tool_response, list) and tool_name.startswith("mcp__"):
        out_blocks, changed = _fold_mcp_content_list(
            tool_response, cfg, tool_name, query, budget, min_lines, pressure_mode, session_id
        )
        if not changed:
            return None
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": out_blocks}}

    if not isinstance(tool_response, dict):
        return None

    updated = dict(tool_response)
    changed = False

    if tool_name == "Bash":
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
                if isinstance(updated.get("numLines"), int):
                    updated["numLines"] = r[1]
                changed = True

    elif tool_name == "WebFetch":
        for field in ("result", "content", "text"):
            val = updated.get(field)
            if isinstance(val, str) and val.strip():
                r = _fold_single_stream(
                    cfg, tool_name, val, query, budget, min_lines, pressure_mode, session_id,
                    allow_empty_abstention=False,
                )
                if r is not None:
                    updated[field] = r[0]
                    if field == "result" and isinstance(updated.get("bytes"), int):
                        updated["bytes"] = len(r[0].encode("utf-8"))
                    changed = True
                    break

    elif tool_name.startswith("mcp__"):
        if isinstance(updated.get("content"), list):
            out_blocks, changed = _fold_mcp_content_list(
                updated["content"], cfg, tool_name, query, budget, min_lines, pressure_mode, session_id
            )
            if changed:
                updated["content"] = out_blocks
        else:
            for field in ("text", "content", "result"):
                val = updated.get(field)
                if isinstance(val, str) and val.strip():
                    r = _fold_single_stream(
                        cfg, tool_name, val, query, budget, min_lines, pressure_mode, session_id,
                        allow_empty_abstention=False,
                    )
                    if r is not None:
                        updated[field] = r[0]
                        changed = True
                        break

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
    try:
        _compact_anchor_path(session_id).unlink(missing_ok=True)
    except OSError:
        pass

    tp = event.get("transcript_path")
    if not isinstance(tp, str) or not tp.strip():
        return
    # Cap PreCompact anchor input to 24k chars (~6k tok) so it always finishes well inside the 25s hook timeout
    doc, latest_user = extract_transcript_lines(tp, max_chars=24_000)
    if not doc or (len(doc.splitlines()) < 20 and len(doc) < 3000):
        return

    user_prompt = _load_session_prompt(session_id) or latest_user
    custom_inst = str(event.get("custom_instructions") or "").strip()
    q_parts = [p for p in (custom_inst, user_prompt) if p]
    q_parts.append(
        "Preserve exact file paths, function/class definitions, key decisions, errors, stack traces, and active edits."
    )
    query = redact_secret_text("\n".join(q_parts))

    timeout_s = max(12.0, min(22.0, float(cfg.get("timeout_ms", 12000)) / 1000.0))
    try:
        res = call_sunbeam_fold(
            base_url=str(cfg["url"]),
            document=doc,
            query=query,
            effort=str(cfg["effort"]),
            budget=float(cfg.get("compact_budget", 0.18)),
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
    max_chars = int(cfg.get("compact_max_chars", 18000))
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


def _find_claude_ancestor_pid() -> int:
    """
    Walks ancestor PIDs to find the actual Claude Code process rather than a transient `/bin/sh`
    wrapper spawned by the hook runner. Returns 0 if no verified non-shell ancestor can be found.
    """
    pid = os.getppid()
    seen: set[int] = set()
    for _ in range(8):
        if pid <= 1 or pid in seen:
            return 0
        seen.add(pid)
        try:
            r = subprocess.run(
                ["ps", "-o", "ppid=,comm=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=0.8,
            )
            if r.returncode != 0 or not r.stdout.strip():
                return 0
            parts = r.stdout.strip().split(None, 1)
            if len(parts) < 2:
                return 0
            parent_pid = int(parts[0])
            comm = os.path.basename(parts[1].strip()).lstrip("-").lower()
            if "claude" in comm or comm == "node":
                return pid
            # Keep walking up through shells or wrappers (env, timeout, uv, python, etc.) until verified
            pid = parent_pid
        except Exception:
            return 0
    return 0


def _spawn_exit_shake_worker(transcript_path: str, reason: str, cwd: str) -> bool:
    """Detaches `sunbeam_shake.py exit-worker` targeting the verified ancestor Claude PID."""
    worker_script = Path(__file__).resolve().parent / "sunbeam_shake.py"
    if not worker_script.is_file():
        return False
    wait_pid = _find_claude_ancestor_pid()
    if wait_pid <= 1:
        return False
    cmd = [
        sys.executable,
        str(worker_script),
        "exit-worker",
        f"--transcript={transcript_path}",
        f"--wait-pid={wait_pid}",
        f"--reason={reason}",
        f"--cwd={cwd}",
    ]
    worker_env = dict(os.environ)
    worker_env["PYTHONSAFEPATH"] = "1"
    try:
        subprocess.Popen(
            cmd,
            env=worker_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        return True
    except OSError:
        return False


def handle_session_end(event: dict[str, Any]) -> bool:
    """Cleans up per-session temp state and optionally launches a detached exit-shake worker."""
    session_id = str(event.get("session_id") or "")
    if session_id:
        for p in (_session_state_path(session_id), _compact_anchor_path(session_id)):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass

    cfg, _ = load_effective_config()
    if not cfg.get("enabled", True) or not cfg.get("shake_on_exit", True):
        return False

    reason = str(event.get("reason") or "").strip().lower()
    if reason not in _TRUE_EXIT_REASONS:
        return False

    tp = str(event.get("transcript_path") or "").strip()
    if not tp or not Path(tp).is_file():
        return False

    min_tok = int(cfg.get("shake_min_context_tokens", 80000))
    ctx_tokens = estimate_context_tokens(event)
    if min_tok > 0 and ctx_tokens < min_tok:
        _debug(cfg, f"skip exit-shake below threshold ({ctx_tokens} < {min_tok})")
        return False

    cwd = str(event.get("cwd") or "")
    return _spawn_exit_shake_worker(tp, reason, cwd)


def main() -> int:
    try:
        mode = sys.argv[1] if len(sys.argv) > 1 else "post-tool"
        raw = sys.stdin.read(MAX_STDIN_EVENT_BYTES + 1)
        if not raw.strip() or len(raw) > MAX_STDIN_EVENT_BYTES:
            return 0
        event = json.loads(raw)
        if not isinstance(event, dict):
            return 0

        if mode == "prompt":
            out = handle_prompt(event)
            if out is not None:
                sys.stdout.write(json.dumps(out))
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
