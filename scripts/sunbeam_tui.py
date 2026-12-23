#!/usr/bin/env python3
"""
Sunbeam Interactive Terminal UI (pure Python 3 stdlib `curses`).

Designed to feel crisp and native across every terminal geometry and theme:
  - Full mouse support: single-fire click on tabs, presets, toggles, checkboxes, action buttons,
    plus macOS-safe scroll wheel (never confuses macOS ABI v1 `BUTTON4_DOUBLE_CLICKED` for wheel-down).
  - Full keyboard support: `1-4` / `Tab` / `←→` tabs, `↑↓` / `j`/`k` focus, `Enter`/`Space` activate,
    `r` refresh, `q` quit.
  - Responsive layouts with live `KEY_RESIZE`:
      * Wide (>=104 cols): 2-column dashboard (clean divider stopping above full-width quick actions)
      * Standard (64..103 cols): single-column full layout
      * Compact (40..63 cols): condensed labels & bars
      * Tiny (<40×12): safe resize prompt (never throws `curses.error`)
  - Display-width-aware CJK/wide-char clipping + control-char stripping.
  - Theme-adaptive colors via `use_default_colors()` (respects dark/light terminals, `NO_COLOR`, `TERM=dumb`).
"""
from __future__ import annotations

import curses
import os
import statistics
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from sunbeam_cli import (  # noqa: E402
    _bar,
    _char_width,
    _disp_width,
    _fmt_backup_ts,
    _fmt_pct,
    _fmt_tok,
    _load_local_stats,
    _mask_key,
    _probe_config,
    _safe_float,
    _safe_int,
    _truncate_disp,
)
from sunbeam_client import strip_control  # noqa: E402
from sunbeam_config import (  # noqa: E402
    PRESETS,
    VERSION,
    apply_preset,
    load_effective_config,
    reset_config,
    update_setting,
)
from sunbeam_shake import (  # noqa: E402
    compact_session,
    list_backups,
    resolve_transcript_path,
    restore_session,
    shake_session,
)
from sunbeam_reload import install_shell_wrapper, uninstall_shell_wrapper  # noqa: E402
from sunbeam_statusline import install_statusline, uninstall_statusline  # noqa: E402

TABS = ("Overview", "Settings", "Actions", "Backups")
ALL_TOOLS = ("Read", "Bash", "Grep", "WebFetch", "MCP")
EFFORTS = ("high", "med", "low")


@dataclass
class HitRegion:
    y: int
    x0: int
    x1: int
    action: str
    payload: Any = None


@dataclass
class TuiState:
    tab: int = 0
    selected: int = 0
    scroll: int = 0
    cfg: dict[str, Any] = field(default_factory=dict)
    overrides: dict[str, str] = field(default_factory=dict)
    health: dict[str, Any] | None = None
    metrics: dict[str, Any] | None = None
    probe_err: str = ""
    stats_rows: list[dict[str, Any]] = field(default_factory=list)
    backups: list[dict[str, Any]] = field(default_factory=list)
    message: str = "Click any tab, preset, toggle, or button (or ↑↓ / Tab / Enter / q)."
    message_kind: str = "info"  # info | ok | err
    action_output: list[str] = field(default_factory=list)

    def refresh(self, *, probe: bool = True) -> None:
        self.cfg, self.overrides = load_effective_config()
        if probe:
            self.health, self.metrics, self.probe_err = _probe_config(self.cfg)
        self.stats_rows = _load_local_stats()
        self.backups = list_backups()


def _clip_cols(text: str, max_cols: int) -> str:
    """Strips control chars & clips strictly by terminal display columns (safe for CJK/emoji)."""
    clean = strip_control(text)
    if max_cols <= 0:
        return ""
    out: list[str] = []
    used = 0
    for ch in clean:
        cw = _char_width(ch)
        if used + cw > max_cols:
            break
        out.append(ch)
        used += cw
    return "".join(out)


def _safe_addstr(win: Any, y: int, x: int, text: str, attr: int = 0, *, max_w: int | None = None) -> int:
    """Bounds-checked, display-width-safe `addstr` that NEVER raises `curses.error` or overflows dividers."""
    h, w = win.getmaxyx()
    if y < 0 or y >= h or x >= w:
        return 0
    if x < 0:
        x = 0
    limit = w - x - (1 if y == h - 1 else 0)
    if max_w is not None:
        limit = min(limit, max_w)
    if limit <= 0:
        return 0
    clipped = _clip_cols(text, limit)
    if not clipped:
        return 0
    try:
        win.addstr(y, x, clipped, attr)
    except curses.error:
        pass
    return _disp_width(clipped)


class _VirtualCanvas:
    """Display-width-aware headless canvas mirroring `curses.window` for multi-size & CJK tests."""

    def __init__(self, height: int, width: int):
        self.h = height
        self.w = width
        self.grid = [[" "] * width for _ in range(height)]

    def getmaxyx(self) -> tuple[int, int]:
        return self.h, self.w

    def erase(self) -> None:
        self.grid = [[" "] * self.w for _ in range(self.h)]

    def addstr(self, y: int, x: int, text: str, _attr: int = 0) -> None:
        if y < 0 or y >= self.h:
            return
        cx = x
        for ch in text:
            cw = _char_width(ch)
            if cw == 0:
                continue
            if cx + cw > self.w:
                break
            if cx >= 0:
                self.grid[y][cx] = ch
                if cw == 2 and cx + 1 < self.w:
                    self.grid[y][cx + 1] = ""
            cx += cw

    def lines(self) -> list[str]:
        return ["".join(row) for row in self.grid]


