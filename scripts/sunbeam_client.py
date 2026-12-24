#!/usr/bin/env python3
"""
Sunbeam Shared Stdlib HTTP Client, Secure State I/O, Redaction & Preview Renderer (pure Python 3 stdlib).

Shared across `sunbeam_hook.py`, `sunbeam_mcp.py`, `sunbeam_shake.py`, and `sunbeam_cli.py`
so every entrypoint enforces identical security invariants:
  - No 3xx redirects (`_NoRedirectHandler` prevents Bearer / `x-session-id` header leaks)
  - Loopback connections bypass `HTTP_PROXY` (`_LoopbackDirectProxyHandler`) so Bearer tokens
    for localhost/127.0.0.1/::1 are never sent over plaintext HTTP to a proxy
  - HTTPS-only Bearer enforcement for non-loopback endpoints (`request_headers`)
  - Bounded response reads (`MAX_FOLD_RESP_BYTES = 4 MiB`)
  - Fixed sanitized error messages (`request_error`) — never leaks URLs, keys, or remote bodies
  - Per-user `0700` dirs / `0600` files with `O_NOFOLLOW` symlink protection & locked stats rotation
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shlex
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from sunbeam_config import is_loopback_host, normalize_base_url, request_headers  # noqa: E402

CACHE_DIR = Path.home() / ".cache" / "sunbeam-claude-plugin"
STATE_DIR = CACHE_DIR / "state"
BACKUP_DIR = CACHE_DIR / "backups"
LOCK_DIR = CACHE_DIR / "locks"
STATS_FILE = CACHE_DIR / "stats.jsonl"

MAX_FOLD_RESP_BYTES = 4 * 1024 * 1024
STATS_MAX_LINES = 2500
STATS_KEEP_LINES = 2000

ALREADY_FOLDED_PREFIXES = (
    "[Sunbeam · ",
    "[Sunbeam Spotlight · ",
    "[Sunbeam Find · ",
    "[Sunbeam Diff · ",
    "[Sunbeam Recall · ",
    "[Sunbeam Repo Search · ",
    "[Sunbeam Log · ",
    "[Sunbeam Compaction Anchor",
    "[Sunbeam Instant Compact",
)


def split_lines_lf(text: str) -> list[str]:
    """Splits text strictly on LF / CRLF (never bare `\\r` progress bars or `\\f`/`\\u2028`)."""
    if not text:
        return []
    lines = text.replace("\r\n", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines

_FILE_VIEW_CMDS = frozenset({"cat", "nl", "bat", "batcat", "head", "tail", "less", "more"})
_SHELL_META_RE = re.compile(r"[|;&><`]|(?:\$\()")
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

_SECRET_KEY_RE = re.compile(
    r"(token|key|secret|password|passwd|pwd|auth|cookie|credential|bearer|private|session|signature)",
    re.IGNORECASE,
)
_INLINE_SECRET_RE = re.compile(
    r"(?i)"
    r"((?:proxy-)?authorization\s*[=:]\s*(?:(?:bearer|basic|digest|token)\s+)?(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s'\"`,;&|{}]+))"
    r"|(\b(?:bearer|basic)\s+[^\s'\"`,;]+)"
    r"|(\bcookie\s*:\s*[^\r\n]+)"
    r"|((?:^|\s)(?:-u|--user)(?:\s+|=)(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s'\"`,;&|]+))"
    r"|((?:['\"]?(?:api[_-]?key|private[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|secret|password|passwd|pwd|token|session[_-]?id|sessionid|cookie)['\"]?)\s*[=:]\s*(?:(?:bearer|basic)\s+)?(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s'\"`,;&|{}]+))"
    r"|([a-z][a-z0-9+.-]*://[^\s/@'\"]+@)"
    r"|(\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{16,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{6,})\b)"
)


class _LoopbackDirectProxyHandler(urllib.request.ProxyHandler):
    """Never route loopback HTTP requests through an env/OS HTTP proxy (protects loopback Bearer tokens)."""

    def proxy_open(self, req, proxy, type):
        try:
            host = urlsplit(req.full_url).hostname
            if is_loopback_host(host):
                return None
        except Exception:
            pass
        return super().proxy_open(req, proxy, type)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevents cross-origin 3xx redirects from leaking Authorization / x-session-id headers."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect blocked ({msg})", headers, fp)


_HTTP_OPENER = urllib.request.build_opener(_LoopbackDirectProxyHandler(), _NoRedirectHandler())


def request_error(exc: Exception) -> str:
    """Fixed diagnostics: never render remote bodies, reason phrases, URLs or credentials."""
    if isinstance(exc, urllib.error.HTTPError):
        code = exc.code
        if exc.fp is not None:
            exc.close()
        errors = {
            401: "HTTP 401: Check SUNBEAM_API_KEY or the saved API key.",
            403: "HTTP 403: Ask your administrator to grant Sunbeam access.",
            404: "HTTP 404: Check SUNBEAM_URL and its endpoint prefix.",
            405: "HTTP 405: Check SUNBEAM_URL points to the Sunbeam endpoint.",
            413: "HTTP 413: Payload too large for the Sunbeam proxy.",
            429: "HTTP 429: Rate limit reached. Wait before trying again.",
            502: "HTTP 502: Sunbeam upstream gateway error. Retry shortly.",
            503: "HTTP 503: Sunbeam server temporarily unavailable. Retry shortly.",
            504: "HTTP 504: Sunbeam gateway timed out. Retry or lower effort.",
        }
        if 300 <= code < 400:
            return "Redirect blocked. Set SUNBEAM_URL to the final endpoint directly."
        return errors.get(code, "Sunbeam request failed. Check the endpoint and server availability.")
    if isinstance(exc, TimeoutError) or (
        isinstance(exc, urllib.error.URLError) and isinstance(getattr(exc, "reason", None), TimeoutError)
    ):
        return "Sunbeam request timed out. Retry or increase timeout_ms."
    if isinstance(exc, ValueError):
        msg = str(exc)
        if any(
            msg.startswith(p)
            for p in (
                "Invalid Sunbeam URL",
                "URL must not",
                "HTTPS is required",
                "Invalid API key",
                "Sunbeam response exceeded",
            )
        ):
            return msg
    return "Sunbeam request failed. Check SUNBEAM_URL, credentials, and network connectivity."


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def strip_control(text: str) -> str:
    """Strips ANSI escape sequences and non-printable control characters for safe terminal display."""
    return _CTRL_RE.sub("", strip_ansi(text)).replace("\r", " ").replace("\n", " ")


_NEUTRAL_FOLDED_PREFIXES = (
    "[superseded Read(",
    "[omitted ",
    "[no matching lines in ",
    "[0/",
)
_NEUTRAL_FOLDED_FOOTER_RE = re.compile(
    r"^\[(?:"
    r"showing \d+/\d+ lines — (?:full output at .+|Read\(offset, limit\) for other ranges|narrow query for full output)"
    r"|\.\.\. \d+ lines omitted — call sunbeam_recall\(query\) to recover"
    r"|capped \d+ long line\(s\)(?: — Read\(.+\) for full text)?"
    r")\]$"
)


def is_already_folded(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return False
    if any(s.startswith(p) for p in ALREADY_FOLDED_PREFIXES):
        return True
    lines = split_lines_lf(s)
    if not lines:
        return False
    if len(lines) == 1 and any(lines[0].startswith(p) for p in _NEUTRAL_FOLDED_PREFIXES):
        ln0 = lines[0].strip()
        if ln0.endswith("]") and (
            "sunbeam_recall(" in ln0
            or "matching lines — " in ln0
            or ln0.startswith("[superseded Read(")
        ):
            return True
    return bool(_NEUTRAL_FOLDED_FOOTER_RE.match(lines[-1].strip()))


def redact_secret_text(text: str) -> str:
    """Redacts inline Bearer tokens, key=value secrets, and common API key prefixes from query strings."""
    if not text:
        return ""
    return _INLINE_SECRET_RE.sub("[REDACTED]", text)


def sanitize_url_for_query(raw_url: str) -> str:
    """Strips credentials, query parameters, and fragments from any URL before sending in a Sunbeam query."""
    s = (raw_url or "").strip()
    if not s:
        return ""
    try:
        sp = urlsplit(s)
        if sp.scheme and sp.hostname:
            host = f"[{sp.hostname}]" if ":" in sp.hostname else sp.hostname
            netloc = f"{host}:{sp.port}" if sp.port else host
            return urlunsplit((sp.scheme, netloc, sp.path, "", ""))[:250]
    except Exception:
        pass
    return redact_secret_text(s.split("?", 1)[0].split("#", 1)[0])[:250]


def safe_input_summary(tool_input: dict[str, Any], *, max_items: int = 6, max_val_len: int = 120) -> str:
    """Recursively scrubs secret-named keys and inline credentials when summarizing MCP/tool inputs."""
    out: list[str] = []

    def _scrub_value(v: Any, depth: int) -> str:
        if v is None:
            return ""
        if isinstance(v, (bool, int, float)):
            return str(v)
        if isinstance(v, str):
            return redact_secret_text(v.strip())[:max_val_len]
        if depth >= 2:
            return "[...]"
        if isinstance(v, dict):
            parts = []
            for sk, sv in list(v.items())[:4]:
                if _SECRET_KEY_RE.search(str(sk)):
                    continue
                cleaned = _scrub_value(sv, depth + 1)
                if cleaned:
                    parts.append(f"{sk}={cleaned}")
            return "{" + ", ".join(parts) + "}" if parts else ""
        if isinstance(v, list):
            parts = [_scrub_value(item, depth + 1) for item in v[:4]]
            parts = [p for p in parts if p]
            return "[" + ", ".join(parts) + "]" if parts else ""
        return ""

    for k, v in list(tool_input.items())[:max_items]:
        if _SECRET_KEY_RE.search(str(k)):
            continue
        cleaned = _scrub_value(v, 0)
        if cleaned:
            out.append(f"{k}={cleaned[:max_val_len]}")
    return ", ".join(out)


def session_hash(value: str) -> str:
    return hashlib.sha256((value or "default").encode("utf-8", errors="ignore")).hexdigest()[:24]


def cwd_hash(cwd: str | Path) -> str:
    try:
        norm = os.path.realpath(str(cwd))
    except OSError:
        norm = str(cwd)
    return hashlib.sha256(norm.encode("utf-8", errors="ignore")).hexdigest()[:20]


def ensure_secure_dir(path: Path) -> bool:
    """Ensures `path` (and its plugin-cache ancestors) are real user-owned `0700` non-symlink directories."""
    try:
        # Check plugin-cache sub-ancestors so an attacker cannot pre-plant a symlink at CACHE_DIR.
        to_check: list[Path] = [path]
        if path != CACHE_DIR and CACHE_DIR in path.parents:
            cur = path.parent
            while cur != CACHE_DIR.parent and cur != cur.parent:
                to_check.append(cur)
                if cur == CACHE_DIR:
                    break
                cur = cur.parent
        to_check.reverse()
        for d in to_check:
            d.mkdir(parents=True, exist_ok=True, mode=0o700)
            st = os.lstat(d)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                return False
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                return False
            if (st.st_mode & 0o077) != 0:
                os.chmod(d, 0o700)
                st = os.lstat(d)
                if (st.st_mode & 0o077) != 0:
                    return False
        return True
    except OSError:
        return False


def write_secure(path: Path, text: str) -> bool:
    if not ensure_secure_dir(path.parent):
        return False
    tmp: Path | None = None
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    tmp = Path(tmp_name)
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            f.write(text)
        os.replace(tmp, path)
        return True
    except OSError:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return False


def read_secure(path: Path, max_age_s: float | None = None, *, max_bytes: int = 8 * 1024 * 1024) -> str | None:
    if not ensure_secure_dir(path.parent):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return None
        if st.st_size > max_bytes:
            return None
        if max_age_s is not None and (time.time() - st.st_mtime) > max_age_s:
            return None
        with os.fdopen(fd, "r", encoding="utf-8", errors="ignore") as f:
            fd = -1
            return f.read()
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def record_stat(rec: dict[str, Any], stats_file: Path | None = None) -> None:
    target = stats_file or STATS_FILE
    try:
        if not ensure_secure_dir(target.parent):
            return
        # Serialize append + rotation via a dedicated lockfile so atomic rotation never splits flock across inodes.
        lock_path = target.parent / f".{target.name}.lock"
        lfd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            lst = os.fstat(lfd)
            if not stat.S_ISREG(lst.st_mode) or (hasattr(os, "getuid") and lst.st_uid != os.getuid()):
                return
            fcntl.flock(lfd, fcntl.LOCK_EX)
            try:
                flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(str(target), flags, 0o600)
                try:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode) or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
                        return
                    os.write(fd, (json.dumps(rec) + "\n").encode("utf-8"))
                    st = os.fstat(fd)
                    need_rotate = st.st_size > 400_000
                finally:
                    os.close(fd)
                if need_rotate:
                    raw = read_secure(target, max_bytes=2 * 1024 * 1024)
                    if raw:
                        lines = raw.splitlines()
                        if len(lines) > STATS_MAX_LINES:
                            write_secure(target, "\n".join(lines[-STATS_KEEP_LINES:]) + "\n")
            finally:
                try:
                    fcntl.flock(lfd, fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            os.close(lfd)
    except OSError:
        pass


def save_cwd_session(
    cwd: str,
    session_id: str,
    transcript_path: str = "",
    state_dir: Path | None = None,
) -> None:
    """Bridges Hook `session_id` + `transcript_path` to MCP & CLI for cross-tool Prefix-KV cache reuse."""
    if not cwd or not session_id:
        return
    sdir = state_dir or STATE_DIR
    payload = {
        "session_id": session_id,
        "transcript_path": transcript_path,
        "cwd": cwd,
        "ts": time.time(),
    }
    write_secure(sdir / f"cwd_{cwd_hash(cwd)}.json", json.dumps(payload))


def load_cwd_session(
    cwd: str,
    max_age_s: float = 7200.0,
    state_dir: Path | None = None,
) -> dict[str, Any] | None:
    if not cwd:
        return None
    sdir = state_dir or STATE_DIR
    raw = read_secure(sdir / f"cwd_{cwd_hash(cwd)}.json", max_age_s=max_age_s)
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def tail_lines(path: Path, max_bytes: int) -> list[str]:
    """Reads up to the last `max_bytes` of a regular file without loading giant transcripts."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return []
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return []
        with os.fdopen(fd, "rb") as f:
            fd = -1
            if st.st_size > max_bytes:
                f.seek(st.st_size - max_bytes)
                raw = f.read(max_bytes)
                nl = raw.find(b"\n")
                if nl != -1:
                    raw = raw[nl + 1 :]
            else:
                raw = f.read()
        return raw.decode("utf-8", errors="ignore").splitlines()
    except OSError:
        return []
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def is_bash_file_view(cmd: str) -> bool:
    """Returns True when a Bash command is simply viewing a file (e.g. `cat CMakeLists.txt`)."""
    s = (cmd or "").strip()
    if not s or _SHELL_META_RE.search(s):
        return False
    try:
        toks = shlex.split(s)
    except ValueError:
        toks = s.split()
    if len(toks) < 2:
        return False
    exe = os.path.basename(toks[0])
    if exe in _FILE_VIEW_CMDS:
        return True
    if exe == "sed" and any(
        t == "-n" or (t.startswith("-") and "n" in t[1:] and not t.startswith("--"))
        for t in toks[1:]
    ):
        return True
    return False


