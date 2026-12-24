#!/usr/bin/env python3
"""
Sunbeam Instant Reload Engine (pure Python 3 stdlib, zero shell wrapper required in modern terminals).

Priority order for switching into a freshly compacted, shaken, or restored fork:
  1. Zero-wrapper, zero-restart in-place `/resume <uuid>` (~0.5–0.8s, same Claude PID):
       - Herdr (`hc`) via `$HC_TERMINAL_ID`
       - tmux via `$TMUX` + `$TMUX_PANE`
       - Kitty via `$KITTY_WINDOW_ID` + `kitten @ send-text`
       - WezTerm via `$WEZTERM_PANE` + `wezterm cli send-text`
  2. Opt-in shell wrapper (`$SUNBEAM_RELOAD_SENTINEL` via `/sunbeam:reload install`):
       - Clean `SIGTERM` (`~0.34s` exit with full terminal teardown) -> relaunches
         `claude <preserved-flags> --resume <uuid>` in the exact same terminal tab.
  3. Zero-setup clipboard fallback:
       - Copies `/resume <uuid>` via `pbcopy` / `wl-copy` / `xclip` so switching in-place
         is just Paste + Enter (zero restart).
"""
from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from sunbeam_client import (  # noqa: E402
    LOCK_DIR,
    STATE_DIR,
    cwd_hash,
    ensure_secure_dir,
    read_secure,
    session_hash,
    strip_control,
    write_secure,
)
from sunbeam_config import CONFIG_DIR  # noqa: E402

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_HC_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./:-]{0,63}$")
_TMUX_PANE_RE = re.compile(r"^%[0-9]{1,8}$")
_KITTY_ID_RE = re.compile(r"^[0-9]{1,8}$")
_WEZ_ID_RE = re.compile(r"^[0-9]{1,8}$")
_MODEL_1M_RE = re.compile(r"(?:\[1m\]|(?:^|[^a-z0-9])1m(?:[^a-z0-9]|$))")

SHELL_RELOAD_SCRIPT = CONFIG_DIR / "shell_reload.sh"
_RC_MARKER = "# sunbeam-claude-reload"
_SENTINEL_TTL_SECS = 30.0
_HANDOFF_TTL_SECS = 45.0
_CTX_CACHE_TTL_SECS = 86400.0
_MAX_RC_BYTES = 2 * 1024 * 1024

# Claude CLI flags that consume a following value argument
_VALUE_FLAGS = frozenset({
    "-d",
    "--debug",
    "-n",
    "--name",
    "-w",
    "--worktree",
    "--add-dir",
    "--agent",
    "--agents",
    "--allowedTools",
    "--allowed-tools",
    "--append-system-prompt",
    "--append-system-prompt-file",
    "--autocompact",
    "--betas",
    "--cloud",
    "--debug-file",
    "--disallowedTools",
    "--disallowed-tools",
    "--effort",
    "--fallback-model",
    "--file",
    "--input-format",
    "--json-schema",
    "--max-budget-usd",
    "--max-turns",
    "--mcp-config",
    "--model",
    "--output-format",
    "--permission-mode",
    "--permission-prompt-tool",
    "--plugin-dir",
    "--setting-sources",
    "--settings",
    "--system-prompt",
    "--system-prompt-file",
    "--teammate-mode",
    "--tools",
})

# Known boolean Claude CLI flags (never consume a following argument)
_BOOL_FLAGS = frozenset({
    "--allow-account-switch",
    "--allow-dangerously-skip-permissions",
    "--ax-screen-reader",
    "--bare",
    "--brief",
    "--chrome",
    "--dangerously-skip-permissions",
    "--ide",
    "--include-partial-messages",
    "--no-chrome",
    "--no-session-persistence",
    "--replay-user-messages",
    "--strict-mcp-config",
    "--verbose",
})

# Session-selection flags to strip when resuming into a new fork UUID
_STRIP_VALUE_FLAGS = frozenset({
    "-r",
    "--resume",
    "--resume-session-at",
    "--session-id",
    "--from-pr",
})
_STRIP_BOOL_FLAGS = frozenset({
    "-c",
    "--continue",
    "--fork-session",
})


def is_valid_uuid(s: str) -> bool:
    return bool(_UUID_RE.fullmatch((s or "").strip()))


def _validate_sentinel_path(raw: str) -> Path | None:
    """Ensures `$SUNBEAM_RELOAD_SENTINEL` points strictly to a direct non-symlink file inside `STATE_DIR`."""
    val = (raw or "").strip()
    if not val or "\x00" in val:
        return None
    if not ensure_secure_dir(STATE_DIR):
        return None
    try:
        state_root = STATE_DIR.resolve()
        candidate = Path(val)
        if not candidate.is_absolute():
            return None
        pst = os.lstat(candidate.parent)
        if stat.S_ISLNK(pst.st_mode) or not stat.S_ISDIR(pst.st_mode):
            return None
        if candidate.parent.resolve() != state_root:
            return None
        name = candidate.name
        if not re.fullmatch(r"reload_[0-9A-Za-z_.-]{1,64}\.json", name):
            return None
        target = state_root / name
        try:
            st = os.lstat(target)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                return None
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                return None
        except FileNotFoundError:
            pass
        return target
    except OSError:
        return None


