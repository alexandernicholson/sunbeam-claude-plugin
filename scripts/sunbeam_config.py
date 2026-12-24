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
import stat
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

VERSION = "1.3.0"
USER_AGENT = f"sunbeam-claude-plugin/{VERSION}"

CONFIG_DIR = Path.home() / ".config" / "sunbeam-claude-plugin"
CONFIG_FILE = CONFIG_DIR / "config.json"

PRESETS: dict[str, dict[str, Any]] = {
    "balanced": {
        "description": "Recall-first: 25% budget, exit-shake >80k, anchor",
        "effort": "high",
        "budget": 0.25,
        "min_lines": 100,
        "min_context_tokens": 0,
        "high_context_tokens": 160000,
        "high_context_budget": 0.16,
        "high_context_min_lines": 60,
        "compact_anchor": True,
        "subagent_spotlight": True,
        "compact_budget": 0.18,
        "compact_max_chars": 256000,
        "compact_keep_recent_turns": 3,
        "shake_on_exit": True,
        "auto_shake_proactive": True,
        "auto_compact_proactive": True,
        "shake_min_context_tokens": 80000,
        "shake_budget": 0.22,
        "shake_min_lines": 60,
        "shake_min_chars": 3000,
        "shake_keep_recent_turns": 3,
        "shake_concurrency": 4,
        "tools": ["Read", "Bash", "Grep", "WebFetch", "MCP"],
    },
    "aggressive": {
        "description": "Max savings: 15% budget, 64k adapt, shake >48k",
        "effort": "high",
        "budget": 0.15,
        "min_lines": 60,
        "min_context_tokens": 0,
        "high_context_tokens": 64000,
        "high_context_budget": 0.10,
        "high_context_min_lines": 40,
        "compact_anchor": True,
        "subagent_spotlight": True,
        "compact_budget": 0.12,
        "compact_max_chars": 128000,
        "compact_keep_recent_turns": 2,
        "shake_on_exit": True,
        "auto_shake_proactive": True,
        "auto_compact_proactive": True,
        "shake_min_context_tokens": 48000,
        "shake_budget": 0.14,
        "shake_min_lines": 40,
        "shake_min_chars": 2000,
        "shake_keep_recent_turns": 2,
        "shake_concurrency": 4,
        "tools": ["Read", "Bash", "Grep", "WebFetch", "MCP"],
    },
    "light": {
        "description": "Raw early: on at 64k tok, 30% budget, no shake",
        "effort": "high",
        "budget": 0.30,
        "min_lines": 140,
        "min_context_tokens": 64000,
        "high_context_tokens": 160000,
        "high_context_budget": 0.18,
        "high_context_min_lines": 80,
        "compact_anchor": True,
        "subagent_spotlight": True,
        "compact_budget": 0.18,
        "compact_max_chars": 256000,
        "compact_keep_recent_turns": 4,
        "shake_on_exit": False,
        "auto_shake_proactive": False,
        "auto_compact_proactive": True,
        "shake_min_context_tokens": 120000,
        "shake_budget": 0.28,
        "shake_min_lines": 80,
        "shake_min_chars": 4000,
        "shake_keep_recent_turns": 4,
        "shake_concurrency": 4,
        "tools": ["Read", "Bash", "Grep", "WebFetch", "MCP"],
    },
    "compaction-only": {
        "description": "Raw tools — Sunbeam on PreCompact anchor only",
        "effort": "high",
        "budget": 0.25,
        "min_lines": 100,
        "min_context_tokens": 0,
        "high_context_tokens": 0,
        "high_context_budget": 0.16,
        "high_context_min_lines": 60,
        "compact_anchor": True,
        "subagent_spotlight": False,
        "compact_budget": 0.18,
        "compact_max_chars": 256000,
        "compact_keep_recent_turns": 3,
        "shake_on_exit": False,
        "auto_shake_proactive": False,
        "auto_compact_proactive": False,
        "shake_min_context_tokens": 80000,
        "shake_budget": 0.22,
        "shake_min_lines": 60,
        "shake_min_chars": 3000,
        "shake_keep_recent_turns": 3,
        "shake_concurrency": 4,
        "tools": [],
    },
}