def _init_colors() -> dict[str, int]:
    """Theme-safe color pairs using terminal default background (-1); cleanly degrades under NO_COLOR/dumb."""
    base = {
        "normal": 0,
        "amber": curses.A_BOLD,
        "green": curses.A_BOLD,
        "red": curses.A_BOLD,
        "cyan": 0,
        "dim": curses.A_DIM,
        "sel": curses.A_REVERSE | curses.A_BOLD,
        "tab_on": curses.A_REVERSE | curses.A_BOLD,
    }
    if os.environ.get("NO_COLOR") or os.environ.get("TERM", "").lower() == "dumb" or not curses.has_colors():
        return base
    try:
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_YELLOW, -1)
        curses.init_pair(2, curses.COLOR_GREEN, -1)
        curses.init_pair(3, curses.COLOR_RED, -1)
        curses.init_pair(4, curses.COLOR_CYAN, -1)
        curses.init_pair(5, curses.COLOR_BLACK, curses.COLOR_YELLOW)
        return {
            "normal": 0,
            "amber": curses.color_pair(1) | curses.A_BOLD,
            "green": curses.color_pair(2) | curses.A_BOLD,
            "red": curses.color_pair(3) | curses.A_BOLD,
            "cyan": curses.color_pair(4),
            "dim": curses.A_DIM,
            "sel": curses.color_pair(5) | curses.A_BOLD,
            "tab_on": curses.color_pair(5) | curses.A_BOLD,
        }
    except curses.error:
        return base


def _tab_items(state: TuiState) -> list[tuple[str, str, Any]]:
    """Returns interactive items `(label, action, payload)` for the active tab."""
    if state.tab == 0:
        return [
            ("Toggle Sunbeam On/Off", "toggle_enabled", None),
            ("Switch to Next Preset", "cycle_preset", None),
            ("Instant Compact Current Session", "run_compact", None),
            ("Refresh Server Status", "refresh", None),
        ]
    if state.tab == 1:
        items: list[tuple[str, str, Any]] = []
        for pname in PRESETS:
            items.append((f"Preset: {pname}", "set_preset", pname))
        items.append(("Enabled", "toggle_enabled", None))
        items.append(("Effort", "cycle_effort", None))
        items.append(("Stateful Shaping", "toggle_stateful_shaping", None))
        items.append(("Compact Anchor", "toggle_anchor", None))
        items.append(("Early Auto-Shake", "toggle_auto_shake", None))
        items.append(("Exit Auto-Shake", "toggle_shake_exit", None))
        items.append(("Instant Reload", "toggle_auto_reload", None))
        items.append(("Replace /compact", "toggle_replace_compact", None))
        items.append(("Proactive Auto-Compact", "toggle_auto_compact", None))
        items.append(("Auto-Compact Margin %", "cycle_below_pct", None))
        for t in ALL_TOOLS:
            items.append((f"Tool: {t}", "toggle_tool", t))
        items.append(("Reset to Balanced Defaults", "reset_defaults", None))
        return items
    if state.tab == 2:
        return [
            ("Estimate Reclaimable Context", "run_estimate", None),
            ("Instant Sunbeam Compact (Safe Fork)", "run_compact", None),
            ("Shake Older Tool Outputs (Safe Fork)", "run_shake", None),
            ("Install Live StatusLine (Wraps Existing)", "install_statusline", None),
            ("Uninstall Live StatusLine (Restore Prior)", "uninstall_statusline", None),
            ("Install Optional Shell Reload Wrapper", "install_reload_wrapper", None),
            ("Uninstall Optional Shell Reload Wrapper", "uninstall_reload_wrapper", None),
        ]
    return [
        (f"Restore {str(b.get('session_id') or '')}", "restore_backup", str(b.get("session_id") or ""))
        for b in state.backups[:15]
    ]


