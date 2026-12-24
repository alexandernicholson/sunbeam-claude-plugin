#!/usr/bin/env python3
"""
Sunbeam Claude Code Plugin — Responsive, Color-Aware CLI & Dashboard (pure Python 3 stdlib).

Commands:
  sunbeam_cli.py status                           Show live dashboard (health, config, savings)
  sunbeam_cli.py config [...]                     Show/edit settings, switch presets, on|off|reset
  sunbeam_cli.py ui                               Launch mouse-enabled, responsive curses TUI
  sunbeam_cli.py statusline [install|uninstall|preview]  Manage live Claude Code statusLine
  sunbeam_cli.py setup                            Interactive 4-step terminal setup wizard
  sunbeam_cli.py fold <file> <query>              Fold any file on demand
  sunbeam_cli.py shake [session] [options]        Estimate or shake bulky historical tool outputs
  sunbeam_cli.py compact [session] [options]      Instant Sunbeam compaction fork
  sunbeam_cli.py resume [session] [options]       Shrink a saved session before `claude --resume`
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
    strip_ansi,
    strip_control,
)
from sunbeam_config import (  # noqa: E402
    CONFIG_FILE,
    KEY_ALIASES,
    PRESETS,
    VERSION,
    _config_path,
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
from sunbeam_statusline import (  # noqa: E402
    install_statusline,
    render_sunbeam_segment,
    uninstall_statusline,
)
from sunbeam_reload import (  # noqa: E402
    compute_auto_compact_threshold,
    copy_to_clipboard,
    detect_reload_backend,
    install_shell_wrapper,
    schedule_reload,
    shell_wrapper_installed,
    uninstall_shell_wrapper,
)

MAX_PROBE_BYTES = 256 * 1024
MAX_FOLD_FILE_BYTES = 4 * 1024 * 1024


def _safe_int(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _safe_float(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def get_panel_width(explicit: int | None = None, *, gutter: int = 2) -> int:
    """Computes responsive box width (48..104 cols), defaulting to 70 when non-TTY (fits indented 80-col CC panes)."""
    if explicit is not None:
        return max(48, min(104, int(explicit)))
    raw_sw = os.environ.get("SUNBEAM_WIDTH", "").strip()
    if raw_sw:
        try:
            v = int(raw_sw)
            if v >= 40:
                return max(48, min(104, v))
        except ValueError:
            pass
    g = max(2, int(gutter))
    raw_cols = os.environ.get("COLUMNS", "").strip()
    if raw_cols:
        try:
            v = int(raw_cols)
            if v >= 40:
                return max(48, min(104, v - g))
        except ValueError:
            pass
    try:
        if sys.stdout.isatty():
            cols = shutil.get_terminal_size((80, 24)).columns
            return max(48, min(104, cols - g))
    except OSError:
        pass
    return 70


def _use_color(color_mode: str = "auto") -> bool:
    if color_mode == "always":
        return True
    if color_mode == "never" or os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("TERM", "").lower() == "dumb":
        return False
    fc = os.environ.get("FORCE_COLOR", "").strip().lower()
    if fc:
        return fc not in ("0", "false", "no", "off")
    try:
        return sys.stdout.isatty()
    except OSError:
        return False


def _palette(colored: bool) -> dict[str, str]:
    if not colored:
        return {k: "" for k in ("amber", "green", "red", "cyan", "dim", "bold", "rst")}
    return {
        "amber": "\033[1;33m",
        "green": "\033[1;32m",
        "red": "\033[1;31m",
        "cyan": "\033[36m",
        "dim": "\033[2m",
        "bold": "\033[1m",
        "rst": "\033[0m",
    }


def _char_width(ch: str) -> int:
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _disp_width(s: str) -> int:
    return sum(_char_width(ch) for ch in strip_ansi(s))


def _truncate_disp(s: str, max_w: int) -> str:
    clean = strip_control(s)
    if sum(_char_width(ch) for ch in clean) <= max_w:
        return clean
    if max_w <= 1:
        return "…" if max_w == 1 else ""
    out: list[str] = []
    cur = 0
    for ch in clean:
        cw = _char_width(ch)
        if cur + cw + 1 > max_w:
            break
        out.append(ch)
        cur += cw
    return "".join(out) + "…"


def _wrap_disp(s: str, max_w: int) -> list[str]:
    """Display-width-aware word/char wrapper (handles CJK, emoji, and long UUIDs with zero overflow)."""
    clean = strip_control(s).strip()
    if not clean:
        return [""]
    if max_w < 4:
        return [_truncate_disp(clean, max(1, max_w))]
    lines: list[str] = []
    cur = ""
    cur_w = 0

    for word in clean.split(" "):
        ww = _disp_width(word)
        if not cur:
            if ww <= max_w:
                cur, cur_w = word, ww
                continue
        elif cur_w + 1 + ww <= max_w:
            cur = f"{cur} {word}"
            cur_w += 1 + ww
            continue
        else:
            lines.append(cur)
            cur, cur_w = "", 0
            if ww <= max_w:
                cur, cur_w = word, ww
                continue

        # Single word exceeds `max_w`: split cleanly on character display-width boundaries
        chunk: list[str] = []
        cw_acc = 0
        for ch in word:
            cw = _char_width(ch)
            if chunk and cw_acc + cw > max_w:
                lines.append("".join(chunk))
                chunk = [ch]
                cw_acc = cw
            else:
                chunk.append(ch)
                cw_acc += cw
        cur = "".join(chunk)
        cur_w = cw_acc

    if cur or not lines:
        lines.append(cur)
    return lines


def _bar(frac: float, width: int = 14) -> str:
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


class _Box:
    """Responsive, ANSI-safe rounded box renderer (auto-adapts cleanly across 48..104 columns)."""

    def __init__(self, width: int | None = None, *, color_mode: str = "auto"):
        self.w = get_panel_width(width)
        self.label_w = 13 if self.w < 60 else (16 if self.w < 72 else 18)
        self.c = _palette(_use_color(color_mode))

    def top(self, title: str, badge: str = "", badge_color: str = "green") -> str:
        c = self.c
        t_clean = strip_control(title)
        b_clean = strip_control(badge)
        # Guarantee exact width even at narrow 48-col terminals with long title + badge
        if b_clean:
            overhead = 11  # "╭─ ☀ " (5) + " " (1) + min 1 fill (1) + " " (1) + " ─╮" (3)
            max_content = max(8, self.w - overhead)
            if _disp_width(t_clean) + _disp_width(b_clean) > max_content:
                max_b = min(_disp_width(b_clean), max(6, max_content // 3))
                b_clean = _truncate_disp(b_clean, max_b)
                max_t = max(4, max_content - _disp_width(b_clean))
                t_clean = _truncate_disp(t_clean, max_t)
            left_plain = f"╭─ ☀ {t_clean} "
            right_plain = f" {b_clean} ─╮"
            fill = max(1, self.w - _disp_width(left_plain) - _disp_width(right_plain))
            bc = c.get(badge_color, "")
            return (
                f"{c['dim']}╭─ {c['rst']}{c['amber']}☀ {t_clean}{c['rst']} "
                f"{c['dim']}{'─' * fill}{c['rst']} {bc}{b_clean}{c['rst']}{c['dim']} ─╮{c['rst']}"
            )
        max_t = max(4, self.w - 8)
        t_clean = _truncate_disp(t_clean, max_t)
        left_plain = f"╭─ ☀ {t_clean} "
        fill = max(1, self.w - _disp_width(left_plain) - 2)
        return f"{c['dim']}╭─ {c['rst']}{c['amber']}☀ {t_clean}{c['rst']} {c['dim']}{'─' * fill}─╮{c['rst']}"

    def mid(self, title: str = "") -> str:
        c = self.c
        if not title:
            return f"{c['dim']}├{'─' * (self.w - 2)}┤{c['rst']}"
        t_clean = _truncate_disp(title, max(4, self.w - 7))
        left_plain = f"├─ {t_clean} "
        fill = max(1, self.w - _disp_width(left_plain) - 1)
        return f"{c['dim']}├─ {c['rst']}{c['bold']}{t_clean}{c['rst']}{c['dim']} {'─' * fill}┤{c['rst']}"

    def row(self, label: str, value: str, *, val_color: str = "") -> str:
        c = self.c
        lbl_clean = _truncate_disp(label, self.label_w)
        lbl = lbl_clean + " " * max(0, self.label_w - _disp_width(lbl_clean))
        val_max = max(10, (self.w - 3) - 2 - self.label_w - 1)
        v_trunc = _truncate_disp(value, val_max)
        vis_len = 2 + _disp_width(lbl) + 1 + _disp_width(v_trunc)
        pad = max(0, (self.w - 2) - vis_len)
        vc = c.get(val_color, "") if val_color else ""
        ve = c["rst"] if vc else ""
        return f"{c['dim']}│{c['rst']}  {c['dim']}{lbl}{c['rst']} {vc}{v_trunc}{ve}{' ' * pad}{c['dim']}│{c['rst']}"

    def row_wrap(self, label: str, value: str, *, val_color: str = "") -> list[str]:
        val_w = max(10, (self.w - 3) - 2 - self.label_w - 1)
        wrapped = _wrap_disp(value, val_w)
        rows = [self.row(label, wrapped[0], val_color=val_color)]
        for cont in wrapped[1:]:
            rows.append(self.row("", cont, val_color=val_color))
        return rows

    def line(self, text: str, *, color: str = "") -> str:
        c = self.c
        max_t = max(8, (self.w - 3) - 2)
        t = _truncate_disp(text, max_t)
        pad = max(0, (self.w - 2) - 2 - _disp_width(t))
        col = c.get(color, "") if color else ""
        end = c["rst"] if col else ""
        return f"{c['dim']}│{c['rst']}  {col}{t}{end}{' ' * pad}{c['dim']}│{c['rst']}"

    def line_wrap(self, text: str, *, color: str = "") -> list[str]:
        max_t = max(8, (self.w - 3) - 2)
        return [self.line(part, color=color) for part in _wrap_disp(text, max_t)]

    def bot(self) -> str:
        c = self.c
        return f"{c['dim']}╰{'─' * (self.w - 2)}╯{c['rst']}"


def _probe_server(
    base_url: str, timeout: float = 2.5, *, api_key: str = ""
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str]:
    try:
        base = normalize_base_url(base_url)
        headers = request_headers(base, api_key)
    except ValueError as exc:
        return None, None, str(exc)

    if api_key:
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


def _load_last_shake(cwd: str = "") -> dict[str, Any] | None:
    raw = read_secure(STATE_DIR / f"last_shake_{cwd_hash(cwd or os.getcwd())}.json")
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def render_status(
    *,
    width: int | None = None,
    color_mode: str = "auto",
    cwd: str = "",
    transcript_path: str = "",
    session_id: str = "",
) -> tuple[str, int]:
    cfg, overrides = load_effective_config()
    health, metrics, err = _probe_config(cfg)
    enabled = bool(cfg["enabled"])
    badge = "● ACTIVE" if (enabled and health) else ("○ PAUSED" if not enabled else "✕ OFFLINE")
    badge_color = "green" if (enabled and health) else ("amber" if not enabled else "red")

    b = _Box(width, color_mode=color_mode)
    lines = [b.top(f"Sunbeam Status v{VERSION}", badge, badge_color=badge_color)]
    if health:
        lines.extend(b.row_wrap("Server", f"● Online · {cfg['url']}", val_color="green"))
        if health.get("authenticated"):
            lines.append(b.row("Authentication", "Bearer · GET /v1/fold · HTTP 204"))
        else:
            raw_depths = health.get("exit_depths")
            depths = ",".join(f"L{int(d)}" for d in raw_depths if isinstance(d, int)) if isinstance(raw_depths, list) else "?"
            model_s = strip_control(str(health.get("model") or "unknown"))[:32]
            backend_s = strip_control(str(health.get("backend") or "?"))[:16]
            lines.extend(b.row_wrap("Model", f"{model_s} ({backend_s}, {depths})"))
    else:
        lines.extend(b.row_wrap("Server", f"✕ Check failed · {cfg['url']}", val_color="red"))
        lines.extend(b.row_wrap("Error", err, val_color="red"))

    if isinstance(metrics, dict):
        req_n = _safe_int(metrics.get("total_requests"), 0)
        q_n = _safe_int(metrics.get("total_queries"), 0)
        tok_in = _safe_int(metrics.get("total_tokens_in"), 0)
        tok_c = _safe_int(metrics.get("total_cached_tokens"), 0)
        c_pct = (100.0 * tok_c / tok_in) if tok_in > 0 else 0.0
        avg_ms = _safe_float(metrics.get("avg_latency_ms"), 0.0)
        lines.extend(b.row_wrap("Server Traffic", f"{req_n} req · {q_n} q · {_fmt_tok(tok_in)} tok ({c_pct:.0f}% cached)"))
        lines.append(b.row("Server Latency", f"{avg_ms:.0f} ms avg · {_safe_int(metrics.get('total_errors'), 0)} errors"))

    lines.append(b.mid("Active Profile"))
    mode_tag = f"{cfg['preset']}" + (" (overrides active)" if overrides else "")
    lines.append(b.row("Preset", mode_tag))
    if cfg["tools"]:
        tools_s = ", ".join(cfg["tools"])
        lines.extend(b.row_wrap("Live Folding", f"{_fmt_pct(cfg['budget'])} · ≥{cfg['min_lines']} ln · {tools_s}"))
    else:
        lines.append(b.row("Live Folding", "off (compaction anchor only)"))
    if cfg["high_context_tokens"] and cfg["tools"]:
        lines.extend(
            b.row_wrap(
                "Adaptive Limit",
                f"≥{_fmt_tok(cfg['high_context_tokens'])} tok → {_fmt_pct(cfg['high_context_budget'])} (≥{cfg['high_context_min_lines']} ln)",
            )
        )
    else:
        lines.append(b.row("Adaptive Limit", "off"))
    anchor_s = (
        f"● On · {_fmt_pct(cfg['compact_budget'])} (≤{_fmt_tok(cfg['compact_max_chars'])} chars, keep {cfg['compact_keep_recent_turns']} turns)"
        if cfg["compact_anchor"]
        else "○ Off"
    )
    lines.extend(b.row_wrap("Compact Anchor", anchor_s))
    shaping_s = (
        "● On (model-first · re-ask expand, JSON→model, diff headers, spills)"
        if cfg.get("stateful_shaping", True)
        else "○ Off"
    )
    lines.extend(b.row_wrap("Stateful Shaping", shaping_s))
    shake_s = (
        f"● On · ≥{_fmt_tok(cfg['shake_min_context_tokens'])} tok → {_fmt_pct(cfg['shake_budget'])} (keep {cfg['shake_keep_recent_turns']} turns)"
        if cfg["shake_on_exit"]
        else "○ Off"
    )
    lines.extend(b.row_wrap("Exit Auto-Shake", shake_s))
    rel_be = detect_reload_backend(allow_shell_wrapper=True)
    auto_rel = bool(cfg.get("auto_reload", True))
    rel_s = (
        f"● {rel_be['label']}" if (auto_rel and rel_be["kind"] != "none")
        else ("○ Clipboard / manual (zero wrapper in hc/tmux/kitty/wezterm)" if auto_rel else "○ Off")
    )
    lines.extend(b.row_wrap("Instant Reload", rel_s))
    ac_info = compute_auto_compact_threshold(
        cfg, cwd=cwd or os.getcwd(), transcript_path=transcript_path, session_id=session_id
    )
    if ac_info["enabled"]:
        if auto_rel and rel_be.get("in_place"):
            ac_s = (
                f"● On · {_fmt_tok(ac_info['trigger_tokens'])} tok "
                f"({ac_info['trigger_source']} · win ~{_fmt_tok(ac_info['autocompact_window'])})"
            )
        else:
            ac_s = (
                f"○ Standby ({_fmt_tok(ac_info['trigger_tokens'])} tok · needs auto_reload + hc/tmux/kitty/wezterm)"
            )
    else:
        ac_s = "○ Off"
    lines.extend(b.row_wrap("Auto-Compact", ac_s))
    early_cfg_t = _safe_int(cfg.get("auto_shake_tokens"), 0)
    early_t = early_cfg_t if early_cfg_t > 0 else (200_000 if ac_info["context_window"] >= 500_000 else 100_000)
    if cfg.get("auto_shake_proactive", True):
        if ac_info["enabled"] and ac_info["trigger_tokens"] > 0 and early_t >= ac_info["trigger_tokens"]:
            es_s = f"○ Preempted ({_fmt_tok(early_t)} ≥ auto-compact {_fmt_tok(ac_info['trigger_tokens'])})"
        elif auto_rel and rel_be.get("in_place"):
            es_s = f"● On · {_fmt_tok(early_t)} tok (lossless · 0 turns dropped)"
        else:
            es_s = f"○ Standby ({_fmt_tok(early_t)} tok · needs auto_reload + hc/tmux/kitty/wezterm)"
    else:
        es_s = "○ Off"
    lines.extend(b.row_wrap("Early Auto-Shake", es_s))
    if cfg.get("replace_manual_compact", True):
        rep_s = (
            "● On (manual /compact → Sunbeam)"
            if (auto_rel and rel_be["kind"] != "none")
            else "○ Standby (needs active reload backend)"
        )
    else:
        rep_s = "○ Off"
    lines.extend(b.row_wrap("Replace /compact", rep_s))
    sub_on = bool(cfg.get("subagent_spotlight", True))
    lines.extend(b.row_wrap("Subagent Spotlight", "● On (parent context brief on SubagentStart)" if sub_on else "○ Off"))
    lines.extend(b.row_wrap("MCP + Scout", "● 8 spotlight tools (find, diff, recall, focus...) + sunbeam-scout"))

    rows = _load_local_stats()
    lines.append(b.mid("Your Session Savings"))
    hook_rows = [r for r in rows if r.get("event", "post_tool") in ("post_tool", "cli_fold")]
    mcp_rows = [r for r in rows if str(r.get("event", "")).startswith("mcp_")]
    shake_rows = [r for r in rows if r.get("event") in ("shake_fork", "shake_in_place", "sunbeam_compact")]
    compact_rows = [r for r in rows if r.get("event") == "pre_compact"]

    fold_rows = hook_rows + mcp_rows
    if fold_rows:
        comps = [_safe_float(r.get("compression_pct"), 0.0) for r in fold_rows]
        lats = [_safe_float(r.get("latency_ms"), 0.0) for r in fold_rows]
        tot_in = sum(_safe_int(r.get("n_lines"), 0) for r in fold_rows)
        tot_kept = sum(_safe_int(r.get("n_kept"), 0) for r in fold_rows)
        tok_saved = sum(max(0, _safe_int(r.get("est_tokens_saved"), 0)) for r in fold_rows)
        avg_comp = statistics.mean(comps)
        med_lat = statistics.median(lats)
        bar_w = 10 if b.w < 60 else 16
        lines.append(b.row("Compression", f"{_bar(avg_comp / 100.0, bar_w)} {avg_comp:.1f}% avg", val_color="green"))
        lines.extend(b.row_wrap("Folded Outputs", f"{len(hook_rows)} hooks + {len(mcp_rows)} MCP · {tot_kept}/{tot_in} lines"))
        lines.append(b.row("Est. Saved", f"~{_fmt_tok(tok_saved)} tokens · {med_lat:.0f} ms median"))
    else:
        lines.extend(b.line_wrap("No folded tool outputs yet — read a large file to see live stats."))

    if shake_rows:
        sh_tok = sum(max(0, _safe_int(r.get("est_tokens_saved"), 0)) for r in shake_rows)
        lines.extend(b.row_wrap("Shake & Compact", f"{len(shake_rows)} runs · ~{_fmt_tok(sh_tok)} tokens reclaimed"))
    if compact_rows:
        lines.append(b.row("Compact Anchors", f"{len(compact_rows)} saved across compactions"))

    last_sh = _load_last_shake(cwd)
    if last_sh:
        sid_short = str(last_sh.get("session_id") or "")[:8]
        lines.extend(
            b.row_wrap(
                "Last Exit Shake",
                f"session {sid_short}… · {_safe_int(last_sh.get('folded_blocks'), 0)} blocks (-~{_fmt_tok(_safe_int(last_sh.get('est_tokens_saved'), 0))} tok)",
            )
        )

    lines.append(b.bot())
    return "\n".join(lines), 0


def cmd_status() -> int:
    text, rc = render_status()
    print(text)
    return rc


def render_config_show(
    *,
    width: int | None = None,
    color_mode: str = "auto",
    cwd: str = "",
    transcript_path: str = "",
    session_id: str = "",
) -> tuple[str, int]:
    cfg, overrides = load_effective_config()
    health, _, err = _probe_config(cfg)

    def _tag_any(keys: tuple[str, ...], val_s: str) -> str:
        seen: list[str] = []
        for k in keys:
            if k in overrides and overrides[k] not in seen:
                seen.append(overrides[k])
        return f"{val_s}  [{', '.join(seen)}]" if seen else val_s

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
    rel_be = detect_reload_backend(allow_shell_wrapper=True)
    auto_rel = bool(cfg.get("auto_reload", True))
    ac_info = compute_auto_compact_threshold(
        cfg, cwd=cwd or os.getcwd(), transcript_path=transcript_path, session_id=session_id
    )
    if ac_info["enabled"]:
        if auto_rel and rel_be.get("in_place"):
            ac_cfg_str = f"● On · {_fmt_tok(ac_info['trigger_tokens'])} tok ({ac_info['trigger_source']})"
        else:
            ac_cfg_str = f"○ Standby · {_fmt_tok(ac_info['trigger_tokens'])} tok (needs hc/tmux/kitty/wezterm)"
    else:
        ac_cfg_str = "○ Off"
    if cfg.get("replace_manual_compact", True):
        rep_cfg_str = (
            "● On (manual /compact → Sunbeam)"
            if (auto_rel and rel_be["kind"] != "none")
            else "○ Standby (needs reload backend)"
        )
    else:
        rep_cfg_str = "○ Off"

    b = _Box(width, color_mode=color_mode)
    lines = [
        b.top(f"Sunbeam Configuration v{VERSION}", f"preset: {cfg['preset']}", badge_color="amber"),
        b.row("Enabled", _tag("enabled", "● On" if cfg["enabled"] else "○ Off"), val_color="green" if cfg["enabled"] else "amber"),
        *b.row_wrap("Server URL", _tag("url", str(cfg["url"]))),
    ]
    if health:
        lines.append(b.row("Connection", "online", val_color="green"))
    else:
        lines.extend(b.row_wrap("Connection", err, val_color="red"))
    lines.extend([
        b.row("API Key", _tag("api_key", _mask_key(str(cfg["api_key"])))),
        b.row("Effort", _tag("effort", f"{cfg['effort']}  (low | med | high)")),
        b.mid("Live Tool Folding (PostToolUse)"),
        *b.row_wrap("Tools", _tag("tools", ", ".join(cfg["tools"]) or "none")),
        *b.row_wrap("Budget", _tag("budget", f"{_fmt_pct(cfg['budget'])} kept  ({_bar(1.0 - cfg['budget'], 10)} saved)")),
        b.row("Min Lines", _tag("min_lines", f"{cfg['min_lines']} lines")),
        b.row(
            "Stateful Shaping",
            _tag("stateful_shaping", "● On (model-first, re-ask, spills)" if cfg.get("stateful_shaping", True) else "○ Off"),
        ),
        *b.row_wrap("Min Context", _tag("min_context_tokens", f"{_fmt_tok(cfg['min_context_tokens'])} tok (0 = always)")),
        *b.row_wrap(
            "High Context",
            _tag_any(("high_context_tokens", "high_context_budget", "high_context_min_lines"), high_ctx_str),
        ),
        b.mid("Compaction & Pre-Resume Shake"),
        b.row("Compact Anchor", _tag("compact_anchor", "● On" if cfg["compact_anchor"] else "○ Off")),
        *b.row_wrap(
            "Compact Budget",
            _tag_any(
                ("compact_budget", "compact_max_chars", "compact_keep_recent_turns"),
                f"{_fmt_pct(cfg['compact_budget'])} · ≤{_fmt_tok(cfg['compact_max_chars'])} chars · keep {cfg['compact_keep_recent_turns']} turns",
            ),
        ),
        *b.row_wrap(
            "Shake on Exit",
            _tag_any(
                ("shake_on_exit", "shake_min_context_tokens", "shake_budget", "shake_keep_recent_turns"),
                shake_exit_str,
            ),
        ),
        *b.row_wrap(
            "Instant Reload",
            _tag("auto_reload", f"● On ({rel_be['label']})" if auto_rel else "○ Off"),
        ),
        *b.row_wrap(
            "Replace /compact",
            _tag("replace_manual_compact", rep_cfg_str),
        ),
        *b.row_wrap(
            "Auto-Compact",
            _tag_any(
                ("auto_compact_proactive", "auto_compact_below_pct", "auto_compact_window_tokens", "auto_compact_tokens"),
                ac_cfg_str,
            ),
        ),
        *b.row_wrap(
            "Early Auto-Shake",
            _tag_any(
                ("auto_shake_proactive", "auto_shake_tokens"),
                (
                    (
                        f"○ Preempted · {_fmt_tok(_safe_int(cfg.get('auto_shake_tokens'), 0) or (200_000 if ac_info['context_window'] >= 500_000 else 100_000))} tok"
                        if (
                            ac_info["enabled"]
                            and ac_info["trigger_tokens"] > 0
                            and (_safe_int(cfg.get("auto_shake_tokens"), 0) or (200_000 if ac_info["context_window"] >= 500_000 else 100_000)) >= ac_info["trigger_tokens"]
                        )
                        else (
                            f"● On · {_fmt_tok(_safe_int(cfg.get('auto_shake_tokens'), 0) or (200_000 if ac_info['context_window'] >= 500_000 else 100_000))} tok"
                            if (auto_rel and rel_be.get("in_place"))
                            else f"○ Standby · {_fmt_tok(_safe_int(cfg.get('auto_shake_tokens'), 0) or (200_000 if ac_info['context_window'] >= 500_000 else 100_000))} tok (needs hc/tmux/kitty/wezterm)"
                        )
                    )
                    if cfg.get("auto_shake_proactive", True)
                    else "○ Off"
                ),
            ),
        ),
        b.row("Timeout", _tag("timeout_ms", f"{cfg['timeout_ms']} ms (fail-open)")),
        b.mid("Presets" + (f" [{overrides['preset']}]" if "preset" in overrides else "")),
    ])
    for pname, pvals in PRESETS.items():
        mark = "▸" if cfg["preset"] == pname else " "
        col = "amber" if cfg["preset"] == pname else ""
        lines.extend(b.line_wrap(f"{mark} {pname:<16} {pvals['description']}", color=col))

    lines.append(b.mid("Quick Actions"))
    lines.extend(b.line_wrap("/sunbeam:menu  |  /sunbeam:status  |  /sunbeam:compact", color="cyan"))
    lines.extend(b.line_wrap("/sunbeam:config set auto_compact_below_pct <0..60>  |  auto_compact_tokens <N>", color="cyan"))
    lines.extend(b.line_wrap("/sunbeam:shake  |  /sunbeam:restore  |  /sunbeam:reload  |  /sunbeam:statusline", color="cyan"))
    lines.append(b.bot())
    return "\n".join(lines), 0


def cmd_config_show() -> int:
    text, rc = render_config_show()
    print(text)
    return rc


def _is_secret_key_alias(alias: str) -> bool:
    return KEY_ALIASES.get(alias.strip().lower()) == "api_key"


def render_config(
    args: list[str],
    *,
    width: int | None = None,
    color_mode: str = "auto",
    forbid_secret_chat: bool = False,
    cwd: str = "",
    transcript_path: str = "",
    session_id: str = "",
) -> tuple[str, int]:
    show_kw = dict(width=width, color_mode=color_mode, cwd=cwd, transcript_path=transcript_path, session_id=session_id)
    if not args or args[0].lower() in ("show", "get", "view"):
        return render_config_show(**show_kw)
    sub = args[0].lower()
    try:
        if sub in ("on", "enable"):
            update_setting("enabled", "true")
            panel, rc = render_config_show(**show_kw)
            return f"☀ Sunbeam enabled.\n{panel}", rc
        if sub in ("off", "disable"):
            update_setting("enabled", "false")
            return "○ Sunbeam paused (fail-open passthrough). Re-enable with `/sunbeam:config on`.", 0
        if sub == "reset":
            reset_config(keep_url=True)
            panel, rc = render_config_show(**show_kw)
            return f"☀ Restored flagship `balanced` defaults (preserved Server URL & API key).\n{panel}", rc
        if sub == "preset":
            if len(args) < 2:
                return f"Choose a preset: {', '.join(PRESETS)}", 2
            apply_preset(args[1])
            panel, rc = render_config_show(**show_kw)
            return f"☀ Switched preset to `{args[1].lower()}`.\n{panel}", rc
        if sub == "set":
            if len(args) < 3:
                return "Usage: /sunbeam:config set <key> <value>", 2
            if forbid_secret_chat and _is_secret_key_alias(args[1]):
                return (
                    "For security, never paste API keys into chat. Configure `api_key` in `/plugin` "
                    "(stored in Keychain), set `SUNBEAM_API_KEY` in your shell, or run `sunbeam_cli.py setup`."
                ), 2
            k, val, _ = update_setting(args[1], " ".join(args[2:]))
            shown = _mask_key(str(val)) if k == "api_key" else val
            panel, rc = render_config_show(**show_kw)
            return f"☀ Saved `{k}` = `{shown}` ({_config_path()})\n{panel}", rc
        if sub in PRESETS:
            apply_preset(sub)
            panel, rc = render_config_show(**show_kw)
            return f"☀ Switched preset to `{sub}`.\n{panel}", rc
        if len(args) >= 2:
            if forbid_secret_chat and _is_secret_key_alias(args[0]):
                return (
                    "For security, never paste API keys into chat. Configure `api_key` in `/plugin` "
                    "(stored in Keychain), set `SUNBEAM_API_KEY` in your shell, or run `sunbeam_cli.py setup`."
                ), 2
            k, val, _ = update_setting(args[0], " ".join(args[1:]))
            shown = _mask_key(str(val)) if k == "api_key" else val
            panel, rc = render_config_show(**show_kw)
            return f"☀ Saved `{k}` = `{shown}` ({_config_path()})\n{panel}", rc
    except (ValueError, OSError) as exc:
        return f"Error: {exc}", 2
    return "Usage: sunbeam_cli.py config [show | preset <name> | set <key> <value> | on | off | reset]", 2


def cmd_config(args: list[str]) -> int:
    text, rc = render_config(args)
    if rc == 0:
        print(text)
    else:
        sys.stderr.write(text + "\n")
    return rc


def cmd_setup() -> int:
    """Interactive 4-step aesthetic terminal setup wizard (masks secrets via getpass)."""
    cfg = load_saved_config()
    b = _Box()
    print(b.top("Sunbeam Interactive Setup", f"v{VERSION}", badge_color="amber"))
    print(b.line("Configure Sunbeam once — settings persist across sessions."))
    print(b.bot())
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
    print(f"\n☀ Saved to {_config_path()}\n")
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
    n_lines = max(1, _safe_int(res.get("n_lines"), len(doc.splitlines()) or 1))
    n_kept = max(0, _safe_int(res.get("n_kept"), 0))
    lat_ms = _safe_float(res.get("latency_ms"), 0.0)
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
            "tokens_in": _safe_int(res.get("tokens_in"), 0),
            "cached_tokens": _safe_int(res.get("cached_tokens"), 0),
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


def _maybe_reload_or_copy(
    new_sid: str,
    *,
    old_sid: str,
    summary: str,
    allow_reload: bool,
    flags: dict[str, Any],
) -> dict[str, Any]:
    cfg, _ = load_effective_config()
    want_reload = (
        allow_reload
        and not bool(flags.get("no-reload"))
        and (bool(flags.get("reload")) or bool(cfg.get("auto_reload", True)))
    )
    copy_fb = bool(cfg.get("copy_resume_cmd", True))
    if want_reload:
        return schedule_reload(
            new_sid,
            old_session_id=old_sid,
            summary=summary,
            allow_shell_wrapper=True,
            copy_fallback=copy_fb,
        )
    copied = copy_to_clipboard(f"/resume {new_sid}") if copy_fb else False
    return {"scheduled": False, "backend": "none", "in_place": False, "copied": copied, "label": "manual"}


def render_shake(
    args: list[str],
    *,
    default_transcript: str = "",
    cwd: str = "",
    forbid_in_place: bool = False,
    width: int | None = None,
    color_mode: str = "auto",
    allow_reload: bool = False,
    active_session_id: str = "",
) -> tuple[str, int]:
    try:
        pos, flags = _parse_flag_args(
            args,
            bool_flags={"estimate", "fork", "in-place", "reload", "no-reload"},
            val_flags={"keep-turns", "budget", "query"},
        )
    except ValueError as exc:
        return f"Error: {exc}", 2
    if flags.get("help"):
        return "Usage: sunbeam_cli.py shake [session-uuid] [--estimate|--fork|--in-place] [--keep-turns N] [--budget B] [--query Q] [--reload|--no-reload]", 0
    if flags.get("reload") and flags.get("no-reload"):
        return "Error: --reload and --no-reload cannot be combined.", 2
    if len(pos) > 1:
        return "Error: unexpected extra positional arguments (quote multi-word --query values).", 2

    session_arg = pos[0] if pos else default_transcript
    mode = "fork"
    if flags.get("estimate"):
        mode = "estimate"
    elif flags.get("in-place"):
        if forbid_in_place:
            return "Error: --in-place is disabled for an active live session; use default fork mode or --estimate.", 2
        mode = "in_place"

    try:
        keep_turns = coerce_value("shake_keep_recent_turns", flags["keep-turns"]) if "keep-turns" in flags else None
        budget = coerce_value("shake_budget", flags["budget"]) if "budget" in flags else None
        tp = resolve_transcript_path(session_arg, cwd=cwd)
        res = shake_session(
            tp,
            mode=mode,
            keep_recent_turns=keep_turns,
            budget=budget,
            query=str(flags.get("query") or ""),
        )
    except Exception as exc:
        return f"Shake failed: {exc}", 1

    b = _Box(width, color_mode=color_mode)
    lines = [b.top("Sunbeam Transcript Shake", mode.upper(), badge_color="amber")]
    lines.extend(b.row_wrap("Source Session", str(res.get("session_id") or "")))
    if mode == "estimate":
        sup_n = _safe_int(res.get("superseded_blocks"), 0)
        sup_s = f" ({sup_n} superseded reads · 0ms)" if sup_n > 0 else ""
        lines.append(b.row("Active Context", f"~{_fmt_tok(_safe_int(res.get('active_tokens'), 0))} tokens"))
        lines.extend(b.row_wrap("Eligible Blocks", f"{res.get('eligible_blocks')} historical tool outputs{sup_s}"))
        lines.extend(b.row_wrap("Est. Reclaimable", f"~{_fmt_tok(_safe_int(res.get('est_tokens_savable'), 0))} tokens (keep {res.get('keep_recent_turns')} turns)", val_color="green"))
        lines.append(b.mid("Next Step"))
        lines.extend(b.line_wrap("Run `/sunbeam:shake` to create a lean resumable fork.", color="cyan"))
    elif not res.get("ok"):
        status_label = f"Skipped ({res['skipped']})" if res.get("skipped") else "Failed"
        lines.append(b.row("Status", status_label, val_color="red"))
        lines.extend(b.row_wrap("Reason", str(res.get("error") or res.get("reason") or "Unknown error."), val_color="red"))
        lines.append(b.bot())
        return "\n".join(lines), 1
    elif _safe_int(res.get("folded_blocks"), 0) == 0:
        lines.extend(b.row_wrap("Result", str(res.get("message") or "Already lean.")))
    else:
        saved_t = _safe_int(res.get("est_tokens_saved"), 0)
        sup_n = _safe_int(res.get("superseded_blocks"), 0)
        sup_s = f" ({sup_n} superseded reads)" if sup_n > 0 else ""
        lines.extend(b.row_wrap("Folded Blocks", f"{res.get('folded_blocks')} historical tool outputs{sup_s}"))
        lines.extend(b.row_wrap("Est. Reclaimed", f"~{_fmt_tok(saved_t)} tokens ({res.get('elapsed_ms')} ms)", val_color="green"))
        if mode == "fork":
            new_sid = str(res.get("new_session_id") or "")
            lines.extend(b.row_wrap("Forked Session", new_sid))
            rel = _maybe_reload_or_copy(
                new_sid,
                old_sid=active_session_id or str(res.get("session_id") or ""),
                summary=f"Sunbeam Shake: {res.get('folded_blocks')} blocks folded (-~{_fmt_tok(saved_t)} tok)",
                allow_reload=allow_reload,
                flags=flags,
            )
            if rel.get("scheduled"):
                lines.append(b.mid("Instant Reload"))
                lines.extend(b.line_wrap(f"Switching now via {rel['label']}...", color="green"))
            else:
                lines.append(b.mid("Switch In-Session (Zero Restart)"))
                suffix = "  (copied — paste + Enter)" if rel.get("copied") else ""
                lines.extend(b.line_wrap(f"/resume {new_sid}{suffix}", color="cyan"))
                lines.extend(b.line_wrap(str(res.get("resume_cmd") or ""), color="dim"))
        else:
            lines.extend(b.row_wrap("Undo Backup", "Saved (.jsonl.gz) · restore via `/sunbeam:restore`"))
    lines.append(b.bot())
    return "\n".join(lines), 0


def cmd_shake(args: list[str]) -> int:
    text, rc = render_shake(args)
    if rc == 0 or strip_ansi(text).startswith("╭"):
        print(text)
    else:
        sys.stderr.write(text + "\n")
    return rc


def render_compact(
    args: list[str],
    *,
    default_transcript: str = "",
    cwd: str = "",
    width: int | None = None,
    color_mode: str = "auto",
    allow_reload: bool = False,
    active_session_id: str = "",
) -> tuple[str, int]:
    try:
        pos, flags = _parse_flag_args(
            args,
            bool_flags={"keep-history", "reload", "no-reload"},
            val_flags={"keep-turns", "budget", "query"},
        )
    except ValueError as exc:
        return f"Error: {exc}", 2
    if flags.get("help"):
        return "Usage: sunbeam_cli.py compact [session-uuid] [--keep-turns N] [--budget B] [--query Q] [--keep-history] [--reload|--no-reload]", 0
    if flags.get("reload") and flags.get("no-reload"):
        return "Error: --reload and --no-reload cannot be combined.", 2
    if len(pos) > 1:
        return "Error: unexpected extra positional arguments (quote multi-word --query values).", 2

    session_arg = pos[0] if pos else default_transcript
    try:
        keep_turns = coerce_value("compact_keep_recent_turns", flags["keep-turns"]) if "keep-turns" in flags else None
        budget = coerce_value("compact_budget", flags["budget"]) if "budget" in flags else None
        tp = resolve_transcript_path(session_arg, cwd=cwd)
        res = compact_session(
            tp,
            keep_recent_turns=keep_turns,
            budget=budget,
            query=str(flags.get("query") or ""),
            drop_history=not bool(flags.get("keep-history")),
        )
    except Exception as exc:
        return f"Instant compact failed: {exc}", 1

    pre_t = _safe_int(res.get("pre_tokens"), 0)
    post_t = _safe_int(res.get("post_tokens"), 0)
    saved_t = _safe_int(res.get("est_tokens_saved"), 0)
    pct = (100.0 * saved_t / pre_t) if pre_t > 0 else 0.0
    kept_turns = _safe_int(res.get("preserved_turns"), 0)
    preserved_s = (
        f"Last {kept_turns} turn{'s' if kept_turns != 1 else ''} verbatim + {res.get('touched_files')} modified files"
        if kept_turns > 0
        else f"Active goal + verbatim evidence + {res.get('touched_files')} modified files"
    )
    new_sid = str(res.get("new_session_id") or "")
    rel = _maybe_reload_or_copy(
        new_sid,
        old_sid=active_session_id or str(res.get("session_id") or ""),
        summary=f"Sunbeam Compact: ~{_fmt_tok(pre_t)} → ~{_fmt_tok(post_t)} tok (-{pct:.0f}% · ~{_fmt_tok(saved_t)} saved)",
        allow_reload=allow_reload,
        flags=flags,
    )

    b = _Box(width, color_mode=color_mode)
    lines = [
        b.top("Sunbeam Instant Compact", f"{res.get('elapsed_ms')} ms", badge_color="green"),
        *b.row_wrap("Source Session", str(res.get("session_id") or "")),
        *b.row_wrap("Compacted Fork", new_sid),
        *b.row_wrap("Context Cut", f"~{_fmt_tok(pre_t)} → ~{_fmt_tok(post_t)} tok (-{pct:.0f}% · ~{_fmt_tok(saved_t)} saved)", val_color="green"),
        *b.row_wrap("Preserved", preserved_s),
    ]
    if res.get("ranking_mode") == "dual_probe_spotlight":
        tv = _safe_int(res.get("turns_verbatim"), 0)
        tf = _safe_int(res.get("turns_folded"), 0)
        to = _safe_int(res.get("turns_omitted"), 0)
        sr = _safe_int(res.get("superseded_reads"), 0)
        sr_s = f" · {sr} stale reads dropped" if sr > 0 else ""
        lines.extend(b.row_wrap("Dual-Probe Rank", f"{tv} verbatim · {tf} folded · {to} omitted{sr_s}"))
    if rel.get("scheduled"):
        lines.append(b.mid("Instant Reload (Original Untouched)"))
        lines.extend(b.line_wrap(f"Switching now via {rel['label']}...", color="green"))
    else:
        lines.append(b.mid("Switch In-Session (Zero Restart)"))
        suffix = "  (copied — paste + Enter)" if rel.get("copied") else ""
        lines.extend(b.line_wrap(f"/resume {new_sid}{suffix}", color="cyan"))
        lines.extend(b.line_wrap(str(res.get("resume_cmd") or ""), color="dim"))
    lines.append(b.bot())
    return "\n".join(lines), 0


def cmd_compact(args: list[str]) -> int:
    text, rc = render_compact(args)
    if rc == 0:
        print(text)
    else:
        sys.stderr.write(text + "\n")
    return rc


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
                f"(-~{_fmt_tok(_safe_int(res['est_tokens_saved']))} tok in {res['elapsed_ms']} ms)"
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
                    f"☀ Sunbeam shook {res['folded_blocks']} blocks (-~{_fmt_tok(_safe_int(res['est_tokens_saved']))} tok) "
                    f"→ resuming fork {target_sid[:8]}…"
                )
            else:
                print(f"☀ Session {target_sid[:8]}… is already lean — resuming directly.")
    except Exception as exc:
        sys.stderr.write(f"Pre-resume shrink skipped ({exc}); resuming original session.\n")

    os.execvp(claude_bin, [claude_bin, "--resume", target_sid, *extra])
    return 0


def _fmt_backup_ts(ts_val: Any) -> str:
    try:
        return datetime.fromtimestamp(int(ts_val)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return "unknown"


def render_restore(
    args: list[str],
    *,
    width: int | None = None,
    color_mode: str = "auto",
    forbid_session_id: str = "",
    active_session_id: str = "",
    forbid_force: bool = False,
    allow_reload: bool = False,
) -> tuple[str, int]:
    try:
        pos, flags = _parse_flag_args(args, bool_flags={"list", "force", "fork", "reload", "no-reload"}, val_flags=set())
    except ValueError as exc:
        return f"Error: {exc}", 2
    if flags.get("help"):
        return "Usage: sunbeam_cli.py restore [--list | <session-uuid> [--fork] [--force] [--reload|--no-reload]]", 0
    if flags.get("reload") and flags.get("no-reload"):
        return "Error: --reload and --no-reload cannot be combined.", 2
    if len(pos) > 1:
        return "Error: unexpected extra positional arguments.", 2

    if flags.get("list") or not pos:
        baks = list_backups()
        b = _Box(width, color_mode=color_mode)
        lines = [b.top("Sunbeam Session Backups", f"{len(baks)} saved", badge_color="amber")]
        if not baks:
            lines.append(b.line("No in-place shake backups saved yet."))
        else:
            for item in baks[:10]:
                ts_s = _fmt_backup_ts(item.get("ts"))
                sid = str(item.get("session_id") or "")
                saved = _safe_int(item.get("est_tokens_saved"), 0)
                lines.extend(b.line_wrap(f"{sid}  · {ts_s} · -~{_fmt_tok(saved)} tok"))
            lines.append(b.mid("Restore Command"))
            lines.extend(b.line_wrap("/sunbeam:restore <session-uuid>", color="cyan"))
        lines.append(b.bot())
        return "\n".join(lines), 0

    target_sid = pos[0].strip()
    if forbid_session_id and not flags.get("fork") and target_sid.lower() == forbid_session_id.strip().lower():
        return (
            "Error: cannot restore the currently active live session in place. "
            "Pass `--fork` to restore safely into a resumable fork, or exit first."
        ), 2
    if forbid_force and flags.get("force"):
        return "Error: --force is disabled inside an active Claude Code chat; exit first to force in-place restore.", 2

    is_active = bool(active_session_id and target_sid.lower() == active_session_id.strip().lower())
    use_fork = bool(flags.get("fork")) or is_active

    try:
        res = restore_session(target_sid, force=bool(flags.get("force")), as_fork=use_fork)
    except Exception as exc:
        return f"Restore failed: {exc}", 1

    dest_sid = str(res.get("new_session_id") or res.get("session_id") or target_sid)
    rel = _maybe_reload_or_copy(
        dest_sid,
        old_sid=active_session_id or target_sid,
        summary=f"Sunbeam Restored session {dest_sid[:8]}… ({res['bytes']} bytes verified)",
        allow_reload=allow_reload,
        flags=flags,
    )
    b = _Box(width, color_mode=color_mode)
    badge = "FORK" if res.get("as_fork") else "IN-PLACE"
    lines = [
        b.top("Sunbeam Session Restore", badge, badge_color="green"),
        *b.row_wrap("Backup Source", str(res["session_id"])),
        *b.row_wrap("Restored Target", dest_sid),
        b.row("Integrity", f"● SHA-256 verified ({res['bytes']} bytes)", val_color="green"),
    ]
    if rel.get("scheduled"):
        lines.append(b.mid("Instant Reload"))
        lines.extend(b.line_wrap(f"Switching now via {rel['label']}...", color="green"))
    else:
        lines.append(b.mid("Switch In-Session (Zero Restart)"))
        suffix = "  (copied — paste + Enter)" if rel.get("copied") else ""
        lines.extend(b.line_wrap(f"/resume {dest_sid}{suffix}", color="cyan"))
        lines.extend(b.line_wrap(f"claude --resume {dest_sid}", color="dim"))
    lines.append(b.bot())
    return "\n".join(lines), 0


def render_reload_cmd(args: list[str], *, width: int | None = None, color_mode: str = "auto") -> tuple[str, int]:
    sub = args[0].lower() if args else "status"
    try:
        if sub == "install":
            ok, msg = install_shell_wrapper()
            return (f"☀ {msg}" if ok else f"Error: {msg}"), (0 if ok else 1)
        if sub == "uninstall":
            ok, msg = uninstall_shell_wrapper()
            return (f"☀ {msg}" if ok else f"Error: {msg}"), (0 if ok else 1)
        if sub == "status":
            cfg, _ = load_effective_config()
            be = detect_reload_backend(allow_shell_wrapper=True)
            wrapped = shell_wrapper_installed()
            b = _Box(width, color_mode=color_mode)
            lines = [
                b.top("Sunbeam Instant Reload", be["kind"].upper(), badge_color="green" if be["kind"] != "none" else "amber"),
                *b.row_wrap("Active Backend", be["label"], val_color="green" if be["kind"] != "none" else "amber"),
                *b.row_wrap("Zero-Restart", "● Yes (in-place /resume)" if be["in_place"] else "○ No (shell wrapper or clipboard)"),
                b.row("Auto-Reload", "● On" if cfg.get("auto_reload", True) else "○ Off"),
                *b.row_wrap("Replace /compact", "● On" if cfg.get("replace_manual_compact", True) else "○ Off"),
                *b.row_wrap("Shell Wrapper", "● Installed in rc" if wrapped else "○ Not installed (optional)"),
                b.mid("Zero-Wrapper Terminals Supported"),
                *b.line_wrap("Herdr (hc), tmux, Kitty, WezTerm → automatic 0.5s in-place /resume"),
                b.mid("Optional Shell Wrapper (Ghostty / iTerm2 / Terminal / VS Code)"),
                *b.line_wrap("/sunbeam:reload install    (adds 1-line source to ~/.zshrc)", color="cyan"),
                *b.line_wrap("/sunbeam:reload uninstall  (removes cleanly)", color="cyan"),
                b.bot(),
            ]
            return "\n".join(lines), 0
    except Exception as exc:
        return f"Error: {exc}", 1
    return "Usage: sunbeam_cli.py reload [status | install | uninstall]", 2


def cmd_reload(args: list[str]) -> int:
    text, rc = render_reload_cmd(args)
    if rc == 0:
        print(text)
    else:
        sys.stderr.write(text + "\n")
    return rc


def cmd_restore(args: list[str]) -> int:
    text, rc = render_restore(args)
    if rc == 0:
        print(text)
    else:
        sys.stderr.write(text + "\n")
    return rc


def render_statusline_cmd(args: list[str], *, width: int | None = None, color_mode: str = "auto") -> tuple[str, int]:
    sub = args[0].lower() if args else "preview"
    try:
        if sub == "install":
            ok, msg = install_statusline()
            return (f"☀ {msg}" if ok else f"Error: {msg}"), (0 if ok else 1)
        if sub == "uninstall":
            ok, msg = uninstall_statusline()
            return (f"☀ {msg}" if ok else f"Error: {msg}"), (0 if ok else 1)
        if sub == "preview":
            b = _Box(width, color_mode=color_mode)
            lines = [
                b.top("Sunbeam Live StatusLine", "RESPONSIVE", badge_color="amber"),
                *b.row_wrap("Wide (120 col)", strip_ansi(render_sunbeam_segment({}, columns=120, use_color=False))),
                *b.row_wrap("Medium (80 col)", strip_ansi(render_sunbeam_segment({}, columns=80, use_color=False))),
                *b.row_wrap("Narrow (50 col)", strip_ansi(render_sunbeam_segment({}, columns=50, use_color=False))),
                b.mid("Commands"),
                *b.line_wrap("/sunbeam:statusline install    (chains with existing statusLine)", color="cyan"),
                *b.line_wrap("/sunbeam:statusline uninstall  (restores exact prior statusLine)", color="cyan"),
                b.bot(),
            ]
            return "\n".join(lines), 0
    except Exception as exc:
        return f"Error: {exc}", 1
    return "Usage: sunbeam_cli.py statusline [install | uninstall | preview]", 2


def cmd_statusline(args: list[str]) -> int:
    text, rc = render_statusline_cmd(args)
    if rc == 0:
        print(text)
    else:
        sys.stderr.write(text + "\n")
    return rc


def cmd_ui() -> int:
    from sunbeam_tui import run_tui  # noqa: E402

    return run_tui()


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] == "status":
        return cmd_status()
    sub = sys.argv[1]
    if sub == "config":
        return cmd_config(sys.argv[2:])
    if sub == "ui":
        return cmd_ui()
    if sub == "statusline":
        return cmd_statusline(sys.argv[2:])
    if sub == "reload":
        return cmd_reload(sys.argv[2:])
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
    if sub == "spot":
        import sunbeam_spot  # noqa: E402

        try:
            cols = os.get_terminal_size().columns
        except OSError:
            cols = 100
        text, rc = sunbeam_spot.render_spot_command(sys.argv[2:], width=cols, color_mode="auto")
        if rc == 0:
            print(text)
        else:
            sys.stderr.write(text + "\n")
        return rc
    sys.stderr.write(
        "Usage: sunbeam_cli.py status | config [...] | ui | statusline [...] | reload [...] | setup | "
        "spot [PATH|--rules] [...] | fold <file_path> <query> | shake [...] | compact [...] | resume [...] | restore [...]\n"
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
