#!/usr/bin/env python3
"""Tests for v0.4.0 native CC UI: userConfig, zero-LLM slash commands, responsive colors, statusLine, compact stats & curses TUI."""
from __future__ import annotations

import curses
import http.server
import json
import os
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
import sunbeam_shape  # noqa: E402
import sunbeam_statusline  # noqa: E402
import sunbeam_tui  # noqa: E402


class _MockUiHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.endswith("/health"):
            self._send_json({"ready": True, "model": "ui-test-model", "backend": "native-cuda", "exit_depths": [12, 16]})
            return
        if self.path.endswith("/metrics"):
            self._send_json({"total_requests": 5, "total_queries": 7, "total_tokens_in": 12000, "total_cached_tokens": 9000, "avg_latency_ms": 88.0, "total_errors": 0})
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        lines = body.get("document", "").splitlines()
        kept = lines[:2] if lines else []
        self._send_json({
            "n_lines": len(lines),
            "n_kept": len(kept),
            "abstention_tier": "hit",
            "latency_ms": 15.0,
            "tokens_in": 500,
            "cached_tokens": 0,
            "folded_document": "\n".join(kept),
        })

    def _send_json(self, obj: dict):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        return


class TestSunbeamUiV04(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockUiHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_env = dict(os.environ)
        for k in list(os.environ):
            if k.startswith(("SUNBEAM_", "CLAUDE_PLUGIN_OPTION_", "FORCE_COLOR", "NO_COLOR")):
                del os.environ[k]
        os.environ["HOME"] = self.tmp.name
        os.environ["SUNBEAM_CONFIG_PATH"] = str(Path(self.tmp.name) / "config.json")
        os.environ["SUNBEAM_URL"] = f"http://127.0.0.1:{self.port}"
        os.environ["NO_PROXY"] = "*"

        cache = Path(self.tmp.name) / "cache"
        self.proj_root = Path(self.tmp.name) / ".claude" / "projects"
        self.proj_dir = self.proj_root / "-demo"
        self.proj_dir.mkdir(parents=True)
        self.upstream_file = Path(self.tmp.name) / "statusline_upstream.json"

        for p in (
            mock.patch.multiple(sunbeam_client, CACHE_DIR=cache, STATE_DIR=cache / "state", BACKUP_DIR=cache / "backups", LOCK_DIR=cache / "locks", STATS_FILE=cache / "stats.jsonl"),
            mock.patch.multiple(sunbeam_hook, CACHE_DIR=cache, STATE_DIR=cache / "state", LOCK_DIR=cache / "locks", STATS_FILE=cache / "stats.jsonl"),
            mock.patch.multiple(sunbeam_shape, STATE_DIR=cache / "state", SPILL_DIR=cache / "spills", LOCK_DIR=cache / "locks"),
            mock.patch.multiple(sunbeam_reload, STATE_DIR=cache / "state", LOCK_DIR=cache / "locks"),
            mock.patch.multiple(sunbeam_shake, CLAUDE_PROJECTS_DIR=self.proj_root, BACKUP_DIR=cache / "backups", LOCK_DIR=cache / "locks", STATE_DIR=cache / "state"),
            mock.patch.object(sunbeam_cli, "STATS_FILE", cache / "stats.jsonl"),
            mock.patch.multiple(sunbeam_statusline, STATS_FILE=cache / "stats.jsonl", UPSTREAM_STATE_PATH=self.upstream_file),
        ):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old_env)
        self.tmp.cleanup()

    def test_user_config_plugin_option_priority_and_key_clearing(self):
        os.environ.pop("SUNBEAM_URL", None)
        sunbeam_config.update_setting("url", f"http://127.0.0.1:{self.port}")
        sunbeam_config.update_setting("api-key", "saved-old-key")

        # Exact `${user_config.*}` placeholder is ignored cleanly
        os.environ["CLAUDE_PLUGIN_OPTION_SERVER_URL"] = "${user_config.server_url}"
        cfg, _ = sunbeam_config.load_effective_config()
        self.assertEqual(cfg["url"], f"http://127.0.0.1:{self.port}")
        self.assertEqual(cfg["api_key"], "saved-old-key")

        # Malformed `${evil}` fails closed (url="", api_key="") instead of falling back!
        os.environ["CLAUDE_PLUGIN_OPTION_SERVER_URL"] = "${evil}"
        cfg_bad, _ = sunbeam_config.load_effective_config()
        self.assertEqual(cfg_bad["url"], "")
        self.assertEqual(cfg_bad["api_key"], "")

        # Switching URL via /plugin userConfig clears saved old key and marks preset-derived overrides!
        os.environ["CLAUDE_PLUGIN_OPTION_SERVER_URL"] = "https://fold.example.org/sunbeam"
        os.environ["CLAUDE_PLUGIN_OPTION_PRESET"] = "aggressive"
        os.environ["CLAUDE_PLUGIN_OPTION_EFFORT"] = "low"
        cfg2, ov2 = sunbeam_config.load_effective_config()
        self.assertEqual(cfg2["url"], "https://fold.example.org/sunbeam")
        self.assertEqual(cfg2["api_key"], "")
        self.assertEqual(cfg2["budget"], 0.15)
        self.assertEqual(cfg2["effort"], "low")
        self.assertEqual(ov2["url"], "plugin:url")
        self.assertEqual(ov2["budget"], "plugin:preset")

        # Explicit SUNBEAM_* env still overrides CLAUDE_PLUGIN_OPTION_*
        os.environ["SUNBEAM_EFFORT"] = "high"
        cfg3, ov3 = sunbeam_config.load_effective_config()
        self.assertEqual(cfg3["effort"], "high")
        self.assertEqual(ov3["effort"], "SUNBEAM_EFFORT")

    def test_zero_llm_local_slash_command_interception_and_safety(self):
        sid = str(uuid.uuid4())
        tp = self.proj_dir / f"{sid}.jsonl"
        u1, a1, u2, a2 = [str(uuid.uuid4()) for _ in range(4)]
        rows = [
            {"type": "user", "uuid": u1, "parentUuid": None, "sessionId": sid, "message": {"role": "user", "content": "Fix parser bug"}},
            {"type": "assistant", "uuid": a1, "parentUuid": u1, "sessionId": sid, "message": {"role": "assistant", "content": [{"type": "text", "text": "Checking"}]}},
            {"type": "user", "uuid": u2, "parentUuid": a1, "sessionId": sid, "message": {"role": "user", "content": "Now write tests"}},
            {"type": "assistant", "uuid": a2, "parentUuid": u2, "sessionId": sid, "message": {"role": "assistant", "usage": {"input_tokens": 5000, "cache_read_input_tokens": 35000, "output_tokens": 400}, "content": [{"type": "text", "text": "Done"}]}},
            {"type": "last-prompt", "leafUuid": a2, "sessionId": sid, "lastPrompt": "Now write tests"},
        ]
        tp.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

        # Normal prompt passes through (returns None) and saves intent
        self.assertIsNone(sunbeam_hook.handle_prompt({"session_id": sid, "prompt": "Refactor auth module", "cwd": self.tmp.name, "transcript_path": str(tp)}))
        self.assertEqual(sunbeam_hook._load_session_prompt(sid), "Refactor auth module")

        # /sunbeam:status executes locally with continue=False & preserves saved prompt!
        r_st = sunbeam_hook.handle_prompt({"session_id": sid, "prompt": "/sunbeam:status", "cwd": self.tmp.name, "transcript_path": str(tp)})
        self.assertIs(r_st["continue"], False)
        self.assertIn("Sunbeam Status", r_st["stopReason"])
        self.assertEqual(sunbeam_hook._load_session_prompt(sid), "Refactor auth module")

        # /sunbeam:config set api-key is blocked cleanly in chat!
        r_key = sunbeam_hook.handle_prompt({"session_id": sid, "prompt": "/sunbeam:config set token SUPER_SECRET", "cwd": self.tmp.name})
        self.assertIs(r_key["continue"], False)
        self.assertIn("Keychain", r_key["stopReason"])
        self.assertNotIn("SUPER_SECRET", r_key["stopReason"])

        # /sunbeam:shake --in-place and /sunbeam:restore --force are blocked in chat!
        r_inp = sunbeam_hook.handle_prompt({"session_id": sid, "prompt": "/sunbeam:shake --in-place", "cwd": self.tmp.name, "transcript_path": str(tp)})
        self.assertIn("disabled for an active live session", r_inp["stopReason"])

        r_res = sunbeam_hook.handle_prompt({"session_id": sid, "prompt": f"/sunbeam:restore {sid} --force", "cwd": self.tmp.name})
        self.assertIs(r_res["continue"], False)
        self.assertIn("--force is disabled", r_res["stopReason"])

        # Unquoted multi-word --query works cleanly in local /sunbeam:compact!
        r_cmp = sunbeam_hook.handle_prompt({"session_id": sid, "prompt": "/sunbeam:compact --query preserve auth bug", "cwd": self.tmp.name, "transcript_path": str(tp)})
        self.assertIs(r_cmp["continue"], False)
        self.assertIn("Sunbeam Instant Compact", r_cmp["stopReason"])
        self.assertIn("claude --resume ", r_cmp["stopReason"])

        # Internal exception fails CLOSED (continue=False, never leaks raw slash command to LLM!)
        with mock.patch.object(sunbeam_cli, "render_status", side_effect=RuntimeError("boom")):
            r_err = sunbeam_hook.handle_prompt({"session_id": sid, "prompt": "/sunbeam:status", "cwd": self.tmp.name})
            self.assertIs(r_err["continue"], False)
            self.assertIn("internal error", r_err["stopReason"])

    def test_compact_token_accounting_excludes_duplicate_toolUseResult(self):
        sid = str(uuid.uuid4())
        tp = self.proj_dir / f"{sid}.jsonl"
        u1, a1, u2, a2, u3, tr3, a3 = [str(uuid.uuid4()) for _ in range(7)]
        huge_old = "x" * 160_000  # ~40k tokens in older turn
        huge_duplicate_tur = "y" * 200_000  # 50k chars ONLY in toolUseResult, while msg is folded to 200 chars!
        rows = [
            {"type": "user", "uuid": u1, "parentUuid": None, "sessionId": sid, "message": {"role": "user", "content": huge_old}},
            {"type": "assistant", "uuid": a1, "parentUuid": u1, "sessionId": sid, "message": {"role": "assistant", "content": [{"type": "text", "text": "Read it"}]}},
            {"type": "user", "uuid": u2, "parentUuid": a1, "sessionId": sid, "message": {"role": "user", "content": "Recent turn 1"}},
            {"type": "assistant", "uuid": a2, "parentUuid": u2, "sessionId": sid, "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "a.py"}}]}},
            {"type": "user", "uuid": tr3, "parentUuid": a2, "sessionId": sid, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "[Sunbeam · Read · 5/500 lines]\nshort folded"}]}, "toolUseResult": {"file": {"content": huge_duplicate_tur}}},
            {"type": "assistant", "uuid": a3, "parentUuid": tr3, "sessionId": sid, "message": {"role": "assistant", "usage": {"input_tokens": 2000, "cache_read_input_tokens": 8000, "output_tokens": 200}, "content": [{"type": "text", "text": "Done"}]}},
            {"type": "last-prompt", "leafUuid": a3, "sessionId": sid, "lastPrompt": "Recent turn 1"},
        ]
        tp.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        res = sunbeam_shake.compact_session(tp, keep_recent_turns=1)
        self.assertTrue(res["ok"])
        self.assertGreater(res["pre_tokens"], 35_000)
        self.assertLess(res["post_tokens"], 5_000)
        self.assertGreater(res["est_tokens_saved"], 30_000)

    def test_responsive_cli_widths_cjk_force_color_zero_and_no_uuid_clip(self):
        # FORCE_COLOR=0 must NOT enable ANSI color!
        os.environ["FORCE_COLOR"] = "0"
        txt_fc0, _ = sunbeam_cli.render_status(width=70, color_mode="auto")
        self.assertNotIn("\033[", txt_fc0)
        os.environ.pop("FORCE_COLOR", None)

        # NO_COLOR disables auto color even if FORCE_COLOR=1
        os.environ["NO_COLOR"] = "1"
        os.environ["FORCE_COLOR"] = "1"
        txt_nc, _ = sunbeam_cli.render_status(width=70, color_mode="auto")
        self.assertNotIn("\033[", txt_nc)
        os.environ.pop("NO_COLOR", None)
        os.environ.pop("FORCE_COLOR", None)

        # Exact border alignment across 48..100 cols for BOTH status and config (even compaction-only preset!)
        sunbeam_config.apply_preset("compaction-only")
        for w in (48, 56, 70, 80, 100):
            for mode in ("never", "always"):
                with self.subTest(width=w, color_mode=mode):
                    for renderer in (sunbeam_cli.render_status, sunbeam_cli.render_config_show):
                        txt, rc = renderer(width=w, color_mode=mode)
                        self.assertEqual(rc, 0)
                        if mode == "never":
                            self.assertNotIn("\033[", txt)
                        else:
                            self.assertIn("\033[", txt)
                        for ln in txt.splitlines():
                            self.assertEqual(sunbeam_cli._disp_width(ln), w, f"Misaligned at w={w}: {ln!r}")

        # CJK wrapping never overflows box borders!
        b48 = sunbeam_cli._Box(48, color_mode="never")
        for ln in b48.row_wrap("Note", "日本語の長いテスト文字列がボックスの境界を超えないことを確認します"):
            self.assertEqual(sunbeam_cli._disp_width(ln), 48)

        # Compact resume UUID is wrapped (never truncated!) even at narrow w=48
        sid = str(uuid.uuid4())
        tp = self.proj_dir / f"{sid}.jsonl"
        tp.write_text(json.dumps({"type": "user", "uuid": "u1", "parentUuid": None, "sessionId": sid, "message": {"role": "user", "content": "Hello"}}) + "\n", encoding="utf-8")
        txt_c, rc_c = sunbeam_cli.render_compact([sid], width=48, color_mode="never")
        self.assertEqual(rc_c, 0)
        for ln in txt_c.splitlines():
            self.assertEqual(sunbeam_cli._disp_width(ln), 48)
        self.assertNotIn("…", "\n".join(txt_c.splitlines()[-3:-1]))
        self.assertIn("claude --resume", txt_c)

    def test_statusline_responsive_starship_chaining_and_safety(self):
        sunbeam_client.record_stat({"event": "post_tool", "compression_pct": 88.5, "est_tokens_saved": 14500})
        wide = sunbeam_client.strip_ansi(sunbeam_statusline.render_sunbeam_segment({}, columns=120, use_color=False))
        med = sunbeam_client.strip_ansi(sunbeam_statusline.render_sunbeam_segment({}, columns=80, use_color=False))
        narrow = sunbeam_client.strip_ansi(sunbeam_statusline.render_sunbeam_segment({}, columns=50, use_color=False))
        # All 3 preview widths render distinctly!
        self.assertIn("saved", wide)
        self.assertNotIn("saved", med)
        self.assertLess(len(med), len(wide))
        self.assertLess(len(narrow), len(med))

        # Adaptive pressure via used_percentage * context_window_size
        pres = sunbeam_client.strip_ansi(
            sunbeam_statusline.render_sunbeam_segment(
                {"context_window": {"used_percentage": 85.0, "context_window_size": 200000}},
                columns=120,
                use_color=False,
            )
        )
        self.assertIn("⚡", pres)

        # Starship `❯` chaining splices strictly before `❯` (NOT at earlier double-spaces!)
        up = "myproj  main \033[1;32m❯\033[0m"
        combined = sunbeam_statusline.combine_with_upstream(up, "☀ -89%")
        self.assertEqual(combined, "myproj  main  ☀ -89% \033[1;32m❯\033[0m")

        # Install rejects non-dict settings.json & aborts safely if upstream backup fails
        settings_p = Path(self.tmp.name) / "settings.json"
        settings_p.write_text("[]\n", encoding="utf-8")
        ok_bad, _ = sunbeam_statusline.install_statusline(settings_path=settings_p)
        self.assertFalse(ok_bad)

        orig = {"statusLine": {"type": "command", "command": "bash ~/.claude/statusline.sh", "padding": 1}, "other": True}
        settings_p.write_text(json.dumps(orig), encoding="utf-8")
        with mock.patch.object(sunbeam_statusline, "write_secure", return_value=False):
            ok_bak, _ = sunbeam_statusline.install_statusline(settings_path=settings_p)
            self.assertFalse(ok_bak)
        self.assertEqual(json.loads(settings_p.read_text(encoding="utf-8")), orig)

        # Hanging upstream statusLine is killed cleanly at timeout (never blocks Claude Code!)
        import time as _time
        t0 = _time.monotonic()
        self.assertEqual(sunbeam_statusline._run_upstream("sleep 5", "{}", timeout_s=0.25), "")
        self.assertLess(_time.monotonic() - t0, 1.5)

        # Clean install preserves extra keys (`padding`), and uninstall restores exact orig
        ok, msg = sunbeam_statusline.install_statusline(settings_path=settings_p)
        self.assertTrue(ok)
        self.assertIn("chained with existing", msg)
        after = json.loads(settings_p.read_text(encoding="utf-8"))
        self.assertEqual(after["statusLine"]["padding"], 1)
        self.assertIn("sunbeam_statusline.py", after["statusLine"]["command"])

        # If user later replaces statusLine manually, uninstall leaves it untouched!
        after["statusLine"]["command"] = "bash ~/custom_bar.sh"
        settings_p.write_text(json.dumps(after), encoding="utf-8")
        ok_noop, msg_noop = sunbeam_statusline.uninstall_statusline(settings_path=settings_p)
        self.assertTrue(ok_noop)
        self.assertIn("left unchanged", msg_noop)
        self.assertEqual(json.loads(settings_p.read_text(encoding="utf-8"))["statusLine"]["command"], "bash ~/custom_bar.sh")

    def test_curses_tui_responsive_cjk_resize_and_single_fire_mouse(self):
        sunbeam_client.record_stat({"event": "post_tool", "compression_pct": 85.0, "est_tokens_saved": 25000, "latency_ms": 42.0})
        sizes = [(36, 10), (44, 14), (60, 18), (80, 24), (120, 36), (180, 50)]
        for w, h in sizes:
            for tab in range(len(sunbeam_tui.TABS)):
                with self.subTest(width=w, height=h, tab=tab):
                    st = sunbeam_tui.TuiState(tab=tab)
                    st.refresh(probe=False)
                    st.message = "テスト日本語メッセージ with\nnewline\033[31m"
                    lines, hits = sunbeam_tui.render_headless(w, h, state=st)
                    self.assertEqual(len(lines), h)
                    for ln in lines:
                        self.assertLessEqual(sunbeam_cli._disp_width(ln), w)
                    if w >= 40 and h >= 12:
                        tab_hits = [hr for hr in hits if hr.action == "set_tab"]
                        self.assertEqual(len(tab_hits), 4)
                        for hr in hits:
                            self.assertTrue(0 <= hr.y < h and 0 <= hr.x0 <= hr.x1 < w)
                    else:
                        self.assertIn("Resize", "\n".join(lines))

        # Single-fire mouse: PRESSED toggles once, RELEASED does NOT double-fire!
        st = sunbeam_tui.TuiState(tab=1)
        st.refresh(probe=False)
        _, hits = sunbeam_tui.render_headless(80, 24, state=st)
        en_hr = next(hr for hr in hits if hr.action == "toggle_enabled")
        self.assertTrue(st.cfg["enabled"])
        self.assertTrue(sunbeam_tui.handle_mouse_event(st, hits, en_hr.x0, en_hr.y, curses.BUTTON1_PRESSED))
        self.assertFalse(st.cfg["enabled"])
        # Subsequent RELEASED must NOT toggle it back on!
        self.assertFalse(sunbeam_tui.handle_mouse_event(st, hits, en_hr.x0, en_hr.y, curses.BUTTON1_RELEASED))
        self.assertFalse(st.cfg["enabled"])

        # macOS ABI v1 BUTTON4_DOUBLE_CLICKED (0x200000) scrolls UP, never down!
        st.selected = 5
        b4_dbl = getattr(curses, "BUTTON4_DOUBLE_CLICKED", 0x200000)
        self.assertTrue(sunbeam_tui.handle_mouse_event(st, hits, 5, 5, b4_dbl))
        self.assertEqual(st.selected, 4)


if __name__ == "__main__":
    unittest.main()
