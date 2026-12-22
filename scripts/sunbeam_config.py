#!/usr/bin/env python3
"""
Sunbeam Claude Code Plugin — Configuration & Presets Store (pure Python 3 stdlib).

Priority (highest to lowest):
  1. Environment variables (`SUNBEAM_*`) — ideal for per-session overrides
  2. Persistent user config (`~/.config/sunbeam-claude-plugin/config.json`, mode 0600)
  3. Flagship defaults (`balanced` preset — highest-ROI settings active on install)
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

CONFIG_DIR = Path.home() / ".config" / "sunbeam-claude-plugin"
CONFIG_FILE = CONFIG_DIR / "config.json"

PRESETS: dict[str, dict[str, Any]] = {
    "balanced": {
        "description": "High accuracy, adaptive at 65k tok, compact anchor ON",
        "effort": "high",
        "budget": 0.22,
        "min_lines": 100,
        "min_context_tokens": 0,
        "high_context_tokens": 65000,
        "high_context_budget": 0.14,
        "high_context_min_lines": 60,
        "compact_anchor": True,
        "compact_budget": 0.12,
        "compact_max_chars": 14000,
        "tools": ["Read", "Bash", "Grep"],
    },
    "aggressive": {
        "description": "Max savings — 15% budget, early adaptive at 32k tok",
        "effort": "high",
        "budget": 0.15,
        "min_lines": 60,
        "min_context_tokens": 0,
        "high_context_tokens": 32000,
        "high_context_budget": 0.10,
        "high_context_min_lines": 40,
        "compact_anchor": True,
        "compact_budget": 0.10,
        "compact_max_chars": 10000,
        "tools": ["Read", "Bash", "Grep"],
    },
    "light": {
        "description": "Raw early turns — activates at 40k tok, adaptive 85k",
        "effort": "high",
        "budget": 0.28,
        "min_lines": 140,
        "min_context_tokens": 40000,
        "high_context_tokens": 85000,
        "high_context_budget": 0.16,
        "high_context_min_lines": 80,
        "compact_anchor": True,
        "compact_budget": 0.12,
        "compact_max_chars": 14000,
        "tools": ["Read", "Bash", "Grep"],
    },
    "compaction-only": {
        "description": "Raw tool outputs — Sunbeam on PreCompact anchor only",
        "effort": "high",
        "budget": 0.22,
        "min_lines": 999999,
        "min_context_tokens": 0,
        "high_context_tokens": 0,
        "high_context_budget": 0.14,
        "high_context_min_lines": 999999,
        "compact_anchor": True,
        "compact_budget": 0.14,
        "compact_max_chars": 16000,
        "tools": [],
    },
}

DEFAULTS: dict[str, Any] = {
    "preset": "balanced",
    "enabled": True,
    "url": "http://127.0.0.1:8091",
    "api_key": "",
    "timeout_ms": 12000,
    "debug": False,
    **{k: v for k, v in PRESETS["balanced"].items() if k != "description"},
}

# Friendly CLI / slash-command aliases -> canonical config key
KEY_ALIASES: dict[str, str] = {
    "url": "url",
    "endpoint": "url",
    "server": "url",
    "api-key": "api_key",
    "api_key": "api_key",
    "token": "api_key",
    "enabled": "enabled",
    "effort": "effort",
    "depth": "effort",
    "budget": "budget",
    "min-lines": "min_lines",
    "min_lines": "min_lines",
    "min-context": "min_context_tokens",
    "min-context-tokens": "min_context_tokens",
    "min_context_tokens": "min_context_tokens",
    "high-context": "high_context_tokens",
    "high-context-tokens": "high_context_tokens",
    "high_context_tokens": "high_context_tokens",
    "high-budget": "high_context_budget",
    "high-context-budget": "high_context_budget",
    "high_context_budget": "high_context_budget",
    "high-min-lines": "high_context_min_lines",
    "high_context_min_lines": "high_context_min_lines",
    "compact-anchor": "compact_anchor",
    "compact_anchor": "compact_anchor",
    "compact-budget": "compact_budget",
    "compact_budget": "compact_budget",
    "compact-max-chars": "compact_max_chars",
    "compact_max_chars": "compact_max_chars",
    "tools": "tools",
    "timeout": "timeout_ms",
    "timeout-ms": "timeout_ms",
    "timeout_ms": "timeout_ms",
    "debug": "debug",
}

ENV_MAP: list[tuple[str, str, str]] = [
    ("SUNBEAM_URL", "url", "str"),
    ("SUNBEAM_API_KEY", "api_key", "str"),
    ("SUNBEAM_EFFORT", "effort", "effort"),
    ("SUNBEAM_BUDGET", "budget", "ratio"),
    ("SUNBEAM_MIN_LINES", "min_lines", "int_pos"),
    ("SUNBEAM_MIN_CONTEXT_TOKENS", "min_context_tokens", "int_nonneg"),
    ("SUNBEAM_HIGH_CONTEXT_TOKENS", "high_context_tokens", "int_nonneg"),
    ("SUNBEAM_HIGH_CONTEXT_BUDGET", "high_context_budget", "ratio"),
    ("SUNBEAM_HIGH_CONTEXT_MIN_LINES", "high_context_min_lines", "int_pos"),
    ("SUNBEAM_COMPACT_ANCHOR", "compact_anchor", "bool"),
    ("SUNBEAM_COMPACT_BUDGET", "compact_budget", "ratio"),
    ("SUNBEAM_COMPACT_MAX_CHARS", "compact_max_chars", "int_pos"),
    ("SUNBEAM_TOOLS", "tools", "tools"),
    ("SUNBEAM_TIMEOUT_MS", "timeout_ms", "int_pos"),
    ("SUNBEAM_DEBUG", "debug", "bool"),
]


def _config_path() -> Path:
    override = os.environ.get("SUNBEAM_CONFIG_PATH", "").strip()
    return Path(override) if override else CONFIG_FILE


def parse_bool(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    s = str(raw).strip().lower()
    if s in ("1", "true", "yes", "on", "enable", "enabled"):
        return True
    if s in ("0", "false", "no", "off", "disable", "disabled"):
        return False
    raise ValueError(f"Expected boolean (on/off/true/false), got {raw!r}")


def parse_tools(raw: Any) -> list[str]:
    if isinstance(raw, list):
        items = [str(x).strip() for x in raw]
    else:
        s = str(raw).strip()
        if not s or s.lower() in ("none", "off", "-"):
            return []
        if s.lower() in ("all", "*"):
            return ["Read", "Bash", "Grep"]
        items = [p.strip() for p in s.replace("|", ",").split(",")]
    valid = {"read": "Read", "bash": "Bash", "grep": "Grep"}
    out: list[str] = []
    for it in items:
        if not it:
            continue
        k = it.lower()
        if k not in valid:
            raise ValueError(f"Unsupported tool {it!r} (choose from Read, Bash, Grep)")
        if valid[k] not in out:
            out.append(valid[k])
    return out


def coerce_value(key: str, raw: Any) -> Any:
    if key == "url":
        v = str(raw).strip().rstrip("/")
        if not v.startswith(("http://", "https://")):
            raise ValueError("url must start with http:// or https://")
        return v
    if key == "api_key":
        return str(raw).strip()
    if key in ("enabled", "compact_anchor", "debug"):
        return parse_bool(raw)
    if key == "effort":
        v = str(raw).strip().lower()
        if v not in ("low", "med", "high"):
            raise ValueError("effort must be one of: low, med, high")
        return v
    if key in ("budget", "high_context_budget", "compact_budget"):
        v = float(raw)
        if v > 1.0 and v <= 95.0:
            v = v / 100.0  # Allow human-friendly `22` as `0.22`
        if not (0.05 <= v <= 0.95):
            raise ValueError(f"{key} must be between 0.05 and 0.95 (or 5..95%)")
        return round(v, 3)
    if key in ("min_lines", "high_context_min_lines"):
        v = int(float(raw))
        if v < 20:
            raise ValueError(f"{key} must be >= 20")
        return v
    if key in ("min_context_tokens", "high_context_tokens"):
        s = str(raw).strip().lower()
        if s.endswith("k"):
            v = int(float(s[:-1]) * 1000)
        else:
            v = int(float(s))
        if v < 0:
            raise ValueError(f"{key} must be >= 0")
        return v
    if key == "compact_max_chars":
        v = int(float(raw))
        if v < 1000 or v > 100000:
            raise ValueError("compact_max_chars must be between 1000 and 100000")
        return v
    if key == "timeout_ms":
        v = int(float(raw))
        if v < 1000 or v > 120000:
            raise ValueError("timeout_ms must be between 1000 and 120000")
        return v
    if key == "tools":
        return parse_tools(raw)
    raise ValueError(f"Unknown setting: {key}")


def load_saved_config() -> dict[str, Any]:
    p = _config_path()
    cfg = dict(DEFAULTS)
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if k in cfg:
                        cfg[k] = v
        except Exception:
            pass
    return cfg


def save_config(cfg: dict[str, Any]) -> Path:
    p = _config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p.parent, 0o700)
    except OSError:
        pass
    tmp = p.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
            f.write("\n")
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    os.replace(tmp, p)
    return p


def detect_preset(cfg: dict[str, Any]) -> str:
    for name, vals in PRESETS.items():
        if all(cfg.get(k) == v for k, v in vals.items() if k != "description"):
            return name
    return "custom"


def apply_preset(name: str) -> dict[str, Any]:
    key = name.strip().lower()
    if key not in PRESETS:
        raise ValueError(f"Unknown preset {name!r}. Choose from: {', '.join(PRESETS)}")
    cfg = load_saved_config()
    for k, v in PRESETS[key].items():
        if k != "description":
            cfg[k] = list(v) if isinstance(v, list) else v
    cfg["preset"] = key
    save_config(cfg)
    return cfg


def update_setting(alias: str, raw_val: str) -> tuple[str, Any, dict[str, Any]]:
    k = KEY_ALIASES.get(alias.strip().lower())
    if not k:
        valid_keys = ", ".join(sorted(set(KEY_ALIASES.values())))
        raise ValueError(f"Unknown setting {alias!r}. Valid keys: {valid_keys}")
    val = coerce_value(k, raw_val)
    cfg = load_saved_config()
    cfg[k] = val
    cfg["preset"] = detect_preset(cfg)
    save_config(cfg)
    return k, val, cfg


def reset_config(keep_url: bool = True) -> dict[str, Any]:
    prev = load_saved_config()
    cfg = dict(DEFAULTS)
    if keep_url and prev.get("url"):
        cfg["url"] = prev["url"]
    if keep_url and prev.get("api_key"):
        cfg["api_key"] = prev["api_key"]
    save_config(cfg)
    return cfg


def load_effective_config() -> tuple[dict[str, Any], dict[str, str]]:
    """
    Returns `(effective_config, env_overrides)` where `env_overrides` maps each
    config key overridden by an environment variable to that env var's name.
    """
    cfg = load_saved_config()
    overrides: dict[str, str] = {}

    if os.environ.get("SUNBEAM_DISABLED", "").strip():
        try:
            if parse_bool(os.environ["SUNBEAM_DISABLED"]):
                cfg["enabled"] = False
                overrides["enabled"] = "SUNBEAM_DISABLED"
        except ValueError:
            pass

    for env_name, key, _kind in ENV_MAP:
        raw = os.environ.get(env_name)
        if raw is None or not raw.strip():
            continue
        try:
            cfg[key] = coerce_value(key, raw)
            overrides[key] = env_name
        except ValueError:
            pass

    cfg["preset"] = detect_preset(cfg)
    return cfg, overrides
