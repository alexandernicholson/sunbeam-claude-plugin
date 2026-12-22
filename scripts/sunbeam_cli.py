#!/usr/bin/env python3
"""
Sunbeam Claude Code Plugin — Aesthetic, Human-Focused CLI & Dashboard (pure Python 3 stdlib).

Commands:
  sunbeam_cli.py status                       Show live dashboard (health, config, savings)
  sunbeam_cli.py config                       Show clean config panel & quick actions
  sunbeam_cli.py config preset <name>         Switch preset (balanced|aggressive|light|compaction-only)
  sunbeam_cli.py config set <key> <value>     Update any setting persistently
  sunbeam_cli.py config on | off              Toggle Sunbeam folding instantly
  sunbeam_cli.py config reset                 Restore flagship defaults (preserves URL/key)
  sunbeam_cli.py setup                        Interactive 4-step terminal setup wizard
  sunbeam_cli.py fold <file> <query>          Fold any file on demand
"""
from __future__ import annotations

import getpass
import json
import statistics
import sys
import unicodedata
import urllib.error
import urllib.request
from http.client import HTTPException
from pathlib import Path
from typing import Any

from sunbeam_config import (
    CONFIG_FILE,
    PRESETS,
    USER_AGENT,
    VERSION,
    apply_preset,
    coerce_value,
    load_effective_config,
    load_saved_config,
    normalize_base_url,
    reset_config,
    save_config,
    update_setting,
)
from sunbeam_hook import STATS_FILE, _HTTP_OPENER, call_sunbeam_fold

W = 76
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
    if not k:
        return "none"
    if len(k) <= 8:
        return "••••"
    if len(k) < 16:
        return f"••••{k[-4:]}"
    return f"{k[:4]}••••{k[-4:]}"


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


def _box_row(label: str, value: str, label_w: int = 19) -> str:
    inner = _truncate_disp(f"  {label:<{label_w}} {value}", W - 3)
    pad = max(0, (W - 2) - _disp_width(inner))
    return f"│{inner}{' ' * pad}│"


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
    except ValueError:
        return None, None, "Invalid Sunbeam URL. Use HTTPS for remote Pantheon."

    headers = {"User-Agent": USER_AGENT}
    if base.endswith("/ai/sunbeam"):
        # Pantheon deliberately doesn't expose /health or /metrics. This
        # authenticated GET reaches the engine without sending text or billing.
        if not api_key:
            return None, None, "Set SUNBEAM_API_KEY to your Pantheon key."
        headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(f"{base}/v1/fold", headers=headers)
        try:
            with _HTTP_OPENER.open(req, timeout=timeout) as response:
                if response.status != 204:
                    return None, None, f"Expected HTTP 204, got {response.status}."
                return {"gateway": "Pantheon", "ready": True}, None, ""
        except urllib.error.HTTPError as exc:
            # Never echo the response body, reason phrase or key into chat.
            exc.close()
            errors = {
                401: "401: Check your Pantheon API key.",
                403: "403: Sunbeam access denied by Pantheon.",
                429: "429: Pantheon rate limit reached.",
            }
            return None, None, errors.get(exc.code, f"Pantheon returned HTTP {exc.code}.")
        except (OSError, ValueError, HTTPException) as exc:
            return None, None, f"Pantheon probe failed ({type(exc).__name__})."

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
        return None, None, f"Health check failed ({type(exc).__name__})."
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
    if not STATS_FILE.is_file():
        return []
    rows = []
    try:
        raw_lines = STATS_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []
    for ln in raw_lines:
        if ln.strip():
            try:
                obj = json.loads(ln)
                if isinstance(obj, dict):
                    rows.append(obj)
            except Exception:
                pass
    return rows


