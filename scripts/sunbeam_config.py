#!/usr/bin/env python3
"""
Sunbeam Claude Code Plugin — Configuration & Presets Store (pure Python 3 stdlib).

Priority (highest to lowest):
  1. Environment variables (`SUNBEAM_*`) — ideal for per-session overrides & secrets
  2. Persistent user config (`~/.config/sunbeam-claude-plugin/config.json`, mode 0600)
  3. Flagship defaults (`balanced` preset — highest-ROI settings active on install)
"""
from __future__ import annotations

import ipaddress
import json
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

VERSION = "0.2.2"
USER_AGENT = f"sunbeam-claude-plugin/{VERSION}"

CONFIG_DIR = Path.home() / ".config" / "sunbeam-claude-plugin"
CONFIG_FILE = CONFIG_DIR / "config.json"

PRESETS: dict[str, dict[str, Any]] = {
    "balanced": {
        "description": "High accuracy, adaptive at 160k tok, anchor ON",
        "effort": "high",
        "budget": 0.22,
        "min_lines": 100,
        "min_context_tokens": 0,
        "high_context_tokens": 160000,
        "high_context_budget": 0.14,
        "high_context_min_lines": 60,
        "compact_anchor": True,
        "compact_budget": 0.12,
        "compact_max_chars": 14000,
        "tools": ["Read", "Bash", "Grep"],
    },
    "aggressive": {
        "description": "Max savings — 15% budget, adaptive at 64k tok",
        "effort": "high",
        "budget": 0.15,
        "min_lines": 60,
        "min_context_tokens": 0,
        "high_context_tokens": 64000,
        "high_context_budget": 0.10,
        "high_context_min_lines": 40,
        "compact_anchor": True,
        "compact_budget": 0.10,
        "compact_max_chars": 10000,
        "tools": ["Read", "Bash", "Grep"],
    },
    "light": {
        "description": "Raw early turns — on at 64k tok, adaptive 160k",
        "effort": "high",
        "budget": 0.28,
        "min_lines": 140,
        "min_context_tokens": 64000,
        "high_context_tokens": 160000,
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
        "min_lines": 100,
        "min_context_tokens": 0,
        "high_context_tokens": 0,
        "high_context_budget": 0.14,
        "high_context_min_lines": 60,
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

ENV_MAP: list[tuple[str, str]] = [
    ("SUNBEAM_URL", "url"),
    ("SUNBEAM_API_KEY", "api_key"),
    ("SUNBEAM_EFFORT", "effort"),
    ("SUNBEAM_BUDGET", "budget"),
    ("SUNBEAM_MIN_LINES", "min_lines"),
    ("SUNBEAM_MIN_CONTEXT_TOKENS", "min_context_tokens"),
    ("SUNBEAM_HIGH_CONTEXT_TOKENS", "high_context_tokens"),
    ("SUNBEAM_HIGH_CONTEXT_BUDGET", "high_context_budget"),
    ("SUNBEAM_HIGH_CONTEXT_MIN_LINES", "high_context_min_lines"),
    ("SUNBEAM_COMPACT_ANCHOR", "compact_anchor"),
    ("SUNBEAM_COMPACT_BUDGET", "compact_budget"),
    ("SUNBEAM_COMPACT_MAX_CHARS", "compact_max_chars"),
    ("SUNBEAM_TOOLS", "tools"),
    ("SUNBEAM_TIMEOUT_MS", "timeout_ms"),
    ("SUNBEAM_DEBUG", "debug"),
]


def _config_path() -> Path:
    override = os.environ.get("SUNBEAM_CONFIG_PATH", "").strip()
    return Path(override) if override else CONFIG_FILE


def normalize_base_url(raw: str) -> str:
    """Normalize any endpoint prefix to its unversioned root, without credentials."""
    v = str(raw).strip()
    if not v or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in v) or "\\" in v:
        raise ValueError("Invalid Sunbeam URL. Use an HTTP or HTTPS server URL.")
    try:
        parsed = urlsplit(v)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        raise ValueError("Invalid Sunbeam URL. Check the hostname and port.") from None
    if parsed.scheme not in ("http", "https") or not hostname:
        raise ValueError("Invalid Sunbeam URL. Use an HTTP or HTTPS server URL.")
    if "@" in parsed.netloc:
        raise ValueError("URL must not contain credentials. Use SUNBEAM_API_KEY instead.")
    if "?" in v or "#" in v:
        raise ValueError("URL must not contain query parameters or fragments.")
    try:
        v.encode("ascii")
        ipaddress.ip_address(hostname)
    except UnicodeEncodeError:
        raise ValueError("Invalid Sunbeam URL. Use an ASCII hostname and encoded path.") from None
    except ValueError:
        if len(hostname) > 253 or not all(
            re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
            for label in hostname.rstrip(".").split(".")
        ):
            raise ValueError("Invalid Sunbeam URL. Check the hostname.") from None
    if port == 0 or parsed.netloc.endswith(":"):
        raise ValueError("Invalid Sunbeam URL. Check the port.")
    if parsed.netloc.startswith("[") and not re.fullmatch(r"\[[^\]]+\](?::[0-9]+)?", parsed.netloc):
        raise ValueError("Invalid Sunbeam URL. Check the hostname and port.")
    if re.search(r"%(?![0-9A-Fa-f]{2})", parsed.path):
        raise ValueError("Invalid Sunbeam URL. Check percent-encoded path characters.")
    path = parsed.path.rstrip("/")
    for suffix in ("/v1/fold", "/v1/spotlight", "/v1"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break
    return f"{parsed.scheme}://{parsed.netloc.lower()}{path}".rstrip("/")


def request_headers(root: str, api_key: str = "") -> dict[str, str]:
    """Allow bearer credentials only over HTTPS or to literal loopback/localhost."""
    headers = {"User-Agent": USER_AGENT}
    if not api_key:
        return headers
    parsed = urlsplit(root)
    try:
        loopback = ipaddress.ip_address(parsed.hostname or "").is_loopback
    except ValueError:
        loopback = parsed.hostname == "localhost"
    if parsed.scheme != "https" and not loopback:
        raise ValueError("HTTPS is required for API keys except on loopback. Update SUNBEAM_URL.")
    if any(ord(c) <= 32 or ord(c) >= 127 for c in api_key):
        raise ValueError("Invalid API key. Set SUNBEAM_API_KEY to a valid bearer credential.")
    headers["Authorization"] = f"Bearer {api_key}"
    return headers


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
        items = [p.strip() for p in re.split(r"[,|\s]+", s)]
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


def _finite_float(raw: Any, key: str) -> float:
    if isinstance(raw, bool):
        raise ValueError(f"{key} must be a number, not boolean")
    v = float(raw)
    if not math.isfinite(v):
        raise ValueError(f"{key} must be a finite number")
    return v


def coerce_value(key: str, raw: Any) -> Any:
    if key == "url":
        return normalize_base_url(str(raw))
    if key == "api_key":
        s = str(raw).strip()
        return "" if s.lower() in ("none", "clear", "unset") else s
    if key in ("enabled", "compact_anchor", "debug"):
        return parse_bool(raw)
    if key == "effort":
        v = str(raw).strip().lower()
        if v == "medium":
            v = "med"
        if v not in ("low", "med", "high"):
            raise ValueError("effort must be one of: low, med, high")
        return v
    if key in ("budget", "high_context_budget", "compact_budget"):
        v = _finite_float(raw, key)
        if 1.0 < v <= 95.0:
            v = v / 100.0
        if not (0.05 <= v <= 0.95):
            raise ValueError(f"{key} must be between 0.05 and 0.95 (or 5..95%)")
        return round(v, 3)
    if key in ("min_lines", "high_context_min_lines"):
        v = int(_finite_float(raw, key))
        if v < 20 or v > 100000:
            raise ValueError(f"{key} must be between 20 and 100000")
        return v
    if key in ("min_context_tokens", "high_context_tokens"):
        if isinstance(raw, bool):
            raise ValueError(f"{key} must be a non-negative integer")
        s = str(raw).strip().lower()
        if s.endswith("k"):
            v = int(_finite_float(s[:-1], key) * 1000)
        else:
            v = int(_finite_float(s, key))
        if v < 0:
            raise ValueError(f"{key} must be >= 0")
        return v
    if key == "compact_max_chars":
        v = int(_finite_float(raw, key))
        if v < 1000 or v > 100000:
            raise ValueError("compact_max_chars must be between 1000 and 100000")
        return v
    if key == "timeout_ms":
        v = int(_finite_float(raw, key))
        if v < 1000 or v > 30000:
            raise ValueError("timeout_ms must be between 1000 and 30000")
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
                    if k == "preset":
                        continue
                    if k in cfg:
                        try:
                            cfg[k] = coerce_value(k, v)
                        except (ValueError, TypeError):
                            if k == "url":
                                # Never send documents or credentials to a fallback host.
                                cfg[k] = ""
        except Exception:
            pass
    cfg["preset"] = detect_preset(cfg)
    return cfg


def save_config(cfg: dict[str, Any]) -> Path:
    p = _config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p.parent, 0o700)
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(dir=str(p.parent), prefix=".cfg-", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
            f.write("\n")
        os.replace(tmp, p)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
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
    if k == "url" and val != cfg["url"]:
        cfg["api_key"] = ""
    cfg[k] = val
    cfg["preset"] = detect_preset(cfg)
    save_config(cfg)
    return k, val, cfg


def reset_config(keep_url: bool = True) -> dict[str, Any]:
    prev = load_saved_config()
    cfg = dict(DEFAULTS)
    if keep_url:
        cfg["url"] = prev["url"]
        cfg["api_key"] = prev["api_key"] if prev["url"] else ""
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

    for env_name, key in ENV_MAP:
        raw = os.environ.get(env_name)
        if raw is None or not raw.strip():
            continue
        try:
            value = coerce_value(key, raw)
        except ValueError:
            if key != "url":
                continue
            value = ""
        # SUNBEAM_URL precedes SUNBEAM_API_KEY in ENV_MAP. A different
        # endpoint must not inherit the saved server's bearer credential.
        if key == "url" and value != cfg["url"]:
            cfg["api_key"] = ""
        cfg[key] = value
        overrides[key] = env_name

    cfg["preset"] = detect_preset(cfg)
    return cfg, overrides
