#!/usr/bin/env python3
"""
Sunbeam Claude Code Plugin — Aesthetic, Human-Focused CLI & Dashboard (pure Python 3 stdlib).

Commands:
  sunbeam_cli.py status                           Show live dashboard (health, config, savings)
  sunbeam_cli.py config                           Show clean config panel & quick actions
  sunbeam_cli.py config preset <name>             Switch preset (balanced|aggressive|light|compaction-only)
  sunbeam_cli.py config set <key> <value>         Update any setting persistently
  sunbeam_cli.py config on | off                  Toggle Sunbeam folding instantly
  sunbeam_cli.py config reset                     Restore flagship defaults (preserves URL/key)
  sunbeam_cli.py setup                            Interactive 4-step terminal setup wizard
  sunbeam_cli.py fold <file> <query>              Fold any file on demand
  sunbeam_cli.py shake [session] [options]        Estimate or shake bulky historical tool outputs
  sunbeam_cli.py compact [session] [options]      Instant 1–3s Sunbeam compaction fork
  sunbeam_cli.py resume [session] [options]       Shrink a saved session before launching `claude --resume`
  sunbeam_cli.py restore [session|--list]         List or restore SHA-256-verified shake backups
"""
from __future__ import annotations

import getpass
import json
import os
import shutil
import stat
import statistics
import sys
import textwrap
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from sunbeam_client import (  # noqa: E402
    _HTTP_OPENER,
    STATE_DIR,
    STATS_FILE,
    call_sunbeam_fold,
    cwd_hash,
    read_secure,
    record_stat,
    request_error,
    strip_control,
)
from sunbeam_config import (  # noqa: E402
    CONFIG_FILE,
    PRESETS,
    VERSION,
    apply_preset,
    coerce_value,
    detect_preset,
    load_effective_config,
    load_saved_config,
    normalize_base_url,
    request_headers,
    reset_config,
    save_config,
    update_setting,
    validate_api_key,
)
from sunbeam_shake import (  # noqa: E402
    compact_session,
    list_backups,
    resolve_transcript_path,
    restore_session,
    shake_session,
)

W = 80
LABEL_W = 18
MAX_PROBE_BYTES = 256 * 1024
MAX_FOLD_FILE_BYTES = 4 * 1024 * 1024


def _char_width(ch: str) -> int:
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _disp_width(s: str) -> int:
    return sum(_char_width(ch) for ch in s)


def _truncate_disp(s: str, max_w: int) -> str:
    if _disp_width(s) <= max_w:
        return s
    out: list[str] = []
    cur = 0
    for ch in s:
        cw = _char_width(ch)
        if cur + cw + 1 > max_w:
            break
        out.append(ch)
        cur += cw
    return "".join(out) + "…"


def _bar(frac: float, width: int = 16) -> str:
    f = max(0.0, min(1.0, frac))
    filled = int(round(f * width))
    return "█" * filled + "░" * (width - filled)