def cmd_status() -> int:
    cfg, overrides = load_effective_config()
    health, metrics, err = _probe_config(cfg)
    enabled = bool(cfg["enabled"])
    badge = "● ACTIVE" if (enabled and health) else ("○ PAUSED" if not enabled else "✕ OFFLINE")

    lines = [_box_top("Sunbeam Status", badge)]
    if health:
        lines.append(_box_row("Server", f"● Online · {cfg['url']}"))
        if health.get("gateway") == "Pantheon":
            lines.append(_box_row("Gateway", "Pantheon · authenticated /v1/fold"))
        else:
            raw_depths = health.get("exit_depths")
            depths = ",".join(f"L{d}" for d in raw_depths) if isinstance(raw_depths, list) else "?"
            lines.append(_box_row("Model", f"{health.get('model')} ({health.get('backend')}, {depths})"))
    else:
        lines.append(_box_row("Server", f"✕ Check failed · {cfg['url']}"))
        lines.append(_box_row("Error", err))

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
        lines.append(_box_row("Live Folding", f"budget {_fmt_pct(cfg['budget'])} · ≥{cfg['min_lines']} lines · {tools_s}"))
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
        f"● On · budget {_fmt_pct(cfg['compact_budget'])} (≤{_fmt_tok(cfg['compact_max_chars'])} chars)"
        if cfg["compact_anchor"]
        else "○ Off"
    )
    lines.append(_box_row("Compact Anchor", anchor_s))

    rows = _load_local_stats()
    lines.append(_box_mid("Your Session Savings"))
    tool_rows = [r for r in rows if r.get("event", "post_tool") == "post_tool"]
    compact_rows = [r for r in rows if r.get("event") == "pre_compact"]
    if tool_rows:
        comps = [float(r.get("compression_pct") or 0.0) for r in tool_rows]
        lats = [float(r.get("latency_ms") or 0.0) for r in tool_rows]
        tot_in = sum(int(r.get("n_lines") or 0) for r in tool_rows)
        tot_kept = sum(int(r.get("n_kept") or 0) for r in tool_rows)
        tok_saved = sum(int(r.get("est_tokens_saved") or 0) for r in tool_rows)
        avg_comp = statistics.mean(comps)
        med_lat = statistics.median(lats)
        lines.append(_box_row("Compression", f"{_bar(avg_comp / 100.0)} {avg_comp:.1f}% avg"))
        lines.append(_box_row("Folded Outputs", f"{len(tool_rows)} outputs · {tot_kept}/{tot_in} lines kept"))
        lines.append(_box_row("Est. Saved", f"~{_fmt_tok(tok_saved)} tokens · {med_lat:.0f} ms median"))
    else:
        lines.append(_box_line("No folded tool outputs yet — read a large file to see live stats."))
    if compact_rows:
        lines.append(_box_row("Compact Anchors", f"{len(compact_rows)} saved across compactions"))

    lines.append(_box_bot())
    print("\n".join(lines))
    return 0