def detect_reload_backend(*, allow_shell_wrapper: bool = True) -> dict[str, Any]:
    """
    Auto-detects the highest-priority reload backend available in the current environment.
    Prefers zero-wrapper, zero-restart native terminal control (`hc`, `tmux`, `kitty`, `wezterm`).
    """
    hc_id = os.environ.get("HC_TERMINAL_ID", "").strip()
    if hc_id and _HC_ID_RE.fullmatch(hc_id) and shutil.which("hc"):
        return {
            "kind": "hc",
            "in_place": True,
            "target": hc_id,
            "label": f"Herdr (hc:{hc_id}) in-place",
        }

    tmux_env = os.environ.get("TMUX", "").strip()
    tmux_pane = os.environ.get("TMUX_PANE", "").strip()
    if tmux_env and tmux_pane and _TMUX_PANE_RE.fullmatch(tmux_pane) and shutil.which("tmux"):
        return {
            "kind": "tmux",
            "in_place": True,
            "target": tmux_pane,
            "label": f"tmux ({tmux_pane}) in-place",
        }

    kitty_id = os.environ.get("KITTY_WINDOW_ID", "").strip()
    kitty_listen = os.environ.get("KITTY_LISTEN_ON", "").strip()
    if kitty_id and kitty_listen and _KITTY_ID_RE.fullmatch(kitty_id) and shutil.which("kitten"):
        return {
            "kind": "kitty",
            "in_place": True,
            "target": kitty_id,
            "label": f"Kitty (win:{kitty_id}) in-place",
        }

    wez_pane = os.environ.get("WEZTERM_PANE", "").strip()
    if wez_pane and _WEZ_ID_RE.fullmatch(wez_pane) and shutil.which("wezterm"):
        return {
            "kind": "wezterm",
            "in_place": True,
            "target": wez_pane,
            "label": f"WezTerm (pane:{wez_pane}) in-place",
        }

    if allow_shell_wrapper:
        sentinel = _validate_sentinel_path(os.environ.get("SUNBEAM_RELOAD_SENTINEL", ""))
        if sentinel is not None:
            return {
                "kind": "shell_wrapper",
                "in_place": False,
                "target": str(sentinel),
                "label": "shell wrapper (clean SIGTERM)",
            }

    return {
        "kind": "none",
        "in_place": False,
        "target": "",
        "label": "clipboard / manual",
    }