DEFAULTS: dict[str, Any] = {
    "preset": "balanced",
    "enabled": True,
    "url": "http://127.0.0.1:8091",
    "api_key": "",
    "timeout_ms": 30000,
    "auto_reload": True,
    "replace_manual_compact": True,
    "stateful_shaping": True,
    "subagent_spotlight": True,
    "auto_shake_proactive": True,
    "auto_shake_tokens": 0,
    "auto_compact_proactive": True,
    "auto_compact_below_pct": 20,
    "auto_compact_window_tokens": 0,
    "auto_compact_tokens": 0,
    "copy_resume_cmd": True,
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
    "compact-keep-turns": "compact_keep_recent_turns",
    "compact_keep_recent_turns": "compact_keep_recent_turns",
    "shake-on-exit": "shake_on_exit",
    "shake_on_exit": "shake_on_exit",
    "auto-shake": "shake_on_exit",
    "shake-min-context": "shake_min_context_tokens",
    "shake_min_context_tokens": "shake_min_context_tokens",
    "shake-budget": "shake_budget",
    "shake_budget": "shake_budget",
    "shake-min-lines": "shake_min_lines",
    "shake_min_lines": "shake_min_lines",
    "shake-min-chars": "shake_min_chars",
    "shake_min_chars": "shake_min_chars",
    "shake-keep-turns": "shake_keep_recent_turns",
    "shake_keep_recent_turns": "shake_keep_recent_turns",
    "shake-concurrency": "shake_concurrency",
    "shake_concurrency": "shake_concurrency",
    "tools": "tools",
    "timeout": "timeout_ms",
    "timeout-ms": "timeout_ms",
    "timeout_ms": "timeout_ms",
    "auto-reload": "auto_reload",
    "auto_reload": "auto_reload",
    "reload": "auto_reload",
    "replace-manual-compact": "replace_manual_compact",
    "replace_manual_compact": "replace_manual_compact",
    "replace-compact": "replace_manual_compact",
    "stateful-shaping": "stateful_shaping",
    "stateful_shaping": "stateful_shaping",
    "shaping": "stateful_shaping",
    "subagent-spotlight": "subagent_spotlight",
    "subagent_spotlight": "subagent_spotlight",
    "subagent": "subagent_spotlight",
    "auto-shake-proactive": "auto_shake_proactive",
    "auto_shake_proactive": "auto_shake_proactive",
    "early-shake": "auto_shake_proactive",
    "auto-shake-tokens": "auto_shake_tokens",
    "auto_shake_tokens": "auto_shake_tokens",
    "early-shake-tokens": "auto_shake_tokens",
    "auto-compact": "auto_compact_proactive",
    "auto-compact-proactive": "auto_compact_proactive",
    "auto_compact_proactive": "auto_compact_proactive",
    "auto-compact-below-pct": "auto_compact_below_pct",
    "auto_compact_below_pct": "auto_compact_below_pct",
    "autocompact-below-pct": "auto_compact_below_pct",
    "auto-compact-window": "auto_compact_window_tokens",
    "auto-compact-window-tokens": "auto_compact_window_tokens",
    "auto_compact_window_tokens": "auto_compact_window_tokens",
    "auto-compact-tokens": "auto_compact_tokens",
    "auto_compact_tokens": "auto_compact_tokens",
    "copy-resume": "copy_resume_cmd",
    "copy-resume-cmd": "copy_resume_cmd",
    "copy_resume_cmd": "copy_resume_cmd",
    "debug": "debug",
}