def cmd_config_show() -> int:
    cfg, overrides = load_effective_config()
    health, _, err = _probe_config(cfg)

    def _tag(k: str, val_s: str) -> str:
        return f"{val_s}  [{overrides[k]}]" if k in overrides else val_s

    high_ctx_str = (
        f"{_fmt_tok(cfg['high_context_tokens'])} tok → {_fmt_pct(cfg['high_context_budget'])} / ≥{cfg['high_context_min_lines']} ln"
        if cfg["high_context_tokens"]
        else "off"
    )

    lines = [
        _box_top("Sunbeam Configuration", f"preset: {cfg['preset']}"),
        _box_row("Enabled", _tag("enabled", "● On" if cfg["enabled"] else "○ Off")),
        _box_row("Server URL", _tag("url", str(cfg["url"]))),
        _box_row("Connection", "online" if health else err),
        _box_row("API Key", _tag("api_key", _mask_key(str(cfg["api_key"])))),
        _box_row("Effort", _tag("effort", f"{cfg['effort']}  (low | med | high)")),
        _box_mid("Live Tool Folding (PostToolUse)"),
        _box_row("Tools", _tag("tools", ", ".join(cfg["tools"]) or "none")),
        _box_row("Budget", _tag("budget", f"{_fmt_pct(cfg['budget'])} kept  ({_bar(1.0 - cfg['budget'], 10)} saved)")),
        _box_row("Min Lines", _tag("min_lines", f"{cfg['min_lines']} lines")),
        _box_row("Min Context", _tag("min_context_tokens", f"{_fmt_tok(cfg['min_context_tokens'])} tok (0 = always)")),
        _box_row("High Context", _tag("high_context_tokens", high_ctx_str)),
        _box_mid("Compaction Anchor (PreCompact → SessionStart)"),
        _box_row("Compact Anchor", _tag("compact_anchor", "● On" if cfg["compact_anchor"] else "○ Off")),
        _box_row("Compact Budget", _tag("compact_budget", f"{_fmt_pct(cfg['compact_budget'])} · max {_fmt_tok(cfg['compact_max_chars'])} chars")),
        _box_row("Timeout", _tag("timeout_ms", f"{cfg['timeout_ms']} ms (fail-open)")),
        _box_mid("Presets"),
    ]
    for pname, pvals in PRESETS.items():
        mark = "▸" if cfg["preset"] == pname else " "
        lines.append(_box_line(f"{mark} {pname:<16} {pvals['description']}"))

    lines.append(_box_mid("Quick Actions"))
    lines.append(_box_line("/sunbeam:config preset <balanced|aggressive|light|compaction-only>"))
    lines.append(_box_line("/sunbeam:config set <url|effort|budget|min-lines|min-context> <val>"))
    lines.append(_box_line("/sunbeam:config on | off | reset"))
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

        # Probe once, with the final credentials, in cmd_config_show below.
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

        raw_key = getpass.getpass(
            f"\n4/4 Optional Bearer API key [{_mask_key(str(cfg['api_key']))}, Enter=keep, 'clear'=remove]: "
        ).strip()
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled without changes.")
        return 130

    for k, v in PRESETS[preset].items():
        if k != "description":
            cfg[k] = list(v) if isinstance(v, list) else v
    cfg["preset"] = preset
    cfg["url"] = url
    cfg["effort"] = effort
    cfg["enabled"] = True
    if raw_key:
        cfg["api_key"] = coerce_value("api_key", raw_key)
    save_config(cfg)
    print(f"\n☀ Saved to {CONFIG_FILE}\n")
    return cmd_config_show()


def cmd_fold(file_path: str, query: str) -> int:
    p = Path(file_path)
    if not p.is_file():
        sys.stderr.write(f"File not found: {file_path}\n")
        return 1
    try:
        if p.stat().st_size > MAX_FOLD_FILE_BYTES:
            sys.stderr.write(f"File exceeds {MAX_FOLD_FILE_BYTES // (1024 * 1024)} MiB safety limit: {file_path}\n")
            return 1
        doc = p.read_text(encoding="utf-8", errors="ignore")
    except OSError as exc:
        sys.stderr.write(f"Failed to read {file_path}: {exc}\n")
        return 1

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
        sys.stderr.write(f"Sunbeam request failed: {type(exc).__name__}: {exc}\n")
        return 1

    print(
        f"[Sunbeam · {file_path} · {res.get('n_kept')}/{res.get('n_lines')} lines · "
        f"{res.get('abstention_tier')} · {float(res.get('latency_ms') or 0):.0f}ms]"
    )
    print(res.get("folded_document", ""))
    return 0


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] == "status":
        return cmd_status()
    if sys.argv[1] == "config":
        return cmd_config(sys.argv[2:])
    if sys.argv[1] == "setup":
        return cmd_setup()
    if sys.argv[1] == "fold" and len(sys.argv) >= 4:
        return cmd_fold(sys.argv[2], " ".join(sys.argv[3:]))
    sys.stderr.write("Usage: sunbeam_cli.py status | config [...] | setup | fold <file_path> <query>\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
