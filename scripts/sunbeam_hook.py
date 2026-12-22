#!/usr/bin/env python3
"""
Sunbeam Context-Folding Hook for Claude Code (zero external dependencies — pure Python 3 stdlib).

Lifecycle:
  1. `UserPromptSubmit` -> caches the latest user intent per `session_id` (mode 0600 in temp dir).
  2. `PostToolUse` (`Bash|Read|Grep`) -> folds verbose tool outputs (>= SUNBEAM_MIN_LINES) via
     `POST ${SUNBEAM_URL}/v1/fold` and returns shape-preserving `hookSpecificOutput.updatedToolOutput`
     so upstream LLM prompt caching stays 100% intact (only newly returned tool results are folded).

Environment Variables:
  SUNBEAM_URL          Base URL of sunbeam-server (default: http://127.0.0.1:8091)
  SUNBEAM_EFFORT       Matryoshka exit depth: low | med | high (default: high)
  SUNBEAM_BUDGET       Fraction of lines to retain: 0.05..0.95 (default: 0.25)
  SUNBEAM_MIN_LINES    Skip folding outputs with fewer lines (default: 120)
  SUNBEAM_TIMEOUT_MS   HTTP timeout in milliseconds (default: 10000)
  SUNBEAM_API_KEY      Optional Bearer token if server requires auth
  SUNBEAM_DISABLED     Set to "1" or "true" to bypass folding completely
  SUNBEAM_DEBUG        Set to "1" to log diagnostics to stderr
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

STATE_DIR = Path(tempfile.gettempdir()) / "sunbeam-claude-plugin"
CACHE_DIR = Path.home() / ".cache" / "sunbeam-claude-plugin"
STATS_FILE = CACHE_DIR / "stats.jsonl"


def _env_bool(name: str, default: bool = False) -> bool:
    v = os.environ.get(name, "").strip().lower()
    if not v:
        return default
    return v in ("1", "true", "yes", "on")


def _debug(msg: str) -> None:
    if _env_bool("SUNBEAM_DEBUG"):
        sys.stderr.write(f"[sunbeam-hook] {msg}\n")


def _session_state_path(session_id: str) -> Path:
    h = hashlib.sha256((session_id or "default").encode("utf-8", errors="ignore")).hexdigest()[:24]
    return STATE_DIR / f"session_{h}.json"


def _save_session_prompt(session_id: str, prompt: str) -> None:
    if not prompt or not prompt.strip():
        return
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(STATE_DIR, 0o700)
    except OSError:
        pass
    p = _session_state_path(session_id)
    tmp = p.with_suffix(".tmp")
    payload = {"prompt": prompt.strip()[:2000], "ts": time.time()}
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    os.replace(tmp, p)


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
    """
    Extracts `(text, shape_kind)` from Claude Code's `PostToolUse` `tool_response`.
    Preserves exact structure so `rebuild_tool_response` stays schema-valid for Claude Code.
    """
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
        "User-Agent": "sunbeam-claude-plugin/0.1.0",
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


def handle_prompt(event: dict[str, Any]) -> None:
    session_id = str(event.get("session_id") or "")
    prompt = str(event.get("prompt") or "")
    _save_session_prompt(session_id, prompt)


def handle_post_tool(event: dict[str, Any]) -> dict[str, Any] | None:
    if _env_bool("SUNBEAM_DISABLED"):
        return None

    tool_name = str(event.get("tool_name") or "")
    if tool_name not in ("Bash", "Read", "Grep"):
        return None

    tool_input = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    tool_response = event.get("tool_response")
    min_lines = max(20, int(os.environ.get("SUNBEAM_MIN_LINES", "120")))

    # Respect explicit narrow Read(offset, limit) calls so Claude can always zoom into omitted hunks!
    if tool_name == "Read":
        req_limit = tool_input.get("limit")
        if isinstance(req_limit, int) and 0 < req_limit <= min_lines:
            _debug(f"skip explicit narrow Read(limit={req_limit})")
            return None

    raw_text, shape_kind = extract_tool_text(tool_name, tool_response)
    if not raw_text or shape_kind == "unsupported":
        return None

    lines = raw_text.splitlines()
    n_lines = len(lines)
    if n_lines < min_lines:
        _debug(f"skip short {tool_name} ({n_lines} < {min_lines} lines)")
        return None

    session_id = str(event.get("session_id") or "")
    user_prompt = _load_session_prompt(session_id)
    query = build_query(tool_name, tool_input, user_prompt)

    base_url = os.environ.get("SUNBEAM_URL", "http://127.0.0.1:8091").strip()
    effort = os.environ.get("SUNBEAM_EFFORT", "high").strip().lower()
    if effort not in ("low", "med", "high"):
        effort = "high"
    try:
        budget = float(os.environ.get("SUNBEAM_BUDGET", "0.25"))
    except ValueError:
        budget = 0.25
    budget = max(0.05, min(0.95, budget))
    timeout_s = max(1.0, float(os.environ.get("SUNBEAM_TIMEOUT_MS", "10000")) / 1000.0)
    api_key = os.environ.get("SUNBEAM_API_KEY", "").strip()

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
        _debug(f"fail-open on Sunbeam error ({type(exc).__name__}: {exc})")
        return None

    folded = res.get("folded_document")
    if not isinstance(folded, str) or not folded:
        return None

    n_kept = int(res.get("n_kept", 0))
    tier = str(res.get("abstention_tier") or "hit")
    lat_ms = float(res.get("latency_ms", 0.0))
    comp_pct = round(100.0 * (1.0 - (n_kept / max(n_lines, 1))), 1)

    if tier == "no_hits":
        hint = (
            "Re-run Read with explicit offset/limit or narrow your command if you need raw lines."
            if tool_name == "Read"
            else "Narrow the command/pattern if you need specific raw lines."
        )
        banner = f"[Sunbeam: 0 relevant lines detected out of {n_lines} ({effort}, {lat_ms:.0f}ms). {hint}]"
        folded_text = banner
    else:
        zoom_hint = (
            " (use Read with explicit offset/limit to inspect omitted ranges)"
            if tool_name == "Read"
            else ""
        )
        banner = (
            f"[Sunbeam folded {tool_name}: kept {n_kept}/{n_lines} lines "
            f"(-{comp_pct:.1f}%, tier={tier}, effort={effort}, {lat_ms:.0f}ms){zoom_hint}]"
        )
        folded_text = f"{banner}\n{folded}"

    # Only replace if folding actually shortened the payload
    if len(folded_text) >= len(raw_text):
        _debug(f"skip non-shrinking fold ({len(folded_text)} >= {len(raw_text)} chars)")
        return None

    _record_stat({
        "ts": round(time.time(), 1),
        "tool": tool_name,
        "n_lines": n_lines,
        "n_kept": n_kept,
        "compression_pct": comp_pct,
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

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