PLUGIN_OPTION_MAP: list[tuple[str, str]] = [
    ("CLAUDE_PLUGIN_OPTION_SERVER_URL", "url"),
    ("CLAUDE_PLUGIN_OPTION_API_KEY", "api_key"),
    ("CLAUDE_PLUGIN_OPTION_EFFORT", "effort"),
    ("CLAUDE_PLUGIN_OPTION_SHAKE_ON_EXIT", "shake_on_exit"),
]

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
    ("SUNBEAM_COMPACT_KEEP_RECENT_TURNS", "compact_keep_recent_turns"),
    ("SUNBEAM_SHAKE_ON_EXIT", "shake_on_exit"),
    ("SUNBEAM_SHAKE_MIN_CONTEXT_TOKENS", "shake_min_context_tokens"),
    ("SUNBEAM_SHAKE_BUDGET", "shake_budget"),
    ("SUNBEAM_SHAKE_MIN_LINES", "shake_min_lines"),
    ("SUNBEAM_SHAKE_MIN_CHARS", "shake_min_chars"),
    ("SUNBEAM_SHAKE_KEEP_RECENT_TURNS", "shake_keep_recent_turns"),
    ("SUNBEAM_SHAKE_CONCURRENCY", "shake_concurrency"),
    ("SUNBEAM_TOOLS", "tools"),
    ("SUNBEAM_TIMEOUT_MS", "timeout_ms"),
    ("SUNBEAM_AUTO_RELOAD", "auto_reload"),
    ("SUNBEAM_REPLACE_MANUAL_COMPACT", "replace_manual_compact"),
    ("SUNBEAM_STATEFUL_SHAPING", "stateful_shaping"),
    ("SUNBEAM_SUBAGENT_SPOTLIGHT", "subagent_spotlight"),
    ("SUNBEAM_AUTO_SHAKE_PROACTIVE", "auto_shake_proactive"),
    ("SUNBEAM_AUTO_SHAKE_TOKENS", "auto_shake_tokens"),
    ("SUNBEAM_AUTO_COMPACT_PROACTIVE", "auto_compact_proactive"),
    ("SUNBEAM_AUTO_COMPACT_BELOW_PCT", "auto_compact_below_pct"),
    ("SUNBEAM_AUTO_COMPACT_WINDOW_TOKENS", "auto_compact_window_tokens"),
    ("SUNBEAM_AUTO_COMPACT_TOKENS", "auto_compact_tokens"),
    ("SUNBEAM_COPY_RESUME_CMD", "copy_resume_cmd"),
    ("SUNBEAM_DEBUG", "debug"),
]


_PLUGIN_PLACEHOLDER_RE = re.compile(r"^\$\{user_config\.[A-Za-z0-9_]+\}$")


def _is_unexpanded_placeholder(raw: str) -> bool:
    return bool(_PLUGIN_PLACEHOLDER_RE.fullmatch(raw.strip()))
def _config_path() -> Path:
    override = os.environ.get("SUNBEAM_CONFIG_PATH", "").strip()
    return Path(override) if override else CONFIG_FILE


def is_loopback_host(hostname: str | None) -> bool:
    if not hostname:
        return False
    h = hostname.strip().lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def validate_api_key(api_key: str) -> str:
    if not api_key:
        return ""
    if any(ord(c) <= 32 or ord(c) >= 127 for c in api_key):
        raise ValueError("Invalid API key. Set SUNBEAM_API_KEY to a valid bearer credential.")
    return api_key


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
    if parsed.netloc.startswith("[") and "%" in parsed.netloc:
        raise ValueError("Invalid Sunbeam URL. IPv6 zone IDs are not permitted.")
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
    if any(unquote(seg) in ("..", ".") for seg in parsed.path.split("/") if seg):
        raise ValueError("Invalid Sunbeam URL. Path must not contain dot segments.")
    path = parsed.path.rstrip("/")
    changed = True
    while changed:
        changed = False
        low = path.lower()
        for suffix in ("/v1/fold", "/v1/spotlight", "/v1"):
            if low.endswith(suffix):
                path = path[: -len(suffix)].rstrip("/")
                changed = True
                break
    return f"{parsed.scheme}://{parsed.netloc.lower()}{path}".rstrip("/")


def request_headers(root: str, api_key: str = "") -> dict[str, str]:
    """Allow bearer credentials only over HTTPS or to literal loopback/localhost."""
    headers = {"User-Agent": USER_AGENT}
    if not api_key:
        return headers
    parsed = urlsplit(root)
    if parsed.scheme != "https" and not is_loopback_host(parsed.hostname):
        raise ValueError("HTTPS is required for API keys except on loopback. Update SUNBEAM_URL.")
    validate_api_key(api_key)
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
    raise ValueError("Expected boolean (on/off/true/false).")


