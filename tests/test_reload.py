#!/usr/bin/env python3
"""Unit & integration tests for Sunbeam v0.5.0 Zero-Wrapper Instant Reload, Fork-Restore,
PreCompact Manual Replacement, Proactive Stop Auto-Compact, and Chunk-Fold Cache."""
from __future__ import annotations

import http.server
import io
import json
import os
import shutil
import socketserver
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import sunbeam_cli  # noqa: E402
import sunbeam_client  # noqa: E402
import sunbeam_config  # noqa: E402
import sunbeam_hook  # noqa: E402
import sunbeam_reload  # noqa: E402
import sunbeam_shake  # noqa: E402


class _CountingFoldServer:
    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.fold_calls = 0
        self.srv = None
        self.thread = None
        self.url = ""

    def __enter__(self):
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def do_GET(self):
                if self.path == "/health":
                    body = json.dumps({"status": "ok", "model": "mock-sunbeam", "backend": "mock"}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                parent.fold_calls += 1
                if parent.fail:
                    self.send_response(503)
                    self.end_headers()
                    return
                req = json.loads(raw.decode("utf-8"))
                doc = str(req.get("document") or "")
                lines = doc.splitlines()
                kept = lines[: max(2, len(lines) // 8)]
                body = json.dumps(
                    {
                        "folded_document": "\n".join(kept),
                        "n_lines": len(lines),
                        "n_kept": len(kept),
                        "abstention_tier": "hit",
                        "latency_ms": 12.5,
                        "tokens_in": max(10, len(doc) // 4),
                        "cached_tokens": 0,
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

        self.srv = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        port = self.srv.server_address[1]
        self.url = f"http://127.0.0.1:{port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *args):
        if self.srv:
            self.srv.shutdown()
            self.srv.server_close()


def _make_large_transcript(proj_dir: Path, sid: str, *, model: str = "claude-opus-4-7[1m]", input_tokens: int = 700_000, lines_per_turn: int = 900) -> Path:
    p = proj_dir / f"{sid}.jsonl"
    rows = []
    prev = None
    for t in range(5):
        u_id = str(uuid.uuid4())
        a_id = str(uuid.uuid4())
        n_ln = 10 if t == 4 else lines_per_turn
        big_text = "\n".join(f"line {i}: important_symbol_{t}_{i} = {i * 3} # detail payload text" for i in range(n_ln))
        rows.append(
            {
                "type": "user",
                "uuid": u_id,
                "parentUuid": prev,
                "sessionId": sid,
                "cwd": "/tmp/demo",
                "isSidechain": False,
                "timestamp": f"2026-12-23T08:0{t}:00.000Z",
                "message": {"role": "user", "content": f"Turn {t}: inspect module_{t}.py and fix error {t}"},
            }
        )
        rows.append(
            {
                "type": "assistant",
                "uuid": a_id,
                "parentUuid": u_id,
                "sessionId": sid,
                "cwd": "/tmp/demo",
                "isSidechain": False,
                "timestamp": f"2026-12-23T08:0{t}:01.000Z",
                "message": {
                    "role": "assistant",
                    "model": model,
                    "usage": {"input_tokens": input_tokens if t == 4 else 50_000, "output_tokens": 500},
                    "content": [{"type": "text", "text": big_text}],
                },
            }
        )
        prev = a_id
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return p


class TestSunbeamReloadV05(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.tmp = Path(self.td.name)
        self.cfg_path = self.tmp / "config.json"
        self.state_dir = self.tmp / "state"
        self.lock_dir = self.tmp / "locks"
        self.backup_dir = self.tmp / "backups"
        self.proj_root = self.tmp / "projects"
        self.proj_dir = self.proj_root / "-tmp-demo"
        self.proj_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

        self.orig_env = dict(os.environ)
        for k in list(os.environ):
            if k.startswith(("SUNBEAM_", "CLAUDE_PLUGIN_OPTION_", "HC_TERMINAL", "TMUX", "KITTY_", "WEZTERM_", "CLAUDE_AUTOCOMPACT")):
                os.environ.pop(k, None)
        os.environ["SUNBEAM_CONFIG_PATH"] = str(self.cfg_path)

        self.patches = [
            mock.patch.object(sunbeam_client, "STATE_DIR", self.state_dir),
            mock.patch.object(sunbeam_client, "LOCK_DIR", self.lock_dir),
            mock.patch.object(sunbeam_client, "BACKUP_DIR", self.backup_dir),
            mock.patch.object(sunbeam_client, "STATS_FILE", self.state_dir / "stats.jsonl"),
            mock.patch.object(sunbeam_reload, "STATE_DIR", self.state_dir),
            mock.patch.object(sunbeam_reload, "LOCK_DIR", self.lock_dir),
            mock.patch.object(sunbeam_shake, "STATE_DIR", self.state_dir),
            mock.patch.object(sunbeam_shake, "LOCK_DIR", self.lock_dir),
            mock.patch.object(sunbeam_shake, "BACKUP_DIR", self.backup_dir),
            mock.patch.object(sunbeam_shake, "CLAUDE_PROJECTS_DIR", self.proj_root),
            mock.patch.object(sunbeam_shake, "_FOLD_CACHE_DIR", self.state_dir / "fold_cache"),
            mock.patch.object(sunbeam_hook, "STATE_DIR", self.state_dir),
            mock.patch.object(sunbeam_hook, "LOCK_DIR", self.lock_dir),
            mock.patch.object(sunbeam_cli, "STATS_FILE", self.state_dir / "stats.jsonl"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        os.environ.clear()
        os.environ.update(self.orig_env)
        self.td.cleanup()

    def test_backend_detection_priority_and_strict_env_validation(self):
        # Malicious values must be rejected!
        os.environ["HC_TERMINAL_ID"] = "t1; rm -rf /"
        os.environ["TMUX"] = "/tmp/tmux-501/default,123,0"
        os.environ["TMUX_PANE"] = "%1; evil"
        os.environ["KITTY_WINDOW_ID"] = "1;evil"
        os.environ["WEZTERM_PANE"] = "2;evil"
        os.environ["SUNBEAM_RELOAD_SENTINEL"] = "/etc/passwd"
        with mock.patch("shutil.which", return_value="/usr/bin/fake"):
            be = sunbeam_reload.detect_reload_backend()
            self.assertEqual(be["kind"], "none")

        # Valid sentinel inside STATE_DIR works when no Tier-1 multiplexer exists
        valid_sent = self.state_dir / "reload_12345_99.json"
        os.environ["SUNBEAM_RELOAD_SENTINEL"] = str(valid_sent)
        with mock.patch("shutil.which", return_value="/usr/bin/fake"):
            be = sunbeam_reload.detect_reload_backend()
            self.assertEqual(be["kind"], "shell_wrapper")
            self.assertFalse(be["in_place"])

        # WezTerm > shell_wrapper, Kitty > WezTerm, tmux > Kitty, hc > tmux
        os.environ["WEZTERM_PANE"] = "4"
        with mock.patch("shutil.which", return_value="/usr/bin/fake"):
            self.assertEqual(sunbeam_reload.detect_reload_backend()["kind"], "wezterm")
        # Kitty requires BOTH KITTY_WINDOW_ID and KITTY_LISTEN_ON!
        os.environ["KITTY_WINDOW_ID"] = "7"
        with mock.patch("shutil.which", return_value="/usr/bin/fake"):
            self.assertEqual(sunbeam_reload.detect_reload_backend()["kind"], "wezterm")
        os.environ["KITTY_LISTEN_ON"] = "unix:/tmp/kitty-1"
        with mock.patch("shutil.which", return_value="/usr/bin/fake"):
            self.assertEqual(sunbeam_reload.detect_reload_backend()["kind"], "kitty")
        os.environ["TMUX_PANE"] = "%12"
        with mock.patch("shutil.which", return_value="/usr/bin/fake"):
            self.assertEqual(sunbeam_reload.detect_reload_backend()["kind"], "tmux")
        os.environ["HC_TERMINAL_ID"] = "t4z"
        with mock.patch("shutil.which", return_value="/usr/bin/fake"):
            be = sunbeam_reload.detect_reload_backend()
            self.assertEqual(be["kind"], "hc")
            self.assertTrue(be["in_place"])

    def test_auto_compact_threshold_20pct_below_and_user_overrides(self):
        cfg, _ = sunbeam_config.load_effective_config()
        self.assertTrue(cfg["auto_reload"])
        self.assertTrue(cfg["replace_manual_compact"])
        self.assertTrue(cfg["auto_compact_proactive"])
        self.assertEqual(cfg["auto_compact_below_pct"], 20)

        # Default 200k window -> 167k autocompact -> 20% below = 133,600
        t200 = sunbeam_reload.compute_auto_compact_threshold(cfg, cwd="/tmp/unknown")
        self.assertEqual(t200["context_window"], 200_000)
        self.assertEqual(t200["autocompact_window"], 167_000)
        self.assertEqual(t200["trigger_tokens"], 133_600)

        # 1M context via cached statusLine hint -> 835k autocompact -> 20% below = 668,000
        sunbeam_reload.save_context_window_hint("/tmp/demo", 1_000_000)
        t1m = sunbeam_reload.compute_auto_compact_threshold(cfg, cwd="/tmp/demo")
        self.assertEqual(t1m["context_window"], 1_000_000)
        self.assertEqual(t1m["autocompact_window"], 835_000)
        self.assertEqual(t1m["trigger_tokens"], 668_000)

        # User updates margin to 10% below autocompact -> 751,500
        sunbeam_config.update_setting("auto_compact_below_pct", "10")
        cfg2, _ = sunbeam_config.load_effective_config()
        t10 = sunbeam_reload.compute_auto_compact_threshold(cfg2, cwd="/tmp/demo")
        self.assertEqual(t10["trigger_tokens"], 751_500)

        # User sets explicit token override -> 500k
        sunbeam_config.update_setting("auto_compact_tokens", "500k")
        cfg3, _ = sunbeam_config.load_effective_config()
        t_exp = sunbeam_reload.compute_auto_compact_threshold(cfg3, cwd="/tmp/demo")
        self.assertEqual(t_exp["trigger_tokens"], 500_000)

        # Edge cases: below_pct=0, inf/nan env override, small 64k window, per-session hint isolation, foo-1mini
        sunbeam_config.update_setting("auto_compact_tokens", "0")
        sunbeam_config.update_setting("auto_compact_below_pct", "0")
        cfg4, _ = sunbeam_config.load_effective_config()
        os.environ["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] = "inf"
        t0 = sunbeam_reload.compute_auto_compact_threshold(cfg4, cwd="/tmp/demo")
        self.assertEqual(t0["trigger_source"], "at autocompact window")
        self.assertEqual(t0["trigger_tokens"], t0["autocompact_window"])
        os.environ.pop("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", None)

        # Small 64k window must NEVER clamp autocompact_window above ctx_window!
        sid_small = str(uuid.uuid4())
        sunbeam_reload.save_context_window_hint("/tmp/demo", 64_000, session_id=sid_small)
        tsm = sunbeam_reload.compute_auto_compact_threshold(cfg4, cwd="/tmp/demo", session_id=sid_small)
        self.assertEqual(tsm["context_window"], 64_000)
        self.assertLessEqual(tsm["autocompact_window"], 64_000)
        self.assertLessEqual(tsm["trigger_tokens"], tsm["autocompact_window"])

        # Model substring `foo-1mini` must NOT false-positive as 1M, and sidechain must be ignored!
        sid_mini = str(uuid.uuid4())
        tp_mini = self.proj_dir / f"{sid_mini}.jsonl"
        tp_mini.write_text(
            "\n".join([
                "[]",  # non-dict JSON line must not crash!
                json.dumps({"type": "assistant", "isSidechain": False, "message": {"model": "foo-1mini"}}),
                json.dumps({"type": "assistant", "isSidechain": True, "message": {"model": "claude-opus-4-7[1m]"}}),
            ]) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(sunbeam_reload._infer_context_window_from_transcript(str(tp_mini)), 200_000)

    def test_fork_restore_active_session_and_chunk_fold_cache(self):
        with _CountingFoldServer() as srv:
            os.environ["SUNBEAM_URL"] = srv.url
            sid = str(uuid.uuid4())
            tp = _make_large_transcript(self.proj_dir, sid)

            # 1) Chunk-fold cache: two identical compacts only hit Sunbeam server once!
            r1 = sunbeam_shake.compact_session(tp, keep_recent_turns=1)
            calls_after_first = srv.fold_calls
            self.assertGreater(calls_after_first, 0)
            self.assertTrue(r1["ok"])
            r2 = sunbeam_shake.compact_session(tp, keep_recent_turns=1)
            self.assertTrue(r2["ok"])
            self.assertEqual(srv.fold_calls, calls_after_first)
            # Verify custom-title present in fork JSONL
            fork_lines = Path(r1["fork_path"]).read_text(encoding="utf-8").splitlines()
            self.assertTrue(any('"type":"custom-title"' in ln for ln in fork_lines))

            # 2) Save a real backup, then fork-restore the ACTIVE session cleanly!
            orig_bytes = tp.read_bytes()
            bak = sunbeam_shake._save_backup(tp, sid, orig_bytes, {"folded_blocks": 3, "est_tokens_saved": 12000})
            self.assertIsNotNone(bak)

            # Active session restore via CLI/hook uses as_fork=True and triggers reload!
            with mock.patch.object(
                sunbeam_cli,
                "schedule_reload",
                return_value={"scheduled": True, "backend": "hc", "in_place": True, "copied": False, "label": "Herdr (hc:t4z) in-place"},
            ) as m_rel:
                text, rc = sunbeam_cli.render_restore(
                    [sid],
                    width=70,
                    color_mode="never",
                    active_session_id=sid,
                    forbid_force=True,
                    allow_reload=True,
                )
                self.assertEqual(rc, 0, msg=text)
                self.assertIn("FORK", text)
                self.assertIn("Herdr (hc:t4z) in-place", text)
                self.assertTrue(m_rel.called)
                new_fork_sid = m_rel.call_args.args[0]
                self.assertNotEqual(new_fork_sid, sid)
                fork_file = self.proj_dir / f"{new_fork_sid}.jsonl"
                self.assertTrue(fork_file.is_file())
                # Original file was NOT modified!
                self.assertEqual(tp.read_bytes(), orig_bytes)
                # Every row in fork has rewritten sessionId
                for ln in fork_file.read_text(encoding="utf-8").splitlines():
                    obj = json.loads(ln)
                    if "sessionId" in obj:
                        self.assertEqual(obj["sessionId"], new_fork_sid)

    def test_precompact_manual_replacement_and_fail_open(self):
        sid = str(uuid.uuid4())
        tp = _make_large_transcript(self.proj_dir, sid)
        os.environ["TMUX"] = "/tmp/tmux-501/default,1,0"
        os.environ["TMUX_PANE"] = "%3"

        with _CountingFoldServer() as srv:
            os.environ["SUNBEAM_URL"] = srv.url
            with mock.patch("shutil.which", return_value="/usr/bin/tmux"), mock.patch.object(
                sunbeam_reload,
                "schedule_reload",
                return_value={"scheduled": True, "backend": "tmux", "in_place": True, "copied": False, "label": "tmux (%3) in-place"},
            ) as m_rel:
                buf = io.StringIO()
                with mock.patch.object(sys, "stderr", buf):
                    rc = sunbeam_hook.handle_pre_compact(
                        {
                            "trigger": "manual",
                            "session_id": sid,
                            "transcript_path": str(tp),
                            "custom_instructions": "focus on auth",
                        }
                    )
                self.assertEqual(rc, 2)
                self.assertTrue(m_rel.called)
                self.assertIn("Sunbeam Instant Compact", buf.getvalue())

                # trigger == "auto" must NOT return 2 (never interrupts mid-turn!)
                m_rel.reset_mock()
                rc_auto = sunbeam_hook.handle_pre_compact(
                    {"trigger": "auto", "session_id": sid, "transcript_path": str(tp)}
                )
                self.assertEqual(rc_auto, 0)
                self.assertFalse(m_rel.called)

                # `/compact --native` 1-shot escape hatch must return 0 (runs native LLM /compact!)
                m_rel.reset_mock()
                rc_nat = sunbeam_hook.handle_pre_compact(
                    {
                        "trigger": "manual",
                        "session_id": sid,
                        "transcript_path": str(tp),
                        "custom_instructions": "--native focus on architecture",
                    }
                )
                self.assertEqual(rc_nat, 0)
                self.assertFalse(m_rel.called)

                # Normal phrase containing "native" (e.g. "react native bug") must NOT falsely trigger bypass!
                m_rel.reset_mock()
                with mock.patch.object(sys, "stderr", io.StringIO()):
                    rc_rn = sunbeam_hook.handle_pre_compact(
                        {
                            "trigger": "manual",
                            "session_id": sid,
                            "transcript_path": str(tp),
                            "custom_instructions": "preserve the react native build error",
                        }
                    )
                self.assertEqual(rc_rn, 2)
                self.assertTrue(m_rel.called)

                # Unshrinkable session (tiny earlier turns, giant last 3 turns) fails open (<12% savings)
                sid_bigtail = str(uuid.uuid4())
                tp_bigtail = _make_large_transcript(self.proj_dir, sid_bigtail, lines_per_turn=5)
                before_bt = set(self.proj_dir.glob("*.jsonl"))
                m_rel.reset_mock()
                rc_bt = sunbeam_hook.handle_pre_compact(
                    {"trigger": "manual", "session_id": sid_bigtail, "transcript_path": str(tp_bigtail)}
                )
                self.assertEqual(rc_bt, 0)
                self.assertFalse(m_rel.called)
                # Orphan fork must be cleaned up on fail-open
                self.assertEqual(set(self.proj_dir.glob("*.jsonl")), before_bt)

        # Offline server must fail open (return 0) so native /compact still works!
        with _CountingFoldServer(fail=True) as dead_srv:
            os.environ["SUNBEAM_URL"] = dead_srv.url
            with mock.patch("shutil.which", return_value="/usr/bin/tmux"):
                rc_dead = sunbeam_hook.handle_pre_compact(
                    {"trigger": "manual", "session_id": sid, "transcript_path": str(tp)}
                )
                self.assertEqual(rc_dead, 0)

    def test_stop_hook_proactive_autocompact_threshold_cooldown_and_guards(self):
        sid = str(uuid.uuid4())
        # 700k tokens on 1M model -> exceeds 668k (20% below 835k autocompact window)!
        tp = _make_large_transcript(self.proj_dir, sid, model="claude-opus-4-7[1m]", input_tokens=700_000)
        os.environ["HC_TERMINAL_ID"] = "t4z"

        with _CountingFoldServer() as srv:
            os.environ["SUNBEAM_URL"] = srv.url
            with mock.patch("shutil.which", return_value="/usr/bin/hc"), mock.patch.object(
                sunbeam_reload,
                "schedule_reload",
                return_value={"scheduled": True, "backend": "hc", "in_place": True, "copied": False, "label": "Herdr (hc:t4z) in-place"},
            ) as m_rel:
                # stop_hook_active=True must be skipped
                self.assertFalse(
                    sunbeam_hook.handle_stop(
                        {"session_id": sid, "transcript_path": str(tp), "cwd": "/tmp/demo", "stop_hook_active": True}
                    )
                )
                self.assertEqual(srv.fold_calls, 0)

                # Live trigger above 668k fires cleanly and returns systemMessage toast!
                fired = sunbeam_hook.handle_stop(
                    {"session_id": sid, "transcript_path": str(tp), "cwd": "/tmp/demo", "stop_hook_active": False}
                )
                self.assertIsInstance(fired, dict)
                self.assertIn("systemMessage", fired)
                self.assertTrue(m_rel.called)
                new_sid = m_rel.call_args.args[0]

                # Seeded cooldown on BOTH old and new session prevents chained re-compact!
                self.assertTrue((self.state_dir / f"autocompact_cd_{sunbeam_client.session_hash(new_sid)}.json").is_file())
                m_rel.reset_mock()
                fired_again = sunbeam_hook.handle_stop(
                    {"session_id": sid, "transcript_path": str(tp), "cwd": "/tmp/demo", "stop_hook_active": False}
                )
                self.assertIsNone(fired_again)
                self.assertFalse(m_rel.called)

                # Copied tail rows in compacted fork must NOT carry stale 700k usage!
                fork_file = self.proj_dir / f"{new_sid}.jsonl"
                self.assertTrue(fork_file.is_file())
                est_after = sunbeam_hook.estimate_context_tokens({"transcript_path": str(fork_file)})
                self.assertLess(est_after, 100_000)

            # Tiny message content with inflated usage must abort AND clean up orphan fork!
            sid_tiny = str(uuid.uuid4())
            tp_tiny = _make_large_transcript(self.proj_dir, sid_tiny, model="claude-opus-4-7[1m]", input_tokens=750_000, lines_per_turn=20)
            before_files = set(self.proj_dir.glob("*.jsonl"))
            with mock.patch("shutil.which", return_value="/usr/bin/hc"):
                self.assertIsNone(
                    sunbeam_hook.handle_stop({"session_id": sid_tiny, "transcript_path": str(tp_tiny), "cwd": "/tmp/demo"})
                )
            self.assertEqual(set(self.proj_dir.glob("*.jsonl")), before_files)

            # Tier-1 Shake-first on Stop: when bulky old tool dumps are >=20% & >=40k savable,
            # auto-shake runs FIRST (0 conversation turns dropped!) instead of compact_session!
            sid_sh = str(uuid.uuid4())
            tp_sh = self.proj_dir / f"{sid_sh}.jsonl"
            sh_rows = []
            prev = None
            for t in range(5):
                u_id, a_id, tr_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
                tu_id = f"toolu_{t}"
                sh_rows.append({
                    "type": "user", "uuid": u_id, "parentUuid": prev, "sessionId": sid_sh, "cwd": "/tmp/demo",
                    "isSidechain": False, "timestamp": f"2026-12-23T08:1{t}:00.000Z",
                    "message": {"role": "user", "content": f"Inspect big log {t}"},
                })
                sh_rows.append({
                    "type": "assistant", "uuid": a_id, "parentUuid": u_id, "sessionId": sid_sh, "cwd": "/tmp/demo",
                    "isSidechain": False, "timestamp": f"2026-12-23T08:1{t}:01.000Z",
                    "message": {
                        "role": "assistant", "model": "claude-opus-4-7[1m]",
                        "usage": {"input_tokens": 700_000 if t == 4 else 100_000, "output_tokens": 200},
                        "content": [{"type": "tool_use", "id": tu_id, "name": "Bash", "input": {"command": f"cat log_{t}.txt"}}],
                    },
                })
                huge_log = "\n".join(f"2026-12-23 log line {i}: verbose diagnostic output for module_{t}" for i in range(6000)) if t < 2 else "short ok"
                sh_rows.append({
                    "type": "user", "uuid": tr_id, "parentUuid": a_id, "sessionId": sid_sh, "cwd": "/tmp/demo",
                    "isSidechain": False, "timestamp": f"2026-12-23T08:1{t}:02.000Z",
                    "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tu_id, "content": huge_log}]},
                })
                prev = tr_id
            tp_sh.write_text("\n".join(json.dumps(r) for r in sh_rows) + "\n", encoding="utf-8")
            with mock.patch("shutil.which", return_value="/usr/bin/hc"), mock.patch.object(
                sunbeam_reload,
                "schedule_reload",
                return_value={"scheduled": True, "backend": "hc", "in_place": True, "copied": False, "label": "Herdr (hc:t4z) in-place"},
            ) as m_sh_rel:
                out_sh = sunbeam_hook.handle_stop(
                    {"session_id": sid_sh, "transcript_path": str(tp_sh), "cwd": "/tmp/demo", "stop_hook_active": False}
                )
                self.assertIsInstance(out_sh, dict)
                self.assertIn("Sunbeam Auto-Shake", out_sh["systemMessage"])
                self.assertIn("0 turns dropped", out_sh["systemMessage"])
                self.assertTrue(m_sh_rel.called)

            # Verify OMP-parity compact_max_chars defaults (256k balanced, k/m coercion up to 1M)
            cfg_def, _ = sunbeam_config.load_effective_config()
            self.assertEqual(cfg_def["compact_max_chars"], 256_000)
            self.assertEqual(cfg_def["compact_keep_recent_turns"], 3)
            self.assertEqual(sunbeam_config.coerce_value("compact_max_chars", "400k"), 400_000)

            # Without Tier-1 in-place backend (e.g. only shell_wrapper), Stop NEVER kills Claude!
            os.environ.pop("HC_TERMINAL_ID", None)
            os.environ["SUNBEAM_RELOAD_SENTINEL"] = str(self.state_dir / "reload_999.json")
            sid2 = str(uuid.uuid4())
            tp2 = _make_large_transcript(self.proj_dir, sid2, model="claude-opus-4-7[1m]", input_tokens=750_000)
            self.assertIsNone(
                sunbeam_hook.handle_stop({"session_id": sid2, "transcript_path": str(tp2), "cwd": "/tmp/demo"})
            )

    def test_shell_wrapper_install_uninstall_arg_filter_and_session_end_handoff(self):
        rc_file = self.tmp / ".zshrc"
        rc_file.write_text("# existing user config\nexport FOO=bar\n", encoding="utf-8")
        wp = self.tmp / "shell_reload.sh"

        ok, _ = sunbeam_reload.install_shell_wrapper(rc_path=rc_file, wrapper_path=wp)
        self.assertTrue(ok)
        self.assertTrue(wp.is_file())
        self.assertTrue(sunbeam_reload.shell_wrapper_installed(rc_path=rc_file))
        # Idempotent second install does not duplicate line
        ok2, _ = sunbeam_reload.install_shell_wrapper(rc_path=rc_file, wrapper_path=wp)
        self.assertTrue(ok2)
        rc_txt = rc_file.read_text(encoding="utf-8")
        self.assertEqual(rc_txt.count("# sunbeam-claude-reload"), 1)
        self.assertIn("export FOO=bar", rc_txt)

        # Clean uninstall restores rc and deletes wrapper script
        ok3, _ = sunbeam_reload.uninstall_shell_wrapper(rc_path=rc_file, wrapper_path=wp)
        self.assertTrue(ok3)
        self.assertFalse(wp.exists())
        self.assertFalse(sunbeam_reload.shell_wrapper_installed(rc_path=rc_file))
        self.assertIn("export FOO=bar", rc_file.read_text(encoding="utf-8"))

        # Flag preservation strips old session/prompt args (incl bare -r!) but keeps flags!
        kept = sunbeam_reload.filter_claude_args(
            [
                "-r",
                "--model", "opus",
                "-n", "work-session",
                "--resume", "old-uuid",
                "--continue",
                "--fork-session",
                "--permission-mode=acceptEdits",
                "--add-dir", "/tmp/a",
                "--dangerously-skip-permissions",
                "initial prompt text to drop",
            ]
        )
        self.assertEqual(
            kept,
            [
                "--model", "opus",
                "-n", "work-session",
                "--permission-mode=acceptEdits",
                "--add-dir", "/tmp/a",
                "--dangerously-skip-permissions",
            ],
        )
        with self.assertRaises(ValueError):
            sunbeam_reload.filter_claude_args(["--unknown-flag-xyz", "ambiguous-val"])

        # Generated shell_reload.sh uses STATE_DIR so _validate_sentinel_path ACCEPTS it,
        # and passes bash -n / zsh -n syntax checks!
        script_txt = sunbeam_reload._shell_reload_script_content(Path(sunbeam_reload.__file__), state_dir=self.state_dir)
        self.assertIn(str(self.state_dir.resolve()), script_txt)
        sent_from_script = self.state_dir / "reload_123_1700000000_42.json"
        self.assertIsNotNone(sunbeam_reload._validate_sentinel_path(str(sent_from_script)))
        sh_check = self.tmp / "check.sh"
        sh_check.write_text(script_txt, encoding="utf-8")
        for sh_bin in ("/bin/bash", "/bin/zsh"):
            if Path(sh_bin).exists():
                import subprocess as _sp
                r_syn = _sp.run([sh_bin, "-n", str(sh_check)], capture_output=True, text=True)
                self.assertEqual(r_syn.returncode, 0, msg=f"{sh_bin} -n failed: {r_syn.stderr}")
                # Runtime test under `set -u`: empty `_sb_kept` must NOT pass bogus "" arg, and spaces must survive!
                probe = (
                    "set -u; "
                    "_sb_kept=(); "
                    'if [ "${#_sb_kept[@]}" -gt 0 ]; then printf "%s|" "${_sb_kept[@]}" --resume abc; else printf "%s|" --resume abc; fi; '
                    'printf "\\n"; '
                    '_sb_kept=("--add-dir" "/tmp/my dir"); '
                    'if [ "${#_sb_kept[@]}" -gt 0 ]; then printf "%s|" "${_sb_kept[@]}" --resume abc; else printf "%s|" --resume abc; fi'
                )
                r_rt = _sp.run([sh_bin, "-c", probe], capture_output=True, text=True)
                self.assertEqual(r_rt.returncode, 0, msg=f"{sh_bin} runtime failed: {r_rt.stderr}")
                out_lines = r_rt.stdout.splitlines()
                self.assertEqual(out_lines[0], "--resume|abc|")
                self.assertEqual(out_lines[1], "--add-dir|/tmp/my dir|--resume|abc|")

        # StatusLine caches per-session context_window_size cleanly
        import sunbeam_statusline
        sid_sl = str(uuid.uuid4())
        sunbeam_statusline.render_sunbeam_segment(
            {"session_id": sid_sl, "cwd": "/tmp/demo", "context_window": {"context_window_size": 1_000_000}},
            columns=100,
            use_color=False,
        )
        self.assertEqual(sunbeam_reload.load_context_window_hint(session_id=sid_sl), 1_000_000)

        # _run_dispatch falls back to clipboard when backend exits non-zero or PID mismatch occurs,
        # and uses raw `hc keys` (NEVER bracketed-pasted / `<hc>`-wrapped `hc send`) on Herdr!
        import argparse as _ap
        fake_sid = str(uuid.uuid4()).upper()
        fake_sid_low = fake_sid.lower()
        ns = _ap.Namespace(
            backend="hc",
            target="t4z",
            session_id=fake_sid,
            wait_hook_pid=0,
            claude_pid=999999,
            claude_lstart="Wed Dec 23 17:00:00 2026",
        )
        # Verify _hc_resume_keys lowercases UUID and maps spaces to "space"
        hc_keys_toks = sunbeam_reload._hc_resume_keys(fake_sid)
        self.assertEqual(hc_keys_toks[:8], ["/", "r", "e", "s", "u", "m", "e", "space"])
        self.assertEqual("".join(hc_keys_toks[8:]), fake_sid_low)

        with mock.patch("time.sleep"), mock.patch.object(sunbeam_reload, "_verify_claude_identity", return_value=None), mock.patch.object(
            sunbeam_reload, "copy_to_clipboard", return_value=True
        ) as m_clip:
            self.assertEqual(sunbeam_reload._run_dispatch(ns), 0)
            m_clip.assert_called_once_with(f"/resume {fake_sid_low}")

        hc_get_ok = mock.Mock(
            returncode=0,
            stdout=json.dumps({"state": "live", "foreground": {"pid": 999999}, "status": {"state": "idle"}}),
            stderr="",
        )
        hc_keys_fail = mock.Mock(returncode=1, stdout="", stderr="keys failed")
        with mock.patch("time.sleep"), mock.patch.object(
            sunbeam_reload, "_verify_claude_identity", return_value={"tty": "ttys001"}
        ), mock.patch("shutil.which", return_value="/usr/bin/hc"), mock.patch(
            "subprocess.run", side_effect=[hc_get_ok, hc_keys_fail]
        ) as m_hc_run, mock.patch.object(sunbeam_reload, "copy_to_clipboard", return_value=True) as m_clip2:
            self.assertEqual(sunbeam_reload._run_dispatch(ns), 1)
            m_clip2.assert_called_once_with(f"/resume {fake_sid_low}")
            # Second call MUST be `hc keys`, NEVER `hc send`!
            self.assertEqual(m_hc_run.call_args_list[1].args[0][:3], ["/usr/bin/hc", "keys", "t4z"])

        # Happy path: `hc get` idle -> `hc keys <t> / r e s u m e space <uuid...>` -> `hc keys <t> enter`
        hc_keys_ok = mock.Mock(returncode=0, stdout="keys sent", stderr="")
        with mock.patch("time.sleep"), mock.patch.object(
            sunbeam_reload, "_verify_claude_identity", return_value={"tty": "ttys001"}
        ), mock.patch("shutil.which", return_value="/usr/bin/hc"), mock.patch(
            "subprocess.run", side_effect=[hc_get_ok, hc_keys_ok, hc_keys_ok]
        ) as m_hc_ok, mock.patch.object(sunbeam_reload, "copy_to_clipboard") as m_clip_no:
            self.assertEqual(sunbeam_reload._run_dispatch(ns), 0)
            m_clip_no.assert_not_called()
            self.assertEqual(m_hc_ok.call_args_list[0].args[0], ["/usr/bin/hc", "get", "--json", "t4z"])
            self.assertEqual(m_hc_ok.call_args_list[1].args[0][:11], ["/usr/bin/hc", "keys", "t4z", "/", "r", "e", "s", "u", "m", "e", "space"])
            self.assertEqual(m_hc_ok.call_args_list[2].args[0], ["/usr/bin/hc", "keys", "t4z", "enter"])
            last_rec = json.loads((self.state_dir / "last_reload.json").read_text(encoding="utf-8"))
            self.assertTrue(last_rec["ok"])
            self.assertEqual(last_rec["stage"], "hc_keys_ok")

        # Foreground PID mismatch in `hc get` must abort safely and copy to clipboard!
        hc_get_wrong_pid = mock.Mock(
            returncode=0,
            stdout=json.dumps({"state": "live", "foreground": {"pid": 12345}, "status": {"state": "idle"}}),
            stderr="",
        )
        with mock.patch("time.sleep"), mock.patch.object(
            sunbeam_reload, "_verify_claude_identity", return_value={"tty": "ttys001"}
        ), mock.patch("shutil.which", return_value="/usr/bin/hc"), mock.patch(
            "subprocess.run", return_value=hc_get_wrong_pid
        ), mock.patch.object(sunbeam_reload, "copy_to_clipboard", return_value=True) as m_clip_pid:
            self.assertEqual(sunbeam_reload._run_dispatch(ns), 0)
            m_clip_pid.assert_called_once_with(f"/resume {fake_sid_low}")

        # CLI mutually exclusive --reload + --no-reload rejected, /sunbeam:reload local command & responsive box widths
        _, rc_mx = sunbeam_cli.render_compact(["--reload", "--no-reload"], color_mode="never")
        self.assertEqual(rc_mx, 2)
        for w in (48, 70, 100):
            txt, rc_r = sunbeam_cli.render_reload_cmd(["status"], width=w, color_mode="never")
            self.assertEqual(rc_r, 0)
            for ln in txt.splitlines():
                self.assertEqual(len(ln), w, msg=f"reload status width mismatch at w={w}: {ln!r}")

        r_local = sunbeam_hook.handle_prompt({"session_id": str(uuid.uuid4()), "prompt": "/sunbeam:reload status", "cwd": "/tmp/demo"})
        self.assertIs(r_local["continue"], False)
        self.assertIn("Sunbeam Instant Reload", r_local["stopReason"])

        # Endpoint URL & API key isolation in fold cache key
        k_a = sunbeam_shake._fold_cache_key("doc", "q", 0.2, "high", 1200, endpoint_url="https://a.example", api_key="k1")
        k_b = sunbeam_shake._fold_cache_key("doc", "q", 0.2, "high", 1200, endpoint_url="https://b.example", api_key="k1")
        k_c = sunbeam_shake._fold_cache_key("doc", "q", 0.2, "high", 1200, endpoint_url="https://a.example", api_key="k2")
        self.assertNotEqual(k_a, k_b)
        self.assertNotEqual(k_a, k_c)

        # estimate_context_tokens ignores isSidechain & stops at compact_boundary
        sid_sc = str(uuid.uuid4())
        tp_sc = self.proj_dir / f"{sid_sc}.jsonl"
        tp_sc.write_text(
            "\n".join([
                json.dumps({"type": "assistant", "isSidechain": False, "message": {"usage": {"input_tokens": 500_000}}}),
                json.dumps({"type": "system", "subtype": "compact_boundary", "compactMetadata": {"postTokens": 12_345}}),
                json.dumps({"type": "assistant", "isSidechain": True, "message": {"usage": {"input_tokens": 99_999}}}),
            ]) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(sunbeam_hook.estimate_context_tokens({"transcript_path": str(tp_sc)}), 12_345)

        # TUI v0.5.0 settings toggles work cleanly
        import sunbeam_tui
        st = sunbeam_tui.TuiState()
        st.refresh(probe=False)
        for act in ("toggle_auto_reload", "toggle_replace_compact", "toggle_auto_compact", "cycle_below_pct"):
            sunbeam_tui.execute_action(st, act, None)
            self.assertEqual(st.message_kind, "ok")

        # Reload handoff marker suppresses redundant SessionEnd exit-shake
        sid = str(uuid.uuid4())
        tp = _make_large_transcript(self.proj_dir, sid)
        sunbeam_reload.mark_reload_handoff(sid)
        with mock.patch.object(sunbeam_hook, "_spawn_exit_shake_worker") as m_spawn:
            res = sunbeam_hook.handle_session_end(
                {"session_id": sid, "reason": "sigterm", "transcript_path": str(tp), "cwd": "/tmp/demo"}
            )
            self.assertFalse(res)
            self.assertFalse(m_spawn.called)


if __name__ == "__main__":
    unittest.main()
