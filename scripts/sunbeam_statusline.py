#!/usr/bin/env python3
"""
Sunbeam Live Responsive StatusLine for Claude Code (pure Python 3 stdlib, zero LLM turns).

Features:
  - Reads Claude Code's live session JSON payload from `stdin` (model, cwd, context_window).
  - Never blocks on network calls (<15 ms total latency — reads local config + local stats only!).
  - Chains cleanly with any existing user `statusLine.command` (e.g. Starship-styled `~/.claude/statusline.sh`),
    stripping Sunbeam credentials from the upstream child env and preventing recursion via
    `SUNBEAM_STATUSLINE_ACTIVE=1`.
  - Responsive across screen widths:
      * Wide (>=105 cols, avail >=42):  `☀ balanced -89% · 122k saved`
      * Medium (70..104, avail 24..41): `☀ -89% · 122k`
      * Narrow (<70, avail <24):        `☀ -89%`
  - Respects `NO_COLOR`, `TERM=dumb`, and adaptive ANSI styling.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import selectors
import shlex
import shutil
import stat
import statistics
import subprocess
import sys
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from sunbeam_client import (  # noqa: E402
    LOCK_DIR,
    STATE_DIR,
    STATS_FILE,
    ensure_secure_dir,
    read_secure,
    session_hash,
    strip_ansi,
    strip_control,
    write_secure,
)
from sunbeam_config import CONFIG_DIR, load_effective_config  # noqa: E402
from sunbeam_reload import save_context_window_hint  # noqa: E402

CLAUDE_SETTINGS_PATH = Path.home() / ".claude" / "settings.json"
UPSTREAM_STATE_PATH = CONFIG_DIR / "statusline_upstream.json"
MAX_SETTINGS_BYTES = 2 * 1024 * 1024
MAX_UPSTREAM_OUT_BYTES = 64 * 1024

_TRAILING_PROMPT_RE = re.compile(r"(\s+(?:\x1b\[[0-9;]*m)*❯(?:\x1b\[[0-9;]*m)*\s*)$")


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


def _disp_width(s: str) -> int:
    plain = strip_ansi(s)
    total = 0
    for ch in plain:
        if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Cf"):
            continue
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def _fmt_tok(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.0f}k" if n >= 10_000 else f"{n / 1_000:.1f}k"
    return str(n)


def _color_enabled() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("TERM", "").lower() == "dumb":
        return False
    return True


def _term_columns() -> int:
    raw_c = os.environ.get("SUNBEAM_WIDTH") or os.environ.get("COLUMNS")
    if raw_c:
        try:
            v = int(raw_c)
            if v >= 20:
                return v
        except ValueError:
            pass
    try:
        return shutil.get_terminal_size((100, 24)).columns
    except OSError:
        return 100


def _load_session_action_badge(session_id: str, *, ctx_tok: int = 0) -> dict[str, Any] | None:
    """Reads a recent compact/shake flash badge for the newly resumed session (zero model pollution!)."""
    if not session_id:
        return None
    p = STATE_DIR / f"session_badge_{session_hash(session_id)}.json"
    raw = read_secure(p, max_bytes=4096, max_age_s=240.0)
    if not raw:
        return None
    try:
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            return None
        post_t = _safe_int(obj.get("post_tokens"), 0)
        # Once the resumed session grows meaningfully past post-compact size, fade back to normal stats
        if post_t > 0 and ctx_tok > max(post_t + 12_000, int(post_t * 1.8)):
            return None
        return obj
    except Exception:
        return None


def _load_stats_summary() -> tuple[int, float, int]:
    """Returns `(n_events, avg_compression_pct, total_est_tokens_saved)` from local stats."""
    raw = read_secure(STATS_FILE, max_bytes=2 * 1024 * 1024)
    if not raw:
        return 0, 0.0, 0
    comps: list[float] = []
    saved = 0
    count = 0
    for ln in raw.splitlines()[-500:]:
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        ev = str(obj.get("event") or "post_tool")
        if ev in ("post_tool", "cli_fold") or ev.startswith("mcp_"):
            count += 1
            comps.append(_safe_float(obj.get("compression_pct"), 0.0))
            saved += max(0, _safe_int(obj.get("est_tokens_saved"), 0))
        elif ev in ("shake_fork", "shake_in_place", "sunbeam_compact"):
            saved += max(0, _safe_int(obj.get("est_tokens_saved"), 0))
    avg_c = statistics.mean(comps) if comps else 0.0
    return count, avg_c, saved


def render_sunbeam_segment(
    payload: dict[str, Any] | None = None,
    *,
    columns: int | None = None,
    use_color: bool | None = None,
    upstream_len: int = 0,
) -> str:
    """Renders a crisp responsive Sunbeam status badge tailored to terminal width & remaining space."""
    cfg, _ = load_effective_config()
    cols = columns if columns is not None else _term_columns()
    avail = max(12, cols - upstream_len)
    colored = _color_enabled() if use_color is None else use_color

    amber = "\033[1;33m" if colored else ""
    green = "\033[32m" if colored else ""
    dim = "\033[2m" if colored else ""
    yellow = "\033[33m" if colored else ""
    rst = "\033[0m" if colored else ""

    if not cfg.get("enabled", True):
        return f"{dim}○ sunbeam off{rst}" if (cols >= 70 and avail >= 22) else f"{dim}○ sb{rst}"

    n_ev, avg_c, saved = _load_stats_summary()
    preset = str(cfg.get("preset") or "balanced")

    ctx_tok = 0
    if isinstance(payload, dict):
        cw = payload.get("context_window")
        if isinstance(cw, dict):
            cw_sz = _safe_int(cw.get("context_window_size"), 0)
            if cw_sz > 0:
                p_cwd = str(payload.get("cwd") or "")
                if not p_cwd and isinstance(payload.get("workspace"), dict):
                    p_cwd = str(payload["workspace"].get("current_dir") or "")
                p_sid = str(payload.get("session_id") or "")
                if p_cwd or p_sid:
                    save_context_window_hint(p_cwd, cw_sz, session_id=p_sid)
            cur_u = cw.get("current_usage")
            if isinstance(cur_u, dict):
                ctx_tok = (
                    _safe_int(cur_u.get("input_tokens"), 0)
                    + _safe_int(cur_u.get("cache_creation_input_tokens"), 0)
                    + _safe_int(cur_u.get("cache_read_input_tokens"), 0)
                )
            if ctx_tok == 0:
                up = _safe_float(cw.get("used_percentage"), 0.0)
                if up > 0 and cw_sz > 0:
                    ctx_tok = int(round((up / 100.0) * cw_sz))

    high_ctx = _safe_int(cfg.get("high_context_tokens"), 0)
    in_pressure = high_ctx > 0 and ctx_tok >= high_ctx
    icon = f"{yellow}☀⚡{rst}" if in_pressure else f"{amber}☀{rst}"
    mode_tag = f"{yellow}{preset}{rst}" if in_pressure else f"{dim}{preset}{rst}"

    # Tier selected by BOTH total terminal width AND remaining space after upstream statusLine
    wide_tier = cols >= 105 and avail >= 40
    med_tier = cols >= 70 and avail >= 22

    # Highlight recent compact/shake savings right inside the resumed session's live statusLine!
    p_sid_live = str(payload.get("session_id") or "") if isinstance(payload, dict) else ""
    badge = _load_session_action_badge(p_sid_live, ctx_tok=ctx_tok)
    if badge is not None:
        b_kind = str(badge.get("kind") or "compact")
        b_saved = max(0, _safe_int(badge.get("saved_tokens"), 0))
        b_pre = max(0, _safe_int(badge.get("pre_tokens"), 0))
        b_post = max(0, _safe_int(badge.get("post_tokens"), 0))
        b_pct = max(0.0, min(99.9, _safe_float(badge.get("pct"), 0.0)))
        if b_kind == "compact" and b_pre > 0 and b_saved > 0:
            if wide_tier:
                return (
                    f"{icon} {green}compacted {_fmt_tok(b_pre)}→{_fmt_tok(b_post)} "
                    f"(-{b_pct:.0f}% · {_fmt_tok(b_saved)} saved){rst}"
                )
            if med_tier:
                return f"{icon} {green}-{b_pct:.0f}% ({_fmt_tok(b_pre)}→{_fmt_tok(b_post)}){rst}"
            return f"{icon} {green}-{b_pct:.0f}%{rst}"
        if b_kind == "shake" and b_saved > 0:
            if wide_tier:
                return f"{icon} {green}shaken -{_fmt_tok(b_saved)} tok{rst} {dim}(0 turns dropped){rst}"
            if med_tier:
                return f"{icon} {green}shaken -{_fmt_tok(b_saved)}{rst}"
            return f"{icon} {green}-{_fmt_tok(b_saved)}{rst}"

    if n_ev == 0 and saved == 0:
        if wide_tier:
            return f"{icon} {mode_tag} {dim}ready{rst}"
        if med_tier:
            return f"{icon} {mode_tag}"
        return f"{icon} {dim}sb{rst}"

    comp_s = f"{green}-{avg_c:.0f}%{rst}" if n_ev > 0 else ""
    saved_s = f"{dim}{_fmt_tok(saved)}{rst}" if saved > 0 else ""

    if wide_tier:
        parts = [icon, mode_tag]
        if comp_s:
            parts.append(comp_s)
        if saved_s:
            sep = f"{dim}·{rst} " if comp_s else ""
            parts.append(f"{sep}{saved_s} {dim}saved{rst}")
        return " ".join(parts)

    if med_tier:
        parts = [icon]
        if comp_s and saved_s:
            parts.extend([comp_s, f"{dim}·{rst}", saved_s])
        elif comp_s:
            parts.append(comp_s)
        elif saved_s:
            parts.append(saved_s)
        return " ".join(parts)

    if comp_s:
        return f"{icon} {comp_s}"
    return f"{icon} {saved_s}"


def _upstream_state_path(settings_path: Path | None = None) -> Path:
    if settings_path is not None and settings_path != CLAUDE_SETTINGS_PATH:
        return settings_path.parent / ".sunbeam_statusline_upstream.json"
    return UPSTREAM_STATE_PATH


def _load_upstream_command(state_path: Path | None = None) -> str:
    raw = read_secure(state_path or UPSTREAM_STATE_PATH, max_bytes=32 * 1024)
    if not raw:
        return ""
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("command"), str):
            return data["command"].strip()
    except Exception:
        pass
    return ""


def _run_upstream(cmd: str, raw_stdin: str, *, timeout_s: float = 2.5) -> str:
    """Runs an upstream statusLine command with strict non-blocking deadline & 64 KiB output cap."""
    if not cmd or os.environ.get("SUNBEAM_STATUSLINE_ACTIVE") == "1":
        return ""
    child_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("SUNBEAM_API_KEY", "CLAUDE_PLUGIN_OPTION_API_KEY")
    }
    child_env["SUNBEAM_STATUSLINE_ACTIVE"] = "1"
    proc: subprocess.Popen[bytes] | None = None
    sel = selectors.DefaultSelector()
    try:
        proc = subprocess.Popen(
            ["/bin/sh", "-c", cmd],
            env=child_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert proc.stdin is not None and proc.stdout is not None
        in_fd = proc.stdin.fileno()
        out_fd = proc.stdout.fileno()
        os.set_blocking(in_fd, False)
        os.set_blocking(out_fd, False)

        in_buf = raw_stdin.encode("utf-8", errors="ignore")
        in_off = 0
        if in_buf:
            sel.register(in_fd, selectors.EVENT_WRITE, "in")
        else:
            proc.stdin.close()
        sel.register(out_fd, selectors.EVENT_READ, "out")

        out_chunks: list[bytes] = []
        out_len = 0
        truncated = False
        deadline = time.monotonic() + max(0.1, float(timeout_s))

        while sel.get_map():
            rem = deadline - time.monotonic()
            if rem <= 0:
                proc.kill()
                proc.wait(timeout=1.0)
                return ""
            events = sel.select(timeout=min(rem, 0.2))
            for key, _ in events:
                if key.data == "in":
                    try:
                        n = os.write(in_fd, in_buf[in_off : in_off + 16384])
                        in_off += n
                        if in_off >= len(in_buf):
                            sel.unregister(in_fd)
                            proc.stdin.close()
                    except BlockingIOError:
                        pass
                    except OSError:
                        sel.unregister(in_fd)
                        try:
                            proc.stdin.close()
                        except OSError:
                            pass
                elif key.data == "out":
                    try:
                        want = min(8192, MAX_UPSTREAM_OUT_BYTES - out_len)
                        chunk = os.read(out_fd, want) if want > 0 else b""
                        if not chunk:
                            sel.unregister(out_fd)
                            proc.stdout.close()
                        else:
                            out_chunks.append(chunk)
                            out_len += len(chunk)
                            if out_len >= MAX_UPSTREAM_OUT_BYTES:
                                truncated = True
                                sel.unregister(out_fd)
                                proc.stdout.close()
                    except BlockingIOError:
                        pass
                    except OSError:
                        sel.unregister(out_fd)
                        try:
                            proc.stdout.close()
                        except OSError:
                            pass

        rem = max(0.05, deadline - time.monotonic())
        proc.wait(timeout=rem)
        if proc.returncode == 0 or (truncated and proc.returncode in (0, -13)):
            return b"".join(out_chunks).decode("utf-8", errors="ignore").rstrip("\r\n")
    except Exception:
        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
    finally:
        sel.close()
        if proc is not None:
            for stream in (proc.stdin, proc.stdout):
                if stream is not None and not stream.closed:
                    try:
                        stream.close()
                    except OSError:
                        pass
    return ""


def _read_settings_secure(sp: Path) -> tuple[dict[str, Any] | None, str]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(sp), flags)
    except FileNotFoundError:
        return {}, ""
    except OSError as exc:
        return None, f"Refusing to read non-regular or symlinked settings file ({exc})."
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "Settings path is not a regular file."
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return None, "Settings file is not owned by the current user."
        if st.st_size > MAX_SETTINGS_BYTES:
            return None, "Settings file exceeds 2 MiB safety cap."
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            fd = -1
            raw = f.read()
        if not raw.strip():
            return {}, ""
        loaded = json.loads(raw)
        if not isinstance(loaded, dict):
            return None, "Settings file root must be a JSON object."
        return loaded, ""
    except Exception as exc:
        return None, f"Could not parse {sp}: {exc}"
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    pst = os.lstat(path.parent)
    if stat.S_ISLNK(pst.st_mode) or not stat.S_ISDIR(pst.st_mode):
        raise ValueError("Settings directory must be a real non-symlink directory.")
    if hasattr(os, "getuid") and pst.st_uid != os.getuid():
        raise ValueError("Settings directory is not owned by the current user.")
    try:
        tst = os.lstat(path)
        if stat.S_ISLNK(tst.st_mode) or not stat.S_ISREG(tst.st_mode):
            raise ValueError("Refusing to replace a symlinked settings file.")
    except FileNotFoundError:
        pass

    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".settings-", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            json.dump(data, f, indent=2)
            f.write("\n")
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


def _acquire_settings_lock(sp: Path) -> int | None:
    if not ensure_secure_dir(LOCK_DIR):
        return None
    lock_p = LOCK_DIR / f"settings_{session_hash(os.path.realpath(str(sp)))}.lock"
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


def _is_sunbeam_statusline_cmd(cmd: str) -> bool:
    return "sunbeam_statusline.py" in (cmd or "")


def install_statusline(*, settings_path: Path | None = None) -> tuple[bool, str]:
    """
    Installs Sunbeam's responsive statusLine into `~/.claude/settings.json`.
    Preserves any existing `statusLine` settings (extra keys like `padding` & original command)
    and chains cleanly so your existing prompt bar stays intact!
    """
    sp = settings_path or CLAUDE_SETTINGS_PATH
    up_path = _upstream_state_path(settings_path)
    lfd = _acquire_settings_lock(sp)
    if lfd is None:
        return False, "Could not acquire settings lock."
    try:
        settings, err = _read_settings_secure(sp)
        if settings is None:
            return False, err

        script_path = Path(__file__).resolve()
        new_cmd = f"PYTHONSAFEPATH=1 python3 {shlex.quote(str(script_path))}"

        existing = settings.get("statusLine")
        wrapped_msg = ""
        new_entry: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}

        if isinstance(existing, dict):
            old_cmd = str(existing.get("command") or "").strip()
            if old_cmd and not _is_sunbeam_statusline_cmd(old_cmd):
                if not write_secure(
                    up_path,
                    json.dumps({"command": old_cmd, "prev": existing}, indent=2) + "\n",
                ):
                    return False, "Failed to back up existing statusLine config; aborted safely."
                wrapped_msg = f" (chained with existing `{strip_control(old_cmd)[:60]}`)"
            elif old_cmd and _is_sunbeam_statusline_cmd(old_cmd):
                prev_up = _load_upstream_command(up_path)
                if prev_up:
                    wrapped_msg = f" (chained with `{strip_control(prev_up)[:60]}`)"

        new_entry["type"] = "command"
        new_entry["command"] = new_cmd
        if "refreshInterval" not in new_entry and not isinstance(existing, dict):
            new_entry["refreshInterval"] = 5
        settings["statusLine"] = new_entry
        _write_json_atomic(sp, settings)
        return True, f"Installed Sunbeam live statusLine in {sp}{wrapped_msg}."
    except Exception as exc:
        return False, f"Failed to install statusLine: {exc}"
    finally:
        try:
            fcntl.flock(lfd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(lfd)


def uninstall_statusline(*, settings_path: Path | None = None) -> tuple[bool, str]:
    """Restores the exact prior `statusLine` ONLY if Sunbeam currently owns `statusLine.command`."""
    sp = settings_path or CLAUDE_SETTINGS_PATH
    up_path = _upstream_state_path(settings_path)
    if not sp.is_file():
        return True, "No Claude Code settings.json found."
    lfd = _acquire_settings_lock(sp)
    if lfd is None:
        return False, "Could not acquire settings lock."
    try:
        settings, err = _read_settings_secure(sp)
        if settings is None:
            return False, err

        cur = settings.get("statusLine")
        cur_cmd = str(cur.get("command") or "") if isinstance(cur, dict) else ""
        if not _is_sunbeam_statusline_cmd(cur_cmd):
            return True, "Sunbeam statusLine is not currently active in settings.json (left unchanged)."

        raw_up = read_secure(up_path, max_bytes=32 * 1024)
        restored = False
        if raw_up:
            try:
                data = json.loads(raw_up)
                if isinstance(data, dict) and isinstance(data.get("prev"), dict):
                    settings["statusLine"] = data["prev"]
                    restored = True
            except Exception:
                pass
        if not restored:
            settings.pop("statusLine", None)

        _write_json_atomic(sp, settings)
        try:
            up_path.unlink(missing_ok=True)
        except OSError:
            pass
        msg = "Restored previous statusLine." if restored else "Removed Sunbeam statusLine."
        return True, msg
    except Exception as exc:
        return False, f"Failed to uninstall statusLine: {exc}"
    finally:
        try:
            fcntl.flock(lfd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(lfd)


def combine_with_upstream(upstream_out: str, sb_seg: str) -> str:
    """Cleanly splices `sb_seg` right before a trailing Starship `❯` prompt symbol if present."""
    if not upstream_out:
        return sb_seg
    m = _TRAILING_PROMPT_RE.search(upstream_out)
    if m:
        return f"{upstream_out[: m.start()]}  {sb_seg}{m.group(1)}"
    return f"{upstream_out}  {sb_seg}"


def main() -> int:
    if os.environ.get("SUNBEAM_STATUSLINE_ACTIVE") == "1":
        return 0
    if len(sys.argv) > 1:
        sub = sys.argv[1].lower()
        if sub == "install":
            ok, msg = install_statusline()
            print(msg)
            return 0 if ok else 1
        if sub == "uninstall":
            ok, msg = uninstall_statusline()
            print(msg)
            return 0 if ok else 1
        if sub == "preview":
            for w in (50, 80, 120):
                seg = render_sunbeam_segment({}, columns=w)
                print(f"width={w:>3}: {seg}")
            return 0

    raw_stdin = ""
    try:
        if not sys.stdin.isatty():
            raw_stdin = sys.stdin.read(256 * 1024)
    except OSError:
        pass

    payload: dict[str, Any] = {}
    if raw_stdin.strip():
        try:
            obj = json.loads(raw_stdin)
            if isinstance(obj, dict):
                payload = obj
        except Exception:
            pass

    upstream_cmd = _load_upstream_command()
    upstream_out = _run_upstream(upstream_cmd, raw_stdin) if upstream_cmd else ""
    last_line = upstream_out.splitlines()[-1] if upstream_out else ""
    upstream_vis_len = _disp_width(last_line) + (2 if last_line else 0)
    sb_seg = render_sunbeam_segment(payload, upstream_len=upstream_vis_len)
    sys.stdout.write(combine_with_upstream(upstream_out, sb_seg))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