def parse_tools(raw: Any) -> list[str]:
    if isinstance(raw, list):
        items = [str(x).strip() for x in raw]
    else:
        s = str(raw).strip()
        if not s or s.lower() in ("none", "off", "-"):
            return []
        if s.lower() in ("all", "*"):
            return ["Read", "Bash", "Grep", "WebFetch", "MCP"]
        items = [p.strip() for p in re.split(r"[,|\s]+", s)]
    valid = {
        "read": "Read",
        "bash": "Bash",
        "grep": "Grep",
        "webfetch": "WebFetch",
        "mcp": "MCP",
    }
    out: list[str] = []
    for it in items:
        if not it:
            continue
        k = it.lower()
        if k not in valid:
            raise ValueError("Unsupported tool name (choose from Read, Bash, Grep, WebFetch, MCP).")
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
        return "" if s.lower() in ("none", "clear", "unset") else validate_api_key(s)
    if key in (
        "enabled",
        "compact_anchor",
        "shake_on_exit",
        "auto_reload",
        "replace_manual_compact",
        "stateful_shaping",
        "subagent_spotlight",
        "auto_shake_proactive",
        "auto_compact_proactive",
        "copy_resume_cmd",
        "debug",
    ):
        return parse_bool(raw)
    if key == "auto_compact_below_pct":
        if isinstance(raw, bool):
            raise ValueError("auto_compact_below_pct must be an integer between 0 and 60")
        s = str(raw).strip().rstrip("%")
        if not re.fullmatch(r"\d+", s):
            raise ValueError("auto_compact_below_pct must be an integer between 0 and 60")
        v = int(s)
        if v < 0 or v > 60:
            raise ValueError("auto_compact_below_pct must be between 0 and 60")
        return v
    if key == "effort":
        v = str(raw).strip().lower()
        if v == "medium":
            v = "med"
        if v not in ("low", "med", "high"):
            raise ValueError("effort must be one of: low, med, high")
        return v
    if key in ("budget", "high_context_budget", "compact_budget", "shake_budget"):
        v = _finite_float(raw, key)
        if 1.0 < v <= 95.0:
            v = v / 100.0
        if not (0.05 <= v <= 0.95):
            raise ValueError(f"{key} must be between 0.05 and 0.95 (or 5..95%)")
        return round(v, 3)
    if key in ("min_lines", "high_context_min_lines", "shake_min_lines"):
        v = int(_finite_float(raw, key))
        if v < 20 or v > 100000:
            raise ValueError(f"{key} must be between 20 and 100000")
        return v
    if key == "shake_min_chars":
        v = int(_finite_float(raw, key))
        if v < 500 or v > 500000:
            raise ValueError("shake_min_chars must be between 500 and 500000")
        return v
    if key in ("shake_keep_recent_turns", "compact_keep_recent_turns"):
        v = int(_finite_float(raw, key))
        if v < 0 or v > 50:
            raise ValueError(f"{key} must be between 0 and 50")
        return v
    if key == "shake_concurrency":
        v = int(_finite_float(raw, key))
        if v < 1 or v > 8:
            raise ValueError("shake_concurrency must be between 1 and 8")
        return v
    if key in (
        "min_context_tokens",
        "high_context_tokens",
        "shake_min_context_tokens",
        "auto_shake_tokens",
        "auto_compact_window_tokens",
        "auto_compact_tokens",
    ):
        if isinstance(raw, bool):
            raise ValueError(f"{key} must be a non-negative integer")
        s = str(raw).strip().lower()
        if s.endswith("m"):
            v = int(_finite_float(s[:-1], key) * 1_000_000)
        elif s.endswith("k"):
            v = int(_finite_float(s[:-1], key) * 1000)
        else:
            v = int(_finite_float(s, key))
        if v < 0 or v > 4_000_000:
            raise ValueError(f"{key} must be between 0 and 4000000")
        if key in ("auto_shake_tokens", "auto_compact_window_tokens", "auto_compact_tokens") and 0 < v < 32_000:
            raise ValueError(f"{key} must be 0 (auto) or between 32000 and 4000000")
        return v
    if key == "compact_max_chars":
        if isinstance(raw, bool):
            raise ValueError("compact_max_chars must be an integer between 1000 and 1000000")
        s = str(raw).strip().lower()
        if s.endswith("m"):
            v = int(_finite_float(s[:-1], key) * 1_000_000)
        elif s.endswith("k"):
            v = int(_finite_float(s[:-1], key) * 1000)
        else:
            v = int(_finite_float(s, key))
        if v < 1000 or v > 1_000_000:
            raise ValueError("compact_max_chars must be between 1000 and 1000000")
        return v
    if key == "timeout_ms":
        v = int(_finite_float(raw, key))
        if v < 1000 or v > 120000:
            raise ValueError("timeout_ms must be between 1000 and 120000")
        return v
    if key == "tools":
        return parse_tools(raw)
    raise ValueError(f"Unknown setting: {key}")