def _ps_process_info(pid: int) -> dict[str, Any] | None:
    """Returns `{ppid, pgid, tpgid, tty, lstart, comm}` for `pid` using `LC_ALL=C`, or `None`."""
    if pid <= 1:
        return None
    try:
        env = dict(os.environ, LC_ALL="C")
        r = subprocess.run(
            ["ps", "-o", "ppid=,pgid=,tpgid=,tty=,lstart=,comm=", "-p", str(pid)],
            capture_output=True,
            text=True,
            env=env,
            timeout=1.0,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return None
        line = r.stdout.strip()
        # ppid, pgid, tpgid, tty, then 5 lstart tokens, then comm
        parts = line.split(None, 9)
        if len(parts) < 10:
            return None
        return {
            "ppid": int(parts[0]),
            "pgid": int(parts[1]),
            "tpgid": int(parts[2]),
            "tty": parts[3].strip(),
            "lstart": " ".join(parts[4:9]),
            "comm": os.path.basename(parts[9].strip()).lstrip("-").lower(),
        }
    except Exception:
        return None


def _is_non_interactive_claude_pid(pid: int) -> bool:
    """Returns True if `pid` was launched with `-p`/`--print` (headless non-interactive mode)."""
    try:
        r = subprocess.run(
            ["ps", "-o", "args=", "-p", str(pid)],
            capture_output=True,
            text=True,
            env=dict(os.environ, LC_ALL="C"),
            timeout=1.0,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return False
        toks = r.stdout.strip().split()
        for t in toks[1:]:
            if t == "--":
                break
            if t in ("-p", "--print"):
                return True
        return False
    except Exception:
        return False


def find_claude_process() -> tuple[int, str]:
    """Walks ancestor PIDs to locate the live interactive Claude Code process `(pid, lstart)`."""
    pid = os.getppid()
    seen: set[int] = set()
    for _ in range(10):
        if pid <= 1 or pid in seen:
            return 0, ""
        seen.add(pid)
        info = _ps_process_info(pid)
        if info is None:
            return 0, ""
        comm = info["comm"]
        if "claude" in comm or comm == "node":
            if _is_non_interactive_claude_pid(pid):
                return 0, ""
            return pid, info["lstart"]
        pid = info["ppid"]
    return 0, ""


def mark_reload_handoff(session_id: str) -> None:
    """Marks `session_id` as handing off so `SessionEnd` skips redundant exit-shake."""
    if not session_id:
        return
    write_secure(
        STATE_DIR / f"reload_handoff_{session_hash(session_id)}.json",
        json.dumps({"ts": time.time(), "session_id": session_id}),
    )


def is_reload_handoff_active(session_id: str) -> bool:
    """Returns True if `session_id` was just handed off via Sunbeam reload."""
    if not session_id:
        return False
    p = STATE_DIR / f"reload_handoff_{session_hash(session_id)}.json"
    raw = read_secure(p, max_bytes=4096, max_age_s=_HANDOFF_TTL_SECS)
    if not raw:
        return False
    try:
        p.unlink(missing_ok=True)
    except OSError:
        pass
    return True


def save_context_window_hint(cwd: str, context_window_size: int, *, session_id: str = "") -> None:
    """Caches the live `context_window_size` reported by Claude Code's statusLine payload (per-session + cwd fallback)."""
    if context_window_size < 32_000 or context_window_size > 4_000_000:
        return
    targets: list[Path] = []
    if session_id:
        targets.append(STATE_DIR / f"ctx_window_sid_{session_hash(session_id)}.json")
    if cwd:
        targets.append(STATE_DIR / f"ctx_window_{cwd_hash(cwd)}.json")
    for p in targets:
        prev = read_secure(p, max_bytes=1024)
        if prev:
            try:
                obj = json.loads(prev)
                if isinstance(obj, dict) and int(obj.get("context_window_size") or 0) == int(context_window_size):
                    if (time.time() - float(obj.get("ts") or 0)) < 3600:
                        continue
            except Exception:
                pass
        write_secure(
            p,
            json.dumps({"context_window_size": int(context_window_size), "ts": round(time.time(), 1)}),
        )


def load_context_window_hint(cwd: str = "", *, session_id: str = "") -> int:
    paths: list[Path] = []
    if session_id:
        paths.append(STATE_DIR / f"ctx_window_sid_{session_hash(session_id)}.json")
    if cwd:
        paths.append(STATE_DIR / f"ctx_window_{cwd_hash(cwd)}.json")
    for p in paths:
        raw = read_secure(p, max_bytes=1024, max_age_s=_CTX_CACHE_TTL_SECS)
        if not raw:
            continue
        try:
            obj = json.loads(raw)
            val = int(obj.get("context_window_size") or 0)
            if 32_000 <= val <= 4_000_000:
                return val
        except Exception:
            continue
    return 0


def _infer_context_window_from_transcript(transcript_path: str) -> int:
    """Fast `O_NOFOLLOW` tail-scan of `transcript_path` for the latest model name (`[1m]` -> 1M, else 200k)."""
    if not transcript_path:
        return 0
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    try:
        fd = os.open(transcript_path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return 0
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return 0
        start = max(0, st.st_size - 65536)
        os.lseek(fd, start, os.SEEK_SET)
        chunk = os.read(fd, 65536).decode("utf-8", errors="ignore")
    except OSError:
        return 0
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    for ln in reversed(chunk.splitlines()):
        if '"model"' not in ln:
            continue
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        if not isinstance(obj, dict) or obj.get("isSidechain"):
            continue
        msg = obj.get("message")
        model = str((msg.get("model") if isinstance(msg, dict) else obj.get("model")) or "").lower()
        if not model:
            continue
        if _MODEL_1M_RE.search(model):
            return 1_000_000
        return 200_000
    return 0


def compute_auto_compact_threshold(
    cfg: dict[str, Any],
    *,
    cwd: str = "",
    transcript_path: str = "",
    session_id: str = "",
) -> dict[str, Any]:
    """
    Computes the proactive auto-compact token threshold (default: 20% below Claude Code's
    autocompact window). User can override via `auto_compact_below_pct`,
    `auto_compact_window_tokens`, or `auto_compact_tokens` at any time.
    """
    below_pct = max(0, min(60, int(cfg.get("auto_compact_below_pct", 20))))
    explicit_trigger = max(0, int(cfg.get("auto_compact_tokens", 0)))
    explicit_window = max(0, int(cfg.get("auto_compact_window_tokens", 0)))

    # Prefer per-session live hint -> current transcript model -> cwd fallback -> 200k default
    sid_hint = load_context_window_hint(session_id=session_id) if session_id else 0
    tr_hint = _infer_context_window_from_transcript(transcript_path) if not sid_hint else 0
    cwd_hint = load_context_window_hint(cwd=cwd) if (not sid_hint and not tr_hint and cwd) else 0
    ctx_window = sid_hint or tr_hint or cwd_hint or 200_000

    env_pct_raw = os.environ.get("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", "").strip()
    env_pct = 0
    if env_pct_raw:
        try:
            fv = float(env_pct_raw)
            if math.isfinite(fv):
                v = int(fv)
                if 10 <= v <= 100:
                    env_pct = v
        except (ValueError, OverflowError):
            pass

    if explicit_window > 0:
        autocompact_window = explicit_window
        window_source = "config:auto_compact_window_tokens"
    elif env_pct > 0:
        autocompact_window = min(ctx_window, max(16_000, int(ctx_window * (env_pct / 100.0))))
        window_source = f"env:CLAUDE_AUTOCOMPACT_PCT_OVERRIDE={env_pct}%"
    elif ctx_window <= 250_000:
        autocompact_window = min(ctx_window, max(int(ctx_window * 0.75), ctx_window - 33_000))
        window_source = f"auto:{ctx_window // 1000}k-33k"
    else:
        autocompact_window = int(ctx_window * 0.835)
        window_source = f"auto:83.5%x{ctx_window // 1000}k"

    if explicit_trigger > 0:
        trigger_tokens = explicit_trigger
        trigger_source = "config:auto_compact_tokens"
    else:
        raw_trigger = int(autocompact_window * (1.0 - (below_pct / 100.0)))
        trigger_tokens = min(autocompact_window, max(min(32_000, autocompact_window), raw_trigger))
        trigger_source = "at autocompact window" if below_pct == 0 else f"{below_pct}% below autocompact"

    return {
        "enabled": bool(cfg.get("auto_compact_proactive", True)),
        "trigger_tokens": trigger_tokens,
        "autocompact_window": autocompact_window,
        "context_window": ctx_window,
        "below_pct": below_pct,
        "window_source": window_source,
        "trigger_source": trigger_source,
    }


def copy_to_clipboard(text: str) -> bool:
    """Copies `text` to the system clipboard silently (macOS pbcopy, Linux wl-copy/xclip)."""
    if not text:
        return False
    candidates: list[list[str]] = []
    if sys.platform == "darwin":
        pb = shutil.which("pbcopy")
        if pb:
            candidates.append([pb])
    if os.environ.get("WAYLAND_DISPLAY"):
        wl = shutil.which("wl-copy")
        if wl:
            candidates.append([wl])
    if os.environ.get("DISPLAY"):
        xc = shutil.which("xclip")
        if xc:
            candidates.append([xc, "-selection", "clipboard"])
        xs = shutil.which("xsel")
        if xs:
            candidates.append([xs, "--clipboard", "--input"])

    for cmd in candidates:
        try:
            r = subprocess.run(
                cmd,
                input=text.encode("utf-8"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1.5,
                check=False,
            )
            if r.returncode == 0:
                return True
        except Exception:
            continue
    return False


def schedule_reload(
    new_session_id: str,
    *,
    old_session_id: str = "",
    summary: str = "",
    allow_shell_wrapper: bool = True,
    copy_fallback: bool = True,
) -> dict[str, Any]:
    """
    Schedules an instant reload into `new_session_id` using the best available backend.
    Never blocks the calling hook; detached dispatcher waits for hook exit before acting.
    """
    sid = (new_session_id or "").strip()
    if not is_valid_uuid(sid):
        return {"scheduled": False, "backend": "none", "in_place": False, "copied": False, "error": "Invalid session UUID."}

    backend = detect_reload_backend(allow_shell_wrapper=allow_shell_wrapper)
    kind = backend["kind"]
    target = backend["target"]

    if kind == "none":
        copied = copy_to_clipboard(f"/resume {sid}") if copy_fallback else False
        return {
            "scheduled": False,
            "backend": "none",
            "in_place": False,
            "copied": copied,
            "label": backend["label"],
        }

    claude_pid, claude_lstart = find_claude_process()
    if claude_pid <= 1 or not claude_lstart:
        copied = copy_to_clipboard(f"/resume {sid}") if copy_fallback else False
        return {
            "scheduled": False,
            "backend": "none",
            "in_place": False,
            "copied": copied,
            "label": "clipboard / manual (no live Claude ancestor)",
        }

    clean_summary = strip_control(summary).replace("\n", " ").strip()[:240]
    sentinel_path: Path | None = None

    if kind == "shell_wrapper":
        sentinel_path = _validate_sentinel_path(target)
        if sentinel_path is None:
            copied = copy_to_clipboard(f"/resume {sid}") if copy_fallback else False
            return {"scheduled": False, "backend": "none", "in_place": False, "copied": copied, "label": "invalid sentinel"}
        payload = {
            "new_session_id": sid,
            "old_session_id": old_session_id if is_valid_uuid(old_session_id) else "",
            "claude_pid": claude_pid,
            "created_at": round(time.time(), 2),
            "summary": clean_summary,
        }
        if not write_secure(sentinel_path, json.dumps(payload)):
            copied = copy_to_clipboard(f"/resume {sid}") if copy_fallback else False
            return {"scheduled": False, "backend": "none", "in_place": False, "copied": copied, "label": "sentinel write failed"}

    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "dispatch",
        "--backend", kind,
        "--target", target,
        "--session-id", sid,
        "--wait-hook-pid", str(os.getpid()),
        "--claude-pid", str(claude_pid),
        "--claude-lstart", claude_lstart,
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
    except OSError:
        if sentinel_path is not None:
            try:
                sentinel_path.unlink(missing_ok=True)
            except OSError:
                pass
        copied = copy_to_clipboard(f"/resume {sid}") if copy_fallback else False
        return {"scheduled": False, "backend": "none", "in_place": False, "copied": copied, "label": "dispatch failed"}

    if old_session_id:
        mark_reload_handoff(old_session_id)

    return {
        "scheduled": True,
        "backend": kind,
        "in_place": bool(backend["in_place"]),
        "copied": False,
        "label": backend["label"],
    }


def _pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _verify_claude_identity(pid: int, expected_lstart: str, *, require_foreground: bool = False) -> dict[str, Any] | None:
    """Verifies `pid` is still the exact same Claude process (and optionally owns its TTY foreground)."""
    if not expected_lstart:
        return None
    info = _ps_process_info(pid)
    if info is None:
        return None
    comm = info["comm"]
    if "claude" not in comm and comm != "node":
        return None
    if info["lstart"] != expected_lstart:
        return None
    if require_foreground:
        tty = info["tty"]
        if not tty or tty in ("?", "??"):
            return None
        if info["tpgid"] > 0 and info["pgid"] > 0 and info["tpgid"] != info["pgid"]:
            return None
    return info


def _tmux_pane_matches_claude(tmux_bin: str, pane: str, claude_tty: str) -> bool:
    """Verifies the tmux pane is NOT in copy-mode and its TTY matches the live Claude process TTY."""
    try:
        r = subprocess.run(
            [tmux_bin, "display-message", "-p", "-t", pane, "#{pane_in_mode}\t#{pane_tty}"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return False
        parts = r.stdout.strip().split("\t", 1)
        if len(parts) < 2:
            return False
        in_mode, pane_tty = parts[0].strip(), parts[1].strip()
        if in_mode != "0":
            return False
        # Compare basename (`ttys004` vs `/dev/ttys004`)
        p_base = pane_tty.removeprefix("/dev/")
        c_base = claude_tty.removeprefix("/dev/")
        return bool(p_base and c_base and p_base == c_base)
    except Exception:
        return False


def _unlink_sentinel_safe(target: str) -> None:
    sp = _validate_sentinel_path(target)
    if sp is not None:
        try:
            sp.unlink(missing_ok=True)
        except OSError:
            pass


def _record_reload_result(
    *,
    ok: bool,
    backend: str,
    target: str,
    session_id: str,
    stage: str = "",
    returncode: int = 0,
    stderr: str = "",
) -> None:
    """Persists the latest reload outcome for diagnostics without ever failing dispatch."""
    try:
        payload = {
            "ts": round(time.time(), 2),
            "ok": bool(ok),
            "backend": backend,
            "target": target,
            "session_id": session_id,
            "stage": stage,
            "returncode": int(returncode),
            "stderr": strip_control(stderr).strip()[:240],
        }
        write_secure(STATE_DIR / "last_reload.json", json.dumps(payload))
    except Exception:
        pass


def _hc_resume_keys(sid: str) -> list[str]:
    """Builds unwrapped `hc keys` token sequence for `/resume <uuid>` (never bracketed-pasted or `<hc>`-wrapped)."""
    cmd = f"/resume {sid.strip().lower()}"
    return ["space" if ch == " " else ch for ch in cmd]


def _wait_hc_ready(hc_bin: str, target: str, claude_pid: int, *, timeout_s: float = 3.5) -> tuple[bool, str]:
    """Polls `hc get --json <target>` until the Herdr terminal is live, idle, and foregrounded on `claude_pid`."""
    deadline = time.monotonic() + max(0.5, timeout_s)
    last_state = ""
    while time.monotonic() < deadline:
        try:
            r = subprocess.run(
                [hc_bin, "get", "--json", target],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if r.returncode != 0 or not r.stdout.strip():
                time.sleep(0.12)
                continue
            obj = json.loads(r.stdout)
            if not isinstance(obj, dict):
                time.sleep(0.12)
                continue
            if obj.get("state") and obj.get("state") != "live":
                return False, f"terminal state={obj.get('state')}"
            fg = obj.get("foreground")
            if isinstance(fg, dict):
                fg_pid = int(fg.get("pid") or 0)
                if fg_pid > 1 and claude_pid > 1 and fg_pid != claude_pid:
                    return False, f"foreground pid mismatch ({fg_pid} != {claude_pid})"
            st = obj.get("status")
            st_name = str(st.get("state") or "").lower() if isinstance(st, dict) else ""
            last_state = st_name
            if st_name in ("idle", "done", ""):
                return True, st_name or "live"
        except Exception as exc:
            last_state = str(exc)
        time.sleep(0.12)
    return True, f"timeout({last_state})"


def _run_dispatch(args: argparse.Namespace) -> int:
    sid = (args.session_id or "").strip().lower()
    if not is_valid_uuid(sid):
        return 1
    backend = str(args.backend or "").strip()
    target = str(args.target or "").strip()
    wait_hook_pid = int(args.wait_hook_pid or 0)
    claude_pid = int(args.claude_pid or 0)
    claude_lstart = str(args.claude_lstart or "").strip()

    # Wait until the calling hook process itself has exited so Claude finishes reading hook stdout
    if wait_hook_pid > 1:
        deadline = time.monotonic() + 4.0
        while _pid_alive(wait_hook_pid) and time.monotonic() < deadline:
            time.sleep(0.05)

    # Brief settle window for Claude Code's TUI to return to the idle prompt
    time.sleep(0.35)

    # Verify the exact same Claude process is STILL alive (and foreground for keystroke backends!)
    require_fg = backend in ("hc", "tmux", "kitty", "wezterm")
    info = _verify_claude_identity(claude_pid, claude_lstart, require_foreground=require_fg)
    if info is None:
        if backend == "shell_wrapper":
            _unlink_sentinel_safe(target)
        elif require_fg:
            copy_to_clipboard(f"/resume {sid}")
        _record_reload_result(
            ok=False,
            backend=backend,
            target=target,
            session_id=sid,
            stage="identity_check",
            returncode=0,
            stderr="Claude process exited or lost foreground before dispatch",
        )
        return 0

    resume_cmd = f"/resume {sid}"
    try:
        if backend == "hc" and _HC_ID_RE.fullmatch(target):
            hc_bin = shutil.which("hc")
            if not hc_bin:
                copy_to_clipboard(resume_cmd)
                _record_reload_result(ok=False, backend=backend, target=target, session_id=sid, stage="which", returncode=1, stderr="hc not found")
                return 1
            ready, reason = _wait_hc_ready(hc_bin, target, claude_pid, timeout_s=3.5)
            if not ready:
                copy_to_clipboard(resume_cmd)
                _record_reload_result(ok=False, backend=backend, target=target, session_id=sid, stage="hc_ready", returncode=0, stderr=reason)
                return 0
            if not _verify_claude_identity(claude_pid, claude_lstart, require_foreground=True):
                copy_to_clipboard(resume_cmd)
                _record_reload_result(ok=False, backend=backend, target=target, session_id=sid, stage="identity_pre_keys", returncode=0)
                return 0
            # IMPORTANT: Never use `hc send` for slash commands — `hc send` bracketed-pastes AND wraps
            # in `<hc from="...">...</hc>` when invoked from a Herdr terminal, causing Claude Code to
            # send `/resume <uuid>` to the LLM as plain text. `hc keys` sends raw unwrapped keystrokes.
            keys = _hc_resume_keys(sid)
            r1 = subprocess.run(
                [hc_bin, "keys", target, *keys],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=12.0,
                check=False,
            )
            if r1.returncode != 0:
                copy_to_clipboard(resume_cmd)
                _record_reload_result(
                    ok=False,
                    backend=backend,
                    target=target,
                    session_id=sid,
                    stage="hc_keys_text",
                    returncode=r1.returncode,
                    stderr=r1.stderr or r1.stdout,
                )
                return 1
            time.sleep(0.08)
            if not _verify_claude_identity(claude_pid, claude_lstart, require_foreground=True):
                copy_to_clipboard(resume_cmd)
                _record_reload_result(ok=False, backend=backend, target=target, session_id=sid, stage="identity_pre_enter", returncode=0)
                return 0
            r2 = subprocess.run(
                [hc_bin, "keys", target, "enter"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=12.0,
                check=False,
            )
            if r2.returncode != 0:
                copy_to_clipboard(resume_cmd)
                _record_reload_result(
                    ok=False,
                    backend=backend,
                    target=target,
                    session_id=sid,
                    stage="hc_keys_enter",
                    returncode=r2.returncode,
                    stderr=r2.stderr or r2.stdout,
                )
                return 1
            _record_reload_result(ok=True, backend=backend, target=target, session_id=sid, stage="hc_keys_ok", returncode=0)
            return 0

        if backend == "tmux" and _TMUX_PANE_RE.fullmatch(target):
            tmux_bin = shutil.which("tmux")
            if not tmux_bin:
                copy_to_clipboard(resume_cmd)
                _record_reload_result(ok=False, backend=backend, target=target, session_id=sid, stage="which", returncode=1)
                return 1
            if not _tmux_pane_matches_claude(tmux_bin, target, info["tty"]):
                copy_to_clipboard(resume_cmd)
                _record_reload_result(ok=False, backend=backend, target=target, session_id=sid, stage="tmux_pane_check", returncode=0)
                return 0
            r1 = subprocess.run(
                [tmux_bin, "send-keys", "-t", target, "-l", resume_cmd],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            if r1.returncode != 0:
                copy_to_clipboard(resume_cmd)
                _record_reload_result(ok=False, backend=backend, target=target, session_id=sid, stage="tmux_text", returncode=r1.returncode, stderr=r1.stderr)
                return 1
            time.sleep(0.08)
            if _verify_claude_identity(claude_pid, claude_lstart, require_foreground=True):
                r2 = subprocess.run(
                    [tmux_bin, "send-keys", "-t", target, "Enter"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    check=False,
                )
                if r2.returncode != 0:
                    copy_to_clipboard(resume_cmd)
                    _record_reload_result(ok=False, backend=backend, target=target, session_id=sid, stage="tmux_enter", returncode=r2.returncode, stderr=r2.stderr)
                    return 1
            _record_reload_result(ok=True, backend=backend, target=target, session_id=sid, stage="tmux_ok", returncode=0)
            return 0

        if backend == "kitty" and _KITTY_ID_RE.fullmatch(target):
            kitten_bin = shutil.which("kitten")
            if not kitten_bin:
                copy_to_clipboard(resume_cmd)
                _record_reload_result(ok=False, backend=backend, target=target, session_id=sid, stage="which", returncode=1)
                return 1
            r1 = subprocess.run(
                [kitten_bin, "@", "send-text", "--match", f"id:{target}", resume_cmd],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            if r1.returncode != 0:
                copy_to_clipboard(resume_cmd)
                _record_reload_result(ok=False, backend=backend, target=target, session_id=sid, stage="kitty_text", returncode=r1.returncode, stderr=r1.stderr)
                return 1
            time.sleep(0.08)
            if _verify_claude_identity(claude_pid, claude_lstart, require_foreground=True):
                r2 = subprocess.run(
                    [kitten_bin, "@", "send-text", "--match", f"id:{target}", "\r"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    check=False,
                )
                if r2.returncode != 0:
                    copy_to_clipboard(resume_cmd)
                    _record_reload_result(ok=False, backend=backend, target=target, session_id=sid, stage="kitty_enter", returncode=r2.returncode, stderr=r2.stderr)
                    return 1
            _record_reload_result(ok=True, backend=backend, target=target, session_id=sid, stage="kitty_ok", returncode=0)
            return 0

        if backend == "wezterm" and _WEZ_ID_RE.fullmatch(target):
            wez_bin = shutil.which("wezterm")
            if not wez_bin:
                copy_to_clipboard(resume_cmd)
                _record_reload_result(ok=False, backend=backend, target=target, session_id=sid, stage="which", returncode=1)
                return 1
            r1 = subprocess.run(
                [wez_bin, "cli", "send-text", "--pane-id", target, "--no-paste", resume_cmd],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            if r1.returncode != 0:
                copy_to_clipboard(resume_cmd)
                _record_reload_result(ok=False, backend=backend, target=target, session_id=sid, stage="wezterm_text", returncode=r1.returncode, stderr=r1.stderr)
                return 1
            time.sleep(0.08)
            if _verify_claude_identity(claude_pid, claude_lstart, require_foreground=True):
                r2 = subprocess.run(
                    [wez_bin, "cli", "send-text", "--pane-id", target, "--no-paste", "\r"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    check=False,
                )
                if r2.returncode != 0:
                    copy_to_clipboard(resume_cmd)
                    _record_reload_result(ok=False, backend=backend, target=target, session_id=sid, stage="wezterm_enter", returncode=r2.returncode, stderr=r2.stderr)
                    return 1
            _record_reload_result(ok=True, backend=backend, target=target, session_id=sid, stage="wezterm_ok", returncode=0)
            return 0

        if backend == "shell_wrapper":
            sp = _validate_sentinel_path(target)
            if sp is None:
                return 1
            try:
                os.kill(claude_pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                _unlink_sentinel_safe(target)
                return 0
            # Never SIGKILL: if Claude stays open past 3.5s (e.g. a modal), cancel sentinel cleanly
            deadline = time.monotonic() + 3.5
            while _pid_alive(claude_pid) and time.monotonic() < deadline:
                time.sleep(0.1)
            if _pid_alive(claude_pid):
                _unlink_sentinel_safe(target)
                _record_reload_result(ok=False, backend=backend, target=target, session_id=sid, stage="sigterm_timeout", returncode=0)
            else:
                _record_reload_result(ok=True, backend=backend, target=target, session_id=sid, stage="shell_wrapper_ok", returncode=0)
            return 0
    except Exception as exc:
        if backend == "shell_wrapper":
            _unlink_sentinel_safe(target)
        _record_reload_result(ok=False, backend=backend, target=target, session_id=sid, stage="exception", returncode=1, stderr=str(exc))
        return 1
    return 0


def filter_claude_args(argv: list[str]) -> list[str]:
    """
    Preserves Claude Code launch flags (`--model`, `--permission-mode`, `--add-dir`, etc.)
    while stripping one-shot session flags (`-r`/`--resume`/`-c`/`--continue`/`--fork-session`/
    `--session-id`/`--from-pr`) and any initial positional prompt argument.
    Raises `ValueError` if an unknown flag is followed by an ambiguous non-flag argument so the
    caller never drops an unknown flag's value or corrupts `--resume`.
    """
    kept: list[str] = []
    i = 0
    n = len(argv)
    while i < n:
        tok = argv[i]
        if tok == "--":
            break
        if tok in _STRIP_BOOL_FLAGS:
            i += 1
            continue
        if tok in _STRIP_VALUE_FLAGS:
            # Handle bare `-r` / `--resume` (picker mode followed by another flag) without eating the next flag!
            if i + 1 < n and not argv[i + 1].startswith("-"):
                i += 2
            else:
                i += 1
            continue
        if any(tok.startswith(f + "=") for f in _STRIP_VALUE_FLAGS):
            i += 1
            continue
        if tok in _VALUE_FLAGS:
            kept.append(tok)
            if i + 1 < n:
                kept.append(argv[i + 1])
                i += 2
            else:
                i += 1
            continue
        if tok in _BOOL_FLAGS or (tok.startswith("-") and "=" in tok):
            kept.append(tok)
            i += 1
            continue
        if tok.startswith("-"):
            # Unknown flag without `=`: if followed by a non-flag token, refuse to guess
            if i + 1 < n and not argv[i + 1].startswith("-"):
                raise ValueError(f"Ambiguous unknown Claude flag `{tok}`; aborting automatic reload.")
            kept.append(tok)
            i += 1
            continue
        # Positional prompt argument — drop so reloading never re-runs the very first prompt
        i += 1
    return kept


def _read_sentinel_for_shell(path_str: str) -> dict[str, Any] | None:
    sp = _validate_sentinel_path(path_str)
    if sp is None:
        return None
    raw = read_secure(sp, max_bytes=8192, max_age_s=_SENTINEL_TTL_SECS)
    try:
        sp.unlink(missing_ok=True)
    except OSError:
        pass
    if not raw:
        return None
    try:
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            return None
        new_sid = str(obj.get("new_session_id") or "").strip()
        if not is_valid_uuid(new_sid):
            return None
        cpid = int(obj.get("claude_pid") or 0)
        if cpid <= 1:
            return None
        old_sid = str(obj.get("old_session_id") or "").strip()
        if old_sid and not is_valid_uuid(old_sid):
            old_sid = ""
        return {
            "new_session_id": new_sid,
            "old_session_id": old_sid,
            "claude_pid": cpid,
            "summary": strip_control(str(obj.get("summary") or "")).replace("\n", " ").strip()[:240],
        }
    except Exception:
        return None


def _shell_reload_script_content(script_path: Path, state_dir: Path | None = None) -> str:
    py_q = shlex.quote(str(script_path.resolve()))
    state_q = shlex.quote(str((state_dir or STATE_DIR).resolve()))
    return f"""# Sunbeam Instant Reload optional shell wrapper (managed by sunbeam-claude-plugin)
# Zero overhead on normal runs; only activates when Sunbeam writes a validated reload sentinel.
claude() {{
  if [ ! -t 0 ] || [ ! -t 1 ]; then
    command claude "$@"
    return $?
  fi
  case "${{1:-}}" in
    -p|--print|-h|--help|-v|--version|--bg|--background|plugin|plugins|mcp|doctor|update|auth|setup-token|agents|attach|logs|stop|rm|config|install|migrate-installer)
      command claude "$@"
      return $?
      ;;
  esac
  local _sb_arg
  for _sb_arg in "$@"; do
    case "$_sb_arg" in
      --) break ;;
      -p|--print|-h|--help|-v|--version|--bg|--background)
        command claude "$@"
        return $?
        ;;
    esac
  done

  local _sb_state={state_q}
  local _sb_state_parent="$(dirname "$_sb_state")"
  if [ -L "$_sb_state" ] || [ -L "$_sb_state_parent" ]; then
    command claude "$@"
    return $?
  fi
  mkdir -p "$_sb_state" 2>/dev/null
  chmod 700 "$_sb_state" 2>/dev/null
  if [ "$(basename "$_sb_state_parent")" = "sunbeam-claude-plugin" ]; then
    chmod 700 "$_sb_state_parent" 2>/dev/null
  fi
  local _sb_sentinel="$_sb_state/reload_$$_$(date +%s)_${{RANDOM:-0}}.json"
  rm -f "$_sb_sentinel" 2>/dev/null

  SUNBEAM_RELOAD_SENTINEL="$_sb_sentinel" command claude "$@"
  local _sb_rc=$?
  local _sb_rapid=0
  local _sb_reloads=0

  while [ -f "$_sb_sentinel" ] && [ "$_sb_reloads" -lt 20 ]; do
    local _sb_info _sb_next _sb_old _sb_sum
    _sb_info="$(PYTHONSAFEPATH=1 python3 {py_q} read-sentinel "$_sb_sentinel" 2>/dev/null)" || break
    _sb_next="$(printf '%s\\n' "$_sb_info" | sed -n '1p')"
    _sb_old="$(printf '%s\\n' "$_sb_info" | sed -n '2p')"
    _sb_sum="$(printf '%s\\n' "$_sb_info" | sed -n '3p')"
    case "$_sb_next" in
      [0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F]-[0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F]-[0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F]-[0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F]-[0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F]) ;;
      *) break ;;
    esac

    local _sb_args_file
    _sb_args_file="$(mktemp "$_sb_state/.args.XXXXXX" 2>/dev/null)" || break
    if ! PYTHONSAFEPATH=1 python3 {py_q} filter-args -- "$@" >|"$_sb_args_file" 2>/dev/null; then
      rm -f "$_sb_args_file" "$_sb_sentinel" 2>/dev/null
      printf 'Sunbeam skipped auto-reload (ambiguous flags). Resume manually: claude --resume %s\\n' "$_sb_next" >&2
      break
    fi
    local -a _sb_kept
    _sb_kept=()
    while IFS= read -r -d '' _sb_tok; do
      _sb_kept+=("$_sb_tok")
    done <"$_sb_args_file"
    rm -f "$_sb_args_file" 2>/dev/null

    [ -n "$_sb_sum" ] && printf '\\033[33m☀\\033[0m %s\\n' "$_sb_sum"
    local _sb_t0
    _sb_t0="$(date +%s)"
    _sb_reloads=$(( _sb_reloads + 1 ))
    if [ "${{#_sb_kept[@]}}" -gt 0 ]; then
      SUNBEAM_RELOAD_SENTINEL="$_sb_sentinel" command claude "${{_sb_kept[@]}}" --resume "$_sb_next"
    else
      SUNBEAM_RELOAD_SENTINEL="$_sb_sentinel" command claude --resume "$_sb_next"
    fi
    _sb_rc=$?
    local _sb_dt=$(( $(date +%s) - _sb_t0 ))
    if [ "$_sb_rc" -ne 0 ] && [ "$_sb_dt" -lt 3 ]; then
      _sb_rapid=$(( _sb_rapid + 1 ))
      if [ "$_sb_rapid" -ge 1 ]; then
        rm -f "$_sb_sentinel" 2>/dev/null
        [ -n "$_sb_old" ] && printf 'Sunbeam reload stopped cleanly. Original session: claude --resume %s\\n' "$_sb_old" >&2
        break
      fi
    else
      _sb_rapid=0
    fi
  done
  rm -f "$_sb_sentinel" 2>/dev/null
  return $_sb_rc
}}
"""


def _detect_rc_file(rc_path: Path | None = None) -> Path:
    if rc_path is not None:
        return rc_path
    shell = os.path.basename(os.environ.get("SHELL", "")).lower()
    if shell == "bash":
        bp = Path.home() / ".bashrc"
        return bp if bp.exists() else (Path.home() / ".bash_profile")
    return Path.home() / ".zshrc"


def _read_text_nofollow(path: Path) -> str | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"Refusing to read symlinked or non-regular file: {path} ({exc})") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"File is not a regular file: {path}")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise ValueError(f"File is not owned by the current user: {path}")
        if st.st_size > _MAX_RC_BYTES:
            raise ValueError(f"File exceeds size cap: {path}")
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            fd = -1
            return f.read()
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _write_text_atomic_nofollow(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pst = os.lstat(path.parent)
    if stat.S_ISLNK(pst.st_mode) or not stat.S_ISDIR(pst.st_mode):
        raise ValueError("Parent directory must not be a symlink.")
    try:
        tst = os.lstat(path)
        if stat.S_ISLNK(tst.st_mode) or not stat.S_ISREG(tst.st_mode):
            raise ValueError(f"Refusing to modify symlinked file: {path}")
        mode = stat.S_IMODE(tst.st_mode)
    except FileNotFoundError:
        pass
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".sunbeam-rc-", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        os.chmod(tmp, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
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


def _acquire_rc_lock(rc: Path) -> int | None:
    if not ensure_secure_dir(LOCK_DIR):
        return None
    lock_p = LOCK_DIR / f"rc_{session_hash(os.path.realpath(str(rc)))}.lock"
    try:
        fd = os.open(str(lock_p), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
            os.close(fd)
            return None
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd
    except OSError:
        os.close(fd)
        return None


def install_shell_wrapper(
    *,
    rc_path: Path | None = None,
    wrapper_path: Path | None = None,
) -> tuple[bool, str]:
    """Installs the optional 1-line shell wrapper hook into `~/.zshrc` or `~/.bashrc`."""
    rc = _detect_rc_file(rc_path)
    wp = wrapper_path or SHELL_RELOAD_SCRIPT
    lock_fd = _acquire_rc_lock(rc)
    if lock_fd is None:
        return False, "Could not acquire rc file lock."
    try:
        if not ensure_secure_dir(wp.parent):
            return False, f"Refusing to write wrapper inside insecure directory: {wp.parent}"
        _write_text_atomic_nofollow(wp, _shell_reload_script_content(Path(__file__)), mode=0o600)

        existing = _read_text_nofollow(rc) or ""
        wp_q = shlex.quote(str(wp))
        source_line = f"[ -f {wp_q} ] && source {wp_q}  {_RC_MARKER}"
        lines = existing.splitlines()
        new_lines = [ln for ln in lines if _RC_MARKER not in ln]
        new_lines.append(source_line)
        _write_text_atomic_nofollow(rc, "\n".join(new_lines) + "\n", mode=0o644)
        return True, f"Installed optional Sunbeam shell wrapper in {rc} (run `source {rc}` for existing shells)."
    except Exception as exc:
        return False, f"Could not install shell wrapper: {exc}"
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        except OSError:
            pass


def uninstall_shell_wrapper(
    *,
    rc_path: Path | None = None,
    wrapper_path: Path | None = None,
) -> tuple[bool, str]:
    """Cleanly removes the optional Sunbeam shell wrapper line from `~/.zshrc` / `~/.bashrc`."""
    rc = _detect_rc_file(rc_path)
    wp = wrapper_path or SHELL_RELOAD_SCRIPT
    lock_fd = _acquire_rc_lock(rc)
    if lock_fd is None:
        return False, "Could not acquire rc file lock."
    try:
        removed_rc = False
        existing = _read_text_nofollow(rc)
        if existing is not None:
            lines = existing.splitlines()
            filtered = [ln for ln in lines if _RC_MARKER not in ln]
            if len(filtered) != len(lines):
                _write_text_atomic_nofollow(rc, ("\n".join(filtered) + "\n") if filtered else "", mode=0o644)
                removed_rc = True
        try:
            wp.unlink(missing_ok=True)
        except OSError:
            pass
        if removed_rc:
            return True, f"Removed Sunbeam shell wrapper from {rc}."
        return True, f"Sunbeam shell wrapper was not installed in {rc}."
    except Exception as exc:
        return False, f"Could not uninstall shell wrapper: {exc}"
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        except OSError:
            pass


def shell_wrapper_installed(rc_path: Path | None = None) -> bool:
    rc = _detect_rc_file(rc_path)
    try:
        txt = _read_text_nofollow(rc)
        return bool(txt and _RC_MARKER in txt)
    except Exception:
        return False


def main() -> int:
    p = argparse.ArgumentParser(description="Sunbeam Instant Reload helper")
    sub = p.add_subparsers(dest="cmd", required=True)

    dp = sub.add_parser("dispatch")
    dp.add_argument("--backend", required=True)
    dp.add_argument("--target", required=True)
    dp.add_argument("--session-id", required=True)
    dp.add_argument("--wait-hook-pid", type=int, default=0)
    dp.add_argument("--claude-pid", type=int, default=0)
    dp.add_argument("--claude-lstart", default="")

    rs = sub.add_parser("read-sentinel")
    rs.add_argument("path")

    fa = sub.add_parser("filter-args")
    fa.add_argument("argv", nargs=argparse.REMAINDER)

    sub.add_parser("detect")
    sub.add_parser("install")
    sub.add_parser("uninstall")

    args = p.parse_args()
    if args.cmd == "dispatch":
        return _run_dispatch(args)
    if args.cmd == "read-sentinel":
        info = _read_sentinel_for_shell(args.path)
        if not info:
            return 1
        print(info["new_session_id"])
        print(info["old_session_id"])
        print(info["summary"])
        return 0
    if args.cmd == "filter-args":
        raw_argv = list(args.argv or [])
        if raw_argv and raw_argv[0] == "--":
            raw_argv = raw_argv[1:]
        try:
            kept = filter_claude_args(raw_argv)
        except ValueError:
            return 1
        out = sys.stdout.buffer
        for tok in kept:
            out.write(tok.encode("utf-8", errors="surrogateescape") + b"\x00")
        out.flush()
        return 0
    if args.cmd == "detect":
        print(json.dumps(detect_reload_backend(), indent=2))
        return 0
    if args.cmd == "install":
        ok, msg = install_shell_wrapper()
        print(msg)
        return 0 if ok else 1
    if args.cmd == "uninstall":
        ok, msg = uninstall_shell_wrapper()
        print(msg)
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