def _fmt_tok(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _fmt_pct(ratio: float) -> str:
    return f"{ratio * 100:.0f}%"


def _mask_key(k: str) -> str:
    return "set (hidden)" if k else "none"


def _box_top(title: str, badge: str = "") -> str:
    left = f"╭─ ☀ {title} "
    right = f" {badge} ─╮" if badge else "─╮"
    fill = max(1, W - _disp_width(left) - _disp_width(right))
    return f"{left}{'─' * fill}{right}"


def _box_mid(title: str = "") -> str:
    if not title:
        return f"├{'─' * (W - 2)}┤"
    left = f"├─ {title} "
    fill = max(1, W - _disp_width(left) - 1)
    return f"{left}{'─' * fill}┤"


def _box_row(label: str, value: str, label_w: int = LABEL_W) -> str:
    inner = _truncate_disp(f"  {label:<{label_w}} {value}", W - 3)
    pad = max(0, (W - 2) - _disp_width(inner))
    return f"│{inner}{' ' * pad}│"


def _box_row_wrap(label: str, value: str, label_w: int = LABEL_W) -> list[str]:
    """Wraps long diagnostics across multiple aligned box rows so errors are never truncated."""
    val_w = max(20, (W - 3) - 2 - label_w - 1)
    wrapped = textwrap.wrap(value, width=val_w) or [""]
    rows = [_box_row(label, wrapped[0], label_w=label_w)]
    for cont in wrapped[1:]:
        rows.append(_box_row("", cont, label_w=label_w))
    return rows


def _box_line(text: str) -> str:
    inner = _truncate_disp(f"  {text}", W - 3)
    pad = max(0, (W - 2) - _disp_width(inner))
    return f"│{inner}{' ' * pad}│"


def _box_bot() -> str:
    return f"╰{'─' * (W - 2)}╯"


def _probe_server(
    base_url: str, timeout: float = 2.5, *, api_key: str = ""
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str]:
    try:
        base = normalize_base_url(base_url)
        headers = request_headers(base, api_key)
    except ValueError as exc:
        return None, None, str(exc)

    if api_key:
        # A no-body authenticated GET verifies access without submitting inference.
        req = urllib.request.Request(f"{base}/v1/fold", headers=headers, method="GET")
        try:
            with _HTTP_OPENER.open(req, timeout=timeout) as response:
                if response.status != 204:
                    return None, None, "Expected HTTP 204. Check SUNBEAM_URL and its endpoint prefix."
                return {"authenticated": True, "ready": True}, None, ""
        except urllib.error.HTTPError as exc:
            return None, None, request_error(exc)
        except (OSError, ValueError, HTTPException) as exc:
            return None, None, request_error(exc)

    def fetch(path: str) -> dict[str, Any]:
        request = urllib.request.Request(f"{base}/{path}", headers=headers)
        with _HTTP_OPENER.open(request, timeout=timeout) as response:
            result = json.loads(response.read(MAX_PROBE_BYTES))
            if not isinstance(result, dict):
                raise ValueError("Expected a JSON object")
            return result

    try:
        health = fetch("health")
        if not health or health.get("ready") is False:
            return None, None, "Sunbeam is not ready."
    except (OSError, ValueError, HTTPException) as exc:
        return None, None, request_error(exc)
    try:
        metrics = fetch("metrics")
    except (OSError, ValueError, HTTPException):
        metrics = None
    return health, metrics, ""


def _probe_config(cfg: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str]:
    return _probe_server(
        str(cfg["url"]), timeout=min(10.0, cfg["timeout_ms"] / 1000), api_key=cfg["api_key"]
    )


def _load_local_stats() -> list[dict[str, Any]]:
    raw = read_secure(STATS_FILE, max_bytes=2 * 1024 * 1024)
    if not raw:
        return []
    rows = []
    for ln in raw.splitlines():
        if ln.strip():
            try:
                obj = json.loads(ln)
                if isinstance(obj, dict):
                    rows.append(obj)
            except Exception:
                pass
    return rows


def _load_last_shake() -> dict[str, Any] | None:
    raw = read_secure(STATE_DIR / f"last_shake_{cwd_hash(os.getcwd())}.json")
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def cmd_status() -> int:
    cfg, overrides = load_effective_config()
    health, metrics, err = _probe_config(cfg)
    enabled = bool(cfg["enabled"])
    badge = "● ACTIVE" if (enabled and health) else ("○ PAUSED" if not enabled else "✕ OFFLINE")

    lines = [_box_top(f"Sunbeam Status v{VERSION}", badge)]
    if health:
        lines.append(_box_row("Server", f"● Online · {cfg['url']}"))
        if health.get("authenticated"):
            lines.append(_box_row("Authentication", "Bearer · GET /v1/fold · HTTP 204"))
        else:
            raw_depths = health.get("exit_depths")
            depths = ",".join(f"L{int(d)}" for d in raw_depths if isinstance(d, int)) if isinstance(raw_depths, list) else "?"
            model_s = strip_control(str(health.get("model") or "unknown"))[:32]
            backend_s = strip_control(str(health.get("backend") or "?"))[:16]
            lines.append(_box_row("Model", f"{model_s} ({backend_s}, {depths})"))
    else:
        lines.append(_box_row("Server", f"✕ Check failed · {cfg['url']}"))
        lines.extend(_box_row_wrap("Error", err))

    if isinstance(metrics, dict):
        req_n = int(metrics.get("total_requests") or 0)
        q_n = int(metrics.get("total_queries") or 0)
        tok_in = int(metrics.get("total_tokens_in") or 0)
        tok_c = int(metrics.get("total_cached_tokens") or 0)
        c_pct = (100.0 * tok_c / tok_in) if tok_in > 0 else 0.0
        avg_ms = float(metrics.get("avg_latency_ms") or 0.0)
        lines.append(_box_row("Server Traffic", f"{req_n} req · {q_n} q · {_fmt_tok(tok_in)} tok ({c_pct:.0f}% cached)"))
        lines.append(_box_row("Server Latency", f"{avg_ms:.0f} ms avg · {int(metrics.get('total_errors') or 0)} errors"))

    lines.append(_box_mid("Active Profile"))
    mode_tag = f"{cfg['preset']}" + (" (env overrides active)" if overrides else "")
    lines.append(_box_row("Preset", mode_tag))
    if cfg["tools"]:
        tools_s = ", ".join(cfg["tools"])
        lines.append(_box_row("Live Folding", f"{_fmt_pct(cfg['budget'])} · ≥{cfg['min_lines']} ln · {tools_s}"))
    else:
        lines.append(_box_row("Live Folding", "off (compaction anchor only)"))
    if cfg["high_context_tokens"] and cfg["tools"]:
        lines.append(
            _box_row(
                "Adaptive Pressure",
                f"≥{_fmt_tok(cfg['high_context_tokens'])} tok → {_fmt_pct(cfg['high_context_budget'])} (≥{cfg['high_context_min_lines']} ln)",
            )
        )
    else:
        lines.append(_box_row("Adaptive Pressure", "off"))
    anchor_s = (
        f"● On · {_fmt_pct(cfg['compact_budget'])} (≤{_fmt_tok(cfg['compact_max_chars'])} chars, keep {cfg['compact_keep_recent_turns']} turns)"
        if cfg["compact_anchor"]
        else "○ Off"
    )
    lines.append(_box_row("Compact Anchor", anchor_s))
    shake_s = (
        f"● On · ≥{_fmt_tok(cfg['shake_min_context_tokens'])} tok → {_fmt_pct(cfg['shake_budget'])} (keep {cfg['shake_keep_recent_turns']} turns)"
        if cfg["shake_on_exit"]
        else "○ Off"
    )
    lines.append(_box_row("Exit Auto-Shake", shake_s))
    lines.append(_box_row("MCP + Scout", "● 5 spotlight tools + sunbeam-scout subagent"))

    rows = _load_local_stats()
    lines.append(_box_mid("Your Session Savings"))
    hook_rows = [r for r in rows if r.get("event", "post_tool") in ("post_tool", "cli_fold")]
    mcp_rows = [r for r in rows if str(r.get("event", "")).startswith("mcp_")]
    shake_rows = [r for r in rows if r.get("event") in ("shake_fork", "shake_in_place", "sunbeam_compact")]
    compact_rows = [r for r in rows if r.get("event") == "pre_compact"]

    fold_rows = hook_rows + mcp_rows
    if fold_rows:
        comps = [float(r.get("compression_pct") or 0.0) for r in fold_rows]
        lats = [float(r.get("latency_ms") or 0.0) for r in fold_rows]
        tot_in = sum(int(r.get("n_lines") or 0) for r in fold_rows)
        tot_kept = sum(int(r.get("n_kept") or 0) for r in fold_rows)
        tok_saved = sum(int(r.get("est_tokens_saved") or 0) for r in fold_rows)
        avg_comp = statistics.mean(comps)
        med_lat = statistics.median(lats)
        lines.append(_box_row("Compression", f"{_bar(avg_comp / 100.0)} {avg_comp:.1f}% avg"))
        lines.append(_box_row("Folded Outputs", f"{len(hook_rows)} hooks + {len(mcp_rows)} MCP · {tot_kept}/{tot_in} lines"))
        lines.append(_box_row("Est. Saved", f"~{_fmt_tok(tok_saved)} tokens · {med_lat:.0f} ms median"))
    else:
        lines.append(_box_line("No folded tool outputs yet — read a large file to see live stats."))

    if shake_rows:
        sh_tok = sum(int(r.get("est_tokens_saved") or 0) for r in shake_rows)
        lines.append(_box_row("Shake & Compact", f"{len(shake_rows)} runs · ~{_fmt_tok(sh_tok)} tokens reclaimed"))
    if compact_rows:
        lines.append(_box_row("Compact Anchors", f"{len(compact_rows)} saved across compactions"))

    last_sh = _load_last_shake()
    if last_sh:
        sid_short = str(last_sh.get("session_id") or "")[:8]
        lines.append(
            _box_row(
                "Last Exit Shake",
                f"session {sid_short}… · {last_sh.get('folded_blocks')} blocks (-~{_fmt_tok(int(last_sh.get('est_tokens_saved') or 0))} tok)",
            )
        )

    lines.append(_box_bot())
    print("\n".join(lines))
    return 0


def cmd_config_show() -> int:
    cfg, overrides = load_effective_config()
    health, _, err = _probe_config(cfg)

    def _tag_any(keys: tuple[str, ...], val_s: str) -> str:
        envs = [overrides[k] for k in keys if k in overrides]
        return f"{val_s}  [{', '.join(envs)}]" if envs else val_s

    def _tag(k: str, val_s: str) -> str:
        return _tag_any((k,), val_s)

    high_ctx_str = (
        f"{_fmt_tok(cfg['high_context_tokens'])} tok → {_fmt_pct(cfg['high_context_budget'])} / ≥{cfg['high_context_min_lines']} ln"
        if cfg["high_context_tokens"]
        else "off"
    )
    shake_exit_str = (
        f"● On · ≥{_fmt_tok(cfg['shake_min_context_tokens'])} tok → {_fmt_pct(cfg['shake_budget'])} (keep {cfg['shake_keep_recent_turns']} turns)"
        if cfg["shake_on_exit"]
        else "○ Off"
    )

    lines = [
        _box_top(f"Sunbeam Configuration v{VERSION}", f"preset: {cfg['preset']}"),
        _box_row("Enabled", _tag("enabled", "● On" if cfg["enabled"] else "○ Off")),
        *_box_row_wrap("Server URL", _tag("url", str(cfg["url"]))),
    ]
    if health:
        lines.append(_box_row("Connection", "online"))
    else:
        lines.extend(_box_row_wrap("Connection", err))
    lines.extend([
        _box_row("API Key", _tag("api_key", _mask_key(str(cfg["api_key"])))),
        _box_row("Effort", _tag("effort", f"{cfg['effort']}  (low | med | high)")),
        _box_mid("Live Tool Folding (PostToolUse)"),
        *_box_row_wrap("Tools", _tag("tools", ", ".join(cfg["tools"]) or "none")),
        _box_row("Budget", _tag("budget", f"{_fmt_pct(cfg['budget'])} kept  ({_bar(1.0 - cfg['budget'], 10)} saved)")),
        _box_row("Min Lines", _tag("min_lines", f"{cfg['min_lines']} lines")),
        _box_row("Min Context", _tag("min_context_tokens", f"{_fmt_tok(cfg['min_context_tokens'])} tok (0 = always)")),
        *_box_row_wrap(
            "High Context",
            _tag_any(("high_context_tokens", "high_context_budget", "high_context_min_lines"), high_ctx_str),
        ),
        _box_mid("Compaction & Pre-Resume Shake"),
        _box_row("Compact Anchor", _tag("compact_anchor", "● On" if cfg["compact_anchor"] else "○ Off")),
        *_box_row_wrap(
            "Compact Budget",
            _tag_any(
                ("compact_budget", "compact_max_chars", "compact_keep_recent_turns"),
                f"{_fmt_pct(cfg['compact_budget'])} · ≤{_fmt_tok(cfg['compact_max_chars'])} chars · keep {cfg['compact_keep_recent_turns']} turns",
            ),
        ),
        *_box_row_wrap(
            "Shake on Exit",
            _tag_any(
                ("shake_on_exit", "shake_min_context_tokens", "shake_budget", "shake_keep_recent_turns"),
                shake_exit_str,
            ),
        ),
        _box_row("Timeout", _tag("timeout_ms", f"{cfg['timeout_ms']} ms (fail-open)")),
        _box_mid("Presets"),
    ])
    for pname, pvals in PRESETS.items():
        mark = "▸" if cfg["preset"] == pname else " "
        lines.append(_box_line(f"{mark} {pname:<16} {pvals['description']}"))

    lines.append(_box_mid("Quick Actions"))
    lines.append(_box_line("/sunbeam:config preset <balanced|aggressive|light|compaction-only>"))
    lines.append(_box_line("/sunbeam:config set <url|effort|budget|shake-on-exit|tools> <val>"))
    lines.append(_box_line("/sunbeam:shake  |  /sunbeam:compact  |  /sunbeam:restore"))
    lines.append(_box_bot())
    print("\n".join(lines))
    return 0


def cmd_config(args: list[str]) -> int:
    if not args or args[0] in ("show", "get", "view"):
        return cmd_config_show()
    sub = args[0].lower()
    if sub in ("on", "enable"):
        update_setting("enabled", "true")
        print("☀ Sunbeam enabled.")
        return cmd_config_show()
    if sub in ("off", "disable"):
        update_setting("enabled", "false")
        print("○ Sunbeam paused (fail-open passthrough). Re-enable with `/sunbeam:config on`.")
        return 0
    if sub == "reset":
        reset_config(keep_url=True)
        print("☀ Restored flagship `balanced` defaults (preserved Server URL & API key).")
        return cmd_config_show()
    if sub == "preset":
        if len(args) < 2:
            sys.stderr.write(f"Choose a preset: {', '.join(PRESETS)}\n")
            return 2
        try:
            apply_preset(args[1])
            print(f"☀ Switched preset to `{args[1].lower()}`.")
            return cmd_config_show()
        except ValueError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 2
    if sub == "set":
        if len(args) < 3:
            sys.stderr.write("Usage: /sunbeam:config set <key> <value>\n")
            return 2
        try:
            k, val, _ = update_setting(args[1], " ".join(args[2:]))
            shown = _mask_key(str(val)) if k == "api_key" else val
            print(f"☀ Saved `{k}` = `{shown}` ({CONFIG_FILE})")
            return cmd_config_show()
        except ValueError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 2
    if sub in PRESETS:
        apply_preset(sub)
        print(f"☀ Switched preset to `{sub}`.")
        return cmd_config_show()
    if len(args) >= 2:
        try:
            k, val, _ = update_setting(args[0], " ".join(args[1:]))
            shown = _mask_key(str(val)) if k == "api_key" else val
            print(f"☀ Saved `{k}` = `{shown}` ({CONFIG_FILE})")
            return cmd_config_show()
        except ValueError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 2
    sys.stderr.write("Usage: sunbeam_cli.py config [show | preset <name> | set <key> <value> | on | off | reset]\n")
    return 2


def cmd_setup() -> int:
    """Interactive 4-step aesthetic terminal setup wizard (masks secrets via getpass)."""
    cfg = load_saved_config()
    print(_box_top("Sunbeam Interactive Setup", f"v{VERSION}"))
    print(_box_line("Configure Sunbeam once — settings persist across sessions."))
    print(_box_bot())
    print()

    try:
        while True:
            raw_url = input(f"1/4 Sunbeam server URL [{cfg['url']}]: ").strip() or str(cfg["url"])
            try:
                url = coerce_value("url", raw_url)
                break
            except ValueError as exc:
                print(f"    ! Invalid URL: {exc}")

        if url != cfg["url"]:
            cfg["api_key"] = ""

        print("\n2/4 Choose a preset:")
        names = list(PRESETS.keys())
        for i, name in enumerate(names, 1):
            star = " (recommended)" if name == "balanced" else ""
            print(f"    {i}. {name:<16}{star} — {PRESETS[name]['description']}")
        while True:
            choice = input(f"    Preset [{cfg['preset']}]: ").strip().lower()
            if not choice:
                preset = cfg["preset"] if cfg["preset"] in PRESETS else "balanced"
                break
            if choice.isdigit() and 1 <= int(choice) <= len(names):
                preset = names[int(choice) - 1]
                break
            if choice in PRESETS:
                preset = choice
                break
            print(f"    ! Choose 1-{len(names)} or one of: {', '.join(names)}")

        while True:
            raw_eff = input(f"\n3/4 Model depth effort (low | med | high) [{cfg['effort']}]: ").strip() or str(cfg["effort"])
            try:
                effort = coerce_value("effort", raw_eff)
                break
            except ValueError as exc:
                print(f"    ! {exc}")

        while True:
            raw_key = getpass.getpass(
                f"\n4/4 Optional Bearer API key [{_mask_key(str(cfg['api_key']))}, Enter=keep, 'clear'=remove]: "
            ).strip()
            if not raw_key:
                new_key = None
                break
            cand_key = coerce_value("api_key", raw_key)
            try:
                if cand_key:
                    validate_api_key(cand_key)
                new_key = cand_key
                break
            except ValueError as exc:
                print(f"    ! {exc}")
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled without changes.")
        return 130

    for k, v in PRESETS[preset].items():
        if k != "description":
            cfg[k] = list(v) if isinstance(v, list) else v
    cfg["url"] = url
    cfg["effort"] = effort
    cfg["enabled"] = True
    if new_key is not None:
        cfg["api_key"] = new_key
    cfg["preset"] = detect_preset(cfg)
    save_config(cfg)
    print(f"\n☀ Saved to {CONFIG_FILE}\n")
    return cmd_config_show()


def cmd_fold(file_path: str, query: str) -> int:
    p = Path(file_path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(p), flags)
    except FileNotFoundError:
        sys.stderr.write(f"File not found: {file_path}\n")
        return 1
    except OSError as exc:
        sys.stderr.write(f"Failed to open {file_path}: {exc}\n")
        return 1
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            sys.stderr.write(f"Not a regular file: {file_path}\n")
            return 1
        if st.st_size > MAX_FOLD_FILE_BYTES:
            sys.stderr.write(f"File exceeds {MAX_FOLD_FILE_BYTES // (1024 * 1024)} MiB safety limit: {file_path}\n")
            return 1
        with os.fdopen(fd, "rb") as f:
            fd = -1
            raw_bytes = f.read(MAX_FOLD_FILE_BYTES + 1)
        if len(raw_bytes) > MAX_FOLD_FILE_BYTES:
            sys.stderr.write(f"File exceeds {MAX_FOLD_FILE_BYTES // (1024 * 1024)} MiB safety limit: {file_path}\n")
            return 1
        if b"\x00" in raw_bytes:
            sys.stderr.write(f"Binary file not supported: {file_path}\n")
            return 1
        doc = raw_bytes.decode("utf-8", errors="ignore")
    except OSError as exc:
        sys.stderr.write(f"Failed to read {file_path}: {exc}\n")
        return 1
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    cfg, _ = load_effective_config()
    try:
        res = call_sunbeam_fold(
            base_url=str(cfg["url"]),
            document=doc,
            query=query,
            effort=str(cfg["effort"]),
            budget=float(cfg["budget"]),
            session_id="cli-fold",
            timeout_s=max(1.0, float(cfg["timeout_ms"]) / 1000.0),
            api_key=str(cfg.get("api_key") or ""),
        )
    except Exception as exc:
        sys.stderr.write(f"{request_error(exc)} Run /sunbeam:status for connection details.\n")
        return 1

    folded_doc = str(res.get("folded_document") or "")
    n_lines = max(1, int(res.get("n_lines") or len(doc.splitlines()) or 1))
    n_kept = max(0, int(res.get("n_kept") or 0))
    lat_ms = float(res.get("latency_ms") or 0.0)
    record_stat(
        {
            "ts": round(time.time(), 1),
            "event": "cli_fold",
            "tool": "cli_fold",
            "n_lines": n_lines,
            "n_kept": n_kept,
            "compression_pct": max(0.0, round(100.0 * (1.0 - min(n_kept, n_lines) / n_lines), 1)),
            "est_tokens_saved": max(0, (len(doc) - len(folded_doc)) // 4),
            "effort": str(cfg["effort"]),
            "latency_ms": round(lat_ms, 1),
            "tokens_in": int(res.get("tokens_in") or 0),
            "cached_tokens": int(res.get("cached_tokens") or 0),
        },
        stats_file=STATS_FILE,
    )
    print(
        f"[Sunbeam · {file_path} · {n_kept}/{n_lines} lines · "
        f"{res.get('abstention_tier')} · {lat_ms:.0f}ms]"
    )
    print(folded_doc)
    return 0


def _parse_flag_args(
    args: list[str],
    *,
    bool_flags: set[str],
    val_flags: set[str],
) -> tuple[list[str], dict[str, Any]]:
    """Strict CLI flag parser supporting `--key=value`, `--key value`, `--`, and rejecting unknown flags."""
    pos: list[str] = []
    flags: dict[str, Any] = {}
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            flags["extra"] = args[i + 1 :]
            break
        if tok in ("-h", "--help"):
            flags["help"] = True
            i += 1
            continue
        if tok.startswith("--"):
            if "=" in tok:
                name, val = tok[2:].split("=", 1)
                if name in val_flags:
                    flags[name] = val
                    i += 1
                    continue
                if name in bool_flags:
                    raise ValueError(f"Flag `--{name}` does not take a value.")
                raise ValueError(f"Unknown option `--{name}`.")
            name = tok[2:]
            if name in bool_flags:
                flags[name] = True
                i += 1
                continue
            if name in val_flags:
                if i + 1 >= len(args):
                    raise ValueError(f"Option `--{name}` requires a value.")
                flags[name] = args[i + 1]
                i += 2
                continue
            raise ValueError(f"Unknown option `--{name}`.")
        if tok.startswith("-") and len(tok) > 1:
            raise ValueError(f"Unknown option `{tok}`.")
        pos.append(tok)
        i += 1
    return pos, flags


def cmd_shake(args: list[str]) -> int:
    try:
        pos, flags = _parse_flag_args(
            args,
            bool_flags={"estimate", "fork", "in-place"},
            val_flags={"keep-turns", "budget", "query"},
        )
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2
    if flags.get("help"):
        print("Usage: sunbeam_cli.py shake [session-uuid] [--estimate|--fork|--in-place] [--keep-turns N] [--budget B] [--query Q]")
        return 0
    if len(pos) > 1:
        sys.stderr.write("Error: unexpected extra positional arguments (quote multi-word --query values).\n")
        return 2

    session_arg = pos[0] if pos else ""
    mode = "fork"
    if flags.get("estimate"):
        mode = "estimate"
    elif flags.get("in-place"):
        mode = "in_place"

    try:
        keep_turns = coerce_value("shake_keep_recent_turns", flags["keep-turns"]) if "keep-turns" in flags else None
        budget = coerce_value("shake_budget", flags["budget"]) if "budget" in flags else None
        tp = resolve_transcript_path(session_arg)
        res = shake_session(
            tp,
            mode=mode,
            keep_recent_turns=keep_turns,
            budget=budget,
            query=str(flags.get("query") or ""),
        )
    except Exception as exc:
        sys.stderr.write(f"Shake failed: {exc}\n")
        return 1

    lines = [_box_top("Sunbeam Transcript Shake", mode.upper())]
    lines.append(_box_row("Source Session", str(res.get("session_id") or "")))
    if mode == "estimate":
        lines.append(_box_row("Active Context", f"~{_fmt_tok(int(res.get('active_tokens') or 0))} tokens"))
        lines.append(_box_row("Eligible Blocks", f"{res.get('eligible_blocks')} historical tool outputs"))
        lines.append(_box_row("Est. Reclaimable", f"~{_fmt_tok(int(res.get('est_tokens_savable') or 0))} tokens (keep {res.get('keep_recent_turns')} turns)"))
        lines.append(_box_mid("Next Step"))
        lines.append(_box_line("Run `/sunbeam:shake` to create a lean resumable fork."))
    elif not res.get("ok"):
        status_label = f"Skipped ({res['skipped']})" if res.get("skipped") else "Failed"
        lines.append(_box_row("Status", status_label))
        lines.extend(_box_row_wrap("Reason", str(res.get("error") or res.get("reason") or "Unknown error.")))
        lines.append(_box_bot())
        print("\n".join(lines))
        return 1
    elif int(res.get("folded_blocks") or 0) == 0:
        lines.append(_box_row("Result", str(res.get("message") or "Already lean.")))
    else:
        lines.append(_box_row("Folded Blocks", f"{res.get('folded_blocks')} historical tool outputs"))
        lines.append(_box_row("Est. Reclaimed", f"~{_fmt_tok(int(res.get('est_tokens_saved') or 0))} tokens ({res.get('elapsed_ms')} ms)"))
        if mode == "fork":
            lines.append(_box_row("Forked Session", str(res.get("new_session_id") or "")))
            lines.append(_box_mid("Resume Shaken Session"))
            lines.append(_box_line(str(res.get("resume_cmd") or "")))
        else:
            lines.append(_box_row("Undo Backup", "Saved (.jsonl.gz) · restore via `/sunbeam:restore`"))
    lines.append(_box_bot())
    print("\n".join(lines))
    return 0


def cmd_compact(args: list[str]) -> int:
    try:
        pos, flags = _parse_flag_args(
            args,
            bool_flags={"keep-history"},
            val_flags={"keep-turns", "budget", "query"},
        )
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2
    if flags.get("help"):
        print("Usage: sunbeam_cli.py compact [session-uuid] [--keep-turns N] [--budget B] [--query Q] [--keep-history]")
        return 0
    if len(pos) > 1:
        sys.stderr.write("Error: unexpected extra positional arguments (quote multi-word --query values).\n")
        return 2

    session_arg = pos[0] if pos else ""
    try:
        keep_turns = coerce_value("compact_keep_recent_turns", flags["keep-turns"]) if "keep-turns" in flags else None
        budget = coerce_value("compact_budget", flags["budget"]) if "budget" in flags else None
        tp = resolve_transcript_path(session_arg)
        res = compact_session(
            tp,
            keep_recent_turns=keep_turns,
            budget=budget,
            query=str(flags.get("query") or ""),
            drop_history=not bool(flags.get("keep-history")),
        )
    except Exception as exc:
        sys.stderr.write(f"Instant compact failed: {exc}\n")
        return 1

    pre_t = int(res.get("pre_tokens") or 0)
    post_t = int(res.get("post_tokens") or 0)
    saved_t = int(res.get("est_tokens_saved") or 0)
    pct = (100.0 * saved_t / pre_t) if pre_t > 0 else 0.0
    kept_turns = int(res.get("preserved_turns") or 0)
    preserved_s = (
        f"Last {kept_turns} turn{'s' if kept_turns != 1 else ''} verbatim + {res.get('touched_files')} modified files"
        if kept_turns > 0
        else f"Active goal + verbatim evidence + {res.get('touched_files')} modified files"
    )

    lines = [
        _box_top("Sunbeam Instant Compact", f"{res.get('elapsed_ms')} ms"),
        _box_row("Source Session", str(res.get("session_id") or "")),
        _box_row("Compacted Fork", str(res.get("new_session_id") or "")),
        _box_row("Context Cut", f"~{_fmt_tok(pre_t)} → ~{_fmt_tok(post_t)} tok (-{pct:.0f}% · ~{_fmt_tok(saved_t)} saved)"),
        _box_row("Preserved", preserved_s),
        _box_mid("Resume Compacted Session (Original Untouched)"),
        _box_line(str(res.get("resume_cmd") or "")),
        _box_bot(),
    ]
    print("\n".join(lines))
    return 0


def cmd_resume(args: list[str]) -> int:
    """Pre-shrinks a saved session BEFORE Claude Code loads it, then execs `claude --resume`."""
    try:
        pos, flags = _parse_flag_args(
            args,
            bool_flags={"compact", "keep-history"},
            val_flags={"keep-turns", "budget", "query"},
        )
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2
    if flags.get("help"):
        print("Usage: sunbeam_cli.py resume [session-uuid] [--compact] [--keep-turns N] [--budget B] [--query Q] [--keep-history] [-- <claude args>]")
        return 0
    if len(pos) > 1:
        sys.stderr.write("Error: unexpected extra positional arguments (quote multi-word --query values).\n")
        return 2

    session_arg = pos[0] if pos else ""
    extra = list(flags.get("extra") or [])
    use_compact = bool(flags.get("compact"))

    claude_bin = shutil.which("claude")
    if not claude_bin:
        sys.stderr.write("Could not find `claude` on PATH.\n")
        return 1

    try:
        tp = resolve_transcript_path(session_arg)
    except Exception as exc:
        sys.stderr.write(f"Could not locate session to resume: {exc}\n")
        return 1

    target_sid = tp.stem
    try:
        if use_compact:
            keep_turns = coerce_value("compact_keep_recent_turns", flags["keep-turns"]) if "keep-turns" in flags else None
            budget = coerce_value("compact_budget", flags["budget"]) if "budget" in flags else None
            res = compact_session(
                tp,
                keep_recent_turns=keep_turns,
                budget=budget,
                query=str(flags.get("query") or ""),
                drop_history=not bool(flags.get("keep-history")),
            )
            target_sid = str(res["new_session_id"])
            print(
                f"☀ Sunbeam compacted {res['session_id'][:8]}… → {target_sid[:8]}… "
                f"(-~{_fmt_tok(int(res['est_tokens_saved']))} tok in {res['elapsed_ms']} ms)"
            )
        else:
            keep_turns = coerce_value("shake_keep_recent_turns", flags["keep-turns"]) if "keep-turns" in flags else None
            budget = coerce_value("shake_budget", flags["budget"]) if "budget" in flags else None
            res = shake_session(
                tp,
                mode="fork",
                keep_recent_turns=keep_turns,
                budget=budget,
                query=str(flags.get("query") or ""),
            )
            if not res.get("ok"):
                sys.stderr.write(f"Pre-resume shake failed ({res.get('error') or res.get('reason')}); resuming original session.\n")
            elif res.get("new_session_id"):
                target_sid = str(res["new_session_id"])
                print(
                    f"☀ Sunbeam shook {res['folded_blocks']} blocks (-~{_fmt_tok(int(res['est_tokens_saved']))} tok) "
                    f"→ resuming fork {target_sid[:8]}…"
                )
            else:
                print(f"☀ Session {target_sid[:8]}… is already lean — resuming directly.")
    except Exception as exc:
        sys.stderr.write(f"Pre-resume shrink skipped ({exc}); resuming original session.\n")

    os.execvp(claude_bin, [claude_bin, "--resume", target_sid, *extra])
    return 0


def cmd_restore(args: list[str]) -> int:
    try:
        pos, flags = _parse_flag_args(args, bool_flags={"list", "force"}, val_flags=set())
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2
    if flags.get("help"):
        print("Usage: sunbeam_cli.py restore [--list | <session-uuid> [--force]]")
        return 0
    if len(pos) > 1:
        sys.stderr.write("Error: unexpected extra positional arguments.\n")
        return 2

    if flags.get("list") or not pos:
        baks = list_backups()
        lines = [_box_top("Sunbeam Session Backups", f"{len(baks)} saved")]
        if not baks:
            lines.append(_box_line("No in-place shake backups saved yet."))
        else:
            for b in baks[:10]:
                ts_s = datetime.fromtimestamp(int(b.get("ts") or 0)).strftime("%Y-%m-%d %H:%M")
                sid = str(b.get("session_id") or "")
                saved = int(b.get("est_tokens_saved") or 0)
                lines.append(_box_line(f"{sid}  · {ts_s} · -~{_fmt_tok(saved)} tok"))
            lines.append(_box_mid("Restore Command"))
            lines.append(_box_line("/sunbeam:restore <session-uuid>"))
        lines.append(_box_bot())
        print("\n".join(lines))
        return 0

    try:
        res = restore_session(pos[0], force=bool(flags.get("force")))
    except Exception as exc:
        sys.stderr.write(f"Restore failed: {exc}\n")
        return 1

    print(f"☀ Restored session {res['session_id']} ({res['bytes']} bytes verified via SHA-256).")
    return 0


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] == "status":
        return cmd_status()
    sub = sys.argv[1]
    if sub == "config":
        return cmd_config(sys.argv[2:])
    if sub == "setup":
        return cmd_setup()
    if sub == "fold" and len(sys.argv) >= 4:
        return cmd_fold(sys.argv[2], " ".join(sys.argv[3:]))
    if sub == "shake":
        return cmd_shake(sys.argv[2:])
    if sub == "compact":
        return cmd_compact(sys.argv[2:])
    if sub == "resume":
        return cmd_resume(sys.argv[2:])
    if sub == "restore":
        return cmd_restore(sys.argv[2:])
    sys.stderr.write(
        "Usage: sunbeam_cli.py status | config [...] | setup | fold <file_path> <query> | "
        "shake [...] | compact [...] | resume [...] | restore [...]\n"
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