def _read_config_file_secure(p: Path) -> str | None:
    """Reads config file with `O_NOFOLLOW` + regular-file & owner checks."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(p), flags)
    except FileNotFoundError:
        return None
    except OSError:
        raise ValueError("Config file is not a readable regular file.")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("Config file is not a regular file.")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise ValueError("Config file is not owned by the current user.")
        if st.st_size > 256 * 1024:
            raise ValueError("Config file exceeds size limit.")
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            fd = -1
            return f.read()
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def load_saved_config() -> dict[str, Any]:
    p = _config_path()
    cfg = dict(DEFAULTS)
    try:
        raw_text = _read_config_file_secure(p)
    except ValueError:
        # Fail closed on unreadable/symlinked config: never route to a fallback host or leak saved key.
        cfg["url"] = ""
        cfg["api_key"] = ""
        cfg["preset"] = detect_preset(cfg)
        return cfg

    if raw_text is not None:
        try:
            raw = json.loads(raw_text)
        except Exception:
            # Corrupt JSON must not silently route documents to default loopback.
            cfg["url"] = ""
            cfg["api_key"] = ""
            cfg["preset"] = detect_preset(cfg)
            return cfg
        if isinstance(raw, dict):
            for k, v in raw.items():
                if k == "preset":
                    continue
                if k in cfg:
                    try:
                        cfg[k] = coerce_value(k, v)
                    except (ValueError, TypeError):
                        if k == "url":
                            cfg[k] = ""
                            cfg["api_key"] = ""
        else:
            cfg["url"] = ""
            cfg["api_key"] = ""
    if not cfg.get("url"):
        cfg["api_key"] = ""
    cfg["preset"] = detect_preset(cfg)
    return cfg


def save_config(cfg: dict[str, Any]) -> Path:
    p = _config_path()
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = os.lstat(p.parent)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ValueError("Config directory must be a real non-symlink directory.")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise ValueError("Config directory is not owned by the current user.")
    if (st.st_mode & 0o077) != 0:
        os.chmod(p.parent, 0o700)
        st = os.lstat(p.parent)
        if (st.st_mode & 0o077) != 0:
            raise ValueError("Could not enforce 0700 permissions on config directory.")
    fd, tmp_name = tempfile.mkstemp(dir=str(p.parent), prefix=".cfg-", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            json.dump(cfg, f, indent=2)
            f.write("\n")
        os.replace(tmp, p)
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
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
        raise ValueError(f"Unknown preset. Choose from: {', '.join(PRESETS)}")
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
        raise ValueError(f"Unknown setting. Valid keys: {valid_keys}")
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
    config key overridden by an environment variable or Claude Code `/plugin`
    `userConfig` option (`CLAUDE_PLUGIN_OPTION_*`) to its source name.

    Priority (highest to lowest):
      1. `SUNBEAM_*` environment variables
      2. Claude Code native `/plugin` `userConfig` (`CLAUDE_PLUGIN_OPTION_*`)
      3. Persistent `~/.config/sunbeam-claude-plugin/config.json`
      4. Flagship `balanced` defaults
    """
    cfg = load_saved_config()
    overrides: dict[str, str] = {}

    # 2. Apply native Claude Code `/plugin` userConfig options if explicitly populated
    raw_opt_preset = (os.environ.get("CLAUDE_PLUGIN_OPTION_PRESET") or "").strip().lower()
    if raw_opt_preset and raw_opt_preset in PRESETS and not _is_unexpanded_placeholder(raw_opt_preset):
        for pk, pv in PRESETS[raw_opt_preset].items():
            if pk != "description":
                cfg[pk] = list(pv) if isinstance(pv, list) else pv
                overrides[pk] = "plugin:preset"
        overrides["preset"] = "plugin:preset"

    for opt_name, key in PLUGIN_OPTION_MAP:
        raw = os.environ.get(opt_name)
        if raw is None or not raw.strip() or _is_unexpanded_placeholder(raw):
            continue
        try:
            value = coerce_value(key, raw)
        except ValueError:
            if key != "url":
                continue
            value = ""
        if key == "url" and value != cfg["url"]:
            cfg["api_key"] = ""
        cfg[key] = value
        overrides[key] = f"plugin:{key}"

    # 1. Apply explicit SUNBEAM_* environment variables (highest priority)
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
