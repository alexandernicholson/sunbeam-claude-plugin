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

import fcntl
import hashlib
import json
import os
import re
import shlex
import stat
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
    LOCK_DIR,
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
    split_lines_lf,
    strip_control,
    tail_lines,
    write_secure,
)
from sunbeam_config import load_effective_config  # noqa: E402
from sunbeam_memory import prune_expired_memory, record_memory_artifact, unlink_session_memory  # noqa: E402
from sunbeam_shape import (  # noqa: E402
    PATHOLOGICAL_LINE_CAP,
    cap_long_lines,
    check_and_consume_read_reask,
    clear_shape_state,
    format_json_for_model,
    is_content_reask,
    keep_mask_from_fold_response,
    load_shape_state,
    prune_expired_spills,
    render_masked_lines,
    restore_structural_headers,
    save_spill_artifact,
    unlink_spill_artifact,
    update_shape_state,
)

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

    saw_compact_boundary = False
    post_boundary_bytes = 0
    for ln in reversed(_tail_lines(p, MAX_USAGE_TAIL_BYTES)):
        post_boundary_bytes += len(ln) + 1
        if '"usage"' not in ln and '"compact_boundary"' not in ln:
            continue
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        if not isinstance(obj, dict) or obj.get("isSidechain") or obj.get("isApiErrorMessage"):
            continue
        if obj.get("type") == "system" and obj.get("subtype") == "compact_boundary":
            saw_compact_boundary = True
            cm = obj.get("compactMetadata")
            if isinstance(cm, dict):
                try:
                    pt = int(cm.get("postTokens") or 0)
                    if pt > 0:
                        return pt
                except (TypeError, ValueError):
                    pass
            break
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

    if saw_compact_boundary:
        return max(0, int(post_boundary_bytes / 4.5))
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
        if not isinstance(obj, dict) or obj.get("isMeta") or obj.get("isSidechain"):
            continue
        if obj.get("type") == "system" and obj.get("subtype") == "compact_boundary":
            break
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
    *,
    command: str = "",
    file_path: str = "",
    start_line: int = 1,
    cwd: str = "",
) -> tuple[str, int] | None:
    """
    Model-first shaping pipeline for one tool-result stream:
      1. Auto-expand on re-ask (overlapping folded Read range or >=45% previously hidden lines).
      2. Pretty-print large compact JSON (>=6 KB) onto clean lines so Sunbeam-1 scores every item
         and field by attention (instead of bypassing on line count or blind head/tail slicing).
      3. Run Sunbeam-1 `/v1/fold` whenever `n_lines >= min_lines` (or expanded JSON >=20 lines),
         preserving 1-based `N→code` line numbers for `Read`, diff/Markdown/Grep headers, and
         verbatim `Read(<spill_path>, offset, limit)` spillback pointers for non-file tools.
      4. Cap only truly pathological single-line blobs (>2,000 chars, e.g. base64/minified JS)
         that cannot be line-scored.
    """
    if is_already_folded(raw_text):
        return None
    lines = split_lines_lf(raw_text)
    n_lines = len(lines)
    if n_lines == 0:
        return None

    shape_enabled = bool(cfg.get("stateful_shaping", True))
    is_non_file = tool_name != "Read"
    shape_st = load_shape_state(session_id) if (shape_enabled and session_id) else {"hidden": [], "folded_ranges": {}}

    # 1) Auto-expand on re-ask so Claude NEVER fights the model!
    if shape_enabled and session_id:
        if tool_name == "Read" and file_path:
            if check_and_consume_read_reask(session_id, file_path, start_line, start_line + n_lines - 1, cwd=cwd):
                _debug(cfg, f"auto-expand re-asked Read range on {file_path}")
                update_shape_state(session_id, shown_lines=lines, hidden_lines=[], cwd=cwd)
                return None
        elif is_non_file and is_content_reask(shape_st, lines):
            _debug(cfg, f"auto-expand re-asked {tool_name} output matching previously hidden lines")
            update_shape_state(session_id, shown_lines=lines, hidden_lines=[], cwd=cwd)
            return None

    # 2) Model-first prep for short-line-count outputs:
    #    - Pretty-print compact JSON (>=6KB) 1 record per line so Sunbeam-1 scores EVERY record!
    #    - Any other bulky output (>=6KB AND >=15 lines, e.g. dense WebFetch Markdown / CSV / logs)
    #      also goes straight to Sunbeam-1 instead of bypassing on line count!
    #    - Only cap truly pathological >2,000-char single-line blobs (base64 / minified JS) with <15 lines.
    work_text = raw_text
    work_lines = lines
    work_n_lines = n_lines
    send_to_model = n_lines >= min_lines

    if not send_to_model:
        if shape_enabled and is_non_file and len(raw_text) >= 6000:
            pretty = format_json_for_model(raw_text, min_chars=6000)
            if pretty is not None:
                work_text = pretty
                work_lines = split_lines_lf(pretty)
                work_n_lines = len(work_lines)
                send_to_model = True

        if not send_to_model and shape_enabled and len(raw_text) >= 6000 and n_lines >= 15:
            send_to_model = True

        if not send_to_model:
            if shape_enabled and len(raw_text) >= 4000 and any(len(ln) > PATHOLOGICAL_LINE_CAP for ln in lines):
                spill_p = save_spill_artifact(session_id, tool_name, raw_text) if (is_non_file and session_id) else ""
                capped, n_cap = cap_long_lines(raw_text, max_line_chars=PATHOLOGICAL_LINE_CAP, spill_path=spill_p, raw_offsets=True)
                if n_cap > 0 and len(capped) < int(len(raw_text) * 0.85):
                    banner = f"[Sunbeam · {tool_name} · capped {n_cap} huge line(s)"
                    if spill_p:
                        banner += f" · Read({spill_p}) for full text"
                    banner += "]"
                    out_c = f"{banner}\n{capped}"
                    if len(out_c) < len(raw_text):
                        f_range = (start_line, start_line + n_lines - 1) if (tool_name == "Read" and file_path) else None
                        update_shape_state(
                            session_id,
                            shown_lines=split_lines_lf(capped),
                            hidden_lines=[ln for ln in lines if len(ln) > PATHOLOGICAL_LINE_CAP],
                            folded_file_path=file_path if f_range else "",
                            folded_range=f_range,
                            cwd=cwd,
                        )
                        cap_label = file_path or redact_secret_text(command)[:120] or tool_name
                        record_memory_artifact(
                            session_id,
                            kind="tool_spill",
                            label=cap_label,
                            text=raw_text,
                            cwd=cwd,
                            tool_name=tool_name,
                            spill_path=spill_p,
                        )
                        _record_stat({
                            "ts": round(time.time(), 1),
                            "event": "post_tool",
                            "tool": tool_name,
                            "n_lines": n_lines,
                            "n_kept": n_lines,
                            "compression_pct": round(100.0 * (1.0 - len(out_c) / len(raw_text)), 1),
                            "est_tokens_saved": max(0, (len(raw_text) - len(out_c)) // 4),
                            "pressure_mode": pressure_mode,
                            "tier": "line_cap",
                            "effort": "local",
                            "latency_ms": 1.0,
                            "tokens_in": 0,
                            "cached_tokens": 0,
                        })
                        return out_c, len(split_lines_lf(out_c))
                unlink_spill_artifact(spill_p)
            if shape_enabled and session_id:
                update_shape_state(session_id, shown_lines=lines, hidden_lines=[], cwd=cwd)
            return None

    # 3) Sunbeam-1 `/v1/fold` neural attention scoring + verbatim spillback
    effort = str(cfg["effort"])
    timeout_s = max(1.0, float(cfg["timeout_ms"]) / 1000.0)
    try:
        res = call_sunbeam_fold(
            base_url=str(cfg["url"]),
            document=work_text,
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
    spill_path = save_spill_artifact(session_id, tool_name, work_text) if (shape_enabled and is_non_file and session_id) else ""

    shown_lines: list[str] = []
    hidden_lines: list[str] = []
    used_mask = False

    if (tier == "no_hits" or n_kept == 0) and not allow_empty_abstention:
        folded, n_kept = _render_low_conf_preview(work_lines, res, budget)
        tier = "preview"
    elif shape_enabled and tier != "no_hits":
        k_mask = keep_mask_from_fold_response(work_lines, res, budget)
        if k_mask is not None:
            k_mask = restore_structural_headers(work_lines, k_mask, file_path=file_path, tool_name=tool_name)
            folded, shown_lines, hidden_lines = render_masked_lines(
                work_lines,
                k_mask,
                spill_path=spill_path,
                start_line=start_line,
                include_line_numbers=(tool_name == "Read"),
                max_line_chars=PATHOLOGICAL_LINE_CAP,
            )
            n_kept = len(shown_lines)
            used_mask = True

    if shape_enabled and folded and tier != "no_hits" and not used_mask:
        folded, _ = cap_long_lines(folded, max_line_chars=PATHOLOGICAL_LINE_CAP, spill_path=spill_path, raw_offsets=False)
        shown_lines = split_lines_lf(folded)
        shown_set = set(shown_lines)
        hidden_lines = [ln for ln in work_lines if ln not in shown_set]

    comp_pct = max(0.0, round(100.0 * (1.0 - (min(n_kept, work_n_lines) / max(work_n_lines, 1))), 1))

    if tier == "no_hits":
        if spill_path:
            hint = f"Read({spill_path}) if you need raw lines."
        elif tool_name == "Read":
            hint = "Re-run Read with offset/limit if you need raw lines."
        else:
            hint = "Narrow the command/pattern if you need specific lines."
        folded_text = f"[Sunbeam · {tool_name} · 0/{work_n_lines} relevant lines · {effort} · {lat_ms:.0f}ms · {hint}]"
        hidden_lines = list(work_lines)
    else:
        if spill_path:
            zoom_hint = f" · Read({spill_path}, offset, limit) to inspect hidden lines"
        elif tool_name == "Read" or not allow_empty_abstention:
            zoom_hint = " · Read(offset,limit) to zoom"
        else:
            zoom_hint = ""
        tier_tag = f" · {tier}" if tier != "hit" else ""
        banner = (
            f"[Sunbeam · {tool_name} · {n_kept}/{work_n_lines} lines (-{comp_pct:.1f}%)"
            f"{tier_tag}{pressure_tag} · {effort} · {lat_ms:.0f}ms{zoom_hint}]"
        )
        folded_text = f"{banner}\n{folded}"

    if len(folded_text) >= len(raw_text):
        _debug(cfg, f"skip non-shrinking fold ({len(folded_text)} >= {len(raw_text)} chars)")
        unlink_spill_artifact(spill_path)
        if shape_enabled and session_id:
            update_shape_state(session_id, shown_lines=lines, hidden_lines=[], cwd=cwd)
        return None

    if shape_enabled and session_id:
        f_range = (start_line, start_line + n_lines - 1) if (tool_name == "Read" and file_path) else None
        update_shape_state(
            session_id,
            shown_lines=shown_lines,
            hidden_lines=hidden_lines,
            folded_file_path=file_path if f_range else "",
            folded_range=f_range,
            cwd=cwd,
        )
        # Persist verbatim pre-fold artifact into the session's lossless memory bank for `sunbeam_recall`
        mem_label = file_path or redact_secret_text(command)[:120] or tool_name
        record_memory_artifact(
            session_id,
            kind="tool_spill",
            label=mem_label,
            text=work_text,
            cwd=cwd,
            tool_name=tool_name,
            spill_path=spill_path,
        )

    est_tokens_saved = max(0, int((len(raw_text) - len(folded_text)) / 4))
    _record_stat({
        "ts": round(time.time(), 1),
        "event": "post_tool",
        "tool": tool_name,
        "n_lines": work_n_lines,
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
    return folded_text, len(split_lines_lf(folded_text))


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
    *,
    command: str = "",
    cwd: str = "",
) -> tuple[list[Any], bool]:
    """Folds only `type=='text'` items in an MCP content list, leaving binary/image/resource items untouched."""
    out_blocks: list[Any] = []
    changed = False
    for blk in blocks:
        if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
            r = _fold_single_stream(
                cfg, tool_name, blk["text"], query, budget, min_lines, pressure_mode, session_id,
                allow_empty_abstention=False,
                command=command,
                cwd=cwd,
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
    "/sunbeam:reload",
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
            while j < len(toks) and not toks[j].startswith("--"):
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
    Executes `/sunbeam:{status,config,compact,shake,restore,statusline,reload}` 100% locally in Python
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
            text, _ = sunbeam_cli.render_status(width=box_w, color_mode="never", cwd=cwd, transcript_path=tp, session_id=sid)
        elif sub == "config":
            text, _ = sunbeam_cli.render_config(
                args, width=box_w, color_mode="never", forbid_secret_chat=True, cwd=cwd, transcript_path=tp, session_id=sid
            )
        elif sub == "compact":
            text, _ = sunbeam_cli.render_compact(
                args,
                default_transcript=tp,
                cwd=cwd,
                width=box_w,
                color_mode="never",
                allow_reload=True,
                active_session_id=sid,
            )
        elif sub == "shake":
            text, _ = sunbeam_cli.render_shake(
                args,
                default_transcript=tp,
                cwd=cwd,
                forbid_in_place=True,
                width=box_w,
                color_mode="never",
                allow_reload=True,
                active_session_id=sid,
            )
        elif sub == "restore":
            text, _ = sunbeam_cli.render_restore(
                args,
                width=box_w,
                color_mode="never",
                active_session_id=sid,
                forbid_force=True,
                allow_reload=True,
            )
        elif sub == "statusline":
            text, _ = sunbeam_cli.render_statusline_cmd(args, width=box_w, color_mode="never")
        elif sub == "reload":
            text, _ = sunbeam_cli.render_reload_cmd(args, width=box_w, color_mode="never")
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

    bash_cmd = str(tool_input.get("command") or "") if tool_name == "Bash" else ""
    read_fp = str(tool_input.get("file_path") or "") if tool_name == "Read" else ""
    read_start = int(tool_input["offset"]) if (tool_name == "Read" and isinstance(tool_input.get("offset"), int) and not isinstance(tool_input.get("offset"), bool) and tool_input["offset"] > 0) else 1
    ev_cwd = str(event.get("cwd") or "")

    if isinstance(tool_response, str):
        r = _fold_single_stream(
            cfg, tool_name, tool_response, query, budget, min_lines, pressure_mode, session_id,
            allow_empty_abstention=allow_empty_abstention,
            command=bash_cmd, file_path=read_fp, start_line=read_start, cwd=ev_cwd,
        )
        if r is None:
            return None
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": r[0]}}

    if isinstance(tool_response, list) and tool_name.startswith("mcp__"):
        mcp_list_lbl = safe_input_summary(tool_input)[:120] or tool_name
        out_blocks, changed = _fold_mcp_content_list(
            tool_response, cfg, tool_name, query, budget, min_lines, pressure_mode, session_id,
            command=mcp_list_lbl,
            cwd=ev_cwd,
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
                    command=bash_cmd, cwd=ev_cwd,
                )
                if r is not None:
                    updated[field] = r[0]
                    changed = True
        if not changed and isinstance(updated.get("content"), str):
            r = _fold_single_stream(
                cfg, tool_name, updated["content"], query, budget, min_lines, pressure_mode, session_id,
                allow_empty_abstention=allow_empty_abstention,
                command=bash_cmd, cwd=ev_cwd,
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
            raw_sl = file_obj.get("startLine")
            f_start = int(raw_sl) if (isinstance(raw_sl, int) and not isinstance(raw_sl, bool) and raw_sl > 0) else read_start
            r = _fold_single_stream(
                cfg, tool_name, file_obj["content"], query, budget, min_lines, pressure_mode, session_id,
                allow_empty_abstention=False,
                file_path=str(file_obj.get("filePath") or read_fp),
                start_line=f_start,
                cwd=ev_cwd,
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
                file_path=read_fp,
                start_line=read_start,
                cwd=ev_cwd,
            )
            if r is not None:
                updated["content"] = r[0]
                changed = True

    elif tool_name == "Grep":
        mode = updated.get("mode")
        if mode not in (None, "content"):
            return None
        if isinstance(updated.get("content"), str):
            grep_lbl = redact_secret_text(f"grep {tool_input.get('pattern') or ''} {tool_input.get('path') or ''}".strip())[:120]
            r = _fold_single_stream(
                cfg, tool_name, updated["content"], query, budget, min_lines, pressure_mode, session_id,
                command=grep_lbl,
                cwd=ev_cwd,
            )
            if r is not None:
                updated["content"] = r[0]
                if isinstance(updated.get("numLines"), int):
                    updated["numLines"] = r[1]
                changed = True

    elif tool_name == "WebFetch":
        wf_lbl = sanitize_url_for_query(str(tool_input.get("url") or ""))[:120] or "WebFetch"
        for field in ("result", "content", "text"):
            val = updated.get(field)
            if isinstance(val, str) and val.strip():
                r = _fold_single_stream(
                    cfg, tool_name, val, query, budget, min_lines, pressure_mode, session_id,
                    allow_empty_abstention=False,
                    command=wf_lbl,
                    cwd=ev_cwd,
                )
                if r is not None:
                    updated[field] = r[0]
                    if field == "result" and isinstance(updated.get("bytes"), int):
                        updated["bytes"] = len(r[0].encode("utf-8"))
                    changed = True
                    break

    elif tool_name.startswith("mcp__"):
        mcp_lbl = safe_input_summary(tool_input)[:120] or tool_name
        if isinstance(updated.get("content"), list):
            out_blocks, changed = _fold_mcp_content_list(
                updated["content"], cfg, tool_name, query, budget, min_lines, pressure_mode, session_id,
                command=mcp_lbl,
                cwd=ev_cwd,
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
                        command=mcp_lbl,
                        cwd=ev_cwd,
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


def handle_pre_compact(event: dict[str, Any]) -> int:
    """
    Handles Claude Code `PreCompact`:
      - On `trigger == "manual"` with `replace_manual_compact` + `auto_reload` enabled AND a live
        reload backend (`hc`/`tmux`/`kitty`/`wezterm` or opt-in shell wrapper), runs Sunbeam Instant
        Compact, schedules an instant in-place switch, and returns exit code `2` to block Claude's
        lossy LLM compaction cleanly! Fails open (`return 0`) on any error.
      - Otherwise (including `trigger == "auto"` so in-flight turns are never interrupted), distills
        verbatim high-signal evidence lines for re-injection via `SessionStart:compact`.
    """
    cfg, _ = load_effective_config()
    if not cfg.get("enabled", True):
        return 0
    session_id = str(event.get("session_id") or "")
    tp = event.get("transcript_path")
    trigger = str(event.get("trigger") or "").strip().lower()
    custom_inst = str(event.get("custom_instructions") or "").strip()

    want_native = (
        custom_inst.lower() == "native"
        or bool(re.search(r"(?:^|\s)--native(?:\s|$)", custom_inst, re.IGNORECASE))
    )

    if (
        trigger == "manual"
        and not want_native
        and cfg.get("replace_manual_compact", True)
        and cfg.get("auto_reload", True)
        and isinstance(tp, str)
        and tp.strip()
        and Path(tp).is_file()
    ):
        try:
            from sunbeam_reload import detect_reload_backend, schedule_reload  # noqa: E402
            from sunbeam_shake import compact_session  # noqa: E402

            backend = detect_reload_backend(allow_shell_wrapper=True)
            if backend["kind"] != "none":
                res = compact_session(
                    Path(tp),
                    query=custom_inst,
                    timeout_total_s=60.0,
                )
                pre_t = int(res.get("pre_tokens") or 0)
                chain_t = int(res.get("chain_msg_tokens") or pre_t)
                post_t = int(res.get("post_tokens") or 0)
                new_sid = str(res.get("new_session_id") or "")
                msg_saved = max(0, chain_t - post_t)
                msg_pct = (100.0 * msg_saved / chain_t) if chain_t > 0 else 0.0
                if res.get("ok") and new_sid and msg_pct >= 12.0 and msg_saved >= 500:
                    saved = max(0, pre_t - post_t)
                    pct = (100.0 * saved / pre_t) if pre_t > 0 else 0.0
                    summary = (
                        f"Sunbeam Instant Compact: ~{pre_t / 1000.0:.1f}k → ~{post_t / 1000.0:.1f}k tok "
                        f"(-{pct:.0f}% · ~{saved / 1000.0:.1f}k saved)"
                    )
                    rel = schedule_reload(
                        new_sid,
                        old_session_id=session_id,
                        summary=summary,
                        allow_shell_wrapper=True,
                        copy_fallback=False,
                    )
                    if rel.get("scheduled"):
                        sys.stderr.write(f"☀ {summary} · switching via {rel['label']} (/resume {new_sid})...\n")
                        return 2
                # Clean up unused fork + orphaned memory manifest if savings <12% or reload didn't schedule
                fp = res.get("fork_path")
                if isinstance(fp, str) and fp:
                    try:
                        Path(fp).unlink(missing_ok=True)
                    except OSError:
                        pass
                if new_sid:
                    unlink_session_memory(new_sid, cwd=str(event.get("cwd") or ""))
        except Exception as exc:
            _debug(cfg, f"manual pre-compact replace fail-open: {request_error(exc)}")

    if not cfg.get("compact_anchor", True) or not session_id:
        return 0
    try:
        _compact_anchor_path(session_id).unlink(missing_ok=True)
    except OSError:
        pass

    if not isinstance(tp, str) or not tp.strip():
        return 0
    # Cap PreCompact anchor input to 48k chars (~12k tok) so it stays fast while preserving rich anchor evidence
    doc, latest_user = extract_transcript_lines(tp, max_chars=48_000)
    if not doc or (len(doc.splitlines()) < 20 and len(doc) < 3000):
        return 0
    # Archive pre-compaction transcript excerpt into lossless memory bank before native/auto compaction!
    try:
        record_memory_artifact(
            session_id,
            kind="compacted_history",
            label=f"Pre-compact snapshot ({trigger or 'auto'} · {(latest_user or '')[:70]})",
            text=doc,
            cwd=str(event.get("cwd") or ""),
            tool_name="PreCompact",
            keep_tail=True,
        )
    except Exception:
        pass

    user_prompt = _load_session_prompt(session_id) or latest_user
    clean_inst = "" if custom_inst.lower() == "native" else re.sub(r"(?:^|\s)--native(?:\s|$)", " ", custom_inst, flags=re.IGNORECASE).strip()
    q_parts = [p for p in (clean_inst, user_prompt) if p]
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
        return 0

    if not isinstance(res, dict):
        return 0
    folded = res.get("folded_document")
    if not isinstance(folded, str) or not folded.strip():
        return 0
    max_chars = min(int(cfg.get("compact_max_chars", 256000)), 64_000)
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
    return 0


def _try_acquire_cooldown(lock_name: str, cd_path: Path, cooldown_s: float, payload: dict[str, Any]) -> bool:
    """Fail-closed flock-protected cooldown check+stamp with fstat regular-file & owner verification."""
    if not ensure_secure_dir(LOCK_DIR):
        return False
    lock_fd = -1
    try:
        lock_p = LOCK_DIR / f"{lock_name}.lock"
        lock_fd = os.open(str(lock_p), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        st = os.fstat(lock_fd)
        if not stat.S_ISREG(st.st_mode) or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
            os.close(lock_fd)
            return False
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        if lock_fd >= 0:
            try:
                os.close(lock_fd)
            except OSError:
                pass
        return False
    try:
        if _read_secure(cd_path, max_age_s=cooldown_s):
            return False
        _write_secure(cd_path, json.dumps({"ts": time.time(), **payload}))
        return True
    finally:
        if lock_fd >= 0:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            except OSError:
                pass


def handle_stop(event: dict[str, Any]) -> dict[str, Any] | None:
    """
    Two-Stage Proactive Sunbeam Hygiene at clean turn boundaries (`Stop` hook):
      - Stage 0 (Early Lossless Auto-Shake, `auto_shake_proactive`):
        At `200k` tok on 1M windows / `100k` tok on 200k windows (or `auto_shake_tokens`), runs
        a <15ms local estimate (including deterministic `supersedeReads`). If `>=25%` AND `>=45k`
        tokens are reclaimable in bulky tool dumps / dead reads, shakes into a fresh fork and
        switches in-place (`0` turns dropped, 300s cooldown).
      - Stage 1+2 (Proactive Auto-Compact, `auto_compact_proactive`):
        At `auto_compact_below_pct`% below Claude Code's autocompact window (default 20% below),
        tries lossless Shake first, then Dual-Probe Spotlight Compact (~64k tok / 256k chars on 1M)
        and switches in-place (180s cooldown).
      - Fast path (<5ms) when below both thresholds, disabled, or no Tier-1 in-place backend.
    """
    if event.get("stop_hook_active"):
        return None
    cfg, _ = load_effective_config()
    want_shake = bool(cfg.get("auto_shake_proactive", True))
    want_compact = bool(cfg.get("auto_compact_proactive", True))
    if not cfg.get("enabled", True) or not cfg.get("auto_reload", True) or not (want_shake or want_compact):
        return None
    tp = str(event.get("transcript_path") or "").strip()
    session_id = str(event.get("session_id") or "").strip()
    cwd = str(event.get("cwd") or "").strip()
    if not tp or not session_id or not Path(tp).is_file():
        return None

    from sunbeam_reload import (  # noqa: E402
        compute_auto_compact_threshold,
        detect_reload_backend,
        schedule_reload,
    )

    backend = detect_reload_backend(allow_shell_wrapper=False)
    if not backend.get("in_place"):
        return None

    thresh = compute_auto_compact_threshold(cfg, cwd=cwd, transcript_path=tp, session_id=session_id)
    trigger_tok = int(thresh.get("trigger_tokens") or 0) if want_compact else 0
    ctx_window = int(thresh.get("context_window") or 200_000)
    cfg_shake_tok = int(cfg.get("auto_shake_tokens") or 0)
    early_shake_tok = (cfg_shake_tok if cfg_shake_tok > 0 else (200_000 if ctx_window >= 500_000 else 100_000)) if want_shake else 0

    cur_tok = estimate_context_tokens(event)
    hit_compact = trigger_tok > 0 and cur_tok >= trigger_tok
    hit_early_shake = (not hit_compact) and early_shake_tok > 0 and cur_tok >= early_shake_tok

    if not hit_compact and not hit_early_shake:
        return None

    if hit_early_shake:
        sh_cd_path = STATE_DIR / f"autoshake_cd_{session_hash(session_id)}.json"
        if _read_secure(sh_cd_path, max_age_s=300.0):
            return None
        try:
            from sunbeam_shake import shake_session  # noqa: E402

            tp_path = Path(tp)
            # Fast <15ms local estimate first so benign checks don't lock out early auto-shake for 5 min
            est = shake_session(tp_path, mode="estimate")
            savable = int(est.get("est_tokens_savable") or 0)
            min_est_floor = 45_000 if ctx_window >= 500_000 else 25_000
            if savable < max(min_est_floor, int(cur_tok * 0.25)):
                return None
            if not _try_acquire_cooldown(
                f"as_{session_hash(session_id)}",
                sh_cd_path,
                300.0,
                {"cur_tok": cur_tok, "trigger_tok": early_shake_tok},
            ):
                return None
            sh_res = shake_session(tp_path, mode="fork", timeout_total_s=35.0)
            sh_sid = str(sh_res.get("new_session_id") or "")
            sh_fp = sh_res.get("fork_path")
            sh_saved = int(sh_res.get("est_tokens_saved") or 0)
            min_saved_floor = 35_000 if ctx_window >= 500_000 else 20_000
            if sh_res.get("ok") and sh_sid and sh_saved >= max(min_saved_floor, int(cur_tok * 0.18)):
                sup_n = int(sh_res.get("superseded_blocks") or 0)
                sup_tag = f" ({sup_n} superseded reads)" if sup_n > 0 else ""
                sh_summary = (
                    f"Sunbeam Early Auto-Shake: {sh_res.get('folded_blocks')} tool outputs folded{sup_tag} "
                    f"(-~{sh_saved / 1000.0:.1f}k tok · 0 turns dropped)"
                )
                rel = schedule_reload(
                    sh_sid,
                    old_session_id=session_id,
                    summary=sh_summary,
                    allow_shell_wrapper=False,
                    copy_fallback=False,
                )
                if rel.get("scheduled"):
                    _write_secure(
                        STATE_DIR / f"autoshake_cd_{session_hash(sh_sid)}.json",
                        json.dumps({"ts": time.time(), "cur_tok": max(0, cur_tok - sh_saved), "trigger_tok": early_shake_tok}),
                    )
                    return {"systemMessage": f"☀ {sh_summary} · switching via {rel['label']} (/resume {sh_sid})..."}
            if isinstance(sh_fp, str) and sh_fp:
                try:
                    Path(sh_fp).unlink(missing_ok=True)
                except OSError:
                    pass
            if sh_sid:
                unlink_session_memory(sh_sid, cwd=cwd)
        except Exception as exc:
            _debug(cfg, f"early proactive auto-shake fail-open: {request_error(exc)}")
        return None

    cd_path = STATE_DIR / f"autocompact_cd_{session_hash(session_id)}.json"
    if not _try_acquire_cooldown(
        f"ac_{session_hash(session_id)}",
        cd_path,
        180.0,
        {"cur_tok": cur_tok, "trigger_tok": trigger_tok},
    ):
        return None

    try:
        from sunbeam_shake import compact_session, shake_session  # noqa: E402

        tp_path = Path(tp)
        stop_deadline = time.monotonic() + 92.0
        # Tier 1: Lossless-conversation Shake FIRST (0 turns dropped — folds bulky historical tool dumps!)
        # Fast local estimate (<15ms, 0 network calls) checks if Shake can reclaim >=20% & >=40k tokens.
        try:
            est = shake_session(tp_path, mode="estimate")
            savable = int(est.get("est_tokens_savable") or 0)
            if savable >= max(40_000, int(cur_tok * 0.20)):
                sh_rem = max(10.0, min(35.0, stop_deadline - time.monotonic() - 40.0))
                sh_res = shake_session(tp_path, mode="fork", timeout_total_s=sh_rem)
                sh_sid = str(sh_res.get("new_session_id") or "")
                sh_fp = sh_res.get("fork_path")
                sh_saved = int(sh_res.get("est_tokens_saved") or 0)
                if sh_res.get("ok") and sh_sid and sh_saved >= max(30_000, int(cur_tok * 0.15)):
                    sh_summary = (
                        f"Sunbeam Auto-Shake: {sh_res.get('folded_blocks')} tool outputs folded "
                        f"(-~{sh_saved / 1000.0:.1f}k tok · 0 turns dropped)"
                    )
                    rel = schedule_reload(
                        sh_sid,
                        old_session_id=session_id,
                        summary=sh_summary,
                        allow_shell_wrapper=False,
                        copy_fallback=False,
                    )
                    if rel.get("scheduled"):
                        _write_secure(
                            STATE_DIR / f"autocompact_cd_{session_hash(sh_sid)}.json",
                            json.dumps({"ts": time.time(), "cur_tok": max(0, cur_tok - sh_saved), "trigger_tok": trigger_tok}),
                        )
                        return {"systemMessage": f"☀ {sh_summary} · switching via {rel['label']} (/resume {sh_sid})..."}
                if isinstance(sh_fp, str) and sh_fp:
                    try:
                        Path(sh_fp).unlink(missing_ok=True)
                    except OSError:
                        pass
                if sh_sid:
                    unlink_session_memory(sh_sid, cwd=cwd)
        except Exception as exc:
            _debug(cfg, f"proactive stop tier-1 shake skipped: {request_error(exc)}")

        # Tier 2: OMP-parity Rich Sunbeam Compact (~64k tok / 256k chars on 1M, ~32k tok on 200k + last 3 turns)
        t2_rem = stop_deadline - time.monotonic()
        if t2_rem < 15.0:
            return None
        res = compact_session(tp_path, timeout_total_s=min(55.0, t2_rem))
        pre_t = int(res.get("pre_tokens") or 0)
        chain_t = int(res.get("chain_msg_tokens") or 0)
        post_t = int(res.get("post_tokens") or 0)
        new_sid = str(res.get("new_session_id") or "")
        fork_path = res.get("fork_path")
        # Evaluate savings strictly on message-content tokens (excludes fixed system prompt overhead!)
        msg_saved = max(0, chain_t - post_t)
        msg_pct = (100.0 * msg_saved / chain_t) if chain_t > 0 else 0.0
        if not (res.get("ok") and new_sid and msg_saved >= 15_000 and msg_pct >= 12.0):
            if isinstance(fork_path, str) and fork_path:
                try:
                    Path(fork_path).unlink(missing_ok=True)
                except OSError:
                    pass
            if new_sid:
                unlink_session_memory(new_sid, cwd=cwd)
            return None
        saved_disp = max(0, pre_t - post_t)
        pct_disp = (100.0 * saved_disp / pre_t) if pre_t > 0 else 0.0
        summary = (
            f"Sunbeam Proactive Compact: ~{pre_t / 1000.0:.1f}k → ~{post_t / 1000.0:.1f}k tok "
            f"(-{pct_disp:.0f}% · ~{saved_disp / 1000.0:.1f}k saved)"
        )
        rel = schedule_reload(
            new_sid,
            old_session_id=session_id,
            summary=summary,
            allow_shell_wrapper=False,
            copy_fallback=False,
        )
        if not rel.get("scheduled"):
            if isinstance(fork_path, str) and fork_path:
                try:
                    Path(fork_path).unlink(missing_ok=True)
                except OSError:
                    pass
            if new_sid:
                unlink_session_memory(new_sid, cwd=cwd)
            return None
        # Seed cooldown on the new fork too so chained Stop events never immediately re-compact
        _write_secure(
            STATE_DIR / f"autocompact_cd_{session_hash(new_sid)}.json",
            json.dumps({"ts": time.time(), "cur_tok": post_t, "trigger_tok": trigger_tok}),
        )
        return {"systemMessage": f"☀ {summary} · switching via {rel['label']} (/resume {new_sid})..."}
    except Exception as exc:
        _debug(cfg, f"proactive stop auto-compact fail-open: {request_error(exc)}")
        return None


def handle_post_compact(event: dict[str, Any]) -> str | None:
    """Clears pre-compaction ShapeState/spills and re-injects the verbatim Sunbeam Compaction Anchor."""
    session_id = str(event.get("session_id") or "")
    if session_id:
        clear_shape_state(session_id)
    cfg, _ = load_effective_config()
    if not cfg.get("enabled", True) or not cfg.get("compact_anchor", True):
        return None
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
    """Cleans up per-session temp state, spawns exit-shake worker first, then prunes expired cache."""
    session_id = str(event.get("session_id") or "")
    if session_id:
        for p in (_session_state_path(session_id), _compact_anchor_path(session_id)):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        clear_shape_state(session_id)

    spawned = False
    cfg, _ = load_effective_config()
    if cfg.get("enabled", True) and cfg.get("shake_on_exit", True):
        skip_handoff = False
        if session_id:
            try:
                from sunbeam_reload import is_reload_handoff_active  # noqa: E402

                if is_reload_handoff_active(session_id):
                    _debug(cfg, f"skip exit-shake on reload handoff for {session_id}")
                    skip_handoff = True
            except Exception:
                pass

        reason = str(event.get("reason") or "").strip().lower()
        tp = str(event.get("transcript_path") or "").strip()
        if not skip_handoff and reason in _TRUE_EXIT_REASONS and tp and Path(tp).is_file():
            min_tok = int(cfg.get("shake_min_context_tokens", 80000))
            ctx_tokens = estimate_context_tokens(event)
            if min_tok <= 0 or ctx_tokens >= min_tok:
                spawned = _spawn_exit_shake_worker(tp, reason, str(event.get("cwd") or ""))
            else:
                _debug(cfg, f"skip exit-shake below threshold ({ctx_tokens} < {min_tok})")

    # Opportunistic cache pruning runs AFTER spawning exit-shake worker so it can never starve the 3s timeout!
    prune_expired_spills()
    prune_expired_memory()
    return spawned


def _extract_pending_subagent_prompt(transcript_path: str, agent_type: str) -> str:
    """
    Recovers the subagent's `prompt`/`description` from the latest `Agent`/`Task` `tool_use` call
    in the tail of `transcript_path` (since Claude Code's `SubagentStart` payload omits prompt text).
    """
    p = Path(transcript_path)
    if not p.is_file():
        return ""
    want_type = agent_type.strip().lower()
    fallback = ""
    for ln in reversed(_tail_lines(p, MAX_LIVE_TURN_TAIL_BYTES)):
        if '"tool_use"' not in ln:
            continue
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        if not isinstance(obj, dict) or obj.get("isSidechain"):
            continue
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for blk in reversed(content):
            if not isinstance(blk, dict) or blk.get("type") != "tool_use":
                continue
            tname = str(blk.get("name") or "")
            if tname not in ("Agent", "Task"):
                continue
            inp = blk.get("input") if isinstance(blk.get("input"), dict) else {}
            st = str(inp.get("subagent_type") or inp.get("agent_type") or "").strip().lower()
            desc = str(inp.get("description") or "").strip()
            pr = str(inp.get("prompt") or "").strip()
            combined = f"{desc}: {pr}" if (desc and pr and desc not in pr) else (pr or desc)
            if not combined:
                continue
            if want_type and st == want_type:
                return combined[:800]
            if not fallback:
                fallback = combined[:800]
    return fallback


def handle_subagent_start(event: dict[str, Any]) -> dict[str, Any] | None:
    """
    Subagent Spotlight (`SubagentStart` hook):
      When Claude spawns a subagent, spotlights the parent session's relevant verbatim files,
      errors, and decisions via one `effort="med"` `/v1/fold` pass (`prompt_cache=False` so it
      never evicts the parent's Prefix-KV slot; 10s dedup cache for parallel subagent fan-out;
      strict <=8s fail-open) and injects `additionalContext`.
    """
    cfg, _ = load_effective_config()
    if not cfg.get("enabled", True) or not cfg.get("subagent_spotlight", True):
        return None
    tp = str(event.get("transcript_path") or "").strip()
    session_id = str(event.get("session_id") or "").strip()
    if not tp or not Path(tp).is_file():
        return None

    excerpt, latest_user = extract_transcript_lines(tp, max_chars=28_000)
    if not excerpt or len(excerpt) < 1200:
        return None
    ex_lines = split_lines_lf(excerpt)
    if len(ex_lines) < 24:
        return None

    raw_type = str(event.get("agent_type") or event.get("agentType") or "subagent")
    agent_type = redact_secret_text(strip_control(raw_type)).strip()[:64] or "subagent"
    agent_prompt = str(event.get("prompt") or event.get("description") or "").strip()[:800]
    if not agent_prompt:
        agent_prompt = _extract_pending_subagent_prompt(tp, agent_type)
    parent_prompt = _load_session_prompt(session_id) or latest_user

    # 10s short-lived dedup cache so parallel subagent fan-out doesn't fire N identical fold calls
    cache_key = hashlib.sha256(f"{session_id}:{agent_type}:{agent_prompt[:200]}:{excerpt[-4000:]}".encode("utf-8", errors="ignore")).hexdigest()[:20]
    cache_path = STATE_DIR / f"subagent_brief_{cache_key}.txt"
    cached_ctx = _read_secure(cache_path, max_age_s=10.0)
    if cached_ctx:
        return {
            "hookSpecificOutput": {
                "hookEventName": "SubagentStart",
                "additionalContext": cached_ctx,
            }
        }

    q_parts = [f"Subagent ({agent_type}) starting — preserve key file paths, symbols, constraints, errors, and decisions from the parent session."]
    if agent_prompt:
        q_parts.append(f"Subagent task: {redact_secret_text(agent_prompt)}")
    if parent_prompt:
        q_parts.append(f"Parent goal: {redact_secret_text(parent_prompt)[:600]}")
    query = "\n".join(q_parts)

    timeout_s = min(8.0, max(2.0, float(cfg["timeout_ms"]) / 1000.0))
    sub_sid = f"{session_id}:subagent" if session_id else ""
    try:
        res = call_sunbeam_fold(
            base_url=str(cfg["url"]),
            document=excerpt,
            query=query,
            effort="med",
            budget=0.28,
            session_id=sub_sid,
            timeout_s=timeout_s,
            api_key=str(cfg.get("api_key") or ""),
            prompt_cache=False,
        )
    except Exception as exc:
        _debug(cfg, f"subagent-start fail-open: {request_error(exc)}")
        return None

    if not isinstance(res, dict) or str(res.get("abstention_tier") or "") == "no_hits":
        return None
    lat_ms = max(0.0, float(res.get("latency_ms") or 0.0))
    k_mask = keep_mask_from_fold_response(ex_lines, res, 0.28, dynamic_prob=True, preserve_json_envelope=False)
    if k_mask is not None:
        folded, shown, _ = render_masked_lines(ex_lines, k_mask, include_line_numbers=False)
        n_kept = len(shown)
    else:
        folded = str(res.get("folded_document") or "").strip()
        n_kept = max(0, int(res.get("n_kept") or 0))
    if not folded or n_kept <= 0:
        return None
    if len(folded) > 4800:
        cut = folded.rfind("\n", 0, 4800)
        folded = folded[: cut if cut > 2400 else 4800] + "\n... [truncated]"

    _record_stat({
        "ts": round(time.time(), 1),
        "event": "subagent_spotlight",
        "tool": f"SubagentStart:{agent_type}",
        "n_lines": len(ex_lines),
        "n_kept": n_kept,
        "compression_pct": round(100.0 * (1.0 - min(n_kept, len(ex_lines)) / max(1, len(ex_lines))), 1),
        "est_tokens_saved": max(0, (len(excerpt) - len(folded)) // 4),
        "effort": "med",
        "latency_ms": round(lat_ms, 1),
        "tokens_in": int(res.get("tokens_in") or 0),
        "cached_tokens": int(res.get("cached_tokens") or 0),
    })
    ctx = (
        f"[Sunbeam · Parent Context Spotlight for {agent_type} · {n_kept}/{len(ex_lines)} lines · {lat_ms:.0f}ms]\n"
        f"{folded}"
    )
    _write_secure(cache_path, ctx)
    return {
        "hookSpecificOutput": {
            "hookEventName": "SubagentStart",
            "additionalContext": ctx,
        }
    }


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
        elif mode == "subagent-start":
            out = handle_subagent_start(event)
            if out is not None:
                sys.stdout.write(json.dumps(out))
        elif mode == "pre-compact":
            return handle_pre_compact(event)
        elif mode == "stop":
            out = handle_stop(event)
            if out is not None:
                sys.stdout.write(json.dumps(out))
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