def draw_tui(win: Any, state: TuiState, styles: dict[str, int]) -> list[HitRegion]:
    """Renders the full responsive TUI and returns clickable `HitRegion`s for mouse dispatch."""
    win.erase()
    h, w = win.getmaxyx()
    hits: list[HitRegion] = []

    if w < 40 or h < 12:
        msg = f"Resize >=40x12 ({w}x{h})"
        _safe_addstr(win, h // 2, max(0, (w - _disp_width(msg)) // 2), msg, styles["amber"])
        _safe_addstr(win, min(h - 1, h // 2 + 1), max(0, (w - 7) // 2), "Press q", styles["dim"])
        return hits

    cfg = state.cfg
    enabled = bool(cfg.get("enabled", True))
    online = bool(state.health)
    badge = "● ACTIVE" if (enabled and online) else ("○ PAUSED" if not enabled else "✕ OFFLINE")
    badge_attr = styles["green"] if (enabled and online) else (styles["amber"] if not enabled else styles["red"])

    # Row 0: Header bar
    title = f" ☀ Sunbeam v{VERSION} "
    _safe_addstr(win, 0, 0, title, styles["amber"])
    bw = _disp_width(badge)
    _safe_addstr(win, 0, max(_disp_width(title) + 1, w - bw - 1), badge, badge_attr)

    # Row 1: Clickable Tabs
    cx = 1
    compact_tabs = w < 62
    for idx, tname in enumerate(TABS):
        lbl = f" {idx + 1}:{tname[:4] if compact_tabs else tname} "
        attr = styles["tab_on"] if idx == state.tab else styles["cyan"]
        lw = _safe_addstr(win, 1, cx, lbl, attr)
        if lw > 0:
            hits.append(HitRegion(1, cx, min(w - 1, cx + lw - 1), "set_tab", idx))
            cx += lw + 1
    _safe_addstr(win, 2, 0, "─" * w, styles["dim"])

    body_top = 3
    body_bot = h - 2
    body_h = max(1, body_bot - body_top)
    visible_rows = max(1, body_h - 1)  # 1 row for section header

    items = _tab_items(state)
    if items:
        state.selected = max(0, min(state.selected, len(items) - 1))
    else:
        state.selected = 0

    # Exact scroll clamping (including shrinking back down after KEY_RESIZE taller!)
    max_scroll = max(0, len(items) - visible_rows)
    state.scroll = max(0, min(state.scroll, max_scroll))
    if state.selected < state.scroll:
        state.scroll = state.selected
    elif state.selected >= state.scroll + visible_rows:
        state.scroll = max(0, state.selected - visible_rows + 1)

    if state.tab == 0:
        _draw_overview(win, state, styles, hits, body_top, body_bot, w)
    elif state.tab == 1:
        _draw_settings(win, state, styles, hits, body_top, body_bot, w, items, visible_rows)
    elif state.tab == 2:
        _draw_actions(win, state, styles, hits, body_top, body_bot, w, items)
    else:
        _draw_backups(win, state, styles, hits, body_top, body_bot, w, items, visible_rows)

    # Footer: status toast + key hints
    _safe_addstr(win, h - 2, 0, "─" * w, styles["dim"])
    msg_attr = styles["green"] if state.message_kind == "ok" else (styles["red"] if state.message_kind == "err" else styles["normal"])
    toast = _truncate_disp(state.message, max(8, w - 6))
    _safe_addstr(win, h - 2, 2, f" {toast} ", msg_attr, max_w=w - 4)
    keys_hint = " 1-4/Tab:Tabs  ↑↓/Click:Select  Enter:Run  r:Refresh  q:Quit " if w >= 66 else " 1-4 ↑↓ Enter r q "
    _safe_addstr(win, h - 1, 0, keys_hint, styles["dim"])
    return hits


def _draw_overview(
    win: Any,
    state: TuiState,
    styles: dict[str, int],
    hits: list[HitRegion],
    y0: int,
    y1: int,
    w: int,
) -> None:
    cfg = state.cfg
    wide = w >= 104
    div_x = w // 2
    left_w = (div_x - 4) if wide else (w - 4)

    y = y0
    _safe_addstr(win, y, 2, "CONNECTION & PROFILE", styles["amber"], max_w=left_w)
    y += 1
    srv = f"Online · {cfg.get('url', '')}" if state.health else f"Offline · {state.probe_err or cfg.get('url', '')}"
    _safe_addstr(win, y, 2, f"Server:   {srv}", styles["green"] if state.health else styles["red"], max_w=left_w)
    y += 1
    auth = "Bearer · GET /v1/fold · 204" if (state.health and state.health.get("authenticated")) else _mask_key(str(cfg.get("api_key") or ""))
    _safe_addstr(win, y, 2, f"Auth:     {auth}", styles["normal"], max_w=left_w)
    y += 1
    ov_tag = " (overrides)" if state.overrides else ""
    _safe_addstr(win, y, 2, f"Preset:   {cfg.get('preset')} · effort {cfg.get('effort')}{ov_tag}", styles["normal"], max_w=left_w)
    y += 1
    tools_s = ", ".join(cfg.get("tools") or []) or "none"
    _safe_addstr(win, y, 2, f"Folding:  {_fmt_pct(_safe_float(cfg.get('budget'), 0.25))} · ≥{cfg.get('min_lines')} ln · {tools_s}", styles["normal"], max_w=left_w)
    y += 1
    sh_s = f"ON ≥{_fmt_tok(_safe_int(cfg.get('shake_min_context_tokens'), 80000))}" if cfg.get("shake_on_exit") else "OFF"
    anc_s = f"ON {_fmt_pct(_safe_float(cfg.get('compact_budget'), 0.18))}" if cfg.get("compact_anchor") else "OFF"
    _safe_addstr(win, y, 2, f"Anchor:   {anc_s}   Exit-Shake: {sh_s}", styles["normal"], max_w=left_w)
    y += 1

    sx = (div_x + 2) if wide else 2
    sy = y0 if wide else (y + 1)
    sw = (w - sx - 2) if wide else (w - 4)

    if sy < y1:
        _safe_addstr(win, sy, sx, "SESSION SAVINGS", styles["amber"], max_w=sw)
        sy += 1
    hook_rows = [r for r in state.stats_rows if r.get("event", "post_tool") in ("post_tool", "cli_fold")]
    mcp_rows = [r for r in state.stats_rows if str(r.get("event", "")).startswith("mcp_")]
    shake_rows = [r for r in state.stats_rows if r.get("event") in ("shake_fork", "shake_in_place", "sunbeam_compact")]
    fold_rows = hook_rows + mcp_rows
    if fold_rows and sy < y1:
        avg_c = statistics.mean(_safe_float(r.get("compression_pct"), 0.0) for r in fold_rows)
        tok_s = sum(max(0, _safe_int(r.get("est_tokens_saved"), 0)) for r in fold_rows)
        med_ms = statistics.median(_safe_float(r.get("latency_ms"), 0.0) for r in fold_rows)
        bw = 10 if sw < 45 else 16
        _safe_addstr(win, sy, sx, f"Avg Fold: {_bar(avg_c / 100.0, bw)} {avg_c:.1f}%", styles["green"], max_w=sw)
        sy += 1
        if sy < y1:
            _safe_addstr(win, sy, sx, f"Counts:   {len(hook_rows)} hooks + {len(mcp_rows)} MCP", styles["normal"], max_w=sw)
            sy += 1
        if sy < y1:
            _safe_addstr(win, sy, sx, f"Saved:    ~{_fmt_tok(tok_s)} tok ({med_ms:.0f} ms med)", styles["normal"], max_w=sw)
            sy += 1
    elif sy < y1:
        _safe_addstr(win, sy, sx, "No folded outputs recorded yet.", styles["dim"], max_w=sw)
        sy += 1
    if shake_rows and sy < y1:
        sh_tok = sum(max(0, _safe_int(r.get("est_tokens_saved"), 0)) for r in shake_rows)
        _safe_addstr(win, sy, sx, f"Compacts: {len(shake_rows)} runs (~{_fmt_tok(sh_tok)} tok)", styles["normal"], max_w=sw)
        sy += 1

    # Draw vertical divider cleanly ONLY across the top two-column region (stops above Quick Actions!)
    by = max(y, sy) + 1
    if wide:
        div_end = min(y1, by)
        for vy in range(y0, div_end):
            _safe_addstr(win, vy, div_x, "│", styles["dim"])

    if by + 1 < y1:
        _safe_addstr(win, by, 2, "QUICK ACTIONS (click or ↑↓ + Enter)", styles["amber"], max_w=w - 4)
        by += 1
        btns = _tab_items(state)
        for idx, (label, act, pay) in enumerate(btns):
            if by >= y1:
                break
            attr = styles["sel"] if idx == state.selected else styles["cyan"]
            prefix = "▸ " if idx == state.selected else "  "
            line = f"{prefix}[ {label} ]"
            lw = _safe_addstr(win, by, 2, line, attr, max_w=w - 4)
            if lw > 0:
                hits.append(HitRegion(by, 2, min(w - 2, 2 + lw - 1), act, pay))
            by += 1


def _draw_settings(
    win: Any,
    state: TuiState,
    styles: dict[str, int],
    hits: list[HitRegion],
    y0: int,
    y1: int,
    w: int,
    items: list[tuple[str, str, Any]],
    visible_rows: int,
) -> None:
    cfg = state.cfg
    tools = set(cfg.get("tools") or [])
    ov = state.overrides
    y = y0
    _safe_addstr(win, y, 2, "PRESETS & LIVE TOGGLES (click or Enter/Space)", styles["amber"], max_w=w - 4)
    y += 1
    for idx in range(state.scroll, min(len(items), state.scroll + visible_rows)):
        label, act, pay = items[idx]
        if act == "set_preset":
            active = cfg.get("preset") == pay
            mark = "●" if active else "○"
            desc = PRESETS[pay]["description"] if w >= 64 else ""
            ov_s = f" [{ov['preset']}]" if active and "preset" in ov else ""
            row_txt = f"{mark} {pay:<16} {desc}{ov_s}".rstrip()
        elif act == "toggle_enabled":
            ov_s = f" [{ov['enabled']}]" if "enabled" in ov else ""
            row_txt = f"[{'x' if cfg.get('enabled') else ' '}] Sunbeam Enabled{ov_s}"
        elif act == "cycle_effort":
            ov_s = f" [{ov['effort']}]" if "effort" in ov else ""
            row_txt = f"Model Effort:     {cfg.get('effort')}  (click/Enter to cycle){ov_s}"
        elif act == "toggle_stateful_shaping":
            ov_s = f" [{ov['stateful_shaping']}]" if "stateful_shaping" in ov else ""
            row_txt = f"[{'x' if cfg.get('stateful_shaping', True) else ' '}] Model-First Shaping (re-ask expand, JSON→model, spills){ov_s}"
        elif act == "toggle_anchor":
            ov_s = f" [{ov['compact_anchor']}]" if "compact_anchor" in ov else ""
            row_txt = f"[{'x' if cfg.get('compact_anchor') else ' '}] PreCompact Anchor ({_fmt_pct(_safe_float(cfg.get('compact_budget'), 0.18))}){ov_s}"
        elif act == "toggle_auto_shake":
            ov_keys = [ov[k] for k in ("auto_shake_proactive", "auto_shake_tokens") if k in ov]
            ov_s = f" [{', '.join(dict.fromkeys(ov_keys))}]" if ov_keys else ""
            es_t = _safe_int(cfg.get("auto_shake_tokens"), 0)
            es_lbl = f"{_fmt_tok(es_t)} tok" if es_t > 0 else "200k/100k"
            row_txt = f"[{'x' if cfg.get('auto_shake_proactive', True) else ' '}] Early Lossless Auto-Shake ({es_lbl}, 0 turns lost){ov_s}"
        elif act == "toggle_shake_exit":
            ov_s = f" [{ov['shake_on_exit']}]" if "shake_on_exit" in ov else ""
            row_txt = f"[{'x' if cfg.get('shake_on_exit') else ' '}] Auto-Shake on Exit (≥{_fmt_tok(_safe_int(cfg.get('shake_min_context_tokens'), 80000))} tok){ov_s}"
        elif act == "toggle_auto_reload":
            ov_s = f" [{ov['auto_reload']}]" if "auto_reload" in ov else ""
            row_txt = f"[{'x' if cfg.get('auto_reload', True) else ' '}] Instant In-Place Reload{ov_s}"
        elif act == "toggle_replace_compact":
            ov_s = f" [{ov['replace_manual_compact']}]" if "replace_manual_compact" in ov else ""
            row_txt = f"[{'x' if cfg.get('replace_manual_compact', True) else ' '}] Replace Manual /compact with Sunbeam{ov_s}"
        elif act == "toggle_auto_compact":
            ov_s = f" [{ov['auto_compact_proactive']}]" if "auto_compact_proactive" in ov else ""
            row_txt = f"[{'x' if cfg.get('auto_compact_proactive', True) else ' '}] Proactive Auto-Compact (Stop Hook){ov_s}"
        elif act == "cycle_below_pct":
            ov_s = f" [{ov['auto_compact_below_pct']}]" if "auto_compact_below_pct" in ov else ""
            exp_t = _safe_int(cfg.get("auto_compact_tokens"), 0)
            exp_note = f" [overridden: {_fmt_tok(exp_t)} tok]" if exp_t > 0 else ""
            row_txt = f"Auto-Compact Margin: {cfg.get('auto_compact_below_pct', 20)}% below autocompact{exp_note}{ov_s}"
        elif act == "toggle_tool":
            ov_s = f" [{ov['tools']}]" if "tools" in ov else ""
            row_txt = f"[{'x' if pay in tools else ' '}] Fold Tool: {pay}{ov_s}"
        else:
            row_txt = f"↺ {label}"

        attr = styles["sel"] if idx == state.selected else styles["normal"]
        prefix = "▸ " if idx == state.selected else "  "
        lw = _safe_addstr(win, y, 2, f"{prefix}{row_txt}", attr, max_w=w - 4)
        if lw > 0:
            hits.append(HitRegion(y, 2, min(w - 2, 2 + lw - 1), act, pay))
        y += 1


def _draw_actions(
    win: Any,
    state: TuiState,
    styles: dict[str, int],
    hits: list[HitRegion],
    y0: int,
    y1: int,
    w: int,
    items: list[tuple[str, str, Any]],
) -> None:
    y = y0
    _safe_addstr(win, y, 2, "SESSION & INTEGRATION ACTIONS (click or Enter)", styles["amber"], max_w=w - 4)
    y += 1
    for idx, (label, act, pay) in enumerate(items):
        if y >= y1:
            break
        attr = styles["sel"] if idx == state.selected else styles["cyan"]
        prefix = "▸ " if idx == state.selected else "  "
        line = f"{prefix}[ {label} ]"
        lw = _safe_addstr(win, y, 2, line, attr, max_w=w - 4)
        if lw > 0:
            hits.append(HitRegion(y, 2, min(w - 2, 2 + lw - 1), act, pay))
        y += 1

    if state.action_output and y + 1 < y1:
        y += 1
        _safe_addstr(win, y, 2, "LAST RESULT", styles["amber"])
        y += 1
        for out_ln in state.action_output:
            if y >= y1:
                break
            _safe_addstr(win, y, 2, out_ln, styles["normal"], max_w=w - 4)
            y += 1


def _draw_backups(
    win: Any,
    state: TuiState,
    styles: dict[str, int],
    hits: list[HitRegion],
    y0: int,
    y1: int,
    w: int,
    items: list[tuple[str, str, Any]],
    visible_rows: int,
) -> None:
    y = y0
    _safe_addstr(win, y, 2, f"SHA-256 VERIFIED SHAKE BACKUPS ({len(state.backups)})", styles["amber"], max_w=w - 4)
    y += 1
    if not items:
        _safe_addstr(win, y + 1, 2, "No in-place exit-shake backups saved yet.", styles["dim"], max_w=w - 4)
        return
    for idx in range(state.scroll, min(len(items), state.scroll + visible_rows)):
        b = state.backups[idx]
        sid = str(b.get("session_id") or "")
        sid_disp = sid if w >= 86 else f"{sid[:14]}…"
        ts_s = _fmt_backup_ts(b.get("ts"))
        saved = _safe_int(b.get("est_tokens_saved"), 0)
        line = f"{'▸ ' if idx == state.selected else '  '}{sid_disp} · {ts_s} · -~{_fmt_tok(saved)} tok [Restore]"
        attr = styles["sel"] if idx == state.selected else styles["normal"]
        lw = _safe_addstr(win, y, 2, line, attr, max_w=w - 4)
        if lw > 0:
            hits.append(HitRegion(y, 2, min(w - 2, 2 + lw - 1), "restore_backup", sid))
        y += 1


def execute_action(state: TuiState, action: str, payload: Any) -> None:
    try:
        if action == "set_tab":
            state.tab = int(payload) % len(TABS)
            state.selected = 0
            state.scroll = 0
            return
        if action == "refresh":
            state.refresh(probe=True)
            state.message = "Refreshed server status & session stats."
            state.message_kind = "ok" if state.health else "err"
            return
        if action == "toggle_enabled":
            new_v = not bool(state.cfg.get("enabled", True))
            update_setting("enabled", "on" if new_v else "off")
            state.refresh(probe=False)
            state.message = "Sunbeam enabled." if new_v else "Sunbeam paused (fail-open)."
            state.message_kind = "ok"
            return
        if action == "set_preset":
            apply_preset(str(payload))
            state.refresh(probe=False)
            state.message = f"Switched preset to `{payload}`."
            state.message_kind = "ok"
            return
        if action == "cycle_preset":
            names = list(PRESETS.keys())
            cur = state.cfg.get("preset", "balanced")
            nxt = names[(names.index(cur) + 1) % len(names)] if cur in names else "balanced"
            apply_preset(nxt)
            state.refresh(probe=False)
            state.message = f"Switched preset to `{nxt}`."
            state.message_kind = "ok"
            return
        if action == "cycle_effort":
            cur = str(state.cfg.get("effort") or "high")
            nxt = EFFORTS[(EFFORTS.index(cur) + 1) % len(EFFORTS)] if cur in EFFORTS else "high"
            update_setting("effort", nxt)
            state.refresh(probe=False)
            state.message = f"Effort set to `{nxt}`."
            state.message_kind = "ok"
            return
        if action == "toggle_anchor":
            new_v = not bool(state.cfg.get("compact_anchor", True))
            update_setting("compact_anchor", "on" if new_v else "off")
            state.refresh(probe=False)
            state.message = f"PreCompact anchor {'ON' if new_v else 'OFF'}."
            state.message_kind = "ok"
            return
        if action == "toggle_stateful_shaping":
            new_v = not bool(state.cfg.get("stateful_shaping", True))
            update_setting("stateful_shaping", "on" if new_v else "off")
            state.refresh(probe=False)
            state.message = f"Stateful tool shaping {'ON' if new_v else 'OFF'}."
            state.message_kind = "ok"
            return
        if action == "toggle_auto_shake":
            new_v = not bool(state.cfg.get("auto_shake_proactive", True))
            update_setting("auto_shake_proactive", "on" if new_v else "off")
            state.refresh(probe=False)
            state.message = f"Early lossless auto-shake {'ON' if new_v else 'OFF'}."
            state.message_kind = "ok"
            return
        if action == "toggle_shake_exit":
            new_v = not bool(state.cfg.get("shake_on_exit", True))
            update_setting("shake_on_exit", "on" if new_v else "off")
            state.refresh(probe=False)
            state.message = f"Exit auto-shake {'ON' if new_v else 'OFF'}."
            state.message_kind = "ok"
            return
        if action == "toggle_auto_reload":
            new_v = not bool(state.cfg.get("auto_reload", True))
            update_setting("auto_reload", "on" if new_v else "off")
            state.refresh(probe=False)
            state.message = f"Instant reload {'ON' if new_v else 'OFF'}."
            state.message_kind = "ok"
            return
        if action == "toggle_replace_compact":
            new_v = not bool(state.cfg.get("replace_manual_compact", True))
            update_setting("replace_manual_compact", "on" if new_v else "off")
            state.refresh(probe=False)
            state.message = f"Replace manual /compact {'ON' if new_v else 'OFF'}."
            state.message_kind = "ok"
            return
        if action == "toggle_auto_compact":
            new_v = not bool(state.cfg.get("auto_compact_proactive", True))
            update_setting("auto_compact_proactive", "on" if new_v else "off")
            state.refresh(probe=False)
            state.message = f"Proactive auto-compact {'ON' if new_v else 'OFF'}."
            state.message_kind = "ok"
            return
        if action == "cycle_below_pct":
            margins = (10, 15, 20, 25, 30)
            cur = _safe_int(state.cfg.get("auto_compact_below_pct"), 20)
            nxt = margins[(margins.index(cur) + 1) % len(margins)] if cur in margins else 20
            update_setting("auto_compact_below_pct", str(nxt))
            state.refresh(probe=False)
            state.message = f"Proactive auto-compact set to {nxt}% below autocompact window."
            state.message_kind = "ok"
            return
        if action == "toggle_tool":
            cur_tools = list(state.cfg.get("tools") or [])
            t = str(payload)
            if t in cur_tools:
                cur_tools.remove(t)
            else:
                cur_tools.append(t)
            update_setting("tools", ",".join(cur_tools) if cur_tools else "none")
            state.refresh(probe=False)
            state.message = f"Tools: {', '.join(cur_tools) or 'none'}."
            state.message_kind = "ok"
            return
        if action == "reset_defaults":
            reset_config(keep_url=True)
            state.refresh(probe=False)
            state.message = "Restored `balanced` defaults (preserved URL & API key)."
            state.message_kind = "ok"
            return
        if action == "install_statusline":
            ok, msg = install_statusline()
            state.message = msg
            state.message_kind = "ok" if ok else "err"
            state.action_output = [msg]
            return
        if action == "uninstall_statusline":
            ok, msg = uninstall_statusline()
            state.message = msg
            state.message_kind = "ok" if ok else "err"
            state.action_output = [msg]
            return
        if action == "install_reload_wrapper":
            ok, msg = install_shell_wrapper()
            state.message = msg
            state.message_kind = "ok" if ok else "err"
            state.action_output = [msg]
            return
        if action == "uninstall_reload_wrapper":
            ok, msg = uninstall_shell_wrapper()
            state.message = msg
            state.message_kind = "ok" if ok else "err"
            state.action_output = [msg]
            return
        if action in ("run_estimate", "run_shake", "run_compact"):
            tp = resolve_transcript_path("")
            if action == "run_estimate":
                res = shake_session(tp, mode="estimate")
                sup_n = _safe_int(res.get("superseded_blocks"), 0)
                sup_s = f" ({sup_n} superseded reads · 0ms)" if sup_n > 0 else ""
                state.action_output = [
                    f"Session:     {res['session_id']}",
                    f"Context:     ~{_fmt_tok(_safe_int(res.get('active_tokens'), 0))} tokens",
                    f"Eligible:    {res['eligible_blocks']} tool outputs{sup_s}",
                    f"Reclaimable: ~{_fmt_tok(_safe_int(res.get('est_tokens_savable'), 0))} tokens",
                ]
                state.message = "Estimated reclaimable context."
                state.message_kind = "ok"
            elif action == "run_shake":
                res = shake_session(tp, mode="fork")
                if not res.get("ok"):
                    state.message = str(res.get("error") or res.get("reason") or "Shake failed.")
                    state.message_kind = "err"
                elif res.get("new_session_id"):
                    sup_n = _safe_int(res.get("superseded_blocks"), 0)
                    sup_s = f" ({sup_n} superseded)" if sup_n > 0 else ""
                    state.action_output = [
                        f"Shook {res['folded_blocks']} blocks{sup_s} (-~{_fmt_tok(_safe_int(res['est_tokens_saved']))} tok)",
                        f"Resume: {res['resume_cmd']}",
                    ]
                    state.message = f"Created shaken fork {res['new_session_id'][:8]}…"
                    state.message_kind = "ok"
                else:
                    state.action_output = [str(res.get("message") or "Already lean.")]
                    state.message = "Session is already lean."
                    state.message_kind = "info"
            else:
                res = compact_session(tp)
                extra = []
                if res.get("ranking_mode") == "dual_probe_spotlight":
                    extra.append(
                        f"Dual-Probe:  {res.get('turns_verbatim', 0)} verbatim · "
                        f"{res.get('turns_folded', 0)} folded · {res.get('turns_omitted', 0)} omitted"
                    )
                state.action_output = [
                    f"Compacted ~{_fmt_tok(_safe_int(res['pre_tokens']))} → ~{_fmt_tok(_safe_int(res['post_tokens']))} tok ({res['elapsed_ms']} ms)",
                    *extra,
                    f"Preserved {res['preserved_turns']} recent turns + {res['touched_files']} modified files",
                    f"Resume: {res['resume_cmd']}",
                ]
                state.message = f"Created compacted fork {res['new_session_id'][:8]}…"
                state.message_kind = "ok"
                if state.tab == 0:
                    state.tab = 2
                    state.selected = 1
            state.refresh(probe=False)
            return
        if action == "restore_backup":
            res = restore_session(str(payload))
            state.refresh(probe=False)
            state.message = f"Restored {res['session_id'][:8]}… ({res['bytes']} bytes)."
            state.message_kind = "ok"
            return
    except Exception as exc:
        state.message = str(exc)
        state.message_kind = "err"
        state.action_output = [f"Error: {exc}"]


def handle_mouse_event(state: TuiState, hits: list[HitRegion], mx: int, my: int, bstate: int) -> bool:
    """
    Processes a curses mouse event safely (single-fire clicks & macOS-safe wheel scrolling).
    Returns True if state changed / action executed.
    """
    wheel_up = (
        getattr(curses, "BUTTON4_PRESSED", 0)
        | getattr(curses, "BUTTON4_CLICKED", 0)
        | getattr(curses, "BUTTON4_DOUBLE_CLICKED", 0)
    )
    wheel_down = getattr(curses, "BUTTON5_PRESSED", 0) | getattr(curses, "BUTTON5_CLICKED", 0)
    items = _tab_items(state)

    if wheel_up and (bstate & wheel_up):
        if items:
            state.selected = max(0, state.selected - 1)
            return True
        return False
    if wheel_down and (bstate & wheel_down):
        if items:
            state.selected = min(len(items) - 1, state.selected + 1)
            return True
        return False

    # Single-fire click ONLY on PRESSED or CLICKED — NEVER on RELEASED (prevents double-fire toggles!)
    click_mask = getattr(curses, "BUTTON1_PRESSED", 0) | getattr(curses, "BUTTON1_CLICKED", 0)
    if click_mask and (bstate & click_mask):
        for hr in hits:
            if hr.y == my and hr.x0 <= mx <= hr.x1:
                for idx, (_, act, pay) in enumerate(items):
                    if act == hr.action and pay == hr.payload:
                        state.selected = idx
                        break
                execute_action(state, hr.action, hr.payload)
                return True
    return False


def render_headless(
    width: int,
    height: int,
    *,
    tab: int = 0,
    state: TuiState | None = None,
) -> tuple[list[str], list[HitRegion]]:
    """Renders the TUI to a display-width-aware virtual buffer (for multi-size, CJK & mouse testing)."""
    canvas = _VirtualCanvas(height, width)
    st = state if state is not None else TuiState(tab=tab)
    if not st.cfg:
        st.refresh(probe=False)
    styles = {k: 0 for k in ("normal", "amber", "green", "red", "cyan", "dim", "sel", "tab_on")}
    hits = draw_tui(canvas, st, styles)
    return canvas.lines(), hits


def _curses_main(stdscr: Any) -> int:
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    stdscr.keypad(True)
    # Single-fire instant click response + safe scroll wheel
    try:
        curses.mouseinterval(0)
        mask = (
            getattr(curses, "BUTTON1_PRESSED", 0)
            | getattr(curses, "BUTTON1_CLICKED", 0)
            | getattr(curses, "BUTTON4_PRESSED", 0)
            | getattr(curses, "BUTTON4_CLICKED", 0)
            | getattr(curses, "BUTTON4_DOUBLE_CLICKED", 0)
            | getattr(curses, "BUTTON5_PRESSED", 0)
            | getattr(curses, "BUTTON5_CLICKED", 0)
        )
        curses.mousemask(mask)
    except curses.error:
        pass
    styles = _init_colors()
    state = TuiState()
    state.refresh(probe=True)

    while True:
        hits = draw_tui(stdscr, state, styles)
        try:
            stdscr.refresh()
            ch = stdscr.getch()
        except curses.error:
            continue
        if ch in (ord("q"), ord("Q")):
            return 0
        if ch == curses.KEY_RESIZE:
            continue
        if ch in (ord("1"), ord("2"), ord("3"), ord("4")):
            execute_action(state, "set_tab", ch - ord("1"))
            continue
        if ch == ord("\t") or ch == curses.KEY_RIGHT:
            execute_action(state, "set_tab", (state.tab + 1) % len(TABS))
            continue
        if ch == curses.KEY_LEFT or ch == curses.KEY_BTAB:
            execute_action(state, "set_tab", (state.tab - 1) % len(TABS))
            continue
        if ch in (ord("r"), ord("R")):
            execute_action(state, "refresh", None)
            continue

        items = _tab_items(state)
        if ch in (curses.KEY_UP, ord("k")):
            if items:
                state.selected = (state.selected - 1) % len(items)
            continue
        if ch in (curses.KEY_DOWN, ord("j")):
            if items:
                state.selected = (state.selected + 1) % len(items)
            continue
        if ch in (10, 13, curses.KEY_ENTER, ord(" ")):
            # On compact Overview, only activate actions that are actually visible on screen
            visible_acts = {(hr.action, hr.payload) for hr in hits if hr.action != "set_tab"}
            if items and 0 <= state.selected < len(items):
                _, act, pay = items[state.selected]
                if (act, pay) in visible_acts:
                    execute_action(state, act, pay)
            continue
        if ch == curses.KEY_MOUSE:
            try:
                _, mx, my, _, bstate = curses.getmouse()
            except curses.error:
                continue
            handle_mouse_event(state, hits, mx, my, bstate)


def run_tui() -> int:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        sys.stderr.write("Sunbeam interactive TUI requires a TTY terminal. Run `sunbeam_cli.py status` instead.\n")
        return 1
    os.environ.setdefault("ESCDELAY", "25")
    try:
        return curses.wrapper(_curses_main)
    except curses.error as exc:
        sys.stderr.write(f"Could not initialize terminal UI ({exc}). Try `sunbeam_cli.py status`.\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(run_tui())