def render_low_conf_preview(
    lines: list[str],
    res: dict[str, Any],
    budget: float,
    *,
    line_numbers: bool = False,
    start_line: int = 1,
) -> tuple[str, int]:
    """
    Renders a compact structural preview when Sunbeam returns `no_hits` on an explicit file view
    (`Read`, `WebFetch`, `sunbeam_focus_file`, or `Bash(cat ...)`), preventing wasted retry turns.
    """
    n_lines = len(lines)
    k = max(12, min(48, int(round(n_lines * min(max(budget, 0.10), 0.18)))))
    if k >= n_lines:
        if line_numbers:
            return "\n".join(f"{start_line + i}\u2192{ln}" for i, ln in enumerate(lines)), n_lines
        return "\n".join(lines), n_lines

    kept: set[int] = set(range(min(4, n_lines)))
    kept.update(range(max(0, n_lines - 3), n_lines))

    raw_scores = res.get("scores")
    ranked: list[int] = []
    if isinstance(raw_scores, list) and raw_scores:
        scored_rows: list[tuple[float, float, int]] = []
        for entry in raw_scores:
            if not isinstance(entry, dict):
                continue
            ln = entry.get("line")
            if not isinstance(ln, int) or not (0 <= ln < n_lines):
                continue
            ev = float(entry.get("evidence_prob") or 0.0)
            dep = float(entry.get("dependency_prob") or 0.0)
            sc = float(entry.get("score") or -10.0)
            scored_rows.append((max(ev, dep), sc, ln))
        scored_rows.sort(key=lambda r: (-r[0], -r[1], r[2]))
        ranked = [r[2] for r in scored_rows]

    if not ranked:
        ev_probs = res.get("evidence_probs")
        dep_probs = res.get("dependency_probs")
        if isinstance(ev_probs, list) and len(ev_probs) == n_lines:
            scored_rows = [
                (
                    max(
                        float(ev_probs[i] or 0.0),
                        float(dep_probs[i] or 0.0)
                        if isinstance(dep_probs, list) and i < len(dep_probs)
                        else 0.0,
                    ),
                    0.0,
                    i,
                )
                for i in range(n_lines)
            ]
            scored_rows.sort(key=lambda r: (-r[0], r[2]))
            ranked = [r[2] for r in scored_rows]

    if ranked:
        for ln in ranked:
            if len(kept) >= k:
                break
            if lines[ln].strip():
                kept.add(ln)
    else:
        rem = max(1, k - len(kept))
        step = max(1, n_lines // (rem + 1))
        for idx in range(step, n_lines, step):
            if len(kept) >= k:
                break
            kept.add(idx)

    sorted_kept = sorted(kept)
    out: list[str] = []
    prev = -1
    for ln in sorted_kept:
        gap = ln - prev - 1
        if gap > 0:
            out.append(f"... [{gap} lines omitted] ...")
        out.append(f"{start_line + ln}\u2192{lines[ln]}" if line_numbers else lines[ln])
        prev = ln
    tail_gap = n_lines - 1 - prev
    if tail_gap > 0:
        out.append(f"... [{tail_gap} lines omitted] ...")
    return "\n".join(out), len(sorted_kept)


def select_hunk_lines_from_scores(
    lines: list[str],
    scores: list[float],
    evidence_probs: list[float] | None,
    budget: float,
    hunk_radius: int = 2,
    *,
    line_numbers: bool = True,
    start_line: int = 1,
) -> tuple[str, int]:
    """Renders top-budget hunk-merged lines from `/v1/spotlight` per-question score arrays."""
    n = len(lines)
    if n == 0:
        return "", 0
    k = max(4, min(n, int(round(n * max(0.05, min(0.95, budget))))))
    if k >= n:
        if line_numbers:
            return "\n".join(f"{start_line + i}\u2192{ln}" for i, ln in enumerate(lines)), n
        return "\n".join(lines), n

    ranked = sorted(
        range(n),
        key=lambda i: (
            -(float(scores[i]) if i < len(scores) else -10.0),
            -(float(evidence_probs[i]) if evidence_probs and i < len(evidence_probs) else 0.0),
            i,
        ),
    )
    kept: set[int] = set()
    for idx in ranked:
        if len(kept) >= k:
            break
        kept.add(idx)
        for delta in range(-hunk_radius, hunk_radius + 1):
            nb = idx + delta
            if 0 <= nb < n and len(kept) < k:
                kept.add(nb)

    sorted_kept = sorted(kept)
    out: list[str] = []
    prev = -1
    for ln in sorted_kept:
        gap = ln - prev - 1
        if gap > 0:
            out.append(f"... [{gap} lines omitted] ...")
        out.append(f"{start_line + ln}\u2192{lines[ln]}" if line_numbers else lines[ln])
        prev = ln
    tail_gap = n - 1 - prev
    if tail_gap > 0:
        out.append(f"... [{tail_gap} lines omitted] ...")
    return "\n".join(out), len(sorted_kept)


def call_sunbeam_fold(
    base_url: str,
    document: str,
    query: str,
    effort: str,
    budget: float,
    session_id: str,
    timeout_s: float,
    api_key: str = "",
    *,
    include_dependencies: bool = True,
    prompt_cache: bool = True,
    fallback_to_fold: bool = True,
) -> dict[str, Any]:
    root = normalize_base_url(base_url)
    headers = request_headers(root, api_key)
    url = f"{root}/v1/fold"
    payload = {
        "document": document,
        "query": query,
        "effort": effort,
        "budget": budget,
        "include_dependencies": include_dependencies,
        "prompt_cache": prompt_cache,
        "session_id": session_id or None,
    }
    headers["Content-Type"] = "application/json"
    if session_id:
        headers["x-session-id"] = session_id

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with _HTTP_OPENER.open(req, timeout=timeout_s) as resp:
        raw = resp.read(MAX_FOLD_RESP_BYTES + 1)
        if len(raw) > MAX_FOLD_RESP_BYTES:
            raise ValueError("Sunbeam response exceeded 4 MiB safety cap")
        return json.loads(raw.decode("utf-8"))


def call_sunbeam_spotlight(
    base_url: str,
    items: list[str],
    questions: dict[str, dict[str, str]],
    effort: str,
    budget: float,
    session_id: str,
    timeout_s: float,
    api_key: str = "",
    *,
    include_dependencies: bool = True,
    prompt_cache: bool = True,
    fallback_to_fold: bool = True,
) -> dict[str, Any]:
    """
    Multi-question `/v1/spotlight` call — prefills document ONCE into Prefix-KV cache!
    Automatically falls back to `/v1/fold` on HTTP 404/405 for proxies exposing only `/v1/fold`.
    """
    root = normalize_base_url(base_url)
    headers = request_headers(root, api_key)
    payload = {
        "items": items,
        "questions": questions,
        "thinking": effort,
        "budget": budget,
        "include_dependencies": include_dependencies,
        "prompt_cache": prompt_cache,
        "session_id": session_id or None,
    }
    headers["Content-Type"] = "application/json"
    if session_id:
        headers["x-session-id"] = session_id
    body_bytes = json.dumps(payload).encode("utf-8")

    suffixes = ("/v1/spotlight", "/v1/fold") if fallback_to_fold else ("/v1/spotlight",)
    for suffix in suffixes:
        req = urllib.request.Request(
            f"{root}{suffix}",
            data=body_bytes,
            headers=headers,
            method="POST",
        )
        try:
            with _HTTP_OPENER.open(req, timeout=timeout_s) as resp:
                raw = resp.read(MAX_FOLD_RESP_BYTES + 1)
                if len(raw) > MAX_FOLD_RESP_BYTES:
                    raise ValueError("Sunbeam response exceeded 4 MiB safety cap")
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if fallback_to_fold and suffix == "/v1/spotlight" and exc.code in (404, 405):
                if exc.fp is not None:
                    exc.close()
                continue
            raise
    raise ValueError("Sunbeam spotlight request failed.")
